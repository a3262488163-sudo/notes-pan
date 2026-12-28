import tempfile
import time
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.backend import LocalDirBackend
from notespan.search import (
    SearchError,
    compute_matches,
    search_workspace,
    tokenize,
)
from notespan.sync import SyncEngine
from notespan.workspace import Workspace

PW = "secret"


class TestTokenizer(unittest.TestCase):
    def test_cjk_english_mixed_and_nfkc(self):
        toks = tokenize("块式笔记 Sync-Notes 2026")
        for t in ("块", "式", "笔", "记", "块式", "式笔", "笔记", "sync", "notes", "2026"):
            self.assertIn(t, toks)
        self.assertNotIn("块式笔记", toks)  # long CJK runs are split into unigrams+bigrams
        self.assertIn("abc", tokenize("ＡＢＣ"))
        self.assertEqual(tokenize(""), [])
        self.assertEqual(tokenize("!!!"), [])

    def test_compute_matches(self):
        m = compute_matches("这是块式笔记测试", "块式笔记", "fts", tokenize("块式笔记"))
        self.assertEqual(m, [{"start": 2, "length": 4}])
        self.assertEqual(
            compute_matches("Sync Notes", "sync", "substring"),
            [{"start": 0, "length": 4}],
        )
        spans = compute_matches("左笔记右笔记", "笔记", "substring")
        self.assertEqual([s["start"] for s in spans], [1, 4])
        rx = compute_matches("abc 123 abc", r"\d+", "regex")
        self.assertEqual(rx, [{"start": 4, "length": 3}])
        # overlapping term spans are merged
        self.assertEqual(
            compute_matches("块式笔记", "块式笔记", "fts", tokenize("块式笔记")),
            [{"start": 0, "length": 4}],
        )


class SearchBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.backend = LocalDirBackend(self.root / "remote")
        self.ws = Workspace.create(self.root / "A", "devA", PW)

    def tearDown(self):
        try:
            self.ws.close()
        except Exception:
            pass
        self._tmp.cleanup()

    @staticmethod
    def texts(res):
        return [h["text"] for g in res["groups"] for h in g["hits"]]


