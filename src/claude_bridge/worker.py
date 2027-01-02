"""The machine-side worker: claims jobs, runs `claude -p`, streams results back, honours cancel.

Hosts customise behaviour through `WorkerConfig` (static knobs), `Hooks` (per-job callbacks) and
`handlers` (extra job kinds beyond the built-in `chat`).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import requests

from claude_bridge import sandbox
from claude_bridge._version import __version__
from claude_bridge.backends import NAME_RE as BACKEND_NAME_RE
from claude_bridge.backends import split_backend
from claude_bridge.client import BridgeClient, BridgeClientError
from claude_bridge.desktop import Desktop, DesktopAgent
from claude_bridge.local_usage import TranscriptScanner, session_usage
from claude_bridge.stream_json import (
    StreamState,
    describe_tool,
    iter_stream,
    parse_context_report,
    parse_usage_report,
    stream_json_user_message,
)

OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # `claude setup-token`
# `/usage` asks the account server: 7–12 s on an idle machine, past 30 s while long turns keep the machine busy
USAGE_PROBE_TIMEOUT = 90

log = logging.getLogger(__name__)

VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
SESSION_KINDS = ("context", "compact")  # built-in jobs that act on an existing Claude session
MAX_TURNS_CAP = 300  # the page allows up to this many tool rounds per message
PROJECT_KIND = "project"  # create (git init / git clone) or delete a Code-mode project directory
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def machine_memory() -> dict[str, Any]:
    """This machine's memory in bytes — total, swap used / total — and macOS's free percentage (which counts what it
    could reclaim). Empty where it can't be read; Linux from /proc/meminfo."""
    out: dict[str, Any] = {}
    try:
        if sys.platform == "darwin":
            # absolute paths: a launchd job's PATH has no /usr/sbin
            run = lambda *a: subprocess.run(a, capture_output=True, text=True, timeout=3).stdout  # noqa: E731
            out["mem_total"] = int(run("/usr/sbin/sysctl", "-n", "hw.memsize").strip() or 0)
            sw = dict(re.findall(r"(total|used) = ([\d.]+)M", run("/usr/sbin/sysctl", "-n", "vm.swapusage")))
            out["swap_total"], out["swap_used"] = (int(float(sw.get(k, 0)) * 1048576) for k in ("total", "used"))
            m = re.search(r"free percentage: (\d+)%", run("/usr/bin/memory_pressure", "-Q"))
            if m:
                out["mem_free_pct"] = int(m.group(1))
        elif os.path.exists("/proc/meminfo"):
            kb = {k: int(v) * 1024 for k, v in re.findall(r"^(\w+):\s+(\d+) kB", Path("/proc/meminfo").read_text(), re.M)}
            out.update(mem_total=kb.get("MemTotal", 0), swap_total=kb.get("SwapTotal", 0),
                       swap_used=kb.get("SwapTotal", 0) - kb.get("SwapFree", 0))
            if kb.get("MemTotal"):
                out["mem_free_pct"] = round(100 * kb.get("MemAvailable", 0) / kb["MemTotal"])
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return out


@dataclass
class WorkerProfile:
    """Per-scope overrides (e.g. a "chat" scope without tools, a "code" scope with a sandbox). None = inherit.

    `cwd` may contain `{owner}` (the thread owner's id, "shared" when there is none) so every user gets their own
    directory, and `{project}` for scopes of the form "<profile>:<project>" (Code mode: "code:myrepo"); it is
    created on demand. Session jobs (/context, /compact) use the same cwd as the chat, because
    claude keeps sessions per project directory and `--resume` only finds them there.
    """

    cwd: str | None = None
    tools: list[str] | None = None            # --tools: the built-in tools that exist at all ([] = none)
    allowed_tools: list[str] | None = None    # --allowedTools: run without asking
    disallowed_tools: list[str] | None = None
    permission_mode: str | None = None
    settings: dict[str, Any] | str | None = None  # --settings (JSON object or a file path), e.g. a sandbox block
    system_prompt: str | None = None          # replaces WorkerConfig.system_prompt for this scope
    add_dirs: list[str] | None = None
    strict_mcp: bool | None = None            # --strict-mcp-config with no servers: ignore the machine's MCP config
    emit_content_blocks: bool | None = None
    allow_client_tools: bool | None = None
    idle_timeout: float | None = None         # seconds; see WorkerConfig
    client_tool_timeout: int | None = None    # how long a caller-side tool may run (seconds, up to 3600)
    max_turns: int | None = None
    chat_timeout: float | None = None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WorkerProfile:
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"unknown profile keys: {sorted(unknown)}")
        return cls(**d)


def load_profiles(path: str | Path) -> dict[str, WorkerProfile]:
    """JSON `{scope: {profile keys}}`; the scope "" is the default chat."""
    raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    return {str(k): WorkerProfile.from_dict(v) for k, v in raw.items() if not str(k).startswith("_")}


@dataclass
class Backend:
    """Another provider behind an Anthropic-compatible endpoint (e.g. DeepSeek), for chosen admin accounts.

    Its threads live in their own scopes ("<scope>@<name>": a separate thread list on the page). `env` goes into
    claude's environment for those turns (ANTHROPIC_BASE_URL, ANTHROPIC_AUTH_TOKEN, …); `models` fill that
    page's model menu (`id` = the name passed to `--model`); `owners` are the account ids allowed to use it.
    `pricing` (USD per million tokens, by model) and `peak` let the server book the turns at the provider's API
    rates; `balance_url` (GET with the token) is polled for the account balance. None of `env` leaves this machine.
    Without ANTHROPIC_AUTH_TOKEN / ANTHROPIC_API_KEY in `env`, the key an owner entered on the page is used
    (the server hands it over on the config sync).
    """

    env: dict[str, str] = field(default_factory=dict)
    models: list[dict[str, str]] = field(default_factory=list)
    owners: list[str] = field(default_factory=list)
    label: str = ""
    pricing: dict[str, dict[str, float]] = field(default_factory=dict)
    peak: dict[str, Any] = field(default_factory=dict)
    balance_url: str = ""
    # run-time overrides for this provider's turns (WorkerProfile keys except cwd), e.g. longer limits or its own
    # system prompt; applied on top of the scope's profile
    profile: WorkerProfile | None = None
    # Code-mode projects of this backend are the folders here (e.g. "~/Documents/GitHub"): its project list is
    # this directory's listing, new / cloned projects land here, and the page never deletes them. Empty = the
    # per-owner project directories shared with Claude.
    projects_root: str = ""
    currency: str = "USD"  # what `pricing` is in: DeepSeek's price list is in yuan ("CNY")
    # a model served on this machine (Ollama …): nothing to price or top up; instead the worker reports the
    # machine's memory and what the model server has loaded, every config sync
    local: bool = False

    @classmethod
    def from_dict(cls, name: str, d: dict[str, Any]) -> Backend:
        unknown = set(d) - {f.name for f in fields(cls)}
        if unknown:
            raise ValueError(f"backend {name!r}: unknown keys {sorted(unknown)}")
        env = {str(k): str(v) for k, v in (d.get("env") or {}).items()}
        models = [{"id": str(m["id"]), "name": str(m.get("name") or m["id"]), "images": bool(m.get("images", True)),
                   **({"context": int(m["context"])} if m.get("context") else {})}
                  for m in d.get("models") or [] if m.get("id")]
        owners = [str(o) for o in d.get("owners") or [] if str(o)]
        if not env.get("ANTHROPIC_BASE_URL") or not models or not owners:
            raise ValueError(f"backend {name!r} needs env.ANTHROPIC_BASE_URL, models and owners")
        pricing = {str(k): {f: float(v[f]) for f in ("input", "cache_read", "output") if f in v}
                   for k, v in (d.get("pricing") or {}).items() if isinstance(v, dict)}
        prof = d.get("profile") or {}
        if "cwd" in prof:
            raise ValueError(f"backend {name!r}: profile.cwd is not allowed (the scope decides the directory)")
        return cls(env=env, models=models, owners=owners, label=str(d.get("label") or name), pricing=pricing,
                   peak=dict(d.get("peak") or {}), balance_url=str(d.get("balance_url") or ""),
                   profile=WorkerProfile.from_dict(prof) if prof else None,
                   projects_root=str(d.get("projects_root") or ""), currency=str(d.get("currency") or "USD").upper(),
                   local=bool(d.get("local")))

    @property
    def has_key(self) -> bool:
        return bool(self.env.get("ANTHROPIC_AUTH_TOKEN") or self.env.get("ANTHROPIC_API_KEY"))

    def with_key(self, key: str | None) -> dict[str, str]:
        """`env`, plus the page's key when the file has none."""
        return self.env if self.has_key or not key else {**self.env, "ANTHROPIC_AUTH_TOKEN": key}

    def public(self, name: str) -> dict[str, Any]:
        """What the server may know: no env (the API key)."""
        return {"name": name, "label": self.label, "owners": list(self.owners), "models": list(self.models),
                "pricing": self.pricing, "peak": self.peak, "has_key": self.has_key,
                "currency": self.currency, "local_projects": bool(self.projects_root), "local": self.local}

    def local_stats(self) -> dict[str, Any]:
        """A local backend's state for the page: what its model server has loaded (Ollama's /api/ps; None when it
        doesn't answer) and the machine's memory / swap."""
        out: dict[str, Any] = {"at": time.time(), "loaded": None}
        try:
            r = requests.get(self.env["ANTHROPIC_BASE_URL"].rstrip("/") + "/api/ps", timeout=3)
            r.raise_for_status()
            out["loaded"] = [{"model": str(m.get("name") or m.get("model") or ""), "size": int(m.get("size") or 0),
                              "context": int(m.get("context_length") or 0), "until": str(m.get("expires_at") or "")}
                             for m in (r.json().get("models") or []) if isinstance(m, dict)]
        except (requests.RequestException, ValueError, AttributeError):
            pass
        out.update(machine_memory())
        return out

    def image_model_for(self, model: str) -> str | None:
        """A model of this backend that sees images, to use instead of `model` for a turn with images; None when
        `model` sees them itself (or none of the models does). Unlisted / empty = the first listed model."""
        ids = {m["id"]: m for m in self.models}
        cur = ids.get(model) or (self.models[0] if self.models else None)
        if cur is None or cur.get("images", True):
            return None
        return next((m["id"] for m in self.models if m.get("images", True)), None)

    def model_name(self, model: str) -> str:
        return next((m["name"] for m in self.models if m["id"] == model), model)

    def project_dir(self, project: str) -> Path:
        """`projects_root/<project>`, refusing names that would leave the root."""
        if not PROJECT_NAME_RE.match(project or ""):
            raise ValueError(f"bad or missing project name {project!r}")
        return Path(os.path.expanduser(self.projects_root)) / project

    def list_projects(self, limit: int = 300) -> list[dict[str, Any]]:
        """The root's folders (no hidden ones), most recently changed first, with their git branch."""
        root = Path(os.path.expanduser(self.projects_root))
        try:
            dirs = [d for d in root.iterdir() if PROJECT_NAME_RE.match(d.name) and d.is_dir()]
        except OSError:
            return []
        out = []
        for d in dirs:
            try:
                mtime = d.stat().st_mtime
            except OSError:
                continue
            out.append({"name": d.name, "path": str(d), "git": (d / ".git").exists(), "branch": _git_branch(d),
                        "mtime": int(mtime)})
        out.sort(key=lambda x: -x["mtime"])
        return out[:limit]


