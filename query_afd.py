from datetime import datetime
from functools import partial
import json
from random import random
import time
from push import notify
from logger import logger, Slot
import requests
from config import general_headers
from utils import (
    NETWORK,
    STATUS,
    check_diff,
    fetch_json,
    get_icon,
    get_image,
    proxies,
)
from storage import dyn_commit, dyn_del, dyn_load, dyn_set_many, kv_load, kv_set

# from PIL import Image
from colorama import Fore, Style

DYNAMIC_DICT = {}
PLAN_DICT = {}
USER_FACE_DICT = {}
USER_SIGN_DICT = {}
AFD_NAME_DICT = {}
REAL_ID_DICR = {}
USER_COUNT_DICT = {}
DEL_COUNT_DICT = {}
prefix = "【查询爱发电】"

_prefix = "【爱发电持久化】"

#: 本进程内已打印过初始化日志的用户，每个用户每进程只打印一次。
_INIT_REPORTED = set()
_PLAN_INIT_REPORTED = set()


def init_state():
    """从本地数据库恢复上次运行的状态，避免重新初始化。

    由 main.py 在启动查询线程前显式调用，不在 import 期执行，
    避免导入本模块就产生建库、连库等副作用。
    """
    try:
        DYNAMIC_DICT.update(dyn_load("afd"))
        for store, target in (
            ("afd.name", AFD_NAME_DICT),
            ("afd.face", USER_FACE_DICT),
            ("afd.sign", USER_SIGN_DICT),
            ("afd.real_id", REAL_ID_DICR),
        ):
            target.update(kv_load(store))
        for uid, plans in kv_load("afd.plan").items():
            if plans:
                PLAN_DICT[uid] = plans
        logger.info(
            f"已从本地数据库恢复爱发电状态: 用户{len(DYNAMIC_DICT)}个/"
            f"{sum(len(v) for v in DYNAMIC_DICT.values())}条动态",
            _prefix,
            Fore.LIGHTCYAN_EX,
        )
    except Exception as e:
        logger.error(f"恢复爱发电持久化状态失败: {e}", _prefix)


def _save_user_info(uid):
    kv_set("afd.name", uid, AFD_NAME_DICT.get(uid))
    kv_set("afd.face", uid, USER_FACE_DICT.get(uid))
    kv_set("afd.sign", uid, USER_SIGN_DICT.get(uid))


def _save_plans(uid):
    kv_set("afd.plan", uid, PLAN_DICT.get(uid))


def _api_get(url, headers, cookie, uid, prefix, sleep):
    """抓取爱发电接口并解析 JSON。

    失败时记录日志并退避，返回 None 表示本轮放弃。
    """
    resp = fetch_json(url, headers, cookie)
    if resp.ok:
        return resp.data
    if resp.kind == NETWORK:
        logger.warning(f"网络错误 error:{resp.error}, url: {url} ,休眠三分钟", prefix)
        sleep(180)
    elif resp.kind == STATUS:
        logger.warning(
            f"请求错误 status:{resp.status}, msg:{resp.reason}, url: {url} ,休眠一分钟",
            prefix,
        )
        sleep(60)
    else:
        logger.error(
            f"【{uid}】解析content出错:{resp.error}, url: {url} ,休眠一分钟\ncontent:{resp.content}",
            prefix,
        )
        sleep(60)
    return None


def get_realid(uid):
    if uid is None:
        return
    if REAL_ID_DICR.get(uid) is not None:
        return REAL_ID_DICR[uid]
    try:
        query_url = f"https://afdian.com/api/user/get-profile-by-slug?url_slug={uid}"
        headers = get_headers(uid)
        response = requests.get(query_url, headers=headers, proxies=proxies, timeout=10)
        result = json.loads(response.text)
        REAL_ID_DICR[uid] = result["data"]["user"]["user_id"]
        kv_set("afd.real_id", uid, REAL_ID_DICR[uid])
        return REAL_ID_DICR[uid]
    except BaseException as e:
        logger.warning(f"获取真实UID失败:{e}, url: {query_url} ,休眠一分钟", prefix)
        return None


