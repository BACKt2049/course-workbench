"""Spec-compliant WXBizMsgCrypt implementation for WeCom (企业微信) Callback API.

Implements:
- Sorted SHA1 signature generation and constant-time verification (`verify_signature`)
- Official WeCom AES-256-CBC message encryption & decryption with:
  - PKCS#7 32-byte block padding
  - 16-byte random prefix + 4-byte network-order msg length + UTF-8 msg + CorpID
- Automatic fast-path via `cryptography` or `pycryptodome`, WITH a 100% pure-Python
  stdlib FIPS-197 AES-256-CBC fallback so WeCom crypto works on any fresh Python install.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import struct
import time
import xml.etree.ElementTree as ET
from typing import Final

WECOM_BLOCK_SIZE: Final[int] = 32


class WeComCryptoError(ValueError):
    """Raised when WeCom signature verification, key decoding, or AES decryption fails."""


# ============================================================================
# 100% Pure-Python Stdlib FIPS-197 AES-256-CBC Implementation
# ============================================================================

_SBOX: Final[tuple[int, ...]] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX: Final[tuple[int, ...]] = tuple(
    _SBOX.index(i) for i in range(256)
)

_RCON: Final[tuple[int, ...]] = (
    0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36,
)


def _xtime(a: int) -> int:
    return (((a << 1) ^ 0x1B) & 0xFF) if (a & 0x80) else ((a << 1) & 0xFF)


def _gmul(a: int, b: int) -> int:
    res = 0
    while b:
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


_MUL2: Final[tuple[int, ...]] = tuple(_gmul(i, 2) for i in range(256))
_MUL3: Final[tuple[int, ...]] = tuple(_gmul(i, 3) for i in range(256))
_MUL9: Final[tuple[int, ...]] = tuple(_gmul(i, 9) for i in range(256))
_MUL11: Final[tuple[int, ...]] = tuple(_gmul(i, 11) for i in range(256))
_MUL13: Final[tuple[int, ...]] = tuple(_gmul(i, 13) for i in range(256))
_MUL14: Final[tuple[int, ...]] = tuple(_gmul(i, 14) for i in range(256))


class _PurePythonAES256:
    """Exact FIPS-197 AES-256 block cipher (Nk=8, Nb=4, Nr=14) in pure Python stdlib."""

    __slots__ = ("_round_keys",)

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise WeComCryptoError(f"AES-256 key must be 32 bytes, got {len(key)}")
        self._round_keys = self._expand_key(key)

    @staticmethod
    def _expand_key(key: bytes) -> list[list[int]]:
        # 60 32-bit words -> 15 round keys of 16 bytes each (column-major state layout)
        words: list[list[int]] = [list(key[i : i + 4]) for i in range(0, 32, 4)]
        rcon_idx = 1
        for i in range(8, 60):
            temp = list(words[i - 1])
            if i % 8 == 0:
                temp = [_SBOX[temp[1]], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
                temp[0] ^= _RCON[rcon_idx]
                rcon_idx += 1
            elif i % 8 == 4:
                temp = [_SBOX[b] for b in temp]
            prev = words[i - 8]
            words.append([prev[j] ^ temp[j] for j in range(4)])

        round_keys: list[list[int]] = []
        for r in range(15):
            rk: list[int] = []
            for c in range(4):
                rk.extend(words[r * 4 + c])
            round_keys.append(rk)
        return round_keys

    def encrypt_block(self, block: bytes) -> bytes:
        s = list(block)
        rk0 = self._round_keys[0]
        for i in range(16):
            s[i] ^= rk0[i]

        sbox = _SBOX
        mul2 = _MUL2
        mul3 = _MUL3

        for r in range(1, 14):
            # SubBytes + ShiftRows (column-major: index = col*4 + row)
            t0, t1, t2, t3 = sbox[s[0]], sbox[s[5]], sbox[s[10]], sbox[s[15]]
            t4, t5, t6, t7 = sbox[s[4]], sbox[s[9]], sbox[s[14]], sbox[s[3]]
            t8, t9, t10, t11 = sbox[s[8]], sbox[s[13]], sbox[s[2]], sbox[s[7]]
            t12, t13, t14, t15 = sbox[s[12]], sbox[s[1]], sbox[s[6]], sbox[s[11]]

            rk = self._round_keys[r]
            # MixColumns + AddRoundKey
            s[0] = (mul2[t0] ^ mul3[t1] ^ t2 ^ t3) ^ rk[0]
            s[1] = (t0 ^ mul2[t1] ^ mul3[t2] ^ t3) ^ rk[1]
            s[2] = (t0 ^ t1 ^ mul2[t2] ^ mul3[t3]) ^ rk[2]
            s[3] = (mul3[t0] ^ t1 ^ t2 ^ mul2[t3]) ^ rk[3]

            s[4] = (mul2[t4] ^ mul3[t5] ^ t6 ^ t7) ^ rk[4]
            s[5] = (t4 ^ mul2[t5] ^ mul3[t6] ^ t7) ^ rk[5]
            s[6] = (t4 ^ t5 ^ mul2[t6] ^ mul3[t7]) ^ rk[6]
            s[7] = (mul3[t4] ^ t5 ^ t6 ^ mul2[t7]) ^ rk[7]

            s[8] = (mul2[t8] ^ mul3[t9] ^ t10 ^ t11) ^ rk[8]
            s[9] = (t8 ^ mul2[t9] ^ mul3[t10] ^ t11) ^ rk[9]
            s[10] = (t8 ^ t9 ^ mul2[t10] ^ mul3[t11]) ^ rk[10]
            s[11] = (mul3[t8] ^ t9 ^ t10 ^ mul2[t11]) ^ rk[11]

            s[12] = (mul2[t12] ^ mul3[t13] ^ t14 ^ t15) ^ rk[12]
            s[13] = (t12 ^ mul2[t13] ^ mul3[t14] ^ t15) ^ rk[13]
            s[14] = (t12 ^ t13 ^ mul2[t14] ^ mul3[t15]) ^ rk[14]
            s[15] = (mul3[t12] ^ t13 ^ t14 ^ mul2[t15]) ^ rk[15]

        # Final round (no MixColumns)
        rk14 = self._round_keys[14]
        out = bytes(
            (
                sbox[s[0]] ^ rk14[0],
                sbox[s[5]] ^ rk14[1],
                sbox[s[10]] ^ rk14[2],
                sbox[s[15]] ^ rk14[3],
                sbox[s[4]] ^ rk14[4],
                sbox[s[9]] ^ rk14[5],
                sbox[s[14]] ^ rk14[6],
                sbox[s[3]] ^ rk14[7],
                sbox[s[8]] ^ rk14[8],
                sbox[s[13]] ^ rk14[9],
                sbox[s[2]] ^ rk14[10],
                sbox[s[7]] ^ rk14[11],
                sbox[s[12]] ^ rk14[12],
                sbox[s[1]] ^ rk14[13],
                sbox[s[6]] ^ rk14[14],
                sbox[s[11]] ^ rk14[15],
            )
        )
        return out

    def decrypt_block(self, block: bytes) -> bytes:
        s = list(block)
        rk14 = self._round_keys[14]
        for i in range(16):
            s[i] ^= rk14[i]

        inv_sbox = _INV_SBOX
        mul9 = _MUL9
        mul11 = _MUL11
        mul13 = _MUL13
        mul14 = _MUL14

        for r in range(13, 0, -1):
            # InvShiftRows + InvSubBytes + AddRoundKey
            rk = self._round_keys[r]
            t0 = inv_sbox[s[0]] ^ rk[0]
            t1 = inv_sbox[s[13]] ^ rk[1]
            t2 = inv_sbox[s[10]] ^ rk[2]
            t3 = inv_sbox[s[7]] ^ rk[3]

            t4 = inv_sbox[s[4]] ^ rk[4]
            t5 = inv_sbox[s[1]] ^ rk[5]
            t6 = inv_sbox[s[14]] ^ rk[6]
            t7 = inv_sbox[s[11]] ^ rk[7]

            t8 = inv_sbox[s[8]] ^ rk[8]
            t9 = inv_sbox[s[5]] ^ rk[9]
            t10 = inv_sbox[s[2]] ^ rk[10]
            t11 = inv_sbox[s[15]] ^ rk[11]

            t12 = inv_sbox[s[12]] ^ rk[12]
            t13 = inv_sbox[s[9]] ^ rk[13]
            t14 = inv_sbox[s[6]] ^ rk[14]
            t15 = inv_sbox[s[3]] ^ rk[15]

            # InvMixColumns
            s[0] = mul14[t0] ^ mul11[t1] ^ mul13[t2] ^ mul9[t3]
            s[1] = mul9[t0] ^ mul14[t1] ^ mul11[t2] ^ mul13[t3]
            s[2] = mul13[t0] ^ mul9[t1] ^ mul14[t2] ^ mul11[t3]
            s[3] = mul11[t0] ^ mul13[t1] ^ mul9[t2] ^ mul14[t3]

            s[4] = mul14[t4] ^ mul11[t5] ^ mul13[t6] ^ mul9[t7]
            s[5] = mul9[t4] ^ mul14[t5] ^ mul11[t6] ^ mul13[t7]
            s[6] = mul13[t4] ^ mul9[t5] ^ mul14[t6] ^ mul11[t7]
            s[7] = mul11[t4] ^ mul13[t5] ^ mul9[t6] ^ mul14[t7]

            s[8] = mul14[t8] ^ mul11[t9] ^ mul13[t10] ^ mul9[t11]
            s[9] = mul9[t8] ^ mul14[t9] ^ mul11[t10] ^ mul13[t11]
            s[10] = mul13[t8] ^ mul9[t9] ^ mul14[t10] ^ mul11[t11]
            s[11] = mul11[t8] ^ mul13[t9] ^ mul9[t10] ^ mul14[t11]

            s[12] = mul14[t12] ^ mul11[t13] ^ mul13[t14] ^ mul9[t15]
            s[13] = mul9[t12] ^ mul14[t13] ^ mul11[t14] ^ mul13[t15]
            s[14] = mul13[t12] ^ mul9[t13] ^ mul14[t14] ^ mul11[t15]
            s[15] = mul11[t12] ^ mul13[t13] ^ mul9[t14] ^ mul14[t15]

        rk0 = self._round_keys[0]
        return bytes(
            (
                inv_sbox[s[0]] ^ rk0[0],
                inv_sbox[s[13]] ^ rk0[1],
                inv_sbox[s[10]] ^ rk0[2],
                inv_sbox[s[7]] ^ rk0[3],
                inv_sbox[s[4]] ^ rk0[4],
                inv_sbox[s[1]] ^ rk0[5],
                inv_sbox[s[14]] ^ rk0[6],
                inv_sbox[s[11]] ^ rk0[7],
                inv_sbox[s[8]] ^ rk0[8],
                inv_sbox[s[5]] ^ rk0[9],
                inv_sbox[s[2]] ^ rk0[10],
                inv_sbox[s[15]] ^ rk0[11],
                inv_sbox[s[12]] ^ rk0[12],
                inv_sbox[s[9]] ^ rk0[13],
                inv_sbox[s[6]] ^ rk0[14],
                inv_sbox[s[3]] ^ rk0[15],
            )
        )


def _pure_aes256_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    if len(iv) != 16:
        raise WeComCryptoError(f"AES CBC IV must be 16 bytes, got {len(iv)}")
    if len(plaintext) % 16 != 0:
        raise WeComCryptoError("AES CBC plaintext length must be a multiple of 16 bytes")
    cipher = _PurePythonAES256(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(plaintext), 16):
        blk = plaintext[offset : offset + 16]
        xored = bytes(blk[i] ^ prev[i] for i in range(16))
        enc = cipher.encrypt_block(xored)
        out.extend(enc)
        prev = enc
    return bytes(out)


def _pure_aes256_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    if len(iv) != 16:
        raise WeComCryptoError(f"AES CBC IV must be 16 bytes, got {len(iv)}")
    if len(ciphertext) == 0 or len(ciphertext) % 16 != 0:
        raise WeComCryptoError("AES CBC ciphertext length must be a non-zero multiple of 16 bytes")
    cipher = _PurePythonAES256(key)
    out = bytearray()
    prev = iv
    for offset in range(0, len(ciphertext), 16):
        blk = ciphertext[offset : offset + 16]
        dec = cipher.decrypt_block(blk)
        out.extend(bytes(dec[i] ^ prev[i] for i in range(16)))
        prev = blk
    return bytes(out)


def aes256_cbc_encrypt(
    key: bytes,
    iv: bytes,
    plaintext: bytes,
    *,
    force_pure_python: bool = False,
) -> bytes:
    """Encrypt 16-byte-aligned plaintext with AES-256-CBC (native fast-path + pure-Python fallback)."""
    if len(key) != 32:
        raise WeComCryptoError(f"AES-256 key must be 32 bytes, got {len(key)}")
    if len(iv) != 16:
        raise WeComCryptoError(f"AES-256 IV must be 16 bytes, got {len(iv)}")
    if len(plaintext) % 16 != 0:
        raise WeComCryptoError("Plaintext length must be a multiple of 16 bytes")

    if not force_pure_python:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            return enc.update(plaintext) + enc.finalize()
        except Exception:
            pass
        try:
            from Crypto.Cipher import AES  # type: ignore

            return AES.new(key, AES.MODE_CBC, iv).encrypt(plaintext)
        except Exception:
            pass

    return _pure_aes256_cbc_encrypt(key, iv, plaintext)


def aes256_cbc_decrypt(
    key: bytes,
    iv: bytes,
    ciphertext: bytes,
    *,
    force_pure_python: bool = False,
) -> bytes:
    """Decrypt 16-byte-aligned ciphertext with AES-256-CBC (native fast-path + pure-Python fallback)."""
    if len(key) != 32:
        raise WeComCryptoError(f"AES-256 key must be 32 bytes, got {len(key)}")
    if len(iv) != 16:
        raise WeComCryptoError(f"AES-256 IV must be 16 bytes, got {len(iv)}")
    if len(ciphertext) == 0 or len(ciphertext) % 16 != 0:
        raise WeComCryptoError("Ciphertext length must be a non-zero multiple of 16 bytes")

    if not force_pure_python:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

            dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            return dec.update(ciphertext) + dec.finalize()
        except Exception:
            pass
        try:
            from Crypto.Cipher import AES  # type: ignore

            return AES.new(key, AES.MODE_CBC, iv).decrypt(ciphertext)
        except Exception:
            pass

    return _pure_aes256_cbc_decrypt(key, iv, ciphertext)


def active_aes_backend() -> str:
    """Return the active AES-256 backend name (`cryptography` | `pycryptodome` | `pure_python`)."""
    try:
        import cryptography  # noqa: F401

        return "cryptography"
    except Exception:
        pass
    try:
        from Crypto.Cipher import AES  # type: ignore  # noqa: F401

        return "pycryptodome"
    except Exception:
        pass
    return "pure_python"


# ============================================================================
# WeCom Official WXBizMsgCrypt Primitives
# ============================================================================


def pkcs7_pad(data: bytes, block_size: int = WECOM_BLOCK_SIZE) -> bytes:
    """Apply PKCS#7 padding with 32-byte block size per WeCom specification."""
    amount = block_size - (len(data) % block_size)
    if amount == 0:
        amount = block_size
    return data + bytes([amount]) * amount


