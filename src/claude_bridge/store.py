"""SQLite persistence for threads / messages / events / jobs.

Works on its own connection (``BridgeStore(path)``) or on a connection the host already holds
(``BridgeStore(conn=..., lock=...)``). In the shared case nothing about the connection is changed:
no PRAGMAs, no ``row_factory`` — every query sets ``sqlite3.Row`` on its own cursor.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MESSAGE_STATUSES = ("pending", "streaming", "done", "error", "cancelled")
INFLIGHT = ("pending", "streaming")
# threads of one-off (`ephemeral`) browser sends: hidden from thread lists, deleted when idle (see service.purge_ephemeral)
EPHEMERAL_KEY_PREFIX = "ephemeral:"
JOB_STATUSES = ("queued", "running", "done", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bridge_threads (
  id         TEXT PRIMARY KEY,
  owner      TEXT NOT NULL DEFAULT '',
  scope      TEXT NOT NULL DEFAULT '',
  key        TEXT NOT NULL DEFAULT '',
  title      TEXT NOT NULL DEFAULT '',
  pinned     INTEGER NOT NULL DEFAULT 0,
  session_id TEXT,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_threads_scope ON bridge_threads(scope, key);

CREATE TABLE IF NOT EXISTS bridge_messages (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  thread     TEXT NOT NULL,
  role       TEXT NOT NULL CHECK (role IN ('user','assistant','system')),
  content    TEXT NOT NULL DEFAULT '',
  status     TEXT NOT NULL DEFAULT 'done' CHECK (status IN ('pending','streaming','done','error','cancelled')),
  rev        INTEGER NOT NULL DEFAULT 0,
  job_id     INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_messages_thread ON bridge_messages(thread, id);
CREATE INDEX IF NOT EXISTS idx_bridge_messages_job ON bridge_messages(job_id);

CREATE TABLE IF NOT EXISTS bridge_events (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id INTEGER NOT NULL,
  seq        INTEGER NOT NULL,
  type       TEXT NOT NULL,
  data       TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_events_msg ON bridge_events(message_id, seq);

CREATE TABLE IF NOT EXISTS bridge_jobs (
  id               INTEGER PRIMARY KEY AUTOINCREMENT,
  kind             TEXT NOT NULL,
  payload          TEXT NOT NULL DEFAULT '{}',
  status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued','running','done','failed','cancelled')),
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  result           TEXT,
  error            TEXT,
  worker           TEXT,
  created_at       TEXT NOT NULL DEFAULT (datetime('now')),
  started_at       TEXT,
  heartbeat_at     TEXT,
  finished_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_bridge_jobs_status ON bridge_jobs(status, id);

CREATE TABLE IF NOT EXISTS bridge_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- uploaded images: bytes live on disk as <files_dir>/<fname>; message_id is NULL until the message is sent
CREATE TABLE IF NOT EXISTS bridge_files (
  id         TEXT PRIMARY KEY,
  owner      TEXT NOT NULL DEFAULT '',
  thread     TEXT,
  message_id INTEGER,
  name       TEXT NOT NULL DEFAULT '',
  mime       TEXT NOT NULL,
  size       INTEGER NOT NULL DEFAULT 0,
  fname      TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_files_msg ON bridge_files(message_id);
CREATE INDEX IF NOT EXISTS idx_bridge_files_thread ON bridge_files(thread);

-- what each finished turn cost, by owner; kept when a thread is deleted so quotas can't be reset that way
CREATE TABLE IF NOT EXISTS bridge_usage (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  owner         TEXT NOT NULL DEFAULT '',
  thread        TEXT,
  message_id    INTEGER,
  job_id        INTEGER,
  kind          TEXT NOT NULL DEFAULT 'chat',
  cost_usd      REAL NOT NULL DEFAULT 0,
  input_tokens  INTEGER,
  output_tokens INTEGER,
  cache_read_tokens  INTEGER,
  cache_write_tokens INTEGER,
  model         TEXT,
  created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_usage_owner ON bridge_usage(owner, created_at);
CREATE INDEX IF NOT EXISTS idx_bridge_usage_time ON bridge_usage(created_at);

-- the worker machine's whole Claude Code use (its transcripts), absolute totals per minute, source and model
-- ('bridge' = sessions the bridge ran, 'local' = everything else on that machine)
CREATE TABLE IF NOT EXISTS bridge_machine_usage (
  bucket             TEXT NOT NULL,
  source             TEXT NOT NULL,
  model              TEXT NOT NULL DEFAULT '',
  cost_usd           REAL NOT NULL DEFAULT 0,
  input_tokens       INTEGER NOT NULL DEFAULT 0,
  output_tokens      INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  requests           INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (bucket, source, model)
);
-- 0.7 kept these per minute and source only; the worker re-sends its last 8 days per model on restart
DROP TABLE IF EXISTS bridge_local_usage;

-- account-wide utilization as the server reported it over time (per turn and from `/usage`), for calibration
CREATE TABLE IF NOT EXISTS bridge_util_samples (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  at          REAL NOT NULL,
  window      TEXT NOT NULL,
  utilization REAL NOT NULL,
  resets_at   REAL,
  source      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bridge_util_samples ON bridge_util_samples(window, at);

-- Code-mode projects: directories on the worker's machine (git init / git clone), one row per owner + name
CREATE TABLE IF NOT EXISTS bridge_client_tools (
  job_id INTEGER NOT NULL, call_id TEXT NOT NULL, message_id INTEGER NOT NULL,
  request TEXT NOT NULL, result TEXT, deadline REAL NOT NULL,
  PRIMARY KEY(job_id,call_id)
);
CREATE INDEX IF NOT EXISTS idx_bridge_client_tools_message ON bridge_client_tools(message_id);

CREATE TABLE IF NOT EXISTS bridge_projects (
  owner      TEXT NOT NULL DEFAULT '',
  name       TEXT NOT NULL,
  source     TEXT NOT NULL DEFAULT '',
  status     TEXT NOT NULL DEFAULT 'creating' CHECK (status IN ('creating','ready','failed','deleting')),
  error      TEXT,
  info       TEXT NOT NULL DEFAULT '{}',
  job_id     INTEGER,
  created_at TEXT NOT NULL DEFAULT (datetime('now')),
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (owner, name)
);

-- messages sent while a turn is still running: handed to that turn at its next step, or opened as the next turn
CREATE TABLE IF NOT EXISTS bridge_queue (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  thread     TEXT NOT NULL,
  owner      TEXT NOT NULL DEFAULT '',
  text       TEXT NOT NULL DEFAULT '',
  files      TEXT NOT NULL DEFAULT '[]',
  urgent     INTEGER NOT NULL DEFAULT 0,
  delivered  INTEGER NOT NULL DEFAULT 0,  -- job id it was written to (claude reads it at its next step); 0 = waiting
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_bridge_queue_thread ON bridge_queue(thread, id);
"""

