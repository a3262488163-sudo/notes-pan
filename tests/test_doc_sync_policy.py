"""Per-document sync policies (inherit / long debounce / periodic / manual)."""
import tempfile
import time
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.minidav import MiniDavServer


class DocSyncPolicyBase(unittest.TestCase):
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

    def new_doc(self, c, title="Doc"):
        doc_id = c.post("/api/docs", json={"title": title}).get_json()["doc"]["id"]
        c.post(f"/api/docs/{doc_id}/blocks", json={"text": title + " text"})
        return doc_id


class TestDocSyncPolicyApi(DocSyncPolicyBase):
    def test_policy_crud_validation_and_persistence(self):
        st, app = self.make_state()
        c = self.login(app)
        doc_id = self.new_doc(c, "策略文档")

        docs = c.get("/api/docs").get_json()["docs"]
        self.assertEqual(docs[0]["sync_policy"], {"mode": "inherit"})

        # debounce policy
        r = c.post(f"/api/docs/{doc_id}/sync-policy",
                   json={"mode": "debounce", "debounce_sec": 120})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["sync_policy"], {"mode": "debounce", "debounce_sec": 120.0})
        self.assertEqual(body["docs"][0]["sync_policy"]["mode"], "debounce")

        # persisted to config.json (local only)
        cfg = st.config["doc_sync_policies"]
        self.assertEqual(cfg[doc_id]["mode"], "debounce")

        # periodic policy (defaults + explicit)
        r = c.post(f"/api/docs/{doc_id}/sync-policy", json={"mode": "periodic", "interval_sec": 600})
        self.assertEqual(r.get_json()["sync_policy"], {"mode": "periodic", "interval_sec": 600.0})
        r = c.post(f"/api/docs/{doc_id}/sync-policy", json={"mode": "periodic"})
        self.assertEqual(r.get_json()["sync_policy"], {"mode": "periodic", "interval_sec": 300.0})

        # manual policy
        r = c.post(f"/api/docs/{doc_id}/sync-policy", json={"mode": "manual"})
        self.assertEqual(r.get_json()["sync_policy"], {"mode": "manual"})

        # inherit removes the override
        r = c.post(f"/api/docs/{doc_id}/sync-policy", json={"mode": "inherit"})
        self.assertTrue(r.get_json().get("ok"))
        self.assertNotIn(doc_id, st.config["doc_sync_policies"])

        # validation
        self.assertEqual(c.post(f"/api/docs/{doc_id}/sync-policy",
                                json={"mode": "nope"}).status_code, 400)
        self.assertEqual(c.post(f"/api/docs/{doc_id}/sync-policy",
                                json={"mode": "debounce", "debounce_sec": 0}).status_code, 400)
        self.assertEqual(c.post(f"/api/docs/{doc_id}/sync-policy",
                                json={"mode": "debounce", "debounce_sec": "x"}).status_code, 400)
        self.assertEqual(c.post(f"/api/docs/{doc_id}/sync-policy",
                                json={"mode": "periodic", "interval_sec": 999999}).status_code, 400)
        self.assertEqual(c.post("/api/docs/unknown-doc/sync-policy",
                                json={"mode": "manual"}).status_code, 404)
        _, app2 = self.make_state("d2")
        self.assertEqual(app2.test_client().post(f"/api/docs/{doc_id}/sync-policy",
                                                  json={"mode": "manual"}).status_code, 401)


