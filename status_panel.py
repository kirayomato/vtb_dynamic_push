"""终端底部状态行面板：按槽位固定显示若干行文本，日志经配套流输出不覆盖状态行。

用法：
    panel = StatusPanel(4)
    logging.StreamHandler(panel.log_stream)
    panel.set_status(0, "查询中")

状态行与日志流共用同一个底层终端流（构造时捕获，默认 sys.stdout），
tqdm.write 写日志前会清掉状态行、写完后重绘，两者同屏互不覆盖。
"""

import sys
import threading

from tqdm import tqdm

__all__ = ["StatusPanel", "TqdmLogStream"]


class TqdmLogStream:
    """logging.StreamHandler 用的输出流，日志经 tqdm.write 写出。

    write 只缓存，flush 时把整条内容一次交给 tqdm.write（StreamHandler
    每次 emit 末尾都会 flush）。整条一次写出只清屏重绘一次，多行日志
    中间不会插入面板重绘，其 ANSI 颜色不会被状态行的复位码打断。
    """

    def __init__(self, stream=None):
        self._stream = sys.stdout if stream is None else stream
        self._pending = ""

    def write(self, s):
        self._pending += s
        return len(s)

    def flush(self):
        if not self._pending:
            return
        text = self._pending[:-1] if self._pending.endswith("\n") else self._pending
        self._pending = ""
        tqdm.write(text, file=self._stream)


class StatusPanel:
    """固定在终端底部的多行状态面板，每槽位一行，基于 tqdm。

    槽位是 0..num_slots-1 的行号，按序自上而下排列。非 tty 输出时自动禁用
    （可用 disable 显式覆盖）。

    就绪门控可选：不调用 register(slot) 时状态立即可见；注册了任务后，
    需等所有已注册槽位都 mark_ready(slot) 才开始显示，此前 set_status()
    只暂存文本。
    """

    def __init__(self, num_slots, stream=None, disable=None):
        self._stream = sys.stdout if stream is None else stream
        if disable is None:
            disable = not getattr(self._stream, "isatty", lambda: False)()
        self._lock = threading.RLock()
        self._msg = [""] * num_slots
        self._registered = [False] * num_slots
        self._ready_slots = [False] * num_slots
        self.bars = [
            tqdm(
                total=0,
                bar_format="{desc}",
                position=i,
                leave=True,
                file=self._stream,
                disable=disable,
            )
            for i in range(num_slots)
        ]
        self.log_stream = TqdmLogStream(self._stream)

    def _all_ready(self):
        return all(
            ready
            for registered, ready in zip(self._registered, self._ready_slots)
            if registered
        )

    def _flush_ready(self):
        for i in range(len(self.bars)):
            self._render(i)

    def _render(self, slot):
        text = self._msg[slot]
        bar = self.bars[slot]
        if text and getattr(bar, "desc", None) != text:
            bar.set_description_str(text)

    def set_status(self, slot, text):
        """写入某个槽位的状态行；就绪前只暂存不显示，文本未变时不重绘。"""
        with self._lock:
            self._msg[slot] = text
            if self._all_ready():
                self._render(slot)

    def register(self, slot):
        """登记一个待初始化的槽位；所有已注册槽位就绪后才开始显示状态行。"""
        with self._lock:
            self._registered[slot] = True
            if self._all_ready():
                self._flush_ready()

    def mark_ready(self, slot):
        """标记槽位已完成初始化；全部就绪时补显示已暂存的状态。"""
        with self._lock:
            self._ready_slots[slot] = True
            if self._all_ready():
                self._flush_ready()

    def is_ready(self, slot):
        """槽位是否已标记就绪。"""
        with self._lock:
            return self._ready_slots[slot]
