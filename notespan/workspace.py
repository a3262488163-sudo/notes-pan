"""Local-first workspace: SQLite block store + local op log + merge rules.

Everything (documents and blocks) is a row in `blocks`. A document is a block
with type='doc' and parent_id IS NULL; its id == doc_id.
"""
import json
import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .crypto import gen_key, unwrap_key, wrap_key
from .elements import ELEMENT_SCHEMA_VERSION, extract_block_elements
from .hlc import HLC, hlc_key
from .htmlsafe import content_to_text
from .order import key_between
from .search import SEARCH_SCHEMA_VERSION, tokenize, tokens_to_string

DEV_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
DEFAULT_NOTEBOOK_ID = "default"
DEFAULT_NOTEBOOK_NAME = "默认笔记本"
# Synced notebook metadata is stored as special blocks under a reserved doc_id.
META_DOC_ID = "__meta__"
NOTEBOOK_BLOCK_TYPE = "notebook"
DOC_NOTEBOOK_BLOCK_TYPE = "doc_notebook"
META_BLOCK_TYPES = (NOTEBOOK_BLOCK_TYPE, DOC_NOTEBOOK_BLOCK_TYPE)


class DocEvictedError(Exception):
    """The document only exists in the cloud on this device (local copy released)."""

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocks (
  id TEXT PRIMARY KEY,
  doc_id TEXT NOT NULL,
  parent_id TEXT,
  order_key TEXT NOT NULL,
  type TEXT NOT NULL,
  content TEXT NOT NULL,
  props TEXT NOT NULL DEFAULT '{}',
  deleted INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL,
  updated_by TEXT NOT NULL,
  src_dev TEXT NOT NULL,
  src_seq INTEGER NOT NULL,
  src_deps TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_blocks_doc ON blocks(doc_id, parent_id, deleted, order_key);
CREATE TABLE IF NOT EXISTS block_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  block_id TEXT NOT NULL,
  doc_id TEXT,
  hlc TEXT,
  content TEXT,
  props TEXT,
  reason TEXT NOT NULL,
  saved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ops_local (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  hlc TEXT NOT NULL,
  kind TEXT NOT NULL,
  block_id TEXT NOT NULL,
  payload TEXT NOT NULL,
  deps TEXT NOT NULL DEFAULT '{}',
  sealed_in TEXT
);
CREATE TABLE IF NOT EXISTS ops_seen (
  dev TEXT NOT NULL,
  seq INTEGER NOT NULL,
  hlc TEXT NOT NULL,
  PRIMARY KEY (dev, seq)
);
CREATE TABLE IF NOT EXISTS applied_cursor (
  dev TEXT PRIMARY KEY,
  seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS segments_local (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dev TEXT NOT NULL,
  from_seq INTEGER NOT NULL,
  to_seq INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  local_path TEXT NOT NULL,
  remote_name TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'sealed',
  attempts INTEGER NOT NULL DEFAULT 0,
  next_retry_at REAL NOT NULL DEFAULT 0,
  uploaded_at REAL NOT NULL DEFAULT 0,
  UNIQUE (dev, from_seq, to_seq)
);
CREATE TABLE IF NOT EXISTS remote_segments (
  dev TEXT NOT NULL,
  from_seq INTEGER NOT NULL,
  to_seq INTEGER NOT NULL,
  remote_name TEXT NOT NULL,
  size INTEGER,
  fingerprint TEXT,
  fetched INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (dev, from_seq)
);
CREATE TABLE IF NOT EXISTS sync_state (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS search_meta (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  block_id TEXT UNIQUE NOT NULL,
  doc_id TEXT NOT NULL,
  doc_title TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL,
  text TEXT NOT NULL DEFAULT '',
  hlc_wall INTEGER NOT NULL DEFAULT 0,
  is_conflict_copy INTEGER NOT NULL DEFAULT 0,
  props_text TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS assets (
  hash TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  mime TEXT NOT NULL DEFAULT '',
  size INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL DEFAULT 0,
  uploaded INTEGER NOT NULL DEFAULT 0,
  local INTEGER NOT NULL DEFAULT 1
);
-- Documents whose local copy was released ("local-only delete"). The document
-- itself stays in the cloud and on other devices; this table is local-only and
-- never synced. Rows are removed again when the document is restored.
CREATE TABLE IF NOT EXISTS evicted_docs (
  doc_id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  order_key TEXT NOT NULL DEFAULT '',
  evicted_at TEXT NOT NULL DEFAULT '',
  remote_deleted INTEGER NOT NULL DEFAULT 0,
  bytes_freed INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL DEFAULT 0,
  created_ms INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_search_meta_hlc ON search_meta(hlc_wall);
CREATE INDEX IF NOT EXISTS idx_search_meta_doc ON search_meta(doc_id, hlc_wall);
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
  body_tokens,
  title_tokens,
  tokenize = 'unicode61 remove_diacritics 2'
);
-- Document elements (要素) local derived index; rebuilt from blocks, never synced.
CREATE TABLE IF NOT EXISTS elements (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  UNIQUE (kind, key)
);
CREATE TABLE IF NOT EXISTS element_occurrences (
  element_id INTEGER NOT NULL,
  doc_id TEXT NOT NULL,
  block_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT '',
  count INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (element_id, block_id, role)
);
CREATE INDEX IF NOT EXISTS idx_eo_doc ON element_occurrences(doc_id);
CREATE INDEX IF NOT EXISTS idx_eo_elem ON element_occurrences(element_id, doc_id);
-- Advanced feature cache: latest LLM-generated element graph (local derived).
CREATE TABLE IF NOT EXISTS llm_graph_cache (
  graph_key TEXT PRIMARY KEY,
  created_at REAL NOT NULL DEFAULT 0,
  provider TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  digest TEXT NOT NULL DEFAULT '',
  result_json TEXT NOT NULL DEFAULT '{}'
);
-- Project management tables (synced metadata, HLC LWW + tombstones).
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  color TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',
  start_ms INTEGER NOT NULL DEFAULT 0,
  end_ms INTEGER NOT NULL DEFAULT 0,
  created_ms INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS milestones (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  due_ms INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'todo',
  progress INTEGER NOT NULL DEFAULT 0,
  order_key TEXT NOT NULL DEFAULT '',
  created_ms INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS milestone_docs (
  milestone_id TEXT NOT NULL,
  doc_id TEXT NOT NULL,
  order_key TEXT NOT NULL DEFAULT '',
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (milestone_id, doc_id)
);
CREATE TABLE IF NOT EXISTS checkins (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  milestone_id TEXT NOT NULL DEFAULT '',
  date TEXT NOT NULL DEFAULT '',
  note TEXT NOT NULL DEFAULT '',
  minutes INTEGER NOT NULL DEFAULT 0,
  created_ms INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS milestone_logs (
  id TEXT PRIMARY KEY,
  milestone_id TEXT NOT NULL,
  progress INTEGER NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '',
  created_ms INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
-- User-defined database tables (SQL CREATE/INSERT/SELECT), synced metadata.
CREATE TABLE IF NOT EXISTS custom_tables (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  columns_json TEXT NOT NULL DEFAULT '[]',
  rows_json TEXT NOT NULL DEFAULT '[]',
  created_ms INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
-- Synced document catalog (metadata only, so a device can show cloud-only docs).
CREATE TABLE IF NOT EXISTS doc_catalog (
  doc_id TEXT PRIMARY KEY,
  title TEXT NOT NULL DEFAULT '',
  order_key TEXT NOT NULL DEFAULT '',
  created_ms INTEGER NOT NULL DEFAULT 0,
  updated_ms INTEGER NOT NULL DEFAULT 0,
  deleted INTEGER NOT NULL DEFAULT 0,
  hlc TEXT NOT NULL DEFAULT ''
);
-- Notebooks / document folders (synced relational tables; many-to-many membership).
CREATE TABLE IF NOT EXISTS notebooks (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  order_key TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL DEFAULT '',
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS doc_notebooks (
  doc_id TEXT NOT NULL,
  notebook_id TEXT NOT NULL,
  hlc TEXT NOT NULL DEFAULT '',
  deleted INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (doc_id, notebook_id)
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id(dev: str) -> str:
    # '-' is not in our base62 key alphabet, doesn't matter for ids.
    return f"{dev}-{uuid.uuid4().hex[:16]}"


def normalize_block(b: dict) -> dict:
    return {
        "id": b["id"],
        "doc_id": b["doc_id"],
        "parent_id": b.get("parent_id"),
        "order_key": b["order_key"],
        "type": b["type"],
        "content": b.get("content") or {},
        "props": b.get("props") or {},
        "deleted": bool(b.get("deleted", False)),
    }


def row_to_block(row) -> dict:
    return {
        "id": row["id"],
        "doc_id": row["doc_id"],
        "parent_id": row["parent_id"],
        "order_key": row["order_key"],
        "type": row["type"],
        "content": json.loads(row["content"]),
        "props": json.loads(row["props"]),
        "deleted": bool(row["deleted"]),
    }


def _connect(db_path: Path) -> sqlite3.Connection:
    # The desktop app shares one Workspace across Flask request threads and the
    # background sync worker; callers serialize access with a lock.
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    # Migration for databases created before evicted_docs.updated_ms existed.
    ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(evicted_docs)")}
    if "updated_ms" not in ev_cols:
        conn.execute(
            "ALTER TABLE evicted_docs ADD COLUMN updated_ms INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute(
            "UPDATE evicted_docs SET updated_ms = COALESCE("
            "CAST(strftime('%s', evicted_at) AS INTEGER) * 1000, 0) "
            "WHERE updated_ms = 0 AND evicted_at <> ''"
        )
        conn.commit()
    # Migration for databases created before segments_local.uploaded_at existed.
    seg_cols = {r["name"] for r in conn.execute("PRAGMA table_info(segments_local)")}
    if "uploaded_at" not in seg_cols:
        conn.execute(
            "ALTER TABLE segments_local ADD COLUMN uploaded_at REAL NOT NULL DEFAULT 0"
        )
        # Best-effort backfill for already-uploaded segments: latest op HLC time.
        conn.execute(
            "UPDATE segments_local SET uploaded_at = COALESCE(("
            "SELECT MAX(CAST(substr(ol.hlc,1,instr(ol.hlc,':')-1) AS INTEGER)) / 1000.0 "
            "FROM ops_local ol WHERE ol.sealed_in = segments_local.remote_name), 0) "
            "WHERE state = 'uploaded' AND uploaded_at = 0"
        )
        conn.commit()
    if "created_ms" not in ev_cols:
        conn.execute(
            "ALTER TABLE evicted_docs ADD COLUMN created_ms INTEGER NOT NULL DEFAULT 0"
        )
        conn.execute("UPDATE evicted_docs SET created_ms = updated_ms WHERE created_ms = 0")
        conn.commit()
    # Migration: notebooks add hlc/deleted.
    nb_cols = {r["name"] for r in conn.execute("PRAGMA table_info(notebooks)")}
    if "hlc" not in nb_cols:
        conn.execute("ALTER TABLE notebooks ADD COLUMN hlc TEXT NOT NULL DEFAULT ''")
    if "deleted" not in nb_cols:
        conn.execute("ALTER TABLE notebooks ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0")
    # Migration: doc_notebooks single-column PK -> composite (doc_id, notebook_id) + hlc/deleted.
    dn_cols = {r["name"] for r in conn.execute("PRAGMA table_info(doc_notebooks)")}
    if "hlc" not in dn_cols or "deleted" not in dn_cols:
        old_rows = conn.execute("SELECT doc_id, notebook_id FROM doc_notebooks").fetchall()
        conn.executescript(
            "ALTER TABLE doc_notebooks RENAME TO doc_notebooks_old;"
            "CREATE TABLE doc_notebooks ("
            "  doc_id TEXT NOT NULL, notebook_id TEXT NOT NULL,"
            "  hlc TEXT NOT NULL DEFAULT '', deleted INTEGER NOT NULL DEFAULT 0,"
            "  PRIMARY KEY (doc_id, notebook_id));"
        )
        for r in old_rows:
            conn.execute(
                "INSERT OR IGNORE INTO doc_notebooks(doc_id,notebook_id,hlc,deleted) "
                "VALUES(?,?,'',0)",
                (r["doc_id"], r["notebook_id"]),
            )
        conn.execute("DROP TABLE doc_notebooks_old")
    conn.commit()
    return conn


class Workspace:
    def __init__(self, path, dev_id, ws_id, key, conn):
        self.path = Path(path)
        self.dev_id = dev_id
        self.ws_id = ws_id
        self.key = key
        self.conn = conn
        row = conn.execute("SELECT value FROM meta WHERE key='hlc'").fetchone()
        wall, counter = 0, 0
        if row and row["value"]:
            parts = row["value"].split(":")
            wall, counter = int(parts[0]), int(parts[1])
        self.hlc = HLC(dev_id, wall, counter)
        self._ensure_search_index()
        self._ensure_element_index()
        self._migrate_notebooks_to_relations()
        self._migrate_catalog()

    # ---------------- search index ----------------

    def _index_block(self, conn, block: dict, hlc: str = None):
        block_id = block["id"]
        doc_id = block["doc_id"]
        existing = conn.execute(
            "SELECT id FROM search_meta WHERE block_id=?", (block_id,)
        ).fetchone()
        if block.get("type") in META_BLOCK_TYPES:
            if existing:
                conn.execute("DELETE FROM search_fts WHERE rowid=?", (existing["id"],))
                conn.execute("DELETE FROM search_meta WHERE id=?", (existing["id"],))
            return
        if block.get("deleted"):
            if existing:
                conn.execute("DELETE FROM search_fts WHERE rowid=?", (existing["id"],))
                conn.execute("DELETE FROM search_meta WHERE id=?", (existing["id"],))
            return
        if block["type"] == "doc":
            doc_title = str((block.get("content") or {}).get("title", "") or "")
            text = doc_title
            body_tokens = ""
            title_tokens = tokens_to_string(tokenize(doc_title))
        else:
            dr = conn.execute("SELECT content FROM blocks WHERE id=?", (doc_id,)).fetchone()
            doc_title = ""
            if dr:
                try:
                    doc_title = str(json.loads(dr["content"]).get("title", "") or "")
                except Exception:
                    doc_title = ""
            text = content_to_text(block.get("content") or {})
            body_tokens = tokens_to_string(tokenize(text))
            title_tokens = ""
        wall = 0
        if hlc:
            try:
                wall = int(hlc_key(hlc)[0])
            except Exception:
                wall = 0
        props = block.get("props") or {}
        is_cc = 1 if props.get("conflict_copy_of") else 0
        props_text = json.dumps(props, ensure_ascii=False)
        if existing:
            sid = existing["id"]
            conn.execute("DELETE FROM search_fts WHERE rowid=?", (sid,))
            conn.execute(
                "UPDATE search_meta SET doc_id=?, doc_title=?, type=?, text=?, "
                "hlc_wall=?, is_conflict_copy=?, props_text=? WHERE id=?",
                (doc_id, doc_title, block["type"], text, wall, is_cc, props_text, sid),
            )
        else:
            cur = conn.execute(
                "INSERT INTO search_meta(block_id,doc_id,doc_title,type,text,hlc_wall,"
                "is_conflict_copy,props_text) VALUES(?,?,?,?,?,?,?,?)",
                (block_id, doc_id, doc_title, block["type"], text, wall, is_cc, props_text),
            )
            sid = cur.lastrowid
        conn.execute(
            "INSERT INTO search_fts(rowid, body_tokens, title_tokens) VALUES(?,?,?)",
            (sid, body_tokens, title_tokens),
        )
        if block["type"] == "doc":
            conn.execute(
                "UPDATE search_meta SET doc_title=? WHERE doc_id=? AND block_id<>?",
                (doc_title, doc_id, block_id),
            )

    def rebuild_search_index(self):
        conn = self.conn
        try:
            conn.execute("DELETE FROM search_fts")
            conn.execute("DELETE FROM search_meta")
            rows = conn.execute(
                "SELECT * FROM blocks WHERE deleted=0 AND type NOT IN ('notebook','doc_notebook')"
            ).fetchall()
            for r in rows:
                self._index_block(conn, row_to_block(r), r["hlc"])
            self._set_state("search_schema_version", SEARCH_SCHEMA_VERSION)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _ensure_search_index(self):
        try:
            if self.get_state("search_schema_version") != SEARCH_SCHEMA_VERSION:
                self.rebuild_search_index()
        except Exception:
            pass

    # ---------------- element index (local derived) ----------------

    def _get_or_create_element(self, conn, kind: str, key: str, label: str) -> int:
        row = conn.execute(
            "SELECT id, label FROM elements WHERE kind=? AND key=?", (kind, key)
        ).fetchone()
        if row:
            if label and len(label) > len(row["label"] or ""):
                conn.execute("UPDATE elements SET label=? WHERE id=?", (label, row["id"]))
            return int(row["id"])
        cur = conn.execute(
            "INSERT INTO elements(kind,key,label) VALUES(?,?,?)",
            (kind, key, label or key),
        )
        return int(cur.lastrowid)

    def _cleanup_elements(self, conn, element_ids):
        for eid in set(element_ids or ()):
            still = conn.execute(
                "SELECT 1 FROM element_occurrences WHERE element_id=? LIMIT 1", (eid,)
            ).fetchone()
            if not still:
                conn.execute("DELETE FROM elements WHERE id=?", (eid,))

    def _index_elements(self, conn, block: dict, remove_old: bool = True):
        block_id = block["id"]
        old_eids = []
        if remove_old:
            old_eids = [
                int(r["element_id"]) for r in conn.execute(
                    "SELECT DISTINCT element_id FROM element_occurrences WHERE block_id=?",
                    (block_id,),
                )
            ]
            conn.execute("DELETE FROM element_occurrences WHERE block_id=?", (block_id,))
        if not block.get("deleted") and block.get("type") not in META_BLOCK_TYPES:
            for it in extract_block_elements(block):
                eid = self._get_or_create_element(
                    conn, it["kind"], it["key"], it["label"]
                )
                conn.execute(
                    "INSERT INTO element_occurrences(element_id,doc_id,block_id,role,count) "
                    "VALUES(?,?,?,?,?) "
                    "ON CONFLICT(element_id,block_id,role) DO UPDATE SET count=excluded.count",
                    (eid, block["doc_id"], block_id, it.get("role", ""),
                     int(it.get("count", 1))),
                )
        if old_eids:
            self._cleanup_elements(conn, old_eids)

    def rebuild_element_index(self):
        conn = self.conn
        try:
            conn.execute("DELETE FROM element_occurrences")
            conn.execute("DELETE FROM elements")
            rows = conn.execute(
                "SELECT * FROM blocks WHERE deleted=0 AND type NOT IN ('notebook','doc_notebook')"
            ).fetchall()
            for r in rows:
                self._index_elements(conn, row_to_block(r), remove_old=False)
            self._set_state("elements_schema_version", ELEMENT_SCHEMA_VERSION)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _ensure_element_index(self):
        try:
            if self.get_state("elements_schema_version") != ELEMENT_SCHEMA_VERSION:
                self.rebuild_element_index()
        except Exception:
            pass

    # ---------------- lifecycle ----------------

    @classmethod
    def create(cls, path, dev_id: str, passphrase: str) -> "Workspace":
        if not DEV_RE.match(dev_id):
            raise ValueError("dev_id must match [A-Za-z0-9_-]{1,32}")
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        if (p / "notes.db").exists():
            raise FileExistsError(f"workspace already exists: {p}")
        ws_id = os.urandom(8).hex()
        key = gen_key()
        (p / "key.enc").write_bytes(wrap_key(key, ws_id, passphrase))
        conn = _connect(p / "notes.db")
        with conn:
            conn.execute("INSERT INTO meta(key,value) VALUES('ws_id',?)", (ws_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('dev_id',?)", (dev_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('hlc','0:0')")
        return cls(p, dev_id, ws_id, key, conn)

    @classmethod
    def open(cls, path, passphrase: str, dev_id: str = None) -> "Workspace":
        p = Path(path)
        ws_id, key = unwrap_key((p / "key.enc").read_bytes(), passphrase)
        conn = _connect(p / "notes.db")
        r = conn.execute("SELECT value FROM meta WHERE key='dev_id'").fetchone()
        existing = r["value"] if r else None
        if existing:
            if dev_id and dev_id != existing:
                raise ValueError(f"workspace is bound to device {existing!r}, not {dev_id!r}")
            dev = existing
        else:
            if not dev_id:
                raise ValueError("dev_id is required to open an unbound workspace")
            if not DEV_RE.match(dev_id):
                raise ValueError("dev_id must match [A-Za-z0-9_-]{1,32}")
            dev = dev_id
            with conn:
                conn.execute("INSERT INTO meta(key,value) VALUES('dev_id',?)", (dev,))
        if not conn.execute("SELECT 1 FROM meta WHERE key='ws_id'").fetchone():
            with conn:
                conn.execute("INSERT INTO meta(key,value) VALUES('ws_id',?)", (ws_id,))
        return cls(p, dev, ws_id, key, conn)

    @classmethod
    def join(cls, path, backend, dev_id: str, passphrase: str, key_name: str = "meta/key.enc") -> "Workspace":
        if not DEV_RE.match(dev_id):
            raise ValueError("dev_id must match [A-Za-z0-9_-]{1,32}")
        key_blob = backend.get(key_name)
        ws_id, key = unwrap_key(key_blob, passphrase)
        p = Path(path)
        p.mkdir(parents=True, exist_ok=True)
        if (p / "notes.db").exists():
            raise FileExistsError(f"workspace already exists: {p}")
        (p / "key.enc").write_bytes(key_blob)
        conn = _connect(p / "notes.db")
        with conn:
            conn.execute("INSERT INTO meta(key,value) VALUES('ws_id',?)", (ws_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('dev_id',?)", (dev_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('hlc','0:0')")
        return cls(p, dev_id, ws_id, key, conn)

    @classmethod
    def ephemeral(cls, ws_id: str, key: bytes, dev_id: str = "restore-tmp") -> "Workspace":
        """In-memory workspace used to reconstruct cloud state without touching disk."""
        conn = _connect(Path(":memory:"))
        with conn:
            conn.execute("INSERT INTO meta(key,value) VALUES('ws_id',?)", (ws_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('dev_id',?)", (dev_id,))
            conn.execute("INSERT INTO meta(key,value) VALUES('hlc','0:0')")
        return cls(Path("."), dev_id, ws_id, key, conn)

    def close(self):
        self.conn.close()

    # ---------------- state helpers ----------------

    def get_state(self, key, default=None):
        r = self.conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def _set_state(self, key, value):
        self.conn.execute(
            "INSERT INTO sync_state(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )

    def _persist_hlc(self, conn=None):
        conn = conn or self.conn
        conn.execute(
            "INSERT INTO meta(key,value) VALUES('hlc',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"{self.hlc.wall}:{self.hlc.counter}",),
        )

    def cursors(self) -> dict:
        return {r["dev"]: r["seq"] for r in self.conn.execute("SELECT dev, seq FROM applied_cursor")}

    def _knowledge(self, conn) -> dict:
        k = {r["dev"]: r["m"] for r in conn.execute("SELECT dev, MAX(seq) AS m FROM ops_seen GROUP BY dev")}
        base = conn.execute("SELECT value FROM sync_state WHERE key='knowledge_base'").fetchone()
        if base and base["value"]:
            for dev, seq in json.loads(base["value"]).items():
                if int(seq) > k.get(dev, 0):
                    k[dev] = int(seq)
        r = conn.execute("SELECT MAX(seq) AS m FROM ops_local").fetchone()
        own = r["m"] or 0
        if own > k.get(self.dev_id, 0):
            k[self.dev_id] = own
        return k

    # ---------------- row write / local op emit ----------------

    def _upsert(self, conn, block, hlc, src_dev, src_seq, deps):
        conn.execute(
            """INSERT INTO blocks(id,doc_id,parent_id,order_key,type,content,props,deleted,
                                  hlc,updated_by,src_dev,src_seq,src_deps)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                 doc_id=excluded.doc_id, parent_id=excluded.parent_id,
                 order_key=excluded.order_key, type=excluded.type,
                 content=excluded.content, props=excluded.props, deleted=excluded.deleted,
                 hlc=excluded.hlc, updated_by=excluded.updated_by,
                 src_dev=excluded.src_dev, src_seq=excluded.src_seq, src_deps=excluded.src_deps""",
            (
                block["id"], block["doc_id"], block["parent_id"], block["order_key"],
                block["type"],
                json.dumps(block["content"], ensure_ascii=False),
                json.dumps(block["props"], ensure_ascii=False),
                1 if block["deleted"] else 0,
                hlc, src_dev, src_dev, src_seq,
                json.dumps(deps, sort_keys=True),
            ),
        )
        self._index_block(conn, block, hlc)
        self._index_elements(conn, block)

    def _emit_local_op(self, conn, kind: str, block: dict) -> dict:
        block = normalize_block(block)
        deps = self._knowledge(conn)
        hlc = self.hlc.now()
        self._persist_hlc(conn)
        cur = conn.execute(
            "INSERT INTO ops_local(hlc,kind,block_id,payload,deps) VALUES(?,?,?,?,?)",
            (
                hlc, kind, block["id"],
                json.dumps(block, ensure_ascii=False, separators=(",", ":")),
                json.dumps(deps, sort_keys=True),
            ),
        )
        seq = cur.lastrowid
        self._upsert(conn, block, hlc, self.dev_id, seq, deps)
        self._update_catalog_for_doc(conn, block.get("doc_id"), mark_dirty=True)
        return {"dev": self.dev_id, "seq": seq, "hlc": hlc, "kind": kind, "block": block, "deps": deps}

    # ---------------- local editing API ----------------

    def create_doc(self, title: str) -> str:
        with self.conn:
            last = self.conn.execute(
                "SELECT order_key FROM blocks WHERE type='doc' AND parent_id IS NULL "
                "ORDER BY order_key DESC, id DESC LIMIT 1"
            ).fetchone()
            order = key_between(last["order_key"] if last else None, None)
            doc_id = new_id(self.dev_id)
            block = {
                "id": doc_id, "doc_id": doc_id, "parent_id": None, "order_key": order,
                "type": "doc", "content": {"title": title}, "props": {}, "deleted": False,
            }
            self._emit_local_op(self.conn, "put", block)
            return doc_id

    def rename_doc(self, doc_id: str, title: str):
        return self.update_block(doc_id, content={"title": title})

    def _require_block(self, block_id: str):
        row = self.conn.execute("SELECT * FROM blocks WHERE id=?", (block_id,)).fetchone()
        if row is None:
            raise KeyError(f"block not found: {block_id}")
        return row

    def _order_for_new(self, conn, doc_id, parent, after_id, exclude_id=None):
        rows = conn.execute(
            "SELECT id, order_key FROM blocks WHERE doc_id=? AND parent_id=? AND deleted=0 "
            "ORDER BY order_key ASC, id ASC",
            (doc_id, parent),
        ).fetchall()
        rows = [r for r in rows if r["id"] != exclude_id]
        if after_id is not None:
            ids = [r["id"] for r in rows]
            if after_id not in ids:
                raise ValueError("after_id is not a sibling")
            idx = ids.index(after_id)
            a = rows[idx]["order_key"]
            b = rows[idx + 1]["order_key"] if idx + 1 < len(rows) else None
            return key_between(a, b)
        last = rows[-1]["order_key"] if rows else None
        return key_between(last, None)

    def add_block(self, doc_id: str, text: str, type: str = "paragraph",
                  parent_id: str = None, after_id: str = None, props: dict = None) -> str:
        with self.conn:
            self._require_block(doc_id)
            parent = parent_id or doc_id
            if parent != doc_id:
                prow = self._require_block(parent)
                if prow["deleted"]:
                    raise ValueError("parent block is deleted")
            order = self._order_for_new(self.conn, doc_id, parent, after_id)
            bid = new_id(self.dev_id)
            block = {
                "id": bid, "doc_id": doc_id, "parent_id": parent, "order_key": order,
                "type": type, "content": {"text": text}, "props": props or {}, "deleted": False,
            }
            self._emit_local_op(self.conn, "put", block)
            return bid

    BLOCK_TYPES = {"paragraph", "h1", "h2", "h3", "ul", "ol", "quote", "code", "heading", "table"}

    def update_block(self, block_id: str, text: str = None, content: dict = None,
                     props: dict = None, type: str = None) -> dict:
        with self.conn:
            row = self._require_block(block_id)
            if row["deleted"]:
                raise ValueError(f"block is deleted: {block_id}")
            b = row_to_block(row)
            if type is not None:
                if b["type"] == "doc" and type != "doc":
                    raise ValueError("cannot change document root block type")
                if type not in self.BLOCK_TYPES and type != "doc":
                    raise ValueError(f"unsupported block type: {type}")
                b["type"] = type
            if content is not None:
                b["content"] = content
            elif text is not None:
                c = dict(b["content"])
                c["text"] = text
                if "html" in c:
                    c.pop("html", None)
                b["content"] = c
            if props is not None:
                b["props"] = {**b["props"], **props}
            self._emit_local_op(self.conn, "put", b)
            return b

    def delete_block(self, block_id: str):
        with self.conn:
            row = self._require_block(block_id)
            if row["deleted"]:
                return
            b = row_to_block(row)
            b["deleted"] = True
            self._emit_local_op(self.conn, "del", b)

    def delete_doc(self, doc_id: str) -> int:
        """Permanently delete a document: emit del tombstones for all its blocks."""
        with self.conn:
            row = self.conn.execute(
                "SELECT * FROM blocks WHERE id=? AND type='doc'", (doc_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"document not found: {doc_id}")
            if row["deleted"]:
                return 0
            if self.is_evicted(doc_id):
                raise DocEvictedError("文档仅保存在云端，请先从云端恢复再删除")
            rows = self.conn.execute(
                "SELECT * FROM blocks WHERE doc_id=? AND deleted=0 AND id<>? "
                "ORDER BY order_key, id",
                (doc_id, doc_id),
            ).fetchall()
            count = 0
            for r in rows:
                b = row_to_block(r)
                b["deleted"] = True
                self._emit_local_op(self.conn, "del", b)
                count += 1
            root = row_to_block(row)
            root["deleted"] = True
            self._emit_local_op(self.conn, "del", root)
            # Align folder membership with permanent deletion: tombstone relation rows too.
            cur = self.conn.execute(
                "UPDATE doc_notebooks SET deleted=1, hlc=? WHERE doc_id=? AND deleted=0",
                (self.hlc.now(), doc_id),
            )
            if cur.rowcount:
                self._touch_relations(self.conn)
                self._persist_hlc(self.conn)
            return count + 1

    def doc_updated_ms(self) -> dict:
        """Map doc_id -> latest block update time (HLC wall ms) for local docs."""
        rows = self.conn.execute(
            "SELECT doc_id, MAX(CAST(substr(hlc, 1, instr(hlc, ':') - 1) AS INTEGER)) AS w "
            "FROM blocks GROUP BY doc_id"
        ).fetchall()
        return {r["doc_id"]: int(r["w"] or 0) for r in rows}

    def pending_doc_ops(self) -> dict:
        """Unsealed local ops grouped by document with oldest/newest HLC wall ms."""
        rows = self.conn.execute(
            "SELECT json_extract(payload, '$.doc_id') AS doc_id, COUNT(*) AS c, "
            "MIN(CAST(substr(hlc,1,instr(hlc,':')-1) AS INTEGER)) AS oldest_ms, "
            "MAX(CAST(substr(hlc,1,instr(hlc,':')-1) AS INTEGER)) AS newest_ms "
            "FROM ops_local WHERE sealed_in IS NULL GROUP BY doc_id"
        ).fetchall()
        out = {}
        for r in rows:
            if not r["doc_id"]:
                continue
            out[r["doc_id"]] = {
                "count": int(r["c"] or 0),
                "oldest_ms": int(r["oldest_ms"] or 0),
                "newest_ms": int(r["newest_ms"] or 0),
            }
        return out

    # ---------------- notebooks (synced relational tables, many-to-many) ----------------

    def _touch_relations(self, conn):
        conn.execute(
            "INSERT INTO sync_state(key,value) VALUES('relations_dirty','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.execute(
            "INSERT INTO sync_state(key,value) VALUES('relations_local_ts',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(time.time()),),
        )

    def _migrate_notebooks_to_relations(self):
        """Migrate leftover meta-blocks and assign HLC to legacy relational rows."""
        try:
            rows = self.conn.execute(
                "SELECT * FROM blocks WHERE doc_id=? AND type IN (?,?) AND deleted=0",
                (META_DOC_ID, NOTEBOOK_BLOCK_TYPE, DOC_NOTEBOOK_BLOCK_TYPE),
            ).fetchall()
            if rows:
                hlc = self.hlc.now()
                with self.conn:
                    for r in rows:
                        if r["type"] == NOTEBOOK_BLOCK_TYPE:
                            nid = r["id"][3:] if r["id"].startswith("nb:") else r["id"]
                            name = self._meta_block_name(r) or (
                                DEFAULT_NOTEBOOK_NAME if nid == DEFAULT_NOTEBOOK_ID else nid
                            )
                            self.conn.execute(
                                "INSERT INTO notebooks(id,name,order_key,created_at,hlc,deleted) "
                                "VALUES(?,?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
                                "order_key=excluded.order_key, hlc=excluded.hlc, deleted=0",
                                (nid, name, r["order_key"] or "A", r["hlc"] or utcnow(), hlc),
                            )
                        else:
                            bid = r["id"]
                            if bid.startswith("docnb:"):
                                doc_id = bid[len("docnb:"):]
                                try:
                                    nid = str((json.loads(r["props"] or "{}") or {}).get("notebook_id") or "")
                                except Exception:
                                    nid = ""
                                if doc_id and nid and nid != DEFAULT_NOTEBOOK_ID:
                                    self.conn.execute(
                                        "INSERT INTO doc_notebooks(doc_id,notebook_id,hlc,deleted) "
                                        "VALUES(?,?,?,0) ON CONFLICT(doc_id,notebook_id) DO UPDATE SET "
                                        "hlc=excluded.hlc, deleted=0",
                                        (doc_id, nid, hlc),
                                    )
                    for r in rows:
                        b = row_to_block(r)
                        b["deleted"] = True
                        self._emit_local_op(self.conn, "del", b)
                    self._touch_relations(self.conn)
                    self._persist_hlc(self.conn)
            hlc = self.hlc.now()
            legacy_nb = self.conn.execute("SELECT id FROM notebooks WHERE hlc=''").fetchall()
            legacy_dn = self.conn.execute(
                "SELECT doc_id, notebook_id FROM doc_notebooks WHERE hlc=''"
            ).fetchall()
            if legacy_nb or legacy_dn:
                with self.conn:
                    for r in legacy_nb:
                        self.conn.execute("UPDATE notebooks SET hlc=? WHERE id=?", (hlc, r["id"]))
                    for r in legacy_dn:
                        self.conn.execute(
                            "UPDATE doc_notebooks SET hlc=? WHERE doc_id=? AND notebook_id=?",
                            (hlc, r["doc_id"], r["notebook_id"]),
                        )
                    self._touch_relations(self.conn)
                    self._persist_hlc(self.conn)
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass

    @staticmethod
    def _meta_block_name(row) -> str:
        try:
            return str((json.loads(row["content"]) or {}).get("name") or "").strip()
        except Exception:
            return ""

    def ensure_default_notebook(self):
        return None

    def list_notebooks(self):
        rows = self.conn.execute(
            "SELECT * FROM notebooks WHERE deleted=0 ORDER BY order_key, id"
        ).fetchall()
        out = []
        default_item = None
        for r in rows:
            item = {
                "id": r["id"], "name": r["name"] or r["id"],
                "order_key": r["order_key"] or "", "created_at": r["created_at"] or "",
            }
            if r["id"] == DEFAULT_NOTEBOOK_ID:
                default_item = item
            else:
                out.append(item)
        out.sort(key=lambda x: (x["order_key"], x["id"]))
        if default_item is None:
            default_item = {"id": DEFAULT_NOTEBOOK_ID, "name": DEFAULT_NOTEBOOK_NAME,
                            "order_key": "0", "created_at": ""}
        return [default_item] + out

    def doc_notebook_map(self) -> dict:
        """doc_id -> sorted list of active non-default notebook_ids."""
        valid = {n["id"] for n in self.list_notebooks()}
        out = {}
        rows = self.conn.execute(
            "SELECT doc_id, notebook_id FROM doc_notebooks WHERE deleted=0"
        ).fetchall()
        for r in rows:
            nid = r["notebook_id"]
            if not nid or nid == DEFAULT_NOTEBOOK_ID or nid not in valid:
                continue
            out.setdefault(r["doc_id"], []).append(nid)
        for did in out:
            out[did] = sorted(set(out[did]))
        return out

    def notebooks_of_doc(self, doc_id: str) -> list:
        return self.doc_notebook_map().get(doc_id, [])

    def notebook_of_doc(self, doc_id: str) -> str:
        lst = self.notebooks_of_doc(doc_id)
        return lst[0] if lst else DEFAULT_NOTEBOOK_ID

    def doc_in_notebook(self, doc_id: str, notebook_id: str) -> bool:
        if notebook_id == DEFAULT_NOTEBOOK_ID:
            return not self.notebooks_of_doc(doc_id)
        return notebook_id in self.notebooks_of_doc(doc_id)

    def create_notebook(self, name: str) -> dict:
        name = str(name or "").strip()
        if not name:
            raise ValueError("请输入文档夹名称")
        if len(name) > 60:
            raise ValueError("文档夹名称最多 60 字")
        last = self.conn.execute(
            "SELECT order_key FROM notebooks WHERE deleted=0 ORDER BY order_key DESC LIMIT 1"
        ).fetchone()
        order = key_between(last["order_key"] if last else "A", None)
        nid = f"nb-{uuid.uuid4().hex[:8]}"
        hlc = self.hlc.now()
        now = utcnow()
        with self.conn:
            self.conn.execute(
                "INSERT INTO notebooks(id,name,order_key,created_at,hlc,deleted) VALUES(?,?,?,?,?,0)",
                (nid, name, order, now, hlc),
            )
            self._touch_relations(self.conn)
            self._persist_hlc(self.conn)
        return {"id": nid, "name": name, "order_key": order, "created_at": now}

    def rename_notebook(self, notebook_id: str, name: str) -> dict:
        name = str(name or "").strip()
        if not name:
            raise ValueError("请输入文档夹名称")
        if len(name) > 60:
            raise ValueError("文档夹名称最多 60 字")
        row = self.conn.execute("SELECT * FROM notebooks WHERE id=?", (notebook_id,)).fetchone()
        if row is None and notebook_id != DEFAULT_NOTEBOOK_ID:
            raise KeyError(f"notebook not found: {notebook_id}")
        if row is not None and row["deleted"] and notebook_id != DEFAULT_NOTEBOOK_ID:
            raise KeyError(f"notebook not found: {notebook_id}")
        hlc = self.hlc.now()
        with self.conn:
            if row is None:
                self.conn.execute(
                    "INSERT INTO notebooks(id,name,order_key,created_at,hlc,deleted) VALUES(?,?,?,?,?,0)",
                    (notebook_id, name, "0", utcnow(), hlc),
                )
                order = "0"
            else:
                self.conn.execute(
                    "UPDATE notebooks SET name=?, hlc=?, deleted=0 WHERE id=?",
                    (name, hlc, notebook_id),
                )
                order = row["order_key"] or "A"
            self._touch_relations(self.conn)
            self._persist_hlc(self.conn)
        return {"id": notebook_id, "name": name, "order_key": order}

    def delete_notebook(self, notebook_id: str) -> None:
        if notebook_id == DEFAULT_NOTEBOOK_ID:
            raise ValueError("默认笔记本不能删除")
        row = self.conn.execute(
            "SELECT * FROM notebooks WHERE id=? AND deleted=0", (notebook_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"notebook not found: {notebook_id}")
        hlc = self.hlc.now()
        with self.conn:
            self.conn.execute(
                "UPDATE notebooks SET deleted=1, hlc=? WHERE id=?", (hlc, notebook_id)
            )
            self.conn.execute(
                "UPDATE doc_notebooks SET deleted=1, hlc=? WHERE notebook_id=? AND deleted=0",
                (hlc, notebook_id),
            )
            self._touch_relations(self.conn)
            self._persist_hlc(self.conn)

    def set_doc_notebooks(self, doc_id: str, notebook_ids) -> list:
        """Replace the (non-default) folder memberships of one document (many-to-many)."""
        desired = []
        for raw in notebook_ids or []:
            nid = str(raw or "").strip()
            if not nid or nid == DEFAULT_NOTEBOOK_ID:
                continue
            if nid not in desired:
                desired.append(nid)
        for nid in desired:
            nb = self.conn.execute(
                "SELECT 1 FROM notebooks WHERE id=? AND deleted=0", (nid,)
            ).fetchone()
            if nb is None:
                raise KeyError(f"notebook not found: {nid}")
        exists = self.conn.execute(
            "SELECT 1 FROM blocks WHERE id=? AND type='doc'", (doc_id,)
        ).fetchone() or self.conn.execute(
            "SELECT 1 FROM evicted_docs WHERE doc_id=?", (doc_id,)
        ).fetchone() or self.conn.execute(
            "SELECT 1 FROM doc_catalog WHERE doc_id=? AND deleted=0", (doc_id,)
        ).fetchone()
        if not exists:
            raise KeyError(f"document not found: {doc_id}")
        current_rows = self.conn.execute(
            "SELECT notebook_id, deleted FROM doc_notebooks WHERE doc_id=?", (doc_id,)
        ).fetchall()
        active = {r["notebook_id"] for r in current_rows if not r["deleted"]}
        desired_set = set(desired)
        hlc = self.hlc.now()
        changed = False
        with self.conn:
            for nid in sorted(active - desired_set):
                self.conn.execute(
                    "UPDATE doc_notebooks SET deleted=1, hlc=? WHERE doc_id=? AND notebook_id=?",
                    (hlc, doc_id, nid),
                )
                changed = True
            for nid in sorted(desired_set - active):
                self.conn.execute(
                    "INSERT INTO doc_notebooks(doc_id,notebook_id,hlc,deleted) VALUES(?,?,?,0) "
                    "ON CONFLICT(doc_id,notebook_id) DO UPDATE SET hlc=excluded.hlc, deleted=0",
                    (doc_id, nid, hlc),
                )
                changed = True
            if changed:
                self._touch_relations(self.conn)
                self._persist_hlc(self.conn)
        return sorted(desired_set)

    def set_doc_notebook(self, doc_id: str, notebook_id: str) -> None:
        """Compatibility wrapper: put the document into exactly one folder (or default)."""
        nid = str(notebook_id or "").strip()
        self.set_doc_notebooks(doc_id, [] if (not nid or nid == DEFAULT_NOTEBOOK_ID) else [nid])

    # ---- relation sync helpers ----

    def export_relations(self) -> dict:
        notebooks = [dict(r) for r in self.conn.execute(
            "SELECT id,name,order_key,created_at,hlc,deleted FROM notebooks ORDER BY id"
        )]
        doc_notebooks = [dict(r) for r in self.conn.execute(
            "SELECT doc_id,notebook_id,hlc,deleted FROM doc_notebooks ORDER BY doc_id, notebook_id"
        )]
        return {"notebooks": notebooks, "doc_notebooks": doc_notebooks}

    @staticmethod
    def _rel_newer(new_hlc: str, old_hlc: str) -> bool:
        if not old_hlc:
            return bool(new_hlc)
        if not new_hlc or new_hlc == old_hlc:
            return False
        return (hlc_key(new_hlc), new_hlc) > (hlc_key(old_hlc), old_hlc)

    def merge_relations(self, notebooks, doc_notebooks, conn=None) -> bool:
        own = conn is None
        conn = conn or self.conn
        changed = False
        for r in notebooks or []:
            if not isinstance(r, dict):
                continue
            nid = str(r.get("id") or "").strip()
            if not nid:
                continue
            hlc = str(r.get("hlc") or "")
            ex = conn.execute("SELECT hlc FROM notebooks WHERE id=?", (nid,)).fetchone()
            if ex is not None and not self._rel_newer(hlc, ex["hlc"] or ""):
                continue
            name = str(r.get("name") or "").strip() or nid
            conn.execute(
                "INSERT INTO notebooks(id,name,order_key,created_at,hlc,deleted) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET name=excluded.name, order_key=excluded.order_key, "
                "created_at=excluded.created_at, hlc=excluded.hlc, deleted=excluded.deleted",
                (nid, name, str(r.get("order_key") or ""), str(r.get("created_at") or ""),
                 hlc, 1 if r.get("deleted") else 0),
            )
            changed = True
        for r in doc_notebooks or []:
            if not isinstance(r, dict):
                continue
            doc_id = str(r.get("doc_id") or "").strip()
            nid = str(r.get("notebook_id") or "").strip()
            if not doc_id or not nid:
                continue
            hlc = str(r.get("hlc") or "")
            ex = conn.execute(
                "SELECT hlc FROM doc_notebooks WHERE doc_id=? AND notebook_id=?",
                (doc_id, nid),
            ).fetchone()
            if ex is not None and not self._rel_newer(hlc, ex["hlc"] or ""):
                continue
            conn.execute(
                "INSERT INTO doc_notebooks(doc_id,notebook_id,hlc,deleted) VALUES(?,?,?,?) "
                "ON CONFLICT(doc_id,notebook_id) DO UPDATE SET hlc=excluded.hlc, deleted=excluded.deleted",
                (doc_id, nid, hlc, 1 if r.get("deleted") else 0),
            )
            changed = True
        if own and changed:
            conn.commit()
        return changed

    def relations_dirty(self) -> bool:
        return self.get_state("relations_dirty", "0") == "1"

    def relations_local_ts(self) -> float:
        try:
            return float(self.get_state("relations_local_ts", "0") or 0)
        except (TypeError, ValueError):
            return 0.0

    def mark_relations_synced(self):
        self._set_state("relations_dirty", "0")
        self.conn.commit()

    def doc_created_ms(self) -> dict:
        rows = self.conn.execute(
            "SELECT doc_id, MIN(CAST(substr(hlc,1,instr(hlc,':')-1) AS INTEGER)) AS w "
            "FROM blocks WHERE type NOT IN ('notebook','doc_notebook') GROUP BY doc_id"
        ).fetchall()
        out = {}
        for r in rows:
            if r["doc_id"] and r["doc_id"] != META_DOC_ID:
                out[r["doc_id"]] = int(r["w"] or 0)
        return out

    # ---------------- synced document catalog (metadata only) ----------------

    def _touch_catalog(self, conn):
        conn.execute(
            "INSERT INTO sync_state(key,value) VALUES('catalog_dirty','1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.execute(
            "INSERT INTO sync_state(key,value) VALUES('catalog_local_ts',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(time.time()),),
        )

    def _catalog_entry_from_blocks(self, conn, doc_id):
        root = conn.execute(
            "SELECT * FROM blocks WHERE id=? AND type='doc'", (doc_id,)
        ).fetchone()
        if root is None:
            return None
        try:
            title = str((json.loads(root["content"] or "{}") or {}).get("title") or "")
        except Exception:
            title = ""
        rows = conn.execute("SELECT hlc FROM blocks WHERE doc_id=?", (doc_id,)).fetchall()
        created_ms = None
        updated_ms = 0
        max_hlc = ""
        for r in rows:
            h = r["hlc"] or ""
            if not h:
                continue
            try:
                w = int(hlc_key(h)[0])
            except Exception:
                continue
            if created_ms is None or w < created_ms:
                created_ms = w
            if w > updated_ms:
                updated_ms = w
            if not max_hlc or (hlc_key(h), h) > (hlc_key(max_hlc), max_hlc):
                max_hlc = h
        return {
            "doc_id": doc_id,
            "title": title,
            "order_key": root["order_key"] or "",
            "created_ms": int(created_ms or 0),
            "updated_ms": int(updated_ms or 0),
            "deleted": 1 if root["deleted"] else 0,
            "hlc": max_hlc,
        }

    def _catalog_entry_from_evicted(self, conn, doc_id):
        er = conn.execute(
            "SELECT * FROM evicted_docs WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if er is None:
            return None
        existing = conn.execute("SELECT * FROM doc_catalog WHERE doc_id=?", (doc_id,)).fetchone()
        return {
            "doc_id": doc_id,
            "title": er["title"] or (existing["title"] if existing else ""),
            "order_key": er["order_key"] or (existing["order_key"] if existing else ""),
            "created_ms": int(er["created_ms"] or (existing["created_ms"] if existing else 0)),
            "updated_ms": int(er["updated_ms"] or (existing["updated_ms"] if existing else 0)),
            "deleted": 1 if er["remote_deleted"] else 0,
            "hlc": existing["hlc"] if existing else "",
        }

    def _update_catalog_for_doc(self, conn, doc_id, mark_dirty=False, fallback_hlc=""):
        if not doc_id or doc_id == META_DOC_ID:
            return False
        entry = self._catalog_entry_from_blocks(conn, doc_id)
        if entry is None:
            entry = self._catalog_entry_from_evicted(conn, doc_id)
            if entry is not None and fallback_hlc:
                try:
                    if not entry["hlc"] or (hlc_key(fallback_hlc), fallback_hlc) > (hlc_key(entry["hlc"]), entry["hlc"]):
                        entry["hlc"] = fallback_hlc
                except Exception:
                    pass
        if entry is None:
            return False
        ex = conn.execute("SELECT * FROM doc_catalog WHERE doc_id=?", (doc_id,)).fetchone()
        changed = False
        if ex is None:
            conn.execute(
                "INSERT INTO doc_catalog(doc_id,title,order_key,created_ms,updated_ms,deleted,hlc) "
                "VALUES(?,?,?,?,?,?,?)",
                (entry["doc_id"], entry["title"], entry["order_key"], entry["created_ms"],
                 entry["updated_ms"], entry["deleted"], entry["hlc"]),
            )
            changed = True
        else:
            same = (ex["title"] == entry["title"] and ex["order_key"] == entry["order_key"]
                    and int(ex["created_ms"]) == entry["created_ms"]
                    and int(ex["updated_ms"]) == entry["updated_ms"]
                    and int(ex["deleted"]) == entry["deleted"]
                    and (ex["hlc"] or "") == (entry["hlc"] or ""))
            if not same:
                conn.execute(
                    "UPDATE doc_catalog SET title=?, order_key=?, created_ms=?, updated_ms=?, "
                    "deleted=?, hlc=? WHERE doc_id=?",
                    (entry["title"], entry["order_key"], entry["created_ms"],
                     entry["updated_ms"], entry["deleted"], entry["hlc"], doc_id),
                )
                changed = True
        if mark_dirty and changed:
            self._touch_catalog(conn)
        return changed

    def _migrate_catalog(self):
        """Seed/refresh doc_catalog from local blocks & evicted_docs (marks dirty on new rows)."""
        try:
            doc_ids = [r["doc_id"] for r in self.conn.execute(
                "SELECT DISTINCT doc_id FROM blocks WHERE type='doc'"
            )]
            doc_ids += [r["doc_id"] for r in self.conn.execute("SELECT doc_id FROM evicted_docs")]
            if not doc_ids:
                return
            with self.conn:
                for did in dict.fromkeys(doc_ids):
                    self._update_catalog_for_doc(self.conn, did, mark_dirty=True)
                self._persist_hlc(self.conn)
        except Exception:
            try:
                self.conn.rollback()
            except Exception:
                pass

    def export_catalog(self) -> list:
        return [dict(r) for r in self.conn.execute(
            "SELECT doc_id,title,order_key,created_ms,updated_ms,deleted,hlc "
            "FROM doc_catalog ORDER BY doc_id"
        )]

    def merge_catalog(self, rows, conn=None) -> bool:
        own = conn is None
        conn = conn or self.conn
        changed = False
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            doc_id = str(r.get("doc_id") or "").strip()
            if not doc_id or doc_id == META_DOC_ID:
                continue
            hlc = str(r.get("hlc") or "")
            ex = conn.execute("SELECT hlc FROM doc_catalog WHERE doc_id=?", (doc_id,)).fetchone()
            if ex is not None and not self._rel_newer(hlc, ex["hlc"] or ""):
                continue
            conn.execute(
                "INSERT INTO doc_catalog(doc_id,title,order_key,created_ms,updated_ms,deleted,hlc) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(doc_id) DO UPDATE SET title=excluded.title, "
                "order_key=excluded.order_key, created_ms=excluded.created_ms, "
                "updated_ms=excluded.updated_ms, deleted=excluded.deleted, hlc=excluded.hlc",
                (doc_id, str(r.get("title") or ""), str(r.get("order_key") or ""),
                 int(r.get("created_ms") or 0), int(r.get("updated_ms") or 0),
                 1 if r.get("deleted") else 0, hlc),
            )
            changed = True
        if own and changed:
            conn.commit()
        return changed

    def catalog_dirty(self) -> bool:
        return self.get_state("catalog_dirty", "0") == "1"

    def catalog_local_ts(self) -> float:
        try:
            return float(self.get_state("catalog_local_ts", "0") or 0)
        except (TypeError, ValueError):
            return 0.0

    def mark_catalog_synced(self):
        self._set_state("catalog_dirty", "0")
        self.conn.commit()

    def is_local_doc(self, doc_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM blocks WHERE id=? AND type='doc' AND deleted=0", (doc_id,)
        ).fetchone()
        return row is not None

    def catalog_has_doc(self, doc_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM doc_catalog WHERE doc_id=? AND deleted=0", (doc_id,)
        ).fetchone()
        return row is not None

    def get_catalog_doc(self, doc_id: str):
        row = self.conn.execute("SELECT * FROM doc_catalog WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def list_cloud_only_docs(self) -> list:
        local_ids = {r["id"] for r in self.conn.execute(
            "SELECT id FROM blocks WHERE type='doc' AND deleted=0"
        )}
        evicted = {r["doc_id"]: dict(r) for r in self.conn.execute("SELECT * FROM evicted_docs")}
        out = []
        for r in self.conn.execute("SELECT * FROM doc_catalog ORDER BY order_key, doc_id"):
            did = r["doc_id"]
            if did in local_ids:
                continue
            cat = dict(r)
            ev = evicted.get(did)
            if not ev and cat["deleted"]:
                continue  # permanently deleted, never local
            entry = {
                "id": did,
                "title": cat["title"] or (ev["title"] if ev else "") or "未命名笔记",
                "order_key": cat["order_key"] or (ev["order_key"] if ev else ""),
                "created_ms": int(cat["created_ms"] or (ev["created_ms"] if ev else 0) or 0),
                "updated_ms": int(cat["updated_ms"] or (ev["updated_ms"] if ev else 0) or 0),
                "remote_deleted": bool((ev["remote_deleted"] if ev else 0) or cat["deleted"]),
                "bytes_freed": int(ev["bytes_freed"] or 0) if ev else 0,
                "evicted_at": ev["evicted_at"] if ev else "",
                "explicitly_evicted": ev is not None,
            }
            out.append(entry)
        # evicted docs that somehow lack catalog rows are still shown
        for did, ev in evicted.items():
            if any(x["id"] == did for x in out) or did in local_ids:
                continue
            out.append({
                "id": did, "title": ev["title"] or "未命名笔记",
                "order_key": ev["order_key"] or "",
                "created_ms": int(ev.get("created_ms") or 0),
                "updated_ms": int(ev.get("updated_ms") or 0),
                "remote_deleted": bool(ev.get("remote_deleted")),
                "bytes_freed": int(ev.get("bytes_freed") or 0),
                "evicted_at": ev.get("evicted_at") or "",
                "explicitly_evicted": True,
            })
        out.sort(key=lambda d: (d.get("order_key") or "", d["id"]))
        return out

    def doc_sync_overview(self) -> dict:
        """Per-document pending op counts and last upload (sync) timestamp.

        Returns {"pending": {doc_id: count}, "last_synced": {doc_id: epoch_seconds}}.
        A document "synced" time is the upload time of the newest segment that
        carried any of this device's ops for that document.
        """
        pending = {}
        for r in self.conn.execute(
            "SELECT json_extract(lo.payload, '$.doc_id') AS doc_id, COUNT(*) AS c "
            "FROM ops_local lo LEFT JOIN segments_local sl ON sl.remote_name = lo.sealed_in "
            "WHERE lo.sealed_in IS NULL OR sl.state IS NULL OR sl.state <> 'uploaded' "
            "GROUP BY doc_id"
        ).fetchall():
            if r["doc_id"]:
                pending[r["doc_id"]] = int(r["c"] or 0)
        last_synced = {}
        for r in self.conn.execute(
            "SELECT json_extract(lo.payload, '$.doc_id') AS doc_id, "
            "MAX(sl.uploaded_at) AS t "
            "FROM ops_local lo JOIN segments_local sl ON sl.remote_name = lo.sealed_in "
            "WHERE sl.state = 'uploaded' AND json_extract(lo.payload, '$.doc_id') IS NOT NULL "
            "GROUP BY doc_id"
        ).fetchall():
            t = float(r["t"] or 0)
            if r["doc_id"] and t > 0:
                last_synced[r["doc_id"]] = t
        return {"pending": pending, "last_synced": last_synced}

    def move_block(self, block_id: str, parent_id: str = None, after_id: str = None):
        with self.conn:
            row = self._require_block(block_id)
            if row["deleted"]:
                raise ValueError("block is deleted")
            b = row_to_block(row)
            parent = parent_id or b["parent_id"]
            order = self._order_for_new(self.conn, b["doc_id"], parent, after_id, exclude_id=block_id)
            b["parent_id"] = parent
            b["order_key"] = order
            self._emit_local_op(self.conn, "put", b)
            return b

    # ---------------- conflict resolution ----------------

    def resolve_conflict(self, copy_id: str, action: str, merged_text: str = None):
        """Resolve a conflict-copy block produced by a concurrent pull.

        action:
          keep_original : discard the copy (delete copy block)
          use_copy      : original content <- copy content, delete copy
          keep_both     : strip conflict markers from copy (keep both blocks)
          merge         : original content text <- merged_text, delete copy
        """
        with self.conn:
            crow = self._require_block(copy_id)
            if crow["deleted"]:
                raise ValueError("conflict copy is already resolved/deleted")
            copy = row_to_block(crow)
            original_id = copy["props"].get("conflict_copy_of")
            if not original_id:
                raise ValueError("block is not a conflict copy")
            orow = self._require_block(original_id)
            orig = row_to_block(orow)
            if action == "keep_original":
                self._emit_local_op(self.conn, "del", {**copy, "deleted": True})
            elif action == "use_copy":
                new_orig = dict(orig)
                new_orig["content"] = copy["content"]
                new_orig["deleted"] = False
                self._emit_local_op(self.conn, "put", new_orig)
                self._emit_local_op(self.conn, "del", {**copy, "deleted": True})
            elif action == "keep_both":
                props = {k: v for k, v in copy["props"].items()
                         if k not in ("conflict_copy_of", "conflict_copy_hlc")}
                new_copy = dict(copy)
                new_copy["props"] = props
                self._emit_local_op(self.conn, "put", new_copy)
            elif action == "merge":
                content = dict(orig["content"])
                if merged_text is not None:
                    content["text"] = merged_text
                new_orig = dict(orig)
                new_orig["content"] = content
                new_orig["deleted"] = False
                self._emit_local_op(self.conn, "put", new_orig)
                self._emit_local_op(self.conn, "del", {**copy, "deleted": True})
            else:
                raise ValueError(f"unknown conflict action: {action}")
            return {"copy_id": copy_id, "original_id": original_id, "action": action}

    # ---------------- local-only delete (evict) / cloud restore ----------------

    def is_evicted(self, doc_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM evicted_docs WHERE doc_id=?", (doc_id,)
        ).fetchone()
        return row is not None

    def evicted_doc_ids(self):
        return [r["doc_id"] for r in self.conn.execute("SELECT doc_id FROM evicted_docs")]

    def list_evicted_docs(self):
        rows = self.conn.execute(
            "SELECT * FROM evicted_docs ORDER BY order_key, doc_id"
        ).fetchall()
        return [dict(r) for r in rows]

    def pending_ops_for_doc(self, doc_id: str) -> int:
        """Local ops of this document that are not yet sealed into an uploaded segment."""
        row = self.conn.execute(
            """SELECT COUNT(*) AS c FROM ops_local lo
               LEFT JOIN segments_local sl ON sl.remote_name = lo.sealed_in
               WHERE json_extract(lo.payload, '$.doc_id') = ?
                 AND (lo.sealed_in IS NULL OR sl.state IS NULL OR sl.state <> 'uploaded')""",
            (doc_id,),
        ).fetchone()
        return int(row["c"] if row else 0)

    def evict_doc(self, doc_id: str) -> int:
        """Remove a document's local copy only (blocks/history/search index).

        The document stays intact in the cloud and on other devices; it can be
        re-fetched later via SyncEngine.restore_doc(). Returns the approximate
        number of bytes freed locally.
        """
        conn = self.conn
        with conn:
            row = conn.execute(
                "SELECT * FROM blocks WHERE id=? AND type='doc'", (doc_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"document not found: {doc_id}")
            if row["deleted"]:
                raise ValueError("document is deleted")
            if self.is_evicted(doc_id):
                raise ValueError("document is already evicted")
            if self.pending_ops_for_doc(doc_id) > 0:
                raise ValueError("该文档有尚未推送的本地改动，请先推送后再释放本地空间")
            blk = conn.execute(
                "SELECT COALESCE(SUM(length(content)+length(props)+length(hlc)+length(src_deps)),0) AS n "
                "FROM blocks WHERE doc_id=?", (doc_id,)
            ).fetchone()
            hist = conn.execute(
                "SELECT COALESCE(SUM(length(content)+length(props)),0) AS n "
                "FROM block_history WHERE doc_id=?", (doc_id,)
            ).fetchone()
            upd = conn.execute(
                "SELECT MAX(CAST(substr(hlc,1,instr(hlc,':')-1) AS INTEGER)) AS w "
                "FROM blocks WHERE doc_id=?", (doc_id,)
            ).fetchone()
            updated_ms = int(upd["w"] or 0) if upd else 0
            cre = conn.execute(
                "SELECT MIN(CAST(substr(hlc,1,instr(hlc,':')-1) AS INTEGER)) AS w "
                "FROM blocks WHERE doc_id=?", (doc_id,)
            ).fetchone()
            created_ms = int(cre["w"] or 0) if cre else 0
            freed = int(blk["n"] or 0) + int(hist["n"] or 0)
            conn.execute(
                "DELETE FROM search_fts WHERE rowid IN (SELECT id FROM search_meta WHERE doc_id=?)",
                (doc_id,),
            )
            conn.execute("DELETE FROM search_meta WHERE doc_id=?", (doc_id,))
            old_eids = [
                int(r["element_id"]) for r in conn.execute(
                    "SELECT DISTINCT element_id FROM element_occurrences WHERE doc_id=?",
                    (doc_id,),
                )
            ]
            conn.execute("DELETE FROM element_occurrences WHERE doc_id=?", (doc_id,))
            conn.execute("DELETE FROM blocks WHERE doc_id=?", (doc_id,))
            self._cleanup_elements(conn, old_eids)
            conn.execute("DELETE FROM block_history WHERE doc_id=?", (doc_id,))
            title = ""
            try:
                title = str(json.loads(row["content"]).get("title", "") or "")
            except Exception:
                title = ""
            conn.execute(
                "INSERT INTO evicted_docs(doc_id,title,order_key,evicted_at,remote_deleted,bytes_freed,updated_ms,created_ms) "
                "VALUES(?,?,?,?,0,?,?,?) "
                "ON CONFLICT(doc_id) DO UPDATE SET title=excluded.title, order_key=excluded.order_key, "
                "evicted_at=excluded.evicted_at, remote_deleted=0, bytes_freed=excluded.bytes_freed, "
                "updated_ms=excluded.updated_ms, created_ms=excluded.created_ms",
                (doc_id, title, row["order_key"] or "", utcnow(), freed, updated_ms, created_ms),
            )
            self._update_catalog_for_doc(conn, doc_id, mark_dirty=False)
        return freed

    # ---------------- local queries ----------------

    def get_block(self, block_id: str):
        row = self.conn.execute("SELECT * FROM blocks WHERE id=?", (block_id,)).fetchone()
        return row_to_block(row) if row else None

    def list_docs(self):
        rows = self.conn.execute(
            "SELECT * FROM blocks WHERE type='doc' AND parent_id IS NULL AND deleted=0 "
            "ORDER BY order_key, id"
        ).fetchall()
        return [row_to_block(r) for r in rows]

    def list_children(self, doc_id: str, parent_id: str = None):
        parent = parent_id or doc_id
        rows = self.conn.execute(
            "SELECT * FROM blocks WHERE doc_id=? AND parent_id=? AND deleted=0 ORDER BY order_key, id",
            (doc_id, parent),
        ).fetchall()
        return [row_to_block(r) for r in rows]

    def list_blocks(self, doc_id: str):
        rows = self.conn.execute(
            "SELECT * FROM blocks WHERE doc_id=? AND deleted=0 AND id<>? ORDER BY order_key, id",
            (doc_id, doc_id),
        ).fetchall()
        return [row_to_block(r) for r in rows]

    def list_history(self, block_id: str = None):
        if block_id:
            rows = self.conn.execute(
                "SELECT * FROM block_history WHERE block_id=? ORDER BY id", (block_id,)
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM block_history ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # ---------------- merge (LWW per block + conflict copies) ----------------

    def _save_history(self, conn, block: dict, reason: str, hlc: str):
        conn.execute(
            "INSERT INTO block_history(block_id,doc_id,hlc,content,props,reason,saved_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                block["id"], block["doc_id"], hlc,
                json.dumps(block["content"], ensure_ascii=False),
                json.dumps(block["props"], ensure_ascii=False),
                reason, utcnow(),
            ),
        )

    def _create_conflict_copy(self, conn, loser: dict, source_id: str, loser_hlc: str):
        if loser["type"] == "doc" or loser["deleted"]:
            return None
        doc_id = loser["doc_id"]
        doc = conn.execute("SELECT 1 FROM blocks WHERE id=? AND deleted=0", (doc_id,)).fetchone()
        if not doc:
            return None
        parent = doc_id
        last = conn.execute(
            "SELECT order_key FROM blocks WHERE doc_id=? AND parent_id=? AND deleted=0 "
            "ORDER BY order_key DESC, id DESC LIMIT 1",
            (doc_id, parent),
        ).fetchone()
        order = key_between(last["order_key"] if last else None, None)
        props = dict(loser["props"])
        props.update({"conflict_copy_of": source_id, "conflict_copy_hlc": loser_hlc})
        nb = {
            "id": new_id(self.dev_id), "doc_id": doc_id, "parent_id": parent,
            "order_key": order, "type": loser["type"], "content": loser["content"],
            "props": props, "deleted": False,
        }
        self._emit_local_op(conn, "put", nb)
        return nb["id"]

    def _merge_op(self, conn, op: dict) -> dict:
        res = self._merge_op_inner(conn, op)
        inc = op.get("block") or {}
        doc_id = inc.get("doc_id")
        if doc_id and doc_id != META_DOC_ID:
            self._update_catalog_for_doc(conn, doc_id, mark_dirty=False,
                                         fallback_hlc=op.get("hlc") or "")
        return res

    def _merge_op_inner(self, conn, op: dict) -> dict:
        dev = op["dev"]
        seq = int(op["seq"])
        hlc = op["hlc"]
        deps = {k: int(v) for k, v in (op.get("deps") or {}).items()}
        inc = normalize_block(op["block"])

        # Evicted (local-only deleted) documents are not stored locally; still
        # track their title / cloud-deleted state for the "仅云端" list entry.
        ev = conn.execute(
            "SELECT 1 FROM evicted_docs WHERE doc_id=?", (inc["doc_id"],)
        ).fetchone()
        if ev:
            wall = hlc_key(hlc)[0] if hlc else 0
            conn.execute(
                "UPDATE evicted_docs SET updated_ms=MAX(updated_ms, ?) WHERE doc_id=?",
                (wall, inc["doc_id"]),
            )
            if inc["id"] == inc["doc_id"] and inc["type"] == "doc":
                title = str((inc.get("content") or {}).get("title", "") or "")
                conn.execute(
                    "UPDATE evicted_docs SET title=?, order_key=?, remote_deleted=? WHERE doc_id=?",
                    (title, inc["order_key"] or "", 1 if inc["deleted"] else 0, inc["doc_id"]),
                )
            return {"action": "evicted_skipped"}

        row = conn.execute("SELECT * FROM blocks WHERE id=?", (inc["id"],)).fetchone()
        if row is None:
            self._upsert(conn, inc, hlc, dev, seq, deps)
            return {"action": "insert"}

        local = row_to_block(row)
        local_deps = json.loads(row["src_deps"] or "{}")
        local_hlc = row["hlc"]
        local_dev = row["src_dev"]
        local_seq = row["src_seq"]
        same = local == inc

        if local_dev == dev:
            inc_dom = seq > local_seq
            loc_dom = local_seq > seq
            concurrent = False
        else:
            inc_dom = int(deps.get(local_dev, 0)) >= local_seq
            loc_dom = int(local_deps.get(dev, 0)) >= seq
            concurrent = not inc_dom and not loc_dom

        if inc_dom and not loc_dom:
            winner = "inc"
        elif loc_dom and not inc_dom:
            winner = "loc"
        elif inc_dom and loc_dom:
            # Both claim to dominate each other (shouldn't happen) -> deterministic tie-break.
            winner = "inc" if (hlc_key(hlc), dev, seq) > (hlc_key(local_hlc), local_dev, local_seq) else "loc"
        else:
            winner = "inc" if (hlc_key(hlc), dev, seq) > (hlc_key(local_hlc), local_dev, local_seq) else "loc"

        if winner == "loc":
            if same:
                return {"action": "same"}
            # Incoming lost.
            reason = "conflict" if concurrent else "stale_remote"
            self._save_history(conn, inc, reason, hlc)
            copied = None
            # Our own in-flight op lost against remote state (e.g. replay after snapshot adopt).
            if concurrent and dev == self.dev_id and not inc["deleted"]:
                copied = self._create_conflict_copy(conn, inc, inc["id"], hlc)
            return {"action": "kept_local", "conflict_copy": copied}

        # incoming wins
        if same:
            self._upsert(conn, inc, hlc, dev, seq, deps)
            return {"action": "same"}
        reason = "conflict" if concurrent else "superseded"
        self._save_history(conn, local, reason, local_hlc)
        copied = None
        # Our own local edit lost against a winning remote op -> preserve it as a conflict copy.
        if concurrent and local_dev == self.dev_id and not local["deleted"]:
            copied = self._create_conflict_copy(conn, local, inc["id"], local_hlc)
        self._upsert(conn, inc, hlc, dev, seq, deps)
        return {"action": "updated", "conflict_copy": copied}

    # ---------------- snapshot helpers ----------------

    def _replay_local_ops(self, conn, after_seq: int):
        rows = conn.execute(
            "SELECT * FROM ops_local WHERE seq > ? ORDER BY seq", (after_seq,)
        ).fetchall()
        for r in rows:
            op = {
                "dev": self.dev_id,
                "seq": r["seq"],
                "hlc": r["hlc"],
                "kind": r["kind"],
                "block": json.loads(r["payload"]),
                "deps": json.loads(r["deps"] or "{}"),
            }
            self._merge_op(conn, op)
