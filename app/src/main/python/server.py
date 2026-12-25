import os
import re
import json
import time
import random
import hashlib
import threading
import traceback
import urllib.parse
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Patch 1: Strip unsupported 'br' / 'zstd' from Accept-Encoding so requests never gets garbled binary
_ORIG_SESSION_REQUEST = requests.Session.request


def _sanitize_accept_encoding(headers):
    if not headers:
        return
    for k in list(headers.keys()):
        if str(k).lower() == "accept-encoding":
            val = str(headers[k])
            if "br" in val.lower() or "zstd" in val.lower():
                headers[k] = "gzip, deflate"


def _patched_session_request(self, method, url, *args, **kwargs):
    _sanitize_accept_encoding(self.headers)
    req_headers = kwargs.get("headers")
    if isinstance(req_headers, dict):
        req_headers = dict(req_headers)
        _sanitize_accept_encoding(req_headers)
        kwargs["headers"] = req_headers
    return _ORIG_SESSION_REQUEST(self, method, url, *args, **kwargs)


if getattr(requests.Session.request, "__name__", "") != "_patched_session_request":
    requests.Session.request = _patched_session_request

# Patch 2: Fallback BeautifulSoup 'lxml' parser to built-in 'html.parser'
try:
    import bs4
    _orig_bs_init = bs4.BeautifulSoup.__init__

    def _safe_bs_init(self, markup="", features=None, *args, **kwargs):
        if features in ("lxml", "lxml-xml", "xml"):
            features = "html.parser"
        return _orig_bs_init(self, markup, features, *args, **kwargs)

    if getattr(bs4.BeautifulSoup.__init__, "__name__", "") != "_safe_bs_init":
        bs4.BeautifulSoup.__init__ = _safe_bs_init
except Exception:
    pass

_SERVER_THREAD = None
_SERVER_INSTANCE = None
_CACHE_DIR = "/tmp"
_WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# LRU Cache mapping song_id -> {"headers": dict, "cookies": dict, "url": str, "source": str}
_STREAM_META_LOCK = threading.Lock()
_STREAM_META = OrderedDict()
_STREAM_META_MAX = 800


def _save_stream_meta(song_id, url, source, headers=None, cookies=None):
    with _STREAM_META_LOCK:
        _STREAM_META[song_id] = {
            "url": url,
            "source": source,
            "headers": dict(headers or {}),
            "cookies": dict(cookies or {}) if isinstance(cookies, dict) else {},
        }
        _STREAM_META.move_to_end(song_id)
        while len(_STREAM_META) > _STREAM_META_MAX:
            _STREAM_META.popitem(last=False)


def _get_stream_meta(song_id):
    with _STREAM_META_LOCK:
        return _STREAM_META.get(song_id)


QUALITY_OPTIONS = [
    {"id": "standard", "label": "标准音质", "badge": "标准", "bitrate": "128K", "desc": "流畅省流 · 极速秒播"},
    {"id": "hq", "label": "HQ 高品质", "badge": "HQ", "bitrate": "320K", "desc": "均衡清透 · 日常推荐"},
    {"id": "sq", "label": "SQ 无损音质", "badge": "SQ", "bitrate": "FLAC", "desc": "CD 级无损 · 丰富细节"},
    {"id": "hires", "label": "Hi-Res 臻品母带", "badge": "Hi-Res", "bitrate": "24bit", "desc": "发烧级母带 · 优先最高码率"},
]

VALID_QUALITIES = {q["id"] for q in QUALITY_OPTIONS}

SOURCES = [
    {"id": "gdstudio", "label": "全网免VIP", "color": "#22D59C", "default": True,
     "musicdl": ["GDStudioMusicClient"], "gd_sources": ["kuwo", "netease", "tencent", "joox"]},
    {"id": "netease", "label": "网易云", "color": "#E60026", "default": True,
     "musicdl": ["NeteaseMusicClient"]},
    {"id": "qq", "label": "QQ音乐", "color": "#16B07E", "default": True,
     "musicdl": ["QQMusicClient"]},
    {"id": "kuwo", "label": "酷我", "color": "#FFAA00", "default": True,
     "musicdl": ["KuwoMusicClient"]},
    {"id": "kugou", "label": "酷狗", "color": "#0080FF", "default": True,
     "musicdl": ["KugouMusicClient"]},
    {"id": "migu", "label": "咪咕", "color": "#FF2E63", "default": False,
     "musicdl": ["MiguMusicClient"]},
    {"id": "free", "label": "曲库聚合", "color": "#6C5CE7", "default": True,
     "musicdl": ["GequbaoMusicClient", "FangpiMusicClient", "MituMusicClient", "MyFreeMP3MusicClient"]},
    {"id": "bodian", "label": "波点音乐", "color": "#00B894", "default": False,
     "musicdl": ["BodianMusicClient"]},
]

SOURCE_MAP = {s["id"]: s for s in SOURCES}
SOURCE_LABEL_MAP = {s["id"]: s["label"] for s in SOURCES}

REFERER_MAP = {
    "gdstudio": "https://music.gdstudio.org/",
    "netease": "https://music.163.com/",
    "qq": "https://y.qq.com/",
    "kuwo": "https://www.kuwo.cn/",
    "kugou": "https://www.kugou.com/",
    "migu": "https://music.migu.cn/",
    "free": "https://www.gequbao.com/",
    "bodian": "https://www.kuwo.cn/",
}

DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)

# ============================================================
# Genre Taxonomy & Similar Artist Graph (Favorites + Dislike Type Engine)
# ============================================================
GENRE_ARTISTS = {
    "华语R&B": ["周杰伦", "陶喆", "方大同", "王力宏", "林俊杰", "袁娅维", "胡彦斌", "潘玮柏", "李荣浩", "周兴哲"],
    "华语流行": ["林俊杰", "邓紫棋", "薛之谦", "孙燕姿", "梁静茹", "田馥甄", "周深", "汪苏泷", "许嵩", "张杰", "单依纯", "林宥嘉", "蔡依林", "王菲", "张碧晨", "郁可唯"],
    "粤语经典": ["陈奕迅", "张学友", "张国荣", "Beyond", "杨千嬅", "古巨基", "李克勤", "陈慧娴", "林忆莲", "张敬轩", "容祖儿", "谭咏麟", "陈百强", "谢霆锋", "刘德华"],
    "治愈民谣": ["毛不易", "赵雷", "房东的猫", "陈粒", "朴树", "李健", "宋冬野", "马頔", "郭顶", "老狼", "好妹妹", "雷光夏"],
    "乐队摇滚": ["五月天", "告五人", "许巍", "伍佰", "草东没有派对", "逃跑计划", "落日飞车", "苏打绿", "回春丹", "万能青年旅店", "棱镜", "黑豹乐队", "痛仰", "新裤子"],
    "国风古风": ["许嵩", "周深", "银临", "河图", "双笙", "等什么君", "霍尊", "李玉刚", "胡彦斌", "音频怪物", "小曲儿"],
    "欧美流行": ["Taylor Swift", "Ed Sheeran", "Adele", "Justin Bieber", "Charlie Puth", "Bruno Mars", "Lana Del Rey", "Billie Eilish", "Coldplay", "Maroon 5", "The Weeknd", "Katy Perry", "Olivia Rodrigo", "Sia"],
    "电音DJ": ["Alan Walker", "Avicii", "Marshmello", "The Chainsmokers", "Kygo", "Martin Garrix", "Calvin Harris", "David Guetta", "Vicetone", "Illenium"],
    "日系ACG": ["米津玄师", "YOASOBI", "Aimer", "RADWIMPS", "宇多田光", "Ado", "Official髭男dism", "菅田将晖", "LiSA", "中岛美嘉", "泽野弘之"],
    "纯音乐": ["久石让", "坂本龙一", "班得瑞", "理查德克莱德曼", "宗次郎", "林海", "纯音乐", "钢琴曲", "轻音乐"],
    "说唱Rap": ["GAI周延", "马思唯", "法老", "艾热", "派克特", "热狗", "顽童MJ116", "Jony J", "弹壳", "Tizzy T", "Eminem"],
    "动感热歌": ["凤凰传奇", "刀郎", "大张伟", "筷子兄弟", "任贤齐", "降央卓玛", "王杰", "郑智化", "张震岳"],
}

