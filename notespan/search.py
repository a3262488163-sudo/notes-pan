"""Local block-level full-text search (SQLite FTS5).

- Tokenizer: CJK unigrams + bigrams, ASCII/alnum words (lowercased, NFKC).
- Index schema lives in workspace.py (search_meta + search_fts).
- Modes: fts (tokenized full-text), substring (case-insensitive literal),
  regex (Python regex over time/filter-filtered candidate blocks).
- Time filter (since_ms/until_ms on block's last-op HLC wall time) is applied
  FIRST on search_meta before text matching, so a narrow time window scans only
  the matching metadata rows.
"""
import re
import time
import unicodedata
from collections import OrderedDict

SEARCH_SCHEMA_VERSION = "1"
SCAN_CAP_SUBSTRING = 5000  # max metadata rows scanned for substring/regex modes


class SearchError(ValueError):
    pass


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2FA1F
    )


def tokenize(text: str) -> list:
    """CJK -> unigrams + bigrams; alnum runs -> words; everything lowercased."""
    if not text:
        return []
    text = unicodedata.normalize("NFKC", str(text)).lower()
    tokens = []
    cjk = []
    word = []

    def flush_cjk():
        if cjk:
            tokens.extend(cjk)
            for i in range(len(cjk) - 1):
                tokens.append(cjk[i] + cjk[i + 1])
            cjk.clear()

    def flush_word():
        if word:
            tokens.append("".join(word))
            word.clear()

    for ch in text:
        if _is_cjk(ch):
            flush_word()
            cjk.append(ch)
        elif ch.isalnum() or ch == "_":
            flush_cjk()
            word.append(ch)
        else:
            flush_word()
            flush_cjk()
    flush_word()
    flush_cjk()
    return tokens


def tokens_to_string(tokens) -> str:
    return " ".join(dict.fromkeys(tokens))


def _merge_spans(spans):
    if not spans:
        return []
    spans = sorted(spans)
    merged = [list(spans[0])]
    for s, e in spans[1:]:
        if s <= merged[-1][1]:
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])
    return [{"start": s, "length": e - s} for s, e in merged]


def _matches_from_terms(text: str, terms) -> list:
    spans = []
    for term in terms:
        if not term:
            continue
        for m in re.finditer(re.escape(term), text, re.IGNORECASE):
            if m.end() > m.start():
                spans.append((m.start(), m.end()))
    return _merge_spans(spans)


def compute_matches(text: str, query: str, mode: str, tokens=None) -> list:
    if not text:
        return []
    if mode == "fts":
        if not tokens:
            return []
        highlight = [t for t in tokens if len(t) >= 2] or list(tokens)
        return _matches_from_terms(text, highlight)
    if mode == "substring":
        if not query:
            return []
        return _matches_from_terms(text, [query])
    if mode == "regex":
        try:
            pat = re.compile(query, re.IGNORECASE)
        except re.error:
            return []
        spans = [(m.start(), m.end()) for m in pat.finditer(text) if m.end() > m.start()]
        return _merge_spans(spans)
    return []


def _meta_filters(since_ms, until_ms, doc_id, types, include_conflict):
    clauses = []
    values = []
    if since_ms is not None:
        clauses.append("m.hlc_wall >= ?")
        values.append(int(since_ms))
    if until_ms is not None:
        clauses.append("m.hlc_wall <= ?")
        values.append(int(until_ms))
    if doc_id:
        clauses.append("m.doc_id = ?")
        values.append(str(doc_id))
    if types:
        types = [t for t in types if t]
        if types:
            clauses.append("m.type IN (" + ",".join("?" for _ in types) + ")")
            values.extend(types)
    if not include_conflict:
        clauses.append("m.is_conflict_copy = 0")
    if not clauses:
        clauses.append("1=1")
    return clauses, values


def _row_to_item(r, matches):
    return {
        "block_id": r["block_id"],
        "doc_id": r["doc_id"],
        "doc_title": r["doc_title"] or "",
        "type": r["type"],
        "text": r["text"],
        "hlc_wall": r["hlc_wall"],
        "is_conflict_copy": bool(r["is_conflict_copy"]),
        "matches": matches,
    }


def _group_items(items):
    groups = OrderedDict()
    for it in items:
        g = groups.get(it["doc_id"])
        if g is None:
            g = {
                "doc_id": it["doc_id"],
                "doc_title": it["doc_title"],
                "title_hit": False,
                "hits": [],
            }
            groups[it["doc_id"]] = g
        if it["type"] == "doc":
            g["title_hit"] = True
        g["hits"].append(it)
    return list(groups.values())


