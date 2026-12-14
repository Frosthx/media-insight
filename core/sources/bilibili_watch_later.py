"""Read and remove items from the logged-in user's Bilibili Watch Later (稍后再看) list."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Optional

from .bilibili_enricher import (
    DEFAULT_USER_AGENT,
    _build_cookie_header,
    _fetch_json_with_412_retry,
    _load_netscape_cookies,
    _safe_int,
)
from .bilibili_fetcher import BVID_RE, FetchError, format_duration

WATCH_LATER_API_URL = "https://api.bilibili.com/x/v2/history/toview/web"
WATCH_LATER_DEL_URL = "https://api.bilibili.com/x/v2/history/toview/del"
WATCH_LATER_CACHE_TTL = 60.0
WATCH_LATER_STALE_TTL = 1800.0

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, Any] = {
    "cookies_key": "",
    "fetched_at": 0.0,
    "items": [],
    "refreshing": False,
}


def _cookies_cache_key(cookies_file: Optional[str]) -> str:
    if not cookies_file:
        return ""
    p = Path(cookies_file).expanduser()
    try:
        st = p.stat()
        return f"{p}:{int(st.st_mtime)}:{st.st_size}"
    except OSError:
        return str(p)


def invalidate_watch_later_cache() -> None:
    with _CACHE_LOCK:
        _CACHE["fetched_at"] = 0.0
        _CACHE["items"] = []
        _CACHE["cookies_key"] = ""
        _CACHE["refreshing"] = False


def has_warm_watch_later_cache(cookies_file: Optional[str]) -> bool:
    cache_key = _cookies_cache_key(cookies_file)
    now = time.monotonic()
    with _CACHE_LOCK:
        return bool(
            _CACHE["cookies_key"] == cache_key
            and _CACHE["fetched_at"] > 0
            and (now - float(_CACHE["fetched_at"])) < WATCH_LATER_STALE_TTL
        )


def _require_logged_in_cookies(cookies_file: Optional[str]) -> dict[str, str]:
    cookies = _load_netscape_cookies(cookies_file)
    if not cookies.get("SESSDATA"):
        raise FetchError("请先点击右上角扫码登录 B 站账号后再操作「稍后再看」。")
    return cookies


def _normalize_cover_url(raw_url: Any) -> str:
    url = str(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("http://"):
        url = "https://" + url[len("http://") :]
    if not url.startswith("https://"):
        return ""
    if "hdslb.com/" in url and "@" not in url:
        url = f"{url}@240w_150h_1c.webp"
    return url


def _fetch_watch_later_from_bilibili(
    cookies_file: Optional[str],
    cache_key: str,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    cookie_header = _build_cookie_header(cookies_file, timeout=min(timeout, 8.0))
    payload = _fetch_json_with_412_retry(
        WATCH_LATER_API_URL,
        cookie_header=cookie_header,
        cookies_file=cookies_file,
        timeout=timeout,
        referer="https://www.bilibili.com/watchlater/#/list",
    )
    code = payload.get("code")
    if code == -101:
        raise FetchError("B 站登录状态已过期，请点击右上角重新扫码登录。")
    if code != 0:
        raise FetchError(f"获取 B 站稍后再看失败: {payload.get('message') or code}")

    raw_list = (payload.get("data") or {}).get("list") or []
    items: list[dict[str, Any]] = []
    for raw in raw_list:
        if not isinstance(raw, dict):
            continue
        bvid = str(raw.get("bvid") or "").strip()
        aid = _safe_int(raw.get("aid"))
        if not bvid or not BVID_RE.fullmatch(bvid):
            continue
        dur = _safe_int(raw.get("duration"))
        progress = _safe_int(raw.get("progress"))
        owner = raw.get("owner") or {}
        author = str(owner.get("name") or "").strip()
        idx = len(items) + 1
        items.append(
            {
                "aid": aid,
                "bvid": bvid,
                "part": 1,
                "index": idx,
                "badge": f"#{idx}",
                "title": str(raw.get("title") or bvid).strip(),
                "author": author,
                "cover": _normalize_cover_url(raw.get("pic")),
                "duration_seconds": dur,
                "duration_str": format_duration(dur) if dur is not None else "",
                "url": f"https://www.bilibili.com/video/{bvid}",
                "viewed": progress == -1,
                "progress": progress or 0,
                "add_at": _safe_int(raw.get("add_at")) or 0,
                "videos": _safe_int(raw.get("videos")) or 1,
                "is_current": False,
            }
        )

    with _CACHE_LOCK:
        _CACHE["cookies_key"] = cache_key
        _CACHE["fetched_at"] = time.monotonic()
        _CACHE["items"] = [dict(it) for it in items]

    return items


def _trigger_background_refresh(cookies_file: Optional[str], cache_key: str, timeout: float = 12.0) -> None:
    with _CACHE_LOCK:
        if _CACHE["refreshing"]:
            return
        _CACHE["refreshing"] = True

    def _run() -> None:
        try:
            _fetch_watch_later_from_bilibili(cookies_file, cache_key, timeout=timeout)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _CACHE_LOCK:
                _CACHE["refreshing"] = False

    threading.Thread(target=_run, name="wl-revalidate", daemon=True).start()


def fetch_watch_later_items(
    cookies_file: Optional[str],
    force_refresh: bool = False,
    allow_stale: bool = True,
    timeout: float = 12.0,
) -> list[dict[str, Any]]:
    """Fetch the user's Bilibili Watch Later list with stale-while-revalidate caching."""
    _require_logged_in_cookies(cookies_file)
    cache_key = _cookies_cache_key(cookies_file)
    now = time.monotonic()

    if not force_refresh:
        with _CACHE_LOCK:
            if _CACHE["cookies_key"] == cache_key and _CACHE["fetched_at"] > 0:
                age = now - float(_CACHE["fetched_at"])
                if age < WATCH_LATER_CACHE_TTL:
                    return [dict(it) for it in _CACHE["items"]]
                if allow_stale and age < WATCH_LATER_STALE_TTL:
                    cached_copy = [dict(it) for it in _CACHE["items"]]
                    should_revalidate = not _CACHE["refreshing"]
                else:
                    cached_copy = None
                    should_revalidate = False
            else:
                cached_copy = None
                should_revalidate = False

        if cached_copy is not None:
            if should_revalidate:
                _trigger_background_refresh(cookies_file, cache_key, timeout=timeout)
            return cached_copy

    return _fetch_watch_later_from_bilibili(cookies_file, cache_key, timeout=timeout)


