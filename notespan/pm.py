"""Project management metadata: projects / milestones / linked docs / check-ins / progress logs.

All tables are synced through the per-device metadata file (HLC LWW per row + tombstones),
same as notebooks/catalog. Functions here operate on a Workspace + sqlite connection.
"""
import json
import time
import uuid
from datetime import date, datetime, timedelta, timezone

from .hlc import hlc_key
from .order import key_between

PROJECT_STATUSES = ("active", "paused", "done", "archived")
MILESTONE_STATUSES = ("todo", "doing", "done", "blocked")

TABLE_SPECS = {
    "projects": {
        "columns": ["id", "name", "description", "color", "status", "start_ms", "end_ms",
                    "created_ms", "updated_ms", "hlc", "deleted"],
        "pk": ["id"],
    },
    "milestones": {
        "columns": ["id", "project_id", "title", "description", "due_ms", "status",
                    "progress", "order_key", "created_ms", "updated_ms", "hlc", "deleted"],
        "pk": ["id"],
    },
    "milestone_docs": {
        "columns": ["milestone_id", "doc_id", "order_key", "hlc", "deleted"],
        "pk": ["milestone_id", "doc_id"],
    },
    "checkins": {
        "columns": ["id", "project_id", "milestone_id", "date", "note", "minutes",
                    "created_ms", "hlc", "deleted"],
        "pk": ["id"],
    },
    "milestone_logs": {
        "columns": ["id", "milestone_id", "progress", "note", "created_ms", "hlc", "deleted"],
        "pk": ["id"],
    },
}


def _new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def _now_ms():
    return int(time.time() * 1000)


def _today(offset_days=0):
    return (date.today() + timedelta(days=offset_days)).isoformat()


def _newer(new_hlc, old_hlc):
    if not old_hlc:
        return bool(new_hlc)
    if not new_hlc or new_hlc == old_hlc:
        return False
    try:
        return (hlc_key(new_hlc), new_hlc) > (hlc_key(old_hlc), old_hlc)
    except Exception:
        return new_hlc > old_hlc


def _touch(ws, conn):
    conn.execute(
        "INSERT INTO sync_state(key,value) VALUES('pm_dirty','1') "
        "ON CONFLICT(key) DO UPDATE SET value='1'"
    )
    conn.execute(
        "INSERT INTO sync_state(key,value) VALUES('pm_local_ts',?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(time.time()),),
    )


def pm_dirty(ws) -> bool:
    return ws.get_state("pm_dirty", "0") == "1"


def pm_local_ts(ws) -> float:
    try:
        return float(ws.get_state("pm_local_ts", "0") or 0)
    except (TypeError, ValueError):
        return 0.0


def mark_pm_synced(ws):
    ws._set_state("pm_dirty", "0")
    ws.conn.commit()


# ---------------- sync helpers ----------------

def export_all(ws) -> dict:
    out = {}
    for tbl, spec in TABLE_SPECS.items():
        cols = ",".join(spec["columns"])
        out[tbl] = [dict(r) for r in ws.conn.execute(
            f"SELECT {cols} FROM {tbl} ORDER BY {','.join(spec['pk'])}"
        )]
    return out


def merge_all(ws, data, conn=None) -> bool:
    own = conn is None
    conn = conn or ws.conn
    changed = False
    for tbl, spec in TABLE_SPECS.items():
        rows = (data or {}).get(tbl) or []
        if not isinstance(rows, list):
            continue
        cols = spec["columns"]
        pk = spec["pk"]
        for r in rows:
            if not isinstance(r, dict):
                continue
            vals = {c: r.get(c) for c in cols}
            if any(vals[k] in (None, "") for k in pk if k != "milestone_id"):
                if not vals.get(pk[0]):
                    continue
            for k in pk:
                if not str(vals.get(k) or "").strip():
                    vals = None
                    break
            if vals is None:
                continue
            vals["hlc"] = str(vals.get("hlc") or "")
            vals["deleted"] = 1 if vals.get("deleted") else 0
            where = " AND ".join(f"{k}=?" for k in pk)
            ex = conn.execute(
                f"SELECT hlc FROM {tbl} WHERE {where}", [vals[k] for k in pk]
            ).fetchone()
            if ex is not None and not _newer(vals["hlc"], ex["hlc"] or ""):
                continue
            col_sql = ",".join(cols)
            ph = ",".join("?" for _ in cols)
            updates = ", ".join(f"{c}=excluded.{c}" for c in cols if c not in pk)
            conn.execute(
                f"INSERT INTO {tbl}({col_sql}) VALUES({ph}) ON CONFLICT({','.join(pk)}) "
                f"DO UPDATE SET {updates}",
                [vals[c] for c in cols],
            )
            changed = True
    if own and changed:
        conn.commit()
    return changed


