"""Key wrapping + AEAD encryption.

- Workspace key: random 32 bytes.
- Key wrapping: passphrase --scrypt--> KEK --AES-256-GCM--> wrapped workspace key.
- Data blobs: AES-256-GCM (12-byte random nonce). Blob format: b"NPE1" | nonce | ct+tag.
"""
import base64
import hashlib
import json
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

# PoC params; production should use n=2**17 (or Argon2id) with stored params.
SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1

BLOB_MAGIC = b"NPE1"


def gen_key() -> bytes:
    return os.urandom(32)


def _kek(passphrase: str, salt: bytes) -> bytes:
    return hashlib.scrypt(
        passphrase.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=32,
        maxmem=64 * 1024 * 1024,
    )


def wrap_key(ws_key: bytes, ws_id: str, passphrase: str) -> bytes:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    ct = AESGCM(_kek(passphrase, salt)).encrypt(nonce, ws_key, b"notespan-key")
    obj = {
        "v": 1,
        "ws_id": ws_id,
        "kdf": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": salt.hex(),
        "nonce": nonce.hex(),
        "ct": base64.b64encode(ct).decode("ascii"),
    }
    return json.dumps(obj, separators=(",", ":")).encode("utf-8")


def unwrap_key(data: bytes, passphrase: str):
    obj = json.loads(data.decode("utf-8"))
    salt = bytes.fromhex(obj["salt"])
    nonce = bytes.fromhex(obj["nonce"])
    ct = base64.b64decode(obj["ct"])
    key = AESGCM(_kek(passphrase, salt)).decrypt(nonce, ct, b"notespan-key")
    return obj["ws_id"], key


def encrypt_blob(key: bytes, plaintext: bytes, aad: bytes = b"") -> bytes:
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, plaintext, aad)
    return BLOB_MAGIC + nonce + ct


def decrypt_blob(key: bytes, blob: bytes, aad: bytes = b"") -> bytes:
    if blob[:4] != BLOB_MAGIC:
        raise ValueError("bad blob magic")
    nonce = blob[4:16]
    ct = blob[16:]
    if len(nonce) != 12 or len(ct) < 16:
        raise ValueError("truncated blob")
    return AESGCM(key).decrypt(nonce, ct, aad)
