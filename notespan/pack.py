"""Segment and snapshot wire formats.

Segment plaintext:
    b"NPK1" | u32 big-endian compressed_len | zstd(json({"header":..., "ops":[...]}))
Encrypted segment blob:
    NPE1 | nonce(12) | AESGCM ciphertext (see crypto.py)
Remote filename: <from_seq:08d>-<to_seq:08d>-<sha256(blob)[:16]>.pack.enc

Snapshot plaintext:
    b"NPK1" | zstd(json(snapshot_obj))
Remote filename: <created_ms:013d>-<counter:05d>-<dev>-<sha256(blob)[:16]>.snap.enc
"""
import hashlib
import json
import re
import struct

import zstandard as zstd

from .crypto import encrypt_blob, decrypt_blob

PLAIN_MAGIC = b"NPK1"
SEG_RE = re.compile(r"^(\d{8})-(\d{8})-([0-9a-f]{16})\.pack\.enc$")
SNAP_RE = re.compile(r"^(\d{13})-(\d{5})-([A-Za-z0-9_-]{1,32})-([0-9a-f]{16})\.snap\.enc$")

SEGMENT_AAD = b"notespan-segment"
SNAPSHOT_AAD = b"notespan-snapshot"


def _pack_plain(obj) -> bytes:
    body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    comp = zstd.ZstdCompressor(level=3).compress(body)
    return PLAIN_MAGIC + struct.pack(">I", len(comp)) + comp


def _unpack_plain(plain: bytes):
    if plain[:4] != PLAIN_MAGIC:
        raise ValueError("bad plaintext magic")
    if len(plain) < 8:
        raise ValueError("truncated plaintext header")
    (length,) = struct.unpack(">I", plain[4:8])
    comp = plain[8:8 + length]
    if len(comp) != length:
        raise ValueError("truncated compressed body")
    return json.loads(zstd.ZstdDecompressor().decompress(comp).decode("utf-8"))


def encode_segment(ws_key: bytes, header: dict, ops: list):
    plain = _pack_plain({"header": header, "ops": ops})
    blob = encrypt_blob(ws_key, plain, SEGMENT_AAD)
    digest = hashlib.sha256(blob).hexdigest()
    return blob, digest


def decode_segment(ws_key: bytes, blob: bytes):
    plain = decrypt_blob(ws_key, blob, SEGMENT_AAD)
    obj = _unpack_plain(plain)
    return obj["header"], obj["ops"]


def encode_snapshot(ws_key: bytes, obj: dict):
    plain = _pack_plain(obj)
    blob = encrypt_blob(ws_key, plain, SNAPSHOT_AAD)
    digest = hashlib.sha256(blob).hexdigest()
    return blob, digest


def decode_snapshot(ws_key: bytes, blob: bytes):
    plain = decrypt_blob(ws_key, blob, SNAPSHOT_AAD)
    return _unpack_plain(plain)
