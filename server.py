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
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from requests.adapters import HTTPAdapter
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Patch 1: Strip unsupported 'br'/'zstd' + enforce hard HTTP timeout caps so hung APIs never freeze search/playback
_ORIG_SESSION_REQUEST = requests.Session.request


def _sanitize_accept_encoding(headers):
    if not headers:
        return
    for k in list(headers.keys()):
        if str(k).lower() == "accept-encoding":
            val = str(headers[k])
            if "br" in val.lower() or "zstd" in val.lower():
                headers[k] = "gzip, deflate"


def _clamp_timeout(timeout_val, is_stream=False):
    max_conn = 5.0 if is_stream else 3.5
    max_read = 16.0 if is_stream else 6.5
    if timeout_val is None:
        return (max_conn, max_read)
    if isinstance(timeout_val, (int, float)):
        v = float(timeout_val)
        return (min(v, max_conn), min(v, max_read))
    if isinstance(timeout_val, (tuple, list)) and len(timeout_val) >= 2:
        c = float(timeout_val[0]) if timeout_val[0] is not None else max_conn
        r = float(timeout_val[1]) if timeout_val[1] is not None else max_read
        return (min(c, max_conn), min(r, max_read))
    return (max_conn, max_read)


def _patched_session_request(self, method, url, *args, **kwargs):
    _sanitize_accept_encoding(self.headers)
    req_headers = kwargs.get("headers")
    if isinstance(req_headers, dict):
        req_headers = dict(req_headers)
        _sanitize_accept_encoding(req_headers)
        kwargs["headers"] = req_headers
    is_stream = bool(kwargs.get("stream"))
    kwargs["timeout"] = _clamp_timeout(kwargs.get("timeout"), is_stream=is_stream)
    return _ORIG_SESSION_REQUEST(self, method, url, *args, **kwargs)


# Pooled HTTP session specifically for fast low-latency audio streaming proxy
_PROXY_SESSION = requests.Session()
_PROXY_ADAPTER = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0)
_PROXY_SESSION.mount("http://", _PROXY_ADAPTER)
_PROXY_SESSION.mount("https://", _PROXY_ADAPTER)


def _run_tasks_nonblocking(tasks, max_workers=4, hard_timeout=9.0, early_stop_fn=None):
    """
    Execute callables concurrently with a strict wall-clock deadline.
    CRITICAL: Uses pool.shutdown(wait=False) instead of `with ThreadPoolExecutor`
    so a single slow/hung music platform NEVER blocks returning already-completed results!
    `tasks`: list of (key, callable)
    Returns: (results_dict, errors_dict)
    """
    results = {}
    errors = {}
    if not tasks:
        return results, errors
    pool = ThreadPoolExecutor(max_workers=min(max_workers, len(tasks)))
    try:
        pending = {pool.submit(fn): key for key, fn in tasks}
        deadline = time.monotonic() + hard_timeout
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done, _ = wait(pending.keys(), timeout=min(remaining, 0.5), return_when=FIRST_COMPLETED)
            for fut in done:
                key = pending.pop(fut)
                try:
                    results[key] = fut.result(timeout=0)
                except Exception as e:
                    errors[key] = str(e)
            if early_stop_fn and early_stop_fn(results):
                break
        for fut, key in pending.items():
            fut.cancel()
            errors[key] = "响应超时，已自动跳过"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return results, errors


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
_STREAM_META_MAX = 900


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

# Upgraded Original-Copyright-First Source Roster (Tencent/QQ/Migu/TuneHub/VIP-Unlock first!)
SOURCES = [
    {"id": "gdstudio", "label": "全网免VIP", "color": "#22D59C", "default": True,
     "musicdl": ["GDStudioMusicClient"], "allowed_sources": ["tencent", "netease"]},
    {"id": "migu", "label": "咪咕原唱", "color": "#FF2E63", "default": True,
     "musicdl": ["MiguMusicClient"]},
    {"id": "qq", "label": "QQ音乐", "color": "#16B07E", "default": True,
     "musicdl": ["QQMusicClient"]},
    {"id": "netease", "label": "网易云", "color": "#E60026", "default": True,
     "musicdl": ["NeteaseMusicClient"]},
    {"id": "tunehub", "label": "原唱解锁", "color": "#0EA5E9", "default": False,
     "musicdl": ["TuneHubMusicClient"], "allowed_sources": ["qq", "migu"]},
    {"id": "vip_unlock", "label": "VIP聚合", "color": "#8B5CF6", "default": False,
     "musicdl": ["XiaoBaiMusicClient", "JBSouMusicClient"], "allowed_sources": ["qq", "netease"]},
    {"id": "kugou", "label": "酷狗", "color": "#0080FF", "default": False,
     "musicdl": ["KugouMusicClient"]},
    {"id": "bodian", "label": "波点音乐", "color": "#00B894", "default": False,
     "musicdl": ["BodianMusicClient"]},
    {"id": "kuwo", "label": "酷我", "color": "#FFAA00", "default": False,
     "musicdl": ["KuwoMusicClient"]},
    {"id": "free", "label": "第三方站", "color": "#64748B", "default": False,
     "musicdl": ["GequbaoMusicClient", "FangpiMusicClient", "MituMusicClient"]},
]

SOURCE_MAP = {s["id"]: s for s in SOURCES}
SOURCE_LABEL_MAP = {s["id"]: s["label"] for s in SOURCES}

REFERER_MAP = {
    "gdstudio": "https://music.gdstudio.org/",
    "tunehub": "https://y.qq.com/",
    "vip_unlock": "https://music.90svip.cn/",
    "netease": "https://music.163.com/",
    "qq": "https://y.qq.com/",
    "kuwo": "https://www.kuwo.cn/",
    "kugou": "https://www.kugou.com/",
    "migu": "https://music.migu.cn/",
    "free": "https://www.gequbao.com/",
    "bodian": "https://bodian.kuwo.cn/",
}

DEFAULT_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)