ARTIST_TO_GENRES = {}
for _g, _arts in GENRE_ARTISTS.items():
    for _a in _arts:
        ARTIST_TO_GENRES.setdefault(_a.lower(), []).append(_g)

SIMILAR_ARTISTS = {
    "周杰伦": ["林俊杰", "陶喆", "王力宏", "方大同", "潘玮柏", "许嵩", "蔡依林", "孙燕姿", "陈奕迅"],
    "林俊杰": ["周杰伦", "陶喆", "王力宏", "邓紫棋", "薛之谦", "孙燕姿", "梁静茹", "张杰", "李荣浩"],
    "陈奕迅": ["张学友", "杨千嬅", "古巨基", "林忆莲", "张敬轩", "李克勤", "容祖儿", "Beyond", "陈慧娴"],
    "邓紫棋": ["张靓颖", "田馥甄", "单依纯", "林俊杰", "袁娅维", "周深", "张碧晨", "孙燕姿"],
    "薛之谦": ["李荣浩", "毛不易", "汪苏泷", "林宥嘉", "周深", "许嵩", "郭顶", "胡彦斌"],
    "毛不易": ["赵雷", "李荣浩", "薛之谦", "房东的猫", "陈粒", "许巍", "朴树", "周深", "郭顶"],
    "许嵩": ["汪苏泷", "周杰伦", "薛之谦", "林俊杰", "银临", "胡彦斌"],
    "陶喆": ["方大同", "王力宏", "周杰伦", "林俊杰", "胡彦斌", "李荣浩", "袁娅维"],
    "王力宏": ["陶喆", "周杰伦", "林俊杰", "潘玮柏", "张杰", "方大同"],
    "方大同": ["陶喆", "周杰伦", "郭顶", "林宥嘉", "袁娅维", "李荣浩"],
    "孙燕姿": ["梁静茹", "田馥甄", "王菲", "蔡依林", "邓紫棋", "张碧晨"],
    "梁静茹": ["孙燕姿", "田馥甄", "王菲", "张碧晨", "郁可唯", "单依纯"],
    "王菲": ["陈奕迅", "林忆莲", "孙燕姿", "朴树", "李健", "梁静茹"],
    "Beyond": ["张学友", "谭咏麟", "陈奕迅", "李克勤", "伍佰", "郑智化", "许巍"],
    "张学友": ["刘德华", "陈奕迅", "谭咏麟", "李克勤", "王杰", "张国荣", "陈慧娴"],
    "张国荣": ["谭咏麟", "陈百强", "张学友", "陈奕迅", "林忆莲", "陈慧娴"],
    "周深": ["毛不易", "单依纯", "张碧晨", "郁可唯", "邓紫棋", "银临", "林俊杰"],
    "李荣浩": ["薛之谦", "毛不易", "郭顶", "陶喆", "方大同", "林宥嘉", "赵雷"],
    "赵雷": ["宋冬野", "陈粒", "房东的猫", "许巍", "朴树", "毛不易", "马頔", "万能青年旅店"],
    "许巍": ["朴树", "伍佰", "赵雷", "黑豹乐队", "Beyond", "痛仰"],
    "朴树": ["许巍", "赵雷", "伍佰", "陈粒", "老狼", "李健", "万能青年旅店"],
    "伍佰": ["许巍", "张震岳", "Beyond", "任贤齐", "五月天", "刀郎"],
    "五月天": ["苏打绿", "告五人", "逃跑计划", "林俊杰", "周杰伦", "草东没有派对", "伍佰"],
    "告五人": ["草东没有派对", "落日飞车", "五月天", "回春丹", "棱镜", "房东的猫", "郭顶"],
    "林宥嘉": ["陈奕迅", "薛之谦", "田馥甄", "方大同", "郭顶", "李荣浩"],
    "田馥甄": ["孙燕姿", "邓紫棋", "林宥嘉", "梁静茹", "张碧晨", "单依纯"],
    "汪苏泷": ["许嵩", "薛之谦", "周深", "毛不易", "张碧晨", "林俊杰"],
    "李健": ["朴树", "毛不易", "周深", "王菲", "许巍", "老狼"],
    "凤凰传奇": ["刀郎", "降央卓玛", "筷子兄弟", "任贤齐", "大张伟"],
    "刀郎": ["凤凰传奇", "许巍", "伍佰", "郑智化", "王杰"],
    "Taylor Swift": ["Ed Sheeran", "Adele", "Olivia Rodrigo", "Lana Del Rey", "Katy Perry", "Billie Eilish"],
    "Ed Sheeran": ["Taylor Swift", "Charlie Puth", "Justin Bieber", "Maroon 5", "Coldplay", "Bruno Mars"],
    "Justin Bieber": ["Charlie Puth", "The Weeknd", "Ed Sheeran", "Bruno Mars", "Maroon 5"],
    "Coldplay": ["Maroon 5", "Adele", "Ed Sheeran", "The Chainsmokers", "Alan Walker"],
    "Alan Walker": ["Marshmello", "Avicii", "The Chainsmokers", "Kygo", "Martin Garrix", "Vicetone"],
    "Adele": ["Taylor Swift", "Lana Del Rey", "Sia", "Coldplay", "Bruno Mars", "Billie Eilish"],
    "米津玄师": ["YOASOBI", "RADWIMPS", "Aimer", "宇多田光", "久石让", "菅田将晖"],
    "YOASOBI": ["米津玄师", "Aimer", "RADWIMPS", "Ado", "Official髭男dism", "LiSA"],
    "久石让": ["坂本龙一", "班得瑞", "理查德克莱德曼", "宗次郎", "林海"],
}

