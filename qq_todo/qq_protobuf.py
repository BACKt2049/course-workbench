"""Zero-dependency pure-Python Protobuf wire-format parser for QQNT message BLOBs.

Decodes:
- Column `[40800]` (`MsgBody` / MsgElement list) -> clean UTF-8 text, `@` mentions,
  file attachments, and Ark card prompts without binary garbage.
- Column `[40600]` (recall flag BLOB) -> boolean recall status.
- Includes `encode_simple_pb40800()` for clean deterministic unit tests.
"""

from __future__ import annotations

import json
import re
from typing import Any

# Common QQNT MsgElement protobuf field numbers
FIELD_ELEM_TYPE = 45002
FIELD_TEXT_CONTENT = 45101
FIELD_AT_TYPE = 45102
FIELD_AT_UID = 45103
FIELD_AT_DISPLAY = 45104
FIELD_AT_NT_UID = 45105
FIELD_PIC_NAME = 45401
FIELD_FILE_NAME = 45402
FIELD_ARK_DATA = 47901

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PURE_ID_RE = re.compile(r"^(?:u_[A-Za-z0-9_\-]{8,}|[0-9a-fA-F]{16,}|[A-Za-z0-9+/=]{28,})$")
_WS_RE = re.compile(r"[ \t\u3000]+")


def _encode_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        to_write = value & 0x7F
        value >>= 7
        if value:
            out.append(to_write | 0x80)
        else:
            out.append(to_write)
            break
    return bytes(out)


def _encode_tag(field_num: int, wire_type: int) -> bytes:
    return _encode_varint((field_num << 3) | (wire_type & 0x07))


def _encode_bytes_field(field_num: int, payload: bytes) -> bytes:
    return _encode_tag(field_num, 2) + _encode_varint(len(payload)) + payload


def _encode_varint_field(field_num: int, value: int) -> bytes:
    return _encode_tag(field_num, 0) + _encode_varint(value)


def _read_varint(buf: bytes, pos: int) -> tuple[int, int] | None:
    result = 0
    shift = 0
    n = len(buf)
    steps = 0
    while pos < n and steps < 10:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        steps += 1
    return None


def parse_protobuf_fields(buf: bytes) -> list[tuple[int, int, Any]]:
    """Parse raw protobuf wire bytes into a list of `(field_num, wire_type, value)`.

    Stops safely on malformed trailing bytes instead of raising.
    """
    fields: list[tuple[int, int, Any]] = []
    pos = 0
    n = len(buf)
    while pos < n:
        tag_res = _read_varint(buf, pos)
        if tag_res is None:
            break
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            break

        if wire_type == 0:  # varint
            val_res = _read_varint(buf, pos)
            if val_res is None:
                break
            val, pos = val_res
            fields.append((field_num, 0, val))
        elif wire_type == 1:  # 64-bit fixed
            if pos + 8 > n:
                break
            fields.append((field_num, 1, buf[pos : pos + 8]))
            pos += 8
        elif wire_type == 2:  # length-delimited
            len_res = _read_varint(buf, pos)
            if len_res is None:
                break
            length, pos = len_res
            if length < 0 or pos + length > n:
                break
            fields.append((field_num, 2, buf[pos : pos + length]))
            pos += length
        elif wire_type == 3:  # start group (deprecated)
            continue
        elif wire_type == 4:  # end group (deprecated)
            continue
        elif wire_type == 5:  # 32-bit fixed
            if pos + 4 > n:
                break
            fields.append((field_num, 5, buf[pos : pos + 4]))
            pos += 4
        else:
            break
    return fields


def _try_decode_clean_utf8(payload: bytes) -> str:
    if not payload:
        return ""
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return ""
    if "\ufffd" in text or _CONTROL_CHAR_RE.search(text):
        return ""
    text = text.strip()
    if not text:
        return ""
    return text


def _looks_like_human_text(text: str) -> bool:
    if not text:
        return False
    if _PURE_ID_RE.match(text):
        return False
    # Reject raw filesystem / cache paths or binary-looking strings
    if text.startswith(("/", "\\")) and len(text) > 20 and " " not in text:
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    if printable / max(1, len(text)) < 0.9:
        return False
    # Accept CJK, punctuation, or meaningful ASCII words
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in text)
    if has_cjk:
        return True
    has_alnum = any(ch.isalnum() for ch in text)
    return has_alnum and len(text) >= 2