class TestDocSyncPolicyScheduling(DocSyncPolicyBase):
    def test_auto_push_due_respects_doc_policies(self):
        st, app = self.make_state()
        c = self.login(app)
        st.config["auto_push"] = True
        st.config["push_debounce_sec"] = 2.0
        st.config["sync_interval"] = 0  # disable global periodic for clarity

        # inherit -> global debounce
        d_inherit = self.new_doc(c, "inherit")
        p = st.ws.pending_doc_ops()[d_inherit]
        t = p["newest_ms"] / 1000.0
        self.assertFalse(st._auto_push_due(t + 1.0))
        self.assertTrue(st._auto_push_due(t + 3.0))
        st.engine.push()  # clear pending ops for the next scenario

        # debounce override -> waits longer than the global 2s
        d_deb = self.new_doc(c, "debounce")
        c.post(f"/api/docs/{d_deb}/sync-policy", json={"mode": "debounce", "debounce_sec": 120})
        p = st.ws.pending_doc_ops()[d_deb]
        t = p["newest_ms"] / 1000.0
        self.assertFalse(st._auto_push_due(t + 60.0))
        self.assertTrue(st._auto_push_due(t + 121.0))
        st.engine.push()

        # manual override -> never auto pushes
        d_manual = self.new_doc(c, "manual")
        c.post(f"/api/docs/{d_manual}/sync-policy", json={"mode": "manual"})
        self.assertFalse(st._auto_push_due(time.time() + 10 ** 6))
        st.engine.push()

        # periodic override works even when global auto_push is off
        st.config["auto_push"] = False
        d_per = self.new_doc(c, "periodic")
        c.post(f"/api/docs/{d_per}/sync-policy", json={"mode": "periodic", "interval_sec": 300})
        p = st.ws.pending_doc_ops()[d_per]
        old = p["oldest_ms"] / 1000.0
        self.assertFalse(st._auto_push_due(old + 100.0))
        self.assertTrue(st._auto_push_due(old + 301.0))
        st.engine.push()

        # manual doc pending must not block a due inherit doc
        st.config["auto_push"] = True
        st.config["push_debounce_sec"] = 2.0
        d_m = self.new_doc(c, "manual2")
        c.post(f"/api/docs/{d_m}/sync-policy", json={"mode": "manual"})
        d_n = self.new_doc(c, "normal")
        pn = st.ws.pending_doc_ops()[d_n]
        self.assertFalse(st._auto_push_due(pn["newest_ms"] / 1000.0 + 1.0))
        self.assertTrue(st._auto_push_due(pn["newest_ms"] / 1000.0 + 3.0))

    def test_worker_waits_for_long_debounce_policy_then_pushes(self):
        st, app = self.make_state()
        c = self.login(app)
        doc_id = self.new_doc(c, "长间隔文档")
        c.post(f"/api/docs/{doc_id}/sync-policy",
               json={"mode": "debounce", "debounce_sec": 300})
        self.assertGreater(st.public_state()["pending_ops"], 0)
        st.manual_request = False  # consume the login-triggered push request

        now = time.time()
        st._worker_step(now=now + 10)  # global 2s debounce would fire, doc policy must not
        self.assertGreater(st.public_state()["pending_ops"], 0)

        st._worker_step(now=now + 400)  # after the doc's 300s quiet period
        s = st.public_state()
        self.assertEqual(s["pending_ops"], 0, s)
        self.assertEqual(s["sync"], "ok")


class TestSyncOverview(DocSyncPolicyBase):
    def test_overview_pending_last_synced_and_policy(self):
        st, app = self.make_state()
        c = self.login(app)
        doc1 = self.new_doc(c, "文档一")
        doc2 = self.new_doc(c, "文档二")
        c.post(f"/api/docs/{doc2}/sync-policy", json={"mode": "debounce", "debounce_sec": 90})

        r = c.get("/api/sync/overview")
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        self.assertEqual(body["global"]["pending_ops"] > 0, True)
        self.assertIsNone(body["global"]["last_sync_at"])
        by_id = {d["id"]: d for d in body["docs"]}
        self.assertGreater(by_id[doc1]["pending_ops"], 0)
        self.assertIsNone(by_id[doc1]["last_synced_at"])
        self.assertEqual(by_id[doc2]["sync_policy"]["mode"], "debounce")
        self.assertEqual(by_id[doc2]["sync_policy"]["debounce_sec"], 90.0)

        # Push uploads segments and records uploaded_at -> per-doc last_synced_at.
        before = time.time()
        st._sync_once()
        body = c.get("/api/sync/overview").get_json()
        by_id = {d["id"]: d for d in body["docs"]}
        for did in (doc1, doc2):
            self.assertEqual(by_id[did]["pending_ops"], 0)
            self.assertIsNotNone(by_id[did]["last_synced_at"])
            self.assertGreaterEqual(by_id[did]["last_synced_at"], before - 1)
        self.assertIsNotNone(body["global"]["last_sync_at"])
        # segments_local.uploaded_at persisted
        rows = st.ws.conn.execute(
            "SELECT uploaded_at FROM segments_local WHERE state='uploaded'"
        ).fetchall()
        self.assertTrue(rows)
        self.assertTrue(all(r["uploaded_at"] > 0 for r in rows))

        # New edit on doc1 only: doc1 pending again, doc2 stays synced.
        c.post(f"/api/docs/{doc1}/blocks", json={"text": "新段落"})
        body = c.get("/api/sync/overview").get_json()
        by_id = {d["id"]: d for d in body["docs"]}
        self.assertGreater(by_id[doc1]["pending_ops"], 0)
        self.assertEqual(by_id[doc2]["pending_ops"], 0)
        self.assertIsNotNone(by_id[doc2]["last_synced_at"])

        # Evicted doc appears without pending/last_synced.
        st._sync_once()
        self.assertTrue(c.post(f"/api/docs/{doc1}/evict").get_json().get("ok"))
        body = c.get("/api/sync/overview").get_json()
        by_id = {d["id"]: d for d in body["docs"]}
        self.assertTrue(by_id[doc1]["evicted"])
        self.assertEqual(by_id[doc1]["pending_ops"], 0)
        self.assertIsNone(by_id[doc1]["last_synced_at"])

        _, app2 = self.make_state("d2")
        self.assertEqual(app2.test_client().get("/api/sync/overview").status_code, 401)


if __name__ == "__main__":
    unittest.main()
