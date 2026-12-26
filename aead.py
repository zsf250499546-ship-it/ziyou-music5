class AESGCM:
    def __init__(self, key: bytes):
        self._key = key

    def encrypt(self, nonce: bytes, data: bytes, associated_data=None) -> bytes:
        from Crypto.Cipher import AES as _AES
        cipher = _AES.new(self._key, _AES.MODE_GCM, nonce=nonce)
        if associated_data:
            cipher.update(associated_data)
        ct, tag = cipher.encrypt_and_digest(data)
        return ct + tag

    def decrypt(self, nonce: bytes, data: bytes, associated_data=None) -> bytes:
        from Crypto.Cipher import AES as _AES
        if len(data) < 16:
            raise ValueError("Ciphertext too short for GCM tag")
        ct, tag = data[:-16], data[-16:]
        cipher = _AES.new(self._key, _AES.MODE_GCM, nonce=nonce)
        if associated_data:
            cipher.update(associated_data)
        return cipher.decrypt_and_verify(ct, tag)
