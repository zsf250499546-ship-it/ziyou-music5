import base64
import hashlib
import hmac
import os
import struct
import time
from .hazmat.primitives.padding import _pkcs7_pad, _pkcs7_unpad


class InvalidToken(Exception):
    pass


class Fernet:
    def __init__(self, key):
        if isinstance(key, str):
            key = key.encode("ascii")
        raw = base64.urlsafe_b64decode(key)
        if len(raw) != 32:
            raise ValueError("Fernet key must be 32 url-safe base64-encoded bytes.")
        self._signing_key = raw[:16]
        self._encryption_key = raw[16:]

    @classmethod
    def generate_key(cls):
        return base64.urlsafe_b64encode(os.urandom(32))

    def encrypt(self, data: bytes) -> bytes:
        from Crypto.Cipher import AES
        ts = int(time.time())
        iv = os.urandom(16)
        cipher = AES.new(self._encryption_key, AES.MODE_CBC, iv=iv)
        ct = cipher.encrypt(_pkcs7_pad(data, 16))
        basic = b"\x80" + struct.pack(">Q", ts) + iv + ct
        sig = hmac.new(self._signing_key, basic, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(basic + sig)

    def decrypt(self, token, ttl=None) -> bytes:
        from Crypto.Cipher import AES
        if isinstance(token, str):
            token = token.encode("ascii")
        try:
            raw = base64.urlsafe_b64decode(token)
        except Exception as e:
            raise InvalidToken("Invalid base64") from e
        if len(raw) < 1 + 8 + 16 + 16 + 32 or raw[0] != 0x80:
            raise InvalidToken("Invalid Fernet token")
        basic, sig = raw[:-32], raw[-32:]
        expected = hmac.new(self._signing_key, basic, hashlib.sha256).digest()
        if not hmac.compare_digest(sig, expected):
            raise InvalidToken("Invalid signature")
        ts = struct.unpack(">Q", basic[1:9])[0]
        if ttl is not None and (time.time() - ts) > ttl:
            raise InvalidToken("Token expired")
        iv = basic[9:25]
        ct = basic[25:]
        cipher = AES.new(self._encryption_key, AES.MODE_CBC, iv=iv)
        return _pkcs7_unpad(cipher.decrypt(ct), 16)
