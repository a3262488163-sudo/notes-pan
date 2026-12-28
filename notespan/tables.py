"""Generic multi-column database table block (自定义列/行表格) content helpers."""
import copy

TABLE_COL_TYPES = ("text", "number", "select", "date", "checkbox", "progress", "url")
MAX_COLUMNS = 50
MAX_ROWS = 2000
MAX_CELL_CHARS = 5000
MAX_NAME_CHARS = 80
MAX_OPTIONS = 50


def default_table() -> dict:
    return {
        "columns": [
            {"id": "c1", "name": "名称", "type": "text"},
            {"id": "c2", "name": "状态", "type": "select",
             "options": ["未开始", "进行中", "已完成"]},
            {"id": "c3", "name": "进度", "type": "progress"},
            {"id": "c4", "name": "日期", "type": "date"},
        ],
        "rows": [
            {"id": "r1", "cells": {"c1": "", "c2": "未开始", "c3": 0, "c4": ""}},
        ],
    }


def _norm_cell(col: dict, value):
    t = col.get("type") or "text"
    if t == "checkbox":
        if isinstance(value, bool):
            return value
        s = str(value or "").strip().lower()
        return s in ("1", "true", "yes", "是", "✓", "on")
    if t == "number":
        if value is None or value == "":
            return ""
        try:
            v = float(value)
        except (TypeError, ValueError):
            return ""
        return int(v) if v.is_integer() else v
    if t == "progress":
        try:
            v = int(float(value))
        except (TypeError, ValueError):
            v = 0
        return max(0, min(100, v))
    # text / select / date / url -> string
    return str(value if value is not None else "")[:MAX_CELL_CHARS]


def normalize_table(table) -> dict:
    if not isinstance(table, dict):
        table = default_table()
    tname = str(table.get("name") or "").strip()[:80]
    raw_cols = table.get("columns")
    if not isinstance(raw_cols, list):
        raw_cols = []
    cols = []
    seen = set()
    for i, c in enumerate(raw_cols[:MAX_COLUMNS]):
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or f"c{i + 1}").strip()[:64] or f"c{i + 1}"
        while cid in seen:
            cid = f"{cid}_{i}"
        seen.add(cid)
        ctype = str(c.get("type") or "text").strip().lower()
        if ctype not in TABLE_COL_TYPES:
            ctype = "text"
        col = {
            "id": cid,
            "name": str(c.get("name") or f"列{i + 1}").strip()[:MAX_NAME_CHARS] or f"列{i + 1}",
            "type": ctype,
        }
        if ctype == "select":
            opts = c.get("options")
            if isinstance(opts, str):
                opts = [x.strip() for x in opts.replace("，", ",").split(",")]
            if not isinstance(opts, list):
                opts = []
            clean = []
            for o in opts[:MAX_OPTIONS]:
                s = str(o if o is not None else "").strip()[:MAX_NAME_CHARS]
                if s and s not in clean:
                    clean.append(s)
            col["options"] = clean
        cols.append(col)
    if not cols:
        cols = default_table()["columns"]
    raw_rows = table.get("rows")
    if not isinstance(raw_rows, list):
        raw_rows = []
    rows = []
    row_ids = set()
    for i, r in enumerate(raw_rows[:MAX_ROWS]):
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id") or f"r{i + 1}").strip()[:64] or f"r{i + 1}"
        while rid in row_ids:
            rid = f"{rid}_{i}"
        row_ids.add(rid)
        raw_cells = r.get("cells") if isinstance(r.get("cells"), dict) else {}
        cells = {}
        for col in cols:
            cells[col["id"]] = _norm_cell(col, raw_cells.get(col["id"]))
        rows.append({"id": rid, "cells": cells})
    out = {"columns": cols, "rows": rows}
    if tname:
        out["name"] = tname
    return out


def table_to_text(table) -> str:
    t = normalize_table(table)
    parts = []
    names = [c["name"] for c in t["columns"]]
    if names:
        parts.append(" | ".join(names))
    for row in t["rows"]:
        vals = []
        for col in t["columns"]:
            v = row["cells"].get(col["id"])
            if col["type"] == "checkbox":
                vals.append("是" if v else "否")
            elif col["type"] == "progress":
                vals.append(f"{v}%")
            else:
                vals.append(str(v if v is not None else ""))
        line = " | ".join(vals).strip()
        if line.replace("|", "").strip():
            parts.append(line)
    return "\n".join(parts)[:MAX_CELL_CHARS * 4]


def normalize_table_content(content) -> dict:
    """Normalize a block content dict that contains `table`."""
    if not isinstance(content, dict) or "table" not in content:
        return content
    table = normalize_table(content.get("table"))
    return {"table": table, "text": table_to_text(table)}


def default_table_content() -> dict:
    return normalize_table_content({"table": default_table()})
