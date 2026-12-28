"""User database: SQL console over metadata views, table blocks and custom tables."""
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.minidav import MiniDavServer


class UserDbBase(unittest.TestCase):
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


class TestUserDb(UserDbBase):
    def test_meta_views_table_blocks_and_sql(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc = c1.post("/api/docs", json={"title": "数学史"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "正文"})
        tbl = c1.post(f"/api/docs/{doc}/blocks", json={"type": "table"}).get_json()["block"]
        table = {
            "name": "数学史里程碑",
            "columns": [
                {"id": "c1", "name": "里程碑", "type": "text"},
                {"id": "c2", "name": "进度", "type": "progress"},
            ],
            "rows": [
                {"id": "r1", "cells": {"c1": "古代数学", "c2": 40}},
                {"id": "r2", "cells": {"c1": "微积分", "c2": 0}},
            ],
        }
        r = c1.patch(f"/api/blocks/{tbl['id']}", json={"content": {"table": table}})
        self.assertEqual(r.get_json()["block"]["content"]["table"]["name"], "数学史里程碑")

        # metadata tables aggregate document table blocks as sources
        mt = c1.get("/api/meta/tables").get_json()["tables"]
        self.assertIn("table_blocks", mt)
        self.assertEqual(mt["table_blocks"]["rows"][0]["title"], "数学史里程碑")
        self.assertEqual(mt["table_blocks"]["rows"][0]["rows"], 2)
        bkey = f"block:{tbl['id']}"
        self.assertIn(bkey, mt)
        self.assertIn("数学史里程碑", mt[bkey]["label"])
        self.assertEqual(mt[bkey]["rows"][0]["里程碑"], "古代数学")

        # SQL schema sees metadata + table block view
        schema = c1.get("/api/sql/schema").get_json()["tables"]
        self.assertIn("docs", schema)
        self.assertIn("数学史里程碑", schema)
        self.assertEqual(schema["数学史里程碑"], ["里程碑", "进度"])

        # SELECT over metadata and table block
        r = c1.post("/api/sql/query", json={"sql": "SELECT title, state FROM docs"})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["result"]["columns"], ["title", "state"])
        self.assertIn(["数学史", "本地"], body["result"]["rows"])
        r = c1.post("/api/sql/query", json={"sql": "SELECT 里程碑, 进度 FROM 数学史里程碑 WHERE 进度 > 0"})
        body = r.get_json()
        self.assertEqual(body["result"]["rows"], [["古代数学", 40]])

        # CREATE / INSERT / SELECT / CREATE AS SELECT / DROP on custom tables
        r = c1.post("/api/sql/query", json={"sql": "CREATE TABLE books (title TEXT, year INTEGER)"})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        r = c1.post("/api/sql/query", json={"sql": "INSERT INTO books VALUES ('几何原本', -300), ('自然哲学的数学原理', 1687)"})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        r = c1.post("/api/sql/query", json={"sql": "SELECT title, year FROM books WHERE year < 0"})
        self.assertEqual(r.get_json()["result"]["rows"], [["几何原本", -300]])
        r = c1.post("/api/sql/query", json={"sql": "CREATE TABLE books_copy AS SELECT title FROM books"})
        self.assertTrue(r.get_json()["ok"])
        r = c1.post("/api/sql/query", json={"sql": "SELECT COUNT(*) AS n FROM books_copy"})
        self.assertEqual(r.get_json()["result"]["rows"], [[2]])

        # custom tables appear in metadata tables view
        mt = c1.get("/api/meta/tables").get_json()["tables"]
        custom = [t for k, t in mt.items() if k.startswith("custom:") and t.get("label") == "自定义表：books"]
        self.assertEqual(len(custom), 1)
        self.assertEqual(custom[0]["columns"][0]["key"], "title")
        self.assertEqual(len(custom[0]["rows"]), 2)

        # base/metadata tables are read-only; forbidden SQL rejected
        r = c1.post("/api/sql/query", json={"sql": "INSERT INTO docs VALUES ('x','y','z','w',0,0,'q')"})
        self.assertEqual(r.status_code, 400)
        r = c1.post("/api/sql/query", json={"sql": "DROP TABLE docs"})
        self.assertEqual(r.status_code, 400)
        r = c1.post("/api/sql/query", json={"sql": "PRAGMA table_info(docs)"})
        self.assertEqual(r.status_code, 400)
        r = c1.post("/api/sql/query", json={"sql": "ATTACH DATABASE 'x.db' AS x"})
        self.assertEqual(r.status_code, 400)

        # DROP custom table removes it from metadata view
        r = c1.post("/api/sql/query", json={"sql": "DROP TABLE books_copy"})
        self.assertTrue(r.get_json()["ok"])
        mt = c1.get("/api/meta/tables").get_json()["tables"]
        self.assertFalse(any("books_copy" in t.get("label", "") for t in mt.values()))

        # sync custom tables to a fresh device via metadata init
        st1._sync_once()
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        r = c2.post("/api/sql/query", json={"sql": "SELECT title, year FROM books ORDER BY year"})
        self.assertEqual(r.get_json()["result"]["rows"], [["几何原本", -300], ["自然哲学的数学原理", 1687]])
        mt2 = c2.get("/api/meta/tables").get_json()["tables"]
        self.assertTrue(any("自定义表：books" == t.get("label") for t in mt2.values()))

        _, app3 = self.make_state("d3")
        self.assertEqual(app3.test_client().post("/api/sql/query", json={"sql": "SELECT 1"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
