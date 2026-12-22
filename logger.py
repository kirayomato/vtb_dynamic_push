import io
from enum import IntEnum
import logging
from logging.handlers import TimedRotatingFileHandler
import sys
import os
from colorama import Fore, Style
from time import time
from collections import deque
from tqdm import tqdm
import shutil
from datetime import datetime, timedelta
import unicodedata
from apscheduler.schedulers.background import BackgroundScheduler

prefix_dict = {}


class LogSink(io.StringIO):
    """日志转发流：把写入的文本分发给订阅者。

    使用方通过 subscribe() 注册回调，写入时同步分发。
    """

    def __init__(self):
        super().__init__()
        self._subscribers = []

    def subscribe(self, handler):
        """注册订阅者，handler 接收写入的日志文本。"""
        self._subscribers.append(handler)

    def write(self, s):
        for handler in self._subscribers:
            handler(s)
        return super().write(s)


#: 供 web 等模块订阅的日志转发流
output_stream = LogSink()


def process_prefix(prefix):
    if prefix in prefix_dict:
        return prefix_dict[prefix]
    cnt = 0
    for char in prefix:
        """判断字符是否为全角"""
        width = unicodedata.east_asian_width(char)
        # 'F' = Fullwidth, 'W' = Wide (如中文、日文)
        if width in ("F", "W"):
            cnt += 2
        else:
            cnt += 1
    prefix_dict[prefix] = (16 - cnt) * " " + prefix
    return prefix_dict[prefix]


#: 控制台输出流。colorama.init() 在运行期会替换 sys.stdout，这里固定为导入时的
#: 流对象；状态行与日志必须共用同一个对象，tqdm.write 才能识别并清屏重绘状态行。
_console_stream = sys.stdout


class TqdmOutputStream:
    """兼容 tqdm 的日志输出流。

    write 只缓存，flush 时整条交给 tqdm.write（StreamHandler 每次 emit 末尾
    都会 flush）。整条一次写出只清屏重绘一次：多行日志中间不会插入面板重绘，
    其 ANSI 颜色不会被状态行的复位码打断。
    """

    def __init__(self):
        self._pending = ""

    def write(self, s):
        self._pending += s
        return len(s)

    def flush(self):
        if not self._pending:
            return
        text = self._pending[:-1] if self._pending.endswith("\n") else self._pending
        self._pending = ""
        tqdm.write(text, file=_console_stream)


def move_old_logs(directory):
    """
    将指定目录及其子目录下修改日期在一个月前的 .log 文件移动到 old 文件夹中。

    :param directory: 要处理的目录路径
    """
    # 获取一个月前的日期
    old_date = datetime.now() - timedelta(days=15)
    old_dir = os.path.join(directory, "old")  # old 文件夹路径

    os.makedirs(old_dir, exist_ok=True)

    # 遍历目录及其子目录下的所有文件
    for file in os.listdir(directory):
        if ".log" in file:  # 只处理 .log 文件
            file_path = os.path.join(directory, file)
            # 获取文件的最后修改时间
            file_mtime = datetime.fromtimestamp(os.path.getmtime(file_path))
            # 如果修改时间早于一个月前，则移动文件
            if file_mtime < old_date:
                try:
                    shutil.move(file_path, os.path.join(old_dir, file))
                    logger.debug(f"已将 {file_path} 移动到 {old_dir}")
                except Exception as e:
                    logger.error(f"移动 {file_path} 失败: {e}")


