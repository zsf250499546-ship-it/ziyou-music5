class ECB:
    pass


class CBC:
    def __init__(self, initialization_vector: bytes):
        self.initialization_vector = initialization_vector


class CTR:
    def __init__(self, nonce: bytes):
        self.nonce = nonce


class GCM:
    def __init__(self, initialization_vector: bytes, tag: bytes = None, min_tag_length: int = 16):
        self.initialization_vector = initialization_vector
        self.tag = tag
        self.min_tag_length = min_tag_length
