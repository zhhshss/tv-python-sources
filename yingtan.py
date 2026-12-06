#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""影探点播及本地并发播放代理。"""

import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import OrderedDict, deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from base.spider import Spider as BaseSpider       # 影视仓必须继承 base.spider
except Exception:
    class BaseSpider(object):
        def init(self, extend=""):
            pass



def _fix_url(u):
    """URL 里带中文文件名时必须做 UTF-8 percent-encode，
    否则 OkHttp/ExoPlayer 拼请求时会抛 UnicodeEncodeError 直接播不了。"""
    if not u:
        return u
    try:
        return re.sub(r'[^\x00-\x7f]',
                      lambda m: ''.join('%%%02X' % b for b in m.group(0).encode('utf-8')), u)
    except Exception:
        return u


def _probe_once(url, headers, timeout):
    try:
        req = urllib.request.Request(url, headers=headers)
        r = urllib.request.urlopen(req, timeout=timeout)
        try:
            r.read(64)
        except Exception:
            pass
        return 'ok' if r.getcode() in (200, 206) else 'bad'
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            return 'gone'      # 资源确实没了
        if e.code in (400, 403):
            return 'bad'       # 可能只是缺 Referer/UA，不一定真死
        return 'unknown'
    except Exception:
        return 'unknown'


def _probe_url(url, headers=None, timeout=8):
    """轻量探测播放地址是否可用：
    'ok'      = 能取到数据（可播）
    'bad'     = 明确失效（404/403/410…）
    'unknown' = 网络原因未知（超时/TLS 断开），不据此否定，交给播放器自己试

    注意：不少 CDN 不接受 Range（回 400/403），所以 Range 探测失败后要再去掉 Range 重试一次，
    否则会把本来能播的地址误判成 bad。"""
    if not url:
        return 'bad'
    h = dict(headers or {})
    h['Range'] = 'bytes=0-1023'
    st = _probe_once(url, h, timeout)
    if st == 'ok':
        return 'ok'
    if st == 'bad':
        st2 = _probe_once(url, dict(headers or {}), timeout)
        if st2 == 'ok':
            return 'ok'
    return st


# 网盘/直连类线路（当前能播）优先，流媒体类（腾讯/优酷…，上游已 502）靠后
_PAN_KEYS = ('联通云', '移动云', '天翼云', '阿里云', '阿里', '百度', '夸克', '115',
             '迅雷', '蓝奏', 'uc盘', '秒传', '本地', '直连', '网盘', '磁力')
_STREAM_KEYS = ('腾讯', 'qq', '优酷', '爱奇艺', '芒果', '搜狐', '快看', 'bilibili',
                'b站', '播客')


_SHARED_CACHE = {'detail': {}, 'pan': {}, 'home': {}, 'lines': {}, 'bad_lines': {},
                  'bad_urls': {}, 'url_ok': {}, 'yt_home': {}}


