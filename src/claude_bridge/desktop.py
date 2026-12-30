"""The Claude desktop app's Code sessions, for the account that owns this machine (worker side).

Reads what the app and the CLI keep on disk — session metadata, live process states, transcripts — and continues a
session with `claude -p --resume <id>` in its own directory, so the message is an ordinary user turn of that session.
Requests arrive through the server's in-memory relay (desktop_relay.py): nothing read here is stored by the server.
Off unless the worker names the accounts it serves (`--desktop-owners`); every request is checked against that list.

The transcript format is internal to Claude Code: anything unrecognised is skipped, never an error.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_bridge.stream_json import StreamState, iter_stream, stream_json_user_message

log = logging.getLogger(__name__)

SESSION_ID = re.compile(r"local_[A-Za-z0-9-]{8,80}")
MODEL_ID = re.compile(r"[A-Za-z0-9][\w.\-\[\]]{0,99}")
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
PERMISSION_MODES = frozenset({"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "plan"})

SEGMENT_BLOCKS = 40       # a long reply is cut into messages of about this many steps, so an update resends little
PAGE_BLOCKS = 160         # one page of history: this many steps or PAGE_TURNS prompts, whichever comes first
PAGE_TURNS = 10
OPEN_BLOCKS = 24          # opening a session: only its newest part, so a phone shows it at once; scrolling up loads pages
OPEN_TURNS = 3
MAX_WINDOW = 64 << 20     # never parse more of a transcript than this for one page
INPUT_CHARS = 1500
RESULT_CHARS = 1500
THINKING_CHARS = 3000
MAX_RUNS = 4              # sessions answered at the same time from here
WATCH_SECONDS = 20.0
WATCH_STEP = 0.3

_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>\s*", re.S)
_COMMAND = re.compile(r"<command-name>\s*(.*?)\s*</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>\s*(.*?)\s*</command-args>", re.S)
_STDOUT = re.compile(r"<local-command-(?:stdout|stderr)>(.*?)</local-command-(?:stdout|stderr)>", re.S)
_SUMMARY = re.compile(r"<summary>\s*(.*?)\s*</summary>", re.S)


class DesktopError(RuntimeError):
    def __init__(self, message: str, status: int = 409) -> None:
        super().__init__(message)
        self.status = status


def _utc(value: Any) -> str | None:
    """ISO string or epoch milliseconds → the bridge's 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    try:
        if isinstance(value, (int, float)):
            d = datetime.fromtimestamp(value / 1000, UTC)
        else:
            d = datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(UTC)
        return d.strftime("%Y-%m-%d %H:%M:%S")
    except (ValueError, OverflowError, OSError):
        return None


# ---------------- transcript → messages ----------------

def _shorten(value: Any) -> Any:
    if isinstance(value, str):
        return value if len(value) <= INPUT_CHARS else value[:INPUT_CHARS] + "…"
    if isinstance(value, list):
        return [_shorten(v) for v in value[:50]]
    if isinstance(value, dict):
        return {k: _shorten(v) for k, v in value.items()}
    return value


def _blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content or [] if isinstance(b, dict)]


def _plain(content: Any) -> str:
    return "\n".join(str(b.get("text") or "") for b in _blocks(content) if b.get("type") == "text")


def _images(content: Any) -> list[dict[str, Any]]:
    return [b for b in _blocks(content) if b.get("type") == "image"]


def _prompt_text(raw: str) -> str:
    text = _REMINDER.sub("", raw)
    m = _COMMAND.search(text)
    if m:
        args = _COMMAND_ARGS.search(text)
        return f"{m.group(1)} {args.group(1) if args else ''}".strip()
    return text.strip()


class _Segment:
    def __init__(self, id: int, boundary: int, cont: bool, created: str | None) -> None:
        self.boundary = boundary
        self.blocks = 0
        self.pending: set[str] = set()
        self.last: str | None = created
        self.state = StreamState(thinking_max=THINKING_CHARS, tool_result_max=RESULT_CHARS)
        self.msg: dict[str, Any] = {"id": id, "role": "assistant", "content": "", "events": [], "status": "done",
                                    "created_at": created}
        if cont:
            self.msg["cont"] = True

    def event(self, type: str, data: dict[str, Any], at: str | None) -> None:
        self.msg["events"].append({"type": type, "data": data, "created_at": at})

    def feed(self, row: dict[str, Any], at: str | None) -> None:
        for kind, data in self.state.feed(row):
            if kind == "delta":
                self.msg["content"] += data
                self.blocks += 1
                continue
            d = data["data"]
            if data["type"] == "tool_use":
                d = {**d, "input": _shorten(d.get("input"))}
                self.pending.add(str(d.get("id")))
                self.blocks += 1
            elif data["type"] == "tool_result":
                self.pending.discard(str(d.get("tool_use_id")))
            self.event(data["type"], d, at)
        self.last = at or self.last