def _extract_ark_summary(text: str) -> str:
    if not (text.startswith("{") and text.endswith("}")):
        return ""
    try:
        obj = json.loads(text)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    parts: list[str] = []
    prompt = str(obj.get("prompt") or "").strip()
    if prompt:
        parts.append(prompt)
    meta = obj.get("meta")
    if isinstance(meta, dict):
        for sub in meta.values():
            if isinstance(sub, dict):
                title = str(sub.get("title") or "").strip()
                desc = str(sub.get("desc") or "").strip()
                if title and title not in parts:
                    parts.append(title)
                if desc and desc not in parts and desc != title:
                    parts.append(desc)
                break
    return " ".join(parts).strip()


def _parse_known_qqnt(buf: bytes, out_parts: list[str], depth: int = 0) -> None:
    if depth > 6 or not buf:
        return
    fields = parse_protobuf_fields(buf)
    if not fields:
        return

    elem_type: int | None = None
    elem_texts: list[str] = []
    at_targets: list[str] = []
    file_names: list[str] = []
    nested_blobs: list[bytes] = []

    for fnum, wtype, val in fields:
        if fnum == FIELD_ELEM_TYPE and wtype == 0:
            elem_type = int(val)
        elif fnum == FIELD_TEXT_CONTENT and wtype == 2:
            txt = _try_decode_clean_utf8(val)
            if txt:
                elem_texts.append(txt)
        elif fnum == FIELD_AT_DISPLAY and wtype == 2:
            mention = _try_decode_clean_utf8(val)
            if mention:
                at_targets.append(mention if mention.startswith("@") else f"@{mention}")
        elif fnum == FIELD_FILE_NAME and wtype == 2:
            fname = _try_decode_clean_utf8(val)
            if fname and not _PURE_ID_RE.match(fname):
                file_names.append(fname)
        elif fnum == FIELD_ARK_DATA and wtype == 2:
            ark_raw = _try_decode_clean_utf8(val)
            ark_txt = _extract_ark_summary(ark_raw)
            if ark_txt:
                elem_texts.append(ark_txt)
        elif wtype == 2 and len(val) >= 2:
            # Recurse into container/element submessages (e.g. repeated field 40800 / 1 / 2)
            nested_blobs.append(val)

    # Emit structured results for this element level
    if elem_texts:
        joined = "".join(elem_texts)
        for target in at_targets:
            if target not in joined:
                out_parts.append(target)
        out_parts.append(joined)
    else:
        for target in at_targets:
            out_parts.append(target)

    for fname in file_names:
        out_parts.append(f"[文件: {fname}]")

    if elem_type == 2 and not elem_texts and not file_names:
        out_parts.append("[图片]")
    elif elem_type == 4 and not elem_texts:
        out_parts.append("[语音]")
    elif elem_type == 5 and not elem_texts:
        out_parts.append("[视频]")

    for sub in nested_blobs:
        # Skip descending into payloads that are clearly plain human text already parsed
        if sub and len(sub) >= 2:
            _parse_known_qqnt(sub, out_parts, depth + 1)


def _wire_fallback(buf: bytes, out_parts: list[str], depth: int = 0) -> None:
    """Recursively collect clean human-readable UTF-8 strings from unknown nested protobufs."""
    if depth > 6 or not buf:
        return
    fields = parse_protobuf_fields(buf)
    if not fields:
        return
    for _fnum, wtype, val in fields:
        if wtype != 2 or not val:
            continue
        # Try treating as nested message first if it parses cleanly into multiple/nested fields
        sub_fields = parse_protobuf_fields(val)
        reconstructed = _estimate_consumed_bytes(val)
        if sub_fields and reconstructed == len(val) and any(
            ft in (0, 2) for _, ft, _ in sub_fields
        ):
            before = len(out_parts)
            _wire_fallback(val, out_parts, depth + 1)
            if len(out_parts) > before:
                continue

        txt = _try_decode_clean_utf8(val)
        if not txt:
            continue
        ark = _extract_ark_summary(txt)
        if ark:
            out_parts.append(ark)
        elif _looks_like_human_text(txt):
            out_parts.append(txt)