def fetch_afd_posts(uid, cookie, reporter):
    """抓取爱发电动态列表，返回渲染所需字段的字典；失败返回 None。"""
    prefix = "【查询爱发电】"
    def sleep(t):
        reporter.set_status(
            Slot.AFD,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTCYAN_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    real_uid = get_realid(uid)
    if real_uid is None:
        sleep(60)
        return None

    query_url = f"https://afdian.com/api/post/get-list?user_id={real_uid}&type=old&publish_sn=&per_page=10&group_id=&all=1&is_public=&plan_id=&title=&name="
    headers = get_headers(uid)
    result = _api_get(query_url, headers, cookie, uid, prefix, sleep)
    if result is None:
        return None
    if result["ec"] != 200:
        logger.error(
            f'【{uid}】请求返回数据code错误:{result["ec"]}, msg:{result["em"]}, url: {query_url} ,休眠五分钟\ndata:{result}',
            prefix,
        )
        sleep(300)
        return None
    try:
        cards = [i for i in result["data"]["list"]]
        if len(cards) == 0:
            if DYNAMIC_DICT.get(uid) is None:
                logger.debug(f"【{uid}】爱发电列表为空", prefix)
            return None
        mblog = cards[0]
        user = mblog["user"]
        uname = user["name"]
        face = user["avatar"]
        sign = user["creator"]["doing"]
        home_url = f"https://afdian.com/a/{user['url_slug']}"
    except KeyError:
        logger.error(
            f"【{uid}】返回数据不完整, url: {query_url} ,休眠一分钟\ndata:{result}",
            prefix,
        )
        sleep(60)
        return None
    return {
        "cards": cards,
        "uname": uname,
        "face": face,
        "sign": sign,
        "home_url": home_url,
    }


def process_afd_posts(uid, payload, reporter):
    """处理爱发电动态：初始化、比对、落库、下图、通知。

    返回 True 表示本轮可以继续处理计划，False 表示本轮刚完成初始化、跳过计划。
    """
    prefix = "【查询爱发电】"
    def get_pic(card):
        if pic_url := card.get("pics"):
            return pic_url
        elif cover := card.get("cover"):
            return cover
        return None

    def get_content(mblog):
        action = "爱发电更新"
        pic_url = get_pic(mblog)
        content = mblog["title"]
        dynamic_time = mblog["publish_time"]
        return content, pic_url, action, dynamic_time

    cards = payload["cards"]
    uname = payload["uname"]
    face = payload["face"]
    sign = payload["sign"]
    home_url = payload["home_url"]
    headers = get_headers(uid)
    reporter.set_status(
        Slot.AFD,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        + " - "
        + Fore.LIGHTCYAN_EX
        + f"查询{uname}爱发电"
        + Style.RESET_ALL,
    )
    if DYNAMIC_DICT.get(uid) is None:
        DYNAMIC_DICT[uid] = {}
        USER_FACE_DICT[uid] = face
        USER_SIGN_DICT[uid] = sign
        AFD_NAME_DICT[uid] = uname
        for mblog in cards:
            mblog_id = mblog["post_id"]
            content, pic_url, action, dynamic_time = get_content(mblog)
            DYNAMIC_DICT[uid][mblog_id] = content, pic_url, dynamic_time

        _save_user_info(uid)
        dyn_set_many("afd", uid, DYNAMIC_DICT[uid])
        created_at = datetime.fromtimestamp(cards[-1]["publish_time"])
        dynamic_time = created_at.strftime("%Y-%m-%d %H:%M:%S")
        _INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】爱发电初始化, len={len(DYNAMIC_DICT[uid])}, last: {dynamic_time}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )
        logger.debug(
            f"【{uname}】爱发电初始化 {DYNAMIC_DICT[uid]}", prefix, Fore.LIGHTCYAN_EX
        )
        return False

    if uid not in _INIT_REPORTED:
        _INIT_REPORTED.add(uid)
        created_at = datetime.fromtimestamp(cards[-1]["publish_time"])
        dynamic_time = created_at.strftime("%Y-%m-%d %H:%M:%S")
        logger.info(
            f"【{uname}】爱发电初始化, len={len(DYNAMIC_DICT[uid])}, last: {dynamic_time}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )

    icon_path = get_icon(headers, face, prefix, "afdian", uname, "face")
    chk_diff = partial(
        check_diff,
        uid=uid,
        uname=uname,
        prefix=prefix,
        color=Fore.LIGHTCYAN_EX,
        on_click=home_url,
        icon_path=icon_path,
        source="query_afddynamic",
    )
    chk_diff(face, USER_FACE_DICT, "爱发电头像", pic=face)
    chk_diff(sign, USER_SIGN_DICT, "爱发电签名")
    chk_diff(uname, AFD_NAME_DICT, "爱发电昵称")

    for card in reversed(cards):
        dynamic_id = card["post_id"]
        if dynamic_id in DYNAMIC_DICT[uid]:
            continue

        content, pic_url, action, dynamic_time = get_content(card)
        created_at = datetime.fromtimestamp(dynamic_time)
        display_time = created_at.strftime("%Y-%m-%d %H:%M:%S")

        image = get_image(pic_url, headers, prefix, "afdian", uname, "dynamic")

        logger.info(
            f"【{uname}】{action} {display_time}：{content}, url: {home_url}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )
        notify(
            f"【{uname}】{action}",
            content,
            on_click=home_url,
            image=image,
            icon=icon_path,
            pic_url=pic_url,
            uid=uid,
            source="query_afddynamic",
        )
        dyn_commit(
            "afd", uid, dynamic_id, content, pic_url, dynamic_time, DYNAMIC_DICT[uid]
        )
        logger.debug(str(DYNAMIC_DICT[uid]), prefix, Fore.LIGHTCYAN_EX)

    # 检测删除动态
    st = set([card["post_id"] for card in cards])
    del_list = []
    last_time = min([card["publish_time"] for card in cards])
    for _id in DYNAMIC_DICT[uid]:
        if _id not in st and DYNAMIC_DICT[uid][_id][2] > last_time:
            del_list.append(_id)
            content, pic_url, dynamic_time = DYNAMIC_DICT[uid][_id]

            image = get_image(pic_url, headers, prefix, "afdian", uname, "dynamic")

            logger.info(
                f"【{uname}】删除动态: {content}，url: {home_url}",
                prefix,
                Fore.LIGHTCYAN_EX,
            )
            notify(
                f"【{uname}】删除动态",
                content,
                on_click=home_url,
                image=image,
                icon=icon_path,
                pic_url=pic_url,
                uid=uid,
                source="query_afddynamic",
            )
    for _id in del_list:
        del DYNAMIC_DICT[uid][_id]
        dyn_del("afd", uid, _id)
    return True


def query_afddynamic(uid, cookie, reporter, intervals_second):
    """抓取并处理爱发电动态与计划。"""
    payload = fetch_afd_posts(uid, cookie, reporter)
    if payload is None:
        return
    if not process_afd_posts(uid, payload, reporter):
        return
    # 一轮内的用户间停顿取配置值的一半
    time.sleep(max(1, intervals_second) * (1 + random() / 10))
    cards = fetch_afd_plans(uid, cookie, reporter)
    if cards is None:
        return
    process_afd_plans(uid, cards, payload, reporter)


def fetch_afd_plans(uid, cookie, reporter):
    """抓取爱发电计划列表（含 sale_list）；失败或无内容返回 None。"""
    prefix = "【查询爱发电】"
    def sleep(t):
        reporter.set_status(
            Slot.AFD,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTCYAN_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    real_uid = get_realid(uid)
    if real_uid is None:
        return None
    headers = get_headers(uid)
    query_url = f"https://afdian.com/api/creator/get-plans?user_id={real_uid}&album_id=&unlock_plan_ids=&diy=&affiliate_code="
    result = _api_get(query_url, headers, cookie, uid, prefix, sleep)
    if result is None:
        return None
    if result["ec"] != 200:
        logger.error(
            f'【{uid}】请求返回数据code错误:{result["ec"]}, msg:{result["em"]}, url: {query_url} ,休眠五分钟\ndata:{result}',
            prefix,
        )
        sleep(300)
        return None
    try:
        cards = [i for i in result["data"]["list"] + result["data"]["sale_list"]]
        if len(cards) == 0:
            if DYNAMIC_DICT.get(uid) is None:
                logger.debug(f"【{uid}】爱发电列表为空", prefix)
            return None
    except KeyError:
        logger.error(
            f"【{uid}】返回数据不完整, url: {query_url} ,休眠一分钟\ndata:{result}",
            prefix,
        )
        sleep(60)
        return None
    return cards


def process_afd_plans(uid, cards, payload, reporter):
    """处理爱发电计划：初始化、比对、落库、下图、通知。"""
    prefix = "【查询爱发电】"
    def get_plan_content(mblog):
        action = "爱发电计划更新"
        pic_url = mblog["pic"]
        content = f'【{mblog["name"]}】:{mblog["desc"]}'
        dynamic_time = mblog["update_time"]
        return content, pic_url, action, dynamic_time
    uname = payload["uname"]
    face = payload["face"]
    home_url = payload["home_url"]
    headers = get_headers(uid)
    icon_path = get_icon(headers, face, prefix, "afdian", uname, "face")
    if PLAN_DICT.get(uid) is None:
        PLAN_DICT[uid] = {}
        for mblog in cards:
            mblog_id = mblog["plan_id"]
            content, pic_url, action, dynamic_time = get_plan_content(mblog)
            PLAN_DICT[uid][mblog_id] = content, pic_url
        _save_plans(uid)

        _PLAN_INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】爱发电计划初始化, len={len(PLAN_DICT[uid])}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )
        logger.debug(
            f"【{uname}】爱发电计划初始化 {PLAN_DICT[uid]}", prefix, Fore.LIGHTCYAN_EX
        )
        return

    if uid not in _PLAN_INIT_REPORTED:
        _PLAN_INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】爱发电计划初始化, len={len(PLAN_DICT[uid])}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )

    for card in reversed(cards):
        plan_id = card["plan_id"]
        if plan_id in PLAN_DICT[uid]:
            continue

        content, pic_url, action, dynamic_time = get_plan_content(card)
        created_at = datetime.fromtimestamp(dynamic_time)
        display_time = created_at.strftime("%Y-%m-%d %H:%M:%S")

        image = get_image(pic_url, headers, prefix, "afdian", uname, "plan")

        logger.info(
            f"【{uname}】{action} {display_time}：{content}, url: {home_url}",
            prefix,
            Fore.LIGHTCYAN_EX,
        )
        notify(
            f"【{uname}】{action}",
            content,
            on_click=home_url,
            image=image,
            icon=icon_path,
            pic_url=pic_url,
            uid=uid,
            source="query_afdplan",
        )
        PLAN_DICT[uid][plan_id] = content, pic_url
        _save_plans(uid)
        logger.debug(str(PLAN_DICT[uid]), prefix, Fore.LIGHTCYAN_EX)

    # 检测删除计划
    st = set([card["plan_id"] for card in cards])
    del_list = []
    for _id in PLAN_DICT[uid]:
        if _id not in st:
            del_list.append(_id)
            content, pic_url = PLAN_DICT[uid][_id]

            image = get_image(pic_url, headers, prefix, "afdian", uname, "plan")

            logger.info(
                f"【{uname}】删除计划: {content}，url: {home_url}",
                prefix,
                Fore.LIGHTCYAN_EX,
            )
            notify(
                f"【{uname}】删除计划",
                content,
                on_click=home_url,
                image=image,
                icon=icon_path,
                pic_url=pic_url,
                uid=uid,
                source="query_afdplan",
            )
    for _id in del_list:
        del PLAN_DICT[uid][_id]
    if del_list:
        _save_plans(uid)


def get_headers(uid):
    headers = general_headers.copy()
    headers["origin"] = "https://afdian.com/"
    headers["referer"] = f"https://afdian.com/a/{uid}"
    return headers