# ============================================================
# Genre Taxonomy, Known Original Artists & Anti-Cover Engine
# ============================================================
GENRE_ARTISTS = {
    "华语R&B": ["周杰伦", "陶喆", "方大同", "王力宏", "林俊杰", "袁娅维", "胡彦斌", "潘玮柏", "李荣浩", "周兴哲"],
    "华语流行": ["林俊杰", "邓紫棋", "薛之谦", "孙燕姿", "梁静茹", "田馥甄", "周深", "汪苏泷", "许嵩", "张杰", "单依纯", "林宥嘉", "蔡依林", "王菲", "张碧晨", "郁可唯", "张靓颖", "莫文蔚", "蔡健雅", "萧敬腾", "李宇春", "那英", "刘若英", "张惠妹", "华晨宇", "胡夏", "徐佳莹", "颜人中", "A-Lin"],
    "粤语经典": ["陈奕迅", "张学友", "张国荣", "Beyond", "杨千嬅", "古巨基", "李克勤", "陈慧娴", "林忆莲", "张敬轩", "容祖儿", "谭咏麟", "陈百强", "谢霆锋", "刘德华", "黎明", "郭富城", "梅艳芳", "郑中基", "林子祥", "叶倩文", "许冠杰", "郑秀文", "卫兰", "周慧敏"],
    "治愈民谣": ["毛不易", "赵雷", "房东的猫", "陈粒", "朴树", "李健", "宋冬野", "马頔", "郭顶", "老狼", "好妹妹", "雷光夏", "陈绮贞", "张悬", "焦迈奇", "谢春花"],
    "乐队摇滚": ["五月天", "告五人", "许巍", "伍佰", "草东没有派对", "逃跑计划", "落日飞车", "苏打绿", "回春丹", "万能青年旅店", "棱镜", "黑豹乐队", "痛仰", "新裤子", "汪峰", "郑钧", "崔健", "二手玫瑰", "旅行团", "GALA", "水木年华", "羽泉", "飞儿乐团", "S.H.E", "动力火车", "信乐团"],
    "国风古风": ["许嵩", "周深", "银临", "河图", "双笙", "等什么君", "霍尊", "李玉刚", "胡彦斌", "音频怪物", "小曲儿"],
    "欧美流行": ["Taylor Swift", "Ed Sheeran", "Adele", "Justin Bieber", "Charlie Puth", "Bruno Mars", "Lana Del Rey", "Billie Eilish", "Coldplay", "Maroon 5", "The Weeknd", "Katy Perry", "Olivia Rodrigo", "Sia", "Lady Gaga", "Rihanna", "Ariana Grande", "Shawn Mendes", "Sam Smith", "Imagine Dragons", "OneRepublic", "Linkin Park", "Michael Jackson", "Westlife", "Backstreet Boys"],
    "电音DJ": ["Alan Walker", "Avicii", "Marshmello", "The Chainsmokers", "Kygo", "Martin Garrix", "Calvin Harris", "David Guetta", "Vicetone", "Illenium"],
    "日系ACG": ["米津玄师", "YOASOBI", "Aimer", "RADWIMPS", "宇多田光", "Ado", "Official髭男dism", "菅田将晖", "LiSA", "中岛美嘉", "泽野弘之", "周杰伦", "滨崎步", "仓木麻衣"],
    "纯音乐": ["久石让", "坂本龙一", "班得瑞", "理查德克莱德曼", "宗次郎", "林海"],
    "说唱Rap": ["GAI周延", "马思唯", "法老", "艾热", "派克特", "热狗", "顽童MJ116", "Jony J", "弹壳", "Tizzy T", "Eminem"],
    "动感热歌": ["凤凰传奇", "刀郎", "大张伟", "筷子兄弟", "任贤齐", "降央卓玛", "王杰", "郑智化", "张震岳", "罗大佑", "李宗盛", "周华健", "齐秦", "张信哲", "林志炫", "费玉清", "邓丽君"],
}

ARTIST_TO_GENRES = {}
KNOWN_ORIGINAL_ARTISTS = set()
for _g, _arts in GENRE_ARTISTS.items():
    for _a in _arts:
        low = _a.lower()
        ARTIST_TO_GENRES.setdefault(low, []).append(_g)
        KNOWN_ORIGINAL_ARTISTS.add(low)

