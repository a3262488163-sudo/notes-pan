"""LLM-backed element extraction & element-graph generation (advanced feature).

Only called when the user enables/configures an LLM API in Settings. The LLM
returns structured elements + relations; this module builds the prompt, validates
and normalizes the result against the code-defined category definitions, and
caches the latest graph locally.
"""
import hashlib
import json
import time
from collections import Counter, defaultdict

from .htmlsafe import content_to_text

PROMPT_VERSION = "1"
MAX_TOTAL_CHARS = 24000
MAX_ELEMENTS = 120
MAX_RELATIONS = 300

CATEGORIES = {
    "logic": {
        "label": "逻辑要素",
        "aliases": ["逻辑", "逻辑要素", "logic"],
        "roles": {
            "definition": {"label": "概念/定义", "aliases": ["概念", "定义", "概念/定义", "定义/概念"]},
            "problem": {"label": "问题/目标", "aliases": ["问题", "目标", "问题/目标"]},
            "assumption": {"label": "假设/前提", "aliases": ["假设", "前提", "条件", "假设/前提"]},
            "claim": {"label": "论断/结论", "aliases": ["论断", "结论", "定理", "命题", "推论", "论断/结论", "定理/命题"]},
            "proof": {"label": "论证/推导", "aliases": ["论证", "推导", "证明", "论证/推导"]},
            "example": {"label": "例证/反例", "aliases": ["例证", "例子", "例", "反例", "例证/反例"]},
            "evidence": {"label": "依据/观察/数据", "aliases": ["依据", "观察", "数据", "依据/观察/数据"]},
            "citation": {"label": "引用/来源", "aliases": ["引用", "来源", "引用/来源"]},
            "open_question": {"label": "待解/开放问题", "aliases": ["待解", "开放问题", "遗留问题", "待解/开放问题"]},
        },
    },
    "narrative": {
        "label": "叙事要素",
        "aliases": ["叙事", "叙事要素", "故事", "narrative"],
        "roles": {
            "character": {"label": "角色", "aliases": ["角色", "人物", "角色/人物"]},
            "scene": {"label": "场景/地点", "aliases": ["场景", "地点", "场景/地点", "地点/场景"]},
            "time": {"label": "时间/时期", "aliases": ["时间", "时期", "时间/时期"]},
            "event": {"label": "事件/情节点", "aliases": ["事件", "情节点", "情节", "事件/情节点"]},
            "goal": {"label": "目标/动机", "aliases": ["目标", "动机", "目标/动机"]},
            "conflict": {"label": "冲突/障碍", "aliases": ["冲突", "障碍", "冲突/障碍"]},
            "clue": {"label": "线索/伏笔", "aliases": ["线索", "伏笔", "线索/伏笔"]},
            "reveal": {"label": "揭示/转折", "aliases": ["揭示", "转折", "反转", "真相", "揭示/转折"]},
            "prop": {"label": "道具/物件", "aliases": ["道具", "物件", "道具/物件"]},
            "rule": {"label": "规则/设定", "aliases": ["规则", "设定", "规则/设定", "世界观", "能力"]},
        },
    },
}

RELATION_TYPES = {
    "supports": {"label": "支撑/推导", "aliases": ["支撑", "推导", "证明", "导致", "支撑/推导"]},
    "depends_on": {"label": "依赖/使用", "aliases": ["依赖", "使用", "引用", "基于", "依赖/使用"]},
    "instantiates": {"label": "实例化/例证", "aliases": ["实例化", "例证", "举例", "体现", "实例化/例证"]},
    "contrasts": {"label": "反驳/对比", "aliases": ["反驳", "对比", "反例", "相反", "反驳/对比"]},
    "precedes": {"label": "时序/先于", "aliases": ["先于", "之后", "时序", "因果", "导致", "时序/先于"]},
    "appears_in": {"label": "出现/位于", "aliases": ["出现", "位于", "在场", "发生在", "出现/位于"]},
    "holds": {"label": "持有/使用", "aliases": ["持有", "拥有", "使用", "携带", "持有/使用"]},
    "pays_off": {"label": "回收/照应", "aliases": ["回收", "照应", "揭开", "伏笔回收", "回收/照应"]},
    "constrains": {"label": "约束", "aliases": ["约束", "限制", "规定", "阻碍", "约束/阻碍"]},
    "same_anchor": {"label": "同锚共享", "aliases": ["同锚", "同一", "相同", "共享", "同锚共享"]},
    "related": {"label": "相关", "aliases": ["相关", "关联", "联系"]},
}


