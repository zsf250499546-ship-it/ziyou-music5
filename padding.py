def _pkcs7_pad(data: bytes, block_bytes: int) -> bytes:
    pad_len = block_bytes - (len(data) % block_bytes)
    return data + bytes([pad_len]) * pad_len


def _pkcs7_unpad(data: bytes, block_bytes: int) -> bytes:
    if not data or len(data) % block_bytes != 0:
        raise ValueError("Invalid padded data length")
    pad_len = data[-1]
    if pad_len < 1 or pad_len > block_bytes or data[-pad_len:] != bytes([pad_len]) * pad_len:
        raise ValueError("Invalid PKCS7 padding")
    return data[:-pad_len]


class _PKCS7Padder:
    def __init__(self, block_bytes: int):
        self._block_bytes = block_bytes
        self._buf = bytearray()

    def update(self, data: bytes) -> bytes:
        self._buf.extend(data)
        return b""

    def finalize(self) -> bytes:
        out = _pkcs7_pad(bytes(self._buf), self._block_bytes)
        self._buf.clear()
        return out


class _PKCS7Unpadder:
    def __init__(self, block_bytes: int):
        self._block_bytes = block_bytes
        self._buf = bytearray()

    def update(self, data: bytes) -> bytes:
        self._buf.extend(data)
        return b""

    def finalize(self) -> bytes:
        out = _pkcs7_unpad(bytes(self._buf), self._block_bytes)
        self._buf.clear()
        return out


class PKCS7:
    def __init__(self, block_size: int):
        self.block_size = block_size

    def padder(self):
        return _PKCS7Padder(self.block_size // 8)

    def unpadder(self):
        return _PKCS7Unpadder(self.block_size // 8)
