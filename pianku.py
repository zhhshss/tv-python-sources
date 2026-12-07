# -*- coding: utf-8 -*-
# @tvbox-source
"""片库 4K（4k01.pianku.online）本地源

站点结构（maccms 系，但 JSON 接口是模板自带的）：
  · 列表  /index.php/ajax/data?mid=1&tid=<分类>&limit=<条数>&page=<页码>
  · 搜索  /index.php/ajax/suggest?mid=1&wd=<关键词>&limit=50
  · 详情  /voddetail/<id>.html      （HTML，含线路页签与每集链接）
  · 播放  /vodplay/<id>-<sid>-<nid>.html （页面里 player_aaaa 带真实地址）

播放地址分两类：
  · 备用线路（from=wsym3u8）→ 直链 m3u8，可直接播；
  · 腾讯/奇异/优酷/B站（from=qq/qiyi/youku/bilibili）→ 平台网页地址，
    本身不是视频流，交给壳的解析（parse=1, jx=1）。
"""
from __future__ import annotations

import base64
import html as html_lib
import json
import re
import threading
import time

import requests
from urllib.parse import unquote, urljoin, urlsplit

try:
    from base.spider import Spider as BaseSpider
except ImportError:
    class BaseSpider:
        def getDependence(self):
            return []

        def isVideoFormat(self, url):
            return False

        def manualVideoCheck(self):
            return False

__VERSION__ = "20261207.1"

BASE = "https://4k01.pianku.online"
UA = ("Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36")

# 站点导航分类（tid, 名称）
CATS = [
    ("20", "电影"),
    ("37", "连续剧"),
    ("43", "动漫"),
    ("45", "综艺"),
    ("21", "动作片"),
    ("22", "喜剧片"),
    ("23", "爱情片"),
    ("47", "B站"),
]

PAGE_SIZE = 20   # 站点只认 10/20/30 这类整十值，24/40 会被回退成 10
# 站点在 Cloudflare 后面，连接经常挂在握手阶段（一次能挂 20 秒以上），
# 而壳的数据请求 30 秒就掐。所以用「连接 2.5 秒 / 读取 5 秒 + 重试预算」的
# 策略：缩短连接和读取超时，在 DEADLINE 的重试预算内最多请求两次。
CONNECT_TIMEOUT = 2.5
READ_TIMEOUT = 5.0
DEADLINE = 8.0      # 重试预算；requests 的读取超时不等于整个响应的墙钟时限

_SESS = {}
_LOCK = threading.RLock()
# 站点在 Cloudflare 后面、经常卡住，同一页短时间重复请求一律走缓存，
# 既省时间也减少被拒的概率。
_CACHE = {}
_CACHE_TTL = {"home": 120, "cat": 120, "detail": 600, "play": 300}


def _cache_get(key, stale=False):
    """stale=True 时忽略 TTL：抓不到新数据就拿旧数据兜底。"""
    with _LOCK:
        hit = _CACHE.get(key)
        if hit and (stale or time.time() - hit[0] < hit[2]):
            return hit[1]
    return None


def _cache_put(key, value, ttl):
    with _LOCK:
        _CACHE[key] = (time.time(), value, ttl)
        if len(_CACHE) > 400:
            for k in list(_CACHE)[:120]:
                _CACHE.pop(k, None)
    return value


def _session():
    with _LOCK:
        s = _SESS.get("s")
        if s is None:
            s = requests.Session()
            s.trust_env = False
            _SESS["s"] = s
        return s