def _norm(s) -> str:
    return str(s or "").strip().lower().replace(" ", "").replace("_", "")


_CAT_ALIAS = {}
need_constructs = set()  # placeholder to keep module simple
for _ck, _ci in CATEGORIES.items():
    _CAT_ALIAS[_norm(_ck)] = _ck
    for _a in _ci["aliases"]:
        _CAT_ALIAS[_norm(_a)] = _ck

_ROLE_ALIAS = {}       # norm alias -> (cat, role)
_ROLE_BY_CAT = defaultdict(dict)
for _ck, _ci in CATEGORIES.items():
    for _rk, _ri in _ci["roles"].items():
        names = [_rk, _ri["label"]] + list(_ri.get("aliases", []))
        for _n in names:
            _ROLE_ALIAS[_norm(_n)] = (_ck, _rk)
            _ROLE_BY_CAT[_ck][_norm(_n)] = _rk

_REL_ALIAS = {}
for _rk, _ri in RELATION_TYPES.items():
    for _n in [_rk, _ri["label"]] + list(_ri.get("aliases", [])):
        _REL_ALIAS[_norm(_n)] = _rk


def _lookup_alias(mapping, value):
    """Exact alias lookup; tolerates a trailing parenthetical like 定义（数学）."""
    rn = _norm(value)
    if rn in mapping:
        return mapping[rn]
    raw = str(value or "").strip()
    for sep in ("（", "(", ":", "：", "/"):
        if sep in raw:
            head = _norm(raw.split(sep, 1)[0])
            if head in mapping:
                return mapping[head]
    return None


def resolve_category(value):
    if value is None:
        return None
    return _lookup_alias(_CAT_ALIAS, value)


def resolve_role(role_value, category_value=None):
    rn = _norm(role_value)
    if not rn:
        return None, None
    ck = resolve_category(category_value) if category_value else None
    if ck:
        role_key = _lookup_alias(_ROLE_BY_CAT.get(ck, {}), role_value)
        if role_key:
            return ck, role_key
        # category explicitly given but role not in it -> 缺省按该类别模糊失败处理
        return None, None
    # no category: fall back to a globally unique role alias
    hit = _lookup_alias(_ROLE_ALIAS, role_value)
    if isinstance(hit, tuple):
        return hit
    if isinstance(hit, dict):
        # 同名次/role 冲突时无法确定类别，拒绝
        return None, None
    return None, None


def resolve_relation(value):
    if not str(value or "").strip():
        return "related"
    key = _lookup_alias(_REL_ALIAS, value)
    return key


def _default_notebook_id(ws):
    nbs = ws.list_notebooks()
    if any(n["id"] == "default" for n in nbs):
        return "default"
    return nbs[0]["id"] if nbs else "default"


def _doc_texts(ws, notebook_id=None):
    """Return list of (doc_id, title, text) for local live docs in one notebook.

    Folder membership is many-to-many; the implicit default notebook contains
    documents with no folder membership.
    """
    nb_id = notebook_id or _default_notebook_id(ws)
    nb_map = ws.doc_notebook_map()
    out = []
    for d in ws.list_docs():
        did = d["id"]
        memberships = nb_map.get(did, [])
        if nb_id == "default":
            if memberships:
                continue
        elif nb_id not in memberships:
            continue
        title = str((d.get("content") or {}).get("title", "") or "未命名笔记")
        lines = []
        for b in ws.list_blocks(did):
            txt = content_to_text(b.get("content") or {})
            if not txt:
                continue
            btype = b.get("type") or "paragraph"
            lines.append(f"[{btype}] {txt}")
        out.append((did, title, "\n".join(lines)))
    return out