def _cap_cache(d, cap=600):
    """缓存有界：超上限时淘汰最老的 1/3（TVBox 进程常驻，防止无限增长吃内存）"""
    try:
        while len(d) > cap:
            for k in list(d)[:max(1, cap // 3)]:
                d.pop(k, None)
    except Exception:
        pass

# 全局节流（模块级，多实例共享）：后端对并发/频率很敏感，打太猛会被限流，
# 限流后连搜索都会失败，所以所有请求统一走这里排队 + 间隔。
_SHARED_CACHE = {'detail': {}, 'pan': {}, 'home': {}, 'lines': {}, 'bad_lines': {},
                  'bad_urls': {}, 'url_ok': {}, 'yt_home': {}}


def _cap_cache(d, cap=600):
    """缓存有界：超上限时淘汰最老的 1/3（TVBox 进程常驻，防止无限增长吃内存）"""
    try:
        while len(d) > cap:
            for k in list(d)[:max(1, cap // 3)]:
                d.pop(k, None)
    except Exception:
        pass

# 全局节流（模块级，多实例共享）：后端对并发/频率很敏感，打太猛会被限流，
# 限流后连搜索都会失败，所以所有请求统一走这里排队 + 间隔。
_GATE = threading.Semaphore(4)
_GATE_LOCK = threading.Lock()
_LAST_REQ = [0.0]
_MIN_GAP = 0.15          # 两次请求最小间隔（秒）


def _throttle():
    import time as _t
    with _GATE:
        with _GATE_LOCK:
            gap = _t.time() - _LAST_REQ[0]
            if gap < _MIN_GAP:
                _t.sleep(_MIN_GAP - gap)
            _LAST_REQ[0] = _t.time()


def _line_kind(code, name=''):
    # 线路类型：pan=网盘直连 / stream=流媒体(上游已挂) / unknown=未知(按网盘算，不隐藏)
    s = ('%s %s' % (code or '', name or '')).lower()
    for k in _PAN_KEYS:
        if k in s:
            return 'pan'
    for k in _STREAM_KEYS:
        if k in s:
            return 'stream'
    return 'unknown'


def _line_prio(code, name=''):
    """线路优先级：数字越小越优先（网盘直连 0 < 未知 10 < 流媒体 20）"""
    s = ('%s %s' % (code or '', name or '')).lower()
    for k in _PAN_KEYS:
        if k in s:
            return 0
    for k in _STREAM_KEYS:
        if k in s:
            return 20
    return 10


def _enc_ep(media_id, line, episode):
    """剧集 ID 编码：TVBox 用 '#' 分集、用 '$' 分标题，所以 ID 里绝不能出现 '#'/'$'。
    这里用 '|' 分隔三段并逐段 percent-encode，playerContent 再解回来。"""
    q = lambda x: urllib.parse.quote(str(x or ''), safe='')
    return '%s|%s|%s' % (q(media_id), q(line), q(episode))


def _enc_play(*parts):
    # 播放 id 编码：首段标记来源（xy=小影网盘线 / yt=影探网页线）
    # TVBox 用 '#' 分集、'$' 分标题，所以 id 里绝不能出现 '#'/'$'
    q = lambda x: urllib.parse.quote(str(x if x is not None else ''), safe='')
    return '|'.join(q(p) for p in parts)


def _dec_play(raw):
    raw = str(raw or '')
    if '$' in raw:
        raw = raw.split('$', 1)[1]
    parts = [urllib.parse.unquote(p) for p in raw.split('|')]
    if parts and parts[0] == 'nx' and len(parts) >= 2:
        return parts
    if len(parts) >= 3 and parts[0] in ('xy', 'yt'):
        return parts
    return []


def _dec_ep(raw):
    """兼容三种传法：纯ID / 标题$ID / 旧版 # 分隔"""
    raw = str(raw or '')
    if '$' in raw:
        raw = raw.split('$', 1)[1]
    parts = raw.split('|')
    if len(parts) < 3:
        parts = urllib.parse.unquote(raw).split('|')
    if len(parts) < 3:
        parts = raw.split('#')
    if len(parts) < 3:
        return None
    return urllib.parse.unquote(parts[0]), urllib.parse.unquote(parts[1]), urllib.parse.unquote(parts[2])




# ===================== 影探4K：只取「非网盘网页线路」 =====================
# 站方 CMS：http://cms.lyyytv.cn/api.php/app/{path}?token=
#   video_detail?id=<mediaId> -> data.vod_url_with_player[{name,code,url}]
#   实测两边 mediaId 同源，可直接用小影的 mediaId 取同片。
# 解析口：fys / yjy 两个口，pid=13 / 9 是活口，返回
#   {"code":200,"url":"https://baidu.con/<前16位key>/<base64密文>"}
#   解密 = AES-CBC(key=path前16位, iv=同key) + PKCS7。
YT_CMS_HOST = 'https://cms.lyyytv.cn'
YT_PARSE_APIS = (
    'http://fys.lyyytv.cn/api/index?appid=10001&videoUrl=',
    'http://yjy.lyyytv.cn/api/index?appid=10001&videoUrl=',
)
YT_PARSE_COMBOS = ((0, 13), (1, 9), (0, 7), (1, 7), (0, 5), (1, 5), (0, 8), (1, 8))
YT_PARSE_HEADERS = {'User-Agent': 'okhttp/4.12.0', 'Accept-Encoding': 'identity'}
YT_PLAYER_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Linux; Android 13; SM-S918B) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36',
    'Accept': '*/*',
}
YT_DESKTOP_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                 '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
_YT_dead_pids = {}
_YT_dead_ttl = 300
_YT_fail_cache = {}


def _gmul(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        hi = a & 0x80
        a = (a << 1) & 0xFF
        if hi:
            a ^= 0x1B
        b >>= 1
    return r


def _make_sbox():
    inv = [0] * 256
    for i in range(1, 256):
        for j in range(1, 256):
            if _gmul(i, j) == 1:
                inv[i] = j
                break
    sbox = [0] * 256
    for i in range(256):
        s = inv[i]
        x = s
        for _ in range(4):
            x = ((x << 1) | (x >> 7)) & 0xFF
            s ^= x
        sbox[i] = s ^ 0x63
    return sbox


_SBOX = _make_sbox()
_ISBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _ISBOX[_v] = _i
_RCON = [0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36]


def _xtime(a):
    a <<= 1
    if a & 0x100:
        a = (a ^ 0x1B) & 0xFF
    return a


def _amul(a, b):
    r = 0
    for _ in range(8):
        if b & 1:
            r ^= a
        b >>= 1
        a = _xtime(a)
    return r & 0xFF


def _aes_expand(key):
    nk = len(key) // 4
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        t = list(w[i - 1])
        if i % nk == 0:
            t = t[1:] + t[:1]
            t = [_SBOX[x] for x in t]
            t[0] ^= _RCON[i // nk - 1]
        elif nk > 6 and i % nk == 4:
            t = [_SBOX[x] for x in t]
        w.append([w[i - nk][j] ^ t[j] for j in range(4)])
    return w, nr


def _aes_dec_block(block, w, nr):
    st = [[block[r + 4 * c] for c in range(4)] for r in range(4)]

    def ark(rnd):
        for c in range(4):
            for r in range(4):
                st[r][c] ^= w[rnd * 4 + c][r]

    def isrow():
        for r in range(1, 4):
            st[r] = st[r][-r:] + st[r][:-r]

    def isbytes():
        for r in range(4):
            for c in range(4):
                st[r][c] = _ISBOX[st[r][c]]

    def imix():
        for c in range(4):
            a = [st[r][c] for r in range(4)]
            st[0][c] = _amul(a[0], 14) ^ _amul(a[1], 11) ^ _amul(a[2], 13) ^ _amul(a[3], 9)
            st[1][c] = _amul(a[0], 9) ^ _amul(a[1], 14) ^ _amul(a[2], 11) ^ _amul(a[3], 13)
            st[2][c] = _amul(a[0], 13) ^ _amul(a[1], 9) ^ _amul(a[2], 14) ^ _amul(a[3], 11)
            st[3][c] = _amul(a[0], 11) ^ _amul(a[1], 13) ^ _amul(a[2], 9) ^ _amul(a[3], 14)

    ark(nr)
    for rnd in range(nr - 1, 0, -1):
        isrow()
        isbytes()
        ark(rnd)
        imix()
    isrow()
    isbytes()
    ark(0)
    return bytes(st[r][c] for c in range(4) for r in range(4))


def _pure_aes_cbc_decrypt(key, iv, data):
    if len(key) not in (16, 24, 32) or len(iv) != 16 or not data:
        return b''
    w, nr = _aes_expand(key)
    out = bytearray()
    prev = list(iv)
    for off in range(0, len(data) - 15, 16):
        blk = list(data[off:off + 16])
        dec = _aes_dec_block(bytes(blk), w, nr)
        out += bytes(dec[i] ^ prev[i] for i in range(16))
        prev = blk
    return bytes(out)


def _pkcs7_unpad(data):
    if not data:
        return data
    n = data[-1]
    if 1 <= n <= 16 and len(data) >= n:
        return data[:-n]
    return data


try:
    from Crypto.Cipher import AES as _AES
    from Crypto.Util.Padding import unpad as _unpad

    def _aes_cbc_decrypt(key, iv, data):
        try:
            return _unpad(_AES.new(key, _AES.MODE_CBC, iv).decrypt(data), 16)
        except Exception:
            return b''
except Exception:
    def _aes_cbc_decrypt(key, iv, data):
        return _pkcs7_unpad(_pure_aes_cbc_decrypt(key, iv, data))


def _yt_http(url, timeout=12):
    try:
        req = urllib.request.Request(url, headers=YT_PARSE_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'ignore')
    except Exception:
        return 0, ''


def _yt_find_url(v):
    if not isinstance(v, dict):
        return ''
    for k in ('url', 'playUrl', 'link'):
        x = v.get(k)
        if x:
            return str(x).strip()
    return _yt_find_url(v.get('data'))


def _yt_resolve(body):
    """解析口响应 -> 真实直链（JSON 包裹 / baidu.con 密文 / 明文）"""
    body = (body or '').strip()
    if not body:
        return ''
    cand = body
    if body.startswith('{'):
        try:
            parsed = json.loads(body)
            found = _yt_find_url(parsed)
            if found:
                cand = found
        except Exception:
            pass
    if cand.startswith('https://baidu.con/'):
        rest = cand[len('https://baidu.con/'):]
        if len(rest) <= 16:
            return ''
        key = rest[:16].encode('utf-8')
        try:
            enc = base64.b64decode(rest[16:])
            plain = _aes_cbc_decrypt(key, key, enc)
            if plain:
                r = plain.decode('utf-8', errors='replace').strip()
                if r.startswith('http'):
                    return r
        except Exception:
            pass
        return ''
    if cand.startswith('http'):
        return cand
    return ''


# ===================== CMS 网盘播放线路 =====================
# 4kzj 为首选解析口，fys 为备用。
_NX_COMBOS = (("https://4kzj.lyyytv.cn/api/index?appid=10001&videoUrl=", 10),
              ("http://fys.lyyytv.cn/api/index?appid=10001&videoUrl=", 16))


def _nx_src(url):
    """CMS 网盘线原始 URL → 免登换链用的标准形态（后32位md5 + v.mp4）
    ★ 域名归一：解析口只认 lyyytv.cn 主域，lyyytw.cn 一律 code:0 拒绝
      （站方两个主域并存轮换，CMS 给哪个看网络/时辰，不换域名设备上必失败）"""
    m = re.search(r'^(https?://[^/]+)/d/file/([0-9a-f]{32,34})/', url or '', re.I)
    if not m:
        return ''
    host = m.group(1).replace('lyyytw.cn', 'lyyytv.cn')
    return '%s/d/file/%s/v.mp4' % (host, m.group(2)[-32:])


def _nx_link_alive(u, timeout=4):
    """云盘直链出链前探活：518/错误页（text/plain 25字节）判定为坏链。
    解析口偶尔会吐出坏 fid，坏链不让进播放器，直接重换一条。"""
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "okhttp/4.12.0",
                                                 "Range": "bytes=0-63"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            head = r.read(48)
            ct = (r.headers.get("Content-Type") or "").lower()
            if r.status not in (200, 206):
                return False
            if "text" in ct and b'"' not in head[:20]:
                return False          # 「错误请求，请重试」纯文本页
            return True
    except urllib.error.HTTPError:
        return False                  # 518/4xx/5xx 一律判坏链（urllib 对非2xx抛异常）
    except Exception:
        return True                   # 网络原因不否定，交给播放器


_NX_CT = {}


def _nx_real_ct(head, url):
    """按文件头魔数定真实容器 mime（对齐网盘搜索.py 的解刨思路）：
    云盘直链的 Content-Type/文件名都可能撒谎（.mp4 实为 MKV），
    播放器信了谎言就用错解封装器 → 起播失败。返回 mime 或 ''。"""
    if not head:
        return ""
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video/x-matroska"
    if b"ftyp" in head[:16]:
        return "video/mp4"
    if head[:3] == b"FLV":
        return "video/x-flv"
    if head[:1] == b"\x47":
        return "video/mp2t"
    return ""


class _NxDissect:
    """Serve loopback byte ranges while stripping a detected prefix from cloud media."""

    BLOCK = 512 * 1024
    CACHE_BLOCKS = 16
    MAX_STREAMS = 2
    USER_AGENT = "okhttp/4.12.0"

    def __init__(self, workers):
        self._workers = workers
        self._pool = ThreadPoolExecutor(max_workers=workers)
        self._streams = threading.BoundedSemaphore(self.MAX_STREAMS)
        self._lock = threading.Lock()
        self._items = OrderedDict()
        self._cache = OrderedDict()
        self._closed = threading.Event()
        self._server = None
        self._server_thread = None

    def _start(self):
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_HEAD(self):
                proxy._handle(self)

            def do_GET(self):
                proxy._handle(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server_thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._server_thread.start()

    @classmethod
    def _open_range(cls, url, start, end):
        request = urllib.request.Request(url, headers={
            "User-Agent": cls.USER_AGENT,
            "Accept-Encoding": "identity",
            "Range": "bytes=%d-%d" % (start, end),
        })
        return urllib.request.urlopen(request, timeout=6)

    @staticmethod
    def _read_range(response, start, end, expected_total=None):
        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
        if response.status != 206 or not match:
            raise ValueError("upstream did not return a byte range")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("unexpected content encoding")
        first, last, total = map(int, match.groups())
        if (first != start or last != min(end, total - 1) or last < first
                or (expected_total is not None and total != expected_total)):
            raise ValueError("unexpected upstream byte range")
        length = last - first + 1
        data = response.read(length)
        if len(data) != length:
            raise OSError("truncated upstream byte range")
        return data, total

    def register(self, url):
        with self._lock:
            for token, item in self._items.items():
                if item[0] == url:
                    self._items.move_to_end(token)
                    return self._local_url(token)
        try:
            with self._open_range(url, 0, 511) as response:
                head, size = self._read_range(response, 0, 511)
            shift, content_type = self._sniff_head(head, url)
        except (ValueError, OSError, http.client.HTTPException):
            return ""
        if size <= shift:
            return ""

        with self._lock:
            if self._closed.is_set():
                return ""
            for token, item in self._items.items():
                if item[0] == url:
                    self._items.move_to_end(token)
                    return self._local_url(token)
            if self._server is None:
                self._start()
            token = uuid.uuid4().hex
            self._items[token] = (url, size, shift, content_type)
            if len(self._items) > 16:
                self._items.popitem(last=False)
            return self._local_url(token)

    def _local_url(self, token):
        return "http://127.0.0.1:%d/d/%s" % (self._server.server_port, token)

    @staticmethod
    def _sniff_head(head, url):
        mkv = head.find(b"\x1a\x45\xdf\xa3", 0, 48)
        mp4 = head.find(b"ftyp", 0, 48)
        if mp4 >= 4 and not (8 <= int.from_bytes(head[mp4 - 4:mp4], "big") <= 64):
            mp4 = -1
        if mkv >= 0 and (mp4 < 4 or mkv <= mp4 - 4):
            return mkv, "video/x-matroska"
        if mp4 >= 4:
            return mp4 - 4, "video/quicktime" if head[mp4 + 4:mp4 + 6] == b"qt" else "video/mp4"
        if head.startswith(b"FLV"):
            return 0, "video/x-flv"
        if len(head) >= 377 and head[0] == head[188] == head[376] == 0x47:
            return 0, "video/mp2t"
        if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
            return 0, "audio/mpeg"
        ext = os.path.splitext(urllib.parse.urlsplit(url).path.lower())[1]
        return 0, {
            ".mp4": "video/mp4", ".mkv": "video/x-matroska", ".ts": "video/mp2t",
            ".flv": "video/x-flv", ".mov": "video/quicktime",
        }.get(ext, "application/octet-stream")

    @staticmethod
    def _bounds(header, total):
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", header, re.IGNORECASE | re.ASCII)
        if not match or not any(match.groups()):
            raise ValueError("invalid byte range")
        first, last = match.groups()
        if not first:
            suffix = int(last)
            if suffix == 0:
                raise ValueError("empty byte range")
            return max(0, total - suffix), total - 1
        start = int(first)
        end = min(int(last), total - 1) if last else total - 1
        if end < start:
            raise ValueError("unsatisfiable byte range")
        return start, end

    def _fetch_block(self, token, item, block, stop):
        key = (token, block)
        with self._lock:
            data = self._cache.get(key)
            if data is not None:
                self._cache.move_to_end(key)
                return data
        url, size, shift, _ = item
        start = block * self.BLOCK + shift
        end = min(start + self.BLOCK - 1, size - 1)
        for attempt in range(2):
            if stop.is_set() or self._closed.is_set():
                break
            try:
                with self._open_range(url, start, end) as response:
                    data, _ = self._read_range(response, start, end, size)
                with self._lock:
                    if not self._closed.is_set():
                        self._cache[key] = data
                        self._cache.move_to_end(key)
                        while len(self._cache) > self.CACHE_BLOCKS:
                            self._cache.popitem(last=False)
                return data
            except urllib.error.HTTPError as error:
                if error.code in (401, 403, 404, 410, 416, 429):
                    break
            except ValueError:
                break
            except (OSError, http.client.HTTPException):
                pass
            if attempt == 0:
                stop.wait(0.15)
        raise OSError("unable to read upstream video block")

    def _stream(self, handler, token, item, start, end, response_headers):
        stop = threading.Event()
        first, last = start // self.BLOCK, end // self.BLOCK
        pending = deque()
        next_block = first
        try:
            while len(pending) < self._workers and next_block <= last:
                pending.append(self._pool.submit(self._fetch_block, token, item, next_block, stop))
                next_block += 1
            for block in range(first, last + 1):
                data = pending.popleft().result(timeout=15)
                if block == first:
                    self._send(handler, *response_headers)
                offset = block * self.BLOCK
                handler.wfile.write(data[max(0, start - offset):end - offset + 1])
                if next_block <= last:
                    pending.append(self._pool.submit(self._fetch_block, token, item, next_block, stop))
                    next_block += 1
        finally:
            stop.set()
            for future in pending:
                future.cancel()

    @staticmethod
    def _send(handler, status, total=None, content_type=None, bounds=None, partial=False):
        handler.send_response(status)
        if content_type:
            handler.send_header("Content-Type", content_type)
        if total is not None:
            handler.send_header("Accept-Ranges", "bytes")
        length = 0
        if bounds is not None:
            start, end = bounds
            length = end - start + 1
            if partial:
                handler.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        elif status == 416:
            handler.send_header("Content-Range", "bytes */%d" % total)
        handler.send_header("Content-Length", str(length))
        handler.send_header("Connection", "close")
        handler.end_headers()
        handler.response_started = True

    def _handle(self, handler):
        handler.close_connection = True
        handler.connection.settimeout(12)
        handler.response_started = False
        match = re.fullmatch(r"/d/([a-f0-9]{32})", handler.path)
        token = match[1] if match else ""
        with self._lock:
            item = self._items.get(token)
        if item is None:
            self._send(handler, 404)
            return
        _, size, shift, content_type = item
        total = size - shift
        header = handler.headers.get("Range")
        try:
            start, end = self._bounds(header, total) if header is not None else (0, total - 1)
        except ValueError:
            self._send(handler, 416, total)
            return
        partial = header is not None
        response_headers = (206 if partial else 200, total, content_type, (start, end), partial)
        if handler.command == "HEAD":
            self._send(handler, *response_headers)
            return
        if not self._streams.acquire(blocking=False):
            self._send(handler, 503)
            return
        try:
            self._stream(handler, token, item, start, end, response_headers)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, RuntimeError, TimeoutError, CancelledError):
            if not handler.response_started:
                self._send(handler, 502)
        finally:
            self._streams.release()

    def close(self):
        with self._lock:
            self._closed.set()
            self._items.clear()
            self._cache.clear()
            server = self._server
        if server is not None:
            server.shutdown()
            server.server_close()
            self._server_thread.join()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _nx_speed_ok(u, need=49152, budget=2.5):
    """直链测速：budget 秒内拉不够 need 字节判慢（节点绕路/限速），换口重签。
    只测首包，正常好链 0.1~0.5 秒完成，不拖启播。"""
    t0 = time.time()
    try:
        req = urllib.request.Request(u, headers={"User-Agent": "okhttp/4.12.0",
                                                 "Range": "bytes=0-%d" % (need * 2 - 1)})
        with urllib.request.urlopen(req, timeout=budget) as r:
            if r.status not in (200, 206):
                return False
            got, head = 0, b""
            while got < need and time.time() - t0 < budget:
                chunk = r.read(65536)
                if not chunk:
                    break
                if len(head) < 16:
                    head += chunk[:16 - len(head)]
                got += len(chunk)
            if got >= need and u not in _NX_CT:
                _NX_CT[u] = _nx_real_ct(head, u)
                while len(_NX_CT) > 100:
                    _NX_CT.pop(next(iter(_NX_CT)))
            return got >= need
    except Exception:
        return False


_NX_FAIL_UNTIL = {}


def _nx_resolve(src_url, budget=12):
    """Resolve a cloud line within the playback time budget."""
    if not src_url:
        return ''
    now = time.monotonic()
    if _NX_FAIL_UNTIL.get(src_url, 0) > now:
        return ''
    deadline = now + budget
    for api, pid in _NX_COMBOS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        target = api + urllib.parse.quote(src_url, safe="!'()*") + "&parsesId=%d" % pid
        try:
            request = urllib.request.Request(target, headers=YT_PARSE_HEADERS)
            with urllib.request.urlopen(request, timeout=min(remaining, 5)) as response:
                body = response.read(256 * 1024).decode("utf-8", "ignore").strip()
            if body.startswith("<"):
                break
            got = _fix_url(_yt_resolve(body))
            host = urllib.parse.urlsplit(got).hostname
            if host and host not in ("lyyytv.cn", "lyyytw.cn") and not host.endswith((".lyyytv.cn", ".lyyytw.cn")):
                if _nx_speed_ok(got, budget=min(2.5, max(0.1, deadline - time.monotonic()))):
                    return got
        except urllib.error.HTTPError as error:
            if error.code in (401, 403, 429):
                break
        except (OSError, ValueError, http.client.HTTPException):
            continue
    _NX_FAIL_UNTIL[src_url] = time.monotonic() + 90
    _cap_cache(_NX_FAIL_UNTIL, 100)
    return ''


def _yt_bust(raw):
    """加缓存穿透参数，逼解析口重新签发（否则只发旧签名链）"""
    sep = '&' if '?' in raw else '?'
    return '%s%sv=%d' % (raw, sep, int(time.time() * 1000))


def _yt_parse(url, budget=12):
    """fys13 -> yjy9 -> fys7 ... 级联解析，命中第一个活口即返回"""
    if not url:
        return ''
    deadline = time.time() + budget
    now = time.time()
    for idx, (bi, pid) in enumerate(YT_PARSE_COMBOS):
        if bi >= len(YT_PARSE_APIS) or time.time() >= deadline:
            continue
        base = YT_PARSE_APIS[bi]
        host = base.split('/')[2]
        if _YT_dead_pids.get((host, pid), 0) > now:
            continue
        src = _yt_bust(url) if idx == len(YT_PARSE_COMBOS) - 1 else url
        target = '%s%s&parsesId=%d' % (base, urllib.parse.quote(src, safe="!'()*"), pid)
        left = deadline - time.time()
        if left <= 0:
            break
        st, body = _yt_http(target, timeout=max(3, min(12, left)))
        if st != 200 or not body:
            continue
        s = body.lstrip()
        if s[:1] == '<':          # WAF / System Error 页：该口该 pid 整体不可用
            _YT_dead_pids[(host, pid)] = time.time() + _YT_dead_ttl
            continue
        if s[:1] == '{':
            try:
                data = json.loads(s)
            except Exception:
                continue
            got = _yt_resolve(body)
            if got:
                return got
            try:
                code = int(data.get('code'))
            except Exception:
                code = -1
            if code not in (1, 200):
                continue          # 链接级失败，换下一个候选
            continue
        got = _yt_resolve(body)
        if got:
            return got
    return ''


def _yt_play_headers(url):
    hdrs = dict(YT_PLAYER_HEADERS)
    try:
        host = (urllib.parse.urlparse(url or '').hostname or '').lower()
    except Exception:
        host = ''
    if 'bilivideo.com' in host or 'bilivideo.cn' in host or 'hdslb.com' in host:
        hdrs['User-Agent'] = YT_DESKTOP_UA
        hdrs['Referer'] = 'https://www.bilibili.com/'
    elif 'youku.com' in host:
        hdrs['Referer'] = 'https://v.youku.com/'
    return hdrs


class Spider(BaseSpider):
    """TVBox / 影视仓 爬虫接口实现"""

    # 首页手写分类：tid = 影探 CMS 分类 id（"home" = 推荐位）
    HOME_CATS = [
        ("home", "推荐"),
        ("1", "最新电影"),
        ("21", "热播国剧"),
        ("3", "新外语片"),
        ("25", "欧美剧"),
        ("56", "韩剧"),
        ("28", "港台剧"),
        ("30", "好莱坞"),
        ("23", "国漫"),
        ("24", "国综"),
        ("29", "少儿动画"),
        ("22", "短剧"),
        ("46", "恐怖片"),
        ("55", "纪录片"),
    ]
    # 首页推荐用词（混合剧集/电影/综艺，别都挤在剧集里）
    HOME_KEYS = ['庆余年', '哪吒', '唐诡', '奔跑吧']
    # 兜底首页片单（实测有网盘线路）
    FALLBACK_HOME = [
        ('1608', '庆余年第二季', '4K 全剧集'),
        ('4044', '庆余年第一季', '4K 全剧集'),
        ('4347', '哪吒之魔童降世', '4K'),
        ('64915', '哪吒传奇', '4K 全剧集'),
        ('8875', '青少年哪吒', '4K修复'),
        ('47102', '哪吒之魔童闹海', '4K HDR'),
        ('78294', '我的哪吒与变形金刚', '4K 更新03集'),
        ('2448', '我是哪吒2之英雄归来', '4K'),
    ]
    # 首页分类 = 热门剧名关键词（小影是按片名检索的源，用「电影/电视剧」这类词会搜到一堆颁奖典礼）
    CLASSES = [
        ("庆余年", "庆余年"),
        ("漫长的季节", "漫长的季节"),
        ("甄嬛传", "甄嬛传"),
        ("山海情", "山海情"),
        ("唐诡", "唐诡"),
        ("哪吒", "哪吒"),
        ("斗罗大陆", "斗罗大陆"),
        ("奔跑吧", "奔跑吧"),
    ]

    def init(self, extend=""):
        cfg = {}
        try:
            for kv in (extend or "").split('&'):
                if '=' in kv:
                    k, v = kv.split('=', 1)
                    cfg[k.strip().lower()] = urllib.parse.unquote(v.strip())
        except Exception:
            cfg = {}

        # 影探（只取非网盘网页线路）
        self.yt_host = (cfg.get('ythost') or YT_CMS_HOST).rstrip('/')
        try:
            workers = max(1, min(32, int(cfg.get('pump_w') or 8)))
        except ValueError:
            workers = 8
        self._proxy = _NxDissect(workers)
        self.preferred_line = cfg.get('prefer_line', '')
        try:
            self.yt_budget = max(3, min(30, int(cfg.get('ytbudget') or 12)))
        except ValueError:
            self.yt_budget = 12
        # 是否把「小影自己的」流媒体线（腾讯/爱奇艺…，上游 69mini 502）也放出来
        self.showstream = str(cfg.get('showstream') or '').lower() in ('1', 'true', 'yes')

        self._bad_lines = _SHARED_CACHE['bad_lines']   # 线路 -> 最近失败时间戳
        self._bad_urls = _SHARED_CACHE['bad_urls']     # 播放地址 -> 最近失败时间戳
        self._url_ok = _SHARED_CACHE['url_ok']         # 播放地址 -> 最近探测成功时间戳
        self._detail_cache = _SHARED_CACHE['detail']   # mediaId -> (时间戳, 详情)
        self._pan_cache = _SHARED_CACHE['pan']         # mediaId -> (时间戳, 是否有网盘线)
        self._home_cache = _SHARED_CACHE['home']       # 首页推荐 -> (时间戳, 列表)
        self._url_cache = {}        # (mediaId, 线路, 集) -> (时间戳, 取源结果)
        self._yt_cache = {}         # 源地址 -> (时间戳, 解析出的直链)
        self._yt_line_cache = {}    # mediaId -> (时间戳, 影探网页线路)
        self._home_lock = threading.Lock()

    def getName(self):
        return "影探"

    def destroy(self):
        proxy = getattr(self, '_proxy', None)
        if proxy is not None:
            proxy.close()

    def user(self):
        """登录后的账号信息（uid/昵称/有效期），便于排查账号问题"""
        p = getattr(self.client, 'profile', None) or {}
        if not p:
            return None
        return {'uid': p.get('id'), 'username': p.get('username'),
                'activeDays': p.get('activeDays'),
                'activityEndDate': p.get('activityEndDate'),
                'balance': p.get('passportBalance')}

    def homeVideoContent(self):
        # T3 首页推荐：影探 CMS 推荐位 → 小影关键词片单
        try:
            vods = self._yt_home_vods()
            if vods:
                return {'list': vods}
        except Exception:
            pass
        try:
            return {'list': self._home_list()}
        except Exception:
            return {'list': []}

    def homeContent(self, filter):
        """TVBox 标准首页接口（影探4K.py 同款结构：class + filters，推荐位走 homeVideoContent）。
        注意：必须叫 homeContent —— 影视仓只认这个名，getHomeContent 从来不会被调用，
        分类栏不显示、只剩一个「推荐」默认位，就是方法名不对造成的。"""
        vlist = [{'type_id': tid, 'type_name': name} for tid, name in self.HOME_CATS]
        # 筛选器：从影探 nav 的 type_extend 还原（类型/地区/年份/排序），对齐影探4K.py
        filters = {}
        try:
            hit = _SHARED_CACHE['yt_home'].get('nav_raw')
            raw = hit[1] if (hit and hit[0] > time.time()) else None
            if raw is None:
                self._yt_nav()
                hit = _SHARED_CACHE['yt_home'].get('nav_raw')
                raw = hit[1] if hit else []
            FNAMES = {'class': '类型', 'area': '地区', 'lang': '语言', 'year': '年份',
                      'letter': '字母', 'by': '排序'}
            my_tids = [c['type_id'] for c in vlist]
            for item in raw:
                try:
                    tid = str(item.get('type_id'))
                except Exception:
                    continue
                if tid not in my_tids:
                    continue
                ext = item.get('type_extend') or {}
                if isinstance(ext, str):
                    try:
                        ext = json.loads(ext)
                    except Exception:
                        ext = {}
                groups = []
                for k, disp in FNAMES.items():
                    vals = []
                    for x in str(ext.get(k) or '').split(','):
                        x = x.strip()
                        if x and x not in vals:
                            vals.append(x)
                    if vals:
                        groups.append({'key': k, 'name': disp, 'init': '',
                                       'value': [{'n': '全部', 'v': ''}] +
                                               [{'n': v, 'v': v} for v in vals]})
                if groups:
                    filters[tid] = groups
        except Exception:
            filters = {}
        return {'class': vlist, 'filters': filters}

    def getHomeContent(self):
        # 兼容旧版影视仓（部分 fork 调 getHomeContent）：结构同上，附带推荐位
        res = self.homeContent(True)
        try:
            res['list'] = self._yt_home_vods() or self._home_list()
        except Exception:
            res['list'] = []
        return res

    def categoryContent(self, tid, pg, filter, extend):
        pg = int(pg or 1)
        # 推荐位：影探 CMS index_video（首页第一屏同款）
        if str(tid) == 'home':
            try:
                vods = self._yt_home_vods()
                if vods:
                    return {'list': vods, 'page': 1, 'pagecount': 1,
                            'limit': len(vods), 'total': len(vods)}
            except Exception:
                pass
        # 影探 CMS 分类（首页导航进来的数字 id ）：真分类列表
        if str(tid).isdigit():
            try:
                data = self._yt_cms('video', {'tid': str(tid), 'pg': str(pg), 'limit': '18'})
                lst = data.get('list') or []
                if lst:
                    out = []
                    for it in lst:
                        out.append({'vod_id': str(it.get('vod_id') or ''),
                                    'vod_name': it.get('vod_name') or '',
                                    'vod_pic': it.get('vod_pic') or '',
                                    'vod_remarks': it.get('vod_remarks') or '',
                                    'vod_score': it.get('vod_score') or '',
                                    'vod_year': it.get('vod_year') or '',
                                    'vod_content': it.get('vod_content') or ''})
                    pc = data.get('pagecount') or 999
                    try:
                        pc = int(pc)
                    except Exception:
                        pc = 999
                    return {'list': out, 'page': pg, 'pagecount': pc,
                            'limit': len(out), 'total': 999999}
            except Exception:
                pass
        # 非 CMS 分类 id：走 CMS 搜索兜底
        try:
            data = self._yt_cms('search', {'text': str(tid), 'pg': str(pg)})
            out = [{'vod_id': str(it.get('vod_id') or ''),
                    'vod_name': it.get('vod_name') or '',
                    'vod_pic': it.get('vod_pic') or '',
                    'vod_remarks': it.get('vod_remarks') or ''}
                   for it in (data.get('list') or [])]
            more = len(out) >= 18
            return {'list': out, 'page': pg,
                    'pagecount': (pg + 1) if more else pg,
                    'limit': len(out), 'total': 999999}
        except Exception:
            return {'list': [], 'page': pg, 'pagecount': pg, 'limit': 0, 'total': 0}

    def searchContent(self, key, quick, pg="1"):
        """纯 CMS 搜索"""
        pg = int(pg or 1)
        try:
            data = self._yt_cms('search', {'text': str(key), 'pg': str(pg)})
            out = [{'vod_id': str(it.get('vod_id') or ''),
                    'vod_name': it.get('vod_name') or '',
                    'vod_pic': it.get('vod_pic') or '',
                    'vod_remarks': it.get('vod_remarks') or ''}
                   for it in (data.get('list') or [])]
            more = len(out) >= 18
            return {'list': out, 'page': pg,
                    'pagecount': (pg + 1) if more else pg,
                    'limit': len(out), 'total': 999999}
        except Exception:
            return {'list': []}

    @staticmethod
    def _vod(item):
        title = item.get('title') or ''
        remark = item.get('remarks') or item.get('subtitle') or ''
        if item.get('_pan') == '0':
            remark = (remark + ' ·暂无网盘线').strip()
        pic = item.get('coverUrl') or item.get('imageUrl') or ''
        year = item.get('yearLabel') or ''
        m = re.search(r'(19|20)\d{2}', year)
        year = m.group(0) if m else ''
        return {
            'vod_id': str(item.get('mediaId') or ''),
            'vod_name': title,
            'vod_pic': pic,
            'vod_remarks': remark,
            'vod_score': item.get('score') or '',
            'vod_year': year,
            'vod_area': item.get('regionLabel') or item.get('typeName') or '',
            'vod_actor': '',
            'vod_director': '',
            'vod_content': item.get('description') or '',
            'vod_play_from': '',
            'vod_play_url': '',
        }

    def detailContent(self, ids):
        """纯 CMS 详情：网盘云盘直链线（4kzj/fys 换链）+ 网页解析线"""
        if not ids:
            return {'list': []}
        media_id = str(ids[0]).split('#')[0].split('|')[0]
        title, pic, content = '', '', ''
        detail_data = None
        try:
            detail_data = self._yt_cms('video_detail', {'id': media_id})
            d = (detail_data.get('data') or {})
            title = d.get('vod_name') or ''
            pic = d.get('vod_pic') or ''
            content = d.get('vod_content') or ''
        except Exception:
            pass
        rows = []
        try:
            for name, code, eps in self._yt_web_lines(media_id, title, detail_data):
                nx_parts, web_parts = [], []
                for etitle, src_url in eps:
                    safe = re.sub(r'[#\$|]', ' ', etitle or '').strip() or '正片'
                    nx_src = _nx_src(src_url)
                    if nx_src:
                        nx_parts.append('%s$%s' % (safe, _enc_play('nx', nx_src)))
                    else:
                        web_parts.append('%s$%s' % (safe, _enc_play('yt', code, src_url)))
                if nx_parts:
                    rows.append((1, name, '#'.join(nx_parts), '影探'))
                if web_parts:
                    rows.append((20, name, '#'.join(web_parts), '影探'))
        except Exception as e:
            print('[小影] CMS 线路获取失败:', e)
        if not rows:
            return {'list': []}
        rows.sort(key=lambda row: (row[1] != self.preferred_line, row[0]))
        names = [r[1] for r in rows]
        play_from, play_url = [], []
        for _prio, name, eps, tag in rows:
            if names.count(name) > 1:
                name = '%s·%s' % (name, tag)
            play_from.append(name)
            play_url.append(eps)
        # ★ 秒播预热：详情返回后后台预取首条网盘线的首集直链，
        #   用户点第一条线路时缓存已热，播放零等待（线程异步，不拖详情速度）
        try:
            nx_first = None
            for _p, _n, _eps, _t in rows:
                if _p == 1:
                    _pid = _dec_play(_eps.split('#')[0].split('$')[1])
                    if _pid and _pid[0] == 'nx':
                        nx_first = _pid[1]
                        break
            if nx_first:
                def _prewarm():
                    try:
                        got = _nx_resolve(nx_first)
                        if got and _nx_link_alive(got):
                            if not hasattr(self, '_nx_cache'):
                                self._nx_cache = {}
                            self._nx_cache[nx_first] = (time.time() + 300, got, time.time())
                    except Exception:
                        pass
                threading.Thread(target=_prewarm, daemon=True).start()
        except Exception:
            pass
        return {'list': [{'vod_id': media_id, 'vod_name': title or '未知影片',
                          'vod_pic': pic, 'vod_content': content,
                          'vod_play_from': '$$$'.join(play_from),
                          'vod_play_url': '$$$'.join(play_url)}]}

    # ---------------- 影探：只取非网盘网页线路 ----------------
    def _yt_cms(self, path, params=None, timeout=12):
        """影探 CMS 通用 GET（nav/index_video/video/search/video_detail 共用）"""
        url = '%s/api.php/app/%s?token=' % (self.yt_host, path)
        if params:
            url += '&' + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={'User-Agent': 'okhttp/4.12.0'})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode('utf-8', 'ignore'))
        if str(data.get('code')) not in ('1', '200'):
            raise ValueError('yt cms code=%s' % data.get('code'))
        return data

    def _yt_nav(self):
        """影探分类导航（缓存 6h）；失败返回 [] 由调用方兜底"""
        hit = _SHARED_CACHE['yt_home'].get('nav')
        if hit and hit[0] > time.time():
            return hit[1]
        data = self._yt_cms('nav')
        classes = []
        for c in (data.get('list') or []):
            try:
                tid = str(c.get('type_id'))
                name = str(c.get('type_name') or '').strip()
            except Exception:
                continue
            # 碎片分组（"②""③""①"这种纯符号名）是站方把大类拆成的并行分组，内容同类，隐藏
            if tid and name and not re.fullmatch(r'[①②③④⑤⑥⑦⑧⑨⑩]+', name):
                classes.append({'type_id': tid, 'type_name': name})
        if classes:
            _SHARED_CACHE['yt_home']['nav'] = (time.time() + 21600, classes)
            _SHARED_CACHE['yt_home']['nav_raw'] = (time.time() + 21600, data.get('list') or [])
        return classes

    def _yt_home_vods(self, limit=40):
        """影探推荐位（index_video 各组混排，缓存 30 分钟）"""
        hit = _SHARED_CACHE['yt_home'].get('index')
        if hit and hit[0] > time.time():
            return hit[1]
        data = self._yt_cms('index_video')
        vods, seen = [], set()
        for g in (data.get('list') or []):
            for it in ((g or {}).get('vlist') or []):
                vid = str(it.get('vod_id') or '')
                if not vid or vid in seen:
                    continue
                seen.add(vid)
                vods.append({'vod_id': vid,
                             'vod_name': it.get('vod_name') or '',
                             'vod_pic': it.get('vod_pic') or '',
                             'vod_remarks': it.get('vod_remarks') or ''})
                if len(vods) >= limit:
                    break
            if len(vods) >= limit:
                break
        if vods:
            _SHARED_CACHE['yt_home']['index'] = (time.time() + 1800, vods)
        return vods

    def _yt_cms_detail(self, vid, data=None):
        # 影探 CMS 详情 -> [(线路名, code, [(集名, 地址), ...]), ...]
        # data 传入则复用（详情接口只抓一次，剧名/线路共用）；网盘线（/d/file/）保留走免登换链
        if not vid:
            return []
        if data is None:
            url = '%s/api.php/app/video_detail?id=%s&token=' % (self.yt_host, vid)
            try:
                req = urllib.request.Request(url, headers={'User-Agent': 'okhttp/4.12.0'})
                with urllib.request.urlopen(req, timeout=12) as r:
                    data = json.loads(r.read().decode('utf-8', 'ignore'))
            except Exception:
                return []
        d = data.get('data')
        if not isinstance(d, dict):
            return []
        players = d.get('vod_url_with_player')
        names = str(d.get('vod_play_from') or '').split('$$$')
        if isinstance(players, list):
            sources = players
        else:
            sources = [{'name': names[i] if i < len(names) else '', 'url': u}
                       for i, u in enumerate(str(d.get('vod_play_url') or '').split('$$$'))]
        out = []
        for idx, s in enumerate(sources):
            if not isinstance(s, dict):
                continue
            code = str(s.get('code') or '')
            name = str(s.get('name') or '') or (names[idx] if idx < len(names) else '') or code
            eps = []
            for entry in str(s.get('url') or '').split('#'):
                sep = entry.find('$')
                if sep <= 0:
                    continue
                t = entry[:sep].strip()
                u = entry[sep + 1:].strip()
                if not u:
                    continue
                low = u.lower()
                if '/d/ty/' in low or re.search(r'/d/\d+/file/', low):
                    continue          # ty 路由解析口不认，丢；/d/file/ 网盘线保留走免登换链
                eps.append((t, u))
            if not eps:
                continue
            out.append((name, code, eps))
        return out

    def _yt_web_lines(self, media_id, title='', data=None):
        # 取同片的网页线路，带 10 分钟缓存；data 为已抓详情时直接复用免请求
        key = str(media_id)
        hit = self._yt_line_cache.get(key)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        lines = self._yt_cms_detail(key, data)
        if not lines and title:
            try:
                q = urllib.parse.quote(title, safe='')
                req = urllib.request.Request(
                    '%s/api.php/app/search?text=%s&pg=1&token=' % (self.yt_host, q),
                    headers={'User-Agent': 'okhttp/4.12.0'})
                with urllib.request.urlopen(req, timeout=12) as r:
                    sd = json.loads(r.read().decode('utf-8', 'ignore'))
                for it in (sd.get('list') or [])[:3]:
                    lines = self._yt_cms_detail(str(it.get('vod_id') or ''))
                    if lines:
                        break
            except Exception:
                pass
        self._yt_line_cache[key] = (time.time(), lines); _cap_cache(self._yt_line_cache)
        return lines

    def _yt_play(self, code, src):
        # 影探网页线路：解析口解出完整正片直链
        original = _fix_url(src)
        now = time.time()
        cached = self._yt_cache.get(original)
        if cached and cached[0] > now:
            return {'parse': 0, 'playUrl': '', 'url': cached[1],
                    'header': _yt_play_headers(cached[1])}
        if _YT_fail_cache.get(original, 0) > now:
            return {'parse': 0, 'url': '', 'header': dict(YT_PLAYER_HEADERS)}
        resolved = _yt_parse(original, self.yt_budget)
        if not resolved:
            _YT_fail_cache[original] = time.time() + 120
            if len(_YT_fail_cache) > 64:
                for k in list(_YT_fail_cache)[:32]:
                    _YT_fail_cache.pop(k, None)
            return {'parse': 0, 'url': '', 'header': dict(YT_PLAYER_HEADERS)}
        resolved = _fix_url(resolved)
        self._yt_cache[original] = (now + 180, resolved); _cap_cache(self._yt_cache)
        return {'parse': 0, 'playUrl': '', 'url': resolved,
                'header': _yt_play_headers(resolved)}

    def playerContent(self, flag, id, vipFlags):
        parts = _dec_play(id)
        if parts and parts[0] == 'nx' and len(parts) >= 2:
            # 使用解析接口返回的短期媒体地址。
            src_url = parts[1]
            now = time.time()
            hit = self._nx_cache.get(src_url) if hasattr(self, '_nx_cache') else None
            if not (hit and hit[0] > now):
                got = ''
                for att in range(2):
                    got = _nx_resolve(src_url)
                    if got and _nx_link_alive(got):
                        break
                    got = ''
                    if att == 0:
                        time.sleep(1.0)
                if not got:
                    return {'parse': 0, 'url': '', 'msg': '影探解析未返回可播放地址'}
                if not hasattr(self, '_nx_cache'):
                    self._nx_cache = {}
                self._nx_cache[src_url] = (now + 720, got, now)   # (过期, 链, 创建时刻) 12分钟内复用：签名链寿命15分钟，留3分钟播放余量
                if len(self._nx_cache) > 200:
                    for k in list(self._nx_cache)[:100]:
                        self._nx_cache.pop(k, None)
                hit = self._nx_cache[src_url]
            # 缓存超 90 秒先验活：云盘签名链会过期，别把死链喂给播放器
            if hit and now - hit[2] > 90:
                if not _nx_link_alive(hit[1]):     # 只查死活：速度在换链时已测过，复验别拖时间
                    self._nx_cache.pop(src_url, None)
                    return {'parse': 0, 'url': '', 'msg': '直链已过期，请再点一次（自动重换）'}
            # 解剖代理（对齐网盘搜索.py）：本地嗅探真实容器+剥伪装头后出流，
            # 播放器看到的 Content-Type 永远是魔数验出来的真身
            try:
                pxy = self._proxy.register(hit[1])
                if pxy:
                    return {'parse': 0, 'url': pxy,
                            'header': {'User-Agent': 'okhttp/4.12.0', 'Accept': '*/*'}}
            except Exception:
                pass
            rst = {'parse': 0, 'url': hit[1],
                   'header': {'User-Agent': 'okhttp/4.12.0', 'Accept': '*/*'}}
            ct = _NX_CT.get(hit[1])
            if ct:
                rst['format'] = ct   # 直连兜底：真实容器声明
            return rst
        if parts and parts[0] == 'yt' and len(parts) >= 3:
            return self._yt_play(parts[1], parts[2])
        return {'parse': 0, 'url': '', 'msg': '未知播放地址'}

    def isVideoFormat(self, url):
        return True

    def isChinese(self, html):
        return True


if __name__ == '__main__':
    import sys
    sp = Spider()
    sp.init('')
    if len(sys.argv) > 1 and sys.argv[1] == 'play':
        print(json.dumps(sp.playerContent('', sys.argv[2], []), ensure_ascii=False, indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == 'detail':
        print(json.dumps(sp.detailContent([sys.argv[2]]), ensure_ascii=False, indent=2))
    else:
        key = sys.argv[1] if len(sys.argv) > 1 else '一饭封神'
        print(json.dumps(sp.searchContent(key, False, '1'), ensure_ascii=False, indent=2)[:2500])
