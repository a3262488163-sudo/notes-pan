"""Document element extraction + element-based document organisation.

Elements ("要素") are automatically extracted from document blocks (no manual
linking / naming needed):
  asset   - embedded file/image references (sha256 content hash)
  formula - math expressions ($...$, $$...$$, \\\\(...\\\\), or formula-like lines)
  symbol  - Greek / LaTeX / single-Latin symbols inside formulas or text
  term    - technical terms: English words, CJK runs/bigrams, headings/emphasis phrases
  link    - external http(s) links
  number  - notable numeric constants (decimals, percents, >=100, long numbers)
  role    - discourse cue at block start (定义/定理/证明/问题/结论/...)

The element index is local derived data (rebuilt from blocks, never synced);
documents are then organised purely by shared elements: similar-document links
with evidence, auto clusters and element hubs.
"""
import html as html_lib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict

from .htmlsafe import content_to_text

ELEMENT_SCHEMA_VERSION = "1"

KIND_LABELS = {
    "asset": "素材",
    "formula": "公式",
    "symbol": "符号",
    "term": "术语",
    "link": "链接",
    "number": "数值",
    "role": "文段角色",
}

# Base weight of each element kind in document similarity.
KIND_WEIGHTS = {
    "asset": 3.0,
    "formula": 3.0,
    "link": 2.0,
    "symbol": 1.3,
    "term": 1.0,
    "number": 0.7,
    "role": 0.15,
}

_STOP_EN = {
    "the", "and", "for", "with", "this", "that", "from", "are", "was", "were",
    "not", "but", "you", "your", "have", "has", "had", "will", "would", "can",
    "could", "should", "into", "onto", "about", "then", "than", "when", "where",
    "which", "what", "who", "how", "why", "all", "any", "each", "some", "more",
    "most", "other", "such", "only", "also", "its", "their", "our", "out", "off",
    "over", "under", "between", "within", "without", "after", "before", "because",
    "while", "there", "here", "these", "those", "been", "being", "does", "did",
    "doing", "use", "used", "using", "via", "per", "one", "two", "three", "new",
}

_STOP_BIGRAM = {
    "我们", "你们", "他们", "这个", "那个", "一个", "一些", "可以", "不是", "就是",
    "什么", "怎么", "为了", "因为", "所以", "但是", "如果", "那么", "其中", "以及",
    "或者", "并且", "而且", "然后", "需要", "应该", "进行", "使用", "通过", "对于",
    "关于", "由于", "因此", "于是", "没有", "已经", "还是", "时候", "这些", "那些",
    "自己", "这样", "那样", "每个", "一种", "两个", "三个", "的是", "是在", "是有",
    "有的", "他的", "它的", "我的", "你的", "这种", "那种", "一个", "可能", "一定",
}

_ROLE_CUES = [
    "定义", "定理", "引理", "命题", "推论", "证明", "假设", "公理", "问题", "疑问",
    "猜想", "结论", "例题", "例", "反例", "算法", "步骤", "公式", "注意", "备注",
    "待办", "TODO", "任务",
]
_ROLE_RE = re.compile(
    r"^\s*(?:[（(]?\d+(?:\.\d+)*[.、)）]?\s*)?("
    + "|".join(re.escape(x) for x in sorted(_ROLE_CUES, key=len, reverse=True))
    + r")(?:\s*\d+(?:\.\d+)*)?\s*(?:[:：、.．。]|\s|$)"
)

_CJK_RUN_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]+")
_EN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+#-]{1,31}")
_GREEK_RE = re.compile(r"[Α-Ωα-ω]")
_LATEX_CMD_RE = re.compile(r"\\[A-Za-z]+")
_SINGLE_LATIN_RE = re.compile(r"(?<![A-Za-z])[A-Za-z](?![A-Za-z])")
_NUM_RE = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(%|‰)?")

_ASSET_TAG_RE = re.compile(
    r'<(a|img)\b[^>]*\bdata-asset="([0-9a-fA-F]{64})"[^>]*>', re.I
)
_NAME_ATTR_RE = re.compile(r'\bdata-name="([^"]*)"', re.I)
_HREF_RE = re.compile(r'<a\b[^>]*\bhref="(https?://[^"]+)"[^>]*>', re.I)
_TAG_TEXT_RE = re.compile(r"<(h[1-3]|b|strong)\b[^>]*>(.*?)</\1>", re.I | re.S)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")

_FORMULA_PATTERNS = [
    re.compile(r"\$\$(.+?)\$\$", re.S),
    re.compile(r"\\\[(.+?)\\\]", re.S),
    re.compile(r"\\\((.+?)\\\)", re.S),
    re.compile(r"(?<!\$)\$([^$\n]{1,200}?)\$(?!\$)", re.S),
]
_MATH_REL_RE = re.compile(r"[=≈≠≤≥<>≡∝∈⊂⊃→⇒⇔]")


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
        or 0x20000 <= code <= 0x2FA1F
    )


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", str(s or "")).strip().lower()


