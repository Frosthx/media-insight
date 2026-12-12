"""Inspect Bilibili multi-part videos, UGC seasons, space collections/series, and favlists.

Enforces the same Bilibili domain allowlist as ``bilibili_fetcher`` (including across
``b23.tv`` redirect hops) and reuses ``bilibili_enricher`` cookie/412-retry helpers.
"""

from __future__ import annotations

import re
import urllib.error
import urllib.request
from typing import Any, Optional
from urllib.parse import parse_qs, urljoin, urlparse

from .bilibili_enricher import (
    DEFAULT_USER_AGENT,
    _build_cookie_header,
    _fetch_json_with_412_retry,
    _safe_int,
)
from .bilibili_fetcher import (
    BVID_RE,
    SCHEMELESS_BILI_RE,
    URL_IN_TEXT_RE,
    FetchError,
    _is_allowed_bilibili_host,
    format_duration,
)

SHORT_LINK_HOSTS = ("b23.tv", "bili2233.cn", "acg.tv")
SPACE_COLLECTION_RE = re.compile(r"^/(\d+)/channel/collectiondetail/?$", re.IGNORECASE)
SPACE_SERIES_RE = re.compile(r"^/(\d+)/channel/seriesdetail/?$", re.IGNORECASE)
SPACE_LISTS_RE = re.compile(r"^/(\d+)/lists/(\d+)/?$", re.IGNORECASE)
SPACE_FAVLIST_RE = re.compile(r"^/(\d+)/favlist/?$", re.IGNORECASE)
MEDIALIST_RE = re.compile(r"^/(?:medialist/(?:detail|play)/ml|list/ml)(\d+)/?", re.IGNORECASE)
WEB_LIST_MID_RE = re.compile(r"^/list/(\d+)/?$", re.IGNORECASE)

MAX_COLLECTION_ITEMS = 200


class _SafeNoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Capture 3xx redirects manually so every hop can be validated against the allowlist."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


def _extract_raw_url_or_bvid(source: str) -> tuple[str, Optional[str], Optional[int]]:
    raw = (source or "").strip()
    if not raw:
        raise FetchError("视频链接、合集链接或 BV 号不能为空。")

    url_match = URL_IN_TEXT_RE.search(raw)
    if url_match:
        raw = url_match.group(1).rstrip(".,;!?，。；！？）)】]")
    elif re.fullmatch(r"BV[0-9A-Za-z]{10}", raw):
        return f"https://www.bilibili.com/video/{raw}", raw, None
    elif not raw.startswith(("http://", "https://")):
        schemeless = SCHEMELESS_BILI_RE.search(raw)
        if schemeless:
            raw = "https://" + schemeless.group(1).lstrip("/").rstrip(".,;!?，。；！？）)】]")
        else:
            bv_match = BVID_RE.search(raw)
            if bv_match:
                bvid = bv_match.group(1)
                return f"https://www.bilibili.com/video/{bvid}", bvid, None
            raise FetchError(f"无法识别的 B 站链接或 BV 号: {source}")

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not _is_allowed_bilibili_host(parsed.hostname):
        raise FetchError(
            f"仅支持 B 站官方域名（bilibili.com / b23.tv / bili2233.cn / acg.tv），已拒绝不支持的链接: {parsed.hostname or raw}"
        )

    query = parse_qs(parsed.query)
    part: Optional[int] = None
    if "p" in query and query["p"]:
        try:
            p_val = int(query["p"][0])
            if p_val > 0:
                part = p_val
        except ValueError:
            pass
    bv_match = BVID_RE.search(raw)
    return raw, (bv_match.group(1) if bv_match else None), part