# ---------------- document titles for links ----------------

def local_doc_ids(ws) -> set:
    return {r["id"] for r in ws.conn.execute(
        "SELECT id FROM blocks WHERE type='doc' AND deleted=0"
    )}


def doc_title_map(ws) -> dict:
    out = {}
    for r in ws.conn.execute("SELECT id, content FROM blocks WHERE type='doc' AND deleted=0"):
        try:
            out[r["id"]] = str((json.loads(r["content"] or "{}") or {}).get("title") or "") or "未命名笔记"
        except Exception:
            out[r["id"]] = "未命名笔记"
    for r in ws.conn.execute("SELECT doc_id, title FROM doc_catalog WHERE deleted=0"):
        out.setdefault(r["doc_id"], r["title"] or "未命名笔记")
    for r in ws.conn.execute("SELECT doc_id, title FROM evicted_docs"):
        out.setdefault(r["doc_id"], r["title"] or "未命名笔记")
    return out


# ---------------- projects ----------------

def _project_row(ws, project_id):
    r = ws.conn.execute("SELECT * FROM projects WHERE id=? AND deleted=0", (project_id,)).fetchone()
    if r is None:
        raise KeyError(f"project not found: {project_id}")
    return dict(r)


def _streak_from_dates(dates) -> int:
    ds = set(dates or [])
    if not ds:
        return 0
    cur = date.today()
    if cur.isoformat() not in ds:
        cur = cur - timedelta(days=1)
    streak = 0
    while cur.isoformat() in ds:
        streak += 1
        cur = cur - timedelta(days=1)
    return streak


def project_summary(ws, p) -> dict:
    proj = dict(p)
    conn = ws.conn
    ms = [dict(r) for r in conn.execute(
        "SELECT * FROM milestones WHERE project_id=? AND deleted=0 ORDER BY order_key, id",
        (proj["id"],),
    )]
    ms_ids = [m["id"] for m in ms]
    total = len(ms)
    done = sum(1 for m in ms if m["status"] == "done")
    avg = round(sum(int(m["progress"] or 0) for m in ms) / total, 1) if total else 0
    checkins = [dict(r) for r in conn.execute(
        "SELECT * FROM checkins WHERE project_id=? AND deleted=0 ORDER BY date DESC",
        (proj["id"],),
    )]
    last_ci = checkins[0]["date"] if checkins else ""
    proj.update({
        "milestone_count": total,
        "done_count": done,
        "progress": avg,
        "last_checkin": last_ci,
        "checkin_streak": _streak_from_dates([c["date"] for c in checkins]),
        "checked_in_today": any(c["date"] == _today() for c in checkins),
    })
    return proj


def list_projects(ws) -> dict:
    rows = ws.conn.execute(
        "SELECT * FROM projects WHERE deleted=0 ORDER BY created_ms, id"
    ).fetchall()
    return {"projects": [project_summary(ws, r) for r in rows]}


def create_project(ws, payload) -> dict:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("请输入项目名称")
    if len(name) > 120:
        raise ValueError("项目名称最多 120 字")
    color = str(payload.get("color") or "")[:32]
    description = str(payload.get("description") or "")[:4000]
    status = str(payload.get("status") or "active")
    if status not in PROJECT_STATUSES:
        raise ValueError("项目状态不合法")
    now = _now_ms()
    hlc = ws.hlc.now()
    pid = _new_id("proj")
    with ws.conn:
        ws.conn.execute(
            "INSERT INTO projects(id,name,description,color,status,start_ms,end_ms,"
            "created_ms,updated_ms,hlc,deleted) VALUES(?,?,?,?,?,?,?,?,?,?,0)",
            (pid, name, description, color, status,
             int(payload.get("start_ms") or 0), int(payload.get("end_ms") or 0),
             now, now, hlc),
        )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)
    return project_summary(ws, _project_row(ws, pid))


