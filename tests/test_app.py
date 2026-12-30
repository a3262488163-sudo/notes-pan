import json
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from notespan.app import AppState, create_app, extract_baidu_code
from notespan.backend import AuthExpiredError, NetworkError, QuotaExceededError
from notespan.minidav import MiniDavServer
from notespan.secret import protect_text
from notespan.workspace import Workspace
from notespan.sync import SyncEngine
from notespan.webdav import WebDavBackend


def _closed_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class AppTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.states = []

    def tearDown(self):
        for st in self.states:
            try:
                if st.ws:
                    st.ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def make_state(self, data_name="app-data", start_worker=False):
        st = AppState(self.root / data_name, start_worker=start_worker)
        st.config["alist_exe"] = ""  # never spawn AList from tests
        st.config["alist_data"] = ""
        self.states.append(st)
        return st, create_app(st)


class TestAppEndToEnd(AppTestBase):
    def test_setup_notes_crud_and_two_device_sync(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            st1, app1 = self.make_state("d1")
            c1 = app1.test_client()

            # Unauthorized access before login.
            self.assertEqual(c1.get("/api/docs").status_code, 401)
            self.assertEqual(c1.get("/api/state").get_json()["logged_in"], False)
            self.assertEqual(c1.get("/api/state").get_json()["setup_required"], True)

            r = c1.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "pw-123456", "workspace_passphrase": "secret123",
            })
            body = r.get_json()
            self.assertTrue(body["ok"], body)
            self.assertTrue(body["state"]["logged_in"])
            self.assertEqual(body["state"]["sync"], "idle")
            self.assertEqual(body["state"]["service"], "ok")

            # Secrets are not written in plaintext.
            raw_cfg = (self.root / "d1" / "config.json").read_text(encoding="utf-8")
            self.assertNotIn("pw-123456", raw_cfg)
            self.assertNotIn("secret123", raw_cfg)

            # Create doc + blocks via API.
            r = c1.post("/api/docs", json={"title": "第一篇笔记"})
            doc = r.get_json()["doc"]
            doc_id = doc["id"]
            r = c1.post(f"/api/docs/{doc_id}/blocks", json={"text": "第一段"})
            b1 = r.get_json()["block"]
            r = c1.post(f"/api/docs/{doc_id}/blocks", json={"text": "第二段", "after_id": b1["id"]})
            b2 = r.get_json()["block"]
            self.assertEqual(
                [b["content"]["text"] for b in c1.get(f"/api/docs/{doc_id}").get_json()["blocks"]],
                ["第一段", "第二段"],
            )
            r = c1.patch(f"/api/blocks/{b2['id']}", json={"text": "第二段（改）"})
            self.assertTrue(r.get_json()["ok"])
            r = c1.patch(f"/api/docs/{doc_id}", json={"title": "改过的标题"})
            self.assertTrue(r.get_json()["ok"])
            self.assertGreater(st1.public_state()["pending_ops"], 0)

            # Ensure_remote_key needs URL ending with /dav (MiniDav mount). Sync now.
            st1._sync_once()
            s1 = st1.public_state()
            self.assertEqual(s1["sync"], "ok", s1)
            self.assertEqual(s1["pending_ops"], 0)
            self.assertIsNotNone(s1["last_sync_at"])

            # Second device joins the same remote workspace using the same passphrase.
            st2, app2 = self.make_state("d2")
            c2 = app2.test_client()
            r = c2.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "pw-123456", "workspace_passphrase": "secret123",
            })
            body2 = r.get_json()
            self.assertTrue(body2["ok"], body2)
            self.assertEqual(st2.ws.ws_id, st1.ws.ws_id)
            st2._pull_once()  # pulling is manual now
            docs = c2.get("/api/docs").get_json()["docs"]
            self.assertEqual([d["title"] for d in docs], ["改过的标题"])
            got = c2.get(f"/api/docs/{doc_id}").get_json()
            self.assertEqual([b["content"]["text"] for b in got["blocks"]],
                             ["第一段", "第二段（改）"])

            # Device 2 edits, pushes; device 1 pulls.
            c2.patch(f"/api/blocks/{b1['id']}", json={"text": "设备2 改的"})
            st2._sync_once()   # push
            st1._pull_once()   # manual pull
            got1 = c1.get(f"/api/docs/{doc_id}").get_json()
            self.assertEqual([b["content"]["text"] for b in got1["blocks"]],
                             ["设备2 改的", "第二段（改）"])
            # No false conflict copy.
            self.assertEqual(len(got1["blocks"]), 2)
            for blk in got1["blocks"]:
                self.assertNotIn("conflict_copy_of", blk["props"])
        finally:
            server.stop()

    def test_wrong_passphrase_join_is_rejected(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            st1, app1 = self.make_state("d1")
            c1 = app1.test_client()
            r = c1.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "pw-123456", "workspace_passphrase": "secret123",
            })
            self.assertTrue(r.get_json()["ok"])
            st1._sync_once()

            st2, app2 = self.make_state("d2")
            c2 = app2.test_client()
            r = c2.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "pw-123456", "workspace_passphrase": "wrong-pass",
            })
            body = r.get_json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["code"], "passphrase")
        finally:
            server.stop()


