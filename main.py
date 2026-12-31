import os
import threading
from random import random
from time import sleep, time
import traceback

import uvicorn
from colorama import Fore, init

import web
from config import global_config as config, ensure_server_token
from logger import logger, output_manager, Slot
from push import notify
from qq_bot import start_qq_push
from query_afd import AFD_NAME_DICT, init_state as init_afd_state
from query_bili import (
    USER_NAME_DICT as BILI_NAME_DICT,
    init_state as init_bili_state,
)
from query_weibo import (
    USER_NAME_DICT as WEIBO_NAME_DICT,
    init_state as init_weibo_state,
)
from scheduler import Scheduler
import storage
from web import app

#: 运行角色：client 不直接抓取平台数据，改为拉取服务端快照后本地处理
CLIENT = config.get("client", "role", "server") == "client"

if CLIENT:
    from remote_query import (
        get_targets,
        issue_loop,
        pull_afd,
        pull_bili_dynamic,
        pull_live_status,
        pull_weibo,
        query_valid,
        report_server_error,
        report_server_ok,
    )
else:
    from server_query import (
        query_bilidynamic,
        query_live_status_batch,
        query_weibodynamic,
        query_afddynamic,
        query_weibo_valid as query_valid,
    )


def crash_handler(args):
    logger.error(
        f"任务【{args.thread.name}】崩溃: \n{''.join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))}"
    )
    notify(
        f"任务【{args.thread.name}】崩溃",
        "".join(
            traceback.format_exception(
                args.exc_type, args.exc_value, args.exc_traceback
            )
        ),
        source="utils",
    )


# 注册全局异常钩子
threading.excepthook = crash_handler


_unknown_targets = {}


def _warn_unknown_targets(section, key, unknown, prefix):
    """本地配置了服务端目标列表里没有的 uid 时告警，同一批未知 uid 只提示一次。"""
    unknown = tuple(sorted(set(unknown)))
    if _unknown_targets.get((section, key)) == unknown:
        return
    if unknown:
        logger.warning(
            f"本地UID不在服务端目标配置中, 服务端不会抓取: {','.join(unknown)}", prefix
        )
        _unknown_targets[(section, key)] = unknown
    else:
        _unknown_targets.pop((section, key), None)


# uid 列表与客户端“同步服务端”开关的对应关系
_SYNC_UID_KEYS = {
    ("weibo", "uid_list"): "sync_weibo_uids",
    ("bili", "dynamic_uid_list"): "sync_bili_dynamic_uids",
    ("bili", "live_uid_list"): "sync_bili_live_uids",
    ("afd", "uid_list"): "sync_afd_uids",
}


def _sync_server_uids(section, key):
    """客户端是否始终使用服务端下发的该 uid 列表（忽略本地填写）。"""
    option = _SYNC_UID_KEYS.get((section, key))
    if not option:
        return False
    value = (config.get("client", option, "") or "").strip().lower()
    return value in ("true", "1", "yes", "on")


def read_uids(section, key, prefix):
    """读 uid 列表并拆分。

    未配置视为该平台未使用，提示后返回 None，调用方据此结束线程。
    客户端开启对应的 sync_*_uids 开关时始终使用服务端下发的该 uid 列表；
    否则优先使用本地填写的 uid 列表，留空时沿用服务端下发的目标配置。
    """
    uid_list = config.get(section, key)
    if CLIENT:
        remote_uids = _remote_targets().get(section, {}).get(key) or []
        if _sync_server_uids(section, key):
            uids = remote_uids
        elif (uid_list or "").strip():
            uids = [u.strip() for u in uid_list.split(",") if u.strip()]
            server_uids = set(remote_uids)
            _warn_unknown_targets(
                section, key, [uid for uid in uids if uid not in server_uids], prefix
            )
        else:
            uids = remote_uids
    else:
        uids = uid_list.split(",") if uid_list else None
    if not uids:
        logger.warning("未填写UID", prefix)
        return None
    return uids


_targets_cache = {}
_targets_ts = 0.0


def _remote_targets():
    """客户端拉取服务端目标配置，失败时沿用上次结果。

    首次拉取失败会阻塞重试，避免 uid 为空让轮询循环空转。
    """
    global _targets_cache, _targets_ts
    if _targets_cache and time() - _targets_ts < 10:
        return _targets_cache
    while True:
        try:
            _targets_cache = get_targets()
            _targets_ts = time()
            report_server_ok()
            return _targets_cache
        except Exception as e:
            report_server_error(f"获取服务端目标配置失败【{e}】")
            if _targets_cache:
                return _targets_cache
            sleep(5)


def enabled(section, key):
    """平台开关：客户端优先用本地配置，未填写时沿用服务端下发的目标配置。"""
    value = config.get(section, key, "")
    if CLIENT:
        if value in ("true", "false"):
            return value == "true"
        return bool(_remote_targets().get(section, {}).get(key))
    return value == "true"


def read_interval(client_key, section, key):
    """轮询间隔：客户端优先取 [client] 下的专用配置，留空时沿用平台配置。"""
    if CLIENT:
        value = (config.get("client", client_key, "") or "").strip()
        if value:
            return float(value)
    return float(config.get(section, key))