def update_project(ws, project_id, payload) -> dict:
    p = _project_row(ws, project_id)
    name = str(payload.get("name", p["name"]) or "").strip()
    if not name:
        raise ValueError("请输入项目名称")
    status = str(payload.get("status", p["status"]) or p["status"])
    if status not in PROJECT_STATUSES:
        raise ValueError("项目状态不合法")
    now = _now_ms()
    hlc = ws.hlc.now()
    with ws.conn:
        ws.conn.execute(
            "UPDATE projects SET name=?, description=?, color=?, status=?, start_ms=?, "
            "end_ms=?, updated_ms=?, hlc=? WHERE id=?",
            (name[:120],
             str(payload.get("description", p["description"]) or "")[:4000],
             str(payload.get("color", p["color"]) or "")[:32],
             status,
             int(payload.get("start_ms", p["start_ms"]) or 0),
             int(payload.get("end_ms", p["end_ms"]) or 0),
             now, hlc, project_id),
        )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)
    return project_summary(ws, _project_row(ws, project_id))


def delete_project(ws, project_id) -> None:
    _project_row(ws, project_id)
    hlc = ws.hlc.now()
    conn = ws.conn
    with conn:
        mids = [r["id"] for r in conn.execute(
            "SELECT id FROM milestones WHERE project_id=? AND deleted=0", (project_id,)
        )]
        conn.execute("UPDATE projects SET deleted=1, hlc=? WHERE id=?", (hlc, project_id))
        conn.execute(
            "UPDATE milestones SET deleted=1, hlc=? WHERE project_id=? AND deleted=0",
            (hlc, project_id),
        )
        for mid in mids:
            conn.execute(
                "UPDATE milestone_docs SET deleted=1, hlc=? WHERE milestone_id=? AND deleted=0",
                (hlc, mid),
            )
            conn.execute(
                "UPDATE milestone_logs SET deleted=1, hlc=? WHERE milestone_id=? AND deleted=0",
                (hlc, mid),
            )
        conn.execute(
            "UPDATE checkins SET deleted=1, hlc=? WHERE project_id=? AND deleted=0",
            (hlc, project_id),
        )
        _touch(ws, conn)
        ws._persist_hlc(conn)


# ---------------- milestones ----------------

def _milestone_docs(ws, milestone_id):
    titles = doc_title_map(ws)
    local = local_doc_ids(ws)
    rows = ws.conn.execute(
        "SELECT doc_id, order_key FROM milestone_docs WHERE milestone_id=? AND deleted=0 "
        "ORDER BY order_key, doc_id",
        (milestone_id,),
    ).fetchall()
    return [{
        "id": r["doc_id"],
        "title": titles.get(r["doc_id"], r["doc_id"]),
        "local": r["doc_id"] in local,
    } for r in rows]


def _milestone_logs(ws, milestone_id, limit=20):
    rows = ws.conn.execute(
        "SELECT id, progress, note, created_ms FROM milestone_logs "
        "WHERE milestone_id=? AND deleted=0 ORDER BY created_ms DESC, id DESC LIMIT ?",
        (milestone_id, limit),
    ).fetchall()
    return [dict(r) for r in rows]


def list_milestones(ws, project_id):
    _project_row(ws, project_id)
    rows = ws.conn.execute(
        "SELECT * FROM milestones WHERE project_id=? AND deleted=0 ORDER BY order_key, id",
        (project_id,),
    ).fetchall()
    out = []
    for r in rows:
        m = dict(r)
        m["docs"] = _milestone_docs(ws, m["id"])
        m["logs"] = _milestone_logs(ws, m["id"])
        out.append(m)
    return out


