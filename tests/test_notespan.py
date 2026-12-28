import hashlib
import tempfile
import time
import unittest
from pathlib import Path

from notespan.backend import BackendError, IntegrityError, LocalDirBackend, StorageBackend
from notespan.hlc import HLC, hlc_key
from notespan.order import key_between
from notespan.pack import encode_segment, SEG_RE
from notespan.sync import ChainError, SyncEngine
from notespan.workspace import Workspace

PW = "secret"


class TestOrder(unittest.TestCase):
    def test_key_between_properties(self):
        keys = [key_between(None, None)]
        for _ in range(40):
            k = key_between(keys[-1], None)
            self.assertLess(keys[-1], k)
            keys.append(k)
        for _ in range(20):
            k = key_between(None, keys[0])
            self.assertLess(k, keys[0])
            keys.insert(0, k)
        # Repeatedly tighten the same gap.
        lo, hi = keys[5], keys[6]
        for _ in range(40):
            mid = key_between(lo, hi)
            self.assertLess(lo, mid)
            self.assertLess(mid, hi)
            hi = mid
        # Mixed inserts keep the list strictly sorted.
        for _ in range(100):
            i = len(keys) // 3
            a = keys[i] if i > 0 else None
            b = keys[i + 1] if i + 1 < len(keys) else None
            if a is not None and b is not None and i > 0:
                k = key_between(keys[i - 1], keys[i])
                keys.insert(i, k)
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(len(keys), len(set(keys)))


class TestHLC(unittest.TestCase):
    def test_monotonic_and_observe(self):
        c = HLC("devA")
        a = c.now()
        b = c.now()
        self.assertLess(hlc_key(a), hlc_key(b))
        future = "9999999999999:5:devZ"
        c.observe(future)
        n = c.now()
        self.assertGreaterEqual(hlc_key(n)[0], 9999999999999)
        self.assertGreater(hlc_key(n), (9999999999999, 5))


class FlakyBackend(StorageBackend):
    """First segment PUT is committed remotely but the client sees a timeout."""

    def __init__(self, inner):
        self.inner = inner
        self.seg_put_calls = 0
        self.fail_next_segment_put = True

    def list(self, prefix=""):
        return self.inner.list(prefix)

    def get(self, name):
        return self.inner.get(name)

    def put(self, name, data):
        self.inner.put(name, data)
        if "/logs/" in name:
            self.seg_put_calls += 1
            if self.fail_next_segment_put:
                self.fail_next_segment_put = False
                raise BackendError("timeout after server committed the PUT")

    def delete(self, name):
        self.inner.delete(name)


class SyncBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.remote = LocalDirBackend(self.root / "remote")
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def new_device(self, name, dev):
        ws = Workspace.create(self.root / name, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0)

    def join_device(self, name, dev):
        ws = Workspace.join(self.root / name, self.remote, dev, PW)
        self.ws_list.append(ws)
        return ws, SyncEngine(ws, self.remote, backoff_base=0.0)

    @staticmethod
    def texts(ws, doc_id):
        return [b["content"].get("text", "") for b in ws.list_blocks(doc_id)]

    def converge(self, engines, rounds=3):
        for _ in range(rounds):
            for e in engines:
                e.push()
            for e in engines:
                e.pull()


