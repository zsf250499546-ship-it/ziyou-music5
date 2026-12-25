import json

OPT_INDENT_2 = 1
OPT_SORT_KEYS = 2
OPT_NON_STR_KEYS = 4
OPT_SERIALIZE_NUMPY = 8
OPT_UTC_Z = 16
OPT_OMIT_MICROSECONDS = 32
OPT_NAIVE_UTC = 64
OPT_APPEND_NEWLINE = 128


class JSONDecodeError(json.JSONDecodeError):
    pass


class JSONEncodeError(TypeError):
    pass


def loads(obj):
    if isinstance(obj, (bytes, bytearray, memoryview)):
        obj = bytes(obj).decode("utf-8", errors="replace")
    return json.loads(obj)


def dumps(obj, default=None, option=0):
    indent = 2 if (option and (option & OPT_INDENT_2)) else None
    sort_keys = bool(option and (option & OPT_SORT_KEYS))
    text = json.dumps(obj, ensure_ascii=False, indent=indent, sort_keys=sort_keys, default=default)
    if option and (option & OPT_APPEND_NEWLINE):
        text += "\n"
    return text.encode("utf-8")