def _git_branch(path: Path) -> str:
    """The checked-out branch from .git/HEAD (no git process); "" for a detached head, a worktree or no repo."""
    try:
        head = (path / ".git" / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""


# Claude credentials a backend turn must not carry: they would be sent to the other provider's endpoint
CLAUDE_CREDENTIAL_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


def load_backends(path: str | Path) -> dict[str, Backend]:
    """JSON `{name: {env, models, owners, label}}` — keep the file private (it holds the provider's API key)."""
    raw = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    out = {}
    for name, d in raw.items():
        if str(name).startswith("_"):
            continue
        if not BACKEND_NAME_RE.match(str(name)):
            raise ValueError(f"bad backend name {name!r}")
        out[str(name)] = Backend.from_dict(str(name), d)
    return out


def _owner_dir(owner: Any) -> str:
    o = re.sub(r"[^A-Za-z0-9_-]", "", str(owner or ""))
    return f"u{o}" if o else "shared"


MAX_CLIENT_TOOL_TIMEOUT = 3600  # a caller's long build or test run; the turn's idle timer is paused meanwhile


def fmt_span(seconds: float) -> str:
    """600 → "10 分钟", 7200 → "2 小时", 5400 → "1 小时 30 分钟"."""
    m = max(1, round(seconds / 60))
    h, m = divmod(m, 60)
    return " ".join(x for x in (f"{h} 小时" if h else "", f"{m} 分钟" if m else "") if x) + " "


@dataclass
class WorkerConfig:
    claude_bin: str = "claude"
    cwd: str | Path | None = None
    model: str = ""
    max_turns: int = 40
    allowed_tools: list[str] = field(default_factory=list)
    system_prompt: str = ""
    permission_mode: str | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    # a turn is stopped when claude has been silent this long (no text, thinking, tool call or tool result; 0 = off)…
    idle_timeout: float = 1200.0
    # …or, whatever it is doing, when it has run this long in total (a runaway loop would spend the quota)
    chat_timeout: float = 7200.0
    include_partial: bool = True
    emit_content_blocks: bool = False
    allow_client_tools: bool = False
    client_tool_timeout: int = 300
    worker_name: str = field(default_factory=lambda: f"{platform.node()}:{os.getpid()}")
    kinds: list[str] | None = None
    poll_wait: int = 25
    flush_interval: float = 0.15
    flush_chars: int = 400
    cancel_poll_interval: float = 2.0
    live_usage_interval: float = 60.0  # a running turn's spend so far (its transcript + subagents'), for the server's rate watch
    # keep claude's stdin open (stream-json) so messages sent mid-turn reach it at its next step
    accept_input: bool = True
    argv_limit: int = 200_000
    # report which models this machine's `claude` supports (zero-cost local `/model` probes)
    session_heartbeat: float = 15.0  # /compact can take minutes; keep the server from declaring the job dead
    model_probe: bool = True
    model_probe_interval: float = 6 * 3600
    version_check_interval: float = 60  # `claude --version` takes ~10 ms: a CLI update shows up on the page within a minute or two
    # account-wide 5h / weekly utilization via the zero-cost `claude -p "/usage"` (0 = off); feeds the server's quotas
    usage_probe_interval: float = 600
    # report this machine's whole Claude Code use from ~/.claude/projects transcripts (aggregates only), so the
    # server can calibrate what 1% of a window is; off by default since it reads every session on the machine
    local_usage_scan: bool = False
    local_usage_interval: float = 120
    local_usage_root: str | Path | None = None
    # jobs run at the same time (1 = one after another). The server never runs two turns of one thread at once.
    # The admin can override it on the server (Admin › worker); this is the value when they haven't.
    max_concurrent: int = 1
    config_sync_interval: float = 30
    # macOS can revoke this process's file access while it runs (e.g. Homebrew replaced the Python it started
    # from): every request then fails on the CA bundle and every job on its files. A fresh process gets access
    # again, so after a few failed loops with our own files unreadable, stop and exit with this code for
    # launchd (KeepAlive) / systemd to restart us. 0 = keep retrying forever.
    lost_access_exit_code: int = 75
    tool_result_max_chars: int = 4000
    thinking_max_chars: int = 4000
    kill_grace: float = 3.0
    # scope → overrides; jobs carry their thread's scope and owner. Built-in knobs below are the fallback.
    profiles: dict[str, WorkerProfile] = field(default_factory=dict)
    # other providers for chosen accounts (see Backend); a job uses one when its scope ends in "@<name>"
    backends: dict[str, Backend] = field(default_factory=dict)
    drop_env: tuple[str, ...] = ()  # removed from claude's environment (set for backend turns)
    backend_report_interval: float = 600  # backends + their balances to the server
    # jobs the server marks `sandbox` run in a per-owner space here (sandbox.py); default: <cwd>/.tenants
    tenants_root: str | Path | None = None
    tenant: Any = None  # set per job by config_for: the sandbox.Tenant the run is confined to
    tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    settings: dict[str, Any] | str | None = None
    add_dirs: list[str] = field(default_factory=list)
    strict_mcp: bool = False
    project_timeout: float = 900.0  # git clone of a big repository
    # account ids that may read and continue this machine's desktop-app sessions (desktop.py); empty = off
    desktop_owners: tuple[str, ...] = ()


class Hooks:
    """Override any of these; the defaults do nothing."""

    def build_context(self, *, thread_id: str, is_new_session: bool, payload: dict[str, Any]) -> str:
        return ""

    def env(self, payload: dict[str, Any]) -> dict[str, str]:
        return {}

    def system_prompt(self, payload: dict[str, Any]) -> str | None:
        return None

    def on_chat_finished(self, job: dict[str, Any], text: str, summary: dict[str, Any]) -> None:
        pass

    def on_job_error(self, job: dict[str, Any], exc: BaseException) -> None:
        pass

    def tick(self) -> None:
        pass


Handler = Callable[[dict[str, Any], "Worker"], Any]


class Worker:
    def __init__(
        self,
        client: BridgeClient,
        config: WorkerConfig | None = None,
        *,
        hooks: Hooks | None = None,
        handlers: dict[str, Handler] | None = None,
    ) -> None:
        self.client = client
        self.config = config or WorkerConfig()
        self.hooks = hooks or Hooks()
        self.handlers = dict(handlers or {})
        self.stopping = False
        self._running: dict[int, ChatRunner] = {}  # job id → its runner, so a stop can kill every claude
        self._running_lock = threading.Lock()
        self._active = 0               # claimed jobs whose thread hasn't finished
        self._slot_free = threading.Condition()
        self._remote_concurrency: int | None = None  # the admin's setting from the server
        self._next_config_sync = 0.0
        self._access_misses = 0
        self._lost_access = False
        self._probe_lock = threading.Lock()
        self._probe_thread: threading.Thread | None = None
        self._next_probe = 0.0          # monotonic time of the next model probe
        self._next_version_check = 0.0
        self._probed_version: str | None = None
        self._next_usage_probe = 0.0
        self._usage_warned = False
        self._next_backend_report = 0.0
        self._backend_keys: dict[str, str] = {}  # entered on the page; from the config sync
        self._scanner: TranscriptScanner | None = None
        self._scan_thread: threading.Thread | None = None
        self._next_scan = 0.0
        self.desktop: DesktopAgent | None = None

    @property
    def kinds(self) -> list[str]:
        if self.config.kinds:
            return list(self.config.kinds)
        has_projects = any("{project}" in (p.cwd or "") for p in self.config.profiles.values())
        return ["chat", *SESSION_KINDS, *([PROJECT_KIND] if has_projects else []), *self.handlers]

    # ---------------- loop ----------------

    def run_forever(self) -> None:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda *_: self.request_stop())
        if self.config.cwd:
            Path(self.config.cwd).expanduser().mkdir(parents=True, exist_ok=True)
        log.info("worker %s started (claude=%s cwd=%s kinds=%s)", self.config.worker_name, self.config.claude_bin, self.config.cwd, self.kinds)
        if self.config.desktop_owners:
            self.desktop = DesktopAgent(self.client, Desktop(self.config.claude_bin), self.config.desktop_owners)
            self.desktop.start()
        backoff = 2.0
        while not self.stopping:
            try:
                self.maybe_probe_models()
                self.maybe_probe_usage()
                self.maybe_report_backends()
                self.maybe_scan_local_usage()
                try:
                    self.hooks.tick()
                except Exception:
                    log.exception("hooks.tick failed")
                self.maybe_sync_config()
                self.run_concurrent_once()
                backoff = 2.0
            except BridgeClientError as e:
                log.warning("bridge unreachable, retry in %.0fs: %s", backoff, e)
                self._check_file_access()
                self._sleep(backoff)
                backoff = min(backoff * 2, 60)
            except Exception:
                log.exception("job loop error")
                self._check_file_access()
                self._sleep(2)
        log.info("worker stopped")
        if self._lost_access:
            raise SystemExit(self.config.lost_access_exit_code)

    def _check_file_access(self) -> None:
        """After a failed loop: can this process still read its own files? Three misses in a row → stop."""
        if not self.config.lost_access_exit_code:
            return
        try:
            Path(__file__).read_bytes()
            self._access_misses = 0
            return
        except PermissionError as e:
            self._access_misses += 1
            log.error("cannot read our own files (%s), %d/3", e, self._access_misses)
        except OSError:
            return
        if self._access_misses >= 3:
            log.error("file access lost (the OS revoked it); exiting with %d so the service manager restarts us",
                      self.config.lost_access_exit_code)
            self._lost_access = True
            self.request_stop()

    def _sleep(self, seconds: float) -> None:
        end = time.time() + seconds
        while not self.stopping and time.time() < end:
            time.sleep(0.2)

    def request_stop(self) -> None:
        self.stopping = True
        with self._running_lock:
            runners = list(self._running.values())
        for cur in runners:
            cur.kill("shutdown")
        if self.desktop is not None:
            self.desktop.stop()

    def running_jobs(self) -> int:
        with self._running_lock:
            return len(self._running)

    def run_once(self, wait: int | None = None) -> bool:
        job = self.client.next_job(self.config.worker_name, self.kinds, self.config.poll_wait if wait is None else wait)
        if not job:
            return False
        log.info("claimed job #%s %s", job["id"], job["kind"])
        self.execute(job)
        return True

    @property
    def concurrency(self) -> int:
        return max(1, self._remote_concurrency or self.config.max_concurrent)

    def maybe_sync_config(self, force: bool = False) -> None:
        """Every `config_sync_interval`: report what we run with, take the admin's concurrency (None = ours)."""
        now = time.monotonic()
        if not self.config.config_sync_interval or (now < self._next_config_sync and not force):
            return
        self._next_config_sync = now + self.config.config_sync_interval
        try:
            got = self.client.sync_config({"worker": self.config.worker_name, "concurrency": self.concurrency,
                                           "local_concurrency": max(1, self.config.max_concurrent),
                                           "running": self.running_jobs(),
                                           "backend_projects": {n: b.list_projects() for n, b in self.config.backends.items()
                                                                if b.projects_root},
                                           "backend_stats": {n: b.local_stats() for n, b in self.config.backends.items()
                                                             if b.local}})
        except BridgeClientError as e:
            if e.status == 404:  # an older server: keep our own value, ask again much later
                self._next_config_sync = now + 3600
            else:
                log.warning("config sync failed: %s", e)
            return
        except Exception:
            log.exception("config sync failed")
            return
        keys = got.get("backend_keys")
        keys = {str(k): str(v) for k, v in keys.items() if v} if isinstance(keys, dict) else {}
        if keys != self._backend_keys:
            self._backend_keys = keys
            self._next_backend_report = 0.0  # the balance can be read now
        n = got.get("concurrency")
        n = n if isinstance(n, int) and n >= 1 else None
        if n != self._remote_concurrency:
            self._remote_concurrency = n
            log.info("concurrency now %d (%s)", self.concurrency, "set by admin" if n else "local default")
            with self._slot_free:
                self._slot_free.notify_all()

    def run_concurrent_once(self) -> bool:
        """Claim a job only while fewer than `concurrency` run, and run it on its own thread. The limit can
        change while jobs run (the admin's setting): lowering it lets running jobs finish, raising it frees slots."""
        with self._slot_free:
            while self._active >= self.concurrency:
                if self.stopping:
                    return False
                self._slot_free.wait(0.5)
                self.maybe_sync_config()
            self._active += 1
        try:
            job = self.client.next_job(self.config.worker_name, self.kinds, self.config.poll_wait)
        except BaseException:
            self._release_slot()
            raise
        if not job:
            self._release_slot()
            return False
        log.info("claimed job #%s %s (%d running)", job["id"], job["kind"], self.running_jobs() + 1)

        def run() -> None:
            try:
                self.execute(job)
            finally:
                self._release_slot()
        threading.Thread(target=run, name=f"job-{job['id']}", daemon=True).start()
        return True

    def _release_slot(self) -> None:
        with self._slot_free:
            self._active -= 1
            self._slot_free.notify_all()

    def execute(self, job: dict[str, Any]) -> None:
        try:
            kind = job["kind"]
            if kind == "chat":
                self.run_chat(job)
            elif kind in SESSION_KINDS:
                self.run_session_job(job)
            elif kind == PROJECT_KIND:
                self.run_project_job(job)
            elif kind in self.handlers:
                out = self.handlers[kind](job, self)
                result = out if isinstance(out, str) or out is None else json.dumps(out, ensure_ascii=False)
                self._safe_finish(job["id"], ok=True, result=result)
            else:
                self._safe_finish(job["id"], ok=False, error=f"未知任务类型 {kind}", error_kind="worker")
        except Exception as e:
            log.exception("job #%s failed", job["id"])
            try:
                self.hooks.on_job_error(job, e)
            except Exception:
                log.exception("hooks.on_job_error failed")
            self._safe_finish(job["id"], ok=False, error=f"{type(e).__name__}: {e}", error_kind="worker")

    def _safe_finish(self, job_id: int, **kw: Any) -> None:
        delay = 0.5
        for attempt in range(4):
            try:
                self.client.finish_job(job_id, **kw)
                return
            except BridgeClientError as e:
                if attempt == 3:
                    log.error("could not report job #%s result: %s", job_id, e)
                    return
                time.sleep(delay)
                delay *= 2

    # ---------------- chat ----------------

    def run_chat(self, job: dict[str, Any]) -> None:
        runner = ChatRunner(self, job)
        with self._running_lock:
            self._running[job["id"]] = runner
        try:
            if (job.get('payload') or {}).get('client_tools'):
                if not runner.cfg.allow_client_tools:
                    raise ValueError('worker profile does not allow client tools')
                session = self.client.open_client_tools(job['id'])
                runner.cfg = replace(runner.cfg,strict_mcp=True,allowed_tools=[*runner.cfg.allowed_tools,
                    *[f"mcp__bridge_client__{tool['name']}" for tool in job['payload']['client_tools']]])
                with tempfile.TemporaryDirectory(prefix='claude-bridge-client-',
                                                 dir=str(runner.cfg.tenant.tmp) if runner.cfg.tenant else None) as folder:
                    path = Path(folder)/'mcp.json'
                    mcp = {'mcpServers':{'bridge_client':{'command':sys.executable,
                        'args':['-I','-m','claude_bridge.client_tool_mcp'],'alwaysLoad':True,'env':{
                            'CB_CLIENT_URL':self.client.base_url,'CB_CLIENT_PREFIX':self.client.prefix+'/client-tools',
                            'CB_CLIENT_JOB':str(job['id']),'CB_CLIENT_TOKEN':session['token'],
                            'CB_CLIENT_TIMEOUT':str(max(1,min(runner.cfg.client_tool_timeout,MAX_CLIENT_TOOL_TIMEOUT))),
                            **{key:os.environ.get(key,'') for key in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY')}}}}}
                    path.write_text(json.dumps(mcp),encoding='utf-8')
                    path.chmod(0o600)
                    runner.mcp_config = str(path)
                    runner.run()
            else:
                runner.run()
        finally:
            with self._running_lock:
                self._running.pop(job["id"], None)

    # ---------------- per-scope profiles ----------------

    def config_for(self, payload: dict[str, Any] | None) -> WorkerConfig:
        """The worker config with the job's scope profile applied (cwd resolved per owner and created)."""
        payload = payload or {}
        scope, scope_backend = split_backend(str(payload.get("scope") or ""))
        base, _, project = scope.partition(":")
        prof = self.config.profiles.get(scope) or (self.config.profiles.get(base) if project else None)
        cfg = self.config
        local = self.config.backends.get(scope_backend) if scope_backend else None
        local = local if local is not None and local.projects_root and project else None
        if prof is not None:
            over = {f.name: getattr(prof, f.name) for f in fields(prof) if getattr(prof, f.name) is not None}
            if local is not None:  # the project is a folder of the backend's own root, not a per-owner directory
                over.pop("cwd", None)
                path = local.project_dir(project)
                if not path.is_dir():
                    raise RuntimeError(f"本机没有项目文件夹 {path}")
                over["cwd"] = path
            elif "cwd" in over:
                cwd = self.profile_dir(str(over["cwd"]), payload.get("owner"), project)
                cwd.mkdir(parents=True, exist_ok=True)
                over["cwd"] = cwd
            cfg = replace(cfg, **over)
        name = scope_backend  # only the scope decides: the server books the turn by its scope
        if name:
            backend = self.config.backends.get(name)
            if backend is None:
                raise RuntimeError(f"worker 没有配置后端 {name}")
            if str(payload.get("owner") or "") not in backend.owners:
                raise RuntimeError(f"这个账户不能使用后端 {name}")
            if backend.profile is not None:
                cfg = replace(cfg, **{f.name: getattr(backend.profile, f.name) for f in fields(backend.profile)
                                      if getattr(backend.profile, f.name) is not None})
            env = backend.with_key(self._backend_keys.get(name))
            if not (env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY")):
                raise RuntimeError(f"后端 {backend.label} 还没有 API key")
            cfg = replace(cfg, extra_env={**cfg.extra_env, **env},
                          drop_env=tuple(k for k in CLAUDE_CREDENTIAL_ENV if k not in env))
        if payload.get("sandbox"):
            cfg = self._confine(cfg, payload, scope)
        return cfg

    def tenants_root(self) -> Path:
        if self.config.tenants_root:
            return Path(self.config.tenants_root).expanduser()
        return (Path(self.config.cwd).expanduser() if self.config.cwd else Path.home() / "claude-bridge-work") / ".tenants"

    def _confine(self, cfg: WorkerConfig, payload: dict[str, Any], scope: str) -> WorkerConfig:
        """An ordinary user's job: their own space, cwd and Claude config, run under the sandbox profile."""
        if not sandbox.available():
            raise RuntimeError("这台 helper 不支持隔离运行（没有 sandbox-exec），已拒绝执行")
        t = sandbox.tenant(self.tenants_root(), payload.get("owner"), local_ports=self._local_server_ports())
        cwd = t.cwd_for(scope)
        cwd.mkdir(parents=True, exist_ok=True)
        return replace(cfg, tenant=t, cwd=cwd, local_usage_root=t.projects, add_dirs=[],
                       permission_mode=cfg.permission_mode or "bypassPermissions")

    def _local_server_ports(self) -> list[int]:
        """The bridge server's port when it runs on this machine (client tools reach it from inside the sandbox)."""
        from urllib.parse import urlparse
        u = urlparse(getattr(self.client, "base_url", "") or "")
        if u.hostname in ("localhost", "127.0.0.1", "::1"):
            return [u.port or (443 if u.scheme == "https" else 80)]
        return []

    def launch(self, cfg: WorkerConfig, cmd: list[str], env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        """The command and environment a claude run actually starts with (sandboxed for a tenant's job)."""
        t = cfg.tenant
        if t is None:
            return cmd, env
        return t.wrap(cmd), t.env(env)

    def adopt(self, cfg: WorkerConfig, session_id: str | None) -> None:
        """Before resuming a tenant's session that ran unconfined: bring its transcript into their space."""
        if cfg.tenant is None or not session_id:
            return
        try:
            if sandbox.adopt_session(cfg.tenant, session_id, Path(cfg.cwd), Path.home() / ".claude" / "projects"):
                log.info("adopted session %s into %s", session_id, cfg.tenant.root)
        except OSError:
            log.exception("adopting session %s failed", session_id)

    def backend_report(self) -> dict[str, Any]:
        """The backends (without their env) and each one's account balance, for the server."""
        return {"backends": [b.public(name) for name, b in self.config.backends.items()],
                "balances": {name: bal for name, b in self.config.backends.items()
                             if b.balance_url and (bal := self._backend_balance(b, self._backend_keys.get(name))) is not None}}

    @staticmethod
    def _backend_balance(b: Backend, key: str | None = None) -> dict[str, Any] | None:
        env = b.with_key(key)
        token = env.get("ANTHROPIC_AUTH_TOKEN") or env.get("ANTHROPIC_API_KEY") or ""
        if not token:
            return None
        try:
            r = requests.get(b.balance_url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                             timeout=15)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else None
        except (requests.RequestException, ValueError) as e:
            log.warning("backend balance failed: %s", e)
            return None

    def maybe_report_backends(self) -> None:
        """At start and every `backend_report_interval`: what the server needs to offer and book the backends."""
        if not self.config.backends:
            return
        now = time.monotonic()
        if now < self._next_backend_report:
            return
        self._next_backend_report = now + self.config.backend_report_interval
        try:
            self.client.report_backends(self.backend_report())
        except BridgeClientError as e:
            log.warning("backend report failed: %s", e)
        except Exception:
            log.exception("backend report failed")

    @staticmethod
    def profile_dir(template: str, owner: Any, project: str = "") -> Path:
        if "{project}" in template and not PROJECT_NAME_RE.match(project or ""):
            raise ValueError(f"bad or missing project name {project!r}")
        return Path(os.path.expanduser(template.replace("{owner}", _owner_dir(owner)).replace("{project}", project or "")))

    # ---------------- Code-mode projects ----------------

    def _project_path(self, payload: dict[str, Any]) -> Path:
        scope, backend_name = split_backend(str(payload.get("scope") or ""))
        base, _, project = scope.partition(":")
        if backend_name:
            b = self.config.backends.get(backend_name)
            if b is None or not b.projects_root or project != payload.get("name"):
                raise RuntimeError(f"worker 没有给后端 {backend_name} 配置项目目录")
            if str(payload.get("owner") or "") not in b.owners:
                raise RuntimeError(f"这个账户不能使用后端 {backend_name}")
            if payload.get("action") == "delete":
                raise RuntimeError("不会删除本机的项目文件夹")
            path = b.project_dir(project)
            if path.is_symlink() or path.parent.resolve() != Path(os.path.expanduser(b.projects_root)).resolve():
                raise RuntimeError("项目路径不安全")
            return path
        prof = self.config.profiles.get(base)
        if not prof or not prof.cwd or "{project}" not in prof.cwd or project != payload.get("name"):
            raise RuntimeError("worker 没有配置项目目录（profile 的 cwd 里需要 {project}）")
        path = self.profile_dir(prof.cwd, payload.get("owner"), project)
        parent = path.parent.resolve()
        if path.is_symlink() or path.resolve().parent != parent or path.name != project:
            raise RuntimeError("项目路径不安全")
        return path

    def _run_git(self, cmd: list[str], job_id: int, cwd: Path | None = None) -> str:
        """Run git with heartbeats (a clone can outlast the stale-job timeout); never prompts for credentials."""
        env = {**self._session_env(), "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true", "SSH_ASKPASS": "true",
               "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new"}
        proc = subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True, start_new_session=True)
        out: list[str] = []
        reader = threading.Thread(target=lambda: out.append(proc.stdout.read() if proc.stdout else ""), daemon=True)
        reader.start()
        deadline = time.monotonic() + self.config.project_timeout
        while True:
            try:
                proc.wait(timeout=max(0.1, min(self.config.session_heartbeat, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                cancel = time.monotonic() >= deadline
                try:
                    cancel = cancel or bool((self.client.post_events(job_id) or {}).get("cancel"))
                except BridgeClientError as e:
                    log.warning("project heartbeat failed: %s", e)
                if cancel:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                    proc.wait(timeout=10)
                    raise RuntimeError("超时或已取消") from None
        reader.join(timeout=5)
        text = (out[0] if out else "").strip()
        if proc.returncode != 0:
            raise RuntimeError(text[-400:] or f"{cmd[1]} 失败（exit {proc.returncode}）")
        return text

    def run_project_job(self, job: dict[str, Any]) -> None:
        p = job.get("payload") or {}
        path: Path | None = None
        created = False
        try:
            path = self._project_path(p)
            if p.get("action") == "delete":
                if path.exists():
                    shutil.rmtree(path)
                self._safe_finish(job["id"], ok=True, result=json.dumps({"path": str(path)}))
                return
            if path.exists() and any(path.iterdir()):
                raise RuntimeError("目录已存在且不是空的")
            created = not path.exists()
            path.parent.mkdir(parents=True, exist_ok=True)
            url = str(p.get("clone_url") or "")
            if url:
                self._run_git(["git", "clone", "--", url, str(path)], job["id"])
            else:
                path.mkdir(exist_ok=True)
                self._run_git(["git", "init", "-b", "main"], job["id"], cwd=path)
            branch = self._run_git(["git", "rev-parse", "--abbrev-ref", "HEAD"], job["id"], cwd=path) if url else "main"
            info = {"path": str(path), "branch": branch, "cloned": bool(url)}
            self._safe_finish(job["id"], ok=True, result=json.dumps(info, ensure_ascii=False))
            self._next_config_sync = 0.0  # a backend's folder list goes out with the next config sync
        except Exception as e:
            log.warning("project job #%s failed: %s", job["id"], e)
            if created and path is not None and path.exists():  # leave no half-made directory behind
                shutil.rmtree(path, ignore_errors=True)
            self._safe_finish(job["id"], ok=False, error=str(e)[:500], error_kind="worker")

    # ---------------- session commands (/context, /compact) ----------------

    def _session_env(self, cfg: WorkerConfig | None = None) -> dict[str, str]:
        cfg = cfg or self.config
        env = {**os.environ, **cfg.extra_env}
        for key in cfg.drop_env:
            env.pop(key, None)
        return env

    # ---------------- models the local CLI supports ----------------

    def cli_version(self) -> str:
        try:
            out = subprocess.run([self.config.claude_bin, "--version"], capture_output=True, text=True, timeout=20,
                                 stdin=subprocess.DEVNULL, env=self._session_env())
            return out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def _slash(self, command: str, model: str | None = None, drop_env: tuple[str, ...] = (), timeout: float = 30) -> str | None:
        """Run a local slash command in print mode (no model call, nothing saved) and return its text."""
        cmd = [self.config.claude_bin, "-p", command, "--output-format", "json", "--no-session-persistence"]
        if model:
            cmd += ["--model", model]
        env = {k: v for k, v in self._session_env().items() if k not in drop_env}
        try:
            proc = subprocess.run(cmd, cwd=str(self.config.cwd) if self.config.cwd else None, env=env,
                                  capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("claude %s failed: %s", command, e)
            return None
        env = next((ev for ev in reversed(list(iter_stream(iter(proc.stdout.splitlines())))) if ev.get("type") == "result"), None)
        return str(env.get("result") or "") if env else None

    def probe_models(self, candidates: list[str]) -> dict[str, Any]:
        """Aliases this CLI knows (each follows its newest model) + which pinned `candidates` it recognises."""
        text = self._slash("/model", self.config.model or None)
        if text is None:
            raise RuntimeError("claude /model 没有输出")
        avail = re.search(r"Available:\s*(.+)", text)
        aliases = []
        for a in (avail.group(1).split(",") if avail else []):
            a = a.strip().rstrip(".")
            if a and not a.startswith("or ") and " " not in a and a not in PROBE_SKIP_ALIASES:
                aliases.append(a)
        with ThreadPoolExecutor(max_workers=4) as pool:
            alias_names = list(pool.map(lambda a: model_display_name(self._slash("/model", a)), aliases))
            pinned_names = list(pool.map(lambda i: model_display_name(self._slash(f"/model {i}")), candidates))
        seen: set[str] = set()
        out_aliases = []
        for a, name in zip(aliases, alias_names, strict=True):
            if name and name not in seen:  # "best" and "fable" are both Fable 5.1: keep the first
                seen.add(name)
                out_aliases.append({"id": a, "name": name})
        pinned = [{"id": i, "name": n} for i, n in zip(candidates, pinned_names, strict=True) if n]
        return {"cli_version": self.cli_version(), "bridge_version": __version__, "default_name": model_display_name(text) or "",
                "aliases": out_aliases, "pinned": pinned}

    def _probe_and_report(self) -> None:
        try:
            report = self.probe_models(self.client.model_candidates())
            self.client.report_models(report)
            self._probed_version = report["cli_version"]
            self._next_probe = time.monotonic() + self.config.model_probe_interval
            log.info("models reported: %d aliases, %d pinned (%s)", len(report["aliases"]), len(report["pinned"]), report["cli_version"])
        except Exception as e:
            self._next_probe = time.monotonic() + max(600, self.config.version_check_interval)  # retry later, not every loop
            log.warning("model probe failed: %s", e)

    def maybe_probe_models(self, *, block: bool = False) -> None:
        """Probe in the background on start, every `model_probe_interval`, and when `claude --version` changes."""
        if not self.config.model_probe:
            return
        with self._probe_lock:
            if self._probe_thread and self._probe_thread.is_alive():
                return
            now = time.monotonic()
            if now >= self._next_version_check and self._probed_version is not None:
                self._next_version_check = now + self.config.version_check_interval
                if self.cli_version() != self._probed_version:
                    log.info("claude CLI version changed; re-probing models")
                    self._next_probe = 0.0
            if now < self._next_probe:
                return
            self._next_probe = now + self.config.model_probe_interval  # claimed; _probe_and_report sets the real value
            self._probe_thread = threading.Thread(target=self._probe_and_report, name="model-probe", daemon=True)
            self._probe_thread.start()
        if block:
            self._probe_thread.join()

    # ---------------- machine-wide use (transcripts) ----------------

    def bridge_roots(self) -> list[str]:
        """Directories the bridge runs claude in: the worker cwd and each profile's cwd up to its first placeholder."""
        roots = [str(self.config.cwd)] if self.config.cwd else []
        roots.append(str(self.tenants_root()))
        for prof in self.config.profiles.values():
            if prof.cwd:
                roots.append(prof.cwd.split("{", 1)[0])
        return roots

    def scan_local_usage(self) -> int:
        if self._scanner is None:
            root = self.config.local_usage_root
            self._scanner = TranscriptScanner(bridge_roots=self.bridge_roots(),
                                              extra_roots=[str(self.tenants_root() / "*" / "home" / ".claude" / "projects")],
                                              **({"root": Path(root).expanduser()} if root else {}))
        rows = self._scanner.scan()
        for i in range(0, len(rows), 500):
            chunk = rows[i:i + 500]
            try:
                self.client.report_local_usage(chunk)
            except BridgeClientError:
                self._scanner.requeue(rows[i:])
                raise
        return len(rows)

    def _scan_and_report(self) -> None:
        try:
            n = self.scan_local_usage()
            if n:
                log.debug("reported %d local usage buckets", n)
        except BridgeClientError as e:
            log.warning("local usage report failed: %s", e)
        except Exception:
            log.exception("local usage scan failed")

    def maybe_scan_local_usage(self, *, block: bool = False) -> None:
        if not self.config.local_usage_scan:
            return
        now = time.monotonic()
        if now < self._next_scan or (self._scan_thread and self._scan_thread.is_alive()):
            return
        self._next_scan = now + self.config.local_usage_interval
        self._scan_thread = threading.Thread(target=self._scan_and_report, name="local-usage", daemon=True)
        self._scan_thread.start()
        if block:
            self._scan_thread.join()

    # ---------------- subscription usage (`/usage`) ----------------

    def probe_usage(self) -> dict[str, float] | None:
        text = self._slash("/usage", timeout=USAGE_PROBE_TIMEOUT)
        report = parse_usage_report(text) if text else None
        if report is None and self._session_env().get(OAUTH_TOKEN_ENV):
            # a `claude setup-token` token is inference-only: /usage then shows just costs, no limits.
            # The machine's own login (keychain) can still read them.
            text = self._slash("/usage", drop_env=(OAUTH_TOKEN_ENV,), timeout=USAGE_PROBE_TIMEOUT)
            report = parse_usage_report(text) if text else None
        if report is None and not self._usage_warned:
            self._usage_warned = True
            log.warning("claude /usage shows no subscription limits; the page's quota figures won't update"
                        " (log in with `claude` on this machine, or set usage_probe_interval=0)")
        return report

    def maybe_probe_usage(self) -> None:
        """Every `usage_probe_interval`: local command, no tokens, ~1 s. Servers without /limits just log a warning."""
        interval = self.config.usage_probe_interval
        now = time.monotonic()
        if not interval or now < self._next_usage_probe:
            return
        self._next_usage_probe = now + interval
        try:
            report = self.probe_usage()
            if report:
                self.client.report_limits(report)
        except BridgeClientError as e:
            log.warning("usage report failed: %s", e)
        except Exception:
            log.exception("usage probe failed")

    def context_report(
        self, session_id: str, settings: dict[str, Any] | None = None, cfg: WorkerConfig | None = None
    ) -> dict[str, Any] | None:
        """`claude -p "/context" --resume` is computed locally: no API call, no cost, ~1 s."""
        cfg = cfg or self.config
        model = ((settings or {}).get("model") or cfg.model or "").strip()
        cmd = [cfg.claude_bin, "-p", "/context", "--output-format", "json", "--resume", session_id]
        if model:
            cmd += ["--model", model]
        self.adopt(cfg, session_id)
        cmd, env = self.launch(cfg, cmd, self._session_env(cfg))
        try:
            proc = subprocess.run(
                cmd, cwd=str(cfg.cwd) if cfg.cwd else None, env=env, capture_output=True, text=True,
                timeout=60, stdin=subprocess.DEVNULL,
            )
            envelope = next((ev for ev in reversed(list(iter_stream(iter(proc.stdout.splitlines())))) if ev.get("type") == "result"), None)
            if envelope is None:
                log.warning("/context returned no result (exit %s): %s", proc.returncode, proc.stderr.strip()[-200:])
                return None
            if envelope.get("is_error"):
                log.warning("/context failed: %s", str(envelope.get("result"))[:200])
                return None
            report = parse_context_report(str(envelope.get("result") or ""))
            return report if report.get("used") is not None else None
        except (OSError, subprocess.SubprocessError) as e:
            log.warning("/context unavailable: %s", e)
            return None

    def compact_session(
        self, session_id: str, settings: dict[str, Any] | None = None, job_id: int | None = None,
        cfg: WorkerConfig | None = None,
    ) -> dict[str, Any]:
        """`claude -p "/compact" --resume`: asks the model to summarise the history; returns compact_metadata.
        Long histories take minutes, so while it runs we heartbeat the job (and stop if the server asks us to)."""
        cfg = cfg or self.config
        model = ((settings or {}).get("model") or cfg.model or "").strip()
        cmd = [cfg.claude_bin, "-p", "/compact", "--output-format", "stream-json", "--verbose", "--resume", session_id]
        if model:
            cmd += ["--model", model]
        self.adopt(cfg, session_id)
        cmd, env = self.launch(cfg, cmd, self._session_env(cfg))
        proc = subprocess.Popen(
            cmd, cwd=str(cfg.cwd) if cfg.cwd else None, env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        out: dict[str, str] = {}
        readers = [threading.Thread(target=lambda k, f: out.__setitem__(k, f.read()), args=(k, f), daemon=True)
                   for k, f in (("stdout", proc.stdout), ("stderr", proc.stderr))]
        for t in readers:
            t.start()
        deadline = time.monotonic() + (cfg.chat_timeout or 7200.0)

        def stop(reason: str) -> None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            proc.wait(timeout=10)
            raise RuntimeError(reason)

        while True:
            try:
                proc.wait(timeout=max(0.1, min(cfg.session_heartbeat, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    stop(f"压缩超时（{fmt_span(cfg.chat_timeout or 7200.0).strip()}）")
                if job_id is not None:
                    try:
                        if (self.client.post_events(job_id) or {}).get("cancel"):
                            stop("压缩已取消")
                    except BridgeClientError as e:
                        log.warning("compact heartbeat failed: %s", e)
        for t in readers:
            t.join(timeout=5)
        meta: dict[str, Any] | None = None
        result: dict[str, Any] | None = None
        for ev in iter_stream(iter(out.get("stdout", "").splitlines())):
            if ev.get("type") == "system" and ev.get("subtype") == "compact_boundary":
                m = ev.get("compact_metadata") or {}
                meta = {k: m.get(k) for k in ("trigger", "pre_tokens", "post_tokens", "cumulative_dropped_tokens", "duration_ms")}
            elif ev.get("type") == "result":
                result = ev
        if result is None:
            raise RuntimeError(f"claude 未返回 result（exit {proc.returncode}）：{cli_errors(out.get('stderr', '').splitlines())[-300:]}")
        if result.get("is_error"):
            if LOST_SESSION.search(f"{result.get('result') or ''}\n{out.get('stderr', '')}"):
                raise RuntimeError("这个对话的会话记录已经不在这台电脑上，不用压缩：直接发消息，会带着聊天记录重新开始")
            raise RuntimeError(f"压缩失败：{result.get('result')}")
        if meta is None:
            raise RuntimeError("claude 没有报告压缩结果（compact_boundary）")
        # summarising calls the model; the server prices these tokens (total_cost_usd can be the whole session's)
        meta["usage"] = result.get("usage") or {}
        meta["model"] = next(iter(result.get("modelUsage") or {}), None) or cfg.model
        return meta

    def run_session_job(self, job: dict[str, Any]) -> None:
        p = job.get("payload") or {}
        sid = p.get("session_id")
        settings = p.get("settings") or {}
        if not sid:
            self._safe_finish(job["id"], ok=False, error="这个对话还没有 Claude 会话", error_kind="worker")
            return
        out: dict[str, Any] = {}
        cfg = self.config_for(p)
        if job["kind"] == "compact":
            out["compact"] = self.compact_session(sid, settings, job_id=job["id"], cfg=cfg)
        report = self.context_report(sid, settings, cfg)
        if job["kind"] == "context" and report is None:
            self._safe_finish(job["id"], ok=False, error="取不到上下文报告（claude /context 失败）", error_kind="claude")
            return
        out["context"] = report
        self._safe_finish(job["id"], ok=True, result=json.dumps(out, ensure_ascii=False), context=report)

    def build_chat_command(
        self, prompt: str, session_id: str | None, settings: dict[str, Any], system_prompt: str,
        *, input_json: bool = False, cfg: WorkerConfig | None = None, ephemeral: bool = False,
        system_file: str | None = None,
    ) -> tuple[list[str], bool]:
        """`input_json`: the user turn is written to stdin as one stream-json message (used when it carries images).
        `ephemeral`: a one-off caller task — the CLI keeps no session on disk (nothing to resume or inspect later)."""
        cfg = cfg or self.config
        model = (settings.get("model") or cfg.model or "").strip()
        effort = (settings.get("effort") or "").strip().lower()
        max_turns = int(settings.get("max_turns") or cfg.max_turns)
        argv_limit = min(cfg.argv_limit,16000) if os.name=='nt' else cfg.argv_limit
        via_stdin = input_json or len(prompt.encode())+len(system_prompt.encode()) > argv_limit
        cmd = [cfg.claude_bin, "-p", *([] if via_stdin else [prompt])]
        if input_json:
            cmd += ["--input-format", "stream-json"]
        cmd += ["--output-format", "stream-json", "--verbose"]
        if cfg.include_partial:
            cmd.append("--include-partial-messages")
        if cfg.emit_content_blocks:
            # Newer models otherwise default to an empty thinking block with
            # only a signature. Ask for the public summary, never invent text.
            cmd += ["--thinking-display", "summarized"]
        cmd += ["--max-turns", str(max(1, min(max_turns, MAX_TURNS_CAP)))]
        if cfg.tools is not None:  # [] → `--tools ""`: no built-in tools at all
            cmd += ["--tools", ",".join(cfg.tools)]
        if cfg.allowed_tools:
            cmd += ["--allowedTools", *cfg.allowed_tools]
        if cfg.disallowed_tools:
            cmd += ["--disallowedTools", *cfg.disallowed_tools]
        if cfg.settings:
            cmd += ["--settings", cfg.settings if isinstance(cfg.settings, str) else json.dumps(cfg.settings)]
        if cfg.add_dirs:
            cmd += ["--add-dir", *[os.path.expanduser(d) for d in cfg.add_dirs]]
        if cfg.strict_mcp:
            cmd += ["--strict-mcp-config"]
        if system_file:  # replaces the CLI's own system prompt (the Messages-compatible endpoint)
            cmd += ["--system-prompt-file", system_file]
        if system_prompt:
            cmd += ["--append-system-prompt", system_prompt]
        if model:
            cmd += ["--model", model]
        if effort in VALID_EFFORTS:
            cmd += ["--effort", effort]
        if cfg.permission_mode:
            cmd += ["--permission-mode", cfg.permission_mode]
        if ephemeral:
            cmd += ["--no-session-persistence"]
        elif session_id:
            cmd += ["--resume", session_id]
        return cmd, via_stdin


class Emitter:
    """Coalesces deltas/events into batched `/events` posts; never drops text on transport errors."""

    def __init__(self, client: BridgeClient, job_id: int, cfg: WorkerConfig, on_cancel: Callable[[], None]) -> None:
        self.client = client
        self.job_id = job_id
        self.cfg = cfg
        self.on_cancel = on_cancel
        self._lock = threading.Lock()
        self._deltas: list[str] = []
        self._events: list[dict[str, Any]] = []
        self._status: str | None = None
        self._chars = 0
        self._urgent = False
        self.last_flush = time.time()
        self.retry_at = 0.0
        self._backoff = 0.5
        self.posts = 0

    def set_status(self, status: str) -> None:
        with self._lock:
            self._status = status
            self._urgent = True

    def add_delta(self, text: str) -> None:
        with self._lock:
            self._deltas.append(text)
            self._chars += len(text)
            big = self._chars >= self.cfg.flush_chars
        if big:
            self.flush()

    def add_event(self, type: str, data: dict[str, Any]) -> None:
        with self._lock:
            self._events.append({"type": type, "data": data})
            self._urgent = True

    def add(self, emission: tuple[str, Any]) -> None:
        kind, payload = emission
        if kind == "delta":
            self.add_delta(payload)
        else:
            self.add_event(payload["type"], payload["data"])

    def pending(self) -> bool:
        with self._lock:
            return bool(self._deltas or self._events or self._status)

    def due(self, now: float) -> bool:
        if now < self.retry_at:
            return False
        with self._lock:
            if not (self._deltas or self._events or self._status):
                return False
            return self._urgent or now - self.last_flush >= self.cfg.flush_interval

    def flush(self) -> bool:
        with self._lock:
            if not (self._deltas or self._events or self._status):
                return True
            deltas, events, status = self._deltas, self._events, self._status
            self._deltas, self._events, self._status, self._chars, self._urgent = [], [], None, 0, False
        try:
            resp = self.client.post_events(self.job_id, status=status, deltas=deltas or None, events=events or None)
        except BridgeClientError as e:
            with self._lock:  # put everything back in front of whatever arrived meanwhile
                self._deltas = deltas + self._deltas
                self._events = events + self._events
                self._status = status or self._status
                self._chars += sum(len(d) for d in deltas)
            self.retry_at = time.time() + self._backoff
            self._backoff = min(self._backoff * 2, 8.0)
            log.warning("post_events failed, will retry: %s", e)
            return False
        self.posts += 1
        self._backoff = 0.5
        self.last_flush = time.time()
        if resp and resp.get("cancel"):
            self.on_cancel()
        return True

    def final_flush(self, attempts: int = 6) -> None:
        for _ in range(attempts):
            if self.flush():
                return
            time.sleep(max(0.0, self.retry_at - time.time()))


PROBE_SKIP_ALIASES = {"default", "opusplan"}  # "default" is our "" choice; opusplan only matters in plan mode


def model_display_name(text: str | None) -> str | None:
    """'Current model: <backticked name>' or 'Set model to <backticked name>' → the name; '… not found' → None."""
    m = re.search(r"(?:Current model|Set model to)[^`]*`([^`]+)`", text or "")
    return m.group(1).strip() if m else None


LOST_SESSION = re.compile(r"No conversation found with session ID", re.I)
_CLI_NOISE = re.compile(r"^\W*claude\.ai connectors are disabled\b")  # printed on every run that uses an API key
RECALL_NOTE = "之前的会话记录已经不在这台电脑上，已带着这个对话的文字记录接着回答"


def cli_errors(lines: Iterable[str]) -> str:
    """What claude wrote to stderr, without warnings that have nothing to do with the failure."""
    return "\n".join(line for line in lines if not _CLI_NOISE.match(line)).strip()


def recall_text(items: list[dict[str, Any]], assistant: str) -> str:
    """The conversation so far as text, put in front of the prompt when its CLI session no longer exists."""
    if not items:
        return ""
    said = "\n\n".join(f"{'用户' if m['role'] == 'user' else assistant}：{m['text']}" for m in items)
    return ("（这个对话之前的会话记录已经不在了。下面是此前的文字记录，接着它聊；当时的图片和工具调用过程不在里面，需要时重新查看。）\n"
            f"<conversation_history>\n{said}\n</conversation_history>\n\n【用户现在说】\n")


class ChatRunner:
    def __init__(self, worker: Worker, job: dict[str, Any]) -> None:
        self.worker = worker
        self.job = job
        self.cfg = worker.config_for(job.get("payload"))
        self.proc: subprocess.Popen[str] | None = None
        self.kill_reason: str | None = None
        self.last_activity = time.time()  # last stdout line from claude (idle_timeout)
        self.started_at = self.last_activity
        self._cleanup: list[str] = []  # temp files removed when the run ends
        self._lost = False  # --resume found no such session and nothing was answered
        self.history = ""  # the conversation so far, for a new session that replaces a lost one
        self._kill_lock = threading.Lock()
        self._done = threading.Event()
        self.stderr_tail: deque[str] = deque(maxlen=200)
        backend = worker.config.backends.get(split_backend(str((job.get("payload") or {}).get("scope") or ""))[1])
        self.assistant_name = (backend.label if backend else "") or "Claude"  # who answers, in error messages
        self.backend = backend
        self.emitter = Emitter(worker.client, job["id"], self.cfg, on_cancel=lambda: self.kill("cancel"))
        self.state: StreamState | None = None
        self._input_lock = threading.Lock()
        self._input_open = False
        self._inbox_ok = True
        self._replay_seen = False  # claude echoed our first message: it reports when it reads later ones too
        self._delivered: deque[int] = deque()  # queue ids written to claude, not yet read

    # ---------------- lifecycle ----------------

    def _load_images(self, files: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Fetch the message's uploads from the server; a failure fails the job (the message shows the error)."""
        out = []
        for f in files:
            data, mime = self.worker.client.get_file(f["id"])
            out.append({"mime": f.get("mime") or mime, "name": f.get("name") or "", "data": base64.b64encode(data).decode()})
        if out:
            log.info("job #%s: %d image(s), %d KB", self.job["id"], len(out), sum(len(i["data"]) for i in out) * 3 // 4 // 1024)
        return out

    def run(self) -> None:
        p = self.job.get("payload") or {}
        if p.get("recall") and not p.get("session_id") and not (p.get("settings") or {}).get("system"):
            if not self._recall():
                return
        self._attempt()
        if not self._lost:
            return
        # the session's file is gone (the CLI deletes old ones): answer in a new session that is given the conversation
        log.info("job #%s: session %s is gone; starting over with the conversation's text", self.job["id"], p.get("session_id"))
        if not self._recall():
            return
        self.job = {**self.job, "payload": {**p, "session_id": None}}
        self._lost, self._replay_seen = False, False
        self._done = threading.Event()
        self._cleanup, self.stderr_tail = [], deque(maxlen=200)
        self._delivered.clear()
        self._attempt()

    def _recall(self) -> bool:
        """Fetch the conversation's text for the prompt; without it the job ends here (never answer as if nothing was said)."""
        try:
            items = self.worker.client.job_history(self.job["id"])
        except BridgeClientError as e:
            log.warning("job #%s: fetching the conversation failed: %s", self.job["id"], e)
            self.worker._safe_finish(self.job["id"], ok=False, error="之前的会话记录已经不在这台电脑上，聊天记录也没能取回，请再发一次",
                                     error_kind="bad_session", reset_session=True)
            return False
        self.history = recall_text(items, self.assistant_name)
        if self.history:
            self.emitter.add_event("notice", {"text": RECALL_NOTE, "at": 0})
        return True

    def _attempt(self) -> None:
        p = self.job.get("payload") or {}
        text = p.get("text", "")
        settings = p.get("settings") or {}
        session_id = p.get("session_id") or None
        prompt = text
        if settings.get("auto_context", True):
            try:
                ctx = self.worker.hooks.build_context(
                    thread_id=p.get("thread", ""), is_new_session=not session_id, payload=p
                )
            except Exception:
                log.exception("hooks.build_context failed; continuing without context")
                ctx = ""
            if ctx:
                prompt = ctx + text
        prompt = self.history + prompt
        replace_system = settings.get('system')  # the caller's own system prompt, replacing the CLI's
        system_prompt = '' if replace_system else (self.worker.hooks.system_prompt(p) or self.cfg.system_prompt)
        if settings.get('instructions'):
            system_prompt = '\n\n'.join(part for part in (system_prompt,settings['instructions']) if part)
        if self.cfg.tenant is not None:  # say where the tools run, so the model does not act as if on the user's machine
            note = sandbox.environment_note(self.cfg.tenant, Path(self.cfg.cwd), client_tools=bool(p.get('client_tools')),
                                            client_environment=p.get('client_environment'))
            system_prompt = '\n\n'.join(part for part in (system_prompt, note) if part)
        if p.get('client_tools') and not replace_system:
            system_prompt += ('\nTools on the bridge_client MCP server execute in the requesting application. '
                'Its execution environment is '+json.dumps(p.get('client_environment',{}),ensure_ascii=False)+
                '. Other tools still execute on this worker. Use the tool namespace to choose the appropriate environment.')
        images = self._load_images(p.get("files") or [])
        swap = self.backend.image_model_for((settings.get("model") or "").strip()) if images and self.backend else None
        if swap:  # a text-only model (DeepSeek V4 Pro) would get "[Unsupported Image]": this turn runs on one that sees it
            was = (settings.get("model") or "").strip() or self.backend.models[0]["id"]
            settings = {**settings, "model": swap}
            self.emitter.add_event("notice", {"text": f"这一轮带图片：{self.backend.model_name(was)} 看不到图片，改用 "
                                                      f"{self.backend.model_name(swap)} 回答", "at": 0})
        system_file = None
        if replace_system:
            fd, system_file = tempfile.mkstemp(prefix='claude-bridge-system-', suffix='.md',
                                               dir=str(self.cfg.tenant.tmp) if self.cfg.tenant else None)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                f.write(replace_system)
            self._cleanup.append(system_file)
        live_input = self.cfg.accept_input and not p.get("ephemeral") and not settings.get("system")
        input_json = bool(images) or live_input
        cmd, via_stdin = self.worker.build_chat_command(
            prompt, session_id, settings, system_prompt, input_json=input_json, cfg=self.cfg,
            ephemeral=bool(p.get("ephemeral")), system_file=system_file,
        )
        if live_input:  # claude echoes each input message when it actually reads it (isReplay)
            cmd.append("--replay-user-messages")
        if p.get('client_tools'):
            cmd += ['--mcp-config',self.mcp_config]
        stdin_data = stream_json_user_message(prompt, images) if input_json else prompt
        env = {**self.worker._session_env(self.cfg), **self.worker.hooks.env(p)}
        # The model's shell and MCP children must not inherit control-plane credentials.
        for key in ('CLAUDE_BRIDGE_AGENT_TOKEN','CLAUDE_BRIDGE_SECRET','CLAUDE_BRIDGE_PASSWORD'):
            env.pop(key,None)
        if settings.get('max_output_tokens') is not None:
            env['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(settings['max_output_tokens'])
        if settings.get('effort'):
            env['CLAUDE_CODE_EFFORT_LEVEL'] = settings['effort']
        if settings.get('subagent_model'):
            env['CLAUDE_CODE_SUBAGENT_MODEL'] = str(settings['subagent_model'])
        if settings.get('compact_window'):  # the user's own auto-compact window beats the backend's env
            env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'] = str(int(settings['compact_window']))
        if settings.get('thinking') is not None:
            env['CLAUDE_CODE_DISABLE_THINKING'] = '0' if settings['thinking'] else '1'
        self.state = StreamState(
            resumed=bool(session_id),
            thinking_max=self.cfg.thinking_max_chars,
            tool_result_max=self.cfg.tool_result_max_chars,
            emit_content_blocks=self.cfg.emit_content_blocks,
            full_stream=bool(self.cfg.allow_client_tools),
        )
        label = f"model={settings.get('model') or self.cfg.model or 'default'} effort={settings.get('effort') or 'default'}"
        self.emitter.set_status("streaming")
        self.emitter.add_event(
            "status",
            {"phase": "started", "text": f"$ claude -p … ({len(prompt)} chars{f', +{len(images)} 张图' if images else ''}, {label}{', with context' if prompt is not text else ''})"},
        )

        self.worker.adopt(self.cfg, session_id)
        cmd, env = self.worker.launch(self.cfg, cmd, env)
        start = self.started_at = self.last_activity = time.time()
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(self.cfg.cwd) if self.cfg.cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE if via_stdin else subprocess.DEVNULL,
            text=True,
            encoding='utf-8',
            errors='replace',
            start_new_session=True,
        )
        proc = self.proc
        if self.kill_reason is not None:  # stopped between two attempts, when there was no process to end
            self._terminate(proc)
        if via_stdin and proc.stdin is not None:
            try:
                proc.stdin.write(stdin_data)
                if live_input:
                    proc.stdin.flush()
                    self._input_open = True
            except OSError:
                log.warning("job #%s: writing the prompt to claude failed", self.job["id"])
            finally:
                if not self._input_open:
                    proc.stdin.close()

        threads = [
            threading.Thread(target=self._drain_stderr, daemon=True),
            threading.Thread(target=self._supervise, args=(start,), daemon=True),
        ]
        for t in threads:
            t.start()
        try:
            assert proc.stdout is not None
            for ev in iter_stream(proc.stdout):
                self.last_activity = time.time()
                if live_input and ev.get("type") == "user" and ev.get("isReplay"):
                    self._on_replay()
                    continue
                if ev.get("type") == "result":
                    # end of the turn: later messages wait for the next one. Anything written before this
                    # point and not yet read makes claude run one more turn on the same process.
                    self._close_input()
                for emission in self.state.feed(ev):
                    self.emitter.add(emission)
                    if emission[0] == "event" and emission[1]["type"] == "tool_use":
                        log.info("job #%s tool: %s", self.job["id"], describe_tool(emission[1]["data"]))
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.kill("timeout")
                proc.wait(timeout=10)
        finally:
            self._done.set()
            self._close_input()
            if proc.poll() is None:
                self._terminate(proc)
            for path in self._cleanup:
                Path(path).unlink(missing_ok=True)
        for t in threads:
            t.join(timeout=5)
        self.emitter.final_flush()
        self._finish(proc.returncode, settings)

    def _close_input(self) -> None:
        with self._input_lock:
            if not self._input_open:
                return
            self._input_open = False
            try:
                if self.proc is not None and self.proc.stdin is not None:
                    self.proc.stdin.close()
            except OSError:
                pass

    def _on_replay(self) -> None:
        """claude read one of our input messages: the first is the prompt, later ones are mid-turn messages."""
        if not self._replay_seen:
            self._replay_seen = True
            return
        with self._input_lock:
            qid = self._delivered.popleft() if self._delivered else None
        if qid is not None and self.state is not None:
            self.emitter.add_event("user_note", {"queue_id": qid, "at": self.state.text_total})

    def _deliver_inbox(self) -> None:
        """Hands messages queued on the server to the running claude (read at its next step)."""
        if not self._inbox_ok or not self._input_open or not self._replay_seen:
            return
        with self._input_lock:
            if not self._input_open:
                return
            try:
                items = self.worker.client.claim_inbox(self.job["id"])
            except BridgeClientError as e:
                if e.status == 404:  # an older server: queued messages wait for the next turn there
                    self._inbox_ok = False
                else:
                    log.debug("inbox poll failed: %s", e)
                return
            for item in items:
                try:
                    images = self._load_images(item.get("files") or [])
                except Exception:
                    log.exception("job #%s: loading a mid-turn image failed", self.job["id"])
                    images = []
                try:
                    assert self.proc is not None and self.proc.stdin is not None
                    self.proc.stdin.write(stream_json_user_message(item.get("text") or "", images))
                    self.proc.stdin.flush()
                    self._delivered.append(int(item["id"]))
                    log.info("job #%s: handed a mid-turn message to claude (%d chars)", self.job["id"], len(item.get("text") or ""))
                except (OSError, ValueError):
                    log.warning("job #%s: claude closed its input; a mid-turn message was not delivered", self.job["id"])
                    return

    def _drain_stderr(self) -> None:
        proc = self.proc
        if proc is None or proc.stderr is None:
            return
        try:
            for line in proc.stderr:
                self.stderr_tail.append(line.rstrip("\n"))
        except ValueError:
            pass

    def _book_interrupted(self, st: StreamState) -> None:
        """A turn that ends without a usable `result` still spent what it did; read that from its transcript."""
        if not st.session_id:
            return
        try:
            root = self.cfg.local_usage_root
            models = session_usage(st.session_id, self.started_at - 1, Path(root).expanduser() if root else None)
        except Exception:
            log.exception("job #%s: reading the transcript for its usage failed", self.job["id"])
            return
        if not models:
            return
        total = {k: sum(m[k] for m in models) for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")}
        self.emitter.add_event("partial_usage", {**total, "model": models[0]["model"], "by_model": models,
                                                 "reason": self.kill_reason or "error"})
        self.emitter.final_flush()

    def _read_live_usage(self, session_id: str) -> None:
        try:
            root = self.cfg.local_usage_root
            models = session_usage(session_id, self.started_at - 1, Path(root).expanduser() if root else None)
            if models:
                self._live_usage = models
        except Exception:
            log.debug("job #%s: live usage read failed", self.job["id"], exc_info=True)

    def _report_live_usage(self, now: float) -> None:
        """Every live_usage_interval: the turn's spend so far, read off its transcripts in the background (the
        server only learns a turn's cost at its end otherwise; one turn with many subagents can run for an hour)."""
        models, self._live_usage = getattr(self, "_live_usage", None), None
        if models:
            self.emitter.add_event("live_usage", {"by_model": models})
        reader = getattr(self, "_live_reader", None)
        sid = self.state.session_id if self.state else None
        if not sid or self.cfg.live_usage_interval <= 0 or (reader and reader.is_alive()) \
                or now - getattr(self, "_live_at", self.started_at) < self.cfg.live_usage_interval:
            return
        self._live_at = now
        self._live_reader = threading.Thread(target=self._read_live_usage, args=(sid,), daemon=True)
        self._live_reader.start()

    def _supervise(self, start: float) -> None:
        last_poll = time.time()
        while not self._done.wait(0.1):
            now = time.time()
            if self.job.get("kind") == "chat":
                self._report_live_usage(now)
            if self.emitter.due(now):
                self.emitter.flush()
            if self.worker.stopping:
                self.kill("shutdown")
            if self.cfg.chat_timeout and now - start > self.cfg.chat_timeout:
                self.kill("timeout")
            elif self.cfg.idle_timeout and now - self.last_activity > self.cfg.idle_timeout:
                self.kill("idle")
            if now - last_poll >= self.cfg.cancel_poll_interval and self.kill_reason is None:
                last_poll = now
                try:
                    job = self.worker.client.get_job(self.job["id"])
                except BridgeClientError as e:
                    log.debug("cancel poll failed: %s", e)
                    continue
                if job is None or job.get("cancel_requested") or job.get("status") != "running":
                    self.kill("cancel")
                else:
                    if job.get("client_tool_pending"):
                        self.last_activity = now  # waiting on the caller's tool (a build, a test run): not idle
                    self._deliver_inbox()

    # ---------------- kill ----------------

    def kill(self, reason: str) -> None:
        with self._kill_lock:
            if self.kill_reason is not None:
                return
            self.kill_reason = reason
        proc = self.proc
        if proc is not None and proc.poll() is None:
            log.info("job #%s killing claude (%s)", self.job["id"], reason)
            self._terminate(proc)

    def _terminate(self, proc: subprocess.Popen[str]) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return

        def hard_kill() -> None:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

        threading.Timer(self.cfg.kill_grace, hard_kill).start()

    # ---------------- finish ----------------

    def _finish(self, returncode: int | None, settings: dict[str, Any]) -> None:
        st = self.state
        assert st is not None
        jid = self.job["id"]
        effort = settings.get("effort") or None
        summary = st.summary(effort=effort)
        stderr = cli_errors(self.stderr_tail)[-400:]
        failed = st.result is None or st.result.get("is_error")
        if failed and self.kill_reason is None and self.job["payload"].get("session_id") and not st.text_total \
                and not settings.get("system") and LOST_SESSION.search(f"{(st.result or {}).get('result') or ''}\n{stderr}"):
            self._lost = True  # run() starts over
            return
        if self.kill_reason is not None or st.result is None or st.result.get("is_error"):
            self._book_interrupted(st)

        if self.kill_reason == "cancel":
            self.worker._safe_finish(
                jid, ok=False, cancelled=True, session_id=st.session_id, result=json.dumps(summary, ensure_ascii=False)
            )
            return
        if self.kill_reason in ("timeout", "idle"):
            who = self.assistant_name
            error = (f"{who} 已 {fmt_span(self.cfg.idle_timeout)}没有任何进展，已停止" if self.kill_reason == "idle"
                     else f"{who} 运行超过 {fmt_span(self.cfg.chat_timeout)}上限，已停止")
            self.worker._safe_finish(jid, ok=False, error=error + "（发「继续」可以接着做）", error_kind="timeout",
                                     session_id=st.session_id)
            return
        if self.kill_reason == "shutdown":
            self.worker._safe_finish(jid, ok=False, error="helper 重启 / 停止", error_kind="worker", session_id=st.session_id)
            return
        if st.result is None:
            self.worker._safe_finish(
                jid, ok=False, error=f"claude 未返回 result（exit {returncode}）：{stderr or '无 stderr'}", error_kind="claude"
            )
            return
        if st.result.get("is_error") and st.result.get("subtype") == "error_max_turns":
            n = int(settings.get("max_turns") or self.cfg.max_turns)
            self.worker._safe_finish(
                jid, ok=False, error=f"这次已用满单次最多 {n} 轮工具调用，先停在这里（发「继续」接着做，"
                                     "或在设置里调高「单次最多工具轮数」）", error_kind="max_turns", session_id=st.session_id,
            )
            return
        if st.result.get("is_error"):
            msg = str(st.result.get("result") or stderr or "未知错误")
            low = msg.lower()
            bad_session = bool(self.job["payload"].get("session_id")) and ("session" in low or "resume" in low)
            self.worker._safe_finish(
                jid, ok=False, error=f"{self.assistant_name} 返回错误：{msg}", error_kind="bad_session" if bad_session else "claude",
                reset_session=bad_session,
            )
            return

        self.emitter.add_event("usage", st.usage_data())
        self.emitter.final_flush()
        # refresh the session's context breakdown (local, free) so the UI shows the post-turn composition
        ephemeral = bool((self.job.get("payload") or {}).get("ephemeral"))
        # the page's context panel; a Messages-API turn (the caller's own system prompt) has no page to show it on
        report = (self.worker.context_report(st.session_id, settings, cfg=self.cfg)
                  if st.session_id and not ephemeral and not settings.get("system") else None)
        summary["context"] = report
        self.worker._safe_finish(
            jid, ok=True, result=json.dumps(summary, ensure_ascii=False), session_id=st.session_id, context=report
        )
        try:
            self.worker.hooks.on_chat_finished(self.job, st.text, summary)
        except Exception:
            log.exception("hooks.on_chat_finished failed")
