import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from notespan.app import AppState, create_app
from notespan.htmlsafe import content_to_text, html_to_text, sanitize_html
from notespan.minidav import MiniDavServer
from notespan.search import search_workspace
from notespan.workspace import Workspace

PW = "secret"


class TestHtmlSafe(unittest.TestCase):
    def test_sanitize_allowlist(self):
        raw = ('<b>粗体</b><i>斜体</i><u>下划线</u><s>删除</s><code>x</code><br>'
               '<span style="color:#ff0000;background-image:url(x);font-weight:bold">红</span>'
               '<font color="javascript:alert(1)">bad</font>'
               '<a href="javascript:alert(1)">badlink</a>'
               '<a href="https://example.com" data-asset="' + "a" * 64 + '" data-name="f.txt">link</a>'
               '<img data-asset="' + "b" * 64 + '" data-name="p.png" data-mime="image/png" onerror="alert(1)" src="x">'
               '<img src="data:image/png;base64,AAAA">'
               '<script>alert(1)</script><iframe src="x"></iframe>')
        out = sanitize_html(raw)
        self.assertIn("<b>粗体</b>", out)
        self.assertIn("<code>x</code>", out)
        self.assertIn("color:#ff0000", out)
        self.assertNotIn("background-image", out)
        self.assertNotIn("javascript:", out)
        self.assertIn("https://example.com", out)
        self.assertIn('data-asset="' + "a" * 64 + '"', out)
        self.assertIn('data-asset="' + "b" * 64 + '"', out)
        self.assertNotIn("onerror", out)
        self.assertNotIn("<script", out)
        self.assertNotIn("<iframe", out)
        self.assertNotIn("data:image", out)

    def test_html_to_text_and_content_to_text(self):
        self.assertEqual(html_to_text("<b>粗体</b>与<code>代码</code><br>下一行"), "粗体与代码\n下一行")
        self.assertEqual(content_to_text({"text": "已有文本", "html": "<b>x</b>"}), "已有文本")
        self.assertEqual(content_to_text({"html": "<b>只有html</b>"}), "只有html")
        self.assertEqual(content_to_text({"text": "纯文本"}), "纯文本")


class TestRichBlocksAndSearch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace.create(Path(self._tmp.name) / "A", "devA", PW)

    def tearDown(self):
        try:
            self.ws.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_block_html_type_validation_and_search(self):
        ws = self.ws
        doc = ws.create_doc("富文本")
        b = ws.add_block(doc, "原始文本")
        ws.update_block(b, content={"html": "<b>粗体</b>与<code>代码</code>", "text": "粗体与代码"}, type="h1")
        got = ws.get_block(b)
        self.assertEqual(got["type"], "h1")
        self.assertEqual(got["content"]["html"], "<b>粗体</b>与<code>代码</code>")
        r = search_workspace(ws, "代码")
        self.assertEqual(r["total"], 1)
        self.assertEqual(r["groups"][0]["hits"][0]["block_id"], b)
        # html-only content is indexed via html_to_text
        ws.update_block(b, content={"html": "<i>仅HTML内容</i>"})
        r = search_workspace(ws, "仅HTML")
        self.assertEqual(r["total"], 1)
        with self.assertRaises(ValueError):
            ws.update_block(b, type="bogus")
        with self.assertRaises(ValueError):
            ws.update_block(doc, type="h1")


