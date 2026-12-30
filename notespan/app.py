"""notes-pan main desktop-style app.

Run:  python -m notespan.app [--port 8765] [--data-dir D:/notes-pan/app-data]
A local Flask server + web UI (opened as an Edge app window when available).
It wraps the sync engine with:
  - online / offline / service-down / netdisk-auth status detection;
  - offline-first local editing (ops queue locally, auto-sync when back);
  - re-login with account + password only (secrets kept with Windows DPAPI);
  - Baidu OAuth re-authorization if the refresh_token in AList expires.
"""
import argparse
import base64
import hashlib
import http.server
import io
import json
import mimetypes
import os
import re
import secrets
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlparse

from cryptography.exceptions import InvalidTag
from flask import Flask, jsonify, request, send_file, send_from_directory

from .backend import (
    AuthExpiredError,
    BackendError,
    IntegrityError,
    NetworkError,
    QuotaExceededError,
)
from .search import SearchError, search_workspace
from .crypto import decrypt_blob, encrypt_blob, unwrap_key
from . import ai_elements, llm, onboarding, pm, userdb
from .hlc import hlc_key
from .elements import organize_workspace
from .tables import default_table_content, normalize_table_content
from .htmlsafe import content_to_text, html_to_text, sanitize_html
from .secret import SecretError, protect_text, unprotect_text
from .sync import ChainError, SyncEngine
from .webdav import WebDavBackend
from .workspace import DEFAULT_NOTEBOOK_ID, DocEvictedError, Workspace, row_to_block, utcnow

if getattr(sys, "frozen", False):
    # PyInstaller bundle: resources live in the extraction dir, writable
    # app-data / optional tools live next to the executable.
    APP_ROOT = Path(sys.executable).resolve().parent
    BASE_DIR = Path(getattr(sys, "_MEIPASS", APP_ROOT))
else:
    BASE_DIR = Path(__file__).resolve().parent.parent
    APP_ROOT = BASE_DIR

BAIDU_CLIENT_ID = "hq9yQ9w9kR4YHj1kyYafLygVocobh7Sf"
BAIDU_CLIENT_SECRET = "YH2VpZcFJHYNnV6vLfHQXDBhcE7ZChyE"
BAIDU_REDIRECT_URI = "https://alistgo.com/tool/baidu/callback"
BAIDU_AUTH_URL = (
    "https://openapi.baidu.com/oauth/2.0/authorize?"
    + urlencode({
        "response_type": "code",
        "client_id": BAIDU_CLIENT_ID,
        "redirect_uri": BAIDU_REDIRECT_URI,
        "scope": "basic,netdisk",
        "display": "page",
    })
)

ASSET_LEVELS = ("auto", "on_demand", "manual", "off")

# Workspace directory name inside the netdisk (one directory = one workspace).
WORKSPACE_DIR_RE = re.compile(r"^[^\\/:*?\"<>|\x00-\x1f]{1,64}$")
DEFAULT_WORKSPACE_DIR = "notes-pan"


def valid_workspace_dir(name) -> bool:
    raw = "" if name is None else str(name)
    if not raw or raw != raw.strip() or raw != name:
        return False
    name = raw
    if name in (".", "..") or name.startswith("."):
        return False
    return bool(WORKSPACE_DIR_RE.match(name))


def _next_workspace_dir(name: str) -> str:
    """Suggest an unused sibling directory name: notes-pan -> notes-pan-2 ..."""
    base = name or DEFAULT_WORKSPACE_DIR
    return base + "-2"

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class AuthError(Exception):
    pass


# ----------------------------------------------------------------------------
# tiny HTTP helpers
# ----------------------------------------------------------------------------

def origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def dav_remote_to_fs_path(remote_url: str) -> str:
    path = urlparse(remote_url).path.rstrip("/")
    if path.startswith("/dav"):
        rest = path[len("/dav"):].strip("/")
        return "/" + rest if rest else "/"
    rest = path.strip("/")
    return "/" + rest if rest else "/"


def _http_raw(method: str, url: str, body: bytes = None, headers: dict = None,
              timeout: float = 8.0):
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            data = e.read()
        except Exception:
            data = b""
        return e.code, data
    except urllib.error.URLError as e:
        raise NetworkError(str(e.reason)) from None
    except (TimeoutError, OSError) as e:
        raise NetworkError(str(e)) from None


def http_json(method: str, url: str, body=None, token: str = None,
              timeout: float = 8.0):
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = token
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    status, raw = _http_raw(method, url, data, headers, timeout)
    try:
        return status, json.loads(raw.decode("utf-8"))
    except Exception:
        return status, {"_raw": raw.decode("utf-8", "replace")[:400]}


def ping_alist(origin: str, timeout: float = 3.0) -> bool:
    """True if origin is an AList server; False if reachable but not AList."""
    status, raw = _http_raw("GET", origin.rstrip("/") + "/ping", timeout=timeout)
    return status == 200 and raw.strip() == b"pong"


class AListClient:
    def __init__(self, origin: str, timeout: float = 10.0):
        self.origin = origin.rstrip("/")
        self.timeout = timeout

    def login(self, username: str, password: str) -> str:
        status, resp = http_json(
            "POST", self.origin + "/api/auth/login",
            {"username": username, "password": password}, timeout=self.timeout,
        )
        if status == 200 and resp.get("code") == 200:
            token = (resp.get("data") or {}).get("token")
            if token:
                return token
        msg = resp.get("message") or resp.get("_raw") or f"HTTP {status}"
        if status in (401, 403) or (status == 200 and resp.get("code") in (400, 401, 403)):
            raise AuthError(msg)
        raise BackendError(f"AList login failed: {msg}")

    def fs_list(self, token: str, path: str):
        status, resp = http_json(
            "POST", self.origin + "/api/fs/list",
            {"path": path, "page": 1, "per_page": 1, "refresh": False},
            token=token, timeout=max(self.timeout, 20.0),
        )
        return status, resp

    def fs_mkdir(self, token: str, path: str):
        return http_json(
            "POST", self.origin + "/api/fs/mkdir", {"path": path},
            token=token, timeout=max(self.timeout, 20.0),
        )

    def storage_list(self, token: str):
        return http_json("GET", self.origin + "/api/admin/storage/list",
                         token=token, timeout=self.timeout)

    def storage_get(self, token: str, sid: int):
        return http_json("GET", self.origin + f"/api/admin/storage/get?id={sid}",
                         token=token, timeout=self.timeout)

    def storage_update(self, token: str, obj: dict):
        return http_json("POST", self.origin + "/api/admin/storage/update", obj,
                         token=token, timeout=self.timeout)

    def storage_create(self, token: str, obj: dict):
        return http_json("POST", self.origin + "/api/admin/storage/create", obj,
                         token=token, timeout=self.timeout)


def probe_remote(remote_url: str, username: str, password: str,
                 timeout: float = 8.0) -> dict:
    """Check reachability + AList auth + netdisk (Baidu) storage health."""
    origin = origin_of(remote_url)
    try:
        is_alist = ping_alist(origin, timeout=min(3.0, timeout))
    except NetworkError as e:
        return {
            "kind": "offline", "service": "offline", "auth": "unknown",
            "netdisk": "unknown", "message": "无法连接网盘服务（离线或服务未启动）",
            "detail": str(e),
        }

    if is_alist:
        client = AListClient(origin, timeout=timeout)
        try:
            token = client.login(username, password)
        except AuthError as e:
            return {
                "kind": "auth", "service": "ok", "auth": "expired",
                "netdisk": "unknown", "message": "网盘服务账号或密码错误",
                "detail": str(e),
            }
        except NetworkError as e:
            return {
                "kind": "offline", "service": "offline", "auth": "unknown",
                "netdisk": "unknown", "message": "无法连接网盘服务（离线或服务未启动）",
                "detail": str(e),
            }
        except BackendError as e:
            return {
                "kind": "error", "service": "ok", "auth": "error",
                "netdisk": "unknown", "message": "网盘服务登录失败",
                "detail": str(e),
            }
        fs_path = dav_remote_to_fs_path(remote_url)
        try:
            status, resp = client.fs_list(token, fs_path)
        except NetworkError as e:
            return {
                "kind": "offline", "service": "offline", "auth": "unknown",
                "netdisk": "unknown", "message": "无法连接网盘服务（离线或服务未启动）",
                "detail": str(e),
            }
        except BackendError as e:
            return {
                "kind": "error", "service": "ok", "auth": "ok",
                "netdisk": "error", "message": "读取网盘目录失败", "detail": str(e),
            }
        if status == 200 and resp.get("code") == 200:
            return {"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
                    "message": "", "detail": ""}
        msg = str(resp.get("message") or resp.get("_raw") or f"HTTP {status}")
        if "not found" in msg.lower():
            # Directory doesn't exist yet (fresh target): try to create it.
            try:
                mstatus, mresp = client.fs_mkdir(token, fs_path)
            except NetworkError as e:
                return {
                    "kind": "offline", "service": "offline", "auth": "unknown",
                    "netdisk": "unknown", "message": "无法连接网盘服务（离线或服务未启动）",
                    "detail": str(e),
                }
            if mstatus == 200 and mresp.get("code") == 200:
                return {"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
                        "message": "", "detail": "", "created_path": fs_path}
            msg2 = mresp.get("message") or msg
            return {
                "kind": "netdisk", "service": "ok", "auth": "ok", "netdisk": "expired",
                "message": "百度网盘授权可能已失效，请重新授权",
                "detail": f"无法创建网盘目录 {fs_path}: {msg2}",
            }
        return {
            "kind": "netdisk", "service": "ok", "auth": "ok", "netdisk": "expired",
            "message": "百度网盘授权可能已失效，请重新授权",
            "detail": msg,
        }

    # Generic WebDAV server (not AList): verify with PROPFIND.
    backend = WebDavBackend(remote_url, username, password, timeout=timeout)
    try:
        backend.list("")
    except AuthExpiredError as e:
        return {
            "kind": "auth", "service": "ok", "auth": "expired",
            "netdisk": "unknown", "message": "网盘账号或密码错误", "detail": str(e),
        }
    except NetworkError as e:
        return {
            "kind": "offline", "service": "offline", "auth": "unknown",
            "netdisk": "unknown", "message": "无法连接网盘服务（离线或服务未启动）",
            "detail": str(e),
        }
    except BackendError as e:
        return {
            "kind": "netdisk", "service": "ok", "auth": "ok", "netdisk": "error",
            "message": "网盘访问失败", "detail": str(e),
        }
    return {"kind": "ok", "service": "ok", "auth": "ok", "netdisk": "ok",
            "message": "", "detail": ""}


def _baidu_get_json(url: str, timeout: float = 20.0) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "pan.baidu.com"}
    status, raw = _http_raw("GET", url, headers=headers, timeout=timeout)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {"error": f"HTTP {status}", "_raw": raw.decode("utf-8", "replace")[:300]}


def baidu_exchange_code_for_tokens(code: str) -> dict:
    url = "https://openapi.baidu.com/oauth/2.0/token?" + urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "client_id": BAIDU_CLIENT_ID,
        "client_secret": BAIDU_CLIENT_SECRET,
        "redirect_uri": BAIDU_REDIRECT_URI,
    })
    return _baidu_get_json(url)


def baidu_refresh_tokens(refresh_token: str) -> dict:
    """Exchange refresh_token for a fresh access_token. Baidu rotates refresh_token:
    callers MUST persist the returned refresh_token back into storage."""
    url = "https://openapi.baidu.com/oauth/2.0/token?" + urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": BAIDU_CLIENT_ID,
        "client_secret": BAIDU_CLIENT_SECRET,
    })
    return _baidu_get_json(url)


def baidu_user_info(access_token: str) -> dict:
    url = "https://pan.baidu.com/rest/2.0/xpan/nas?" + urlencode({
        "method": "uinfo", "access_token": access_token, "vip_version": "2",
    })
    return _baidu_get_json(url)


def extract_baidu_code(text: str) -> str:
    if not text:
        return ""
    decoded = unquote(text)
    m = re.search(r"code=([0-9a-zA-Z_-]{8,})", decoded)
    return m.group(1) if m else ""


def _find_edge_exe():
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        os.path.join(local, r"Microsoft\Edge\Application\msedge.exe") if local else "",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(local, r"Google\Chrome\Application\chrome.exe") if local else "",
    ]
    for p in candidates:
        if p and Path(p).is_file():
            return p
    return None


# ---- minimal WebSocket client for Chrome/Edge DevTools (captures OAuth redirect
# before the alistgo callback page finishes loading/errors) ----

def _ws_send_frame(sock, opcode: int, payload: bytes = b""):
    mask = os.urandom(4)
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack(">H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack(">Q", n))
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + mask + masked)


def _ws_recv_exact(sock, n: int):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _ws_read_frame(sock):
    head = _ws_recv_exact(sock, 2)
    if not head:
        return None, None
    b1, b2 = head[0], head[1]
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        extra = _ws_recv_exact(sock, 2)
        if not extra:
            return None, None
        length = struct.unpack(">H", extra)[0]
    elif length == 127:
        extra = _ws_recv_exact(sock, 8)
        if not extra:
            return None, None
        length = struct.unpack(">Q", extra)[0]
    mask = _ws_recv_exact(sock, 4) if masked else None
    payload = _ws_recv_exact(sock, length) if length else b""
    if payload is None:
        return None, None
    if masked and mask:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _make_oauth_callback_cert(cert_dir: Path):
    """Create a short-lived self-signed cert for intercepting alistgo.com locally."""
    import datetime
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    cert_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "alistgo.com")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("alistgo.com")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = cert_dir / "oauth-callback.crt"
    key_path = cert_dir / "oauth-callback.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    spki = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    spki_b64 = base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")
    return cert_path, key_path, spki_b64