class TestSyncBasic(SyncBase):
    def test_roundtrip_two_devices(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("Note 1")
        b1 = wsA.add_block(doc, "hello")
        b2 = wsA.add_block(doc, "world")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        res = engB.pull()
        self.assertEqual(res["ops_applied"], 3)
        self.assertEqual(wsB.get_block(doc)["content"]["title"], "Note 1")
        self.assertEqual(self.texts(wsB, doc), ["hello", "world"])

        wsB.update_block(b2, text="world-2")
        wsB.add_block(doc, "third")
        engB.push()
        engA.pull()
        self.assertEqual(wsA.get_block(b2)["content"]["text"], "world-2")
        self.assertEqual(self.texts(wsA, doc), ["hello", "world-2", "third"])

    def test_delete_and_more_edits(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "one")
        b2 = wsA.add_block(doc, "two")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        wsA.delete_block(b2)
        wsA.add_block(doc, "three")
        engA.push()
        engB.pull()
        self.assertTrue(wsB.get_block(b2)["deleted"])
        self.assertEqual(self.texts(wsB, doc), ["one", "three"])

        wsB.update_block(b1, text="one-B")
        self.converge([engA, engB])
        self.assertEqual(wsA.get_block(b1)["content"]["text"], "one-B")
        self.assertEqual(self.texts(wsA, doc), ["one-B", "three"])
        self.assertEqual(self.texts(wsB, doc), ["one-B", "three"])

    def test_sequential_edit_has_no_conflict_copy(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "base")
        engA.push()
        wsB, engB = self.join_device("B", "devB")
        engB.pull()

        wsA.update_block(b1, text="A edit")
        engA.push()
        engB.pull()
        wsB.update_block(b1, text="B edit")
        engB.push()
        engA.pull()

        self.assertEqual(wsA.get_block(b1)["content"]["text"], "B edit")
        for ws in (wsA, wsB):
            blocks = ws.list_blocks(doc)
            self.assertEqual(len(blocks), 1)
            self.assertNotIn("conflict_copy_of", blocks[0]["props"])


class TestConcurrency(SyncBase):
    def _base(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "base-1")
        b2 = wsA.add_block(doc, "base-2")
        engA.push()
        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        return wsA, engA, wsB, engB, doc, b1, b2

    def test_concurrent_edits_on_different_blocks_both_survive(self):
        wsA, engA, wsB, engB, doc, b1, b2 = self._base()
        wsA.update_block(b1, text="A on b1")
        wsB.update_block(b2, text="B on b2")
        self.converge([engA, engB])
        for ws in (wsA, wsB):
            self.assertEqual(ws.get_block(b1)["content"]["text"], "A on b1")
            self.assertEqual(ws.get_block(b2)["content"]["text"], "B on b2")
            self.assertEqual(len(ws.list_blocks(doc)), 2)
            for b in ws.list_blocks(doc):
                self.assertNotIn("conflict_copy_of", b["props"])

    def test_concurrent_edits_on_same_block_conflict_copy(self):
        wsA, engA, wsB, engB, doc, b1, b2 = self._base()
        wsA.update_block(b1, text="from A")
        wsB.update_block(b1, text="from B")
        self.converge([engA, engB], rounds=4)

        blocksA = wsA.list_blocks(doc)
        blocksB = wsB.list_blocks(doc)
        self.assertEqual({b["id"] for b in blocksA}, {b["id"] for b in blocksB})
        self.assertEqual(len(blocksA), 3)  # b1 + b2 + exactly one conflict copy

        copies = [b for b in blocksA if b["props"].get("conflict_copy_of") == b1]
        self.assertEqual(len(copies), 1)
        copy = copies[0]
        self.assertEqual(wsA.get_block(copy["id"])["content"]["text"], copy["content"]["text"])
        self.assertEqual(wsB.get_block(copy["id"])["content"]["text"], copy["content"]["text"])

        winner = wsA.get_block(b1)["content"]["text"]
        loser_text = copy["content"]["text"]
        self.assertEqual(wsA.get_block(b1)["content"]["text"], wsB.get_block(b1)["content"]["text"])
        self.assertEqual({winner, loser_text}, {"from A", "from B"})

        hist_texts = [
            h["content"] for h in wsA.list_history() + wsB.list_history()
        ]
        self.assertTrue(any(loser_text in c for c in hist_texts))

        # Content is stable: another full round produces no extra ops/blocks.
        self.converge([engA, engB], rounds=2)
        self.assertEqual(len(wsA.list_blocks(doc)), 3)
        self.assertEqual(len(wsB.list_blocks(doc)), 3)


class TestRobustness(SyncBase):
    def test_pull_is_idempotent(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "x")
        engA.push()
        wsB, engB = self.join_device("B", "devB")
        r1 = engB.pull()
        self.assertEqual(r1["ops_applied"], 2)
        r2 = engB.pull()
        self.assertEqual(r2["ops_applied"], 0)
        self.assertEqual(len(wsB.list_blocks(doc)), 1)

    def test_apply_is_atomic_on_crash(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "x")
        engA.push()
        wsC, engC = self.join_device("C", "devC")

        orig = wsC._merge_op

        def boom(conn, op):
            raise RuntimeError("simulated crash mid-apply")

        wsC._merge_op = boom
        with self.assertRaises(RuntimeError):
            engC.pull()
        n_blocks = wsC.conn.execute("SELECT COUNT(*) FROM blocks").fetchone()[0]
        n_seen = wsC.conn.execute("SELECT COUNT(*) FROM ops_seen").fetchone()[0]
        n_cursor = wsC.conn.execute("SELECT COUNT(*) FROM applied_cursor").fetchone()[0]
        self.assertEqual((n_blocks, n_seen, n_cursor), (0, 0, 0))

        wsC._merge_op = orig
        r = engC.pull()
        self.assertEqual(r["ops_applied"], 2)
        self.assertEqual(len(wsC.list_blocks(doc)), 1)

    def test_tampered_segment_is_rejected(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "x")
        engA.push()
        files = [p for p in (self.root / "remote").rglob("*.pack.enc")]
        self.assertEqual(len(files), 1)
        data = bytearray(files[0].read_bytes())
        data[len(data) // 2] ^= 0xFF
        files[0].write_bytes(bytes(data))

        wsB, engB = self.join_device("B", "devB")
        with self.assertRaises(IntegrityError):
            engB.pull()
        self.assertEqual(wsB.conn.execute("SELECT COUNT(*) FROM blocks").fetchone()[0], 0)

    def test_broken_prev_hash_chain_is_rejected(self):
        wsA, engA = self.new_device("A", "devA")
        wsA.create_doc("D")
        engA.push()

        header = {
            "v": 1, "ws_id": wsA.ws_id, "dev": "devZ",
            "from_seq": 1, "to_seq": 1, "count": 1, "prev_hash": "deadbeef",
        }
        ops = [{
            "dev": "devZ", "seq": 1, "hlc": "1:0:devZ", "kind": "put",
            "block": {
                "id": "devZ-fake", "doc_id": "devZ-fake", "parent_id": None,
                "order_key": "U", "type": "doc", "content": {"title": "evil"},
                "props": {}, "deleted": False,
            },
            "deps": {},
        }]
        blob, digest = encode_segment(wsA.key, header, ops)
        name = f"00000001-00000001-{digest[:16]}.pack.enc"
        target = self.root / "remote" / "ws" / wsA.ws_id / "logs" / "devZ" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(blob)

        wsB, engB = self.join_device("B", "devB")
        with self.assertRaises(ChainError):
            engB.pull()
        self.assertIsNone(wsB.get_block("devZ-fake"))
        row = wsB.conn.execute("SELECT seq FROM applied_cursor WHERE dev='devZ'").fetchone()
        self.assertIsNone(row)

    def test_put_timeout_after_commit_detected_via_listing(self):
        flaky = FlakyBackend(self.remote)
        wsA = Workspace.create(self.root / "A", "devA", PW)
        self.ws_list.append(wsA)
        engA = SyncEngine(wsA, flaky, backoff_base=0.0)
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "x")

        self.assertFalse(engA.push())
        row = wsA.conn.execute("SELECT state, attempts FROM segments_local").fetchone()
        self.assertEqual((row["state"], row["attempts"]), ("failed", 1))
        self.assertEqual(flaky.seg_put_calls, 1)

        # Next push sees the segment already exists remotely and does NOT re-PUT it.
        self.assertTrue(engA.push())
        row = wsA.conn.execute("SELECT state FROM segments_local").fetchone()
        self.assertEqual(row["state"], "uploaded")
        self.assertEqual(flaky.seg_put_calls, 1)

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        self.assertEqual(len(wsB.list_blocks(doc)), 1)


class TestSnapshot(SyncBase):
    def test_snapshot_bootstrap_after_logs_gc_with_pending_local_ops(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "base")
        engA.push()

        wsB, engB = self.join_device("B", "devB")
        engB.pull()
        # B edits offline (unsealed local op, not known to A).
        wsB.update_block(b1, text="B offline edit")

        # A keeps working and takes a snapshot.
        wsA.add_block(doc, "A second")
        engA.push()
        snap = engA.snapshot()
        self.assertTrue(snap.endswith(".snap.enc"))
        self.assertIn("devA", snap)

        # Simulate GC: all log segments disappear from remote.
        for o in self.remote.list(f"ws/{wsA.ws_id}/logs/"):
            self.remote.delete(o.name)
        self.assertEqual(self.remote.list(f"ws/{wsA.ws_id}/logs/"), [])

        # B still has its offline edit; it must adopt the snapshot and replay its own op.
        res = engB.pull()
        self.assertEqual(res["snapshot_adopted"], snap)
        self.assertEqual(wsB.get_block(b1)["content"]["text"], "B offline edit")
        self.assertEqual(len(wsB.list_blocks(doc)), 2)

        # B pushes its replayed op; A and a brand-new device C must converge on it.
        engB.push()

        wsC, engC = self.join_device("C", "devC")
        engC.pull()
        self.assertEqual(wsC.get_block(b1)["content"]["text"], "B offline edit")
        self.assertEqual(len(wsC.list_blocks(doc)), 2)

        engA.pull()
        self.assertEqual(wsA.get_block(b1)["content"]["text"], "B offline edit")
        self.assertEqual(len(wsA.list_blocks(doc)), 2)
        self.assertEqual(wsA.get_state("adopted_snapshot"), None)
        self.assertEqual(wsC.get_state("adopted_snapshot"), snap)


class TestSnapshotCausality(SyncBase):
    def test_edit_after_snapshot_adopt_is_causal_no_conflict_copy(self):
        wsA, engA = self.new_device("A", "devA")
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "base")
        engA.push()
        snap = engA.snapshot()

        wsB, engB = self.join_device("B", "devB")
        res = engB.pull()
        self.assertEqual(res["snapshot_adopted"], snap)
        # B edits a block that came from the snapshot: must be causally after A's ops.
        wsB.update_block(b1, text="B edit after snapshot")
        engB.push()
        engA.pull()

        self.assertEqual(wsA.get_block(b1)["content"]["text"], "B edit after snapshot")
        blocks = wsA.list_blocks(doc)
        self.assertEqual(len(blocks), 1)
        self.assertNotIn("conflict_copy_of", blocks[0]["props"])
        self.assertEqual(len(wsB.list_blocks(doc)), 1)


