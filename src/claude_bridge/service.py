"""Business logic shared by the routers and by hosts embedding the bridge directly.

Everything here is synchronous; the SSE route calls `snapshot` through `run_in_threadpool`.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_bridge._version import REPO, __version__
from claude_bridge.backends import BackendLedger, currency_of, price_for, split_backend, turn_cost
from claude_bridge.broker import Broker
from claude_bridge.calibration import estimate_capacity
from claude_bridge.errors import BadRequest, ChatBusy, NotFound
from claude_bridge.heat import HeatWatch
from claude_bridge.models import AgentChatIn, ClientTool, JobEventsIn, JobFinishIn, TurnOptions
from claude_bridge.pricing import has_tokens, token_cost, usage_cost
from claude_bridge.principal import ANONYMOUS, Principal
from claude_bridge.store import EPHEMERAL_KEY_PREFIX, INFLIGHT, BridgeStore, auto_title, public_file, utc_text

log = logging.getLogger(__name__)

BACKEND_DENIED = "这个后端只对指定的管理员开放"
DEFAULT_SETTINGS: dict[str, Any] = {"model": "", "effort": "", "max_turns": 40, "auto_context": True, "compact_window": 0}
COMPACT_WINDOW_MIN = 50_000  # below this the CLI would compact almost every step


def check_compact_window(v: Any) -> int:
    n = int(v)
    if n and not COMPACT_WINDOW_MIN <= n <= 1_000_000:
        raise BadRequest(f"自动压缩阈值需为 0（默认）或 {COMPACT_WINDOW_MIN}..1000000 tokens")
    return n
HISTORY_MESSAGES, HISTORY_CHARS, HISTORY_MESSAGE_CHARS = 200, 60_000, 12_000
_ERROR_NOTE = re.compile(r"\n\n> ❌ .*\Z", re.S)  # finish() appends it to a failed answer
MODEL_FAMILIES = ("opus", "sonnet", "haiku", "fable")
PINNED_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-sonnet-5-6", "claude-sonnet-5-5", "claude-haiku-5-5",
                 "claude-fable-5-2", "claude-fable-5-1")
DEFAULT_EFFORTS = ["", "low", "medium", "high", "xhigh", "max"]
SESSION_JOB_KINDS = ("context", "compact")  # jobs that act on a thread's Claude session; the page shows their progress
# "usage": a finished turn (the CLI's result); "partial_usage": a cancelled / timed-out / failed one, read from its transcript
USAGE_EVENTS = ("usage", "partial_usage")
PROJECT_JOB_KIND = "project"  # create (git init / git clone) or delete a Code-mode project directory on the worker
PROJECT_SCOPE_PREFIX = "code:"  # a project's threads live in scope "code:<name>"
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CLONE_URL_RE = re.compile(r"^(https?://|ssh://|git@)[^\s]+$")
# the subscription's rolling windows as the CLI reports them (rate_limit_event / `/usage`)
LIMIT_WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}


def job_frame(job: dict[str, Any]) -> dict[str, Any]:
    return {k: job.get(k) for k in ("id", "kind", "status", "result", "error", "created_at", "started_at", "finished_at")}


def _fmt_tokens(n: Any) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "?"
    # same shape as the page's fmtTokens: 744k / 31.5k / 1.2M
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    return f"{n / 1000:.0f}k" if n >= 100_000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _default_thread(scope: str) -> str:
    return "main" if not scope else f"main-{scope}"


def latest_label(name: str) -> str:
    """Label for an alias that follows the CLI's newest model: "Opus 5.5 (1M context)" → "最新 Opus（5.5 · 1M）"."""
    m = re.match(r"^(\S+)\s*(.*?)\s*(?:\((\S+) context\))?$", (name or "").strip())
    if not m:
        return f"最新 {name}"
    family, version, ctx = m.groups()
    detail = " · ".join(x for x in (version, ctx) if x)
    return f"最新 {family}（{detail}）" if detail else f"最新 {family}"