def build_messages(lines: list[tuple[int, bytes]], *, from_start: bool, session: str = "") -> list[dict[str, Any]]:
    """Transcript lines (byte offset, raw) → widget messages. Ids come from byte offsets, so they are ordered and stay
    the same however the file is paged: a line's message is offset + 1, the reply to a prompt is the prompt's id + 1.
    Every message carries `_b`, the offset parsing can start from to produce it again."""
    out: list[Any] = []           # dict (a prompt) | _Segment
    where: dict[str, int] = {}    # line uuid → how many messages existed once it was read
    cur: _Segment | None = None
    prompt_offset: int | None = None  # the prompt waiting for its reply

    def reply(offset: int, at: str | None) -> _Segment:
        nonlocal cur, prompt_offset
        if cur is None:
            if prompt_offset is not None:
                cur = _Segment(prompt_offset + 2, prompt_offset, False, at)
            else:
                cur = _Segment(offset + 1, offset, not from_start, at)
            prompt_offset = None
            out.append(cur)
        return cur

    for offset, raw in lines:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        kind, at = row.get("type"), _utc(row.get("timestamp"))
        if kind == "assistant":
            if cur is not None and cur.blocks >= SEGMENT_BLOCKS and not cur.pending:
                cur = _Segment(offset + 1, offset, True, at)
                out.append(cur)
            model = (row.get("message") or {}).get("model")
            if model == "<synthetic>" and _plain((row.get("message") or {}).get("content")).strip() == "No response requested.":
                continue  # the CLI's filler after an interrupted turn
            seg = reply(offset, at)
            if model and model != "<synthetic>" and seg.state.model != model:
                seg.event("init", {"model": model}, at)
            seg.feed(row, at)
        elif kind == "user":
            content = (row.get("message") or {}).get("content")
            blocks = _blocks(content)
            if any(b.get("type") == "tool_result" for b in blocks):
                reply(offset, at).feed(row, at)
            elif row.get("isCompactSummary"):
                pass
            else:
                origin = (row.get("origin") or {}).get("kind")
                text = _plain(content)
                if origin == "task-notification" or text.startswith("<task-notification>"):
                    m = _SUMMARY.search(text)
                    seg = reply(offset, at)
                    seg.event("notice", {"text": f"后台任务：{m.group(1)[:300] if m else '有新结果'}", "at": seg.state.text_total}, at)
                elif origin == "peer":
                    seg = reply(offset, at)
                    seg.event("notice", {"text": "收到另一个会话发来的消息", "at": seg.state.text_total}, at)
                elif row.get("isMeta"):
                    pass
                elif text.startswith("[Request interrupted by user"):
                    if cur is not None:
                        cur.msg["status"] = "cancelled"
                elif _STDOUT.search(text) and not _COMMAND.search(text):
                    seg = reply(offset, at)
                    note = _STDOUT.sub(lambda m: m.group(1), text).strip()
                    if note:
                        seg.event("notice", {"text": re.sub(r"\x1b\[[0-9;]*m", "", note)[:500], "at": seg.state.text_total}, at)
                else:
                    text, images = _prompt_text(text), _images(content)
                    if text or images:
                        # edited / rewound: this prompt hangs off an earlier point, so the prompts after it are no
                        # longer part of the conversation
                        keep = where.get(str(row.get("parentUuid")))
                        if keep is not None and any(isinstance(m, dict) for m in out[keep:]):
                            del out[keep:]
                        cur, prompt_offset = None, offset
                        out.append({"id": offset + 1, "role": "user", "content": text, "status": "done", "created_at": at,
                                    "events": [], "_b": offset,
                                    "files": [{"id": f"{session}/{offset}/{i}", "name": ""} for i in range(len(images))]})
        elif kind == "system" and row.get("subtype") == "compact_boundary":
            meta = row.get("compactMetadata") or row.get("compact_metadata") or {}
            reply(offset, at).event("compact", {
                "trigger": meta.get("trigger"), "pre_tokens": meta.get("preTokens") or meta.get("pre_tokens"),
                "post_tokens": meta.get("postTokens") or meta.get("post_tokens")}, at)
        elif kind == "attachment" and (row.get("attachment") or {}).get("type") == "queued_command":
            a = row["attachment"]
            origin = (a.get("origin") or {}).get("kind")
            seg = reply(offset, at)
            if a.get("commandMode") == "task-notification" or origin == "task-notification":
                m = _SUMMARY.search(_plain(a.get("prompt")))
                seg.event("notice", {"text": f"后台任务：{m.group(1)[:300] if m else '有新结果'}", "at": seg.state.text_total}, at)
            elif origin == "peer":
                seg.event("notice", {"text": "收到另一个会话发来的消息", "at": seg.state.text_total}, at)
            elif not a.get("isMeta"):
                seg.event("user_note", {"text": _prompt_text(_plain(a.get("prompt"))), "at": seg.state.text_total,
                                        "files": [{"id": f"{session}/{offset}/{i}"} for i in range(len(_images(a.get("prompt"))))]}, at)
        if row.get("uuid"):
            where[str(row["uuid"])] = len(out)

    msgs: list[dict[str, Any]] = []
    for i, m in enumerate(out):
        if isinstance(m, dict):
            msgs.append(m)
            continue
        nxt = out[i + 1] if i + 1 < len(out) else None
        whole = not m.msg.get("cont") and not (isinstance(nxt, _Segment) and nxt.msg.get("cont"))
        if whole:  # only then is first line → last line the time the whole reply took
            m.msg["updated_at"] = m.last
        m.msg["_b"], m.msg["_n"] = m.boundary, m.blocks
        msgs.append(m.msg)
    return msgs


