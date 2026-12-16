"""Safe Read-Only WXWork Local SQLite DB & `wecom_drop/` Export Reader.

Capabilities (100% read-only; NEVER touches or locks live WXWork files):
1. `discover_wxwork_accounts()`: scans `~/Documents/WXWork/<uid>/Data` cleanly.
2. `WeComLocalDBReader`:
   - Reads plaintext SQLite DBs (`message.db` / `session.db` / `user.db` or user-decrypted mirrors)
     via an isolated temporary shadow copy opened with `?mode=ro&immutable=1`.
   - Optional pure-Python SQLCipher 4 read-only decryption when `db_key` is provided (reusing
     `wecom_crypto.aes256_cbc_decrypt` so it works even on pure-stdlib environments, with
     automatic `HMAC_SHA512` / `HMAC_SHA256` / `HMAC_SHA1` + `kdf_iter` probing).
3. `WeComDropReader`:
   - Watches/scans `wecom_drop/` for exported `.json`, `.jsonl`, `.txt` (standard WeCom export
     format `姓名 2026-12-06 10:30:00\\n内容`), `.csv`, and plaintext `.db`/`.sqlite` snapshots!
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import struct
import tempfile
import time
from pathlib import Path
from typing import Any

from bridge.source_status import FetchBatch, error_kind
from .config import SQLITE_HEADER, WeComConfig, discover_wxwork_accounts
from .wecom_callback import _coerce_timestamp, normalize_wecom_record, parse_wecom_webhook_json
from .wecom_crypto import aes256_cbc_decrypt, aes256_cbc_encrypt
from .wecom_uia_reader import parse_wecom_clipboard_text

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
    "HMAC_SHA1": ("sha1", 20, 48),       # 16 IV + 20 HMAC + 12 pad = 48
    "HMAC_SHA256": ("sha256", 32, 48),   # 16 IV + 32 HMAC = 48
    "HMAC_SHA512": ("sha512", 64, 80),   # 16 IV + 64 HMAC = 80
}

_RAW_HEX_KEY_RE = re.compile(r"^(?:[xX]'([0-9a-fA-F]{64})'|([0-9a-fA-F]{64}))$")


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
    upper = str(alg or "HMAC_SHA512").strip().upper()
    if upper in _HMAC_SPEC:
        return upper
    if "SHA1" in upper or "1" in upper and "512" not in upper and "256" not in upper:
        return "HMAC_SHA1"
    if "256" in upper:
        return "HMAC_SHA256"
    return "HMAC_SHA512"


def _derive_sqlcipher_keys(
    db_key: str,
    salt: bytes,
    *,
    kdf_iter: int = 64000,
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
    fast_kdf_alg: str | None = None,
) -> tuple[bytes, bytes]:
    kdf_hash = _HASH_NAME_MAP[_normalize_kdf_alg(kdf_alg)]
    fast_hash = _HASH_NAME_MAP.get(str(fast_kdf_alg or kdf_alg).strip().upper(), kdf_hash)

    key_str = str(db_key or "").strip()
    m_raw = _RAW_HEX_KEY_RE.match(key_str)
    if m_raw:
        hex_val = m_raw.group(1) or m_raw.group(2)
        enc_key = bytes.fromhex(hex_val)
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


def _prepare_reserved_sqlite_copy(plain_db_path: Path, reserve_size: int, page_size: int) -> bytes:
    raw = plain_db_path.read_bytes()
    if (
        len(raw) >= page_size
        and raw[:16] == SQLITE_HEADER
        and struct.unpack(">H", raw[16:18])[0] == (1 if page_size == 65536 else page_size)
        and raw[20] == reserve_size
    ):
        return raw

    with tempfile.TemporaryDirectory(prefix="wecom_enc_prep_") as tmp_dir:
        staged = Path(tmp_dir) / "reserved.db"
        conn = sqlite3.connect(str(staged))
        try:
            conn.execute(f"PRAGMA page_size = {int(page_size)}")
            conn.execute("CREATE TABLE _wc_init_tmp(id INTEGER)")
            conn.execute("DROP TABLE _wc_init_tmp")
            conn.execute("VACUUM")
            conn.commit()
        finally:
            conn.close()

        hdr = bytearray(staged.read_bytes())
        hdr[20] = reserve_size
        struct.pack_into(">H", hdr, 105, page_size - reserve_size)
        staged.write_bytes(bytes(hdr))

        src = sqlite3.connect(str(plain_db_path))
        dst = sqlite3.connect(str(staged))
        try:
            dst.executescript("\n".join(src.iterdump()))
            dst.commit()
        finally:
            src.close()
            dst.close()
        return staged.read_bytes()


def create_encrypted_test_wecom_db(
    plain_db_path: str | Path,
    out_path: str | Path,
    key: str,
    *,
    header_skip_bytes: int = 0,
    page_size: int = 4096,
    kdf_iter: int = 4000,
    hmac_alg: str = "HMAC_SHA512",
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
    salt: bytes | None = None,
) -> Path:
    """Encrypt a plaintext SQLite DB into a SQLCipher 4 image for round-trip unit tests."""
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
        marker = b"WXWORK_TEST_HEADER"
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
        body_plain = page[16:usable] if pgno == 1 else page[0:usable]
        body_enc = aes256_cbc_encrypt(enc_key, iv, body_plain)
        mac = _compute_page_hmac(hmac_key, body_enc + iv, pgno, hmac_hash_name)
        if pgno == 1:
            out.extend(db_salt)
        out.extend(body_enc)
        out.extend(iv)
        out.extend(mac)
        if pad_len > 0:
            out.extend(b"\x00" * pad_len)

    dst_path.write_bytes(bytes(out))
    return dst_path


def decrypt_wecom_sqlcipher_db(
    enc_db_path: str | Path,
    out_plain_path: str | Path,
    db_key: str,
    *,
    header_skip_bytes: int = 0,
    page_size: int = 4096,
    kdf_iter: int = 64000,
    hmac_alg: str = "HMAC_SHA512",
    kdf_alg: str = "PBKDF2_HMAC_SHA512",
) -> dict[str, Any]:
    """Decrypt a SQLCipher 4 / wxSQLite3 database read-only into a plaintext SQLite file."""
    src = Path(enc_db_path)
    dst = Path(out_plain_path)
    if not src.is_file():
        raise FileNotFoundError(f"找不到企微数据库文件：{src}")

    raw = src.read_bytes()
    if len(raw) >= len(SQLITE_HEADER) and raw[: len(SQLITE_HEADER)] == SQLITE_HEADER:
        dst.write_bytes(raw)
        return {"mode": "plaintext", "total_pages": len(raw) // page_size, "bad_pages": 0}

    if not str(db_key or "").strip():
        raise ValueError("数据库为加密格式，请配置 `db_key` 或使用官方回调 / `wecom_drop` 导出目录。")

    skip = max(0, int(header_skip_bytes))
    body = raw[skip:]
    if len(body) >= len(SQLITE_HEADER) and body[: len(SQLITE_HEADER)] == SQLITE_HEADER:
        dst.write_bytes(body)
        return {"mode": "plaintext_stripped", "total_pages": len(body) // page_size, "bad_pages": 0}

    if len(body) < page_size:
        raise ValueError(f"数据库体积不足一页（{len(body)} < {page_size} 字节）。")

    page1 = body[:page_size]
    salt = page1[:16]
    pref_kdf = _normalize_kdf_alg(kdf_alg)
    pref_hmac = _normalize_hmac_alg(hmac_alg)

    iter_candidates: list[int] = []
    for it in (int(kdf_iter), 64000, 4000, 256000):
        if it > 0 and it not in iter_candidates:
            iter_candidates.append(it)

    alg_candidates: list[tuple[str, str, str]] = []
    for triple in (
        (pref_kdf, pref_hmac, pref_kdf),
        ("PBKDF2_HMAC_SHA512", "HMAC_SHA512", "PBKDF2_HMAC_SHA512"),
        ("PBKDF2_HMAC_SHA512", "HMAC_SHA1", "PBKDF2_HMAC_SHA512"),
        ("PBKDF2_HMAC_SHA256", "HMAC_SHA256", "PBKDF2_HMAC_SHA256"),
        ("PBKDF2_HMAC_SHA1", "HMAC_SHA1", "PBKDF2_HMAC_SHA1"),
    ):
        if triple not in alg_candidates:
            alg_candidates.append(triple)

    matched: tuple[str, str, int, bytes, bytes, str, int, int] | None = None
    for cand_iter in iter_candidates:
        for cand_kdf, cand_hmac, cand_fast in alg_candidates:
            hmac_hash_name, digest_len, reserve_size = _HMAC_SPEC[cand_hmac]
            usable = page_size - reserve_size
            if usable <= 16 or (usable - 16) % 16 != 0:
                continue
            enc_key, hmac_key = _derive_sqlcipher_keys(
                db_key,
                salt,
                kdf_iter=cand_iter,
                kdf_alg=cand_kdf,
                fast_kdf_alg=cand_fast,
            )
            stored_mac1 = page1[usable + 16 : usable + 16 + digest_len]
            calc_mac1 = _compute_page_hmac(hmac_key, page1[16 : usable + 16], 1, hmac_hash_name)
            if hmac.compare_digest(calc_mac1, stored_mac1):
                matched = (
                    cand_kdf,
                    cand_hmac,
                    cand_iter,
                    enc_key,
                    hmac_key,
                    hmac_hash_name,
                    digest_len,
                    reserve_size,
                )
                break
        if matched is not None:
            break

    if matched is None:
        raise ValueError("第 1 页 HMAC 校验失败：db_key 或 SQLCipher 参数与当前加密库不匹配。")

    cand_kdf, cand_hmac, cand_iter, enc_key, hmac_key, hmac_hash_name, digest_len, reserve_size = matched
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
            dec = aes256_cbc_decrypt(enc_key, iv, page[16:usable])
            out.extend(SQLITE_HEADER)
            out.extend(dec)
            out.extend(b"\x00" * reserve_size)
        else:
            calc_mac = _compute_page_hmac(hmac_key, page[0 : usable + 16], pgno, hmac_hash_name)
            if not hmac.compare_digest(calc_mac, stored_mac):
                bad_pages += 1
                out.extend(b"\x00" * page_size)
                continue
            dec = aes256_cbc_decrypt(enc_key, iv, page[0:usable])
            out.extend(dec)
            out.extend(b"\x00" * reserve_size)

    dst.write_bytes(bytes(out))
    return {
        "mode": "pure_python_sqlcipher",
        "total_pages": total_pages,
        "bad_pages": bad_pages,
        "hmac_alg": cand_hmac,
        "kdf_alg": cand_kdf,
        "kdf_iter": cand_iter,
    }


def _open_shadow_sqlite_readonly(src_db: Path, tmp_dir: Path, *, cfg: WeComConfig | None = None) -> tuple[sqlite3.Connection, dict[str, Any]]:
    """Copy `src_db` into `tmp_dir` and open strictly read-only (`mode=ro&immutable=1` when safe)."""
    shadow_src = tmp_dir / f"shadow_{src_db.name}"
    shutil.copy2(src_db, shadow_src)

    with open(shadow_src, "rb") as fh:
        head = fh.read(len(SQLITE_HEADER))

    has_wal = False
    if head == SQLITE_HEADER:
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(src_db) + suffix)
            if sidecar.is_file():
                try:
                    shutil.copy2(sidecar, Path(str(shadow_src) + suffix))
                    if suffix == "-wal":
                        has_wal = True
                except OSError:
                    pass
        target_db = shadow_src
        meta: dict[str, Any] = {"mode": "plaintext", "bad_pages": 0, "source_path": str(src_db)}
    else:
        out_plain = tmp_dir / f"plain_{src_db.name}"
        c = cfg or WeComConfig()
        meta = decrypt_wecom_sqlcipher_db(
            shadow_src,
            out_plain,
            c.db_key,
            header_skip_bytes=c.header_skip_bytes,
            page_size=c.page_size,
            kdf_iter=c.kdf_iter,
            hmac_alg=c.hmac_alg,
            kdf_alg=c.kdf_alg,
        )
        meta["source_path"] = str(src_db)
        target_db = out_plain

    uri = target_db.resolve().as_uri()
    uri_flags = "?mode=ro" if has_wal else "?mode=ro&immutable=1"
    conn = sqlite3.connect(f"{uri}{uri_flags}", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn, meta


def _list_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return [str(r[0]) for r in rows]


def _table_columns(conn: sqlite3.Connection, table_name: str) -> list[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return [str(r[1]) for r in rows]


def _pick_col(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def _extract_name_maps_from_conn(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Best-effort extract `(session_names, user_names)` from any WXWork/mirror SQLite DB."""
    session_names: dict[str, str] = {}
    user_names: dict[str, str] = {}

    for tbl in _list_tables(conn):
        ltbl = tbl.lower()
        cols = _table_columns(conn, tbl)
        if any(tok in ltbl for tok in ("session", "conv", "room", "chat", "group")) and not any(
            tok in ltbl for tok in ("msg", "message")
        ):
            id_col = _pick_col(cols, ("conv_id", "session_id", "chat_id", "room_id", "group_id", "id"))
            name_col = _pick_col(cols, ("name", "chat_name", "group_name", "room_name", "title", "display_name", "remark"))
            if id_col and name_col:
                try:
                    for row in conn.execute(f'SELECT "{id_col}", "{name_col}" FROM "{tbl}"'):
                        sid = str(row[0] or "").strip()
                        sname = str(row[1] or "").strip()
                        if sid and sname:
                            session_names[sid] = sname
                except sqlite3.Error:
                    pass

        if any(tok in ltbl for tok in ("user", "contact", "member", "profile")):
            id_col = _pick_col(cols, ("user_id", "userid", "uid", "sender_id", "id", "wxid"))
            name_col = _pick_col(cols, ("remark", "alias", "real_name", "name", "nick", "nickname", "display_name"))
            if id_col and name_col:
                try:
                    for row in conn.execute(f'SELECT "{id_col}", "{name_col}" FROM "{tbl}"'):
                        uid = str(row[0] or "").strip()
                        uname = str(row[1] or "").strip()
                        if uid and uname:
                            user_names[uid] = uname
                except sqlite3.Error:
                    pass

    return session_names, user_names


