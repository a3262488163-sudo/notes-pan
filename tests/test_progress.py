"""Pull / restore progress reporting (backend events + WebDAV streaming + app state)."""
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.minidav import MiniDavServer
from notespan.sync import SyncEngine
from notespan.webdav import WebDavBackend
from notespan.workspace import Workspace

PW = "secret"


class ProgressBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.remote = LocalDirBackend(self.root / "remote")
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def new_device(self, name, dev, **kw):
        ws = Workspace.create(self.root / name, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0, **kw)

    def join_device(self, name, dev, **kw):
        ws = Workspace.join(self.root / name, self.remote, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0, **kw)

    @staticmethod
    def collect(engine):
        events = []
        engine.progress_cb = lambda p: events.append(p)
        return events

    def push_all(self, engine, rounds=5):
        for _ in range(rounds):
            engine.push()
            if engine.ws.conn.execute(
                "SELECT COUNT(*) AS c FROM ops_local WHERE sealed_in IS NULL"
            ).fetchone()["c"] == 0:
                break


class TestPullProgress(ProgressBase):
    def _make_segments(self):
        wsA, engA = self.new_device("A", "devA", max_ops_per_segment=3)
        doc = wsA.create_doc("Note")
        for i in range(4):
            wsA.add_block(doc, f"block {i}")
        self.push_all(engA)
        return wsA, engA, doc

    def test_incremental_pull_progress_events(self):
        wsA, engA, doc = self._make_segments()
        segs = wsA.conn.execute(
            "SELECT COUNT(*) AS c FROM segments_local WHERE state='uploaded'"
        ).fetchone()["c"]
        self.assertGreaterEqual(segs, 2)

        wsB, engB = self.join_device("B", "devB")
        events = self.collect(engB)
        res = engB.pull()
        self.assertEqual(res["ops_applied"], 5)

        self.assertTrue(events)
        first = events[0]
        self.assertEqual(first["op"], "pull")
        self.assertIn("增量拉取", first["title"])
        keys = [s["key"] for s in first["steps"]]
        self.assertEqual(keys, ["snapshot", "list", "download"])
        self.assertTrue(first["active"])

        # Progress plan carries the total segment count and increases monotonically.
        planned = [e for e in events if e["total"] == segs]
        self.assertTrue(planned)
        dones = [e["done"] for e in planned]
        self.assertEqual(dones, sorted(dones))
        self.assertEqual(max(dones), segs)

        # Segment download events carry item name + message.
        active_dls = [e for e in events if e.get("item", "").endswith(".pack.enc")]
        self.assertTrue(active_dls)
        self.assertTrue(any("下载日志段" in e["message"] for e in active_dls))
        self.assertTrue(any("已合并" in e["message"] for e in events))

        last = events[-1]
        self.assertFalse(last["active"])
        self.assertEqual(last["percent"], 100.0)
        self.assertIn("拉取完成", last["message"])
        self.assertTrue(all(s["state"] == "done" for s in last["steps"]))

    def test_snapshot_adoption_shows_snapshot_progress(self):
        wsA, engA, doc = self._make_segments()
        engA.snapshot()
        wsB, engB = self.join_device("B", "devB")
        events = self.collect(engB)
        res = engB.pull()
        self.assertIsNotNone(res["snapshot_adopted"])
        self.assertTrue(any("下载快照" in e["message"] for e in events))
        self.assertTrue(any("已采用快照" in e["message"] for e in events))
        snap_done = [e for e in events if e["steps"] and
                     any(s["key"] == "snapshot" and s["state"] == "done" for s in e["steps"])]
        self.assertTrue(snap_done)
        last = events[-1]
        self.assertFalse(last["active"])
        self.assertEqual(last["percent"], 100.0)
        self.assertIn("已采用快照", last["message"])

    def test_time_window_pull_progress_events(self):
        wsA, engA, doc = self._make_segments()
        wsC, engC = self.join_device("C", "devC")
        events = self.collect(engC)
        res = engC.pull(since_ms=0, until_ms=4102444800000)  # through year 2100
        self.assertTrue(res["time_window"])
        self.assertTrue(events)
        self.assertEqual(events[0]["op"], "pull")
        self.assertIn("按时间拉取", events[0]["title"])
        keys = [s["key"] for s in events[0]["steps"]]
        self.assertEqual(keys, ["list", "inspect"])
        planned = [e for e in events if e["total"] > 0]
        self.assertTrue(planned)
        last = events[-1]
        self.assertFalse(last["active"])
        self.assertEqual(last["percent"], 100.0)
        self.assertIn("按时间拉取完成", last["message"])