def sniff_image(data: bytes) -> tuple[str, str] | None:
    """(mime, extension) from the file header; the client's Content-Type is not trusted. Raster only — no SVG."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


MAX_CONCURRENCY = 8  # jobs one worker runs at the same time, at most (the admin setting)


@dataclass
class BridgeConfig:
    # None = any scope string; a tuple = those; a callable (scope, owner) -> bool decides (e.g. "code:<project>")
    scopes: tuple[str, ...] | Callable[[str, str], bool] | None = None
    default_thread: Callable[[str], str] = _default_thread
    default_settings: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    model_choices: list[dict[str, str]] = field(default_factory=lambda: [{"id": "", "label": "默认"}])
    model_aliases: dict[str, str] = field(default_factory=dict)
    effort_choices: list[str] = field(default_factory=lambda: list(DEFAULT_EFFORTS))
    max_text_len: int = 100_000
    new_thread_notice: str = ""
    online_seconds: int = 90
    stale_seconds: int = 120
    heartbeat_seconds: float = 15.0
    messages_limit: int = 200
    messages_page: int = 20  # a thread opens on its newest N messages; older ones load as the page scrolls up
    on_thread_deleted: Callable[[str], None] | None = None
    on_chat_started: Callable[[dict[str, Any]], None] | None = None
    # image uploads: None disables them. 7 MB raw ≈ the API's 10 MB-per-image limit once base64-encoded.
    files_dir: Path | str | None = None
    max_file_bytes: int = 7 * 1024 * 1024
    max_files_per_message: int = 10
    orphan_seconds: int = 86400  # uploads never sent are removed after this long
    ephemeral_seconds: int = 3600  # one-off (`ephemeral`) threads are deleted this long after their last activity
    # called before a chat / compact is queued; raise QuotaExceeded (or any BridgeError) to refuse it
    check_quota: Callable[[Principal], None] | None = None
    # an admin-set "100% of window ≈ $X" (window name → USD or None); without one the calibrated estimate is used
    cap_override: Callable[[str], float | None] | None = None
    # owner → None (admin: sees the whole account) or their own view: {five_hour/seven_day: rate_limit-shaped and
    # scaled so 1.0 = what they were given, "blocked": why they must stop now, "week_open_pct": weekly allowance}
    quota_view: Callable[[str], dict[str, Any] | None] | None = None
    # owner → why their running turn must stop now (None = carry on); checked while a Claude turn streams
    quota_block: Callable[[str], str | None] | None = None
    # owner → their 5h allowance in list-price USD for the spend-rate watch (None: an admin, never watched)
    quota_allowance: Callable[[str], float | None] | None = None
    notify: Callable[[str, str], None] | None = None  # (title, body) → the admin's phone
    owner_name: Callable[[str], str] | None = None  # owner → a name for notifications
    # a deployment's own extension (see plugins.py): may adjust a turn's settings and how events are presented
    plugin: Any = None
    # owner → whether their jobs run confined to their own sandboxed space on the worker (sandbox.py)
    sandboxed: Callable[[str], bool] | None = None
    projects: bool = False  # Code-mode projects (GET/POST/DELETE /projects); needs a worker that handles "project" jobs
    client_tools_enabled: bool = False


class BridgeService:
    def __init__(self, store: BridgeStore, broker: Broker, config: BridgeConfig | None = None) -> None:
        self.store = store
        self.broker = broker
        self.config = config or BridgeConfig()
        self.store.init_client_tools()
        self.backend_ledger = BackendLedger(store)
        self.reprice_ledger()
        self._quota_checked: dict[int, float] = {}
        self._quota_stopped: dict[int, str] = {}  # job → why it was stopped for quota (becomes the job's error)
        cfg = self.config
        self.heat = HeatWatch(store, allowance=lambda o: cfg.quota_allowance(o) if cfg.quota_allowance else None,
                              notify=lambda t, b: cfg.notify(t, b) if cfg.notify else None,
                              name_of=lambda o: cfg.owner_name(o) if cfg.owner_name else o)
        self.backfill_util_samples()
        self._capacity_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}

    # ---------------- publish ----------------

    QUOTA_RECHECK = 15  # seconds between quota checks of one running turn

    def _owner_view(self, owner: str) -> dict[str, Any] | None:
        return self.config.quota_view(owner) if self.config.quota_view and owner else None

    def _rate_data(self, view: dict[str, Any] | None, data: Any) -> Any:
        """A rate_limit event as this owner may see it: the account's raw windows, or their own scaled ones."""
        if view is None:
            return data
        return {name: view[name] for name in LIMIT_WINDOWS if name in view}

    def _hook(self, name: str) -> Callable[..., Any] | None:
        fn = getattr(self.config.plugin, name, None)
        return fn if callable(fn) else None

    def view_events(self, owner: str, msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Events as their owner receives them (rate_limit windows per `quota_view`; the plugin's `event_view`)."""
        view = self._owner_view(owner)
        hook = self._hook("event_view")
        for m in msgs:
            for ev in m.get("events") or []:
                if ev.get("type") == "rate_limit" and view is not None:
                    ev["data"] = self._rate_data(view, ev.get("data"))
                elif hook:
                    ev["data"] = hook(owner, m.get("id"), ev.get("type") or "", ev.get("data"))
        return msgs

    def _sandboxed(self, owner: str) -> bool:
        return bool(owner and self.config.sandboxed and self.config.sandboxed(owner))

    def is_hot(self, owner: str) -> bool:
        """Whether the spend-rate watch currently flags this owner (re-evaluated now)."""
        if not owner:
            return False
        self.heat.check(owner, self.store.running_count(owner), force=True)
        return self.heat.is_hot(owner)

    # ---------------- emergency stop ----------------

    def emergency(self) -> bool:
        return self.store.get_meta("quota_emergency") == "1"

    def set_emergency(self, on: bool) -> dict[str, Any]:
        """The admin's emergency stop: every ordinary user is held ("额度已满") and their turns stop now."""
        self.store.set_meta("quota_emergency", "1" if on else None)
        stopped = 0
        if on and self.config.quota_block:
            for job in self.store.open_jobs("chat"):
                owner = str(job["payload"].get("owner") or "")
                if split_backend(job["payload"].get("scope") or "")[1] or not owner:
                    continue
                reason = self.config.quota_block(owner)
                if reason and self._stop_for_quota(job, owner, reason):
                    stopped += 1
        return {"emergency": on, "stopped": stopped}

    def _stop_for_quota(self, job: dict[str, Any], owner: str, reason: str) -> bool:
        msg = self.store.message_by_job(job["id"])
        if not msg or msg["status"] not in INFLIGHT:
            return False
        self._quota_stopped[job["id"]] = reason
        outcome = self.cancel(msg["id"], (self.store.get_thread(msg["thread"]) or {}).get("owner") or "")
        if outcome.get("status") in ("cancelled", "cancelling"):
            rev = self.store.append_content(msg["id"], f"\n\n> ⛔ {reason}")
            self._pub(msg["thread"], "delta", {"message_id": msg["id"], "text": f"\n\n> ⛔ {reason}", "rev": rev})
            if outcome["status"] == "cancelled":
                self._quota_stopped.pop(job["id"], None)
            return True
        return False

    def _quota_stop(self, job: dict[str, Any], owner: str) -> str | None:
        """While an ordinary user's Claude turn runs: the reason to stop it now that their allowance is used up."""
        if not self.config.quota_block or not owner or job["kind"] != "chat" \
                or split_backend(job["payload"].get("scope") or "")[1]:
            return None
        now = time.monotonic()
        if now - self._quota_checked.get(job["id"], 0.0) < self.QUOTA_RECHECK:
            return None
        if len(self._quota_checked) > 500:
            self._quota_checked.clear()
        self._quota_checked[job["id"]] = now
        reason = self.config.quota_block(owner)
        if reason:
            self.heat.alert(f"stop:{owner}", "已停止任务", f"{self.heat.name_of(owner)} 正在跑的一轮因「{reason}」已停止。")
        return reason

    def _pub(self, thread: str, type: str, data: dict[str, Any], id: int | None = None) -> None:
        self.broker.publish(thread, {"type": type, "data": data, "id": id})

    def _pub_status(self, msg_id: int, thread: str, status: str, rev: int) -> None:
        self._pub(thread, "status", {"message_id": msg_id, "status": status, "rev": rev})

    def _pub_done(self, msg_id: int, thread: str, status: str, job: dict[str, Any] | None) -> None:
        j = None
        if job:
            j = {k: job.get(k) for k in ("id", "status", "result", "error")}
            hook = self._hook("event_view")
            if hook and j.get("result"):
                try:
                    r = json.loads(j["result"])
                except json.JSONDecodeError:
                    r = None
                if isinstance(r, dict):
                    owner = (self.store.get_thread(thread) or {}).get("owner") or ""
                    j["result"] = json.dumps(hook(owner, msg_id, "result", r), ensure_ascii=False)
        self._pub(thread, "done", {"message_id": msg_id, "status": status, "job": j})

    # ---------------- threads ----------------

    def _check_scope(self, scope: str, owner: str = "") -> None:
        base, backend = split_backend(scope)
        if backend:
            self.check_backend(backend, owner)
            if base.startswith(PROJECT_SCOPE_PREFIX) and self.backend_local(backend):
                if not self.project_ready(owner, base[len(PROJECT_SCOPE_PREFIX):], backend):
                    raise BadRequest("项目不存在或还没准备好")
                return
        scope = base
        allowed = self.config.scopes
        if allowed is None:
            return
        ok = allowed(scope, owner) if callable(allowed) else scope in allowed
        if not ok:
            raise BadRequest(f"未知 scope {scope!r}" if not scope.startswith(PROJECT_SCOPE_PREFIX) else "项目不存在或还没准备好")

    @staticmethod
    def meta_key(owner: str, key: str) -> str:
        """Per-owner meta keys (current thread, settings); the shared namespace keeps the historical names."""
        return f"u{owner}:{key}" if owner else key

    def own_thread(self, thread_id: str, owner: str = "") -> dict[str, Any]:
        """The thread if it belongs to `owner`; someone else's thread is indistinguishable from a missing one."""
        th = self.store.get_thread(thread_id)
        if not th or (th.get("owner") or "") != owner:
            raise NotFound("没有这个对话")
        return th

    def current_thread(self, scope: str = "", owner: str = "") -> str:
        self._check_scope(scope, owner)
        key = self.meta_key(owner, f"current_thread:{scope}")
        cur = self.store.get_meta(key)
        if cur:
            th = self.store.get_thread(cur)
            if th and (th.get("owner") or "") == owner:
                return cur
        tid = self.config.default_thread(scope) + (f"-u{owner}" if owner else "")
        if not self.store.get_thread(tid):
            self.store.create_thread(tid, scope=scope, owner=owner)
        self.store.set_meta(key, tid)
        return tid

    def assistant_name(self, scope: str) -> str:
        """Who answers in this scope: the backend's label (the model is the provider's), else Claude."""
        backend = split_backend(scope or "")[1]
        return ((self.backend_info(backend) or {}).get("label") or backend) if backend else "Claude"

    def _thread_assistant(self, thread_id: str) -> str:
        return self.assistant_name((self.store.get_thread(thread_id) or {}).get("scope") or "")

    def new_thread(self, scope: str = "", key: str = "", title: str = "", *, select: bool = True, owner: str = "") -> str:
        self._check_scope(scope, owner)
        tid = uuid.uuid4().hex[:12]
        self.store.create_thread(tid, scope=scope, key=key, title=title, owner=owner)
        if self.config.new_thread_notice:
            self.store.add_message(tid, "system", self.config.new_thread_notice.replace("Claude", self.assistant_name(scope)))
        if select:
            self.store.set_meta(self.meta_key(owner, f"current_thread:{scope}"), tid)
        return tid

    def find_thread(self, scope: str, key: str, owner: str = "") -> str | None:
        return self.store.find_thread(scope, key, owner)

    def select_thread(self, scope: str, thread_id: str, owner: str = "") -> None:
        self._check_scope(scope, owner)
        self.own_thread(thread_id, owner)
        self.store.set_meta(self.meta_key(owner, f"current_thread:{scope}"), thread_id)

    def patch_thread(
        self, thread_id: str, *, title: str | None = None, pinned: bool | None = None, owner: str = ""
    ) -> None:
        th = self.own_thread(thread_id, owner)
        self.store.update_thread(thread_id, title=title, pinned=pinned)
        th = self.store.get_thread(thread_id) or th
        self._pub(thread_id, "thread", {"id": thread_id, "title": th["title"], "pinned": th["pinned"]})

    def purge_ephemeral(self) -> int:
        """Delete one-off threads idle for `ephemeral_seconds` (nothing pending or streaming in them)."""
        n = 0
        for tid in self.store.idle_threads_with_key_prefix(EPHEMERAL_KEY_PREFIX, self.config.ephemeral_seconds):
            self.store.delete_thread(tid)
            self._unlink(self.store.delete_thread_files(tid))
            n += 1
        return n

    def delete_thread(self, thread_id: str, scope: str | None = None, owner: str = "") -> dict[str, Any]:
        th = self.own_thread(thread_id, owner)
        sc = th["scope"] if scope is None else scope
        n = self.store.delete_thread(thread_id)
        self._unlink(self.store.delete_thread_files(thread_id))
        key = self.meta_key(owner, f"current_thread:{sc}")
        current = self.store.get_meta(key)
        if current == thread_id:
            rest = self.store.threads(sc, owner)
            current = rest[0]["id"] if rest else None
            self.store.set_meta(key, current)
        self.store.set_meta(f"context:{thread_id}", None)
        if self.config.on_thread_deleted:
            self.config.on_thread_deleted(thread_id)
        return {"deleted": n, "current": current}

    # ---------------- session context (/context, /compact) ----------------

    def thread_context(self, thread_id: str) -> dict[str, Any] | None:
        raw = self.store.get_meta(f"context:{thread_id}")
        if not raw:
            return None
        try:
            ctx = json.loads(raw)
        except json.JSONDecodeError:
            return None
        hook = self._hook("context_view")
        return hook(thread_id, ctx) if hook and isinstance(ctx, dict) else ctx

    def _save_context(self, thread_id: str, report: dict[str, Any]) -> None:
        data = {**report, "at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}
        self.store.set_meta(f"context:{thread_id}", json.dumps(data, ensure_ascii=False))
        self._pub(thread_id, "context", {"thread": thread_id, "context": data})

    def request_session_job(self, thread_id: str, kind: str, principal: Principal = ANONYMOUS) -> dict[str, Any]:
        """Queue a `/context` refresh or a `/compact` on the thread's Claude session; the worker does the rest."""
        th = self.own_thread(thread_id, principal.owner)
        if not th.get("session_id"):
            raise BadRequest("这个对话还没有会话记录，先发一条消息")
        if kind == "compact" and self.store.inflight(thread_id):
            raise ChatBusy("回答中不能压缩")
        existing = next((j for j in self.store.active_jobs(thread_id, (kind,))), None)
        if existing:  # a second click while one is queued / running just reports the same job
            return {"job_id": existing["id"], "thread": thread_id, "agent_online": self.agent_online(), "job": job_frame(existing)}
        backend = split_backend(th.get("scope") or "")[1]
        if backend:
            self.check_backend(backend, principal.owner, principal)
            if kind == "compact":
                self.check_backend_ready(backend)
        elif kind == "compact" and self.config.check_quota:  # /context is local and free; /compact asks the model
            self.config.check_quota(principal)
        payload = {"thread": thread_id, "session_id": th["session_id"],
                   "settings": self.settings(principal.owner, th.get("scope") or ""),
                   "scope": th.get("scope") or "", "owner": principal.owner,
                   **({"sandbox": True} if self._sandboxed(principal.owner) else {})}
        jid = self.store.enqueue_job(kind, payload)
        job = self.store.get_job(jid) or {"id": jid, "kind": kind, "status": "queued"}
        self._pub(thread_id, "job", job_frame(job))
        return {"job_id": jid, "thread": thread_id, "agent_online": self.agent_online(), "job": job_frame(job)}

    # ---------------- chat ----------------

    def start_chat(
        self,
        text: str,
        *,
        thread_id: str | None = None,
        scope: str = "",
        key: str = "",
        new_thread: bool = False,
        extra_payload: dict[str, Any] | None = None,
        files: list[str] | None = None,
        principal: Principal = ANONYMOUS,
        options: TurnOptions | None = None,
        client_tools: list[ClientTool] | None = None,
        client_environment: dict[str, str] | None = None,
        ephemeral: bool = False,
        queue: bool = False,
    ) -> dict[str, Any]:
        """`queue`: if the thread is still answering, hold the message instead of refusing it — the running turn
        reads it at its next step (a worker that supports it), otherwise it opens the next turn."""
        owner = principal.owner
        if ephemeral and thread_id:
            raise BadRequest("一次性消息不能发到已有对话")
        if client_tools:
            from claude_bridge.client_tools import validate_tools
            if not self.config.client_tools_enabled:
                raise BadRequest('client tools are not enabled by this host')
            validate_tools([tool.model_dump() for tool in client_tools])
            if len(json.dumps(client_environment or {},ensure_ascii=False).encode()) > 16000:
                raise BadRequest('client environment is too large')
        # a backend thread ("…@deepseek") has its own settings and model menu
        turn_scope = ((self.store.get_thread(thread_id) or {}).get("scope") or "") if thread_id else scope
        backend = split_backend(turn_scope)[1]
        if backend:
            self.check_backend(backend, owner, principal)
            self.check_backend_ready(backend)
        turn_settings = self.settings(owner, turn_scope)
        if options is not None:
            patch = options.model_dump(exclude_none=True)
            if 'effort' in patch:
                patch['effort'] = patch['effort'].strip().lower()
                if patch['effort'] and patch['effort'] not in self.config.effort_choices:
                    raise BadRequest('unsupported effort')
            if 'compact_window' in patch:
                patch['compact_window'] = check_compact_window(patch['compact_window'])
            if 'model' in patch:
                patch['model'] = self._backend_model(backend, patch['model']) if backend else \
                    self.config.model_aliases.get(patch['model'].strip(),patch['model'].strip())
            turn_settings.update(patch)
        text = (text or "").strip()
        file_ids = list(dict.fromkeys(files or []))
        if not text and not file_ids:
            raise BadRequest("消息不能为空")
        if len(text) > self.config.max_text_len:
            raise BadRequest(f"消息 {len(text)} 字，超过 {self.config.max_text_len} 字上限")
        self._check_files(file_ids, owner)
        if thread_id:
            self.own_thread(thread_id, owner)
        if self.config.check_quota and not backend:  # a backend is paid per API call, not from the Claude quota
            self.config.check_quota(principal)
        self.purge_ephemeral()
        if thread_id:
            tid = thread_id
        elif ephemeral:
            # hidden from the thread list (key prefix), never becomes the scope's current thread
            self._check_scope(scope, owner)
            tid = uuid.uuid4().hex[:12]
            self.store.create_thread(tid, scope=scope, key=f"{EPHEMERAL_KEY_PREFIX}{secrets.token_hex(6)}", owner=owner)
            extra_payload = {**(extra_payload or {}), "ephemeral": True}
        elif key:
            self._check_scope(scope, owner)
            tid = self.store.find_thread(scope, key, owner) or self.new_thread(scope, key, select=False, owner=owner)
        elif new_thread:
            tid = self.new_thread(scope, owner=owner)
        else:
            tid = self.current_thread(scope, owner)

        self.requeue_stale()
        if self.store.inflight(tid):
            if not queue or client_tools or ephemeral:
                raise ChatBusy("上一条还在回答中")
            item = self.store.queue_add(tid, owner, text, [public_file(self.store.get_file(f) or {"id": f}) for f in file_ids])
            self._pub_queue(tid)
            return {"queued": item["id"], "thread": tid, "agent_online": self.agent_online()}

        th = self.store.get_thread(tid) or {}
        title = auto_title(text) or "图片"
        titled = not th.get("title")
        with self.store.transaction():
            if titled:
                self.store.update_thread(tid, title=title)
            user_msgs, asst_msg, payload = self._open_turn(
                tid, th, owner, [(text, file_ids)], turn_settings, strict=True, extra_payload=extra_payload,
                client_tools=client_tools, client_environment=client_environment)

        for m in user_msgs:
            self._pub(tid, "message", m)
        self._pub(tid, "message", asst_msg)
        if titled:
            self._pub(tid, "thread", {"id": tid, "title": title, "pinned": bool(th.get("pinned"))})
        if self.config.on_chat_started:
            self.config.on_chat_started(payload)
        return {"message_id": asst_msg["id"], "job_id": asst_msg["job_id"], "thread": tid, "agent_online": self.agent_online()}

    def _open_turn(
        self, tid: str, th: dict[str, Any], owner: str, parts: list[tuple[str, list[str]]], turn_settings: dict[str, Any],
        *, strict: bool, extra_payload: dict[str, Any] | None = None, client_tools: list[ClientTool] | None = None,
        client_environment: dict[str, str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
        """User row(s) + a pending assistant row + its chat job; call inside a transaction.
        Several parts (queued messages) become several user rows answered by one turn."""
        user_msgs: list[dict[str, Any]] = []
        all_files: list[dict[str, Any]] = []
        for text, file_ids in parts:
            user_msg = self.store.add_message(tid, "user", text)
            attached = self.store.attach_files(user_msg["id"], tid, file_ids) if file_ids else []
            if strict and len(attached) != len(file_ids):  # raced with another send of the same upload
                raise BadRequest("图片已经发送过，请重新添加")
            user_msg["files"] = [public_file(f) for f in attached]
            all_files += user_msg["files"]
            user_msgs.append(user_msg)
        asst_msg = self.store.add_message(tid, "assistant", "", status="pending")
        hook = self._hook("turn_settings")
        if hook and owner and not split_backend(th.get("scope") or "")[1]:
            turn_settings = hook(owner, {**th, "id": tid}, dict(turn_settings), asst_msg["id"]) or turn_settings
        payload: dict[str, Any] = {
            "thread": tid,
            "message_id": asst_msg["id"],
            "text": "\n\n".join(t for t, _ in parts if t),
            "settings": turn_settings,
            "session_id": th.get("session_id"),
            # answered before but without a session now: the worker gives claude the conversation's text instead
            **({"recall": True} if not th.get("session_id") and self.store.has_answer(tid, asst_msg["id"]) else {}),
            "scope": th.get("scope") or "",
            "owner": owner,
            **({"sandbox": True} if self._sandboxed(owner) else {}),
            **({"files": all_files} if all_files else {}),
            **({'client_tools':[tool.model_dump() for tool in client_tools],
                'client_environment':client_environment or {}} if client_tools else {}),
            **(extra_payload or {}),
        }
        jid = self.store.enqueue_job("chat", payload)
        self.store.set_message_job(asst_msg["id"], jid)
        asst_msg["job_id"] = jid
        self.store.touch_thread(tid)
        return user_msgs, asst_msg, payload

    # ---------------- queue: messages sent while a turn is running ----------------

    def queue_items(self, thread: str) -> list[dict[str, Any]]:
        return [{**{k: q[k] for k in ("id", "text", "files", "urgent", "created_at")}, "delivered": bool(q["delivered"])}
                for q in self.store.queue(thread)]

    def _pub_queue(self, thread: str) -> None:
        self._pub(thread, "queue", {"thread": thread, "items": self.queue_items(thread)})

    def drain_queue(self, thread: str) -> dict[str, Any] | None:
        """Opens the next turn from everything queued (when the thread is idle)."""
        if self.store.inflight(thread):
            return None
        th = self.store.get_thread(thread)
        if not th:
            return None
        with self.store.transaction():
            items = self.store.queue_take(thread)
            if not items:
                return None
            owner = th.get("owner") or ""
            user_msgs, asst_msg, payload = self._open_turn(
                thread, th, owner, [(q["text"], [f["id"] for f in q["files"]]) for q in items],
                self.settings(owner, th.get("scope") or ""),
                strict=False)
        for m in user_msgs:
            self._pub(thread, "message", m)
        self._pub(thread, "message", asst_msg)
        self._pub_queue(thread)
        if self.config.on_chat_started:
            try:
                self.config.on_chat_started(payload)
            except Exception:
                log.exception("on_chat_started failed for a queued turn")
        return {"message_id": asst_msg["id"], "job_id": asst_msg["job_id"], "thread": thread}

    def remove_queued(self, thread: str, queue_id: int, owner: str = "") -> dict[str, Any]:
        self.own_thread(thread, owner)
        item = self.store.queue_remove(thread, queue_id)
        if not item:
            if any(q["id"] == queue_id for q in self.store.queue(thread)):
                raise BadRequest(f"已经交给 {self._thread_assistant(thread)} 了，撤不回来；可以点「立即发送」打断它")
            raise NotFound("这条已经发出去了")
        self._pub_queue(thread)
        return {"item": {k: item[k] for k in ("id", "text", "files")}}

    def send_queue_now(self, thread: str, owner: str = "") -> dict[str, Any]:
        """Stops the running turn (what it did so far stays) and answers the queued messages right away."""
        self.own_thread(thread, owner)
        if not self.store.queue(thread):
            return {"status": "empty"}
        self.store.queue_mark_urgent(thread)
        inflight = self.store.inflight(thread)
        if inflight and self.cancel(inflight["id"], owner).get("status") == "cancelling":
            self._pub_queue(thread)
            return {"status": "interrupting"}  # finish() of the cancelled job opens the turn
        started = self.drain_queue(thread)
        return {"status": "started" if started else "empty", **(started or {})}

    def job_history(self, job_id: int) -> list[dict[str, str]]:
        """Agent side: the text of the job's conversation before this turn, for a worker whose CLI session is gone.
        The newest messages win when it is long."""
        job = self.store.get_job(job_id)
        msg = self.store.message_by_job(job_id)
        if not job or not msg:
            raise NotFound("没有这个任务")
        rows = self.store.messages(msg["thread"], limit=HISTORY_MESSAGES, with_events=False, tail=True, before_id=msg["id"])
        while rows and rows[-1]["role"] == "user":  # this turn's own
            rows.pop()
        out: list[dict[str, str]] = []
        left = HISTORY_CHARS
        for m in reversed(rows):
            if m["role"] not in ("user", "assistant"):
                continue
            text = m["content"] or ""
            if m["status"] == "error":
                text = _ERROR_NOTE.sub("", text)
            text = text.strip()
            if m["files"]:
                text = f"[图片 {len(m['files'])} 张] {text}".strip()
            if not text:
                continue
            if len(text) > HISTORY_MESSAGE_CHARS:
                text = text[:HISTORY_MESSAGE_CHARS] + "…（后面略）"
            left -= len(text)
            if left < 0:
                break
            out.append({"role": m["role"], "text": text})
        return out[::-1]

    def claim_inbox(self, job_id: int) -> dict[str, Any]:
        """Agent side: queued messages for the running turn. The worker writes them to claude's input and reports
        a `user_note` {queue_id, at} event once claude has read them (at its next step); until then they stay in the
        queue, marked delivered, and 立即发送 can still interrupt for them."""
        job = self.store.get_job(job_id)
        if not job:
            raise NotFound("没有这个任务")
        self.store.touch_job(job_id)
        self.note_agent_alive()
        msg = self.store.message_by_job(job_id)
        if job["kind"] != "chat" or job["status"] != "running" or job["cancel_requested"] or not msg \
                or msg["status"] not in INFLIGHT:
            return {"items": []}
        items = self.store.queue_deliver(msg["thread"], job_id)
        if items:
            self._pub_queue(msg["thread"])
        return {"items": [{"id": q["id"], "text": q["text"], "files": q["files"]} for q in items]}

    def _consume_queued(self, job_id: int, thread: str, mid: int, data: dict[str, Any]) -> dict[str, Any] | None:
        """A `user_note` from the worker names a queue row; the stored event carries its text and images."""
        try:
            item = self.store.queue_consume(int(data.get("queue_id")), job_id)
        except (TypeError, ValueError):
            return None
        if not item:
            return None
        ids = [f["id"] for f in item["files"]]
        files = [public_file(f) for f in self.store.attach_files(mid, thread, ids)] if ids else []
        return {"text": item["text"], "files": files, "at": data.get("at") or 0}

    # ---------------- files ----------------

    @property
    def uploads_enabled(self) -> bool:
        return self.config.files_dir is not None

    def _files_dir(self) -> Path:
        if self.config.files_dir is None:
            raise NotFound("未开启图片上传")
        return Path(self.config.files_dir)

    def _unlink(self, names: list[str]) -> None:
        if not names or self.config.files_dir is None:
            return
        d = Path(self.config.files_dir)
        for name in names:
            try:
                (d / name).unlink(missing_ok=True)
            except OSError:
                log.warning("could not delete %s", d / name)

    def save_upload(self, data: bytes, name: str = "", owner: str = "") -> dict[str, Any]:
        d = self._files_dir()
        if not data:
            raise BadRequest("空文件")
        if len(data) > self.config.max_file_bytes:
            raise BadRequest(f"图片 {len(data) / 1048576:.1f} MB，超过 {self.config.max_file_bytes / 1048576:.0f} MB 上限", status=413)
        kind = sniff_image(data)
        if not kind:
            raise BadRequest("只支持 PNG / JPEG / GIF / WebP 图片", status=415)
        mime, ext = kind
        self._unlink(self.store.purge_orphans(self.config.orphan_seconds))
        fid = secrets.token_urlsafe(12)
        fname = f"{fid}.{ext}"
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{fname}.part"
        tmp.write_bytes(data)
        tmp.replace(d / fname)
        row = self.store.add_file(fid, name=(name or "")[:80], mime=mime, size=len(data), fname=fname, owner=owner)
        return public_file(row)

    def file_for_download(self, file_id: str, owner: str | None = None) -> tuple[Path, str]:
        """`owner=None` (the worker) may fetch any upload; a browser only its own."""
        d = self._files_dir()
        row = self.store.get_file(file_id)
        if row and owner is not None and (row.get("owner") or "") != owner:
            row = None
        path = d / row["fname"] if row else None
        if not row or not path.is_file():
            raise NotFound("图片不存在")
        return path, row["mime"]

    def _check_files(self, ids: list[str], owner: str = "") -> None:
        if not ids:
            return
        self._files_dir()
        if len(ids) > self.config.max_files_per_message:
            raise BadRequest(f"一条消息最多 {self.config.max_files_per_message} 张图")
        for fid in ids:
            row = self.store.get_file(fid)
            if not row or (row.get("owner") or "") != owner:
                raise BadRequest("图片不存在或已过期，请重新添加")
            if row["message_id"] is not None:
                raise BadRequest("图片已经发送过，请重新添加")

    def cancel(self, message_id: int, owner: str = "") -> dict[str, Any]:
        msg = self.store.get_message(message_id, with_events=False)
        th = self.store.get_thread(msg["thread"]) if msg else None
        if not msg or not th or (th.get("owner") or "") != owner:
            raise NotFound("没有这条消息")
        if msg["status"] not in INFLIGHT:
            return {"status": "noop"}
        thread = msg["thread"]
        job = self.store.get_job(msg["job_id"]) if msg.get("job_id") else None
        outcome = self.store.request_cancel(job["id"]) if job else "cancelled"
        if outcome == "cancelled":
            job = self.store.get_job(job["id"]) if job else None
            rev = self.store.set_status(message_id, "cancelled")
            self._pub_status(message_id, thread, "cancelled", rev)
            self._pub_done(message_id, thread, "cancelled", job)
            return {"status": "cancelled"}
        if outcome == "cancelling":
            ev = self.store.add_event(message_id, "status", {"phase": "cancel_requested"})
            self._pub(thread, "event", ev, id=ev["id"])
            return {"status": "cancelling"}
        # job already terminal but the message never got finished: repair it
        rev = self.store.set_status(message_id, "error", append="\n\n> ❌ 任务已结束但回答未收尾")
        self._pub_status(message_id, thread, "error", rev)
        self._pub_done(message_id, thread, "error", job)
        return {"status": "noop"}

    def snapshot(self, thread_id: str, after: int = 0, last_event_id: int = 0) -> dict[str, Any]:
        th = self.store.get_thread(thread_id)
        if not th:
            raise NotFound("没有这个对话")
        th["context"] = self.thread_context(thread_id)
        cursor = self.store.last_event_id()
        limit = self.config.messages_page if after == 0 else self.config.messages_limit
        msgs = self.view_events(th.get("owner") or "", self.store.messages(thread_id, after_id=after, limit=limit, tail=after == 0))
        inflight = self.store.inflight(thread_id)
        if inflight and last_event_id:
            for m in msgs:
                if m["id"] == inflight["id"]:
                    m["events"] = [e for e in m["events"] if e["id"] > last_event_id]
        return {
            "thread": th,
            "messages": msgs,
            "has_more": bool(msgs) and self.store.has_older(thread_id, msgs[0]["id"]),
            "inflight": inflight["id"] if inflight else None,
            "agent": self.agent_status(),
            "cursor": cursor,
            "jobs": [job_frame(j) for j in self.store.active_jobs(thread_id, SESSION_JOB_KINDS)],
            "queue": self.queue_items(thread_id),
        }

    # ---------------- settings / status ----------------

    def settings(self, owner: str = "", scope: str = "") -> dict[str, Any]:
        """Claude's settings, or a backend's own ones for a backend scope ("…@name"): its model is always one of
        the backend's models (the first by default)."""
        backend = split_backend(scope)[1]
        try:
            saved = json.loads(self.store.get_meta(self.meta_key(owner, self._settings_key(backend))) or "{}")
        except json.JSONDecodeError:
            saved = {}
        defaults = self.config.default_settings
        cur = {**defaults, **{k: v for k, v in saved.items() if k in defaults}}
        model = cur.get("model") or ""
        cur["model"] = self._backend_model(backend, model, strict=False) if backend else self.config.model_aliases.get(model, model)
        return cur

    @staticmethod
    def _settings_key(backend: str) -> str:
        return f"settings@{backend}" if backend else "settings"

    def save_settings(self, patch: dict[str, Any], owner: str = "", scope: str = "",
                      principal: Principal | None = None) -> dict[str, Any]:
        backend = split_backend(scope)[1]
        if backend:
            self.check_backend(backend, owner, principal)
        cur = self.settings(owner, scope)
        if "model" in patch and patch["model"] is not None:
            model = str(patch["model"]).strip()
            cur["model"] = self._backend_model(backend, model) if backend else model
        if "effort" in patch and patch["effort"] is not None:
            eff = str(patch["effort"]).strip().lower()
            if eff and eff not in self.config.effort_choices:
                raise BadRequest(f"effort 只能是 {[e for e in self.config.effort_choices if e]}")
            cur["effort"] = eff
        if "max_turns" in patch and patch["max_turns"] is not None:
            n = int(patch["max_turns"])
            if not 1 <= n <= 300:
                raise BadRequest("max_turns 需在 1..300")
            cur["max_turns"] = n
        if "auto_context" in patch and patch["auto_context"] is not None:
            cur["auto_context"] = bool(patch["auto_context"])
        if "compact_window" in patch and patch["compact_window"] is not None:
            cur["compact_window"] = check_compact_window(patch["compact_window"])
        self.store.set_meta(self.meta_key(owner, self._settings_key(backend)), json.dumps(cur, ensure_ascii=False))
        return self.settings(owner, scope)

    # ---------------- models (reported by the worker's CLI) ----------------

    def model_candidates(self) -> list[str]:
        """Pinned model ids the worker should validate against its local CLI: the host's list, else the current
        generation plus every version this CLI has offered (a newer one adds to the list, the older ones stay)."""
        own = [m["id"] for m in self.config.model_choices if m.get("id")]
        if own:
            return own
        rep = self.agent_models() or {}
        named = [re.fullmatch(r"([A-Z][a-z]+) (\d+)(?:\.(\d+))?", a["name"]) for a in rep.get("aliases") or []]
        ids = {"-".join(["claude", m[1].lower(), *filter(None, m.groups()[1:])]) for m in named if m}
        ids |= {p["id"] for p in rep.get("pinned") or []} | set(PINNED_MODELS)

        def order(i: str) -> tuple[int, list[int], str]:
            family = next((n for n, f in enumerate(MODEL_FAMILIES) if f"-{f}" in i), len(MODEL_FAMILIES))
            return family, [*(-int(n) for n in re.findall(r"\d+", i)), 1], i  # newest first; "5" after "5.6"
        return sorted(ids, key=order)

    def save_agent_models(self, report: dict[str, Any]) -> dict[str, Any]:
        def entries(key: str) -> list[dict[str, str]]:
            return [{"id": str(e["id"]), "name": str(e.get("name") or e["id"])} for e in report.get(key) or [] if e.get("id")]

        data = {"cli_version": report.get("cli_version") or "", "bridge_version": report.get("bridge_version") or "",
                "default_name": report.get("default_name") or "",
                "aliases": entries("aliases"), "pinned": entries("pinned"),
                "probed_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}
        self.store.set_meta("agent_models", json.dumps(data, ensure_ascii=False))
        return data

    def agent_models(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.store.get_meta("agent_models") or "null")
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) and (data.get("aliases") or data.get("pinned")) else None

    def model_choices(self, scope: str = "") -> list[dict[str, str]]:
        """The worker's report when there is one (aliases that follow the CLI's newest + pinned ids it recognised),
        else the host's static list. A backend scope gets that backend's models instead."""
        backend = split_backend(scope)[1]
        if backend:
            return [{"id": m["id"], "label": m.get("name") or m["id"], **({"context": m["context"]} if m.get("context") else {})}
                    for m in (self.backend_info(backend) or {}).get("models") or []]
        rep = self.agent_models()
        if not rep:
            return [dict(m) for m in self.config.model_choices]
        default = rep.get("default_name")
        out = [{"id": "", "label": f"默认（helper：{default}）" if default else "默认（helper 配置）"}]
        out += [{"id": a["id"], "label": latest_label(a["name"]), "group": "跟随 CLI 最新"} for a in rep["aliases"]]
        out += [{"id": p["id"], "label": p["name"], "group": "固定版本"} for p in rep["pinned"]]
        return out

    # ---------------- worker backends (other providers for chosen admins) ----------------

    def save_backends(self, report: dict[str, Any]) -> None:
        data = {"backends": report.get("backends") or [], "balances": report.get("balances") or {},
                "reported_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}
        self.store.set_meta("agent_backends", json.dumps(data, ensure_ascii=False))
        for b in data["backends"]:  # a backend switched currency (USD → CNY): its booked rows follow
            if isinstance(b, dict) and b.get("name"):
                self.backend_ledger.reprice(b["name"], b)

    def _backends_meta(self) -> dict[str, Any]:
        try:
            data = json.loads(self.store.get_meta("agent_backends") or "null")
        except json.JSONDecodeError:
            data = None
        return data if isinstance(data, dict) else {}

    # a backend's API key entered on the page (owners only): kept server-side, handed to the worker on its config
    # sync, never sent back to a browser. A key in the worker's own backends file wins over it.
    def _backend_keys(self) -> dict[str, str]:
        try:
            data = json.loads(self.store.get_meta("backend_keys") or "{}")
        except json.JSONDecodeError:
            data = {}
        return {str(k): str(v) for k, v in data.items() if v} if isinstance(data, dict) else {}

    def set_backend_key(self, name: str, owner: str, principal: Principal | None, key: str | None) -> dict[str, Any]:
        self.check_backend(name, owner, principal)
        key = (key or "").strip()
        if key and (len(key) > 300 or any(c.isspace() for c in key)):
            raise BadRequest("API key 格式不对")
        keys = self._backend_keys()
        if key:
            keys[name] = key
        else:
            keys.pop(name, None)
        self.store.set_meta("backend_keys", json.dumps(keys))
        return self.backend_key_status(name)

    def backend_usage_detail(self, name: str, owner: str, principal: Principal | None, days: int = 1,
                             as_model: str = "") -> dict[str, Any]:
        """A backend's own usage page: its prices, balance, lifetime spend and every booked row of the last `days`
        days (the page buckets them in the viewer's time zone). With `as_model`, each row also carries what it would
        have cost on that model (`sim_cost`): same tokens, same peak / off-peak, the provider's prices."""
        self.check_backend(name, owner, principal)
        info = self.backend_info(name) or {}
        days = max(1, min(int(days), 90))
        model_ids = [m.get("id") for m in info.get("models") or []]
        if as_model and as_model not in model_ids:
            raise BadRequest(f"{info.get('label') or name} 没有模型 {as_model}")
        rows = []
        for r in self.backend_ledger.rows(owner, name, utc_text(time.time() - days * 86400)):
            row = {"at": r["created_at"], "model": r["model"] or "", "job": r["job_id"], "peak": bool(r["peak"]),
                   "input": r["input_tokens"], "cache_read": r["cache_read_tokens"], "cache_write": r["cache_write_tokens"],
                   "output": r["output_tokens"], "cost": round(float(r["cost"] or 0), 6), "api_ms": r.get("api_ms") or 0}
            if as_model:
                usage = {"input_tokens": r["input_tokens"], "output_tokens": r["output_tokens"],
                         "cache_read_input_tokens": r["cache_read_tokens"], "cache_creation_input_tokens": r["cache_write_tokens"]}
                row["sim_cost"] = round(turn_cost(info, as_model, usage, None, peak=bool(r["peak"]))[0], 6)
            rows.append(row)
        prices = [{"model": m.get("id"), "name": m.get("name") or m.get("id"), "images": m.get("images", True),
                   "price": price_for(info.get("pricing") or {}, m.get("id"))} for m in info.get("models") or []]
        return {"name": name, "label": info.get("label") or name, "currency": currency_of(info), "peak": info.get("peak") or {},
                "local": bool(info.get("local")), "stats": self.backend_stats(name) if info.get("local") else None,
                "models": prices, "balance": (self._backends_meta().get("balances") or {}).get(name),
                "lifetime_cost": self.backend_ledger.lifetime(owner, name), "days": days, "as_model": as_model or None,
                "rows": rows}

    def backend_key_status(self, name: str) -> dict[str, Any]:
        """{"source": "page" | "worker" | None, "hint": last 4 chars of a page key}; the key itself never leaves."""
        key = self._backend_keys().get(name)
        if key:
            return {"source": "page", "hint": key[-4:]}
        return {"source": "worker" if (self.backend_info(name) or {}).get("has_key") else None, "hint": ""}

    def backend_info(self, name: str) -> dict[str, Any] | None:
        return next((b for b in self._backends_meta().get("backends") or [] if b.get("name") == name), None)

    def backend_allowed(self, name: str, owner: str) -> bool:
        info = self.backend_info(name)
        return bool(info and owner and owner in [str(o) for o in info.get("owners") or []])

    def check_backend(self, name: str, owner: str, principal: Principal | None = None) -> None:
        if not self.backend_allowed(name, owner) or (principal is not None and not principal.admin):
            raise BadRequest(BACKEND_DENIED)

    def check_backend_ready(self, name: str) -> None:
        if not self.backend_key_status(name)["source"]:
            label = (self.backend_info(name) or {}).get("label") or name
            raise BadRequest(f"还没有填写 {label} 的 API key：到「我的账户 › {label}」里填写")

    def _backend_model(self, backend: str, model: str, *, strict: bool = True) -> str:
        """A model of the backend: "" = its first; an unknown one is refused (`strict`) or replaced by the first."""
        ids = [m["id"] for m in (self.backend_info(backend) or {}).get("models") or []]
        model = (model or "").strip()
        if model in ids:
            return model
        if model and strict:
            raise BadRequest(f"这个后端没有模型 {model}")
        return ids[0] if ids else ""

    def backends_for(self, owner: str, admin: bool = True) -> list[dict[str, str]]:
        """The backends this account may switch to on the page (admins only)."""
        if not admin:
            return []
        return [{"name": b["name"], "label": b.get("label") or b["name"]}
                for b in self._backends_meta().get("backends") or [] if self.backend_allowed(b.get("name") or "", owner)]

    def backend_usage(self, owner: str) -> list[dict[str, Any]]:
        """Per allowed backend: its own API-priced use (24 h / 7 d / 30 d) and the provider's account balance."""
        meta = self._backends_meta()
        return [{**b, "currency": currency_of(self.backend_info(b["name"])), "usage": self.backend_ledger.totals(owner, b["name"]), "key": self.backend_key_status(b["name"]),
                 "balance": (meta.get("balances") or {}).get(b["name"]), "reported_at": meta.get("reported_at"),
                 "local": bool((self.backend_info(b["name"]) or {}).get("local")), "stats": self.backend_stats(b["name"])}
                for b in self.backends_for(owner)]

    def backend_stats(self, name: str) -> dict[str, Any] | None:
        """A local backend's machine state as of the worker's last config sync (memory, swap, loaded model)."""
        try:
            rep = json.loads(self.store.get_meta("agent_config") or "{}")
        except json.JSONDecodeError:
            return None
        st = ((rep.get("backend_stats") or {}) if isinstance(rep, dict) else {}).get(name)
        return st if isinstance(st, dict) else None

    def versions(self) -> dict[str, Any]:
        """claude-bridge on the server, and on the worker as of its last model report (None until it reports)."""
        try:
            rep = json.loads(self.store.get_meta("agent_models") or "null") or {}
        except json.JSONDecodeError:
            rep = {}
        return {"version": __version__, "repo": REPO, "helper_version": rep.get("bridge_version") or None}

    def models_info(self) -> dict[str, Any]:
        rep = self.agent_models()
        if not rep:
            return {"source": "static"}
        return {"source": "helper", "cli_version": rep.get("cli_version"), "probed_at": rep.get("probed_at")}

    def note_agent_alive(self) -> None:
        """The worker talked to us. While it runs a job it doesn't poll /jobs/next, but it still polls the job
        (cancel check, every few seconds) and posts its events, so those count too: a long turn is not "offline"."""
        self.store.set_meta("agent_heartbeat", repr(time.time()))

    def agent_online(self) -> bool:
        raw = self.store.get_meta("agent_heartbeat")
        try:
            return bool(raw) and time.time() - float(raw) < self.config.online_seconds
        except ValueError:
            return False

    def agent_status(self) -> dict[str, Any]:
        return {
            "online": self.agent_online(),
            "worker": self.store.get_meta("agent_worker"),
            "heartbeat": self.store.get_meta("agent_heartbeat"),
        }

    # ---------------- worker settings ----------------

    def worker_settings(self) -> dict[str, Any]:
        """What the admin set for the worker; None = the worker's own (env / command line) value."""
        try:
            saved = json.loads(self.store.get_meta("worker_settings") or "{}")
        except json.JSONDecodeError:
            saved = {}
        return {"concurrency": saved.get("concurrency")}

    def save_worker_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        cur = self.worker_settings()
        if "concurrency" in patch:
            n = patch["concurrency"]
            if n is not None and (not isinstance(n, int) or not 1 <= n <= MAX_CONCURRENCY):
                raise BadRequest(f"同时运行的任务数要在 1–{MAX_CONCURRENCY} 之间")
            cur["concurrency"] = n
        self.store.set_meta("worker_settings", json.dumps(cur))
        return cur

    def sync_worker(self, report: dict[str, Any]) -> dict[str, Any]:
        """The worker's periodic check-in: it says what it runs with, gets back what the admin set."""
        self.note_agent_alive()
        self.store.set_meta("agent_config", json.dumps({**report, "at": time.time()}))
        keys = self._backend_keys()
        return {**self.worker_settings(), **({"backend_keys": keys} if keys else {})}

    def worker_state(self) -> dict[str, Any]:
        try:
            seen = json.loads(self.store.get_meta("agent_config") or "null")
        except json.JSONDecodeError:
            seen = None
        return {**self.worker_settings(), "reported": seen}

    def status(self) -> dict[str, Any]:
        self.requeue_stale()
        return {
            **self.agent_status(),
            "queued": self.store.count_jobs("queued"),
            "running": self.store.count_jobs("running"),
            "bridge": self.versions(),
        }

    # ---------------- agent side ----------------

    def next_job(self, worker: str, kinds: list[str], wait: int) -> dict[str, Any] | None:
        deadline = time.time() + max(0, wait)
        self.requeue_stale()
        while True:
            self.note_agent_alive()
            self.store.set_meta("agent_worker", worker)
            job = self.store.claim_job(worker, kinds)
            remaining = deadline - time.time()
            if job and job["kind"] in SESSION_JOB_KINDS and job["payload"].get("thread"):
                self._pub(job["payload"]["thread"], "job", job_frame(job))  # queued → running
            if job or remaining <= 0:
                return job
            self.store.wait_for_job(min(1.0, remaining))

    def apply_events(self, job_id: int, body: JobEventsIn) -> dict[str, Any]:
        job = self.store.get_job(job_id)
        if not job:
            raise NotFound("没有这个任务")
        self.store.touch_job(job_id)
        self.note_agent_alive()
        stop = job["status"] != "running" or job["cancel_requested"]
        msg = self.store.message_by_job(job_id)
        if not msg:
            # the thread is gone (deleted mid-turn, e.g. a one-off call): still book what the turn spent to its owner
            owner = str(job["payload"].get("owner") or "")
            for e in body.events or []:
                if e.type in USAGE_EVENTS:
                    self._record_usage(owner, e.data, job_id=job_id, kind=job["kind"], scope=job["payload"].get("scope") or "")
            return {"ok": True, "cancel": stop}
        mid, thread = msg["id"], msg["thread"]
        owner = ((self.store.get_thread(thread) or {}).get("owner") or "")

        deltas = list(body.deltas or [])
        events = [(e.type, e.data) for e in (body.events or [])]
        if body.append:
            deltas.append(body.append)
        if not stop and (reason := self._quota_stop(job, owner)):
            # the allowance ran out mid-turn: say so in the answer and have the worker stop (as a cancel)
            self.store.request_cancel(job_id)
            self._quota_stopped[job_id] = reason
            deltas.append(f"\n\n> ⛔ {reason}")
            stop = True
        claude_turn = job["kind"] == "chat" and not split_backend(job["payload"].get("scope") or "")[1]
        live = [d for t, d in events if t == "live_usage"]
        events = [(t, d) for t, d in events if t != "live_usage"]  # bookkeeping only, never stored or shown
        if live and claude_turn and owner:
            parts = [m for m in (live[-1].get("by_model") or []) if isinstance(m, dict) and has_tokens(m)]
            self.heat.live_total(owner, job_id, sum(usage_cost(m.get("model"), m) for m in parts))
            if self._owner_view(owner) is not None:
                self.heat.check(owner, self.store.running_count(owner), force=True)  # once a minute per turn anyway
        view = self._owner_view(owner) if any(t == "rate_limit" for t, _ in events) else None
        hook = self._hook("event_view")
        if body.trace_append:
            events.append(("status", {"phase": "legacy_trace", "text": body.trace_append}))

        frames: list[tuple[str, dict[str, Any], int | None]] = []
        with self.store.transaction():
            if body.status in INFLIGHT and msg["status"] in INFLIGHT and body.status != msg["status"]:
                rev = self.store.set_status(mid, body.status)
                frames.append(("status", {"message_id": mid, "status": body.status, "rev": rev}, None))
            if body.content is not None:  # legacy full replace — nobody streams this way any more
                self.store._x(
                    "UPDATE bridge_messages SET content=?, rev=rev+1 WHERE id=?", (body.content, mid)
                )
                m2 = self.store.get_message(mid, with_events=False) or msg
                frames.append(("message", m2, None))
            elif deltas:
                text = "".join(deltas)
                rev = self.store.append_content(mid, text)
                frames.append(("delta", {"message_id": mid, "text": text, "rev": rev}, None))
            consumed = False
            for etype, data in events:
                if etype == "user_note" and "queue_id" in data:
                    data = self._consume_queued(job_id, thread, mid, data)
                    if data is None:
                        continue
                    consumed = True
                ev = self.store.add_event(mid, etype, data)
                if etype == "rate_limit" and view is not None:
                    ev = {**ev, "data": self._rate_data(view, ev.get("data"))}
                elif hook:
                    ev = {**ev, "data": hook(owner, mid, etype, ev.get("data"))}
                frames.append(("event", ev, ev["id"]))
                if etype in USAGE_EVENTS:
                    self._record_usage(owner, data, thread=thread, message_id=mid, job_id=job_id, kind=job["kind"],
                                       scope=job["payload"].get("scope") or "")
                elif etype == "rate_limit" and not split_backend(job["payload"].get("scope") or "")[1]:
                    # another provider's limits are not the Claude subscription's
                    self.note_rate_limit(data)
        for ftype, data, fid in frames:
            self._pub(thread, ftype, data, id=fid)
        if consumed:
            self._pub_queue(thread)
        return {"ok": True, "cancel": stop}

    def finish(self, job_id: int, body: JobFinishIn) -> None:
        job = self.store.get_job(job_id)
        if not job:
            raise NotFound("没有这个任务")
        status = "cancelled" if body.cancelled else ("done" if body.ok else "failed")
        frames: list[tuple[str, dict[str, Any], int | None]] = []
        msg_status = None
        quota = self._quota_stopped.pop(job_id, None)  # API callers get it as the error (→ 429)
        with self.store.transaction():
            self.store.finish_job(job_id, status, body.result, quota if status == "cancelled" and quota else body.error)
            job = self.store.get_job(job_id) or job
            if job["kind"] == PROJECT_JOB_KIND:
                self._finish_project_job(job, status, body)
                return
            msg = self.store.message_by_job(job_id)
            thread = job["payload"].get("thread") or (msg["thread"] if msg else None)
            if msg and msg["status"] in INFLIGHT:
                mid = msg["id"]
                if status == "cancelled":
                    msg_status = "cancelled"
                    rev = self.store.set_status(mid, "cancelled")
                elif status == "done":
                    msg_status = "done"
                    rev = self.store.set_status(mid, "done")
                else:
                    msg_status = "error"
                    err = body.error or "执行失败"
                    already = err.split("：")[-1][:60] in (msg.get("content") or "")
                    rev = self.store.set_status(mid, "error", append=None if already else f"\n\n> ❌ {err}")
                    ev = self.store.add_event(mid, "error", {"message": err, "kind": body.error_kind or "worker"})
                    frames.append(("event", ev, ev["id"]))
                frames.insert(0, ("status", {"message_id": mid, "status": msg_status, "rev": rev}, None))
            if thread:
                if body.reset_session:
                    self.store.update_thread(thread, session_id=None)
                elif body.session_id:
                    self.store.update_thread(thread, session_id=body.session_id)
                self.store.touch_thread(thread)
        if thread:
            for ftype, data, fid in frames:
                self._pub(thread, ftype, data, id=fid)
            if msg and msg_status:
                self._pub_done(msg["id"], thread, msg_status, job)
            if body.context and isinstance(body.context, dict) and body.context.get("used") is not None:
                self._save_context(thread, body.context)
            if job["kind"] in SESSION_JOB_KINDS:
                if job["kind"] == "compact" and status == "done":
                    self._note_compaction(thread, body.result)
                if job["kind"] == "compact":
                    self._record_compact_usage(thread, job_id, body.result)
                self._pub(thread, "job", job_frame(job))
            elif job["kind"] == "chat":
                # written to claude but never read (the turn ended first): back to waiting
                back = self.store.queue_undeliver(job_id)
                drained = None
                if status == "done" or (status == "cancelled" and any(q["urgent"] for q in self.store.queue(thread))):
                    drained = self.drain_queue(thread)
                if back and not drained:
                    self._pub_queue(thread)

    def _note_compaction(self, thread: str, result: str | None) -> None:
        """Leave a visible line in the conversation: the history Claude sees is now a summary."""
        try:
            meta = (json.loads(result or "{}") or {}).get("compact") or {}
        except json.JSONDecodeError:
            meta = {}
        size = f"：{_fmt_tokens(meta.get('pre_tokens'))} → {_fmt_tokens(meta.get('post_tokens'))}" if meta.get("pre_tokens") else ""
        msg = self.store.add_message(thread, "system", f"已压缩会话历史{size}。之后 {self._thread_assistant(thread)} 看到的是摘要，更早的细节可能记不清。")
        self._pub(thread, "message", msg)

    # ---------------- Code-mode projects ----------------

    def _projects_on(self) -> None:
        if not self.config.projects:
            raise NotFound("未开启项目")

    # A backend with `local_projects` (the worker's backends file sets projects_root) has its own projects: the
    # folders of that root on the worker's machine, reported on each config sync. Rows under "<owner>@<backend>"
    # only track the ones being created here until they show up in that listing.
    def backend_local(self, backend: str) -> bool:
        return bool(backend and (self.backend_info(backend) or {}).get("local_projects"))

    def _local_folders(self, backend: str) -> list[dict[str, Any]]:
        try:
            rep = json.loads(self.store.get_meta("agent_config") or "{}")
        except json.JSONDecodeError:
            rep = {}
        items = ((rep.get("backend_projects") or {}) if isinstance(rep, dict) else {}).get(backend) or []
        return [i for i in items if isinstance(i, dict) and PROJECT_NAME_RE.match(str(i.get("name") or ""))]

    def project_ready(self, owner: str, name: str, backend: str = "") -> bool:
        if self.backend_local(backend):
            if any(f["name"] == name for f in self._local_folders(backend)):
                return True
            p = self.store.get_project(f"{owner}@{backend}", name)
            return bool(p and p["status"] == "ready")
        p = self.store.get_project(owner, name)
        return bool(p and p["status"] == "ready")

    def projects(self, owner: str, backend: str = "", principal: Principal | None = None) -> list[dict[str, Any]]:
        self._projects_on()
        if backend:
            self.check_backend(backend, owner, principal)
        if not self.backend_local(backend):
            return self.store.projects(owner)
        use = self.store.scope_activity(owner, PROJECT_SCOPE_PREFIX, f"@{backend}")
        folders = self._local_folders(backend)
        names = {f["name"] for f in folders}
        out = [{"name": f["name"], "source": "", "status": "ready", "error": None, "local": True,
                "info": {"path": f.get("path"), "branch": f.get("branch") or "", "git": bool(f.get("git"))},
                "mtime": f.get("mtime"), **use.get(f["name"], {"threads": 0, "last_used": None})} for f in folders]
        pending = []
        for row in self.store.projects(f"{owner}@{backend}"):
            if row["name"] in names:
                self.store.delete_project_row(row["owner"], row["name"])  # the listing has it now
            else:
                pending.append({**row, "local": True})
        used = sorted((p for p in out if p["last_used"]), key=lambda p: p["last_used"], reverse=True)
        return pending + used + [p for p in out if not p["last_used"]]

    def create_project(self, owner: str, name: str = "", clone_url: str = "", backend: str = "",
                       principal: Principal | None = None) -> dict[str, Any]:
        """Queue `git init` (empty) or `git clone <url>` into the owner's space (or the backend's own folder);
        the page polls the row's status."""
        self._projects_on()
        if backend:
            self.check_backend(backend, owner, principal)
        local = self.backend_local(backend)
        url = (clone_url or "").strip()
        if url and not CLONE_URL_RE.match(url):
            raise BadRequest("只支持 https:// 、ssh:// 或 git@ 开头的仓库地址")
        name = (name or "").strip() or (re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]) if url else "")
        if not PROJECT_NAME_RE.match(name):
            raise BadRequest("项目名 1–64 位：字母、数字、. _ -，不能以符号开头")
        row_owner = f"{owner}@{backend}" if local else owner
        if local and any(f["name"] == name for f in self._local_folders(backend)):
            raise BadRequest("本机已有同名文件夹")
        old = self.store.get_project(row_owner, name)
        if old and old["status"] != "failed":
            raise BadRequest("已有同名项目")
        if old:
            self.store.delete_project_row(row_owner, name)
        self.store.add_project(row_owner, name, url)
        scope = PROJECT_SCOPE_PREFIX + name + (f"@{backend}" if local else "")
        jid = self.store.enqueue_job(PROJECT_JOB_KIND, {"action": "create", "owner": owner, "name": name, "clone_url": url,
                                                        "scope": scope, **({"row_owner": row_owner} if local else {})})
        self.store.update_project(row_owner, name, job_id=jid)
        return {"project": self.store.get_project(row_owner, name), "agent_online": self.agent_online()}

    def delete_project(self, owner: str, name: str, backend: str = "") -> dict[str, Any]:
        """Removes the project's conversations now and asks the worker to delete the directory."""
        self._projects_on()
        if self.backend_local(backend):
            raise BadRequest("这是你本机的文件夹，不在网页上删除")
        p = self.store.get_project(owner, name)
        if not p:
            raise NotFound("没有这个项目")
        scope = PROJECT_SCOPE_PREFIX + name
        for tid in self.store.threads_in_scope(owner, scope):
            if self.store.inflight(tid):
                raise ChatBusy("这个项目里还有回答没结束")
        for tid in self.store.threads_in_scope(owner, scope):
            self.store.delete_thread(tid)
            self._unlink(self.store.delete_thread_files(tid))
            self.store.set_meta(f"context:{tid}", None)
        self.store.set_meta(self.meta_key(owner, f"current_thread:{scope}"), None)
        if p["status"] == "failed":  # nothing was created on disk (or it was cleaned up): just drop the row
            self.store.delete_project_row(owner, name)
            return {"deleted": True}
        self.store.update_project(owner, name, status="deleting", error=None)
        jid = self.store.enqueue_job(PROJECT_JOB_KIND, {"action": "delete", "owner": owner, "name": name, "scope": scope})
        self.store.update_project(owner, name, job_id=jid)
        return {"deleted": False, "project": self.store.get_project(owner, name)}

    def _finish_project_job(self, job: dict[str, Any], status: str, body: JobFinishIn) -> None:
        p = job.get("payload") or {}
        owner, name = str(p.get("row_owner") or p.get("owner") or ""), str(p.get("name") or "")
        row = self.store.get_project(owner, name)
        if not row or row.get("job_id") != job["id"]:
            return  # superseded (deleted and re-created meanwhile)
        if p.get("action") == "delete":
            if status == "done":
                self.store.delete_project_row(owner, name)
            else:
                self.store.update_project(owner, name, status="failed", error=body.error or "删除失败")
            return
        if status == "done":
            try:
                info = json.loads(body.result or "{}") or {}
            except json.JSONDecodeError:
                info = {}
            self.store.update_project(owner, name, status="ready", error=None, info=info)
        else:
            self.store.update_project(owner, name, status="failed", error=body.error or ("已取消" if status == "cancelled" else "创建失败"))

    # ---------------- usage ledger / account limits ----------------

    @staticmethod
    def _ledger_tokens(usage: dict[str, Any]) -> dict[str, Any]:
        return {"input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                "cache_read_tokens": usage.get("cache_read_input_tokens"),
                "cache_write_tokens": usage.get("cache_creation_input_tokens")}

    def _record_usage(self, owner: str, data: dict[str, Any], *, scope: str = "", **kw: Any) -> None:
        # priced from this invocation's tokens; the CLI's total_cost_usd is cumulative on resumed sessions.
        # `by_model` (turns read back from the transcript) prices each model's share at its own rate.
        if not has_tokens(data):
            return
        backend = split_backend(scope)[1]
        if backend:  # the provider's own ledger at its API rates; never the Claude quota
            self.backend_ledger.add(owner, backend, self.backend_info(backend) or {}, data, **kw)
            return
        parts = [m for m in data.get("by_model") or [] if isinstance(m, dict) and has_tokens(m)]
        cost = sum(usage_cost(m.get("model"), m) for m in parts) if parts else usage_cost(data.get("model"), data)
        self.store.add_usage(owner, cost_usd=cost, model=data.get("model"), **self._ledger_tokens(data), **kw)
        self.heat.booked(owner, kw.get("job_id"), cost)

    @staticmethod
    def _compact_cost(meta: dict[str, Any]) -> tuple[float, dict[str, Any]]:
        usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
        if has_tokens(usage):
            return usage_cost(meta.get("model"), usage), usage
        # compacts booked before token counts were reported: the summary reads the context and writes ~post_tokens
        pre, post = meta.get("pre_tokens"), meta.get("post_tokens")
        return token_cost(meta.get("model"), cache_read=pre, output_tokens=post), {}

    def _record_compact_usage(self, thread: str, job_id: int, result: str | None) -> None:
        try:
            meta = (json.loads(result or "{}") or {}).get("compact") or {}
        except (json.JSONDecodeError, AttributeError):
            return
        if not isinstance(meta, dict):
            return
        th = self.store.get_thread(thread) or {}
        backend = split_backend(th.get("scope") or "")[1]
        if backend:
            usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
            self.backend_ledger.add(th.get("owner") or "", backend, self.backend_info(backend) or {},
                                    {**usage, "model": meta.get("model")}, thread=thread, job_id=job_id, kind="compact")
            return
        cost, usage = self._compact_cost(meta)
        if cost > 0:
            owner = th.get("owner") or ""
            self.store.add_usage(owner, cost_usd=cost, thread=thread, job_id=job_id, kind="compact",
                                 model=meta.get("model"), **self._ledger_tokens(usage))

    def reprice_ledger(self) -> int:
        """Once per database: re-price rows booked from total_cost_usd (cumulative on resumed sessions) from tokens."""
        if self.store.get_meta("usage_repriced") == "1":
            return 0
        n = kept = 0
        with self.store.transaction():
            for row in self.store.usage_rows_with_events():
                if row["kind"] == "compact":
                    job = self.store.get_job(row["job_id"]) if row["job_id"] else None
                    try:
                        meta = (json.loads((job or {}).get("result") or "{}") or {}).get("compact") or {}
                    except (json.JSONDecodeError, AttributeError):
                        meta = {}
                    cost, usage = self._compact_cost(meta if isinstance(meta, dict) else {})
                    self.store.set_usage_cost(row["id"], cost, **self._ledger_tokens(usage))
                    n += 1
                    continue
                try:
                    data = json.loads(row["usage"] or "{}")
                except json.JSONDecodeError:
                    data = {}
                if has_tokens(data):
                    self.store.set_usage_cost(row["id"], usage_cost(data.get("model") or row["model"], data),
                                              **self._ledger_tokens(data))
                    n += 1
                else:
                    kept += 1  # its thread (and so the usage event) was deleted: nothing to price from
            self.store.set_meta("usage_repriced", "1")
        if n or kept:
            log.info("re-priced %d usage rows from token counts; %d without a usage event kept as booked", n, kept)
        return n

    def _limits_raw(self) -> dict[str, Any]:
        try:
            data = json.loads(self.store.get_meta("account_limits") or "{}")
        except json.JSONDecodeError:
            data = {}
        return data if isinstance(data, dict) else {}

    def note_rate_limit(self, data: dict[str, Any]) -> None:
        """Remember the subscription's 5h / 7d utilization from a turn's rate_limit event (0..1, account-wide)."""
        cur = self._limits_raw()
        now = time.time()
        for name in LIMIT_WINDOWS:
            w = data.get(name)
            if isinstance(w, dict) and isinstance(w.get("utilization"), int | float):
                cur[name] = {"utilization": float(w["utilization"]), "resets_at": w.get("resets_at"), "at": now, "source": "turn"}
                self._sample(name, cur[name])
        self.store.set_meta("account_limits", json.dumps(cur))
        self._watch_account(cur)

    def save_usage_probe(self, report: dict[str, Any]) -> dict[str, Any]:
        """The worker's periodic zero-cost `claude /usage` (whole percent; also counts use outside the bridge)."""
        cur = self._limits_raw()
        now = time.time()
        for name in LIMIT_WINDOWS:
            pct = report.get(f"{name}_pct")
            if not isinstance(pct, int | float):
                continue
            prev = cur.get(name) or {}
            resets = report.get(f"{name}_resets_at") or prev.get("resets_at")
            if isinstance(resets, int | float) and resets < now:
                resets = None
            cur[name] = {"utilization": float(pct) / 100, "resets_at": resets, "at": now, "source": "probe"}
            self._sample(name, cur[name])
        self.store.set_meta("account_limits", json.dumps(cur))
        self._watch_account(cur)
        return self.account_limits()

    def _watch_account(self, cur: dict[str, Any]) -> None:
        w = cur.get("five_hour") or {}
        if isinstance(w.get("utilization"), int | float):
            self.heat.account_rise(self.store.util_samples("five_hour", time.time() - 900), float(w["utilization"]))

    def backfill_util_samples(self) -> int:
        """Once per database: turn the rate_limit events already stored into utilization samples."""
        if self.store.get_meta("util_samples_backfilled") == "1":
            return 0
        n = 0
        with self.store.transaction():
            for ev in self.store.events_of_type("rate_limit"):
                at = datetime.strptime(ev["created_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp()
                for name in LIMIT_WINDOWS:
                    w = ev["data"].get(name)
                    if isinstance(w, dict) and isinstance(w.get("utilization"), int | float):
                        self._sample(name, {"utilization": float(w["utilization"]), "resets_at": w.get("resets_at"),
                                            "at": at, "source": "turn"})
                        n += 1
            self.store.set_meta("util_samples_backfilled", "1")
        return n

    SAMPLE_EVERY = 900  # an unchanged reading is stored at most every 15 minutes

    def _sample(self, name: str, w: dict[str, Any]) -> None:
        resets = w.get("resets_at") if isinstance(w.get("resets_at"), int | float) else None
        last = self.store.last_util_sample(name)
        if last and last["utilization"] == w["utilization"] and last["resets_at"] == resets and w["at"] - last["at"] < self.SAMPLE_EVERY:
            return
        self.store.add_util_sample(name, w["utilization"], resets, w["source"], w["at"])

    def save_local_usage(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
        """The worker's per-minute totals from its machine's Claude Code transcripts (absolute, so re-sends are fine)."""
        self.store.upsert_local_usage(rows)
        self.store.prune_usage_history()
        self._capacity_cache.clear()
        return {"ok": True, "buckets": len(rows)}

    CALIBRATION_DAYS = 21
    CAPACITY_TTL = 120.0

    def capacity(self, name: str) -> dict[str, Any] | None:
        """Estimated list-price USD that 100% of window `name` holds (see calibration.py); cached briefly."""
        now = time.time()
        hit = self._capacity_cache.get(name)
        if hit and now - hit[0] < self.CAPACITY_TTL:
            return hit[1]
        span = LIMIT_WINDOWS[name]
        since = now - self.CALIBRATION_DAYS * 86400
        samples = self.store.util_samples(name, since)
        series = [(datetime.strptime(b, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC).timestamp(), c)
                  for b, c in self.store.local_usage_series(utc_text(since - span))]
        est = estimate_capacity(samples, series, span)
        self._capacity_cache[name] = (now, est)
        return est

    def effective_cap(self, name: str) -> float | None:
        """List-price USD that 100% of window `name` is: the admin's override, else the calibrated estimate."""
        manual = self.config.cap_override(name) if self.config.cap_override else None
        if manual:
            return float(manual)
        est = self.capacity(name)
        return est["cap_usd"] if est else None

    def thread_quota_pct(self, owner: str) -> dict[str, float]:
        """{thread: % of the weekly window} for everything each of the owner's threads has used so far."""
        cap = self.effective_cap("seven_day")
        if not cap:
            return {}
        view = self._owner_view(owner)
        scale = 1.0
        if view is not None:  # an ordinary user: % of their own weekly allowance, or nothing when unlimited
            if not view.get("week_open_pct"):
                return {}
            scale = 100 / view["week_open_pct"]
        return {t: round(c / cap * 100 * scale, 2) for t, c in self.store.usage_by_thread(owner).items()}

    def machine_usage_in_window(self, name: str) -> dict[str, float]:
        """{bridge, local}: the worker machine's use since the window started, from its transcripts."""
        tot = self.store.local_usage_totals(utc_text(self.account_limits()[name]["window_start"]))
        return {"bridge": tot.get("bridge", 0.0), "local": tot.get("local", 0.0)}

    def account_limits(self) -> dict[str, Any]:
        """{five_hour, seven_day}: utilization 0..1 (0 once the window has reset), resets_at, window_start (epoch)."""
        raw = self._limits_raw()
        now = time.time()
        out: dict[str, Any] = {}
        for name, span in LIMIT_WINDOWS.items():
            w = dict(raw.get(name) or {})
            resets = w.get("resets_at")
            live = isinstance(resets, int | float) and resets > now
            if isinstance(resets, int | float) and not live:
                w["utilization"] = 0.0  # the window rolled over since we last heard
            w["window_start"] = (resets - span) if live else now - span
            w["known"] = "utilization" in w
            out[name] = w
        return out

    def usage_in_window(self, name: str, owner: str | None = None) -> dict[str, dict[str, Any]]:
        """Ledger totals by owner since the start of the account's current 5h / 7d window."""
        start = self.account_limits()[name]["window_start"]
        return self.store.usage_totals(utc_text(start), owner)

    def requeue_stale(self) -> int:
        n = 0
        for job in self.store.stale_running(self.config.stale_seconds):
            self.store.finish_job(job["id"], "failed", None, "helper 心跳超时")
            if job["kind"] == PROJECT_JOB_KIND:
                self._finish_project_job(job, "failed", JobFinishIn(ok=False, error="helper 心跳超时"))
            if job["kind"] in SESSION_JOB_KINDS and job["payload"].get("thread"):
                self._pub(job["payload"]["thread"], "job", job_frame(self.store.get_job(job["id"]) or job))
            n += 1
        for msg in self.store.orphan_inflight():
            job = self.store.get_job(msg["job_id"])
            reason = (job or {}).get("error") or "任务已结束但回答未收尾"
            rev = self.store.set_status(msg["id"], "error", append=f"\n\n> ❌ {reason}")
            ev = self.store.add_event(msg["id"], "error", {"message": reason, "kind": "stale"})
            self._pub_status(msg["id"], msg["thread"], "error", rev)
            self._pub(msg["thread"], "event", ev, id=ev["id"])
            self._pub_done(msg["id"], msg["thread"], "error", job)
            n += 1
        return n

    def create_chat_from_agent(self, body: AgentChatIn) -> dict[str, Any]:
        return self.start_chat(
            body.text, scope=body.scope, key=body.key, new_thread=body.new_thread, extra_payload=body.payload
        )
