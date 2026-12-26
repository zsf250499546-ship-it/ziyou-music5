import hashlib


class HashAlgorithm:
    name = "sha256"
    digest_size = 32
    _fn = staticmethod(hashlib.sha256)


class SHA256(HashAlgorithm):
    name = "sha256"
    digest_size = 32
    _fn = staticmethod(hashlib.sha256)


class SHA1(HashAlgorithm):
    name = "sha1"
    digest_size = 20
    _fn = staticmethod(hashlib.sha1)


class SHA384(HashAlgorithm):
    name = "sha384"
    digest_size = 48
    _fn = staticmethod(hashlib.sha384)


class SHA512(HashAlgorithm):
    name = "sha512"
    digest_size = 64
    _fn = staticmethod(hashlib.sha512)


class MD5(HashAlgorithm):
    name = "md5"
    digest_size = 16
    _fn = staticmethod(hashlib.md5)
