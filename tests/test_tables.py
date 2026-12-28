"""Generic database table block (custom columns/rows)."""
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.minidav import MiniDavServer
from notespan.sync import SyncEngine
from notespan.tables import default_table_content, normalize_table_content, table_to_text
from notespan.workspace import Workspace


class TestTableNormalize(unittest.TestCase):
    def test_default_table(self):
        c = default_table_content()
        self.assertEqual(len(c["table"]["columns"]), 4)
        self.assertEqual(len(c["table"]["rows"]), 1)
        self.assertIn("名称", c["text"])
        self.assertIn("进度", c["text"])

    def test_normalize_types_and_limits(self):
        content = normalize_table_content({"table": {
            "columns": [
                {"id": "a", "name": "标题", "type": "text"},
                {"id": "b", "name": "数量", "type": "number"},
                {"id": "c", "name": "进度", "type": "progress"},
                {"id": "d", "name": "完成", "type": "checkbox"},
                {"id": "e", "name": "状态", "type": "select", "options": "未开始， 进行中， 未开始"},
                {"id": "f", "name": "坏类型", "type": "weird"},
            ],
            "rows": [
                {"id": "r1", "cells": {"a": "x" * 6000, "b": "12.5", "c": 250, "d": "true", "e": "进行中", "f": "ok", "zzz": "ignored"}},
                {"id": "r2", "cells": {"b": "not-a-number", "c": -5, "d": "no"}},
            ],
        }})
        t = content["table"]
        cols = {c["id"]: c for c in t["columns"]}
        self.assertEqual(cols["f"]["type"], "text")
        self.assertEqual(cols["e"]["options"], ["未开始", "进行中"])
        self.assertEqual(len(t["rows"]), 2)
        r1 = t["rows"][0]["cells"]
        self.assertEqual(len(r1["a"]), 5000)
        self.assertEqual(r1["b"], 12.5)
        self.assertEqual(r1["c"], 100)
        self.assertIs(r1["d"], True)
        self.assertEqual(r1["f"], "ok")
        self.assertNotIn("zzz", r1)
        r2 = t["rows"][1]["cells"]
        self.assertEqual(r2["b"], "")
        self.assertEqual(r2["c"], 0)
        self.assertIs(r2["d"], False)
        self.assertIn("标题 | 数量 | 进度 | 完成 | 状态 | 坏类型", content["text"])
        self.assertIn("100%", content["text"])


class TestTableBlockApp(unittest.TestCase):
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

    def make_state(self, name="d1"):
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

    def test_insert_table_edit_search_and_sync(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc_id = c1.post("/api/docs", json={"title": "表格测试"}).get_json()["doc"]["id"]
        # add a paragraph then insert table after it
        p = c1.post(f"/api/docs/{doc_id}/blocks", json={"text": "前面的段落"}).get_json()["block"]
        r = c1.post(f"/api/docs/{doc_id}/blocks", json={"type": "table", "after_id": p["id"]})
        tbl = r.get_json()["block"]
        self.assertEqual(tbl["type"], "table")
        self.assertEqual(len(tbl["content"]["table"]["columns"]), 4)
        self.assertIn("名称", tbl["content"]["text"])

        # update rows/cells: select + progress + date + text
        table = {
            "columns": [
                {"id": "c1", "name": "里程碑", "type": "text"},
                {"id": "c2", "name": "状态", "type": "select", "options": ["未开始", "进行中", "已完成"]},
                {"id": "c3", "name": "进度", "type": "progress"},
                {"id": "c4", "name": "目标日期", "type": "date"},
            ],
            "rows": [
                {"id": "r1", "cells": {"c1": "古代数学史", "c2": "进行中", "c3": 40, "c4": "2027-01-15"}},
                {"id": "r2", "cells": {"c1": "微积分诞生", "c2": "未开始", "c3": 0, "c4": "2027-03-01"}},
            ],
        }
        r = c1.patch(f"/api/blocks/{tbl['id']}", json={"content": {"table": table}})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        saved = body["block"]["content"]
        self.assertEqual(saved["table"]["rows"][0]["cells"]["c1"], "古代数学史")
        self.assertEqual(saved["table"]["rows"][0]["cells"]["c3"], 40)
        self.assertIn("古代数学史", saved["text"])
        self.assertIn("40%", saved["text"])

        # searchable via derived text
        res = c1.get("/api/search?q=古代数学史").get_json()
        self.assertGreaterEqual(res["total"], 1)

        # sync to a second device
        st1._sync_once()
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        st2._pull_once()
        got = c2.get(f"/api/docs/{doc_id}").get_json()
        blocks = got["blocks"]
        self.assertEqual([b["type"] for b in blocks], ["paragraph", "table"])
        t2 = blocks[1]["content"]["table"]
        self.assertEqual(t2["rows"][1]["cells"]["c1"], "微积分诞生")
        self.assertEqual(t2["rows"][0]["cells"]["c2"], "进行中")

        # normalize invalid update from API (unknown column type / bad values)
        r = c1.patch(f"/api/blocks/{tbl['id']}", json={"content": {"table": {
            "columns": [{"id": "x", "name": "数值", "type": "number"},
                        {"id": "y", "name": "进度", "type": "progress"}],
            "rows": [{"id": "r", "cells": {"x": "3.5", "y": 999}}],
        }}})
        saved = r.get_json()["block"]["content"]
        self.assertEqual(saved["table"]["rows"][0]["cells"], {"x": 3.5, "y": 100})


class TestTableBlockCoreSync(unittest.TestCase):
    def test_table_block_roundtrip_local_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote = LocalDirBackend(root / "remote")
            wsA = Workspace.create(root / "A", "devA", "pw")
            try:
                doc = wsA.create_doc("D")
                bid = wsA.add_block(doc, "", type="table")
                wsA.update_block(bid, content=default_table_content())
                eng = SyncEngine(wsA, remote, backoff_base=0)
                eng.push()
            finally:
                wsA.close()
            wsB = Workspace.join(root / "B", remote, "devB", "pw")
            try:
                engB = SyncEngine(wsB, remote, backoff_base=0)
                engB.pull()
                block = wsB.get_block(bid)
                self.assertEqual(block["type"], "table")
                self.assertEqual(len(block["content"]["table"]["columns"]), 4)
                self.assertIn("名称", block["content"]["text"])
            finally:
                wsB.close()


if __name__ == "__main__":
    unittest.main()