COLD_START_SEEDS = [
    ("周杰伦", "华语R&B"),
    ("陈奕迅", "粤语经典"),
    ("林俊杰", "华语流行"),
    ("邓紫棋", "华语流行"),
    ("毛不易", "治愈民谣"),
    ("告五人", "乐队摇滚"),
    ("周深", "国风古风"),
    ("薛之谦", "华语流行"),
    ("孙燕姿", "华语流行"),
    ("李荣浩", "华语R&B"),
    ("Beyond", "粤语经典"),
    ("Taylor Swift", "欧美流行"),
    ("Alan Walker", "电音DJ"),
    ("久石让", "纯音乐"),
]

_MUSICDL_CACHE = {"checked": False, "available": False, "error": "", "clients": []}
_MUSICDL_LOCK = threading.Lock()


def _configure_android_env(cache_dir):
    d = cache_dir or "/tmp"
    os.makedirs(d, exist_ok=True)
    for var in ("HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "TMPDIR"):
        os.environ[var] = d


def _make_id(*parts):
    raw = "|".join(str(p or "") for p in parts)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:14]


def _normalize_artist(artist):
    if isinstance(artist, list):
        return " / ".join(str(a).strip() for a in artist if str(a).strip()) or "未知歌手"
    return str(artist or "未知歌手").strip() or "未知歌手"


def _extract_primary_artist(artist_str):
    if not artist_str:
        return ""
    return re.split(r"[/、,&,，]", str(artist_str))[0].strip()


def infer_genres(artist_str, name_str=""):
    prim = _extract_primary_artist(artist_str).lower()
    full_a = str(artist_str or "").lower()
    nm = str(name_str or "").lower()
    genres = []
    if prim in ARTIST_TO_GENRES:
        genres.extend(ARTIST_TO_GENRES[prim])
    else:
        for known_a, gs in ARTIST_TO_GENRES.items():
            if known_a and (known_a in full_a or (len(prim) >= 2 and prim in known_a)):
                for g in gs:
                    if g not in genres:
                        genres.append(g)
                if genres:
                    break
    if not genres:
        if any(k in nm for k in ("dj", "remix", "电音", "舞曲", "慢摇")):
            genres.append("电音DJ")
        elif any(k in nm for k in ("纯音乐", "钢琴", "轻音乐", "助眠", "白噪音", "piano", "instrumental")):
            genres.append("纯音乐")
        elif any(k in nm for k in ("粤语", "cantonese")):
            genres.append("粤语经典")
        elif any(k in nm for k in ("古风", "戏腔", "江湖", "长安")):
            genres.append("国风古风")
        elif re.match(r"^[a-zA-Z0-9\s\-'.,!?()]+$", prim) and len(prim) >= 3:
            genres.append("欧美流行")
        else:
            genres.append("华语流行")
    return genres


def _format_duration(val):
    if not val or str(val).upper() == "NULL":
        return ""
    if isinstance(val, (int, float)):
        secs = int(val)
        if secs > 36000:
            secs //= 1000
        return f"{secs // 60:02d}:{secs % 60:02d}"
    s = str(val).strip()
    if s.isdigit():
        secs = int(s)
        if secs > 36000:
            secs //= 1000
        return f"{secs // 60:02d}:{secs % 60:02d}"
    if s.startswith("00:") and len(s) == 8:
        return s[3:]
    return s


def _get_field(obj, keys, default=""):
    for k in keys:
        if isinstance(obj, dict) and k in obj and obj[k] not in (None, "", "NULL", "null"):
            return obj[k]
        if hasattr(obj, k):
            val = getattr(obj, k)
            if val not in (None, "", "NULL", "null"):
                return val
    return default


def _classify_quality(ext, file_size_str="", bitrate=None):
    ext = str(ext or "mp3").lower().lstrip(".")
    br = 0
    try:
        br = int(bitrate or 0)
    except Exception:
        br = 0
    size_mb = 0.0
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*mb", str(file_size_str or "").lower())
    if m:
        try:
            size_mb = float(m.group(1))
        except Exception:
            pass
    if ext in ("flac", "wav", "ape", "alac", "dsf", "dff"):
        if br >= 1400 or size_mb >= 45:
            return "Hi-Res"
        return "SQ"
    if br >= 256 or size_mb >= 6.5 or ext in ("m4a", "aac", "ogg"):
        return "HQ"
    return "标准"


def _quality_rank_score(item_str, quality_pref):
    s = str(item_str).lower()
    is_hires = any(k in s for k in ("hires", "hi_res", "master", "jymaster", "sky", "4000", "24bit", "atmos", "dolby"))
    is_sq = any(k in s for k in ("flac", "lossless", "999", "740", "2000", "sq", "ape", "wav"))
    is_hq = any(k in s for k in ("320", "exhigh", "high", "hq", "192"))
    is_std = any(k in s for k in ("128", "standard", "low", "normal", "96"))

    if quality_pref == "hires":
        return 0 if is_hires else (1 if is_sq else (2 if is_hq else 3))
    if quality_pref == "sq":
        return 0 if is_sq else (1 if is_hires else (2 if is_hq else 3))
    if quality_pref == "hq":
        return 0 if is_hq else (1 if is_std else (2 if is_sq else 3))
    return 0 if is_std else (1 if is_hq else (2 if is_sq else 3))


def _apply_quality_pref(music_client_wrapper, quality):
    if quality not in VALID_QUALITIES:
        return
    sub_clients = getattr(music_client_wrapper, "music_clients", None)
    if not isinstance(sub_clients, dict):
        return
    for sub in sub_clients.values():
        mq = getattr(sub, "MUSIC_QUALITIES", None)
        if isinstance(mq, (list, tuple)) and mq:
            try:
                reordered = sorted(list(mq), key=lambda x: _quality_rank_score(x, quality))
                sub.MUSIC_QUALITIES = type(mq)(reordered) if isinstance(mq, tuple) else reordered
            except Exception:
                pass


# ============================================================
# Engine 1: Real Bundled MusicDL Core
# ============================================================
def _init_musicdl_info():
    with _MUSICDL_LOCK:
        if _MUSICDL_CACHE["checked"]:
            return _MUSICDL_CACHE
        _MUSICDL_CACHE["checked"] = True
        try:
            _configure_android_env(_CACHE_DIR)
            from musicdl import musicdl as mdl
            try:
                from musicdl.modules.sources.base import BaseMusicClient
                BaseMusicClient._listccimpersonates = staticmethod(
                    lambda *a, **kw: ["chrome120", "chrome124", "chrome131", "safari17_0"]
                )
            except Exception:
                pass

            clients = []
            try:
                from musicdl.modules.sources import MusicClientBuilder
                if hasattr(MusicClientBuilder, "REGISTERED_MODULES"):
                    clients = sorted(list(MusicClientBuilder.REGISTERED_MODULES.keys()))
            except Exception:
                pass
            _MUSICDL_CACHE["available"] = True
            _MUSICDL_CACHE["clients"] = clients
        except Exception as e:
            _MUSICDL_CACHE["available"] = False
            _MUSICDL_CACHE["error"] = f"{type(e).__name__}: {e}"
        return _MUSICDL_CACHE