class _LocalCallbackHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        session = getattr(self.server, "session", None)
        code = extract_baidu_code(self.path) if "code=" in self.path else ""
        if session is not None and code:
            body = (
                "<!doctype html><html><head><meta charset='utf-8'>"
                "<title>授权成功</title></head><body style='font-family:sans-serif;"
                "padding:40px'><h2>百度网盘授权成功</h2>"
                "<p>正在返回 notes-pan，可关闭此窗口。</p></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            session._set_captured(code, "https://alistgo.com" + self.path)
            return
        body = b"<html><body>notes-pan OAuth callback (waiting for code)</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class _LocalCallbackServer(http.server.ThreadingHTTPServer):
    # Windows: no SO_REUSEADDR (it would allow two binds); see server_bind.
    allow_reuse_address = (sys.platform != "win32")
    daemon_threads = True
    ssl_context = None
    session = None

    def server_bind(self):
        # On Windows SO_REUSEADDR lets a second process bind the same port and
        # silently steal/ignore requests; use SO_EXCLUSIVEADDRUSE so that a busy
        # 127.0.0.1:443 fails loudly and we fall back to DevTools capture.
        if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            try:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            except OSError:
                pass
        super().server_bind()

    def get_request(self):
        sock, addr = super().get_request()
        return self.ssl_context.wrap_socket(sock, server_side=True), addr


class BaiduBrowserSession:
    """Open Edge/Chrome on Baidu's official OAuth page and capture the callback code.

    Capture works without relying on the alistgo.com callback page at all:
      1. A temporary local HTTPS server on 127.0.0.1:443 serves the registered
         redirect URI host (alistgo.com mapped to 127.0.0.1 in the dedicated
         browser profile, trusting only our generated cert via SPKI pinning).
         When Baidu redirects to /tool/baidu/callback?code=..., the request hits
         our local server directly and the code is captured immediately.
      2. In parallel a DevTools WebSocket listens to Network.requestWillBeSent
         before Page.navigate, as a fallback if port 443 is unavailable.
    If no Chromium browser is available, falls back to the system browser
    (manual paste still available in the UI).
    """

    def __init__(self, auth_url: str, profile_dir, timeout: float = 300.0,
                 extra_args=None):
        self.auth_url = auth_url
        self.profile_dir = Path(profile_dir)
        self.timeout = timeout
        self.extra_args = list(extra_args or [])
        self.port = None
        self.process = None
        self.target_id = None
        self.edge = _find_edge_exe()
        self._captured_code = None
        self._captured_url = ""
        self._captured_lock = threading.Lock()
        self._watcher_stop = threading.Event()
        self._watcher_thread = None
        self._ws_sock = None
        self._callback_server = None
        self._callback_thread = None
        self._callback_spki = None
        self._callback_cert_files = []
        self._gone_since = None

    def _set_captured(self, code: str, detail: str = ""):
        with self._captured_lock:
            if not self._captured_code:
                self._captured_code = code
                self._captured_url = (detail or "")[:800]

    def _start_local_callback(self) -> bool:
        """Serve https://alistgo.com/tool/baidu/callback locally on 127.0.0.1:443."""
        try:
            cert_file, key_file, spki = _make_oauth_callback_cert(self.profile_dir)
            self._callback_cert_files = [cert_file, key_file]
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(cert_file), str(key_file))
            srv = _LocalCallbackServer(("127.0.0.1", 443), _LocalCallbackHandler)
            srv.ssl_context = ctx
            srv.session = self
            t = threading.Thread(
                target=srv.serve_forever, kwargs={"poll_interval": 0.1},
                name="baidu-callback-https", daemon=True,
            )
            t.start()
            self._callback_server = srv
            self._callback_thread = t
            self._callback_spki = spki
            return True
        except Exception:
            self._stop_local_callback()
            return False

    def _stop_local_callback(self):
        srv = self._callback_server
        self._callback_server = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        t = self._callback_thread
        self._callback_thread = None
        if t is not None and t is not threading.current_thread():
            try:
                t.join(timeout=0.5)
            except Exception:
                pass
        for p in self._callback_cert_files:
            try:
                Path(p).unlink(missing_ok=True)
            except Exception:
                pass
        self._callback_cert_files = []

    def start(self) -> bool:
        """True if a Chromium browser with auto-capture was launched."""
        if not self.edge:
            webbrowser.open(self.auth_url)
            return False
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            self.port = _free_port(9300)
            intercept = self._start_local_callback()
            args = [
                self.edge,
                f"--remote-debugging-port={self.port}",
                f"--user-data-dir={self.profile_dir}",
                "--no-first-run", "--no-default-browser-check",
                "--remote-allow-origins=*",
                "--window-size=1100,840",
            ]
            if intercept and self._callback_spki:
                args += [
                    "--no-proxy-server",
                    "--host-resolver-rules=MAP alistgo.com 127.0.0.1",
                    f"--ignore-certificate-errors-spki-list={self._callback_spki}",
                ]
                args += self.extra_args + [self.auth_url]
                navigate_on_connect = False
            else:
                args += self.extra_args + ["about:blank"]
                navigate_on_connect = True
            kwargs = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, close_fds=True)
            self.process = subprocess.Popen(args, **kwargs)
            self._watcher_stop.clear()
            self._watcher_thread = threading.Thread(
                target=self._cdp_watch_loop, args=(self.port, navigate_on_connect),
                name="baidu-cdp-watch", daemon=True,
            )
            self._watcher_thread.start()
            return True
        except Exception:
            self._stop_local_callback()
            webbrowser.open(self.auth_url)
            self.process = None
            self.port = None
            return False

    def _targets(self):
        if not self.port:
            return []
        try:
            status, raw = _http_raw("GET", f"http://127.0.0.1:{self.port}/json/list",
                                    timeout=1.0)
        except Exception:
            return []
        if status != 200:
            return []
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return []
        return data if isinstance(data, list) else []

    def _cdp_watch_loop(self, debug_port: int, navigate_on_connect: bool = True):
        """Connect to the auth page target and watch navigation events for code."""
        ws_url = None
        target_id = None
        # Wait for the auth page target (Edge may take a few seconds on first launch).
        deadline = time.time() + 30
        while time.time() < deadline and not self._watcher_stop.is_set():
            try:
                status, raw = _http_raw(
                    "GET", f"http://127.0.0.1:{debug_port}/json/list", timeout=1.0
                )
                if status == 200:
                    targets = json.loads(raw.decode("utf-8"))
                    pages = [t for t in targets if t.get("type") == "page" and t.get("url")]
                    pref = [t for t in pages
                            if "openapi.baidu.com" in (t.get("url") or "")
                            or "/oauth/" in (t.get("url") or "")
                            or self.auth_url[:48] in (t.get("url") or "")]
                    plain = [t for t in pages
                             if not (t.get("url") or "").startswith("chrome")]
                    cand = pref or plain
                    if cand and cand[0].get("webSocketDebuggerUrl"):
                        ws_url = cand[0]["webSocketDebuggerUrl"]
                        target_id = cand[0].get("id")
                        break
            except Exception:
                pass
            time.sleep(0.1)
        if not ws_url or self._watcher_stop.is_set():
            return

        def report_code(text: str) -> bool:
            if "code=" not in text:
                return False
            m = re.search(r"code=([0-9a-zA-Z_-]{8,})", text)
            if not m:
                return False
            if not any(k in text for k in ("url", "request", "alistgo", "oauth", "callback")):
                return False
            self._set_captured(m.group(1), text[:800])
            if target_id:
                self.target_id = target_id
            return True

        while not self._watcher_stop.is_set() and not self._captured_code:
            sock = None
            try:
                u = urlparse(ws_url)
                sock = socket.create_connection((u.hostname, u.port), timeout=3)
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                req = (
                    f"GET {u.path} HTTP/1.1\r\n"
                    f"Host: {u.hostname}:{u.port}\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    "Sec-WebSocket-Version: 13\r\n\r\n"
                )
                sock.sendall(req.encode("ascii"))
                sock.settimeout(3)
                head = b""
                while b"\r\n\r\n" not in head and len(head) < 65536:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise OSError("websocket closed during handshake")
                    head += chunk
                status_line = head.split(b"\r\n", 1)[0]
                if b" 101 " not in status_line:
                    raise OSError(f"websocket upgrade failed: {status_line!r}")
                self._ws_sock = sock
                _ws_send_frame(sock, 1, json.dumps({"id": 1, "method": "Network.enable"}).encode())
                _ws_send_frame(sock, 1, json.dumps({"id": 2, "method": "Page.enable"}).encode())
                if navigate_on_connect:
                    # Fallback path (no local HTTPS interception): navigate only
                    # after Network.enable so even an instant redirect is captured.
                    _ws_send_frame(sock, 1, json.dumps({
                        "id": 3, "method": "Page.navigate",
                        "params": {"url": self.auth_url},
                    }).encode())
                sock.settimeout(0.4)
                while not self._watcher_stop.is_set() and not self._captured_code:
                    try:
                        opcode, payload = _ws_read_frame(sock)
                    except socket.timeout:
                        continue
                    except Exception:
                        break
                    if opcode is None:
                        break
                    if opcode == 9:  # ping
                        try:
                            _ws_send_frame(sock, 10, payload or b"")
                        except Exception:
                            pass
                    elif opcode == 1:
                        text = payload.decode("utf-8", "replace")
                        if report_code(text):
                            break
                    elif opcode == 8:
                        break
                if self._captured_code:
                    break
            except Exception:
                pass
            finally:
                try:
                    if sock is not None:
                        sock.close()
                except Exception:
                    pass
                self._ws_sock = None
            if not self._watcher_stop.is_set() and not self._captured_code:
                time.sleep(0.3)

    def poll_code(self):
        with self._captured_lock:
            if self._captured_code:
                return self._captured_code
        for t in self._targets():
            url = t.get("url") or ""
            if "code=" in url:
                code = extract_baidu_code(url)
                if code:
                    self.target_id = t.get("id")
                    return code
        return None

    def _page_targets(self):
        return [t for t in self._targets() if t.get("type") == "page"]

    def exited(self) -> bool:
        """True once the auth browser window is really gone.

        Edge on Windows may re-launch itself (compat-layer relaunch) and the
        launcher process we spawned exits immediately while the real browser
        window is still open, so ``process.poll()`` alone is NOT a sign that
        the user closed the window. Keep treating the window as alive while
        the DevTools endpoint still lists a page target, and require the
        window to stay gone for a short grace period before reporting exit.
        """
        if self._page_targets():
            self._gone_since = None
            return False
        if self.process is not None and self.process.poll() is None:
            self._gone_since = None
            return False
        now = time.time()
        if self._gone_since is None:
            self._gone_since = now
            return False
        return (now - self._gone_since) >= 2.5

    def _close_real_browser(self):
        """Close the actual browser process (which may not be self.process
        because Edge relaunches itself). Tries CDP Browser.close first, then
        a targeted kill of msedge/chrome processes using our profile dir."""
        if not self._page_targets():
            return
        ws_url = None
        if self.port:
            try:
                status, raw = _http_raw(
                    "GET", f"http://127.0.0.1:{self.port}/json/version", timeout=1.0
                )
                if status == 200:
                    ws_url = json.loads(raw.decode("utf-8")).get("webSocketDebuggerUrl")
            except Exception:
                ws_url = None
        if ws_url:
            sock = None
            try:
                u = urlparse(ws_url)
                sock = socket.create_connection((u.hostname, u.port), timeout=2)
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                sock.sendall((
                    f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii"))
                head = b""
                while b"\r\n\r\n" not in head and len(head) < 65536:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    head += chunk
                if b" 101 " in head.split(b"\r\n", 1)[0]:
                    _ws_send_frame(sock, 1, json.dumps(
                        {"id": 99, "method": "Browser.close"}).encode())
            except Exception:
                pass
            finally:
                try:
                    if sock is not None:
                        sock.close()
                except Exception:
                    pass
        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not self._page_targets():
                return
            time.sleep(0.15)
        # Last resort: kill browser processes that use our dedicated profile.
        try:
            prof = str(self.profile_dir).replace("'", "''")
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -match "
                 "'^(msedge|chrome)\\.exe$' -and $_.CommandLine -like '*" + prof +
                 "*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=8, check=False,
            )
        except Exception:
            pass

    def close(self):
        self._watcher_stop.set()
        self._close_real_browser()
        self._stop_local_callback()
        sock = self._ws_sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
            self._ws_sock = None
        if (self._watcher_thread is not None
                and self._watcher_thread is not threading.current_thread()):
            try:
                self._watcher_thread.join(timeout=1.0)
            except Exception:
                pass
        self._watcher_thread = None
        if self.target_id and self.port:
            try:
                _http_raw("GET", f"http://127.0.0.1:{self.port}/json/close/{self.target_id}",
                          timeout=1.0)
            except Exception:
                pass
        if self.process is not None:
            try:
                self.process.terminate()
                self.process.wait(timeout=2)
            except Exception:
                try:
                    self.process.kill()
                except Exception:
                    pass
        self.process = None


def _blank_status() -> dict:
    return {
        "service": "unknown",   # ok | offline | down | unknown
        "auth": "unknown",      # ok | expired | error | unknown
        "netdisk": "unknown",   # ok | expired | error | unknown
        "sync": "idle",         # idle | syncing | ok | offline | auth_required | netdisk_expired | error
        "message": "",
        "detail": "",
        "last_sync_at": None,
        "last_pull_at": None,
        "last_result": None,
        "snapshot_last": None,
        "pending_ops": 0,
        "conflicts": 0,
        "logged_in": False,
        "syncing": False,
        "progress": None,       # active pull/restore progress (see SyncEngine._progress_begin)
        "reauth": {"state": "idle", "message": ""},
    }


def default_config() -> dict:
    return {
        "remote_url": "http://127.0.0.1:5244/dav/baidu/notes-pan",
        "workspace_dir": DEFAULT_WORKSPACE_DIR,  # 百度网盘内的工作区目录名（一个目录一个工作区）
        "username": "admin",
        "password_enc": "",
        "passphrase_enc": "",
        "dev_id": "",
        "alist_exe": str(APP_ROOT / "tools" / "alist" / "alist.exe"),
        "alist_data": str(APP_ROOT / "tools" / "alist" / "data"),
        "sync_interval": 30,
        "baidu_account": {},
        "compact_after_segments": 20,
        "compact_retain_hours": 24.0,
        "compact_keep_segments": 2,
        # ---- 同步设置（可在主程序「设置」页面修改） ----
        "auto_push": True,              # 编辑后/定时自动推送
        "push_debounce_sec": 2.0,       # 编辑后延迟多少秒自动推送
        "sync_interval": 30,            # 定时推送间隔（秒），0 = 关闭定时推送
        "auto_pull": False,             # 是否允许定时自动拉取（默认手动）
        "auto_pull_interval_sec": 300,  # 自动拉取间隔（秒）
        "auto_compact": True,           # 自动压缩：生成快照 + 清理旧日志段
        "pull_default_hours": 24,       # 「按时间拉取」默认最近 N 小时
        # ---- 文件/图片素材（资产）同步级别 ----
        "asset_default_level": "on_demand",
        "asset_rules": [
            {"suffixes": "png,jpg,jpeg,gif,webp,bmp,svg,ico", "level": "auto"},
            {"suffixes": "mp4,mov,avi,mkv,webm,mp3,wav,flac,aac,ogg", "level": "manual"},
            {"suffixes": "zip,rar,7z,tar,gz,iso,exe,msi", "level": "manual"},
            {"suffixes": "txt,md,markdown,html,htm,json,xml,csv,tsv,yaml,yml,log,pdf,doc,docx,xls,xlsx,ppt,pptx", "level": "on_demand"},
            {"suffixes": "tmp,part,bak,swp", "level": "off"},
        ],
        "asset_max_upload_mb": 200,
        # 文档级同步策略（本机本地配置，不随笔记同步）：doc_id -> {"mode": ...}
        "doc_sync_policies": {},
        # 高级功能：大模型要素图（默认关闭；需要时在设置页配置 API）
        "llm_enabled": False,
        "llm_provider": "openai",
        "llm_base_url": "",
        "llm_model": "",
        "llm_api_key_enc": "",
        "llm_timeout_sec": 120.0,
    }



def meta_tables_payload(ws, policies=None) -> dict:
    """Build all read-only metadata tables (used by /api/meta/tables and SQL console)."""
    import json as _json
    from .tables import normalize_table
    policies = policies or {}
    nb_map = ws.doc_notebook_map()
    nbs = ws.list_notebooks()
    nb_names = {n["id"]: n["name"] for n in nbs}
    doc_rows = []
    local_docs = ws.list_docs()
    times = ws.doc_updated_ms()
    created = ws.doc_created_ms()
    for d in local_docs:
        try:
            title = str((d.get("content") or {}).get("title") or "未命名笔记")
        except Exception:
            title = "未命名笔记"
        did = d["id"]
        folds = "、".join(nb_names.get(nid, nid) for nid in (nb_map.get(did) or [])) or "默认笔记本"
        pol = AppState._norm_doc_policy(policies.get(did))
        mode = pol.get("mode", "inherit")
        pol_txt = {"inherit": "跟随全局", "manual": "仅手动"}.get(
            mode, f"编辑后 {pol.get('debounce_sec')}s" if mode == "debounce"
            else (f"在线定时 {pol.get('interval_sec')}s" if mode == "periodic" else mode))
        doc_rows.append({
            "id": did, "title": title, "notebooks": folds, "state": "本地",
            "created_ms": created.get(did, 0), "updated_ms": times.get(did, 0),
            "sync_policy": pol_txt,
        })
    for d in ws.list_cloud_only_docs():
        did = d["id"]
        memberships = nb_map.get(did) or []
        folds = "、".join(nb_names.get(nid, nid) for nid in memberships) or "默认笔记本"
        pol = AppState._norm_doc_policy(policies.get(did))
        doc_rows.append({
            "id": did, "title": d.get("title") or "未命名笔记", "notebooks": folds,
            "state": "仅云端", "created_ms": int(d.get("created_ms") or 0),
            "updated_ms": int(d.get("updated_ms") or 0),
            "sync_policy": {"inherit": "跟随全局", "manual": "仅手动"}.get(
                pol.get("mode"), pol.get("mode", "inherit")),
        })
    nb_rows = []
    default_ids = [r["id"] for r in doc_rows if not (nb_map.get(r["id"]) or [])]
    for n in nbs:
        if n["id"] == DEFAULT_NOTEBOOK_ID:
            ids = default_ids
        else:
            ids = [r["id"] for r in doc_rows if n["id"] in (nb_map.get(r["id"]) or [])]
        nb_rows.append({
            "id": n["id"], "name": n["name"],
            "docs": len(ids),
            "created_at": n.get("created_at") or "",
            "kind": "默认" if n["id"] == DEFAULT_NOTEBOOK_ID else "文档夹",
        })
    projects = pm.list_projects(ws)["projects"]
    proj_names = {p["id"]: p["name"] for p in projects}
    ms_rows = []
    for p in projects:
        for m in pm.list_milestones(ws, p["id"]):
            ms_rows.append({
                "id": m["id"], "project_id": p["id"], "project": p["name"],
                "title": m["title"], "description": m.get("description") or "",
                "status": m["status"], "progress": m["progress"],
                "due_ms": m["due_ms"], "docs": len(m.get("docs") or []),
                "order_key": m.get("order_key") or "",
                "updated_ms": m["updated_ms"],
            })
    ci_rows = []
    for r in ws.conn.execute(
        "SELECT * FROM checkins WHERE deleted=0 ORDER BY date DESC, created_ms DESC"
    ).fetchall():
        ms_title = ""
        if r["milestone_id"]:
            mr = ws.conn.execute(
                "SELECT title FROM milestones WHERE id=?", (r["milestone_id"],)
            ).fetchone()
            ms_title = mr["title"] if mr else r["milestone_id"]
        ci_rows.append({
            "id": r["id"], "project": proj_names.get(r["project_id"], r["project_id"]),
            "project_id": r["project_id"], "milestone_id": r["milestone_id"] or "",
            "milestone": ms_title, "date": r["date"],
            "minutes": r["minutes"], "note": r["note"],
        })
    tables = {
        "docs": {
            "label": "文档（元数据）",
            "columns": [
                {"key": "title", "label": "标题", "type": "text"},
                {"key": "notebooks", "label": "文档夹", "type": "text"},
                {"key": "state", "label": "状态", "type": "text"},
                {"key": "sync_policy", "label": "同步策略", "type": "text"},
                {"key": "created_ms", "label": "创建时间", "type": "time"},
                {"key": "updated_ms", "label": "更新时间", "type": "time"},
            ],
            "rows": doc_rows,
            "doc_link": True,
        },
        "notebooks": {
            "label": "文档夹（元数据）",
            "columns": [
                {"key": "name", "label": "文档夹", "type": "text"},
                {"key": "kind", "label": "类型", "type": "text"},
                {"key": "docs", "label": "文档数", "type": "number"},
                {"key": "created_at", "label": "创建时间", "type": "text"},
            ],
            "rows": nb_rows,
        },
        "projects": {
            "label": "项目（元数据）",
            "columns": [
                {"key": "name", "label": "项目", "type": "text"},
                {"key": "status", "label": "状态", "type": "text"},
                {"key": "progress", "label": "进度", "type": "number"},
                {"key": "milestone_count", "label": "里程碑数", "type": "number"},
                {"key": "done_count", "label": "已完成", "type": "number"},
                {"key": "last_checkin", "label": "最近打卡", "type": "text"},
                {"key": "checkin_streak", "label": "连续打卡", "type": "number"},
                {"key": "description", "label": "描述", "type": "text"},
            ],
            "rows": projects,
        },
        "milestones": {
            "label": "里程碑（元数据）",
            "columns": [
                {"key": "project", "label": "项目", "type": "text"},
                {"key": "title", "label": "里程碑", "type": "text"},
                {"key": "status", "label": "状态", "type": "text"},
                {"key": "progress", "label": "进度", "type": "number"},
                {"key": "due_ms", "label": "目标日期", "type": "time"},
                {"key": "docs", "label": "关联文档数", "type": "number"},
                {"key": "updated_ms", "label": "更新时间", "type": "time"},
            ],
            "rows": ms_rows,
        },
        "checkins": {
            "label": "打卡记录（元数据）",
            "columns": [
                {"key": "project", "label": "项目", "type": "text"},
                {"key": "milestone", "label": "里程碑", "type": "text"},
                {"key": "date", "label": "日期", "type": "text"},
                {"key": "minutes", "label": "分钟", "type": "number"},
                {"key": "note", "label": "备注", "type": "text"},
            ],
            "rows": ci_rows,
        },
    }

    titles = {}
    for r in ws.conn.execute("SELECT id, content FROM blocks WHERE type='doc' AND deleted=0"):
        try:
            titles[r["id"]] = str((_json.loads(r["content"] or "{}") or {}).get("title") or "") or "未命名笔记"
        except Exception:
            titles[r["id"]] = "未命名笔记"
    tb_summary = []
    tb_index = 0
    for r in ws.conn.execute(
        "SELECT * FROM blocks WHERE type='table' AND deleted=0 ORDER BY doc_id, order_key, id"
    ):
        try:
            content = _json.loads(r["content"] or "{}")
        except Exception:
            content = {}
        raw_table = content.get("table") if isinstance(content, dict) else {}
        table = normalize_table(raw_table)
        tb_index += 1
        doc_title = titles.get(r["doc_id"], "")
        tname = str((raw_table or {}).get("name") or "").strip() or f"表格{tb_index}"
        cols_meta = []
        col_keys = []
        used = set()
        for ci, col in enumerate(table["columns"]):
            key = str(col.get("name") or f"列{ci + 1}").strip() or f"列{ci + 1}"
            while key in used:
                key = f"{key}_{ci + 1}"
            used.add(key)
            col_keys.append((col["id"], key, col.get("type") or "text"))
            cols_meta.append({
                "key": key, "label": col.get("name") or key,
                "type": "number" if (col.get("type") in ("number", "progress")) else "text",
            })
        rows_out = []
        for row in table["rows"]:
            obj = {}
            for cid, key, ctype in col_keys:
                v = row["cells"].get(cid)
                if ctype == "checkbox":
                    v = "是" if v else "否"
                elif ctype == "progress":
                    v = f"{int(v or 0)}%"
                obj[key] = "" if v is None else v
            rows_out.append(obj)
        tb_summary.append({
            "id": r["id"], "doc_id": r["doc_id"], "doc_title": doc_title,
            "title": tname, "columns": len(table["columns"]), "rows": len(table["rows"]),
            "updated_ms": int(hlc_key(r["hlc"])[0]) if r["hlc"] else 0,
        })
        tables["block:" + r["id"]] = {
            "label": f"文档表格块：{doc_title} / {tname}",
            "columns": cols_meta,
            "rows": rows_out,
            "table_block": True,
        }
    tables["table_blocks"] = {
        "label": "文档表格块汇总",
        "columns": [
            {"key": "doc_title", "label": "所属文档", "type": "text"},
            {"key": "title", "label": "表格名", "type": "text"},
            {"key": "columns", "label": "列数", "type": "number"},
            {"key": "rows", "label": "行数", "type": "number"},
            {"key": "updated_ms", "label": "更新时间", "type": "time"},
        ],
        "rows": tb_summary,
    }

    for r in ws.conn.execute("SELECT * FROM custom_tables WHERE deleted=0 ORDER BY name"):
        try:
            cols = _json.loads(r["columns_json"] or "[]")
            rows = _json.loads(r["rows_json"] or "[]")
        except Exception:
            continue
        keys = []
        used = set()
        columns = []
        for i, c in enumerate(cols or []):
            cn = str((c.get("name") if isinstance(c, dict) else c) or f"col{i + 1}")
            while cn in used:
                cn = f"{cn}_{i + 1}"
            used.add(cn)
            ct = str((c.get("type") if isinstance(c, dict) else "") or "TEXT").upper()
            keys.append(cn)
            columns.append({
                "key": cn, "label": cn,
                "type": "number" if ct in ("INTEGER", "REAL", "NUMERIC", "INT", "FLOAT") else "text",
            })
        rows_out = []
        for row in rows or []:
            obj = {}
            if isinstance(row, list):
                for i, k in enumerate(keys):
                    obj[k] = row[i] if i < len(row) else ""
            elif isinstance(row, dict):
                for k in keys:
                    obj[k] = row.get(k, "")
            rows_out.append(obj)
        tables["custom:" + r["id"]] = {
            "label": f"自定义表：{r['name']}",
            "columns": columns,
            "rows": rows_out,
            "custom_table": True,
        }
    return tables


class AppState:
    def __init__(self, data_dir, start_worker: bool = True):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.ws_dir = self.data_dir / "workspace"
        self.config = default_config()
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.config.update(loaded)
            except Exception:
                pass
        self.lock = threading.RLock()
        self.status_lock = threading.Lock()
        self._status = _blank_status()
        self.ws = None
        self.engine = None
        self.logged_in = False
        self.wake = threading.Event()
        self.stop_evt = threading.Event()
        self.worker_thread = None
        self.start_worker_enabled = start_worker
        # worker scheduling state
        self.dirty = False
        self.edit_seq = 0
        self.last_edit_ts = 0.0
        self.next_sync_at = 0.0
        self.manual_request = False
        self.snapshot_request = False
        self.pull_request = None
        self.next_pull_at = 0.0
        self.backend = None
        self.auth_blocked = False
        self.consecutive_failures = 0
        self._auto_start_tried = False
        self._baidu_auth_session = None
        self._baidu_auth_thread = None
        self._baidu_account_lock = threading.Lock()
        self.netdisk_blocked = False
        # first-run setup wizard state
        self._setup_lock = threading.RLock()
        self._setup_running = False
        self._setup_complete = False
        self._setup_error = ""
        self._setup_steps = onboarding.initial_steps()
        self._setup_started_at = None
        self._setup_finished_at = None
        self._setup_thread = None
        self.setup_in_progress = False
        self._setup_strategy = {"strategy": "full"}
        self._setup_scope_event = None
        self._setup_scope_value = None
        self._setup_awaiting_scope = False
        self._setup_scope_kind = ""
        self._setup_scope_choices = []
        self._setup_awaiting_workspace = False
        self._setup_ws_event = None
        self._setup_ws_choice = None
        self._setup_ws_probe = None

    # ---------------- status / config ----------------

    def _update_status(self, **kw):
        with self.status_lock:
            self._status.update(kw)

    def _status_get(self, key, default=None):
        with self.status_lock:
            return self._status.get(key, default)

    def _save_config(self):
        tmp = self.config_path.with_name(self.config_path.name + ".tmp")
        tmp.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.config_path)

    def public_state(self) -> dict:
        with self.status_lock:
            st = dict(self._status)
        cfg = self.config
        exe = cfg.get("alist_exe") or ""
        st["config"] = {
            "remote_url": cfg.get("remote_url", ""),
            "username": cfg.get("username", ""),
            "has_saved_password": bool(cfg.get("password_enc")),
            "has_saved_passphrase": bool(cfg.get("passphrase_enc")),
            "has_workspace": (self.ws_dir / "notes.db").exists(),
            "workspace_ready": bool(self.logged_in),
            "alist_exe": exe,
            "alist_exe_exists": bool(exe and Path(exe).is_file()),
            "sync_interval": cfg.get("sync_interval", 30),
            "dev_id": cfg.get("dev_id", ""),
            "baidu_account": cfg.get("baidu_account") or {},
            "settings": self.get_settings(),
        }
        st["setup_required"] = not (
            (self.ws_dir / "notes.db").exists() and cfg.get("passphrase_enc")
        )
        st["setup_running"] = bool(self._setup_running)
        return st

    def _current_password(self) -> str:
        try:
            return unprotect_text(self.config.get("password_enc", ""))
        except SecretError:
            return ""

    def _local_alist(self) -> bool:
        host = urlparse(origin_of(self.config.get("remote_url", ""))).hostname or ""
        return host in ("127.0.0.1", "localhost", "::1")

    def _refresh_pending_locked(self):
        try:
            if self.ws is not None:
                c = self.ws.conn.execute(
                    "SELECT COUNT(*) AS c FROM ops_local WHERE sealed_in IS NULL"
                ).fetchone()["c"]
                conflicts = self.ws.conn.execute(
                    "SELECT COUNT(*) AS c FROM blocks WHERE deleted=0 "
                    "AND props LIKE '%\"conflict_copy_of\"%'"
                ).fetchone()["c"]
                try:
                    if (self.ws.relations_dirty() or self.ws.catalog_dirty()
                            or pm.pm_dirty(self.ws) or userdb.dirty(self.ws)):
                        if c == 0:
                            c += 1
                except Exception:
                    pass
            else:
                c = 0
                conflicts = 0
        except Exception:
            c = 0
            conflicts = 0
        self._update_status(pending_ops=c, conflicts=conflicts)
        return c

    def _unsealed_count_locked(self) -> int:
        if self.ws is None:
            return 0
        return self.ws.conn.execute(
            "SELECT COUNT(*) AS c FROM ops_local WHERE sealed_in IS NULL"
        ).fetchone()["c"]

    def _mark_edit(self):
        self.edit_seq += 1
        self.dirty = True
        self.last_edit_ts = time.time()
        with self.lock:
            self._refresh_pending_locked()
        self.wake.set()

    # ---------------- logout ----------------

    def logout(self) -> dict:
        """Sign out of the netdisk service. Local notes and workspace passphrase
        stay on this machine so the next login only needs account + password."""
        with self.lock:
            if self.ws is not None:
                try:
                    self.ws.close()
                except Exception:
                    pass
            self.ws = None
            self.engine = None
            self.logged_in = False
            self.auth_blocked = False
            self.dirty = False
            self.manual_request = False
            self.snapshot_request = False
            self.consecutive_failures = 0
        if self._baidu_auth_session is not None:
            try:
                self._baidu_auth_session.close()
            except Exception:
                pass
            self._baidu_auth_session = None
        self.config["password_enc"] = ""
        self.config["baidu_account"] = {}
        try:
            self._save_config()
        except Exception:
            pass
        with self.status_lock:
            self._status = _blank_status()
            self._status["logged_in"] = False
            self._status["message"] = "已退出登录"
        self.wake.set()
        return {"ok": True, "state": self.public_state()}

    # ---------------- boot ----------------

    def boot(self) -> bool:
        cfg = self.config
        if not (self.ws_dir / "notes.db").exists() or not cfg.get("passphrase_enc") or not cfg.get("password_enc"):
            self._update_status(logged_in=False, sync="idle", message="请登录")
            return False
        try:
            passphrase = unprotect_text(cfg["passphrase_enc"])
            password = unprotect_text(cfg["password_enc"])
        except SecretError as e:
            self._update_status(logged_in=False, sync="error",
                                message=f"读取已保存的登录信息失败，请重新登录（{e}）")
            return False
        if not passphrase or not password:
            self._update_status(logged_in=False, sync="idle", message="请重新输入账号密码")
            return False
        try:
            with self.lock:
                self.ws = Workspace.open(self.ws_dir, passphrase)
                self.engine = self._make_engine(
                    WebDavBackend(cfg["remote_url"], cfg["username"], password, timeout=15)
                )
                self.logged_in = True
                try:
                    self.engine.pull_metadata()
                except Exception:
                    pass
                self._refresh_pending_locked()
                lp = self.ws.get_state("last_pull_at")
                if lp:
                    self._update_status(last_pull_at=float(lp))
        except Exception as e:
            self._update_status(logged_in=False, sync="error",
                                message=f"无法打开本地工作区：{e}")
            return False
        self.auth_blocked = False
        self.netdisk_blocked = False
        self._update_status(logged_in=True, sync="idle", service="unknown",
                            auth="unknown", netdisk="unknown", message="正在连接网盘…")
        self._maybe_autostart_service()
        self.manual_request = True
        self.next_sync_at = time.time()
        self.next_pull_at = time.time() if self.config.get("auto_pull", False) else time.time() + 10 ** 9
        self.wake.set()
        self._refresh_baidu_account_async()
        return True

    # ---------------- first-run setup wizard ----------------

    def _setup_step(self, step_id: str, status: str = None, message: str = None,
                    log: str = None):
        with self._setup_lock:
            for s in self._setup_steps:
                if s["id"] == step_id:
                    if status is not None:
                        s["status"] = status
                    if message is not None:
                        s["message"] = message
                    if log is not None:
                        s["log"] = log[-4000:]
                    break

    def setup_status(self) -> dict:
        with self._setup_lock:
            steps = [dict(s) for s in self._setup_steps]
            return {
                "ok": True,
                "steps": steps,
                "running": bool(self._setup_running),
                "complete": bool(self._setup_complete),
                "error": self._setup_error,
                "started_at": self._setup_started_at,
                "finished_at": self._setup_finished_at,
                "setup_required": self.public_state().get("setup_required", False),
                "logged_in": bool(self.logged_in),
                "strategy": dict(self._setup_strategy),
                "awaiting_scope": (
                    {
                        "kind": self._setup_scope_kind,
                        "options": [dict(o) for o in self._setup_scope_choices],
                    }
                    if self._setup_awaiting_scope else None
                ),
                "awaiting_workspace": (
                    dict(self._setup_ws_probe) if self._setup_awaiting_workspace else None
                ),
            }

    def start_setup(self, payload: dict) -> dict:
        """Start (or retry) the first-run setup flow in a background thread.

        When ``workspace_passphrase`` is omitted the runner pauses after the
        Baidu binding step and reports ``awaiting_workspace`` so the UI can ask
        the user to join an existing workspace or create a new one.
        """
        passphrase = str(payload.get("workspace_passphrase") or "")
        if passphrase and len(passphrase) < 6:
            return {"ok": False, "error": "工作区口令至少 6 位（多设备必须一致）"}
        strategy = str(payload.get("sync_strategy") or "full").strip().lower()
        if strategy not in ("full", "time", "folder", "project"):
            return {"ok": False, "error": "不支持的同步策略"}
        strategy_cfg = {"strategy": strategy}
        if strategy == "time":
            try:
                since_ms = (int(payload["since_ms"])
                            if payload.get("since_ms") not in (None, "") else None)
                until_ms = (int(payload["until_ms"])
                            if payload.get("until_ms") not in (None, "") else None)
            except (TypeError, ValueError):
                return {"ok": False, "error": "时间格式不正确"}
            if since_ms is None and until_ms is None:
                return {"ok": False, "error": "按时间同步需要选择开始时间或结束时间"}
            if since_ms is not None and until_ms is not None and since_ms > until_ms:
                return {"ok": False, "error": "开始时间不能晚于结束时间"}
            strategy_cfg["since_ms"] = since_ms
            strategy_cfg["until_ms"] = until_ms
        if isinstance(payload.get("scope_ids"), list):
            strategy_cfg["scope_ids"] = [
                str(x).strip() for x in payload["scope_ids"] if str(x).strip()
            ]
        with self._setup_lock:
            if self._setup_running:
                return {"ok": True, "already_running": True, **self.setup_status()}
            if self._setup_complete and self.logged_in:
                return {"ok": False, "error": "初始化已完成，无需重复运行"}
            self._setup_steps = onboarding.initial_steps()
            self._setup_running = True
            self._setup_complete = False
            self._setup_error = ""
            self._setup_started_at = time.time()
            self._setup_finished_at = None
            self._setup_strategy = strategy_cfg
            self._setup_scope_event = threading.Event()
            self._setup_scope_value = None
            self._setup_awaiting_scope = False
            self._setup_scope_kind = ""
            self._setup_scope_choices = []
            self._setup_awaiting_workspace = False
            self._setup_ws_event = None
            self._setup_ws_choice = None
            self._setup_ws_probe = None
            self.setup_in_progress = True
            self._setup_thread = threading.Thread(
                target=self._setup_runner,
                args=(passphrase or None, payload.get("alist_url") or None, strategy_cfg),
                name="notespan-setup", daemon=True,
            )
            self._setup_thread.start()
        return {"ok": True, **self.setup_status()}

    def submit_setup_scope(self, payload: dict) -> dict:
        ids = payload.get("ids")
        if not isinstance(ids, list):
            return {"ok": False, "error": "ids 需为数组"}
        ids = [str(x).strip() for x in ids if str(x).strip()]
        with self._setup_lock:
            if not self._setup_awaiting_scope or self._setup_scope_event is None:
                return {"ok": False, "error": "当前没有等待选择同步范围"}
            allowed = {str(o["id"]) for o in self._setup_scope_choices}
            invalid = [x for x in ids if x not in allowed]
            if invalid:
                return {"ok": False, "error": "包含无效选项：" + ",".join(invalid[:3])}
            if not ids:
                return {"ok": False, "error": "请至少选择一项"}
            self._setup_scope_value = ids
            self._setup_awaiting_scope = False
            self._setup_scope_event.set()
        return {"ok": True, **self.setup_status()}

    def _workspace_remote_url(self, dirname: str) -> str:
        cur = (self.config.get("remote_url") or "").strip()
        origin = origin_of(cur) if cur.startswith(("http://", "https://")) else "http://127.0.0.1:5244"
        return origin + "/dav/baidu/" + quote(dirname, safe="")

    def _workspace_backend(self, dirname: str) -> WebDavBackend:
        return WebDavBackend(
            self._workspace_remote_url(dirname),
            self.config.get("username") or "",
            self._current_password(),
            timeout=12,
        )

    def _workspace_key_blob(self, dirname: str):
        """Return meta/key.enc bytes for the given netdisk directory, or None."""
        try:
            return self._workspace_backend(dirname).get("meta/key.enc")
        except FileNotFoundError:
            return None

    def _probe_workspace_dir(self, dirname: str = None) -> dict:
        """Inspect a netdisk directory: does it already contain a workspace?"""
        dirname = (dirname or self.config.get("workspace_dir") or DEFAULT_WORKSPACE_DIR).strip()
        result = {
            "dir": dirname,
            "remote_url": self._workspace_remote_url(dirname),
            "exists": False,
            "ws_id": "",
            "suggested_dir": dirname,
        }
        try:
            raw = self._workspace_key_blob(dirname)
            if raw is not None:
                obj = json.loads(raw.decode("utf-8"))
                if isinstance(obj, dict) and obj.get("ct") and obj.get("ws_id"):
                    result["exists"] = True
                    result["ws_id"] = str(obj.get("ws_id") or "")
                    result["suggested_dir"] = _next_workspace_dir(dirname)
            else:
                # target dir is still free; suggest the default name itself
                result["suggested_dir"] = dirname
        except AuthExpiredError:
            result["error"] = "本地 AList 管理员登录失败"
        except Exception as e:
            # Directory may not exist yet or network hiccup: not an existing ws.
            result["error"] = str(e)
        return result

    def _workspace_dir_entries(self, dirname: str):
        """List entries in a netdisk directory; None if it does not exist yet."""
        try:
            entries = self._workspace_backend(dirname).list("")
        except FileNotFoundError:
            return None
        return entries

    def _pause_for_workspace_choice(self, probe: dict) -> dict:
        """Pause the setup runner until the user picks join/create + passphrase."""
        with self._setup_lock:
            self._setup_ws_event = threading.Event()
            self._setup_ws_choice = None
            self._setup_ws_probe = dict(probe)
            self._setup_awaiting_workspace = True
        if probe.get("exists"):
            self._setup_step(
                "workspace",
                message=(f"检测到云端已有工作区（/{probe.get('dir')}，ws_id {probe.get('ws_id')}）。"
                         "请在下方输入该工作区的原口令加入，或用另一个目录创建独立工作区…"),
            )
        else:
            self._setup_step(
                "workspace",
                message=(f"未检测到云端工作区（目录 /{probe.get('dir')} 可用）。"
                         "请在下方设置口令以创建新工作区…"),
            )
        ok = self._setup_ws_event.wait(timeout=900)
        with self._setup_lock:
            choice = self._setup_ws_choice
            self._setup_awaiting_workspace = False
            self._setup_ws_probe = None
            self._setup_ws_event = None
            self._setup_ws_choice = None
        if not ok or not choice:
            raise onboarding.SetupError("等待选择工作区超时，请重试")
        return choice

    def submit_setup_workspace(self, payload: dict) -> dict:
        """Resume the paused setup wizard with join/create choice + passphrase."""
        mode = str(payload.get("workspace_mode") or "").strip().lower()
        passphrase = str(payload.get("workspace_passphrase") or "")
        dirname = str(payload.get("workspace_dir") or "").strip()
        if mode not in ("join", "create"):
            return {"ok": False, "error": "请选择加入已有工作区或创建新工作区"}
        if len(passphrase) < 6:
            return {"ok": False, "error": "工作区口令至少 6 位"}
        with self._setup_lock:
            if not self._setup_awaiting_workspace or self._setup_ws_event is None:
                return {"ok": False, "error": "当前没有等待选择工作区"}
            probe = dict(self._setup_ws_probe or {})
        if not dirname:
            dirname = probe.get("dir") if mode == "join" else (probe.get("suggested_dir") or DEFAULT_WORKSPACE_DIR)
        if not valid_workspace_dir(dirname):
            return {"ok": False, "error": "工作区目录名不合法（不能包含 / \\ : * ? \" < > |，最长 64 字，且不能以点开头）"}
        try:
            if mode == "join":
                raw = self._workspace_key_blob(dirname)
                if raw is None:
                    return {"ok": False, "error": f"网盘目录 /{dirname} 中没有发现已有工作区，请改为创建新工作区或检查目录名"}
                try:
                    ws_id, _key = unwrap_key(raw, passphrase)
                except Exception:
                    return {"ok": False, "error": "工作区口令不正确，请向工作区创建者确认原口令"}
                probe = {"dir": dirname, "exists": True, "ws_id": ws_id}
            else:
                raw = self._workspace_key_blob(dirname)
                if raw is not None:
                    return {"ok": False, "error": f"目录 /{dirname} 已存在工作区，不能覆盖创建；请改为加入该工作区，或换一个目录名"}
                entries = self._workspace_dir_entries(dirname)
                if entries:
                    return {"ok": False, "error": f"目录 /{dirname} 不为空，请换一个空目录名"}
                probe = {"dir": dirname, "exists": False, "ws_id": ""}
        except AuthExpiredError:
            return {"ok": False, "error": "本地 AList 管理员登录失败，请检查网盘服务"}
        except Exception as e:
            return {"ok": False, "error": f"检查网盘目录失败：{e}"}
        with self._setup_lock:
            if not self._setup_awaiting_workspace or self._setup_ws_event is None:
                return {"ok": False, "error": "当前没有等待选择工作区"}
            self._setup_ws_choice = {
                "mode": mode,
                "passphrase": passphrase,
                "workspace_dir": dirname,
                "probe": probe,
            }
            self._setup_awaiting_workspace = False
            self._setup_ws_event.set()
        return {"ok": True, **self.setup_status()}

    def _setup_runner(self, passphrase: str, alist_url=None, strategy=None):
        current = "env"
        try:
            self._setup_step("env", "running", "正在检查运行环境…")
            checks = onboarding.check_environment(
                APP_ROOT, self.data_dir,
                ping_fn=lambda origin: ping_alist(origin, timeout=1.5),
            )
            log = "\n".join(
                ("✓ " if c["ok"] else "✗ ") + c["name"] + "：" + c["detail"]
                for c in checks
            )
            failed = [c for c in checks if not c["ok"]]
            if failed:
                msg = "；".join(f"{c['name']}：{c['detail']}" for c in failed)
                self._setup_step("env", "failed", msg, log)
                raise onboarding.SetupError(msg)
            self._setup_step("env", "done", "运行环境检查通过", log)

            current = "deps"
            self._setup_step("deps", "running", "正在检查依赖组件…")

            def on_download(done: int, total: int):
                if total > 0:
                    pct = min(100, int(done * 100 / total))
                    self._setup_step(
                        "deps",
                        message=(f"正在下载 AList：{done / 1048576:.1f} / "
                                 f"{total / 1048576:.1f} MB（{pct}%）"),
                    )
                else:
                    self._setup_step("deps", message=f"正在下载 AList：{done / 1048576:.1f} MB")

            exe_path, deps_msg = onboarding.ensure_alist_binary(
                APP_ROOT, url=alist_url, progress=on_download,
            )
            self.config["alist_exe"] = str(exe_path)
            self.config["alist_data"] = str(APP_ROOT / "tools" / "alist" / "data")
            self._save_config()
            self._setup_step("deps", "done", deps_msg)

            current = "alist"
            self._setup_step("alist", "running", "正在初始化本地 AList…")
            self._setup_step("alist", "done", self._setup_init_alist())

            current = "baidu"
            self._setup_step("baidu", "running", "正在检查百度网盘关联状态…")
            self._setup_step("baidu", "done", self._setup_baidu_binding())

            current = "workspace"
            if passphrase:
                self._setup_step("workspace", "running", "正在登录并加入云端工作区…")
                self._setup_step("workspace", "done",
                                 self._setup_workspace_sync(passphrase, strategy))
            else:
                self._setup_step("workspace", "running", "正在检查云端工作区状态…")
                probe = self._probe_workspace_dir()
                choice = self._pause_for_workspace_choice(probe)
                mode = choice.get("mode")
                dirname = choice.get("workspace_dir")
                self._setup_step(
                    "workspace", "running",
                    ("正在加入已有工作区" if mode == "join" else "正在创建新工作区")
                    + f"（/{dirname}）并同步…",
                )
                msg = self._setup_workspace_sync(
                    choice["passphrase"], strategy,
                    mode=mode, workspace_dir=dirname,
                )
                self._setup_step("workspace", "done", msg)

            with self._setup_lock:
                self._setup_complete = True
                self._setup_error = ""
            self._update_status(sync="ok", message="初始化完成，已从云端同步全部数据", detail="")
        except Exception as e:
            msg = str(e) or e.__class__.__name__
            with self._setup_lock:
                self._setup_error = msg
                for s in self._setup_steps:
                    if s["id"] == current and s["status"] not in ("done", "skipped"):
                        if s["status"] != "failed" or not s.get("message"):
                            s["status"] = "failed"
                            s["message"] = msg
                        break
            self._update_status(sync="error", message=f"初始化失败：{msg}")
        finally:
            with self._setup_lock:
                self._setup_running = False
                self._setup_finished_at = time.time()
                self._setup_awaiting_scope = False
                self._setup_awaiting_workspace = False
                self._setup_ws_probe = None
            self.setup_in_progress = False
            self.wake.set()

    def _setup_init_alist(self) -> str:
        origin = "http://127.0.0.1:5244"
        workspace_dir = self.config.get("workspace_dir") or DEFAULT_WORKSPACE_DIR
        if not valid_workspace_dir(workspace_dir):
            workspace_dir = DEFAULT_WORKSPACE_DIR
        remote_url = origin + "/dav/baidu/" + quote(workspace_dir, safe="")
        exe = APP_ROOT / "tools" / "alist" / "alist.exe"
        data_dir = APP_ROOT / "tools" / "alist" / "data"
        if not exe.is_file():
            raise onboarding.SetupError(f"未找到 AList 程序：{exe}")
        password = ""
        if self.config.get("username") == "admin" and self.config.get("password_enc"):
            try:
                password = unprotect_text(self.config["password_enc"])
            except SecretError:
                password = ""
        if not password:
            password = secrets.token_urlsafe(18)
        self.config.update({
            "remote_url": remote_url,
            "workspace_dir": workspace_dir,
            "username": "admin",
            "password_enc": protect_text(password),
            "alist_exe": str(exe),
            "alist_data": str(data_dir),
        })
        self._save_config()

        running = False
        try:
            running = ping_alist(origin, timeout=2)
        except Exception:
            running = False
        if running:
            try:
                AListClient(origin, timeout=10).login("admin", password)
            except Exception as e:
                raise onboarding.SetupError(
                    "检测到本机 5244 端口已有 AList 在运行，但管理员密码与本程序保存的不一致。"
                    "请先关闭现有 alist.exe 进程后重试。（" + str(e) + "）"
                )
            return "检测到本地 AList 已在运行，管理员登录正常"

        onboarding.set_alist_admin_password(exe, data_dir, password)
        onboarding.start_alist_process(exe, data_dir)
        if not onboarding.wait_for_alist(
            origin, timeout=40, ping_fn=lambda o: ping_alist(o, timeout=1.5)
        ):
            tail = onboarding.alist_log_tail(data_dir)
            detail = f"；日志末尾：{tail}" if tail else ""
            raise onboarding.SetupError(f"AList 启动超时，请检查端口 5244 是否被占用{detail}")
        try:
            AListClient(origin, timeout=10).login("admin", password)
        except Exception as e:
            raise onboarding.SetupError(f"AList 管理员登录失败：{e}")
        return "本地 AList 已初始化并启动（管理员密码已加密保存到本机）"

    def _setup_baidu_binding(self) -> str:
        remote_url = self.config.get("remote_url", "")
        username = self.config.get("username", "")
        password = self._current_password()
        if not password:
            raise onboarding.SetupError("没有已保存的网盘服务密码，请重新初始化")
        probe = probe_remote(remote_url, username, password, timeout=10)
        if probe["kind"] == "auth":
            raise onboarding.SetupError(
                "本地 AList 管理员登录失败：" + (probe.get("message") or "")
            )
        if probe["kind"] == "ok":
            acct = self.config.get("baidu_account") or {}
            name = acct.get("baidu_name")
            try:
                self._fetch_baidu_account()
                acct = self.config.get("baidu_account") or acct
                name = acct.get("baidu_name") or name
            except Exception:
                pass
            return f"百度网盘已关联{f'（{name}）' if name else ''}，目标目录就绪"

        res = self._start_baidu_auth_common(require_login=False)
        if not res.get("ok"):
            raise onboarding.SetupError(res.get("error") or "启动百度授权失败")
        auto = bool(res.get("auto", True))
        manual_msg = (
            "未找到可自动捕获的 Edge/Chrome：请在已打开的浏览器中完成百度授权，"
            "然后把地址栏完整 URL（包含 code=，即使页面显示报错也可以）粘贴到下方"
            "「手动提交百度授权回调」并提交"
        )
        deadline = time.time() + 330
        while time.time() < deadline and not self.stop_evt.is_set():
            ra = self.get_reauth_status()
            state = ra.get("state")
            if state == "waiting":
                if auto:
                    self._setup_step(
                        "baidu", message=ra.get("message") or "等待在百度授权窗口完成登录…"
                    )
                else:
                    self._setup_step("baidu", message=manual_msg)
            elif state == "success":
                break
            elif state == "error":
                raise onboarding.SetupError(ra.get("message") or "百度授权失败")
            time.sleep(0.3)
        else:
            raise onboarding.SetupError(
                "等待百度授权超时，请点击重试（若浏览器已关闭，重试会重新打开授权页）"
            )
        last = None
        for attempt in range(3):
            if attempt:
                self._setup_step("baidu", message=f"正在验证网盘目录（第 {attempt + 1}/3 次）…")
            last = probe_remote(remote_url, username, password, timeout=8)
            if last["kind"] == "ok":
                break
            if last["kind"] == "auth":
                raise onboarding.SetupError(
                    "本地 AList 管理员登录失败：" + (last.get("message") or "")
                )
            detail = last.get("detail") or last.get("message") or ""
            if detail:
                self._setup_step("baidu", message=f"授权成功，正在等待网盘目录就绪：{detail}")
            time.sleep(1.0)
        if not last or last.get("kind") != "ok":
            detail = (last or {}).get("detail") or (last or {}).get("message") or ""
            raise onboarding.SetupError(f"百度授权成功，但无法访问网盘目录：{detail}")
        acct = self.config.get("baidu_account") or {}
        name = acct.get("baidu_name")
        wdir = self.config.get("workspace_dir") or DEFAULT_WORKSPACE_DIR
        return f"已关联百度网盘{f'（{name}）' if name else ''}，目录 /baidu/{wdir} 就绪"

    def _setup_scope_options(self, kind: str) -> list:
        ws = self.ws
        rows = ws.conn.execute(
            "SELECT doc_id FROM doc_catalog WHERE deleted=0 ORDER BY order_key, doc_id"
        ).fetchall()
        catalog_ids = [r["doc_id"] for r in rows]
        if kind == "folder":
            nbmap = ws.doc_notebook_map()
            out = []
            for nb in ws.list_notebooks():
                nid = nb["id"]
                if nid == DEFAULT_NOTEBOOK_ID:
                    cnt = sum(1 for did in catalog_ids if not nbmap.get(did))
                    name = "默认笔记本（未归入任何文档夹）"
                else:
                    cnt = sum(1 for did in catalog_ids if nid in nbmap.get(did, []))
                    name = nb["name"] or nid
                out.append({"id": nid, "name": name, "count": cnt})
            return out
        if kind == "project":
            projects = ws.conn.execute(
                "SELECT id, name FROM projects WHERE deleted=0 ORDER BY created_ms, id"
            ).fetchall()
            all_set = set(catalog_ids)
            out = []
            for p in projects:
                ids = {r["doc_id"] for r in ws.conn.execute(
                    "SELECT DISTINCT md.doc_id FROM milestone_docs md "
                    "JOIN milestones m ON m.id=md.milestone_id "
                    "WHERE md.deleted=0 AND m.deleted=0 AND m.project_id=?",
                    (p["id"],),
                )}
                out.append({"id": p["id"], "name": p["name"] or p["id"],
                            "count": len(ids & all_set)})
            return out
        return []

    def _setup_pause_for_scope(self, kind: str, options: list) -> list:
        with self._setup_lock:
            if self._setup_scope_event is None:
                self._setup_scope_event = threading.Event()
            self._setup_scope_value = None
            self._setup_scope_kind = kind
            self._setup_scope_choices = [dict(o) for o in options]
            self._setup_awaiting_scope = True
        label = "文档夹" if kind == "folder" else "项目"
        self._setup_step(
            "workspace",
            message=f"请选择要同步的{label}（未选中的文档将保留为仅云端，可随时点开恢复）…",
        )
        ok = self._setup_scope_event.wait(timeout=900)
        with self._setup_lock:
            self._setup_awaiting_scope = False
            ids = list(self._setup_scope_value or [])
            self._setup_scope_kind = ""
            self._setup_scope_choices = []
        if not ok:
            raise onboarding.SetupError(f"等待选择{label}超时，请重试")
        if not ids:
            raise onboarding.SetupError(f"没有选择{label}，请重试")
        return ids

    def _setup_apply_scope(self, strategy_cfg: dict) -> tuple[int, int]:
        """Seed evicted placeholders for docs outside the chosen scope.

        The normal pull then skips those docs (existing evicted_skipped rule), so
        only in-scope documents get local copies; the rest stay as cloud-only
        entries and can be restored on demand.  Sync engine semantics are unchanged.
        """
        ws = self.ws
        strategy = strategy_cfg.get("strategy", "full")
        rows = ws.conn.execute(
            "SELECT doc_id, title, order_key, created_ms, updated_ms, deleted FROM doc_catalog"
        ).fetchall()
        catalog = {r["doc_id"]: dict(r) for r in rows if not r["deleted"]}
        all_ids = list(catalog.keys())
        if not all_ids:
            raise onboarding.SetupError(
                "云端没有可用的文档目录元数据（doc_catalog），无法按所选策略筛选文档；"
                "请改选「全量同步」后重试"
            )
        selected = set()
        if strategy == "time":
            since_ms = strategy_cfg.get("since_ms")
            until_ms = strategy_cfg.get("until_ms")
            for did, c in catalog.items():
                t = int(c.get("updated_ms") or 0)
                if since_ms is not None and t < int(since_ms):
                    continue
                if until_ms is not None and t > int(until_ms):
                    continue
                selected.add(did)
        elif strategy in ("folder", "project"):
            options = self._setup_scope_options(strategy)
            if not options:
                label = "文档夹" if strategy == "folder" else "项目"
                raise onboarding.SetupError(f"云端没有可选的{label}，请改选「全量同步」后重试")
            allowed = {o["id"] for o in options}
            scope_ids = [x for x in (strategy_cfg.get("scope_ids") or []) if x in allowed]
            if not scope_ids:
                scope_ids = self._setup_pause_for_scope(strategy, options)
            if strategy == "folder":
                nbmap = ws.doc_notebook_map()
                for did in all_ids:
                    nbs = nbmap.get(did, [])
                    if (DEFAULT_NOTEBOOK_ID in scope_ids and not nbs) or any(
                            n in scope_ids for n in nbs):
                        selected.add(did)
            else:
                qmarks = ",".join("?" for _ in scope_ids)
                for r in ws.conn.execute(
                    "SELECT DISTINCT md.doc_id FROM milestone_docs md "
                    "JOIN milestones m ON m.id=md.milestone_id "
                    "WHERE md.deleted=0 AND m.deleted=0 AND m.project_id IN (" + qmarks + ")",
                    tuple(scope_ids),
                ):
                    selected.add(r["doc_id"])

        unselected = [did for did in all_ids if did not in selected]
        if unselected:
            local_ids = {r["id"] for r in ws.conn.execute(
                "SELECT id FROM blocks WHERE type='doc' AND deleted=0"
            )}
            for did in unselected:
                if did in local_ids:
                    try:
                        ws.evict_doc(did)
                    except Exception:
                        pass
            now = utcnow()
            with ws.conn:
                for did in unselected:
                    if did in local_ids:
                        continue
                    c = catalog[did]
                    ws.conn.execute(
                        "INSERT INTO evicted_docs(doc_id,title,order_key,evicted_at,"
                        "remote_deleted,bytes_freed,updated_ms,created_ms) "
                        "VALUES(?,?,?,?,0,0,?,?) "
                        "ON CONFLICT(doc_id) DO UPDATE SET title=excluded.title, "
                        "order_key=excluded.order_key, remote_deleted=0, "
                        "updated_ms=MAX(evicted_docs.updated_ms, excluded.updated_ms), "
                        "created_ms=excluded.created_ms",
                        (did, c.get("title") or "", c.get("order_key") or "", now,
                         int(c.get("updated_ms") or 0), int(c.get("created_ms") or 0)),
                    )
        return len(selected), len(unselected)

    def _setup_workspace_sync(self, passphrase: str, strategy=None,
                              mode: str = None, workspace_dir: str = None) -> str:
        password = self._current_password()
        remote_url = self.config.get("remote_url", "")
        if workspace_dir:
            workspace_dir = str(workspace_dir).strip()
            if not valid_workspace_dir(workspace_dir):
                raise onboarding.SetupError("工作区目录名不合法")
            remote_url = self._workspace_remote_url(workspace_dir)
            self.config["workspace_dir"] = workspace_dir
            self.config["remote_url"] = remote_url
            try:
                self._save_config()
            except Exception:
                pass
        res = self.login({
            "remote_url": remote_url,
            "username": self.config.get("username", ""),
            "password": password,
            "workspace_passphrase": passphrase,
            "workspace_mode": mode or "",
        })
        if not res.get("ok"):
            raise onboarding.SetupError(res.get("error") or "登录工作区失败")
        if not self.logged_in or self.engine is None or self.ws is None:
            raise onboarding.SetupError("登录工作区失败：未建立同步引擎")
        # For a newly created workspace this uploads meta/key.enc right away so
        # the netdisk directory is marked as "已有工作区" for every other device
        # (and for other users probing the same netdisk). Best-effort only.
        try:
            self.engine.push()
        except Exception:
            pass
        strategy_cfg = dict(strategy or {"strategy": "full"})
        strategy_name = strategy_cfg.get("strategy") or "full"
        scope_note = ""
        if strategy_name != "full":
            self._setup_step("workspace", message="正在读取云端文档夹/项目/目录元数据…")
            n_selected, n_unselected = self._setup_apply_scope(strategy_cfg)
            scope_note = (f"已选 {n_selected} 篇文档同步到本机，"
                          f"其余 {n_unselected} 篇保留为仅云端")
            self._setup_step("workspace", message=scope_note + "；正在拉取…")
        else:
            self._setup_step("workspace", message="正在从云端拉取全部文档与元数据…")
        self._pull_once()
        st = self.public_state()
        if st.get("sync") != "ok":
            detail = st.get("detail") or st.get("message") or "拉取失败"
            raise onboarding.SetupError(f"拉取云端数据失败：{detail}")
        self.manual_request = False
        self.snapshot_request = False
        try:
            n = len(self.ws.list_docs())
        except Exception:
            n = 0
        if n:
            if scope_note:
                return f"工作区已就绪：{scope_note}（其余文档可在列表中点开恢复）"
            return f"工作区已就绪，已同步 {n} 篇文档及全部元数据"
        if scope_note:
            return f"工作区已就绪：{scope_note}"
        return "工作区已就绪（云端暂无文档，可新建笔记后推送）"

    # ---------------- login / re-login ----------------

    def login(self, payload: dict) -> dict:
        remote_url = (payload.get("remote_url") or self.config.get("remote_url") or "").strip().rstrip("/")
        username = (payload.get("username") or self.config.get("username") or "").strip()
        password = payload.get("password") or ""
        passphrase = payload.get("workspace_passphrase") or ""
        workspace_mode = str(payload.get("workspace_mode") or "").strip().lower()
        if not remote_url.startswith(("http://", "https://")):
            return {"ok": False, "code": "input", "error": "网盘地址需以 http:// 或 https:// 开头"}
        if not username:
            return {"ok": False, "code": "input", "error": "请输入网盘账号"}
        if not password:
            return {"ok": False, "code": "input", "error": "请输入网盘密码"}

        probe = probe_remote(remote_url, username, password)
        if probe["kind"] == "auth":
            return {"ok": False, "code": "auth", "error": probe["message"]}

        backend = WebDavBackend(remote_url, username, password, timeout=15)
        remote_ws_id = None
        if probe["kind"] == "ok":
            try:
                key_bytes = backend.get("meta/key.enc")
                remote_ws_id = json.loads(key_bytes.decode("utf-8")).get("ws_id")
            except FileNotFoundError:
                remote_ws_id = None
            except AuthExpiredError:
                return {"ok": False, "code": "auth", "error": "网盘账号或密码错误"}
            except Exception:
                remote_ws_id = None

        ws_exists = (self.ws_dir / "notes.db").exists()
        with self.lock:
            if ws_exists:
                if self.ws is not None:
                    if passphrase:
                        try:
                            check = Workspace.open(self.ws_dir, passphrase)
                            check.close()
                        except Exception:
                            return {"ok": False, "code": "passphrase", "error": "工作区口令不正确"}
                        save_passphrase = passphrase
                    else:
                        try:
                            save_passphrase = unprotect_text(self.config.get("passphrase_enc", ""))
                        except SecretError:
                            save_passphrase = ""
                        if not save_passphrase:
                            return {"ok": False, "code": "passphrase", "error": "请输入工作区口令"}
                    ws = self.ws
                else:
                    if not passphrase:
                        try:
                            passphrase = unprotect_text(self.config.get("passphrase_enc", ""))
                        except SecretError:
                            passphrase = ""
                    if not passphrase:
                        return {"ok": False, "code": "passphrase", "error": "请输入工作区口令"}
                    try:
                        ws = Workspace.open(self.ws_dir, passphrase)
                    except Exception:
                        return {"ok": False, "code": "passphrase", "error": "工作区口令不正确"}
                    self.ws = ws
                    save_passphrase = passphrase
                if remote_ws_id and ws.ws_id != remote_ws_id:
                    return {"ok": False, "code": "workspace_mismatch",
                            "error": "本地工作区与网盘上的工作区不一致，请确认网盘地址或工作区目录"}
            else:
                if workspace_mode == "join" and not remote_ws_id:
                    return {"ok": False, "code": "workspace",
                            "error": "该网盘目录中没有发现已有工作区，无法加入；请改为创建新工作区"}
                if workspace_mode == "create" and remote_ws_id:
                    return {"ok": False, "code": "workspace",
                            "error": "该网盘目录已存在工作区，不能覆盖创建；请改为加入已有工作区，或换一个目录名"}
                if not passphrase:
                    return {"ok": False, "code": "passphrase",
                            "error": "首次使用请设置工作区口令（用于端到端加密，多设备需一致；加入已有工作区时填原口令）"}
                if len(passphrase) < 6:
                    return {"ok": False, "code": "passphrase", "error": "工作区口令至少 6 位"}
                dev_id = self.config.get("dev_id") or f"dev-{os.urandom(4).hex()}"
                try:
                    if remote_ws_id:
                        ws = Workspace.join(self.ws_dir, backend, dev_id, passphrase)
                    else:
                        ws = Workspace.create(self.ws_dir, dev_id, passphrase)
                except Exception as e:
                    msg = str(e)
                    if isinstance(e, InvalidTag) or "tag" in msg.lower() or "decrypt" in msg.lower() or "invalid" in msg.lower():
                        return {"ok": False, "code": "passphrase",
                                "error": "工作区口令不正确（与网盘上已有工作区不一致）"}
                    return {"ok": False, "code": "workspace", "error": f"打开工作区失败：{e}"}
                self.ws = ws
                save_passphrase = passphrase
                self.config["dev_id"] = ws.dev_id

            self.engine = self._make_engine(backend)

        try:
            self.config.update({
                "remote_url": remote_url,
                "username": username,
                "password_enc": protect_text(password),
                "passphrase_enc": protect_text(save_passphrase),
                "dev_id": self.ws.dev_id,
            })
            self._save_config()
        except Exception as e:
            return {"ok": False, "code": "config", "error": f"保存登录信息失败：{e}"}

        if probe["kind"] == "ok":
            try:
                self.engine.pull_metadata()
            except Exception:
                pass
        self.logged_in = True
        self.auth_blocked = False
        self.netdisk_blocked = False
        self.consecutive_failures = 0
        self.manual_request = True
        self.next_sync_at = time.time()
        self.next_pull_at = time.time() if self.config.get("auto_pull", False) else time.time() + 10 ** 9
        with self.lock:
            self._refresh_pending_locked()

        if probe["kind"] == "ok":
            self._update_status(logged_in=True, service="ok", auth="ok", netdisk="ok",
                                sync="idle", message="已登录，准备同步", detail="")
        elif probe["kind"] == "offline":
            self._update_status(logged_in=True, service=probe["service"], auth="unknown",
                                netdisk="unknown", sync="offline", message=probe["message"],
                                detail=probe.get("detail", ""))
        else:
            self._update_status(logged_in=True, service=probe["service"], auth=probe["auth"],
                                netdisk=probe["netdisk"], sync="netdisk_expired",
                                message=probe["message"], detail=probe.get("detail", ""))
        self.wake.set()
        self._refresh_baidu_account_async()
        return {"ok": True, "state": self.public_state()}

    # ---------------- AList service control ----------------

    def _spawn_alist(self, exe: str, data: str):
        args = [exe, "server"]
        if data:
            args += ["--data", data]
        kwargs = dict(
            cwd=str(Path(exe).parent), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
        )
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        subprocess.Popen(args, **kwargs)

    def _maybe_autostart_service(self) -> bool:
        if self._auto_start_tried:
            return False
        exe = self.config.get("alist_exe") or ""
        if not exe or not Path(exe).is_file() or not self._local_alist():
            return False
        self._auto_start_tried = True
        try:
            self._spawn_alist(exe, self.config.get("alist_data") or "")
            return True
        except Exception:
            return False

    def start_service(self) -> dict:
        exe = self.config.get("alist_exe") or ""
        if not exe or not Path(exe).is_file():
            return {"ok": False, "error": "未找到网盘服务程序（AList），请确认 tools/alist/alist.exe 存在"}
        origin = origin_of(self.config.get("remote_url", ""))
        try:
            if ping_alist(origin, timeout=2):
                self._update_status(service="ok")
                return {"ok": True, "message": "服务已在运行", "state": self.public_state()}
        except NetworkError:
            pass
        try:
            self._spawn_alist(exe, self.config.get("alist_data") or "")
        except Exception as e:
            return {"ok": False, "error": f"启动网盘服务失败：{e}"}
        for _ in range(20):
            time.sleep(0.5)
            try:
                if ping_alist(origin, timeout=1):
                    self.manual_request = True
                    self.next_sync_at = time.time()
                    self.wake.set()
                    self._update_status(service="ok", message="服务已启动，正在连接…")
                    return {"ok": True, "message": "服务已启动", "state": self.public_state()}
            except NetworkError:
                pass
        return {"ok": False, "error": "网盘服务启动超时，请稍后重试或查看 AList 日志"}

    # ---------------- Baidu re-authorization ----------------

    def _make_engine(self, backend):
        cfg = self.config
        self.backend = backend
        compact_after = int(cfg.get("compact_after_segments", 20))
        if not cfg.get("auto_compact", True):
            compact_after = 0
        engine = SyncEngine(
            self.ws, backend, backoff_base=1.0, max_backoff=60.0,
            compact_after_segments=compact_after,
            compact_retain_hours=float(cfg.get("compact_retain_hours", 24.0)),
            compact_keep_segments=int(cfg.get("compact_keep_segments", 2)),
        )
        engine.progress_cb = self._on_engine_progress
        return engine

    def _on_engine_progress(self, prog: dict):
        self._update_status(progress=prog)

    # ---------------- settings ----------------

    def get_settings(self) -> dict:
        cfg = self.config
        return {
            "auto_push": bool(cfg.get("auto_push", True)),
            "push_debounce_sec": float(cfg.get("push_debounce_sec", 2.0)),
            "sync_interval": float(cfg.get("sync_interval", 30)),
            "auto_pull": bool(cfg.get("auto_pull", False)),
            "auto_pull_interval_sec": float(cfg.get("auto_pull_interval_sec", 300)),
            "auto_compact": bool(cfg.get("auto_compact", True)),
            "compact_after_segments": int(cfg.get("compact_after_segments", 20)),
            "compact_retain_hours": float(cfg.get("compact_retain_hours", 24.0)),
            "compact_keep_segments": int(cfg.get("compact_keep_segments", 2)),
            "pull_default_hours": float(cfg.get("pull_default_hours", 24)),
            "asset_default_level": cfg.get("asset_default_level", "on_demand"),
            "asset_rules": [dict(r) for r in (cfg.get("asset_rules") or [])],
            "asset_max_upload_mb": float(cfg.get("asset_max_upload_mb", 200)),
            "llm_enabled": bool(cfg.get("llm_enabled", False)),
            "llm_provider": cfg.get("llm_provider", "openai"),
            "llm_base_url": cfg.get("llm_base_url", ""),
            "llm_model": cfg.get("llm_model", ""),
            "llm_timeout_sec": float(cfg.get("llm_timeout_sec", 120.0)),
            "has_llm_api_key": bool(cfg.get("llm_api_key_enc")),
        }

    def update_settings(self, payload: dict) -> dict:
        cur = self.get_settings()
        bools = ("auto_push", "auto_pull", "auto_compact", "llm_enabled")
        nums = {
            "push_debounce_sec": (0.0, 3600.0),
            "sync_interval": (0.0, 86400.0),
            "auto_pull_interval_sec": (10.0, 86400.0),
            "compact_after_segments": (1, 100000),
            "compact_retain_hours": (0.0, 24.0 * 365),
            "compact_keep_segments": (0, 100000),
            "pull_default_hours": (1.0, 24.0 * 365),
            "asset_max_upload_mb": (1.0, 4096.0),
            "llm_timeout_sec": (5.0, 600.0),
        }
        new = dict(cur)
        for k in bools:
            if k in payload:
                v = payload[k]
                if isinstance(v, bool):
                    new[k] = v
                elif isinstance(v, (int, str)) and str(v).lower() in ("true", "false", "1", "0"):
                    new[k] = str(v).lower() in ("true", "1")
                else:
                    return {"ok": False, "error": f"{k} 需为布尔值"}
        for k, (lo, hi) in nums.items():
            if k in payload:
                try:
                    v = payload[k]
                    if isinstance(v, bool):
                        raise ValueError
                    v = float(v) if isinstance(lo, float) else int(float(v))
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"{k} 需为数字"}
                if v < lo or v > hi:
                    return {"ok": False, "error": f"{k} 超出范围 [{lo}, {hi}]"}
                new[k] = v
        if "asset_default_level" in payload:
            lv = str(payload["asset_default_level"]).strip().lower()
            if lv not in ASSET_LEVELS:
                return {"ok": False, "error": f"asset_default_level 需为 {ASSET_LEVELS} 之一"}
            new["asset_default_level"] = lv
        if "asset_rules" in payload:
            rules_in = payload["asset_rules"]
            if not isinstance(rules_in, list) or len(rules_in) > 100:
                return {"ok": False, "error": "asset_rules 需为规则列表（最多 100 条）"}
            norm_rules = []
            for r in rules_in:
                if not isinstance(r, dict):
                    return {"ok": False, "error": "asset_rules 每条需包含 suffixes 与 level"}
                lv = str(r.get("level", "")).strip().lower()
                if lv not in ASSET_LEVELS:
                    return {"ok": False, "error": f"asset_rules 级别需为 {ASSET_LEVELS} 之一"}
                raw_s = r.get("suffixes", "")
                if isinstance(raw_s, list):
                    parts = [str(x) for x in raw_s]
                else:
                    parts = re.split(r"[,;\s]+", str(raw_s))
                cleaned = []
                for part in parts:
                    sfx = part.strip().lower().lstrip(".")
                    if sfx and re.match(r"^[a-z0-9_+-]{1,16}$", sfx):
                        if sfx not in cleaned:
                            cleaned.append(sfx)
                if cleaned:
                    norm_rules.append({"suffixes": ",".join(cleaned), "level": lv})
            new["asset_rules"] = norm_rules
        if "llm_provider" in payload:
            prov = str(payload["llm_provider"] or "").strip().lower()
            if prov in ("openai", "openai-compatible", "openai_compatible", "compatible"):
                prov = "openai"
            elif prov in ("anthropic", "claude"):
                prov = "anthropic"
            else:
                return {"ok": False, "error": "llm_provider 需为 openai 或 anthropic"}
            new["llm_provider"] = prov
        for key, maxlen, label in (
            ("llm_base_url", 500, "API Base URL"),
            ("llm_model", 200, "模型名称"),
        ):
            if key in payload:
                val = str(payload[key] or "").strip()
                if len(val) > maxlen:
                    return {"ok": False, "error": f"{label} 过长（最多 {maxlen} 字符）"}
                new[key] = val
        if payload.get("llm_api_key"):
            try:
                new["llm_api_key_enc"] = protect_text(str(payload["llm_api_key"]).strip())
            except Exception as e:
                return {"ok": False, "error": f"保存 API Key 失败：{e}"}
        if payload.get("llm_clear_api_key"):
            new["llm_api_key_enc"] = ""
        new.pop("has_llm_api_key", None)
        old_compact = (cur["auto_compact"], cur["compact_after_segments"],
                       cur["compact_retain_hours"], cur["compact_keep_segments"])
        new_compact = (new["auto_compact"], new["compact_after_segments"],
                       new["compact_retain_hours"], new["compact_keep_segments"])
        self.config.update(new)
        try:
            self._save_config()
        except Exception as e:
            return {"ok": False, "error": f"保存设置失败：{e}"}
        with self.lock:
            if new_compact != old_compact and self.logged_in and self.ws is not None                     and self.backend is not None:
                self.engine = self._make_engine(self.backend)
            now = time.time()
            self.next_sync_at = now if new["auto_push"] else now + 10 ** 9
            self.next_pull_at = now if (new["auto_pull"] and new["auto_push"] is not None) else now + 10 ** 9
            if new["auto_pull"]:
                self.next_pull_at = now
        self.wake.set()
        return {"ok": True, "settings": self.get_settings(), "state": self.public_state()}

    # ---------------- assets (files/images) ----------------

    def asset_level_for(self, name: str) -> str:
        """Resolve sync level (auto/on_demand/manual/off) by file suffix."""
        suffix = Path(str(name or "")).suffix.lower().lstrip(".")
        cfg = self.config
        for rule in cfg.get("asset_rules") or []:
            if not isinstance(rule, dict):
                continue
            lv = str(rule.get("level", "on_demand")).lower()
            if lv not in ASSET_LEVELS:
                continue
            sfxs = [x.strip().lower().lstrip(".") for x in str(rule.get("suffixes", "")).split(",") if x.strip()]
            if suffix and suffix in sfxs:
                return lv
        dflt = str(cfg.get("asset_default_level", "on_demand")).lower()
        return dflt if dflt in ASSET_LEVELS else "on_demand"

    def _asset_dir(self) -> Path:
        d = self.ws.path / "assets"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def upload_asset(self, name: str, data: bytes, mime: str = "") -> dict:
        name = (name or "file").strip() or "file"
        name = re.sub(r"[\\/:*?\"<>|\r\n]+", "_", name)[:180]
        if not mime:
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if "." not in name:
            ext = mimetypes.guess_extension(mime) or ""
            if ext:
                name += ".bin" if ext in (".jpe",) else ext
        max_mb = float(self.config.get("asset_max_upload_mb", 200))
        if len(data) > max_mb * 1024 * 1024:
            raise ValueError(f"文件超过大小限制（{max_mb:g} MB）")
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            ws = self._require_ws()
            d = self._asset_dir()
            path = d / digest
            if not path.exists():
                tmp = path.with_name(path.name + ".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, path)
            conn = ws.conn
            row = conn.execute("SELECT hash FROM assets WHERE hash=?", (digest,)).fetchone()
            if row:
                conn.execute(
                    "UPDATE assets SET name=?, mime=?, size=?, local=1 WHERE hash=?",
                    (name, mime, len(data), digest),
                )
            else:
                conn.execute(
                    "INSERT INTO assets(hash,name,mime,size,created_at,uploaded,local) "
                    "VALUES(?,?,?,?,?,0,1)",
                    (digest, name, mime, len(data), utcnow()),
                )
            conn.commit()
            level = self.asset_level_for(name)
        return {
            "hash": digest, "name": name, "mime": mime, "size": len(data),
            "level": level, "raw_url": f"/api/assets/{digest}/raw",
        }

    def get_asset_bytes(self, hash_hex: str, name: str = None, mime: str = None):
        """Return (bytes, name, mime). Uses local cache; otherwise fetches from remote
        and verifies sha256 before caching. Level 'off' blocks remote fetch."""
        hash_hex = (hash_hex or "").lower()
        if not re.match(r"^[0-9a-f]{64}$", hash_hex):
            raise FileNotFoundError("invalid asset hash")
        with self.lock:
            ws = self._require_ws()
            conn = ws.conn
            row = conn.execute("SELECT * FROM assets WHERE hash=?", (hash_hex,)).fetchone()
            path = ws.path / "assets" / hash_hex
            if path.is_file():
                name = name or (row["name"] if row else "") or hash_hex
                mime = mime or (row["mime"] if row else "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
                return path.read_bytes(), name, mime
            name = name or (row["name"] if row else "") or hash_hex
            mime = mime or (row["mime"] if row else "") or mimetypes.guess_type(name)[0] or "application/octet-stream"
            level = self.asset_level_for(name)
            if level == "off":
                raise FileNotFoundError("该文件类型设置为不同步（off）")
            if self.backend is None:
                raise FileNotFoundError("网盘未连接")
            remote = f"ws/{ws.ws_id}/assets/{hash_hex}.enc"
            try:
                blob = self.backend.get(remote)
            except FileNotFoundError:
                raise FileNotFoundError("网盘上还没有该文件（尚未推送）")
            plain = decrypt_blob(ws.key, blob, b"notespan-asset")
            if hashlib.sha256(plain).hexdigest() != hash_hex:
                raise IntegrityError("素材校验失败：sha256 不匹配")
            d = self._asset_dir()
            tmp = d / (hash_hex + ".tmp")
            tmp.write_bytes(plain)
            os.replace(tmp, d / hash_hex)
            if row:
                conn.execute("UPDATE assets SET local=1, uploaded=1 WHERE hash=?", (hash_hex,))
            else:
                conn.execute(
                    "INSERT INTO assets(hash,name,mime,size,created_at,uploaded,local) "
                    "VALUES(?,?,?,?,?,1,1)",
                    (hash_hex, name, mime, len(plain), utcnow()),
                )
            conn.commit()
            return plain, name, mime

    def _upload_pending_assets(self, manual: bool = False) -> int:
        if self.ws is None or self.backend is None:
            return 0
        ws = self.ws
        conn = ws.conn
        rows = conn.execute(
            "SELECT hash, name, mime FROM assets WHERE uploaded=0"
        ).fetchall()
        count = 0
        for r in rows:
            level = self.asset_level_for(r["name"])
            if level == "off":
                continue
            if level == "manual" and not manual:
                continue
            path = ws.path / "assets" / r["hash"]
            if not path.is_file():
                continue
            plain = path.read_bytes()
            blob = encrypt_blob(ws.key, plain, b"notespan-asset")
            self.backend.put(f"ws/{ws.ws_id}/assets/{r['hash']}.enc", blob)
            conn.execute("UPDATE assets SET uploaded=1 WHERE hash=?", (r["hash"],))
            conn.commit()
            count += 1
        return count

    def _alist_client(self) -> AListClient:
        return AListClient(origin_of(self.config.get("remote_url", "")), timeout=15)

    def _alist_login(self) -> str:
        password = self._current_password()
        if not password:
            raise AuthError("没有已保存的网盘服务密码，请先重新登录")
        return self._alist_client().login(self.config.get("username", ""), password)

    def _mount_path(self) -> str:
        fs_path = dav_remote_to_fs_path(self.config.get("remote_url", ""))
        top = fs_path.strip("/").split("/")[0] if fs_path.strip("/") else ""
        return "/" + top if top else "/"

    @staticmethod
    def _find_baidu_storage(items, mount):
        for it in items:
            if it.get("driver") == "BaiduNetdisk" and it.get("mount_path") == mount:
                return it
        for it in items:
            if it.get("driver") == "BaiduNetdisk":
                return it
        return None

    def _save_baidu_account(self, uinfo: dict) -> dict:
        acct = {
            "baidu_name": uinfo.get("baidu_name") or "",
            "netdisk_name": uinfo.get("netdisk_name") or "",
            "uk": uinfo.get("uk"),
            "vip_type": uinfo.get("vip_type"),
            "updated_at": utcnow(),
        }
        self.config["baidu_account"] = acct
        try:
            self._save_config()
        except Exception:
            pass
        return acct

    def _apply_baidu_tokens(self, refresh_token: str, access_token: str = None):
        """Write (rotated) tokens into AList's Baidu storage; create it if missing."""
        client = self._alist_client()
        try:
            token = self._alist_login()
        except Exception as e:
            return False, f"登录网盘服务失败：{e}"
        try:
            _, lst = client.storage_list(token)
        except Exception as e:
            return False, f"读取网盘存储列表失败：{e}"
        items = ((lst.get("data") or {}).get("content") or []) if isinstance(lst, dict) else []
        mount = self._mount_path()
        target = self._find_baidu_storage(items, mount)
        if target is not None:
            try:
                _, got = client.storage_get(token, target["id"])
                obj = got.get("data")
            except Exception as e:
                return False, f"读取百度网盘存储配置失败：{e}"
            if not obj:
                return False, "读取百度网盘存储配置失败"
            try:
                addition = json.loads(obj.get("addition") or "{}")
            except Exception:
                addition = {}
            addition["refresh_token"] = refresh_token
            if access_token is not None:
                addition["AccessToken"] = access_token
            obj["addition"] = json.dumps(addition)
            obj["disabled"] = False
            try:
                _, upd = client.storage_update(token, obj)
            except Exception as e:
                return False, f"更新百度网盘授权失败：{e}"
            if upd.get("code") != 200:
                return False, f"更新百度网盘授权失败：{upd.get('message')}"
            return True, ""

        # First-time binding: create BaiduNetdisk storage at the mount path.
        addition = {
            "refresh_token": refresh_token,
            "AccessToken": access_token or "",
            "root_folder_path": "/",
            "order_by": "name",
            "order_direction": "asc",
            "download_api": "official",
            "client_id": BAIDU_CLIENT_ID,
            "client_secret": BAIDU_CLIENT_SECRET,
            "custom_crack_ua": "netdisk",
            "upload_thread": "3",
            "upload_api": "https://d.pcs.baidu.com",
            "use_dynamic_upload_api": True,
            "custom_upload_part_size": 0,
            "low_bandwith_upload_mode": False,
            "only_list_video_file": False,
        }
        body = {
            "mount_path": mount if mount != "/" else "/baidu",
            "order": 1,
            "remark": "Baidu Netdisk (notes-pan)",
            "webdav_policy": "native_proxy",
            "down_proxy_sign": True,
            "driver": "BaiduNetdisk",
            "cache_expiration": 30,
            "addition": json.dumps(addition),
        }
        try:
            _, res = client.storage_create(token, body)
        except Exception as e:
            return False, f"创建百度网盘存储失败：{e}"
        if res.get("code") != 200:
            return False, f"创建百度网盘存储失败：{res.get('message')}"
        return True, ""

    def _complete_baidu_auth(self, token_data: dict) -> dict:
        """Common path after OAuth: persist tokens, fetch account info, wake sync."""
        rt = token_data.get("refresh_token")
        at = token_data.get("access_token")
        if not rt:
            err = token_data.get("error_description") or token_data.get("error") or "未返回 refresh_token"
            return {"ok": False, "error": f"换取百度授权失败：{err}"}
        self._set_reauth("waiting", "已获取授权码，正在本地换取凭证并配置百度网盘存储…")
        ok, err = self._apply_baidu_tokens(rt, at)
        if not ok:
            return {"ok": False, "error": err}
        self._set_reauth("waiting", "授权凭证已保存，正在读取百度账号并验证网盘目录…")
        acct = {}
        if at:
            try:
                uj = baidu_user_info(at)
                if uj.get("errno") == 0:
                    acct = self._save_baidu_account(uj)
            except Exception:
                pass
        if not acct:
            try:
                acct = self._fetch_baidu_account() or {}
            except Exception:
                pass
        probe = probe_remote(self.config.get("remote_url", ""),
                             self.config.get("username", ""),
                             self._current_password(), timeout=8)
        if probe["kind"] == "ok":
            self._update_status(service="ok", auth="ok", netdisk="ok", sync="idle",
                                message="百度网盘授权已更新，正在同步…", detail="")
        else:
            self._update_status(service=probe.get("service", "ok"),
                                auth=probe.get("auth", "ok"),
                                netdisk=probe.get("netdisk", "ok"),
                                sync=("netdisk_expired" if probe["kind"] == "netdisk" else "idle"),
                                message=probe.get("message", ""), detail=probe.get("detail", ""))
        self.auth_blocked = False
        self.netdisk_blocked = False
        self.manual_request = True
        self.next_sync_at = time.time()
        self.wake.set()
        suffix = f"：{acct.get('baidu_name')}" if acct.get("baidu_name") else ""
        self._set_reauth("success", "授权成功" + suffix)
        return {"ok": True, "state": self.public_state(), "baidu_account": acct}

    def _fetch_baidu_account(self):
        """Refresh tokens (persisting the rotated refresh_token) and fetch Baidu uinfo."""
        with self._baidu_account_lock:
            client = self._alist_client()
            token = self._alist_login()
            _, lst = client.storage_list(token)
            items = ((lst.get("data") or {}).get("content") or []) if isinstance(lst, dict) else []
            target = self._find_baidu_storage(items, self._mount_path())
            if target is None:
                return None
            _, got = client.storage_get(token, target["id"])
            obj = got.get("data")
            if not obj:
                return None
            addition = json.loads(obj.get("addition") or "{}")
            rt = addition.get("refresh_token")
            if not rt:
                return None
            data = baidu_refresh_tokens(rt)
            at = data.get("access_token")
            if not at:
                return None
            new_rt = data.get("refresh_token") or rt
            if new_rt != rt or at != addition.get("AccessToken"):
                ok, _err = self._apply_baidu_tokens(new_rt, at)
                if not ok:
                    return None
            uj = baidu_user_info(at)
            if uj.get("errno") != 0:
                return None
            return self._save_baidu_account(uj)

    def _refresh_baidu_account_async(self, force: bool = False):
        acct = self.config.get("baidu_account") or {}
        if not force and acct.get("updated_at"):
            return

        def run():
            try:
                self._fetch_baidu_account()
            except Exception:
                pass

        threading.Thread(target=run, name="baidu-account", daemon=True).start()

    def _set_reauth(self, state: str, message: str = "", auto=None):
        info = {"state": state, "message": message}
        if auto is not None:
            info["auto"] = bool(auto)
        with self.status_lock:
            self._status["reauth"] = info

    def logout_baidu(self) -> dict:
        """Unbind the Baidu account: clear tokens in AList's Baidu storage and
        disable it. Local notes / workspace stay untouched; re-authorize via
        the official Baidu page to bind again."""
        if not self.logged_in:
            return {"ok": False, "error": "请先登录网盘服务"}
        if not self._current_password():
            return {"ok": False, "error": "没有已保存的网盘服务密码，请先重新登录"}
        if self._baidu_auth_session is not None:
            try:
                self._baidu_auth_session.close()
            except Exception:
                pass
            self._baidu_auth_session = None
        # Wipe the app-managed Edge profile so the next authorization really
        # requires signing in to the Baidu account again (no leftover cookies).
        try:
            shutil.rmtree(self.data_dir / "baidu-auth-profile", ignore_errors=True)
        except Exception:
            pass
        with self._baidu_account_lock:
            client = self._alist_client()
            try:
                token = self._alist_login()
            except Exception as e:
                return {"ok": False, "error": f"登录网盘服务失败：{e}"}
            try:
                _, lst = client.storage_list(token)
            except Exception as e:
                return {"ok": False, "error": f"读取网盘存储列表失败：{e}"}
            items = ((lst.get("data") or {}).get("content") or []) if isinstance(lst, dict) else []
            target = self._find_baidu_storage(items, self._mount_path())
            if target is not None:
                try:
                    _, got = client.storage_get(token, target["id"])
                    obj = got.get("data")
                except Exception as e:
                    return {"ok": False, "error": f"读取百度网盘存储配置失败：{e}"}
                if obj:
                    try:
                        addition = json.loads(obj.get("addition") or "{}")
                    except Exception:
                        addition = {}
                    addition["refresh_token"] = ""
                    if "AccessToken" in addition:
                        addition["AccessToken"] = ""
                    obj["addition"] = json.dumps(addition)
                    obj["disabled"] = True
                    try:
                        _, upd = client.storage_update(token, obj)
                    except Exception as e:
                        return {"ok": False, "error": f"退出百度账号失败：{e}"}
                    if upd.get("code") != 200:
                        return {"ok": False, "error": f"退出百度账号失败：{upd.get('message')}"}
            self.netdisk_blocked = True
            self.auth_blocked = False
            self.config["baidu_account"] = {}
            try:
                self._save_config()
            except Exception:
                pass
        self._set_reauth("idle", "")
        self._update_status(
            service="ok", auth="ok", netdisk="expired", sync="netdisk_expired",
            message="已退出百度网盘账号，可随时重新授权登录", detail="",
        )
        return {"ok": True, "state": self.public_state()}

    def exchange_baidu_code(self, text: str) -> dict:
        code = extract_baidu_code(text)
        if not code:
            return {"ok": False, "error": "没有从粘贴内容里找到授权码 code，请粘贴授权后的完整回调 URL 或页面文字"}
        try:
            data = baidu_exchange_code_for_tokens(code)
        except NetworkError as e:
            return {"ok": False, "error": f"无法连接百度授权服务：{e}"}
        return self._complete_baidu_auth(data)

    def start_baidu_auth(self) -> dict:
        """Open Baidu's official OAuth page in an app-managed Edge profile and
        auto-capture the callback code (fallback: user pastes the callback URL)."""
        return self._start_baidu_auth_common(require_login=True)

    def _start_baidu_auth_common(self, require_login: bool = True) -> dict:
        if require_login and not self.logged_in:
            return {"ok": False, "error": "请先登录网盘服务"}
        if not self._current_password():
            return {"ok": False, "error": "没有已保存的网盘服务密码，请先重新登录"}
        if self._baidu_auth_thread is not None and self._baidu_auth_thread.is_alive():
            return {"ok": True, "state": self.public_state(), "message": "授权窗口已打开，请完成登录授权"}
        # Never leave a previous session's browser / local callback listener
        # behind: it would hold 127.0.0.1:443 and the dedicated Edge profile,
        # making the next launch hand off and exit immediately.
        if self._baidu_auth_session is not None:
            try:
                self._baidu_auth_session.close()
            except Exception:
                pass
            self._baidu_auth_session = None
        profile_dir = self.data_dir / "baidu-auth-profile"
        session = BaiduBrowserSession(BAIDU_AUTH_URL, profile_dir, timeout=300.0)
        auto = session.start()
        self._baidu_auth_session = session
        if auto:
            msg = "已打开百度授权窗口，请在窗口中登录并同意授权（完成后会自动返回）…"
        else:
            msg = ("未找到 Edge/Chrome 自动捕获，已用默认浏览器打开授权页；"
                   "请完成授权后把地址栏 URL（含 code=，即使页面报错也可以）粘贴到下方提交。")
        self._set_reauth("waiting", msg, auto=auto)

        def worker():
            deadline = time.time() + 300
            try:
                while time.time() < deadline and not self.stop_evt.is_set():
                    if auto:
                        code = session.poll_code()
                        if code:
                            session.close()
                            self._set_reauth("waiting",
                                             "已捕获百度授权码，正在本地换取凭证并保存…")
                            try:
                                data = baidu_exchange_code_for_tokens(code)
                                res = self._complete_baidu_auth(data)
                            except Exception as e:
                                res = {"ok": False, "error": f"授权码兑换失败：{e}"}
                            if not res.get("ok"):
                                self._set_reauth("error", res.get("error", "授权失败"))
                            return
                        if session.exited():
                            session.close()
                            self._set_reauth("error", "授权窗口已关闭，未获取到授权码；请重试或在下方手动粘贴回调地址")
                            return
                    time.sleep(0.3)
                session.close()
                self._set_reauth("error", "等待授权超时，请重试")
            finally:
                if self._baidu_auth_session is session:
                    self._baidu_auth_session = None

        self._baidu_auth_thread = threading.Thread(target=worker, name="baidu-auth", daemon=True)
        self._baidu_auth_thread.start()
        return {"ok": True, "state": self.public_state(), "message": msg, "auto": bool(auto)}

    def get_reauth_status(self) -> dict:
        st = self._status_get("reauth") or {"state": "idle", "message": ""}
        return dict(st)

    # ---------------- worker / sync ----------------

    def start_worker(self):
        if self.worker_thread and self.worker_thread.is_alive():
            return
        self.worker_thread = threading.Thread(target=self._worker_loop,
                                              name="notespan-sync", daemon=True)
        self.worker_thread.start()

    def _worker_loop(self):
        while not self.stop_evt.is_set():
            try:
                self._worker_step()
            except Exception as e:
                self._update_status(syncing=False, sync="error", message=f"同步线程异常：{e}")
            self.wake.wait(0.4)
            self.wake.clear()

    def _worker_step(self, now=None):
        """Run one scheduling decision (kept separate so tests can drive it)."""
        if not self.logged_in or getattr(self, "setup_in_progress", False):
            return
        now = time.time() if now is None else now
        if self.pull_request is not None:
            req = self.pull_request
            self.pull_request = None
            self._pull_once(req.get("since_ms"), req.get("until_ms"),
                            bool(req.get("rebuild_evicted")))
            return
        cfg = self.config
        auto_due = self._auto_push_due(now)
        if self.manual_request or self.snapshot_request or auto_due:
            if not (self.auth_blocked and not (self.manual_request or self.snapshot_request)):
                self._sync_once(snapshot=self.snapshot_request)
            else:
                self.manual_request = False
                self.snapshot_request = False
            return
        # 自动拉取（默认关闭；开启后按间隔做增量拉取；失败也会退避）
        if (cfg.get("auto_pull", False) and (not self.auth_blocked) and
                (not self.netdisk_blocked) and now >= self.next_pull_at):
            self._pull_once()

    # ---------------- document-level sync policies ----------------

    DOC_SYNC_MODES = ("inherit", "debounce", "periodic", "manual")

    @staticmethod
    def _norm_doc_policy(policy) -> dict:
        if not isinstance(policy, dict):
            return {"mode": "inherit"}
        mode = str(policy.get("mode", "inherit")).strip().lower()
        if mode not in ("inherit", "debounce", "periodic", "manual"):
            mode = "inherit"
        if mode == "debounce":
            try:
                sec = float(policy.get("debounce_sec", 60) or 60)
            except (TypeError, ValueError):
                sec = 60.0
            return {"mode": "debounce", "debounce_sec": sec}
        if mode == "periodic":
            try:
                sec = float(policy.get("interval_sec", 300) or 300)
            except (TypeError, ValueError):
                sec = 300.0
            return {"mode": "periodic", "interval_sec": sec}
        return {"mode": mode}

    def doc_sync_policy(self, doc_id: str) -> dict:
        policies = self.config.get("doc_sync_policies") or {}
        return self._norm_doc_policy(policies.get(doc_id))

    def _auto_push_due(self, now: float) -> bool:
        """Whether an automatic push should run now, honoring per-document policies."""
        cfg = self.config
        auto_push = bool(cfg.get("auto_push", True))
        debounce = float(cfg.get("push_debounce_sec", 2.0))
        push_interval = float(cfg.get("sync_interval", 30) or 0)
        if self.ws is None:
            # Legacy path (tests / no opened workspace): original global behavior.
            quick_due = auto_push and self.dirty and (now - self.last_edit_ts >= debounce)
            periodic_due = (auto_push and push_interval > 0 and
                            (not self.auth_blocked) and (not self.netdisk_blocked) and
                            now >= self.next_sync_at)
            return bool(quick_due or periodic_due)
        if self.auth_blocked or self.netdisk_blocked:
            return False
        if self.consecutive_failures > 0 and now < self.next_sync_at:
            return False  # retry backoff window
        try:
            rel_dirty = self.ws.relations_dirty()
            if rel_dirty and auto_push:
                ts = self.ws.relations_local_ts()
                if now - ts >= debounce:
                    return True
        except Exception:
            pass
        try:
            if pm.pm_dirty(self.ws) and auto_push:
                ts = pm.pm_local_ts(self.ws)
                if now - ts >= debounce:
                    return True
        except Exception:
            pass
        try:
            if userdb.dirty(self.ws) and auto_push:
                ts = userdb.local_ts(self.ws)
                if now - ts >= debounce:
                    return True
        except Exception:
            pass
        try:
            pending = self.ws.pending_doc_ops()
        except Exception:
            pending = {}
        if not pending:
            try:
                if self.ws.catalog_dirty() and auto_push:
                    ts = self.ws.catalog_local_ts()
                    if now - ts >= debounce:
                        return True
            except Exception:
                pass
            return False
        policies = cfg.get("doc_sync_policies") or {}
        now_ms = int(now * 1000)
        g_debounce_ms = max(0.0, debounce) * 1000.0
        for doc_id, info in pending.items():
            pol = self._norm_doc_policy(policies.get(doc_id))
            mode = pol["mode"]
            newest_ms = int(info.get("newest_ms") or 0)
            oldest_ms = int(info.get("oldest_ms") or 0)
            if mode == "inherit":
                if not auto_push:
                    continue
                if now_ms - newest_ms >= g_debounce_ms:
                    return True
                if push_interval > 0 and now >= self.next_sync_at:
                    return True
            elif mode == "debounce":
                if now_ms - newest_ms >= pol["debounce_sec"] * 1000.0:
                    return True
            elif mode == "periodic":
                if now_ms - oldest_ms >= pol["interval_sec"] * 1000.0:
                    return True
            # manual: never triggers an automatic push
        return False

    def organize(self, doc_id=None) -> dict:
        with self.lock:
            ws = self._require_ws()
            return organize_workspace(ws, doc_id=doc_id)

    # ---------------- project management (synced metadata) ----------------

    def pm_list_projects(self):
        with self.lock:
            ws = self._require_ws()
            return {"ok": True, **pm.list_projects(ws)}

    def pm_create_project(self, payload):
        with self.lock:
            ws = self._require_ws()
            p = pm.create_project(ws, payload)
            self._mark_edit()
            return {"ok": True, "project": p}

    def pm_update_project(self, project_id, payload):
        with self.lock:
            ws = self._require_ws()
            p = pm.update_project(ws, project_id, payload)
            self._mark_edit()
            return {"ok": True, "project": p}

    def pm_delete_project(self, project_id):
        with self.lock:
            ws = self._require_ws()
            pm.delete_project(ws, project_id)
            self._mark_edit()
            return {"ok": True}

    def pm_project_detail(self, project_id):
        with self.lock:
            ws = self._require_ws()
            return {"ok": True, **pm.project_detail(ws, project_id)}

    def pm_create_milestone(self, project_id, payload):
        with self.lock:
            ws = self._require_ws()
            m = pm.create_milestone(ws, project_id, payload)
            self._mark_edit()
            return {"ok": True, "milestone": m}

    def pm_update_milestone(self, milestone_id, payload):
        with self.lock:
            ws = self._require_ws()
            m = pm.update_milestone(ws, milestone_id, payload)
            self._mark_edit()
            return {"ok": True, "milestone": m}

    def pm_delete_milestone(self, milestone_id):
        with self.lock:
            ws = self._require_ws()
            pm.delete_milestone(ws, milestone_id)
            self._mark_edit()
            return {"ok": True}

    def pm_set_milestone_docs(self, milestone_id, payload):
        with self.lock:
            ws = self._require_ws()
            doc_ids = payload.get("doc_ids")
            if not isinstance(doc_ids, list):
                raise ValueError("doc_ids 必须为数组")
            docs = pm.set_milestone_docs(ws, milestone_id, doc_ids)
            self._mark_edit()
            return {"ok": True, "docs": docs}

    def pm_checkin(self, project_id, payload):
        with self.lock:
            ws = self._require_ws()
            rec = pm.checkin(ws, project_id, payload)
            self._mark_edit()
            return {"ok": True, "checkin": rec}

    def pm_delete_checkin(self, checkin_id):
        with self.lock:
            ws = self._require_ws()
            pm.delete_checkin(ws, checkin_id)
            self._mark_edit()
            return {"ok": True}

    # ---------------- user database SQL console ----------------

    def sql_query(self, sql: str):
        with self.lock:
            ws = self._require_ws()
            res = userdb.run_sql(ws, sql)
            if res.get("changed"):
                self._mark_edit()
            return {"ok": True, **res}

    def sql_schema(self):
        with self.lock:
            ws = self._require_ws()
            return {"ok": True, **userdb.schema_list(ws)}

    def meta_tables(self):
        """Read-only metadata tables for the special data-table view."""
        with self.lock:
            ws = self._require_ws()
            return {"ok": True, "tables": meta_tables_payload(
                ws, self.config.get("doc_sync_policies") or {})}

    # ---------------- advanced: LLM element graph ----------------

    def _llm_runtime_config(self) -> dict:
        cfg = self.config
        try:
            key = unprotect_text(cfg.get("llm_api_key_enc", ""))
        except SecretError:
            key = ""
        return {
            "enabled": bool(cfg.get("llm_enabled", False)),
            "provider": str(cfg.get("llm_provider", "openai") or "openai"),
            "base_url": str(cfg.get("llm_base_url", "") or ""),
            "model": str(cfg.get("llm_model", "") or ""),
            "api_key": key,
            "timeout": float(cfg.get("llm_timeout_sec", 120.0) or 120.0),
        }

    def _resolve_notebook_id(self, ws, notebook_id=None) -> str:
        nb_id = str(notebook_id or "").strip() or DEFAULT_NOTEBOOK_ID
        nbs = ws.list_notebooks()
        if not any(n["id"] == nb_id for n in nbs):
            if notebook_id:
                raise ValueError("文档夹不存在")
            nb_id = nbs[0]["id"] if nbs else DEFAULT_NOTEBOOK_ID
        return nb_id

    def elements_graph_info(self, notebook_id=None) -> dict:
        with self.lock:
            ws = self._require_ws()
            nb_id = self._resolve_notebook_id(ws, notebook_id)
            cfg = self._llm_runtime_config()
            cache = ai_elements.load_cached_graph(ws, nb_id)
            digest = ai_elements.workspace_digest(ws, nb_id)
            return {
                "ok": True,
                "notebook_id": nb_id,
                "enabled": cfg["enabled"],
                "configured": bool(cfg["api_key"] and cfg["model"]),
                "provider": cfg["provider"],
                "model": cfg["model"],
                "base_url": cfg["base_url"],
                "has_api_key": bool(cfg["api_key"]),
                "timeout_sec": cfg["timeout"],
                "cache": cache,
                "stale": bool(cache and cache.get("digest") != digest),
                "current_digest": digest,
                "prompt_version": ai_elements.PROMPT_VERSION,
                "category_labels": {k: v["label"] for k, v in ai_elements.CATEGORIES.items()},
            }

    def generate_elements_graph(self, notebook_id=None) -> dict:
        cfg = self._llm_runtime_config()
        if not cfg["enabled"]:
            raise ValueError("高级功能未启用：请在「设置 → 高级功能：大模型要素图」中启用")
        if not cfg["api_key"] or not cfg["model"]:
            raise ValueError("请先在设置中配置 API Key 与模型名称")
        with self.lock:
            ws = self._require_ws()
            nb_id = self._resolve_notebook_id(ws, notebook_id)
            payload = ai_elements.build_payload(ws, nb_id)
        start = time.time()
        text = llm.chat(
            cfg["provider"], cfg["base_url"], cfg["api_key"], cfg["model"],
            payload["system"], payload["user"],
            timeout=cfg["timeout"], temperature=0.0,
        )
        data = llm.extract_json(text)
        result = ai_elements.normalize_result(data, payload["doc_ids"])
        result["meta"] = {
            "provider": cfg["provider"],
            "model": cfg["model"],
            "duration_sec": round(time.time() - start, 2),
            "truncated": payload["truncated"],
            "docs_count": payload["docs_count"],
            "total_chars": payload["total_chars"],
            "digest": payload["digest"],
            "generated_at": time.time(),
            "prompt_version": ai_elements.PROMPT_VERSION,
            "notebook_id": nb_id,
            "notebook_name": payload.get("notebook_name", nb_id),
        }
        with self.lock:
            ws = self._require_ws()
            ai_elements.save_cached_graph(
                ws, nb_id, cfg["provider"], cfg["model"],
                payload["digest"], result,
            )
        return {"ok": True, "result": result, "stale": False}

    def test_llm(self) -> dict:
        cfg = self._llm_runtime_config()
        if not cfg["api_key"] or not cfg["model"]:
            raise ValueError("请先保存 API Key 与模型名称")
        t0 = time.time()
        reply = llm.chat(
            cfg["provider"], cfg["base_url"], cfg["api_key"], cfg["model"],
            "You are a connectivity test. Reply with OK only.",
            "ping", timeout=min(30.0, cfg["timeout"]),
            temperature=0.0, max_tokens=16,
        )
        return {"ok": True, "latency_sec": round(time.time() - t0, 2),
                "reply": reply[:100]}

    def sync_overview(self) -> dict:
        """Global sync status + per-document policy / pending / last-synced view."""
        with self.lock:
            ws = self._require_ws()
            docs = self.list_docs()
            ov = ws.doc_sync_overview()
            for d in docs:
                if d.get("evicted"):
                    d["pending_ops"] = 0
                    d["last_synced_at"] = None
                else:
                    d["pending_ops"] = int(ov["pending"].get(d["id"], 0))
                    ls = ov["last_synced"].get(d["id"])
                    d["last_synced_at"] = float(ls) if ls else None
            st = self.public_state()
            cfg = self.get_settings()
            glob = {
                "sync": st.get("sync"),
                "message": st.get("message"),
                "last_sync_at": st.get("last_sync_at"),
                "last_pull_at": st.get("last_pull_at"),
                "pending_ops": st.get("pending_ops"),
                "auto_push": bool(cfg["auto_push"]),
                "push_debounce_sec": cfg["push_debounce_sec"],
                "sync_interval": cfg["sync_interval"],
                "auto_pull": bool(cfg["auto_pull"]),
                "auto_pull_interval_sec": cfg["auto_pull_interval_sec"],
            }
            return {"ok": True, "global": glob, "docs": docs}

    def set_doc_sync_policy(self, doc_id: str, payload: dict) -> dict:
        mode = str(payload.get("mode", "") or "").strip().lower()
        if mode not in self.DOC_SYNC_MODES:
            raise ValueError(f"不支持的同步策略：{mode or '(空)'}")
        policy = {"mode": mode}
        if mode == "debounce":
            v = payload.get("debounce_sec", 60)
            try:
                sec = float(v)
            except (TypeError, ValueError):
                raise ValueError("debounce_sec 需为数字")
            if not (1 <= sec <= 86400):
                raise ValueError("编辑后延迟秒数需在 1~86400 之间")
            policy["debounce_sec"] = sec
        elif mode == "periodic":
            v = payload.get("interval_sec", 300)
            try:
                sec = float(v)
            except (TypeError, ValueError):
                raise ValueError("interval_sec 需为数字")
            if not (1 <= sec <= 86400):
                raise ValueError("定时间隔秒数需在 1~86400 之间")
            policy["interval_sec"] = sec
        with self.lock:
            ws = self._require_ws()
            if not ws.is_evicted(doc_id) and ws.get_block(doc_id) is None:
                raise KeyError("doc not found")
            policies = dict(self.config.get("doc_sync_policies") or {})
            if mode == "inherit":
                policies.pop(doc_id, None)
            else:
                policies[doc_id] = policy
            self.config["doc_sync_policies"] = policies
            try:
                self._save_config()
            except Exception as e:
                raise ValueError(f"保存同步策略失败：{e}")
            self.wake.set()
            return {"ok": True, "doc_id": doc_id,
                    "sync_policy": self._norm_doc_policy(policy),
                    "docs": self.list_docs()}

    def _report_sync_exception(self, e, start_edit_seq=0, action="同步"):
        if isinstance(e, AuthExpiredError):
            self.auth_blocked = True
            self.consecutive_failures += 1
            self._update_status(
                syncing=False, service="ok", auth="expired", sync="auth_required",
                message="网盘登录已失效，请重新输入账号和密码", detail=str(e),
            )
            self.next_sync_at = time.time() + 30
        elif isinstance(e, NetworkError):
            self.consecutive_failures += 1
            auto = self._maybe_autostart_service()
            service = "down" if (self._local_alist() and Path(self.config.get("alist_exe") or "").is_file()) else "offline"
            self._update_status(
                syncing=False, service=service, sync="offline",
                message="当前处于离线状态，改动已保存在本地，联网后会自动同步",
                detail=str(e),
            )
            self.dirty = self.edit_seq != start_edit_seq
            self.next_sync_at = time.time() + (3 if auto else 5)
        elif isinstance(e, QuotaExceededError):
            self._update_status(
                syncing=False, sync="error",
                message="网盘空间不足或配额受限，改动已保存在本地", detail=str(e),
            )
            self.next_sync_at = time.time() + 60
        elif isinstance(e, (IntegrityError, ChainError)):
            self._update_status(
                syncing=False, sync="error",
                message="数据校验失败，已停止本次同步（本地数据未改动）", detail=str(e),
            )
            self.next_sync_at = time.time() + 30
        elif isinstance(e, BackendError):
            self._diagnose_sync_error(str(e))
        else:
            self._update_status(syncing=False, sync="error",
                                message=f"{action}失败：{e}", detail=str(e))
            self.next_sync_at = time.time() + 15

    def _sync_once(self, snapshot: bool = False, manual: bool = None):
        """Manual/auto PUSH: seal + upload local ops/assets (and optional snapshot)."""
        with self.lock:
            if not self.logged_in or self.engine is None:
                return
            if manual is None:
                manual = bool(self.manual_request or self.snapshot_request)
            self._update_status(syncing=True, sync="syncing",
                                message="正在生成快照…" if (snapshot or self.snapshot_request) else "正在推送…")
            do_snapshot = bool(snapshot or self.snapshot_request)
            self.snapshot_request = False
            self.manual_request = False
            start_edit_seq = self.edit_seq
            try:
                snap_name = None
                if do_snapshot:
                    snap_name = self.engine.snapshot()
                    result = {"pushed": True, "snapshot": snap_name}
                else:
                    result = {"pushed": bool(self.engine.push())}
                try:
                    assets_up = self._upload_pending_assets(manual=manual)
                except (AuthExpiredError, NetworkError):
                    raise
                except Exception:
                    assets_up = 0
                result["assets_uploaded"] = assets_up
                pending = self._refresh_pending_locked()
                self.dirty = self.edit_seq != start_edit_seq
                now = time.time()
                self.consecutive_failures = 0
                self.auth_blocked = False
                upd = dict(
                    syncing=False, service="ok", auth="ok", netdisk="ok", sync="ok",
                    message="", detail="", last_sync_at=now, last_result=result,
                    pending_ops=pending,
                )
                if snap_name:
                    upd["snapshot_last"] = snap_name
                self._update_status(**upd)
                iv = float(self.config.get("sync_interval", 30) or 0)
                self.next_sync_at = now + iv if iv > 0 else now + 10 ** 9
            except Exception as e:
                self._report_sync_exception(e, start_edit_seq, action="推送")

    def _rebuild_evicted_locked(self, since_ms=None, until_ms=None) -> dict:
        """Rebuild cloud-only (evicted) documents whose update time is in range.

        since_ms/until_ms None on both sides = rebuild all cloud-only documents.
        """
        ws = self.ws
        if ws is None or self.engine is None:
            raise ValueError("尚未连接网盘，无法重建")
        selected = []
        for e in ws.list_evicted_docs():
            if int(e.get("remote_deleted") or 0):
                continue
            t = int(e.get("updated_ms") or 0)
            if since_ms is not None and t < int(since_ms):
                continue
            if until_ms is not None and t > int(until_ms):
                continue
            selected.append(e["doc_id"])
        if not selected:
            return {"doc_ids": [], "count": 0, "blocks": 0, "missing": [], "details": {}}
        res = self.engine.restore_docs(selected)
        ws.conn.commit()
        self._refresh_pending_locked()
        return res

    def _pull_once(self, since_ms=None, until_ms=None, rebuild_evicted=False):
        """Manual PULL: incremental (snapshot-aware) or time-window based.

        rebuild_evicted=True additionally rebuilds cloud-only (evicted) docs from
        the cloud: for time-window pull only those whose update time falls inside
        the window; for incremental pull all cloud-only docs.
        """
        with self.lock:
            if not self.logged_in or self.engine is None:
                return
            mode_txt = "按时间拉取" if (since_ms is not None or until_ms is not None) else "增量拉取"
            self._update_status(syncing=True, sync="syncing", message=f"正在{mode_txt}…",
                                progress=None)
            start_edit_seq = self.edit_seq
            try:
                if since_ms is None and until_ms is None:
                    result = self.engine.pull()
                else:
                    result = self.engine.pull(since_ms=since_ms, until_ms=until_ms)
                if rebuild_evicted:
                    try:
                        # Pass the window only for time-window mode (incremental ->
                        # rebuild every cloud-only document).
                        result["rebuild"] = self._rebuild_evicted_locked(since_ms, until_ms)
                    except Exception as e:
                        result["rebuild"] = {
                            "error": str(e), "count": 0, "doc_ids": [], "missing": [],
                        }
                now = time.time()
                if self.ws is not None:
                    self.ws._set_state("last_pull_at", str(now))
                    self.ws.conn.commit()
                pending = self._refresh_pending_locked()
                # Optimistic UI may have edits during the pull; also push any local
                # ops created by conflict copies on the next auto cycle.
                if pending > 0 or self.edit_seq != start_edit_seq:
                    self.dirty = True
                    self.last_edit_ts = now
                self.consecutive_failures = 0
                self.auth_blocked = False
                self.netdisk_blocked = False
                self._update_status(
                    syncing=False, service="ok", auth="ok", netdisk="ok", sync="ok",
                    message="", detail="", last_pull_at=now, last_result=result,
                    pending_ops=pending,
                )
                api = float(self.config.get("auto_pull_interval_sec", 300) or 300)
                self.next_pull_at = now + max(10.0, api)
                self.wake.set()
            except Exception as e:
                self._report_sync_exception(e, start_edit_seq, action="拉取")
                api = float(self.config.get("auto_pull_interval_sec", 300) or 300)
                self.next_pull_at = time.time() + max(30.0, api)
            finally:
                self._update_status(progress=None)

    def _diagnose_sync_error(self, detail: str):
        """A sync got an HTTP/storage error: probe to tell offline / auth / netdisk."""
        probe = probe_remote(
            self.config.get("remote_url", ""),
            self.config.get("username", ""),
            self._current_password(),
            timeout=8,
        )
        kind = probe["kind"]
        if kind == "offline":
            service = "down" if (self._local_alist() and Path(self.config.get("alist_exe") or "").is_file()) else "offline"
            self._update_status(syncing=False, service=service, sync="offline",
                                message="当前处于离线状态，改动已保存在本地，联网后会自动同步",
                                detail=detail)
            self.next_sync_at = time.time() + 5
        elif kind == "auth":
            self.auth_blocked = True
            self._update_status(syncing=False, service="ok", auth="expired",
                                sync="auth_required",
                                message="网盘登录已失效，请重新输入账号和密码",
                                detail=detail)
            self.next_sync_at = time.time() + 30
        elif kind == "netdisk":
            self._update_status(syncing=False, service="ok", auth="ok",
                                netdisk="expired", sync="netdisk_expired",
                                message=probe["message"], detail=probe.get("detail") or detail)
            self.next_sync_at = time.time() + 30
        elif kind == "ok":
            self._update_status(syncing=False, service="ok", auth="ok", netdisk="ok",
                                sync="error", message="同步失败", detail=detail)
            self.next_sync_at = time.time() + 15
        else:
            self._update_status(syncing=False, sync="error",
                                message="同步失败", detail=probe.get("detail") or detail)
            self.next_sync_at = time.time() + 15

    def request_push(self):
        if not self.logged_in:
            return False
        self.manual_request = True
        self.next_sync_at = time.time()
        self.wake.set()
        return True

    def request_sync(self):
        """Legacy "sync" = push then a full incremental pull."""
        if not self.logged_in:
            return False
        self.manual_request = True
        self.pull_request = {"since_ms": None, "until_ms": None}
        self.next_sync_at = time.time()
        self.wake.set()
        return True

    def request_snapshot(self):
        if not self.logged_in:
            return False
        self.snapshot_request = True
        self.manual_request = True
        self.next_sync_at = time.time()
        self.wake.set()
        return True

    def request_pull(self, mode="incremental", since_ms=None, until_ms=None,
                     rebuild_evicted=False):
        if not self.logged_in:
            return {"ok": False, "error": "未登录"}
        rebuild_evicted = bool(rebuild_evicted)
        if mode == "time":
            try:
                since_ms = int(since_ms) if since_ms is not None else None
                until_ms = int(until_ms) if until_ms is not None else None
            except (TypeError, ValueError):
                return {"ok": False, "error": "时间格式不正确"}
            if since_ms is None and until_ms is None:
                return {"ok": False, "error": "请选择开始时间或结束时间"}
            if since_ms is not None and until_ms is not None and since_ms > until_ms:
                return {"ok": False, "error": "开始时间不能晚于结束时间"}
            self.pull_request = {"since_ms": since_ms, "until_ms": until_ms,
                                 "rebuild_evicted": rebuild_evicted}
        elif mode == "incremental":
            self.pull_request = {"since_ms": None, "until_ms": None,
                                 "rebuild_evicted": rebuild_evicted}
        else:
            return {"ok": False, "error": "不支持的拉取模式"}
        self.next_sync_at = time.time()
        self.wake.set()
        return {"ok": True, "state": self.public_state()}

    # ---------------- notes API ----------------

    def _require_ws(self):
        if not self.logged_in or self.ws is None:
            raise PermissionError("not logged in")
        return self.ws

    def search(self, params: dict):
        with self.lock:
            ws = self._require_ws()
            return search_workspace(
                ws,
                q=params.get("q", ""),
                mode=params.get("mode", "fts"),
                since_ms=params.get("since_ms"),
                until_ms=params.get("until_ms"),
                doc_id=params.get("doc_id"),
                types=params.get("types"),
                include_conflict=bool(params.get("include_conflict", False)),
                sort=params.get("sort", "relevance"),
                limit=params.get("limit", 30),
                offset=params.get("offset", 0),
            )

    def list_conflicts(self):
        with self.lock:
            ws = self._require_ws()
            rows = ws.conn.execute(
                "SELECT * FROM blocks WHERE deleted=0 ORDER BY doc_id, order_key, id"
            ).fetchall()
            out = []
            for r in rows:
                b = row_to_block(r)
                original_id = b["props"].get("conflict_copy_of")
                if not original_id:
                    continue
                orow = ws.conn.execute(
                    "SELECT * FROM blocks WHERE id=?", (original_id,)
                ).fetchone()
                orig = row_to_block(orow) if orow else None
                doc = ws.get_block(b["doc_id"])
                hist_rows = ws.conn.execute(
                    "SELECT * FROM block_history WHERE block_id=? ORDER BY id DESC LIMIT 10",
                    (original_id,),
                ).fetchall()
                hist = []
                for h in hist_rows:
                    try:
                        hc = json.loads(h["content"] or "{}")
                    except Exception:
                        hc = {}
                    hist.append({
                        "hlc": h["hlc"],
                        "text": hc.get("text", "") if isinstance(hc, dict) else "",
                        "reason": h["reason"],
                        "saved_at": h["saved_at"],
                    })
                out.append({
                    "copy_id": b["id"],
                    "original_id": original_id,
                    "doc_id": b["doc_id"],
                    "doc_title": (doc or {}).get("content", {}).get("title", "") if doc else "",
                    "copy_text": b["content"].get("text", ""),
                    "copy_content": b["content"],
                    "original_text": (orig or {}).get("content", {}).get("text", ""),
                    "original_deleted": bool(orig["deleted"]) if orig else True,
                    "original_hlc": orow["hlc"] if orow else None,
                    "copy_hlc": b["props"].get("conflict_copy_hlc", ""),
                    "history": hist,
                })
            return out

    def resolve_conflict(self, copy_id: str, action: str, merged_text: str = None):
        with self.lock:
            ws = self._require_ws()
            res = ws.resolve_conflict(copy_id, action, merged_text)
            self._mark_edit()
            res["ok"] = True
            res["conflicts"] = self.list_conflicts()
            res["state"] = self.public_state()
            return res

    def list_docs(self):
        with self.lock:
            ws = self._require_ws()
            times = ws.doc_updated_ms()
            created = ws.doc_created_ms()
            policies = self.config.get("doc_sync_policies") or {}
            nb_map = ws.doc_notebook_map()
            out = []
            for d in ws.list_docs():
                out.append({"id": d["id"], "title": d["content"].get("title", "未命名笔记"),
                            "order_key": d["order_key"], "evicted": False,
                            "updated_ms": times.get(d["id"], 0),
                            "created_ms": created.get(d["id"], 0),
                            "notebook_ids": nb_map.get(d["id"], []),
                            "sync_policy": self._norm_doc_policy(policies.get(d["id"]))})
            for c in ws.list_cloud_only_docs():
                out.append({
                    "id": c["id"],
                    "title": c["title"] or "未命名笔记",
                    "order_key": c["order_key"] or "",
                    "evicted": True,
                    "remote_deleted": bool(c.get("remote_deleted")),
                    "bytes_freed": int(c.get("bytes_freed") or 0),
                    "evicted_at": c.get("evicted_at") or "",
                    "updated_ms": int(c.get("updated_ms") or 0),
                    "created_ms": int(c.get("created_ms") or c.get("updated_ms") or 0),
                    "notebook_ids": nb_map.get(c["id"], []),
                    "sync_policy": self._norm_doc_policy(policies.get(c["id"])),
                })
            out.sort(key=lambda d: (d.get("order_key") or "", d["id"]))
            return out

    # ---------------- notebooks (local document folders) ----------------

    def list_notebooks(self):
        with self.lock:
            ws = self._require_ws()
            nbs = ws.list_notebooks()
            docs = self.list_docs()
            by_nb = {}
            default_ids = []
            for d in docs:
                memberships = d.get("notebook_ids") or []
                if not memberships:
                    default_ids.append(d["id"])
                for nid in memberships:
                    by_nb.setdefault(nid, []).append(d["id"])
            out = []
            for nb in nbs:
                if nb["id"] == DEFAULT_NOTEBOOK_ID:
                    ids = default_ids
                else:
                    ids = by_nb.get(nb["id"], [])
                out.append({
                    "id": nb["id"],
                    "name": nb["name"],
                    "order_key": nb.get("order_key") or "",
                    "created_at": nb.get("created_at") or "",
                    "doc_ids": ids,
                })
            return {"ok": True, "notebooks": out}

    def create_notebook(self, name: str):
        with self.lock:
            ws = self._require_ws()
            nb = ws.create_notebook(name)
            self._mark_edit()
            return {"ok": True, "notebook": nb, "notebooks": self.list_notebooks()["notebooks"]}

    def rename_notebook(self, notebook_id: str, name: str):
        with self.lock:
            ws = self._require_ws()
            nb = ws.rename_notebook(notebook_id, name)
            self._mark_edit()
            return {"ok": True, "notebook": nb, "notebooks": self.list_notebooks()["notebooks"]}

    def delete_notebook(self, notebook_id: str):
        with self.lock:
            ws = self._require_ws()
            ws.delete_notebook(notebook_id)
            self._mark_edit()
            return {"ok": True, "notebooks": self.list_notebooks()["notebooks"],
                    "docs": self.list_docs()}

    def set_doc_notebooks(self, doc_id: str, notebook_ids):
        with self.lock:
            ws = self._require_ws()
            ws.set_doc_notebooks(doc_id, notebook_ids)
            self._mark_edit()
            return {"ok": True, "notebooks": self.list_notebooks()["notebooks"],
                    "docs": self.list_docs()}

    def set_doc_notebook(self, doc_id: str, notebook_id: str):
        nid = str(notebook_id or "").strip()
        return self.set_doc_notebooks(doc_id, [] if (not nid or nid == DEFAULT_NOTEBOOK_ID) else [nid])

    def create_doc(self, title: str):
        with self.lock:
            ws = self._require_ws()
            doc_id = ws.create_doc((title or "").strip() or "未命名笔记")
            doc = ws.get_block(doc_id)
            self._mark_edit()
            return {"id": doc["id"], "title": doc["content"].get("title", ""),
                    "order_key": doc["order_key"]}

    def rename_doc(self, doc_id: str, title: str):
        with self.lock:
            ws = self._require_ws()
            if ws.is_evicted(doc_id):
                raise DocEvictedError("文档仅保存在云端，请先从云端恢复")
            ws.rename_doc(doc_id, title)
            self._mark_edit()
            return {"id": doc_id, "title": title}

    def get_doc(self, doc_id: str):
        with self.lock:
            ws = self._require_ws()
            if ws.is_evicted(doc_id):
                raise DocEvictedError("文档仅保存在云端，需要先从云端恢复")
            doc = ws.get_block(doc_id)
            if not doc or doc["deleted"]:
                raise KeyError("doc not found")
            blocks = []
            for b in ws.list_blocks(doc_id):
                blocks.append({
                    "id": b["id"], "type": b["type"],
                    "content": b["content"], "props": b["props"],
                    "parent_id": b["parent_id"], "order_key": b["order_key"],
                })
            return {"doc": {"id": doc["id"], "title": doc["content"].get("title", "")},
                    "blocks": blocks}

    def evict_doc(self, doc_id: str):
        """Local-only delete: release this device's copy, keep the cloud copy."""
        with self.lock:
            ws = self._require_ws()
            if ws.is_evicted(doc_id):
                raise ValueError("文档已是仅云端状态")
            doc = ws.get_block(doc_id)
            if not doc or doc["deleted"] or doc["type"] != "doc":
                raise KeyError("doc not found")
            if ws.pending_ops_for_doc(doc_id) > 0 and self.engine is not None:
                try:
                    self.engine.push()
                except Exception:
                    pass
            if ws.pending_ops_for_doc(doc_id) > 0:
                raise ValueError("该文档有尚未推送的本地改动，请联网完成推送后再释放本地空间")
            freed = ws.evict_doc(doc_id)
            self._refresh_pending_locked()
            return {"ok": True, "doc_id": doc_id, "bytes_freed": freed,
                    "docs": self.list_docs()}

    def restore_doc(self, doc_id: str):
        """Re-fetch a cloud-only (released or never downloaded) document from the cloud."""
        with self.lock:
            ws = self._require_ws()
            if not ws.is_evicted(doc_id) and ws.is_local_doc(doc_id):
                return {"ok": True, "doc_id": doc_id, "already_local": True,
                        "docs": self.list_docs()}
            if not ws.is_evicted(doc_id) and not ws.catalog_has_doc(doc_id):
                raise KeyError("doc not found")
            if self.engine is None:
                raise ValueError("尚未连接网盘，无法从云端恢复")
            try:
                res = self.engine.restore_doc(doc_id)
                ws.conn.commit()
                self._refresh_pending_locked()
                return {"ok": True, **res, "docs": self.list_docs()}
            finally:
                self._update_status(progress=None)

    def rebuild_docs(self, payload: dict):
        """Standalone rebuild of cloud-only (evicted) docs from the cloud snapshot+logs.

        Does not pull new remote changes for local docs; only restores the
        selected evicted documents. Selection by explicit doc_ids or by the
        document's updated_ms (last update / release time) range.
        """
        since_ms = payload.get("since_ms")
        until_ms = payload.get("until_ms")
        doc_ids = payload.get("doc_ids")
        try:
            since_ms = int(since_ms) if since_ms is not None else None
            until_ms = int(until_ms) if until_ms is not None else None
        except (TypeError, ValueError):
            raise ValueError("时间参数需为毫秒时间戳")
        if since_ms is not None and until_ms is not None and since_ms > until_ms:
            raise ValueError("开始时间不能晚于结束时间")
        if doc_ids is not None and not isinstance(doc_ids, list):
            raise ValueError("doc_ids 必须为数组")
        with self.lock:
            ws = self._require_ws()
            if self.engine is None:
                raise ValueError("尚未连接网盘，无法重建")
            evicted = ws.list_evicted_docs()
            if doc_ids is not None:
                wanted = {str(x) for x in doc_ids}
                cands = [e for e in evicted if e["doc_id"] in wanted]
            else:
                cands = []
                for e in evicted:
                    t = int(e.get("updated_ms") or 0)
                    if since_ms is not None and t < since_ms:
                        continue
                    if until_ms is not None and t > until_ms:
                        continue
                    cands.append(e)
            selected = []
            failed = []
            for e in cands:
                if int(e.get("remote_deleted") or 0):
                    failed.append({"doc_id": e["doc_id"],
                                   "error": "云端已删除，无法恢复内容"})
                    continue
                selected.append(e["doc_id"])
            if not selected:
                return {"ok": True, "doc_ids": [], "count": 0, "blocks": 0,
                        "missing": [], "details": {}, "failed": failed,
                        "docs": self.list_docs()}
            try:
                res = self.engine.restore_docs(selected)
                ws.conn.commit()
                self._refresh_pending_locked()
            finally:
                self._update_status(progress=None)
            return {"ok": True, **res, "failed": failed, "docs": self.list_docs()}

    def batch_delete(self, payload: dict):
        """Batch delete/release documents selected by explicit ids or update-time range.

        mode="evict": local-only delete (cloud copy kept, restorable).
        mode="delete": permanent delete (tombstones synced to cloud/other devices).
        """
        mode = str(payload.get("mode") or "").strip()
        if mode not in ("evict", "delete"):
            raise ValueError("不支持的批量操作方式")
        since_ms = payload.get("since_ms")
        until_ms = payload.get("until_ms")
        doc_ids = payload.get("doc_ids")
        try:
            since_ms = int(since_ms) if since_ms is not None else None
            until_ms = int(until_ms) if until_ms is not None else None
        except (TypeError, ValueError):
            raise ValueError("时间参数需为毫秒时间戳")
        if since_ms is not None and until_ms is not None and since_ms > until_ms:
            raise ValueError("开始时间不能晚于结束时间")
        if doc_ids is not None and not isinstance(doc_ids, list):
            raise ValueError("doc_ids 必须为数组")
        with self.lock:
            ws = self._require_ws()
            local = ws.list_docs()
            times = ws.doc_updated_ms()
            selected = []
            if doc_ids is not None:
                wanted = {str(x) for x in doc_ids}
                selected = [d["id"] for d in local if d["id"] in wanted]
            else:
                for d in local:
                    t = int(times.get(d["id"], 0) or 0)
                    if since_ms is not None and t < since_ms:
                        continue
                    if until_ms is not None and t > until_ms:
                        continue
                    selected.append(d["id"])
            done = []
            failed = []
            bytes_freed = 0
            if selected and mode == "evict":
                if self.engine is not None and any(
                    ws.pending_ops_for_doc(did) > 0 for did in selected
                ):
                    try:
                        self.engine.push()
                    except Exception:
                        pass
                for did in selected:
                    if ws.pending_ops_for_doc(did) > 0:
                        failed.append({"doc_id": did, "error": "有尚未推送的本地改动，未能释放"})
                        continue
                    try:
                        bytes_freed += ws.evict_doc(did)
                        done.append(did)
                    except Exception as e:
                        failed.append({"doc_id": did, "error": str(e)})
                self._refresh_pending_locked()
            elif selected and mode == "delete":
                for did in selected:
                    try:
                        ws.delete_doc(did)
                        done.append(did)
                    except Exception as e:
                        failed.append({"doc_id": did, "error": str(e)})
                if done:
                    self._mark_edit()
            return {
                "ok": True,
                "mode": mode,
                "count": len(done),
                "doc_ids": done,
                "bytes_freed": bytes_freed,
                "failed": failed,
                "docs": self.list_docs(),
            }

    def add_block(self, doc_id: str, text: str = "", after_id: str = None,
                  type: str = "paragraph"):
        with self.lock:
            ws = self._require_ws()
            if ws.is_evicted(doc_id):
                raise DocEvictedError("文档仅保存在云端，请先从云端恢复")
            bid = ws.add_block(doc_id, text or "", type=type or "paragraph", after_id=after_id)
            if (type or "paragraph") == "table":
                ws.update_block(bid, content=default_table_content())
            self._mark_edit()
            b = ws.get_block(bid)
            return {"id": b["id"], "type": b["type"], "content": b["content"],
                    "props": b["props"], "parent_id": b["parent_id"],
                    "order_key": b["order_key"]}

    def update_block(self, block_id: str, text: str = None, content: dict = None,
                     props: dict = None, type: str = None):
        with self.lock:
            ws = self._require_ws()
            if content is not None:
                c = dict(content)
                if c.get("table") is not None:
                    c = normalize_table_content(c)
                if c.get("html") is not None:
                    c["html"] = sanitize_html(str(c.get("html") or ""))
                if not c.get("text"):
                    c["text"] = content_to_text(c)
                content = c
            b = ws.update_block(block_id, text=text, content=content, props=props, type=type)
            self._mark_edit()
            return {"id": b["id"], "type": b["type"], "content": b["content"], "props": b["props"]}

    def delete_block(self, block_id: str):
        with self.lock:
            ws = self._require_ws()
            ws.delete_block(block_id)
            self._mark_edit()
            return {"ok": True}


# ----------------------------------------------------------------------------
# Flask app
# ----------------------------------------------------------------------------

def create_app(state: AppState, static_dir=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    if static_dir:
        static_dir = Path(static_dir)
    elif getattr(sys, "frozen", False):
        static_dir = BASE_DIR / "notespan" / "static"
    else:
        static_dir = Path(__file__).resolve().parent / "static"

    def err(message, code=400, errcode="error"):
        return jsonify({"ok": False, "error": message, "code": errcode}), code

    def body():
        return request.get_json(silent=True) or {}

    @app.get("/")
    def index():
        return send_from_directory(static_dir, "index.html")

    @app.get("/static/<path:filename>")
    def static_files(filename):
        return send_from_directory(static_dir, filename)

    @app.get("/api/state")
    def api_state():
        return jsonify(state.public_state())

    @app.get("/api/setup/status")
    def api_setup_status():
        return jsonify(state.setup_status())

    @app.post("/api/setup/start")
    def api_setup_start():
        try:
            res = state.start_setup(body())
        except Exception as e:
            return err(f"启动初始化失败：{e}", 500)
        if not res.get("ok"):
            return err(res.get("error", "启动初始化失败"), 400)
        return jsonify(res)

    @app.post("/api/setup/scope")
    def api_setup_scope():
        res = state.submit_setup_scope(body())
        if not res.get("ok"):
            return err(res.get("error", "选择同步范围失败"), 400)
        return jsonify(res)

    @app.post("/api/setup/workspace")
    def api_setup_workspace():
        res = state.submit_setup_workspace(body())
        if not res.get("ok"):
            return err(res.get("error", "选择工作区失败"), 400)
        return jsonify(res)

    @app.post("/api/login")
    def api_login():
        try:
            return jsonify(state.login(body()))
        except Exception as e:
            return err(f"登录失败：{e}", 500)

    @app.get("/api/settings")
    def api_get_settings():
        return jsonify({"ok": True, "settings": state.get_settings()})

    @app.post("/api/settings")
    def api_update_settings():
        try:
            res = state.update_settings(body())
        except Exception as e:
            return err(f"保存设置失败：{e}", 500)
        if not res.get("ok"):
            return err(res.get("error", "保存设置失败"), 400)
        return jsonify(res)

    @app.post("/api/logout")
    def api_logout():
        try:
            return jsonify(state.logout())
        except Exception as e:
            return err(f"退出登录失败：{e}", 500)

    @app.post("/api/push")
    def api_push():
        if not state.request_push():
            return err("未登录", 401, "auth")
        return jsonify({"ok": True, "state": state.public_state()})

    @app.post("/api/pull")
    def api_pull():
        data = body()
        res = state.request_pull(data.get("mode", "incremental"),
                                 data.get("since_ms"), data.get("until_ms"),
                                 data.get("rebuild_evicted", False))
        if not res.get("ok"):
            code = 401 if res.get("error") == "未登录" else 400
            return err(res.get("error", "拉取失败"), code)
        return jsonify(res)

    @app.post("/api/sync")
    def api_sync():
        if not state.request_sync():
            return err("未登录", 401, "auth")
        return jsonify({"ok": True, "state": state.public_state()})

    @app.post("/api/snapshot")
    def api_snapshot():
        if not state.request_snapshot():
            return err("未登录", 401, "auth")
        return jsonify({"ok": True, "state": state.public_state()})

    @app.post("/api/start-service")
    def api_start_service():
        try:
            return jsonify(state.start_service())
        except Exception as e:
            return err(f"启动服务失败：{e}", 500)

    @app.get("/api/baidu/auth-url")
    def api_baidu_auth_url():
        return jsonify({"ok": True, "url": BAIDU_AUTH_URL})

    @app.post("/api/baidu/start-auth")
    def api_baidu_start_auth():
        try:
            return jsonify(state.start_baidu_auth())
        except Exception as e:
            return err(f"发起百度授权失败：{e}", 500)

    @app.get("/api/baidu/reauth-status")
    def api_baidu_reauth_status():
        return jsonify({"ok": True, "reauth": state.get_reauth_status()})

    @app.post("/api/baidu/logout")
    def api_baidu_logout():
        try:
            return jsonify(state.logout_baidu())
        except Exception as e:
            return err(f"退出百度账号失败：{e}", 500)

    @app.post("/api/baidu/exchange")
    def api_baidu_exchange():
        data = body()
        try:
            return jsonify(state.exchange_baidu_code(data.get("callback_text", "")))
        except Exception as e:
            return err(f"更新百度授权失败：{e}", 500)

    @app.get("/api/search")
    def api_search():
        try:
            mode = request.args.get("mode", "fts")
            q = request.args.get("q", "")
            types_arg = request.args.get("types", "")
            types = [t.strip() for t in types_arg.split(",") if t.strip()] or None
            include = request.args.get("include_conflict", "0").lower() in ("1", "true", "yes")
            def opt_int(name):
                v = request.args.get(name)
                if v is None or v == "":
                    return None
                return int(v)
            try:
                since_ms = opt_int("since_ms")
                until_ms = opt_int("until_ms")
                limit = int(request.args.get("limit", "30"))
                offset = int(request.args.get("offset", "0"))
            except (TypeError, ValueError):
                return err("since_ms/until_ms/limit/offset 需为整数", 400)
            res = state.search({
                "q": q, "mode": mode, "since_ms": since_ms, "until_ms": until_ms,
                "doc_id": request.args.get("doc_id") or None, "types": types,
                "include_conflict": include, "sort": request.args.get("sort", "relevance"),
                "limit": limit, "offset": offset,
            })
            return jsonify({"ok": True, **res})
        except PermissionError:
            return err("未登录", 401, "auth")
        except SearchError as e:
            return err(str(e), 400)

    @app.get("/api/conflicts")
    def api_conflicts():
        try:
            return jsonify({"ok": True, "conflicts": state.list_conflicts()})
        except PermissionError:
            return err("未登录", 401, "auth")

    @app.post("/api/conflicts/<copy_id>/resolve")
    def api_resolve_conflict(copy_id):
        data = body()
        action = data.get("action", "")
        merged_text = data.get("merged_text")
        try:
            res = state.resolve_conflict(copy_id, action, merged_text)
            return jsonify(res)
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("冲突副本或原块不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.get("/api/docs")
    def api_docs():
        try:
            return jsonify({"ok": True, "docs": state.list_docs()})
        except PermissionError:
            return err("未登录", 401, "auth")

    @app.post("/api/docs")
    def api_create_doc():
        try:
            doc = state.create_doc(body().get("title", ""))
            return jsonify({"ok": True, "doc": doc})
        except PermissionError:
            return err("未登录", 401, "auth")

    @app.get("/api/docs/<doc_id>")
    def api_get_doc(doc_id):
        try:
            return jsonify({"ok": True, **state.get_doc(doc_id)})
        except PermissionError:
            return err("未登录", 401, "auth")
        except DocEvictedError as e:
            return err(str(e), 409, "evicted")
        except KeyError:
            return err("文档不存在", 404, "not_found")

    @app.get("/api/elements/graph")
    def api_elements_graph():
        try:
            return jsonify(state.elements_graph_info(request.args.get("notebook_id") or None))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/elements/generate")
    def api_elements_generate():
        try:
            return jsonify(state.generate_elements_graph(body().get("notebook_id") or None))
        except PermissionError:
            return err("未登录", 401, "auth")
        except llm.LlmError as e:
            return err(f"调用模型 API 失败：{e}", 502, "llm")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.get("/api/notebooks")
    def api_notebooks():
        try:
            return jsonify(state.list_notebooks())
        except PermissionError:
            return err("未登录", 401, "auth")

    @app.post("/api/notebooks")
    def api_create_notebook():
        try:
            return jsonify(state.create_notebook(body().get("name", "")))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.patch("/api/notebooks/<notebook_id>")
    def api_rename_notebook(notebook_id):
        try:
            return jsonify(state.rename_notebook(notebook_id, body().get("name", "")))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("文档夹不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.delete("/api/notebooks/<notebook_id>")
    def api_delete_notebook(notebook_id):
        try:
            return jsonify(state.delete_notebook(notebook_id))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("文档夹不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/<doc_id>/notebook")
    def api_set_doc_notebook(doc_id):
        data = body()
        try:
            if "notebook_ids" in data:
                ids = data.get("notebook_ids") or []
                if not isinstance(ids, list):
                    raise ValueError("notebook_ids 必须为数组")
                return jsonify(state.set_doc_notebooks(doc_id, ids))
            return jsonify(state.set_doc_notebook(doc_id, data.get("notebook_id", "")))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("文档或文档夹不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/llm/test")
    def api_llm_test():
        try:
            return jsonify(state.test_llm())
        except PermissionError:
            return err("未登录", 401, "auth")
        except llm.LlmError as e:
            return err(f"调用模型 API 失败：{e}", 502, "llm")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    def _pm_json(fn, *args):
        try:
            return jsonify(fn(*args))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError as e:
            return err(str(e) or "不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.get("/api/pm/projects")
    def api_pm_projects():
        return _pm_json(state.pm_list_projects)

    @app.post("/api/pm/projects")
    def api_pm_create_project():
        return _pm_json(state.pm_create_project, body())

    @app.get("/api/pm/projects/<project_id>")
    def api_pm_project_detail(project_id):
        return _pm_json(state.pm_project_detail, project_id)

    @app.patch("/api/pm/projects/<project_id>")
    def api_pm_update_project(project_id):
        return _pm_json(state.pm_update_project, project_id, body())

    @app.delete("/api/pm/projects/<project_id>")
    def api_pm_delete_project(project_id):
        return _pm_json(state.pm_delete_project, project_id)

    @app.post("/api/pm/projects/<project_id>/milestones")
    def api_pm_create_milestone(project_id):
        return _pm_json(state.pm_create_milestone, project_id, body())

    @app.patch("/api/pm/milestones/<milestone_id>")
    def api_pm_update_milestone(milestone_id):
        return _pm_json(state.pm_update_milestone, milestone_id, body())

    @app.delete("/api/pm/milestones/<milestone_id>")
    def api_pm_delete_milestone(milestone_id):
        return _pm_json(state.pm_delete_milestone, milestone_id)

    @app.post("/api/pm/milestones/<milestone_id>/docs")
    def api_pm_milestone_docs(milestone_id):
        return _pm_json(state.pm_set_milestone_docs, milestone_id, body())

    @app.post("/api/pm/projects/<project_id>/checkins")
    def api_pm_checkin(project_id):
        return _pm_json(state.pm_checkin, project_id, body())

    @app.delete("/api/pm/checkins/<checkin_id>")
    def api_pm_delete_checkin(checkin_id):
        return _pm_json(state.pm_delete_checkin, checkin_id)

    @app.get("/api/meta/tables")
    def api_meta_tables():
        return _pm_json(state.meta_tables)

    @app.post("/api/sql/query")
    def api_sql_query():
        data = body()
        try:
            return jsonify(state.sql_query(data.get("sql", "")))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)
        except Exception as e:
            return err(f"SQL 执行失败：{e}", 400)

    @app.get("/api/sql/schema")
    def api_sql_schema():
        return _pm_json(state.sql_schema)

    @app.get("/api/organize")
    def api_organize():
        try:
            return jsonify(state.organize(request.args.get("doc_id") or None))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.get("/api/sync/overview")
    def api_sync_overview():
        try:
            return jsonify(state.sync_overview())
        except PermissionError:
            return err("未登录", 401, "auth")

    @app.post("/api/docs/<doc_id>/sync-policy")
    def api_set_doc_sync_policy(doc_id):
        try:
            return jsonify(state.set_doc_sync_policy(doc_id, body()))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("文档不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/<doc_id>/evict")
    def api_evict_doc(doc_id):
        try:
            return jsonify(state.evict_doc(doc_id))
        except PermissionError:
            return err("未登录", 401, "auth")
        except KeyError:
            return err("文档不存在", 404, "not_found")
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/<doc_id>/restore")
    def api_restore_doc(doc_id):
        try:
            return jsonify(state.restore_doc(doc_id))
        except PermissionError:
            return err("未登录", 401, "auth")
        except DocEvictedError as e:
            return err(str(e), 409, "evicted")
        except (KeyError, FileNotFoundError):
            return err("云端找不到该文档", 404, "not_found")
        except NetworkError as e:
            return err(f"当前离线，无法从云端恢复：{e}", 503, "offline")
        except AuthExpiredError as e:
            return err(f"网盘登录已失效，请重新登录后再恢复：{e}", 401, "auth")
        except IntegrityError as e:
            return err(f"云端数据校验失败，无法恢复：{e}", 422, "integrity")
        except BackendError as e:
            return err(f"从云端恢复失败：{e}", 502)
        except (ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/rebuild")
    def api_rebuild_docs():
        try:
            return jsonify(state.rebuild_docs(body()))
        except PermissionError:
            return err("未登录", 401, "auth")
        except NetworkError as e:
            return err(f"当前离线，无法从云端重建：{e}", 503, "offline")
        except AuthExpiredError as e:
            return err(f"网盘登录已失效，请重新登录后再重建：{e}", 401, "auth")
        except IntegrityError as e:
            return err(f"云端数据校验失败，无法重建：{e}", 422, "integrity")
        except BackendError as e:
            return err(f"从云端重建失败：{e}", 502)
        except (KeyError, ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/batch-delete")
    def api_batch_delete_docs():
        try:
            return jsonify(state.batch_delete(body()))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (KeyError, ValueError, TypeError) as e:
            return err(str(e), 400)

    @app.patch("/api/docs/<doc_id>")
    def api_rename_doc(doc_id):
        try:
            title = body().get("title", "")
            return jsonify({"ok": True, "doc": state.rename_doc(doc_id, title)})
        except PermissionError:
            return err("未登录", 401, "auth")
        except DocEvictedError as e:
            return err(str(e), 409, "evicted")
        except (KeyError, ValueError) as e:
            return err(str(e), 400)

    @app.post("/api/docs/<doc_id>/blocks")
    def api_add_block(doc_id):
        data = body()
        try:
            b = state.add_block(doc_id, data.get("text", ""), data.get("after_id"),
                                data.get("type", "paragraph"))
            return jsonify({"ok": True, "block": b})
        except PermissionError:
            return err("未登录", 401, "auth")
        except DocEvictedError as e:
            return err(str(e), 409, "evicted")
        except (KeyError, ValueError) as e:
            return err(str(e), 400)

    @app.patch("/api/blocks/<block_id>")
    def api_update_block(block_id):
        data = body()
        try:
            b = state.update_block(block_id, text=data.get("text"),
                                   content=data.get("content"),
                                   props=data.get("props"), type=data.get("type"))
            return jsonify({"ok": True, "block": b})
        except PermissionError:
            return err("未登录", 401, "auth")
        except (KeyError, ValueError) as e:
            return err(str(e), 400)

    @app.post("/api/assets/upload")
    def api_asset_upload():
        f = request.files.get("file")
        if f is None:
            return err("缺少上传文件（字段名 file）", 400)
        try:
            data = f.read()
            name = f.filename or "file"
            mime = f.mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"
            res = state.upload_asset(name, data, mime)
            return jsonify({"ok": True, "asset": res})
        except PermissionError:
            return err("未登录", 401, "auth")
        except ValueError as e:
            return err(str(e), 400)
        except Exception as e:
            return err(f"上传素材失败：{e}", 500)

    @app.get("/api/assets/<asset_hash>/raw")
    def api_asset_raw(asset_hash):
        name = request.args.get("name")
        mime = request.args.get("mime")
        try:
            data, real_name, real_mime = state.get_asset_bytes(asset_hash, name, mime)
            return send_file(
                io.BytesIO(data), mimetype=real_mime, download_name=real_name,
                as_attachment=(request.args.get("download") == "1"),
            )
        except PermissionError:
            return err("未登录", 401, "auth")
        except FileNotFoundError as e:
            return err(str(e) or "素材不存在", 404, "not_found")
        except IntegrityError as e:
            return err(str(e), 422, "integrity")
        except NetworkError as e:
            return err(f"从网盘拉取素材失败（离线）：{e}", 503, "offline")
        except BackendError as e:
            return err(f"从网盘拉取素材失败：{e}", 502)

    @app.delete("/api/blocks/<block_id>")
    def api_delete_block(block_id):
        try:
            return jsonify(state.delete_block(block_id))
        except PermissionError:
            return err("未登录", 401, "auth")
        except (KeyError, ValueError) as e:
            return err(str(e), 400)

    return app


def _free_port(start: int) -> int:
    for port in range(start, start + 30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError("no free port")


def _open_window(url: str):
    edge_paths = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for exe in edge_paths:
        if Path(exe).is_file():
            try:
                subprocess.Popen([exe, f"--app={url}", "--window-size=1280,860"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    webbrowser.open(url)


def _setup_frozen_stdio():
    """Windowed PyInstaller builds have no console streams; log to a file."""
    if not getattr(sys, "frozen", False):
        return
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        log_path = APP_ROOT / "logs" / "notes-pan.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = open(log_path, "a", encoding="utf-8", buffering=1)
    except Exception:
        return
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def main(argv=None):
    _setup_frozen_stdio()
    parser = argparse.ArgumentParser(prog="notespan-app")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default=str(APP_ROOT / "app-data"))
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-worker", action="store_true")
    args = parser.parse_args(argv)

    state = AppState(args.data_dir, start_worker=not args.no_worker)
    state.boot()
    if not args.no_worker:
        state.start_worker()
    app = create_app(state)
    port = _free_port(args.port)
    url = f"http://127.0.0.1:{port}/"
    print(f"notes-pan 主程序已启动：{url}")
    print(f"数据目录：{state.data_dir}")
    if not args.no_browser:
        threading.Timer(0.8, lambda: _open_window(url)).start()
    app.run(host="127.0.0.1", port=port, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()
