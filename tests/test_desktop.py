"""Desktop-app sessions: transcript → messages, paging, continuing a session, and who may reach any of it."""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from claude_bridge import accounts as accounts_mod
from claude_bridge.accounts import Accounts
from claude_bridge.client import BridgeClient
from claude_bridge.desktop import (
    SEGMENT_BLOCKS,
    Desktop,
    DesktopAgent,
    DesktopError,
    Item,
    build_messages,
    read_lines,
)
from claude_bridge.multiuser import create_multiuser_app
from claude_bridge.store import BridgeStore

SID, CLI = "local_11111111-aaaa", "11111111-aaaa-bbbb"
PW = "password-1"

FAKE = f"#!{sys.executable}" + r'''
import json, os, signal, sys, time
args = sys.argv[1:]
text = sys.stdin.read()
if "stream-json" in args[args.index("--input-format"):][:2] if "--input-format" in args else False:
    text = [b for b in json.loads(text)["message"]["content"] if b["type"] == "text"][0]["text"]
path = os.environ["FAKE_TRANSCRIPT"]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "text": text, "cwd": os.getcwd(), "env": sorted(os.environ)}) + "\n")
def emit(d): print(json.dumps(d), flush=True)
def write(d):
    with open(path, "a") as f: f.write(json.dumps(d) + "\n")
if text == "fail":
    print("no login", file=sys.stderr); sys.exit(1)
write({"type": "user", "uuid": "u-" + text, "message": {"role": "user", "content": text}, "timestamp": "2026-12-29T01:00:00Z"})
emit({"type": "stream_event", "event": {"type": "message_start", "message": {}}})
emit({"type": "stream_event", "event": {"type": "content_block_start", "content_block": {"type": "text"}}})
emit({"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "half"}}})
if text == "slow": time.sleep(30)
time.sleep(0.5)
msg = {"role": "assistant", "model": "claude-x", "content": [{"type": "text", "text": "half done " + text}]}
write({"type": "assistant", "uuid": "a-" + text, "message": msg, "timestamp": "2026-12-29T01:00:03Z"})
emit({"type": "assistant", "message": msg})
emit({"type": "result", "result": "ok", "is_error": False})
'''


def user(text, uuid, parent=None, **kw):
    return {"type": "user", "uuid": uuid, "parentUuid": parent, "timestamp": "2026-12-29T00:00:00.500Z",
            "message": {"role": "user", "content": text}, **kw}


def answer(uuid, *blocks, parent=None):
    return {"type": "assistant", "uuid": uuid, "parentUuid": parent, "timestamp": "2026-12-29T00:00:04Z",
            "message": {"role": "assistant", "model": "claude-x", "content": list(blocks)}}


def say(t):
    return {"type": "text", "text": t}


def tool(i, **inp):
    return {"type": "tool_use", "id": f"t{i}", "name": "Bash", "input": inp or {"command": "ls"}}


def result(i, out="ok"):
    return {"type": "user", "uuid": f"r{i}", "timestamp": "2026-12-29T00:00:05Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{i}", "content": out}]}}


