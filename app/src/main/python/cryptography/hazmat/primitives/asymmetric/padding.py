class PKCS1v15:
    pass


class MGF1:
    def __init__(self, algorithm):
        self.algorithm = algorithm


class OAEP:
    def __init__(self, mgf, algorithm, label=None):
        self.mgf = mgf
        self.algorithm = algorithm
        self.label = label
