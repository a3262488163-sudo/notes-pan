"""Project management metadata (projects / milestones / check-ins / logs) + sync."""
import tempfile
import unittest
from datetime import date
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.minidav import MiniDavServer


class PmTestBase(unittest.TestCase):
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


class TestPmApp(PmTestBase):
    def test_project_lifecycle_and_sync(self):
        st1, app1 = self.make_state("d1")
        c1 = self.login(app1)
        doc = c1.post("/api/docs", json={"title": "几何原本读书笔记"}).get_json()["doc"]["id"]
        c1.post(f"/api/docs/{doc}/blocks", json={"text": "第一卷内容"})

        # create project
        r = c1.post("/api/pm/projects", json={"name": "研究数学史", "description": "从古代到现代"})
        body = r.get_json()
        self.assertTrue(body.get("ok"), body)
        proj = body["project"]
        pid = proj["id"]
        self.assertEqual(proj["status"], "active")

        # create milestone
        r = c1.post(f"/api/pm/projects/{pid}/milestones", json={
            "title": "古代数学", "status": "doing", "progress": 30,
            "due_ms": 1798000000000,
        })
        ms = r.get_json()["milestone"]
        mid = ms["id"]
        self.assertEqual(ms["status"], "doing")
        self.assertEqual(ms["progress"], 30)

        # link document
        r = c1.post(f"/api/pm/milestones/{mid}/docs", json={"doc_ids": [doc, "unknown-doc"]})
        docs = r.get_json()["docs"]
        self.assertEqual([d["id"] for d in docs], [doc])
        self.assertEqual(docs[0]["title"], "几何原本读书笔记")
        self.assertTrue(docs[0]["local"])

        # update progress with follow-up log
        r = c1.patch(f"/api/pm/milestones/{mid}", json={"progress": 50, "log_note": "读完第一卷"})
        m2 = r.get_json()["milestone"]
        self.assertEqual(m2["progress"], 50)
        self.assertEqual(m2["logs"][0]["progress"], 50)
        self.assertEqual(m2["logs"][0]["note"], "读完第一卷")

        # check-in (deterministic id, second call updates note)
        today = date.today().isoformat()
        r = c1.post(f"/api/pm/projects/{pid}/checkins", json={"note": "今天背了", "minutes": 30})
        ck = r.get_json()["checkin"]
        self.assertEqual(ck["id"], f"ck:{pid}:*:{today}")
        self.assertEqual(ck["minutes"], 30)
        r = c1.post(f"/api/pm/projects/{pid}/checkins", json={"note": "补充笔记", "minutes": 45})
        self.assertEqual(r.get_json()["checkin"]["minutes"], 45)
        # milestone-level checkin is separate
        r = c1.post(f"/api/pm/projects/{pid}/checkins",
                    json={"milestone_id": mid, "note": "里程碑打卡", "minutes": 20})
        self.assertIn(mid, r.get_json()["checkin"]["id"])

        # detail + summary
        detail = c1.get(f"/api/pm/projects/{pid}").get_json()
        self.assertEqual(detail["project"]["milestone_count"], 1)
        self.assertEqual(detail["project"]["progress"], 50)
        self.assertTrue(detail["project"]["checked_in_today"])
        self.assertEqual(detail["project"]["checkin_streak"], 1)
        self.assertEqual(len(detail["milestones"][0]["docs"]), 1)
        self.assertEqual(len(detail["checkins"]), 2)
        overview = c1.get("/api/pm/projects").get_json()["projects"]
        self.assertEqual(overview[0]["name"], "研究数学史")

        # sync to new device: metadata init (login) should pull project without block pull
        st1._sync_once()
        st2, app2 = self.make_state("d2")
        c2 = self.login(app2)
        projs2 = c2.get("/api/pm/projects").get_json()["projects"]
        self.assertEqual([p["name"] for p in projs2], ["研究数学史"])
        detail2 = c2.get(f"/api/pm/projects/{pid}").get_json()
        self.assertEqual(detail2["milestones"][0]["title"], "古代数学")
        self.assertEqual(len(detail2["milestones"][0]["docs"]), 1)
        # linked doc is cloud-only on new device (no blocks pulled yet)
        self.assertFalse(detail2["milestones"][0]["docs"][0]["local"])
        self.assertEqual(len(detail2["checkins"]), 2)

        # second device edits: add milestone + progress log; sync back via pull
        r = c2.post(f"/api/pm/projects/{pid}/milestones", json={"title": "微积分诞生"})
        mid2 = r.get_json()["milestone"]["id"]
        c2.patch(f"/api/pm/milestones/{mid2}", json={"status": "done", "progress": 100})
        st2._sync_once()
        st1._pull_once()
        detail1 = c1.get(f"/api/pm/projects/{pid}").get_json()
        self.assertEqual(len(detail1["milestones"]), 2)
        self.assertEqual(detail1["project"]["done_count"], 1)
        self.assertEqual(detail1["project"]["progress"], 75.0)

        # delete milestone -> links/logs tombstoned, project remains
        r = c1.delete(f"/api/pm/milestones/{mid}")
        self.assertTrue(r.get_json().get("ok"))
        detail1 = c1.get(f"/api/pm/projects/{pid}").get_json()
        self.assertEqual(len(detail1["milestones"]), 1)
        # delete project cascades
        r = c1.delete(f"/api/pm/projects/{pid}")
        self.assertTrue(r.get_json().get("ok"))
        self.assertEqual(c1.get("/api/pm/projects").get_json()["projects"], [])
        self.assertEqual(c1.get(f"/api/pm/projects/{pid}").status_code, 404)

        # meta tables view
        mt = c1.get("/api/meta/tables").get_json()["tables"]
        self.assertIn("docs", mt)
        self.assertIn("notebooks", mt)
        self.assertIn("projects", mt)
        self.assertIn("milestones", mt)
        self.assertIn("checkins", mt)
        self.assertTrue(any(row["title"] == "几何原本读书笔记" for row in mt["docs"]["rows"]))

        # validation & auth
        self.assertEqual(c1.post("/api/pm/projects", json={"name": ""}).status_code, 400)
        self.assertEqual(c1.patch("/api/pm/milestones/nope", json={"progress": 10}).status_code, 404)
        self.assertEqual(c1.post(f"/api/pm/projects/{pid}/milestones", json={"status": "bad"}).status_code, 404)
        _, app3 = self.make_state("d3")
        self.assertEqual(app3.test_client().get("/api/pm/projects").status_code, 401)


if __name__ == "__main__":
    unittest.main()