class TestManualTimePull(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.backend = LocalDirBackend(self.root / "remote")
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def test_pull_by_time_window_then_full_incremental(self):
        wsA = Workspace.create(self.root / "A", "devA", PW)
        self.ws_list.append(wsA)
        engA = SyncEngine(wsA, self.backend, backoff_base=0.0)
        doc = wsA.create_doc("T")
        wsA.add_block(doc, "old")
        engA.push()

        time.sleep(0.02)
        t_split = int(time.time() * 1000)
        wsA.add_block(doc, "new")
        engA.push()

        # Time pull "since t_split": only the new block op is merged.
        wsB = Workspace.join(self.root / "B", self.backend, "devB", PW)
        self.ws_list.append(wsB)
        engB = SyncEngine(wsB, self.backend, backoff_base=0.0)
        r = engB.pull(since_ms=t_split)
        self.assertTrue(r["time_window"])
        self.assertEqual(r["ops_applied"], 1)
        self.assertEqual([b["content"]["text"] for b in wsB.list_blocks(doc)], ["new"])
        # Time-window pull must not move the incremental cursor.
        self.assertEqual(engB._cursor("devA"), 0)
        self.assertIsNone(wsB.get_block(doc))

        # A full incremental pull afterwards applies the skipped older ops too.
        r2 = engB.pull()
        self.assertFalse(r2.get("time_window", False))
        self.assertEqual([b["content"]["text"] for b in wsB.list_blocks(doc)], ["old", "new"])
        self.assertIsNotNone(wsB.get_block(doc))
        self.assertGreater(engB._cursor("devA"), 0)
        self.assertEqual(len(wsB.list_blocks(doc)), 2)

        # Time pull "until t_split-1" only yields ops older than the split.
        wsC = Workspace.join(self.root / "C", self.backend, "devC", PW)
        self.ws_list.append(wsC)
        engC = SyncEngine(wsC, self.backend, backoff_base=0.0)
        r3 = engC.pull(until_ms=t_split - 1)
        self.assertTrue(r3["time_window"])
        self.assertEqual([b["content"]["text"] for b in wsC.list_blocks(doc)], ["old"])
        self.assertIsNotNone(wsC.get_block(doc))


class TestCompaction(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.backend = LocalDirBackend(self.root / "remote")
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def _remote_logs(self, ws):
        return sorted(o.name for o in self.backend.list(f"ws/{ws.ws_id}/logs/"))

    def _remote_snapshots(self, ws):
        return sorted(o.name for o in self.backend.list(f"ws/{ws.ws_id}/snapshots/"))

    def test_auto_compact_creates_snapshot_and_gc_old_logs(self):
        wsA = Workspace.create(self.root / "A", "devA", PW)
        self.ws_list.append(wsA)
        engA = SyncEngine(wsA, self.backend, backoff_base=0.0,
                          compact_after_segments=2, compact_retain_hours=0.0,
                          compact_keep_segments=1)
        doc = wsA.create_doc("D")
        wsA.add_block(doc, "1")
        engA.push()
        self.assertEqual(len(self._remote_logs(wsA)), 1)
        self.assertEqual(self._remote_snapshots(wsA), [])

        wsA.add_block(doc, "2")
        engA.push()
        # 2 uploaded segments since baseline -> snapshot + GC keeps only newest segment.
        self.assertEqual(len(self._remote_snapshots(wsA)), 1)
        self.assertEqual(len(self._remote_logs(wsA)), 1)
        self.assertIsNotNone(engA.last_compact_info)
        self.assertGreaterEqual(engA.last_compact_info["deleted_segments"], 1)

        wsA.add_block(doc, "3")
        engA.push()
        self.assertEqual(len(self._remote_logs(wsA)), 2)  # no new compaction yet (threshold 2)

        # New device: adopt snapshot then pull the remaining tail segment.
        wsB = Workspace.join(self.root / "B", self.backend, "devB", PW)
        self.ws_list.append(wsB)
        engB = SyncEngine(wsB, self.backend, backoff_base=0.0)
        res = engB.pull()
        self.assertIsNotNone(res["snapshot_adopted"])
        self.assertEqual([b["content"]["text"] for b in wsB.list_blocks(doc)], ["1", "2", "3"])
        self.assertEqual(len(wsB.list_blocks(doc)), 3)


class TestConflictResolution(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ws_list = []

    def tearDown(self):
        for ws in self.ws_list:
            try:
                ws.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def _make_conflict(self, base):
        backend = LocalDirBackend(base / "remote")
        wsA = Workspace.create(base / "A", "devA", PW)
        self.ws_list.append(wsA)
        engA = SyncEngine(wsA, backend, backoff_base=0.0)
        doc = wsA.create_doc("D")
        b1 = wsA.add_block(doc, "base")
        engA.push()
        wsB = Workspace.join(base / "B", backend, "devB", PW)
        self.ws_list.append(wsB)
        engB = SyncEngine(wsB, backend, backoff_base=0.0)
        engB.pull()
        wsA.update_block(b1, text="from A")
        wsB.update_block(b1, text="from B")
        for _ in range(4):
            engA.push()
            engB.push()
            engA.pull()
            engB.pull()
        copies = [b for b in wsA.list_blocks(doc) if b["props"].get("conflict_copy_of") == b1]
        self.assertEqual(len(copies), 1)
        return backend, wsA, engA, wsB, engB, doc, b1, copies[0]["id"]

    def test_resolve_actions_and_sync(self):
        for action in ("keep_original", "use_copy", "keep_both", "merge"):
            with self.subTest(action=action):
                base = self.root / action
                base.mkdir()
                backend, wsA, engA, wsB, engB, doc, b1, copy_id = self._make_conflict(base)
                orig_before = wsA.get_block(b1)["content"]["text"]
                copy_before = wsA.get_block(copy_id)["content"]["text"]
                self.assertEqual({orig_before, copy_before}, {"from A", "from B"})

                if action == "merge":
                    res = wsA.resolve_conflict(copy_id, "merge", "merged-text")
                else:
                    res = wsA.resolve_conflict(copy_id, action)
                self.assertEqual(res["original_id"], b1)

                orig_after = wsA.get_block(b1)
                copy_after = wsA.get_block(copy_id)
                if action == "keep_original":
                    self.assertEqual(orig_after["content"]["text"], orig_before)
                    self.assertTrue(copy_after["deleted"])
                elif action == "use_copy":
                    self.assertEqual(orig_after["content"]["text"], copy_before)
                    self.assertTrue(copy_after["deleted"])
                elif action == "keep_both":
                    self.assertEqual(orig_after["content"]["text"], orig_before)
                    self.assertFalse(copy_after["deleted"])
                    self.assertNotIn("conflict_copy_of", copy_after["props"])
                    self.assertEqual(len(wsA.list_blocks(doc)), 2)
                elif action == "merge":
                    self.assertEqual(orig_after["content"]["text"], "merged-text")
                    self.assertTrue(copy_after["deleted"])

                for _ in range(3):
                    engA.push()
                    engB.push()
                    engA.pull()
                    engB.pull()
                b_orig = wsB.get_block(b1)
                b_copy = wsB.get_block(copy_id)
                self.assertEqual(b_orig["content"]["text"], orig_after["content"]["text"])
                self.assertEqual(b_copy["deleted"], copy_after["deleted"])
                if action == "keep_both":
                    self.assertNotIn("conflict_copy_of", b_copy["props"])
                    self.assertEqual(len(wsB.list_blocks(doc)), 2)

    def test_invalid_resolution_errors(self):
        base = self.root / "invalid"
        base.mkdir()
        backend, wsA, engA, wsB, engB, doc, b1, copy_id = self._make_conflict(base)
        with self.assertRaises(KeyError):
            wsA.resolve_conflict("no-such-block", "keep_original")
        with self.assertRaises(ValueError):
            wsA.resolve_conflict(b1, "keep_original")  # not a conflict copy
        with self.assertRaises(ValueError):
            wsA.resolve_conflict(copy_id, "bogus")
        wsA.resolve_conflict(copy_id, "keep_original")
        with self.assertRaises(ValueError):
            wsA.resolve_conflict(copy_id, "keep_original")  # already resolved


if __name__ == "__main__":
    unittest.main()
