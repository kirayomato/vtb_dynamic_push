import json
import time
from push import notify
from config import global_config as config
from logger import logger, Slot
from config import general_headers
from utils import (
    CHANGED,
    NETWORK,
    NEW,
    OLD_NEW,
    STATUS,
    UNCHANGED,
    CookieSuspend,
    check_diff,
    classify_item,
    fetch_json,
    fmt_pics,
    format_re,
    get_active,
    get_icon,
    get_image,
    id_key,
)
from wbi import CookieExpired, build_query, WBIKey
from storage import (
    dyn_commit,
    dyn_del,
    dyn_load,
    dyn_load_by_ids,
    dyn_set_many,
    kv_load,
    kv_set,
)

# from PIL import Image
from colorama import Fore, Style
from datetime import datetime
from functools import partial

DYNAMIC_DICT = {}
LIVING_STATUS_DICT = {}
ROOM_TITLE_DICT = {}
ROOM_COVER_DICT = {}
#: 用户信息（昵称/头像/签名）直播与动态共用一份，落库也只写 bili.name /
#: bili.face / bili.sign，同一个 uid 在 kv 里不会再有第二行昵称。
USER_NAME_DICT = {}
USER_FACE_DICT = {}
USER_SIGN_DICT = {}
cookies_failed_count = 0
#: Cookie 连续失效后暂停查询，等 Cookie 更新自动恢复。
_cookie_guard = CookieSuspend("B站")
_prefix = "【B站持久化】"

#: 本进程内已完成"特别关注图片兜底"的用户，避免每个轮询周期重复扫描。
#: 进程重启即清空，会重新兜底。
_SPECIAL_BACKFILLED = set()

#: 本进程内已打印过初始化日志的用户，每个用户每进程只打印一次。
_INIT_REPORTED = set()

#: 解析降级时 get_content 会吐出的占位文案。这些不是作者改的内容，
#: 已入库的条目碰到它们要保留旧值，否则会误推「修改了动态」。
_DEGRADED_TEXT = ("充电动态，获取内容失败", "源动态已被作者删除")


def init_state():
    """从本地数据库恢复上次运行的状态，避免重新初始化。

    由 main.py 在启动查询线程前显式调用，不在 import 期执行，
    避免导入本模块就产生建库、连库等副作用。
    """
    try:
        DYNAMIC_DICT.update(dyn_load("bili"))
        for store, target in (
            ("bili.name", USER_NAME_DICT),
            ("bili.face", USER_FACE_DICT),
            ("bili.sign", USER_SIGN_DICT),
            ("bili.room_title", ROOM_TITLE_DICT),
            ("bili.room_cover", ROOM_COVER_DICT),
        ):
            target.update(kv_load(store))
        logger.info(
            f"已从本地数据库恢复B站状态: 动态用户{len(DYNAMIC_DICT)}个/"
            f"{sum(len(v) for v in DYNAMIC_DICT.values())}条动态",
            _prefix,
            Fore.LIGHTBLUE_EX,
        )
    except Exception as e:
        logger.error(f"恢复B站持久化状态失败: {e}", _prefix)


def _save_user_info(uid):
    """把共用用户信息落库（直播、动态都走这里）。

    缺失的字段直接跳过不写：直播接口没有签名，写 None 会在 kv 里留一行空值。
    """
    for store, value in (
        ("bili.name", USER_NAME_DICT.get(uid)),
        ("bili.face", USER_FACE_DICT.get(uid)),
        ("bili.sign", USER_SIGN_DICT.get(uid)),
    ):
        if value is not None:
            kv_set(store, uid, value)


def _save_live_info(uid):
    # 直播开播状态(live_status)刻意不落库：重启后视作未知，重新探测，
    # 避免用旧状态误判"新开播"推送或绕过直播中判定。
    kv_set("bili.room_title", uid, ROOM_TITLE_DICT.get(uid))
    kv_set("bili.room_cover", uid, ROOM_COVER_DICT.get(uid))


