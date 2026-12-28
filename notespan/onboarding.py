"""First-run setup helpers for an independent notes-pan client.

A client is self-contained: it runs its own local AList sidecar, links its own
Baidu Netdisk authorization, joins the existing encrypted workspace stored in
that netdisk, and pulls all cloud data directly from Baidu Netdisk.  The cloud
netdisk is the shared medium between devices -- no LAN peer is required.
"""
from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

ALIST_VERSION = "v3.70.0"
ALIST_WIN64_URL = (
    "https://github.com/AlistGo/alist/releases/download/"
    f"{ALIST_VERSION}/alist-windows-amd64.zip"
)
ALIST_URL_ENV = "NOTESPAN_ALIST_URL"
CREATE_NO_WINDOW = 0x08000000

SETUP_STEPS = [
    {
        "id": "env",
        "title": "检查运行环境",
        "detail": "Windows / 目录写入权限 / 浏览器 / 本地端口",
    },
    {
        "id": "deps",
        "title": "准备依赖组件",
        "detail": "AList 网盘服务程序（已内置则跳过下载）",
    },
    {
        "id": "alist",
        "title": "初始化本地网盘服务",
        "detail": "创建数据目录、设置管理员密码并启动 AList",
    },
    {
        "id": "baidu",
        "title": "关联百度网盘",
        "detail": "打开百度授权页登录，自动创建/更新 BaiduNetdisk 存储",
    },
    {
        "id": "workspace",
        "title": "初始化工作区并同步",
        "detail": "加入云端工作区并拉取全部文档与元数据",
    },
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


class SetupError(RuntimeError):
    """A setup step failed with a user-readable message."""


def initial_steps() -> list[dict]:
    return [dict(s, status="pending", message="", log="") for s in SETUP_STEPS]


def _find_edge_exe() -> str:
    for p in (
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ):
        if Path(p).is_file():
            return p
    return ""


def _port_bindable(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((host, port))
            return True
    except OSError:
        return False


def check_environment(app_root: Path, data_dir: Path, ping_fn=None) -> list[dict]:
    """Return a list of {key, name, ok, detail} checks for the first-run step."""
    checks: list[dict] = []

    is_win = os.name == "nt"
    checks.append({
        "key": "os",
        "name": "操作系统",
        "ok": is_win,
        "detail": (
            f"Windows {platform.release()} ({platform.machine()})" if is_win
            else f"当前系统不是 Windows：{platform.platform()}"
        ),
    })

    ok, detail = True, ""
    try:
        app_root.mkdir(parents=True, exist_ok=True)
        probe = app_root / f".notespan-write-test-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        detail = f"程序目录可写：{app_root}"
    except Exception as e:
        ok, detail = False, f"程序目录不可写：{app_root}（{e}）"
    checks.append({"key": "write", "name": "目录写入权限", "ok": ok, "detail": detail})

    edge = _find_edge_exe()
    checks.append({
        "key": "browser",
        "name": "界面浏览器",
        "ok": True,
        "detail": f"已检测到 Edge：{edge}" if edge else "未检测到 Edge，将使用系统默认浏览器",
    })

    alist_up = False
    if ping_fn is not None:
        try:
            alist_up = bool(ping_fn("http://127.0.0.1:5244"))
        except Exception:
            alist_up = False
    if alist_up:
        checks.append({
            "key": "port",
            "name": "本地网盘服务端口（5244）",
            "ok": True,
            "detail": "检测到本机已有 AList 在 5244 端口运行，将直接复用",
        })
    else:
        free = _port_bindable(5244)
        checks.append({
            "key": "port",
            "name": "本地网盘服务端口（5244）",
            "ok": free,
            "detail": "端口 5244 可用" if free else "端口 5244 被其他程序占用，请先关闭占用程序",
        })

    return checks


def ensure_alist_binary(app_root: Path, url: str | None = None, progress=None) -> tuple[Path, str]:
    """Ensure ``tools/alist/alist.exe`` exists, downloading the official zip if needed.

    Returns (path, message).  ``progress`` is called as progress(done_bytes, total_bytes).
    """
    dest = app_root / "tools" / "alist" / "alist.exe"
    if dest.is_file() and dest.stat().st_size > 0:
        return dest, f"AList 已内置（{dest.stat().st_size / 1048576:.1f} MB），无需下载"

    url = url or os.environ.get(ALIST_URL_ENV) or ALIST_WIN64_URL
    download_dir = app_root / "tools" / "alist-download"
    download_dir.mkdir(parents=True, exist_ok=True)
    part = download_dir / "alist-windows-amd64.zip.part"

    try:
        req = urllib.request.Request(url, headers={"User-Agent": "notes-pan-setup/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            last_report = 0.0
            with open(part, "wb") as f:
                while True:
                    chunk = resp.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        now = time.time()
                        if now - last_report >= 0.25:
                            progress(done, total)
                            last_report = now
            if progress is not None:
                progress(done, total or done)
    except Exception as e:
        try:
            part.unlink(missing_ok=True)
        except Exception:
            pass
        raise SetupError(
            f"下载 AList 失败：{e}。可改用完整版离线包（已内置 AList），"
            f"或手动放置 alist.exe 到 {dest}"
        ) from e

    tmp_exe = dest.with_name("alist.exe.tmp")
    try:
        with zipfile.ZipFile(part) as zf:
            member = None
            for info in zf.infolist():
                name = info.filename.replace("\\", "/").lower()
                if name == "alist.exe" or name.endswith("/alist.exe"):
                    member = info
                    break
            if member is None:
                raise SetupError("下载的压缩包中未找到 alist.exe")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, open(tmp_exe, "wb") as out:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
        os.replace(tmp_exe, dest)
    except SetupError:
        try:
            tmp_exe.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    except Exception as e:
        try:
            tmp_exe.unlink(missing_ok=True)
        except Exception:
            pass
        raise SetupError(f"解压 AList 失败：{e}") from e
    finally:
        try:
            part.unlink(missing_ok=True)
        except Exception:
            pass

    size_mb = dest.stat().st_size / 1048576
    return dest, f"已下载 AList（{ALIST_VERSION}，{size_mb:.1f} MB）"


def _clean_output(raw: bytes | str) -> str:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return _ANSI_RE.sub("", raw or "").strip()


def set_alist_admin_password(exe: Path, data_dir: Path, password: str) -> str:
    """Initialise AList data dir / set the admin password via its CLI."""
    data_dir.mkdir(parents=True, exist_ok=True)
    kwargs = dict(
        cwd=str(Path(exe).parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            [str(exe), "--data", str(data_dir), "admin", "set", password],
            **kwargs,
        )
    except Exception as e:
        raise SetupError(f"初始化 AList 管理员密码失败：{e}") from e
    output = _clean_output(proc.stdout)
    safe_output = output.replace(password, "***")
    if proc.returncode != 0:
        tail = safe_output[-400:]
        raise SetupError(f"初始化 AList 管理员密码失败（退出码 {proc.returncode}）：{tail}")
    if not (data_dir / "data.db").is_file():
        raise SetupError("AList 初始化未生成数据文件 data.db，请检查目录权限")
    return safe_output


def start_alist_process(exe: Path, data_dir: Path):
    kwargs = dict(
        cwd=str(Path(exe).parent),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.Popen([str(exe), "server", "--data", str(data_dir)], **kwargs)


def wait_for_alist(origin: str, timeout: float = 40.0, ping_fn=None) -> bool:
    deadline = time.time() + timeout
    origin = origin.rstrip("/")
    while time.time() < deadline:
        try:
            if ping_fn is not None:
                if ping_fn(origin):
                    return True
            else:
                req = urllib.request.Request(origin + "/ping",
                                             headers={"User-Agent": "notes-pan-setup/1.0"})
                with urllib.request.urlopen(req, timeout=2) as resp:
                    if resp.read().strip() == b"pong":
                        return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def alist_log_tail(data_dir: Path, max_lines: int = 6) -> str:
    log_path = Path(data_dir) / "log" / "log.log"
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except Exception:
        return ""
