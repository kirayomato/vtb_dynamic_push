from datetime import datetime
from functools import partial
import json
import re
import time
from push import notify
from config import global_config as config
from logger import logger, Slot
import requests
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
    fmt_pics_field,
    format_re,
    get_active,
    get_icon,
    get_image,
    get_video,
    id_key,
    is_video_file,
    proxies,
)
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

DYNAMIC_DICT = {}
USER_FACE_DICT = {}
USER_SIGN_DICT = {}
USER_NAME_DICT = {}
USER_COUNT_DICT = {}
prefix = "【查询微博状态】"

_prefix = "【微博持久化】"

#: 本进程内已完成"特别关注图片兜底"的用户，避免每个轮询周期重复扫描。
#: 进程重启即清空，会重新兜底。
_SPECIAL_BACKFILLED = set()

#: 本进程内已打印过初始化日志的用户，每个用户每进程只打印一次。
_INIT_REPORTED = set()

#: 微博图床尺寸段，按清晰度从高到低。
#: m.weibo.cn 的 pics[] 只给 url(orj360) 与 large 两个候选，large 里的实际
#: 路径段才是清晰度判据（实测为 mw2000）；未知段排在所有已知段之后，避免把
#: community-share 之类非尺寸路径误判为高清。
_PIC_SIZE_ORDER = (
    "large",
    "mw2000",
    "orj1080",
    "orj720",
    "orj540",
    "bmiddle",
    "orj360",
    "thumbnail",
)


def _pic_size_rank(url):
    parts = url.split("?", 1)[0].split("/")
    seg = parts[-2] if len(parts) >= 2 else ""
    try:
        return _PIC_SIZE_ORDER.index(seg)
    except ValueError:
        return len(_PIC_SIZE_ORDER)


def pick_pic_url(pic):
    """按尺寸段优先级从单张微博图片信息里选最清晰的 URL。"""
    candidates = []
    large = pic.get("large")
    if isinstance(large, dict) and large.get("url"):
        candidates.append(large["url"])
    if pic.get("url"):
        candidates.append(pic["url"])
    return min(candidates, key=_pic_size_rank) if candidates else None


def get_video_urls(mblog):
    """提取微博里可下载的视频地址，返回 [(url, 文件名提示)]。

    两个来源：
      1. 视频微博：page_info。实测同一条视频会给出三套地址，清晰度不同：
         - page_info.urls（mp4_720p_mp4 / mp4_hd_mp4 / mp4_ld_mp4）：720p 是这里
           独占的更高清版本，和 media_info 的 stream_url_hd 是两个不同文件；
         - media_info.stream_url / stream_url_hd：手机端默认播放用的 mp4 直链（约 540p）；
         - media_info.mp4_720p_mp4 / mp4_hd_url / mp4_sd_url：桌面端老字段。
         按清晰度从高到低取第一个可保存的地址。
      2. 实况照片：pics[].videoSrc，微博把每张 live photo 的视频挂在对应图片上，
         地址形如 .../media/play?livephoto=xxx.mov，路径固定没有文件名，只能用 pid。
         type=gifvideos 是 GIF 动图转成的 mp4（label=gif_mp4），不是视频，跳过。
    自身没有视频时回落到被转发的原微博。
    """
    urls = []
    page = mblog.get("page_info") or {}
    media = page.get("media_info") or {}
    qualities = page.get("urls") or {}
    candidates = [
        qualities.get("mp4_720p_mp4"),
        qualities.get("mp4_hd_mp4"),
        media.get("mp4_720p_mp4"),
        media.get("mp4_hd_url"),
        qualities.get("mp4_ld_mp4"),
        media.get("mp4_sd_url"),
        media.get("stream_url_hd"),
        media.get("stream_url"),
    ]
    for url in candidates:
        if is_video_file(url):
            urls.append((url, None))
            break
    for pic in mblog.get("pics") or []:
        if pic.get("type") == "gifvideos":
            continue
        src = pic.get("videoSrc")
        if src:
            urls.append((src, pic.get("pid")))
    if not urls and mblog.get("retweeted_status"):
        return get_video_urls(mblog["retweeted_status"])
    return urls


