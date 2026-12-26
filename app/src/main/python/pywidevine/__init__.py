class _StubMeta(type):
    def __getattr__(cls, name):
        return cls()


class _Stub(metaclass=_StubMeta):
    def __init__(self, *args, **kwargs):
        pass

    @classmethod
    def load(cls, *args, **kwargs):
        return cls()

    @classmethod
    def loads(cls, *args, **kwargs):
        return cls()

    @classmethod
    def from_device(cls, *args, **kwargs):
        return cls()

    def open(self, *args, **kwargs):
        return b""

    def close(self, *args, **kwargs):
        pass

    def __getattr__(self, name):
        return _Stub()

    def __call__(self, *args, **kwargs):
        return _Stub()

    def __iter__(self):
        return iter(())


Cdm = _Stub
PSSH = _Stub
Device = _Stub
WidevinePsshData = _Stub
