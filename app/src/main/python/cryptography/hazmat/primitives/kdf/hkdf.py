import hashlib
import hmac
import math


class HKDF:
    def __init__(self, algorithm, length: int, salt=None, info=None, backend=None):
        self._hash_fn = getattr(algorithm, "_fn", hashlib.sha256)
        self._hash_len = getattr(algorithm, "digest_size", 32)
        self._length = length
        self._salt = salt if salt is not None else (b"\x00" * self._hash_len)
        self._info = info if info is not None else b""

    def derive(self, key_material: bytes) -> bytes:
        prk = hmac.new(self._salt, key_material, self._hash_fn).digest()
        n = math.ceil(self._length / self._hash_len)
        okm = bytearray()
        t = b""
        for i in range(1, n + 1):
            t = hmac.new(prk, t + self._info + bytes([i]), self._hash_fn).digest()
            okm.extend(t)
        return bytes(okm[: self._length])
