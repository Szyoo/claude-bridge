"""`claude-bridge serve | worker | status` — env vars `CLAUDE_BRIDGE_*`, flags override."""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from claude_bridge.client import BridgeClient, BridgeClientError
from claude_bridge.worker import Worker, WorkerConfig, load_backends, load_profiles


def env(name: str, default: str = "") -> str:
    return os.environ.get(f"CLAUDE_BRIDGE_{name}", default)


def load_env_file(path: str) -> None:
    """KEY=VALUE lines (# comments, optional quotes) into os.environ; variables already set win."""
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _pop_env_file(argv: list[str]) -> list[str]:
    """`--env-file PATH` anywhere on the line is applied before the parser reads its env defaults."""
    out, i = [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--env-file" and i + 1 < len(argv):
            load_env_file(argv[i + 1])
            i += 2
            continue
        if a.startswith("--env-file="):
            load_env_file(a.split("=", 1)[1])
        else:
            out.append(a)
        i += 1
    return out


def _split_tools(raw: str) -> list[str]:
    return [t.strip() for t in raw.split(",") if t.strip()]


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="claude-bridge", description="web chat → local claude -p bridge",
                                epilog="--env-file PATH (anywhere): read CLAUDE_BRIDGE_* from a KEY=VALUE file first")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the standalone server (login + chat page + API)")
    s.add_argument("--host", default=env("HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(env("PORT", "8770")))
    s.add_argument("--db", default=env("DB", "claude-bridge.db"))
    s.add_argument("--files", default=env("FILES", ""), help="where uploaded images are stored (default: next to the db)")
    s.add_argument("--no-auth", action="store_true", help="disable the password login (local debugging)")
    s.add_argument('--client-tools',action='store_true',default=env('CLIENT_TOOLS') == '1',
                   help='accept caller-owned tool declarations (worker must opt in too)')
    s.add_argument("--multi-user", action="store_true", default=env("MULTI_USER") == "1",
                   help="username + password accounts, per-user history, quotas, /admin (create users with `claude-bridge users`)")
    s.add_argument("--tz", default=env("TZ"), help="timezone for reset times in quota messages, e.g. Asia/Tokyo (default: system)")

    w = sub.add_parser("worker", help="run the machine-side worker that executes claude -p")
    w.add_argument("--once", action="store_true", help="handle at most one job, then exit")
    w.add_argument("--url", default=env("URL"))
    w.add_argument("--token", default=env("AGENT_TOKEN"))
    w.add_argument("--cwd", default=env("CWD"))
    w.add_argument("--model", default=env("MODEL"))
    w.add_argument("--claude-bin", default=env("CLAUDE_BIN", "claude"))
    w.add_argument("--max-turns", type=int, default=int(env("MAX_TURNS", "40")))
    w.add_argument("--allowed-tools", default=env("ALLOWED_TOOLS"), help='comma list, e.g. "Read,Glob,Bash(git log *)"')
    w.add_argument("--system-prompt", default=env("SYSTEM_PROMPT"))
    w.add_argument("--system-prompt-file", default=env("SYSTEM_PROMPT_FILE"))
    w.add_argument("--permission-mode", default=env("PERMISSION_MODE") or None)
    w.add_argument("--timeout", type=float, default=float(env("CHAT_TIMEOUT", "7200")),
                   help="stop a turn after this many seconds in total (default 2 h; 0 = no limit)")
    w.add_argument("--idle-timeout", type=float, default=float(env("IDLE_TIMEOUT", "1200")),
                   help="stop a turn when claude has produced nothing for this many seconds (default 20 min; 0 = off)")
    w.add_argument("--no-partial", action="store_true", help="do not pass --include-partial-messages")
    w.add_argument("--content-blocks", action="store_true", default=env('CONTENT_BLOCKS') == '1',
                   help="preserve complete native content events, including thinking signatures")
    w.add_argument('--client-tools',action='store_true',default=env('CLIENT_TOOLS') == '1',
                   help='allow job-scoped caller tools through the controlled MCP relay')
    w.add_argument('--client-tool-timeout',type=int,default=300)
    w.add_argument("--worker-name", default=env("WORKER_NAME"))
    w.add_argument("--profiles", default=env("PROFILES"),
                   help='JSON {scope: overrides} — e.g. "" (chat) without tools, "code" with full permissions; cwd may use {owner}')
    w.add_argument("--backends", default=env("BACKENDS"),
                   help="private JSON {name: {env, models, owners}}: other providers (Anthropic-compatible) for chosen accounts")
    w.add_argument("--concurrency", type=int, default=int(env("CONCURRENCY", "1")),
                   help="jobs run at the same time (default 1); the Messages-compatible endpoint wants a few")
    w.add_argument("--scan-local-usage", action="store_true", default=env("SCAN_LOCAL_USAGE") == "1",
                   help="report this machine's whole Claude Code use (token totals per minute from ~/.claude/projects) "
                        "so the server can calibrate what 1%% of the 5h / weekly window is")
    w.add_argument("--desktop-owners", default=env("DESKTOP_OWNERS"),
                   help="comma list of account ids that may read and continue this machine's Claude desktop sessions (default: off)")
    w.add_argument("-v", "--verbose", action="store_true")

    u = sub.add_parser("users", help="manage accounts for serve --multi-user (works on the database directly)")
    u.add_argument("--db", default=env("DB", "claude-bridge.db"))
    us = u.add_subparsers(dest="users_cmd", required=True)
    ua = us.add_parser("add", help="create an account")
    ua.add_argument("username")
    ua.add_argument("--admin", action="store_true")
    ua.add_argument("--display-name", default="")
    ua.add_argument("--password", help="default: prompt (or generate when stdin is not a terminal)")
    us.add_parser("list", help="list accounts")
    up = us.add_parser("passwd", help="set a new password (signs that user out everywhere)")
    up.add_argument("username")
    up.add_argument("--password", help="default: prompt (or generate when stdin is not a terminal)")
    ue = us.add_parser("enable", help="re-enable a disabled account")
    ue.add_argument("username")
    um = us.add_parser("map", help="portal SSO: let the portal account with id PORTAL_SUB (X-Portal-Sub) act as USERNAME's row")
    um.add_argument("username")
    um.add_argument("portal_sub")
    uu = us.add_parser("unmap", help="portal SSO: remove USERNAME's portal mapping")
    uu.add_argument("username")

    c = sub.add_parser("callers", help="tokens for server-side programs that submit one-off tasks (/api/caller/*)")
    c.add_argument("--db", default=env("DB", "claude-bridge.db"))
    cs = c.add_subparsers(dest="callers_cmd", required=True)
    ca = cs.add_parser("add", help="create a caller; its token is printed once")
    ca.add_argument("name")
    ca.add_argument("--user", default="", help="multi-user: the account whose quota and usage the tasks count against")
    ca.add_argument("--scope", action="append", required=True, help="a scope the caller may use (repeatable)")
    ca.add_argument("--max-inflight", type=int, default=2)
    ca.add_argument("--note", default="")
    ca.add_argument("--token-only", action="store_true", help="print just the token (for piping into a secrets file)")
    cs.add_parser("list", help="list callers (never the tokens)")
    cr = cs.add_parser("rotate", help="issue a new token; the old one stops working at once")
    cr.add_argument("name")
    cr.add_argument("--token-only", action="store_true")
    for name, text in (("disable", "stop accepting the caller's token"), ("enable", "accept it again")):
        cs.add_parser(name, help=text).add_argument("name")

    st = sub.add_parser("status", help="check the server and the local claude login")
    st.add_argument("--url", default=env("URL"))
    st.add_argument("--token", default=env("AGENT_TOKEN"))
    st.add_argument("--claude-bin", default=env("CLAUDE_BIN", "claude"))
    return p


def worker_from_args(args: argparse.Namespace) -> Worker:
    if not args.url or not args.token:
        raise SystemExit("需要 --url/--token（或 CLAUDE_BRIDGE_URL / CLAUDE_BRIDGE_AGENT_TOKEN）")
    system_prompt = args.system_prompt
    if args.system_prompt_file:
        system_prompt = Path(args.system_prompt_file).read_text(encoding="utf-8")
    cfg = WorkerConfig(
        claude_bin=args.claude_bin,
        cwd=args.cwd or None,
        model=args.model,
        max_turns=args.max_turns,
        allowed_tools=_split_tools(args.allowed_tools),
        system_prompt=system_prompt,
        permission_mode=args.permission_mode,
        chat_timeout=args.timeout,
        idle_timeout=args.idle_timeout,
        include_partial=not args.no_partial,
        emit_content_blocks=args.content_blocks,
        allow_client_tools=args.client_tools,
        client_tool_timeout=args.client_tool_timeout,
        local_usage_scan=args.scan_local_usage,
        max_concurrent=max(1, args.concurrency),
        desktop_owners=tuple(o.strip() for o in (args.desktop_owners or "").split(",") if o.strip()),
    )
    if args.worker_name:
        cfg.worker_name = args.worker_name
    if args.profiles:
        cfg.profiles = load_profiles(args.profiles)
    if args.backends:
        cfg.backends = load_backends(args.backends)
    return Worker(BridgeClient(args.url, args.token), cfg)


def cmd_serve(args: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print("需要 pip install 'claude-bridge[serve]'", file=sys.stderr)
        return 1
    from claude_bridge.standalone import create_standalone_app

    local = args.host in ("127.0.0.1", "localhost", "::1")
    secure_env = env("COOKIE_SECURE")
    cookie_secure = (secure_env == "1") if secure_env else not local
    if args.multi_user:
        from claude_bridge.accounts import Accounts
        from claude_bridge.multiuser import create_multiuser_app
        from claude_bridge.store import BridgeStore

        store = BridgeStore(args.db)
        n = Accounts(store, secret=env("SECRET")).count(role="admin", active=True)
        store.close()
        if not n:
            print(f"还没有管理员账户，先运行：claude-bridge users --db {args.db} add <用户名> --admin", file=sys.stderr)
            return 1
        app = create_multiuser_app(
            db_path=args.db, agent_token=env("AGENT_TOKEN"), secret=env("SECRET"), cookie_secure=cookie_secure,
            files_dir=args.files or None, tz=args.tz,
            client_tools_enabled=args.client_tools,
        )
        from claude_bridge.multiuser import sso_from_env

        sso = "  [portal SSO]" if sso_from_env() else ""
        print(f"claude-bridge serving on http://{args.host}:{args.port}  db={args.db}  [multi-user]{sso}")
        uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True)
        return 0
    app = create_standalone_app(
        db_path=args.db,
        password=env("PASSWORD"),
        secret=env("SECRET"),
        agent_token=env("AGENT_TOKEN"),
        no_auth=args.no_auth,
        cookie_secure=cookie_secure,
        files_dir=args.files or None,
        client_tools_enabled=args.client_tools,
    )
    print(f"claude-bridge serving on http://{args.host}:{args.port}  db={args.db}{'  [no auth]' if args.no_auth else ''}")
    uvicorn.run(app, host=args.host, port=args.port, proxy_headers=True)
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    worker = worker_from_args(args)
    if args.once:
        handled = worker.run_once(wait=5)
        print("handled one job" if handled else "no queued job")
        return 0
    worker.run_forever()
    return 0


def _ask_password(given: str | None) -> tuple[str, bool]:
    """(password, generated): the flag, else a prompt on a terminal, else a generated one to print."""
    from claude_bridge.accounts import generate_password

    if given:
        return given, False
    if sys.stdin.isatty():
        first = getpass.getpass("新密码（留空则自动生成）：")
        if not first:
            return generate_password(), True
        if getpass.getpass("再输一次：") != first:
            raise SystemExit("两次输入不一致")
        return first, False
    return generate_password(), True


def cmd_users(args: argparse.Namespace) -> int:
    from claude_bridge.accounts import Accounts
    from claude_bridge.errors import BridgeError
    from claude_bridge.store import BridgeStore

    store = BridgeStore(args.db)
    accounts = Accounts(store, secret=env("SECRET"))
    try:
        if args.users_cmd == "list":
            for u in accounts.users():
                flags = " [停用]" if u["disabled"] else ""
                if u.get("portal_sub"):
                    flags += f"  门户ID={u['portal_sub']}"
                print(f"{u['id']:>4}  {u['username']:<20} {u['role']:<6} {u['display_name'] or '':<16} "
                      f"最近 {u['last_seen_at'] or '—'}{flags}")
            return 0
        if args.users_cmd == "add":
            password, generated = _ask_password(args.password)
            first = accounts.count() == 0
            user = accounts.create(args.username, password, role="admin" if args.admin else "user",
                                   display_name=args.display_name)
            print(f"已创建 {user['username']}（{user['role']}）" + ("，原来的对话已归到这个账户" if first and args.admin else ""))
            if generated:
                print(f"初始密码：{password}")
            return 0
        user = accounts.by_name(args.username)
        if not user:
            print(f"没有用户 {args.username}", file=sys.stderr)
            return 1
        if args.users_cmd == "passwd":
            password, generated = _ask_password(args.password)
            accounts.set_password(user["id"], password)
            print(f"已重设 {user['username']} 的密码，其它设备上的登录已失效" + (f"\n新密码：{password}" if generated else ""))
        elif args.users_cmd == "enable":
            accounts.update(user["id"], {"disabled": False})
            print(f"已启用 {user['username']}")
        elif args.users_cmd in ("map", "unmap"):
            before = user.get("portal_sub")
            target = args.portal_sub if args.users_cmd == "map" else None
            after = accounts.set_portal_sub(user["id"], target)["portal_sub"]
            print(f"{user['username']}（id {user['id']}）门户映射：{before or '—'} → {after or '—'}")
        return 0
    except BridgeError as e:
        print(e.detail, file=sys.stderr)
        return 1
    finally:
        store.close()


def cmd_callers(args: argparse.Namespace) -> int:
    from claude_bridge.accounts import Accounts
    from claude_bridge.callers import Callers
    from claude_bridge.errors import BridgeError
    from claude_bridge.store import BridgeStore

    store = BridgeStore(args.db)
    callers = Callers(store)
    try:
        if args.callers_cmd == "list":
            for r in callers.list():
                flags = " [停用]" if r["disabled"] else ""
                print(f"{r['id']:>4}  {r['name']:<20} owner={r['owner'] or '—':<6} scopes={','.join(r['scopes'])} "
                      f"并发≤{r['max_inflight']}  最近 {r['last_used_at'] or '—'}{flags}")
            return 0
        if args.callers_cmd == "add":
            owner = ""
            if args.user:
                user = Accounts(store, secret=env("SECRET")).by_name(args.user)
                if not user:
                    print(f"没有用户 {args.user}", file=sys.stderr)
                    return 1
                owner = str(user["id"])
            row, token = callers.add(args.name, owner=owner, scopes=args.scope, max_inflight=args.max_inflight,
                                     note=args.note)
            if args.token_only:
                print(token)
            else:
                print(f"已创建调用方 {row['name']}（owner={owner or '—'}，scopes={','.join(row['scopes'])}）")
                print(f"令牌（只显示这一次）：{token}")
            return 0
        if args.callers_cmd == "rotate":
            token = callers.rotate(args.name)
            print(token if args.token_only else f"新令牌（只显示这一次，旧令牌已失效）：{token}")
            return 0
        callers.set_disabled(args.name, args.callers_cmd == "disable")
        print(f"已{'停用' if args.callers_cmd == 'disable' else '启用'} {args.name}")
        return 0
    except BridgeError as e:
        print(e.detail, file=sys.stderr)
        return 1
    finally:
        store.close()


def cmd_status(args: argparse.Namespace) -> int:
    rc = 0
    if args.url and args.token:
        try:
            st = BridgeClient(args.url, args.token).status()
            print(f"✅ server {args.url}: online={st.get('online')} worker={st.get('worker')} queued={st.get('queued')} running={st.get('running')}")
        except BridgeClientError as e:
            print(f"❌ server: {e}")
            rc = 1
    else:
        print("ℹ️  server check skipped (no url/token)")
    exe = shutil.which(args.claude_bin)
    if not exe:
        print(f"❌ claude binary not found: {args.claude_bin}")
        return 1
    for sub in (["--version"], ["auth", "status"]):
        try:
            r = subprocess.run([exe, *sub], capture_output=True, text=True, timeout=30)
            print(f"claude {' '.join(sub)}: {(r.stdout or r.stderr).strip()[:400]}")
        except (subprocess.SubprocessError, OSError) as e:
            print(f"❌ claude {' '.join(sub)}: {e}")
            rc = 1
    return rc


def main(argv: list[str] | None = None) -> int:
    argv = _pop_env_file(list(sys.argv[1:] if argv is None else argv))
    args = build_parser().parse_args(argv)
    return {"serve": cmd_serve, "worker": cmd_worker, "users": cmd_users, "callers": cmd_callers,
            "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