def pkcs7_unpad(data: bytes, block_size: int = WECOM_BLOCK_SIZE) -> bytes:
    """Validate and strip PKCS#7 padding (rejects invalid or tampered padding)."""
    if not data:
        raise WeComCryptoError("Empty decrypted buffer; cannot strip PKCS#7 padding")
    pad = data[-1]
    if pad < 1 or pad > block_size or pad > len(data):
        raise WeComCryptoError(f"Invalid PKCS#7 padding length: {pad}")
    if any(b != pad for b in data[-pad:]):
        raise WeComCryptoError("Corrupted PKCS#7 padding bytes")
    return data[:-pad]


def decode_aes_key(encoding_aes_key: str) -> bytes:
    """Decode WeCom's 43-char Base64 EncodingAESKey into a 32-byte AES-256 key."""
    raw = str(encoding_aes_key or "").strip()
    if len(raw) == 43:
        raw += "="
    elif len(raw) != 44 or not raw.endswith("="):
        raise WeComCryptoError("EncodingAESKey must be 43 Base64 characters (without '=')")
    try:
        aes_key = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise WeComCryptoError(f"Invalid Base64 EncodingAESKey: {exc}") from exc
    if len(aes_key) != 32:
        raise WeComCryptoError(f"Decoded AES key must be 32 bytes, got {len(aes_key)}")
    return aes_key