class TestSearchIndex(SearchBase):
    def test_basic_query_title_update_edit_delete(self):
        ws = self.ws
        doc1 = ws.create_doc("同步设计")
        b1 = ws.add_block(doc1, "这是块式笔记同步测试")
        b2 = ws.add_block(doc1, "另一段关于搜索索引")
        doc2 = ws.create_doc("随笔")
        b3 = ws.add_block(doc2, "块式结构随手记")
        b4 = ws.add_block(doc2, "Use Sync Engine")

        # CJK bigram query
        r = search_workspace(ws, "笔记")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["doc_title"], "同步设计")
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b1)
        self.assertEqual(r["groups"][0]["hits"][0]["matches"][0]["start"], 4)

        # single CJK char query
        r = search_workspace(ws, "块")
        self.assertEqual(r["total"], 2)
        self.assertEqual(set(self.texts(r)), {"这是块式笔记同步测试", "块式结构随手记"})

        # English case-insensitive, word boundary
        r = search_workspace(ws, "SYNC")
        self.assertEqual(r["total"], 1)
        self.assertEqual(self.texts(r), ["Use Sync Engine"])

        # title hit -> doc root block, marked title_hit
        r = search_workspace(ws, "同步设计")
        self.assertEqual(r["total"], 1)
        g = r["groups"][0]
        self.assertTrue(g["title_hit"])
        self.assertEqual(g["hits"][0]["type"], "doc")
        self.assertEqual(g["hits"][0]["block_id"], doc1)

        # doc rename updates title index and children doc_title display
        ws.rename_doc(doc2, "新标题块式")
        r = search_workspace(ws, "新标题")
        self.assertEqual(r["total"], 1)
        self.assertTrue(r["groups"][0]["title_hit"])
        self.assertEqual(r["groups"][0]["doc_title"], "新标题块式")
        r = search_workspace(ws, "随手记")
        self.assertEqual(r["groups"][0]["doc_title"], "新标题块式")

        # edit block updates index immediately
        ws.update_block(b1, text="已改为全文检索")
        self.assertEqual(search_workspace(ws, "块式笔记")["total"], 0)
        r = search_workspace(ws, "全文检索")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b1)

        # delete removes from index
        ws.delete_block(b1)
        self.assertEqual(search_workspace(ws, "全文检索")["total"], 0)

    def test_time_prefilter_on_fts_substring_and_regex(self):
        ws = self.ws
        doc = ws.create_doc("时间过滤")
        b_old = ws.add_block(doc, "旧内容 关键词 path/to/file-ABC")
        time.sleep(0.03)
        t_split = int(time.time() * 1000)
        b_new = ws.add_block(doc, "新内容 无关 path/to/file-ABC")
        time.sleep(0.01)
        t_end = int(time.time() * 1000)

        # FTS: time window excludes the old matching block even though text matches
        r = search_workspace(ws, "关键词", since_ms=t_split)
        self.assertEqual(r["total"], 0)
        r = search_workspace(ws, "关键词", until_ms=t_split - 1)
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b_old)
        r = search_workspace(ws, "关键词", since_ms=t_split, until_ms=t_end)
        self.assertEqual(r["total"], 0)
        r = search_workspace(ws, "新内容", since_ms=t_split, until_ms=t_end)
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b_new)

        # substring & regex also apply the time filter first
        r = search_workspace(ws, "file-ABC", mode="substring", since_ms=t_split)
        self.assertEqual([h["block_id"] for h in r["groups"][0]["hits"]], [b_new])
        r = search_workspace(ws, r"file-ABC", mode="regex", until_ms=t_split - 1)
        self.assertEqual([h["block_id"] for h in r["groups"][0]["hits"]], [b_old])

    def test_substring_and_regex_modes(self):
        ws = self.ws
        doc = ws.create_doc("模式")
        b = ws.add_block(doc, "hello-world/路径 100% 测试")
        r = search_workspace(ws, "-world/", mode="substring")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b)
        r = search_workspace(ws, "100%", mode="substring")
        self.assertEqual(r["total"], 1)
        r = search_workspace(ws, r"路径\s+\d+%", mode="regex")
        self.assertEqual(r["total"], 1)
        self.assertTrue(r["groups"][0]["hits"][0]["matches"])
        with self.assertRaises(SearchError):
            search_workspace(ws, "(", mode="regex")
        with self.assertRaises(SearchError):
            search_workspace(ws, "x", mode="bogus")
        with self.assertRaises(SearchError):
            search_workspace(ws, "x", since_ms=2000, until_ms=1000)

    def test_filters_types_doc_and_conflict_copy(self):
        ws = self.ws
        d1 = ws.create_doc("文档一")
        b1 = ws.add_block(d1, "共同词 原版本")
        b2 = ws.add_block(d1, "共同词 普通块")
        d2 = ws.create_doc("文档二")
        ws.add_block(d2, "共同词 另一篇")

        r = search_workspace(ws, "共同词")
        self.assertEqual(r["total"], 3)
        r = search_workspace(ws, "共同词", doc_id=d1)
        self.assertEqual(r["total"], 2)
        self.assertEqual([g["doc_id"] for g in r["groups"]], [d1])
        r = search_workspace(ws, "共同词", types=["doc"])
        self.assertEqual(r["total"], 0)
        r = search_workspace(ws, "文档一", types=["doc"])
        self.assertEqual(r["total"], 1)

        # create a conflict copy (normally produced during concurrent pull)
        copy_id = ws._create_conflict_copy(
            ws.conn,
            {"id": b1, "doc_id": d1, "type": "paragraph",
             "content": {"text": "共同词 副本版本"}, "props": {}, "deleted": False},
            b1, "999:0:devX",
        )
        ws.conn.commit()
        r = search_workspace(ws, "共同词")
        self.assertEqual(r["total"], 3)  # conflict copies excluded by default
        r = search_workspace(ws, "共同词", include_conflict=True)
        self.assertEqual(r["total"], 4)
        flagged = [h for g in r["groups"] for h in g["hits"] if h["is_conflict_copy"]]
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]["block_id"], copy_id)

        # resolving by keeping the copy updates the original text in the index
        ws.resolve_conflict(copy_id, "use_copy")
        r = search_workspace(ws, "副本版本")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b1)
        self.assertEqual(r["groups"][0]["hits"][0]["is_conflict_copy"], False)

    def test_index_survives_sync_and_snapshot_adopt(self):
        backend = self.backend
        wsA = self.ws
        engA = SyncEngine(wsA, backend, backoff_base=0.0, compact_after_segments=1,
                          compact_retain_hours=0.0, compact_keep_segments=0)
        doc = wsA.create_doc("同步搜索")
        b1 = wsA.add_block(doc, "苹果 香蕉")
        engA.push()

        wsB = Workspace.join(self.root / "B", backend, "devB", PW)
        try:
            engB = SyncEngine(wsB, backend, backoff_base=0.0, compact_after_segments=1,
                              compact_retain_hours=0.0, compact_keep_segments=0)
            engB.pull()
            self.assertEqual(search_workspace(wsB, "苹果")["total"], 1)

            # A deletes b1, pushes (triggers compact snapshot + GC), B adopts snapshot.
            wsA.delete_block(b1)
            engA.push()
            engA.push()
            snaps = backend.list(f"ws/{wsA.ws_id}/snapshots/")
            self.assertTrue(snaps)
            for o in backend.list(f"ws/{wsA.ws_id}/logs/"):
                backend.delete(o.name)
            res = engB.pull()
            self.assertIsNotNone(res["snapshot_adopted"])
            self.assertEqual(search_workspace(wsB, "苹果")["total"], 0)
            # doc title still searchable on B after rebuild
            self.assertEqual(search_workspace(wsB, "同步搜索")["total"], 1)
        finally:
            wsB.close()