class TestAppRestart(AppTestBase):
    def test_auto_login_after_restart_using_saved_secrets(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            st, app = self.make_state("d1")
            c = app.test_client()
            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "pw-123456", "workspace_passphrase": "secret123",
            }).get_json()
            self.assertTrue(r["ok"], r)
            doc_id = c.post("/api/docs", json={"title": "重启前"}).get_json()["doc"]["id"]
            c.post(f"/api/docs/{doc_id}/blocks", json={"text": "重启前内容"})
            st._sync_once()
            st.ws.close()
            st.ws = None

            # Same data dir, fresh process: should auto-open workspace and sync without login.
            st2 = AppState(self.root / "d1", start_worker=False)
            st2.config["alist_exe"] = ""
            self.states.append(st2)
            self.assertTrue(st2.boot())
            s = st2.public_state()
            self.assertTrue(s["logged_in"])
            self.assertEqual(s["setup_required"], False)
            self.assertIsNotNone(st2.engine)
            st2._sync_once()
            self.assertEqual(st2.public_state()["sync"], "ok")
            docs = st2.list_docs()
            self.assertEqual([d["title"] for d in docs], ["重启前"])
        finally:
            server.stop()


class TestAppStatus(AppTestBase):
    def test_auth_expired_then_relogin_with_account_password_only(self):
        server = MiniDavServer(self.root / "davroot", username="admin", password="right-pw").start()
        try:
            st, app = self.make_state("d1")
            c = app.test_client()
            # Wrong password never creates the workspace.
            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "bad-pw", "workspace_passphrase": "secret123",
            }).get_json()
            self.assertFalse(r["ok"])
            self.assertEqual(r["code"], "auth")
            self.assertFalse((st.ws_dir / "notes.db").exists())

            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "right-pw", "workspace_passphrase": "secret123",
            }).get_json()
            self.assertTrue(r["ok"], r)
            st._sync_once()
            self.assertEqual(st.public_state()["sync"], "ok")

            # Simulate the service rejecting our credentials at sync time.
            st.engine = SyncEngine(st.ws, WebDavBackend(server.url, "admin", "expired-pw"))
            st._sync_once()
            s = st.public_state()
            self.assertEqual(s["sync"], "auth_required")
            self.assertEqual(s["auth"], "expired")
            self.assertIn("重新输入账号和密码", s["message"])
            self.assertTrue(st.auth_blocked)

            # Re-enter account + password ONLY: no workspace passphrase needed.
            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin", "password": "right-pw",
            }).get_json()
            self.assertTrue(r["ok"], r)
            self.assertFalse(st.auth_blocked)
            self.assertEqual(r["state"]["auth"], "ok")
            st._sync_once()
            self.assertEqual(st.public_state()["sync"], "ok")
            self.assertEqual(st.public_state()["auth"], "ok")
        finally:
            server.stop()

    def test_offline_login_and_local_editing(self):
        port = _closed_port()
        url = f"http://127.0.0.1:{port}/dav/notes"
        st, app = self.make_state("d1")
        c = app.test_client()
        r = c.post("/api/login", json={
            "remote_url": url, "username": "admin",
            "password": "pw-123456", "workspace_passphrase": "secret123",
        }).get_json()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["state"]["logged_in"])
        self.assertEqual(r["state"]["sync"], "offline")
        self.assertEqual(r["state"]["service"], "offline")
        self.assertIn("离线", r["state"]["message"])

        # Local editing still works while offline; ops stay pending.
        doc_id = c.post("/api/docs", json={"title": "离线笔记"}).get_json()["doc"]["id"]
        r = c.post(f"/api/docs/{doc_id}/blocks", json={"text": "离线写的"})
        self.assertTrue(r.get_json()["ok"])
        self.assertEqual([b["content"]["text"] for b in c.get(f"/api/docs/{doc_id}").get_json()["blocks"]],
                         ["离线写的"])
        self.assertGreater(st.public_state()["pending_ops"], 0)

        # Public state exposes a banner-friendly offline status.
        s = st.public_state()
        self.assertEqual(s["sync"], "offline")
        self.assertIn("离线", s["message"])

    def test_sync_error_classifications_with_fake_engine(self):
        st, _ = self.make_state("d1")
        st.config["remote_url"] = f"http://127.0.0.1:{_closed_port()}/dav/x"
        st.logged_in = True

        class FakeEngine:
            def __init__(self, exc=None, result=None):
                self.exc = exc
                self.result = result
                self.sync_calls = 0
                self.push_calls = 0
                self.pull_calls = []

            def sync(self):
                self.sync_calls += 1
                if self.exc:
                    raise self.exc
                return self.result or {"snapshot_adopted": None, "ops_applied": 0}

            def push(self):
                self.push_calls += 1
                if self.exc:
                    raise self.exc
                return True

            def pull(self, since_ms=None, until_ms=None):
                self.pull_calls.append({"since_ms": since_ms, "until_ms": until_ms})
                if self.exc:
                    raise self.exc
                return self.result or {"snapshot_adopted": None, "ops_applied": 0}

            def snapshot(self):
                return "x.snap.enc"

        st.engine = FakeEngine(exc=AuthExpiredError("401"))
        st._sync_once()
        self.assertEqual(st.public_state()["sync"], "auth_required")
        self.assertEqual(st.public_state()["auth"], "expired")
        self.assertTrue(st.auth_blocked)

        st.auth_blocked = False
        st.engine = FakeEngine(exc=NetworkError("connection refused"))
        st._sync_once()
        self.assertEqual(st.public_state()["sync"], "offline")
        self.assertEqual(st.public_state()["service"], "offline")
        self.assertIn("离线", st.public_state()["message"])

        st.engine = FakeEngine(exc=QuotaExceededError("507"))
        st._sync_once()
        self.assertEqual(st.public_state()["sync"], "error")
        self.assertIn("空间不足", st.public_state()["message"])

        st.engine = FakeEngine(result={"snapshot_adopted": None, "ops_applied": 3})
        st._sync_once()
        s = st.public_state()
        self.assertEqual(s["sync"], "ok")
        self.assertEqual(s["service"], "ok")
        self.assertEqual(s["auth"], "ok")
        self.assertEqual(s["netdisk"], "ok")
        self.assertTrue(s["last_result"]["pushed"])
        self.assertIsNotNone(s["last_sync_at"])

    def test_logout_keeps_local_notes_and_relogin_needs_only_account_password(self):
        server = MiniDavServer(self.root / "davroot", username="admin", password="right-pw").start()
        try:
            st, app = self.make_state("d1")
            c = app.test_client()
            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin",
                "password": "right-pw", "workspace_passphrase": "secret123",
            }).get_json()
            self.assertTrue(r["ok"], r)
            doc_id = c.post("/api/docs", json={"title": "保留的笔记"}).get_json()["doc"]["id"]
            c.post(f"/api/docs/{doc_id}/blocks", json={"text": "退出后还在"})
            st._sync_once()
            self.assertEqual(st.public_state()["sync"], "ok")

            r = c.post("/api/logout", json={}).get_json()
            self.assertTrue(r["ok"], r)
            s = st.public_state()
            self.assertFalse(s["logged_in"])
            self.assertFalse(s["config"]["has_saved_password"])
            self.assertTrue(s["config"]["has_workspace"])
            self.assertTrue(s["config"]["has_saved_passphrase"])
            self.assertFalse(s["setup_required"])
            self.assertEqual(c.get("/api/docs").status_code, 401)
            self.assertFalse(st.logged_in)
            self.assertIsNone(st.ws)
            self.assertIsNone(st.engine)

            cfg = json.loads((self.root / "d1" / "config.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["password_enc"], "")
            self.assertEqual(cfg["baidu_account"], {})
            self.assertTrue(cfg["passphrase_enc"])  # workspace passphrase kept (DPAPI)

            # Re-login only needs account + password; local notes are still there.
            r = c.post("/api/login", json={
                "remote_url": server.url, "username": "admin", "password": "right-pw",
            }).get_json()
            self.assertTrue(r["ok"], r)
            docs = c.get("/api/docs").get_json()["docs"]
            self.assertEqual([d["title"] for d in docs], ["保留的笔记"])
            got = c.get(f"/api/docs/{doc_id}").get_json()
            self.assertEqual([b["content"]["text"] for b in got["blocks"]], ["退出后还在"])
            st._sync_once()
            self.assertEqual(st.public_state()["sync"], "ok")
            self.assertEqual(st.public_state()["auth"], "ok")

            # Logout when already logged out is harmless.
            st2, app2 = self.make_state("d2")
            r2 = app2.test_client().post("/api/logout", json={}).get_json()
            self.assertTrue(r2["ok"])
            self.assertFalse(r2["state"]["logged_in"])
        finally:
            server.stop()

    def test_manual_push_and_pull_api_time_window(self):
        st, app = self.make_state("d1")
        st.logged_in = True

        class FakeEngine:
            def __init__(self):
                self.push_calls = 0
                self.pull_calls = []

            def push(self):
                self.push_calls += 1
                return True

            def pull(self, since_ms=None, until_ms=None):
                self.pull_calls.append({"since_ms": since_ms, "until_ms": until_ms})
                return {"snapshot_adopted": None, "ops_applied": 2,
                        "time_window": since_ms is not None or until_ms is not None}

        fe = FakeEngine()
        st.engine = fe
        c = app.test_client()

        # manual push
        r = c.post("/api/push", json={}).get_json()
        self.assertTrue(r["ok"])
        st._sync_once()
        self.assertEqual(fe.push_calls, 1)
        self.assertEqual(st.public_state()["sync"], "ok")
        self.assertTrue(st.public_state()["last_result"]["pushed"])

        # incremental pull (default)
        r = c.post("/api/pull", json={}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(st.pull_request, {"since_ms": None, "until_ms": None,
                                           "rebuild_evicted": False})
        st._pull_once(st.pull_request["since_ms"], st.pull_request["until_ms"])
        self.assertEqual(fe.pull_calls[-1], {"since_ms": None, "until_ms": None})
        s = st.public_state()
        self.assertEqual(s["sync"], "ok")
        self.assertEqual(s["last_result"]["ops_applied"], 2)
        self.assertIsNotNone(s["last_pull_at"])

        # time-window pull
        r = c.post("/api/pull", json={"mode": "time",
                                      "since_ms": 1700000000000,
                                      "until_ms": 1700003600000}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(st.pull_request, {"since_ms": 1700000000000, "until_ms": 1700003600000,
                                           "rebuild_evicted": False})
        st._pull_once(st.pull_request["since_ms"], st.pull_request["until_ms"])
        self.assertEqual(fe.pull_calls[-1], {"since_ms": 1700000000000, "until_ms": 1700003600000})
        self.assertTrue(st.public_state()["last_result"]["time_window"])

        # validation errors
        r = c.post("/api/pull", json={"mode": "time", "since_ms": 2000, "until_ms": 1000})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(r.get_json()["ok"])
        self.assertIn("开始时间", r.get_json()["error"])
        self.assertEqual(c.post("/api/pull", json={"mode": "time"}).status_code, 400)
        self.assertEqual(c.post("/api/pull", json={"mode": "nope"}).status_code, 400)

        # unauthenticated
        st.logged_in = False
        self.assertEqual(c.post("/api/push", json={}).status_code, 401)
        self.assertEqual(c.post("/api/pull", json={}).status_code, 401)

    def test_conflicts_api_list_resolve_and_counts(self):
        st, app = self.make_state("d1")
        ws = Workspace.create(st.ws_dir, "devT", "secret123")
        st.ws = ws
        st.logged_in = True
        try:
            doc = ws.create_doc("冲突文档")
            b1 = ws.add_block(doc, "原版本")
            # Simulate the conflict copy produced by a concurrent pull.
            copy_id = ws._create_conflict_copy(
                ws.conn,
                {"id": b1, "doc_id": doc, "type": "paragraph",
                 "content": {"text": "另一台设备的版本"}, "props": {}, "deleted": False},
                b1, "999:0:devX",
            )
            ws.conn.commit()
            st._refresh_pending_locked()
            self.assertEqual(st.public_state()["conflicts"], 1)

            c = app.test_client()
            r = c.get("/api/conflicts").get_json()
            self.assertTrue(r["ok"])
            self.assertEqual(len(r["conflicts"]), 1)
            item = r["conflicts"][0]
            self.assertEqual(item["copy_id"], copy_id)
            self.assertEqual(item["original_id"], b1)
            self.assertEqual(item["doc_title"], "冲突文档")
            self.assertEqual(item["original_text"], "原版本")
            self.assertEqual(item["copy_text"], "另一台设备的版本")
            self.assertFalse(item["original_deleted"])

            # bad action -> 400
            resp = c.post(f"/api/conflicts/{copy_id}/resolve", json={"action": "bogus"})
            self.assertEqual(resp.status_code, 400)
            # unknown block -> 404
            resp = c.post("/api/conflicts/no-such/resolve", json={"action": "keep_original"})
            self.assertEqual(resp.status_code, 404)

            # resolve by merging
            r = c.post(f"/api/conflicts/{copy_id}/resolve",
                       json={"action": "merge", "merged_text": "合并后的文本"}).get_json()
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["conflicts"], [])
            self.assertEqual(r["state"]["conflicts"], 0)
            self.assertEqual(ws.get_block(b1)["content"]["text"], "合并后的文本")
            self.assertTrue(ws.get_block(copy_id)["deleted"])
            self.assertEqual(c.get("/api/conflicts").get_json()["conflicts"], [])

            # 401 when not logged in
            st.logged_in = False
            self.assertEqual(c.get("/api/conflicts").status_code, 401)
            self.assertEqual(c.post(f"/api/conflicts/{copy_id}/resolve",
                                    json={"action": "keep_original"}).status_code, 401)
        finally:
            st.logged_in = False
            st.ws = None
            ws.close()

    def test_start_service_without_exe(self):
        st, app = self.make_state("d1")
        r = app.test_client().post("/api/start-service", json={}).get_json()
        self.assertFalse(r["ok"])
        self.assertIn("AList", r["error"])

    def test_baidu_route_helpers(self):
        st, app = self.make_state("d1")
        c = app.test_client()
        r = c.get("/api/baidu/auth-url").get_json()
        self.assertIn("openapi.baidu.com/oauth/2.0/authorize", r["url"])
        self.assertIn("response_type=code", r["url"])
        r = c.post("/api/baidu/exchange", json={"callback_text": "nothing useful"}).get_json()
        self.assertFalse(r["ok"])
        self.assertIn("code", r["error"])

        sample_url = ("https://alistgo.com/tool/baidu/callback?code=c0792d4557bde4aa387c5f4ee93940a2"
                      "&client_id=hq9yQ9w9kR4YHj1kyYafLygVocobh7Sf")
        self.assertEqual(extract_baidu_code(sample_url), "c0792d4557bde4aa387c5f4ee93940a2")
        pasted = f'Get "https://openapi.baidu.com/oauth/2.0/token?code=abcdef1234567890&client_id=x": timeout'
        self.assertEqual(extract_baidu_code(pasted), "abcdef1234567890")


class TestBaiduAccountMaintenance(AppTestBase):
    def _ready_state(self):
        st, app = self.make_state("d1")
        st.logged_in = True
        st.config["remote_url"] = "http://127.0.0.1:5244/dav/baidu/notes-pan"
        st.config["username"] = "admin"
        st.config["password_enc"] = protect_text("pw-123456")
        return st, app

    def test_exchange_code_persists_account_and_status(self):
        st, app = self._ready_state()
        st.netdisk_blocked = True
        c = app.test_client()
        with mock.patch("notespan.app.baidu_exchange_code_for_tokens",
                        return_value={"refresh_token": "RT-NEW", "access_token": "AT-NEW"}) as ex,              mock.patch.object(st, "_apply_baidu_tokens", return_value=(True, "")) as ap,              mock.patch("notespan.app.baidu_user_info",
                        return_value={"errno": 0, "baidu_name": "测试账号", "uk": 1234567890, "vip_type": 0}),              mock.patch("notespan.app.probe_remote",
                        return_value={"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
                                      "message": "", "detail": ""}):
            r = c.post("/api/baidu/exchange", json={
                "callback_text": "https://alistgo.com/tool/baidu/callback?code=abcdef1234567890&client_id=x"
            }).get_json()
        self.assertTrue(r["ok"], r)
        ex.assert_called_once_with("abcdef1234567890")
        ap.assert_called_once_with("RT-NEW", "AT-NEW")
        self.assertEqual(r["baidu_account"]["baidu_name"], "测试账号")
        self.assertEqual(r["state"]["reauth"]["state"], "success")
        self.assertEqual(st.public_state()["config"]["baidu_account"]["baidu_name"], "测试账号")
        self.assertFalse(st.netdisk_blocked)  # re-authorization unblocks syncing
        # persisted in config file as well
        cfg = json.loads((self.root / "d1" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["baidu_account"]["uk"], 1234567890)
        # reauth status endpoint reflects success
        ra = c.get("/api/baidu/reauth-status").get_json()["reauth"]
        self.assertEqual(ra["state"], "success")

    def test_start_auth_auto_captures_code_with_browser_session(self):
        st, app = self._ready_state()
        created = []

        class FakeSession:
            def __init__(self, auth_url, profile_dir, timeout=300.0, extra_args=None):
                self.started = False
                self.closed = False
                self.polls = 0
                created.append(self)

            def start(self):
                self.started = True
                return True

            def poll_code(self):
                self.polls += 1
                return "CODE9876543210ab" if self.polls >= 2 else None

            def exited(self):
                return False

            def close(self):
                self.closed = True

        with mock.patch("notespan.app.BaiduBrowserSession", FakeSession),              mock.patch("notespan.app.baidu_exchange_code_for_tokens",
                        return_value={"refresh_token": "RT2", "access_token": "AT2"}) as ex,              mock.patch.object(st, "_apply_baidu_tokens", return_value=(True, "")) as ap,              mock.patch("notespan.app.baidu_user_info",
                        return_value={"errno": 0, "baidu_name": "测试账号", "uk": 1, "vip_type": 0}),              mock.patch("notespan.app.probe_remote",
                        return_value={"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
                                      "message": "", "detail": ""}):
            r = st.start_baidu_auth()
            self.assertTrue(r["ok"], r)
            self.assertEqual(created[0].started, True)
            if st._baidu_auth_thread:
                st._baidu_auth_thread.join(timeout=5)
        self.assertEqual(len(created), 1)
        ex.assert_called_once_with("CODE9876543210ab")
        ap.assert_called_once_with("RT2", "AT2")
        self.assertTrue(created[0].closed)
        ra = st.get_reauth_status()
        self.assertEqual(ra["state"], "success")
        self.assertIn("测试账号", ra["message"])
        self.assertEqual(st.public_state()["config"]["baidu_account"]["baidu_name"], "测试账号")

    def test_start_auth_closes_session_when_window_exits(self):
        st, app = self._ready_state()
        created = []

        class FakeSession:
            def __init__(self, auth_url, profile_dir, timeout=300.0, extra_args=None):
                self.closed = False
                created.append(self)

            def start(self):
                return True

            def poll_code(self):
                return None

            def exited(self):
                return True

            def close(self):
                self.closed = True

        with mock.patch("notespan.app.BaiduBrowserSession", FakeSession):
            r = st.start_baidu_auth()
            self.assertTrue(r["ok"], r)
            if st._baidu_auth_thread:
                st._baidu_auth_thread.join(timeout=5)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].closed)  # no leaked listener / Edge window
        self.assertIsNone(st._baidu_auth_session)
        ra = st.get_reauth_status()
        self.assertEqual(ra["state"], "error")
        self.assertIn("授权窗口已关闭", ra["message"])

    def test_start_auth_closes_stale_session_before_new_one(self):
        st, app = self._ready_state()
        created = []

        class FakeSession:
            def __init__(self, auth_url, profile_dir, timeout=300.0, extra_args=None):
                self.closed = False
                created.append(self)

            def start(self):
                return True

            def poll_code(self):
                return None

            def exited(self):
                return True

            def close(self):
                self.closed = True

        stale = FakeSession("u", "p")
        st._baidu_auth_session = stale
        with mock.patch("notespan.app.BaiduBrowserSession", FakeSession):
            r = st.start_baidu_auth()
            self.assertTrue(r["ok"], r)
            if st._baidu_auth_thread:
                st._baidu_auth_thread.join(timeout=5)
        self.assertTrue(stale.closed)
        self.assertEqual(len(created), 2)

    def test_baidu_logout_clears_authorization_and_disables_storage(self):
        st, app = self._ready_state()
        st.config["baidu_account"] = {"baidu_name": "测试账号", "uk": 1234567890}
        updated = []

        class FakeClient:
            def login(self, user, pw):
                return "alist-token"

            def storage_list(self, token):
                return 200, {"data": {"content": [{"id": 2, "driver": "BaiduNetdisk", "mount_path": "/baidu"}]}}

            def storage_get(self, token, sid):
                return 200, {"data": {"id": sid, "driver": "BaiduNetdisk", "disabled": False,
                                      "mount_path": "/baidu",
                                      "addition": json.dumps({"refresh_token": "RT", "AccessToken": "AT",
                                                              "client_id": "x"})}}

            def storage_update(self, token, obj):
                updated.append(obj)
                return 200, {"code": 200, "message": "success", "data": None}

        st._alist_client = lambda: FakeClient()
        r = app.test_client().post("/api/baidu/logout", json={}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(updated), 1)
        obj = updated[0]
        self.assertTrue(obj["disabled"])
        add = json.loads(obj["addition"])
        self.assertEqual(add["refresh_token"], "")
        self.assertEqual(add["AccessToken"], "")
        self.assertEqual(add["client_id"], "x")  # other config preserved
        s = st.public_state()
        self.assertEqual(s["config"]["baidu_account"], {})
        self.assertEqual(s["netdisk"], "expired")
        self.assertEqual(s["sync"], "netdisk_expired")
        self.assertIn("已退出百度网盘账号", s["message"])
        self.assertTrue(st.netdisk_blocked)
        self.assertTrue(st.logged_in)  # netdisk service (AList) login stays
        cfg = json.loads((self.root / "d1" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["baidu_account"], {})

        # Calling again when already unbound / not logged in behaves sanely.
        st.logged_in = False
        r2 = st.logout_baidu()
        self.assertFalse(r2["ok"])

    def test_start_auth_requires_login_and_route(self):
        st, app = self.make_state("d1")
        c = app.test_client()
        r = c.post("/api/baidu/start-auth", json={}).get_json()
        self.assertFalse(r["ok"])
        self.assertIn("登录", r["error"])
        self.assertEqual(c.get("/api/baidu/reauth-status").get_json()["reauth"]["state"], "idle")

    def test_fetch_account_rotates_and_persists_refresh_token(self):
        st, _ = self._ready_state()
        addition = {"refresh_token": "RT-OLD", "AccessToken": "AT-OLD"}

        class FakeClient:
            def login(self, user, pw):
                return "alist-token"

            def storage_list(self, token):
                return 200, {"data": {"content": [{"id": 2, "driver": "BaiduNetdisk", "mount_path": "/baidu"}]}}

            def storage_get(self, token, sid):
                return 200, {"data": {"id": sid, "driver": "BaiduNetdisk",
                                      "addition": json.dumps(addition)}}

        st._alist_client = lambda: FakeClient()
        with mock.patch("notespan.app.baidu_refresh_tokens",
                        return_value={"access_token": "AT-NEW", "refresh_token": "RT-NEW"}) as rf,              mock.patch.object(st, "_apply_baidu_tokens", return_value=(True, "")) as ap,              mock.patch("notespan.app.baidu_user_info",
                        return_value={"errno": 0, "baidu_name": "测试账号", "uk": 1234567890, "vip_type": 0}):
            acct = st._fetch_baidu_account()
        rf.assert_called_once_with("RT-OLD")
        ap.assert_called_once_with("RT-NEW", "AT-NEW")  # rotated token written back
        self.assertEqual(acct["baidu_name"], "测试账号")
        self.assertEqual(st.config["baidu_account"]["uk"], 1234567890)


class TestSettings(AppTestBase):
    def test_settings_api_defaults_validation_and_persist(self):
        st, app = self.make_state("d1")
        c = app.test_client()

        r = c.get("/api/settings").get_json()
        self.assertTrue(r["ok"])
        s = r["settings"]
        self.assertTrue(s["auto_push"])
        self.assertEqual(s["push_debounce_sec"], 2.0)
        self.assertEqual(s["sync_interval"], 30.0)
        self.assertFalse(s["auto_pull"])
        self.assertEqual(s["auto_pull_interval_sec"], 300.0)
        self.assertTrue(s["auto_compact"])
        self.assertEqual(s["compact_after_segments"], 20)
        self.assertEqual(s["compact_retain_hours"], 24.0)
        self.assertEqual(s["compact_keep_segments"], 2)
        self.assertEqual(s["pull_default_hours"], 24.0)

        new_settings = {
            "auto_push": False,
            "push_debounce_sec": 1.5,
            "sync_interval": 0,
            "auto_pull": True,
            "auto_pull_interval_sec": 120,
            "pull_default_hours": 6,
            "auto_compact": False,
            "compact_after_segments": 5,
            "compact_retain_hours": 12.5,
            "compact_keep_segments": 1,
        }
        r = c.post("/api/settings", json=new_settings).get_json()
        self.assertTrue(r["ok"], r)
        saved = c.get("/api/settings").get_json()["settings"]
        for k, v in new_settings.items():
            self.assertEqual(saved[k], v, k)
        # persisted to config.json
        cfg = json.loads((self.root / "d1" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["auto_push"], False)
        self.assertEqual(cfg["sync_interval"], 0)
        self.assertEqual(cfg["compact_after_segments"], 5)
        # exposed in public_state config for the UI
        self.assertEqual(st.public_state()["config"]["settings"]["pull_default_hours"], 6)

        # validation errors -> 400 and nothing changed
        bad_cases = [
            {"push_debounce_sec": -1},
            {"sync_interval": 999999},
            {"auto_pull_interval_sec": 1},
            {"compact_after_segments": 0},
            {"compact_keep_segments": -1},
            {"pull_default_hours": 0},
            {"push_debounce_sec": "abc"},
            {"auto_push": "maybe"},
        ]
        for bad in bad_cases:
            resp = c.post("/api/settings", json=bad)
            self.assertEqual(resp.status_code, 400, bad)
            self.assertFalse(resp.get_json()["ok"], bad)
        self.assertEqual(c.get("/api/settings").get_json()["settings"]["auto_push"], False)

    def test_engine_compaction_reflects_settings(self):
        from notespan.backend import LocalDirBackend
        from notespan.workspace import Workspace

        st, _ = self.make_state("d1")
        ws = Workspace.create(self.root / "ws", "devA", "secret123")
        try:
            st.ws = ws
            st.config["auto_compact"] = False
            eng = st._make_engine(LocalDirBackend(self.root / "remote"))
            self.assertEqual(eng.compact_after_segments, 0)
            st.config["auto_compact"] = True
            st.config["compact_after_segments"] = 7
            st.config["compact_retain_hours"] = 3.5
            st.config["compact_keep_segments"] = 4
            eng = st._make_engine(LocalDirBackend(self.root / "remote"))
            self.assertEqual(eng.compact_after_segments, 7)
            self.assertEqual(eng.compact_retain_hours, 3.5)
            self.assertEqual(eng.compact_keep_segments, 4)
        finally:
            ws.close()

    def test_worker_step_respects_settings(self):
        st, app = self.make_state("d1")
        st.logged_in = True

        class FakeEngine:
            def __init__(self):
                self.push_calls = 0
                self.pull_calls = []
                self.snapshot_calls = 0

            def push(self):
                self.push_calls += 1
                return True

            def pull(self, since_ms=None, until_ms=None):
                self.pull_calls.append((since_ms, until_ms))
                return {"snapshot_adopted": None, "ops_applied": 0}

            def snapshot(self):
                self.snapshot_calls += 1
                return "x.snap.enc"

        fe = FakeEngine()
        st.engine = fe

        # auto_push off: dirty local edits and periodic timer do NOT auto push.
        st.config["auto_push"] = False
        st.dirty = True
        st.last_edit_ts = time.time() - 100
        st.next_sync_at = 0
        st.manual_request = False
        st._worker_step()
        self.assertEqual(fe.push_calls, 0)

        # manual push still works when auto_push is off.
        st.manual_request = True
        st._worker_step()
        self.assertEqual(fe.push_calls, 1)
        self.assertFalse(st.manual_request)

        # auto_push on + edit debounce elapsed -> quick push.
        st.config["auto_push"] = True
        st.config["push_debounce_sec"] = 2.0
        st.config["sync_interval"] = 0
        st.dirty = True
        st.last_edit_ts = time.time() - 10
        st.next_sync_at = time.time() + 10 ** 9
        st._worker_step()
        self.assertEqual(fe.push_calls, 2)
        self.assertFalse(st.dirty)

        # auto_push on, debounce not elapsed -> no push.
        st.dirty = True
        st.last_edit_ts = time.time()
        st.manual_request = False
        st.snapshot_request = False
        st._worker_step(now=time.time())
        self.assertEqual(fe.push_calls, 2)

        # auto_pull off -> no automatic pull even if due.
        st.dirty = False
        st.config["auto_pull"] = False
        st.next_pull_at = 0
        st._worker_step()
        self.assertEqual(fe.pull_calls, [])

        # auto_pull on + due -> incremental pull, then scheduled per interval.
        st.config["auto_pull"] = True
        st.config["auto_pull_interval_sec"] = 60
        st.next_pull_at = 0
        now = time.time()
        st._worker_step(now=now)
        self.assertEqual(fe.pull_calls, [(None, None)])
        self.assertGreaterEqual(st.next_pull_at, now + 60)
        st._worker_step(now=time.time())
        self.assertEqual(len(fe.pull_calls), 1)  # not due again yet

        # manual pull request takes priority over auto push.
        st.dirty = True
        st.last_edit_ts = time.time() - 10
        st.pull_request = {"since_ms": 1000, "until_ms": 2000}
        st._worker_step()
        self.assertEqual(fe.pull_calls[-1], (1000, 2000))
        self.assertIsNone(st.pull_request)


if __name__ == "__main__":
    unittest.main()