def _norm_case(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", str(s or ""))).strip()


def _looks_like_formula(seg: str) -> bool:
    s = seg.strip()
    if not (3 <= len(s) <= 160):
        return False
    if "http" in s.lower():
        return False
    if not _MATH_REL_RE.search(s):
        return False
    if not re.search(r"[A-Za-z0-9Α-ωα-ω]", s):
        return False
    cjk = sum(1 for ch in s if _is_cjk(ch))
    if cjk / max(1, len(s)) > 0.35:
        return False
    # Must contain something more math-ish than a plain English sentence.
    mathish = sum(
        1 for ch in s if ch.isdigit() or (ch.isascii() and ch.isalpha())
        or ch in "=≈≠≤≥<>≡∝∈⊂⊃→⇒⇔+-*/^_()[]{}·×÷±√∫∑∏∂∇"
        or _GREEK_RE.match(ch)
    )
    return mathish / max(1, len(s)) >= 0.55


def extract_block_elements(block: dict) -> list:
    """Extract unique (kind, key, role) elements from one block."""
    if not block or block.get("deleted"):
        return []
    counts = Counter()
    labels = {}

    def add(kind, key, label=None, role="", n=1):
        key = str(key or "").strip()
        if not key or len(key) > 240:
            return
        k = (kind, key, role or "")
        labels[k] = (label or key)[:200]
        counts[k] += int(n or 1)

    def add_formula(raw):
        label = re.sub(r"\s+", " ", raw).strip()[:200]
        if len(label) < 2:
            return
        add("formula", _norm_case(label), label[:120], "formula")
        for g in sorted(set(_GREEK_RE.findall(raw))):
            add("symbol", g, g, "formula")
        for cmd in sorted(set(_LATEX_CMD_RE.findall(raw))):
            add("symbol", cmd, cmd, "formula")
        for letter in sorted(set(_SINGLE_LATIN_RE.findall(raw))):
            add("symbol", letter, letter, "formula")

    def add_terms(text, role):
        if not text:
            return
        text = unicodedata.normalize("NFKC", str(text))
        for m in _EN_WORD_RE.finditer(text):
            w = m.group(0).lower()
            if len(w) < 2 or w in _STOP_EN or w.isdigit():
                continue
            if re.fullmatch(r"[a-f0-9]{16,}", w):
                continue
            add("term", w, w, role)
        for m in _CJK_RUN_RE.finditer(text):
            run = m.group(0)
            if 2 <= len(run) <= 8:
                add("term", run, run, role)
            if len(run) >= 2:
                for i in range(len(run) - 1):
                    bg = run[i:i + 2]
                    if bg in _STOP_BIGRAM:
                        continue
                    add("term", bg, bg, role)

    def add_numbers(text):
        if not text:
            return
        for m in _NUM_RE.finditer(str(text)):
            num, pct = m.group(1), m.group(2) or ""
            if "." in num or pct or len(num) >= 3 or (num.isdigit() and int(num) >= 100):
                add("number", num + pct, num + pct, "number")

    def add_roles(text, btype):
        s = (text or "").strip()
        if not s:
            return
        m = _ROLE_RE.match(s)
        if m:
            cue = m.group(1)
            add("role", cue, cue, btype or "text")

    content = block.get("content") or {}
    btype = block.get("type") or ""
    if btype == "doc":
        title = str(content.get("title", "") or "")
        add_terms(title, "title")
        add_numbers(title)
        add_roles(title, btype)
        return _finish(counts, labels)

    html = str(content.get("html") or "")
    text = content_to_text(content)
    if html:
        for m in _ASSET_TAG_RE.finditer(html):
            tag, digest = m.group(1).lower(), m.group(2).lower()
            nm = _NAME_ATTR_RE.search(m.group(0))
            name = html_lib.unescape(nm.group(1)).strip() if nm else ""
            add("asset", digest, name or digest[:12], "image" if tag == "img" else "file")
        for m in _HREF_RE.finditer(html):
            url = html_lib.unescape(m.group(1)).strip().rstrip("/")
            if url:
                add("link", _norm_case(url), url[:200], "link")
        for m in _TAG_TEXT_RE.finditer(html):
            tag = m.group(1).lower()
            inner = _TAG_STRIP_RE.sub(" ", html_lib.unescape(m.group(2)))
            phrase = _norm_case(inner)
            if 2 <= len(phrase) <= 40:
                add("term", phrase, phrase,
                    "heading" if tag.startswith("h") else "emphasis")

    # Formulas: explicit math delimiters first, then conservative heuristic lines.
    masked = text or ""
    spans = []
    for pat in _FORMULA_PATTERNS:
        for m in pat.finditer(masked):
            raw = m.group(1).strip()
            if raw:
                add_formula(raw)
                spans.append((m.start(), m.end()))
    if spans:
        chars = list(masked)
        for a, b in spans:
            for i in range(a, b):
                chars[i] = " "
        masked = "".join(chars)
    # Greek / LaTeX symbols written in plain text (without $...$).
    for g in sorted(set(_GREEK_RE.findall(text or ""))):
        add("symbol", g, g, "text")
    for cmd in sorted(set(_LATEX_CMD_RE.findall(text or ""))):
        add("symbol", cmd, cmd, "text")
    # Conservative formula-like sentences outside explicit delimiters.
    parts = re.split(r"([。；;\n])", masked)
    kept = []
    for part in parts:
        if part in ("。", "；", ";", "\n"):
            kept.append(part)
            continue
        if _looks_like_formula(part):
            add_formula(part.strip())
            kept.append(" ")
        else:
            kept.append(part)
    masked = "".join(kept)

    add_terms(masked, "body")
    add_numbers(masked)
    add_roles(text, btype)
    return _finish(counts, labels)


def _finish(counts: Counter, labels: dict) -> list:
    items = []
    for (kind, key, role), n in counts.most_common(300):
        items.append({
            "kind": kind,
            "key": key,
            "label": labels.get((kind, key, role), key),
            "role": role,
            "count": int(n),
        })
    return items


# ---------------------------------------------------------------------------
# Element-based document organisation (local, deterministic)
# ---------------------------------------------------------------------------

def _doc_title(block) -> str:
    try:
        return str((block.get("content") or {}).get("title", "") or "未命名笔记")
    except Exception:
        return "未命名笔记"


def doc_elements(ws, doc_id: str) -> dict:
    """Elements of one document grouped by kind, with occurrence counts + df."""
    conn = ws.conn
    rows = conn.execute(
        "SELECT e.kind AS kind, e.key AS key, e.label AS label, SUM(o.count) AS n "
        "FROM element_occurrences o JOIN elements e ON e.id = o.element_id "
        "WHERE o.doc_id = ? GROUP BY e.id",
        (doc_id,),
    ).fetchall()
    if not rows:
        return {}
    # document frequency per element row (kind,key)
    df_rows = conn.execute(
        "SELECT e.kind AS kind, e.key AS key, COUNT(DISTINCT o.doc_id) AS df "
        "FROM element_occurrences o JOIN elements e ON e.id = o.element_id "
        "GROUP BY e.id"
    ).fetchall()
    df_map = {(r["kind"], r["key"]): int(r["df"] or 0) for r in df_rows}
    out = defaultdict(list)
    for r in rows:
        out[r["kind"]].append({
            "key": r["key"],
            "label": r["label"] or r["key"],
            "count": int(r["n"] or 0),
            "df": df_map.get((r["kind"], r["key"]), 0),
        })
    for kind in out:
        out[kind].sort(key=lambda x: (-x["count"], -x["df"], x["label"]))
    return dict(out)


def organize_workspace(ws, doc_id=None, min_link_score=0.12,
                       cluster_threshold=0.15, max_links=6) -> dict:
    """Build element-based document links, auto clusters and element hubs."""
    conn = ws.conn
    live = ws.list_docs()
    doc_titles = {d["id"]: _doc_title(d) for d in live}
    doc_order = [d["id"] for d in live]

    rows = conn.execute(
        "SELECT e.id AS eid, e.kind AS kind, e.key AS key, e.label AS label, "
        "o.doc_id AS doc_id, o.count AS cnt "
        "FROM element_occurrences o JOIN elements e ON e.id = o.element_id"
    ).fetchall()
    elem_meta = {}
    doc_counts = defaultdict(Counter)
    for r in rows:
        did = r["doc_id"]
        if did not in doc_titles:
            continue
        eid = int(r["eid"])
        elem_meta[eid] = (r["kind"], r["key"], r["label"] or r["key"])
        doc_counts[did][eid] += int(r["cnt"] or 0)

    n_docs = len(doc_order)
    df = Counter()
    for did, counts in doc_counts.items():
        for eid in counts:
            df[eid] += 1
    by_kind = Counter(meta[0] for meta in elem_meta.values())

    vectors = {}
    for did in doc_order:
        counts = doc_counts.get(did, Counter())
        vec = {}
        for eid, cnt in counts.items():
            kind = elem_meta[eid][0]
            idf = math.log((n_docs + 1.0) / (df[eid] + 1.0)) + 1.0
            w = KIND_WEIGHTS.get(kind, 1.0) * (1.0 + math.log(1.0 + cnt)) * idf
            if w > 0:
                vec[eid] = w
        norm = math.sqrt(sum(v * v for v in vec.values()))
        vectors[did] = (vec, norm)

    def elem_public(eid):
        kind, key, label = elem_meta[eid]
        return {"kind": kind, "key": key, "label": label,
                "kind_label": KIND_LABELS.get(kind, kind)}

    # Pairwise similarity -> document links with shared-element evidence.
    links = []
    adj_links = defaultdict(list)
    for i in range(n_docs):
        a = doc_order[i]
        va, na = vectors[a]
        if na <= 0:
            continue
        for j in range(i + 1, n_docs):
            b = doc_order[j]
            vb, nb = vectors[b]
            if nb <= 0:
                continue
            common = set(va) & set(vb)
            if not common:
                continue
            dot = sum(va[e] * vb[e] for e in common)
            score = dot / (na * nb)
            if score < min_link_score:
                continue
            shared = sorted(
                common, key=lambda e: (-min(va[e], vb[e]), elem_meta[e][2])
            )[:5]
            link = {
                "a": {"id": a, "title": doc_titles[a]},
                "b": {"id": b, "title": doc_titles[b]},
                "score": round(score, 4),
                "shared": [
                    {**elem_public(e),
                     "weight": round(min(va[e], vb[e]), 3)}
                    for e in shared
                ],
            }
            links.append(link)
            adj_links[a].append(link)
            adj_links[b].append(link)
    links.sort(key=lambda x: -x["score"])
    links = links[:200]

    # Element hubs: elements shared by >= 2 documents.
    hub_weight = defaultdict(float)
    hub_docs = defaultdict(list)
    for did in doc_order:
        vec, _ = vectors[did]
        for eid, w in vec.items():
            hub_docs[eid].append(did)
            hub_weight[eid] += w
    hubs = []
    for eid, dids in sorted(hub_docs.items(), key=lambda kv: (-len(kv[1]), -hub_weight[kv[0]])):
        if len(dids) < 2:
            continue
        hubs.append({
            **elem_public(eid),
            "doc_count": len(dids),
            "weight": round(hub_weight[eid], 3),
            "docs": [{"id": d, "title": doc_titles[d]} for d in dids],
        })
        if len(hubs) >= 15:
            break

    # Auto clusters = connected components over links >= cluster_threshold.
    parent = {d: d for d in doc_order}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for link in links:
        if link["score"] >= cluster_threshold:
            union(link["a"]["id"], link["b"]["id"])
    comps = defaultdict(list)
    for did in doc_order:
        comps[find(did)].append(did)
    clusters = []
    for members in comps.values():
        # Shared elements across the cluster, weighted by summed doc weights.
        agg_w = defaultdict(float)
        occ = Counter()
        for did in members:
            vec, _ = vectors[did]
            for eid, w in vec.items():
                agg_w[eid] += w
                occ[eid] += 1
        shared_ids = [eid for eid, c in occ.items() if c >= 2]
        top_shared = sorted(shared_ids, key=lambda e: (-agg_w[e], elem_meta[e][2]))[:4]
        if len(members) >= 2 and top_shared:
            labels = [elem_meta[e][2] for e in top_shared[:3]]
            label = " / ".join(labels)
        elif len(members) == 1:
            vec, _ = vectors[members[0]]
            top = sorted(vec.items(), key=lambda kv: (-kv[1], elem_meta[kv[0]][2]))[:3]
            label = "独立文档" + ("（" + " / ".join(elem_meta[e][2] for e, _ in top) + "）" if top else "")
        else:
            label = "未命名分组"
        elements = [
            {**elem_public(e), "doc_count": occ[e], "weight": round(agg_w[e], 3)}
            for e in sorted(
                agg_w, key=lambda e: (-occ[e], -agg_w[e], elem_meta[e][2])
            )[:8]
            if occ[e] >= 2 or len(members) == 1
        ]
        clusters.append({
            "label": label,
            "docs": [{"id": d, "title": doc_titles[d]} for d in members],
            "elements": elements,
            "shared": bool(len(members) >= 2 and top_shared),
        })
    clusters.sort(key=lambda c: (-len(c["docs"]), c["label"]))

    result = {
        "ok": True,
        "stats": {
            "docs": n_docs,
            "elements": len(elem_meta),
            "by_kind": dict(by_kind),
            "links": len(links),
            "hubs": len(hubs),
            "clusters": len(clusters),
        },
        "clusters": clusters,
        "links": links,
        "hubs": hubs,
        "doc_elements": doc_elements(ws, doc_id) if doc_id else None,
        "kind_labels": KIND_LABELS,
    }
    return result