def _estimate_consumed_bytes(buf: bytes) -> int:
    pos = 0
    n = len(buf)
    while pos < n:
        tag_res = _read_varint(buf, pos)
        if tag_res is None:
            return -1
        tag, pos = tag_res
        field_num = tag >> 3
        wire_type = tag & 0x07
        if field_num <= 0:
            return -1
        if wire_type == 0:
            val_res = _read_varint(buf, pos)
            if val_res is None:
                return -1
            _, pos = val_res
        elif wire_type == 1:
            if pos + 8 > n:
                return -1
            pos += 8
        elif wire_type == 2:
            len_res = _read_varint(buf, pos)
            if len_res is None:
                return -1
            length, pos = len_res
            if length < 0 or pos + length > n:
                return -1
            pos += length
        elif wire_type == 5:
            if pos + 4 > n:
                return -1
            pos += 4
        else:
            return -1
    return pos


def extract_text_from_pb40800(blob: bytes | memoryview | str | None) -> str:
    """Extract clean UTF-8 text, `@` mentions, and file names from QQNT `[40800]` BLOB."""
    if blob is None:
        return ""
    if isinstance(blob, str):
        return blob.strip()
    if isinstance(blob, memoryview):
        blob = bytes(blob)
    if not isinstance(blob, (bytes, bytearray)) or not blob:
        return ""
    raw = bytes(blob)

    parts: list[str] = []
    _parse_known_qqnt(raw, parts)

    if not parts:
        _wire_fallback(raw, parts)

    if not parts:
        # Plain UTF-8 text stored directly without protobuf wrapper
        plain = _try_decode_clean_utf8(raw)
        if _looks_like_human_text(plain):
            parts.append(plain)

    # Deduplicate consecutive identical tokens and join cleanly
    cleaned: list[str] = []
    for p in parts:
        item = _WS_RE.sub(" ", p.replace("\r\n", "\n").replace("\r", "\n")).strip()
        if not item:
            continue
        if cleaned and cleaned[-1] == item:
            continue
        cleaned.append(item)

    return " ".join(cleaned).strip()


def is_recalled_pb40600(blob: bytes | memoryview | int | str | None) -> bool:
    """Detect whether QQNT `[40600]` recall flag BLOB indicates a recalled message."""
    if blob is None:
        return False
    if isinstance(blob, bool):
        return blob
    if isinstance(blob, int):
        return blob != 0
    if isinstance(blob, str):
        val = blob.strip().lower()
        return bool(val) and val not in ("0", "false", "none", "null")
    if isinstance(blob, memoryview):
        blob = bytes(blob)
    if not isinstance(blob, (bytes, bytearray)) or len(blob) == 0:
        return False
    raw = bytes(blob)
    if all(b == 0 for b in raw):
        return False
    fields = parse_protobuf_fields(raw)
    if fields:
        for _fnum, wtype, val in fields:
            if wtype == 0 and int(val) != 0:
                return True
            if wtype == 2 and len(val) > 0 and any(b != 0 for b in val):
                return True
            if wtype in (1, 5) and any(b != 0 for b in val):
                return True
        return False
    return True


def encode_simple_pb40800(
    text: str,
    *,
    at_targets: list[str] | None = None,
    file_name: str = "",
) -> bytes:
    """Encode a valid QQNT `[40800]` MsgBody protobuf BLOB for unit tests."""
    chunks: list[bytes] = []

    if text or at_targets:
        elem = bytearray()
        elem.extend(_encode_varint_field(FIELD_ELEM_TYPE, 1))
        if at_targets:
            elem.extend(_encode_varint_field(FIELD_AT_TYPE, 2))
            for target in at_targets:
                clean_t = str(target or "").strip()
                if clean_t:
                    elem.extend(_encode_bytes_field(FIELD_AT_DISPLAY, clean_t.encode("utf-8")))
        if text:
            elem.extend(_encode_bytes_field(FIELD_TEXT_CONTENT, str(text).encode("utf-8")))
        chunks.append(_encode_bytes_field(40800, bytes(elem)))

    if file_name:
        file_elem = bytearray()
        file_elem.extend(_encode_varint_field(FIELD_ELEM_TYPE, 3))
        file_elem.extend(_encode_bytes_field(FIELD_FILE_NAME, str(file_name).encode("utf-8")))
        chunks.append(_encode_bytes_field(40800, bytes(file_elem)))

    return b"".join(chunks)
