"""HTML sanitizer / plain-text extraction for rich blocks.

Blocks store HTML directly (content.html) plus a derived plain-text copy
(content.text) used for search, conflict display and empty checks.
Only an allowlist of inline formatting tags/attributes is kept; scripts,
event handlers, javascript: URLs and unknown attributes are stripped.
"""
import html
import re
from html.parser import HTMLParser

_ALLOWED_TAGS = {
    "b", "strong", "i", "em", "u", "s", "strike", "code", "br", "span", "div",
    "font", "a", "img", "mark", "sub", "sup",
}
_VOID_TAGS = {"br", "img"}

_ALLOWED_ATTRS = {
    "a": {"href", "data-asset", "data-name", "data-mime", "title", "target", "rel"},
    "img": {"data-asset", "data-name", "data-mime", "alt"},
    "font": {"color"},
    "span": {"style"},
    "div": {"style"},
}
_SAFE_STYLE_PROPS = {"color", "background-color", "font-weight", "font-style", "text-decoration"}
_SAFE_COLOR = re.compile(
    r"^(#[0-9a-fA-F]{3,8}|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)|"
    r"rgba\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*(0|1|0?\.\d+)\s*\)|"
    r"[a-zA-Z]{3,20})$"
)
_ASSET_HASH = re.compile(r"^[0-9a-f]{64}$")
_SAFE_HREF = re.compile(r"^(https?://|mailto:|#)", re.IGNORECASE)
_SAFE_URL_ATTR = re.compile(r"^(https?://|/api/assets/|#)", re.IGNORECASE)


def _safe_style(style: str) -> str:
    out = []
    for part in (style or "").split(";"):
        if ":" not in part:
            continue
        prop, val = part.split(":", 1)
        prop = prop.strip().lower()
        val = val.strip()
        if prop not in _SAFE_STYLE_PROPS:
            continue
        if prop in ("color", "background-color"):
            if not _SAFE_COLOR.match(val):
                continue
        elif prop == "font-weight":
            if not re.match(r"^(normal|bold|bolder|lighter|[1-9]00)$", val.lower()):
                continue
        elif prop == "font-style":
            if val.lower() not in ("normal", "italic", "oblique"):
                continue
        elif prop == "text-decoration":
            if not re.match(r"^[a-zA-Z\s-]+$", val):
                continue
        out.append(f"{prop}:{val}")
    return ";".join(out)


def _filter_attrs(tag: str, attrs):
    allowed = _ALLOWED_ATTRS.get(tag)
    if not allowed:
        return []
    result = []
    for k, v in attrs:
        k = (k or "").lower()
        if k not in allowed or v is None:
            continue
        v = html.unescape(str(v))
        if k in ("data-asset",):
            if not _ASSET_HASH.match(v):
                continue
        elif k == "href":
            if not _SAFE_HREF.match(v.strip()):
                continue
        elif k == "style":
            v = _safe_style(v)
            if not v:
                continue
        elif k == "color":
            if not _SAFE_COLOR.match(v.strip()):
                continue
        elif k in ("data-name", "data-mime", "alt", "title"):
            v = v[:300]
        elif k == "target":
            v = "_blank"
        elif k == "rel":
            v = "noopener noreferrer"
        result.append((k, v))
    if tag == "img" and not any(k == "data-asset" for k, _ in result):
        return None  # drop images that are not uploaded assets
    return result


class _Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self._depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS:
            return
        filtered = _filter_attrs(tag, attrs)
        if filtered is None:
            return
        attr_s = "".join(
            f' {k}="{html.escape(v, quote=True)}"' for k, v in filtered
        )
        if tag in _VOID_TAGS:
            self.out.append(f"<{tag}{attr_s}>")
        else:
            self.out.append(f"<{tag}{attr_s}>")
            self._depth += 1

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID_TAGS and tag.lower() in _ALLOWED_TAGS:
            self._depth -= 1
            self.out.append(f"</{tag.lower()}>")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        if self._depth > 0:
            self._depth -= 1
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        self.out.append(html.escape(data, quote=False))

    def handle_comment(self, data):
        pass

    def handle_decl(self, decl):
        pass

    def handle_pi(self, data):
        pass


def sanitize_html(text: str) -> str:
    if not text:
        return ""
    p = _Sanitizer()
    try:
        p.feed(text)
        p.close()
    except Exception:
        return html.escape(text, quote=False)
    return "".join(p.out)


class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []

    def handle_data(self, data):
        if data:
            self.parts.append(data)

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("br", "div", "p"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag.lower() in ("div", "p"):
            self.parts.append("\n")


def html_to_text(text: str) -> str:
    if not text:
        return ""
    p = _TextExtractor()
    try:
        p.feed(text)
        p.close()
    except Exception:
        return text
    s = "".join(p.parts)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def content_to_text(content) -> str:
    if not isinstance(content, dict):
        return ""
    txt = content.get("text")
    if isinstance(txt, str) and txt.strip():
        # Keep stored plain text, but if the block only has html use the html.
        return txt
    if content.get("html"):
        return html_to_text(str(content["html"]))
    if content.get("table") is not None:
        from .tables import table_to_text
        return table_to_text(content.get("table"))
    if isinstance(txt, str):
        return txt
    return ""
