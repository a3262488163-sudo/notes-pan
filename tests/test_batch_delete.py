"""Time-dimension batch delete (local release / permanent delete) + deleted-doc sync."""
import tempfile
import time
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.minidav import MiniDavServer
from notespan.search import search_workspace
from notespan.sync import SyncEngine
from notespan.workspace import Workspace

PW = "secret"


class EvictSkipBase(unittest.TestCase):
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


class TestDocDeleteCore(EvictSkipBase):
    def test_delete_doc_tombstones_all_blocks_and_syncs(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Delete me")
        wsA.add_block(doc, "first")
        wsA.add_block(doc, "second")
        keep = wsA.create_doc("Keep me")
        wsA.add_block(keep, "kept")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(len(wsB.list_docs()), 2)

        n = wsA.delete_doc(doc)
        self.assertEqual(n, 3)  # root + two child blocks
        engA.push()
        engB.pull()

        self.assertEqual([d["id"] for d in wsB.list_docs()], [keep])
        self.assertTrue(wsB.get_block(doc)["deleted"])
        for b in wsB.conn.execute(
            "SELECT deleted FROM blocks WHERE doc_id=?", (doc,)
        ):
            self.assertEqual(b["deleted"], 1)
        self.assertEqual(search_workspace(wsB, q="first")["total"], 0)
        self.assertEqual(search_workspace(wsB, q="kept")["total"], 1)

    def test_time_window_pull_applies_doc_deletion_tombstone(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Doc")
        wsA.add_block(doc, "hello")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(len(wsB.list_docs()), 1)

        wsA.delete_doc(doc)
        engA.push()
        now_ms = int(time.time() * 1000)
        res = engB.pull(since_ms=now_ms - 60_000, until_ms=now_ms + 60_000)
        self.assertTrue(res["time_window"])
        self.assertGreaterEqual(res["ops_applied"], 1)
        self.assertEqual(wsB.list_docs(), [])
        self.assertTrue(wsB.get_block(doc)["deleted"])

    def test_evicted_skipped_counted_in_incremental_and_time_pull(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Evicted doc")
        b = wsA.add_block(doc, "v1")
        keep = wsA.create_doc("Keep")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsB.evict_doc(doc)

        wsA.update_block(b, text="v2")
        engA.push()
        res = engB.pull()
        self.assertGreaterEqual(res["evicted_skipped"], 1)
        self.assertTrue(wsB.is_evicted(doc))
        self.assertIsNone(wsB.get_block(doc))

        # Another remote edit -> time-window pull also reports skipped evicted ops.
        wsA.update_block(b, text="v3")
        engA.push()
        now_ms = int(time.time() * 1000)
        res = engB.pull(since_ms=now_ms - 60_000, until_ms=now_ms + 60_000)
        self.assertTrue(res["time_window"])
        self.assertGreaterEqual(res["evicted_skipped"], 1)
        self.assertTrue(wsB.is_evicted(doc))

        # Restoring still yields the latest remote state (no data lost).
        engB.restore_doc(doc)
        self.assertEqual(wsB.get_block(b)["content"]["text"], "v3")

    def test_restore_docs_bulk_and_updated_ms_tracking(self):
        wsA, engA = self.new_device("A", "devA")
        d1 = wsA.create_doc("D1")
        b1 = wsA.add_block(d1, "one")
        d2 = wsA.create_doc("D2")
        b2 = wsA.add_block(d2, "two")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        times = wsB.doc_updated_ms()
        wsB.evict_doc(d1)
        wsB.evict_doc(d2)
        ev = {e["doc_id"]: e for e in wsB.list_evicted_docs()}
        self.assertEqual(ev[d1]["updated_ms"], times[d1])
        self.assertEqual(ev[d2]["updated_ms"], times[d2])

        time.sleep(0.02)
        wsA.update_block(b1, text="one-A")
        wsA.update_block(b2, text="two-A")
        engA.push()
        res = engB.pull()
        self.assertGreaterEqual(res["evicted_skipped"], 2)
        ev = {e["doc_id"]: e for e in wsB.list_evicted_docs()}
        self.assertGreater(ev[d1]["updated_ms"], times[d1])
        self.assertGreater(ev[d2]["updated_ms"], times[d2])

        res = engB.restore_docs([d1, d2])
        self.assertEqual(res["count"], 2)
        self.assertEqual(res["missing"], [])
        self.assertEqual(wsB.list_evicted_docs(), [])
        self.assertEqual(wsB.get_block(b1)["content"]["text"], "one-A")
        self.assertEqual(wsB.get_block(b2)["content"]["text"], "two-A")
        # Non-evicted ids are ignored.
        res2 = engB.restore_docs([d1])
        self.assertEqual(res2["count"], 0)


class TestBatchDeleteApp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.states = []
        self.server = MiniDavServer(self.root / "davroot").start()

    def tearDown(self):
        for st in self.states:
            try:
                if st.ws:
                    st.ws.close()
            except Exception:
                pass
        self.server.stop()
        self._tmp.cleanup()

    def make_state(self, name):
        st = AppState(self.root / name, start_worker=False)
        st.config["alist_exe"] = ""
        st.config["alist_data"] = ""
        self.states.append(st)
        return st, create_app(st)

    def login(self, app, passphrase="secret123"):
        c = app.test_client()
        r = c.post("/api/login", json={
            "remote_url": self.server.url, "username": "admin",
            "password": "pw-123456", "workspace_passphrase": passphrase,
        })
        self.assertTrue(r.get_json()["ok"], r.get_json())
        return c

    def test_batch_evict_by_time_range_and_docs_list_updated_ms(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        d1 = c1.post("/api/docs", json={"title": "旧文档"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d1}/blocks", json={"text": "旧内容"})
        time.sleep(0.05)
        d2 = c1.post("/api/docs", json={"title": "新文档"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d2}/blocks", json={"text": "新内容"})
        st1._sync_once()

        docs = c1.get("/api/docs").get_json()["docs"]
        by_id = {d["id"]: d for d in docs}
        self.assertIn("updated_ms", by_id[d1])
        self.assertGreater(by_id[d2]["updated_ms"], by_id[d1]["updated_ms"])
        t1 = by_id[d1]["updated_ms"]

        # Range covering only the old doc -> releases only that doc's local copy.
        r = c1.post("/api/docs/batch-delete", json={
            "mode": "evict", "since_ms": 0, "until_ms": t1,
        })
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["mode"], "evict")
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["doc_ids"], [d1])
        self.assertGreater(body["bytes_freed"], 0)
        docs = c1.get("/api/docs").get_json()["docs"]
        evicted = {d["id"]: d["evicted"] for d in docs}
        self.assertTrue(evicted[d1])
        self.assertFalse(evicted[d2])
        self.assertEqual(c1.get(f"/api/docs/{d1}").status_code, 409)
        self.assertEqual(c1.get(f"/api/docs/{d2}").status_code, 200)

        # Explicit doc_ids + permanent delete.
        r = c1.post("/api/docs/batch-delete", json={"mode": "delete", "doc_ids": [d2]})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["count"], 1)
        self.assertEqual(c1.get(f"/api/docs/{d2}").status_code, 404)

        # Validation & auth.
        self.assertEqual(c1.post("/api/docs/batch-delete", json={"mode": "weird"}).status_code, 400)
        self.assertEqual(c1.post("/api/docs/batch-delete", json={
            "mode": "evict", "since_ms": 100, "until_ms": 50,
        }).status_code, 400)
        _, app2 = self.make_state("d2")
        self.assertEqual(app2.test_client().post("/api/docs/batch-delete",
                                                  json={"mode": "evict"}).status_code, 401)

    def test_batch_evict_auto_pushes_unpushed_docs(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        d1 = c1.post("/api/docs", json={"title": "未推送"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d1}/blocks", json={"text": "还没来得及推"})
        self.assertGreater(st1.public_state()["pending_ops"], 0)

        r = c1.post("/api/docs/batch-delete", json={"mode": "evict", "doc_ids": [d1]})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["failed"], [])

        # The document reached the cloud before its local copy was released.
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        got = c2.get(f"/api/docs/{d1}").get_json()
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["还没来得及推"])

    def test_batch_permanent_delete_syncs_to_second_device(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        d1 = c1.post("/api/docs", json={"title": "要删"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d1}/blocks", json={"text": "删掉我"})
        d2 = c1.post("/api/docs", json={"title": "保留"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d2}/blocks", json={"text": "留下我"})
        st1._sync_once()

        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        self.assertEqual(len(c2.get("/api/docs").get_json()["docs"]), 2)

        r = c1.post("/api/docs/batch-delete", json={"mode": "delete", "doc_ids": [d1]})
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        st1._sync_once()
        st2._pull_once()

        docs2 = c2.get("/api/docs").get_json()["docs"]
        self.assertEqual([d["id"] for d in docs2], [d2])
        self.assertEqual(c2.get(f"/api/docs/{d1}").status_code, 404)
        self.assertEqual(c2.get("/api/search?q=删掉我").get_json()["total"], 0)
        self.assertEqual(c2.get("/api/search?q=留下我").get_json()["total"], 1)

    def test_pull_and_rebuild_evicted_docs_incremental_and_time(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        d1 = c1.post("/api/docs", json={"title": "要重建"}).get_json()["doc"]["id"]
        b1 = c1.post(f"/api/docs/{d1}/blocks", json={"text": "原始"}).get_json()["block"]["id"]
        st1._sync_once()

        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        self.assertTrue(c2.post(f"/api/docs/{d1}/evict").get_json().get("ok"))

        # Device 1 edits the evicted document; device 2 pulls and rebuilds it.
        c1.patch(f"/api/blocks/{b1}", json={"text": "改后"})
        st1._sync_once()
        r = c2.post("/api/pull", json={"mode": "incremental", "rebuild_evicted": True})
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        st2._worker_step()
        lr = st2.public_state()["last_result"]
        self.assertGreaterEqual(lr["evicted_skipped"], 1)
        self.assertEqual(lr["rebuild"]["count"], 1, lr)
        got = c2.get(f"/api/docs/{d1}").get_json()
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["改后"])
        self.assertIsNone(st2.public_state()["progress"])

        # Evict again; time-window rebuild only restores docs whose update time
        # (or eviction time) falls inside the selected window.
        self.assertTrue(c2.post(f"/api/docs/{d1}/evict").get_json().get("ok"))
        now_ms = int(time.time() * 1000)
        r = c2.post("/api/pull", json={
            "mode": "time", "since_ms": now_ms + 60000, "until_ms": now_ms + 120000,
            "rebuild_evicted": True,
        })
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        st2._worker_step()
        lr = st2.public_state()["last_result"]
        self.assertEqual(lr["rebuild"]["count"], 0, lr)
        self.assertTrue(any(d["id"] == d1 and d["evicted"]
                            for d in c2.get("/api/docs").get_json()["docs"]))

        r = c2.post("/api/pull", json={
            "mode": "time", "since_ms": now_ms - 3600000, "until_ms": now_ms + 60000,
            "rebuild_evicted": True,
        })
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        st2._worker_step()
        lr = st2.public_state()["last_result"]
        self.assertEqual(lr["rebuild"]["count"], 1, lr)
        got = c2.get(f"/api/docs/{d1}").get_json()
        self.assertEqual(got["blocks"][0]["content"]["text"], "改后")


    def test_standalone_rebuild_only_restores_without_pulling(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        d1 = c1.post("/api/docs", json={"title": "要重建"}).get_json()["doc"]["id"]
        b1 = c1.post(f"/api/docs/{d1}/blocks", json={"text": "v1"}).get_json()["block"]["id"]
        st1._sync_once()

        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        self.assertTrue(c2.post(f"/api/docs/{d1}/evict").get_json().get("ok"))

        # Remote edits d1 and adds a new doc d2 after eviction.
        c1.patch(f"/api/blocks/{b1}", json={"text": "远端新改"})
        d2 = c1.post("/api/docs", json={"title": "另一篇"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{d2}/blocks", json={"text": "没拉取前不应出现"})
        st1._sync_once()

        # Standalone rebuild restores d1 from cloud state but does NOT pull d2.
        r = c2.post("/api/docs/rebuild", json={"doc_ids": [d1]})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["count"], 1)
        got = c2.get(f"/api/docs/{d1}").get_json()
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["远端新改"])
        self.assertEqual([d["id"] for d in c2.get("/api/docs").get_json()["docs"]], [d1])
        self.assertIsNone(st2.public_state()["progress"])

        # Time-range filter: future window restores nothing, covering window restores.
        self.assertTrue(c2.post(f"/api/docs/{d1}/evict").get_json().get("ok"))
        now_ms = int(time.time() * 1000)
        r = c2.post("/api/docs/rebuild", json={
            "since_ms": now_ms + 60000, "until_ms": now_ms + 120000,
        })
        self.assertEqual(r.get_json()["count"], 0)
        self.assertTrue(any(d["id"] == d1 and d["evicted"]
                            for d in c2.get("/api/docs").get_json()["docs"]))
        r = c2.post("/api/docs/rebuild", json={
            "since_ms": now_ms - 3600000, "until_ms": now_ms + 60000,
        })
        body = r.get_json()
        self.assertEqual(body["count"], 1, body)
        self.assertFalse(any(d["id"] == d1 and d["evicted"]
                             for d in c2.get("/api/docs").get_json()["docs"]))

        # Cloud-deleted evicted doc is reported as failed, not rebuilt.
        self.assertTrue(c2.post(f"/api/docs/{d1}/evict").get_json().get("ok"))
        c1.delete(f"/api/blocks/{d1}")
        st1._sync_once()
        st2._pull_once()  # sets remote_deleted on the evicted entry
        r = c2.post("/api/docs/rebuild", json={"doc_ids": [d1]})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["count"], 0)
        self.assertEqual(len(body["failed"]), 1)
        self.assertEqual(body["failed"][0]["doc_id"], d1)

        # Validation & auth.
        self.assertEqual(c2.post("/api/docs/rebuild", json={
            "since_ms": 100, "until_ms": 50,
        }).status_code, 400)
        _, app3 = self.make_state("d3")
        self.assertEqual(app3.test_client().post("/api/docs/rebuild", json={}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