def report_ready(slot, uids, names, prefix, color):
    """首轮抓取完成后上报控制台就绪，并打印一次监控列表。

    uids 是本槽位实际监控的用户，names 是昵称表：B 站直播与动态共用同一份
    昵称，所以不能直接打印整张表，必须按本槽位的 uid 取。
    幂等：已经就绪的槽位直接返回，因此每个线程只在首轮打印一次。
    """
    if output_manager.is_ready(slot):
        return
    output_manager.mark_ready(slot)
    # 去空、去首尾空格、去重：配置里重复写同一 uid 不该让监控列表重复计数
    uids = list(dict.fromkeys(uid.strip() for uid in uids if uid.strip()))
    logger.info(
        f'监控列表({len(uids)}):{",".join(names.get(uid, uid) for uid in uids)}',
        prefix,
        color,
    )


def run_user(sched, uid, query, prefix):
    """抓取单个用户，并按返回的权重更新调度。

    query 返回 False 表示本次未取到有效权重（如已进入退避），此时跳过调度更新；
    其余返回值必须是 int。异常只记录不抛出，避免单个用户中断整轮。
    """
    try:
        weight = query(uid, output_manager)
        if weight is not False:
            assert type(weight) is int
            sched.update(uid, weight)
    except BaseException as e:
        logger.error(f"【{uid}】出错【{e}】：{traceback.format_exc()}", prefix)


def bili_dynamic_loop():
    """B 站动态：按用户权重轮转，逐用户抓取。"""
    prefix = "【查询B站动态】"
    if not enabled("bili", "enable_dynamic_push"):
        logger.warning("未开启动态推送功能", prefix)
        return
    output_manager.register(Slot.BILI)
    logger.info("开始检测动态", prefix, Fore.GREEN)
    sched = Scheduler("bili_dy")
    web.scheduler_registry["bili_dy"] = sched

    if CLIENT:
        cursor = None
        last_uids = None
        while True:
            uids = read_uids("bili", "dynamic_uid_list", prefix)
            if uids is None:
                return
            if set(uids) != last_uids:
                cursor = None
                last_uids = set(uids)
            sched.update_targets(uids)
            try:
                cursor, weights = pull_bili_dynamic(uids, cursor, output_manager)
                for uid, weight in weights.items():
                    sched.update(uid, weight)
            except BaseException as e:
                logger.error(f"出错【{e}】：{traceback.format_exc()}", prefix)
            report_ready(Slot.BILI, uids, BILI_NAME_DICT, prefix, Fore.LIGHTBLUE_EX)
            seconds = read_interval(
                "bili_dynamic_intervals_second", "bili", "dynamic_intervals_second"
            )
            sleep(max(1, seconds) * (1 + random() / 10))
    else:
        while True:
            uids = read_uids("bili", "dynamic_uid_list", prefix)
            if uids is None:
                return
            sched.update_targets(uids)
            for _ in range(len(uids)):
                uid = sched.next_target()
                if uid:
                    run_user(sched, uid, query_bilidynamic, prefix)
                seconds = read_interval(
                    "bili_dynamic_intervals_second", "bili", "dynamic_intervals_second"
                )
                sleep(max(1, seconds) * (1 + random() / 10))
            report_ready(Slot.BILI, uids, BILI_NAME_DICT, prefix, Fore.LIGHTBLUE_EX)


def bili_live_loop():
    """B 站直播：一轮一次批量查询，轮间休眠。"""
    prefix = "【查询B站直播】"
    if not enabled("bili", "enable_living_push"):
        logger.warning("未开启直播推送功能", prefix)
        return
    output_manager.register(Slot.LIVE)
    logger.info("开始检测直播", prefix, Fore.GREEN)

    if CLIENT:
        cursor = None
        last_uids = None
        while True:
            uids = read_uids("bili", "live_uid_list", prefix)
            if uids is None:
                return
            if set(uids) != last_uids:
                cursor = None
                last_uids = set(uids)
            seconds = read_interval(
                "bili_live_intervals_second", "bili", "live_intervals_second"
            )
            try:
                cursor = pull_live_status(uids, cursor, output_manager)
            except BaseException as e:
                logger.error(f"出错【{e}】：{traceback.format_exc()}", prefix)
            report_ready(Slot.LIVE, uids, BILI_NAME_DICT, prefix, Fore.CYAN)
            sleep(seconds * (1 + random() / 10))
    else:
        while True:
            uids = read_uids("bili", "live_uid_list", prefix)
            if uids is None:
                return
            seconds = read_interval(
                "bili_live_intervals_second", "bili", "live_intervals_second"
            )
            try:
                query_live_status_batch(set(uids), output_manager)
            except BaseException as e:
                logger.error(f"出错【{e}】：{traceback.format_exc()}", prefix)
            report_ready(Slot.LIVE, uids, BILI_NAME_DICT, prefix, Fore.CYAN)
            sleep(seconds * (1 + random() / 10))


