"""Local-only delete (evict) of documents + restore from cloud.

Evicting a document removes its blocks / history / search index on this device
only; the cloud and other devices keep it. Restoring re-fetches the latest
merged cloud state (snapshot + tail log segments).
"""
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.minidav import MiniDavServer
from notespan.search import search_workspace
from notespan.sync import SyncEngine
from notespan.workspace import Workspace

PW = "secret"


class EvictBase(unittest.TestCase):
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

    def new_device(self, name, dev):
        ws = Workspace.create(self.root / name, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0)

    def join_device(self, name, dev):
        ws = Workspace.join(self.root / name, self.remote, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0)

    @staticmethod
    def texts(ws, doc_id):
        return [b["content"].get("text", "") for b in ws.list_blocks(doc_id)]

    @staticmethod
    def search_total(ws, q):
        return search_workspace(ws, q=q)["total"]

    def converge(self, engines, rounds=3):
        for _ in range(rounds):
            for e in engines:
                e.push()
            for e in engines:
                e.pull()


class TestEvictRestoreCore(EvictBase):
    def test_evict_then_restore_after_remote_edits(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Note 1")
        b1 = wsA.add_block(doc, "one")
        b2 = wsA.add_block(doc, "two")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(self.texts(wsB, doc), ["one", "two"])
        self.assertEqual(self.search_total(wsB, "two"), 1)

        freed = wsB.evict_doc(doc)
        self.assertGreater(freed, 0)
        self.assertTrue(wsB.is_evicted(doc))
        self.assertIsNone(wsB.get_block(doc))
        self.assertEqual(wsB.list_blocks(doc), [])
        self.assertEqual(wsB.list_docs(), [])
        self.assertEqual(self.search_total(wsB, "two"), 0)
        self.assertEqual(wsB.conn.execute(
            "SELECT COUNT(*) AS c FROM search_meta WHERE doc_id=?", (doc,)
        ).fetchone()["c"], 0)
        ev = wsB.list_evicted_docs()
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]["title"], "Note 1")

        # Device A keeps editing while B holds the document only in the cloud.
        wsA.update_block(b2, text="two-A")
        wsA.rename_doc(doc, "Note 1 renamed")
        wsA.add_block(doc, "three")
        engA.push()
        engB.pull()
        # B skipped the ops but advanced its cursor and refreshed metadata.
        self.assertTrue(wsB.is_evicted(doc))
        self.assertIsNone(wsB.get_block(doc))
        self.assertEqual(wsB.list_evicted_docs()[0]["title"], "Note 1 renamed")
        self.assertEqual(engB._cursor("devA"), 6)

        res = engB.restore_doc(doc)
        self.assertEqual(res["blocks"], 4)
        self.assertFalse(wsB.is_evicted(doc))
        self.assertEqual(wsB.get_block(doc)["content"]["title"], "Note 1 renamed")
        self.assertEqual(self.texts(wsB, doc), ["one", "two-A", "three"])
        self.assertEqual(self.search_total(wsB, "two-A"), 1)

        # Restored provenance is intact: further edits merge cleanly, no fake conflicts.
        wsB.update_block(b1, text="one-B")
        self.converge([engA, engB])
        self.assertEqual(wsB.get_block(b1)["content"]["text"], "one-B")
        self.assertEqual(wsA.get_block(b1)["content"]["text"], "one-B")
        for ws in (wsA, wsB):
            copies = [b for b in ws.list_blocks(doc) if b["props"].get("conflict_copy_of")]
            self.assertEqual(copies, [])

    def test_evict_blocked_with_unpushed_ops(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "x")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsB.add_block(doc, "unpushed")
        self.assertGreater(wsB.pending_ops_for_doc(doc), 0)
        with self.assertRaises(ValueError):
            wsB.evict_doc(doc)
        engB.push()
        self.assertEqual(wsB.pending_ops_for_doc(doc), 0)
        wsB.evict_doc(doc)
        self.assertTrue(wsB.is_evicted(doc))

    def test_snapshot_with_evicted_doc_keeps_doc_restorable(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Important")
        wsA.add_block(doc, "keep me")
        wsA.add_block(doc, "second")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsB.evict_doc(doc)
        other = wsB.create_doc("Other")
        wsB.add_block(other, "other block")
        engB.push()

        wsB.add_block(other, "tail edit")
        snap = engB.snapshot()  # pushes tail, includes evicted doc from cloud
        self.assertTrue(snap.endswith(".snap.enc"))

        # Simulate log GC: drop every remote log segment; the snapshot must suffice.
        for o in self.remote.list("ws/"):
            if "/logs/" in o.name:
                self.remote.delete(o.name)

        # New device C bootstraps from the snapshot and sees the evicted document.
        wsC, engC = self.join_device("C", "devC")
        res = engC.pull()
        self.assertIsNotNone(res["snapshot_adopted"])
        self.assertEqual(wsC.get_block(doc)["content"]["title"], "Important")
        self.assertEqual(self.texts(wsC, doc), ["keep me", "second"])
        self.assertEqual(self.texts(wsC, other), ["other block", "tail edit"])

        # B (still evicted) can restore from that snapshot alone.
        res = engB.restore_doc(doc)
        self.assertFalse(res["deleted"])
        self.assertEqual(self.texts(wsB, doc), ["keep me", "second"])

    def test_snapshot_adopt_does_not_resurrect_evicted_doc(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Shared")
        wsA.add_block(doc, "shared text")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsB.evict_doc(doc)
        # B edits a second doc so it has local state while the doc is evicted.
        other = wsB.create_doc("B doc")
        wsB.add_block(other, "b text")
        engB.push()

        # A creates a snapshot covering everything (A still holds the doc).
        wsA.add_block(doc, "more from A")
        engA.push()
        engA.pull()  # A sees B's ops so its snapshot covers B's cursor too
        engA.snapshot()
        del engA._last_snapshot_obj

        res = engB.pull()
        self.assertIsNotNone(res["snapshot_adopted"])
        # B adopted the snapshot but the evicted doc stayed out of local storage.
        self.assertTrue(wsB.is_evicted(doc))
        self.assertIsNone(wsB.get_block(doc))
        self.assertEqual(self.texts(wsB, other), ["b text"])

        engB.restore_doc(doc)
        self.assertEqual(self.texts(wsB, doc), ["shared text", "more from A"])
        self.assertFalse(wsB.is_evicted(doc))

    def test_remote_delete_while_evicted_marks_cloud_deleted(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("To delete")
        wsA.add_block(doc, "bye")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsB.evict_doc(doc)

        wsA.delete_block(doc)
        engA.push()
        engB.pull()
        ev = wsB.list_evicted_docs()[0]
        self.assertEqual(ev["remote_deleted"], 1)

        res = engB.restore_doc(doc)
        self.assertTrue(res["deleted"])
        self.assertFalse(wsB.is_evicted(doc))
        self.assertIsNone(next(
            (b for b in wsB.list_docs() if b["id"] == doc), None
        ))


class TestAppEvictRestore(unittest.TestCase):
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

    def test_api_evict_restore_and_second_device(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc = c1.post("/api/docs", json={"title": "移动端笔记"}).get_json()["doc"]["id"]
        b1 = c1.post(f"/api/docs/{doc}/blocks", json={"text": "第一段"}).get_json()["block"]["id"]
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "第二段", "after_id": b1})
        st1._sync_once()

        # Second device joins and pulls.
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        got = c2.get(f"/api/docs/{doc}").get_json()
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["第一段", "第二段"])

        # Device 2 edits while device 1 evicts only its local copy.
        c2.patch(f"/api/blocks/{b1}", json={"text": "设备2改"})
        st2._sync_once()

        r = c1.post(f"/api/docs/{doc}/evict")
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertGreater(body["bytes_freed"], 0)
        docs = c1.get("/api/docs").get_json()["docs"]
        self.assertEqual(len(docs), 1)
        self.assertTrue(docs[0]["evicted"])
        self.assertEqual(docs[0]["title"], "移动端笔记")
        # Evicted doc is not readable/editable locally.
        r = c1.get(f"/api/docs/{doc}")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["code"], "evicted")
        r = c1.post(f"/api/docs/{doc}/blocks", json={"text": "x"})
        self.assertEqual(r.status_code, 409)
        r = c1.patch(f"/api/docs/{doc}", json={"title": "x"})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(c1.get(f"/api/search?q=第一段").get_json()["total"], 0)

        # Pull while evicted: cursor advances, remote title change shows on the cloud entry.
        c2.patch(f"/api/docs/{doc}", json={"title": "改过的标题"})
        st2._sync_once()
        st1._pull_once()
        docs = c1.get("/api/docs").get_json()["docs"]
        self.assertTrue(docs[0]["evicted"])
        self.assertEqual(docs[0]["title"], "改过的标题")
        self.assertEqual(c1.get(f"/api/docs/{doc}").status_code, 409)

        # Restore on device 1: gets latest merged content from cloud.
        r = c1.post(f"/api/docs/{doc}/restore")
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        got = c1.get(f"/api/docs/{doc}").get_json()
        self.assertEqual(got["doc"]["title"], "改过的标题")
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["设备2改", "第二段"])
        docs = c1.get("/api/docs").get_json()["docs"]
        self.assertFalse(docs[0]["evicted"])
        self.assertEqual(c1.get("/api/search?q=设备2改").get_json()["total"], 1)

        # Evicting a doc with unpushed local edits pushes automatically first.
        doc2 = c1.post("/api/docs", json={"title": "待推送"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{doc2}/blocks", json={"text": "还没推送"})
        self.assertGreater(st1.public_state()["pending_ops"], 0)
        r = c1.post(f"/api/docs/{doc2}/evict")
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        st2._pull_once()
        got2 = c2.get(f"/api/docs/{doc2}").get_json()
        self.assertEqual([b["content"]["text"] for b in got2["blocks"]], ["还没推送"])

        # Unauthorized restore is 401 without login.
        st3, app3 = self.make_state("d3")
        c3 = app3.test_client()
        self.assertEqual(c3.post(f"/api/docs/{doc}/restore").status_code, 401)

    def test_restore_offline_returns_503(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc = c1.post("/api/docs", json={"title": "离线恢复"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "内容"})
        st1._sync_once()
        self.assertTrue(c1.post(f"/api/docs/{doc}/evict").get_json().get("ok"))
        self.server.stop()
        r = c1.post(f"/api/docs/{doc}/restore")
        self.assertEqual(r.status_code, 503)
        self.assertEqual(r.get_json()["code"], "offline")
        # Evicted entry and local state remain intact.
        docs = c1.get("/api/docs").get_json()["docs"]
        self.assertTrue(docs[0]["evicted"])


if __name__ == "__main__":
    unittest.main()
