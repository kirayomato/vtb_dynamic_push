"""服务端对外接口：目标配置、抓取快照、异常事件。"""

import asyncio
import hmac
import time

from fastapi import APIRouter, HTTPException, Request

import source
from config import global_config as config

router = APIRouter(prefix="/api")


def _require_token(request: Request):
    token = config.get("server", "token", "")
    supplied = request.headers.get("X-Token", "")
    if not token or not hmac.compare_digest(supplied, token):
        raise HTTPException(status_code=403, detail="token 无效或服务端未配置")


def _snapshot(kind, key):
    snap = source.snapshots.get(kind, key)
    if snap is None:
        raise HTTPException(status_code=404, detail="暂无该快照")
    return snap


@router.get("/health")
def health(request: Request):
    _require_token(request)
    return {"ok": True, "time": time.time()}


@router.get("/targets")
def targets(request: Request):
    _require_token(request)
    return source.targets()


@router.get("/snapshot/bili/dynamic")
def bili_dynamic(request: Request, uid: str):
    _require_token(request)
    snap = _snapshot("bili_dynamic", uid)
    return {"fetched_at": snap["fetched_at"], "items": snap["payload"]["items"]}


@router.get("/snapshot/bili/live")
def bili_live(request: Request, uids: str = ""):
    _require_token(request)
    snap = _snapshot("bili_live", "")
    live = snap["payload"]["live"]
    if uids:
        wanted = {u.strip() for u in uids.split(",") if u.strip()}
        live = {k: v for k, v in live.items() if k in wanted}
    return {"fetched_at": snap["fetched_at"], "live": live}


@router.get("/snapshot/weibo")
def weibo(request: Request, uid: str):
    _require_token(request)
    snap = _snapshot("weibo", uid)
    return {"fetched_at": snap["fetched_at"], "payload": snap["payload"]["payload"]}


@router.get("/snapshot/afd")
def afd(request: Request, uid: str):
    _require_token(request)
    snap = _snapshot("afd", uid)
    return {
        "fetched_at": snap["fetched_at"],
        "posts": snap["payload"]["posts"],
        "plans": snap["payload"]["plans"],
    }


@router.get("/issues")
async def issues(request: Request, since: int | None = None, timeout: float = 25):
    _require_token(request)
    timeout = max(0.0, min(timeout, 30.0))
    items, cursor, dropped = await asyncio.to_thread(source.issues.wait, since, timeout)
    return {"issues": items, "cursor": cursor, "dropped": dropped}
