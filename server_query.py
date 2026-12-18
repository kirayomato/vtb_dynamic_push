"""服务端查询入口：执行现有抓取与处理，并把抓取结果发布为快照。

抓取在 fetch_scope 内进行，期间的告警日志与通知会进入异常事件队列；
处理阶段不包裹，客户端会执行同一份处理管线，不重放服务端的处理日志。
"""

import time
from random import random

import source
from logger import logger
from push import notify
from query_afd import (
    fetch_afd_posts,
    fetch_afd_plans,
    process_afd_posts,
    process_afd_plans,
)
from query_bili import (
    fetch_bili_dynamic,
    process_bili_dynamic,
    fetch_live_status_batch,
    process_live_status_batch,
)
from query_weibo import fetch_weibo_dynamic, process_weibo_dynamic, query_valid


def query_bilidynamic(uid, reporter) -> bool:
    """抓取并处理单个用户的 B 站动态，返回本地权重。"""
    if uid is None:
        return False
    uid = str(uid)
    with source.fetch_scope():
        items = fetch_bili_dynamic(uid, reporter)
    if items is None:
        return False
    source.snapshots.publish("bili_dynamic", uid, {"items": items})
    return process_bili_dynamic(uid, items, reporter)


def query_live_status_batch(uid_list, reporter):
    """抓取并处理一批用户的 B 站直播状态。"""
    with source.fetch_scope():
        live_status_list = fetch_live_status_batch(uid_list, reporter)
    if live_status_list is None:
        return
    source.snapshots.publish("bili_live", "", {"live": live_status_list})
    process_live_status_batch(live_status_list, reporter)


_weibo_valid_failures = 0


def query_weibo_valid(uid, cookie):
    """在抓取窗口内校验微博 Cookie，连续失败告警会进入异常事件队列。"""
    global _weibo_valid_failures
    with source.fetch_scope():
        if query_valid(uid, cookie):
            _weibo_valid_failures = 0
            return True
        _weibo_valid_failures += 1
        # 连续失败 3 次才告警一次，避开网络抖动造成的误报
        if _weibo_valid_failures % 3 == 0:
            logger.warning(f"微博Cookie无效, 无法查看{uid}的粉见内容", "【查询微博动态】")
            notify(
                "微博Cookie无效",
                f"无法查看{uid}的粉见内容",
                on_click="https://m.weibo.cn/",
                source="utils",
            )
        return False


def query_weibodynamic(uid, reporter) -> bool:
    """抓取并处理单个用户的微博，返回本地权重。"""
    if uid is None:
        return False
    with source.fetch_scope():
        payload = fetch_weibo_dynamic(uid, reporter)
    if payload is None:
        return False
    source.snapshots.publish("weibo", uid, {"payload": payload})
    return process_weibo_dynamic(uid, payload, reporter)


def query_afddynamic(uid, cookie, reporter, intervals_second):
    """抓取并处理爱发电动态与计划。"""
    with source.fetch_scope():
        payload = fetch_afd_posts(uid, cookie, reporter)
    if payload is None:
        return
    source.snapshots.publish("afd", uid, {"posts": payload, "plans": None})
    if not process_afd_posts(uid, payload, reporter):
        return
    # 一轮内的用户间停顿取配置值的一半
    time.sleep(max(1, intervals_second) * (1 + random() / 10))
    with source.fetch_scope():
        cards = fetch_afd_plans(uid, cookie, reporter)
    if cards is None:
        return
    source.snapshots.publish("afd", uid, {"posts": payload, "plans": cards})
    process_afd_plans(uid, cards, payload, reporter)
