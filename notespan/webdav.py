"""WebDAV StorageBackend (works with AList's /dav endpoint).

Only needs list/get/put/delete + MKCOL for parent collections. Uses stdlib
urllib so there are no extra dependencies.

Mounting notes for AList:
  base_url = "http://127.0.0.1:5244/dav"   (username/password = AList admin)
  Then the backend root corresponds to AList's root directory ("/").
"""
import base64
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .backend import (
    AuthExpiredError,
    BackendError,
    NetworkError,
    QuotaExceededError,
    RemoteObj,
    StorageBackend,
)

PROPFIND_BODY = (
    b'<?xml version="1.0" encoding="utf-8"?>'
    b'<D:propfind xmlns:D="DAV:"><D:prop>'
    b"<D:resourcetype/><D:getcontentlength/><D:getetag/><D:getlastmodified/>"
    b"</D:prop></D:propfind>"
)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


class WebDavBackend(StorageBackend):
    supports_get_progress = True

    def __init__(self, base_url: str, username: str = "", password: str = "",
                 timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        parsed = urllib.parse.urlparse(self.base_url)
        self.base_path = parsed.path.rstrip("/")
        self.timeout = timeout
        self._known_dirs = set()
        headers = {}
        if username or password:
            token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
            headers["Authorization"] = f"Basic {token}"
        self._auth_headers = headers
        # Explicit proxy handling off: base_url is explicit and should be reached directly.
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # ---------------- helpers ----------------

    def _url(self, name: str, is_dir: bool = False) -> str:
        name = name.strip("/")
        url = self.base_url
        if name:
            url += "/" + "/".join(urllib.parse.quote(seg, safe="") for seg in name.split("/"))
        if is_dir and not url.endswith("/"):
            url += "/"
        return url

    def _rel_from_href(self, href: str):
        path = urllib.parse.unquote(urllib.parse.urlparse(href).path)
        if self.base_path and path.startswith(self.base_path):
            rel = path[len(self.base_path):]
        else:
            rel = path
        rel = rel.strip("/")
        return rel

    def _request(self, method: str, url: str, data: bytes = None, headers: dict = None,
                 name: str = "", on_chunk=None):
        h = dict(self._auth_headers)
        if headers:
            h.update(headers)
        req = urllib.request.Request(url, data=data, method=method, headers=h)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                if on_chunk is None:
                    return resp.status, resp.read()
                total = None
                cl = resp.headers.get("Content-Length")
                if cl and cl.strip().isdigit():
                    total = int(cl.strip())
                chunks = []
                loaded = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    loaded += len(chunk)
                    try:
                        on_chunk(loaded, total)
                    except Exception:
                        pass
                return resp.status, b"".join(chunks)
        except urllib.error.HTTPError as e:
            code = e.code
            detail = ""
            try:
                detail = e.read(200).decode("utf-8", "replace")
            except Exception:
                pass
            if code == 401:
                raise AuthExpiredError(f"{method} {name or url}: HTTP 401 (re-auth required)") from None
            if code == 404:
                raise FileNotFoundError(name or url) from None
            if code in (507, 413):
                raise QuotaExceededError(f"{method} {name or url}: HTTP {code} (quota/storage)") from None
            if method == "MKCOL" and code in (301, 302, 303, 307, 308, 405):
                return code, b""  # collection already exists; keep going
            raise BackendError(f"{method} {name or url}: HTTP {code} {detail[:160]}") from None
        except urllib.error.URLError as e:
            raise NetworkError(f"{method} {name or url}: {e.reason}") from None
        except (TimeoutError, OSError) as e:
            raise NetworkError(f"{method} {name or url}: {e}") from None

    def _ensure_parents(self, name: str):
        parts = name.strip("/").split("/")[:-1]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}" if cur else part
            if cur in self._known_dirs:
                continue
            status, _ = self._request("MKCOL", self._url(cur, is_dir=True),
                                      headers={"Content-Length": "0"}, name=cur)
            if status in (200, 201, 204, 301, 302, 405):
                self._known_dirs.add(cur)
            else:
                raise BackendError(f"MKCOL {cur}: unexpected HTTP {status}")

    def _propfind(self, url: str, name: str):
        body = PROPFIND_BODY
        status, raw = self._request(
            "PROPFIND", url, data=body, name=name,
            headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8",
                     "Content-Length": str(len(body))},
        )
        if status != 207:
            raise BackendError(f"PROPFIND {name}: unexpected HTTP {status}")
        try:
            root = ET.fromstring(raw)
        except ET.ParseError as e:
            raise BackendError(f"PROPFIND {name}: bad XML: {e}") from None
        entries = []
        for resp in root:
            if _local(resp.tag) != "response":
                continue
            href = None
            is_collection = False
            size = 0
            etag = ""
            lastmod = ""
            for child in resp:
                tag = _local(child.tag)
                if tag == "href":
                    href = (child.text or "").strip()
                elif tag == "propstat":
                    status_el = None
                    prop_el = None
                    for pc in child:
                        if _local(pc.tag) == "status":
                            status_el = pc
                        elif _local(pc.tag) == "prop":
                            prop_el = pc
                    if prop_el is None:
                        continue
                    if status_el is not None and "200" not in (status_el.text or ""):
                        continue
                    for p in prop_el:
                        ptag = _local(p.tag)
                        if ptag == "resourcetype":
                            for rt in p:
                                if _local(rt.tag) == "collection":
                                    is_collection = True
                        elif ptag == "getcontentlength":
                            try:
                                size = int((p.text or "0").strip() or 0)
                            except ValueError:
                                size = 0
                        elif ptag == "getetag":
                            etag = (p.text or "").strip()
                        elif ptag == "getlastmodified":
                            lastmod = (p.text or "").strip()
            if href is None:
                continue
            fingerprint = etag or f"{size}:{lastmod}"
            entries.append({
                "href": href,
                "is_collection": is_collection,
                "size": size,
                "fingerprint": fingerprint,
            })
        return entries

    # ---------------- StorageBackend ----------------

    def list(self, prefix: str = ""):
        prefix = prefix.strip("/")
        start_url = self._url(prefix, is_dir=True)
        out = []
        queue = [(start_url, prefix)]
        seen_dirs = {prefix}
        while queue:
            url, rel_dir = queue.pop(0)
            try:
                entries = self._propfind(url, rel_dir)
            except FileNotFoundError:
                continue
            for e in entries:
                rel = self._rel_from_href(e["href"])
                if rel == rel_dir:
                    continue
                if e["is_collection"]:
                    if rel not in seen_dirs:
                        seen_dirs.add(rel)
                        queue.append((self._url(rel, is_dir=True), rel))
                else:
                    if prefix and not rel.startswith(prefix + "/"):
                        continue
                    out.append(RemoteObj(
                        name=rel,
                        size=e["size"],
                        fingerprint=e["fingerprint"],
                    ))
        out.sort(key=lambda o: o.name)
        return out

    def get(self, name: str, progress=None) -> bytes:
        _, data = self._request("GET", self._url(name), name=name, on_chunk=progress)
        return data

    def put(self, name: str, data: bytes) -> None:
        self._ensure_parents(name)
        try:
            self._request("PUT", self._url(name), data=data, name=name,
                          headers={"Content-Type": "application/octet-stream",
                                   "Content-Length": str(len(data))})
        except BackendError:
            raise
        except FileNotFoundError:
            raise BackendError(f"PUT {name}: parent collection missing")

    def delete(self, name: str) -> None:
        try:
            self._request("DELETE", self._url(name), name=name)
        except FileNotFoundError:
            pass