def compute_signature(
    token: str,
    timestamp: str,
    nonce: str,
    encrypt_str: str = "",
) -> str:
    """Compute official WeCom SHA1 signature over sorted `[token, timestamp, nonce, encrypt_str]`."""
    parts = [str(token or ""), str(timestamp or ""), str(nonce or ""), str(encrypt_str or "")]
    parts.sort()
    joined = "".join(parts).encode("utf-8")
    return hashlib.sha1(joined).hexdigest()


def verify_signature(
    token: str,
    timestamp: str,
    nonce: str,
    encrypt_str: str,
    expected_sig: str,
) -> bool:
    """Verify official WeCom `msg_signature` in constant time."""
    if not expected_sig or not token:
        return False
    actual = compute_signature(token, timestamp, nonce, encrypt_str)
    return hmac.compare_digest(actual.lower(), str(expected_sig).strip().lower())


def encrypt_message(
    encoding_aes_key: str,
    plaintext: str | bytes,
    corp_id: str = "",
    *,
    random_prefix: bytes | None = None,
    force_pure_python: bool = False,
) -> str:
    """Encrypt plaintext using WeCom WXBizMsgCrypt AES-256-CBC envelope format.

    Envelope: `random(16B) || big_endian_uint32(len(msg)) || msg_utf8 || corp_id_utf8` + PKCS#7(32).
    """
    aes_key = decode_aes_key(encoding_aes_key)
    iv = aes_key[:16]
    msg_bytes = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
    corp_bytes = str(corp_id or "").encode("utf-8")

    prefix = bytes(random_prefix) if random_prefix is not None else os.urandom(16)
    if len(prefix) != 16:
        raise WeComCryptoError(f"Random prefix must be 16 bytes, got {len(prefix)}")

    payload = prefix + struct.pack(">I", len(msg_bytes)) + msg_bytes + corp_bytes
    padded = pkcs7_pad(payload, WECOM_BLOCK_SIZE)
    cipher_bytes = aes256_cbc_encrypt(
        aes_key,
        iv,
        padded,
        force_pure_python=force_pure_python,
    )
    return base64.b64encode(cipher_bytes).decode("ascii")


