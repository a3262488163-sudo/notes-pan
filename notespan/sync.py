"""Sync engine: seal -> push (append-only segments) -> pull (cursor replay).

Remote layout (under one workspace namespace):
    meta/key.enc                                   wrapped workspace key
    ws/<ws_id>/logs/<dev>/<from>-<to>-<hash>.pack.enc
    ws/<ws_id>/snapshots/<ms>-<cnt>-<dev>-<hash>.snap.enc
"""
import hashlib
import json
import re
import time
from collections import defaultdict
from pathlib import Path

from .backend import AuthExpiredError, IntegrityError
from .crypto import decrypt_blob, encrypt_blob
from . import pm as pm_mod
from . import userdb as userdb_mod
from .hlc import hlc_key
from .pack import (
    SEG_RE,
    SNAP_RE,
    decode_segment,
    decode_snapshot,
    encode_segment,
    encode_snapshot,
)
from .workspace import Workspace, normalize_block, row_to_block, utcnow


class ChainError(IntegrityError):
    """Segment chain / sequence continuity check failed."""


class SyncEngine:
    def __init__(self, ws, backend, max_ops_per_segment=200,
                 max_bytes_per_segment=512 * 1024, backoff_base=1.0,
                 max_backoff=600.0, key_name="meta/key.enc",
                 compact_after_segments=20, compact_retain_hours=24.0,
                 compact_keep_segments=2):
        self.ws = ws
        self.backend = backend
        self.max_ops_per_segment = max_ops_per_segment
        self.max_bytes_per_segment = max_bytes_per_segment
        self.backoff_base = backoff_base
        self.max_backoff = max_backoff
        self.key_name = key_name
        self.prefix = f"ws/{ws.ws_id}"
        # Log compaction: after this many new uploaded segments, write a snapshot
        # and delete old remote log segments covered by the snapshot (keeping a
        # time-based grace window + newest K segments per device).
        self.compact_after_segments = compact_after_segments
        self.compact_retain_hours = compact_retain_hours
        self.compact_keep_segments = compact_keep_segments
        self.last_compact_info = None
        self._last_snapshot_obj = None
        # Pull / restore progress reporting (set by the app to update /api/state).
        self.progress_cb = None
        self._prog = None

    # ---------------- progress reporting ----------------

    def _progress_begin(self, op, title, steps):
        now = time.time()
        self._prog = {
            "op": op,
            "title": title,
            "steps": [{"key": k, "label": label, "state": "pending"} for k, label in steps],
            "message": "",
            "item": "",
            "current": 0,
            "total": 0,
            "done": 0,
            "bytes_done": 0,
            "bytes_total": 0,
            "bytes_current": 0,
            "bytes_current_total": 0,
            "percent": None,
            "active": True,
            "started_at": now,
            "updated_at": now,
        }
        self._emit_progress()

    def _emit_progress(self):
        cb = self.progress_cb
        if cb is not None and self._prog is not None:
            try:
                cb(dict(self._prog, steps=[dict(s) for s in self._prog["steps"]]))
            except Exception:
                pass

    def _recompute_percent(self):
        p = self._prog
        if p is None:
            return
        total = int(p.get("total") or 0)
        if total <= 0:
            p["percent"] = None
            return
        done = int(p.get("done") or 0)
        frac = 0.0
        cur_total = p.get("bytes_current_total") or 0
        cur = p.get("bytes_current") or 0
        if cur_total and 0 < cur < cur_total:
            frac = cur / cur_total
        p["percent"] = max(0.0, min(100.0, round((done + frac) / total * 100.0, 1)))

    def _progress_update(self, **kw):
        if self._prog is None:
            return
        self._prog.update(kw)
        self._recompute_percent()
        self._prog["updated_at"] = time.time()
        self._emit_progress()

    def _progress_step(self, key, state):
        if self._prog is None:
            return
        for s in self._prog["steps"]:
            if s["key"] == key:
                s["state"] = state
                break
        self._prog["updated_at"] = time.time()
        self._emit_progress()

    def _finish_progress(self):
        if self._prog is None:
            return
        self._prog["active"] = False
        self._prog["percent"] = 100.0
        self._prog["updated_at"] = time.time()
        self._emit_progress()

    def _dl_progress_cb(self):
        """Per-chunk download progress callback for streaming backends."""
        if self._prog is None:
            return None

        def cb(loaded, total=None):
            if self._prog is None:
                return
            self._prog["bytes_current"] = int(loaded or 0)
            if total:
                self._prog["bytes_current_total"] = int(total)
            self._recompute_percent()
            self._prog["updated_at"] = time.time()
            self._emit_progress()

        return cb

    def _backend_get(self, name, progress=None):
        if progress is not None and getattr(self.backend, "supports_get_progress", False):
            return self.backend.get(name, progress=progress)
        return self.backend.get(name)

    # ---------------- remote key ----------------

    def _ensure_remote_key(self):
        try:
            existing = self.backend.get(self.key_name)
        except FileNotFoundError:
            self.backend.put(self.key_name, (self.ws.path / "key.enc").read_bytes())
            return
        # Never sync into a remote that belongs to a different workspace.
        try:
            ws_id = json.loads(existing.decode("utf-8")).get("ws_id")
        except Exception:
            ws_id = None
        if ws_id and ws_id != self.ws.ws_id:
            raise IntegrityError(
                f"remote workspace mismatch: remote ws_id={ws_id}, local ws_id={self.ws.ws_id}"
            )

    # ---------------- seal ----------------

    def seal(self):
        ws = self.ws
        conn = ws.conn
        rows = conn.execute(
            "SELECT * FROM ops_local WHERE sealed_in IS NULL ORDER BY seq ASC"
        ).fetchall()
        if not rows:
            return None
        chosen, size = [], 0
        for r in rows:
            chosen.append(r)
            size += len(r["payload"].encode("utf-8"))
            if len(chosen) >= self.max_ops_per_segment or size >= self.max_bytes_per_segment:
                break
        from_seq, to_seq = chosen[0]["seq"], chosen[-1]["seq"]
        if to_seq - from_seq + 1 != len(chosen):
            raise RuntimeError("ops_local has a gap in unsealed ops")

        last = conn.execute(
            "SELECT sha256 FROM segments_local WHERE dev=? ORDER BY to_seq DESC LIMIT 1",
            (ws.dev_id,),
        ).fetchone()
        prev_hash = last["sha256"] if last else ""

        ops = []
        for r in chosen:
            ops.append({
                "dev": ws.dev_id,
                "seq": r["seq"],
                "hlc": r["hlc"],
                "kind": r["kind"],
                "block": json.loads(r["payload"]),
                "deps": json.loads(r["deps"] or "{}"),
            })
        header = {
            "v": 1, "ws_id": ws.ws_id, "dev": ws.dev_id,
            "from_seq": from_seq, "to_seq": to_seq,
            "count": len(ops), "prev_hash": prev_hash,
        }
        blob, digest = encode_segment(ws.key, header, ops)
        name = f"{from_seq:08d}-{to_seq:08d}-{digest[:16]}.pack.enc"
        seg_dir = ws.path / "segments" / ws.dev_id
        seg_dir.mkdir(parents=True, exist_ok=True)
        seg_path = seg_dir / name
        seg_path.write_bytes(blob)
        with conn:
            conn.execute(
                "INSERT INTO segments_local(dev,from_seq,to_seq,sha256,local_path,remote_name,state) "
                "VALUES(?,?,?,?,?,?, 'sealed')",
                (ws.dev_id, from_seq, to_seq, digest, str(seg_path), name),
            )
            conn.executemany(
                "UPDATE ops_local SET sealed_in=? WHERE seq=?",
                [(name, r["seq"]) for r in chosen],
            )
            conn.execute(
                "INSERT INTO applied_cursor(dev,seq) VALUES(?,?) "
                "ON CONFLICT(dev) DO UPDATE SET seq=MAX(seq, excluded.seq)",
                (ws.dev_id, to_seq),
            )
        return name

    # ---------------- push ----------------

    def push(self, force_retry=False):
        ws = self.ws
        conn = ws.conn
        self._ensure_remote_key()
        self.seal()

        log_prefix = f"{self.prefix}/logs/{ws.dev_id}/"
        rows = conn.execute(
            "SELECT * FROM segments_local WHERE dev=? ORDER BY from_seq ASC", (ws.dev_id,)
        ).fetchall()
        any_uploaded = False
        for r in rows:
            if r["state"] == "uploaded":
                continue
            now = time.time()
            if not force_retry and r["next_retry_at"] > now:
                break  # keep chain order: never upload a later segment before an earlier one
            remote_names = {o.name.rsplit("/", 1)[-1] for o in self.backend.list(log_prefix)}
            if r["remote_name"] in remote_names:
                # Server may already have it (e.g. PUT timed out after commit).
                with conn:
                    conn.execute(
                        "UPDATE segments_local SET state='uploaded', uploaded_at=? WHERE id=?",
                        (now, r["id"]),
                    )
                any_uploaded = True
                continue
            data = Path(r["local_path"]).read_bytes()
            try:
                self.backend.put(log_prefix + r["remote_name"], data)
            except AuthExpiredError:
                raise
            except Exception:
                attempts = r["attempts"] + 1
                delay = min(self.backoff_base * (2 ** (attempts - 1)), self.max_backoff)
                with conn:
                    conn.execute(
                        "UPDATE segments_local SET state='failed', attempts=?, next_retry_at=? WHERE id=?",
                        (attempts, time.time() + delay, r["id"]),
                    )
                break
            with conn:
                conn.execute(
                    "UPDATE segments_local SET state='uploaded', attempts=attempts+1, uploaded_at=? WHERE id=?",
                    (time.time(), r["id"]),
                )
            any_uploaded = True
        try:
            self._push_relations()
        except Exception:
            pass
        try:
            self._maybe_compact()
        except Exception:
            # Compaction is best-effort: uploads already succeeded and local data is safe.
            pass
        return any_uploaded

    # ---------------- relation tables sync (notebooks / memberships) ----------------

    REL_AAD = b"notespan-relations"

    def _push_relations(self) -> bool:
        ws = self.ws
        if (not ws.relations_dirty() and not ws.catalog_dirty()
                and not pm_mod.pm_dirty(ws) and not userdb_mod.dirty(ws)):
            return False
        payload = ws.export_relations()
        catalog = ws.export_catalog()
        body = {
            "v": 1, "ws_id": ws.ws_id, "dev": ws.dev_id,
            "ts": time.time(),
            "notebooks": payload["notebooks"],
            "doc_notebooks": payload["doc_notebooks"],
            "doc_catalog": catalog,
            "pm": pm_mod.export_all(ws),
            "custom_tables": userdb_mod.export_all(ws),
        }
        blob = encrypt_blob(
            ws.key,
            json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            self.REL_AAD,
        )
        self.backend.put(f"{self.prefix}/relations/{ws.dev_id}.json.enc", blob)
        ws.mark_relations_synced()
        ws.mark_catalog_synced()
        pm_mod.mark_pm_synced(ws)
        userdb_mod.mark_synced(ws)
        return True

    def _pull_relations(self) -> bool:
        ws = self.ws
        try:
            objs = self.backend.list(f"{self.prefix}/relations/")
        except Exception:
            return False
        changed = False
        own_name = f"{ws.dev_id}.json.enc"
        for o in objs:
            if not o.name.endswith(".json.enc"):
                continue
            if o.name.rsplit("/", 1)[-1] == own_name:
                continue
            try:
                blob = self.backend.get(o.name)
                plain = decrypt_blob(ws.key, blob, self.REL_AAD)
                obj = json.loads(plain.decode("utf-8"))
            except Exception:
                continue
            if obj.get("ws_id") != ws.ws_id:
                continue
            if ws.merge_relations(obj.get("notebooks") or [], obj.get("doc_notebooks") or []):
                changed = True
            if ws.merge_catalog(obj.get("doc_catalog") or []):
                changed = True
            if pm_mod.merge_all(ws, obj.get("pm") or {}):
                changed = True
            if userdb_mod.merge_all(ws, obj.get("custom_tables") or []):
                changed = True
        return changed

    def pull_metadata(self) -> bool:
        """Cheap metadata-only sync (notebooks / memberships / document catalog)."""
        return self._pull_relations()

    # ---------------- pull ----------------

    def pull(self, since_ms=None, until_ms=None):
        """Incremental pull by cursor (default), or a manual time-window pull.

        since_ms/until_ms (epoch milliseconds) switch to time-window mode:
        only ops whose HLC wall-clock time falls in [since_ms, until_ms] are
        merged. Time-window pull does not advance applied_cursor / last_hash,
        so a later incremental pull still replays the full chain safely.
        """
        if since_ms is not None or until_ms is not None:
            return self._pull_time_window(since_ms, until_ms)

        ws = self.ws
        conn = ws.conn
        self._progress_begin("pull", "正在增量拉取…", [
            ("snapshot", "检查/采用快照"),
            ("list", "列出远端日志段"),
            ("download", "下载并合并日志段"),
        ])
        try:
            self._progress_step("snapshot", "active")
            self._progress_update(message="正在检查远端快照…")
            snap_adopted = self._maybe_adopt_snapshot()
            self._progress_step("snapshot", "done")
            self._progress_step("list", "active")
            self._progress_update(message="正在列出远端日志段…", item="",
                                  bytes_current=0, bytes_current_total=0)
            segs_by_dev = self._remote_segments()
            self._progress_step("list", "done")

            # Pre-compute the contiguous segment chain to fetch so the progress
            # bar has a known total.
            plan = []
            for dev in sorted(segs_by_dev):
                if dev == ws.dev_id:
                    continue
                segs = sorted(segs_by_dev[dev], key=lambda s: s["from_seq"])
                cursor = self._cursor(dev)
                while True:
                    cands = [s for s in segs if s["from_seq"] == cursor + 1]
                    if not cands:
                        break
                    s = cands[0]
                    plan.append((dev, s))
                    cursor = s["to_seq"]

            snap_bytes = int(getattr(self, "_last_snapshot_bytes", 0) or 0) if snap_adopted else 0
            base_done = 1 if snap_adopted else 0
            total_units = len(plan) + base_done
            total_bytes = sum(int(s.get("size") or 0) for _, s in plan) + snap_bytes
            self._progress_update(
                total=total_units, done=base_done,
                bytes_total=total_bytes, bytes_done=snap_bytes,
                current=0, item="", bytes_current=0, bytes_current_total=0,
                message=(f"待拉取 {len(plan)} 个日志段" if plan else "没有新的日志段"),
            )
            self._progress_step("download", "active")

            applied_ops = 0
            evicted_skipped = 0
            done_units = base_done
            bytes_done = snap_bytes
            cursors = {dev: self._cursor(dev) for dev in segs_by_dev}
            for i, (dev, s) in enumerate(plan, start=1):
                self._progress_update(
                    current=i, item=s["name"],
                    message=f"下载日志段 {dev} {s['from_seq']}-{s['to_seq']}（{i}/{len(plan)}）",
                    bytes_current=0, bytes_current_total=int(s.get("size") or 0),
                )
                blob = self._backend_get(s["name"], progress=self._dl_progress_cb())
                digest = hashlib.sha256(blob).hexdigest()
                if digest[:16] != s["hash16"]:
                    raise IntegrityError(f"segment hash mismatch: {s['name']}")
                try:
                    header, ops = decode_segment(ws.key, blob)
                except Exception as e:
                    raise IntegrityError(f"segment decrypt/decode failed: {s['name']}: {e}") from e
                self._verify_segment(dev, cursors[dev], s, header, ops)
                evicted_skipped += self._apply_segment(dev, s, digest, header, ops)
                applied_ops += len(ops)
                cursors[dev] = s["to_seq"]
                done_units += 1
                bytes_done += len(blob)
                self._progress_update(
                    done=done_units, bytes_done=bytes_done,
                    bytes_current=0, bytes_current_total=0,
                    message=f"已合并 {dev} 段 {s['from_seq']}-{s['to_seq']}（{i}/{len(plan)}）",
                )
            self._progress_step("download", "done")
            rel_changed = self._pull_relations()
            self._progress_update(
                percent=100.0,
                message=(f"拉取完成：应用 {applied_ops} 条改动"
                         + (f"，{evicted_skipped} 条仅云端文档改动未合并（点击列表中的 ☁ 仅云端条目可恢复）"
                            if evicted_skipped else "")
                         + ("（已采用快照）" if snap_adopted else "")),
            )
            self._finish_progress()
            return {
                "snapshot_adopted": snap_adopted,
                "ops_applied": applied_ops,
                "evicted_skipped": evicted_skipped,
                "relations_changed": rel_changed,
            }
        finally:
            self._prog = None

    def sync(self):
        pushed = self.push()
        res = self.pull()
        res["pushed"] = pushed
        return res

    # ---------------- pull internals ----------------

    def _remote_segments(self):
        objs = self.backend.list(f"{self.prefix}/logs/")
        segs_by_dev = defaultdict(list)
        marker = f"{self.prefix}/logs/"
        for o in objs:
            if not o.name.startswith(marker):
                continue
            parts = o.name[len(marker):].split("/")
            if len(parts) != 2:
                continue
            dev, fname = parts
            m = SEG_RE.match(fname)
            if not m:
                continue
            segs_by_dev[dev].append({
                "name": o.name,
                "fname": fname,
                "from_seq": int(m.group(1)),
                "to_seq": int(m.group(2)),
                "hash16": m.group(3),
                "size": o.size,
                "fingerprint": o.fingerprint,
            })
        for dev in segs_by_dev:
            segs_by_dev[dev].sort(key=lambda x: x["from_seq"])
        return segs_by_dev

    # ---- segment time cache (used by time-window pull & compaction) ----

    def _seg_time_cache(self):
        raw = self.ws.get_state("segment_times", "{}")
        try:
            return json.loads(raw or "{}")
        except Exception:
            return {}

    def _save_seg_time_cache(self, cache):
        self.ws._set_state("segment_times", json.dumps(cache, separators=(",", ":")))
        self.ws.conn.commit()

    def _fetch_segment(self, s, progress=None):
        """Download + hash-verify + decrypt one remote segment. Returns (blob, digest, header, ops)."""
        ws = self.ws
        blob = self._backend_get(s["name"], progress=progress)
        digest = hashlib.sha256(blob).hexdigest()
        if digest[:16] != s["hash16"]:
            raise IntegrityError(f"segment hash mismatch: {s['name']}")
        try:
            header, ops = decode_segment(ws.key, blob)
        except Exception as e:
            raise IntegrityError(f"segment decrypt/decode failed: {s['name']}: {e}") from e
        return blob, digest, header, ops

    def _segment_time_range(self, s, cache, decoded=None):
        """Return (first_ms, last_ms) of a segment from cache or by decoding it."""
        if s["name"] in cache:
            return tuple(cache[s["name"]])
        if decoded is None:
            try:
                decoded = self._fetch_segment(s)
            except FileNotFoundError:
                return None
        _blob, _digest, _header, ops = decoded
        if not ops:
            rng = [0, 0]
        else:
            times = [hlc_key(op["hlc"])[0] for op in ops]
            rng = [min(times), max(times)]
        cache[s["name"]] = rng
        return tuple(rng)

    def _pull_time_window(self, since_ms=None, until_ms=None):
        """Manual time-based pull: apply only ops with HLC wall time in the window.

        Unlike incremental pull this does not adopt snapshots and does not move
        applied_cursor/last_hash (ops_seen still dedups already merged ops), so
        old remote segments that were compacted away simply cannot be read here.
        """
        ws = self.ws
        conn = ws.conn
        self._progress_begin("pull", "正在按时间拉取…", [
            ("list", "列出远端日志段"),
            ("inspect", "检查并按时间合并日志段"),
        ])
        try:
            self._progress_step("list", "active")
            self._progress_update(message="正在列出远端日志段…", item="",
                                  bytes_current=0, bytes_current_total=0)
            segs_by_dev = self._remote_segments()
            self._progress_step("list", "done")
            cache = self._seg_time_cache()
            cache_dirty = False
            applied_ops = 0
            evicted_skipped = 0
            inspected = 0
            candidates = []
            for dev in sorted(segs_by_dev):
                if dev == ws.dev_id:
                    continue
                cursor = self._cursor(dev)
                for s in segs_by_dev[dev]:
                    if s["to_seq"] <= cursor:
                        continue  # already applied by an earlier incremental pull
                    candidates.append((dev, s))
            done_units = 0
            bytes_done = 0
            self._progress_step("inspect", "active")
            self._progress_update(
                total=len(candidates), done=0,
                bytes_total=sum(int(s.get("size") or 0) for _, s in candidates),
                bytes_done=0, current=0, item="",
                message=(f"待检查 {len(candidates)} 个日志段" if candidates else "没有需要检查的日志段"),
            )
            for idx, (dev, s) in enumerate(candidates, start=1):
                self._progress_update(
                    current=idx, item=s["name"],
                    message=f"检查日志段 {dev} {s['from_seq']}-{s['to_seq']}（{idx}/{len(candidates)}）",
                    bytes_current=0, bytes_current_total=int(s.get("size") or 0),
                )
                rng = self._segment_time_range(s, cache)
                if rng is None:
                    cache_dirty = True
                    done_units += 1
                    self._progress_update(done=done_units, bytes_done=bytes_done,
                                          bytes_current=0, bytes_current_total=0)
                    continue
                if s["name"] not in cache:
                    cache[s["name"]] = list(rng)
                if s["name"] in cache and "blob" not in s:
                    cache_dirty = True
                first_ms, last_ms = rng
                if until_ms is not None and first_ms > until_ms:
                    done_units += 1
                    self._progress_update(done=done_units, bytes_done=bytes_done,
                                          bytes_current=0, bytes_current_total=0)
                    continue
                if since_ms is not None and last_ms < since_ms:
                    done_units += 1
                    self._progress_update(done=done_units, bytes_done=bytes_done,
                                          bytes_current=0, bytes_current_total=0)
                    continue
                blob, _digest, header, ops = self._fetch_segment(
                    s, progress=self._dl_progress_cb()
                )
                cache[s["name"]] = [first_ms, last_ms]
                inspected += 1
                bytes_done += len(blob)
                self._verify_segment_meta(dev, s, header, ops)
                chosen = []
                for op in ops:
                    t = hlc_key(op["hlc"])[0]
                    if since_ms is not None and t < since_ms:
                        continue
                    if until_ms is not None and t > until_ms:
                        continue
                    chosen.append(op)
                if chosen:
                    try:
                        for op in chosen:
                            key = (op["dev"], int(op["seq"]))
                            seen = conn.execute(
                                "SELECT 1 FROM ops_seen WHERE dev=? AND seq=?", key
                            ).fetchone()
                            if seen:
                                continue
                            conn.execute(
                                "INSERT INTO ops_seen(dev,seq,hlc) VALUES(?,?,?)",
                                (op["dev"], int(op["seq"]), op["hlc"]),
                            )
                            res = ws._merge_op(conn, op)
                            if isinstance(res, dict) and res.get("action") == "evicted_skipped":
                                evicted_skipped += 1
                            ws.hlc.observe(op["hlc"])
                            applied_ops += 1
                        ws._persist_hlc(conn)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                done_units += 1
                self._progress_update(
                    done=done_units, bytes_done=bytes_done,
                    bytes_current=0, bytes_current_total=0,
                    message=f"已处理 {dev} 段 {s['from_seq']}-{s['to_seq']}（{idx}/{len(candidates)}）",
                )
            self._progress_step("inspect", "done")
            if cache_dirty or cache:
                self._save_seg_time_cache(cache)
            self._progress_update(message=f"按时间拉取完成：应用 {applied_ops} 条改动")
            self._finish_progress()
            return {
                "snapshot_adopted": None,
                "ops_applied": applied_ops,
                "evicted_skipped": evicted_skipped,
                "time_window": True,
                "since_ms": since_ms,
                "until_ms": until_ms,
                "segments_inspected": inspected,
            }
        finally:
            self._prog = None

    def _cursor(self, dev: str) -> int:
        row = self.ws.conn.execute(
            "SELECT seq FROM applied_cursor WHERE dev=?", (dev,)
        ).fetchone()
        return row["seq"] if row else 0

    def _verify_segment_meta(self, dev, s, header, ops):
        """Checks not depending on local cursor/chain position."""
        ws = self.ws
        if header.get("ws_id") != ws.ws_id:
            raise IntegrityError("segment ws_id mismatch")
        if header.get("dev") != dev:
            raise IntegrityError("segment dev mismatch")
        if header.get("from_seq") != s["from_seq"] or header.get("to_seq") != s["to_seq"]:
            raise ChainError("segment filename/header range mismatch")
        if header.get("count") != len(ops):
            raise IntegrityError("segment op count mismatch")
        if not ops:
            raise IntegrityError("empty segment")
        for i, op in enumerate(ops):
            if op.get("dev") != dev or int(op.get("seq", -1)) != s["from_seq"] + i:
                raise ChainError("op seq/dev not contiguous inside segment")
        if int(ops[-1]["seq"]) != s["to_seq"]:
            raise ChainError("segment to_seq mismatch")

    def _verify_segment(self, dev, cursor, s, header, ops):
        ws = self.ws
        self._verify_segment_meta(dev, s, header, ops)
        if s["from_seq"] != cursor + 1:
            raise ChainError("segment is not contiguous with applied cursor")
        expected_prev = ws.get_state(f"last_hash:{dev}", "")
        if header.get("prev_hash") != expected_prev:
            raise ChainError(f"prev_hash chain broken for {dev} seq {s['from_seq']}")

    def _apply_segment(self, dev, s, digest, header, ops):
        ws = self.ws
        conn = ws.conn
        evicted_skipped = 0
        try:
            for op in ops:
                key = (op["dev"], int(op["seq"]))
                seen = conn.execute(
                    "SELECT 1 FROM ops_seen WHERE dev=? AND seq=?", key
                ).fetchone()
                if seen:
                    continue
                conn.execute(
                    "INSERT INTO ops_seen(dev,seq,hlc) VALUES(?,?,?)",
                    (op["dev"], int(op["seq"]), op["hlc"]),
                )
                res = ws._merge_op(conn, op)
                if isinstance(res, dict) and res.get("action") == "evicted_skipped":
                    evicted_skipped += 1
                ws.hlc.observe(op["hlc"])
            conn.execute(
                "INSERT INTO applied_cursor(dev,seq) VALUES(?,?) "
                "ON CONFLICT(dev) DO UPDATE SET seq=excluded.seq",
                (dev, s["to_seq"]),
            )
            ws._set_state(f"last_hash:{dev}", digest)
            conn.execute(
                "INSERT INTO remote_segments(dev,from_seq,to_seq,remote_name,size,fingerprint,fetched) "
                "VALUES(?,?,?,?,?,?,1) "
                "ON CONFLICT(dev,from_seq) DO UPDATE SET fetched=1, fingerprint=excluded.fingerprint, size=excluded.size",
                (dev, s["from_seq"], s["to_seq"], s["name"], s["size"], s["fingerprint"]),
            )
            ws._persist_hlc(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return evicted_skipped

    # ---------------- snapshots ----------------

    def snapshot(self, _from_compact=False, _included_override=None):
        ws = self.ws
        conn = ws.conn
        if not _from_compact:
            self.push()
            self.seal()

        cursors = ws.cursors()
        last_seg = conn.execute(
            "SELECT to_seq, sha256 FROM segments_local WHERE dev=? ORDER BY to_seq DESC LIMIT 1",
            (ws.dev_id,),
        ).fetchone()
        if last_seg:
            cursors[ws.dev_id] = max(cursors.get(ws.dev_id, 0), last_seg["to_seq"])
        elif ws.dev_id in cursors and cursors[ws.dev_id] == 0:
            del cursors[ws.dev_id]

        last_hash = {}
        for dev in cursors:
            if dev == ws.dev_id and last_seg:
                last_hash[dev] = last_seg["sha256"]
            else:
                h = ws.get_state(f"last_hash:{dev}")
                if h:
                    last_hash[dev] = h

        blocks = []
        for r in conn.execute("SELECT * FROM blocks ORDER BY id"):
            blocks.append(self._snapshot_block(r))
        # Evicted (local-only deleted) documents are not stored locally, but a
        # snapshot must still contain them; reconstruct them from the cloud state.
        evicted = ws.list_evicted_docs()
        if evicted:
            rtemp = self._build_remote_temp()
            try:
                for ed in evicted:
                    rows = rtemp.conn.execute(
                        "SELECT * FROM blocks WHERE doc_id=? ORDER BY id", (ed["doc_id"],)
                    ).fetchall()
                    for r in rows:
                        blocks.append(self._snapshot_block(r))
            finally:
                rtemp.close()

        rels = ws.export_relations()
        catalog = ws.export_catalog()
        obj = {
            "v": 1,
            "ws_id": ws.ws_id,
            "created_by": ws.dev_id,
            "created_at": utcnow(),
            "included": cursors,
            "last_hash": last_hash,
            "hlc_max": f"{ws.hlc.wall}:{ws.hlc.counter}:{ws.dev_id}",
            "blocks": blocks,
            "notebooks": rels["notebooks"],
            "doc_notebooks": rels["doc_notebooks"],
            "doc_catalog": catalog,
            "pm": pm_mod.export_all(ws),
            "custom_tables": userdb_mod.export_all(ws),
        }
        blob, digest = encode_snapshot(ws.key, obj)
        created_ms = int(time.time() * 1000)
        name = f"{created_ms:013d}-{ws.hlc.counter:05d}-{ws.dev_id}-{digest[:16]}.snap.enc"
        self.backend.put(f"{self.prefix}/snapshots/{name}", blob)
        ws._set_state("last_snapshot_uploaded", name)
        ws._set_state("segments_at_last_snapshot", str(cursors.get(ws.dev_id, 0)))
        self._last_snapshot_obj = obj
        conn.commit()
        return name

    # ---------------- compaction / log GC ----------------

    def _maybe_compact(self):
        """Create a snapshot + GC old remote log segments once enough new segments
        have accumulated. Safe no-op when compaction is disabled/not reached."""
        ws = self.ws
        conn = ws.conn
        if not self.compact_after_segments or self.compact_after_segments <= 0:
            return None
        baseline_row = conn.execute(
            "SELECT COUNT(*) AS c FROM segments_local WHERE dev=? AND state='uploaded' AND to_seq > ?",
            (ws.dev_id, int(ws.get_state("segments_at_last_snapshot", "0") or 0)),
        ).fetchone()
        new_count = baseline_row["c"] if baseline_row else 0
        if new_count < self.compact_after_segments:
            return None
        # All uploaded segments are sealed; snapshot current state without re-pushing.
        name = self.snapshot(_from_compact=True)
        deleted = self._gc_old_segments(self._last_snapshot_obj)
        self.last_compact_info = {"snapshot": name, "deleted_segments": deleted}
        return self.last_compact_info

    def _gc_old_segments(self, snap_obj):
        ws = self.ws
        if not snap_obj:
            return 0
        included = {k: int(v) for k, v in (snap_obj.get("included") or {}).items()}
        segs_by_dev = self._remote_segments()
        cache = self._seg_time_cache()
        changed_cache = False
        deleted = 0
        now_ms = int(time.time() * 1000)
        retain_ms = int(self.compact_retain_hours * 3600 * 1000)
        keep = max(0, int(self.compact_keep_segments or 0))
        for dev, segs in segs_by_dev.items():
            covered = [s for s in segs if s["to_seq"] <= included.get(dev, 0)]
            covered.sort(key=lambda s: s["to_seq"], reverse=True)
            for s in covered[keep:]:
                rng = self._segment_time_range(s, cache)
                if rng is None:
                    continue
                if s["name"] not in cache:
                    cache[s["name"]] = list(rng)
                changed_cache = True
                last_ms = rng[1]
                if now_ms - last_ms < retain_ms:
                    continue  # still inside retention grace window
                try:
                    self.backend.delete(s["name"])
                    deleted += 1
                except Exception:
                    pass
        if cache:
            self._save_seg_time_cache(cache)
        return deleted

    def _maybe_adopt_snapshot(self):
        ws = self.ws
        conn = ws.conn
        self._last_snapshot_bytes = 0
        self._progress_update(message="正在读取远端快照列表…", item="",
                              bytes_current=0, bytes_current_total=0)
        objs = self.backend.list(f"{self.prefix}/snapshots/")
        if not objs:
            return None
        cands = []
        for o in objs:
            fname = o.name.rsplit("/", 1)[-1]
            m = SNAP_RE.match(fname)
            if m:
                cands.append((fname, o, m.group(4)))
        cands.sort(key=lambda x: x[0], reverse=True)

        local_cursors = ws.cursors()
        for fname, o, hash16 in cands:
            self._progress_update(
                message=f"下载快照 {fname}", item=fname,
                total=1, done=0, bytes_current=0,
                bytes_current_total=int(getattr(o, "size", 0) or 0),
            )
            blob = self._backend_get(o.name, progress=self._dl_progress_cb())
            digest = hashlib.sha256(blob).hexdigest()
            if digest[:16] != hash16:
                continue
            try:
                obj = decode_snapshot(ws.key, blob)
            except Exception:
                continue
            if obj.get("ws_id") != ws.ws_id:
                continue
            included = {k: int(v) for k, v in (obj.get("included") or {}).items()}
            devs = set(included) | set(local_cursors)
            if any(included.get(d, 0) < local_cursors.get(d, 0) for d in devs):
                continue  # snapshot is behind what we already applied
            better = any(included.get(d, 0) > local_cursors.get(d, 0) for d in devs)
            if local_cursors and not better:
                continue
            if not local_cursors and not included:
                continue
            self._adopt_snapshot(fname, obj, included)
            self._last_snapshot_bytes = len(blob)
            self._progress_update(
                done=1, total=1, bytes_done=len(blob),
                bytes_current=0, bytes_current_total=0,
                message=f"已采用快照 {fname}",
            )
            return fname
        return None

    @staticmethod
    def _snapshot_block(r):
        b = row_to_block(r)
        b["hlc"] = r["hlc"]
        b["src_dev"] = r["src_dev"]
        b["src_seq"] = r["src_seq"]
        b["src_deps"] = json.loads(r["src_deps"] or "{}")
        return b

    def _adopt_snapshot(self, fname, obj, included):
        ws = self.ws
        conn = ws.conn
        try:
            conn.execute("DELETE FROM search_fts")
            conn.execute("DELETE FROM search_meta")
            conn.execute("DELETE FROM element_occurrences")
            conn.execute("DELETE FROM elements")
            conn.execute("DELETE FROM blocks")
            evicted = set(ws.evicted_doc_ids())
            for b in obj.get("blocks", []):
                doc_id = b.get("doc_id")
                if doc_id in evicted:
                    # Do not resurrect locally released documents; refresh metadata.
                    wall = hlc_key(b["hlc"])[0] if b.get("hlc") else 0
                    conn.execute(
                        "UPDATE evicted_docs SET updated_ms=MAX(updated_ms, ?) WHERE doc_id=?",
                        (wall, doc_id),
                    )
                    if b.get("id") == doc_id and b.get("type") == "doc":
                        title = str((b.get("content") or {}).get("title", "") or "")
                        conn.execute(
                            "UPDATE evicted_docs SET title=?, order_key=?, remote_deleted=? "
                            "WHERE doc_id=?",
                            (title, b.get("order_key") or "", 1 if b.get("deleted") else 0, doc_id),
                        )
                    continue
                block = normalize_block(b)
                ws._upsert(
                    conn, block, b["hlc"], b["src_dev"], int(b["src_seq"]),
                    b.get("src_deps") or {},
                )
            conn.execute("DELETE FROM applied_cursor")
            for dev, seq in included.items():
                conn.execute(
                    "INSERT INTO applied_cursor(dev,seq) VALUES(?,?)", (dev, int(seq))
                )
            conn.execute("DELETE FROM sync_state WHERE key LIKE 'last_hash:%'")
            for dev, h in (obj.get("last_hash") or {}).items():
                ws._set_state(f"last_hash:{dev}", h)
            # Snapshot included cursors are part of our causal knowledge, so ops we
            # emit afterwards are recognized as causally after them (no false conflicts).
            ws._set_state("knowledge_base", json.dumps(included, sort_keys=True))
            ws._set_state("adopted_snapshot", fname)
            if obj.get("hlc_max"):
                ws.hlc.observe(obj["hlc_max"])
            # Re-apply our own not-yet-included local ops on top of the snapshot state.
            ws._replay_local_ops(conn, included.get(ws.dev_id, 0))
            ws.merge_relations(obj.get("notebooks") or [], obj.get("doc_notebooks") or [], conn=conn)
            ws.merge_catalog(obj.get("doc_catalog") or [], conn=conn)
            pm_mod.merge_all(ws, obj.get("pm") or {}, conn=conn)
            userdb_mod.merge_all(ws, obj.get("custom_tables") or [], conn=conn)
            for r in conn.execute("SELECT DISTINCT doc_id FROM blocks WHERE type='doc'").fetchall():
                ws._update_catalog_for_doc(conn, r["doc_id"], mark_dirty=False)
            ws._persist_hlc(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    # ---------------- cloud state reconstruction (restore / snapshot) ----------------

    def _tail_segments(self, included, segs_by_dev):
        """Segments needed to replay the cloud state starting from `included`.

        Returns {dev: [segments]} or None when the remaining remote segments do
        not form a gap-free chain (e.g. old segments were compacted away and the
        snapshot is behind them).
        """
        tail = {}
        for dev, segs in segs_by_dev.items():
            cur = int(included.get(dev, 0) or 0)
            need = [s for s in sorted(segs, key=lambda x: x["from_seq"]) if s["to_seq"] > cur]
            expected = cur + 1
            for s in need:
                if s["from_seq"] != expected:
                    return None
                expected = s["to_seq"] + 1
            if need:
                tail[dev] = need
        return tail

    def _best_remote_base(self):
        """Pick the newest decodable snapshot whose remaining log tail is replayable."""
        ws = self.ws
        self._base_bytes = 0
        self._progress_update(message="正在列出远端快照与日志段…", item="",
                              bytes_current=0, bytes_current_total=0)
        segs_by_dev = self._remote_segments()
        objs = self.backend.list(f"{self.prefix}/snapshots/")
        cands = []
        for o in objs:
            fname = o.name.rsplit("/", 1)[-1]
            m = SNAP_RE.match(fname)
            if m:
                cands.append((fname, o, m.group(4)))
        cands.sort(key=lambda x: x[0], reverse=True)
        for fname, o, hash16 in cands:
            self._progress_update(
                message=f"下载快照 {fname}", item=fname,
                total=1, done=0, bytes_current=0,
                bytes_current_total=int(getattr(o, "size", 0) or 0),
            )
            try:
                blob = self._backend_get(o.name, progress=self._dl_progress_cb())
                digest = hashlib.sha256(blob).hexdigest()
                if digest[:16] != hash16:
                    continue
                obj = decode_snapshot(ws.key, blob)
            except Exception:
                continue
            if obj.get("ws_id") != ws.ws_id:
                continue
            included = {k: int(v) for k, v in (obj.get("included") or {}).items()}
            tail = self._tail_segments(included, segs_by_dev)
            if tail is not None:
                self._base_bytes = len(blob)
                self._progress_update(
                    done=1, total=1, bytes_done=len(blob),
                    bytes_current=0, bytes_current_total=0,
                    message=f"已读取快照 {fname}",
                )
                return obj, tail
        tail = self._tail_segments({}, segs_by_dev)
        if tail is not None:
            return None, tail
        raise IntegrityError("云端缺少可用快照且日志段不连续，无法重建云端状态")

    def _build_remote_temp(self) -> Workspace:
        """Rebuild the complete cloud state in an in-memory workspace."""
        ws = self.ws
        base, tail = self._best_remote_base()
        temp = Workspace.ephemeral(ws.ws_id, ws.key, "restore-tmp")
        conn = temp.conn
        try:
            self._progress_step("snapshot", "done")
            if base:
                for b in base.get("blocks", []):
                    temp._upsert(
                        conn, normalize_block(b), b["hlc"], b["src_dev"],
                        int(b["src_seq"]), b.get("src_deps") or {},
                    )
            tail_items = [(dev, s) for dev in sorted(tail) for s in tail[dev]]
            base_units = 1 if base else 0
            base_bytes = int(getattr(self, "_base_bytes", 0) or 0) if base else 0
            total_units = base_units + len(tail_items)
            self._progress_step("segments", "active")
            self._progress_update(
                total=total_units, done=base_units,
                bytes_total=base_bytes + sum(int(s.get("size") or 0) for _, s in tail_items),
                bytes_done=base_bytes, current=0, item="",
                bytes_current=0, bytes_current_total=0,
                message=(f"待重放 {len(tail_items)} 个日志段" if tail_items else "没有需要重放的日志段"),
            )
            done_units = base_units
            bytes_done = base_bytes
            for idx, (dev, s) in enumerate(tail_items, start=1):
                self._progress_update(
                    current=idx, item=s["name"],
                    message=f"下载并重放 {dev} 段 {s['from_seq']}-{s['to_seq']}（{idx}/{len(tail_items)}）",
                    bytes_current=0, bytes_current_total=int(s.get("size") or 0),
                )
                blob = self._backend_get(s["name"], progress=self._dl_progress_cb())
                digest = hashlib.sha256(blob).hexdigest()
                if digest[:16] != s["hash16"]:
                    raise IntegrityError(f"segment hash mismatch: {s['name']}")
                try:
                    header, ops = decode_segment(ws.key, blob)
                except Exception as e:
                    raise IntegrityError(
                        f"segment decrypt/decode failed: {s['name']}: {e}"
                    ) from e
                self._verify_segment_meta(dev, s, header, ops)
                for op in ops:
                    key = (op["dev"], int(op["seq"]))
                    seen = conn.execute(
                        "SELECT 1 FROM ops_seen WHERE dev=? AND seq=?", key
                    ).fetchone()
                    if seen:
                        continue
                    conn.execute(
                        "INSERT INTO ops_seen(dev,seq,hlc) VALUES(?,?,?)",
                        (op["dev"], int(op["seq"]), op["hlc"]),
                    )
                    temp._merge_op(conn, op)
                    temp.hlc.observe(op["hlc"])
                done_units += 1
                bytes_done += len(blob)
                self._progress_update(
                    done=done_units, bytes_done=bytes_done,
                    bytes_current=0, bytes_current_total=0,
                    message=f"已重放 {dev} 段 {s['from_seq']}-{s['to_seq']}（{idx}/{len(tail_items)}）",
                )
            conn.commit()
            self._progress_step("segments", "done")
            return temp
        except Exception:
            temp.close()
            raise

    def restore_doc(self, doc_id: str) -> dict:
        """Re-fetch one cloud-only document's latest state from the cloud."""
        ws = self.ws
        if ws.is_local_doc(doc_id):
            raise ValueError("该文档已在本地")
        if not ws.is_evicted(doc_id) and not ws.catalog_has_doc(doc_id):
            raise ValueError("该文档不在仅云端状态")
        res = self._restore_docs_impl([doc_id], single=True)
        d = res["details"][doc_id]
        return {"doc_id": doc_id, "blocks": d["blocks"], "deleted": d["deleted"]}

    def restore_docs(self, doc_ids) -> dict:
        """Rebuild several cloud-only documents from the cloud in one pass.

        The cloud state (snapshot + tail segments) is reconstructed only once for
        all requested documents.
        """
        ws = self.ws
        ids = [did for did in dict.fromkeys(doc_ids) if not ws.is_local_doc(did)]
        if not ids:
            return {"doc_ids": [], "count": 0, "blocks": 0, "missing": [], "details": {}}
        return self._restore_docs_impl(ids, single=False)

    def _restore_docs_impl(self, doc_ids, single: bool = False) -> dict:
        ws = self.ws
        ids = list(dict.fromkeys(doc_ids))
        title = "正在从云端恢复文档…" if single else f"正在从云端重建 {len(ids)} 篇文档…"
        self._progress_begin("restore", title, [
            ("snapshot", "检查/下载快照"),
            ("segments", "下载并重放日志段"),
            ("write", "写入本地并重建索引"),
        ])
        try:
            self._progress_step("snapshot", "active")
            rtemp = self._build_remote_temp()
            try:
                rows_by_doc = {did: [] for did in ids}
                cur = rtemp.conn.execute("SELECT * FROM blocks ORDER BY id")
                for r in cur.fetchall():
                    did = r["doc_id"]
                    if did in rows_by_doc:
                        rows_by_doc[did].append(dict(r))
            finally:
                rtemp.close()
            missing = [did for did in ids if not rows_by_doc[did]]
            if single and missing:
                raise FileNotFoundError(f"remote document not found: {ids[0]}")
            self._progress_step("write", "active")
            writable = len(ids) - len(missing)
            self._progress_update(
                message=("正在写入本地并重建搜索索引…" if single
                         else f"正在写入 {writable} 篇文档并重建搜索索引…"),
                item="",
            )
            conn = ws.conn
            restored = []
            details = {}
            total_blocks = 0
            max_hlc = None
            try:
                for did in ids:
                    rows = rows_by_doc[did]
                    if not rows:
                        continue
                    conn.execute(
                        "DELETE FROM search_fts WHERE rowid IN "
                        "(SELECT id FROM search_meta WHERE doc_id=?)",
                        (did,),
                    )
                    conn.execute("DELETE FROM search_meta WHERE doc_id=?", (did,))
                    conn.execute("DELETE FROM blocks WHERE doc_id=?", (did,))
                    for r in rows:
                        block = row_to_block(r)
                        hlc = r["hlc"]
                        ws._upsert(
                            conn, block, hlc, r["src_dev"], int(r["src_seq"]),
                            json.loads(r["src_deps"] or "{}"),
                        )
                        if max_hlc is None or hlc_key(hlc) > hlc_key(max_hlc):
                            max_hlc = hlc
                    conn.execute("DELETE FROM evicted_docs WHERE doc_id=?", (did,))
                    ws._update_catalog_for_doc(conn, did, mark_dirty=False)
                    restored.append(did)
                    total_blocks += len(rows)
                    root = next((r for r in rows if r["id"] == did), None)
                    details[did] = {
                        "blocks": len(rows),
                        "deleted": bool(root["deleted"]) if root else False,
                    }
                if max_hlc:
                    ws.hlc.observe(max_hlc)
                ws._persist_hlc(conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            self._progress_step("write", "done")
            if single:
                msg = f"恢复完成：写入 {total_blocks} 个块"
            else:
                msg = f"重建完成：恢复 {len(restored)} 篇文档，写入 {total_blocks} 个块"
                if missing:
                    msg += f"；{len(missing)} 篇云端不存在"
            self._progress_update(message=msg)
            self._finish_progress()
            return {
                "doc_ids": restored,
                "count": len(restored),
                "blocks": total_blocks,
                "missing": missing,
                "details": details,
            }
        finally:
            self._prog = None

    # ---------------- status ----------------

    def status(self):
        ws = self.ws
        conn = ws.conn
        segs = [
            dict(r) for r in conn.execute(
                "SELECT dev, from_seq, to_seq, state, attempts, remote_name "
                "FROM segments_local ORDER BY from_seq"
            )
        ]
        return {
            "dev": ws.dev_id,
            "ws_id": ws.ws_id,
            "cursors": ws.cursors(),
            "segments": segs,
            "unsealed_ops": conn.execute(
                "SELECT COUNT(*) AS c FROM ops_local WHERE sealed_in IS NULL"
            ).fetchone()["c"],
            "adopted_snapshot": ws.get_state("adopted_snapshot"),
        }