def read_lines(path: Path, start: int, end: int) -> list[tuple[int, bytes]]:
    """Whole lines of [start, end); `start` must be a line start. A last line still being written is left out."""
    with path.open("rb") as f:
        f.seek(start)
        data = f.read(max(0, end - start))
    out, pos = [], 0
    while (nl := data.find(b"\n", pos)) >= 0:
        if nl > pos:
            out.append((start + pos, data[pos:nl]))
        pos = nl + 1
    return out


def _line_start(path: Path, offset: int, end: int) -> int:
    """The first line start at or after `offset`."""
    if offset <= 0:
        return 0
    with path.open("rb") as f:
        f.seek(offset - 1)
        pos = offset - 1
        while pos < end:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl >= 0:
                return pos + nl + 1
            pos += len(chunk)
    return end


def read_page(path: Path, end: int, session: str = "", *, max_blocks: int = PAGE_BLOCKS,
              max_turns: int = PAGE_TURNS) -> tuple[list[dict[str, Any]], bool]:
    """The newest page of messages before byte `end` → (messages, is there anything older)."""
    size = 1 << 20
    while True:
        start = _line_start(path, end - size, end)
        msgs = build_messages(read_lines(path, start, end), from_start=start == 0, session=session)
        if start == 0:
            break
        # the window's first reply is usually cut in half: not shown unless it is all there is
        turns = sum(m["role"] == "user" for m in msgs)
        if turns > max_turns or sum(m.get("_n", 0) for m in msgs[1:]) > max_blocks + SEGMENT_BLOCKS or size >= MAX_WINDOW:
            break
        size *= 4
    # newest first, whole boundary groups (a prompt and the reply's first part) until the page is full
    cut, turns, blocks = len(msgs), 0, 0
    while cut > 0 and turns < max_turns and blocks < max_blocks:
        b = msgs[cut - 1]["_b"]
        while cut > 0 and msgs[cut - 1]["_b"] == b:
            cut -= 1
            turns += msgs[cut]["role"] == "user"
            blocks += msgs[cut].get("_n", 0)
    if start > 0 and cut == 0 and len({m["_b"] for m in msgs}) > 1:
        first = msgs[0]["_b"]
        while msgs[cut]["_b"] == first:
            cut += 1
    page = msgs[cut:]
    return page, bool(page) and page[0]["_b"] > 0 and (cut > 0 or start > 0)


# ---------------- sessions on disk ----------------

@dataclass
class Item:
    id: int
    text: str
    images: list[dict[str, str]]
    model: str = ""
    effort: str = ""
    nonce: str = ""
    delivered: bool = False


