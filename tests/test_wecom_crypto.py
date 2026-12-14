"""Unit tests for WeCom WXBizMsgCrypt & pure-Python FIPS-197 AES-256-CBC fallback."""

from __future__ import annotations

import base64
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

if str(PROJECT_ROOT := Path(__file__).resolve().parents[1]) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from wecom_todo.wecom_crypto import (
    WXBizMsgCrypt,
    WeComCryptoError,
    aes256_cbc_decrypt,
    aes256_cbc_encrypt,
    compute_signature,
    decode_aes_key,
    decrypt_message,
    decrypt_message_with_corp_id,
    encrypt_message,
    pkcs7_pad,
    pkcs7_unpad,
    verify_signature,
)

# Valid 43-char Base64 EncodingAESKey (decodes to 32 deterministic test bytes)
TEST_RAW_KEY = bytes(range(32))
TEST_ENCODING_AES_KEY = base64.b64encode(TEST_RAW_KEY).decode("ascii").rstrip("=")
TEST_TOKEN = "WeComTestToken2026"
TEST_CORP_ID = "ww_demo_corp_001"


class NISTAES256CBCTestVectors(unittest.TestCase):
    """Verify both native and 100% pure-Python AES-256-CBC against NIST SP 800-38A F.2.5."""

    KEY = bytes.fromhex(
        "603deb1015ca71be2b73aef0857d7781"
        "1f352c073b6108d72d9810a30914dff4"
    )
    IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    PLAINTEXT = bytes.fromhex(
        "6bc1bee22e409f96e93d7e117393172a"
        "ae2d8a571e03ac9c9eb76fac45af8e51"
        "30c81c46a35ce411e5fbc1191a0a52ef"
        "f69f2445df4f9b17ad2b417be66c3710"
    )
    CIPHERTEXT = bytes.fromhex(
        "f58c4c04d6e5f1ba779eabfb5f7bfbd6"
        "9cfc4e967edb808d679f777bc6702c7d"
        "39f23369a9d9bacfa530e26304231461"
        "b2eb05e2c39be9fcda6c19078c6a9d1b"
    )

    def test_pure_python_matches_nist_vector(self) -> None:
        enc = aes256_cbc_encrypt(self.KEY, self.IV, self.PLAINTEXT, force_pure_python=True)
        self.assertEqual(enc, self.CIPHERTEXT)
        dec = aes256_cbc_decrypt(self.KEY, self.IV, self.CIPHERTEXT, force_pure_python=True)
        self.assertEqual(dec, self.PLAINTEXT)

    def test_native_and_pure_python_cross_compat(self) -> None:
        enc_native = aes256_cbc_encrypt(self.KEY, self.IV, self.PLAINTEXT, force_pure_python=False)
        self.assertEqual(enc_native, self.CIPHERTEXT)
        dec_pure = aes256_cbc_decrypt(self.KEY, self.IV, enc_native, force_pure_python=True)
        self.assertEqual(dec_pure, self.PLAINTEXT)

        enc_pure = aes256_cbc_encrypt(self.KEY, self.IV, self.PLAINTEXT, force_pure_python=True)
        dec_native = aes256_cbc_decrypt(self.KEY, self.IV, enc_pure, force_pure_python=False)
        self.assertEqual(dec_native, self.PLAINTEXT)