def search_workspace(ws, q, mode="fts", since_ms=None, until_ms=None, doc_id=None,
                     types=None, include_conflict=False, sort="relevance",
                     limit=30, offset=0):
    t0 = time.time()
    conn = ws.conn
    q = q or ""
    if mode not in ("fts", "substring", "regex"):
        raise SearchError(f"不支持的搜索模式：{mode}")
    if sort not in ("relevance", "time"):
        raise SearchError(f"不支持的排序方式：{sort}")
    try:
        limit = int(limit)
        offset = int(offset)
    except (TypeError, ValueError):
        raise SearchError("limit/offset 必须为整数")
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    if since_ms is not None and until_ms is not None and int(since_ms) > int(until_ms):
        raise SearchError("开始时间不能晚于结束时间")
    if mode == "regex" and q:
        try:
            re.compile(q, re.IGNORECASE)
        except re.error as e:
            raise SearchError(f"正则表达式无效：{e}")

    empty = {
        "query": q, "mode": mode, "tokens": [], "total": 0,
        "limit": limit, "offset": offset, "truncated": False,
        "took_ms": 0.0, "groups": [],
    }
    if not q.strip():
        return empty

    where_meta, meta_vals = _meta_filters(since_ms, until_ms, doc_id, types, include_conflict)
    cand_sql = (
        "SELECT m.id, m.block_id, m.doc_id, m.doc_title, m.type, m.text, "
        "m.hlc_wall, m.is_conflict_copy FROM search_meta m WHERE "
        + " AND ".join(where_meta)
    )

    items = []
    total = 0
    truncated = False
    tokens = []

    if mode == "fts":
        tokens = tokenize(q)
        if not tokens:
            return empty
        expr = "(" + " AND ".join('"' + t + '"' for t in tokens) + ")"
        match = f"title_tokens : {expr} OR body_tokens : {expr}"
        count_sql = (
            f"SELECT COUNT(*) AS c FROM ({cand_sql}) c "
            "JOIN search_fts ON search_fts.rowid = c.id "
            "WHERE search_fts MATCH ?"
        )
        total = conn.execute(count_sql, meta_vals + [match]).fetchone()["c"]
        if sort == "time":
            order = "c.hlc_wall DESC, c.id ASC"
        else:
            order = "rank ASC, c.hlc_wall DESC, c.id ASC"
        sql = (
            "SELECT c.block_id, c.doc_id, c.doc_title, c.type, c.text, "
            "c.hlc_wall, c.is_conflict_copy, bm25(search_fts, 1.0, 6.0) AS rank "
            f"FROM ({cand_sql}) c JOIN search_fts ON search_fts.rowid = c.id "
            f"WHERE search_fts MATCH ? ORDER BY {order} LIMIT ? OFFSET ?"
        )
        rows = conn.execute(sql, meta_vals + [match, limit, offset]).fetchall()
        for r in rows:
            matches = compute_matches(r["text"] or "", q, "fts", tokens)
            items.append(_row_to_item(r, matches))
    else:
        # Time/filters are applied FIRST on search_meta; then literal/regex match in Python.
        sql = cand_sql + " ORDER BY m.hlc_wall DESC, m.id ASC LIMIT ?"
        rows = conn.execute(sql, meta_vals + [SCAN_CAP_SUBSTRING + 1]).fetchall()
        if len(rows) > SCAN_CAP_SUBSTRING:
            truncated = True
            rows = rows[:SCAN_CAP_SUBSTRING]
        if mode == "substring":
            pat = re.compile(re.escape(q), re.IGNORECASE)
        else:
            pat = re.compile(q, re.IGNORECASE)
        matched = []
        for r in rows:
            text = r["text"] or ""
            spans = [(m.start(), m.end()) for m in pat.finditer(text) if m.end() > m.start()]
            if spans:
                matched.append((len(spans), r["hlc_wall"] or 0, r["id"], r, _merge_spans(spans)))
        total = len(matched)
        if sort == "relevance":
            matched.sort(key=lambda x: (-x[0], -x[1], -x[2]))
        # sort == time: rows already ordered by hlc_wall desc
        for _score, _wall, _id, r, matches in matched[offset:offset + limit]:
            items.append(_row_to_item(r, matches))

    return {
        "query": q,
        "mode": mode,
        "tokens": tokens,
        "total": total,
        "limit": limit,
        "offset": offset,
        "truncated": truncated,
        "took_ms": round((time.time() - t0) * 1000, 2),
        "groups": _group_items(items),
    }
