"""Synced document folders (notebooks) via relational tables (many-to-many)."""
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.minidav import MiniDavServer
from notespan.sync import SyncEngine
from notespan.workspace import Workspace

PW = "secret"


class NotebookSyncBase(unittest.TestCase):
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
    def nb_names(ws):
        return [(n["id"], n["name"]) for n in ws.list_notebooks()]


class TestNotebookSync(NotebookSyncBase):
    def test_create_move_rename_delete_sync_across_devices(self):
        wsA, engA = self.new_device("A", "devA")
        d1 = wsA.create_doc("文档1")
        d2 = wsA.create_doc("文档2")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual([n["id"] for n in wsB.list_notebooks()], ["default"])

        # B creates a folder and adds d1; push syncs relational tables.
        nb = wsB.create_notebook("故事夹")
        nb_id = nb["id"]
        wsB.set_doc_notebooks(d1, [nb_id])
        self.assertEqual(wsB.notebooks_of_doc(d1), [nb_id])
        self.assertEqual(wsB.notebooks_of_doc(d2), [])
        self.assertTrue(wsB.relations_dirty())
        # No metadata blocks in blocks table.
        cnt = wsB.conn.execute(
            "SELECT COUNT(*) AS c FROM blocks WHERE id LIKE 'nb:%' OR id LIKE 'docnb:%'"
        ).fetchone()["c"]
        self.assertEqual(cnt, 0)
        engB.push()
        self.assertFalse(wsB.relations_dirty())
        engA.pull()

        self.assertEqual(self.nb_names(wsA), [("default", "默认笔记本"), (nb_id, "故事夹")])
        self.assertEqual(wsA.notebooks_of_doc(d1), [nb_id])
        self.assertEqual(wsA.notebooks_of_doc(d2), [])

        # A renames the folder; B sees it after pull.
        wsA.rename_notebook(nb_id, "故事设定")
        engA.push()
        engB.pull()
        self.assertIn((nb_id, "故事设定"), self.nb_names(wsB))

        # A removes d1 from all folders; B sees default.
        wsA.set_doc_notebooks(d1, [])
        engA.push()
        engB.pull()
        self.assertEqual(wsB.notebooks_of_doc(d1), [])

        # B adds d2, then deletes the folder; memberships reset.
        wsB.set_doc_notebooks(d2, [nb_id])
        engB.push()
        engA.pull()
        self.assertEqual(wsA.notebooks_of_doc(d2), [nb_id])
        wsB.delete_notebook(nb_id)
        self.assertEqual(wsB.notebooks_of_doc(d2), [])
        engB.push()
        engA.pull()
        self.assertEqual([n["id"] for n in wsA.list_notebooks()], ["default"])
        self.assertEqual(wsA.notebooks_of_doc(d2), [])

    def test_many_to_many_membership_and_delete_folder(self):
        wsA, engA = self.new_device("A", "devA")
        d1 = wsA.create_doc("多归属文档")
        nb1 = wsA.create_notebook("夹一")
        nb2 = wsA.create_notebook("夹二")
        wsA.set_doc_notebooks(d1, [nb1["id"], nb2["id"]])
        self.assertEqual(wsA.notebooks_of_doc(d1), sorted([nb1["id"], nb2["id"]]))
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(wsB.notebooks_of_doc(d1), sorted([nb1["id"], nb2["id"]]))

        # Removing one folder keeps the other membership.
        wsA.set_doc_notebooks(d1, [nb2["id"]])
        engA.push()
        engB.pull()
        self.assertEqual(wsB.notebooks_of_doc(d1), [nb2["id"]])

        # Deleting a folder only tombstones that folder's memberships.
        wsB.set_doc_notebooks(d1, [nb1["id"], nb2["id"]])
        engB.push()
        engA.pull()
        wsB.delete_notebook(nb1["id"])
        self.assertEqual(wsB.notebooks_of_doc(d1), [nb2["id"]])
        engB.push()
        engA.pull()
        self.assertEqual(wsA.notebooks_of_doc(d1), [nb2["id"]])
        self.assertIn(nb2["id"], [n["id"] for n in wsA.list_notebooks()])

    def test_notebooks_survive_snapshot_and_new_device(self):
        wsA, engA = self.new_device("A", "devA")
        d1 = wsA.create_doc("D1")
        nb = wsA.create_notebook("研究")
        wsA.set_doc_notebooks(d1, [nb["id"]])
        engA.push()
        engA.snapshot()

        wsC, engC = self.join_device("C", "devC")
        engC.pull()
        self.assertEqual(self.nb_names(wsC), [("default", "默认笔记本"), (nb["id"], "研究")])
        self.assertEqual(wsC.notebooks_of_doc(d1), [nb["id"]])

        # default notebook rename syncs too
        wsC.rename_notebook("default", "我的默认夹")
        engC.push()
        engA.pull()
        self.assertEqual(wsA.list_notebooks()[0]["name"], "我的默认夹")

    def test_evict_and_delete_alignment(self):
        wsA, engA = self.new_device("A", "devA")
        d1 = wsA.create_doc("D1")
        wsA.add_block(d1, "hello")
        nb = wsA.create_notebook("夹子")
        wsA.set_doc_notebooks(d1, [nb["id"]])
        engA.push()
        self.assertEqual([d["id"] for d in wsA.list_docs()], [d1])
        # evict/restore keep folder membership
        wsA.evict_doc(d1)
        self.assertEqual(wsA.notebooks_of_doc(d1), [nb["id"]])
        engA.restore_doc(d1)
        self.assertEqual(wsA.notebooks_of_doc(d1), [nb["id"]])

        # permanent delete tombstones the relational membership row too
        d2 = wsA.create_doc("D2")
        wsA.add_block(d2, "bye")
        wsA.set_doc_notebooks(d2, [nb["id"]])
        engA.push()
        wsA.delete_doc(d2)
        row = wsA.conn.execute(
            "SELECT deleted FROM doc_notebooks WHERE doc_id=? AND notebook_id=?",
            (d2, nb["id"]),
        ).fetchone()
        self.assertEqual(row["deleted"], 1)
        self.assertEqual(wsA.notebooks_of_doc(d2), [])
        engA.push()
        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        row_b = wsB.conn.execute(
            "SELECT deleted FROM doc_notebooks WHERE doc_id=? AND notebook_id=?",
            (d2, nb["id"]),
        ).fetchone()
        self.assertIsNotNone(row_b)
        self.assertEqual(row_b["deleted"], 1)


