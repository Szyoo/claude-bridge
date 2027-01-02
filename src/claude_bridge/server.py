"""FastAPI routers: one for the browser, one for the worker (agent)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from claude_bridge.auth import bearer_auth
from claude_bridge.backends import split_backend
from claude_bridge.broker import Broker
from claude_bridge.client_tools import ClientToolService
from claude_bridge.errors import BridgeError
from claude_bridge.models import (
    AgentBackendsIn,
    AgentChatIn,
    AgentConfigIn,
    AgentLimitsIn,
    AgentLocalUsageIn,
    AgentModelsIn,
    BackendKeyIn,
    ClientToolCallIn,
    ClientToolResultIn,
    JobEventsIn,
    JobFinishIn,
    JobNextIn,
    ProjectIn,
    SendIn,
    SettingsIn,
    ThreadIn,
    ThreadMessageIn,
    ThreadPatchIn,
    ThreadSelectIn,
)
from claude_bridge.principal import ANONYMOUS, Principal, as_principal
from claude_bridge.service import BridgeConfig, BridgeService
from claude_bridge.sse import SSE_HEADERS, event_stream
from claude_bridge.store import BridgeStore

# uploads are immutable (a new upload gets a new id); nosniff so a browser never reinterprets the bytes
FILE_HEADERS = {"Cache-Control": "private, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff"}


def static_dir() -> Path:
    return Path(__file__).parent / "static"


def _svc(fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
    try:
        return fn(*args, **kw)
    except BridgeError as e:
        raise HTTPException(status_code=e.status, detail=e.detail) from e


@dataclass
class Bridge:
    store: BridgeStore
    config: BridgeConfig
    broker: Broker
    service: BridgeService
    browser_router: APIRouter
    agent_router: APIRouter
    client_tool_router: APIRouter | None = None
    caller_router: APIRouter | None = None  # callers.create_caller_router(...): one-off tasks from server-side programs
    api_router: APIRouter | None = None  # api_mode.create_api_router(...): the Messages-compatible /v1 endpoint
    tools: ClientToolService | None = None

    def mount(
        self,
        app: FastAPI,
        *,
        browser_prefix: str = "/api/bridge",
        agent_prefix: str = "/api/agent",
        static_prefix: str | None = "/static/bridge",
        caller_prefix: str = "/api/caller",
        api_prefix: str = "/v1",
    ) -> None:
        app.include_router(self.browser_router, prefix=browser_prefix)
        app.include_router(self.agent_router, prefix=agent_prefix)
        if self.caller_router is not None:
            app.include_router(self.caller_router, prefix=caller_prefix)
        if self.api_router is not None:
            app.include_router(self.api_router, prefix=api_prefix)
        if self.client_tool_router is not None:
            app.include_router(self.client_tool_router,prefix=agent_prefix+'/client-tools')
        if static_prefix:
            app.mount(static_prefix, RevalidatedStatic(directory=str(static_dir())), name="bridge-static")


class RevalidatedStatic(StaticFiles):
    """The page's scripts and styles keep their names across releases: without a Cache-Control header browsers cache
    them heuristically and keep running the old code after a deploy. `no-cache` makes them ask every time (a 304 via
    the ETag when nothing changed)."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def create_bridge(
    *,
    store: BridgeStore,
    config: BridgeConfig | None = None,
    browser_auth: Callable[..., Any] | None = None,
    agent_auth: Callable[..., Any] | None = None,
    agent_token: str | Callable[[], str | None] | None = None,
) -> Bridge:
    config = config or BridgeConfig()
    broker = Broker()
    service = BridgeService(store, broker, config)
    if agent_auth is None:
        agent_auth = bearer_auth(agent_token or "")

    # browser_auth may return a Principal (multi-user hosts); whatever else it returns means the shared namespace
    if browser_auth is None:
        def who() -> Principal:
            return ANONYMOUS
    else:
        def who(result: Any = Depends(browser_auth)) -> Principal:
            return as_principal(result)

    browser = APIRouter(dependencies=[Depends(who)])
    agent = APIRouter(dependencies=[Depends(agent_auth)])
    tool_worker = APIRouter()
    client_tools = ClientToolService(service)

    def tool_token(request: Request) -> str:
        auth = request.headers.get('authorization','')
        return auth[7:] if auth.startswith('Bearer ') else ''

    @agent.post('/jobs/{job_id}/client-tool-session')
    def open_client_tools(job_id: int):
        return _svc(client_tools.open,job_id)

    @tool_worker.get('/{job_id}/definition')
    def client_tool_definition(job_id: int, request: Request):
        return _svc(client_tools.definition,job_id,tool_token(request))

    @tool_worker.post('/{job_id}/calls')
    def client_tool_call(job_id: int, body: ClientToolCallIn, request: Request):
        return _svc(client_tools.call,job_id,tool_token(request),body.model_dump())

    @tool_worker.get('/{job_id}/calls/{call_id}')
    def client_tool_result(job_id: int, call_id: str, request: Request):
        return _svc(client_tools.result,job_id,tool_token(request),call_id)

    @browser.get('/threads/{thread_id}/client-tools')
    def pending_client_tools(thread_id: str, p: Principal = Depends(who)):
        import time
        _svc(service.own_thread,thread_id,p.owner)
        return {'items':store.pending_client_tools(thread_id,time.time())}

    @browser.post('/messages/{message_id}/client-tools/{call_id}/result')
    def respond_client_tool(message_id: int, call_id: str, body: ClientToolResultIn, p: Principal = Depends(who)):
        return _svc(client_tools.respond,message_id,call_id,body,p.owner)

    # ---------------- browser ----------------

    @browser.get("/threads")
    def list_threads(scope: str = Query(""), p: Principal = Depends(who)):
        current = _svc(service.current_thread, scope, p.owner)
        items = store.threads(scope, p.owner)
        pct = service.thread_quota_pct(p.owner)
        for t in items:
            t["quota_pct"] = pct.get(t["id"])  # share of the weekly window this conversation has used (None = not calibrated)
        return {"items": items, "current": current, "scope": scope}

    @browser.post("/threads", status_code=201)
    def create_thread(body: ThreadIn | None = None, p: Principal = Depends(who)):
        body = body or ThreadIn()
        return {"thread": _svc(service.new_thread, body.scope, body.key, body.title, owner=p.owner)}

    @browser.get("/threads/find")
    def find_thread(scope: str = Query(""), key: str = Query(...), p: Principal = Depends(who)):
        return {"thread": service.find_thread(scope, key, p.owner)}

    @browser.get("/threads/{thread_id}")
    def get_thread(thread_id: str, p: Principal = Depends(who)):
        _svc(service.own_thread, thread_id, p.owner)
        snap = _svc(service.snapshot, thread_id)
        return {k: snap[k] for k in ("thread", "messages", "inflight", "agent", "jobs", "queue")}

    @browser.post("/threads/{thread_id}/select")
    def select_thread(thread_id: str, body: ThreadSelectIn | None = None, p: Principal = Depends(who)):
        _svc(service.select_thread, (body.scope if body else ""), thread_id, p.owner)
        return {"thread": thread_id}

    @browser.patch("/threads/{thread_id}")
    def patch_thread(thread_id: str, body: ThreadPatchIn, p: Principal = Depends(who)):
        _svc(service.patch_thread, thread_id, title=body.title, pinned=body.pinned, owner=p.owner)
        return {"ok": True}

    @browser.delete("/threads/{thread_id}")
    def delete_thread(thread_id: str, scope: str | None = Query(None), p: Principal = Depends(who)):
        return _svc(service.delete_thread, thread_id, scope, p.owner)

    @browser.get("/threads/{thread_id}/messages")
    def list_messages(
        thread_id: str,
        after: int = Query(0, ge=0),
        before: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=1000),
        events: int = Query(1),
        p: Principal = Depends(who),
    ):
        _svc(service.own_thread, thread_id, p.owner)
        items = service.view_events(p.owner, store.messages(thread_id, after_id=after, limit=limit,
                                                            with_events=bool(events), tail=after == 0, before_id=before))
        inflight = store.inflight(thread_id)
        return {"items": items, "inflight": inflight["id"] if inflight else None,
                "has_more": bool(items) and store.has_older(thread_id, items[0]["id"])}

    @browser.post("/threads/{thread_id}/messages", status_code=201)
    def send_to_thread(thread_id: str, body: ThreadMessageIn, p: Principal = Depends(who)):
        return _svc(service.start_chat, body.text, thread_id=thread_id, files=body.files, principal=p, options=body.options,
                    client_tools=body.client_tools,client_environment=body.client_environment, queue=body.queue)

    @browser.delete("/threads/{thread_id}/queue/{queue_id}")
    def remove_queued(thread_id: str, queue_id: int, p: Principal = Depends(who)):
        return _svc(service.remove_queued, thread_id, queue_id, p.owner)

    @browser.post("/threads/{thread_id}/queue/send-now")
    def send_queue_now(thread_id: str, p: Principal = Depends(who)):
        return _svc(service.send_queue_now, thread_id, p.owner)

    @browser.post("/send", status_code=201)
    def send(body: SendIn, p: Principal = Depends(who)):
        return _svc(
            service.start_chat, body.text, scope=body.scope, key=body.key, new_thread=body.new_thread, files=body.files,
            principal=p, options=body.options,client_tools=body.client_tools,client_environment=body.client_environment,
            ephemeral=body.ephemeral, queue=body.queue,
        )

    # image upload: the request body is the image itself (no multipart dependency); ?name= is an optional label
    @browser.post("/files", status_code=201)
    async def upload_file(request: Request, name: str = Query("", max_length=80), p: Principal = Depends(who)):
        if not service.uploads_enabled:
            raise HTTPException(status_code=404, detail="未开启图片上传")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > config.max_file_bytes:
                raise HTTPException(status_code=413, detail=f"图片超过 {config.max_file_bytes / 1048576:.0f} MB 上限")
        return await run_in_threadpool(_svc, service.save_upload, bytes(data), name, p.owner)

    def _file_response(file_id: str, owner: str | None) -> FileResponse:
        path, mime = _svc(service.file_for_download, file_id, owner)
        return FileResponse(path, media_type=mime, headers=FILE_HEADERS)

    @browser.get("/files/{file_id}")
    def get_file(file_id: str, p: Principal = Depends(who)):
        return _file_response(file_id, p.owner)

    @browser.get("/threads/{thread_id}/stream")
    async def stream(
        thread_id: str, request: Request, after: int = Query(0, ge=0), last_event_id: int = Query(0, ge=0),
        p: Principal = Depends(who),
    ):
        await run_in_threadpool(_svc, service.own_thread, thread_id, p.owner)
        # browsers send the header on auto-reconnect; the query form is for hand-made reconnects
        raw = request.headers.get("last-event-id", "")
        last_event_id = int(raw) if raw.isdigit() else last_event_id
        gen = event_stream(
            service, broker, thread_id, after=after, last_event_id=last_event_id, heartbeat=config.heartbeat_seconds
        )
        return StreamingResponse(gen, media_type="text/event-stream", headers=SSE_HEADERS)

    @browser.post("/messages/{message_id}/cancel")
    def cancel(message_id: int, p: Principal = Depends(who)):
        return _svc(service.cancel, message_id, p.owner)

    @browser.post("/threads/{thread_id}/context", status_code=202)
    def refresh_context(thread_id: str, p: Principal = Depends(who)):
        return _svc(service.request_session_job, thread_id, "context", p)

    @browser.post("/threads/{thread_id}/compact", status_code=202)
    def compact_thread(thread_id: str, p: Principal = Depends(who)):
        return _svc(service.request_session_job, thread_id, "compact", p)

    # Code-mode projects (BridgeConfig.projects): each is a directory on the worker's machine
    # `backend`: that backend's own projects when it has local ones (the worker's folder), else the shared ones
    @browser.get("/projects")
    def list_projects(backend: str = Query("", max_length=40), p: Principal = Depends(who)):
        service.requeue_stale()
        items = _svc(service.projects, p.owner, backend, p)
        return {"items": items, "agent": service.agent_status(), "local": service.backend_local(backend)}

    @browser.post("/projects", status_code=202)
    def create_project(body: ProjectIn, backend: str = Query("", max_length=40), p: Principal = Depends(who)):
        return _svc(service.create_project, p.owner, body.name, body.clone_url, backend, p)

    @browser.delete("/projects/{name}")
    def delete_project(name: str, backend: str = Query("", max_length=40), p: Principal = Depends(who)):
        return _svc(service.delete_project, p.owner, name, backend)

    # `scope` matters for a backend scope ("…@deepseek"): its own settings and model menu
    @browser.get("/settings")
    def get_settings(scope: str = Query("", max_length=200), p: Principal = Depends(who)):
        if split_backend(scope)[1]:
            _svc(service.check_backend, split_backend(scope)[1], p.owner, p)
        return {
            "chat": service.settings(p.owner, scope),
            "models": service.model_choices(scope),
            "backends": service.backends_for(p.owner, p.admin),
            "models_info": service.models_info(),
            "bridge": service.versions(),
            "efforts": config.effort_choices,
            "agent": service.agent_status(),
            "uploads": {"enabled": service.uploads_enabled, "max_bytes": config.max_file_bytes,
                        "max_files": config.max_files_per_message},
        }

    @browser.put("/settings")
    def put_settings(body: SettingsIn, scope: str = Query("", max_length=200), p: Principal = Depends(who)):
        return {"chat": _svc(service.save_settings, body.model_dump(exclude_unset=True), p.owner, scope, p)}

    # a backend's own usage page: rows of the last `days` days, optionally re-priced on another of its models
    @browser.get("/backends/{name}/usage")
    def get_backend_usage(name: str, days: int = Query(1, ge=1, le=90), as_model: str = Query("", max_length=100),
                          p: Principal = Depends(who)):
        return _svc(service.backend_usage_detail, name, p.owner, p, days, as_model)

    # a backend's API key, entered by one of its owners (admins); {"key": null} clears it
    @browser.put("/backends/{name}/key")
    def put_backend_key(name: str, body: BackendKeyIn, p: Principal = Depends(who)):
        return _svc(service.set_backend_key, name, p.owner, p, body.key)

    # the shared namespace sees every job (host job kinds included); a user only the jobs on their own threads
    @browser.get("/jobs")
    def list_jobs(limit: int = Query(20, ge=1, le=200), p: Principal = Depends(who)):
        service.requeue_stale()
        return {"items": store.recent_jobs(limit, p.owner or None), "agent": service.agent_status()}

    @browser.get("/jobs/{job_id}")
    def get_job(job_id: int, p: Principal = Depends(who)):
        job = store.get_job(job_id)
        if job and p.owner:
            tid = (job.get("payload") or {}).get("thread")
            th = store.get_thread(tid) if isinstance(tid, str) else None
            if not th or th.get("owner") != p.owner:
                job = None
        if not job:
            raise HTTPException(status_code=404, detail="没有这个任务")
        return job

    @browser.get("/status")
    def status():
        return service.status()

    # ---------------- agent ----------------

    @agent.post("/jobs/next")
    def a_next_job(body: JobNextIn):
        return {"job": service.next_job(body.worker, body.kinds, body.wait)}

    @agent.get("/jobs/{job_id}")
    def a_get_job(job_id: int):
        job = store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="没有这个任务")
        if job["status"] == "running":
            store.touch_job(job_id)
            service.note_agent_alive()
            # the turn is waiting on a caller-side tool (maybe a long build): the worker must not count it as idle
            job["client_tool_pending"] = store.client_tool_pending(job_id)
        return {"job": job}

    @agent.post("/jobs/{job_id}/events")
    def a_job_events(job_id: int, body: JobEventsIn):
        return _svc(service.apply_events, job_id, body)

    @agent.get("/jobs/{job_id}/history")
    def a_job_history(job_id: int):
        return {"items": _svc(service.job_history, job_id)}

    @agent.post("/jobs/{job_id}/inbox")
    def a_job_inbox(job_id: int):
        return _svc(service.claim_inbox, job_id)

    @agent.post("/jobs/{job_id}/finish")
    def a_job_finish(job_id: int, body: JobFinishIn):
        _svc(service.finish, job_id, body)
        return {"ok": True}

    @agent.post("/chat", status_code=201)
    def a_chat(body: AgentChatIn):
        r = _svc(service.create_chat_from_agent, body)
        return {k: r[k] for k in ("message_id", "job_id", "thread")}

    @agent.get("/status")
    def a_status():
        return service.status()

    @agent.get("/files/{file_id}")
    def a_get_file(file_id: str):
        return _file_response(file_id, None)

    # the worker's periodic zero-cost `claude /usage`: account-wide 5h / weekly utilization
    @agent.post("/limits")
    def a_report_limits(body: AgentLimitsIn):
        return service.save_usage_probe(body.model_dump())

    # the worker machine's whole Claude Code use, per minute: calibrates how much use 1% of a window is
    @agent.post("/local-usage")
    def a_report_local_usage(body: AgentLocalUsageIn):
        return service.save_local_usage([b.model_dump() for b in body.buckets])

    # every ~30 s: the worker reports its concurrency and picks up the admin's setting (null = its own)
    @agent.post("/config")
    def a_sync_config(body: AgentConfigIn):
        return service.sync_worker(body.model_dump())

    # the worker validates these pinned ids against its local CLI and reports what it supports
    @agent.get("/models")
    def a_model_candidates():
        return {"candidates": service.model_candidates()}

    @agent.post("/models")
    def a_report_models(body: AgentModelsIn):
        return service.save_agent_models(body.model_dump())

    @agent.post("/backends")
    def a_report_backends(body: AgentBackendsIn):
        service.save_backends(body.model_dump())
        return {"ok": True}

    return Bridge(
        store=store, config=config, broker=broker, service=service, browser_router=browser, agent_router=agent,
        client_tool_router=tool_worker, tools=client_tools,
    )