# High-frequency classic songs -> Original Singer mapping (prevents covers hijacking song-name searches!)
KNOWN_SONG_ORIGINALS = {
    "稻香": "周杰伦", "晴天": "周杰伦", "七里香": "周杰伦", "青花瓷": "周杰伦",
    "夜曲": "周杰伦", "告白气球": "周杰伦", "花海": "周杰伦", "兰亭序": "周杰伦",
    "枫": "周杰伦", "一路向北": "周杰伦", "搁浅": "周杰伦", "发如雪": "周杰伦",
    "珊瑚海": "周杰伦", "不能说的秘密": "周杰伦", "简单爱": "周杰伦", "听妈妈的话": "周杰伦",
    "东风破": "周杰伦", "本草纲目": "周杰伦", "双截棍": "周杰伦", "以父之名": "周杰伦",
    "明明就": "周杰伦", "说好不哭": "周杰伦", "红尘客栈": "周杰伦", "烟花易冷": "周杰伦",
    "富士山下": "陈奕迅", "十年": "陈奕迅", "浮夸": "陈奕迅", "红玫瑰": "陈奕迅",
    "白玫瑰": "陈奕迅", "爱情转移": "陈奕迅", "孤勇者": "陈奕迅", "好久不见": "陈奕迅",
    "K歌之王": "陈奕迅", "淘汰": "陈奕迅", "不要说话": "陈奕迅", "陪你度过漫长岁月": "陈奕迅",
    "江南": "林俊杰", "曹操": "林俊杰", "可惜没如果": "林俊杰", "修炼爱情": "林俊杰",
    "不为谁而作的歌": "林俊杰", "背对背拥抱": "林俊杰", "醉赤壁": "林俊杰", "她说": "林俊杰",
    "一千年以后": "林俊杰", "美人鱼": "林俊杰", "小酒窝": "林俊杰", "学不会": "林俊杰",
    "泡沫": "邓紫棋", "光年之外": "邓紫棋", "喜欢你": "邓紫棋", "倒数": "邓紫棋",
    "句号": "邓紫棋", "来自天堂的魔鬼": "邓紫棋", "多远都要在一起": "邓紫棋",
    "演员": "薛之谦", "丑八怪": "薛之谦", "认真的雪": "薛之谦", "体面": "于文文",
    "消愁": "毛不易", "像我这样的人": "毛不易", "平凡的一天": "毛不易", "盛夏": "毛不易",
    "海阔天空": "Beyond", "光辉岁月": "Beyond", "真的爱你": "Beyond", "不再犹豫": "Beyond",
    "吻别": "张学友", "一路上有你": "张学友", "遥远的她": "张学友", "千千阙歌": "陈慧娴",
    "风继续吹": "张国荣", "沉默是金": "张国荣", "红日": "李克勤", "月半小夜曲": "李克勤",
    "大鱼": "周深", "起风了": "买辣椒也用券", "成都": "赵雷", "南山南": "马頔",
    "蓝莲花": "许巍", "曾经的你": "许巍", "平凡之路": "朴树", "那些花儿": "朴树",
    "挪威的森林": "伍佰", "突然的自我": "伍佰", "浪人情歌": "伍佰", "Last Dance": "伍佰",
    "倔强": "五月天", "突然好想你": "五月天", "知足": "五月天", "温柔": "五月天",
    "披星戴月的想你": "告五人", "爱人错过": "告五人", "唯一": "告五人",
    "遇见": "孙燕姿", "天黑黑": "孙燕姿", "绿光": "孙燕姿", "我怀念的": "孙燕姿",
    "勇气": "梁静茹", "暖暖": "梁静茹", "宁夏": "梁静茹", "小幸运": "田馥甄",
    "素颜": "许嵩", "断桥残雪": "许嵩", "清明雨上": "许嵩", "玫瑰花的葬礼": "许嵩",
    "年少有为": "李荣浩", "李白": "李荣浩", "模特": "李荣浩", "乌梅子酱": "李荣浩",
    "爱很简单": "陶喆", "普通朋友": "陶喆", "流沙": "陶喆", "就是爱你": "陶喆",
    "爱爱爱": "方大同", "春风吹": "方大同", "三人游": "方大同", "特别的人": "方大同",
    "月亮之上": "凤凰传奇", "最炫民族风": "凤凰传奇", "奢香夫人": "凤凰传奇",
    "2002年的第一场雪": "刀郎", "罗刹海市": "刀郎", "西海情歌": "刀郎",
}

# Explicit cover / derivative markers
COVER_STRONG_KEYWORDS = (
    "翻唱", "翻自", "原唱:", "原唱：", "原唱 ", "(cover", "（cover", " cover", "cover)",
    "cover）", "cover版", "翻弹", "翻奏", "弹唱", "清唱", "伴奏", "消音", "卡拉ok", "ktv版",
    "女生版", "女声版", "男声版", "男生版", "烟嗓", "御姐版", "萝莉版", "童声", "少儿版",
    "戏腔版", "抖音版", "网红版", "热播版", "网络版", "加速版", "变速", "降调", "升调",
    "0.8x", "0.85x", "0.9x", "1.1x", "1.2x", "1.25x", "1.5x", "sped up", "slowed",
    "dj版", "dj舞曲", "dj慢摇", "慢摇", "remix", "串烧", "合集", "致敬", "模仿",
    "片段", "铃声", "高潮版", "一分钟", "30秒", "吉他版", "钢琴版", "古筝版", "笛子版",
    "二胡版", "小提琴版", "萨克斯版", "八音盒", "口琴版", "纯音乐版", "轻音乐版",
    "改编版", "二创", "填词", "粤语翻唱", "国语翻唱", "完整版翻唱", "吉他弹唱",
)

COVER_ARTIST_KEYWORDS = (
    "翻唱", "cover", "dj", "伴奏", "纯音乐", "钢琴", "吉他", "古筝", "铃声",
    "网络歌手", "网红", "抖音", "热歌", "音乐人", "音乐馆", "音乐盒", "声控",
    "爱唱歌", "弹唱", "小阿七", "不是花火呀", "七叔", "叶泽浩", "豆包", "半吨兄弟",
    "王贰浪", "阿悠悠", "洋澜一", "程响dj", "en(", "丫蛋蛋", "大籽",
)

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


def _normalize_base_title(title_str):
    t = str(title_str or "").strip().lower()
    t = re.sub(r"[\(（\[【].*?[\)）\]】]", "", t)
    t = re.sub(r"[-—–_·\s]+", "", t)
    return t


def _artist_matches(song_artist, expected_artist):
    sa = str(song_artist or "").strip().lower()
    ea = str(expected_artist or "").strip().lower()
    if not sa or not ea:
        return False
    if ea in sa or sa in ea:
        return True
    # Compare primary artist tokens
    sa_parts = [p.strip() for p in re.split(r"[/、,&,，\s]+", sa) if p.strip()]
    ea_parts = [p.strip() for p in re.split(r"[/、,&,，\s]+", ea) if p.strip()]
    for ep in ea_parts:
        if len(ep) >= 2 and any(ep in sp or sp in ep for sp in sa_parts):
            return True
    return False


def _query_wants_derivative(query):
    q = str(query or "").lower()
    return any(k in q for k in ("翻唱", "cover", "dj", "remix", "伴奏", "纯音乐", "钢琴", "吉他", "女生版", "男声版", "live", "慢摇", "串烧"))


