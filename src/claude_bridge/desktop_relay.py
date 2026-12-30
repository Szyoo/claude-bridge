"""Server side of the desktop sessions (desktop.py): hands an admin's request to the worker and its answer back.

Everything passes through memory only — no database row, no file, no log of the contents. The worker says which
accounts it serves with every poll; a request must come from one of them, and be an admin's.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

ONLINE_SECONDS = 45.0
MAX_BODY = 28 << 20
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
NO_STORE = {"Cache-Control": "no-store"}


class DesktopRelay:
    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._queue: deque[dict[str, Any]] = deque()
        self._waiting: dict[str, Future[dict[str, Any]]] = {}
        self._owners: frozenset[str] = frozenset()
        self._seen = 0.0

    def serves(self, owner: str) -> bool:
        return bool(owner) and owner in self._owners

    @property
    def online(self) -> bool:
        return time.monotonic() - self._seen < ONLINE_SECONDS

    # ---------------- the worker ----------------

    def next(self, owners: list[str], wait: float) -> list[dict[str, Any]]:
        deadline = time.monotonic() + max(0.0, min(wait, 30.0))
        with self._cv:
            self._owners = frozenset(str(o) for o in owners)
            while True:
                self._seen = time.monotonic()
                out = []
                while self._queue:
                    r = self._queue.popleft()
                    if r["id"] in self._waiting:  # else the page gave up on it: never run it late
                        out.append(r)
                left = deadline - time.monotonic()
                if out or left <= 0:
                    return out
                self._cv.wait(left)

    def reply(self, request_id: str, body: dict[str, Any]) -> bool:
        with self._cv:
            self._seen = time.monotonic()
            f = self._waiting.pop(request_id, None)
        if f is None or not f.set_running_or_notify_cancel():
            return False
        f.set_result(body)
        return True

    # ---------------- the page ----------------

    async def call(self, owner: str, op: str, args: dict[str, Any], timeout: float = 20.0) -> Any:
        if not self.serves(owner):
            raise HTTPException(status_code=404, detail="没有开启桌面端会话")
        if not self.online:
            raise HTTPException(status_code=503, detail="电脑上的 helper 离线")
        rid, f = uuid.uuid4().hex, Future()
        with self._cv:
            self._waiting[rid] = f
            self._queue.append({"id": rid, "owner": owner, "op": op, "args": args})
            self._cv.notify_all()
        try:
            r = await asyncio.wait_for(asyncio.wrap_future(f), timeout)
        except TimeoutError:
            raise HTTPException(status_code=504, detail="电脑没有及时回应，稍后再试") from None
        finally:
            with self._cv:
                self._waiting.pop(rid, None)
        if not r.get("ok"):
            raise HTTPException(status_code=int(r.get("status") or 500), detail=str(r.get("error") or "出错了"))
        return r.get("data")


class DesktopNextIn(BaseModel):
    owners: list[str] = Field(default_factory=list, max_length=20)
    wait: float = 25


class DesktopReplyIn(BaseModel):
    ok: bool
    data: Any = None
    status: int = 500
    error: str = ""


class DesktopImage(BaseModel):
    mime: str
    data: str


class DesktopMessageIn(BaseModel):
    text: str = Field("", max_length=400_000)
    images: list[DesktopImage] = Field(default_factory=list, max_length=20)
    model: str = Field("", max_length=100)
    effort: str = Field("", max_length=20)
    nonce: str = Field("", max_length=64)


class DesktopSettingsIn(BaseModel):
    model: str = Field("", max_length=100)
    effort: str = Field("", max_length=20)


def create_desktop_agent_router(relay: DesktopRelay, auth: Callable[..., Any]) -> APIRouter:
    r = APIRouter(dependencies=[Depends(auth)])

    @r.post("/desktop/next")
    def desktop_next(body: DesktopNextIn):
        return {"requests": relay.next(body.owners, body.wait)}

    @r.post("/desktop/replies/{request_id}")
    def desktop_reply(request_id: str, body: DesktopReplyIn):
        return {"ok": relay.reply(request_id, body.model_dump())}

    return r


def create_desktop_router(relay: DesktopRelay, admin: Callable[..., dict[str, Any]]) -> APIRouter:
    """`admin`: the dependency that yields the signed-in administrator's user row (403 for everyone else)."""
    r = APIRouter(prefix="/api/desktop")

    def owner(user: dict[str, Any] = Depends(admin)) -> str:
        return str(user["id"])

    @r.get("/sessions")
    async def sessions(response: Response, rev: str = Query("", max_length=40), o: str = Depends(owner)):
        response.headers.update(NO_STORE)
        return await relay.call(o, "list", {"rev": rev})

    @r.get("/sessions/{sid}/messages")
    async def messages(sid: str, response: Response, before: int = Query(0, ge=0), o: str = Depends(owner)):
        response.headers.update(NO_STORE)
        return await relay.call(o, "messages", {"session": sid, "before": before}, 40)

    @r.get("/sessions/{sid}/watch")
    async def watch(sid: str, response: Response, start: int = Query(-1, ge=-1), sig: str = Query("", max_length=100),
                    o: str = Depends(owner)):
        response.headers.update(NO_STORE)
        return await relay.call(o, "watch", {"session": sid, "start": start, "sig": sig}, 45)

    @r.post("/sessions/{sid}/messages", status_code=202)
    async def send(sid: str, body: DesktopMessageIn, request: Request, o: str = Depends(owner)):
        if sum(len(i.data) for i in body.images) > MAX_BODY:
            raise HTTPException(status_code=413, detail="图片加起来太大了")
        for i in body.images:
            if i.mime not in IMAGE_TYPES:
                raise HTTPException(status_code=422, detail="只支持 PNG、JPEG、GIF、WebP 图片")
        return await relay.call(o, "send", {"session": sid, **body.model_dump()})

    @r.put("/sessions/{sid}/settings")
    async def settings(sid: str, body: DesktopSettingsIn, o: str = Depends(owner)):
        return await relay.call(o, "settings", {"session": sid, **body.model_dump()})

    @r.post("/sessions/{sid}/stop")
    async def stop(sid: str, o: str = Depends(owner)):
        return await relay.call(o, "stop", {"session": sid})

    @r.post("/sessions/{sid}/queue/send-now")
    async def send_now(sid: str, o: str = Depends(owner)):
        return await relay.call(o, "send_now", {"session": sid})

    @r.delete("/sessions/{sid}/queue/{item}")
    async def unqueue(sid: str, item: int, o: str = Depends(owner)):
        return await relay.call(o, "unqueue", {"session": sid, "item": item})

    @r.get("/sessions/{sid}/files/{offset}/{index}")
    async def file(sid: str, offset: int, index: int, o: str = Depends(owner)):
        d = await relay.call(o, "file", {"session": sid, "offset": max(0, offset), "index": max(0, index)}, 40)
        if d.get("mime") not in IMAGE_TYPES:
            raise HTTPException(status_code=404, detail="没有这张图片")
        try:
            raw = base64.b64decode(d["data"])
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=404, detail="没有这张图片") from None
        return Response(raw, media_type=d["mime"], headers={"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})

    return r
