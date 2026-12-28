"""Local secret storage.

Uses Windows DPAPI (CryptProtectData / CryptUnprotectData) so saved credentials are
bound to the current Windows user. Falls back to plain base64 outside Windows
(labelled so callers can warn).
"""
import base64
import os


class SecretError(Exception):
    pass


if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wt

    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), wt.LPCWSTR, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.POINTER(wt.LPWSTR), ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_DATA_BLOB),
    ]

    def _dpapi(data: bytes, protect: bool) -> bytes:
        buf = ctypes.create_string_buffer(data, len(data))
        blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        blob_out = _DATA_BLOB()
        fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
        if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
            raise SecretError(f"DPAPI {'protect' if protect else 'unprotect'} failed (err={ctypes.get_last_error()})")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            _kernel32.LocalFree(blob_out.pbData)

    PREFIX = "dpapi:"

    def protect_text(text: str) -> str:
        return PREFIX + base64.b64encode(_dpapi(text.encode("utf-8"), True)).decode("ascii")

    def unprotect_text(token: str) -> str:
        if not token:
            return ""
        if token.startswith(PREFIX):
            raw = base64.b64decode(token[len(PREFIX):])
            return _dpapi(raw, False).decode("utf-8")
        return ""

else:  # pragma: no cover - non-Windows fallback (not secure)
    PREFIX = "b64:"

    def protect_text(text: str) -> str:
        return PREFIX + base64.b64encode(text.encode("utf-8")).decode("ascii")

    def unprotect_text(token: str) -> str:
        if not token:
            return ""
        if token.startswith(PREFIX):
            return base64.b64decode(token[len(PREFIX):]).decode("utf-8")
        return ""
