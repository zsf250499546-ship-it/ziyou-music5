from . import padding as asym_padding


def _map_hash(alg):
    from Crypto.Hash import SHA1, SHA256, SHA384, SHA512
    name = getattr(alg, "name", "sha256").lower()
    return {"sha1": SHA1, "sha256": SHA256, "sha384": SHA384, "sha512": SHA512}.get(name, SHA256)


class RSAPublicKey:
    def __init__(self, rsa_key):
        self._key = rsa_key

    def encrypt(self, plaintext: bytes, padding) -> bytes:
        from Crypto.Cipher import PKCS1_OAEP, PKCS1_v1_5
        if isinstance(padding, asym_padding.OAEP):
            h = _map_hash(padding.algorithm)
            cipher = PKCS1_OAEP.new(self._key, hashAlgo=h, label=padding.label or b"")
            return cipher.encrypt(plaintext)
        cipher = PKCS1_v1_5.new(self._key)
        return cipher.encrypt(plaintext)

    @property
    def key_size(self):
        return self._key.size_in_bits()