def is_cover_track(song, query=""):
    """Detect whether a track is a cover, DJ remix, karaoke backing track, or TikTok derivative."""
    if _query_wants_derivative(query):
        return False
    name = str(song.get("name") or "").lower()
    artist = str(song.get("artist") or "").lower()
    album = str(song.get("album") or "").lower()
    combined_title = f"{name} {album}"

    for kw in COVER_STRONG_KEYWORDS:
        if kw in combined_title:
            return True

    # Check if artist itself is a known cover/DJ/karaoke uploader (unless user searched that exact name)
    q_low = str(query or "").strip().lower()
    for ak in COVER_ARTIST_KEYWORDS:
        if ak in artist and (not q_low or ak not in q_low):
            return True

    # Check against KNOWN_SONG_ORIGINALS (e.g., if song is "稻香" but artist is NOT 周杰伦!)
    base_title = _normalize_base_title(song.get("name"))
    for k_title, orig_artist in KNOWN_SONG_ORIGINALS.items():
        if base_title == _normalize_base_title(k_title):
            if not _artist_matches(artist, orig_artist):
                return True
            break

    return False


def _detect_searched_artist(keyword, songs):
    """Detect if the user's search keyword targets a specific singer."""
    kw = str(keyword or "").strip()
    kw_low = kw.lower()
    if not kw_low:
        return ""
    if kw_low in KNOWN_ORIGINAL_ARTISTS:
        return kw
    # Check if keyword contains a known artist name (e.g. "周杰伦 稻香" or "周杰伦")
    for ka in sorted(KNOWN_ORIGINAL_ARTISTS, key=len, reverse=True):
        if len(ka) >= 2 and ka in kw_low:
            # Make sure it's either the whole query or space-separated token
            if kw_low == ka or f" {ka}" in kw_low or f"{ka} " in kw_low:
                return ka
    # Also check if multiple non-cover results share the exact artist == keyword
    exact_hits = sum(1 for s in songs if _artist_matches(s.get("artist"), kw) and not is_cover_track(s, kw))
    if exact_hits >= 2:
        return kw
    return ""


def rank_and_filter_originals(songs, keyword="", only_original=True, expected_artist=""):
    """
    Core anti-cover & original-first ranking engine:
    1. Detects explicit covers/DJ/伴奏/翻唱 and flags `is_cover`.
    2. Infers consensus original artist per song title (using KNOWN_SONG_ORIGINALS + KNOWN_ORIGINAL_ARTISTS).
    3. Prioritizes original studio recordings and exact artist matches.
    4. When `only_original=True`, removes covers and wrong-artist impersonations (graceful fallback if 0 remain).
    """
    if not songs:
        return []

    target_artist = expected_artist or _detect_searched_artist(keyword, songs)
    wants_deriv = _query_wants_derivative(keyword)

    # Pass 1: find consensus original artist per base title among returned candidates
    title_known_artists = {}
    for s in songs:
        bt = _normalize_base_title(s.get("name"))
        prim = _extract_primary_artist(s.get("artist")).lower()
        if not bt or not prim:
            continue
        if not is_cover_track(s, keyword) and prim in KNOWN_ORIGINAL_ARTISTS:
            title_known_artists.setdefault(bt, set()).add(prim)

    scored = []
    for s in songs:
        item = dict(s)
        cover_flag = is_cover_track(item, keyword)
        bt = _normalize_base_title(item.get("name"))
        prim = _extract_primary_artist(item.get("artist")).lower()
        album = str(item.get("album") or "").strip()

        # If a recognized original artist exists for this exact title in the batch, demote unknown singers of the same title
        if not wants_deriv and not cover_flag and bt in title_known_artists:
            known_set = title_known_artists[bt]
            if not any(_artist_matches(item.get("artist"), ka) for ka in known_set):
                cover_flag = True

        # If user searched a specific artist (e.g. "周杰伦"), any song NOT by that artist is a cover/unrelated
        artist_match = bool(target_artist and _artist_matches(item.get("artist"), target_artist))
        if target_artist and not wants_deriv and not artist_match:
            cover_flag = True

        score = 0
        if cover_flag:
            score -= 120
        else:
            score += 60

        if artist_match:
            score += 110
        if prim in KNOWN_ORIGINAL_ARTISTS and not cover_flag:
            score += 45
        if album and not any(k in album.lower() for k in ("翻唱", "抖音", "网红", "合集", "热歌", "cover", "dj")):
            score += 18
        if item.get("source") in ("gdstudio", "tunehub", "migu", "qq", "vip_unlock", "netease"):
            score += 12
        if item.get("quality") in ("Hi-Res", "SQ"):
            score += 8
        elif item.get("quality") == "HQ":
            score += 4
        if item.get("cover_url"):
            score += 3

        # Exact title match to keyword
        kw_bt = _normalize_base_title(keyword)
        if kw_bt and bt == kw_bt:
            score += 30
        elif kw_bt and kw_bt in bt:
            score += 10

        # Penalty for live versions compared to studio originals (still allowed, just below studio)
        if not wants_deriv and any(lv in str(item.get("name") or "").lower() for lv in ("(live", "（live", " live", "演唱会", "现场版")):
            score -= 15

        item["is_cover"] = cover_flag
        item["is_original"] = not cover_flag
        item["_orig_score"] = score
        scored.append(item)

    scored.sort(key=lambda x: x["_orig_score"], reverse=True)

    # Deduplicate by (base_title, primary_artist, source) keeping highest scored version
    deduped = []
    seen = set()
    for item in scored:
        key = (_normalize_base_title(item.get("name")), _extract_primary_artist(item.get("artist")).lower(), item.get("source"))
        if key not in seen:
            seen.add(key)
            deduped.append(item)

    if only_original and not wants_deriv:
        originals_only = [x for x in deduped if not x["is_cover"]]
        if originals_only:
            result = originals_only
        else:
            # Never return empty screen if user searched an indie/obscure cover-only song, but keep top ranked
            result = deduped
    else:
        result = deduped

    for x in result:
        x.pop("_orig_score", None)
    return result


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


# Minimum valid full-song byte thresholds to block Kuwo's 6s "登录状态已过期" voice prompt (~96-150KB)
KUWO_MIN_VALID_BYTES = 450_000
GENERAL_MIN_VALID_BYTES = 180_000