def _musicdl_search(source_id, keyword, limit=6, quality="hq"):
    info = _init_musicdl_info()
    if not info["available"]:
        raise RuntimeError(f"MusicDL未加载: {info['error']}")

    from musicdl import musicdl as mdl
    src_cfg = SOURCE_MAP.get(source_id) or {}
    candidates = src_cfg.get("musicdl") or []
    registered = set(info["clients"])

    chosen = [c for c in candidates if (not registered or c in registered)]
    if not chosen:
        return []

    label = SOURCE_LABEL_MAP.get(source_id, source_id)
    all_items = []
    errors = []
    now_ms = int(time.time() * 1000)

    for client_name in chosen:
        if len(all_items) >= limit:
            break
        try:
            per_cfg = {
                "search_size_per_source": limit,
                "search_size_per_page": limit,
                "strict_limit_search_size_per_page": True,
                "work_dir": _CACHE_DIR,
                "disable_print": True,
                "auto_set_proxies": False,
                "enable_search_curl_cffi": False,
                "enable_parse_curl_cffi": False,
                "enable_download_curl_cffi": False,
                "max_retries": 2,
            }
            if client_name == "GDStudioMusicClient" and src_cfg.get("gd_sources"):
                per_cfg["allowed_music_sources"] = src_cfg["gd_sources"]

            client = mdl.MusicClient(
                music_sources=[client_name],
                init_music_clients_cfg={client_name: per_cfg},
            )
            _apply_quality_pref(client, quality)
            raw_results = client.search(keyword=keyword)
            source_list = []
            if isinstance(raw_results, dict):
                for v in raw_results.values():
                    if isinstance(v, list):
                        source_list.extend(v)
            elif isinstance(raw_results, list):
                source_list = raw_results

            for idx, song in enumerate(source_list[:limit]):
                dl_url = str(_get_field(song, ["download_url", "url", "play_url"], "")).strip()
                if not dl_url.startswith("http"):
                    continue
                name = str(_get_field(song, ["song_name", "name", "title"], "未知歌曲")).strip()
                singer = _normalize_artist(_get_field(song, ["singers", "singer", "artist"], "未知歌手"))
                album = str(_get_field(song, ["album", "album_name"], "")).strip()
                ext = str(_get_field(song, ["ext", "format"], "mp3")).lower().lstrip(".") or "mp3"
                if ext == "m3u8":
                    continue
                cover = str(_get_field(song, ["cover_url", "pic", "cover"], "")).strip()
                size = str(_get_field(song, ["file_size", "size"], "")).strip()
                bitrate = _get_field(song, ["bitrate"], 0)
                lyric = _get_field(song, ["lyric", "lrc"], "")
                if isinstance(lyric, dict):
                    lyric = lyric.get("lyric") or lyric.get("lrc") or ""
                lyric = str(lyric or "")
                if lyric.upper() == "NULL":
                    lyric = ""

                dl_headers = _get_field(song, ["default_download_headers"], {})
                dl_cookies = _get_field(song, ["default_download_cookies"], {})
                if not isinstance(dl_headers, dict):
                    dl_headers = {}
                if not isinstance(dl_cookies, dict):
                    dl_cookies = {}

                sid = f"mdl_{_make_id(client_name, dl_url, idx)}"
                _save_stream_meta(sid, dl_url, source_id, dl_headers, dl_cookies)

                q_badge = _classify_quality(ext, size, bitrate)
                genres = infer_genres(singer, name)
                all_items.append({
                    "id": sid,
                    "raw_id": "",
                    "engine": "musicdl",
                    "name": name,
                    "artist": singer,
                    "album": album,
                    "duration": _format_duration(_get_field(song, ["duration", "duration_s"], "")),
                    "size": size,
                    "ext": ext,
                    "quality": q_badge,
                    "requested_quality": quality,
                    "genre": genres[0],
                    "genres": genres,
                    "source": source_id,
                    "source_label": label,
                    "cover_url": cover if cover.startswith("http") else "",
                    "download_url": dl_url,
                    "lyric": lyric,
                    "fetched_at": now_ms,
                })
        except Exception as e:
            errors.append(f"{client_name}: {e}")

    if not all_items and errors:
        raise RuntimeError("; ".join(errors[:2]))
    return all_items


# ============================================================
# Engine 2: Direct Native Backup (Kuwo with Multi-Quality, Netease, iTunes)
# ============================================================
def _kuwo_direct_search(keyword, limit=6):
    r = requests.get(
        "http://search.kuwo.cn/r.s",
        params={
            "all": keyword,
            "ft": "music",
            "itemset": "web_2013",
            "client": "kt",
            "pn": 0,
            "rn": limit,
            "rformat": "json",
            "encoding": "utf8",
        },
        headers={"User-Agent": DEFAULT_UA, "Referer": "https://www.kuwo.cn/"},
        timeout=8,
        verify=False,
    )
    text = r.text.strip().replace("'", '"')
    try:
        data = json.loads(text)
    except Exception:
        try:
            import json_repair
            data = json_repair.loads(text)
        except Exception:
            return []

    abslist = data.get("abslist") or []
    items = []
    now_ms = int(time.time() * 1000)
    for row in abslist[:limit]:
        rid = str(row.get("MUSICRID") or "").replace("MUSIC_", "").strip()
        name = str(row.get("SONGNAME") or row.get("NAME") or "").strip()
        if not rid or not name:
            continue
        artist = str(row.get("ARTIST") or "未知歌手").replace("&", " / ").strip()
        album = str(row.get("ALBUM") or "").strip()
        dur = _format_duration(row.get("DURATION"))
        pic = str(row.get("web_albumpic_short") or row.get("hts_MVPIC") or "").strip()
        if pic and not pic.startswith("http"):
            pic = "https://img1.kuwo.cn/star/albumcover/" + pic.lstrip("/")
        genres = infer_genres(artist, name)
        items.append({
            "id": f"kw_{rid}",
            "raw_id": rid,
            "engine": "kuwo_direct",
            "name": name,
            "artist": artist,
            "album": album,
            "duration": dur,
            "ext": "mp3",
            "quality": "HQ",
            "genre": genres[0],
            "genres": genres,
            "source": "kuwo",
            "source_label": "酷我",
            "cover_url": pic if pic.startswith("http") else "",
            "download_url": "",
            "lyric": "",
            "fetched_at": now_ms,
        })
    return items


