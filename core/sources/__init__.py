"""Platform source adapters (Bilibili, YouTube, Xiaohongshu, Podcasts, etc.)."""

from .base import SourceAdapter
from .bilibili_auth import (
    clear_bilibili_auth,
    ensure_fresh_bilibili_cookies,
    generate_qr_login,
    get_bilibili_auth_status,
    poll_qr_login,
    refresh_bilibili_cookies_if_needed,
)
from .bilibili_enricher import enrich_bilibili_context

__all__ = [
    "SourceAdapter",
    "clear_bilibili_auth",
    "enrich_bilibili_context",
    "ensure_fresh_bilibili_cookies",
    "generate_qr_login",
    "get_bilibili_auth_status",
    "poll_qr_login",
    "refresh_bilibili_cookies_if_needed",
]
