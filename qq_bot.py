"""QQ 官方机器人推送（私聊 C2C，markdown 消息）。

botpy 客户端必须独占一个 asyncio 事件循环，而本项目其余部分按线程驱动，
所以客户端跑在独立线程里，推送侧通过 run_coroutine_threadsafe 把协程投递到该循环。

推送目标 openid 可以直接写在配置里，也可以留空——机器人收到任意私聊消息时会
自动记录发送者 openid 到 data/qqbot_openid.json，省去手动查询。
"""

import asyncio
import itertools
import json
import os
import threading

from config import global_config
from logger import logger

prefix = "【推送_QQ】"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

try:
    import botpy
    from botpy.message import C2CMessage
    from botpy.types.message import MarkdownPayload

    # botpy 默认把 botpy.log 写在启动目录，这里改到项目的 log/ 下统一轮转清理
    try:
        from botpy.logging import DEFAULT_FILE_HANDLER

        _ext_handlers = [
            dict(DEFAULT_FILE_HANDLER, filename=os.path.join(BASE_DIR, "log", "botpy.log"))
        ]
    except ImportError:
        _ext_handlers = True
except ImportError:
    botpy = None
    logger.error("导入botpy模块失败，无法使用QQ推送")

#: 自动记录的 openid 落盘位置（data 目录已被 .gitignore 忽略）
OPENID_PATH = os.path.join(BASE_DIR, "data", "qqbot_openid.json")

#: 以下全局量由 start_qq_push 在线程内初始化，其余线程只读
_client = None
_loop = None
_ready = threading.Event()
#: 主动消息没有 msg_id，用自增 msg_seq 避免相同内容的推送被判为重复
_seq = itertools.count(1)


def load_openid():
    try:
        with open(OPENID_PATH, "r", encoding="utf-8") as f:
            return json.load(f).get("openid") or None
    except FileNotFoundError:
        return None
    except BaseException as e:
        logger.error(f"读取openid失败: {e}", prefix)
        return None


def save_openid(openid):
    try:
        os.makedirs(os.path.dirname(OPENID_PATH), exist_ok=True)
        with open(OPENID_PATH, "w", encoding="utf-8") as f:
            json.dump({"openid": openid}, f)
    except BaseException as e:
        logger.error(f"保存openid失败: {e}", prefix)


def current_openid():
    """推送目标 openid：配置优先，否则用收到私聊时自动记录的值。"""
    return global_config.get("push_qqbot", "openid", "") or _openid


#: 启动即从落盘文件恢复上次记录的 openid，重启后无需再发消息绑定
_openid = load_openid()


if botpy is not None:

    class QQBotClient(botpy.Client):
        async def on_ready(self):
            _ready.set()
            logger.info("已连接，可接收通知", prefix)

        async def on_c2c_message_create(self, message: C2CMessage):
            """收到私聊即记录 openid，用户给机器人发一条消息就完成绑定。"""
            global _openid
            openid = message.author.user_openid
            if openid != _openid:
                _openid = openid
                save_openid(openid)
                logger.info("推送目标 openid 已记录", prefix)
            await message.reply(content="收到，推送通道已绑定")


def start_qq_push():
    """启动机器人并常驻，由 main 作为线程目标调用（阻塞）。"""
    if global_config.get("push_qqbot", "enable", "false") != "true":
        logger.warning("未开启QQ推送功能", prefix)
        return
    if botpy is None:
        return
    appid = global_config.get("push_qqbot", "appid")
    secret = global_config.get("push_qqbot", "secret")
    if not appid or not secret:
        logger.error("未填写appid或secret", prefix)
        return

    global _client, _loop, _openid
    _openid = load_openid()
    # 本线程新建事件循环：Client.__init__ 会取当前线程的 loop，必须先 set
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)
    try:
        _client = QQBotClient(
            intents=botpy.Intents(public_messages=True), ext_handlers=_ext_handlers
        )
        _loop.run_until_complete(_client.start(appid=appid, secret=secret))
    except BaseException as e:
        logger.error(f"QQ机器人运行出错: {e}", prefix)
        _ready.clear()


def _build_markdown(title, content, url=None, pic_url=None):
    text = f"# {title}\n{content}" if title else content
    if url:
        text += f"\n\n[链接]({url})"
    if pic_url:
        text += f"\n\n![Image]({pic_url})"
    return text


def push_qq(title, content, url=None, pic_url=None, source=None, uid=None):
    """向 QQ 私聊推送一条 markdown 通知。

    推送是通知链路的最后一环，失败只记日志不抛异常，避免拖累同批的其他推送。
    QQ 消息协议没有自定义字段，source/uid 只接收不使用。
    """
    if not _ready.is_set():
        logger.warning("QQ推送未就绪，跳过本次推送", prefix)
        return False
    openid = current_openid()
    if not openid:
        logger.warning("尚无推送目标openid，请先给机器人发一条私聊消息", prefix)
        return False

    content = _build_markdown(title, content, url, pic_url)
    coro = _client.api.post_c2c_message(
        openid=openid,
        msg_type=2,
        msg_seq=next(_seq),
        markdown=MarkdownPayload(content=content),
    )

    try:
        future = asyncio.run_coroutine_threadsafe(coro, _loop)
        future.result(timeout=15)
    except BaseException as e:
        logger.error(f"推送失败: {e}", prefix)
        return False
    logger.debug("推送成功", prefix)
    return True