def _kuwo_direct_resolve(rid, quality="hq"):
    if quality == "hires":
        br_chain = [("4000kflac", "flac", "Hi-Res"), ("2000kflac", "flac", "SQ"), ("320kmp3", "mp3", "HQ"), ("128kmp3", "mp3", "标准")]
    elif quality == "sq":
        br_chain = [("2000kflac", "flac", "SQ"), ("320kmp3", "mp3", "HQ"), ("128kmp3", "mp3", "标准")]
    elif quality == "standard":
        br_chain = [("128kmp3", "mp3", "标准"), ("320kmp3", "mp3", "HQ")]
    else:
        br_chain = [("320kmp3", "mp3", "HQ"), ("128kmp3", "mp3", "标准")]

    for br, ext, q_badge in br_chain:
        endpoint = f"https://mobi.kuwo.cn/mobi.s?f=web&source=kwplayer_ar_5.1.0.0_B_jiakong_vh.apk&type=convert_url_with_sign&rid={rid}&br={br}"
        try:
            r = requests.get(endpoint, headers={"User-Agent": DEFAULT_UA}, timeout=7, verify=False)
            txt = r.text.strip()
            if txt.startswith("http"):
                actual_ext = "flac" if ".flac" in txt.lower() else ext
                actual_q = q_badge if actual_ext == ext else ("SQ" if actual_ext == "flac" else "HQ")
                return txt, actual_ext, actual_q
            if txt.startswith("{"):
                j = r.json()
                u = (j.get("data", {}).get("url") or j.get("url") or "").strip()
                if u.startswith("http"):
                    actual_ext = "flac" if ".flac" in u.lower() else ext
                    actual_q = q_badge if actual_ext == ext else ("SQ" if actual_ext == "flac" else "HQ")
                    return u, actual_ext, actual_q
        except Exception:
            continue

    try:
        r = requests.get(
            f"http://antiserver.kuwo.cn/anti.s?type=convert_url&rid=MUSIC_{rid}&format=mp3&response=url",
            headers={"User-Agent": DEFAULT_UA},
            timeout=6,
            verify=False,
        )
        txt = r.text.strip()
        if txt.startswith("http"):
            return txt, "mp3", "标准"
    except Exception:
        pass
    return "", "mp3", "HQ"


