import ssl
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from notespan import onboarding, pm
from notespan.app import AppState, create_app
from notespan.minidav import MiniDavServer
from notespan.secret import protect_text, unprotect_text
from notespan.sync import SyncEngine
from notespan.webdav import WebDavBackend
from notespan.workspace import Workspace


class TestOnboardingHelpers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_check_environment_reports_all_checks(self):
        checks = onboarding.check_environment(
            self.root, self.root / "app-data", ping_fn=lambda origin: True
        )
        keys = {c["key"] for c in checks}
        self.assertEqual(keys, {"os", "write", "browser", "port"})
        self.assertTrue(all(c["ok"] for c in checks))
        port_check = [c for c in checks if c["key"] == "port"][0]
        self.assertIn("已有 AList", port_check["detail"])

    def test_download_from_local_zip_when_missing(self):
        src_zip = self.root / "alist.zip"
        with zipfile.ZipFile(src_zip, "w") as zf:
            zf.writestr("alist.exe", b"MZ-fake-alist-binary")
        seen = []

        def fake_urlopen(req, timeout=30):
            class Resp:
                headers = {"Content-Length": str(src_zip.stat().st_size)}

                def __enter__(self):
                    self._f = open(src_zip, "rb")
                    return self

                def __exit__(self, *a):
                    self._f.close()

                def read(self, n):
                    return self._f.read(n)

            return Resp()

        app_root = self.root / "app"
        with mock.patch("notespan.onboarding.urllib.request.urlopen", fake_urlopen):
            p, msg = onboarding.ensure_alist_binary(
                app_root, url="https://example.invalid/alist.zip",
                progress=lambda d, t: seen.append((d, t)),
            )
        self.assertEqual(p, app_root / "tools" / "alist" / "alist.exe")
        self.assertEqual(p.read_bytes(), b"MZ-fake-alist-binary")
        self.assertIn("已下载", msg)
        self.assertTrue(seen and seen[-1][0] == src_zip.stat().st_size)

        # Existing binary => skip download.
        p2, msg2 = onboarding.ensure_alist_binary(app_root)
        self.assertEqual(p2, p)
        self.assertIn("已内置", msg2)

    def test_bad_zip_raises_setup_error(self):
        src_zip = self.root / "bad.zip"
        with zipfile.ZipFile(src_zip, "w") as zf:
            zf.writestr("readme.txt", b"no exe here")

        def fake_urlopen(req, timeout=30):
            class Resp:
                headers = {"Content-Length": str(src_zip.stat().st_size)}

                def __enter__(self):
                    self._f = open(src_zip, "rb")
                    return self

                def __exit__(self, *a):
                    self._f.close()

                def read(self, n):
                    return self._f.read(n)

            return Resp()

        with mock.patch("notespan.onboarding.urllib.request.urlopen", fake_urlopen):
            with self.assertRaises(onboarding.SetupError):
                onboarding.ensure_alist_binary(self.root / "app")

    def test_set_alist_admin_password_handles_success_and_failure(self):
        data_dir = self.root / "alist-data"
        data_dir.mkdir()
        (data_dir / "data.db").write_bytes(b"db")
        fake_exe = self.root / "alist.exe"
        fake_exe.write_bytes(b"exe")

        proc = SimpleNamespace(returncode=0, stdout=b"password: secret-pw")
        with mock.patch("notespan.onboarding.subprocess.run", return_value=proc) as run:
            out = onboarding.set_alist_admin_password(fake_exe, data_dir, "secret-pw")
        self.assertNotIn("secret-pw", out)  # never echo the password into logs
        cmd = run.call_args[0][0]
        self.assertIn("admin", cmd)
        self.assertIn("set", cmd)

        proc_bad = SimpleNamespace(returncode=1, stdout=b"boom")
        with mock.patch("notespan.onboarding.subprocess.run", return_value=proc_bad):
            with self.assertRaises(onboarding.SetupError):
                onboarding.set_alist_admin_password(fake_exe, data_dir, "secret-pw")