def read_plaintext_wecom_sqlite(
    db_path: str | Path,
    *,
    since_ts: int = 0,
    limit: int = 500,
    cfg: WeComConfig | None = None,
    extra_session_names: dict[str, str] | None = None,
    extra_user_names: dict[str, str] | None = None,
    source_mode: str = "wecom_local_db",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read messages from a WeCom plaintext or SQLCipher SQLite file via immutable shadow copy."""
    src = Path(db_path).expanduser()
    if not src.is_file():
        raise FileNotFoundError(f"找不到数据库文件：{src}")

    since_val = max(0, int(since_ts or 0))
    lim = max(1, int(limit or 500))
    session_names: dict[str, str] = dict(extra_session_names or {})
    user_names: dict[str, str] = dict(extra_user_names or {})
    records: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory(prefix="wecom_db_ro_") as tmp:
        tmp_dir = Path(tmp)

        # Load sibling session.db / user.db name maps if present in the same directory
        for sibling_name in ("session.db", "session_plain.db", "user.db", "user_plain.db", "contact.db"):
            sib = src.parent / sibling_name
            if sib.is_file() and sib.resolve() != src.resolve():
                try:
                    s_conn, _s_meta = _open_shadow_sqlite_readonly(sib, tmp_dir, cfg=cfg)
                    try:
                        s_map, u_map = _extract_name_maps_from_conn(s_conn)
                        session_names.update(s_map)
                        user_names.update(u_map)
                    finally:
                        s_conn.close()
                except Exception:
                    continue

        conn, meta = _open_shadow_sqlite_readonly(src, tmp_dir, cfg=cfg)
        try:
            s_map, u_map = _extract_name_maps_from_conn(conn)
            session_names.update(s_map)
            user_names.update(u_map)

            tables = _list_tables(conn)
            msg_tables = [
                t
                for t in tables
                if any(tok in t.lower() for tok in ("message", "msg", "chat_log", "chatlog"))
                and not t.lower().startswith("sqlite_")
            ]
            if not msg_tables:
                msg_tables = [t for t in tables if not t.lower().startswith("sqlite_")]

            for tbl in msg_tables:
                cols = _table_columns(conn, tbl)
                content_col = _pick_col(cols, ("content", "text", "msg_content", "body", "message", "strcontent"))
                if not content_col:
                    continue

                id_col = _pick_col(cols, ("msg_id", "msgid", "id", "seq", "svr_id", "local_id"))
                chat_col = _pick_col(cols, ("conv_id", "session_id", "chat_id", "room_id", "group_id", "conversation_id", "talker"))
                chat_name_col = _pick_col(cols, ("chat_name", "group_name", "room_name", "conv_name", "session_name"))
                sender_col = _pick_col(cols, ("sender_id", "from_user", "sender", "userid", "from_uid", "talker_id"))
                sender_name_col = _pick_col(cols, ("sender_name", "from_name", "sender_nick", "nick"))
                ts_col = _pick_col(cols, ("create_time", "timestamp", "send_time", "msg_time", "time", "created_at"))
                type_col = _pick_col(cols, ("chat_type", "conv_type", "room_type"))
                self_col = _pick_col(cols, ("is_self", "is_send", "from_me"))
                recall_col = _pick_col(cols, ("is_recalled", "recalled", "revoked", "is_deleted"))

                select_parts = [
                    f'"{content_col}" AS _content',
                    f'"{id_col}" AS _id' if id_col else "NULL AS _id",
                    f'"{chat_col}" AS _chat_id' if chat_col else "NULL AS _chat_id",
                    f'"{chat_name_col}" AS _chat_name' if chat_name_col else "NULL AS _chat_name",
                    f'"{sender_col}" AS _sender_id' if sender_col else "NULL AS _sender_id",
                    f'"{sender_name_col}" AS _sender_name' if sender_name_col else "NULL AS _sender_name",
                    f'"{ts_col}" AS _ts' if ts_col else "NULL AS _ts",
                    f'"{type_col}" AS _chat_type' if type_col else "NULL AS _chat_type",
                    f'"{self_col}" AS _is_self' if self_col else "0 AS _is_self",
                    f'"{recall_col}" AS _recalled' if recall_col else "0 AS _recalled",
                ]
                order_clause = f'ORDER BY "{ts_col}" DESC' if ts_col else ""
                sql = f'SELECT {", ".join(select_parts)} FROM "{tbl}" {order_clause} LIMIT ?'

                rows = conn.execute(sql, (lim * 2,)).fetchall()

                for r in rows:
                    if r["_recalled"] in (1, True, "1", "true", "True"):
                        continue
                    raw_content = r["_content"]
                    if isinstance(raw_content, (bytes, bytearray)):
                        text = raw_content.decode("utf-8", errors="ignore").strip()
                    else:
                        text = str(raw_content or "").strip()
                    if not text:
                        continue

                    ts = _coerce_timestamp(r["_ts"], default_ts=0)
                    if since_val > 0 and ts > 0 and ts < since_val:
                        continue

                    chat_id = str(r["_chat_id"] or "").strip()
                    sender_id = str(r["_sender_id"] or "").strip()
                    chat_name = (
                        str(r["_chat_name"] or "").strip()
                        or session_names.get(chat_id, "")
                        or (f"企微群聊 {chat_id}" if chat_id else src.stem)
                    )
                    sender_name = (
                        str(r["_sender_name"] or "").strip()
                        or user_names.get(sender_id, "")
                        or sender_id
                        or "企业成员"
                    )

                    raw_ctype = str(r["_chat_type"] or "").strip().lower()
                    if raw_ctype in ("private", "single", "c2c", "0"):
                        chat_type = "private"
                    elif raw_ctype in ("app", "bot", "2"):
                        chat_type = "app"
                    else:
                        chat_type = "group" if (chat_id or chat_name) else "private"

                    raw_id = str(r["_id"] or "").strip()
                    msg_id = f"wdb_{tbl}_{raw_id}" if raw_id else ""

                    records.append(
                        normalize_wecom_record(
                            {
                                "msg_id": msg_id,
                                "source_mode": source_mode,
                                "chat_type": chat_type,
                                "chat_id": chat_id or chat_name,
                                "chat_name": chat_name,
                                "sender_id": sender_id or sender_name,
                                "sender_name": sender_name,
                                "timestamp": ts,
                                "text": text,
                                "is_self": bool(r["_is_self"]),
                            },
                            default_source_mode=source_mode,
                        )
                    )
        finally:
            conn.close()

    records.sort(key=lambda m: (int(m["timestamp"]), str(m["msg_id"])))
    return records[-lim:], meta


class WeComDropReader:
    """Read-only folder scanner for exported WeCom chat logs (`.json/.jsonl/.txt/.csv/.db`)."""

    SUPPORTED_EXTS = frozenset({".json", ".jsonl", ".ndjson", ".txt", ".csv", ".db", ".sqlite"})

    def __init__(self, drop_dir: Path | str, *, cfg: WeComConfig | None = None) -> None:
        self.drop_dir = Path(drop_dir).expanduser()
        self.cfg = cfg

    def list_files(self) -> list[Path]:
        if not self.drop_dir.is_dir():
            return []
        return [item for item in sorted(self.drop_dir.iterdir())
                if item.is_file() and item.suffix.lower() in self.SUPPORTED_EXTS]

    def _read_text_with_fallback(self, path: Path) -> str:
        raw = path.read_bytes()
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")

    def _read_json_file(self, path: Path) -> list[dict[str, Any]]:
        content = self._read_text_with_fallback(path).strip()
        if not content:
            return []
        data = json.loads(content)
        records = parse_wecom_webhook_json(data)
        for rec in records:
            rec["source_mode"] = "wecom_drop"
            if not rec.get("chat_name") or rec["chat_name"].startswith("企微群聊 wecom_default"):
                rec["chat_name"] = path.stem
                rec["group_name"] = path.stem
        return records

    def _read_jsonl_file(self, path: Path, batch: FetchBatch, index: int) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for line in self._read_text_with_fallback(path).splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                batch.fail(f"drop_jsonl[{index}]", exc)
                continue
            for rec in parse_wecom_webhook_json(obj):
                rec["source_mode"] = "wecom_drop"
                records.append(rec)
        return records

    def _read_txt_file(self, path: Path) -> list[dict[str, Any]]:
        content = self._read_text_with_fallback(path)
        fallback_ts = int(path.stat().st_mtime)
        return parse_wecom_clipboard_text(
            content,
            default_chat=path.stem,
            default_ts=fallback_ts,
            source_mode="wecom_drop",
        )

    def _read_csv_file(self, path: Path) -> list[dict[str, Any]]:
        content = self._read_text_with_fallback(path)
        reader = csv.DictReader(content.splitlines())
        records: list[dict[str, Any]] = []
        fallback_ts = int(path.stat().st_mtime)
        for idx, row in enumerate(reader):
            if not isinstance(row, dict):
                continue
            lower = {str(k or "").strip().lower(): str(v or "").strip() for k, v in row.items()}
            text = (
                lower.get("content")
                or lower.get("text")
                or lower.get("message")
                or lower.get("内容")
                or lower.get("消息")
                or ""
            )
            if not text:
                continue
            sender = (
                lower.get("sender_name")
                or lower.get("sender")
                or lower.get("from")
                or lower.get("发送人")
                or lower.get("姓名")
                or "企业成员"
            )
            chat = (
                lower.get("chat_name")
                or lower.get("group_name")
                or lower.get("chat")
                or lower.get("群聊")
                or lower.get("会话")
                or path.stem
            )
            ts = _coerce_timestamp(
                lower.get("timestamp")
                or lower.get("time")
                or lower.get("create_time")
                or lower.get("时间")
                or lower.get("日期"),
                default_ts=fallback_ts + idx,
            )
            msg_id = lower.get("msg_id") or lower.get("id") or ""
            if not msg_id:
                digest = hashlib.sha1(
                    f"csv|{path.name}|{idx}|{chat}|{sender}|{ts}|{text}".encode("utf-8", errors="ignore")
                ).hexdigest()[:16]
                msg_id = f"wdrop_{digest}"
            records.append(
                normalize_wecom_record(
                    {
                        "msg_id": msg_id,
                        "source_mode": "wecom_drop",
                        "chat_type": "group",
                        "chat_id": lower.get("chat_id") or chat,
                        "chat_name": chat,
                        "sender_id": lower.get("sender_id") or sender,
                        "sender_name": sender,
                        "timestamp": ts,
                        "text": text,
                    },
                    default_source_mode="wecom_drop",
                )
            )
        return records

    def test_connection(self) -> dict[str, Any]:
        files = self.list_files()
        return {
            "ok": self.drop_dir.is_dir(),
            "source_mode": "wecom_drop",
            "drop_dir": str(self.drop_dir),
            "file_count": len(files),
            "files": [f.name for f in files[:20]],
            "message": (
                f"导出投递目录就绪（发现 {len(files)} 个文件）：{self.drop_dir}"
                if self.drop_dir.is_dir()
                else f"导出投递目录尚未创建：{self.drop_dir}"
            ),
        }

    def fetch_recent_messages(self, *, since_ts: int = 0, limit: int = 500) -> FetchBatch[dict[str, Any]]:
        since_val = max(0, int(since_ts or 0))
        lim = max(1, int(limit or 500))
        batch = FetchBatch[dict[str, Any]]()
        deduped = {}
        for index, file_path in enumerate(self.list_files(), 1):
            ext = file_path.suffix.lower()
            before = len(batch.failures)
            try:
                if ext == ".json":
                    recs = self._read_json_file(file_path)
                elif ext in (".jsonl", ".ndjson"):
                    recs = self._read_jsonl_file(file_path, batch, index)
                elif ext == ".txt":
                    recs = self._read_txt_file(file_path)
                elif ext == ".csv":
                    recs = self._read_csv_file(file_path)
                elif ext in (".db", ".sqlite"):
                    recs, _meta = read_plaintext_wecom_sqlite(
                        file_path,
                        since_ts=since_val,
                        limit=lim,
                        cfg=self.cfg,
                        source_mode="wecom_drop",
                    )
                    if _meta.get("bad_pages"):
                        batch.fail(f"drop_file[{index}]", sqlite3.DatabaseError())
                else:
                    recs = []
                for r in recs:
                    ts = int(r.get("timestamp") or 0)
                    if not (0 < ts < since_val):
                        deduped[str(r["msg_id"])] = r
                if len(batch.failures) == before:
                    batch.completed += 1
            except Exception as exc:
                batch.fail(f"drop_file[{index}]", exc)

        batch.extend(sorted(deduped.values(), key=lambda m: (int(m["timestamp"]), str(m["msg_id"])))[-lim:])
        return batch


class WeComLocalDBReader:
    """Unified read-only reader for WXWork local SQLite DBs (`message.db`, etc.)."""

    def __init__(self, config: WeComConfig | dict[str, Any] | None = None) -> None:
        self.config = (
            config
            if isinstance(config, WeComConfig)
            else WeComConfig.from_dict(config) if isinstance(config, dict) else WeComConfig()
        )

    def _candidate_db_files(self) -> list[Path]:
        raw_dir = self.config.wxwork_data_dir.strip()
        if raw_dir:
            p = Path(raw_dir).expanduser()
            if p.is_file():
                return [p]
            if p.is_dir():
                found = list(p.glob("*.db")) + list(p.glob("*.sqlite"))
                # Prioritize message*.db and plaintext DBs first
                found.sort(
                    key=lambda f: (
                        0 if "message" in f.name.lower() or "msg" in f.name.lower() else 1,
                        f.name.lower(),
                    )
                )
                return [f for f in found if f.is_file()]
            return []

        accounts = discover_wxwork_accounts()
        out: list[Path] = []
        for acct in accounts:
            for item in acct.get("db_files") or []:
                lname = str(item.get("name") or "").lower()
                if any(k in lname for k in ("message", "msg")) or item.get("is_plaintext"):
                    out.append(Path(item["path"]))
        return out

    def test_connection(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        candidates = self._candidate_db_files()
        if not candidates:
            return {
                "ok": False,
                "source_mode": "wecom_local_db",
                "latency_ms": int((time.perf_counter() - t0) * 1000),
                "message": "未检测到可读的本地企业微信数据库（WXWork/Data）。可使用官方回调网关、wecom_drop 导出目录或粘贴导入。",
            }

        last_err = ""
        for db_file in candidates:
            try:
                msgs, meta = read_plaintext_wecom_sqlite(db_file, since_ts=0, limit=50, cfg=self.config)
                latency_ms = int((time.perf_counter() - t0) * 1000)
                return {
                    "ok": True,
                    "source_mode": "wecom_local_db",
                    "decrypt_mode": meta.get("mode", "plaintext"),
                    "source_path": str(db_file),
                    "sample_count": len(msgs),
                    "latency_ms": latency_ms,
                    "message": (
                        f"本地企微数据库只读连接成功（模式={meta.get('mode', 'plaintext')}，"
                        f"采样 {len(msgs)} 条消息，耗时 {latency_ms} ms）。"
                    ),
                }
            except Exception as exc:
                last_err = error_kind(exc)

        return {
            "ok": False,
            "source_mode": "wecom_local_db",
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "message": f"本地企微数据库暂不可读（{last_err}）。如为加密库请填写 db_key，或改用回调网关 / wecom_drop / 复制粘贴。",
        }

    def fetch_recent_messages(self, *, since_ts: int = 0, limit: int = 500) -> FetchBatch[dict[str, Any]]:
        lim = max(1, int(limit or 500))
        all_msgs: dict[str, dict[str, Any]] = {}
        batch = FetchBatch[dict[str, Any]]()
        for index, db_file in enumerate(self._candidate_db_files(), 1):
            lname = db_file.name.lower()
            if lname in ("session.db", "session_plain.db", "user.db", "user_plain.db", "contact.db"):
                continue
            try:
                recs, _meta = read_plaintext_wecom_sqlite(
                    db_file,
                    since_ts=since_ts,
                    limit=lim,
                    cfg=self.config,
                )
                if _meta.get("bad_pages"):
                    batch.fail(f"local_db[{index}]", sqlite3.DatabaseError())
                for r in recs:
                    all_msgs[str(r["msg_id"])] = r
                batch.completed += 1
            except Exception as exc:
                batch.fail(f"local_db[{index}]", exc)
        if not batch.completed and not batch.failures and (self.config.wxwork_data_dir or self.config.source_mode == "local_db"):
            batch.fail("local_db", FileNotFoundError())
        batch.extend(sorted(all_msgs.values(), key=lambda m: (int(m["timestamp"]), str(m["msg_id"])))[-lim:])
        return batch


__all__ = [
    "discover_wxwork_accounts",
    "create_encrypted_test_wecom_db",
    "decrypt_wecom_sqlcipher_db",
    "read_plaintext_wecom_sqlite",
    "WeComDropReader",
    "WeComLocalDBReader",
]
