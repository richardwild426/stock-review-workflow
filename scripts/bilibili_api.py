#!/usr/bin/env python3
"""Bilibili API wrapper with WBI signature support.

Fetches UP creator video submission lists via
https://api.bilibili.com/x/space/wbi/arc/search

WBI signature logic follows bilibili-API-collect specification.
Keys rotate daily; this module caches and refreshes automatically.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from functools import reduce
from pathlib import Path
from urllib.parse import urlencode, quote

import requests

# WBI mixin key encoding table (fixed, 64 elements)
MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
VIDEO_INFO_URL = "https://api.bilibili.com/x/web-interface/view"
WBI_ARC_SEARCH_URL = "https://api.bilibili.com/x/space/wbi/arc/search"

# B站 2026-12 起概率性风控：code=-352「风控校验失败」/ -412（请求被拦截）
# 实测同进程内紧接着重试通常能过，故仅对这两个码做指数退避重试，其余照旧抛出
RETRYABLE_API_CODES = {-352, -412}
DEFAULT_RETRY_BACKOFF = [5, 10, 20]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com",
    "Origin": "https://www.bilibili.com",
}


def _generate_buvid() -> str:
    """Generate a random buvid3-like string."""
    import uuid
    h = uuid.uuid4().hex
    return f"XY_{h[:33].upper()}"


def _get_mixin_key(orig: str) -> str:
    """Shuffle and truncate the raw wbi key to get mixin_key (32 chars)."""
    return reduce(lambda s, i: s + orig[i], MIXIN_KEY_ENC_TAB, "")[:32]


def _enc_wbi(params: dict, img_key: str, sub_key: str) -> dict:
    """Sign request params with WBI algorithm."""
    mixin_key = _get_mixin_key(img_key + sub_key)
    wts = int(time.time())
    params["wts"] = wts
    # Sort by key, URL-encode
    params = dict(sorted(params.items()))
    query = urlencode(params, quote_via=quote, safe="")
    # MD5(query + mixin_key)
    w_rid = hashlib.md5((query + mixin_key).encode()).hexdigest()
    params["w_rid"] = w_rid
    return params


class BiliAPI:
    """Bilibili API client with automatic WBI key management."""

    def __init__(self, cache_dir: Path | None = None,
                 cookies_file: Path | str | None = None,
                 retry_backoff: list[int] | None = None):
        import http.cookiejar

        self.session = requests.Session()
        self.session.headers.update(HEADERS)

        # -352/-412 风控重试的退避间隔（秒），如 [5, 10, 20] 表示最多 3 次重试
        self.retry_backoff = list(retry_backoff) if retry_backoff else list(DEFAULT_RETRY_BACKOFF)

        # Load cookies from file if provided (Mozilla/Netscape format)
        if cookies_file:
            cf = Path(cookies_file)
            if cf.exists():
                cj = http.cookiejar.MozillaCookieJar(str(cf))
                cj.load(ignore_discard=True, ignore_expires=True)
                self.session.cookies.update(cj)
                print(f"[INFO] 已从 {cf.name} 加载 {len(cj)} 个 Cookie",
                      file=sys.stderr)
            else:
                print(f"[WARN] Cookie 文件不存在: {cf}", file=sys.stderr)

        # Fallback: generate basic anti-crawl cookies
        if not self.session.cookies.get("buvid3", domain=".bilibili.com"):
            buvid = _generate_buvid()
            self.session.cookies.set("buvid3", buvid, domain=".bilibili.com")
            self.session.cookies.set("buvid4", buvid, domain=".bilibili.com")
            self.session.cookies.set("b_nut", str(int(time.time())),
                                     domain=".bilibili.com")

        self._img_key: str | None = None
        self._sub_key: str | None = None
        self._key_fetched_at: float = 0
        self._cache_dir = cache_dir
        self._load_cached_keys()

    def _load_cached_keys(self):
        """Load cached WBI keys from disk if available and fresh."""
        if not self._cache_dir:
            return
        cache_file = self._cache_dir / "wbi_keys.json"
        if cache_file.exists():
            try:
                data = json.loads(cache_file.read_text())
                # Keys rotate daily; use if fetched within last 12 hours
                if time.time() - data.get("fetched_at", 0) < 43200:
                    self._img_key = data.get("img_key")
                    self._sub_key = data.get("sub_key")
                    self._key_fetched_at = data.get("fetched_at", 0)
            except (json.JSONDecodeError, KeyError):
                pass

    def _save_cached_keys(self):
        """Persist WBI keys to disk."""
        if not self._cache_dir:
            return
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = self._cache_dir / "wbi_keys.json"
        cache_file.write_text(json.dumps({
            "img_key": self._img_key,
            "sub_key": self._sub_key,
            "fetched_at": self._key_fetched_at,
        }))

    def _refresh_wbi_keys(self):
        """Fetch fresh WBI keys from nav endpoint.

        Works both logged-in and anonymous. Even when isLogin=False,
        the nav response still contains wbi_img keys.
        """
        resp = self.session.get(NAV_URL, timeout=10)
        resp.raise_for_status()
        data = resp.json()

        # nav returns wbi_img even when not logged in
        wbi_img = data.get("data", {}).get("wbi_img", {})
        img_url = wbi_img.get("img_url", "")
        sub_url = wbi_img.get("sub_url", "")

        if img_url and sub_url:
            self._img_key = Path(img_url).stem
            self._sub_key = Path(sub_url).stem
            self._key_fetched_at = time.time()
            self._save_cached_keys()
            return

        raise RuntimeError(f"Failed to fetch WBI keys from nav: {data}")

    def _ensure_keys(self):
        """Ensure WBI keys are available and fresh."""
        if not self._img_key or not self._sub_key:
            self._refresh_wbi_keys()
            return
        # Refresh if older than 20 hours (safety margin before daily rotation)
        if time.time() - self._key_fetched_at > 72000:
            self._refresh_wbi_keys()

    def get_user_archives(self, uid: int, pn: int = 1, ps: int = 30,
                          order: str = "pubdate") -> list[dict]:
        """Fetch a UP creator's video submissions.

        Args:
            uid: UP主 UID (mid)
            pn: Page number (1-based)
            ps: Items per page (max 30)
            order: Sort order ("pubdate" for newest first, "click" for views)

        Returns:
            List of video info dicts with keys: bvid, title, pubdate,
            duration, owner_mid, owner_name, page_url, desc
        """
        self._ensure_keys()

        params = {
            "mid": uid,
            "pn": pn,
            "ps": ps,
            "order": order,
            # B站 2026-12 起：不带 web_location 的 wbi/arc/search 会被风控
            # 直接返回 code=-352「风控校验失败」
            "web_location": 1550101,
        }

        # -352/-412 风控为概率性拦截，同进程内紧接着重试通常可过
        last_code = None
        last_message = None
        for attempt in range(len(self.retry_backoff) + 1):
            signed = _enc_wbi(dict(params), self._img_key, self._sub_key)
            resp = self.session.get(WBI_ARC_SEARCH_URL, params=signed, timeout=15)
            resp.raise_for_status()
            data = resp.json()

            code = data.get("code")
            if code == 0:
                break

            last_code = code
            last_message = data.get("message")

            if code not in RETRYABLE_API_CODES:
                raise RuntimeError(
                    f"API error for uid={uid}: code={code}, "
                    f"message={last_message}"
                )

            if attempt < len(self.retry_backoff):
                wait = self.retry_backoff[attempt]
                print(f"[WARN] 投稿列表 -352 风控，第 {attempt + 1} 次重试（等 {wait}s）"
                      f" [uid={uid} code={code} message={last_message}]",
                      file=sys.stderr)
                time.sleep(wait)
        else:
            raise RuntimeError(
                f"API error for uid={uid}: code={last_code}, "
                f"message={last_message}（重试 {len(self.retry_backoff)} 次 "
                f"仍失败，建议稍后补跑该 UP 主）"
            )

        vlist = data.get("data", {}).get("list", {}).get("vlist", [])
        results = []
        for v in vlist:
            # Parse duration from length string (e.g., "14:30" → 870 seconds)
            length_str = v.get("length", "0:00")
            parts = length_str.split(":")
            if len(parts) == 3:
                duration = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
            elif len(parts) == 2:
                duration = int(parts[0]) * 60 + int(parts[1])
            else:
                duration = int(parts[0])

            results.append({
                "bvid": v["bvid"],
                "title": v["title"],
                "pubdate": v.get("created", v.get("pubdate", 0)),
                "duration": duration,
                "owner_mid": v.get("mid", uid),
                "owner_name": v.get("author", ""),
                "page_url": f"https://www.bilibili.com/video/{v['bvid']}",
                "desc": v.get("description", ""),
                "is_charging": v.get("is_charging_arc", 0) == 1,
                "elec_badge": v.get("elec_arc_badge", ""),
            })
        return results

    def get_all_recent_archives(self, uid: int, max_pages: int = 3,
                                lookback_days: int = 7) -> list[dict]:
        """Fetch all recent submissions within lookback window.

        Fetches up to max_pages, stops early if videos are older than
        lookback_days.
        """
        import datetime
        cutoff = time.time() - lookback_days * 86400
        all_videos = []

        for page in range(1, max_pages + 1):
            videos = self.get_user_archives(uid, pn=page, ps=30)
            if not videos:
                break

            for v in videos:
                if v["pubdate"] >= cutoff:
                    all_videos.append(v)
                else:
                    # Videos are sorted by pubdate desc; older ones follow
                    return all_videos

        return all_videos


def get_video_info(bvid: str) -> dict | None:
    """Fetch video metadata by BVid.

    Returns dict with keys: bvid, title, owner, pubdate, page_url.
    """
    try:
        resp = requests.get(VIDEO_INFO_URL, params={"bvid": bvid},
                           headers=HEADERS, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") != 0:
            print(f"[ERROR] 获取视频信息失败: {data.get('message')}", file=sys.stderr)
            return None
        v = data["data"]
        return {
            "bvid": v["bvid"],
            "title": v.get("title", ""),
            "owner": {
                "name": v.get("owner", {}).get("name", ""),
                "mid": v.get("owner", {}).get("mid", ""),
            },
            "pubdate": v.get("pubdate", 0),
            "desc": v.get("desc", ""),
            "page_url": f"https://www.bilibili.com/video/{v['bvid']}",
        }
    except Exception as e:
        print(f"[ERROR] 获取视频信息异常: {e}", file=sys.stderr)
        return None
