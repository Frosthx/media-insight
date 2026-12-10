"""Bilibili rich context enricher (video stats, creator profile, recent works, top comments).

Uses Bilibili's public web APIs with anonymous buvid3/buvid4 fingerprint cookies
(and optional Netscape cookies.txt when provided), avoiding macOS Keychain prompts
and gracefully degrading if any individual endpoint is rate-limited or unavailable.
"""

from __future__ import annotations

import http.client
import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

_ENRICH_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    OSError,
    TimeoutError,
    ValueError,
    RuntimeError,
)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

URL_RE = re.compile(r"https?://[^\s<>\"'\]）】，。；！？]+")

_SPI_LOCK = threading.Lock()
_SPI_CACHE: dict[str, Any] = {"cookie": "", "fetched_at": 0.0}
_SPI_TTL_SECONDS = 3600.0


def _ts_to_iso(ts: Any) -> str:
    try:
        val = int(ts)
        if val <= 0:
            return ""
        return datetime.fromtimestamp(val, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return ""


def _safe_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _safe_ratio(numerator: Optional[int], denominator: Optional[int]) -> Optional[float]:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _classify_link(url: str) -> str:
    lower = url.lower()
    if "b23.tv/cm-" in lower or "mall.bilibili.com" in lower or "jd.com" in lower or "taobao.com" in lower or "tb.cn" in lower:
        return "commercial_or_affiliate"
    if "github.com" in lower or "gitee.com" in lower or "huggingface.co" in lower:
        return "code_or_project"
    if "bilibili.com" in lower or "b23.tv" in lower:
        return "bilibili"
    return "external"


def _extract_links(*texts: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    results: list[dict[str, str]] = []
    for text in texts:
        if not text:
            continue
        for match in URL_RE.findall(text):
            url = match.rstrip(".,;:!?）)】]>")
            if not url or url in seen:
                continue
            seen.add(url)
            results.append({"url": url, "kind": _classify_link(url)})
    return results


def _load_netscape_cookies(cookies_file: Optional[str]) -> dict[str, str]:
    if not cookies_file:
        return {}
    path = Path(cookies_file).expanduser()
    if not path.is_file():
        return {}
    jar = http.cookiejar.MozillaCookieJar()
    try:
        jar.load(str(path), ignore_discard=True, ignore_expires=True)
    except Exception:  # noqa: BLE001
        return {}
    cookies: dict[str, str] = {}
    for c in jar:
        if "bilibili.com" in (c.domain or ""):
            cookies[c.name] = c.value
    return cookies


def _fetch_json(
    url: str,
    cookie_header: str = "",
    timeout: float = 10.0,
    referer: str = "https://www.bilibili.com/",
) -> dict[str, Any]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": referer,
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    return json.loads(raw)


def _get_buvid_cookies(timeout: float = 8.0, force_refresh: bool = False) -> dict[str, str]:
    now = time.monotonic()
    if not force_refresh:
        with _SPI_LOCK:
            cached = _SPI_CACHE.get("cookie")
            if cached and (now - float(_SPI_CACHE.get("fetched_at") or 0.0)) < _SPI_TTL_SECONDS:
                return dict(cached)

    try:
        payload = _fetch_json("https://api.bilibili.com/x/frontend/finger/spi", timeout=timeout)
        data = payload.get("data") or {}
        b3 = str(data.get("b_3") or "").strip()
        b4 = str(data.get("b_4") or "").strip()
        result: dict[str, str] = {}
        if b3:
            result["buvid3"] = b3
        if b4:
            result["buvid4"] = b4
        if result:
            with _SPI_LOCK:
                _SPI_CACHE["cookie"] = dict(result)
                _SPI_CACHE["fetched_at"] = now
        return result
    except Exception:  # noqa: BLE001
        return {}


def _build_cookie_header(
    cookies_file: Optional[str],
    timeout: float = 8.0,
    force_refresh_buvid: bool = False,
) -> str:
    file_cookies = _load_netscape_cookies(cookies_file)
    merged: dict[str, str] = dict(file_cookies)
    # On 412 retry (force_refresh_buvid=True), refresh buvid3/buvid4 even for logged-in cookies
    if force_refresh_buvid or "buvid3" not in merged:
        fresh_buvid = _get_buvid_cookies(timeout=timeout, force_refresh=force_refresh_buvid)
        merged.update(fresh_buvid)
    return "; ".join(f"{k}={v}" for k, v in merged.items() if k and v)


def _fetch_json_with_412_retry(
    url: str,
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
    referer: str = "https://www.bilibili.com/",
) -> dict[str, Any]:
    try:
        return _fetch_json(url, cookie_header=cookie_header, timeout=timeout, referer=referer)
    except urllib.error.HTTPError as exc:
        if exc.code != 412:
            raise
        time.sleep(0.6)
        refreshed_cookie = _build_cookie_header(
            cookies_file, timeout=min(timeout, 8.0), force_refresh_buvid=True
        )
        return _fetch_json(url, cookie_header=refreshed_cookie, timeout=timeout, referer=referer)


def _format_comment(reply: dict[str, Any], up_mid: Optional[int]) -> Optional[dict[str, Any]]:
    if not isinstance(reply, dict):
        return None
    content_obj = reply.get("content") or {}
    text = str(content_obj.get("message") or "").strip()
    if not text:
        return None
    member = reply.get("member") or {}
    mid = _safe_int(member.get("mid"))
    return {
        "rpid": _safe_int(reply.get("rpid")),
        "author": str(member.get("uname") or "").strip(),
        "mid": str(mid) if mid is not None else "",
        "is_up": bool(up_mid is not None and mid == up_mid),
        "likes": _safe_int(reply.get("like")) or 0,
        "replies_count": _safe_int(reply.get("rcount")) or 0,
        "created_at": _ts_to_iso(reply.get("ctime")),
        "content": text,
        "links": _extract_links(text),
    }


def _fetch_recent_works(
    mid: int,
    current_bvid: str,
    cookie_header: str,
    cookies_file: Optional[str] = None,
    limit: int = 8,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    primary_exc: Optional[Exception] = None
    try:
        url = f"https://api.bilibili.com/x/series/recArchivesByKeywords?mid={mid}&keywords=&ps={max(1, limit)}"
        payload = _fetch_json_with_412_retry(
            url,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer=f"https://space.bilibili.com/{mid}/video",
        )
        if payload.get("code") != 0:
            raise RuntimeError(f"recArchivesByKeywords code={payload.get('code')} msg={payload.get('message')}")
        archives = (payload.get("data") or {}).get("archives") or []
        works: list[dict[str, Any]] = []
        for item in archives[:limit]:
            if not isinstance(item, dict):
                continue
            item_bvid = str(item.get("bvid") or "").strip()
            works.append(
                {
                    "bvid": item_bvid,
                    "title": str(item.get("title") or "").strip(),
                    "published_at": _ts_to_iso(item.get("pubdate")),
                    "duration_seconds": _safe_int(item.get("duration")),
                    "views": _safe_int((item.get("stat") or {}).get("view")),
                    "is_current": bool(item_bvid and item_bvid == current_bvid),
                }
            )
        if works:
            return works
    except Exception as exc:  # noqa: BLE001
        primary_exc = exc

    # Fallback: UP主合集与列表接口（抗 412 限流）
    fallback_url = (
        f"https://api.bilibili.com/x/polymer/web-space/home/seasons_series"
        f"?mid={mid}&page_num=1&page_size=5"
    )
    payload = _fetch_json_with_412_retry(
        fallback_url,
        cookie_header=cookie_header,
        cookies_file=cookies_file,
        timeout=timeout,
        referer=f"https://space.bilibili.com/{mid}/channel/collectiondetail",
    )
    if payload.get("code") != 0:
        if primary_exc:
            raise primary_exc
        raise RuntimeError(f"seasons_series code={payload.get('code')} msg={payload.get('message')}")

    items_lists = (payload.get("data") or {}).get("items_lists") or {}
    seen_bvids: set[str] = set()
    works = []
    for key in ("seasons_list", "series_list"):
        for group in items_lists.get(key) or []:
            series_name = str(((group.get("meta") or {}).get("name")) or "").strip()
            for item in group.get("archives") or []:
                if not isinstance(item, dict):
                    continue
                item_bvid = str(item.get("bvid") or "").strip()
                if item_bvid and item_bvid in seen_bvids:
                    continue
                if item_bvid:
                    seen_bvids.add(item_bvid)
                works.append(
                    {
                        "bvid": item_bvid,
                        "title": str(item.get("title") or "").strip(),
                        "published_at": _ts_to_iso(item.get("pubdate")),
                        "duration_seconds": _safe_int(item.get("duration")),
                        "views": _safe_int((item.get("stat") or {}).get("view")),
                        "series": series_name,
                        "is_current": bool(item_bvid and item_bvid == current_bvid),
                    }
                )
                if len(works) >= limit:
                    return works
    if works:
        return works
    if primary_exc:
        raise primary_exc
    return []


def _fetch_comments(
    aid: int,
    up_mid: Optional[int],
    cookie_header: str,
    cookies_file: Optional[str] = None,
    bvid: str = "",
    limit: int = 8,
    timeout: float = 10.0,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    url = f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={aid}&mode=3&ps={max(1, limit)}"
    referer = f"https://www.bilibili.com/video/{bvid}" if bvid else "https://www.bilibili.com/"
    payload = _fetch_json_with_412_retry(
        url,
        cookie_header=cookie_header,
        cookies_file=cookies_file,
        timeout=timeout,
        referer=referer,
    )
    if payload.get("code") != 0:
        raise RuntimeError(f"reply/main code={payload.get('code')} msg={payload.get('message')}")

    data = payload.get("data") or {}
    pinned: list[dict[str, Any]] = []
    seen_rpids: set[int] = set()

    raw_pinned_candidates: list[dict[str, Any]] = []
    top_obj = data.get("top") or {}
    if isinstance(top_obj, dict) and isinstance(top_obj.get("upper"), dict):
        raw_pinned_candidates.append(top_obj["upper"])
    for tr in data.get("top_replies") or []:
        if isinstance(tr, dict):
            raw_pinned_candidates.append(tr)

    for raw in raw_pinned_candidates:
        formatted = _format_comment(raw, up_mid)
        if not formatted:
            continue
        rpid = formatted.get("rpid")
        if rpid is not None and rpid in seen_rpids:
            continue
        if rpid is not None:
            seen_rpids.add(rpid)
        pinned.append(formatted)

    hot_comments: list[dict[str, Any]] = []
    for raw in data.get("replies") or []:
        formatted = _format_comment(raw, up_mid)
        if not formatted:
            continue
        rpid = formatted.get("rpid")
        if rpid is not None and rpid in seen_rpids:
            continue
        if rpid is not None:
            seen_rpids.add(rpid)
        hot_comments.append(formatted)
        if len(hot_comments) >= limit:
            break

    return pinned, hot_comments


def enrich_bilibili_context(
    bvid: str,
    metadata: dict[str, Any],
    cookies_file: Optional[str] = None,
    recent_limit: int = 8,
    comments_limit: int = 8,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Build a normalized, high-signal context bundle for a Bilibili video.

    Always returns a valid dict even when upstream APIs partially fail;
    degradations are recorded under ``enrichment.warnings``.
    """
    warnings: list[str] = []
    sources_ok: list[str] = []

    cookie_header = _build_cookie_header(cookies_file, timeout=min(timeout, 8.0))

    # Base fields derived from yt-dlp metadata (fallback if API fails)
    title = str(metadata.get("title") or bvid).strip()
    description = str(metadata.get("description") or "").strip()
    base_url = str(metadata.get("base_url") or metadata.get("webpage_url") or f"https://www.bilibili.com/video/{bvid}")
    duration_seconds = _safe_int(metadata.get("duration_seconds"))
    part = _safe_int(metadata.get("part")) or 1
    upload_date = str(metadata.get("upload_date") or "").strip()
    published_at = ""
    if len(upload_date) == 8 and upload_date.isdigit():
        published_at = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"

    tags: list[str] = [str(t).strip() for t in (metadata.get("tags") or []) if str(t).strip()]
    category = str((metadata.get("categories") or [""])[0]).strip()
    dynamic_text = ""
    series_title = ""
    series_episode_count: Optional[int] = None
    pages: list[dict[str, Any]] = []
    staff: list[dict[str, Any]] = []
    aid: Optional[int] = None

    views = _safe_int(metadata.get("view_count"))
    likes = _safe_int(metadata.get("like_count"))
    coins: Optional[int] = None
    favorites: Optional[int] = None
    shares: Optional[int] = None
    danmaku: Optional[int] = None
    comments_count = _safe_int(metadata.get("comment_count"))

    creator_mid = _safe_int(metadata.get("uploader_id"))
    creator_name = str(metadata.get("author") or "未知 UP 主").strip()
    creator_bio = ""
    creator_verified = ""
    creator_followers: Optional[int] = None
    creator_total_works: Optional[int] = None
    creator_total_likes: Optional[int] = None
    creator_level: Optional[int] = None

    # 1. Bilibili view/detail (video stats + tags + series + UP card)
    try:
        detail_url = f"https://api.bilibili.com/x/web-interface/view/detail?bvid={bvid}"
        detail_payload = _fetch_json_with_412_retry(
            detail_url,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer=f"https://www.bilibili.com/video/{bvid}",
        )
        if detail_payload.get("code") != 0:
            raise RuntimeError(
                f"view/detail code={detail_payload.get('code')} msg={detail_payload.get('message')}"
            )

        data = detail_payload.get("data") or {}
        view = data.get("View") or {}
        card_wrap = data.get("Card") or {}
        card = card_wrap.get("card") or {}
        api_tags = data.get("Tags") or []

        aid = _safe_int(view.get("aid"))
        if view.get("title"):
            title = str(view["title"]).strip()
        if view.get("desc"):
            description = str(view["desc"]).strip()
        dynamic_text = str(view.get("dynamic") or "").strip()
        pub_iso = _ts_to_iso(view.get("pubdate"))
        if pub_iso:
            published_at = pub_iso
        if view.get("duration"):
            duration_seconds = _safe_int(view.get("duration")) or duration_seconds

        api_category = str(view.get("tname_v2") or view.get("tname") or "").strip()
        if api_category:
            category = api_category

        tag_names = [
            str(t.get("tag_name") or "").strip()
            for t in api_tags
            if isinstance(t, dict) and str(t.get("tag_name") or "").strip()
        ]
        if tag_names:
            merged_tags: list[str] = []
            for t in tag_names + tags:
                if t and t not in merged_tags:
                    merged_tags.append(t)
            tags = merged_tags

        season = view.get("ugc_season") or {}
        if isinstance(season, dict) and season.get("title"):
            series_title = str(season.get("title") or "").strip()
            series_episode_count = _safe_int(season.get("ep_count"))

        raw_pages = view.get("pages") or []
        if isinstance(raw_pages, list) and len(raw_pages) > 1:
            pages = [
                {
                    "page": _safe_int(p.get("page")) or idx + 1,
                    "title": str(p.get("part") or "").strip(),
                    "duration_seconds": _safe_int(p.get("duration")),
                }
                for idx, p in enumerate(raw_pages)
                if isinstance(p, dict)
            ]

        raw_staff = view.get("staff") or []
        if isinstance(raw_staff, list) and raw_staff:
            staff = [
                {
                    "mid": str(s.get("mid") or ""),
                    "name": str(s.get("name") or "").strip(),
                    "role": str(s.get("title") or "").strip(),
                    "followers": _safe_int(s.get("follower")),
                }
                for s in raw_staff
                if isinstance(s, dict)
            ]

        stat = view.get("stat") or {}
        views = _safe_int(stat.get("view")) if stat.get("view") is not None else views
        likes = _safe_int(stat.get("like")) if stat.get("like") is not None else likes
        coins = _safe_int(stat.get("coin"))
        favorites = _safe_int(stat.get("favorite"))
        shares = _safe_int(stat.get("share"))
        danmaku = _safe_int(stat.get("danmaku"))
        comments_count = _safe_int(stat.get("reply")) if stat.get("reply") is not None else comments_count

        owner = view.get("owner") or {}
        creator_mid = _safe_int(owner.get("mid")) or _safe_int(card.get("mid")) or creator_mid
        if owner.get("name") or card.get("name"):
            creator_name = str(owner.get("name") or card.get("name")).strip()
        creator_bio = str(card.get("sign") or "").strip()
        creator_followers = _safe_int(card_wrap.get("follower"))
        creator_total_works = _safe_int(card_wrap.get("archive_count"))
        creator_total_likes = _safe_int(card_wrap.get("like_num"))
        level_info = card.get("level_info") or {}
        creator_level = _safe_int(level_info.get("current_level"))

        official = card.get("Official") or card.get("official_verify") or {}
        if isinstance(official, dict):
            off_title = str(official.get("title") or "").strip()
            off_desc = str(official.get("desc") or "").strip()
            creator_verified = " / ".join(x for x in (off_title, off_desc) if x)

        sources_ok.append("view_detail")
    except _ENRICH_ERRORS as exc:
        warnings.append(f"view/detail 抓取失败（已降级使用 yt-dlp 元数据）: {exc}")

    # 2 & 3. Fetch creator recent works + pinned/hot comments concurrently
    recent_works: list[dict[str, Any]] = []
    pinned_comments: list[dict[str, Any]] = []
    top_comments: list[dict[str, Any]] = []
    if creator_mid is not None or aid is not None:
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="bili-enrich") as pool:
            fut_works = (
                pool.submit(
                    _fetch_recent_works,
                    mid=creator_mid,
                    current_bvid=bvid,
                    cookie_header=cookie_header,
                    cookies_file=cookies_file,
                    limit=recent_limit,
                    timeout=timeout,
                )
                if creator_mid is not None
                else None
            )
            fut_comments = (
                pool.submit(
                    _fetch_comments,
                    aid=aid,
                    up_mid=creator_mid,
                    cookie_header=cookie_header,
                    cookies_file=cookies_file,
                    bvid=bvid,
                    limit=comments_limit,
                    timeout=timeout,
                )
                if aid is not None
                else None
            )
            if fut_works is not None:
                try:
                    recent_works = fut_works.result()
                    sources_ok.append("creator_recent_works")
                except _ENRICH_ERRORS as exc:
                    warnings.append(f"UP 主近期投稿抓取失败（已跳过）: {exc}")
            if fut_comments is not None:
                try:
                    pinned_comments, top_comments = fut_comments.result()
                    sources_ok.append("comments")
                except _ENRICH_ERRORS as exc:
                    warnings.append(f"评论区热评抓取失败（已跳过）: {exc}")

    pinned_texts = [c["content"] for c in pinned_comments]
    extracted_links = _extract_links(description, dynamic_text, *pinned_texts)

    creator_id_str = str(creator_mid) if creator_mid is not None else ""
    creator_profile: dict[str, Any] = {
        "platform": "bilibili",
        "creator_id": creator_id_str,
        "name": creator_name,
        "bio": creator_bio,
        "verified_info": creator_verified,
        "followers": creator_followers,
        "total_works": creator_total_works,
        "total_likes": creator_total_likes,
        "level": creator_level,
        "profile_url": f"https://space.bilibili.com/{creator_id_str}" if creator_id_str else "",
        "recent_works": recent_works,
    }

    community_signals: dict[str, Any] = {
        "views": views,
        "likes": likes,
        "coins": coins,
        "favorites": favorites,
        "shares": shares,
        "danmaku": danmaku,
        "comments_count": comments_count,
        "metrics": {
            "like_rate": _safe_ratio(likes, views),
            "favorite_rate": _safe_ratio(favorites, views),
            "coin_to_like_ratio": _safe_ratio(coins, likes),
        },
        "pinned_comments": pinned_comments,
        "top_comments": top_comments,
    }

    item_info: dict[str, Any] = {
        "platform": "bilibili",
        "content_type": "video",
        "item_id": bvid,
        "aid": aid,
        "title": title,
        "url": base_url,
        "published_at": published_at,
        "duration_seconds": duration_seconds,
        "duration_str": str(metadata.get("duration_str") or "未知"),
        "category": category,
        "tags": tags,
        "description": description,
        "dynamic": dynamic_text,
        "series_title": series_title,
        "series_episode_count": series_episode_count,
        "part": part,
        "pages": pages,
        "staff": staff,
        "chapters": metadata.get("chapters") or [],
        "extracted_links": extracted_links,
    }

    return {
        "schema_version": "1.0",
        "item": item_info,
        "creator": creator_profile,
        "community": community_signals,
        "enrichment": {
            "enriched_at": datetime.now().isoformat(timespec="seconds"),
            "sources_ok": sources_ok,
            "warnings": warnings,
        },
    }