def _parse_size_bytes(file_size_str):
    if not file_size_str:
        return 0
    s = str(file_size_str).strip().lower()
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(mb|kb|b)", s)
    if not m:
        return 0
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "mb":
        return int(val * 1024 * 1024)
    if unit == "kb":
        return int(val * 1024)
    return int(val)


def _extract_total_bytes_from_resp(resp):
    cr = resp.headers.get("Content-Range") or ""
    if "/" in cr:
        tail = cr.rsplit("/", 1)[-1].strip()
        if tail.isdigit():
            return int(tail)
    cl = resp.headers.get("Content-Length") or ""
    if cl.isdigit():
        return int(cl)
    return -1


def _is_kuwo_track(url, source_id=""):
    u = str(url or "").lower()
    s = str(source_id or "").lower()
    return s == "kuwo" or "kuwo.cn" in u or "kwcdn" in u


def _is_rejected_short_prompt(url, source_id="", total_bytes=-1):
    if source_id == "itunes" or "apple.com" in str(url or "").lower():
        return False
    if total_bytes < 0:
        return False
    if _is_kuwo_track(url, source_id):
        return total_bytes < KUWO_MIN_VALID_BYTES
    return total_bytes < GENERAL_MIN_VALID_BYTES


def _probe_audio_is_valid(url, source_id="", headers=None, cookies=None):
    if not url or not str(url).startswith("http"):
        return False
    if source_id == "itunes":
        return True
    req_headers = {"User-Agent": DEFAULT_UA, "Accept": "*/*"}
    if isinstance(headers, dict):
        for k, v in headers.items():
            if str(k).lower() not in ("host", "content-length", "accept-encoding", "range"):
                req_headers[k] = v
    if "Referer" not in req_headers and "referer" not in req_headers:
        ref = REFERER_MAP.get(source_id)
        if ref:
            req_headers["Referer"] = ref
    try:
        probe_hdrs = dict(req_headers)
        probe_hdrs["Range"] = "bytes=0-1"
        with requests.get(
            url,
            headers=probe_hdrs,
            cookies=cookies or None,
            stream=True,
            timeout=5,
            allow_redirects=True,
            verify=False,
        ) as resp:
            if resp.status_code >= 400:
                return False
            raw_ctype = (resp.headers.get("Content-Type") or "").lower()
            if any(bad in raw_ctype for bad in ("text/html", "application/json", "text/xml", "text/plain")):
                return False
            total_bytes = _extract_total_bytes_from_resp(resp)
            if _is_rejected_short_prompt(url, source_id, total_bytes):
                return False
            return True
    except Exception:
        return not _is_kuwo_track(url, source_id)


def _quality_rank_score(item_str, quality_pref):
    s = str(item_str).lower()
    is_hires = any(k in s for k in ("hires", "hi_res", "master", "jymaster", "sky", "4000", "24bit", "atmos", "dolby", "zq24", "zq32"))
    is_sq = any(k in s for k in ("flac", "lossless", "999", "740", "2000", "sq", "ape", "wav", "zq"))
    is_hq = any(k in s for k in ("320", "exhigh", "high", "hq", "192"))
    is_std = any(k in s for k in ("128", "standard", "low", "normal", "96", "pq", "lq"))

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


def _musicdl_search(source_id, keyword, limit=8, quality="hq"):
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

    # Keep per-source fetch lean so mobile search returns in 2~6 seconds instead of probing 50+ tracks
    is_multi = bool(src_cfg.get("allowed_sources"))
    fetch_size = min(max(limit, 3), 4 if is_multi else 6)

    for client_name in chosen:
        if len(all_items) >= fetch_size:
            break
        try:
            per_cfg = {
                "search_size_per_source": fetch_size,
                "search_size_per_page": fetch_size,
                "strict_limit_search_size_per_page": True,
                "work_dir": _CACHE_DIR,
                "disable_print": True,
                "auto_set_proxies": False,
                "enable_search_curl_cffi": False,
                "enable_parse_curl_cffi": False,
                "enable_download_curl_cffi": False,
                "max_retries": 1,
            }
            if src_cfg.get("allowed_sources") and client_name in (
                "GDStudioMusicClient", "TuneHubMusicClient", "XiaoBaiMusicClient", "JBSouMusicClient"
            ):
                per_cfg["allowed_music_sources"] = src_cfg["allowed_sources"]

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

            for idx, song in enumerate(source_list[:fetch_size]):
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

                # Block Kuwo's 6-second "酷我登录状态已过期" voice clip (~96-150KB)
                meta_bytes = int(_get_field(song, ["file_size_bytes"], 0) or 0) or _parse_size_bytes(size)
                if meta_bytes > 0 and _is_rejected_short_prompt(dl_url, source_id, meta_bytes):
                    continue
                if _is_kuwo_track(dl_url, source_id) and (meta_bytes == 0 or meta_bytes < 600_000):
                    if not _probe_audio_is_valid(dl_url, source_id, dl_headers, dl_cookies):
                        continue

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
                    "cover_url": ("/api/cover?url=" + urllib.parse.quote(cover, safe="")) if cover.startswith("http://") else (cover if cover.startswith("https://") else ""),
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
# Engine 2: Lyric/Cover Helper + Direct Kuwo/iTunes Backup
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
            if txt.startswith("http") and _probe_audio_is_valid(txt, "kuwo"):
                actual_ext = "flac" if ".flac" in txt.lower() else ext
                actual_q = q_badge if actual_ext == ext else ("SQ" if actual_ext == "flac" else "HQ")
                return txt, actual_ext, actual_q
            if txt.startswith("{"):
                j = r.json()
                u = (j.get("data", {}).get("url") or j.get("url") or "").strip()
                if u.startswith("http") and _probe_audio_is_valid(u, "kuwo"):
                    actual_ext = "flac" if ".flac" in u.lower() else ext
                    actual_q = q_badge if actual_ext == ext else ("SQ" if actual_ext == "flac" else "HQ")
                    return u, actual_ext, actual_q
        except Exception:
            continue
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


