"""Tiny in-process WebDAV server for local dev and integration tests.

Supports PROPFIND (Depth: 1), GET, PUT, DELETE, MKCOL, optional Basic auth.
Mounted under /dav. Threaded, binds to 127.0.0.1 on an ephemeral port.
"""
import base64
import email.utils
import hashlib
import http.server
import threading
import urllib.parse
from pathlib import Path
from xml.sax.saxutils import escape

MOUNT = "/dav"


class MiniDavServer:
    def __init__(self, root, username=None, password=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        handler = type(
            "MiniDavHandler",
            (MiniDavHandler,),
            {"root": self.root, "username": username, "password": password},
        )
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self._thread = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}{MOUNT}"

    def start(self):
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()


class MiniDavHandler(http.server.BaseHTTPRequestHandler):
    root = None
    username = None
    password = None

    def log_message(self, fmt, *args):
        pass

    # ---------------- helpers ----------------

    def _authorized(self):
        if not self.username and not self.password:
            return True
        hdr = self.headers.get("Authorization", "")
        if not hdr.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(hdr[6:]).decode("utf-8")
        except Exception:
            return False
        return raw == f"{self.username}:{self.password}"

    def _require_auth(self):
        if self._authorized():
            return True
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="minidav"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _fs(self, url_path=None):
        path = urllib.parse.urlparse(url_path or self.path).path
        if not path.startswith(MOUNT):
            return None, None
        rel = urllib.parse.unquote(path[len(MOUNT):]).strip("/")
        root = Path(self.root).resolve()
        fs = (root / rel).resolve() if rel else root
        if fs != root and root not in fs.parents:
            return None, None
        return rel, fs

    def _href(self, rel, is_dir):
        parts = [urllib.parse.quote(p, safe="") for p in rel.split("/") if p]
        href = MOUNT + "/" + "/".join(parts)
        if is_dir and not href.endswith("/"):
            href += "/"
        return href

    def _send(self, code, body=b"", content_type=None):
        self.send_response(code)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _etag(self, fs: Path):
        return '"' + hashlib.md5(fs.read_bytes()).hexdigest() + '"'

    def _prop_entry(self, rel, fs: Path):
        is_dir = fs.is_dir()
        href = self._href(rel, is_dir)
        if is_dir:
            props = "<D:resourcetype><D:collection/></D:resourcetype>"
        else:
            props = (
                f"<D:resourcetype/>"
                f"<D:getcontentlength>{fs.stat().st_size}</D:getcontentlength>"
                f"<D:getetag>{escape(self._etag(fs))}</D:getetag>"
            )
        mtime = email.utils.formatdate(fs.stat().st_mtime, usegmt=True)
        props += f"<D:getlastmodified>{mtime}</D:getlastmodified>"
        return (
            f"<D:response><D:href>{escape(href)}</D:href>"
            f"<D:propstat><D:prop>{props}</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        )

    # ---------------- methods ----------------

    def do_PROPFIND(self):
        if not self._require_auth():
            return
        rel, fs = self._fs()
        if fs is None or not fs.exists():
            self._send(404)
            return
        # Drain request body if any.
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length:
                self.rfile.read(length)
        except Exception:
            pass
        depth = (self.headers.get("Depth") or "1").strip().lower()
        entries = [(rel, fs)]
        if fs.is_dir() and depth != "0":
            for child in sorted(fs.iterdir()):
                child_rel = f"{rel}/{child.name}" if rel else child.name
                entries.append((child_rel, child))
        parts = [self._prop_entry(r, f) for r, f in entries]
        xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<D:multistatus xmlns:D="DAV:">' + "".join(parts) + "</D:multistatus>"
        ).encode("utf-8")
        self._send(207, xml, "application/xml; charset=utf-8")

    def do_GET(self):
        if not self._require_auth():
            return
        rel, fs = self._fs()
        if fs is None or not fs.exists():
            self._send(404)
            return
        if fs.is_dir():
            self._send(405)
            return
        self._send(200, fs.read_bytes(), "application/octet-stream")

    def do_PUT(self):
        if not self._require_auth():
            return
        rel, fs = self._fs()
        if fs is None:
            self._send(400)
            return
        length = int(self.headers.get("Content-Length", "0") or 0)
        data = self.rfile.read(length) if length else b""
        existed = fs.exists()
        fs.parent.mkdir(parents=True, exist_ok=True)
        fs.write_bytes(data)
        self._send(204 if existed else 201)

    def do_DELETE(self):
        if not self._require_auth():
            return
        rel, fs = self._fs()
        if fs is None or not fs.exists() or fs == Path(self.root).resolve():
            self._send(404)
            return
        if fs.is_dir():
            self._send(405)
            return
        fs.unlink()
        self._send(204)

    def do_MKCOL(self):
        if not self._require_auth():
            return
        rel, fs = self._fs()
        if fs is None or rel == "":
            self._send(400)
            return
        if fs.exists():
            self._send(405)
            return
        fs.mkdir(parents=True, exist_ok=True)
        self._send(201)