@dataclass
class Lane:
    """What was sent to one session from here: its queue, and the reply being written."""

    items: list[Item] = field(default_factory=list)
    held: bool = False         # a message could not be delivered: wait for the owner to resend or take it back
    proc: subprocess.Popen[Any] | None = None
    running: bool = False
    stopped: bool = False
    live: str = ""             # text of the block being written (not in the transcript yet)
    live_done: bool = False
    error: str = ""
    errors: int = 0
    seq: int = 0
    nonces: list[str] = field(default_factory=list)


class Desktop:
    def __init__(self, claude_bin: str = "claude", home: Path | None = None, metadata: Path | None = None) -> None:
        self.claude_bin = claude_bin
        self.home = home or Path.home()
        self.metadata = metadata or self.home / "Library/Application Support/Claude/claude-code-sessions"
        self.projects = self.home / ".claude/projects"
        self.processes = self.home / ".claude/sessions"
        self.picks_file = self.home / ".claude-bridge/desktop.json"
        self._picks: dict[str, dict[str, str]] | None = None
        self.lock = threading.RLock()
        self.lanes: dict[str, Lane] = {}
        self.slots = threading.Semaphore(MAX_RUNS)
        self.stopping = False
        self._meta: dict[str, tuple[float, dict[str, Any] | None]] = {}
        self._paths: dict[str, Path] = {}
        self._recent: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})

    # ---------------- lookups ----------------

    def sessions(self) -> dict[str, dict[str, Any]]:
        """Every session of the app that isn't archived and has a transcript, by id."""
        out, seen = {}, set()
        for f in self.metadata.glob("*/*/local_*.json"):
            key = str(f)
            seen.add(key)
            try:
                mtime = f.stat().st_mtime
                hit = self._meta.get(key)
                if hit is None or hit[0] != mtime:
                    d = json.loads(f.read_text(encoding="utf-8"))
                    keep = None
                    if isinstance(d, dict) and not d.get("isArchived") and d.get("cliSessionId") and d.get("sessionId"):
                        keep = {k: d.get(k) for k in ("sessionId", "cliSessionId", "cwd", "originCwd", "title", "model", "effort",
                                                      "permissionMode", "lastActivityAt", "scheduledTaskId", "isStarred")}
                    hit = self._meta[key] = (mtime, keep)
            except (OSError, ValueError):
                continue  # being rewritten; the next look sees it
            if hit[1]:
                out[hit[1]["sessionId"]] = hit[1]
        for key in set(self._meta) - seen:
            del self._meta[key]
        return out

    def get(self, sid: str) -> dict[str, Any]:
        if not SESSION_ID.fullmatch(sid or ""):
            raise DesktopError("没有这个会话", 404)
        at, known = self._recent  # a page being watched asks several times a second
        if sid not in known or time.monotonic() - at > 2:
            known = self.sessions()
            self._recent = (time.monotonic(), known)
        s = known.get(sid)
        if s is None:
            raise DesktopError("没有这个会话（可能已归档）", 404)
        return s

    def transcript(self, cli_id: str) -> Path | None:
        p = self._paths.get(cli_id)
        if p is not None and p.exists():
            return p
        if not re.fullmatch(r"[A-Za-z0-9-]{8,80}", cli_id or ""):
            return None
        for d in self.projects.glob(f"*/{cli_id}.jsonl"):
            self._paths[cli_id] = d
            return d
        return None

    def _path(self, s: dict[str, Any]) -> Path:
        p = self.transcript(s["cliSessionId"])
        if p is None:
            raise DesktopError("这个会话没有本地记录", 404)
        return p

    def busy(self) -> set[str]:
        """CLI session ids a live process is answering in, other than the runs started here."""
        with self.lock:
            own = {lane.proc.pid for lane in self.lanes.values() if lane.proc is not None}
        out = set()
        for f in self.processes.glob("*.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                pid = int(d["pid"])
                if pid in own or d.get("status") in (None, "idle"):
                    continue
                os.kill(pid, 0)
                out.add(str(d.get("sessionId")))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return out

    @staticmethod
    def project_of(s: dict[str, Any]) -> str:
        cwd = str(s.get("cwd") or "").split("/.claude/worktrees/")[0]
        return Path(cwd).name or "其他"

    def lane(self, sid: str) -> Lane:
        with self.lock:
            return self.lanes.setdefault(sid, Lane())

    # ---------------- requests ----------------

    def handle(self, op: str, args: dict[str, Any]) -> Any:
        fn = {"list": self.list_sessions, "messages": self.messages, "watch": self.watch, "send": self.send, "stop": self.stop,
              "send_now": self.send_now, "unqueue": self.unqueue, "file": self.file, "settings": self.settings}.get(op)
        if fn is None:
            raise DesktopError("helper 不支持这个操作，请更新", 501)
        return fn(**args)

    def list_sessions(self, rev: str = "") -> dict[str, Any]:
        busy = self.busy()
        with self.lock:
            running = {sid for sid, lane in self.lanes.items() if lane.running}
        items = []
        for sid, s in self.sessions().items():
            path = self.transcript(s["cliSessionId"])
            if path is None:
                continue
            try:
                active = max(float(s.get("lastActivityAt") or 0), path.stat().st_mtime * 1000 if sid in running else 0)
            except OSError:
                continue
            items.append({"id": sid, "title": s.get("title") or "", "project": self.project_of(s), "updated_at": _utc(active),
                          "scheduled": bool(s.get("scheduledTaskId")), "pinned": bool(s.get("isStarred")),
                          "busy": sid in running or s["cliSessionId"] in busy})
        items.sort(key=lambda i: i["updated_at"] or "", reverse=True)
        scheduled = [i for i in items if i["scheduled"]][:30]
        items = [i for i in items if not i["scheduled"]] + scheduled
        new = hashlib.sha1(json.dumps(items, ensure_ascii=False).encode()).hexdigest()[:16]
        return {"rev": new, "same": True} if new == rev else {"rev": new, "items": items}

    def messages(self, session: str, before: int = 0) -> dict[str, Any]:
        path = self._path(self.get(session))
        size = path.stat().st_size
        page, more = read_page(path, min(size, before - 1) if before else size, session)
        return {"items": self._public(page), "has_more": more}

    @staticmethod
    def _public(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{k: v for k, v in m.items() if not k.startswith("_")} for m in msgs]

    def watch(self, session: str, start: int = -1, sig: str = "", wait: float = WATCH_SECONDS) -> dict[str, Any]:
        """The session's current state once it differs from `sig` (or after `wait`). `start` = the `cursor` of the last
        answer: messages from there on are sent again when the transcript grew; -1 = open it, with a page of history."""
        s = self.get(session)
        path, lane = self._path(s), self.lane(session)
        deadline = time.monotonic() + max(0.0, min(float(wait), WATCH_SECONDS))
        while True:
            size = path.stat().st_size
            busy = s["cliSessionId"] in self.busy()
            with self.lock:
                # started here and answering: from the first output on, when the prompt has reached the transcript
                answering = busy or (lane.proc is not None and not any(i.delivered for i in lane.items))
                now = f"{size}:{int(answering)}:{lane.seq}:{len(lane.live)}"
            if now != sig or time.monotonic() >= deadline or self.stopping:
                break
            time.sleep(WATCH_STEP)
        old = sig.split(":")
        out: dict[str, Any] = {"sig": now, "busy": busy, "answering": answering}
        page: list[dict[str, Any]] | None = None
        if start < 0 or start > size:
            page, out["has_more"] = read_page(path, size, session, max_blocks=OPEN_BLOCKS, max_turns=OPEN_TURNS)
            out["reset"] = True
        elif old[:2] != now.split(":")[:2]:
            page = build_messages(read_lines(path, start, size), from_start=start == 0, session=session)
        if page is not None:
            if answering and page:
                last = page[-1]
                if last["role"] == "assistant":
                    last["status"] = "streaming"
                    last.pop("updated_at", None)
                else:
                    page.append({"id": last["id"] + 1, "role": "assistant", "content": "", "events": [], "status": "streaming",
                                 "created_at": last["created_at"], "_b": last["_b"]})
            out["cursor"] = page[-1]["_b"] if page else max(start, 0)
            with self.lock:
                if lane.live_done and any(lane.live.strip() in m["content"] for m in page[-3:]):
                    lane.live, lane.live_done = "", False
            out["messages"] = self._public(page)
        with self.lock:
            out["live"] = lane.live
            out["queue"] = [{"id": i.id, "text": i.text, "files": [{} for _ in i.images], "delivered": i.delivered} for i in lane.items]
            out["held"], out["error"], out["errors"] = lane.held, lane.error, lane.errors
        out["session"] = {"id": session, "title": s.get("title") or "", "project": self.project_of(s), **self.choice(s),
                          "own_model": s.get("model") or "", "permission_mode": s.get("permissionMode") or ""}
        return out

    # ---------------- model / effort picked on the page ----------------

    def _load_picks(self) -> dict[str, dict[str, str]]:
        if self._picks is None:
            try:
                d = json.loads(self.picks_file.read_text(encoding="utf-8"))
                self._picks = {str(k): v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
            except (OSError, ValueError):
                self._picks = {}
        return self._picks

    def choice(self, s: dict[str, Any]) -> dict[str, str]:
        """What the session's next message from here runs on: what was picked on the page, else the session's own.
        A pick is kept as given, so an alias ("opus") keeps following the CLI's newest. It ends when the app changes
        the session's own value afterwards."""
        with self.lock:
            pick = self._load_picks().get(s["sessionId"]) or {}
        out = {}
        for key in ("model", "effort"):
            own = str(s.get(key) or "")
            out[key] = pick[key] if pick.get(key) and pick.get(f"{key}_was", "") == own else own
        return out

    def settings(self, session: str, model: str = "", effort: str = "") -> dict[str, Any]:
        s = self.get(session)
        self._check_choice(model, effort)
        with self.lock:
            picks = self._load_picks()
            pick = dict(picks.get(session) or {})
            for key, value in (("model", model), ("effort", effort)):
                if value:
                    pick[key], pick[f"{key}_was"] = value, str(s.get(key) or "")
            new = {**picks, session: pick}
            try:
                self.picks_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.picks_file.with_suffix(".tmp")
                tmp.write_text(json.dumps(new, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.picks_file)
            except OSError as e:
                raise DesktopError(f"没能记住这个选择：{e.strerror}", 500) from None
            self._picks = new
            self.lane(session).seq += 1  # other pages watching this session show it too
        return self.choice(s)

    @staticmethod
    def _check_choice(model: str, effort: str) -> None:
        if model and not MODEL_ID.fullmatch(model):
            raise DesktopError("型号不对", 422)
        if effort and effort not in EFFORTS:
            raise DesktopError("思考深度不对", 422)

    def send(self, session: str, text: str = "", images: list[dict[str, str]] | None = None, model: str = "", effort: str = "",
             nonce: str = "") -> dict[str, Any]:
        s = self.get(session)
        self._path(s)
        text = (text or "").strip()
        if not text and not images:
            raise DesktopError("消息是空的", 422)
        self._check_choice(model, effort)
        if not self.cwd_of(s):
            raise DesktopError("这个会话的工作目录已经不在了，没法继续")
        with self.lock:
            lane = self.lane(session)
            if nonce and nonce in lane.nonces:
                return {"ok": True}
            lane.nonces = [*lane.nonces[-50:], nonce] if nonce else lane.nonces
            lane.seq += 1
            lane.items.append(Item(lane.seq, text, list(images or []), model, effort, nonce))
            lane.error = ""
            self._start(session, lane)
        return {"ok": True}

    def send_now(self, session: str) -> dict[str, Any]:
        lane = self.lane(session)
        with self.lock:
            if lane.held:
                lane.held, lane.error = False, ""
                lane.seq += 1
                self._start(session, lane)
                return {"ok": True}
        return self.stop(session)

    def unqueue(self, session: str, item: int) -> dict[str, Any]:
        lane = self.lane(session)
        with self.lock:
            hit = next((i for i in lane.items if i.id == item), None)
            if hit is None or hit.delivered:
                raise DesktopError("这条已经发出去了")
            lane.items.remove(hit)
            lane.seq += 1
            if not lane.items:
                lane.held = False
            return {"item": {"id": hit.id, "text": hit.text, "files": [{} for _ in hit.images]}}

    def stop(self, session: str) -> dict[str, Any]:
        s, lane = self.get(session), self.lane(session)
        with self.lock:
            proc = lane.proc
            if proc is not None:
                lane.stopped = True
        if proc is None:
            if s["cliSessionId"] in self.busy():
                raise DesktopError("这一轮是在电脑上发起的，只能在电脑上停；排队的消息会在它答完后发出")
            raise DesktopError("现在没有正在运行的回答")
        threading.Thread(target=self._kill, args=(proc,), daemon=True).start()
        return {"ok": True}

    def file(self, session: str, offset: int, index: int) -> dict[str, Any]:
        path = self._path(self.get(session))
        with path.open("rb") as f:
            if offset > 0:
                f.seek(offset - 1)
                if f.read(1) != b"\n":
                    raise DesktopError("没有这张图片", 404)
            raw = f.readline()
        try:
            row = json.loads(raw)
            content = row["attachment"]["prompt"] if row.get("type") == "attachment" else row["message"]["content"]
            src = _images(content)[index]["source"]
            if src.get("type") != "base64":
                raise KeyError("source")
            return {"mime": str(src["media_type"]), "data": src["data"]}
        except (ValueError, KeyError, IndexError, TypeError):
            raise DesktopError("没有这张图片", 404) from None

    # ---------------- running ----------------

    def cwd_of(self, s: dict[str, Any]) -> str | None:
        """The directory whose project folder holds the transcript: `--resume` only finds the session from there."""
        path = self.transcript(s["cliSessionId"])
        for cwd in (s.get("cwd"), s.get("originCwd")):
            if path and cwd and re.sub(r"[^a-zA-Z0-9]", "-", cwd) == path.parent.name and os.path.isdir(cwd):
                return str(cwd)
        return None

    @staticmethod
    def environment() -> dict[str, str]:
        """The user's own environment: none of the worker's settings or credentials, so the turn runs on the same
        sign-in as the app."""
        return {k: v for k, v in os.environ.items()
                if k != "CLAUDECODE" and not k.startswith(("CLAUDE_BRIDGE_", "CLAUDE_CODE_", "ANTHROPIC_"))}

    def command(self, s: dict[str, Any], item: Item) -> list[str]:
        cmd = [self.claude_bin, "-p", "--resume", s["cliSessionId"], "--output-format", "stream-json", "--verbose",
               "--include-partial-messages"]
        if item.images:
            cmd += ["--input-format", "stream-json"]
        chosen = self.choice(s)
        model = item.model or chosen["model"]
        if MODEL_ID.fullmatch(model):
            cmd += ["--model", model]
        effort = item.effort or chosen["effort"]
        if effort in EFFORTS:
            cmd += ["--effort", effort]
        if s.get("permissionMode") in PERMISSION_MODES:
            cmd += ["--permission-mode", s["permissionMode"]]
        return cmd

    def _start(self, sid: str, lane: Lane) -> None:
        if not lane.running and not lane.held and lane.items and not self.stopping:
            lane.running = True
            threading.Thread(target=self._drain, args=(sid, lane), name=f"desktop-{sid[:14]}", daemon=True).start()

    def _drain(self, sid: str, lane: Lane) -> None:
        """Send the lane's messages one by one, each once nothing else is answering in that session."""
        while True:
            with self.lock:
                if not lane.items or lane.held or self.stopping:
                    lane.running = False
                    lane.seq += 1
                    return
            try:
                with self.slots:
                    s = self._wait_idle(sid, lane)
                    if s is not None:
                        self._run(s, lane)
            except Exception as e:
                log.exception("desktop session %s failed", sid)
                self._fail(lane, str(e) if isinstance(e, DesktopError) else f"{type(e).__name__}: {e}", hold=True)

    def _wait_idle(self, sid: str, lane: Lane) -> dict[str, Any] | None:
        while not self.stopping:
            s = self.get(sid)
            if not lane.items:
                return None  # taken back while waiting
            if s["cliSessionId"] not in self.busy():
                return s
            time.sleep(0.5)
        return None

    def _fail(self, lane: Lane, message: str, *, hold: bool) -> None:
        with self.lock:
            lane.error = message
            lane.errors += 1
            lane.seq += 1
            if hold and lane.items:
                lane.items[0].delivered = False
                lane.held = True

    def _run(self, s: dict[str, Any], lane: Lane) -> None:
        path, cwd = self._path(s), self.cwd_of(s)
        if cwd is None:
            raise DesktopError("这个会话的工作目录已经不在了，没法继续")
        size0 = path.stat().st_size
        with self.lock:
            if not lane.items:
                return
            item = lane.items[0]
            proc = subprocess.Popen(self.command(s, item), cwd=cwd, env=self.environment(), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                                    errors="replace", start_new_session=True)
            item.delivered = True
            lane.proc, lane.stopped, lane.live, lane.live_done, lane.error = proc, False, "", False, ""
            lane.seq += 1
        log.info("desktop session %s: message sent (pid %s)", s["sessionId"], proc.pid)
        errors: list[str] = []

        def drain_stderr() -> None:
            for line in proc.stderr or ():
                errors.append(line.strip())
                del errors[:-20]
        reader = threading.Thread(target=drain_stderr, daemon=True)
        reader.start()
        result: dict[str, Any] | None = None
        try:
            try:
                assert proc.stdin is not None
                proc.stdin.write(stream_json_user_message(item.text, item.images) if item.images else item.text)
                proc.stdin.close()
            except OSError:
                pass  # it exited early: the return code and stderr say why
            assert proc.stdout is not None
            for ev in iter_stream(proc.stdout):
                self._follow(lane, item, ev)
                if ev.get("type") == "result":
                    result = ev
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            log.warning("desktop session %s: claude did not exit after its answer", s["sessionId"])
        finally:
            if proc.poll() is None:
                self._kill(proc)
            reader.join(timeout=5)
            with self.lock:
                lane.proc, lane.live, lane.live_done = None, "", False
                lane.seq += 1
                sent = item not in lane.items or self._landed(path, size0)
                if sent and item in lane.items:
                    lane.items.remove(item)
        if lane.stopped:
            if not sent:
                self._fail(lane, "停止时这条还没发出去", hold=True)
            return
        if proc.returncode or result is None or result.get("is_error"):
            why = str((result or {}).get("result") or "") or "\n".join(errors[-3:]) or f"claude 退出码 {proc.returncode}"
            self._fail(lane, why[:500], hold=not sent)

    @staticmethod
    def _landed(path: Path, size0: int) -> bool:
        """Did the message reach the transcript?"""
        return any(m["role"] == "user" for m in build_messages(read_lines(path, size0, path.stat().st_size), from_start=False))

    def _follow(self, lane: Lane, item: Item, ev: dict[str, Any]) -> None:
        if ev.get("parent_tool_use_id"):
            return  # a subagent's own stream
        kind = ev.get("type")
        with self.lock:
            if kind in ("stream_event", "assistant") and item in lane.items:
                lane.items.remove(item)  # it is answering: the prompt is in the transcript now
                lane.seq += 1
            if kind == "stream_event":
                e = ev.get("event") or {}
                if e.get("type") == "content_block_start" and (e.get("content_block") or {}).get("type") == "text":
                    lane.live, lane.live_done = "", False
                elif e.get("type") == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
                    lane.live += str(e["delta"].get("text") or "")
            elif kind == "assistant" and any(b.get("type") == "text" for b in _blocks((ev.get("message") or {}).get("content"))):
                lane.live_done = True

    @staticmethod
    def _kill(proc: subprocess.Popen[Any]) -> None:
        """Interrupt like Esc does (the transcript records it), then harder if it lingers."""
        for sig, grace in ((signal.SIGINT, 5.0), (signal.SIGTERM, 3.0), (signal.SIGKILL, 3.0)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            try:
                proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                continue

    def shutdown(self) -> None:
        self.stopping = True
        with self.lock:
            procs = [lane.proc for lane in self.lanes.values() if lane.proc is not None]
        for p in procs:
            self._kill(p)


class DesktopAgent:
    """Keeps one long poll open on the server's relay and answers each request on its own thread."""

    def __init__(self, client: Any, desktop: Desktop, owners: tuple[str, ...]) -> None:
        self.client = client
        self.desktop = desktop
        self.owners = tuple(str(o) for o in owners)
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="desktop-relay", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.desktop.shutdown()

    def _loop(self) -> None:
        backoff = 1.0
        while not self.desktop.stopping:
            try:
                for req in self.client.desktop_next(list(self.owners)):
                    threading.Thread(target=self.answer, args=(req,), daemon=True).start()
                backoff = 1.0
            except Exception as e:
                missing = getattr(e, "status", None) == 404  # an older server: ask again much later
                log.warning("desktop relay: %s", e)
                end = time.monotonic() + (600 if missing else backoff)
                while not self.desktop.stopping and time.monotonic() < end:
                    time.sleep(0.3)
                backoff = min(backoff * 2, 30)

    def answer(self, req: dict[str, Any]) -> None:
        out: dict[str, Any]
        if str(req.get("owner") or "") not in self.owners:
            out = {"ok": False, "status": 403, "error": "这个账户不能使用桌面端会话"}
        else:
            try:
                out = {"ok": True, "data": self.desktop.handle(str(req.get("op")), req.get("args") or {})}
            except DesktopError as e:
                out = {"ok": False, "status": e.status, "error": str(e)}
            except Exception as e:
                log.exception("desktop request %s failed", req.get("op"))
                out = {"ok": False, "status": 500, "error": f"helper 出错：{type(e).__name__}"}
        try:
            self.client.desktop_reply(str(req["id"]), out)
        except Exception as e:
            log.warning("desktop reply failed: %s", e)
