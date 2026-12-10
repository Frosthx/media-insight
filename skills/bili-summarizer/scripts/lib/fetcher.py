"""Fetch Bilibili metadata and subtitles using yt-dlp."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
URL_IN_TEXT_RE = re.compile(r"(https?://[^\s<>\"'\]）】），。；！？]+)")
ALLOWED_BILIBILI_DOMAINS = ("bilibili.com", "b23.tv", "bili2233.cn", "acg.tv")
SCHEMELESS_BILI_RE = re.compile(
    r"(?:^|\s)((?:www\.|m\.)?(?:bilibili\.com|b23\.tv|bili2233\.cn|acg\.tv)/[^\s<>\"'\]）】），。；！？]+)",
    re.IGNORECASE,
)

SUBTITLE_EXTS = {".srt", ".vtt", ".ass", ".ssa", ".json3", ".json", ".bcc"}


class FetchError(RuntimeError):
    """Raised when yt-dlp fails to fetch metadata or subtitles."""


def _is_allowed_bilibili_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    host = hostname.strip().lower().rstrip(".")
    return any(host == d or host.endswith(f".{d}") for d in ALLOWED_BILIBILI_DOMAINS)


def ensure_yt_dlp() -> str:
    """Verify yt-dlp is installed on PATH (including Homebrew defaults under launchd)."""
    current_path = os.environ.get("PATH", "")
    parts = [p for p in current_path.split(os.pathsep) if p]
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in parts and Path(extra).is_dir():
            parts.insert(0, extra)
    os.environ["PATH"] = os.pathsep.join(parts)

    binary = shutil.which("yt-dlp")
    if not binary:
        raise FetchError(
            "未找到 yt-dlp 命令。请先安装 yt-dlp（例如 macOS 下运行: brew install yt-dlp）。"
        )
    return binary


def normalize_source(source: str) -> tuple[str, Optional[str], Optional[int]]:
    """Normalize a Bilibili URL, bare BV ID, or mobile App share text.

    Examples accepted:
        - "BV1xx411c7mD"
        - "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
        - "【视频标题】 https://b23.tv/abc1234"

    Returns:
        (canonical_input_url, bvid_if_known, part_number_if_known)
    """
    raw = source.strip()
    if not raw:
        raise FetchError("视频链接或 BV 号不能为空。")

    # Extract embedded URL from mobile share text (e.g. "【标题】 https://b23.tv/xxx")
    url_match = URL_IN_TEXT_RE.search(raw)
    if url_match:
        raw = url_match.group(1).rstrip(".,;!?，。；！？）)】]")

    # Pure BV ID
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", raw):
        return f"https://www.bilibili.com/video/{raw}", raw, None

    # URL without scheme or share text containing a bare BV ID / Bilibili host
    if not raw.startswith(("http://", "https://")):
        schemeless_match = SCHEMELESS_BILI_RE.search(raw)
        if schemeless_match:
            raw = "https://" + schemeless_match.group(1).lstrip("/").rstrip(".,;!?，。；！？）)】]")
        else:
            bv_match = BVID_RE.search(raw)
            if bv_match:
                bvid = bv_match.group(1)
                return f"https://www.bilibili.com/video/{bvid}", bvid, None
            raise FetchError(f"无法识别的 B 站链接或 BV 号: {source}")

    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not _is_allowed_bilibili_host(parsed.hostname):
        raise FetchError(
            f"仅支持 B 站官方域名（bilibili.com / b23.tv / bili2233.cn / acg.tv），已拒绝不安全或不支持的链接: {parsed.hostname or raw}"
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

    match = BVID_RE.search(raw)
    bvid = match.group(1) if match else None
    if bvid:
        base = f"https://www.bilibili.com/video/{bvid}"
        if part and part > 1:
            return f"{base}?p={part}", bvid, part
        return base, bvid, part

    # Short links like b23.tv will be resolved by yt-dlp
    return raw, None, part


def _build_cookie_args(
    cookies: Optional[str],
    cookies_from_browser: Optional[str],
) -> list[str]:
    if cookies:
        cookie_path = Path(cookies).expanduser()
        if not cookie_path.exists():
            raise FetchError(f"指定的 cookies 文件不存在: {cookie_path}")
        return ["--cookies", str(cookie_path)]

    if cookies_from_browser and cookies_from_browser.lower() not in {"none", "off", "false"}:
        return ["--cookies-from-browser", cookies_from_browser]

    return []


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "未知"
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _extract_bvid_and_part(
    info: dict[str, Any],
    fallback_bvid: Optional[str],
    fallback_part: Optional[int],
) -> tuple[str, int]:
    candidates = [
        str(info.get("webpage_url") or ""),
        str(info.get("original_url") or ""),
        str(info.get("id") or ""),
        str(info.get("display_id") or ""),
    ]
    bvid = fallback_bvid
    if not bvid:
        for text in candidates:
            m = BVID_RE.search(text)
            if m:
                bvid = m.group(1)
                break
    if not bvid:
        # Fallback to yt-dlp id sanitized
        raw_id = str(info.get("id") or "unknown")
        bvid = re.sub(r"[^0-9A-Za-z_-]", "_", raw_id)

    part = fallback_part
    if part is None:
        # Check webpage_url query param or yt-dlp id suffix _p2
        webpage_url = str(info.get("webpage_url") or "")
        q = parse_qs(urlparse(webpage_url).query)
        if "p" in q and q["p"]:
            try:
                part = int(q["p"][0])
            except ValueError:
                part = None
    if part is None:
        id_match = re.search(r"_p(\d+)$", str(info.get("id") or ""))
        if id_match:
            part = int(id_match.group(1))
    if part is None:
        playlist_index = info.get("playlist_index")
        if isinstance(playlist_index, int) and playlist_index > 1:
            part = playlist_index

    return bvid, part or 1


def fetch_metadata(
    url: str,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = "edge",
    fallback_bvid: Optional[str] = None,
    fallback_part: Optional[int] = None,
) -> dict[str, Any]:
    """Fetch video metadata via yt-dlp --dump-json."""
    yt_dlp = ensure_yt_dlp()
    cmd = [
        yt_dlp,
        "-4",
        "--socket-timeout",
        "20",
        "--dump-json",
        "--no-download",
        "--no-playlist",
        "--no-warnings",
        *_build_cookie_args(cookies, cookies_from_browser),
        "--",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise FetchError("yt-dlp 获取视频元数据超时 (>90s)。") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise FetchError(f"yt-dlp 获取视频元数据失败:\n{err}")

    # yt-dlp may output multiple JSON lines if a playlist wasn't filtered; take the first valid JSON line
    info: Optional[dict[str, Any]] = None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            info = json.loads(line)
            break
        except json.JSONDecodeError:
            continue

    if not info:
        raise FetchError("yt-dlp 未返回有效的视频元数据 JSON。")

    bvid, part = _extract_bvid_and_part(info, fallback_bvid, fallback_part)
    base_url = f"https://www.bilibili.com/video/{bvid}"
    if part > 1:
        base_url = f"{base_url}?p={part}"

    duration = info.get("duration")
    subs_keys = sorted(
        set(list((info.get("subtitles") or {}).keys()) + list((info.get("automatic_captions") or {}).keys()))
    )
    raw_chapters = info.get("chapters") or []
    chapters = [
        {
            "title": str(ch.get("title") or "").strip(),
            "start_time": ch.get("start_time"),
            "end_time": ch.get("end_time"),
        }
        for ch in raw_chapters
        if isinstance(ch, dict) and ch.get("title")
    ]

    return {
        "bvid": bvid,
        "part": part,
        "title": str(info.get("title") or bvid).strip(),
        "author": str(info.get("uploader") or info.get("channel") or "未知 UP 主").strip(),
        "uploader_id": str(info.get("uploader_id") or "").strip(),
        "duration_seconds": duration,
        "duration_str": format_duration(duration),
        "upload_date": str(info.get("upload_date") or "").strip(),
        "description": str(info.get("description") or "").strip(),
        "webpage_url": str(info.get("webpage_url") or base_url).strip(),
        "base_url": base_url,
        "thumbnail": str(info.get("thumbnail") or "").strip(),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "comment_count": info.get("comment_count"),
        "tags": [str(t).strip() for t in (info.get("tags") or []) if str(t).strip()],
        "categories": [str(c).strip() for c in (info.get("categories") or []) if str(c).strip()],
        "chapters": chapters,
        "subtitles_available": subs_keys,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }


def _select_best_subtitle(files: list[Path], preferred_langs: list[str]) -> Optional[Path]:
    """Pick the highest-priority subtitle file downloaded into task_dir."""
    valid = [p for p in files if p.is_file() and p.suffix.lower() in SUBTITLE_EXTS and p.stat().st_size > 0]
    if not valid:
        return None

    ext_rank = {".srt": 0, ".vtt": 1, ".json3": 2, ".bcc": 3, ".json": 4, ".ass": 5, ".ssa": 6}

    def score(path: Path) -> tuple[int, int, str]:
        name_lower = path.name.lower()
        lang_idx = len(preferred_langs)
        for idx, lang in enumerate(preferred_langs):
            token = f".{lang.lower()}."
            if token in name_lower:
                lang_idx = idx
                break
        return (lang_idx, ext_rank.get(path.suffix.lower(), 99), path.name)

    valid.sort(key=score)
    return valid[0]


def download_subtitles(
    url: str,
    task_dir: Path,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = "edge",
    sub_langs: str = "ai-zh,zh-CN,zh-Hans,zh-Hant,zh,en",
) -> Optional[Path]:
    """Download subtitles into task_dir and return the best subtitle file path, or None."""
    yt_dlp = ensure_yt_dlp()
    output_template = str(task_dir / "raw_sub.%(ext)s")

    # Remove stale raw_sub.* files if re-fetching
    for existing in task_dir.glob("raw_sub.*"):
        existing.unlink(missing_ok=True)

    cmd = [
        yt_dlp,
        "-4",
        "--socket-timeout",
        "20",
        "--skip-download",
        "--no-playlist",
        "--write-subs",
        "--write-auto-subs",
        "--sub-langs",
        sub_langs,
        "--sub-format",
        "srt/vtt/json3/best",
        "--output",
        output_template,
        *_build_cookie_args(cookies, cookies_from_browser),
        "--",
        url,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired as exc:
        raise FetchError("yt-dlp 下载字幕超时 (>90s)。") from exc

    downloaded = list(task_dir.glob("raw_sub.*"))
    preferred = [item.strip() for item in sub_langs.split(",") if item.strip()]
    best = _select_best_subtitle(downloaded, preferred)
    if best:
        return best

    # Distinguish hard yt-dlp errors (e.g., invalid cookie / network) from simply "no subtitles"
    combined_output = f"{proc.stdout}\n{proc.stderr}"
    if proc.returncode != 0 and "no subtitles" not in combined_output.lower():
        raise FetchError(f"yt-dlp 下载字幕失败:\n{combined_output.strip()}")

    return None