def _resolve_short_url(url: str, timeout: float = 8.0, max_hops: int = 5) -> str:
    """Resolve b23.tv / short Bilibili links hop-by-hop while validating every target host."""
    current = url
    opener = urllib.request.build_opener(_SafeNoRedirectHandler())
    for _ in range(max_hops):
        parsed = urlparse(current)
        host = (parsed.hostname or "").strip().lower().rstrip(".")
        is_short = any(host == d or host.endswith(f".{d}") for d in SHORT_LINK_HOSTS)
        if not is_short:
            return current
        req = urllib.request.Request(
            current,
            headers={"User-Agent": DEFAULT_USER_AGENT},
            method="GET",
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                loc = resp.headers.get("Location")
                if not loc:
                    return current
        except urllib.error.HTTPError as exc:
            if exc.code in {301, 302, 303, 307, 308}:
                loc = exc.headers.get("Location")
            else:
                raise FetchError(f"解析短链失败 (HTTP {exc.code}): {current}") from exc
        except Exception as exc:  # noqa: BLE001
            raise FetchError(f"解析短链失败: {exc}") from exc

        if not loc:
            return current
        next_url = urljoin(current, loc.strip())
        next_parsed = urlparse(next_url)
        if next_parsed.scheme not in {"http", "https"} or not _is_allowed_bilibili_host(next_parsed.hostname):
            raise FetchError(f"短链跳转至非 B 站域名，已拒绝: {next_parsed.hostname or next_url}")
        current = next_url
    return current


def _detect_collection_target(url: str) -> Optional[dict[str, Any]]:
    """Detect whether a parsed Bilibili URL points to a season, series, or favlist."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    path = parsed.path or ""
    qs = parse_qs(parsed.query)

    if host == "space.bilibili.com":
        m = SPACE_COLLECTION_RE.match(path)
        if m and qs.get("sid"):
            return {"kind": "season", "mid": m.group(1), "sid": qs["sid"][0]}

        m = SPACE_SERIES_RE.match(path)
        if m and qs.get("sid"):
            return {"kind": "series", "mid": m.group(1), "sid": qs["sid"][0]}

        m = SPACE_LISTS_RE.match(path)
        if m:
            list_type = (qs.get("type", ["season"])[0] or "season").strip().lower()
            kind = "series" if list_type == "series" else "season"
            return {"kind": kind, "mid": m.group(1), "sid": m.group(2), "ambiguous": "type" not in qs}

        m = SPACE_FAVLIST_RE.match(path)
        if m and qs.get("fid"):
            return {"kind": "favlist", "mid": m.group(1), "fid": qs["fid"][0]}

    m = MEDIALIST_RE.match(path)
    if m:
        return {"kind": "favlist", "fid": m.group(1)}

    m = WEB_LIST_MID_RE.match(path)
    if m and qs.get("sid"):
        return {"kind": "season", "mid": m.group(1), "sid": qs["sid"][0], "ambiguous": True}

    return None


def is_collection_source(source: str) -> bool:
    """Fast local check (no network) whether raw input looks like a Bilibili collection/favlist URL."""
    try:
        url, bvid, _ = _extract_raw_url_or_bvid(source)
    except FetchError:
        return False
    if _detect_collection_target(url) is not None:
        return True
    # Only treat non-BV links explicitly matching list paths as collection without resolving
    return False if bvid else False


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


def _make_item(
    bvid: str,
    part: int,
    index: int,
    badge: str,
    title: str,
    duration_seconds: Optional[int],
    is_current: bool = False,
    author: str = "",
    cover: str = "",
) -> dict[str, Any]:
    part_num = max(1, int(part or 1))
    url = (
        f"https://www.bilibili.com/video/{bvid}"
        if part_num <= 1
        else f"https://www.bilibili.com/video/{bvid}?p={part_num}"
    )
    return {
        "bvid": bvid,
        "part": part_num,
        "index": index,
        "badge": badge,
        "title": title.strip() or f"{bvid} #{index}",
        "author": author.strip(),
        "cover": _normalize_cover_url(cover),
        "duration_seconds": duration_seconds,
        "duration_str": format_duration(duration_seconds) if duration_seconds is not None else "",
        "url": url,
        "is_current": is_current,
    }


def _fetch_season_group(
    mid: str,
    sid: str,
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    title = ""
    total = 0
    page_size = 100
    max_pages = max(1, MAX_COLLECTION_ITEMS // page_size)

    for page_num in range(1, max_pages + 1):
        api_url = (
            "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list"
            f"?mid={mid}&season_id={sid}&sort_reverse=false&page_num={page_num}&page_size={page_size}"
        )
        payload = _fetch_json_with_412_retry(
            api_url,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer=f"https://space.bilibili.com/{mid}/lists/{sid}?type=season",
        )
        if payload.get("code") != 0:
            raise FetchError(f"获取 B 站合集失败: {payload.get('message') or payload.get('code')}")
        data = payload.get("data") or {}
        meta = data.get("meta") or {}
        if not title:
            title = str(meta.get("name") or "").strip()
        total = _safe_int(meta.get("total")) or _safe_int((data.get("page") or {}).get("total")) or total
        archives = data.get("archives") or []
        if not archives:
            break
        for arc in archives:
            if not isinstance(arc, dict):
                continue
            bvid = str(arc.get("bvid") or "").strip()
            if not bvid:
                continue
            idx = len(items) + 1
            items.append(
                _make_item(
                    bvid=bvid,
                    part=1,
                    index=idx,
                    badge=f"#{idx}",
                    title=str(arc.get("title") or bvid),
                    duration_seconds=_safe_int(arc.get("duration")),
                    cover=str(arc.get("pic") or ""),
                )
            )
            if len(items) >= MAX_COLLECTION_ITEMS:
                break
        if len(items) >= MAX_COLLECTION_ITEMS or len(archives) < page_size:
            break

    return {
        "key": "season",
        "kind": "season",
        "label": f"合集 ({len(items)})",
        "title": title or f"B 站合集 {sid}",
        "author": "",
        "total": total or len(items),
        "items": items,
    }


def _fetch_series_group(
    mid: str,
    sid: str,
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    title = ""
    try:
        meta_payload = _fetch_json_with_412_retry(
            f"https://api.bilibili.com/x/series/series?series_id={sid}",
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer=f"https://space.bilibili.com/{mid}/lists/{sid}?type=series",
        )
        if meta_payload.get("code") == 0:
            meta = ((meta_payload.get("data") or {}).get("meta")) or {}
            title = str(meta.get("name") or "").strip()
    except Exception:  # noqa: BLE001
        pass

    items: list[dict[str, Any]] = []
    total = 0
    page_size = 100
    max_pages = max(1, MAX_COLLECTION_ITEMS // page_size)

    for pn in range(1, max_pages + 1):
        api_url = (
            "https://api.bilibili.com/x/series/archives"
            f"?mid={mid}&series_id={sid}&only_normal=true&sort=desc&pn={pn}&ps={page_size}"
        )
        payload = _fetch_json_with_412_retry(
            api_url,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer=f"https://space.bilibili.com/{mid}/lists/{sid}?type=series",
        )
        if payload.get("code") != 0:
            raise FetchError(f"获取 B 站视频列表失败: {payload.get('message') or payload.get('code')}")
        data = payload.get("data") or {}
        total = _safe_int((data.get("page") or {}).get("total")) or total
        archives = data.get("archives") or []
        if not archives:
            break
        for arc in archives:
            if not isinstance(arc, dict):
                continue
            bvid = str(arc.get("bvid") or "").strip()
            if not bvid:
                continue
            idx = len(items) + 1
            items.append(
                _make_item(
                    bvid=bvid,
                    part=1,
                    index=idx,
                    badge=f"#{idx}",
                    title=str(arc.get("title") or bvid),
                    duration_seconds=_safe_int(arc.get("duration")),
                    cover=str(arc.get("pic") or ""),
                )
            )
            if len(items) >= MAX_COLLECTION_ITEMS:
                break
        if len(items) >= MAX_COLLECTION_ITEMS or len(archives) < page_size:
            break

    return {
        "key": "series",
        "kind": "series",
        "label": f"视频列表 ({len(items)})",
        "title": title or f"B 站视频列表 {sid}",
        "author": "",
        "total": total or len(items),
        "items": items,
    }


def _fetch_favlist_group(
    fid: str,
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    title = ""
    author = ""
    total = 0
    page_size = 40
    max_pages = max(1, MAX_COLLECTION_ITEMS // page_size)

    for pn in range(1, max_pages + 1):
        api_url = (
            f"https://api.bilibili.com/x/v3/fav/resource/list"
            f"?media_id={fid}&pn={pn}&ps={page_size}&platform=web"
        )
        payload = _fetch_json_with_412_retry(
            api_url,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
            referer="https://www.bilibili.com/",
        )
        if payload.get("code") != 0:
            raise FetchError(f"获取 B 站收藏夹失败: {payload.get('message') or payload.get('code')}")
        data = payload.get("data") or {}
        info = data.get("info") or {}
        if not title:
            title = str(info.get("title") or "").strip()
        if not author:
            author = str((info.get("upper") or {}).get("name") or "").strip()
        total = _safe_int(info.get("media_count")) or total
        medias = data.get("medias") or []
        if not medias:
            break
        for m in medias:
            if not isinstance(m, dict):
                continue
            bvid = str(m.get("bvid") or m.get("bv_id") or "").strip()
            if not bvid or not BVID_RE.fullmatch(bvid):
                continue
            # attr == 9 indicates invalid/deleted video in Bilibili favlists
            if str(m.get("title") or "").strip() == "已失效视频":
                continue
            idx = len(items) + 1
            items.append(
                _make_item(
                    bvid=bvid,
                    part=1,
                    index=idx,
                    badge=f"#{idx}",
                    title=str(m.get("title") or bvid),
                    duration_seconds=_safe_int(m.get("duration")),
                    author=str((m.get("upper") or {}).get("name") or ""),
                    cover=str(m.get("cover") or ""),
                )
            )
            if len(items) >= MAX_COLLECTION_ITEMS:
                break
        if not data.get("has_more") or len(items) >= MAX_COLLECTION_ITEMS:
            break

    return {
        "key": "favlist",
        "kind": "favlist",
        "label": f"收藏夹 ({len(items)})",
        "title": title or f"B 站收藏夹 {fid}",
        "author": author,
        "total": total or len(items),
        "items": items,
    }


def _fetch_video_groups(
    bvid: str,
    current_part: Optional[int],
    cookie_header: str,
    cookies_file: Optional[str],
    timeout: float = 10.0,
) -> dict[str, Any]:
    api_url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
    payload = _fetch_json_with_412_retry(
        api_url,
        cookie_header=cookie_header,
        cookies_file=cookies_file,
        timeout=timeout,
        referer=f"https://www.bilibili.com/video/{bvid}",
    )
    if payload.get("code") != 0:
        raise FetchError(f"获取视频分 P / 合集信息失败: {payload.get('message') or payload.get('code')}")

    data = payload.get("data") or {}
    video_title = str(data.get("title") or bvid).strip()
    owner = data.get("owner") or {}
    author = str(owner.get("name") or "").strip()
    cur_p = max(1, int(current_part or 1))

    groups: list[dict[str, Any]] = []

    pages = data.get("pages") or []
    if isinstance(pages, list) and len(pages) > 1:
        part_items: list[dict[str, Any]] = []
        for idx, p in enumerate(pages[:MAX_COLLECTION_ITEMS], start=1):
            if not isinstance(p, dict):
                continue
            p_num = _safe_int(p.get("page")) or idx
            p_title = str(p.get("part") or "").strip() or f"P{p_num}"
            full_title = f"{video_title} - P{p_num} {p_title}" if p_title != video_title else video_title
            part_items.append(
                _make_item(
                    bvid=bvid,
                    part=p_num,
                    index=p_num,
                    badge=f"P{p_num}",
                    title=p_title,
                    duration_seconds=_safe_int(p.get("duration")),
                    is_current=(p_num == cur_p),
                    author=author,
                )
                | {"submit_title": full_title}
            )
        if len(part_items) > 1:
            groups.append(
                {
                    "key": "parts",
                    "kind": "multi_part",
                    "label": f"视频分 P ({len(part_items)})",
                    "title": video_title,
                    "author": author,
                    "total": len(pages),
                    "items": part_items,
                }
            )

    ugc_season = data.get("ugc_season")
    if isinstance(ugc_season, dict):
        season_title = str(ugc_season.get("title") or "").strip() or video_title
        sections = ugc_season.get("sections") or []
        season_items: list[dict[str, Any]] = []
        seen_bvids: set[str] = set()
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            for ep in sec.get("episodes") or []:
                if not isinstance(ep, dict):
                    continue
                ep_bvid = str(ep.get("bvid") or "").strip()
                if not ep_bvid or ep_bvid in seen_bvids:
                    continue
                seen_bvids.add(ep_bvid)
                arc = ep.get("arc") or {}
                ep_page = ep.get("page") or {}
                ep_dur = _safe_int(arc.get("duration")) or _safe_int(ep_page.get("duration"))
                ep_title = str(ep.get("title") or arc.get("title") or ep_bvid).strip()
                idx = len(season_items) + 1
                season_items.append(
                    _make_item(
                        bvid=ep_bvid,
                        part=1,
                        index=idx,
                        badge=f"#{idx}",
                        title=ep_title,
                        duration_seconds=ep_dur,
                        is_current=(ep_bvid == bvid),
                        author=author,
                        cover=str(arc.get("pic") or ""),
                    )
                )
                if len(season_items) >= MAX_COLLECTION_ITEMS:
                    break
            if len(season_items) >= MAX_COLLECTION_ITEMS:
                break
        if len(season_items) > 1:
            groups.append(
                {
                    "key": "season",
                    "kind": "season",
                    "label": f"所属合集 ({len(season_items)})",
                    "title": season_title,
                    "author": author,
                    "total": _safe_int(ugc_season.get("ep_count")) or len(season_items),
                    "items": season_items,
                }
            )

    if not groups:
        dur = _safe_int(data.get("duration"))
        groups.append(
            {
                "key": "single",
                "kind": "single",
                "label": "单集视频 (1)",
                "title": video_title,
                "author": author,
                "total": 1,
                "items": [
                    _make_item(
                        bvid=bvid,
                        part=cur_p,
                        index=1,
                        badge=f"P{cur_p}" if cur_p > 1 else "#1",
                        title=video_title,
                        duration_seconds=dur,
                        is_current=True,
                        author=author,
                    )
                ],
            }
        )

    return {
        "resolved_url": f"https://www.bilibili.com/video/{bvid}" + (f"?p={cur_p}" if cur_p > 1 else ""),
        "title": groups[0]["title"],
        "author": author,
        "default_group": groups[0]["key"],
        "groups": groups,
    }


def inspect_bilibili_source(
    source: str,
    cookies_file: Optional[str] = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Inspect a Bilibili video / multi-P / season / series / favlist link and list selectable items."""
    raw_url, bvid, part = _extract_raw_url_or_bvid(source)
    resolved_url = _resolve_short_url(raw_url, timeout=min(timeout, 8.0))
    if resolved_url != raw_url:
        # Re-extract bvid and part after resolving b23.tv redirect
        parsed = urlparse(resolved_url)
        qs = parse_qs(parsed.query)
        if "p" in qs and qs["p"]:
            try:
                p_val = int(qs["p"][0])
                if p_val > 0:
                    part = p_val
            except ValueError:
                pass
        bv_match = BVID_RE.search(resolved_url)
        if bv_match:
            bvid = bv_match.group(1)

    cookie_header = _build_cookie_header(cookies_file, timeout=min(timeout, 8.0))
    target = _detect_collection_target(resolved_url)

    if target is not None:
        kind = target["kind"]
        if kind == "season":
            try:
                group = _fetch_season_group(
                    mid=target["mid"],
                    sid=target["sid"],
                    cookie_header=cookie_header,
                    cookies_file=cookies_file,
                    timeout=timeout,
                )
            except FetchError:
                if target.get("ambiguous"):
                    group = _fetch_series_group(
                        mid=target["mid"],
                        sid=target["sid"],
                        cookie_header=cookie_header,
                        cookies_file=cookies_file,
                        timeout=timeout,
                    )
                else:
                    raise
            if not group["items"] and target.get("ambiguous"):
                group = _fetch_series_group(
                    mid=target["mid"],
                    sid=target["sid"],
                    cookie_header=cookie_header,
                    cookies_file=cookies_file,
                    timeout=timeout,
                )
        elif kind == "series":
            group = _fetch_series_group(
                mid=target["mid"],
                sid=target["sid"],
                cookie_header=cookie_header,
                cookies_file=cookies_file,
                timeout=timeout,
            )
        else:
            group = _fetch_favlist_group(
                fid=target["fid"],
                cookie_header=cookie_header,
                cookies_file=cookies_file,
                timeout=timeout,
            )

        if not group["items"]:
            raise FetchError("该合集 / 列表下未找到可用的视频条目（可能是私密列表或已失效）。")

        return {
            "resolved_url": resolved_url,
            "title": group["title"],
            "author": group.get("author") or "",
            "default_group": group["key"],
            "groups": [group],
        }

    if bvid:
        return _fetch_video_groups(
            bvid=bvid,
            current_part=part,
            cookie_header=cookie_header,
            cookies_file=cookies_file,
            timeout=timeout,
        )

    raise FetchError(f"暂不支持解析该链接为合集或分 P 列表: {resolved_url}")