class mylogger:
    def __init__(self, log_dir="log"):
        self.log_dir = log_dir
        self.error_count = deque(maxlen=10)  # 限制错误计数队列长度
        #: "一小时内累计大量报错"时的告警回调，未注册则不告警
        self.error_notifier = None
        #: 日志旁路钩子列表，签名 handler(level, msg, prefix)
        self.log_hooks = []
        os.makedirs(log_dir, exist_ok=True)
        self.log_level = logging.INFO
        self._setup_loggers()
        self.move_old_task = BackgroundScheduler()
        self.move_old_task.add_job(
            move_old_logs, "cron", hour=0, minute=0, args=[log_dir]
        )
        self.move_old_task.start()

    def set_error_notifier(self, handler):
        """注册报错告警回调，签名同 notify(title, body)。"""
        self.error_notifier = handler

    def add_log_hook(self, handler):
        """注册日志旁路钩子，签名 handler(level, msg, prefix)。"""
        self.log_hooks.append(handler)

    def _setup_loggers(self):
        """配置日志处理器"""
        formatter = logging.Formatter(
            "%(asctime)s|%(filename)14s|line:%(lineno)3d|%(levelname)7s|%(message)s"
        )
        logging.getLogger("urllib3").setLevel(logging.INFO)
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        # 控制台日志
        self.console_logger = self._create_console_logger(formatter)
        # 文件日志
        self.file_logger = self._create_file_logger(formatter)

    def _create_console_logger(self, formatter):
        """创建控制台日志记录器"""
        logger = logging.getLogger("console")
        logger.setLevel(self.log_level)
        logger.propagate = False  # 防止日志传递给根记录器

        console_handler = logging.StreamHandler(stream=TqdmOutputStream())
        web_handler = logging.StreamHandler(stream=output_stream)
        console_handler.setFormatter(formatter)
        web_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

        logger.addHandler(web_handler)
        return logger

    def _create_file_logger(self, formatter):
        """创建文件日志记录器"""
        logger = logging.getLogger("file")
        logger.setLevel(self.log_level)
        logger.propagate = False

        # 创建定时轮转文件处理器
        file_handler = TimedRotatingFileHandler(
            filename=f"{self.log_dir}/vtb_dynamic.log",
            encoding="utf-8",
            when="midnight",
            interval=1,
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        return logger

    def _log_message(self, level, msg, prefix="", color=""):
        """通用日志记录方法"""
        for hook in self.log_hooks:
            hook(level, msg, prefix)
        prefix = process_prefix(prefix)
        if not msg.startswith("【"):  # 忽略以【开头的日志
            msg = " " + msg
        full_msg = prefix + msg

        # 记录到文件
        getattr(self.file_logger, level)(full_msg, stacklevel=3)

        # 记录到控制台（带颜色）
        if color:
            full_msg = color + full_msg + Style.RESET_ALL
        if logging.getLevelNamesMapping()[level.upper()] >= self.log_level:
            getattr(self.console_logger, level)(full_msg, stacklevel=3)

    def info(self, msg, prefix="", color=Fore.LIGHTGREEN_EX):
        self._log_message("info", msg, prefix, color)

    def debug(self, msg, prefix="", color=""):
        self._log_message("debug", msg, prefix, color)

    def warning(self, msg, prefix="", color=Fore.YELLOW):
        self._log_message("warning", msg, prefix, color)

    def error(self, msg, prefix="", color=Fore.RED, count=True):
        if count:
            self.error_count.append(time())
            while len(self.error_count) and time() - self.error_count[0] > 3600:
                self.error_count.popleft()
            if len(self.error_count) == 10 and self.error_notifier is not None:
                self.error_notifier(
                    "检测到大量报错",
                    f"一小时内累计报错{len(self.error_count)}次，请检查运行状态",
                )

        self._log_message("error", msg, prefix, color)


class Slot(IntEnum):
    """控制台面板的槽位，顺序即面板显示顺序。"""

    BILI = 0  # B站动态
    WEIBO = 1  # 微博动态
    LIVE = 2  # B站直播
    AFD = 3  # 爱发电动态


class OutputManager:
    """管理控制台面板的状态行与就绪门控。

    对外按 Slot 寻址，调用方不依赖行号。状态直接写入对应的状态行，
    但在所有任务完成初始化（sum(swi) == cnt）之前只暂存不显示。
    """

    def __init__(self, bars):
        self.bars = bars
        self.msg = [""] * len(bars)
        self.swi = [0] * len(bars)
        self.cnt = 0

    def _ready(self):
        return sum(self.swi) == self.cnt

    def _render(self, slot):
        bar = self.bars[slot]
        text = self.msg[slot]
        if text and getattr(bar, "desc", None) != text:
            bar.set_description_str(text)

    def set_status(self, slot, text):
        """写入某个槽位的状态行；未就绪时只暂存不显示。"""
        self.msg[slot] = text
        if self._ready():
            self._render(slot)

    def mark_ready(self, slot):
        """标记某个槽位对应的任务已完成初始化，就绪时补显示已暂存的状态。"""
        self.swi[slot] = 1
        if self._ready():
            for i in range(len(self.bars)):
                self._render(i)

    def is_ready(self, slot):
        """某个槽位对应的任务是否已完成初始化。"""
        return bool(self.swi[slot])

    def inc_cnt(self):
        """增加已完成初始化的任务计数"""
        self.cnt += 1


def _make_status_bars():
    """每个槽位一个只显示文本的 tqdm 状态行，按 Slot 顺序自上而下排列。

    非 tty（重定向输出）时禁用，避免把控制序列写进管道。
    """
    disable = not _console_stream.isatty()
    return [
        tqdm(
            total=0,
            bar_format="{desc}",
            position=i,
            leave=True,
            file=_console_stream,
            disable=disable,
        )
        for i in range(len(Slot))
    ]


logger = mylogger()
output_manager = OutputManager(_make_status_bars())