def _face_key(url):
    """头像地址归一化成图片路径：丢掉协议/主机/尺寸后缀/查询参数。

    直播与动态返回的同一张头像可能落在不同 CDN 主机（i0/i1）或带 `@100w` 后缀，
    比原串会反复误判成"换了头像"。
    """
    if not isinstance(url, str) or not url.strip():
        return ""
    path = url.split("?")[0].split("#")[0].split("@")[0]
    return path.split("://", 1)[-1].split("/", 1)[-1]


def _refresh_wbi(cookie, prefix, sleep):
    """刷新 WBI 签名 key；刷新失败仅记录日志。始终返回 False 供调用方 return。"""
    try:
        WBIKey.refresh(general_headers, cookie)
    except CookieExpired:
        # wbi 已记录并推送该故障，这里只退避，避免同一次失败打两条日志
        if not _cookie_guard.count_failure(cookie, prefix):
            sleep(300)
    except Exception as e:
        logger.error(f"刷新WBI key失败: {e}", prefix)
        sleep(300)
    return False


def fetch_bili_dynamic(uid, reporter):
    """抓取 B 站动态原始 items。

    失败（错误码、风控、Cookie 失效、退避、结构异常）返回 None；成功返回 items
    列表，空列表也算成功。此处只负责取数，解析、落库、通知都在 process 里。
    """
    global cookies_failed_count
    prefix = "【查询B站动态】"
    cookie = config.BiliCookies
    if _cookie_guard.suspended(cookie, prefix):
        reporter.set_status(
            Slot.BILI,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.YELLOW
            + "Cookie失效, 等待更新后恢复"
            + Style.RESET_ALL,
        )
        return None

    def sleep(t):
        reporter.set_status(
            Slot.BILI,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTBLUE_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    if uid is None:
        return None
    uid = str(uid)

    # 获取WBI签名key（使用缓存）
    try:
        wbi_key = WBIKey.get(general_headers, cookie)
    except CookieExpired:
        # wbi 已记录并推送该故障，这里只退避，避免同一次失败打两条日志
        if not _cookie_guard.count_failure(cookie, prefix):
            sleep(300)
        return None
    except Exception as e:
        logger.error(f"获取WBI签名key失败：{repr(e)}", prefix)
        sleep(300)
        return None

    # 构建请求参数
    ts = int(time.time())
    params = [
        ("host_mid", uid),
        ("offset", ""),
        ("timezone_offset", "-480"),
        ("platform", "web"),
        (
            "features",
            "itemOpusStyle,ClistOnlyfans,CopusBigCover,ConlyfansVote,CforwardListHidden,CdecorationCard,CcommentsNewVersion,ConlyfansAssetsV2,CugcDelete,ConlyfansQaCard,CavatarAutoTheme,CsunflowerStyle,CcardsEnhance,Ceva3CardOpus,Ceva3CardVideo,Ceva3CardComment,Ceva3CardUser",
        ),
        ("web_location", "0.0"),
        ("x-bili-device-req-json", '{"platform":"web","device":"pc","spmid":"0.0"}'),
    ]

    # 生成签名
    query_string = build_query(wbi_key, ts, params)
    query_url = (
        f"https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space?{query_string}"
    )

    headers = get_headers(uid)
    resp = fetch_json(query_url, headers, cookie)
    if not resp.ok:
        if resp.kind == NETWORK:
            logger.warning(
                f"网络错误, error:{resp.error}, 休眠一分钟, url: {query_url} ", prefix
            )
            sleep(60)
        elif resp.kind == STATUS:
            error_text = f"status:{resp.status}, {resp.reason} url: {query_url}"
            if resp.status == 429:
                logger.warning(f"触发风控, 休眠一分钟, {error_text}", prefix)
                sleep(60)
            elif resp.status == 412:
                logger.error(f"触发风控, 休眠十分钟, {error_text}", prefix)
                sleep(600)
            else:
                logger.warning(f"请求错误, 休眠一分钟, {error_text}", prefix)
                sleep(60)
        else:
            logger.error(
                f"【{uid}】解析content出错:{resp.error}, 休眠三分钟, url: {query_url} \ncontent:{resp.content}",
                prefix,
            )
            sleep(180)
        return None
    result = resp.data
    if result["code"] != 0:
        if result["code"] == -101:
            logger.warning('B站Cookie无效, result["code"]: -101', prefix)
            notify(
                "B站Cookie无效",
                'result["code"]: -101',
                on_click="https://www.bilibili.com/",
                source="utils",
            )
            if _cookie_guard.count_failure(cookie, prefix):
                return None
        elif result["code"] == -352:
            # WBI签名失效，刷新key后重试
            logger.warning("WBI签名失效，正在刷新key", prefix)
            _refresh_wbi(cookie, prefix, sleep)
            return None
        else:
            logger.error(
                f'【{uid}】请求返回数据code错误:{result["code"]}, 休眠五分钟, msg:{result["message"]}, url: {query_url} \ndata:{result}',
                prefix,
            )
        sleep(300)
        return None
    _cookie_guard.reset()
    try:
        items = result["data"]["items"]
        if len(items) == 0:
            if DYNAMIC_DICT.get(uid):
                # 已初始化却返回空列表，疑似签名失效，刷新 key 后重试
                _refresh_wbi(cookie, prefix, sleep)
                return None
            logger.debug(f"【{uid}】动态列表为空, url: {query_url}", prefix)
            return []
        items[0].get("modules", {})
    except (KeyError, TypeError):
        logger.error(
            f"【{uid}】返回数据不完整, 休眠五分钟, url: {query_url} \ndata:{result}",
            prefix,
        )
        cookies_failed_count += 1
        if cookies_failed_count % 3 == 0:
            uname = USER_NAME_DICT.get(uid, uid)
            logger.warning(f"B站Cookie无效, 获取{uname}信息不全", prefix)
            notify(
                "B站Cookie无效",
                f"获取{uname}信息不全",
                on_click="https://www.bilibili.com/",
                source="utils",
            )
        sleep(300)
        return None
    cookies_failed_count = 0
    return items


def process_bili_dynamic(uid, items, reporter):
    """处理一轮 B 站动态数据：初始化、比对、落库、下图、通知。返回权重。"""
    prefix = "【查询B站动态】"
    special = set((config.get("bili", "special_list") or "").split(","))

    def deal_major(major):
        content = ""
        pic_url = None
        if not major:
            return "", None
        major_type = major.get("type")
        if major_type == "MAJOR_TYPE_OPUS":
            opus = major["opus"]
            if opus.get("title"):
                content += f"## {opus['title']}\n"
            content += opus["summary"]["text"]
            pic_url = opus.get("pics")
        elif major_type == "MAJOR_TYPE_ARCHIVE":
            archive = major["archive"]
            content = archive["title"]
            pic_url = archive.get("cover")
        elif major_type == "MAJOR_TYPE_PGC":
            pgc = major["pgc"]
            content = pgc["title"]
            pic_url = pgc.get("cover")
        elif major_type == "MAJOR_TYPE_LIVE_RCMD":
            live_rcmd = json.loads(major["live_rcmd"]["content"])
            live_info = live_rcmd.get("live_play_info", {})
            content = f"【{live_info.get('area_name')}】{live_info.get('title')}"
            pic_url = live_info.get("cover")
        elif major_type == "MAJOR_TYPE_LIVE":
            live = major["live"]
            content = f"【{live.get('desc_first')}】{live.get('title')}"
            pic_url = live.get("cover")
        elif major_type == "MAJOR_TYPE_NONE":
            content = "源动态已被作者删除"
        elif major_type == "MAJOR_TYPE_COMMON":
            common = major["common"]
            content = f"【{common.get('title')}】{common.get('desc')}"
            pic_url = common.get("cover")
        else:
            logger.error(f"无法识别的动态类型: {major_type}\n{major}", prefix)
            return "", None
        if isinstance(pic_url, list):
            pic_url = [i["url"] for i in pic_url]
        if not pic_url:
            pic_url = None
        return content, pic_url

    def get_content(item):
        """根据动态类型提取内容"""
        dynamic_type = item["type"]
        modules = item["modules"]
        module_dynamic = modules["module_dynamic"]

        DYNAMIC_TYPE_MAP = {
            "DYNAMIC_TYPE_DRAW": "动态更新",
            "DYNAMIC_TYPE_WORD": "动态更新",
            "DYNAMIC_TYPE_FORWARD": "转发动态",
            "DYNAMIC_TYPE_AV": "投稿视频",
            "DYNAMIC_TYPE_ARTICLE": "投稿专栏",
            "DYNAMIC_TYPE_PGC_UNION": "转发视频",
            "DYNAMIC_TYPE_LIVE_RCMD": "开播了",
            "DYNAMIC_TYPE_LIVE": "开播了",
            "DYNAMIC_TYPE_NONE": "原动态被删除",
            "DYNAMIC_TYPE_COMMON_SQUARE": "更换装扮",
        }

        if dynamic_type not in DYNAMIC_TYPE_MAP.keys():
            logger.error(f"无法识别的动态类型: {dynamic_type}", prefix)
        action = DYNAMIC_TYPE_MAP.get(dynamic_type)

        pic_url = None
        content = ""
        if dynamic_type in (
            "DYNAMIC_TYPE_LIVE_RCMD",
            "DYNAMIC_TYPE_LIVE",
            "DYNAMIC_TYPE_NONE",
            "DYNAMIC_TYPE_COMMON_SQUARE",
        ):
            return "", None, "skip"
        if dynamic_type == "DYNAMIC_TYPE_FORWARD":
            content = module_dynamic["desc"]["text"]
            # 尝试获取原始动态内容
            orig_item = item.get("orig", {})
            if orig_item:
                orig_moudle = orig_item["modules"]
                if orig_moudle.get("module_author"):
                    origin_user = orig_moudle["module_author"]["name"]
                    content += f"\n\n转发**{origin_user}**的动态：\n> "
                else:
                    content += "\n\n转发动态：\n> "
                ori_content, pic_url, _ = get_content(orig_item)
                content += format_re(ori_content)
            else:
                logger.error(f"原动态获取失败: {item}", prefix)
        else:
            major = module_dynamic.get("major", {})
            content, pic_url = deal_major(major)

        if not content:
            if item["basic"]["is_only_fans"]:
                content = "充电动态，获取内容失败"
            else:
                logger.error(f"无法获取动态内容: {item}", prefix)
        return content, pic_url, action

    if not items:
        if not DYNAMIC_DICT.get(uid):
            logger.debug(f"【{uid}】动态列表为空", prefix)
            DYNAMIC_DICT[uid] = {}
        return 1
    first_item = items[0]
    modules = first_item.get("modules", {})
    module_author = modules.get("module_author", {})
    # 用 or 而非 .get 默认值：接口偶尔返回空串，直接取会把共用昵称/头像清空
    uname = module_author.get("name") or USER_NAME_DICT.get(uid, uid)
    face = module_author.get("face") or USER_FACE_DICT.get(uid, "")
    sign = module_author.get("sign", "")
    home_url = f"https://space.bilibili.com/{uid}"
    headers = get_headers(uid)
    reporter.set_status(
        Slot.BILI,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        + " - "
        + Fore.LIGHTBLUE_EX
        + f"查询{uname}动态"
        + Style.RESET_ALL,
    )
    # 特别关注图片兜底：本进程首次查询该用户时，把当前 feed 内全部图片落盘。
    # get_icon 内部有文件存在性短路，重复执行只做廉价 stat，不会重复下载。
    if uid in special and uid not in _SPECIAL_BACKFILLED:
        _SPECIAL_BACKFILLED.add(uid)
        for item in items:
            modules = item.get("modules", {})
            if (
                modules.get("module_tag", {})
                and modules["module_tag"].get("text") == "置顶"
            ):
                continue
            _content, _pic, _action = get_content(item)
            if _action == "skip" or not _pic:
                continue
            get_image(_pic, headers, prefix, "bili", uname, "dynamic")
    if not DYNAMIC_DICT.get(uid):
        DYNAMIC_DICT[uid] = {}
        USER_NAME_DICT[uid] = uname
        USER_FACE_DICT[uid] = face
        USER_SIGN_DICT[uid] = sign
        for item in items:
            dynamic_id = str(item["id_str"])
            modules = item.get("modules", {})
            if (
                modules.get("module_tag", {})
                and modules["module_tag"].get("text") == "置顶"
            ):
                continue
            module_author = modules.get("module_author", {})
            timestamp = int(module_author.get("pub_ts", 0))
            url = f"https://t.bilibili.com/{dynamic_id}"
            content, pic_url, action = get_content(item)
            if not content:
                if action == "skip":
                    continue
                else:
                    logger.error(
                        f"【{uname}】动态解析错误:\n {item}",
                        prefix,
                    )
            DYNAMIC_DICT[uid][dynamic_id] = content, pic_url, timestamp
        _save_user_info(uid)
        dyn_set_many("bili", uid, DYNAMIC_DICT[uid])
        _INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】动态初始化,len={len(DYNAMIC_DICT[uid])}",
            prefix,
            Fore.LIGHTBLUE_EX,
        )
        logger.debug(
            f"【{uname}】动态初始化 {DYNAMIC_DICT[uid]}", prefix, Fore.LIGHTBLUE_EX
        )
        return get_active(DYNAMIC_DICT, uid)
    if uid not in _INIT_REPORTED:
        _INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】动态初始化,len={len(DYNAMIC_DICT[uid])}",
            prefix,
            Fore.LIGHTBLUE_EX,
        )
    icon_path = get_icon(headers, face, prefix, "bili", uname, "face")
    chk_diff = partial(
        check_diff,
        uid=uid,
        uname=uname,
        prefix=prefix,
        color=Fore.LIGHTBLUE_EX,
        on_click=home_url,
        icon_path=icon_path,
        source="query_bilidynamic",
    )
    # 同一张头像（_face_key 相同）只换了 URL 形式就静默更新，真换图才推送
    if _face_key(face) != _face_key(USER_FACE_DICT.get(uid)):
        chk_diff(face, USER_FACE_DICT, "B站头像", pic=face)
    chk_diff(sign, USER_SIGN_DICT, "B站签名")
    chk_diff(uname, USER_NAME_DICT, "B站昵称")
    _save_user_info(uid)

    # 恢复上限按 ts 截掉的旧条目仍在库里：按本轮 feed 的 id 补回基线，
    # 让离线期间的修改能走 CHANGED，而不是被当成首次见到的旧动态。
    missing = []
    for item in items:
        dynamic_id = str(item["id_str"])
        if dynamic_id in DYNAMIC_DICT[uid]:
            continue
        modules = item.get("modules", {})
        if (
            modules.get("module_tag", {})
            and modules["module_tag"].get("text") == "置顶"
        ):
            continue
        missing.append(dynamic_id)
    if missing:
        DYNAMIC_DICT[uid].update(dyn_load_by_ids("bili", uid, missing))

    # 本轮开始前记录的最大 id 作为"新动态"分界线，循环内固定不变，
    # 否则同批多条新动态只有第一条会被认成新。id_key 按数值比较，避开
    # B 站 18/19 位 id 混排时字符串比较错序。
    max_id = max(DYNAMIC_DICT[uid], key=id_key)
    notified = False
    # items 按时间倒序(最新在前)：不再按旧 id 过滤，feed 内每条都重新解析比对。
    # NEW/OLD_NEW/CHANGED 才走完整流程，UNCHANGED 静默跳过（轻量比对）。
    for item in items:
        dynamic_id = str(item["id_str"])
        modules = item.get("modules", {})
        if (
            modules.get("module_tag", {})
            and modules["module_tag"].get("text") == "置顶"
        ):
            continue

        content, pic_url, action = get_content(item)
        if action == "skip":
            continue
        if not content:
            if dynamic_id in DYNAMIC_DICT[uid]:
                # 解析失败不能当成"内容被清空"，保留旧值等下一轮再比
                continue
            logger.error(
                f"【{uname}】动态解析错误:\n {item}",
                prefix,
            )
        if content in _DEGRADED_TEXT and dynamic_id in DYNAMIC_DICT[uid]:
            # 充电动态/源动态被删是解析降级，不是作者编辑：已入库的保留旧值
            continue

        status, diff = classify_item(
            dynamic_id, content, pic_url, DYNAMIC_DICT[uid], max_id
        )
        if status == UNCHANGED:
            continue

        module_author = modules.get("module_author", {})
        timestamp = int(module_author.get("pub_ts", 0))
        dynamic_time = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        url = f"https://t.bilibili.com/{dynamic_id}"
        image = get_image(pic_url, headers, prefix, "bili", uname, "dynamic")

        if status == CHANGED:
            # 编辑不改发布时间：沿用旧 ts，只往表里追加一个新版本行
            old_ts = DYNAMIC_DICT[uid][dynamic_id][2]
            logger.info(
                f"【{uname}】修改了动态（{diff.fields}） {dynamic_time}：\n"
                f"{diff.summary()}, url: {url}\npics: {fmt_pics(pic_url)}",
                prefix,
                Fore.LIGHTBLUE_EX,
            )
            notify(
                f"【{uname}】修改了动态",
                diff.push_summary(),
                on_click=url,
                image=image,
                icon=icon_path,
                pic_url=pic_url,
                uid=uid,
                source="query_bilidynamic",
            )
            dyn_commit(
                "bili", uid, dynamic_id, content, pic_url, old_ts, DYNAMIC_DICT[uid]
            )
            continue

        # NEW / OLD_NEW：都入库、下图、打日志；OLD_NEW 是旧 id，只不做通知
        logger.info(
            f"【{uname}】{action} {dynamic_time}：\n{content}, url: {url}\npics: {fmt_pics(pic_url)}"
            + ("（历史动态，不进行推送）" if status == OLD_NEW else ""),
            prefix,
            Fore.LIGHTBLUE_EX,
        )
        if status == NEW and not notified:
            if time.time() - timestamp <= 24 * 3600:
                notify(
                    f"【{uname}】{action}",
                    content,
                    on_click=url,
                    image=image,
                    icon=icon_path,
                    pic_url=pic_url,
                    uid=uid,
                    source="query_bilidynamic",
                )
                notified = True
        dyn_commit(
            "bili", uid, dynamic_id, content, pic_url, timestamp, DYNAMIC_DICT[uid]
        )
        logger.debug(str(DYNAMIC_DICT[uid]), prefix, Fore.LIGHTBLUE_EX)

    # 检测删除动态
    st = {str(item["id_str"]) for item in items}
    last_key = id_key(items[-1]["id_str"])
    del_list = []
    for _id in DYNAMIC_DICT[uid]:
        if id_key(_id) >= last_key and _id not in st:
            content, pic_url, timestamp = DYNAMIC_DICT[uid][_id]
            image = get_image(pic_url, headers, prefix, "bili", uname, "dynamic")

            url = f"https://t.bilibili.com/{_id}"
            logger.info(
                f"【{uname}】删除动态：\n{content}, url: {url}\npics: {fmt_pics(pic_url)}",
                prefix,
                Fore.LIGHTBLUE_EX,
            )
            notify(
                f"【{uname}】删除动态",
                content,
                on_click=url,
                image=image,
                icon=icon_path,
                pic_url=pic_url,
                uid=uid,
                source="query_bilidynamic",
            )
            del_list.append(_id)

    for _id in del_list:
        del DYNAMIC_DICT[uid][_id]
        dyn_del("bili", uid, _id)
    return get_active(DYNAMIC_DICT, uid)


