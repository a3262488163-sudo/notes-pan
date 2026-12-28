import tempfile
import unittest
from pathlib import Path

from notespan.backend import AuthExpiredError, BackendError
from notespan.minidav import MiniDavServer
from notespan.sync import SyncEngine
from notespan.webdav import WebDavBackend
from notespan.workspace import Workspace

PW = "secret"


class TestWebDavBackend(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = MiniDavServer(self.root / "davroot").start()
        self.backend = WebDavBackend(self.server.url)

    def tearDown(self):
        self.server.stop()
        self._tmp.cleanup()

    def test_put_get_list_delete_nested(self):
        self.backend.put("a/b/c.txt", b"hello")
        self.backend.put("a/d.txt", b"world")
        self.backend.put("top.bin", b"\x00\x01\x02")
        objs = self.backend.list("a/")
        self.assertEqual([o.name for o in objs], ["a/b/c.txt", "a/d.txt"])
        self.assertEqual([o.size for o in objs], [5, 5])
        self.assertTrue(all(o.fingerprint for o in objs))
        self.assertEqual(self.backend.get("a/b/c.txt"), b"hello")
        all_objs = self.backend.list("")
        self.assertEqual(
            [o.name for o in all_objs], ["a/b/c.txt", "a/d.txt", "top.bin"]
        )
        self.backend.delete("a/b/c.txt")
        self.assertEqual(
            [o.name for o in self.backend.list("a/")], ["a/d.txt"]
        )
        self.backend.delete("does/not/exist")  # no-op
        self.assertEqual(self.backend.list("nope/"), [])
        with self.assertRaises(FileNotFoundError):
            self.backend.get("a/b/c.txt")

    def test_put_twice_overwrites(self):
        self.backend.put("x.txt", b"one")
        self.backend.put("x.txt", b"two")
        self.assertEqual(self.backend.get("x.txt"), b"two")
        self.assertEqual(len(self.backend.list("")), 1)

    def test_empty_list_as_new_workspace_remote(self):
        # ensure_remote_key handles an empty remote (no 404 noise).
        self.assertEqual(self.backend.list("meta/"), [])
        wsA = Workspace.create(self.root / "A", "devA", PW)
        try:
            engA = SyncEngine(wsA, self.backend, backoff_base=0.0)
            wsA.create_doc("D")
            self.assertTrue(engA.push())
        finally:
            wsA.close()


class WebDavSyncBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = MiniDavServer(self.root / "davroot").start()
        self.backend = WebDavBackend(self.server.url)
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self.server.stop()
        self._tmp.cleanup()

    def new_device(self, name, dev):
        ws = Workspace.create(self.root / name, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.backend, backoff_base=0.0)

    def join_device(self, name, dev):
        ws = Workspace.join(self.root / name, self.backend, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.backend, backoff_base=0.0)

    @staticmethod
    def texts(ws, doc_id):
        return [b["content"].get("text", "") for b in ws.list_blocks(doc_id)]


class TestWebDavSync(WebDavSyncBase):
    def test_two_devices_conflict_and_snapshot_over_webdav(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Note")
        b1 = wsA.add_block(doc, "base")
        b2 = wsA.add_block(doc, "second")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(self.texts(wsB, doc), ["base", "second"])

        # Concurrent edits to the same block.
        wsA.update_block(b1, text="from A")
        wsB.update_block(b1, text="from B")
        for _ in range(4):
            engA.push()
            engB.push()
            engA.pull()
            engB.pull()

        blocksA = wsA.list_blocks(doc)
        blocksB = wsB.list_blocks(doc)
        self.assertEqual({b["id"] for b in blocksA}, {b["id"] for b in blocksB})
        self.assertEqual(len(blocksA), 3)  # b1 + b2 + one conflict copy
        copies = [b for b in blocksA if b["props"].get("conflict_copy_of") == b1]
        self.assertEqual(len(copies), 1)
        self.assertEqual(
            {wsA.get_block(b1)["content"]["text"], copies[0]["content"]["text"]},
            {"from A", "from B"},
        )

        # Snapshot over WebDAV, then delete all log segments (simulated GC).
        snap = engA.snapshot()
        snaps = [o.name.rsplit("/", 1)[-1]
                 for o in self.backend.list(f"ws/{wsA.ws_id}/snapshots/")]
        self.assertIn(snap, snaps)
        logs = self.backend.list(f"ws/{wsA.ws_id}/logs/")
        self.assertTrue(logs)
        for o in logs:
            self.backend.delete(o.name)
        self.assertEqual(self.backend.list(f"ws/{wsA.ws_id}/logs/"), [])

        wsC, engC = self.join_device("C", "devC")
        res = engC.pull()
        self.assertEqual(res["snapshot_adopted"], snap)
        self.assertEqual({b["id"] for b in wsC.list_blocks(doc)}, {b["id"] for b in blocksA})


class TestWebDavAuth(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.server = MiniDavServer(self.root / "davroot", username="admin", password="pw").start()

    def tearDown(self):
        self.server.stop()
        self._tmp.cleanup()

    def test_wrong_password_raises_auth_expired(self):
        bad = WebDavBackend(self.server.url, "admin", "wrong")
        wsA = Workspace.create(self.root / "A", "devA", PW)
        try:
            eng = SyncEngine(wsA, bad, backoff_base=0.0)
            wsA.create_doc("D")
            with self.assertRaises(AuthExpiredError):
                eng.push()
            # Local data is untouched and a correct credential can continue.
            good = WebDavBackend(self.server.url, "admin", "pw")
            eng2 = SyncEngine(wsA, good, backoff_base=0.0)
            self.assertTrue(eng2.push())
            self.assertEqual(len(good.list("meta/")), 1)
        finally:
            wsA.close()

    def test_join_with_wrong_password_fails(self):
        good = WebDavBackend(self.server.url, "admin", "pw")
        wsA = Workspace.create(self.root / "A", "devA", PW)
        try:
            eng = SyncEngine(wsA, good, backoff_base=0.0)
            wsA.create_doc("D")
            eng.push()
        finally:
            wsA.close()
        bad = WebDavBackend(self.server.url, "admin", "nope")
        with self.assertRaises(AuthExpiredError):
            Workspace.join(self.root / "B", bad, "devB", PW)


if __name__ == "__main__":
    unittest.main()
