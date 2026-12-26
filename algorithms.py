class AES:
    block_size = 128

    def __init__(self, key: bytes):
        self.key = key
        self.key_size = len(key) * 8