def _resolve_aid_for_bvid(
    bvid: str,
    cookies_file: Optional[str],
    cookie_header: str,
    timeout: float = 10.0,
) -> Optional[int]:
    with _CACHE_LOCK:
        for it in _CACHE["items"]:
            if it.get("bvid") == bvid and it.get("aid"):
                return int(it["aid"])

    payload = _fetch_json_with_412_retry(
        f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(bvid)}",
        cookie_header=cookie_header,
        cookies_file=cookies_file,
        timeout=timeout,
        referer=f"https://www.bilibili.com/video/{bvid}",
    )
    if payload.get("code") == 0:
        return _safe_int((payload.get("data") or {}).get("aid"))
    return None


def _post_form_with_412_retry(
    url: str,
    form_data: dict[str, str],
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")

    def _do_post(hdr_cookie: str) -> dict[str, Any]:
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": "https://www.bilibili.com/watchlater/#/list",
            "Origin": "https://www.bilibili.com",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "application/json, text/plain, */*",
            "Cookie": hdr_cookie,
        }
        req = urllib.request.Request(url, data=encoded, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw)

    try:
        return _do_post(cookie_header)
    except urllib.error.HTTPError as exc:
        if exc.code != 412:
            raise
        time.sleep(0.5)
        refreshed = _build_cookie_header(cookies_file, timeout=min(timeout, 8.0), force_refresh_buvid=True)
        return _do_post(refreshed)


def remove_from_watch_later(
    targets: list[dict[str, Any]],
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Remove one or more videos (by aid or bvid) from Bilibili Watch Later."""
    cookies = _require_logged_in_cookies(cookies_file)
    csrf = (cookies.get("bili_jct") or "").strip()
    if not csrf:
        raise FetchError("当前 B 站凭证缺少 CSRF 令牌 (bili_jct)，请重新扫码登录。")

    cookie_header = _build_cookie_header(cookies_file, timeout=min(timeout, 8.0))
    removed: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    removed_aids: set[int] = set()
    removed_bvids: set[str] = set()

    for idx, target in enumerate(targets):
        bvid = str(target.get("bvid") or "").strip()
        aid = _safe_int(target.get("aid"))
        if aid is None and bvid:
            if not BVID_RE.fullmatch(bvid):
                failed.append({"bvid": bvid, "aid": None, "error": "无效的 BV 号"})
                continue
            try:
                aid = _resolve_aid_for_bvid(bvid, cookies_file, cookie_header, timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                failed.append({"bvid": bvid, "aid": None, "error": f"解析 AV 号失败: {exc}"})
                continue

        if aid is None or aid <= 0:
            failed.append({"bvid": bvid, "aid": aid, "error": "缺少有效的视频 aid/bvid"})
            continue

        if idx > 0:
            time.sleep(0.06)

        try:
            payload = _post_form_with_412_retry(
                WATCH_LATER_DEL_URL,
                form_data={"aid": str(aid), "csrf": csrf},
                cookie_header=cookie_header,
                cookies_file=cookies_file,
                timeout=timeout,
            )
            code = payload.get("code")
            if code == 0:
                removed.append({"bvid": bvid, "aid": aid})
                removed_aids.add(aid)
                if bvid:
                    removed_bvids.add(bvid)
            elif code == -101:
                failed.append({"bvid": bvid, "aid": aid, "error": "B 站登录已过期，请重新扫码"})
                break
            else:
                failed.append(
                    {
                        "bvid": bvid,
                        "aid": aid,
                        "error": str(payload.get("message") or f"code={code}"),
                    }
                )
        except Exception as exc:  # noqa: BLE001
            failed.append({"bvid": bvid, "aid": aid, "error": str(exc)})

    remaining_count: Optional[int] = None
    if removed_aids or removed_bvids:
        with _CACHE_LOCK:
            if _CACHE["items"]:
                new_items = [
                    it
                    for it in _CACHE["items"]
                    if it.get("aid") not in removed_aids and it.get("bvid") not in removed_bvids
                ]
                for i, it in enumerate(new_items, start=1):
                    it["index"] = i
                    it["badge"] = f"#{i}"
                _CACHE["items"] = new_items
                remaining_count = len(new_items)

    return {
        "removed": removed,
        "failed": failed,
        "remaining_count": remaining_count,
    }
