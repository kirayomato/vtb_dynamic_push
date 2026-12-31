"""客户端数据源：从服务端增量拉取抓取快照与异常事件，替代直接抓取平台数据。

除取数外，后续处理复用与本地运行相同的 process 管线，因此落库、下图、
通知与 web 面板的行为与独立运行一致。
"""

import threading
import time
import traceback

import requests
from colorama import Fore

from config import global_config as config
from logger import logger
from push import notify
from query_afd import process_afd_posts, process_afd_plans
from query_bili import process_bili_dynamic, process_live_status_batch
from query_weibo import process_weibo_dynamic

prefix = "【客户端】"

_link_lock = threading.Lock()
_link_down = False
_link_noticed_at = 0.0
_LINK_REMIND_INTERVAL = 300


def report_server_error(reason):
    """服务端请求失败：断连期间节流日志，避免多线程轮询刷屏。"""
    global _link_down, _link_noticed_at
    now = time.time()
    with _link_lock:
        if not _link_down:
            _link_down = True
            _link_noticed_at = now
            logger.warning(f"服务端连接异常: {reason}", prefix)
        elif now - _link_noticed_at >= _LINK_REMIND_INTERVAL:
            _link_noticed_at = now
            logger.warning(f"服务端仍未连接: {reason}", prefix)


def report_server_ok():
    """服务端请求成功，从断连状态恢复时打印一次。"""
    global _link_down, _link_noticed_at
    with _link_lock:
        if _link_down:
            _link_down = False
            _link_noticed_at = 0.0
            logger.info("服务端连接已恢复", prefix, Fore.GREEN)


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


def _fetch(path, params=None, timeout=15, log_404=False):
    """请求服务端接口，返回 JSON；鉴权失败/网络错误返回 None。"""
    try:
        resp = requests.get(
            f"{_base_url()}{path}",
            params=params,
            headers=_headers(),
            timeout=timeout,
        )
    except Exception as e:
        report_server_error(f"请求服务端失败: {e}")
        return None
    if resp.status_code == 404:
        if log_404:
            report_server_error(f"服务端接口不存在, 请确认服务端版本: {path}")
        return None
    if not resp.ok:
        report_server_error(f"服务端返回 status:{resp.status_code}, {resp.text[:200]}")
        return None
    try:
        data = resp.json()
    except ValueError as e:
        report_server_error(f"服务端返回解析失败: {e}")
        return None
    report_server_ok()
    return data


def _pull(path, uids, cursor):
    params = {"uids": ",".join(str(u) for u in uids)}
    if cursor:
        params["since"] = cursor
    return _fetch(path, params, timeout=30, log_404=True)


def pull_bili_dynamic(uids, cursor, reporter):
    """拉取增量 B 站动态快照并处理，返回 (新游标, {uid: 权重})。"""
    data = _pull("/api/snapshots/bili/dynamic", uids, cursor)
    if data is None:
        return cursor, {}
    weights = {}
    for uid, snap in (data.get("snapshots") or {}).items():
        try:
            weight = process_bili_dynamic(uid, snap["items"], reporter)
            if weight is not False and type(weight) is int:
                weights[uid] = weight
        except BaseException as e:
            logger.error(
                f"【{uid}】出错【{e}】：{traceback.format_exc()}", "【查询B站动态】"
            )
    return data.get("cursor") or cursor, weights


def pull_live_status(uids, cursor, reporter):
    """拉取增量 B 站直播状态快照并处理，返回新游标。"""
    data = _pull("/api/snapshots/bili/live", uids, cursor)
    if data is None:
        return cursor
    for snap in (data.get("snapshots") or {}).values():
        try:
            live = snap.get("live")
            if live:
                process_live_status_batch(live, reporter)
        except BaseException as e:
            logger.error(f"出错【{e}】：{traceback.format_exc()}", "【查询B站直播】")
    return data.get("cursor") or cursor


def pull_weibo(uids, cursor, reporter):
    """拉取增量微博快照并处理，返回 (新游标, {uid: 权重})。"""
    data = _pull("/api/snapshots/weibo", uids, cursor)
    if data is None:
        return cursor, {}
    weights = {}
    for uid, snap in (data.get("snapshots") or {}).items():
        try:
            weight = process_weibo_dynamic(uid, snap["payload"], reporter)
            if weight is not False and type(weight) is int:
                weights[uid] = weight
        except BaseException as e:
            logger.error(
                f"【{uid}】出错【{e}】：{traceback.format_exc()}", "【查询微博动态】"
            )
    return data.get("cursor") or cursor, weights


def pull_afd(uids, cursor, reporter):
    """拉取增量爱发电快照并处理，返回新游标。"""
    data = _pull("/api/snapshots/afd", uids, cursor)
    if data is None:
        return cursor
    for uid, snap in (data.get("snapshots") or {}).items():
        try:
            payload = snap.get("posts")
            if payload is None:
                continue
            if not process_afd_posts(uid, payload, reporter):
                continue
            cards = snap.get("plans")
            if cards is None:
                continue
            process_afd_plans(uid, cards, payload, reporter)
        except BaseException as e:
            logger.error(f"【{uid}】出错【{e}】：{traceback.format_exc()}", "【查询爱发电】")
    return data.get("cursor") or cursor


def query_valid(uid, cookie):
    """客户端不做 Cookie 校验，Cookie 失效由服务端下发。"""
    return True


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
                report_server_ok()
                for issue in data.get("issues", []):
                    _replay(issue)
                cursor = data.get("cursor", cursor)
                if data.get("dropped"):
                    logger.warning("服务端事件队列已满, 部分早期事件被丢弃", prefix)
                continue
            report_server_error(
                f"监听服务端事件失败 status:{resp.status_code}, {resp.text[:200]}"
            )
        except Exception as e:
            report_server_error(f"监听服务端事件出错: {e}")
        time.sleep(5)
