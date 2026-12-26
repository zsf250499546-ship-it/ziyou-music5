from . import algorithms, modes, aead


class _CipherCtx:
    def __init__(self, algorithm, mode, encrypt: bool):
        from Crypto.Cipher import AES as _AES
        from Crypto.Util import Counter as _Counter

        self._encrypt = encrypt
        self._mode = mode
        key = algorithm.key
        if isinstance(mode, modes.ECB):
            self._cipher = _AES.new(key, _AES.MODE_ECB)
        elif isinstance(mode, modes.CBC):
            self._cipher = _AES.new(key, _AES.MODE_CBC, iv=mode.initialization_vector)
        elif isinstance(mode, modes.CTR):
            iv = mode.nonce
            init_val = int.from_bytes(iv, "big")
            ctr = _Counter.new(128, initial_value=init_val)
            self._cipher = _AES.new(key, _AES.MODE_CTR, counter=ctr)
        elif isinstance(mode, modes.GCM):
            self._cipher = _AES.new(key, _AES.MODE_GCM, nonce=mode.initialization_vector)
            self.tag = mode.tag
        else:
            raise ValueError(f"Unsupported mode: {type(mode).__name__}")

    def authenticate_additional_data(self, data: bytes):
        if data:
            self._cipher.update(data)

    def update(self, data: bytes) -> bytes:
        if not data:
            return b""
        if self._encrypt:
            return self._cipher.encrypt(data)
        return self._cipher.decrypt(data)

    def finalize(self) -> bytes:
        if isinstance(self._mode, modes.GCM):
            if self._encrypt:
                self.tag = self._cipher.digest()
            elif self.tag:
                self._cipher.verify(self.tag)
        return b""

    def finalize_with_tag(self, tag: bytes) -> bytes:
        if isinstance(self._mode, modes.GCM) and not self._encrypt:
            self._cipher.verify(tag)
        return b""


class Cipher:
    def __init__(self, algorithm, mode, backend=None):
        self.algorithm = algorithm
        self.mode = mode

    def encryptor(self):
        return _CipherCtx(self.algorithm, self.mode, encrypt=True)

    def decryptor(self):
        return _CipherCtx(self.algorithm, self.mode, encrypt=False)


__all__ = ["Cipher", "algorithms", "modes", "aead"]