def _netease_fetch_meta_and_lyric(name, artist):
    """Used ONLY for fetching missing lyrics and high-res album covers (never replaces original audio with covers!)."""
    try:
        q = f"{name} {_extract_primary_artist(artist)}".strip()
        r = requests.post(
            "https://music.163.com/api/cloudsearch/pc",
            data={"s": q, "type": 1, "limit": 2, "offset": 0},
            headers={
                "User-Agent": DEFAULT_UA,
                "Referer": "https://music.163.com/",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            timeout=6,
            verify=False,
        )
        songs = r.json().get("result", {}).get("songs") or []
        if not songs:
            return "", ""
        s = songs[0]
        sid = str(s.get("id") or "")
        al = s.get("al") or s.get("album") or {}
        pic = str(al.get("picUrl") or "").strip()
        if pic.startswith("http://"):
            pic = "https://" + pic[7:]
        lrc = ""
        if sid:
            rl = requests.get(
                f"https://music.163.com/api/song/lyric?id={sid}&lv=1&tv=-1",
                headers={"User-Agent": DEFAULT_UA, "Referer": "https://music.163.com/"},
                timeout=6,
                verify=False,
            )
            lrc = str(rl.json().get("lrc", {}).get("lyric") or "")
        return lrc, pic
    except Exception:
        return "", ""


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
# Unified Search & Original-Preserving Smart Resolver
# ============================================================
def _search_one_platform(source_id, keyword, limit=8, quality="hq"):
    items = []
    errs = []

    try:
        items.extend(_musicdl_search(source_id, keyword, limit=limit, quality=quality))
    except Exception as e:
        errs.append(f"MDL:{e}")

    # Only use Kuwo direct backup if user explicitly picked kuwo (never hijack other sources with Netease free covers!)
    if not items and source_id == "kuwo":
        try:
            items.extend(_kuwo_direct_search(keyword, limit=limit))
        except Exception as e:
            errs.append(f"KuwoDirect:{e}")

    return items, "; ".join(errs)


def search_music(keyword, sources, limit=6, quality="hq", only_original=True):
    if quality not in VALID_QUALITIES:
        quality = "hq"
    valid_sources = [s for s in sources if s in SOURCE_MAP]
    if not valid_sources:
        valid_sources = [s["id"] for s in SOURCES if s["default"]]

    all_raw = []
    errors = {}
    t0 = time.monotonic()

    tasks = [(s, lambda src=s: _search_one_platform(src, keyword, limit, quality)) for s in valid_sources]

    def _fast_enough(res_map):
        # If >=2 sources have returned songs and we already have >=6 tracks after 4.5s, return immediately!
        if (time.monotonic() - t0) < 4.5:
            return False
        good_srcs = sum(1 for v in res_map.values() if v and v[0])
        total_tracks = sum(len(v[0]) for v in res_map.values() if v and v[0])
        return good_srcs >= 2 and total_tracks >= 6

    res_map, err_map = _run_tasks_nonblocking(
        tasks, max_workers=min(len(valid_sources), 5), hard_timeout=9.5, early_stop_fn=_fast_enough
    )
    for src, (res, err) in res_map.items():
        if res:
            all_raw.extend(res)
        elif err:
            errors[SOURCE_LABEL_MAP.get(src, src)] = err
    for src, err in err_map.items():
        errors[SOURCE_LABEL_MAP.get(src, src)] = err

    # Fast parallel backup if selected sources returned zero results (max 6s)
    if not all_raw:
        backups = [s for s in ("gdstudio", "tunehub", "migu", "vip_unlock") if s not in valid_sources]
        if backups:
            btasks = [(s, lambda src=s: _search_one_platform(src, keyword, 4, quality)) for s in backups[:3]]
            bres, _ = _run_tasks_nonblocking(
                btasks, max_workers=3, hard_timeout=6.0,
                early_stop_fn=lambda rm: any(v and v[0] for v in rm.values())
            )
            for res, _ in bres.values():
                if res:
                    all_raw.extend(res)

    if not all_raw:
        try:
            all_raw.extend(_itunes_search(keyword, limit=5))
        except Exception as e:
            errors["itunes"] = str(e)

    ranked = rank_and_filter_originals(all_raw, keyword=keyword, only_original=only_original)
    return {
        "songs": ranked,
        "errors": errors,
        "total": len(ranked),
        "quality": quality,
        "only_original": only_original,
    }


def _pick_best_matching_candidate(cands, orig_name, orig_artist, req_quality):
    """Pick the candidate that best matches BOTH the original song title AND original singer (never swap to a cover!)."""
    if not cands:
        return None
    orig_bt = _normalize_base_title(orig_name)
    scored = []
    for c in cands:
        sc = 0
        cover_flag = is_cover_track(c, f"{orig_name} {orig_artist}")
        if cover_flag:
            sc -= 150
        if orig_artist and orig_artist != "未知歌手":
            if _artist_matches(c.get("artist"), orig_artist):
                sc += 120
            else:
                sc -= 90
        c_bt = _normalize_base_title(c.get("name"))
        if orig_bt and c_bt == orig_bt:
            sc += 50
        elif orig_bt and orig_bt in c_bt:
            sc += 20
        if req_quality in ("sq", "hires") and c.get("ext") in ("flac", "wav", "ape", "alac"):
            sc += 25
        scored.append((sc, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    best_sc, best_c = scored[0]
    # Reject obvious wrong-artist covers (negative score) unless no better option exists
    if best_sc < 0:
        return None
    return best_c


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

    if not force_fallback and engine == "kuwo_direct" and raw_id:
        if not dl_url:
            dl_url, ext, quality_badge = _kuwo_direct_resolve(raw_id, quality=req_quality)
        if not lyric:
            lyric = _kuwo_direct_lyric(raw_id)

    # Original-preserving PARALLEL cross-platform resolution / fallback (fast, max 7.5s!)
    if not dl_url.startswith("http") and name:
        prim_a = _extract_primary_artist(artist)
        q = f"{name} {prim_a}" if prim_a and prim_a != "未知歌手" else name
        backup_order = ["gdstudio", "migu", "qq", "tunehub", "netease", "vip_unlock"]
        if force_fallback and source in backup_order:
            backup_order.remove(source)
        race_srcs = backup_order[:4]

        def _try_backup(bsrc):
            cands = _musicdl_search(bsrc, q, limit=4, quality=req_quality)
            return _pick_best_matching_candidate(cands, name, artist, req_quality)

        rtasks = [(bs, lambda s=bs: _try_backup(s)) for bs in race_srcs]

        def _good_hit(rm):
            for cand in rm.values():
                if not cand:
                    continue
                if req_quality in ("sq", "hires"):
                    if cand.get("ext") in ("flac", "wav", "ape", "alac"):
                        return True
                else:
                    return True
            return False

        rres, _ = _run_tasks_nonblocking(rtasks, max_workers=4, hard_timeout=7.5, early_stop_fn=_good_hit)
        best_candidate = None
        for bsrc in race_srcs:
            c = rres.get(bsrc)
            if not c:
                continue
            if best_candidate is None:
                best_candidate = (bsrc, c)
            if req_quality in ("sq", "hires") and c.get("ext") in ("flac", "wav", "ape", "alac"):
                best_candidate = (bsrc, c)
                break

        if best_candidate:
            backup_src, c = best_candidate
            dl_url = c["download_url"]
            sid = c["id"]
            source = backup_src
            ext = c.get("ext") or "mp3"
            quality_badge = c.get("quality") or "HQ"
            tag_suffix = "(原唱换源)" if force_fallback else f"({quality_badge})"
            resolved_from = f"{SOURCE_LABEL_MAP.get(backup_src, backup_src)}{tag_suffix}"
            if not cover and c.get("cover_url"):
                cover = c["cover_url"]
            if not lyric and c.get("lyric"):
                lyric = c["lyric"]

    # Last-resort verified iTunes original preview (matches original artist!)
    if not dl_url.startswith("http") and name:
        try:
            q = f"{name} {_extract_primary_artist(artist)}".strip()
            cands = _itunes_search(q, limit=4)
            c = _pick_best_matching_candidate(cands, name, artist, "standard")
            if c:
                dl_url = c["download_url"]
                sid = c["id"]
                source = "itunes"
                ext = "m4a"
                quality_badge = "试听"
                resolved_from = "全球曲库(原唱试听)"
                if not cover:
                    cover = c.get("cover_url") or ""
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
# Smart "Guess You Like" Engine (100% Original-Artist Verified!)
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
            seeds.append((a, f"精选原唱 · {g}"))

    # ONLY use high-original-rate copyright sources for recommendations!
    rec_sources = [s for s in (sources or []) if s in ("gdstudio", "migu", "qq", "netease", "tunehub")]
    if not rec_sources:
        rec_sources = ["gdstudio", "migu", "qq"]

    def _fetch_seed_originals(artist_kw, reason, primary_src):
        # Try primary_src first; if it returns 0 strict original tracks by artist_kw, try a backup original source!
        try_order = [primary_src] + [s for s in ("gdstudio", "migu", "qq", "netease") if s != primary_src]
        for src in try_order[:2]:
            try:
                raw_songs, _ = _search_one_platform(src, artist_kw, 5, quality)
                # STRICTLY verify artist matches artist_kw AND is NOT a cover!
                verified = []
                for s in raw_songs:
                    if not _artist_matches(s.get("artist"), artist_kw):
                        continue
                    if is_cover_track(s, artist_kw):
                        continue
                    sc = dict(s)
                    sc["rec_reason"] = reason
                    sc["is_cover"] = False
                    sc["is_original"] = True
                    verified.append(sc)
                if verified:
                    return verified[:5]
            except Exception:
                continue
        return []

    collected = []
    rec_tasks = []
    for idx, (artist_kw, reason) in enumerate(seeds[:4]):
        src = rec_sources[idx % len(rec_sources)]
        rec_tasks.append((f"{idx}_{artist_kw}", lambda a=artist_kw, r=reason, s=src: _fetch_seed_originals(a, r, s)))

    rec_res, _ = _run_tasks_nonblocking(
        rec_tasks, max_workers=4, hard_timeout=10.5,
        early_stop_fn=lambda rm: sum(len(v) for v in rm.values() if v) >= count
    )
    for items in rec_res.values():
        if items:
            collected.extend(items)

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
        bt = _normalize_base_title(s.get("name"))
        k = f"{s.get('name', '').lower()}|{prim.lower()}"
        if k in disliked_songs or k in recent_keys or bt in seen_title:
            continue
        seen_title.add(bt)
        final_songs.append(s)
        if len(final_songs) >= count:
            break

    if len(final_songs) < 5:
        for s in collected:
            prim = _extract_primary_artist(s.get("artist"))
            if _is_artist_blocked(prim):
                continue
            bt = _normalize_base_title(s.get("name"))
            if bt not in seen_title:
                seen_title.add(bt)
                final_songs.append(s)
            if len(final_songs) >= count:
                break

    subtitle = (
        f"原唱精选 · 融合你的偏好：{' · '.join(taste_summary)}"
        if taste_summary
        else "已开启原唱过滤 · 收藏喜欢的歌立刻懂你"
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
        ("全网免VIP (GDStudio)", lambda: len([s for s in _musicdl_search("gdstudio", "周杰伦 稻香", limit=4) if _artist_matches(s.get("artist"), "周杰伦")])),
        ("原唱解锁 (TuneHub)", lambda: len([s for s in _musicdl_search("tunehub", "周杰伦 稻香", limit=4) if _artist_matches(s.get("artist"), "周杰伦")])),
        ("咪咕原唱 (官方版权)", lambda: len([s for s in _musicdl_search("migu", "周杰伦 稻香", limit=4) if _artist_matches(s.get("artist"), "周杰伦")])),
        ("VIP聚合 (小白/聚宝搜)", lambda: len([s for s in _musicdl_search("vip_unlock", "周杰伦 稻香", limit=4) if _artist_matches(s.get("artist"), "周杰伦")])),
        ("QQ音乐 (MusicDL)", lambda: len([s for s in _musicdl_search("qq", "周杰伦 稻香", limit=4) if _artist_matches(s.get("artist"), "周杰伦")])),
        ("网易云 (MusicDL)", lambda: len([s for s in _musicdl_search("netease", "陈奕迅 十年", limit=4) if _artist_matches(s.get("artist"), "陈奕迅")])),
    ]
    def _run_one(fn):
        t0 = time.time()
        cnt = fn()
        return cnt, int((time.time() - t0) * 1000)

    dtasks = [(name, lambda f=fn: _run_one(f)) for name, fn in checks]
    dres, derr = _run_tasks_nonblocking(dtasks, max_workers=6, hard_timeout=8.5)
    for name, _ in checks:
        if name in dres:
            cnt, ms = dres[name]
            results[name] = {
                "ok": cnt > 0,
                "detail": f"原唱可用 (命中{cnt}首原唱, {ms}ms)" if cnt > 0 else f"未命中原唱 ({ms}ms)",
            }
        else:
            results[name] = {"ok": False, "detail": str(derr.get(name, "请求超时"))[:120]}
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
        if not self._is_loopback_host():
            self.send_error(403, "Loopback only")
            return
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

    def _is_loopback_host(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in ("", "127.0.0.1", "localhost")

    def do_GET(self):
        if not self._is_loopback_host():
            self.send_error(403, "Loopback only")
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._serve_index()
            return

        if path == "/api/health":
            self._send_json({"ok": True, "time": int(time.time()), "version": "5.4.0"})
            return

        if path == "/api/lyric":
            name = (qs.get("name") or [""])[0].strip()
            artist = (qs.get("artist") or [""])[0].strip()
            if not name:
                self._send_json({"lyric": "", "cover_url": ""})
                return
            lrc, pic = _netease_fetch_meta_and_lyric(name, artist)
            self._send_json({"lyric": lrc, "cover_url": pic})
            return

        if path == "/api/cover":
            url = (qs.get("url") or [""])[0].strip()
            if not url.startswith(("http://", "https://")):
                self.send_error(400, "Invalid cover url")
                return
            self._proxy_cover(url)
            return

        if path == "/api/local_play":
            fname = os.path.basename((qs.get("file") or [""])[0].strip())
            if not fname:
                self.send_error(400, "Missing file")
                return
            self._serve_local_file(fname)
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
            only_orig = (qs.get("only_original") or ["1"])[0].strip() != "0"
            single_mode = (qs.get("single") or ["0"])[0].strip() == "1"
            sources = [s.strip() for s in src_param.split(",") if s.strip()]
            if not keyword:
                self._send_json({"songs": [], "errors": {}, "total": 0})
                return
            try:
                if single_mode and len(sources) == 1 and sources[0] in SOURCE_MAP:
                    sid = sources[0]
                    raw_items, err = _search_one_platform(sid, keyword, limit=6, quality=quality)
                    ranked = rank_and_filter_originals(raw_items, keyword=keyword, only_original=only_orig)
                    errs = {SOURCE_LABEL_MAP.get(sid, sid): err} if (err and not ranked) else {}
                    self._send_json({"songs": ranked, "errors": errs, "total": len(ranked), "source": sid})
                else:
                    result = search_music(keyword, sources, limit=6, quality=quality, only_original=only_orig)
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

    def _proxy_cover(self, url):
        try:
            with _PROXY_SESSION.get(
                url,
                headers={"User-Agent": DEFAULT_UA},
                timeout=(3.5, 6.0),
                allow_redirects=True,
                verify=False,
            ) as resp:
                ctype = (resp.headers.get("Content-Type") or "image/jpeg").lower()
                if resp.status_code >= 400 or "image" not in ctype:
                    self.send_error(404, "Not an image")
                    return
                data = resp.content[:2 * 1024 * 1024]
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
        except Exception:
            try:
                self.send_error(502, "Cover fetch failed")
            except Exception:
                pass

    def _serve_local_file(self, safe_filename):
        play_dir = os.path.realpath(os.path.join(_CACHE_DIR, "local_play"))
        full_path = os.path.realpath(os.path.join(play_dir, safe_filename))
        if not full_path.startswith(play_dir + os.sep) or not os.path.isfile(full_path):
            self.send_error(404, "Local audio not found")
            return
        file_size = os.path.getsize(full_path)
        ext = os.path.splitext(full_path)[1].lower()
        ctype = {".flac": "audio/flac", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".wav": "audio/wav"}.get(ext, "audio/mpeg")
        start, end = 0, file_size - 1
        status = 200
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            m = re.match(r"bytes=(\d+)-(\d*)", rng)
            if m:
                start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), file_size - 1)
                if start <= end < file_size:
                    status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Connection", "close")
        self.end_headers()
        with open(full_path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(32768, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)

    def _proxy_audio(self, url, source, song_id="", is_download=False, filename="song.mp3"):
        client_range = self.headers.get("Range")
        headers, cookies = _build_proxy_headers_cookies(song_id, source, None if is_download else client_range)
        try:
            with _PROXY_SESSION.get(
                url,
                headers=headers,
                cookies=cookies or None,
                stream=True,
                timeout=(5, 16),
                allow_redirects=True,
                verify=False,
            ) as resp:
                status = resp.status_code
                raw_ctype = (resp.headers.get("Content-Type") or "audio/mpeg").lower()
                if status >= 400 or any(bad in raw_ctype for bad in ("text/html", "application/json", "text/xml", "text/plain")):
                    self.send_error(502, f"Upstream non-audio response: HTTP {status} ({raw_ctype})")
                    return

                total_bytes = _extract_total_bytes_from_resp(resp)
                if _is_rejected_short_prompt(url, source, total_bytes):
                    self.send_error(502, f"Rejected short expired/trial voice prompt ({total_bytes} bytes)")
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

                for chunk in resp.iter_content(chunk_size=16384):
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
