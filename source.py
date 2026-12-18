"""服务端共享状态：抓取快照与异常事件队列。

快照是各平台 fetch 阶段产出的原始响应，供客户端拉取后执行同一份处理管线；
异常事件是 fetch 阶段产生的 warning/error 日志与 notify，供客户端在本地重放。
两者都在内存中，不落库：服务端重启后客户端短暂跳过若干轮即可恢复。
"""

import json
import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager

import logger as logger_module
import push
from config import global_config as config

#: 消费者离线期间保留的异常事件上限
_MAX_ISSUES = 500


def _json_copy(obj):
    """序列化往返，保证数据可 JSON 传输且与调用方后续修改隔离。"""
    return json.loads(json.dumps(obj, ensure_ascii=False))


class SnapshotStore:
    """按 (kind, key) 保存最新一份抓取快照，并记录发布版本供增量拉取。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._data = {}
        self._rev = 0
        # 进程标识用于识别服务端重启后的旧游标
        self._epoch = secrets.token_hex(4)

    def publish(self, kind, key, payload):
        try:
            payload = _json_copy(payload)
        except (TypeError, ValueError) as e:
            logger_module.logger.error(f"快照 {kind}/{key} 无法序列化: {e}", "【快照】")
            return
        with self._lock:
            self._rev += 1
            self._data[(kind, key)] = {
                "fetched_at": time.time(),
                "payload": payload,
                "rev": self._rev,
            }

    def get(self, kind, key):
        with self._lock:
            item = self._data.get((kind, key))
        return None if item is None else dict(item)

    def _parse_since(self, since):
        """解析游标，格式为 epoch:rev；无效或跨进程的游标从头开始。"""
        if not since:
            return 0
        epoch, sep, rev = str(since).partition(":")
        if not sep or epoch != self._epoch:
            return 0
        try:
            rev = int(rev)
        except ValueError:
            return 0
        if rev < 0 or rev > self._rev:
            return 0
        return rev

    def changes(self, kind, since=None, keys=None):
        """返回指定 kind 中版本大于 since 的快照，可按 key 过滤。

        游标推进到本次已返回快照的最大版本，未请求的 key 不推动游标；
        新增 uid 时客户端会重置游标重新拉取，避免漏掉该 uid 的旧快照。
        """
        with self._lock:
            since_rev = self._parse_since(since)
            max_rev = since_rev
            snapshots = {}
            for (item_kind, key), item in self._data.items():
                if item_kind != kind:
                    continue
                if keys is not None and key not in keys:
                    continue
                if item["rev"] > since_rev:
                    snapshots[key] = {
                        "fetched_at": item["fetched_at"],
                        "payload": item["payload"],
                    }
                    max_rev = max(max_rev, item["rev"])
            cursor = f"{self._epoch}:{max_rev}"
        return {"snapshots": snapshots, "cursor": cursor}


class IssueHub:
    """异常事件队列，支持按游标长轮询。"""

    def __init__(self, max_size=_MAX_ISSUES):
        self._cond = threading.Condition()
        self._items = deque(maxlen=max_size)
        self._next_id = 0

    def publish(self, issue):
        with self._cond:
            issue["id"] = self._next_id
            self._next_id += 1
            self._items.append(issue)
            self._cond.notify_all()

    def wait(self, since, timeout):
        """返回 (items, cursor, dropped)。

        since 是最后已处理的事件 id，-1 表示从头开始；None 表示从当前位置开始，
        不重放历史事件。cursor 是当前最新事件 id，无事件时为 -1。
        dropped 表示 since 与当前最旧事件之间已有被淘汰的事件。
        """
        with self._cond:
            if since is None:
                return [], self._next_id - 1, False
            # 游标超出当前最新事件 id 说明服务端重启过，从头开始拉取
            if since > self._next_id - 1:
                since = -1
            deadline = time.time() + timeout
            while True:
                items = [i for i in self._items if i["id"] > since]
                if items:
                    break
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                self._cond.wait(remaining)
            dropped = bool(self._items) and since < self._items[0]["id"] - 1
            return items, self._next_id - 1, dropped


snapshots = SnapshotStore()
issues = IssueHub()


# fetch 阶段捕获窗口：只在线程进入 fetch_scope 时记录日志与通知
_scope = threading.local()


@contextmanager
def fetch_scope():
    """标记当前线程处于抓取阶段，期间的告警会进入异常事件队列。"""
    depth = getattr(_scope, "depth", 0)
    _scope.depth = depth + 1
    try:
        yield
    finally:
        _scope.depth = depth


def _in_scope():
    return getattr(_scope, "depth", 0) > 0


def _on_log(level, msg, prefix):
    if level not in ("warning", "error") or not _in_scope():
        return
    issues.publish(
        {
            "kind": "log",
            "ts": time.time(),
            "level": level,
            "msg": msg,
            "prefix": prefix,
        }
    )


def _on_notify(
    title,
    body,
    on_click=None,
    duration=None,
    scenario=None,
    pic_url=None,
    uid=None,
    source=None,
    **kwargs,
):
    if not _in_scope():
        return
    fields = {
        "title": title,
        "body": body,
        "on_click": on_click,
        "duration": duration,
        "scenario": scenario,
        "pic_url": pic_url,
        "uid": uid,
        "source": source,
    }
    fields.update(kwargs)
    fields = {k: v for k, v in fields.items() if v is not None}
    try:
        fields = _json_copy(fields)
    except (TypeError, ValueError):
        return
    issues.publish({"kind": "notify", "ts": time.time(), "fields": fields})


def targets():
    """服务端当前的目标配置：各平台开关与 uid 列表，供客户端拉取。"""

    def uids(section, key):
        raw = config.get(section, key)
        if not raw:
            return []
        return [u.strip() for u in raw.split(",") if u.strip()]

    return {
        "bili": {
            "enable_dynamic_push": config.get("bili", "enable_dynamic_push") == "true",
            "dynamic_uid_list": uids("bili", "dynamic_uid_list"),
            "enable_living_push": config.get("bili", "enable_living_push") == "true",
            "live_uid_list": uids("bili", "live_uid_list"),
        },
        "weibo": {
            "enable_dynamic_push": config.get("weibo", "enable_dynamic_push") == "true",
            "uid_list": uids("weibo", "uid_list"),
        },
        "afd": {
            "enable_dynamic_push": config.get("afd", "enable_dynamic_push") == "true",
            "uid_list": uids("afd", "uid_list"),
        },
    }


logger_module.logger.add_log_hook(_on_log)
push.set_notify_hook(_on_notify)