def weibo_loop():
    """微博：按用户权重轮转，逐用户抓取；每轮先校验一次 Cookie 有效性。"""
    prefix = "【查询微博动态】"
    if not enabled("weibo", "enable_dynamic_push"):
        logger.warning("未开启微博推送功能", prefix)
        return
    output_manager.register(Slot.WEIBO)
    logger.info("开始检测微博", prefix, Fore.GREEN)
    sched = Scheduler("weibo")
    web.scheduler_registry["weibo"] = sched

    if CLIENT:
        cursor = None
        last_uids = None
        while True:
            uids = read_uids("weibo", "uid_list", prefix)
            if uids is None:
                return
            if config.get("weibo", "enable_cookie_check") == "true":
                check_uid = config.get("weibo", "cookie_check_uid")
                query_valid(check_uid, config.WeiboCookies)
            if set(uids) != last_uids:
                cursor = None
                last_uids = set(uids)
            sched.update_targets(uids)
            try:
                cursor, weights = pull_weibo(uids, cursor, output_manager)
                for uid, weight in weights.items():
                    sched.update(uid, weight)
            except BaseException as e:
                logger.error(f"出错【{e}】：{traceback.format_exc()}", prefix)
            report_ready(Slot.WEIBO, uids, WEIBO_NAME_DICT, prefix, Fore.LIGHTYELLOW_EX)
            seconds = read_interval("weibo_intervals_second", "weibo", "intervals_second")
            sleep(max(1, seconds) * (1 + random() / 10))
    else:
        while True:
            uids = read_uids("weibo", "uid_list", prefix)
            if uids is None:
                return
            if config.get("weibo", "enable_cookie_check") == "true":
                check_uid = config.get("weibo", "cookie_check_uid")
                query_valid(check_uid, config.WeiboCookies)
            sched.update_targets(uids)
            for _ in range(len(uids)):
                uid = sched.next_target()
                if uid:
                    run_user(sched, uid, query_weibodynamic, prefix)
                seconds = read_interval("weibo_intervals_second", "weibo", "intervals_second")
                sleep(max(1, seconds) * (1 + random() / 10))
            report_ready(Slot.WEIBO, uids, WEIBO_NAME_DICT, prefix, Fore.LIGHTYELLOW_EX)


def afd_loop():
    """爱发电：一轮内每个 uid 只查一次。"""
    prefix = "【查询爱发电】"
    if not enabled("afd", "enable_dynamic_push"):
        logger.warning("未开启动态推送功能", prefix)
        return
    output_manager.register(Slot.AFD)
    logger.info("开始检测爱发电", prefix, Fore.GREEN)

    if CLIENT:
        cursor = None
        last_uids = None
        while True:
            uids = read_uids("afd", "uid_list", prefix)
            if uids is None:
                return
            if set(uids) != last_uids:
                cursor = None
                last_uids = set(uids)
            seconds = read_interval("afd_intervals_second", "afd", "intervals_second")
            try:
                cursor = pull_afd(uids, cursor, output_manager)
            except BaseException as e:
                logger.error(f"出错【{e}】：{traceback.format_exc()}", prefix)
            report_ready(Slot.AFD, uids, AFD_NAME_DICT, prefix, Fore.LIGHTCYAN_EX)
            sleep(max(1, seconds) * (1 + random() / 10))
    else:
        while True:
            uids = read_uids("afd", "uid_list", prefix)
            if uids is None:
                return
            for uid in set(uids):
                # 一轮内的用户间停顿取配置值的一半
                seconds = float(config.get("afd", "intervals_second")) / 2
                try:
                    query_afddynamic(uid, None, output_manager, seconds)
                except BaseException as e:
                    logger.error(f"【{uid}】出错【{e}】：{traceback.format_exc()}", prefix)
                sleep(max(1, seconds) * (1 + random() / 10))
            report_ready(Slot.AFD, uids, AFD_NAME_DICT, prefix, Fore.LIGHTCYAN_EX)


def run_server():
    uvicorn.run(app, host="0.0.0.0", port=5000, log_level="warning")


if __name__ == "__main__":
    init(autoreset=True)
    if not CLIENT:
        ensure_server_token()
    # 从本地数据库恢复各平台状态，必须在任何查询线程启动之前完成，
    # 否则线程会先跑到初始化分支，把已有状态当成"新用户"重新拉取一遍。
    init_bili_state()
    init_weibo_state()
    init_afd_state()
    # 列表顺序即线程启动顺序，线程名同时用于崩溃通知里的任务标识
    threads = [
        ("QQ推送", start_qq_push),
        ("查询B站动态", bili_dynamic_loop),
        ("查询B站直播", bili_live_loop),
        ("查询微博动态", weibo_loop),
        ("查询爱发电", afd_loop),
        ("web服务", run_server),
    ]
    if CLIENT:
        threads.insert(1, ("监听服务端事件", issue_loop))
    for name, target in threads:
        threading.Thread(target=target, daemon=True, name=name).start()
    try:
        while True:
            sleep(1)
    except BaseException as e:
        logger.error(f"程序退出:{e}", "【主进程】")
        storage.close()
        os._exit(0)