def query_bilidynamic(uid, reporter) -> bool:
    """抓取并处理单个用户的 B 站动态，返回本地权重。"""
    if uid is None:
        return False
    uid = str(uid)
    items = fetch_bili_dynamic(uid, reporter)
    if items is None:
        return False
    return process_bili_dynamic(uid, items, reporter)


# 此方法已废弃
# def query_live_status(uid=None):
#     if uid is None:
#         return
#     uid = str(uid)
#     query_url = 'http://api.bilibili.com/x/space/acc/info?mid={}&my_ts={}'.format(
#         uid, int(time.time()))
#     headers = get_headers(uid)
#     response = requests.get(
#         query_url, '查询直播状态', headers=headers, timeout=10)
#     if util.check_response_is_ok(response):
#         result = json.loads(response.text)
#         if result['code'] != 0:
#             logger.error('请求返回数据code错误：{code}'.format(
#                 code=result['code']), prefix)
#         else:
#             name = result['data']['name']
#             try:
#                 live_status = result['data']['live_room']['liveStatus']
#             except (KeyError, TypeError):
#                 logger.error('【{uid}】获取不到liveStatus'.format(uid=uid), prefix)
#                 return

#             if LIVING_STATUS_DICT.get(uid) is None:
#                 LIVING_STATUS_DICT[uid] = live_status
#                 logger.info(Fore.LIGHTBLUE_EX+'【{uname}】初始化'.format(uname=name), prefix)
#                 return

