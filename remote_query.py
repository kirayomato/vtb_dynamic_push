"""客户端数据源：从服务端拉取抓取快照与异常事件，替代直接抓取平台数据。

除取数外，后续处理复用与本地运行相同的 process 管线，因此落库、下图、
通知与 web 面板的行为与独立运行一致。
"""

import time

import requests
from colorama import Fore

from config import global_config as config
from logger import logger
from push import notify
from query_afd import process_afd_posts, process_afd_plans
from query_bili import process_bili_dynamic, process_live_status_batch
from query_weibo import process_weibo_dynamic

prefix = "【客户端】"


def _headers():
    return {"X-Token": config.get("client", "token", "") or ""}


def _base_url():
    url = (config.get("client", "server_url", "") or "").rstrip("/")
    if not url:
        raise RuntimeError("未配置 [client] server_url")
    return url


def get_targets():
    """拉取服务端的目标配置（开关与 uid 列表），失败抛异常由调用方处理。"""
    resp = requests.get(f"{_base_url()}/api/targets", headers=_headers(), timeout=15)
    resp.raise_for_status()
    return resp.json()


def _fetch(path, params=None, timeout=15):
    """请求服务端快照接口，返回 JSON；404/鉴权失败/网络错误返回 None。"""
    try:
        resp = requests.get(
            f"{_base_url()}{path}",
            params=params,
            headers=_headers(),
            timeout=timeout,
        )
    except Exception as e:
        logger.warning(f"请求服务端失败: {e}", prefix)
        return None
    if resp.status_code == 404:
        return None
    if not resp.ok:
        logger.warning(
            f"服务端返回 status:{resp.status_code}, {resp.text[:200]}", prefix
        )
        return None
    try:
        return resp.json()
    except ValueError as e:
        logger.warning(f"服务端返回解析失败: {e}", prefix)
        return None


def query_bilidynamic(uid, reporter) -> bool:
    """处理服务端 B 站动态快照，返回本地权重。"""
    if uid is None:
        return False
    uid = str(uid)
    snap = _fetch("/api/snapshot/bili/dynamic", {"uid": uid})
    if snap is None:
        return False
    return process_bili_dynamic(uid, snap["items"], reporter)


def query_live_status_batch(uid_list, reporter):
    """处理服务端 B 站直播状态快照。"""
    if not uid_list:
        return
    snap = _fetch(
        "/api/snapshot/bili/live", {"uids": ",".join(map(str, uid_list))}
    )
    if snap is None:
        return
    live = snap.get("live") or {}
    if live:
        process_live_status_batch(live, reporter)


def query_weibodynamic(uid, reporter) -> bool:
    """处理服务端微博快照，返回本地权重。"""
    if uid is None:
        return False
    snap = _fetch("/api/snapshot/weibo", {"uid": uid})
    if snap is None:
        return False
    return process_weibo_dynamic(uid, snap["payload"], reporter)


def query_valid(uid, cookie):
    """客户端不做 Cookie 校验，Cookie 失效由服务端下发。"""
    return True


def query_afddynamic(uid, cookie, reporter, intervals_second):
    """处理服务端爱发电快照（动态与计划）。"""
    snap = _fetch("/api/snapshot/afd", {"uid": uid})
    if snap is None:
        return
    payload = snap.get("posts")
    if payload is None:
        return
    if not process_afd_posts(uid, payload, reporter):
        return
    cards = snap.get("plans")
    if cards is None:
        return
    process_afd_plans(uid, cards, payload, reporter)


def _replay(issue):
    kind = issue.get("kind")
    if kind == "log":
        msg, pfx = issue.get("msg", ""), issue.get("prefix", "")
        if issue.get("level") == "error":
            logger.error(msg, pfx, count=False)
        else:
            logger.warning(msg, pfx)
    elif kind == "notify":
        fields = {k: v for k, v in issue.get("fields", {}).items() if v is not None}
        notify(**fields)


def issue_loop():
    """长轮询服务端异常事件，在本地重放日志与通知。"""
    logger.info("开始监听服务端事件", prefix, Fore.GREEN)
    cursor = None
    while True:
        params = {"timeout": 25}
        if cursor is not None:
            params["since"] = cursor
        try:
            resp = requests.get(
                f"{_base_url()}/api/issues",
                params=params,
                headers=_headers(),
                timeout=35,
            )
            if resp.ok:
                data = resp.json()
                for issue in data.get("issues", []):
                    _replay(issue)
                cursor = data.get("cursor", cursor)
                if data.get("dropped"):
                    logger.warning("服务端事件队列已满, 部分早期事件被丢弃", prefix)
                continue
            logger.warning(
                f"监听服务端事件失败 status:{resp.status_code}, {resp.text[:200]}",
                prefix,
            )
        except Exception as e:
            logger.warning(f"监听服务端事件出错: {e}", prefix)
        time.sleep(5)
