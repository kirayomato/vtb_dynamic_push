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


def _parse_uids(uids):
    """解析逗号分隔的 uid 过滤列表，未传时返回 None 表示不过滤。"""
    raw = (uids or "").strip()
    if not raw:
        return None
    return {u.strip() for u in raw.split(",") if u.strip()}


def _batch(kind, request, since, uids, shape):
    _require_token(request)
    data = source.snapshots.changes(kind, since, _parse_uids(uids))
    return {
        "cursor": data["cursor"],
        "snapshots": {key: shape(snap) for key, snap in data["snapshots"].items()},
    }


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


@router.get("/snapshots/bili/dynamic")
def bili_dynamic_batch(request: Request, since: str = "", uids: str = ""):
    return _batch(
        "bili_dynamic",
        request,
        since,
        uids,
        lambda snap: {
            "fetched_at": snap["fetched_at"],
            "items": snap["payload"]["items"],
        },
    )


@router.get("/snapshots/bili/live")
def bili_live_batch(request: Request, since: str = "", uids: str = ""):
    _require_token(request)
    wanted = _parse_uids(uids)
    data = source.snapshots.changes("bili_live", since)
    snapshots = {}
    for key, snap in data["snapshots"].items():
        live = snap["payload"]["live"]
        if wanted is not None:
            live = {k: v for k, v in live.items() if k in wanted}
        snapshots[key] = {"fetched_at": snap["fetched_at"], "live": live}
    return {"cursor": data["cursor"], "snapshots": snapshots}


@router.get("/snapshots/weibo")
def weibo_batch(request: Request, since: str = "", uids: str = ""):
    return _batch(
        "weibo",
        request,
        since,
        uids,
        lambda snap: {
            "fetched_at": snap["fetched_at"],
            "payload": snap["payload"]["payload"],
        },
    )


@router.get("/snapshots/afd")
def afd_batch(request: Request, since: str = "", uids: str = ""):
    return _batch(
        "afd",
        request,
        since,
        uids,
        lambda snap: {
            "fetched_at": snap["fetched_at"],
            "posts": snap["payload"]["posts"],
            "plans": snap["payload"]["plans"],
        },
    )


@router.get("/issues")
async def issues(request: Request, since: int | None = None, timeout: float = 25):
    _require_token(request)
    timeout = max(0.0, min(timeout, 30.0))
    items, cursor, dropped = await asyncio.to_thread(source.issues.wait, since, timeout)
    return {"issues": items, "cursor": cursor, "dropped": dropped}