def create_milestone(ws, project_id, payload) -> dict:
    _project_row(ws, project_id)
    title = str(payload.get("title") or "新里程碑").strip()[:200] or "新里程碑"
    status = str(payload.get("status") or "todo")
    if status not in MILESTONE_STATUSES:
        raise ValueError("里程碑状态不合法")
    try:
        progress = max(0, min(100, int(float(payload.get("progress") or 0))))
    except (TypeError, ValueError):
        progress = 0
    last = ws.conn.execute(
        "SELECT order_key FROM milestones WHERE project_id=? AND deleted=0 "
        "ORDER BY order_key DESC LIMIT 1", (project_id,)
    ).fetchone()
    order = key_between(last["order_key"] if last else None, None)
    now = _now_ms()
    hlc = ws.hlc.now()
    mid = _new_id("ms")
    with ws.conn:
        ws.conn.execute(
            "INSERT INTO milestones(id,project_id,title,description,due_ms,status,progress,"
            "order_key,created_ms,updated_ms,hlc,deleted) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            (mid, project_id, title, str(payload.get("description") or "")[:4000],
             int(payload.get("due_ms") or 0), status, progress, order, now, now, hlc),
        )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)
    m = dict(ws.conn.execute("SELECT * FROM milestones WHERE id=?", (mid,)).fetchone())
    m["docs"] = []
    m["logs"] = []
    return m


def update_milestone(ws, milestone_id, payload) -> dict:
    row = ws.conn.execute(
        "SELECT * FROM milestones WHERE id=? AND deleted=0", (milestone_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"milestone not found: {milestone_id}")
    m = dict(row)
    title = str(payload.get("title", m["title"]) or "").strip()[:200] or m["title"]
    status = str(payload.get("status", m["status"]) or m["status"])
    if status not in MILESTONE_STATUSES:
        raise ValueError("里程碑状态不合法")
    try:
        progress = max(0, min(100, int(float(payload.get("progress", m["progress"] or 0) or 0))))
    except (TypeError, ValueError):
        progress = int(m["progress"] or 0)
    due_ms = int(payload.get("due_ms", m["due_ms"]) or 0)
    description = str(payload.get("description", m["description"]) or "")[:4000]
    now = _now_ms()
    hlc = ws.hlc.now()
    log_note = str(payload.get("log_note") or "").strip()[:2000]
    changed_progress = progress != int(m["progress"] or 0)
    with ws.conn:
        ws.conn.execute(
            "UPDATE milestones SET title=?, description=?, due_ms=?, status=?, progress=?, "
            "updated_ms=?, hlc=? WHERE id=?",
            (title, description, due_ms, status, progress, now, hlc, milestone_id),
        )
        if changed_progress or log_note:
            lid = _new_id("mlog")
            ws.conn.execute(
                "INSERT INTO milestone_logs(id,milestone_id,progress,note,created_ms,hlc,deleted) "
                "VALUES(?,?,?,?,?,?,0)",
                (lid, milestone_id, progress, log_note, now, hlc),
            )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)
    out = dict(ws.conn.execute("SELECT * FROM milestones WHERE id=?", (milestone_id,)).fetchone())
    out["docs"] = _milestone_docs(ws, milestone_id)
    out["logs"] = _milestone_logs(ws, milestone_id)
    return out


def delete_milestone(ws, milestone_id) -> None:
    row = ws.conn.execute(
        "SELECT * FROM milestones WHERE id=? AND deleted=0", (milestone_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"milestone not found: {milestone_id}")
    hlc = ws.hlc.now()
    with ws.conn:
        ws.conn.execute("UPDATE milestones SET deleted=1, hlc=? WHERE id=?", (hlc, milestone_id))
        ws.conn.execute(
            "UPDATE milestone_docs SET deleted=1, hlc=? WHERE milestone_id=? AND deleted=0",
            (hlc, milestone_id),
        )
        ws.conn.execute(
            "UPDATE milestone_logs SET deleted=1, hlc=? WHERE milestone_id=? AND deleted=0",
            (hlc, milestone_id),
        )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)


def _doc_known(ws, doc_id):
    return ws.conn.execute(
        "SELECT 1 FROM blocks WHERE id=? AND type='doc' AND deleted=0", (doc_id,)
    ).fetchone() or ws.conn.execute(
        "SELECT 1 FROM doc_catalog WHERE doc_id=? AND deleted=0", (doc_id,)
    ).fetchone() or ws.conn.execute(
        "SELECT 1 FROM evicted_docs WHERE doc_id=?", (doc_id,)
    ).fetchone()