class TestCloudOnlyMetadataInit(unittest.TestCase):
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

    def login(self, app):
        c = app.test_client()
        r = c.post("/api/login", json={
            "remote_url": self.server.url, "username": "admin",
            "password": "pw-123456", "workspace_passphrase": "secret123",
        })
        self.assertTrue(r.get_json()["ok"], r.get_json())
        return c

    def test_metadata_init_shows_cloud_only_and_restores_document(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc = c1.post("/api/docs", json={"title": "云端文档"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "第一段内容"})
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "第二段内容"})
        folder = c1.post("/api/notebooks", json={"name": "研究夹"}).get_json()["notebook"]
        c1.post(f"/api/docs/{doc}/notebook", json={"notebook_ids": [folder["id"]]})
        st1._sync_once()
        # metadata (catalog + relations) must have been uploaded too
        self.assertFalse(st1.ws.catalog_dirty())
        self.assertFalse(st1.ws.relations_dirty())

        # Fresh device: login pulls metadata only; no block pull called.
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        docs = c2.get("/api/docs").get_json()["docs"]
        self.assertEqual(len(docs), 1)
        d = docs[0]
        self.assertEqual(d["id"], doc)
        self.assertEqual(d["title"], "云端文档")
        self.assertTrue(d["evicted"])
        self.assertEqual(d["notebook_ids"], [folder["id"]])
        self.assertGreater(d["created_ms"], 0)
        nbs = c2.get("/api/notebooks").get_json()["notebooks"]
        by_id = {n["id"]: n for n in nbs}
        self.assertEqual(by_id[folder["id"]]["name"], "研究夹")
        self.assertEqual(by_id[folder["id"]]["doc_ids"], [doc])
        self.assertEqual(by_id["default"]["doc_ids"], [])
        # No document blocks were downloaded yet.
        local_cnt = st2.ws.conn.execute(
            "SELECT COUNT(*) AS c FROM blocks WHERE type='doc' AND deleted=0"
        ).fetchone()["c"]
        self.assertEqual(local_cnt, 0)

        # Restoring the cloud-only doc materializes it locally and keeps folder.
        r = c2.post(f"/api/docs/{doc}/restore")
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        got = c2.get(f"/api/docs/{doc}").get_json()
        self.assertEqual(got["doc"]["title"], "云端文档")
        self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["第一段内容", "第二段内容"])
        docs = c2.get("/api/docs").get_json()["docs"]
        self.assertFalse(docs[0]["evicted"])
        self.assertEqual(docs[0]["notebook_ids"], [folder["id"]])


if __name__ == "__main__":
    unittest.main()
