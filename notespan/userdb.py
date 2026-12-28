"""User database: SQL console over metadata views + table blocks + custom tables.

Every SQL run happens in a throw-away in-memory SQLite DB (never the workspace DB):
- metadata (docs/notebooks/projects/...) and document table blocks are loaded as
  read-only-ish tables/views (writes to them are denied by an authorizer);
- user-created custom tables are loaded as real tables; allowed DML/DDL on them
  is persisted back to the workspace `custom_tables` table (synced metadata, HLC LWW);
- SELECT results are returned as JSON rows.
"""
import json
import re
import sqlite3
import time
import uuid

from .hlc import hlc_key
from .tables import normalize_table

RESERVED_NAMES = {
    "docs", "notebooks", "doc_notebooks", "doc_catalog", "projects", "milestones",
    "milestone_docs", "checkins", "milestone_logs", "table_blocks",
}
IDENT_RE = re.compile(r"^[A-Za-z_一-鿿][A-Za-z0-9_一-鿿]{0,40}$")
FORBIDDEN_SQL_RE = re.compile(
    r"\b(attach|detach|pragma|vacuum|load_extension|readfile|writefile|fts3_tokenizer)\b",
    re.I,
)
MAX_ROWS = 2000


def _new_id():
    return f"tbl-{uuid.uuid4().hex[:10]}"


def _now_ms():
    return int(time.time() * 1000)