def set_milestone_docs(ws, milestone_id, doc_ids) -> list:
    row = ws.conn.execute(
        "SELECT 1 FROM milestones WHERE id=? AND deleted=0", (milestone_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"milestone not found: {milestone_id}")
    desired = []
    for raw in doc_ids or []:
        did = str(raw or "").strip()
        if did and did not in desired and _doc_known(ws, did):
            desired.append(did)
    active = {r["doc_id"] for r in ws.conn.execute(
        "SELECT doc_id FROM milestone_docs WHERE milestone_id=? AND deleted=0", (milestone_id,)
    )}
    desired_set = set(desired)
    hlc = ws.hlc.now()
    changed = False
    with ws.conn:
        for did in sorted(active - desired_set):
            ws.conn.execute(
                "UPDATE milestone_docs SET deleted=1, hlc=? WHERE milestone_id=? AND doc_id=?",
                (hlc, milestone_id, did),
            )
            changed = True
        for i, did in enumerate(desired):
            if did in active:
                continue
            ws.conn.execute(
                "INSERT INTO milestone_docs(milestone_id,doc_id,order_key,hlc,deleted) "
                "VALUES(?,?,?,?,0) ON CONFLICT(milestone_id,doc_id) DO UPDATE SET "
                "hlc=excluded.hlc, deleted=0",
                (milestone_id, did, f"A{i:04d}", hlc),
            )
            changed = True
        if changed:
            _touch(ws, ws.conn)
            ws._persist_hlc(ws.conn)
    return _milestone_docs(ws, milestone_id)


# ---------------- check-ins ----------------

def checkin(ws, project_id, payload) -> dict:
    _project_row(ws, project_id)
    milestone_id = str(payload.get("milestone_id") or "").strip()
    if milestone_id:
        m = ws.conn.execute(
            "SELECT 1 FROM milestones WHERE id=? AND project_id=? AND deleted=0",
            (milestone_id, project_id),
        ).fetchone()
        if m is None:
            raise KeyError(f"milestone not found: {milestone_id}")
    date_s = str(payload.get("date") or "").strip() or _today()
    try:
        date.fromisoformat(date_s)
    except ValueError:
        raise ValueError("日期格式需为 YYYY-MM-DD")
    try:
        minutes = max(0, int(float(payload.get("minutes") or 0)))
    except (TypeError, ValueError):
        minutes = 0
    note = str(payload.get("note") or "")[:2000]
    cid = f"ck:{project_id}:{milestone_id or '*'}:{date_s}"
    now = _now_ms()
    hlc = ws.hlc.now()
    with ws.conn:
        ws.conn.execute(
            "INSERT INTO checkins(id,project_id,milestone_id,date,note,minutes,created_ms,hlc,deleted) "
            "VALUES(?,?,?,?,?,?,?,?,0) ON CONFLICT(id) DO UPDATE SET "
            "note=excluded.note, minutes=excluded.minutes, hlc=excluded.hlc, deleted=0",
            (cid, project_id, milestone_id, date_s, note, minutes, now, hlc),
        )
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)
    row = ws.conn.execute("SELECT * FROM checkins WHERE id=?", (cid,)).fetchone()
    return dict(row)


def delete_checkin(ws, checkin_id) -> None:
    row = ws.conn.execute(
        "SELECT * FROM checkins WHERE id=? AND deleted=0", (checkin_id,)
    ).fetchone()
    if row is None:
        raise KeyError(f"checkin not found: {checkin_id}")
    hlc = ws.hlc.now()
    with ws.conn:
        ws.conn.execute("UPDATE checkins SET deleted=1, hlc=? WHERE id=?", (hlc, checkin_id))
        _touch(ws, ws.conn)
        ws._persist_hlc(ws.conn)


def project_detail(ws, project_id) -> dict:
    p = _project_row(ws, project_id)
    summary = project_summary(ws, p)
    milestones = list_milestones(ws, project_id)
    checkins = [dict(r) for r in ws.conn.execute(
        "SELECT * FROM checkins WHERE project_id=? AND deleted=0 ORDER BY date DESC, created_ms DESC LIMIT 120",
        (project_id,),
    )]
    return {"project": summary, "milestones": milestones, "checkins": checkins}
