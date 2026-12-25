import requests as _requests
from requests import Response, exceptions

_STRIP_KEYS = (
    "impersonate", "ja3", "akamai", "extra_fp", "default_headers",
    "curl_options", "http_version", "interface", "cert", "max_clients"
)


def _clean_kwargs(kwargs):
    return {k: v for k, v in kwargs.items() if k not in _STRIP_KEYS}


class Session(_requests.Session):
    def __init__(self, *args, **kwargs):
        super().__init__()

    def request(self, method, url, *args, **kwargs):
        return super().request(method, url, *args, **_clean_kwargs(kwargs))


class AsyncSession(Session):
    pass


def request(method, url, **kwargs):
    return _requests.request(method, url, **_clean_kwargs(kwargs))


def get(url, **kwargs):
    return _requests.get(url, **_clean_kwargs(kwargs))


def post(url, **kwargs):
    return _requests.post(url, **_clean_kwargs(kwargs))


def put(url, **kwargs):
    return _requests.put(url, **_clean_kwargs(kwargs))


def delete(url, **kwargs):
    return _requests.delete(url, **_clean_kwargs(kwargs))


def head(url, **kwargs):
    return _requests.head(url, **_clean_kwargs(kwargs))


def options(url, **kwargs):
    return _requests.options(url, **_clean_kwargs(kwargs))