class TestSetupWizard(unittest.TestCase):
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

    def make_state(self, name="app-data"):
        st = AppState(self.root / name, start_worker=False)
        self.states.append(st)
        return st

    def test_setup_status_and_validation(self):
        st = self.make_state()
        app = create_app(st)
        c = app.test_client()
        r = c.get("/api/setup/status")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertEqual([s["id"] for s in data["steps"]],
                         ["env", "deps", "alist", "baidu", "workspace"])
        self.assertTrue(all(s["status"] == "pending" for s in data["steps"]))
        self.assertFalse(data["running"])
        self.assertFalse(data["complete"])

        r = c.post("/api/setup/start", json={"workspace_passphrase": "123"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("至少 6 位", r.get_json()["error"])

    def test_init_alist_step_saves_encrypted_password_and_starts(self):
        app_root = self.root / "app"
        (app_root / "tools" / "alist").mkdir(parents=True)
        (app_root / "tools" / "alist" / "alist.exe").write_bytes(b"MZ-fake")

        st = self.make_state("d1")
        st.config["alist_exe"] = ""
        st.config["alist_data"] = ""
        captured = {}

        class FakeClient:
            def __init__(self, origin, timeout=10):
                captured["origin"] = origin

            def login(self, username, password):
                captured["username"] = username
                captured["password"] = password
                return "token"

        def fake_admin_set(exe, data_dir, password):
            captured["admin_set"] = (Path(exe), Path(data_dir), password)
            Path(data_dir).mkdir(parents=True, exist_ok=True)
            (Path(data_dir) / "data.db").write_bytes(b"db")
            return ""

        def fake_start(exe, data_dir):
            captured["started"] = (Path(exe), Path(data_dir))

        with mock.patch("notespan.app.APP_ROOT", app_root), \
                mock.patch("notespan.app.ping_alist", return_value=False), \
                mock.patch("notespan.app.AListClient", FakeClient), \
                mock.patch("notespan.app.onboarding.set_alist_admin_password", fake_admin_set), \
                mock.patch("notespan.app.onboarding.start_alist_process", fake_start), \
                mock.patch("notespan.app.onboarding.wait_for_alist", return_value=True):
            msg = st._setup_init_alist()

        self.assertIn("已初始化并启动", msg)
        self.assertEqual(st.config["remote_url"],
                         "http://127.0.0.1:5244/dav/baidu/notes-pan")
        self.assertEqual(st.config["username"], "admin")
        saved_pw = unprotect_text(st.config["password_enc"])
        self.assertEqual(len(saved_pw), len(captured["password"]))
        self.assertEqual(saved_pw, captured["password"])
        self.assertEqual(captured["username"], "admin")
        self.assertEqual(captured["password"], saved_pw)
        self.assertIn("admin_set", captured)
        self.assertIn("started", captured)
        raw_cfg = (st.data_dir / "config.json").read_text(encoding="utf-8")
        self.assertNotIn(saved_pw, raw_cfg)

    def test_baidu_binding_step_waits_for_oauth_and_checks_probe(self):
        st = self.make_state("d2")
        st.config["remote_url"] = "http://127.0.0.1:5244/dav/baidu/notes-pan"
        st.config["username"] = "admin"
        st.config["password_enc"] = protect_text("pw-123456")
        st.config["baidu_account"] = {"baidu_name": "测试账号"}

        probes = [
            {"kind": "netdisk", "service": "ok", "auth": "ok", "netdisk": "expired",
             "message": "需要授权", "detail": ""},
            {"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
             "message": "", "detail": ""},
        ]

        def fake_start(require_login=True):
            self.assertFalse(require_login)
            st._set_reauth("waiting", "已打开百度授权窗口")
            st._set_reauth("success", "授权成功")
            return {"ok": True, "message": "ok"}

        with mock.patch("notespan.app.probe_remote", side_effect=probes), \
                mock.patch.object(st, "_start_baidu_auth_common", side_effect=fake_start):
            msg = st._setup_baidu_binding()
        self.assertIn("测试账号", msg)
        self.assertIn("目录", msg)

    def test_baidu_binding_error_is_reported(self):
        st = self.make_state("d2b")
        st.config["remote_url"] = "http://127.0.0.1:5244/dav/baidu/notes-pan"
        st.config["username"] = "admin"
        st.config["password_enc"] = protect_text("pw-123456")

        def fake_start(require_login=True):
            st._set_reauth("error", "用户关闭了授权窗口")
            return {"ok": True}

        with mock.patch("notespan.app.probe_remote", return_value={
                    "kind": "netdisk", "service": "ok", "auth": "ok",
                    "netdisk": "expired", "message": "", "detail": ""}), \
                mock.patch.object(st, "_start_baidu_auth_common", side_effect=fake_start):
            with self.assertRaises(onboarding.SetupError) as cm:
                st._setup_baidu_binding()
        self.assertIn("用户关闭了授权窗口", str(cm.exception))

    def test_workspace_step_joins_existing_cloud_workspace_and_pulls_all(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            # Existing device creates workspace + data and pushes everything to cloud.
            a = Workspace.create(self.root / "src-ws", "devA", "secret123")
            try:
                doc_id = a.create_doc("云端笔记")
                a.add_block(doc_id, "第一段")
                eng = SyncEngine(a, WebDavBackend(server.url, "admin", "pw-123456"))
                self.assertTrue(eng.push())
                eng.snapshot()
            finally:
                a.close()

            # Fresh independent client: same "netdisk" (MiniDav), same passphrase.
            st = self.make_state("fresh")
            st.config["remote_url"] = server.url
            st.config["username"] = "admin"
            st.config["password_enc"] = protect_text("pw-123456")

            msg = st._setup_workspace_sync("secret123")

            self.assertIn("已同步", msg)
            self.assertIn("1 篇文档", msg)
            self.assertTrue(st.logged_in)
            docs = st.ws.list_docs()
            self.assertEqual([d["content"]["title"] for d in docs], ["云端笔记"])
            blocks = st.ws.list_blocks(doc_id)
            self.assertEqual([b["content"]["text"] for b in blocks], ["第一段"])
        finally:
            server.stop()

    def test_wizard_full_runner_marks_all_steps_done(self):
        app_root = self.root / "app"
        (app_root / "tools" / "alist").mkdir(parents=True)
        (app_root / "tools" / "alist" / "alist.exe").write_bytes(b"MZ-fake")

        st = self.make_state("full")
        st.config["alist_exe"] = ""
        st.config["alist_data"] = ""

        with mock.patch("notespan.app.APP_ROOT", app_root), \
                mock.patch("notespan.app.onboarding.check_environment", return_value=[
                    {"key": "os", "name": "系统", "ok": True, "detail": "Windows"},
                ]), \
                mock.patch("notespan.app.onboarding.ensure_alist_binary",
                           return_value=(app_root / "tools" / "alist" / "alist.exe",
                                         "AList 已内置")), \
                mock.patch.object(st, "_setup_init_alist", return_value="AList 已启动"), \
                mock.patch.object(st, "_setup_baidu_binding", return_value="百度已关联"), \
                mock.patch.object(st, "_setup_workspace_sync", return_value="已同步 2 篇文档"):
            st._setup_runner("secret123", None)

        status = st.setup_status()
        self.assertTrue(status["complete"])
        self.assertFalse(status["running"])
        self.assertEqual(status["error"], "")
        self.assertTrue(all(s["status"] == "done" for s in status["steps"]))
        self.assertEqual(st.config["alist_exe"],
                         str(app_root / "tools" / "alist" / "alist.exe"))

    def test_wizard_failure_marks_step_failed_and_allows_retry(self):
        app_root = self.root / "app"
        app_root.mkdir(parents=True)
        st = self.make_state("fail")

        with mock.patch("notespan.app.APP_ROOT", app_root), \
                mock.patch("notespan.app.onboarding.check_environment", return_value=[
                    {"key": "os", "name": "系统", "ok": False, "detail": "不是 Windows"},
                ]):
            st._setup_runner("secret123", None)

        status = st.setup_status()
        self.assertFalse(status["complete"])
        self.assertFalse(status["running"])
        self.assertIn("不是 Windows", status["error"])
        self.assertEqual(status["steps"][0]["status"], "failed")

        # Retry runs again (state reset by start_setup).
        with mock.patch("notespan.app.APP_ROOT", app_root), \
                mock.patch("notespan.app.onboarding.check_environment", return_value=[
                    {"key": "os", "name": "系统", "ok": True, "detail": "Windows"},
                ]), \
                mock.patch("notespan.app.onboarding.ensure_alist_binary",
                           side_effect=onboarding.SetupError("下载失败")):
            res = st.start_setup({"workspace_passphrase": "secret123"})
            self.assertTrue(res["ok"])
            st._setup_thread.join(5)
        status = st.setup_status()
        self.assertFalse(status["complete"])
        self.assertEqual(status["steps"][0]["status"], "done")
        self.assertEqual(status["steps"][1]["status"], "failed")
        self.assertIn("下载失败", status["error"])

    def test_http_setup_start_runs_async_and_reports_progress(self):
        app_root = self.root / "app"
        app_root.mkdir(parents=True)
        st = self.make_state("api")
        app = create_app(st)
        c = app.test_client()

        with mock.patch("notespan.app.APP_ROOT", app_root), \
                mock.patch("notespan.app.onboarding.check_environment", return_value=[
                    {"key": "os", "name": "系统", "ok": True, "detail": "Windows"},
                ]), \
                mock.patch("notespan.app.onboarding.ensure_alist_binary",
                           side_effect=onboarding.SetupError("模拟下载失败")):
            r = c.post("/api/setup/start", json={"workspace_passphrase": "secret123"})
            self.assertEqual(r.status_code, 200, r.get_json())
            self.assertTrue(r.get_json()["running"])
            deadline = time.time() + 5
            data = None
            while time.time() < deadline:
                data = c.get("/api/setup/status").get_json()
                if not data["running"]:
                    break
                time.sleep(0.05)
        self.assertIsNotNone(data)
        self.assertFalse(data["running"])
        self.assertEqual(data["steps"][0]["status"], "done")
        self.assertEqual(data["steps"][1]["status"], "failed")

    def _cloud_workspace(self, server, folders=False, pm_links=False):
        a = Workspace.create(self.root / "src-ws", "devA", "secret123")
        doc_a = a.create_doc("文档A")
        a.add_block(doc_a, "A 的内容")
        doc_b = a.create_doc("文档B")
        a.add_block(doc_b, "B 的内容")
        nb_a = nb_b = pid = None
        if folders:
            nb_a = a.create_notebook("夹A")["id"]
            nb_b = a.create_notebook("夹B")["id"]
            a.set_doc_notebooks(doc_a, [nb_a])
            a.set_doc_notebooks(doc_b, [nb_b])
        if pm_links:
            pid = pm.create_project(a, {"name": "项目一"})["id"]
            mid = pm.create_milestone(a, pid, {"title": "里程碑一"})["id"]
            pm.set_milestone_docs(a, mid, [doc_a])
        return a, doc_a, doc_b, nb_a, nb_b, pid

    def _fresh_client(self, server, name):
        st = self.make_state(name)
        st.config["remote_url"] = server.url
        st.config["username"] = "admin"
        st.config["password_enc"] = protect_text("pw-123456")
        return st

    def test_workspace_folder_scope_pause_and_api_selection(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            a, doc_a, doc_b, nb_a, nb_b, _ = self._cloud_workspace(server, folders=True)
            try:
                eng = SyncEngine(a, WebDavBackend(server.url, "admin", "pw-123456"))
                self.assertTrue(eng.push())
                eng.snapshot()
            finally:
                a.close()

            st = self._fresh_client(server, "scope-folder")
            app = create_app(st)
            c = app.test_client()
            result = {}

            def run():
                try:
                    result["msg"] = st._setup_workspace_sync(
                        "secret123", {"strategy": "folder"})
                except Exception as e:
                    result["err"] = str(e)

            t = threading.Thread(target=run)
            t.start()
            deadline = time.time() + 10
            data = None
            while time.time() < deadline:
                data = st.setup_status()
                if data.get("awaiting_scope"):
                    break
                time.sleep(0.05)
            self.assertIsNotNone(data.get("awaiting_scope"))
            opts = {o["id"]: o for o in data["awaiting_scope"]["options"]}
            self.assertIn(nb_a, opts)
            self.assertIn(nb_b, opts)

            # Invalid selection rejected, valid selection resumes the suspended step.
            r = c.post("/api/setup/scope", json={"ids": ["no-such-id"]})
            self.assertEqual(r.status_code, 400)
            r = c.post("/api/setup/scope", json={"ids": [nb_a]})
            self.assertEqual(r.status_code, 200, r.get_json())
            t.join(10)
            self.assertIn("msg", result, result)
            self.assertIn("1 篇文档", result["msg"])
            self.assertIn("1 篇保留为仅云端", result["msg"])

            local_titles = sorted(d["content"]["title"] for d in st.ws.list_docs())
            self.assertEqual(local_titles, ["文档A"])
            cloud = {d["id"]: d for d in st.ws.list_cloud_only_docs()}
            self.assertIn(doc_b, cloud)
            self.assertEqual(cloud[doc_b]["title"], "文档B")
            self.assertEqual(st.ws.notebooks_of_doc(doc_b), [nb_b])
        finally:
            server.stop()

    def test_workspace_project_scope_filters_docs(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            a, doc_a, doc_b, _, _, pid = self._cloud_workspace(server, pm_links=True)
            try:
                eng = SyncEngine(a, WebDavBackend(server.url, "admin", "pw-123456"))
                self.assertTrue(eng.push())
                eng.snapshot()
            finally:
                a.close()

            st = self._fresh_client(server, "scope-project")
            msg = st._setup_workspace_sync(
                "secret123", {"strategy": "project", "scope_ids": [pid]})
            self.assertIn("1 篇文档", msg)
            local_titles = sorted(d["content"]["title"] for d in st.ws.list_docs())
            self.assertEqual(local_titles, ["文档A"])
            cloud_ids = {d["id"] for d in st.ws.list_cloud_only_docs()}
            self.assertIn(doc_b, cloud_ids)
        finally:
            server.stop()

    def test_workspace_time_scope_filters_by_catalog_updated_ms(self):
        server = MiniDavServer(self.root / "davroot").start()
        try:
            a, doc_a, doc_b, _, _, _ = self._cloud_workspace(server)
            try:
                # Set known update times in the catalog before syncing metadata.
                a.conn.execute("UPDATE doc_catalog SET updated_ms=1000 WHERE doc_id=?", (doc_a,))
                a.conn.execute("UPDATE doc_catalog SET updated_ms=500000 WHERE doc_id=?", (doc_b,))
                a._touch_catalog(a.conn)
                a.conn.commit()
                eng = SyncEngine(a, WebDavBackend(server.url, "admin", "pw-123456"))
                self.assertTrue(eng.push())
                eng.snapshot()
            finally:
                a.close()

            st = self._fresh_client(server, "scope-time")
            msg = st._setup_workspace_sync("secret123", {
                "strategy": "time", "since_ms": 500, "until_ms": 10000,
            })
            self.assertIn("1 篇文档", msg)
            local_titles = sorted(d["content"]["title"] for d in st.ws.list_docs())
            self.assertEqual(local_titles, ["文档A"])
            cloud_ids = {d["id"] for d in st.ws.list_cloud_only_docs()}
            self.assertIn(doc_b, cloud_ids)
        finally:
            server.stop()

    def test_local_https_callback_intercept_extracts_code(self):
        from notespan.app import BaiduBrowserSession
        tmp = self.root / "cb"
        s = BaiduBrowserSession("https://example.invalid/auth", tmp / "profile", timeout=5)
        if not s._start_local_callback():
            self.skipTest("local port 443 unavailable")
        try:
            ctx = ssl._create_unverified_context()
            with urllib.request.urlopen(
                "https://127.0.0.1/tool/baidu/callback?code=HTTPSUNIT12345&state=x",
                context=ctx, timeout=3,
            ) as resp:
                body = resp.read().decode("utf-8")
            self.assertIn("授权成功", body)
            self.assertEqual(s.poll_code(), "HTTPSUNIT12345")
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