def _kuwo_direct_lyric(rid):
    try:
        r = requests.get(
            f"http://m.kuwo.cn/newh5/singles/songinfoandlrc?musicId={rid}",
            headers={"User-Agent": DEFAULT_UA},
            timeout=6,
            verify=False,
        )
        lrclist = r.json().get("data", {}).get("lrclist") or []
        lines = []
        for item in lrclist:
            t = float(item.get("time") or 0)
            txt = str(item.get("lineLyric") or "").strip()
            if txt:
                mm = int(t // 60)
                ss = t % 60
                lines.append(f"[{mm:02d}:{ss:05.2f}]{txt}")
        return "\n".join(lines)
    except Exception:
        return ""


def _netease_direct_search(keyword, limit=6):
    r = requests.post(
        "https://music.163.com/api/cloudsearch/pc",
        data={"s": keyword, "type": 1, "limit": limit, "offset": 0},
        headers={
            "User-Agent": DEFAULT_UA,
            "Referer": "https://music.163.com/",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=8,
        verify=False,
    )
    songs = r.json().get("result", {}).get("songs") or []
    items = []
    now_ms = int(time.time() * 1000)
    for s in songs[:limit]:
        sid = str(s.get("id") or "")
        name = str(s.get("name") or "").strip()
        if not sid or not name:
            continue
        ars = [a.get("name", "") for a in (s.get("ar") or s.get("artists") or []) if a.get("name")]
        artist = " / ".join(ars) or "未知歌手"
        al = s.get("al") or s.get("album") or {}
        album = str(al.get("name") or "").strip()
        pic = str(al.get("picUrl") or "").strip()
        if pic.startswith("http://"):
            pic = "https://" + pic[7:]
        genres = infer_genres(artist, name)
        items.append({
            "id": f"ne_{sid}",
            "raw_id": sid,
            "engine": "netease_direct",
            "name": name,
            "artist": artist,
            "album": album,
            "duration": _format_duration(s.get("dt") or s.get("duration")),
            "ext": "mp3",
            "quality": "HQ",
            "genre": genres[0],
            "genres": genres,
            "source": "netease",
            "source_label": "网易云",
            "cover_url": pic,
            "download_url": "",
            "lyric": "",
            "fetched_at": now_ms,
        })
    return items


def _netease_direct_resolve(sid):
    outer = f"https://music.163.com/song/media/outer/url?id={sid}.mp3"
    try:
        r = requests.get(
            outer,
            headers={"User-Agent": DEFAULT_UA, "Referer": "https://music.163.com/"},
            allow_redirects=False,
            timeout=6,
            verify=False,
        )
        loc = r.headers.get("Location") or ""
        if loc.startswith("http") and "/404" not in loc:
            return loc
    except Exception:
        pass
    return ""


def _netease_direct_lyric(sid):
    try:
        r = requests.get(
            f"https://music.163.com/api/song/lyric?id={sid}&lv=1&tv=-1",
            headers={"User-Agent": DEFAULT_UA, "Referer": "https://music.163.com/"},
            timeout=6,
            verify=False,
        )
        return str(r.json().get("lrc", {}).get("lyric") or "")
    except Exception:
        return ""


def _itunes_search(keyword, limit=5):
    r = requests.get(
        "https://itunes.apple.com/search",
        params={"term": keyword, "media": "music", "entity": "song", "limit": limit, "country": "CN"},
        headers={"User-Agent": DEFAULT_UA},
        timeout=8,
        verify=False,
    )
    results = r.json().get("results") or []
    items = []
    now_ms = int(time.time() * 1000)
    for row in results[:limit]:
        preview = str(row.get("previewUrl") or "").strip()
        name = str(row.get("trackName") or "").strip()
        if not preview or not name:
            continue
        cover = str(row.get("artworkUrl100") or "").replace("100x100bb", "500x500bb")
        artist = str(row.get("artistName") or "未知歌手")
        sid = f"it_{row.get('trackId')}"
        _save_stream_meta(sid, preview, "itunes")
        genres = infer_genres(artist, name)
        items.append({
            "id": sid,
            "raw_id": str(row.get("trackId") or ""),
            "engine": "itunes",
            "name": name,
            "artist": artist,
            "album": str(row.get("collectionName") or ""),
            "duration": _format_duration(row.get("trackTimeMillis")),
            "ext": "m4a",
            "quality": "试听",
            "genre": genres[0],
            "genres": genres,
            "source": "itunes",
            "source_label": "全球曲库",
            "cover_url": cover,
            "download_url": preview,
            "lyric": "",
            "fetched_at": now_ms,
        })
    return items


# ============================================================
# Unified Search & Quality-Aware Smart Resolver
# ============================================================
def _search_one_platform(source_id, keyword, limit=6, quality="hq"):
    items = []
    errs = []

    try:
        items.extend(_musicdl_search(source_id, keyword, limit=limit, quality=quality))
    except Exception as e:
        errs.append(f"MDL:{e}")

    if len(items) < 2:
        if source_id in ("kuwo", "gdstudio", "free"):
            try:
                items.extend(_kuwo_direct_search(keyword, limit=limit))
            except Exception as e:
                errs.append(f"KuwoDirect:{e}")
        elif source_id == "netease":
            try:
                items.extend(_netease_direct_search(keyword, limit=limit))
            except Exception as e:
                errs.append(f"NeteaseDirect:{e}")

    return items, "; ".join(errs)


def search_music(keyword, sources, limit=6, quality="hq"):
    if quality not in VALID_QUALITIES:
        quality = "hq"
    valid_sources = [s for s in sources if s in SOURCE_MAP]
    if not valid_sources:
        valid_sources = [s["id"] for s in SOURCES if s["default"]]

    by_src = {}
    errors = {}

    with ThreadPoolExecutor(max_workers=min(len(valid_sources), 5)) as pool:
        fmap = {pool.submit(_search_one_platform, s, keyword, limit, quality): s for s in valid_sources}
        try:
            for fut in as_completed(fmap, timeout=22):
                src = fmap[fut]
                try:
                    res, err = fut.result(timeout=18)
                    if res:
                        by_src[src] = res
                    if err and not res:
                        errors[SOURCE_LABEL_MAP.get(src, src)] = err
                except Exception as e:
                    errors[SOURCE_LABEL_MAP.get(src, src)] = str(e)
        except Exception:
            pass

    if not any(by_src.values()):
        for fn, tag in ((_kuwo_direct_search, "kuwo"), (_netease_direct_search, "netease"), (_itunes_search, "itunes")):
            try:
                res = fn(keyword, limit=6)
                if res:
                    by_src[tag] = res
                    break
            except Exception as e:
                errors[tag] = str(e)

    merged = []
    seen = set()
    max_len = max((len(v) for v in by_src.values()), default=0)
    order = valid_sources + [k for k in by_src.keys() if k not in valid_sources]
    for i in range(max_len):
        for src in order:
            lst = by_src.get(src)
            if lst and i < len(lst):
                item = lst[i]
                key = (item["name"].lower(), item["artist"].lower(), item["source"])
                if key not in seen:
                    seen.add(key)
                    merged.append(item)

    return {"songs": merged, "errors": errors, "total": len(merged), "quality": quality}


def resolve_playable_song(song):
    sid = str(song.get("id") or "")
    engine = song.get("engine") or ""
    source = song.get("source") or "gdstudio"
    raw_id = str(song.get("raw_id") or "")
    name = str(song.get("name") or "").strip()
    artist = str(song.get("artist") or "").strip()
    req_quality = str(song.get("quality_pref") or song.get("requested_quality") or "hq")
    if req_quality not in VALID_QUALITIES:
        req_quality = "hq"

    force_refresh = bool(song.get("force_refresh"))
    force_fallback = bool(song.get("force_fallback"))
    prev_q = str(song.get("requested_quality") or "")
    quality_changed = bool(prev_q and prev_q != req_quality)

    dl_url = "" if (force_refresh or force_fallback or quality_changed) else str(song.get("download_url") or "").strip()
    cover = str(song.get("cover_url") or "").strip()
    lyric = str(song.get("lyric") or "").strip()
    ext = str(song.get("ext") or "mp3")
    quality_badge = str(song.get("quality") or "HQ")
    resolved_from = song.get("source_label") or SOURCE_LABEL_MAP.get(source, source)

    if not force_fallback:
        if engine == "kuwo_direct" and raw_id:
            if not dl_url:
                dl_url, ext, quality_badge = _kuwo_direct_resolve(raw_id, quality=req_quality)
            if not lyric:
                lyric = _kuwo_direct_lyric(raw_id)
        elif engine == "netease_direct" and raw_id and req_quality in ("standard", "hq"):
            if not dl_url:
                dl_url = _netease_direct_resolve(raw_id)
                ext = "mp3"
                quality_badge = "标准"
            if not lyric:
                lyric = _netease_direct_lyric(raw_id)

    if dl_url.startswith("http") and not lyric and name:
        try:
            cands = _netease_direct_search(f"{name} {_extract_primary_artist(artist)}", limit=1)
            if cands:
                lyric = _netease_direct_lyric(cands[0]["raw_id"])
                if not cover and cands[0].get("cover_url"):
                    cover = cands[0]["cover_url"]
        except Exception:
            pass

    if not dl_url.startswith("http") and name:
        q = f"{name} {_extract_primary_artist(artist)}" if artist and artist != "未知歌手" else name
        if req_quality in ("sq", "hires"):
            backup_order = ["gdstudio", "kuwo", "qq", "netease", "free"]
        else:
            backup_order = ["gdstudio", "kuwo", "free", "netease"]
        if force_fallback and source in backup_order:
            backup_order.remove(source)
            backup_order.append(source)

        best_candidate = None
        for backup_src in backup_order:
            try:
                cands = _musicdl_search(backup_src, q, limit=3, quality=req_quality)
                if not cands:
                    continue
                c = cands[0]
                if best_candidate is None:
                    best_candidate = (backup_src, c)
                if req_quality in ("sq", "hires"):
                    if c.get("ext") in ("flac", "wav", "ape", "alac"):
                        best_candidate = (backup_src, c)
                        break
                else:
                    best_candidate = (backup_src, c)
                    break
            except Exception:
                continue

        if best_candidate:
            backup_src, c = best_candidate
            dl_url = c["download_url"]
            sid = c["id"]
            source = backup_src
            ext = c.get("ext") or "mp3"
            quality_badge = c.get("quality") or "HQ"
            tag_suffix = "(自动换源)" if force_fallback else f"({quality_badge})"
            resolved_from = f"{SOURCE_LABEL_MAP.get(backup_src, backup_src)}{tag_suffix}"
            if not cover and c.get("cover_url"):
                cover = c["cover_url"]
            if not lyric and c.get("lyric"):
                lyric = c["lyric"]

    if not dl_url.startswith("http") and name:
        try:
            cands = _kuwo_direct_search(name, limit=3)
            for c in cands:
                u, e2, qb2 = _kuwo_direct_resolve(c["raw_id"], quality=req_quality)
                if u.startswith("http"):
                    dl_url, ext, quality_badge = u, e2, qb2
                    sid = c["id"]
                    source = "kuwo"
                    resolved_from = f"酷我({qb2})"
                    if not cover:
                        cover = c.get("cover_url") or ""
                    if not lyric:
                        lyric = _kuwo_direct_lyric(c["raw_id"])
                    break
        except Exception:
            pass

    if not dl_url.startswith("http") and name:
        try:
            cands = _itunes_search(name, limit=2)
            if cands:
                dl_url = cands[0]["download_url"]
                sid = cands[0]["id"]
                source = "itunes"
                ext = "m4a"
                quality_badge = "试听"
                resolved_from = "全球曲库(试听)"
                if not cover:
                    cover = cands[0].get("cover_url") or ""
        except Exception:
            pass

    if dl_url.startswith("http") and not _get_stream_meta(sid):
        _save_stream_meta(sid, dl_url, source)

    return {
        "ok": dl_url.startswith("http"),
        "id": sid,
        "download_url": dl_url,
        "cover_url": cover,
        "lyric": lyric,
        "ext": ext,
        "quality": quality_badge,
        "requested_quality": req_quality,
        "source": source,
        "resolved_from": resolved_from,
        "fetched_at": int(time.time() * 1000),
    }


# ============================================================
# Smart "Guess You Like" Engine: Favorites Boost + Dislike Type Filtering
# ============================================================
def recommend_songs(profile, sources=None, count=15, quality="hq"):
    artist_scores = dict(profile.get("artist_scores") or {})
    genre_scores = dict(profile.get("genre_scores") or {})
    favorite_artists = list(profile.get("favorite_artists") or [])
    favorite_genres = list(profile.get("favorite_genres") or [])
    disliked_artists = set(a.lower() for a in (profile.get("disliked_artists") or []))
    disliked_genres = set(g for g in (profile.get("disliked_genres") or []))
    disliked_songs = set(s.lower() for s in (profile.get("disliked_songs") or []))
    recent_keys = set(s.lower() for s in (profile.get("recent_keys") or []))

    # Strong boost from Favorites
    fav_artist_set = set()
    for a in favorite_artists:
        pa = _extract_primary_artist(a)
        if pa and pa.lower() not in disliked_artists and pa != "未知歌手":
            fav_artist_set.add(pa)
            artist_scores[pa] = artist_scores.get(pa, 0) + 8
            for g in infer_genres(pa):
                if g not in disliked_genres:
                    genre_scores[g] = genre_scores.get(g, 0) + 4

    for g in favorite_genres:
        if g and g not in disliked_genres:
            genre_scores[g] = genre_scores.get(g, 0) + 5

    def _is_artist_blocked(artist_name):
        if not artist_name or artist_name == "未知歌手":
            return True
        if artist_name.lower() in disliked_artists:
            return True
        if disliked_genres:
            a_genres = infer_genres(artist_name)
            if a_genres and all(g in disliked_genres for g in a_genres):
                return True
        return False

    ranked_artists = [
        (a, sc) for a, sc in artist_scores.items()
        if sc > 0 and not _is_artist_blocked(a)
    ]
    ranked_artists.sort(key=lambda x: x[1], reverse=True)

    ranked_genres = [
        (g, sc) for g, sc in genre_scores.items()
        if sc > 0 and g not in disliked_genres and g in GENRE_ARTISTS
    ]
    ranked_genres.sort(key=lambda x: x[1], reverse=True)

    seeds = []
    used_seed_artists = set()
    taste_summary = []

    if ranked_artists or ranked_genres:
        top_artists = [a for a, _ in ranked_artists[:5]]
        top_genres = [g for g, _ in ranked_genres[:3]]
        taste_summary = (top_artists[:2] + top_genres[:2])[:3]

        for a in random.sample(top_artists[:4], k=min(2, len(top_artists[:4]))):
            reason = f"来自收藏 · {a}" if a in fav_artist_set else f"常听歌手 · {a}"
            seeds.append((a, reason))
            used_seed_artists.add(a.lower())

        for g in top_genres[:2]:
            pool_arts = [
                a for a in GENRE_ARTISTS.get(g, [])
                if a.lower() not in used_seed_artists and not _is_artist_blocked(a)
            ]
            if pool_arts:
                pick = random.choice(pool_arts)
                tag_prefix = "收藏风格" if g in favorite_genres else "偏爱风格"
                seeds.append((pick, f"{tag_prefix} · {g}"))
                used_seed_artists.add(pick.lower())

        sim_pool = []
        for a in top_artists[:3]:
            for key_artist, related in SIMILAR_ARTISTS.items():
                if key_artist.lower() in a.lower() or a.lower() in key_artist.lower():
                    for rel in related:
                        if rel.lower() not in used_seed_artists and not _is_artist_blocked(rel):
                            sim_pool.append((rel, f"相似推荐 · 来自{key_artist}"))
        if sim_pool:
            rel, rsn = random.choice(sim_pool)
            seeds.append((rel, rsn))
            used_seed_artists.add(rel.lower())

        explore = [
            (a, g) for a, g in COLD_START_SEEDS
            if a.lower() not in used_seed_artists and g not in disliked_genres and not _is_artist_blocked(a)
        ]
        if explore and len(seeds) < 5:
            ex_a, ex_g = random.choice(explore)
            seeds.append((ex_a, f"发现新声 · {ex_g}"))
    else:
        valid_cold = [
            (a, g) for a, g in COLD_START_SEEDS
            if g not in disliked_genres and not _is_artist_blocked(a)
        ]
        if not valid_cold:
            valid_cold = COLD_START_SEEDS
        for a, g in random.sample(valid_cold, k=min(4, len(valid_cold))):
            seeds.append((a, f"精选推荐 · {g}"))

    rec_sources = [s for s in (sources or []) if s in ("gdstudio", "kuwo", "netease", "free")]
    if not rec_sources:
        rec_sources = ["gdstudio", "kuwo"]

    collected = []
    with ThreadPoolExecutor(max_workers=min(max(len(seeds), 1), 4)) as pool:
        fmap = {}
        for idx, (artist_kw, reason) in enumerate(seeds):
            src = rec_sources[idx % len(rec_sources)]
            fmap[pool.submit(_search_one_platform, src, artist_kw, 5, quality)] = (artist_kw, reason)
        try:
            for fut in as_completed(fmap, timeout=18):
                artist_kw, reason = fmap[fut]
                try:
                    songs, _ = fut.result(timeout=14)
                    for s in songs:
                        s_copy = dict(s)
                        s_copy["rec_reason"] = reason
                        collected.append(s_copy)
                except Exception:
                    continue
        except Exception:
            pass

    random.shuffle(collected)
    final_songs = []
    seen_title = set()
    for s in collected:
        prim = _extract_primary_artist(s.get("artist"))
        if _is_artist_blocked(prim):
            continue
        s_genres = s.get("genres") or infer_genres(s.get("artist"), s.get("name"))
        if disliked_genres and s_genres and any(g in disliked_genres for g in s_genres):
            continue
        k = f"{s.get('name', '').lower()}|{prim.lower()}"
        if k in disliked_songs or k in recent_keys or s.get("name", "").lower() in seen_title:
            continue
        seen_title.add(s.get("name", "").lower())
        final_songs.append(s)
        if len(final_songs) >= count:
            break

    if len(final_songs) < 5:
        for s in collected:
            prim = _extract_primary_artist(s.get("artist"))
            if _is_artist_blocked(prim):
                continue
            nm = s.get("name", "").lower()
            if nm not in seen_title:
                seen_title.add(nm)
                final_songs.append(s)
            if len(final_songs) >= count:
                break

    subtitle = (
        f"融合你的收藏与偏好：{' · '.join(taste_summary)}"
        if taste_summary
        else "收藏几首喜欢的歌，推荐会立刻懂你的口味"
    )
    return {
        "songs": final_songs,
        "subtitle": subtitle,
        "personalized": bool(taste_summary),
        "top_genres": [g for g, _ in ranked_genres[:4]],
        "total": len(final_songs),
    }


def run_diagnostics():
    results = {}
    mdl_info = _init_musicdl_info()
    results["MusicDL核心引擎"] = {
        "ok": mdl_info["available"],
        "detail": f"已加载 {len(mdl_info['clients'])} 个内核音源" if mdl_info["available"] else mdl_info["error"],
    }
    checks = [
        ("全网免VIP (GDStudio)", lambda: len(_musicdl_search("gdstudio", "稻香", limit=2))),
        ("网易云 (MusicDL)", lambda: len(_musicdl_search("netease", "稻香", limit=2))),
        ("QQ音乐 (MusicDL)", lambda: len(_musicdl_search("qq", "稻香", limit=2))),
        ("酷我 (MusicDL)", lambda: len(_musicdl_search("kuwo", "稻香", limit=2))),
        ("曲库聚合 (免VIP站点)", lambda: len(_musicdl_search("free", "稻香", limit=2))),
        ("酷我直连备用", lambda: len(_kuwo_direct_search("稻香", limit=2))),
    ]
    for name, fn in checks:
        t0 = time.time()
        try:
            cnt = fn()
            ms = int((time.time() - t0) * 1000)
            results[name] = {"ok": cnt > 0, "detail": f"可用 (返回{cnt}条, {ms}ms)"}
        except Exception as e:
            results[name] = {"ok": False, "detail": str(e)[:120]}
    return results


def _build_proxy_headers_cookies(song_id, source_id, client_range=None):
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "*/*",
    }
    cookies = {}
    meta = _get_stream_meta(song_id) if song_id else None
    if meta:
        for k, v in (meta.get("headers") or {}).items():
            if k.lower() not in ("host", "content-length", "accept-encoding", "range"):
                headers[k] = v
        cookies = meta.get("cookies") or {}

    if "Referer" not in headers and "referer" not in headers:
        ref = REFERER_MAP.get(source_id)
        if ref:
            headers["Referer"] = ref

    if client_range:
        headers["Range"] = client_range
    return headers, cookies


class _DaemonThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SoundTrackHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8", errors="replace"))

    def _serve_index(self):
        index_path = os.path.join(_WEB_DIR, "index.html")
        with open(index_path, "rb") as f:
            content = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(content)

    def do_HEAD(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/stream":
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Connection", "close")
        self.end_headers()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/resolve":
            try:
                body = self._read_json_body()
                res = resolve_playable_song(body)
                self._send_json(res)
            except Exception as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if path == "/api/recommend":
            try:
                body = self._read_json_body()
                profile = body.get("profile") or {}
                sources = body.get("sources") or []
                count = int(body.get("count") or 15)
                quality = str(body.get("quality") or "hq")
                res = recommend_songs(profile, sources=sources, count=count, quality=quality)
                self._send_json(res)
            except Exception as e:
                self._send_json({"songs": [], "error": str(e), "trace": traceback.format_exc()}, status=500)
            return

        self.send_error(404, "Not found")

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._serve_index()
            return

        if path == "/api/health":
            self._send_json({"ok": True, "time": int(time.time()), "version": "5.0.0"})
            return

        if path == "/api/sources":
            self._send_json({
                "sources": SOURCES,
                "qualities": QUALITY_OPTIONS,
                "genres": list(GENRE_ARTISTS.keys()),
            })
            return

        if path == "/api/diagnostics":
            self._send_json(run_diagnostics())
            return

        if path == "/api/search":
            keyword = (qs.get("q") or [""])[0].strip()
            src_param = (qs.get("sources") or [""])[0].strip()
            quality = (qs.get("quality") or ["hq"])[0].strip()
            sources = [s.strip() for s in src_param.split(",") if s.strip()]
            if not keyword:
                self._send_json({"songs": [], "errors": {}, "total": 0})
                return
            try:
                result = search_music(keyword, sources, limit=6, quality=quality)
                self._send_json(result)
            except Exception as e:
                self._send_json({"songs": [], "errors": {"engine": str(e)}, "trace": traceback.format_exc()}, status=500)
            return

        if path in ("/api/stream", "/api/download_file"):
            url = (qs.get("url") or [""])[0].strip()
            source = (qs.get("source") or [""])[0].strip()
            song_id = (qs.get("sid") or [""])[0].strip()
            filename = (qs.get("filename") or ["song.mp3"])[0].strip()
            is_download = (path == "/api/download_file")
            if not url.startswith("http"):
                self.send_error(400, "Invalid url")
                return
            self._proxy_audio(url, source, song_id, is_download, filename)
            return

        self.send_error(404, "Not found")

    def _proxy_audio(self, url, source, song_id="", is_download=False, filename="song.mp3"):
        client_range = self.headers.get("Range")
        headers, cookies = _build_proxy_headers_cookies(song_id, source, None if is_download else client_range)
        try:
            with requests.get(
                url,
                headers=headers,
                cookies=cookies or None,
                stream=True,
                timeout=20,
                allow_redirects=True,
                verify=False,
            ) as resp:
                status = resp.status_code
                raw_ctype = (resp.headers.get("Content-Type") or "audio/mpeg").lower()
                if status >= 400 or any(bad in raw_ctype for bad in ("text/html", "application/json", "text/xml", "text/plain")):
                    self.send_error(502, f"Upstream non-audio response: HTTP {status} ({raw_ctype})")
                    return

                ctype = "audio/mpeg" if "octet-stream" in raw_ctype else resp.headers.get("Content-Type", "audio/mpeg")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                if "Content-Length" in resp.headers:
                    self.send_header("Content-Length", resp.headers["Content-Length"])
                if "Content-Range" in resp.headers:
                    self.send_header("Content-Range", resp.headers["Content-Range"])
                if is_download:
                    quoted = urllib.parse.quote(filename)
                    self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quoted}")
                self.send_header("Connection", "close")
                self.end_headers()

                for chunk in resp.iter_content(chunk_size=32768):
                    if not chunk:
                        continue
                    try:
                        self.wfile.write(chunk)
                    except (BrokenPipeError, ConnectionResetError):
                        break
        except Exception as e:
            try:
                self.send_error(502, f"Proxy error: {e}")
            except Exception:
                pass


def start_server_async(port=18520, cache_dir="/tmp"):
    global _SERVER_THREAD, _SERVER_INSTANCE, _CACHE_DIR
    _CACHE_DIR = cache_dir or "/tmp"
    _configure_android_env(_CACHE_DIR)
    if _SERVER_THREAD and _SERVER_THREAD.is_alive():
        return True

    def _run():
        global _SERVER_INSTANCE
        _SERVER_INSTANCE = _DaemonThreadingHTTPServer(("127.0.0.1", int(port)), SoundTrackHandler)
        _SERVER_INSTANCE.serve_forever()

    _SERVER_THREAD = threading.Thread(target=_run, daemon=True)
    _SERVER_THREAD.start()
    return True