def save_videos(mblog, headers, uname):
    """下载该微博的全部视频（正片 + 实况照片）。失败只告警，不影响状态入库。"""
    try:
        paths = []
        for url, name in get_video_urls(mblog):
            path = get_video(url, headers, prefix, "weibo", uname, "video", name=name)
            if path:
                paths.append(path)
    except Exception as e:
        logger.warning(f"保存视频失败: {e}", prefix)
        return


def init_state():
    """从本地数据库恢复上次运行的状态，避免重新初始化。

    由 main.py 在启动查询线程前显式调用，不在 import 期执行，
    避免导入本模块就产生建库、连库等副作用。
    """
    try:
        loaded = dyn_load("weibo")
        for uid, items in loaded.items():
            DYNAMIC_DICT[uid] = items
        for store, target in (
            ("weibo.name", USER_NAME_DICT),
            ("weibo.face", USER_FACE_DICT),
            ("weibo.sign", USER_SIGN_DICT),
            ("weibo.count", USER_COUNT_DICT),
        ):
            target.update(kv_load(store))
        logger.info(
            f"已从本地数据库恢复微博状态: 用户{len(DYNAMIC_DICT)}个/"
            f"{sum(len(v) for v in DYNAMIC_DICT.values())}条微博",
            _prefix,
            Fore.LIGHTYELLOW_EX,
        )
    except Exception as e:
        logger.error(f"恢复微博持久化状态失败: {e}", _prefix)


def _save_user_info(uid):
    kv_set("weibo.name", uid, USER_NAME_DICT.get(uid))
    kv_set("weibo.face", uid, USER_FACE_DICT.get(uid))
    kv_set("weibo.sign", uid, USER_SIGN_DICT.get(uid))


cookies_valid = False
#: Cookie 连续失效后暂停查询，等 Cookie 更新自动恢复。
_cookie_guard = CookieSuspend("微博")


def query_valid(uid, cookie):
    if not uid:
        logger.warning("未配置微博cookie检测uid", prefix)
        return True
    # 已挂起时不再发校验请求，挂起状态由 query_weibodynamic 的恢复检测解除
    if _cookie_guard.suspended(cookie, prefix):
        return True
    query_url = f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}&containerid=107603{uid}&count=25"
    headers = get_headers(uid)
    global cookies_valid
    cookies_valid = False
    try:
        response = requests.get(
            query_url, headers=headers, cookies=cookie, proxies=proxies, timeout=10
        )
        result = json.loads(response.text)
        cards = result["data"]["cards"]
        for card in cards:
            if card["mblog"]["visible"]["type"] == 10:
                cookies_valid = True
                break
        return cookies_valid
    except:
        return True