def workspace_digest(ws, notebook_id=None) -> str:
    nb_id = notebook_id or _default_notebook_id(ws)
    h = hashlib.sha256()
    h.update(f"ai_elements_v{PROMPT_VERSION}:{nb_id}".encode("utf-8"))
    for did, title, text in _doc_texts(ws, nb_id):
        h.update(did.encode("utf-8"))
        h.update(b"\x00")
        h.update(title.encode("utf-8"))
        h.update(b"\x00")
        h.update(text.encode("utf-8"))
        h.update(b"\x01")
    return h.hexdigest()


def category_definitions_text() -> str:
    lines = []
    for ck, ci in CATEGORIES.items():
        lines.append(f"- {ck}（{ci['label']}）：")
        for rk, ri in ci["roles"].items():
            lines.append(f"    - {rk}（{ri['label']}）")
    return "\n".join(lines)


def relation_types_text() -> str:
    return "、".join(f"{k}（{v['label']}）" for k, v in RELATION_TYPES.items())


def build_payload(ws, notebook_id=None) -> dict:
    nb_id = notebook_id or _default_notebook_id(ws)
    nbs = ws.list_notebooks()
    nb = next((n for n in nbs if n["id"] == nb_id), None)
    if nb is None:
        raise ValueError("文档夹不存在")
    nb_name = nb.get("name") or nb_id
    docs = _doc_texts(ws, nb_id)
    if not docs:
        raise ValueError("该文档夹里没有本地文档，无法生成要素图")
    h = hashlib.sha256()
    h.update(f"ai_elements_v{PROMPT_VERSION}:{nb_id}".encode("utf-8"))
    for did, title, text in docs:
        h.update(did.encode("utf-8") + b"\x00" + title.encode("utf-8") + b"\x00" +
                 text.encode("utf-8") + b"\x01")
    digest = h.hexdigest()

    budget = MAX_TOTAL_CHARS
    truncated = False
    chunks = []
    total = 0
    for did, title, text in docs:
        header = f"=== 文档 doc_id={did} 标题={title} ===\n"
        body = text or "（空文档）"
        remain = budget - total - len(header)
        if remain <= 0:
            truncated = True
            break
        if len(body) > remain:
            body = body[:remain]
            truncated = True
        chunks.append(header + body)
        total += len(header) + len(body)
    docs_text = "\n\n".join(chunks)

    system = (
        "你是 notes-pan 笔记软件的要素抽取与编排器。"
        "你只输出一个 JSON 对象（不要 markdown、不要解释），严格基于给定文档内容，不要编造不存在的文档 ID。"
    )
    user = f"""请把下面这些笔记（属于同一个笔记本「{nb_name}」）拆分为两类「创作要素」，并给出要素之间的关系：
- 类型与角色（category / role）：
{category_definitions_text()}
- 关系类型（type）：
{relation_types_text()}

要求：
1. 每个要素必须有 category、role、label（简洁中文或术语）、anchor（规范化锚点：概念名/命题公式骨架/角色名/地点/物件/时间/URL/素材 hash，同义要素应使用相同 anchor）、doc_ids（来源文档 ID 数组）、evidence（原文短句证据）。
2. 关系用 elements 里的 id 引用：{{"from":"E1","to":"E2","type":"...","evidence":"...","weight":0.0~1.0}}。
3. 只抽取确实有创作意义的内容；元素数量控制在 {MAX_ELEMENTS} 以内，关系控制在 {MAX_RELATIONS} 以内。
4. 只输出如下结构的 JSON：
{{"elements":[{{"id":"E1","category":"logic","role":"definition","label":"...","anchor":"...","doc_ids":["..."],"evidence":"..."}}],"relations":[{{"from":"E1","to":"E2","type":"supports","evidence":"...","weight":0.8}}]}}

文档内容：
{docs_text}
"""
    return {
        "system": system,
        "user": user,
        "doc_ids": [d[0] for d in docs],
        "digest": digest,
        "truncated": truncated,
        "docs_count": len(docs),
        "total_chars": total,
        "notebook_id": nb_id,
        "notebook_name": nb_name,
    }


