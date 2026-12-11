"""Read Chromium saved logins for a domain from the recorded EKB browser profile.

Chromium encrypts password blobs with a key stored in ``Local State`` (``os_crypt.encrypted_key``),
itself wrapped by Windows DPAPI for the signed-in user. On Windows the blob layout is
``v10``/``v11`` + 12-byte nonce + ciphertext + 16-byte GCM tag (AES-256-GCM).

Usage:
    uv run python scripts\ekb_profile_credentials.py --domain ekb.eg [--reveal]
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path


PROFILE = Path("data/ekb_session/browser_profile")


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def dpapi_unprotect(blob: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buf_in = ctypes.create_string_buffer(blob, len(blob))
    blobin = DATA_BLOB(len(blob), ctypes.cast(buf_in, ctypes.POINTER(ctypes.c_char)))
    blobout = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(blobin), None, None, None, None, 0, ctypes.byref(blobout)):
        raise OSError(f"CryptUnprotectData failed: {ctypes.GetLastError()}")
    try:
        return ctypes.string_at(blobout.pbData, blobout.cbData)
    finally:
        kernel32.LocalFree(blobout.pbData)


def master_key() -> bytes:
    state = json.loads((PROFILE / "Local State").read_text(encoding="utf-8"))
    enc = base64.b64decode(state["os_crypt"]["encrypted_key"])
    if enc[:5] != b"DPAPI":
        raise ValueError(f"unexpected key prefix: {enc[:5]!r}")
    return dpapi_unprotect(enc[5:])


def decrypt_value(blob: bytes, key: bytes) -> str:
    prefix = blob[:3]
    if prefix in (b"v10", b"v11"):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce, payload = blob[3:15], blob[15:]
        return AESGCM(key).decrypt(nonce, payload, None).decode("utf-8", "replace")
    if prefix == b"v20":
        raise RuntimeError("app-bound encryption (v20); decrypt needs the browser's app-bound key")
    return blob.decode("utf-8", "replace")


def read_logins(domain: str) -> list[dict]:
    src = PROFILE / "Default" / "Login Data"
    if not src.exists():
        raise FileNotFoundError(src)
    tmp = Path(tempfile.mkdtemp()) / "Login Data"
    shutil.copy2(src, tmp)
    con = sqlite3.connect(tmp)
    try:
        rows = con.execute(
            "SELECT origin_url, username_value, password_value, blacklisted_by_user "
            "FROM logins ORDER BY date_last_used DESC"
        ).fetchall()
    finally:
        con.close()
    key = master_key()
    out = []
    for origin, user, pwd, blacklisted in rows:
        if domain and domain not in (origin or "").lower():
            continue
        record = {"origin": origin, "username": user, "decrypt_error": None}
        try:
            record["password"] = decrypt_value(pwd, key) if pwd else ""
            record["blob_prefix"] = (pwd[:3].decode("latin-1") if pwd else None)
        except Exception as exc:
            record["password"] = None
            record["decrypt_error"] = f"{type(exc).__name__}: {exc}"
            record["blob_prefix"] = pwd[:3].decode("latin-1") if pwd else None
        record["blacklisted"] = bool(blacklisted)
        out.append(record)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--domain", default="ekb.eg")
    ap.add_argument("--reveal", action="store_true", help="print the password value")
    args = ap.parse_args()

    try:
        logins = read_logins(args.domain)
    except Exception as exc:
        print(json.dumps({"error": f"{type(exc).__name__}: {exc}"}, indent=2))
        return 1

    for rec in logins:
        if rec.get("password") and not args.reveal:
            rec["password"] = f"<{len(rec['password'])} chars>"
    print(json.dumps(logins, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