def fetch_weibo_dynamic(uid, reporter):
    """抓取一条微博原始 cards 及其解析所需字段。

    失败（Cookie 失效、风控、结构异常、退避）返回 None；成功返回字典，其中
    cards 为空表示无内容（初始化/空主页由 process 决定怎么处理）。
    """
    prefix = "【查询微博状态】"
    cookie = config.WeiboCookies
    if _cookie_guard.suspended(cookie, prefix):
        reporter.set_status(
            Slot.WEIBO,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.YELLOW
            + "Cookie失效, 等待更新后恢复"
            + Style.RESET_ALL,
        )
        return None
    cookies_check = config.get("weibo", "enable_cookie_check")

    def sleep(t):
        reporter.set_status(
            Slot.WEIBO,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " - "
            + Fore.LIGHTYELLOW_EX
            + "休眠中"
            + Style.RESET_ALL,
        )
        time.sleep(t)

    if uid is None:
        return None
    query_url = f"https://m.weibo.cn/api/container/getIndex?type=uid&value={uid}&containerid=107603{uid}&count=25"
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
            if resp.status == 403:
                logger.error(f"触发风控, 休眠十分钟, {error_text}", prefix)
                sleep(600)
            elif resp.status == 432:
                global cookies_valid
                cookies_valid = False
                logger.warning("微博Cookie无效, code:432", prefix)
                notify(
                    "微博Cookie无效",
                    "code:432",
                    on_click="https://m.weibo.cn/",
                    source="utils",
                )
                if not _cookie_guard.count_failure(cookie, prefix):
                    sleep(300)
            else:
                logger.warning(f"请求错误, 休眠一分钟, {error_text}", prefix)
                sleep(60)
        else:
            logger.error(
                f"【{uid}】解析content出错:{resp.error}, 休眠一分钟, url: {query_url} \ncontent:{resp.content}",
                prefix,
            )
            sleep(60)
        return None
    result = resp.data
    if result["ok"] not in (0, 1):
        if result["ok"] == -100:
            if "passport.weibo.com" in result["url"]:
                logger.warning('微博Cookie无效, result["ok"]: -100', prefix)
                notify(
                    "微博Cookie无效",
                    'result["ok"]: -100',
                    on_click="https://m.weibo.cn/",
                    source="utils",
                )
                if _cookie_guard.count_failure(cookie, prefix):
                    return None
            else:
                logger.error(
                    f'触发风控，请完成验证码校验, 休眠五分钟\n{result["url"]} , url: {query_url} \ndata:{result}',
                    prefix,
                )
                notify(
                    "触发微博风控",
                    "请完成验证码校验",
                    on_click=result["url"],
                    source="utils",
                )
        else:
            logger.error(
                f'【{uid}】请求返回数据code错误:{result["ok"]}, 休眠五分钟, msg:{result["msg"]}, url: {query_url} \ndata:{result}',
                prefix,
            )
        sleep(300)
        return None
    try:
        cards = [
            i
            for i in result["data"]["cards"]
            if i["card_type"] == 9 and i["mblog"]["user"]["id"] == int(uid)
        ]
        if len(cards) == 0:
            if DYNAMIC_DICT.get(uid):
                if cookies_check == "true":
                    uname = USER_NAME_DICT.get(uid, uid)
                    logger.warning(f"微博Cookie无效, {uname}主页为空", prefix)
                    notify(
                        "微博Cookie无效",
                        f"{uname}主页为空",
                        on_click="https://m.weibo.cn/",
                        source="utils",
                    )
                    if not _cookie_guard.count_failure(cookie, prefix):
                        sleep(300)
            else:
                logger.debug(f"【{uid}】微博列表为空", prefix)
                DYNAMIC_DICT[uid] = {}
            return {
                "cards": [],
                "total": None,
                "uname": None,
                "face": None,
                "sign": None,
                "home_url": None,
                "cookie_valid": cookies_valid,
            }
        card = cards[0]
        mblog = card["mblog"]
        user = mblog["user"]
        uname = user["screen_name"] or USER_NAME_DICT.get(uid, "")
        face = user["profile_image_url"] or USER_FACE_DICT.get(uid, "")
        face = face.split("?", 1)[0]
        sign = user["description"]
        total = result["data"]["cardlistInfo"]["total"]
        home_url = f"https://m.weibo.cn/profile/{uid}"
    except KeyError:
        logger.error(
            f"【{uid}】返回数据不完整, 休眠一分钟, url: {query_url} \ndata:{result}",
            prefix,
        )
        sleep(60)
        return None
    _cookie_guard.reset()
    return {
        "cards": cards,
        "total": total,
        "uname": uname,
        "face": face,
        "sign": sign,
        "home_url": home_url,
        "cookie_valid": cookies_valid,
    }