def _quote(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def _safe_table_name(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_一-鿿]+", "_", str(name or "").strip()).strip("_")
    if not s:
        return ""
    if not re.match(r"^[A-Za-z_一-鿿]", s):
        s = "t_" + s
    return s[:48]


def dirty(ws) -> bool:
    return ws.get_state("userdb_dirty", "0") == "1"


def local_ts(ws) -> float:
    try:
        return float(ws.get_state("userdb_local_ts", "0") or 0)
    except (TypeError, ValueError):
        return 0.0


def _touch(ws, conn):
    conn.execute(
        "INSERT INTO sync_state(key,value) VALUES('userdb_dirty','1') "
        "ON CONFLICT(key) DO UPDATE SET value='1'"
    )
    conn.execute(
        "INSERT INTO sync_state(key,value) VALUES('userdb_local_ts',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(time.time()),),
    )


def mark_synced(ws):
    ws._set_state("userdb_dirty", "0")
    ws.conn.commit()


def export_all(ws) -> list:
    return [dict(r) for r in ws.conn.execute(
        "SELECT id,name,columns_json,rows_json,created_ms,updated_ms,hlc,deleted "
        "FROM custom_tables ORDER BY id"
    )]


def merge_all(ws, rows, conn=None) -> bool:
    own = conn is None
    conn = conn or ws.conn
    changed = False
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        tid = str(r.get("id") or "").strip()
        if not tid:
            continue
        hlc = str(r.get("hlc") or "")
        ex = conn.execute("SELECT hlc FROM custom_tables WHERE id=?", (tid,)).fetchone()
        if ex is not None:
            old = ex["hlc"] or ""
            if old and (not hlc or (hlc_key(hlc), hlc) <= (hlc_key(old), old)):
                continue
        cols = r.get("columns_json")
        rows_j = r.get("rows_json")
        if not isinstance(cols, str):
            cols = json.dumps(cols or [], ensure_ascii=False)
        if not isinstance(rows_j, str):
            rows_j = json.dumps(rows_j or [], ensure_ascii=False)
        conn.execute(
            "INSERT INTO custom_tables(id,name,columns_json,rows_json,created_ms,updated_ms,hlc,deleted) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, "
            "columns_json=excluded.columns_json, rows_json=excluded.rows_json, "
            "updated_ms=excluded.updated_ms, hlc=excluded.hlc, deleted=excluded.deleted",
            (tid, str(r.get("name") or ""), cols, rows_j,
             int(r.get("created_ms") or 0), int(r.get("updated_ms") or 0),
             hlc, 1 if r.get("deleted") else 0),
        )
        changed = True
    if own and changed:
        conn.commit()
    return changed


# ---------------- schema loading helpers ----------------

def _collect_meta(ws) -> dict:
    """Return the same metadata tables as /api/meta/tables plus table blocks."""
    from .app import meta_tables_payload  # late import to avoid cycles
    return meta_tables_payload(ws)


def _table_block_rows(ws):
    """List (block_id, doc_id, doc_title, table_dict, updated_ms) for all table blocks."""
    out = []
    titles = {}
    for r in ws.conn.execute("SELECT id, content FROM blocks WHERE type='doc' AND deleted=0"):
        try:
            titles[r["id"]] = str((json.loads(r["content"] or "{}") or {}).get("title") or "") or "未命名笔记"
        except Exception:
            titles[r["id"]] = "未命名笔记"
    for r in ws.conn.execute(
        "SELECT * FROM blocks WHERE type='table' AND deleted=0 ORDER BY doc_id, order_key, id"
    ):
        try:
            content = json.loads(r["content"] or "{}")
        except Exception:
            content = {}
        table = normalize_table(content.get("table"))
        out.append({
            "id": r["id"], "doc_id": r["doc_id"],
            "doc_title": titles.get(r["doc_id"], ""),
            "name": str((content.get("table") or {}).get("name") or "").strip(),
            "table": table,
            "updated_ms": int(hlc_key(r["hlc"])[0]) if r["hlc"] else 0,
        })
    return out


def _load_meta_tables(conn):
    """Create metadata tables as regular tables in the throw-away memory DB."""
    def create(name, cols, rows):
        col_defs = ", ".join(f"{_quote(c)}" for c in cols)
        conn.execute(f"CREATE TABLE {_quote(name)} ({col_defs})")
        if rows:
            ph = ",".join("?" for _ in cols)
            conn.executemany(
                f"INSERT INTO {_quote(name)} VALUES ({ph})",
                [[_to_sql_val(r.get(c)) for c in cols] for r in rows],
            )

    # docs / notebooks etc are built by caller with access to ws; placeholder
    return create


def _to_sql_val(v):
    if isinstance(v, (str, int, float)) or v is None:
        return v
    if isinstance(v, bool):
        return 1 if v else 0
    return json.dumps(v, ensure_ascii=False)


def _from_sql_val(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v


def _build_memory_db(ws):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    def create(name, cols, rows):
        col_defs = ", ".join(_quote(c) for c in cols)
        conn.execute(f"CREATE TABLE {_quote(name)} ({col_defs})")
        if rows:
            ph = ",".join("?" for _ in cols)
            conn.executemany(
                f"INSERT INTO {_quote(name)} VALUES ({ph})",
                [[_to_sql_val(r.get(c)) for c in cols] for r in rows],
            )

    meta = _collect_meta(ws)
    # metadata tables (renamed with stable snake_case columns)
    docs = meta.get("docs", {})
    create("docs", ["id", "title", "notebooks", "state", "created_ms", "updated_ms", "sync_policy"],
           docs.get("rows", []))
    nbs = meta.get("notebooks", {})
    create("notebooks", ["id", "name", "kind", "docs", "created_at"], nbs.get("rows", []))
    # document folders relations
    rels = ws.export_relations()
    create("doc_notebooks", ["doc_id", "notebook_id", "deleted"],
           [{**r, "deleted": int(r.get("deleted") or 0)} for r in rels["doc_notebooks"]])
    create("doc_catalog", ["doc_id", "title", "order_key", "created_ms", "updated_ms", "deleted"],
           [{**r, "deleted": int(r.get("deleted") or 0)} for r in ws.export_catalog()])
    projects = meta.get("projects", {})
    create("projects", ["id", "name", "description", "color", "status", "start_ms", "end_ms",
                        "created_ms", "updated_ms", "milestone_count", "done_count", "progress",
                        "last_checkin", "checkin_streak"],
           projects.get("rows", []))
    ms = meta.get("milestones", {})
    create("milestones", ["id", "project_id", "title", "description", "due_ms", "status",
                          "progress", "order_key", "updated_ms"],
           [{**r, "description": r.get("description", ""), "progress": r.get("progress", 0)}
            for r in ws.conn.execute("SELECT id,project_id,title,description,due_ms,status,progress,order_key,updated_ms "
                                     "FROM milestones WHERE deleted=0")])
    create("milestone_docs", ["milestone_id", "doc_id", "deleted"],
           [{"milestone_id": r["milestone_id"], "doc_id": r["doc_id"], "deleted": int(r["deleted"])}
            for r in ws.conn.execute("SELECT milestone_id,doc_id,deleted FROM milestone_docs")])
    create("checkins", ["id", "project_id", "milestone_id", "date", "note", "minutes", "deleted"],
           [dict(r) for r in ws.conn.execute(
               "SELECT id,project_id,milestone_id,date,note,minutes,deleted FROM checkins")])
    create("milestone_logs", ["id", "milestone_id", "progress", "note", "created_ms", "deleted"],
           [dict(r) for r in ws.conn.execute(
               "SELECT id,milestone_id,progress,note,created_ms,deleted FROM milestone_logs")])

    # document table blocks: summary table + per-block table
    blocks = _table_block_rows(ws)
    summary = []
    for b in blocks:
        summary.append({
            "id": b["id"], "doc_id": b["doc_id"], "doc_title": b["doc_title"],
            "name": b["name"], "columns_json": json.dumps(b["table"]["columns"], ensure_ascii=False),
            "rows_json": json.dumps(b["table"]["rows"], ensure_ascii=False),
            "row_count": len(b["table"]["rows"]), "updated_ms": b["updated_ms"],
        })
    create("table_blocks", ["id", "doc_id", "doc_title", "name", "columns_json",
                            "rows_json", "row_count", "updated_ms"], summary)
    used_names = set(RESERVED_NAMES)
    for idx, b in enumerate(blocks, start=1):
        base = _safe_table_name(b["name"]) or _safe_table_name(f"{b['doc_title']}_表{idx}") or f"block_{idx}"
        name = base
        k = 2
        while name in used_names:
            name = f"{base}_{k}"
            k += 1
        used_names.add(name)
        cols = [c["name"] for c in b["table"]["columns"]]
        # ensure unique column names
        seen = set()
        uniq = []
        for ci, c in enumerate(cols):
            cn = str(c or f"col{ci + 1}")
            while cn in seen:
                cn = f"{cn}_{ci + 1}"
            seen.add(cn)
            uniq.append(cn)
        row_objs = []
        for row in b["table"]["rows"]:
            vals = []
            for col in b["table"]["columns"]:
                v = row["cells"].get(col["id"])
                if col["type"] == "checkbox":
                    v = 1 if v else 0
                vals.append(v if v is not None else "")
            row_objs.append(vals)
        col_defs = ", ".join(_quote(c) for c in uniq)
        conn.execute(f"CREATE TABLE {_quote(name)} ({col_defs})")
        if row_objs:
            ph = ",".join("?" for _ in uniq)
            conn.executemany(
                f"INSERT INTO {_quote(name)} VALUES ({ph})",
                [[_to_sql_val(v) for v in vals] for vals in row_objs],
            )

    # user-defined custom tables (real, writable)
    custom = {}
    for r in ws.conn.execute(
        "SELECT * FROM custom_tables WHERE deleted=0 ORDER BY updated_ms, id"
    ):
        tname = str(r["name"] or "").strip()
        if not IDENT_RE.match(tname) or tname in RESERVED_NAMES:
            continue
        try:
            cols = json.loads(r["columns_json"] or "[]")
            rows = json.loads(r["rows_json"] or "[]")
        except Exception:
            continue
        if not isinstance(cols, list) or not cols:
            continue
        col_names = []
        for i, c in enumerate(cols):
            cn = str(c.get("name") if isinstance(c, dict) else c or f"col{i + 1}")
            if not cn or cn in col_names:
                cn = f"{cn}_{i + 1}"
            col_names.append(cn)
        # replace if duplicate name (newer hlc already wins by order)
        try:
            conn.execute(f"DROP TABLE IF EXISTS {_quote(tname)}")
            conn.execute(f"CREATE TABLE {_quote(tname)} ({', '.join(_quote(c) for c in col_names)})")
            if rows:
                ph = ",".join("?" for _ in col_names)
                conn.executemany(
                    f"INSERT INTO {_quote(tname)} VALUES ({ph})",
                    [[_to_sql_val(v) for v in (row if isinstance(row, list) else [])][:len(col_names)]
                     + [None] * max(0, len(col_names) - len(row if isinstance(row, list) else []))
                     for row in rows],
                )
        except Exception:
            continue
        custom[tname] = {"id": r["id"], "columns": col_names}

    conn.commit()
    return conn, custom


def _allow_all(*_args):
    return sqlite3.SQLITE_OK


def _exec_one(conn, custom_names, allowed_new, sql):
    """Run one SQL statement with authorizer; returns (kind, columns, rows, rowcount)."""
    stmt_kind = None

    def auth(action, arg1, arg2, dbname, source):
        nonlocal stmt_kind
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                      sqlite3.SQLITE_RECURSIVE, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_CREATE_TABLE:
            if arg1 and str(arg1).lower().startswith("sqlite_"):
                return sqlite3.SQLITE_DENY
            name = str(arg1 or "")
            if name in RESERVED_NAMES:
                return sqlite3.SQLITE_DENY
            if not IDENT_RE.match(name):
                return sqlite3.SQLITE_DENY
            allowed_new.add(name)
            stmt_kind = "exec"
            return sqlite3.SQLITE_OK
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                      sqlite3.SQLITE_DROP_TABLE):
            if action != sqlite3.SQLITE_DROP_TABLE and str(arg1 or "") in (
                    "sqlite_master", "sqlite_schema"):
                return sqlite3.SQLITE_OK
            stmt_kind = "exec"
            name = str(arg1 or "")
            if name in custom_names or name in allowed_new:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        # everything else (ATTACH/PRAGMA/ALTER/CREATE_VIEW/CREATE_INDEX/...) denied
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(auth)
    try:
        cur = conn.execute(sql)
        if cur.description:
            cols = [d[0] for d in cur.description]
            rows = [[_from_sql_val(v) for v in r] for r in cur.fetchmany(MAX_ROWS)]
            return "select", cols, rows, len(rows)
        return "exec", [], [], cur.rowcount if cur.rowcount is not None else 0
    finally:
        conn.set_authorizer(_allow_all)


def run_sql(ws, sql: str, max_rows: int = 500):
    sql = str(sql or "").strip()
    if not sql:
        raise ValueError("请输入 SQL")
    if FORBIDDEN_SQL_RE.search(sql):
        raise ValueError("不允许的 SQL 关键字")
    conn, custom = _build_memory_db(ws)
    custom_names = set(custom.keys())
    allowed_new = set()
    results = []
    exec_changed = False
    try:
        # Split statements with sqlite3.complete_statement
        buf = ""
        statements = []
        for ch in sql:
            buf += ch
            if ch == ";" and sqlite3.complete_statement(buf):
                statements.append(buf.strip())
                buf = ""
        if buf.strip():
            statements.append(buf.strip())
        if not statements:
            raise ValueError("请输入 SQL")
        for stmt in statements:
            # quick SELECT detection for output kind (auth will also classify)
            kind, cols, rows, count = _exec_one(conn, custom_names, allowed_new, stmt)
            if kind == "select":
                results.append({"columns": cols, "rows": rows[:max_rows], "row_count": count})
        # persist custom tables if DDL/DML happened
        if allowed_new or any(r["columns"] == [] for r in results) or _looks_like_write(sql):
            if _looks_like_write(sql):
                exec_changed = True
        # collect writable custom tables in memory
        current_tables = {}
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            name = r["name"]
            if name in RESERVED_NAMES:
                continue
            if name not in custom_names and name not in allowed_new:
                # table blocks/base tables not writable/persisted
                continue
            cols = []
            for ci in conn.execute(f"PRAGMA table_info({_quote(name)})").fetchall():
                cols.append({"name": ci["name"], "type": ci["type"] or "TEXT"})
            rows = []
            try:
                for row in conn.execute(f"SELECT * FROM {_quote(name)}").fetchall():
                    rows.append([_from_sql_val(v) for v in row])
            except Exception:
                rows = []
            current_tables[name] = (cols, rows)
        # determine changes
        existing = {r["name"]: dict(r) for r in ws.conn.execute(
            "SELECT * FROM custom_tables WHERE deleted=0"
        )}
        hlc = ws.hlc.now()
        now = _now_ms()
        changed = False
        with ws.conn:
            for name, (cols, rows) in current_tables.items():
                cols_j = json.dumps(cols, ensure_ascii=False)
                rows_j = json.dumps(rows, ensure_ascii=False)[:2_000_000]
                ex = existing.get(name)
                if ex is not None:
                    if ex["columns_json"] == cols_j and ex["rows_json"] == rows_j:
                        continue
                    ws.conn.execute(
                        "UPDATE custom_tables SET columns_json=?, rows_json=?, updated_ms=?, hlc=? WHERE id=?",
                        (cols_j, rows_j, now, hlc, ex["id"]),
                    )
                else:
                    ws.conn.execute(
                        "INSERT INTO custom_tables(id,name,columns_json,rows_json,"
                        "created_ms,updated_ms,hlc,deleted) VALUES(?,?,?,?,?,?,?,0)",
                        (_new_id(), name, cols_j, rows_j, now, now, hlc),
                    )
                changed = True
            # dropped custom tables
            for name, ex in existing.items():
                if name in current_tables or name not in custom_names:
                    continue
                ws.conn.execute(
                    "UPDATE custom_tables SET deleted=1, updated_ms=?, hlc=? WHERE id=?",
                    (now, hlc, ex["id"]),
                )
                changed = True
            if changed:
                _touch(ws, ws.conn)
                ws._persist_hlc(ws.conn)
        out = {
            "kind": "select" if results else "exec",
            "changed": changed,
        }
        if results:
            out["result"] = results[-1]
        else:
            out["message"] = f"执行成功（影响 {max(0, count)} 行）" if statements else "执行成功"
        return out
    finally:
        conn.close()


def _looks_like_write(sql: str) -> bool:
    s = sql.lstrip().upper()
    return any(s.startswith(k) for k in (
        "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "REPLACE", "ALTER", "WITH"
    ))


def schema_list(ws) -> dict:
    """Available SQL table names and columns for the console hint."""
    conn, custom = _build_memory_db(ws)
    try:
        tables = {}
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall():
            name = r["name"]
            cols = [ci["name"] for ci in conn.execute(f"PRAGMA table_info({_quote(name)})").fetchall()]
            tables[name] = cols
        return {"tables": tables, "custom": sorted(custom.keys())}
    finally:
        conn.close()
