"""客户端增量快照接口与服务端快照游标的回归测试。

零网络请求；服务端快照存储使用临时实例，不触碰真实运行数据。

运行（项目根目录执行）：
    python -m unittest discover -s unit_test -p "test_remote_snapshots.py" -v
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import remote_api
import source
from fastapi.testclient import TestClient
from web import app


class SnapshotStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = source.SnapshotStore()

    def test_cursor_only_returns_changes_after_since(self):
        self.store.publish("bili_dynamic", "1", {"items": [1]})
        self.store.publish("bili_dynamic", "2", {"items": [2]})

        first = self.store.changes("bili_dynamic", None, {"1"})
        self.assertEqual(set(first["snapshots"]), {"1"})
        cursor = first["cursor"]

        second = self.store.changes("bili_dynamic", cursor, {"1", "2"})
        self.assertEqual(set(second["snapshots"]), {"2"})

        third = self.store.changes("bili_dynamic", second["cursor"], {"1", "2"})
        self.assertEqual(third["snapshots"], {})

    def test_updated_snapshot_is_returned_again(self):
        self.store.publish("weibo", "1", {"payload": {"v": 1}})
        first = self.store.changes("weibo", None, {"1"})
        self.store.publish("weibo", "1", {"payload": {"v": 2}})
        second = self.store.changes("weibo", first["cursor"], {"1"})
        self.assertEqual(second["snapshots"]["1"]["payload"], {"payload": {"v": 2}})

    def test_stale_or_foreign_cursor_starts_from_beginning(self):
        self.store.publish("afd", "a", {"posts": []})
        stale = self.store.changes("afd", "bogus:999", {"a"})
        self.assertEqual(set(stale["snapshots"]), {"a"})

        other_store = source.SnapshotStore()
        stale_cursor = self.store.changes("afd", None, {"a"})["cursor"]
        other_store.publish("afd", "a", {"posts": []})
        foreign = other_store.changes("afd", stale_cursor, {"a"})
        self.assertEqual(set(foreign["snapshots"]), {"a"})


class SnapshotApiTests(unittest.TestCase):
    def setUp(self):
        self.store = source.SnapshotStore()
        self.patches = [
            mock.patch.object(source, "snapshots", self.store),
            mock.patch.object(remote_api, "_require_token", lambda request: None),
        ]
        for patch in self.patches:
            patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()

    def test_bili_dynamic_filters_uids_and_uses_gzip(self):
        self.store.publish("bili_dynamic", "1", {"items": [{"x": "a" * 2000}]})
        self.store.publish("bili_dynamic", "2", {"items": [{"x": "b" * 2000}]})

        resp = self.client.get(
            "/api/snapshots/bili/dynamic",
            params={"uids": "1"},
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-encoding"), "gzip")
        data = resp.json()
        self.assertEqual(set(data["snapshots"]), {"1"})
        self.assertEqual(data["snapshots"]["1"]["items"][0]["x"], "a" * 2000)

        cursor = data["cursor"]
        resp2 = self.client.get(
            "/api/snapshots/bili/dynamic",
            params={"uids": "1,2", "since": cursor},
        )
        data2 = resp2.json()
        self.assertEqual(set(data2["snapshots"]), {"2"})

    def test_live_filters_requested_uids(self):
        self.store.publish(
            "bili_live",
            "",
            {"live": {"1": {"status": 1}, "2": {"status": 0}}},
        )
        resp = self.client.get("/api/snapshots/bili/live", params={"uids": "1"})
        self.assertEqual(resp.status_code, 200)
        snapshots = resp.json()["snapshots"]
        self.assertEqual(list(snapshots), [""])
        self.assertEqual(snapshots[""]["live"], {"1": {"status": 1}})

    def test_weibo_and_afd_shape(self):
        self.store.publish("weibo", "1", {"payload": {"cards": []}})
        self.store.publish("afd", "a", {"posts": {"cards": []}, "plans": []})

        weibo = self.client.get(
            "/api/snapshots/weibo", params={"uids": "1"}
        ).json()["snapshots"]["1"]
        self.assertEqual(weibo["payload"], {"cards": []})

        afd = self.client.get("/api/snapshots/afd", params={"uids": "a"}).json()[
            "snapshots"
        ]["a"]
        self.assertEqual(afd["posts"], {"cards": []})
        self.assertEqual(afd["plans"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