# indexes on migrated columns: created after MIGRATIONS so an old file has the column by then
POST_MIGRATION = """
CREATE INDEX IF NOT EXISTS idx_bridge_threads_owner ON bridge_threads(owner, scope, key);
"""

# (table, column, DDL) — applied when the column is missing; the usual idiom for hosts that share the file.
MIGRATIONS: list[tuple[str, str, str]] = [
    ("bridge_threads", "owner", "ALTER TABLE bridge_threads ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
    ("bridge_files", "owner", "ALTER TABLE bridge_files ADD COLUMN owner TEXT NOT NULL DEFAULT ''"),
    ("bridge_usage", "cache_read_tokens", "ALTER TABLE bridge_usage ADD COLUMN cache_read_tokens INTEGER"),
    ("bridge_usage", "cache_write_tokens", "ALTER TABLE bridge_usage ADD COLUMN cache_write_tokens INTEGER"),
]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def utc_text(ts: float) -> str:
    """Epoch seconds → the `YYYY-MM-DD HH:MM:SS` UTC text every created_at column uses."""
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d %H:%M:%S")


def auto_title(text: str, limit: int = 30) -> str:
    line = next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")
    line = line.strip("，。：:；;,.!?！？ ")
    return line[:limit] + ("…" if len(line) > limit else "")


def _job(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    try:
        row["payload"] = json.loads(row.get("payload") or "{}")
    except json.JSONDecodeError:
        row["payload"] = {}
    row["cancel_requested"] = bool(row.get("cancel_requested"))
    return row


def public_file(row: dict[str, Any]) -> dict[str, Any]:
    """What browsers and job payloads see of a file (no disk path)."""
    return {"id": row["id"], "name": row.get("name") or "", "mime": row["mime"], "size": row.get("size") or 0}


# Raw `content_stream` rows (the CLI's partial messages) are only rendered for thinking blocks; text and tool
# deltas are already in the message content. Reading every one made a long thread's snapshot tens of MB.
_EVENTS_FOR_PAGE = (
    "(type != 'content_stream' OR data LIKE '%thinking%' OR data LIKE '%signature_delta%' "
    "OR data LIKE '%content_block_stop%')"
)
_THINKING_BLOCKS = ("thinking", "redacted_thinking")


def compact_stream_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A finished message's `content_stream` rows → one start (with the whole thinking text) and one stop per
    thinking block; other blocks' stream rows are dropped. A signature becomes a presence marker."""
    out: list[dict[str, Any]] = []
    open_: dict[tuple[str, int], dict[str, Any]] = {}
    for ev in events:
        if ev.get("type") != "content_stream":
            out.append(ev)
            continue
        d = ev.get("data") or {}
        e = d.get("event") or {}
        key = (d.get("native_message_id") or "", int(e.get("index", 0) or 0))
        kind = e.get("type")
        if kind == "content_block_start" and (e.get("content_block") or {}).get("type") in _THINKING_BLOCKS:
            block = dict(e["content_block"])
            block.pop("signature", None)
            start = {**ev, "data": {**d, "event": {**e, "content_block": block}}}
            open_[key] = start
            out.append(start)
        elif kind == "content_block_delta" and key in open_:
            delta = e.get("delta") or {}
            block = open_[key]["data"]["event"]["content_block"]
            if delta.get("type") == "thinking_delta":
                block["thinking"] = (block.get("thinking") or "") + (delta.get("thinking") or "")
            elif delta.get("type") == "signature_delta" and delta.get("signature"):
                block["signed"] = True
        elif kind == "content_block_stop" and key in open_:
            start = open_.pop(key)
            if start["data"]["event"]["content_block"].pop("signed", False):
                out.append({**ev, "data": {**d, "event": {"type": "content_block_delta", "index": key[1],
                                                         "delta": {"type": "signature_delta", "signature": "1"}}}})
            out.append(ev)
    return out


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _event(row: dict[str, Any]) -> dict[str, Any]:
    row = dict(row)
    try:
        row["data"] = json.loads(row.get("data") or "{}")
    except json.JSONDecodeError:
        row["data"] = {}
    return row


log = logging.getLogger(__name__)

class _Done:
    """A finished statement: its rows (sqlite3.Row), rowcount and lastrowid; the cursor is already closed."""

    __slots__ = ("_rows", "rowcount", "lastrowid")

    def __init__(self, rows: list[sqlite3.Row], rowcount: int, lastrowid: int | None) -> None:
        self._rows, self.rowcount, self.lastrowid = rows, rowcount, lastrowid

    def fetchone(self) -> sqlite3.Row | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[sqlite3.Row]:
        return list(self._rows)

    def __iter__(self):
        return iter(self._rows)


class BridgeStore:
    def __init__(
        self,
        path: str | Path | None = None,
        *,
        conn: sqlite3.Connection | None = None,
        lock: threading.RLock | None = None,
    ) -> None:
        if (path is None) == (conn is None):
            raise ValueError("pass exactly one of path / conn")
        self._owns_conn = conn is None
        if conn is None:
            p = str(path)
            if p != ":memory:":
                Path(p).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(p, check_same_thread=False, isolation_level=None)
            conn.execute("PRAGMA busy_timeout=5000")
            if p != ":memory:":
                conn.execute("PRAGMA journal_mode=WAL")
        self.conn = conn
        self.lock = lock or threading.RLock()
        self._tx_depth = 0  # transaction() nesting on this store (the lock keeps it to one thread at a time)
        self._job_cond = threading.Condition()
        with self.lock:
            self.conn.executescript(SCHEMA)
            for table, col, ddl in MIGRATIONS:
                cols = [r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")]
                if col not in cols:
                    self.conn.execute(ddl)
            self.conn.executescript(POST_MIGRATION)

    def close(self) -> None:
        if self._owns_conn:
            with self.lock:
                self.conn.close()

    def init_client_tools(self) -> None:
        self._x('''CREATE TABLE IF NOT EXISTS bridge_client_tools (
          job_id INTEGER NOT NULL, call_id TEXT NOT NULL, message_id INTEGER NOT NULL,
          request TEXT NOT NULL, result TEXT, deadline REAL NOT NULL,
          PRIMARY KEY(job_id,call_id))''')

    def client_tool_call(self, job_id: int, call_id: str) -> dict[str, Any] | None:
        row = self._one('SELECT * FROM bridge_client_tools WHERE job_id=? AND call_id=?',(job_id,call_id))
        if row:
            row['request'] = json.loads(row['request'])
            row['result'] = json.loads(row['result']) if row['result'] is not None else None
        return row

    def add_client_tool_call(self, job_id: int, call_id: str, message_id: int, request: dict, deadline: float) -> None:
        self._x('INSERT INTO bridge_client_tools(job_id,call_id,message_id,request,deadline) VALUES(?,?,?,?,?)',
                (job_id,call_id,message_id,json.dumps(request,ensure_ascii=False,sort_keys=True),deadline))

    def save_client_tool_result(self, job_id: int, call_id: str, result: dict) -> None:
        self._x('UPDATE bridge_client_tools SET result=? WHERE job_id=? AND call_id=?',
                (json.dumps(result,ensure_ascii=False,sort_keys=True),job_id,call_id))

    def pending_client_tools(self, thread_id: str, now: float) -> list[dict[str, Any]]:
        rows = self._q('''SELECT c.* FROM bridge_client_tools c JOIN bridge_messages m ON m.id=c.message_id
            JOIN bridge_jobs j ON j.id=c.job_id WHERE m.thread=? AND c.result IS NULL AND c.deadline>?
            AND j.status='running' AND j.cancel_requested=0 ORDER BY c.rowid''',(thread_id,now))
        return [{**json.loads(row['request']),'message_id':row['message_id'],'job_id':row['job_id'],
                 'deadline':row['deadline']} for row in rows]

    # ---------------- plumbing ----------------

    def _heal(self) -> None:
        """Outside any transaction() of ours the connection must be in autocommit. If it isn't, a transaction was
        left open (a statement nobody stepped to the end, a failed COMMIT): every later write would pile up in it,
        visible on this connection only and rolled back when the process exits. Commit it now instead."""
        if self._owns_conn and not self._tx_depth and self.conn.in_transaction:
            log.error("store: a transaction was left open outside transaction(); committing it")
            self.conn.execute("COMMIT")

    def _q(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.lock:
            self._heal()
            cur = self.conn.cursor()
            cur.row_factory = sqlite3.Row
            try:
                return [dict(r) for r in cur.execute(sql, params).fetchall()]
            finally:
                cur.close()

    def _one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self._q(sql, params)
        return rows[0] if rows else None

    def _x(self, sql: str, params: tuple = ()) -> _Done:
        """Run one statement to the end and hand back its rows / rowcount / lastrowid. The cursor is closed here:
        a live cursor (an INSERT … RETURNING read with fetchone(), kept alive by a traceback) would hold the
        autocommit transaction open, and everything written after it would never reach the file."""
        with self.lock:
            self._heal()
            cur = self.conn.cursor()
            cur.row_factory = sqlite3.Row
            try:
                cur.execute(sql, params)
                rows = cur.fetchall() if cur.description else []
                return _Done(rows, cur.rowcount, cur.lastrowid)
            finally:
                cur.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group statements atomically; safe to nest inside a host transaction."""
        with self.lock:
            if self._tx_depth or (self.conn.in_transaction and not self._owns_conn):  # nested, or the host's transaction
                self._tx_depth += 1
                try:
                    yield
                finally:
                    self._tx_depth -= 1
                return
            self._heal()
            self.conn.execute("BEGIN")
            self._tx_depth = 1
            try:
                yield
            except BaseException:
                self._tx_depth = 0
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            self._tx_depth = 0
            try:
                self.conn.execute("COMMIT")
            except BaseException:
                # never leave it open: later writes would silently join it and be lost on exit
                if self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise

    # ---------------- meta ----------------

    def get_meta(self, key: str) -> str | None:
        row = self._one("SELECT value FROM bridge_meta WHERE key=?", (key,))
        return row["value"] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self._x("DELETE FROM bridge_meta WHERE key=?", (key,))
            return
        self._x(
            "INSERT INTO bridge_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )

    # ---------------- threads ----------------

    def create_thread(
        self, thread_id: str, *, scope: str = "", key: str = "", title: str = "", owner: str = ""
    ) -> dict[str, Any]:
        now = _now()
        self._x(
            "INSERT INTO bridge_threads(id, owner, scope, key, title, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (thread_id, owner, scope, key, title, now, now),
        )
        return self.get_thread(thread_id) or {}

    def get_thread(self, thread_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bridge_threads WHERE id=?", (thread_id,))
        return self._thread(row) if row else None

    def find_thread(self, scope: str, key: str, owner: str = "") -> str | None:
        row = self._one(
            "SELECT id FROM bridge_threads WHERE owner=? AND scope=? AND key=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (owner, scope, key),
        )
        return row["id"] if row else None

    def threads(self, scope: str | None = None, owner: str = "") -> list[dict[str, Any]]:
        where, params = ("WHERE t.owner=? AND t.scope=?", (owner, scope)) if scope is not None else ("WHERE t.owner=?", (owner,))
        where += f" AND t.key NOT LIKE '{EPHEMERAL_KEY_PREFIX}%'"
        rows = self._q(
            f"""
            SELECT t.*,
              (SELECT COUNT(*) FROM bridge_messages m WHERE m.thread=t.id) AS n,
              (SELECT substr(m.content, 1, 80) FROM bridge_messages m
                 WHERE m.thread=t.id AND m.role IN ('user','assistant') ORDER BY m.id DESC LIMIT 1) AS preview,
              (SELECT m.content FROM bridge_messages m WHERE m.thread=t.id AND m.role='user' ORDER BY m.id LIMIT 1) AS first_user
            FROM bridge_threads t {where}
            ORDER BY t.pinned DESC, t.updated_at DESC, t.created_at DESC, t.rowid DESC
            """,
            params,
        )
        out = []
        for r in rows:
            first_user = r.pop("first_user", None)
            t = self._thread(r)
            if not t["title"] and first_user:
                t["title"] = auto_title(first_user)
            t["preview"] = t.get("preview") or ""
            out.append(t)
        return out

    def update_thread(
        self,
        thread_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
        session_id: str | None | type[Ellipsis] = Ellipsis,
    ) -> None:
        sets: list[str] = []
        params: list[Any] = []
        if title is not None:
            sets.append("title=?")
            params.append(title)
        if pinned is not None:
            sets.append("pinned=?")
            params.append(1 if pinned else 0)
        if session_id is not Ellipsis:
            sets.append("session_id=?")
            params.append(session_id)
        if not sets:
            return
        params.append(thread_id)
        self._x(f"UPDATE bridge_threads SET {', '.join(sets)} WHERE id=?", tuple(params))

    def idle_threads_with_key_prefix(self, prefix: str, idle_seconds: int) -> list[str]:
        """Threads whose key starts with `prefix`, with no message pending or streaming, untouched for `idle_seconds`
        (last thread or message update)."""
        cutoff = datetime.fromtimestamp(datetime.now(UTC).timestamp() - idle_seconds, UTC).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._q(
            "SELECT t.id FROM bridge_threads t WHERE t.key LIKE ? AND t.updated_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM bridge_messages m WHERE m.thread=t.id AND (m.status IN (?,?) OR m.updated_at >= ?))",
            (prefix.replace("%", "") + "%", cutoff, *INFLIGHT, cutoff),
        )
        return [r["id"] for r in rows]

    def touch_thread(self, thread_id: str) -> None:
        self._x("UPDATE bridge_threads SET updated_at=? WHERE id=?", (_now(), thread_id))

    def delete_thread(self, thread_id: str) -> int:
        with self.transaction():
            self._x('DELETE FROM bridge_client_tools WHERE message_id IN (SELECT id FROM bridge_messages WHERE thread=?)',
                    (thread_id,))
            n = self._x("SELECT COUNT(*) AS n FROM bridge_messages WHERE thread=?", (thread_id,)).fetchone()["n"]
            self._x(
                "DELETE FROM bridge_events WHERE message_id IN (SELECT id FROM bridge_messages WHERE thread=?)",
                (thread_id,),
            )
            self._x("DELETE FROM bridge_messages WHERE thread=?", (thread_id,))
            self._x("DELETE FROM bridge_queue WHERE thread=?", (thread_id,))
            self._x("DELETE FROM bridge_threads WHERE id=?", (thread_id,))
        return int(n)

    @staticmethod
    def _thread(row: dict[str, Any]) -> dict[str, Any]:
        row = dict(row)
        row["pinned"] = bool(row.get("pinned"))
        return row

    # ---------------- messages ----------------

    def add_message(
        self, thread: str, role: str, content: str = "", status: str = "done", job_id: int | None = None
    ) -> dict[str, Any]:
        now = _now()
        cur = self._x(
            "INSERT INTO bridge_messages(thread, role, content, status, job_id, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?) RETURNING *",
            (thread, role, content, status, job_id, now, now),
        )
        row = dict(cur.fetchone())
        row["events"] = []
        row["files"] = []
        return row

    def get_message(self, message_id: int, *, with_events: bool = True) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bridge_messages WHERE id=?", (message_id,))
        if not row:
            return None
        if with_events:
            row["events"] = self.events(message_id)
        row["files"] = self.files_for_messages([message_id]).get(message_id, [])
        return row

    def messages(
        self, thread: str, after_id: int = 0, limit: int = 200, *, with_events: bool = True, tail: bool = False,
        before_id: int = 0,
    ) -> list[dict[str, Any]]:
        """`tail=True` returns the newest `limit` rows (still ascending) instead of the oldest; `before_id` keeps
        only rows older than that message (a page further up a long thread)."""
        upper = " AND id<?" if before_id else ""
        params: tuple = (thread, after_id, *((before_id,) if before_id else ()), limit)
        if tail:
            sql = (
                f"SELECT * FROM (SELECT * FROM bridge_messages WHERE thread=? AND id>?{upper} ORDER BY id DESC LIMIT ?) "
                "ORDER BY id"
            )
        else:
            sql = f"SELECT * FROM bridge_messages WHERE thread=? AND id>?{upper} ORDER BY id LIMIT ?"
        rows = self._q(sql, params)
        if with_events and rows:
            ids = [r["id"] for r in rows]
            evs = self._q(
                f"SELECT * FROM bridge_events WHERE message_id IN ({','.join('?' * len(ids))}) "
                f"AND {_EVENTS_FOR_PAGE} ORDER BY id",
                tuple(ids),
            )
            by_msg: dict[int, list[dict[str, Any]]] = {i: [] for i in ids}
            for e in evs:
                by_msg[e["message_id"]].append(_event(e))
            for r in rows:
                live = r["status"] in ("pending", "streaming")
                r["events"] = by_msg[r["id"]] if live else compact_stream_events(by_msg[r["id"]])
        if rows:
            files = self.files_for_messages([r["id"] for r in rows])
            for r in rows:
                r["files"] = files.get(r["id"], [])
        return rows

    def _compact_quietly(self, message_id: int) -> None:
        try:
            self.compact_message_stream(message_id)
        except Exception:  # an optimisation: never let it fail anything
            log.exception("compacting the stream of message %s failed", message_id)

    def has_older(self, thread: str, message_id: int) -> bool:
        return self._one("SELECT 1 AS x FROM bridge_messages WHERE thread=? AND id<? LIMIT 1", (thread, message_id)) is not None

    def compact_message_stream(self, message_id: int, min_rows: int = 50) -> int:
        """Once a message is finished, its raw `content_stream` rows (one per streamed token) are only read for
        thinking blocks: keep one start row carrying the whole thinking text, one signature marker and the stop
        row per thinking block, drop the rest. What a page renders stays the same (see compact_stream_events);
        reopening a long thread no longer re-assembles hundreds of thousands of deltas. Returns rows deleted."""
        rows = self._q("SELECT id, data FROM bridge_events WHERE message_id=? AND type='content_stream' ORDER BY id",
                       (message_id,))
        if len(rows) < min_rows:
            return 0
        keep: dict[int, str | None] = {}  # id → new data (None = unchanged)
        open_: dict[tuple[str, int], tuple[int, dict[str, Any], dict[str, Any]]] = {}
        signed: set[tuple[str, int]] = set()

        def start_data(d: dict[str, Any], block: dict[str, Any]) -> str:
            return json.dumps({**d, "event": {**d["event"], "content_block": block}}, ensure_ascii=False)

        for r in rows:
            try:
                d = json.loads(r["data"] or "{}")
            except json.JSONDecodeError:
                continue
            e = d.get("event") or {}
            key = (d.get("native_message_id") or "", int(e.get("index", 0) or 0))
            kind = e.get("type")
            if kind == "content_block_start" and (e.get("content_block") or {}).get("type") in _THINKING_BLOCKS:
                block = dict(e["content_block"])
                block.pop("signature", None)
                open_[key] = (r["id"], d, block)
                keep[r["id"]] = None
            elif kind == "content_block_delta" and key in open_:
                delta = e.get("delta") or {}
                if delta.get("type") == "thinking_delta":
                    open_[key][2]["thinking"] = (open_[key][2].get("thinking") or "") + (delta.get("thinking") or "")
                elif delta.get("type") == "signature_delta" and delta.get("signature") and key not in signed:
                    signed.add(key)
                    keep[r["id"]] = json.dumps({**d, "event": {**e, "delta": {"type": "signature_delta", "signature": "1"}}},
                                               ensure_ascii=False)
            elif kind == "content_block_stop" and key in open_:
                sid, d0, block = open_.pop(key)
                keep[sid] = start_data(d0, block)
                keep[r["id"]] = None
        for sid, d0, block in open_.values():  # a block the stream never closed keeps what it got
            keep[sid] = start_data(d0, block)
        drop = [r["id"] for r in rows if r["id"] not in keep]
        if not drop:
            return 0
        with self.transaction():
            for eid, data in keep.items():
                if data is not None:
                    self._x("UPDATE bridge_events SET data=? WHERE id=?", (data, eid))
            for i in range(0, len(drop), 500):
                part = drop[i:i + 500]
                self._x(f"DELETE FROM bridge_events WHERE id IN ({','.join('?' * len(part))})", tuple(part))
        return len(drop)

    # ---------------- files ----------------

    def add_file(self, file_id: str, *, name: str, mime: str, size: int, fname: str, owner: str = "") -> dict[str, Any]:
        cur = self._x(
            "INSERT INTO bridge_files(id, owner, name, mime, size, fname, created_at) VALUES(?,?,?,?,?,?,?) RETURNING *",
            (file_id, owner, name, mime, size, fname, _now()),
        )
        return dict(cur.fetchone())

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM bridge_files WHERE id=?", (file_id,))

    def attach_files(self, message_id: int, thread: str, ids: list[str]) -> list[dict[str, Any]]:
        """Bind not-yet-sent uploads to a message; returns them in the given order."""
        rows = []
        for fid in ids:
            cur = self._x(
                "UPDATE bridge_files SET message_id=?, thread=? WHERE id=? AND message_id IS NULL RETURNING *",
                (message_id, thread, fid),
            )
            row = cur.fetchone()
            if row:
                rows.append(dict(row))
        return rows

    def files_for_messages(self, ids: list[int]) -> dict[int, list[dict[str, Any]]]:
        if not ids:
            return {}
        rows = self._q(
            f"SELECT * FROM bridge_files WHERE message_id IN ({','.join('?' * len(ids))}) ORDER BY created_at, rowid",
            tuple(ids),
        )
        out: dict[int, list[dict[str, Any]]] = {}
        for r in rows:
            out.setdefault(r["message_id"], []).append(public_file(r))
        return out

    def delete_thread_files(self, thread: str) -> list[str]:
        """Drops the rows; returns the on-disk names for the caller to unlink."""
        with self.transaction():
            names = [r["fname"] for r in self._q("SELECT fname FROM bridge_files WHERE thread=?", (thread,))]
            self._x("DELETE FROM bridge_files WHERE thread=?", (thread,))
        return names

    # ---------------- queue (sent while a turn runs) ----------------

    @staticmethod
    def _queued(row: dict[str, Any]) -> dict[str, Any]:
        return {**row, "files": json.loads(row.get("files") or "[]"), "urgent": bool(row.get("urgent")),
                "delivered": int(row.get("delivered") or 0)}

    def queue_add(self, thread: str, owner: str, text: str, files: list[dict[str, Any]]) -> dict[str, Any]:
        with self.transaction():
            for f in files:  # reserved for this thread; still unattached until the message is delivered
                self._x("UPDATE bridge_files SET thread=? WHERE id=? AND message_id IS NULL", (thread, f["id"]))
            cur = self._x("INSERT INTO bridge_queue(thread, owner, text, files) VALUES(?,?,?,?) RETURNING *",
                          (thread, owner, text, json.dumps(files, ensure_ascii=False)))
            return self._queued(dict(cur.fetchone()))

    def queue(self, thread: str) -> list[dict[str, Any]]:
        return [self._queued(r) for r in self._q("SELECT * FROM bridge_queue WHERE thread=? ORDER BY id", (thread,))]

    def queue_take(self, thread: str) -> list[dict[str, Any]]:
        """Removes and returns the thread's queued messages (oldest first)."""
        with self.transaction():
            rows = self._q("SELECT * FROM bridge_queue WHERE thread=? ORDER BY id", (thread,))
            if rows:
                self._x(f"DELETE FROM bridge_queue WHERE id IN ({','.join('?' * len(rows))})", tuple(r["id"] for r in rows))
        return [self._queued(r) for r in rows]

    def queue_deliver(self, thread: str, job_id: int) -> list[dict[str, Any]]:
        """Marks the waiting (non-urgent) messages as written to `job_id`'s claude; returns them."""
        with self.transaction():
            rows = self._q("SELECT * FROM bridge_queue WHERE thread=? AND urgent=0 AND delivered=0 ORDER BY id", (thread,))
            if rows:
                self._x(f"UPDATE bridge_queue SET delivered=? WHERE id IN ({','.join('?' * len(rows))})",
                        (job_id, *(r["id"] for r in rows)))
        return [self._queued({**r, "delivered": job_id}) for r in rows]

    def queue_consume(self, queue_id: int, job_id: int) -> dict[str, Any] | None:
        """Claude has read it: it leaves the queue (it lives on in the reply as a note)."""
        cur = self._x("DELETE FROM bridge_queue WHERE id=? AND delivered=? RETURNING *", (queue_id, job_id))
        row = cur.fetchone()
        return self._queued(dict(row)) if row else None

    def queue_undeliver(self, job_id: int) -> int:
        return self._x("UPDATE bridge_queue SET delivered=0 WHERE delivered=?", (job_id,)).rowcount

    def queue_remove(self, thread: str, queue_id: int) -> dict[str, Any] | None:
        cur = self._x("DELETE FROM bridge_queue WHERE id=? AND thread=? AND delivered=0 RETURNING *", (queue_id, thread))
        row = cur.fetchone()
        return self._queued(dict(row)) if row else None

    def queue_mark_urgent(self, thread: str) -> int:
        return self._x("UPDATE bridge_queue SET urgent=1 WHERE thread=?", (thread,)).rowcount

    def purge_orphans(self, older_than_seconds: int) -> list[str]:
        """Uploads never attached to a message (the user removed them or never hit send)."""
        cutoff = datetime.fromtimestamp(datetime.now(UTC).timestamp() - older_than_seconds, UTC).strftime("%Y-%m-%d %H:%M:%S")
        with self.transaction():
            names = [r["fname"] for r in self._q(
                "SELECT fname FROM bridge_files WHERE message_id IS NULL AND created_at < ?", (cutoff,))]
            self._x("DELETE FROM bridge_files WHERE message_id IS NULL AND created_at < ?", (cutoff,))
        return names

    def inflight(self, thread: str) -> dict[str, Any] | None:
        return self._one(
            "SELECT * FROM bridge_messages WHERE thread=? AND status IN ('pending','streaming') ORDER BY id DESC LIMIT 1",
            (thread,),
        )

    def append_content(self, message_id: int, text: str) -> int:
        cur = self._x(
            "UPDATE bridge_messages SET content=content||?, rev=rev+1, updated_at=? WHERE id=? RETURNING rev",
            (text, _now(), message_id),
        )
        row = cur.fetchone()
        return int(row["rev"]) if row else 0

    def set_status(self, message_id: int, status: str, *, append: str | None = None) -> int:
        """rev only moves when content changes, so clients can treat it as a pure content cursor."""
        if append:
            sql = "UPDATE bridge_messages SET status=?, content=content||?, rev=rev+1, updated_at=? WHERE id=? RETURNING rev"
            params: tuple = (status, append, _now(), message_id)
        else:
            sql = "UPDATE bridge_messages SET status=?, updated_at=? WHERE id=? RETURNING rev"
            params = (status, _now(), message_id)
        row = self._x(sql, params).fetchone()
        if status in ("done", "error", "cancelled"):
            threading.Thread(target=self._compact_quietly, args=(message_id,), daemon=True,
                             name=f"compact-{message_id}").start()
        return int(row["rev"]) if row else 0

    def open_jobs(self, kind: str = "chat") -> list[dict[str, Any]]:
        """Queued and running jobs of one kind (oldest first)."""
        return [_job(r) for r in self._q(
            "SELECT * FROM bridge_jobs WHERE status IN ('queued','running') AND kind=? ORDER BY id", (kind,))]

    def running_count(self, owner: str, kind: str = "chat") -> int:
        row = self._one("SELECT COUNT(*) AS n FROM bridge_jobs WHERE status='running' AND kind=? "
                        "AND json_extract(payload, '$.owner')=?", (kind, owner))
        return int(row["n"]) if row else 0

    def latest_model_like(self, family: str) -> str | None:
        """The full id the CLI last reported for a model alias (opus → claude-opus-5-5), from any turn."""
        row = self._one("SELECT json_extract(data, '$.model') AS m FROM bridge_events WHERE type='init' "
                        "AND json_extract(data, '$.model') LIKE ? ORDER BY id DESC LIMIT 1", (f"%{family}%",))
        return row["m"] if row and row["m"] else None

    def last_model(self, thread: str) -> str | None:
        """The model the thread's latest turn reported (its init event)."""
        row = self._one("SELECT e.data FROM bridge_events e JOIN bridge_messages m ON m.id=e.message_id "
                        "WHERE m.thread=? AND e.type='init' ORDER BY e.id DESC LIMIT 1", (thread,))
        if not row:
            return None
        try:
            return (json.loads(row["data"]) or {}).get("model") or None
        except (json.JSONDecodeError, AttributeError):
            return None

    def has_answer(self, thread: str, before_id: int) -> bool:
        return self._one("SELECT 1 AS x FROM bridge_messages WHERE thread=? AND id<? AND role='assistant' AND status='done' LIMIT 1",
                         (thread, before_id)) is not None

    def message_by_job(self, job_id: int) -> dict[str, Any] | None:
        return self._one("SELECT * FROM bridge_messages WHERE job_id=? ORDER BY id DESC LIMIT 1", (job_id,))

    def set_message_job(self, message_id: int, job_id: int) -> None:
        self._x("UPDATE bridge_messages SET job_id=? WHERE id=?", (job_id, message_id))

    def orphan_inflight(self) -> list[dict[str, Any]]:
        """In-flight messages whose job is already terminal (or missing) — nothing will ever finish them."""
        return self._q(
            "SELECT m.* FROM bridge_messages m LEFT JOIN bridge_jobs j ON j.id = m.job_id "
            "WHERE m.status IN ('pending','streaming') AND m.job_id IS NOT NULL "
            "AND (j.id IS NULL OR j.status IN ('done','failed','cancelled'))"
        )

    # ---------------- events ----------------

    def add_event(self, message_id: int, type: str, data: dict[str, Any]) -> dict[str, Any]:
        cur = self._x(
            "INSERT INTO bridge_events(message_id, seq, type, data, created_at) VALUES(?, "
            "(SELECT COALESCE(MAX(seq), 0) + 1 FROM bridge_events WHERE message_id=?), ?, ?, ?) RETURNING *",
            (message_id, message_id, type, json.dumps(data, ensure_ascii=False), _now()),
        )
        return _event(dict(cur.fetchone()))

    def events(self, message_id: int, after_id: int = 0) -> list[dict[str, Any]]:
        return [
            _event(r)
            for r in self._q(
                f"SELECT * FROM bridge_events WHERE message_id=? AND id>? AND {_EVENTS_FOR_PAGE} ORDER BY id",
                (message_id, after_id),
            )
        ]

    def last_event_id(self) -> int:
        row = self._one("SELECT COALESCE(MAX(id), 0) AS m FROM bridge_events")
        return int(row["m"]) if row else 0

    # ---------------- jobs ----------------

    def enqueue_job(self, kind: str, payload: dict[str, Any]) -> int:
        cur = self._x(
            "INSERT INTO bridge_jobs(kind, payload, created_at) VALUES(?, ?, ?)",
            (kind, json.dumps(payload, ensure_ascii=False), _now()),
        )
        with self._job_cond:
            self._job_cond.notify_all()
        return int(cur.lastrowid)

    def wait_for_job(self, timeout: float) -> None:
        """Block until enqueue_job is called or timeout passes (missed notifies only cost one timeout)."""
        with self._job_cond:
            self._job_cond.wait(timeout)

    def claim_job(self, worker: str, kinds: list[str] | None = None) -> dict[str, Any] | None:
        where = "status='queued'"
        params: tuple = ()
        if kinds:
            where += f" AND kind IN ({','.join('?' * len(kinds))})"
            params = tuple(kinds)
        now = _now()
        cur = self._x(
            "UPDATE bridge_jobs SET status='running', worker=?, started_at=?, heartbeat_at=? "
            f"WHERE id = (SELECT id FROM bridge_jobs WHERE {where} ORDER BY id LIMIT 1) RETURNING *",
            (worker, now, now, *params),
        )
        row = cur.fetchone()
        return _job(dict(row)) if row else None

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bridge_jobs WHERE id=?", (job_id,))
        return _job(row) if row else None

    def touch_job(self, job_id: int) -> None:
        self._x("UPDATE bridge_jobs SET heartbeat_at=? WHERE id=? AND status='running'", (_now(), job_id))

    def request_cancel(self, job_id: int) -> str:
        with self.lock:
            if self._x(
                "UPDATE bridge_jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'",
                (_now(), job_id),
            ).rowcount:
                return "cancelled"
            if self._x(
                "UPDATE bridge_jobs SET cancel_requested=1 WHERE id=? AND status='running'", (job_id,)
            ).rowcount:
                return "cancelling"
        return "noop"

    def finish_job(self, job_id: int, status: str, result: str | None = None, error: str | None = None) -> None:
        if status not in ("done", "failed", "cancelled"):
            raise ValueError(f"bad terminal status {status!r}")
        self._x(
            "UPDATE bridge_jobs SET status=?, result=?, error=?, finished_at=? WHERE id=?",
            (status, result, error, _now(), job_id),
        )

    def recent_jobs(self, limit: int = 20, owner: str | None = None) -> list[dict[str, Any]]:
        """`owner` given: only jobs that target one of that owner's threads."""
        if owner is None:
            return [_job(r) for r in self._q("SELECT * FROM bridge_jobs ORDER BY id DESC LIMIT ?", (limit,))]
        return [
            _job(r)
            for r in self._q(
                "SELECT * FROM bridge_jobs WHERE json_extract(payload, '$.thread') IN "
                "(SELECT id FROM bridge_threads WHERE owner=?) ORDER BY id DESC LIMIT ?",
                (owner, limit),
            )
        ]

    def count_jobs(self, status: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM bridge_jobs WHERE status=?", (status,))
        return int(row["n"]) if row else 0

    def active_jobs(self, thread: str, kinds: tuple[str, ...]) -> list[dict[str, Any]]:
        """Queued / running jobs of the given kinds whose payload targets `thread` (oldest first)."""
        return [
            _job(r)
            for r in self._q(
                f"SELECT * FROM bridge_jobs WHERE status IN ('queued','running') AND kind IN ({','.join('?' * len(kinds))}) "
                "AND json_extract(payload, '$.thread') = ? ORDER BY id",
                (*kinds, thread),
            )
        ]

    def stale_running(self, seconds: int) -> list[dict[str, Any]]:
        return [
            _job(r)
            for r in self._q(
                "SELECT * FROM bridge_jobs WHERE status='running' "
                "AND COALESCE(heartbeat_at, started_at) < datetime('now', ?)",
                (f"-{int(seconds)} seconds",),
            )
        ]

    # ---------------- usage ledger ----------------

    def add_usage(
        self,
        owner: str,
        *,
        cost_usd: float,
        thread: str | None = None,
        message_id: int | None = None,
        job_id: int | None = None,
        kind: str = "chat",
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        model: str | None = None,
    ) -> None:
        self._x(
            "INSERT INTO bridge_usage(owner, thread, message_id, job_id, kind, cost_usd, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens, model, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (owner, thread, message_id, job_id, kind, float(cost_usd or 0), input_tokens, output_tokens,
             cache_read_tokens, cache_write_tokens, model, _now()),
        )

    def usage_by_thread(self, owner: str) -> dict[str, float]:
        rows = self._q("SELECT thread, SUM(cost_usd) AS c FROM bridge_usage WHERE owner=? AND thread IS NOT NULL GROUP BY thread", (owner,))
        return {r["thread"]: float(r["c"] or 0) for r in rows}

    def usage_rows_with_events(self) -> list[dict[str, Any]]:
        """Ledger rows joined to the turn's `usage` event (for re-pricing rows booked from total_cost_usd)."""
        return self._q(
            "SELECT u.id, u.kind, u.job_id, u.model, e.data AS usage FROM bridge_usage u "
            "LEFT JOIN bridge_events e ON e.message_id = u.message_id AND e.type = 'usage'"
        )

    def set_usage_cost(self, row_id: int, cost_usd: float, **tokens: int | None) -> None:
        cols = ", ".join(f"{k}=?" for k in tokens)
        self._x(f"UPDATE bridge_usage SET cost_usd=?{', ' + cols if cols else ''} WHERE id=?",
                (float(cost_usd), *tokens.values(), row_id))

    def usage_totals(self, since: str, owner: str | None = None) -> dict[str, dict[str, Any]]:
        """{owner: {cost_usd, turns}} for rows at or after `since` (UTC text)."""
        where, params = ("created_at >= ?", (since,)) if owner is None else ("created_at >= ? AND owner=?", (since, owner))
        rows = self._q(
            f"SELECT owner, COALESCE(SUM(cost_usd), 0) AS cost_usd, COUNT(*) AS turns FROM bridge_usage WHERE {where} GROUP BY owner",
            params,
        )
        return {r["owner"]: {"cost_usd": float(r["cost_usd"]), "turns": int(r["turns"])} for r in rows}

    # ---------------- machine-wide use / utilization samples ----------------

    def upsert_local_usage(self, rows: list[dict[str, Any]]) -> None:
        cols = ("cost_usd", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "requests")
        with self.transaction():
            for r in rows:
                self._x(
                    f"INSERT INTO bridge_machine_usage(bucket, source, model, {', '.join(cols)}) VALUES(?,?,?,{','.join('?' * len(cols))}) "
                    f"ON CONFLICT(bucket, source, model) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols)}",
                    (r["bucket"], r["source"], r.get("model") or "", *(r[c] for c in cols)),
                )

    def local_usage_totals(self, since: str, until: str | None = None) -> dict[str, float]:
        """{source: cost_usd} for buckets in [since, until)."""
        where, params = ("bucket >= ?", (since,)) if until is None else ("bucket >= ? AND bucket < ?", (since, until))
        rows = self._q(f"SELECT source, SUM(cost_usd) AS c FROM bridge_machine_usage WHERE {where} GROUP BY source", params)
        return {r["source"]: float(r["c"] or 0) for r in rows}

    def local_usage_series(self, since: str) -> list[tuple[str, float]]:
        """(bucket, cost_usd of all sources) from `since`, oldest first."""
        rows = self._q("SELECT bucket, SUM(cost_usd) AS c FROM bridge_machine_usage WHERE bucket >= ? GROUP BY bucket ORDER BY bucket", (since,))
        return [(r["bucket"], float(r["c"] or 0)) for r in rows]

    def events_of_type(self, type: str) -> list[dict[str, Any]]:
        rows = self._q("SELECT data, created_at FROM bridge_events WHERE type=? ORDER BY id", (type,))
        out = []
        for r in rows:
            try:
                out.append({"data": json.loads(r["data"] or "{}"), "created_at": r["created_at"]})
            except json.JSONDecodeError:
                continue
        return out

    def client_tool_pending(self, job_id: int) -> bool:
        return bool(self._one("SELECT 1 FROM bridge_client_tools WHERE job_id=? AND result IS NULL AND deadline > ? LIMIT 1",
                              (job_id, time.time())))

    def add_util_sample(self, window: str, utilization: float, resets_at: float | None, source: str, at: float) -> None:
        self._x("INSERT INTO bridge_util_samples(at, window, utilization, resets_at, source) VALUES(?,?,?,?,?)",
                (at, window, utilization, resets_at, source))

    def last_util_sample(self, window: str) -> dict[str, Any] | None:
        return self._one("SELECT * FROM bridge_util_samples WHERE window=? ORDER BY at DESC, id DESC LIMIT 1", (window,))

    def util_samples(self, window: str, since: float) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM bridge_util_samples WHERE window=? AND at >= ? ORDER BY at", (window, since))

    def prune_usage_history(self, keep_days: int = 35) -> None:
        cutoff = time.time() - keep_days * 86400
        self._x("DELETE FROM bridge_machine_usage WHERE bucket < ?", (utc_text(cutoff),))
        self._x("DELETE FROM bridge_util_samples WHERE at < ?", (cutoff,))

    # ---------------- owners ----------------

    def reassign_owner(self, src: str, dst: str) -> None:
        with self.transaction():
            for table in ("bridge_threads", "bridge_files", "bridge_usage", "bridge_projects"):
                self._x(f"UPDATE {table} SET owner=? WHERE owner=?", (dst, src))

    def delete_owner(self, owner: str) -> list[str]:
        """Everything an owner has (threads, messages, events, uploads, usage). Returns file names to unlink."""
        with self.transaction():
            tids = [r["id"] for r in self._q("SELECT id FROM bridge_threads WHERE owner=?", (owner,))]
            for tid in tids:
                self.delete_thread(tid)
            names = [r["fname"] for r in self._q("SELECT fname FROM bridge_files WHERE owner=?", (owner,))]
            self._x("DELETE FROM bridge_files WHERE owner=?", (owner,))
            self._x("DELETE FROM bridge_usage WHERE owner=?", (owner,))
            self._x("DELETE FROM bridge_projects WHERE owner=?", (owner,))
            self._x("DELETE FROM bridge_meta WHERE key LIKE ?", (f"u{owner}:%",))
        return names

    # ---------------- projects ----------------

    @staticmethod
    def _project(row: dict[str, Any]) -> dict[str, Any]:
        row = dict(row)
        try:
            row["info"] = json.loads(row.get("info") or "{}")
        except json.JSONDecodeError:
            row["info"] = {}
        return row

    def projects(self, owner: str) -> list[dict[str, Any]]:
        rows = self._q(
            """SELECT p.*, (SELECT COUNT(*) FROM bridge_threads t WHERE t.owner=p.owner AND t.scope='code:'||p.name) AS threads,
                      (SELECT MAX(t.updated_at) FROM bridge_threads t WHERE t.owner=p.owner AND t.scope='code:'||p.name) AS last_used
               FROM bridge_projects p WHERE p.owner=? ORDER BY COALESCE(last_used, p.created_at) DESC""",
            (owner,),
        )
        return [self._project(r) for r in rows]

    def scope_activity(self, owner: str, prefix: str, suffix: str = "") -> dict[str, dict[str, Any]]:
        """{the part between prefix and suffix: {threads, last_used}} for the owner's scopes `prefix…suffix`."""
        rows = self._q(
            "SELECT scope, COUNT(*) AS threads, MAX(updated_at) AS last_used FROM bridge_threads "
            "WHERE owner=? AND scope LIKE ? ESCAPE '\\' GROUP BY scope",
            (owner, _like(prefix) + "%" + _like(suffix)),
        )
        out = {}
        for r in rows:
            sc = r["scope"]
            if sc.startswith(prefix) and sc.endswith(suffix) and len(sc) > len(prefix) + len(suffix):
                out[sc[len(prefix):len(sc) - len(suffix)]] = {"threads": r["threads"], "last_used": r["last_used"]}
        return out

    def get_project(self, owner: str, name: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM bridge_projects WHERE owner=? AND name=?", (owner, name))
        return self._project(row) if row else None

    def add_project(self, owner: str, name: str, source: str) -> dict[str, Any]:
        now = _now()
        self._x(
            "INSERT INTO bridge_projects(owner, name, source, status, created_at, updated_at) VALUES(?,?,?,?,?,?)",
            (owner, name, source, "creating", now, now),
        )
        return self.get_project(owner, name) or {}

    def update_project(self, owner: str, name: str, **fields: Any) -> None:
        if "info" in fields:
            fields["info"] = json.dumps(fields["info"] or {}, ensure_ascii=False)
        cols = ", ".join(f"{k}=?" for k in fields)
        self._x(f"UPDATE bridge_projects SET {cols}, updated_at=? WHERE owner=? AND name=?", (*fields.values(), _now(), owner, name))

    def delete_project_row(self, owner: str, name: str) -> None:
        self._x("DELETE FROM bridge_projects WHERE owner=? AND name=?", (owner, name))

    def threads_in_scope(self, owner: str, scope: str) -> list[str]:
        return [r["id"] for r in self._q("SELECT id FROM bridge_threads WHERE owner=? AND scope=?", (owner, scope))]