#             if LIVING_STATUS_DICT.get(uid) != live_status:
#                 LIVING_STATUS_DICT[uid] = live_status

#                 room_id = result['data']['live_room']['roomid']
#                 room_title = result['data']['live_room']['title']
#                 room_cover_url = result['data']['live_room']['cover']

#                 if live_status == 1:
#                     logger.info(Fore.LIGHTGREEN_EX+'【{name}】开播了,准备推送：{room_title}'.format(
#                         name=name, room_title=room_title), prefix)
#                     push.push_for_bili_live(
#                         name, room_id, room_title, room_cover_url)


def fetch_live_status_batch(uid_list, reporter):
    """批量抓取 B 站直播状态，返回 {uid: item_info}；失败返回 None。"""
    prefix = "【查询B站直播】"
    cookie = config.BiliCookies

    def sleep(t):
        reporter.set_status(
            Slot.LIVE,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTBLUE_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    if uid_list is None or len(uid_list) == 0:
        return
    query_url = "https://api.live.bilibili.com/room/v1/Room/get_status_info_by_uids"
    headers = get_headers(list(uid_list)[0])
    data = json.dumps({"uids": list(map(int, uid_list))})
    resp = fetch_json(query_url, headers, cookie, data=data)
    if not resp.ok:
        if resp.kind == NETWORK:
            logger.warning(
                f"网络错误, error:{resp.error}, 休眠一分钟, url: {query_url} ", prefix
            )
            sleep(60)
        elif resp.kind == STATUS:
            logger.warning(
                f"请求错误 status:{resp.status}, 休眠一分钟, url: {query_url}",
                prefix,
            )
            sleep(60)
        else:
            logger.error(
                f"解析content出错:{resp.error}, 休眠一分钟, url: {query_url} \ncontent:{resp.content}",
                prefix,
            )
            sleep(60)
        return
    result = resp.data
    if result["code"] != 0:
        logger.error(
            f'请求返回数据code错误：{result["code"]}, 休眠五分钟, url: {query_url} \ndata:{result}',
            prefix,
        )
        sleep(300)
        return None
    live_status_list = result["data"]
    if not hasattr(live_status_list, "items"):
        logger.warning(
            f"返回数据不完整, 休眠一分钟, url: {query_url} \ndata:{result}", prefix
        )
        sleep(60)
        return None
    return live_status_list


def process_live_status_batch(live_status_list, reporter):
    """处理一批 B 站直播状态：比对、落库、下图、通知。"""
    prefix = "【查询B站直播】"
    special = set((config.get("bili", "special_list") or "").split(","))

    def sleep(t):
        reporter.set_status(
            Slot.LIVE,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTBLUE_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    for uid, item_info in live_status_list.items():
        try:
            uname = item_info["uname"] or USER_NAME_DICT.get(uid, uid)
            area = item_info["area_v2_name"]
            face = item_info["face"]
            live_status = item_info["live_status"]
            room_id = item_info["room_id"]
            room_title = item_info["title"]
            room_cover_url = item_info["cover_from_user"] or ROOM_COVER_DICT.get(
                uid, ""
            )
            keyframe = item_info["keyframe"]
        except (KeyError, TypeError):
            logger.error(
                f"【{uid}】返回数据不完整, 休眠一分钟, data:{item_info}",
                prefix,
            )
            sleep(60)
            return
        live_url = f"https://live.bilibili.com/{room_id}"
        reporter.set_status(
            Slot.LIVE,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.CYAN
            + f"查询{uname}直播状态"
            + Style.RESET_ALL,
        )
        # 头像与动态侧共用 bili.face：同一张图只是 URL 形式不同就不改写
        if face and _face_key(face) != _face_key(USER_FACE_DICT.get(uid)):
            USER_FACE_DICT[uid] = face

        if LIVING_STATUS_DICT.get(uid) is None:
            # 首次见到该用户：昵称/头像直接写入共用的用户信息，不做变更推送
            USER_NAME_DICT[uid] = uname
            _save_user_info(uid)
            ROOM_TITLE_DICT[uid] = room_title
            LIVING_STATUS_DICT[uid] = live_status
            if room_cover_url == "":
                room_cover_url = keyframe
            ROOM_COVER_DICT[uid] = room_cover_url
            _save_live_info(uid)
            if live_status == 1:
                logger.info(f"【{uname}】【{area}】【{room_title}】直播中", prefix)
            else:
                logger.info(
                    f"【{uname}】【{area}】【{room_title}】未开播",
                    prefix,
                    Fore.CYAN,
                )
            continue

        icon_path = get_icon(get_headers(uid), face, prefix, "bili", uname, "face")

        image = get_image(room_cover_url, get_headers(uid), prefix, "bili", uname, "cover")

        chk_diff = partial(
            check_diff,
            uid=uid,
            uname=uname,
            prefix=prefix,
            color=Fore.CYAN,
            on_click=live_url,
            icon_path=icon_path,
            source="query_live_status_batch",
        )
        # 昵称与动态侧共用同一份状态：改名由先看到的一侧推送，另一侧就是"无变化"
        chk_diff(uname, USER_NAME_DICT, "B站昵称")
        _save_user_info(uid)
        chk_diff(room_title, ROOM_TITLE_DICT, "直播间标题")

        if room_cover_url:
            chk_diff(
                room_cover_url,
                ROOM_COVER_DICT,
                "直播间封面",
                pic=room_cover_url,
                image=image,
            )

        if LIVING_STATUS_DICT[uid] != live_status:
            if live_status == 1:
                logger.info(
                    f"【{uname}】【{area}】【{room_title}】开播了, url: {live_url}",
                    prefix,
                )
                if uid in special:
                    audio = {
                        "src": "ms-winsoundevent:Notification.Looping.Alarm",
                        "loop": "true",
                    }
                else:
                    audio = None
                notify(
                    f"【{uname}】开播了",
                    f"【{area}】" + room_title,
                    on_click=live_url,
                    audio=audio,
                    image=image,
                    icon=icon_path,
                    pic_url=room_cover_url,
                    uid=uid,
                    source="query_live_status_batch",
                )
            else:
                logger.info(f"【{uname}】下播了", prefix, Fore.CYAN)
            LIVING_STATUS_DICT[uid] = live_status
        elif live_status == 1:
            logger.debug(
                f"【{uname}】【{area}】【{room_title}】直播中", prefix, Fore.GREEN
            )
        else:
            logger.debug(
                f"【{uname}】【{area}】【{room_title}】未开播", prefix, Fore.CYAN
            )
        _save_live_info(uid)



def query_live_status_batch(uid_list, reporter):
    """抓取并处理一批用户的 B 站直播状态。"""
    live_status_list = fetch_live_status_batch(uid_list, reporter)
    if live_status_list is None:
        return
    process_live_status_batch(live_status_list, reporter)


def get_headers(uid):
    headers = general_headers.copy()
    headers["origin"] = "https://www.bilibili.com/"
    headers["referer"] = f"https://space.bilibili.com/{uid}/dynamic"
    headers["Dnt"] = "1"
    headers["sec-fetch-site"] = "same-site"
    headers["sec-fetch-mode"] = "cors"
    headers["sec-fetch-dest"] = "empty"
    return headers
