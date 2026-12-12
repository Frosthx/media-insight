"""Platform source adapters (Bilibili, YouTube, Xiaohongshu, Podcasts, etc.)."""

from .base import SourceAdapter
from .bilibili import BilibiliAdapter
from .bilibili_auth import (
    clear_bilibili_auth,
    ensure_fresh_bilibili_cookies,
    generate_qr_login,
    get_bilibili_auth_status,
    poll_qr_login,
    refresh_bilibili_cookies_if_needed,
)
from .bilibili_collection import inspect_bilibili_source, is_collection_source
from .bilibili_enricher import enrich_bilibili_context
from .bilibili_watch_later import (
    fetch_watch_later_items,
    invalidate_watch_later_cache,
    remove_from_watch_later,
)
from .bilibili_fetcher import (
    FetchError,
    download_subtitles,
    fetch_metadata,
    format_duration,
    normalize_source,
)

__all__ = [
    "BilibiliAdapter",
    "FetchError",
    "SourceAdapter",
    "clear_bilibili_auth",
    "download_subtitles",
    "enrich_bilibili_context",
    "ensure_fresh_bilibili_cookies",
    "fetch_metadata",
    "fetch_watch_later_items",
    "format_duration",
    "generate_qr_login",
    "get_bilibili_auth_status",
    "inspect_bilibili_source",
    "invalidate_watch_later_cache",
    "is_collection_source",
    "normalize_source",
    "poll_qr_login",
    "refresh_bilibili_cookies_if_needed",
    "remove_from_watch_later",
]