def _get(path, params=None, referer=None, timeout=None):
    url = urljoin(BASE + "/", path)
    headers = {"User-Agent": UA, "Referer": referer or (BASE + "/"),
               "Accept": "*/*"}
    deadline = time.monotonic() + (DEADLINE if timeout is None else timeout)
    last = None
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            response = _session().get(
                url, params=params, headers=headers,
                timeout=(min(CONNECT_TIMEOUT, remaining),
                         min(READ_TIMEOUT, remaining)))
            if response.status_code in (403, 429) or "Just a moment..." in response.text[:6000]:
                raise RuntimeError("片库站点要求验证或限制访问，请稍后重试")
            response.raise_for_status()
            response.encoding = "utf-8"
            return response
        except requests.RequestException as exc:
            last = exc
            if isinstance(exc, requests.HTTPError) and exc.response.status_code < 500:
                break
    raise RuntimeError("片库网络请求失败，请稍后重试") from last


def _api(path, params=None):
    data = json.loads(_get(path, params).text)
    if not isinstance(data, dict) or not isinstance(data.get("list"), list):
        raise ValueError("片库返回的数据格式不正确")
    return data


def _strip(html):
    text = re.sub(r"<br\s*/?>", "\n", str(html or ""), flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html_lib.unescape(text).strip()


def _vods(items):
    out = []
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        vid = it.get("vod_id") or it.get("id")
        name = it.get("vod_name") or it.get("name")
        if not vid or not name:
            continue
        picture = it.get("vod_pic") or it.get("pic") or ""
        out.append({
            "vod_id": str(vid),
            "vod_name": str(name),
            "vod_pic": urljoin(BASE + "/", picture) if picture else "",
            "vod_remarks": str(it.get("vod_remarks") or ""),
            "vod_year": str(it.get("vod_year") or ""),
            "vod_area": str(it.get("vod_area") or ""),
        })
    return out


def _home_html(html):
    """从首页 HTML 的 vod-item 卡片里抽列表。"""
    out = []
    seen = set()
    for m in re.finditer(
            r'<a href="/voddetail/(\d+)\.html" title="([^"]*)"(.*?)</a>',
            html, re.S):
        vid, name, body = m.group(1), m.group(2), m.group(3)
        if vid in seen or not name.strip():
            continue
        seen.add(vid)
        pic = re.search(r'<img[^>]+src="([^"]+)"', body)
        rem = re.search(r'class="remarks"[^>]*>([^<]*)<', body)
        sub = re.search(r'class="subtitle"[^>]*>([^<]*)<', body)
        out.append({
            "vod_id": vid,
            "vod_name": html_lib.unescape(name).strip(),
            "vod_pic": urljoin(BASE + "/", html_lib.unescape(pic.group(1))) if pic else "",
            "vod_remarks": rem.group(1).strip() if rem else "",
            "vod_year": (re.search(r"\b(?:19|20)\d{2}\b", sub.group(1)).group(0)
                         if sub and re.search(r"\b(?:19|20)\d{2}\b", sub.group(1)) else ""),
            "vod_area": (sub.group(1).split("/")[-1].strip()
                         if sub and re.match(r"\s*\d{4}\s*/", sub.group(1)) else ""),
        })
        if len(out) >= PAGE_SIZE:
            break
    return out


def _mk_pid(vid, sid, nid):
    return "pk|%s|%s|%s" % (vid, sid, nid)


def _parse_pid(pid):
    parts = str(pid or "").split("|")
    if (len(parts) != 4 or parts[0] != "pk"
            or any(not re.fullmatch(r"[1-9][0-9]*", value) for value in parts[1:])):
        return None
    return parts[1], parts[2], parts[3]


class Spider(BaseSpider):
    """片库 4K。"""

    def __init__(self):
        self.extend = ""

    def init(self, extend=""):
        self.extend = extend or ""
        return None

    # ---------------------------------------------------------- 首页
    def homeContent(self, filter):
        out = {"class": [{"type_id": t, "type_name": n} for t, n in CATS],
               "list": []}
        cached = _cache_get("home")
        if cached:
            out["list"] = cached
            return out
        # 首页 HTML 比 ajax/data 稳得多（ajax 经常挂在 Cloudflare 上），
        # 先解析首页卡片，失败再退回 ajax/data。
        items = []
        failure = None
        try:
            items = _home_html(_get("/").text)
        except Exception as exc:
            failure = exc
        if not items:
            try:
                j = _api("/index.php/ajax/data",
                         {"mid": "1", "tid": "20", "limit": PAGE_SIZE})
                items = _vods(j.get("list"))
            except Exception as exc:
                failure = exc
        if items:
            _cache_put("home", items, _CACHE_TTL["home"])
        else:
            items = _cache_get("home", stale=True) or []
            if not items and failure:
                raise failure
        out["list"] = items
        return out

    def homeVideoContent(self):
        return self.homeContent(False)

    # ---------------------------------------------------------- 分类
    def categoryContent(self, tid, pg, filter, extend):
        tid = str(tid or "").strip() or "20"
        try:
            page = max(1, int(pg or 1))
        except Exception:
            page = 1
        out = {"page": page, "pagecount": 1, "limit": PAGE_SIZE,
               "total": 0, "list": []}
        cached = _cache_get("cat|%s|%s" % (tid, page))
        if cached:
            out.update(cached)
            return out
        try:
            j = _api("/index.php/ajax/data",
                     {"mid": "1", "tid": tid, "limit": PAGE_SIZE, "page": page})
        except Exception:
            old = _cache_get("cat|%s|%s" % (tid, page), stale=True)
            if old:
                out.update(old)
                return out
            raise
        if j:
            out["list"] = _vods(j.get("list"))
            out["pagecount"] = int(j.get("pagecount") or 1)
            out["total"] = int(j.get("total") or 0)
            _cache_put("cat|%s|%s" % (tid, page),
                       {"pagecount": out["pagecount"],
                        "total": out["total"], "list": out["list"]},
                       _CACHE_TTL["cat"])
        elif not out["list"]:
            old = _cache_get("cat|%s|%s" % (tid, page), stale=True)
            if old:
                out.update(old)
        return out

    # ---------------------------------------------------------- 搜索
    def searchContent(self, key, quick, pg="1"):
        key = str(key or "").strip()
        if not key:
            return {"list": []}
        try:
            page = max(1, int(pg or 1))
        except (TypeError, ValueError):
            page = 1
        if page > 1:
            return {"list": [], "page": page, "pagecount": 1}
        j = _api("/index.php/ajax/suggest",
                 {"mid": "1", "wd": key, "limit": "50"})
        return {"list": _vods(j.get("list")), "page": 1, "pagecount": 1}

    # ---------------------------------------------------------- 详情
    def detailContent(self, ids):
        vid = str((ids or [""])[0] or "").strip()
        if not re.fullmatch(r"[1-9][0-9]*", vid):
            return {"list": []}
        cached = _cache_get("detail|%s" % vid)
        if cached:
            return {"list": [cached]}
        try:
            html = _get("/voddetail/%s.html" % vid).text
        except Exception:
            old = _cache_get("detail|%s" % vid, stale=True)
            if old:
                return {"list": [old]}
            raise

        title = ""
        m = re.search(r"<title>([^<]*)</title>", html)
        if m:
            title = html_lib.unescape(m.group(1).split("详情介绍")[0]).strip()
        pic = ""
        m = re.search(r'class="detail-poster"\s*>\s*<img[^>]+src="([^"]+)"', html)
        if m:
            pic = urljoin(BASE + "/", html_lib.unescape(m.group(1)))
        info = ""
        meta = re.findall(r'class="detail-meta"[^>]*>(.*?)</div>', html, re.S)
        info = "\n".join(_strip(block) for block in meta)
        def field(label):
            match = re.search(
                re.escape(label) + r"\s*[：:]\s*(.*?)(?=(?:分类|地区|年份|语言|导演|主演)\s*[：:]|\n|$)",
                info)
            return match.group(1).strip() if match else ""
        year = field("年份")
        area = field("地区")
        actor = field("主演")
        content = ""
        m = re.search(r'class="detail-desc"[^>]*>(.*?)</div>', html, re.S)
        if m:
            content = _strip(m.group(1)).replace("剧情简介", "", 1).strip()

        flags, groups = [], []
        for sid, label in re.findall(
                r'data-target="playlist-(\d+)">([^<]+)</span>', html):
            body = re.search(
                r'<div class="source-pane" id="playlist-%s">(.*?)</div></div>'
                % re.escape(sid), html, re.S)
            if not body:
                continue
            eps = re.findall(
                r'href="/vodplay/%s-%s-(\d+)\.html"[^>]*title="([^"]*)"'
                % (re.escape(vid), re.escape(sid)), body.group(1))
            if not eps:
                continue
            name = str(label).strip() or ("线路" + sid)
            # 站上叫「备用线路」，显示成更短的「备用」
            if name.startswith("备用"):
                name = "备用"
            flags.append(html_lib.unescape(name))
            groups.append("#".join(
                "%s$%s" % (html_lib.unescape(name).strip().replace("#", " ").replace("$", " ")
                           or ("第%s集" % nid),
                           _mk_pid(vid, sid, nid))
                for nid, name in eps))
        if not flags:
            raise ValueError("片库详情没有可用的播放线路")

        vod = {
            "vod_id": vid,
            "vod_name": title,
            "vod_pic": pic,
            "vod_year": year,
            "vod_area": area,
            "vod_actor": actor,
            "vod_director": field("导演"),
            "vod_content": content,
            "vod_play_from": "$$$".join(flags),
            "vod_play_url": "$$$".join(groups),
        }
        _cache_put("detail|%s" % vid, vod, _CACHE_TTL["detail"])
        return {"list": [vod]}

    # ---------------------------------------------------------- 播放
    def playerContent(self, flag, pid, vipFlags):
        info = _parse_pid(pid)
        if not info:
            return {"parse": 1, "url": ""}
        vid, sid, nid = info
        key = "play|%s|%s|%s" % (vid, sid, nid)
        cached = _cache_get(key)
        if cached:
            return dict(cached)
        html = _get("/vodplay/%s-%s-%s.html" % (vid, sid, nid),
                    referer=BASE + "/voddetail/%s.html" % vid,
                    timeout=12.0).text
        m = re.search(r"\bplayer_[a-zA-Z0-9_]+\s*=\s*(?=\{)", html)
        if not m:
            raise ValueError("片库播放页没有返回播放数据")
        try:
            data, _ = json.JSONDecoder().raw_decode(html[m.end():])
        except (TypeError, ValueError) as exc:
            raise ValueError("片库播放数据格式不正确") from exc
        url = str(data.get("url") or "")
        encrypt = str(data.get("encrypt") or "0")
        if encrypt == "2":
            try:
                url = base64.b64decode(url, validate=True).decode("utf-8")
            except (ValueError, UnicodeError) as exc:
                raise ValueError("片库播放地址编码不正确") from exc
        if encrypt in ("1", "2"):
            url = unquote(url)
        parsed = urlsplit(url)
        if parsed.scheme not in ("https", "http") or not parsed.hostname:
            raise ValueError("片库没有返回有效的播放地址")
        header = {"User-Agent": UA, "Referer": BASE + "/"}
        # 直链（备用线路 wsym3u8 等）：直接播，带 Referer
        if re.search(r"\.(m3u8|mp4|mkv|webm|flv|ts|mov|m4v)$", parsed.path, re.I):
            res = {"parse": 0, "jx": 0, "header": header, "url": url}
        else:
            # 平台网页地址（腾讯/奇异/优酷/B站）：交给壳的解析
            res = {"parse": 1, "jx": 1, "url": url, "header": header}
        return dict(_cache_put(key, res, _CACHE_TTL["play"]))

    def localProxy(self, params):
        return [404, "text/plain", ""]

    def destroy(self):
        return None


# 部分内核按小写 spider 取类
spider = Spider