def decrypt_message_with_corp_id(
    encoding_aes_key: str,
    encrypted_b64: str,
    expected_corp_id: str = "",
    *,
    force_pure_python: bool = False,
) -> tuple[str, str]:
    """Decrypt WeCom Base64 ciphertext and return `(plaintext_str, receive_corp_id)`."""
    aes_key = decode_aes_key(encoding_aes_key)
    iv = aes_key[:16]

    b64_clean = str(encrypted_b64 or "").strip()
    if not b64_clean:
        raise WeComCryptoError("Encrypted payload is empty")
    try:
        cipher_bytes = base64.b64decode(b64_clean, validate=True)
    except Exception as exc:
        raise WeComCryptoError(f"Invalid Base64 encrypted payload: {exc}") from exc

    if len(cipher_bytes) < 32 or len(cipher_bytes) % 16 != 0:
        raise WeComCryptoError("Encrypted payload length is invalid for AES-256-CBC")

    decrypted_padded = aes256_cbc_decrypt(
        aes_key,
        iv,
        cipher_bytes,
        force_pure_python=force_pure_python,
    )
    unpadded = pkcs7_unpad(decrypted_padded, WECOM_BLOCK_SIZE)
    if len(unpadded) < 20:
        raise WeComCryptoError("Decrypted WeCom envelope is shorter than 20-byte header")

    msg_len = struct.unpack(">I", unpadded[16:20])[0]
    msg_end = 20 + msg_len
    if msg_end > len(unpadded):
        raise WeComCryptoError(
            f"Declared message length ({msg_len}) exceeds decrypted buffer ({len(unpadded) - 20})"
        )

    msg_bytes = unpadded[20:msg_end]
    receive_id = unpadded[msg_end:].decode("utf-8", errors="strict")

    expected = str(expected_corp_id or "").strip()
    if expected and receive_id != expected:
        raise WeComCryptoError(
            f"CorpID mismatch: expected '{expected}', got '{receive_id}'"
        )

    return msg_bytes.decode("utf-8", errors="strict"), receive_id