def process_weibo_dynamic(uid, payload, reporter):
    """处理一轮微博数据：初始化、比对、落库、下图、存视频、通知。返回权重。"""
    prefix = "【查询微博状态】"
    special = set((config.get("weibo", "special_list") or "").split(","))
    save_video = config.get("weibo", "save_video", "true").lower() != "false"

    def get_pic(card):
        pic_url = card.get("pics")
        if pic_url:
            return [url for pic in pic_url if (url := pick_pic_url(pic))] or None
        elif "page_info" in card:
            return card["page_info"]["page_pic"]["url"]
        return None

    def get_content(mblog):
        action = "微博更新"
        pic_url = get_pic(mblog)
        if mblog.get("raw_text"):
            content = mblog["raw_text"]
        else:
            content = re.sub(r"<[^>]+>", "", mblog["text"])

        if "retweeted_status" in mblog:
            action = "转发微博"
            if mblog["retweeted_status"].get("user"):
                origin_user = mblog["retweeted_status"]["user"]["screen_name"]
                content += f"\n\n转发**{origin_user}**的微博：\n> "
            else:
                content += "\n\n转发微博：\n> "
            if not pic_url:
                pic_url = get_pic(mblog["retweeted_status"])
            content += format_re(
                re.sub(r"<[^>]+>", "", mblog["retweeted_status"]["text"])
            )
        return content, pic_url, action

    cards = payload["cards"]
    total = payload["total"]
    if not cards:
        if not DYNAMIC_DICT.get(uid):
            DYNAMIC_DICT[uid] = {}
        return 1
    uname = payload["uname"]
    face = payload["face"]
    sign = payload["sign"]
    home_url = payload["home_url"]
    cookies_valid = payload["cookie_valid"]
    headers = get_headers(uid)
    reporter.set_status(
        Slot.WEIBO,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        + " - "
        + Fore.LIGHTYELLOW_EX
        + f"查询{uname}微博"
        + Style.RESET_ALL,
    )
    # 特别关注图片兜底：本进程首次查询该用户时，把当前 feed 内全部图片落盘。
    # get_icon 内部有文件存在性短路，重复执行只做廉价 stat，不会重复下载。
    if uid in special and uid not in _SPECIAL_BACKFILLED:
        _SPECIAL_BACKFILLED.add(uid)
        weibo_last = str(cards[-1]["mblog"]["id"])
        weibo_last_key = id_key(weibo_last)
        for card in cards:
            mblog = card["mblog"]
            if id_key(mblog["id"]) >= weibo_last_key:
                _content, pic_url, _action = get_content(mblog)
                if pic_url:
                    get_image(pic_url, headers, prefix, "weibo", uname, "dynamic")
                if save_video:
                    save_videos(mblog, headers, uname)
    if not DYNAMIC_DICT.get(uid):
        DYNAMIC_DICT[uid] = {}
        USER_FACE_DICT[uid] = face
        USER_SIGN_DICT[uid] = sign
        USER_NAME_DICT[uid] = uname
        USER_COUNT_DICT[uid] = total
        kv_set("weibo.count", uid, total)
        LAST_ID = str(cards[-1]["mblog"]["id"])
        last_id_key = id_key(LAST_ID)
        for card in cards:
            mblog = card["mblog"]
            mblog_id = str(mblog["id"])
            url = card["scheme"]
            if id_key(mblog_id) >= last_id_key:
                created_at = datetime.strptime(
                    mblog["created_at"], "%a %b %d %H:%M:%S +0800 %Y"
                ).timestamp()
                content, pic_url, action = get_content(mblog)
                # 存时间戳而非datetime对象，保证可持久化且get_active可比较
                DYNAMIC_DICT[uid][mblog_id] = content, pic_url, created_at

        _save_user_info(uid)
        dyn_set_many("weibo", uid, DYNAMIC_DICT[uid])
        created_at = datetime.strptime(
            cards[-1]["mblog"]["created_at"], "%a %b %d %H:%M:%S %z %Y"
        )
        display_time = created_at.strftime("%Y-%m-%d %H:%M:%S")
        _INIT_REPORTED.add(uid)
        logger.info(
            f"【{uname}】微博初始化, len={len(DYNAMIC_DICT[uid])}, last: {display_time}",
            prefix,
            Fore.LIGHTYELLOW_EX,
        )
        logger.debug(
            f"【{uname}】微博初始化 {DYNAMIC_DICT[uid]}", prefix, Fore.LIGHTYELLOW_EX
        )
        return get_active(DYNAMIC_DICT, uid)

    if uid not in _INIT_REPORTED:
        _INIT_REPORTED.add(uid)
        created_at = datetime.strptime(
            cards[-1]["mblog"]["created_at"], "%a %b %d %H:%M:%S %z %Y"
        )
        display_time = created_at.strftime("%Y-%m-%d %H:%M:%S")
        logger.info(
            f"【{uname}】微博初始化, len={len(DYNAMIC_DICT[uid])}, last: {display_time}",
            prefix,
            Fore.LIGHTYELLOW_EX,
        )

    icon_path = get_icon(headers, face, prefix, "weibo", uname, "face")

    chk_diff = partial(
        check_diff,
        uid=uid,
        uname=uname,
        prefix=prefix,
        color=Fore.LIGHTYELLOW_EX,
        on_click=home_url,
        icon_path=icon_path,
        source="query_weibodynamic",
    )
    chk_diff(face, USER_FACE_DICT, "微博头像", pic=face)
    chk_diff(sign, USER_SIGN_DICT, "微博签名")
    chk_diff(uname, USER_NAME_DICT, "微博昵称")
    _save_user_info(uid)

    # 恢复上限按 ts 截掉的旧条目仍在库里：按本轮 feed 的 id 补回基线，
    # 让离线期间的修改能走 CHANGED，而不是被当成首次见到的旧动态。
    missing = [
        str(card["mblog"]["id"])
        for card in cards
        if str(card["mblog"]["id"]) not in DYNAMIC_DICT[uid]
    ]
    if missing:
        DYNAMIC_DICT[uid].update(dyn_load_by_ids("weibo", uid, missing))

    cnt = 0
    # 本轮开始前记录的最大 id 作为"新微博"分界线，循环内固定不变。
    # id_key 按数值比较，避免不同位数的 id 被字符串序错判。
    max_id = max(DYNAMIC_DICT[uid], key=id_key)
    notified = False
    # cards 按时间倒序(最新在前)：不再按旧 id 过滤，feed 内每条都重新解析比对。
    # NEW/OLD_NEW/CHANGED 才走完整流程，UNCHANGED 静默跳过（轻量比对）。
    for card in cards:
        mblog = card["mblog"]
        mblog_id = str(mblog["id"])
        try:
            content, pic_url, action = get_content(mblog)
        except (KeyError, TypeError) as e:
            # 单张卡片结构异常不该中断整轮：已入库的保留旧值，未入库的下轮再来
            logger.error(f"【{uname}】微博解析错误: {e}", prefix)
            continue
        if not content and mblog_id in DYNAMIC_DICT[uid]:
            # 解析失败不能当成"内容被清空"，保留旧值等下一轮再比
            continue

        status, diff = classify_item(
            mblog_id, content, pic_url, DYNAMIC_DICT[uid], max_id
        )
        if status == UNCHANGED:
            continue

        created_at = datetime.strptime(
            mblog["created_at"], "%a %b %d %H:%M:%S +0800 %Y"
        )
        display_time = created_at.strftime("%Y-%m-%d %H:%M:%S")
        url = card["scheme"]
        image = get_image(pic_url, headers, prefix, "weibo", uname, "dynamic")

        if status == CHANGED:
            # 编辑不改发布时间：沿用旧 ts，只往表里追加一个新版本行
            old_ts = DYNAMIC_DICT[uid][mblog_id][2]
            logger.info(
                f"【{uname}】修改了微博（{diff.fields}）({total}) {display_time}：\n"
                f"{diff.summary()}, url: {url}{fmt_pics_field(pic_url)}",
                prefix,
                Fore.LIGHTYELLOW_EX,
            )
            notify(
                f"【{uname}】修改了微博",
                diff.push_summary(),
                on_click=url,
                image=image,
                icon=icon_path,
                pic_url=pic_url,
                uid=uid,
                source="query_weibodynamic",
            )
            dyn_commit(
                "weibo", uid, mblog_id, content, pic_url, old_ts, DYNAMIC_DICT[uid]
            )
            # 视频下载放最后：失败或耗时都不影响入库与通知
            if save_video:
                save_videos(mblog, headers, uname)
            continue

        # NEW / OLD_NEW：都入库、下图、下视频、打日志；OLD_NEW 是旧 id，只不做通知
        if status == NEW and action in ["微博更新", "转发微博"]:
            cnt += 1
        logger.info(
            f"【{uname}】{action}({total}) {display_time}：\n{content}, url: {url}{fmt_pics_field(pic_url)}"
            + ("（历史微博，不进行推送）" if status == OLD_NEW else ""),
            prefix,
            Fore.LIGHTYELLOW_EX,
        )
        if status == NEW and not notified:
            if (datetime.now() - created_at).total_seconds() < 24 * 3600:
                notify(
                    f"【{uname}】{action}",
                    content,
                    on_click=url,
                    image=image,
                    icon=icon_path,
                    pic_url=pic_url,
                    uid=uid,
                    source="query_weibodynamic",
                )
                notified = True
        dyn_commit(
            "weibo",
            uid,
            mblog_id,
            content,
            pic_url,
            created_at.timestamp(),
            DYNAMIC_DICT[uid],
        )
        logger.debug(str(DYNAMIC_DICT[uid]), prefix, Fore.LIGHTYELLOW_EX)
        # 视频下载放最后：失败或耗时都不影响入库与通知
        if save_video:
            save_videos(mblog, headers, uname)

    _total = USER_COUNT_DICT[uid]
    USER_COUNT_DICT[uid] = total
    kv_set("weibo.count", uid, total)
    if total == _total + cnt:
        return get_active(DYNAMIC_DICT, uid)

    if total < _total + cnt:
        action = "删除了微博，但未能找到"
        # 尝试检测被删除的微博
        st = [str(card["mblog"]["id"]) for card in cards]
        last_id = st[-1]
        st = set(st)
        last_key = id_key(last_id)
        del_list = []
        # cookies失效时不进行检测
        if cookies_valid:
            for _id in DYNAMIC_DICT[uid]:
                if id_key(_id) >= last_key and _id not in st:
                    cnt -= 1
                    del_list.append(_id)
                    content, pic_url, timestamp = DYNAMIC_DICT[uid][_id]
                    url = f"https://m.weibo.cn/detail/{_id}"

                    image = get_image(
                        pic_url, headers, prefix, "weibo", uname, "dynamic"
                    )

                    logger.info(
                        f"【{uname}】删除微博：\n{content}, url: {url}{fmt_pics_field(pic_url)}",
                        prefix,
                        Fore.LIGHTYELLOW_EX,
                    )
                    notify(
                        f"【{uname}】删除微博",
                        content,
                        on_click=url,
                        image=image,
                        icon=icon_path,
                        pic_url=pic_url,
                        uid=uid,
                        source="query_weibodynamic",
                    )
            for _id in del_list:
                del DYNAMIC_DICT[uid][_id]
                dyn_del("weibo", uid, _id)
        if total == _total + cnt:
            return get_active(DYNAMIC_DICT, uid)
        elif total > _total + cnt:
            action = "检测到微博被隐藏"
    else:
        action = "发布了微博，但未能抓取"
    logger.info(
        f"【{uname}】{action}：{_total} -> {total}", prefix, Fore.LIGHTYELLOW_EX
    )
    notify(
        f"【{uname}】{action}",
        f"{_total} -> {total}",
        icon=icon_path,
        on_click=f"https://m.weibo.cn/profile/{uid}",
        uid=uid,
        source="query_weibodynamic",
    )
    return get_active(DYNAMIC_DICT, uid)


def query_weibodynamic(uid, reporter) -> bool:
    """抓取并处理单个用户的微博，返回本地权重。"""
    if uid is None:
        return False
    payload = fetch_weibo_dynamic(uid, reporter)
    if payload is None:
        return False
    return process_weibo_dynamic(uid, payload, reporter)


def get_headers(uid):
    headers = general_headers.copy()
    headers["origin"] = "https://m.weibo.cn/"
    headers["referer"] = f"https://m.weibo.cn/u/{uid}"
    headers["mweibo-pwa"] = "1"
    headers["x-requested-with"] = "XMLHttpRequest"
    headers["Sec-Ch-Ua-Mobile"] = "?1"
    headers["Sec-Ch-Ua-Platform"] = "Android"
    headers["User-Agent"] = (
        "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Mobile Safari/537.36 Edg/143.0.0.0"
    )
    return headers
