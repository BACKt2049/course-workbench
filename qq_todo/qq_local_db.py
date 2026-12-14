"""Zero-Login Read-Only Local QQNT `nt_msg.db` Reader & Pure-Python SQLCipher 4 Decryptor.

Supports 3 seamless modes without touching or locking QQ's live database:
1. Plaintext SQLite (`SQLite format 3\\x00` header) -> direct read-only shadow copy.
2. Native `sqlcipher3` (if installed in Python environment).
3. Pure-Python SQLCipher 4 AES-256-CBC + PBKDF2 + HMAC decryptor (`cryptography` + stdlib),
   stripping QQNT's 1024-byte prefix header, verifying page HMAC with automatic algorithm
   fallback, restoring the SQLite header on page 1, and skipping corrupted pages gracefully.

Also provides `create_encrypted_test_nt_msg_db()` implementing the exact inverse SQLCipher
page encryption so automated tests verify real AES-256-CBC + HMAC-SHA1 + 1024-byte header roundtrip.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import shutil
import sqlite3
import struct
import tempfile
import time
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bridge.source_status import FetchBatch
from .config import SQLITE_HEADER, detect_qq_nt_dbs
from .qq_protobuf import extract_text_from_pb40800, is_recalled_pb40600
from .qq_source import QQMessage

_HASH_NAME_MAP: dict[str, str] = {
    "PBKDF2_HMAC_SHA512": "sha512",
    "PBKDF2_HMAC_SHA256": "sha256",
    "PBKDF2_HMAC_SHA1": "sha1",
    "HMAC_SHA512": "sha512",
    "HMAC_SHA256": "sha256",
    "HMAC_SHA1": "sha1",
    "SHA512": "sha512",
    "SHA256": "sha256",
    "SHA1": "sha1",
}

_HMAC_SPEC: dict[str, tuple[str, int, int]] = {
    # hmac_alg -> (hashlib_name, digest_len, reserve_size)
    "HMAC_SHA1": ("sha1", 20, 48),       # 16 IV + 20 HMAC + 12 align pad = 48
    "HMAC_SHA256": ("sha256", 32, 48),   # 16 IV + 32 HMAC = 48
    "HMAC_SHA512": ("sha512", 64, 80),   # 16 IV + 64 HMAC = 80
}

_RAW_HEX_KEY_RE = re.compile(r"^[xX]'([0-9a-fA-F]{64})'$")


def _normalize_kdf_alg(alg: str) -> str:
    upper = str(alg or "PBKDF2_HMAC_SHA512").strip().upper()
    if upper in ("PBKDF2_HMAC_SHA512", "PBKDF2_HMAC_SHA256", "PBKDF2_HMAC_SHA1"):
        return upper
    if "SHA1" in upper:
        return "PBKDF2_HMAC_SHA1"
    if "SHA256" in upper:
        return "PBKDF2_HMAC_SHA256"
    return "PBKDF2_HMAC_SHA512"


def _normalize_hmac_alg(alg: str) -> str:
    upper = str(alg or "HMAC_SHA1").strip().upper()
    if upper in _HMAC_SPEC:
        return upper
    if "512" in upper:
        return "HMAC_SHA512"
    if "256" in upper:
        return "HMAC_SHA256"
    return "HMAC_SHA1"


def _derive_sqlcipher_keys(
    db_key: str,
    salt: bytes,
    *,
    kdf_iter: int = 4000,
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
    fast_kdf_alg: str | None = None,
) -> tuple[bytes, bytes]:
    """Derive 32-byte AES-256 encryption key and 32-byte HMAC key per SQLCipher spec."""
    kdf_hash = _HASH_NAME_MAP[_normalize_kdf_alg(kdf_alg)]
    fast_hash = _HASH_NAME_MAP.get(
        str(fast_kdf_alg or kdf_alg).strip().upper(),
        kdf_hash,
    )

    key_str = str(db_key or "").strip()
    m_raw = _RAW_HEX_KEY_RE.match(key_str)
    if m_raw:
        enc_key = bytes.fromhex(m_raw.group(1))
    else:
        enc_key = hashlib.pbkdf2_hmac(
            kdf_hash,
            key_str.encode("utf-8"),
            salt,
            int(kdf_iter),
            dklen=32,
        )

    hmac_salt = bytes(b ^ 0x3A for b in salt)
    hmac_key = hashlib.pbkdf2_hmac(fast_hash, enc_key, hmac_salt, 2, dklen=32)
    return enc_key, hmac_key


def _compute_page_hmac(
    hmac_key: bytes,
    page_data_with_iv: bytes,
    pgno: int,
    hmac_hash_name: str,
) -> bytes:
    msg = page_data_with_iv + struct.pack("<I", pgno)
    return hmac.new(hmac_key, msg, hmac_hash_name).digest()


def _aes256_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


def _aes256_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    return encryptor.update(plaintext) + encryptor.finalize()


def _prepare_reserved_sqlite_copy(plain_db_path: Path, reserve_size: int, page_size: int) -> bytes:
    """Create a clean SQLite byte image with `reserved_space == reserve_size` on every page."""
    raw = plain_db_path.read_bytes()
    if (
        len(raw) >= page_size
        and raw[:16] == SQLITE_HEADER
        and struct.unpack(">H", raw[16:18])[0] == (1 if page_size == 65536 else page_size)
        and raw[20] == reserve_size
    ):
        return raw

    with tempfile.TemporaryDirectory(prefix="qq_enc_prep_") as tmp_dir:
        staged = Path(tmp_dir) / "reserved.db"
        conn = sqlite3.connect(str(staged))
        try:
            conn.execute(f"PRAGMA page_size = {int(page_size)}")
            conn.execute("CREATE TABLE _qq_init_tmp(id INTEGER)")
            conn.execute("DROP TABLE _qq_init_tmp")
            conn.execute("VACUUM")
            conn.commit()
        finally:
            conn.close()

        # Set SQLite header byte 20 (reserved bytes per page) and page-1 B-tree cell content start
        hdr = bytearray(staged.read_bytes())
        hdr[20] = reserve_size
        struct.pack_into(">H", hdr, 105, page_size - reserve_size)
        staged.write_bytes(bytes(hdr))

        src = sqlite3.connect(str(plain_db_path))
        dst = sqlite3.connect(str(staged))
        try:
            dump_sql = "\n".join(src.iterdump())
            dst.executescript(dump_sql)
            dst.commit()
        finally:
            src.close()
            dst.close()
        return staged.read_bytes()


def create_encrypted_test_nt_msg_db(
    plain_db_path: str | Path,
    out_path: str | Path,
    key: str,
    *,
    header_skip_bytes: int = 1024,
    page_size: int = 4096,
    kdf_iter: int = 4000,
    hmac_alg: str = "HMAC_SHA1",
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
    salt: bytes | None = None,
) -> Path:
    """Encrypt a plaintext SQLite DB into a real QQNT/SQLCipher 4 `nt_msg.db` for roundtrip tests."""
    src_path = Path(plain_db_path)
    dst_path = Path(out_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)

    norm_hmac = _normalize_hmac_alg(hmac_alg)
    norm_kdf = _normalize_kdf_alg(kdf_alg)
    hmac_hash_name, digest_len, reserve_size = _HMAC_SPEC[norm_hmac]

    plain_bytes = _prepare_reserved_sqlite_copy(src_path, reserve_size, page_size)
    if len(plain_bytes) % page_size != 0:
        plain_bytes += b"\x00" * (page_size - (len(plain_bytes) % page_size))

    db_salt = bytes(salt) if salt is not None else os.urandom(16)
    if len(db_salt) != 16:
        raise ValueError("SQLCipher salt must be exactly 16 bytes")

    enc_key, hmac_key = _derive_sqlcipher_keys(
        key,
        db_salt,
        kdf_iter=kdf_iter,
        kdf_alg=norm_kdf,
    )

    out = bytearray()
    if header_skip_bytes > 0:
        # Simulated QQNT proprietary header (deterministic marker + padding)
        marker = b"QQNT_TEST_HEADER_V1"
        out.extend(marker[:header_skip_bytes])
        if len(out) < header_skip_bytes:
            out.extend(b"\x00" * (header_skip_bytes - len(out)))

    usable = page_size - reserve_size
    pad_len = reserve_size - 16 - digest_len
    total_pages = len(plain_bytes) // page_size

    for idx in range(total_pages):
        pgno = idx + 1
        page = plain_bytes[idx * page_size : (idx + 1) * page_size]
        iv = os.urandom(16)
        if pgno == 1:
            body_plain = page[16:usable]
            body_enc = _aes256_cbc_encrypt(enc_key, iv, body_plain)
            mac = _compute_page_hmac(hmac_key, body_enc + iv, pgno, hmac_hash_name)
            out.extend(db_salt)
            out.extend(body_enc)
            out.extend(iv)
            out.extend(mac)
            if pad_len > 0:
                out.extend(b"\x00" * pad_len)
        else:
            body_plain = page[0:usable]
            body_enc = _aes256_cbc_encrypt(enc_key, iv, body_plain)
            mac = _compute_page_hmac(hmac_key, body_enc + iv, pgno, hmac_hash_name)
            out.extend(body_enc)
            out.extend(iv)
            out.extend(mac)
            if pad_len > 0:
                out.extend(b"\x00" * pad_len)

    dst_path.write_bytes(bytes(out))
    return dst_path


def decrypt_sqlcipher_db_pure_python(
    enc_db_path: str | Path,
    out_plain_path: str | Path,
    db_key: str,
    *,
    header_skip_bytes: int = 1024,
    page_size: int = 4096,
    kdf_iter: int = 4000,
    hmac_alg: str = "HMAC_SHA1",
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
) -> dict[str, Any]:
    """Decrypt a QQNT SQLCipher 4 database in pure Python using `cryptography` + stdlib."""
    src = Path(enc_db_path)
    dst = Path(out_plain_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到数据库文件：{src}")
    if not str(db_key or "").strip():
        raise ValueError("数据库为加密格式，请先填写 DB Key。")

    raw = src.read_bytes()
    if len(raw) >= len(SQLITE_HEADER) and raw[: len(SQLITE_HEADER)] == SQLITE_HEADER:
        dst.write_bytes(raw)
        return {
            "mode": "plaintext",
            "total_pages": len(raw) // page_size,
            "bad_pages": 0,
            "hmac_alg": "NONE",
            "kdf_alg": "NONE",
        }

    skip = max(0, int(header_skip_bytes))
    if len(raw) <= skip:
        raise ValueError(f"文件体积（{len(raw)} 字节）小于待跳过头长度（{skip} 字节）。")

    body = raw[skip:]
    if len(body) >= len(SQLITE_HEADER) and body[: len(SQLITE_HEADER)] == SQLITE_HEADER:
        dst.write_bytes(body)
        return {
            "mode": "plaintext_stripped",
            "total_pages": len(body) // page_size,
            "bad_pages": 0,
            "hmac_alg": "NONE",
            "kdf_alg": "NONE",
        }

    if len(body) < page_size:
        raise ValueError(f"剥离头部后数据不足一页（{len(body)} < {page_size} 字节）。")

    page1 = body[:page_size]
    salt = page1[:16]

    pref_kdf = _normalize_kdf_alg(kdf_alg)
    pref_hmac = _normalize_hmac_alg(hmac_alg)
    candidates: list[tuple[str, str, str]] = []
    for triple in (
        (pref_kdf, pref_hmac, pref_kdf),
        (pref_kdf, pref_hmac, pref_hmac),
        ("PBKDF2_HMAC_SHA512", "HMAC_SHA1", "PBKDF2_HMAC_SHA512"),
        ("PBKDF2_HMAC_SHA512", "HMAC_SHA512", "PBKDF2_HMAC_SHA512"),
        ("PBKDF2_HMAC_SHA1", "HMAC_SHA1", "PBKDF2_HMAC_SHA1"),
        ("PBKDF2_HMAC_SHA256", "HMAC_SHA256", "PBKDF2_HMAC_SHA256"),
    ):
        if triple not in candidates:
            candidates.append(triple)

    matched_params: tuple[str, str, bytes, bytes, str, int, int] | None = None
    for cand_kdf, cand_hmac, cand_fast in candidates:
        hmac_hash_name, digest_len, reserve_size = _HMAC_SPEC[cand_hmac]
        usable = page_size - reserve_size
        if usable <= 16 or (usable - 16) % 16 != 0:
            continue
        enc_key, hmac_key = _derive_sqlcipher_keys(
            db_key,
            salt,
            kdf_iter=kdf_iter,
            kdf_alg=cand_kdf,
            fast_kdf_alg=cand_fast,
        )
        stored_mac1 = page1[usable + 16 : usable + 16 + digest_len]
        calc_mac1 = _compute_page_hmac(hmac_key, page1[16 : usable + 16], 1, hmac_hash_name)
        if hmac.compare_digest(calc_mac1, stored_mac1):
            matched_params = (
                cand_kdf,
                cand_hmac,
                enc_key,
                hmac_key,
                hmac_hash_name,
                digest_len,
                reserve_size,
            )
            break

    if matched_params is None:
        raise ValueError(
            "第 1 页 HMAC 校验失败：DB Key 不正确，或 kdf_iter / header_skip_bytes 参数与当前 QQNT 版本不匹配。"
        )

    cand_kdf, cand_hmac, enc_key, hmac_key, hmac_hash_name, digest_len, reserve_size = matched_params
    usable = page_size - reserve_size
    total_pages = len(body) // page_size
    bad_pages = 0

    out = bytearray()
    for idx in range(total_pages):
        pgno = idx + 1
        page = body[idx * page_size : (idx + 1) * page_size]
        iv = page[usable : usable + 16]
        stored_mac = page[usable + 16 : usable + 16 + digest_len]
        if pgno == 1:
            dec = _aes256_cbc_decrypt(enc_key, iv, page[16:usable])
            out.extend(SQLITE_HEADER)
            out.extend(dec)
            out.extend(b"\x00" * reserve_size)
        else:
            calc_mac = _compute_page_hmac(hmac_key, page[0 : usable + 16], pgno, hmac_hash_name)
            if not hmac.compare_digest(calc_mac, stored_mac):
                bad_pages += 1
                out.extend(b"\x00" * page_size)
                continue
            dec = _aes256_cbc_decrypt(enc_key, iv, page[0:usable])
            out.extend(dec)
            out.extend(b"\x00" * reserve_size)

    dst.write_bytes(bytes(out))
    return {
        "mode": "pure_python_sqlcipher",
        "total_pages": total_pages,
        "bad_pages": bad_pages,
        "hmac_alg": cand_hmac,
        "kdf_alg": cand_kdf,
    }


def _try_decrypt_via_native_sqlcipher3(
    stripped_path: Path,
    out_plain_path: Path,
    db_key: str,
    *,
    page_size: int = 4096,
    kdf_iter: int = 4000,
    hmac_alg: str = "HMAC_SHA1",
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
) -> dict[str, Any] | None:
    """Optional native `sqlcipher3` path when installed; returns None if unavailable or failed."""
    try:
        from sqlcipher3 import dbapi2 as sqlcipher  # type: ignore
    except Exception:
        return None

    conn = None
    try:
        conn = sqlcipher.connect(str(stripped_path))
        cur = conn.cursor()
        key_str = str(db_key or "").strip()
        if _RAW_HEX_KEY_RE.match(key_str):
            cur.execute(f"PRAGMA key = \"{key_str}\"")
        else:
            escaped = key_str.replace("'", "''")
            cur.execute(f"PRAGMA key = '{escaped}'")
        cur.execute(f"PRAGMA cipher_page_size = {int(page_size)}")
        cur.execute(f"PRAGMA kdf_iter = {int(kdf_iter)}")
        cur.execute(f"PRAGMA cipher_hmac_algorithm = {_normalize_hmac_alg(hmac_alg)}")
        cur.execute(f"PRAGMA cipher_kdf_algorithm = {_normalize_kdf_alg(kdf_alg)}")
        cur.execute("SELECT count(*) FROM sqlite_master")
        escaped_out = str(out_plain_path).replace("'", "''")
        cur.execute(f"ATTACH DATABASE '{escaped_out}' AS plaintext KEY ''")
        cur.execute("SELECT sqlcipher_export('plaintext')")
        cur.execute("DETACH DATABASE plaintext")
        return {
            "mode": "native_sqlcipher3",
            "total_pages": 0,
            "bad_pages": 0,
            "hmac_alg": _normalize_hmac_alg(hmac_alg),
            "kdf_alg": _normalize_kdf_alg(kdf_alg),
        }
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class QQLocalDBReader:
    """Zero-login read-only QQNT `nt_msg.db` / `nt_msg_plain.db` reader."""

    def __init__(self, local_db_config: dict[str, Any] | None = None) -> None:
        cfg = dict(local_db_config) if isinstance(local_db_config, dict) else {}
        self.db_path = str(cfg.get("db_path") or "").strip()
        self.db_key = str(cfg.get("db_key") or "").strip()
        self.header_skip_bytes = int(cfg.get("header_skip_bytes", 1024))
        self.page_size = int(cfg.get("page_size", 4096))
        self.kdf_iter = int(cfg.get("kdf_iter", 4000))
        self.hmac_alg = str(cfg.get("hmac_alg") or "HMAC_SHA1")
        self.kdf_alg = str(cfg.get("kdf_alg") or "PBKDF2_HMAC_SHA512")
        self.include_private_chats = bool(cfg.get("include_private_chats", False))

    def _resolve_db_path(self) -> Path | None:
        if self.db_path:
            p = Path(self.db_path).expanduser()
            return p if p.is_file() else None
        detected = detect_qq_nt_dbs()
        if detected:
            return Path(detected[0]["path"])
        return None

    def _prepare_readable_sqlite(self, tmp_dir: Path) -> tuple[Path, dict[str, Any]]:
        src = self._resolve_db_path()
        if src is None or not src.is_file():
            raise FileNotFoundError(
                "未找到本地 QQNT 数据库文件（nt_msg.db / nt_msg_plain.db），请点击自动探测或手动选择路径。"
            )

        # Always copy to temp dir first so QQ's live DB is never locked or modified
        shadow_src = tmp_dir / src.name
        shutil.copy2(src, shadow_src)

        with open(shadow_src, "rb") as fh:
            head = fh.read(len(SQLITE_HEADER))

        if head == SQLITE_HEADER:
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(src) + suffix)
                if sidecar.is_file():
                    try:
                        shutil.copy2(sidecar, Path(str(shadow_src) + suffix))
                    except OSError:
                        pass
            return shadow_src, {"mode": "plaintext", "bad_pages": 0, "source_path": str(src)}

        out_plain = tmp_dir / "decrypted_nt_msg.db"

        # Try optional native sqlcipher3 on stripped copy if available
        if self.db_key:
            stripped = tmp_dir / "stripped_nt_msg.db"
            raw_bytes = shadow_src.read_bytes()
            skip = max(0, self.header_skip_bytes)
            if len(raw_bytes) > skip:
                stripped.write_bytes(raw_bytes[skip:])
                native_meta = _try_decrypt_via_native_sqlcipher3(
                    stripped,
                    out_plain,
                    self.db_key,
                    page_size=self.page_size,
                    kdf_iter=self.kdf_iter,
                    hmac_alg=self.hmac_alg,
                    kdf_alg=self.kdf_alg,
                )
                if native_meta is not None and out_plain.is_file():
                    native_meta["source_path"] = str(src)
                    return out_plain, native_meta

        # Default zero-compiler Pure-Python SQLCipher 4 decryptor
        meta = decrypt_sqlcipher_db_pure_python(
            shadow_src,
            out_plain,
            self.db_key,
            header_skip_bytes=self.header_skip_bytes,
            page_size=self.page_size,
            kdf_iter=self.kdf_iter,
            hmac_alg=self.hmac_alg,
            kdf_alg=self.kdf_alg,
        )
        meta["source_path"] = str(src)
        return out_plain, meta

    @staticmethod
    def _open_readonly(db_file: Path) -> sqlite3.Connection:
        uri = f"{db_file.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _list_tables(conn: sqlite3.Connection) -> set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        return {str(r[0]) for r in rows}

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
        rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
        return {str(r[1]) for r in rows}

    @classmethod
    def _load_name_maps(
        cls,
        conn: sqlite3.Connection,
        tables: set[str],
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Best-effort resolve group names (`group_info`) and user nicknames (`profile_info`)."""
        group_names: dict[str, str] = {}
        user_names: dict[str, str] = {}

        for tbl in ("group_info", "group_detail_info"):
            if tbl not in tables:
                continue
            cols = cls._table_columns(conn, tbl)
            id_col = next((c for c in ("group_id", "groupCode", "40030", "60001", "uin") if c in cols), None)
            name_col = next((c for c in ("group_name", "groupName", "name", "60002", "remark") if c in cols), None)
            if id_col and name_col:
                try:
                    for row in conn.execute(f'SELECT [{id_col}], [{name_col}] FROM "{tbl}"'):
                        gid = str(row[0] or "").strip()
                        gname = str(row[1] or "").strip()
                        if gid and gname:
                            group_names[gid] = gname
                except sqlite3.Error:
                    pass

        for tbl in ("profile_info", "friend_info", "user_profile"):
            if tbl not in tables:
                continue
            cols = cls._table_columns(conn, tbl)
            id_col = next((c for c in ("uin", "user_id", "uid", "40033", "1000", "1001") if c in cols), None)
            name_col = next(
                (c for c in ("remark", "nick", "nickname", "name", "20002", "10002") if c in cols),
                None,
            )
            if id_col and name_col:
                try:
                    for row in conn.execute(f'SELECT [{id_col}], [{name_col}] FROM "{tbl}"'):
                        uid = str(row[0] or "").strip()
                        uname = str(row[1] or "").strip()
                        if uid and uname:
                            user_names[uid] = uname
                except sqlite3.Error:
                    pass

        return group_names, user_names

    def test_connection(self) -> dict[str, Any]:
        """Verify database readability/decryption and report message/group statistics."""
        t0 = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="qq_nt_test_") as tmp:
            try:
                plain_path, meta = self._prepare_readable_sqlite(Path(tmp))
                conn = self._open_readonly(plain_path)
                try:
                    tables = self._list_tables(conn)
                    has_group_tbl = "group_msg_table" in tables
                    msg_count = 0
                    group_count = 0
                    if has_group_tbl:
                        msg_count = int(
                            conn.execute("SELECT COUNT(*) FROM group_msg_table").fetchone()[0]
                        )
                        cols = self._table_columns(conn, "group_msg_table")
                        if "40030" in cols:
                            group_count = int(
                                conn.execute(
                                    "SELECT COUNT(DISTINCT [40030]) FROM group_msg_table"
                                ).fetchone()[0]
                            )
                finally:
                    conn.close()
            except Exception as exc:
                return {
                    "ok": False,
                    "source_mode": "local_db",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                    "reason": type(exc).__name__,
                    "message": f"本地 QQNT 数据库读取失败：{type(exc).__name__}，请检查文件权限和 DB Key",
                }

        latency_ms = int((time.perf_counter() - t0) * 1000)
        decrypt_mode = meta.get("mode", "plaintext")
        bad_pages = int(meta.get("bad_pages", 0) or 0)
        bad_note = f"（已跳过 {bad_pages} 个损坏页）" if bad_pages else ""
        return {
            "ok": True,
            "source_mode": "local_db",
            "decrypt_mode": decrypt_mode,
            "source_path": meta.get("source_path", ""),
            "has_group_msg_table": has_group_tbl,
            "message_count": msg_count,
            "group_count": group_count,
            "bad_pages": bad_pages,
            "latency_ms": latency_ms,
            "message": (
                f"连接成功！模式={decrypt_mode}，共发现 {group_count} 个群 / {msg_count} 条群消息"
                f"{bad_note}（耗时 {latency_ms} ms）。"
            ),
        }

    def list_sessions(self,limit: int=100) -> list[dict[str,Any]]:
        """Read only peer IDs, timestamps and directory names from the read-only snapshot."""
        with tempfile.TemporaryDirectory(prefix="qq_nt_directory_") as tmp:
            plain,_=self._prepare_readable_sqlite(Path(tmp))
            db=self._open_readonly(plain)
            try:
                tables=self._list_tables(db)
                groups,users=self._load_name_maps(db,tables)
                sessions=[]
                for table,kind,names in (("group_msg_table","group",groups),("c2c_msg_table","private",users)):
                    if table not in tables or (kind=="private" and not self.include_private_chats):
                        continue
                    cols=self._table_columns(db,table)
                    peer="40030" if "40030" in cols else "40033"
                    if not {peer,"40050"}<=cols:
                        continue
                    for key,stamp in db.execute(f"""SELECT [{peer}],max([40050]) FROM "{table}"
                            GROUP BY [{peer}] ORDER BY 2 DESC LIMIT ?""",(limit,)):
                        key=str(key or "").strip()
                        if key:
                            sessions.append(dict(chat_id=key,chat_name=names.get(key) or key,
                                                 chat_type=kind,last_ts=int(stamp or 0)))
                return sorted(sessions,key=lambda s:-s["last_ts"])[:limit]
            finally:
                db.close()

    def fetch_recent_messages(
        self,
        since_ts: int,
        limit: int = 500,
    ) -> FetchBatch[QQMessage]:
        """Read and decode recent QQNT messages since `since_ts` (Unix seconds)."""
        results = FetchBatch[QQMessage]()
        since_val = int(since_ts or 0)
        lim = max(1, int(limit or 500))

        with tempfile.TemporaryDirectory(prefix="qq_nt_read_") as tmp:
            plain_path, _meta = self._prepare_readable_sqlite(Path(tmp))
            conn = self._open_readonly(plain_path)
            try:
                tables = self._list_tables(conn)
                group_names, user_names = self._load_name_maps(conn, tables)

                if "group_msg_table" in tables:
                    cols = self._table_columns(conn, "group_msg_table")
                    extra_nick_col = "[40090]" if "40090" in cols else "NULL"
                    extra_card_col = "[40093]" if "40093" in cols else "NULL"
                    sql = (
                        f"SELECT [40001], [40030], [40033], [40050], "
                        f"[40600], [40800], {extra_nick_col} AS _nick, {extra_card_col} AS _card "
                        "FROM group_msg_table "
                        "WHERE [40050] >= ? "
                        "ORDER BY [40050] DESC "
                        "LIMIT ?"
                    )
                    rows = conn.execute(sql, (since_val, lim)).fetchall()
                    for r in rows:
                        if is_recalled_pb40600(r[4]):
                            continue
                        text = extract_text_from_pb40800(r[5])
                        if not text:
                            continue
                        group_id = str(r[1] or "").strip()
                        sender_id = str(r[2] or "").strip()
                        inline_card = str(r[7] or "").strip()
                        inline_nick = str(r[6] or "").strip()
                        sender_name = (
                            inline_card
                            or inline_nick
                            or user_names.get(sender_id)
                            or sender_id
                            or "群成员"
                        )
                        group_name = group_names.get(group_id) or (f"QQ群 {group_id}" if group_id else "未知群聊")
                        results.append(
                            QQMessage(
                                msg_id=f"g_{r[0]}",
                                source_mode="qq_local_db",
                                chat_type="group",
                                group_id=group_id,
                                group_name=group_name,
                                sender_id=sender_id,
                                sender_name=sender_name,
                                timestamp=int(r[3] or 0),
                                text=text,
                                is_self=False,
                            )
                        )

                if self.include_private_chats and "c2c_msg_table" in tables:
                    cols = self._table_columns(conn, "c2c_msg_table")
                    if {"40001", "40033", "40050", "40800"}.issubset(cols):
                        peer_col = "[40030]" if "40030" in cols else "[40033]"
                        recall_col = "[40600]" if "40600" in cols else "NULL"
                        c2c_sql = (
                            f"SELECT [40001], {peer_col}, [40033], [40050], {recall_col}, [40800] "
                            "FROM c2c_msg_table "
                            "WHERE [40050] >= ? "
                            "ORDER BY [40050] DESC "
                            "LIMIT ?"
                        )
                        for r in conn.execute(c2c_sql, (since_val, lim)).fetchall():
                            if is_recalled_pb40600(r[4]):
                                continue
                            text = extract_text_from_pb40800(r[5])
                            if not text:
                                continue
                            peer_id = str(r[1] or r[2] or "").strip()
                            sender_id = str(r[2] or "").strip()
                            sender_name = user_names.get(sender_id) or sender_id or "好友"
                            peer_name = user_names.get(peer_id) or f"QQ好友 {peer_id}"
                            results.append(
                                QQMessage(
                                    msg_id=f"c_{r[0]}",
                                    source_mode="qq_local_db",
                                    chat_type="private",
                                    group_id=peer_id,
                                    group_name=peer_name,
                                    sender_id=sender_id,
                                    sender_name=sender_name,
                                    timestamp=int(r[3] or 0),
                                    text=text,
                                    is_self=False,
                                )
                            )
            finally:
                conn.close()

        results.sort(key=lambda m: (m.timestamp, m.msg_id))
        del results[:-lim]
        if _meta.get("bad_pages"):
            results.fail("local_db_pages", sqlite3.DatabaseError())
        return results