def decrypt_message(
    encoding_aes_key: str,
    encrypted_b64: str,
    expected_corp_id: str = "",
    *,
    force_pure_python: bool = False,
) -> str:
    """Decrypt WeCom Base64 ciphertext and return the UTF-8 plaintext message."""
    plaintext, _corp_id = decrypt_message_with_corp_id(
        encoding_aes_key,
        encrypted_b64,
        expected_corp_id=expected_corp_id,
        force_pure_python=force_pure_python,
    )
    return plaintext


def extract_encrypt_from_xml(xml_text: str) -> str:
    """Extract `<Encrypt>` node text from an outer WeCom callback XML envelope."""
    raw = str(xml_text or "").strip()
    if not raw:
        raise WeComCryptoError("Empty XML payload")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise WeComCryptoError(f"Malformed WeCom XML envelope: {exc}") from exc
    node = root.find("Encrypt")
    if node is None or not (node.text or "").strip():
        raise WeComCryptoError("Missing <Encrypt> element in WeCom XML envelope")
    return node.text.strip()


class WXBizMsgCrypt:
    """Official-interface WeCom callback crypto handler (`VerifyURL`, `DecryptMsg`, `EncryptMsg`)."""

    def __init__(
        self,
        token: str,
        encoding_aes_key: str,
        corp_id: str = "",
        *,
        force_pure_python: bool = False,
    ) -> None:
        self.token = str(token or "").strip()
        self.encoding_aes_key = str(encoding_aes_key or "").strip()
        self.corp_id = str(corp_id or "").strip()
        self.force_pure_python = bool(force_pure_python)
        if not self.token:
            raise WeComCryptoError("WeCom callback token must not be empty")
        # Validate AES key eagerly
        decode_aes_key(self.encoding_aes_key)

    def verify_url(
        self,
        msg_signature: str,
        timestamp: str,
        nonce: str,
        echostr: str,
    ) -> str:
        """Verify GET callback URL challenge and return decrypted plaintext `echostr`."""
        if not verify_signature(self.token, timestamp, nonce, echostr, msg_signature):
            raise WeComCryptoError("Signature verification failed for echostr")
        return decrypt_message(
            self.encoding_aes_key,
            echostr,
            expected_corp_id=self.corp_id,
            force_pure_python=self.force_pure_python,
        )

    def decrypt_msg(
        self,
        post_data_xml: str | bytes,
        msg_signature: str,
        timestamp: str,
        nonce: str,
    ) -> str:
        """Verify POST XML envelope signature and decrypt inner WeCom message XML."""
        xml_str = (
            post_data_xml.decode("utf-8")
            if isinstance(post_data_xml, (bytes, bytearray))
            else str(post_data_xml)
        )
        encrypt_b64 = extract_encrypt_from_xml(xml_str)
        if not verify_signature(self.token, timestamp, nonce, encrypt_b64, msg_signature):
            raise WeComCryptoError("Signature verification failed for encrypted XML message")
        return decrypt_message(
            self.encoding_aes_key,
            encrypt_b64,
            expected_corp_id=self.corp_id,
            force_pure_python=self.force_pure_python,
        )

    def encrypt_msg(
        self,
        reply_msg: str,
        nonce: str,
        timestamp: str | int | None = None,
    ) -> str:
        """Encrypt a plaintext XML message and wrap it in a signed WeCom callback `<xml>` envelope."""
        ts_str = str(int(time.time())) if timestamp is None else str(timestamp)
        nonce_str = str(nonce)
        enc_b64 = encrypt_message(
            self.encoding_aes_key,
            reply_msg,
            corp_id=self.corp_id,
            force_pure_python=self.force_pure_python,
        )
        sig = compute_signature(self.token, ts_str, nonce_str, enc_b64)
        return (
            "<xml>"
            f"<Encrypt><![CDATA[{enc_b64}]]></Encrypt>"
            f"<MsgSignature><![CDATA[{sig}]]></MsgSignature>"
            f"<TimeStamp>{ts_str}</TimeStamp>"
            f"<Nonce><![CDATA[{nonce_str}]]></Nonce>"
            "</xml>"
        )

    # Official WeCom SDK CamelCase aliases
    VerifyURL = verify_url
    DecryptMsg = decrypt_msg
    EncryptMsg = encrypt_msg