def parse(rows, **kw):
    lines, pos = [], 0
    for r in rows:
        raw = json.dumps(r).encode()
        lines.append((pos, raw))
        pos += len(raw) + 1
    return build_messages(lines, from_start=True, session=SID, **kw)


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A home with one session of the app, its transcript, and a stand-in `claude`."""
    work = tmp_path / "work"
    work.mkdir()
    meta = tmp_path / "meta/a/b"
    meta.mkdir(parents=True)
    (meta / f"{SID}.json").write_text(json.dumps({
        "sessionId": SID, "cliSessionId": CLI, "cwd": str(work), "title": "T", "model": "claude-x", "effort": "high",
        "permissionMode": "bypassPermissions", "lastActivityAt": 1767000000000}))
    (meta / "local_22222222-bbbb.json").write_text(json.dumps({
        "sessionId": "local_22222222-bbbb", "cliSessionId": CLI, "cwd": str(work), "isArchived": True}))
    import re
    proj = tmp_path / ".claude/projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(work))
    proj.mkdir(parents=True)
    (tmp_path / ".claude/sessions").mkdir()
    t = proj / f"{CLI}.jsonl"
    t.write_text("".join(json.dumps(r) + "\n" for r in [user("hello", "u1"), answer("a1", say("hi"), parent="u1")]))
    fake = tmp_path / "claude"
    fake.write_text(FAKE)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("FAKE_TRANSCRIPT", str(t))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "log"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "secret")
    monkeypatch.setenv("CLAUDE_BRIDGE_AGENT_TOKEN", "secret")
    d = Desktop(str(fake), home=tmp_path, metadata=tmp_path / "meta")
    d.tmp, d.t = tmp_path, t
    yield d
    d.shutdown()


def wait_for(fn, seconds=10):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := fn():
            return got
        time.sleep(0.05)
    raise AssertionError("timed out")


def runs(d):
    f = d.tmp / "log"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def desktop_process(d, status):
    (d.processes / "1.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": CLI, "status": status}))


# ---------------- transcript ----------------

def test_messages_tools_notes_and_noise():
    ms = parse([
        user("<system-reminder>x</system-reminder>do it", "u1", origin={"kind": "human"}),
        user("internal", "m1", isMeta=True),
        answer("a1", say("first"), tool(1)), result(1),
        {"type": "attachment", "uuid": "q1", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": "also this"}},
        user("<task-notification><summary>build done</summary></task-notification>", "n1", origin={"kind": "task-notification"}),
        {"type": "mystery"}, answer("a2", say("second")),
        {"type": "assistant", "uuid": "s1", "message": {"model": "<synthetic>", "content": [say("No response requested.")]}},
    ])
    assert [m["role"] for m in ms] == ["user", "assistant"]
    assert ms[0]["content"] == "do it" and ms[1]["id"] == ms[0]["id"] + 1
    assert ms[1]["content"] == "first\n\nsecond\n\n"
    types = [e["type"] for e in ms[1]["events"]]
    assert types == ["init", "tool_use", "tool_result", "user_note", "notice"]
    assert ms[1]["events"][3]["data"]["text"] == "also this" and "build done" in ms[1]["events"][4]["data"]["text"]


def test_rewound_prompt_replaces_what_followed():
    ms = parse([user("one", "u1"), answer("a1", say("A")), user("two", "u2", "a1"), answer("a2", say("B"), parent="u2"),
                user("two again", "u3", "a1"), answer("a3", say("C"), parent="u3")])
    assert [m["content"].strip() for m in ms] == ["one", "A", "two again", "C"]


def test_long_reply_is_split_between_finished_steps():
    rows = [user("go", "u1")]
    for i in range(SEGMENT_BLOCKS * 2 + 5):
        rows += [answer(f"a{i}", tool(i)), result(i)]
    ms = parse(rows)
    assert [m.get("cont", False) for m in ms] == [False, False, True, True]
    for m in ms[1:]:
        uses = [e["data"]["id"] for e in m["events"] if e["type"] == "tool_use"]
        assert uses == [e["data"]["tool_use_id"] for e in m["events"] if e["type"] == "tool_result"]


def test_paging_reaches_the_start_without_gaps(box):
    rows, parent = [], None
    for i in range(60):
        rows += [user(f"q{i}", f"u{i}", parent), answer(f"a{i}", say("x" * 3000 + str(i)), parent=f"u{i}")]
        parent = f"a{i}"
    box.t.write_text("".join(json.dumps(r) + "\n" for r in rows))
    got, before = [], 0
    while True:
        r = box.messages(SID, before)
        got = [m["content"] for m in r["items"] if m["role"] == "user"] + got
        before = r["items"][0]["id"]
        if not r["has_more"]:
            break
    assert got == [f"q{i}" for i in range(60)]


def test_half_written_last_line_waits(tmp_path):
    p = tmp_path / "t"
    p.write_bytes(b'{"a":1}\n{"b":')
    assert read_lines(p, 0, 13) == [(0, b'{"a":1}')]


# ---------------- continuing a session ----------------

def test_send_runs_in_the_session_and_streams(box):
    w = box.watch(SID, wait=0)
    assert [m["content"].strip() for m in w["messages"]] == ["hello", "hi"] and not w["answering"]
    box.send(SID, "next", nonce="n1")
    box.send(SID, "next", nonce="n1")  # the page retried
    seen, cur, sig = [], w["cursor"], w["sig"]
    for _ in range(50):
        w = box.watch(SID, cur, sig, wait=2)
        cur, sig = w.get("cursor", cur), w["sig"]
        seen.append(w["live"])
        if any("half done next" in m["content"] for m in w.get("messages") or []) and not w["answering"]:
            break
    assert "half" in seen and w["live"] == "" and w["queue"] == []
    [run] = runs(box)
    a = run["args"]
    assert run["text"] == "next" and a[a.index("--resume") + 1] == CLI and "--fork-session" not in a
    assert a[a.index("--permission-mode") + 1] == "bypassPermissions" and a[a.index("--effort") + 1] == "high"
    assert not [k for k in run["env"] if k.startswith(("CLAUDE_CODE_", "CLAUDE_BRIDGE_", "ANTHROPIC_"))]


def test_a_picked_model_is_remembered_until_the_app_changes_it(box):
    assert box.choice(box.get(SID)) == {"model": "claude-x", "effort": "high"}
    sig = box.watch(SID, wait=0)["sig"]
    assert box.settings(SID, model="opus") == {"model": "opus", "effort": "high"}
    w = box.watch(SID, 0, sig, wait=5)
    assert w["sig"] != sig and w["session"]["model"] == "opus" and w["session"]["own_model"] == "claude-x"
    again = Desktop(box.claude_bin, home=box.tmp, metadata=box.tmp / "meta")  # a restarted worker
    s = again.get(SID)
    assert again.choice(s)["model"] == "opus"
    cmd = again.command(s, Item(1, "x", []))
    assert cmd[cmd.index("--model") + 1] == "opus" and cmd[cmd.index("--effort") + 1] == "high"
    assert again.choice({**s, "model": "claude-z"})["model"] == "claude-z"
    for bad in ({"model": "--x"}, {"effort": "huge"}):
        with pytest.raises(DesktopError):
            box.settings(SID, **bad)


def test_opening_takes_a_small_page_and_older_ones_join_it(box):
    rows, parent = [], None
    for i in range(30):
        rows += [user(f"q{i}", f"u{i}", parent), answer(f"a{i}", say(str(i)), parent=f"u{i}")]
        parent = f"a{i}"
    box.t.write_text("".join(json.dumps(r) + "\n" for r in rows))
    w = box.watch(SID, wait=0)
    assert [m["content"] for m in w["messages"] if m["role"] == "user"] == ["q27", "q28", "q29"] and w["has_more"]
    older = box.messages(SID, w["messages"][0]["id"])["items"]
    assert older[-2]["content"] == "q26"


def test_waits_for_the_app_and_can_be_taken_back(box):
    desktop_process(box, "busy")
    box.send(SID, "one")
    box.send(SID, "two")
    time.sleep(0.8)
    w = box.watch(SID, wait=0)
    assert runs(box) == [] and w["answering"] and [q["text"] for q in w["queue"]] == ["one", "two"]
    with pytest.raises(DesktopError, match="电脑上"):
        box.stop(SID)
    assert box.unqueue(SID, w["queue"][0]["id"])["item"]["text"] == "one"
    desktop_process(box, "idle")
    wait_for(lambda: [r["text"] for r in runs(box)] == ["two"])


def test_stop_and_then_the_queue_goes_on(box):
    box.send(SID, "slow")
    box.send(SID, "after")
    wait_for(lambda: box.lane(SID).live)
    box.stop(SID)
    wait_for(lambda: [r["text"] for r in runs(box)] == ["slow", "after"])
    wait_for(lambda: not box.lane(SID).running)
    assert box.lane(SID).items == [] and not box.lane(SID).held


def test_undelivered_message_is_kept(box):
    box.send(SID, "fail")
    lane = box.lane(SID)
    wait_for(lambda: lane.held)
    w = box.watch(SID, wait=0)
    assert w["error"] == "no login" and [q["text"] for q in w["queue"]] == ["fail"] and not w["queue"][0]["delivered"]


def test_unknown_archived_and_malformed_sessions(box):
    assert [i["id"] for i in box.list_sessions()["items"]] == [SID]
    for sid in ("local_22222222-bbbb", "../../etc", "", "local_99999999-zzzz"):
        with pytest.raises(DesktopError):
            box.watch(sid, wait=0)


# ---------------- through the server ----------------

@pytest.fixture
def site(tmp_path, monkeypatch, box):
    monkeypatch.setattr(accounts_mod, "PBKDF2_ITERATIONS", 1000)
    db = tmp_path / "m.db"
    store = BridgeStore(db)
    acc = Accounts(store)
    boss = acc.create("boss", PW, role="admin")
    acc.create("other", PW, role="admin")
    acc.create("alice", PW)
    store.close()
    app = create_multiuser_app(db_path=db, agent_token="tok", tz="UTC")
    owner = str(boss["id"] if isinstance(boss, dict) else boss)
    client = BridgeClient("http://testserver", "tok", http=TestClient(app))
    poll = client.desktop_next
    client.desktop_next = lambda owners, wait=1: poll(owners, 0.3)
    agent = DesktopAgent(client, box, (owner,))

    def login(name):
        c = TestClient(app, follow_redirects=False)
        c.post("/login", data={"username": name, "password": PW})
        return c
    app.box, app.agent, app.enter, app.db = box, agent, login, db
    return app


def test_only_the_named_admin_reaches_it(site):
    boss = site.enter("boss")
    assert boss.get("/api/desktop/sessions").status_code == 404 and "desktop" not in boss.get("/api/me").json()  # no worker yet
    site.agent.start()
    wait_for(lambda: boss.get("/api/me").json().get("desktop"))
    assert [i["id"] for i in boss.get("/api/desktop/sessions").json()["items"]] == [SID]
    paths = [("GET", "/sessions"), ("GET", f"/sessions/{SID}/messages"), ("GET", f"/sessions/{SID}/watch"),
             ("POST", f"/sessions/{SID}/messages"), ("POST", f"/sessions/{SID}/stop"), ("GET", f"/sessions/{SID}/files/0/0"),
             ("DELETE", f"/sessions/{SID}/queue/1"), ("POST", f"/sessions/{SID}/queue/send-now")]
    for who, code in ((site.enter("alice"), 403), (site.enter("other"), 404), (TestClient(site), 401)):
        for method, p in paths:
            r = who.request(method, "/api/desktop" + p, json={"text": "x"} if method == "POST" else None)
            assert r.status_code == code, (method, p, r.text)
    assert "desktop" not in site.enter("alice").get("/api/me").json()
    assert "desktop" not in site.enter("other").get("/api/me").json()
    for p in ("/api/agent/desktop/next", "/api/agent/desktop/replies/x"):
        assert TestClient(site).post(p, json={"ok": True}).status_code == 401


def test_the_worker_checks_the_owner_itself(site):
    sent = []
    site.agent.client.desktop_reply = lambda rid, body: sent.append(body)
    site.agent.answer({"id": "1", "owner": "999", "op": "list", "args": {}})
    assert sent[0]["status"] == 403


def test_send_through_the_server_leaves_nothing_in_the_database(site):
    site.agent.start()
    boss = site.enter("boss")
    wait_for(lambda: boss.get("/api/me").json().get("desktop"))
    assert boss.post(f"/api/desktop/sessions/{SID}/messages", json={"text": "marker-text"}).status_code == 202
    wait_for(lambda: "half done marker-text" in site.box.t.read_text())
    page = boss.get(f"/api/desktop/sessions/{SID}/messages").json()["items"]
    assert page[-2]["content"] == "marker-text"
    data = b"".join(p.read_bytes() for p in site.db.parent.glob("m.db*"))
    assert b"marker-text" not in data


def test_a_request_the_page_gave_up_on_is_never_run(site):
    from claude_bridge.desktop_relay import DesktopRelay
    relay = DesktopRelay()
    relay.next(["1"], 0)
    import asyncio

    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        asyncio.run(relay.call("1", "send", {}, timeout=0.05))
    assert e.value.status_code == 504 and relay.next(["1"], 0) == []


def test_reply_wakes_the_waiting_page():
    import asyncio

    from claude_bridge.desktop_relay import DesktopRelay
    relay = DesktopRelay()
    relay.next(["1"], 0)

    def worker():
        [r] = relay.next(["1"], 5)
        relay.reply(r["id"], {"ok": True, "data": r["op"]})
    threading.Thread(target=worker).start()
    assert asyncio.run(relay.call("1", "list", {}, timeout=5)) == "list"