class TestRestoreProgress(ProgressBase):
    def test_restore_progress_events(self):
        wsA, engA = self.new_device("A", "devA", max_ops_per_segment=3)
        doc = wsA.create_doc("Restore me")
        for i in range(3):
            wsA.add_block(doc, f"p{i}")
        self.push_all(engA)
        freed = wsA.evict_doc(doc)
        self.assertGreater(freed, 0)

        events = self.collect(engA)
        res = engA.restore_doc(doc)
        self.assertEqual(res["blocks"], 4)
        self.assertTrue(events)
        self.assertEqual(events[0]["op"], "restore")
        self.assertIn("从云端恢复", events[0]["title"])
        keys = [s["key"] for s in events[0]["steps"]]
        self.assertEqual(keys, ["snapshot", "segments", "write"])
        self.assertTrue(any("重放" in e["message"] for e in events))
        last = events[-1]
        self.assertFalse(last["active"])
        self.assertEqual(last["percent"], 100.0)
        self.assertIn("恢复完成", last["message"])
        self.assertTrue(all(s["state"] == "done" for s in last["steps"]))


class TestStreamingProgress(unittest.TestCase):
    def test_webdav_get_streams_chunk_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = MiniDavServer(Path(tmp) / "dav").start()
            try:
                backend = WebDavBackend(server.url, timeout=15)
                data = bytes(range(256)) * 800  # 200 KB -> multiple 64 KB chunks
                backend.put("big.bin", data)
                seen = []
                got = backend.get("big.bin", progress=lambda loaded, total: seen.append((loaded, total)))
                self.assertEqual(got, data)
                self.assertGreaterEqual(len(seen), 2)
                self.assertEqual(seen[-1][0], len(data))
                self.assertEqual(seen[-1][1], len(data))
                loads = [x[0] for x in seen]
                self.assertEqual(loads, sorted(loads))
            finally:
                server.stop()


class TestAppProgressWiring(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = MiniDavServer(self.root / "davroot").start()

    def tearDown(self):
        self.server.stop()
        self._tmp.cleanup()

    def test_state_progress_updated_and_cleared(self):
        st = AppState(self.root / "d1", start_worker=False)
        st.config["alist_exe"] = ""
        st.config["alist_data"] = ""
        app = create_app(st)
        c = app.test_client()
        r = c.post("/api/login", json={
            "remote_url": self.server.url, "username": "admin",
            "password": "pw-123456", "workspace_passphrase": "secret123",
        })
        self.assertTrue(r.get_json()["ok"])
        self.assertIsNotNone(st.engine.progress_cb)
        self.assertIsNone(st.public_state()["progress"])

        # Engine progress callback lands in /api/state for the frontend poller.
        st._on_engine_progress({
            "op": "pull", "title": "正在增量拉取…", "active": True, "percent": 42.5,
            "message": "下载日志段 devA 1-3（1/2）", "steps": [{"key": "download", "label": "下载", "state": "active"}],
        })
        prog = c.get("/api/state").get_json()["progress"]
        self.assertEqual(prog["op"], "pull")
        self.assertEqual(prog["percent"], 42.5)

        # A pull clears the progress field when finished.
        st._pull_once()
        self.assertIsNone(st.public_state()["progress"])
        self.assertEqual(st.public_state()["sync"], "ok")
        st.ws.close()


if __name__ == "__main__":
    unittest.main()