class WXBizMsgCryptTests(unittest.TestCase):
    def test_pkcs7_32byte_roundtrip_and_tamper(self) -> None:
        for size in (0, 1, 15, 16, 31, 32, 33, 64, 95):
            raw = b"A" * size
            padded = pkcs7_pad(raw, 32)
            self.assertEqual(len(padded) % 32, 0)
            self.assertGreater(len(padded), len(raw))
            self.assertEqual(pkcs7_unpad(padded, 32), raw)

        # Tampered padding byte must fail
        bad = bytearray(pkcs7_pad(b"hello", 32))
        bad[-2] ^= 0xFF
        with self.assertRaises(WeComCryptoError):
            pkcs7_unpad(bytes(bad), 32)

    def test_decode_aes_key_validation(self) -> None:
        self.assertEqual(decode_aes_key(TEST_ENCODING_AES_KEY), TEST_RAW_KEY)
        self.assertEqual(decode_aes_key(TEST_ENCODING_AES_KEY + "="), TEST_RAW_KEY)
        with self.assertRaises(WeComCryptoError):
            decode_aes_key("too_short_key")

    def test_signature_verify_and_tamper_rejection(self) -> None:
        sig = compute_signature(TEST_TOKEN, "1733480000", "nonce_99", "encrypted_payload_abc")
        self.assertEqual(len(sig), 40)
        self.assertTrue(
            verify_signature(TEST_TOKEN, "1733480000", "nonce_99", "encrypted_payload_abc", sig)
        )
        # Tamper any single parameter -> must reject
        self.assertFalse(
            verify_signature(TEST_TOKEN, "1733480001", "nonce_99", "encrypted_payload_abc", sig)
        )
        self.assertFalse(
            verify_signature(TEST_TOKEN, "1733480000", "nonce_98", "encrypted_payload_abc", sig)
        )
        self.assertFalse(
            verify_signature(TEST_TOKEN, "1733480000", "nonce_99", "encrypted_payload_abd", sig)
        )
        self.assertFalse(
            verify_signature("WrongToken", "1733480000", "nonce_99", "encrypted_payload_abc", sig)
        )
        self.assertFalse(
            verify_signature(TEST_TOKEN, "1733480000", "nonce_99", "encrypted_payload_abc", "")
        )

    def test_encrypt_decrypt_roundtrip_native_and_pure_python(self) -> None:
        sample = (
            "<xml><ToUserName><![CDATA[ww_demo_corp_001]]></ToUserName>"
            "<FromUserName><![CDATA[wang_pm]]></FromUserName>"
            "<CreateTime>1733481200</CreateTime>"
            "<MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[请产品研发组周五 18:00 前提交接口文档！]]></Content>"
            "<MsgId>1000001</MsgId><AgentID>1000002</AgentID></xml>"
        )
        fixed_rand = b"0123456789abcdef"
        enc_native = encrypt_message(
            TEST_ENCODING_AES_KEY,
            sample,
            corp_id=TEST_CORP_ID,
            random_prefix=fixed_rand,
            force_pure_python=False,
        )
        enc_pure = encrypt_message(
            TEST_ENCODING_AES_KEY,
            sample,
            corp_id=TEST_CORP_ID,
            random_prefix=fixed_rand,
            force_pure_python=True,
        )
        self.assertEqual(enc_native, enc_pure)

        plain_native, cid_native = decrypt_message_with_corp_id(
            TEST_ENCODING_AES_KEY,
            enc_pure,
            expected_corp_id=TEST_CORP_ID,
            force_pure_python=False,
        )
        plain_pure = decrypt_message(
            TEST_ENCODING_AES_KEY,
            enc_native,
            expected_corp_id=TEST_CORP_ID,
            force_pure_python=True,
        )
        self.assertEqual(plain_native, sample)
        self.assertEqual(plain_pure, sample)
        self.assertEqual(cid_native, TEST_CORP_ID)

    def test_corp_id_mismatch_raises(self) -> None:
        enc = encrypt_message(TEST_ENCODING_AES_KEY, "ping_challenge", corp_id=TEST_CORP_ID)
        with self.assertRaises(WeComCryptoError):
            decrypt_message(TEST_ENCODING_AES_KEY, enc, expected_corp_id="ww_other_corp")

    def test_wxbizmsgcrypt_verify_url_and_decrypt_msg(self) -> None:
        crypt = WXBizMsgCrypt(TEST_TOKEN, TEST_ENCODING_AES_KEY, TEST_CORP_ID)

        # 1) GET VerifyURL flow
        echo_plain = "echo_challenge_987654321"
        echo_enc = encrypt_message(TEST_ENCODING_AES_KEY, echo_plain, corp_id=TEST_CORP_ID)
        ts, nonce = "1733482000", "abc12345"
        sig = compute_signature(TEST_TOKEN, ts, nonce, echo_enc)
        self.assertEqual(crypt.verify_url(sig, ts, nonce, echo_enc), echo_plain)
        with self.assertRaises(WeComCryptoError):
            crypt.verify_url("0" * 40, ts, nonce, echo_enc)

        # 2) POST EncryptMsg -> DecryptMsg flow
        inner_xml = (
            "<xml><MsgType><![CDATA[text]]></MsgType>"
            "<Content><![CDATA[项目评审群：周四下午 15:00 评审接口方案]]></Content></xml>"
        )
        envelope = crypt.encrypt_msg(inner_xml, nonce="n_88", timestamp="1733482055")
        root = ET.fromstring(envelope)
        msg_sig = root.findtext("MsgSignature") or ""
        decrypted = crypt.decrypt_msg(envelope, msg_sig, "1733482055", "n_88")
        self.assertEqual(decrypted, inner_xml)

        # Tampered signature on POST must raise
        with self.assertRaises(WeComCryptoError):
            crypt.decrypt_msg(envelope, "deadbeef" * 5, "1733482055", "n_88")


if __name__ == "__main__":
    unittest.main()