class TestSearchAPI(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = AppState(self.root / "app", start_worker=False)
        self.state.config["alist_exe"] = ""
        self.ws = Workspace.create(self.state.ws_dir, "devT", "secret123")
        self.state.ws = self.ws
        self.state.logged_in = True
        self.app = create_app(self.state)
        self.client = self.app.test_client()
        self.doc = self.ws.create_doc("搜索文档")
        self.b1 = self.ws.add_block(self.doc, "块式笔记全文搜索")
        self.b2 = self.ws.add_block(self.doc, "hello-world 正则测试")
        self.other_doc = self.ws.create_doc("另一篇")
        self.ws.add_block(self.other_doc, "块式笔记也在另一篇")

    def tearDown(self):
        self.state.logged_in = False
        self.state.ws = None
        try:
            self.ws.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_search_api_modes_filters_time_and_errors(self):
        c = self.client
        r = c.get("/api/search", query_string={"q": "笔记"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 2)
        self.assertEqual(len(r["groups"]), 2)

        r = c.get("/api/search", query_string={"q": "笔记", "doc_id": self.doc}).get_json()
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], self.b1)

        r = c.get("/api/search", query_string={"q": "-world", "mode": "substring"}).get_json()
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], self.b2)

        r = c.get("/api/search", query_string={"q": "^块式", "mode": "regex"}).get_json()
        self.assertEqual(r["total"], 2)

        # time prefilter via API
        now_ms = int(time.time() * 1000)
        r = c.get("/api/search", query_string={"q": "笔记", "since_ms": now_ms + 60000}).get_json()
        self.assertEqual(r["total"], 0)
        r = c.get("/api/search", query_string={"q": "笔记", "until_ms": now_ms + 60000}).get_json()
        self.assertEqual(r["total"], 2)
        resp = c.get("/api/search", query_string={"q": "笔记", "since_ms": 2000, "until_ms": 1000})
        self.assertEqual(resp.status_code, 400)

        # pagination / limits
        r = c.get("/api/search", query_string={"q": "笔记", "limit": 1}).get_json()
        self.assertEqual(len([h for g in r["groups"] for h in g["hits"]]), 1)
        self.assertEqual(r["total"], 2)
        r = c.get("/api/search", query_string={"q": "笔记", "limit": 1, "offset": 1}).get_json()
        self.assertEqual(len([h for g in r["groups"] for h in g["hits"]]), 1)

        # errors
        self.assertEqual(c.get("/api/search", query_string={"q": "(", "mode": "regex"}).status_code, 400)
        self.assertEqual(c.get("/api/search", query_string={"q": "x", "mode": "bad"}).status_code, 400)
        self.assertEqual(c.get("/api/search", query_string={"q": "x", "since_ms": "abc"}).status_code, 400)
        r = c.get("/api/search", query_string={"q": ""}).get_json()
        self.assertEqual(r["total"], 0)

        self.state.logged_in = False
        self.assertEqual(c.get("/api/search", query_string={"q": "笔记"}).status_code, 401)


if __name__ == "__main__":
    unittest.main()
