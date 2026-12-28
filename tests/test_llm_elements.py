"""Advanced feature: LLM API settings + LLM-generated element graph."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from notespan import ai_elements, llm
from notespan.app import AppState, create_app
from notespan.minidav import MiniDavServer


class LlmElementsBase(unittest.TestCase):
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

    def login(self, app):
        c = app.test_client()
        r = c.post("/api/login", json={
            "remote_url": self.server.url, "username": "admin",
            "password": "pw-123456", "workspace_passphrase": "secret123",
        })
        self.assertTrue(r.get_json()["ok"], r.get_json())
        return c

    def configure_llm(self, c, **over):
        payload = {
            "llm_enabled": True,
            "llm_provider": "openai",
            "llm_base_url": "https://api.example.test/v1",
            "llm_model": "test-model",
            "llm_api_key": "sk-test-secret",
            "llm_timeout_sec": 30,
        }
        payload.update(over)
        r = c.post("/api/settings", json=payload)
        self.assertTrue(r.get_json().get("ok"), r.get_json())
        return r.get_json()


class TestLlmSettings(LlmElementsBase):
    def test_defaults_disabled_and_key_encrypted(self):
        st, app = self.make_state()
        c = self.login(app)
        cfg = c.get("/api/settings").get_json()["settings"]
        self.assertFalse(cfg["llm_enabled"])
        self.assertEqual(cfg["llm_provider"], "openai")
        self.assertFalse(cfg["has_llm_api_key"])
        self.assertNotIn("llm_api_key", cfg)
        self.assertNotIn("llm_api_key_enc", cfg)

        g = c.get("/api/elements/graph").get_json()
        self.assertFalse(g["enabled"])
        self.assertFalse(g["configured"])
        # disabled -> generate rejected
        r = c.post("/api/elements/generate", json={})
        self.assertEqual(r.status_code, 400)
        self.assertIn("未启用", r.get_json()["error"])

        self.configure_llm(c)
        cfg = c.get("/api/settings").get_json()["settings"]
        self.assertTrue(cfg["llm_enabled"])
        self.assertTrue(cfg["has_llm_api_key"])
        self.assertEqual(cfg["llm_model"], "test-model")
        self.assertEqual(cfg["llm_provider"], "openai")
        raw = (self.root / "d1" / "config.json").read_text(encoding="utf-8")
        self.assertNotIn("sk-test-secret", raw)
        self.assertIn("dpapi:", raw)
        g = c.get("/api/elements/graph").get_json()
        self.assertTrue(g["enabled"])
        self.assertTrue(g["configured"])

        # clear key / invalid provider / timeout range
        r = c.post("/api/settings", json={"llm_clear_api_key": True})
        self.assertTrue(r.get_json().get("ok"))
        self.assertFalse(c.get("/api/settings").get_json()["settings"]["has_llm_api_key"])
        self.assertEqual(c.post("/api/settings", json={"llm_provider": "nope"}).status_code, 400)
        self.assertEqual(c.post("/api/settings", json={"llm_timeout_sec": 1}).status_code, 400)

        _, app2 = self.make_state("d2")
        self.assertEqual(app2.test_client().get("/api/elements/graph").status_code, 401)


class TestLlmGraph(LlmElementsBase):
    def _make_docs(self, c):
        d1 = c.post("/api/docs", json={"title": "数学笔记"}).get_json()["doc"]["id"]
        c.post(f"/api/docs/{d1}/blocks", json={"text": "定义：单调函数是指保持序关系的函数。"})
        c.post(f"/api/docs/{d1}/blocks", json={"text": "定理：单调有界数列收敛。"})
        d2 = c.post("/api/docs", json={"title": "故事"}).get_json()["doc"]["id"]
        c.post(f"/api/docs/{d2}/blocks", json={"text": "林昭在雨夜回到青石镇，手里攥着铜钥匙。"})
        return d1, d2

    def test_normalize_result_validation(self):
        res = ai_elements.normalize_result({
            "elements": [
                {"id": "E1", "category": "逻辑", "role": "概念/定义",
                 "label": "单调函数", "anchor": "单调函数", "doc_ids": ["d1", "nope"],
                 "evidence": "定义：…"},
                {"id": "E2", "category": "", "role": "定理",
                 "label": "单调收敛", "anchor": "单调有界数列收敛", "doc_ids": ["d1"]},
                {"id": "E3", "category": "叙事要素", "role": "角色",
                 "label": "林昭", "anchor": "林昭", "doc_ids": ["d2"]},
                {"id": "E4", "category": "logic", "role": "不存在的角色",
                 "label": "bad", "anchor": "bad", "doc_ids": ["d1"]},
            ],
            "relations": [
                {"from": "E1", "to": "E2", "type": "支撑", "weight": 0.9, "evidence": "由定义…"},
                {"from": "E1", "to": "E3", "type": "unknown-rel"},
                {"from": "E1", "to": "E9", "type": "依赖"},
            ],
        }, ["d1", "d2"])
        els = {e["id"]: e for e in res["elements"]}
        self.assertEqual(set(els), {"E1", "E2", "E3"})
        self.assertEqual(els["E1"]["category"], "logic")
        self.assertEqual(els["E1"]["role"], "definition")
        self.assertEqual(els["E1"]["doc_ids"], ["d1"])
        self.assertEqual(els["E2"]["role"], "claim")
        self.assertEqual(els["E3"]["category"], "narrative")
        self.assertEqual(els["E3"]["role"], "character")
        self.assertEqual(res["counts"]["dropped_elements"], 1)
        self.assertEqual(len(res["relations"]), 1)
        self.assertEqual(res["relations"][0]["type"], "supports")
        self.assertEqual(res["counts"]["dropped_relations"], 2)
        # E1/E2 share... different anchors -> groups via relation edge
        self.assertTrue(res["groups"])
        self.assertEqual(set(res["groups"][0]["element_ids"]), {"E1", "E2"})

    def test_generate_and_cache_and_stale(self):
        st, app = self.make_state()
        c = self.login(app)
        d1, d2 = self._make_docs(c)
        self.configure_llm(c)
        llm_reply = json.dumps({
            "elements": [
                {"id": "E1", "category": "logic", "role": "概念/定义",
                 "label": "单调函数", "anchor": "单调函数", "doc_ids": [d1],
                 "evidence": "定义：单调函数…"},
                {"id": "E2", "category": "logic", "role": "定理",
                 "label": "单调有界收敛", "anchor": "单调有界数列收敛",
                 "doc_ids": [d1], "evidence": "定理：…"},
                {"id": "E3", "category": "narrative", "role": "角色",
                 "label": "林昭", "anchor": "林昭", "doc_ids": [d2]},
                {"id": "E4", "category": "narrative", "role": "道具",
                 "label": "铜钥匙", "anchor": "铜钥匙", "doc_ids": [d2]},
            ],
            "relations": [
                {"from": "E1", "to": "E2", "type": "支撑", "weight": 0.9},
                {"from": "E3", "to": "E4", "type": "持有", "weight": 0.8},
            ],
        }, ensure_ascii=False)
        with mock.patch("notespan.llm.chat", return_value=llm_reply) as m_chat:
            r = c.post("/api/elements/generate", json={})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        res = body["result"]
        self.assertEqual(res["counts"]["elements"], 4)
        self.assertEqual(res["counts"]["relations"], 2)
        self.assertIn("单调函数", [e["label"] for e in res["elements"]])
        self.assertIn("铜钥匙", [e["label"] for e in res["elements"]])
        self.assertEqual(res["meta"]["model"], "test-model")
        # prompt contains docs & categories
        call = m_chat.call_args
        args = call.args
        kwargs = call.kwargs
        system_prompt = kwargs.get("system") or args[4]
        user_prompt = kwargs.get("user") or args[5]
        self.assertIn(d1, user_prompt)
        self.assertIn("林昭在雨夜回到青石镇", user_prompt)
        self.assertIn("逻辑要素", user_prompt)
        self.assertIn("叙事要素", system_prompt + user_prompt)

        g = c.get("/api/elements/graph").get_json()
        self.assertTrue(g["cache"])
        self.assertFalse(g["stale"])
        self.assertEqual(g["cache"]["result"]["counts"]["elements"], 4)

        # Editing docs marks cached graph stale.
        c.post(f"/api/docs/{d1}/blocks", json={"text": "新增内容"})
        g = c.get("/api/elements/graph").get_json()
        self.assertTrue(g["stale"])

        # test connection endpoint
        with mock.patch("notespan.llm.chat", return_value="OK") as m2:
            t = c.post("/api/llm/test", json={}).get_json()
        self.assertTrue(t["ok"])
        self.assertEqual(t["reply"], "OK")
        self.assertGreaterEqual(t["latency_sec"], 0)

        # API failure maps to 502
        with mock.patch("notespan.llm.chat", side_effect=llm.LlmError("boom")):
            r = c.post("/api/elements/generate", json={})
        self.assertEqual(r.status_code, 502)
        self.assertIn("boom", r.get_json()["error"])


class TestNotebooksAndScopedGraph(LlmElementsBase):
    def test_notebooks_crud_and_graph_scope(self):
        st, app = self.make_state()
        c = self.login(app)
        d_a = c.post("/api/docs", json={"title": "数学"}).get_json()["doc"]["id"]
        c.post(f"/api/docs/{d_a}/blocks", json={"text": "定义：极限是唯一的。"})
        d_b = c.post("/api/docs", json={"title": "故事"}).get_json()["doc"]["id"]
        c.post(f"/api/docs/{d_b}/blocks", json={"text": "林昭在雨夜回到青石镇。"})

        nbs = c.get("/api/notebooks").get_json()["notebooks"]
        self.assertEqual([n["id"] for n in nbs], ["default"])
        self.assertEqual(set(nbs[0]["doc_ids"]), {d_a, d_b})
        docs = {d["id"]: d for d in c.get("/api/docs").get_json()["docs"]}
        self.assertEqual(docs[d_a]["notebook_ids"], [])

        # create folder + move doc B
        r = c.post("/api/notebooks", json={"name": "故事夹"})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        nb_id = body["notebook"]["id"]
        self.assertNotEqual(nb_id, "default")
        r = c.post(f"/api/docs/{d_b}/notebook", json={"notebook_ids": [nb_id]})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        docs = {d["id"]: d for d in body["docs"]}
        self.assertEqual(docs[d_b]["notebook_ids"], [nb_id])
        self.assertEqual(docs[d_a]["notebook_ids"], [])
        nbs = c.get("/api/notebooks").get_json()["notebooks"]
        by_id = {n["id"]: n for n in nbs}
        self.assertEqual(by_id[nb_id]["doc_ids"], [d_b])
        self.assertEqual(by_id["default"]["doc_ids"], [d_a])

        # graph scope: generate for folder only sees doc B in prompt / valid docs
        self.configure_llm(c)
        reply = json.dumps({
            "elements": [
                {"id": "E1", "category": "narrative", "role": "角色", "label": "林昭",
                 "anchor": "林昭", "doc_ids": [d_b]},
                {"id": "E2", "category": "narrative", "role": "场景", "label": "青石镇",
                 "anchor": "青石镇", "doc_ids": [d_b]},
                {"id": "E3", "category": "logic", "role": "定义", "label": "极限唯一",
                 "anchor": "极限唯一", "doc_ids": [d_a]},  # 不在该文档夹 -> doc_ids 过滤
            ],
            "relations": [{"from": "E1", "to": "E2", "type": "出现", "weight": 0.9}],
        }, ensure_ascii=False)
        with mock.patch("notespan.llm.chat", return_value=reply) as m_chat:
            r = c.post("/api/elements/generate", json={"notebook_id": nb_id})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["result"]["meta"]["notebook_id"], nb_id)
        self.assertEqual(body["result"]["meta"]["notebook_name"], "故事夹")
        user_prompt = m_chat.call_args.kwargs.get("user") or m_chat.call_args.args[5]
        self.assertIn(d_b, user_prompt)
        self.assertIn("林昭在雨夜回到青石镇", user_prompt)
        self.assertNotIn(d_a, user_prompt)
        self.assertNotIn("极限是唯一的", user_prompt)
        els = {e["label"]: e for e in body["result"]["elements"]}
        self.assertEqual(els["林昭"]["doc_ids"], [d_b])
        self.assertEqual(els["极限唯一"]["doc_ids"], [])

        # cache is per-notebook
        g_folder = c.get(f"/api/elements/graph?notebook_id={nb_id}").get_json()
        self.assertFalse(g_folder["stale"])
        self.assertEqual(g_folder["cache"]["result"]["meta"]["notebook_id"], nb_id)
        g_default = c.get("/api/elements/graph?notebook_id=default").get_json()
        self.assertIsNone(g_default["cache"])
        # unknown notebook -> 400 on generate
        self.assertEqual(c.post("/api/elements/generate", json={"notebook_id": "nope"}).status_code, 400)

        # rename / delete / move back
        r = c.patch(f"/api/notebooks/{nb_id}", json={"name": "故事设定"})
        self.assertTrue(r.get_json().get("ok"))
        self.assertEqual(r.get_json()["notebook"]["name"], "故事设定")
        r = c.delete(f"/api/notebooks/{nb_id}")
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        docs = {d["id"]: d for d in body["docs"]}
        self.assertEqual(docs[d_b]["notebook_ids"], [])
        self.assertEqual([n["id"] for n in body["notebooks"]], ["default"])

        # validation
        self.assertEqual(c.delete("/api/notebooks/default").status_code, 400)
        self.assertEqual(c.post("/api/notebooks", json={"name": ""}).status_code, 400)
        self.assertEqual(c.post(f"/api/docs/{d_b}/notebook", json={"notebook_id": "nope"}).status_code, 404)
        self.assertEqual(c.post("/api/docs/nope/notebook", json={"notebook_id": "default"}).status_code, 404)
        _, app2 = self.make_state("d2")
        self.assertEqual(app2.test_client().get("/api/notebooks").status_code, 401)


class TestLlmHttp(unittest.TestCase):
    def test_extract_json_tolerates_fences(self):
        self.assertEqual(llm.extract_json('```json\n{"a": 1}\n```'), {"a": 1})
        self.assertEqual(llm.extract_json('prefix {"ok": true} suffix'), {"ok": True})
        with self.assertRaises(llm.LlmError):
            llm.extract_json("no json here")

    def test_url_normalization(self):
        self.assertEqual(llm._openai_url("https://api.deepseek.com"),
                         "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(llm._openai_url("https://api.deepseek.com/v1"),
                         "https://api.deepseek.com/v1/chat/completions")
        self.assertEqual(llm._openai_url("https://x.test/v1/chat/completions"),
                         "https://x.test/v1/chat/completions")
        self.assertEqual(llm._anthropic_url("https://api.anthropic.com"),
                         "https://api.anthropic.com/v1/messages")
        self.assertEqual(llm._anthropic_url("https://api.anthropic.com/v1"),
                         "https://api.anthropic.com/v1/messages")


if __name__ == "__main__":
    unittest.main()
