class SECP256R1:
    name = "secp256r1"
    key_size = 256


class ECDH:
    pass


class EllipticCurvePublicKey:
    def __init__(self, key):
        self._key = key

    @classmethod
    def from_encoded_point(cls, curve, data: bytes):
        from Crypto.PublicKey import ECC
        if len(data) == 65 and data[0] == 4:
            x = int.from_bytes(data[1:33], "big")
            y = int.from_bytes(data[33:65], "big")
            return cls(ECC.construct(curve="P-256", point_x=x, point_y=y))
        raise ValueError("Unsupported encoded EC point")

    def public_bytes(self, encoding=None, format=None) -> bytes:
        pt = self._key.pointQ
        return b"\x04" + int(pt.x).to_bytes(32, "big") + int(pt.y).to_bytes(32, "big")


class EllipticCurvePrivateKey:
    def __init__(self, key):
        self._key = key

    def public_key(self):
        return EllipticCurvePublicKey(self._key.public_key())

    def exchange(self, algorithm, peer_public_key: EllipticCurvePublicKey) -> bytes:
        shared_point = peer_public_key._key.pointQ * int(self._key.d)
        return int(shared_point.x).to_bytes(32, "big")


def generate_private_key(curve, backend=None):
    from Crypto.PublicKey import ECC
    return EllipticCurvePrivateKey(ECC.generate(curve="P-256"))