def normalize_result(data, valid_doc_ids) -> dict:
    valid_ids = set(valid_doc_ids or [])
    dropped_el = 0
    dropped_rel = 0
    raw_elements = data.get("elements") if isinstance(data, dict) else []
    raw_relations = data.get("relations") if isinstance(data, dict) else []
    if not isinstance(raw_elements, list):
        raw_elements = []
    if not isinstance(raw_relations, list):
        raw_relations = []

    elements = []
    id_map = {}
    label_map = {}
    used_ids = set()
    for idx, raw in enumerate(raw_elements[:MAX_ELEMENTS * 2]):
        if len(elements) >= MAX_ELEMENTS:
            break
        if not isinstance(raw, dict):
            dropped_el += 1
            continue
        role_val = raw.get("role") or raw.get("type") or raw.get("kind")
        cat_val = raw.get("category")
        ck, rk = resolve_role(role_val, cat_val)
        if not ck or not rk:
            # Some models put category in role or use unknown role values.
            dropped_el += 1
            continue
        label = str(raw.get("label") or raw.get("name") or raw.get("anchor") or
                    CATEGORIES[ck]["roles"][rk]["label"]).strip()[:120]
        anchor = str(raw.get("anchor") or label).strip()[:200]
        if not label or not anchor:
            dropped_el += 1
            continue
        raw_docs = raw.get("doc_ids")
        if raw_docs is None:
            raw_docs = raw.get("docs") or raw.get("doc_id") or []
        if isinstance(raw_docs, str):
            raw_docs = [raw_docs]
        if not isinstance(raw_docs, list):
            raw_docs = []
        doc_ids = []
        for d in raw_docs:
            ds = str(d)
            if ds in valid_ids and ds not in doc_ids:
                doc_ids.append(ds)
        raw_id = str(raw.get("id") or f"E{len(elements) + 1}").strip()
        new_id = raw_id
        k = 2
        while new_id in used_ids or not new_id:
            new_id = f"{raw_id}_{k}"
            k += 1
        used_ids.add(new_id)
        if raw_id and raw_id not in id_map:
            id_map[raw_id] = new_id
        label_map.setdefault(_norm(label), new_id)
        label_map.setdefault(_norm(anchor), new_id)
        el = {
            "id": new_id,
            "category": ck,
            "category_label": CATEGORIES[ck]["label"],
            "role": rk,
            "role_label": CATEGORIES[ck]["roles"][rk]["label"],
            "label": label,
            "anchor": anchor,
            "doc_ids": doc_ids,
            "evidence": str(raw.get("evidence") or "")[:400],
        }
        elements.append(el)

    relations = []
    seen_rel = set()
    for raw in raw_relations[:MAX_RELATIONS * 2]:
        if len(relations) >= MAX_RELATIONS:
            break
        if not isinstance(raw, dict):
            dropped_rel += 1
            continue
        f_raw = str(raw.get("from") or raw.get("source") or "").strip()
        t_raw = str(raw.get("to") or raw.get("target") or "").strip()
        f_id = id_map.get(f_raw) or label_map.get(_norm(f_raw))
        t_id = id_map.get(t_raw) or label_map.get(_norm(t_raw))
        if not f_id or not t_id or f_id == t_id:
            dropped_rel += 1
            continue
        rtype = resolve_relation(raw.get("type") or raw.get("relation"))
        if not rtype:
            dropped_rel += 1
            continue
        try:
            weight = float(raw.get("weight", 0.8))
        except (TypeError, ValueError):
            weight = 0.8
        weight = max(0.0, min(1.0, weight))
        key = (f_id, t_id, rtype)
        if key in seen_rel:
            continue
        seen_rel.add(key)
        relations.append({
            "from": f_id,
            "to": t_id,
            "type": rtype,
            "type_label": RELATION_TYPES[rtype]["label"],
            "weight": round(weight, 3),
            "evidence": str(raw.get("evidence") or "")[:400],
        })

    # Hubs: anchors shared by >= 2 elements or spanning >= 2 documents.
    by_anchor = defaultdict(list)
    for el in elements:
        if el["anchor"]:
            by_anchor[_norm(el["anchor"])].append(el)
    hubs = []
    for norm_a, els in sorted(by_anchor.items(), key=lambda kv: -len(kv[1])):
        docs = sorted({d for el in els for d in el["doc_ids"]})
        if len(els) >= 2 or len(docs) >= 2:
            hubs.append({
                "anchor": els[0]["anchor"],
                "element_ids": [el["id"] for el in els],
                "labels": [el["label"] for el in els][:6],
                "doc_ids": docs,
            })
        if len(hubs) >= 20:
            break

    # Groups: connected components over relations + same anchor.
    parent = {el["id"]: el["id"] for el in elements}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        if a in parent and b in parent:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

    for rel in relations:
        union(rel["from"], rel["to"])
    for els in by_anchor.values():
        if len(els) >= 2:
            first = els[0]["id"]
            for el in els[1:]:
                union(first, el["id"])
    comps = defaultdict(list)
    for el in elements:
        comps[find(el["id"])].append(el)
    by_id = {el["id"]: el for el in elements}
    groups = []
    for members in comps.values():
        if len(members) < 2:
            continue
        labels = []
        for el in members:
            if el["label"] not in labels:
                labels.append(el["label"])
        doc_ids = sorted({d for el in members for d in el["doc_ids"]})
        cats = Counter(el["category_label"] for el in members)
        groups.append({
            "label": " / ".join(labels[:3]),
            "element_ids": [el["id"] for el in members],
            "doc_ids": doc_ids,
            "category_mix": dict(cats),
        })
    groups.sort(key=lambda g: -len(g["element_ids"]))

    return {
        "elements": elements,
        "relations": relations,
        "hubs": hubs,
        "groups": groups,
        "counts": {
            "elements": len(elements),
            "relations": len(relations),
            "dropped_elements": dropped_el,
            "dropped_relations": dropped_rel,
        },
    }


def load_cached_graph(ws, key="default"):
    key = key or _default_notebook_id(ws)
    row = ws.conn.execute(
        "SELECT * FROM llm_graph_cache WHERE graph_key=?", (key,)
    ).fetchone()
    if not row:
        return None
    try:
        result = json.loads(row["result_json"] or "{}")
    except Exception:
        result = {}
    return {
        "created_at": float(row["created_at"] or 0),
        "provider": row["provider"] or "",
        "model": row["model"] or "",
        "digest": row["digest"] or "",
        "result": result,
    }


def save_cached_graph(ws, key, provider, model, digest, result):
    conn = ws.conn
    with conn:
        conn.execute(
            "INSERT INTO llm_graph_cache(graph_key,created_at,provider,model,digest,result_json) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(graph_key) DO UPDATE SET created_at=excluded.created_at, "
            "provider=excluded.provider, model=excluded.model, digest=excluded.digest, "
            "result_json=excluded.result_json",
            (key, time.time(), provider, model, digest,
             json.dumps(result, ensure_ascii=False)),
        )
