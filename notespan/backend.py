"""Storage backend abstraction (dumb object storage: list/get/put/delete)."""
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path


class BackendError(Exception):
    pass


class NetworkError(BackendError):
    """Network unreachable / timeout: caller should treat as offline and retry later."""


class AuthExpiredError(BackendError):
    """Token/cookie expired: caller should pause the queue and prompt re-auth."""


class QuotaExceededError(BackendError):
    """Remote quota full: caller should pause the queue, keep local data."""


class IntegrityError(Exception):
    """Downloaded/decoded data failed verification."""


@dataclass
class RemoteObj:
    name: str
    size: int
    fingerprint: str


class StorageBackend:
    # Streaming download progress: set True when get(name, progress=cb) is supported,
    # where cb(loaded_bytes, total_bytes_or_None) is called as data arrives.
    supports_get_progress = False

    def list(self, prefix: str = ""):
        raise NotImplementedError

    def get(self, name: str) -> bytes:
        raise NotImplementedError

    def put(self, name: str, data: bytes) -> None:
        raise NotImplementedError

    def delete(self, name: str) -> None:
        raise NotImplementedError


class LocalDirBackend(StorageBackend):
    """Directory-backed backend used for local dev and the two-device sync tests."""

    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.put_calls = 0

    def _path(self, name: str) -> Path:
        root = self.root.resolve()
        p = (root / name).resolve()
        if p != root and root not in p.parents:
            raise ValueError(f"path escapes backend root: {name}")
        return p

    def list(self, prefix: str = ""):
        base = self._path(prefix.rstrip("/")) if prefix else self.root.resolve()
        if not base.exists() or not base.is_dir():
            return []
        out = []
        for f in sorted(base.rglob("*")):
            if f.is_file() and not f.name.endswith(".tmp"):
                data = f.read_bytes()
                out.append(
                    RemoteObj(
                        name=f.relative_to(self.root.resolve()).as_posix(),
                        size=len(data),
                        fingerprint=hashlib.sha256(data).hexdigest(),
                    )
                )
        return out

    def get(self, name: str) -> bytes:
        p = self._path(name)
        if not p.is_file():
            raise FileNotFoundError(name)
        return p.read_bytes()

    def put(self, name: str, data: bytes) -> None:
        p = self._path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp{os.getpid()}")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        self.put_calls += 1

    def delete(self, name: str) -> None:
        p = self._path(name)
        try:
            p.unlink()
        except FileNotFoundError:
            pass