class TestAssetsApp(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = MiniDavServer(self.root / "davroot", username="admin", password="pw").start()
        self.state = AppState(self.root / "app", start_worker=False)
        self.state.config["alist_exe"] = ""
        self.state.config["alist_data"] = ""
        self.app = create_app(self.state)
        self.client = self.app.test_client()
        r = self.client.post("/api/login", json={
            "remote_url": self.server.url, "username": "admin",
            "password": "pw", "workspace_passphrase": "secret123",
        }).get_json()
        self.assertTrue(r["ok"], r)
        self.state._sync_once()

    def tearDown(self):
        try:
            if self.state.ws:
                self.state.ws.close()
        except Exception:
            pass
        self.server.stop()
        self._tmp.cleanup()

    def _upload(self, name, data):
        resp = self.client.post(
            "/api/assets/upload",
            data={"file": (io.BytesIO(data), name)},
            content_type="multipart/form-data",
        )
        return resp.get_json()

    def test_upload_raw_html_block_push_and_remote_fetch(self):
        c = self.client
        st = self.state
        up = self._upload("pic.png", b"PNGDATA-123")
        self.assertTrue(up["ok"], up)
        asset = up["asset"]
        h = hashlib.sha256(b"PNGDATA-123").hexdigest()
        self.assertEqual(asset["hash"], h)
        self.assertEqual(asset["level"], "auto")
        self.assertEqual(asset["mime"], "image/png")
        self.assertTrue((st.ws.path / "assets" / h).is_file())
        raw = c.get(f"/api/assets/{h}/raw")
        self.assertEqual(raw.status_code, 200)
        self.assertEqual(raw.data, b"PNGDATA-123")
        self.assertEqual(raw.mimetype, "image/png")

        # rich block with sanitized html
        doc = c.post("/api/docs", json={"title": "素材文档"}).get_json()["doc"]["id"]
        blk = c.post(f"/api/docs/{doc}/blocks", json={"text": ""}).get_json()["block"]["id"]
        html = f'<b>图片</b><img data-asset="{h}" data-name="pic.png" data-mime="image/png"><script>bad()</script>'
        r = c.patch(f"/api/blocks/{blk}", json={"content": {"html": html, "text": ""}, "type": "h1"}).get_json()
        self.assertTrue(r["ok"], r)
        saved = r["block"]
        self.assertEqual(saved["type"], "h1")
        self.assertIn("<b>图片</b>", saved["content"]["html"])
        self.assertNotIn("<script", saved["content"]["html"])
        self.assertIn("图片", saved["content"]["text"])
        got = c.get(f"/api/docs/{doc}").get_json()
        self.assertEqual(got["blocks"][0]["type"], "h1")
        # search indexes the rich text
        sr = c.get("/api/search", query_string={"q": "图片"}).get_json()
        self.assertEqual(sr["total"], 1)

        # auto push uploads auto-level asset
        st._sync_once()
        self.assertEqual(st.public_state()["last_result"]["assets_uploaded"], 1)
        remote_asset = f"ws/{st.ws.ws_id}/assets/{h}.enc"
        self.assertTrue(st.backend.get(remote_asset))
        row = st.ws.conn.execute("SELECT uploaded FROM assets WHERE hash=?", (h,)).fetchone()
        self.assertEqual(row["uploaded"], 1)

        # simulate a second device: local cache + DB row gone; raw endpoint fetches from remote
        (st.ws.path / "assets" / h).unlink()
        st.ws.conn.execute("DELETE FROM assets WHERE hash=?", (h,))
        st.ws.conn.commit()
        raw2 = c.get(f"/api/assets/{h}/raw", query_string={"name": "pic.png", "mime": "image/png"})
        self.assertEqual(raw2.status_code, 200)
        self.assertEqual(raw2.data, b"PNGDATA-123")
        self.assertTrue((st.ws.path / "assets" / h).is_file())
        row = st.ws.conn.execute("SELECT local, uploaded FROM assets WHERE hash=?", (h,)).fetchone()
        self.assertEqual((row["local"], row["uploaded"]), (1, 1))

        # invalid / unauthorized
        self.assertEqual(c.get("/api/assets/notahash/raw").status_code, 404)
        st.logged_in = False
        self.assertEqual(c.get(f"/api/assets/{h}/raw").status_code, 401)

    def test_manual_and_off_levels_and_settings(self):
        c = self.client
        st = self.state
        # manual level (zip default)
        up_zip = self._upload("archive.zip", b"ZIPDATA")["asset"]
        self.assertEqual(up_zip["level"], "manual")
        hz = up_zip["hash"]
        st._sync_once()  # auto push: manual-level asset must NOT upload
        row = st.ws.conn.execute("SELECT uploaded FROM assets WHERE hash=?", (hz,)).fetchone()
        self.assertEqual(row["uploaded"], 0)
        st.manual_request = True
        st._sync_once()  # manual push
        row = st.ws.conn.execute("SELECT uploaded FROM assets WHERE hash=?", (hz,)).fetchone()
        self.assertEqual(row["uploaded"], 1)
        self.assertEqual(st.public_state()["last_result"]["assets_uploaded"], 1)

        # off level (tmp default): never uploaded, local raw works, remote fetch blocked
        up_tmp = self._upload("scratch.tmp", b"TMPDATA")["asset"]
        self.assertEqual(up_tmp["level"], "off")
        ht = up_tmp["hash"]
        st.manual_request = True
        st._sync_once()
        row = st.ws.conn.execute("SELECT uploaded FROM assets WHERE hash=?", (ht,)).fetchone()
        self.assertEqual(row["uploaded"], 0)
        self.assertEqual(c.get(f"/api/assets/{ht}/raw").data, b"TMPDATA")
        (st.ws.path / "assets" / ht).unlink()
        st.ws.conn.execute("DELETE FROM assets WHERE hash=?", (ht,))
        st.ws.conn.commit()
        r = c.get(f"/api/assets/{ht}/raw", query_string={"name": "scratch.tmp"})
        self.assertEqual(r.status_code, 404)
        self.assertIn("off", r.get_json()["error"])

        # settings: asset default + normalized rules, validation errors
        r = c.post("/api/settings", json={
            "asset_default_level": "manual",
            "asset_rules": [
                {"suffixes": " .PNG, jpg ", "level": "auto"},
                {"suffixes": "zip", "level": "off"},
            ],
        }).get_json()
        self.assertTrue(r["ok"], r)
        st2 = st.get_settings()
        self.assertEqual(st2["asset_default_level"], "manual")
        self.assertEqual(st2["asset_rules"][0], {"suffixes": "png,jpg", "level": "auto"})
        self.assertEqual(st2["asset_rules"][1], {"suffixes": "zip", "level": "off"})
        self.assertEqual(st.asset_level_for("A.JPG"), "auto")
        self.assertEqual(st.asset_level_for("a.zip"), "off")
        self.assertEqual(st.asset_level_for("notes.txt"), "manual")
        bad = c.post("/api/settings", json={"asset_rules": [{"suffixes": "png", "level": "bogus"}]})
        self.assertEqual(bad.status_code, 400)
        bad2 = c.post("/api/settings", json={"asset_default_level": "nope"})
        self.assertEqual(bad2.status_code, 400)


if __name__ == "__main__":
    unittest.main()
