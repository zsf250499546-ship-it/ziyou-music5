from enum import Enum
from .asymmetric.rsa import RSAPublicKey


class Encoding(Enum):
    PEM = "PEM"
    DER = "DER"
    X962 = "X962"
    Raw = "Raw"


class PublicFormat(Enum):
    SubjectPublicKeyInfo = "SubjectPublicKeyInfo"
    PKCS1 = "PKCS1"
    UncompressedPoint = "UncompressedPoint"
    CompressedPoint = "CompressedPoint"
    Raw = "Raw"


def load_pem_public_key(data, backend=None):
    from Crypto.PublicKey import RSA
    key = RSA.import_key(data)
    return RSAPublicKey(key)
