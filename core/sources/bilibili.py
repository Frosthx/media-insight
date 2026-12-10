"""Bilibili implementation of the platform-agnostic SourceAdapter interface."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from core.models import CommunitySignals, ContentItem, ContentType, CreatorProfile
from core.sources.base import SourceAdapter
from core.sources.bilibili_enricher import enrich_bilibili_context
from core.sources.bilibili_fetcher import (
    FetchError,
    download_subtitles,
    fetch_metadata,
    normalize_source,
)
from core.transcribers.mlx_asr import download_audio_for_asr


class BilibiliAdapter(SourceAdapter):
    """SourceAdapter implementation for Bilibili videos & multi-part collections."""

    platform = "bilibili"

    def __init__(
        self,
        cookies: Optional[str] = None,
        cookies_from_browser: Optional[str] = "edge",
        cache_dir: Optional[Path] = None,
    ) -> None:
        self.cookies = cookies
        self.cookies_from_browser = cookies_from_browser
        self.cache_dir = cache_dir

    def can_handle(self, raw_source: str) -> bool:
        try:
            normalize_source(raw_source)
            return True
        except FetchError:
            return False

    def fetch_item(self, raw_source: str) -> ContentItem:
        canonical_url, parsed_bvid, parsed_part = normalize_source(raw_source)
        meta = fetch_metadata(
            url=canonical_url,
            cookies=self.cookies,
            cookies_from_browser=self.cookies_from_browser,
            fallback_bvid=parsed_bvid,
            fallback_part=parsed_part,
        )
        return ContentItem(
            platform=self.platform,
            content_type=ContentType.VIDEO,
            item_id=str(meta["bvid"]),
            title=str(meta["title"]),
            url=str(meta["base_url"]),
            published_at=str(meta.get("upload_date") or ""),
            duration_seconds=meta.get("duration_seconds"),
            description=str(meta.get("description") or ""),
            tags=list(meta.get("tags") or []),
            part=int(meta.get("part") or 1),
            extra=meta,
        )

    def fetch_context(self, item: ContentItem) -> dict[str, Any]:
        return enrich_bilibili_context(
            bvid=item.item_id,
            metadata=item.extra,
            cookies_file=self.cookies,
        )

    def fetch_creator(self, item: ContentItem) -> Optional[CreatorProfile]:
        ctx = self.fetch_context(item)
        c = ctx.get("creator") or {}
        if not c.get("name"):
            return None
        return CreatorProfile(
            platform=self.platform,
            creator_id=str(c.get("creator_id") or ""),
            name=str(c.get("name") or ""),
            bio=str(c.get("bio") or ""),
            verified_info=str(c.get("verified_info") or ""),
            followers=c.get("followers"),
            total_works=c.get("total_works"),
            profile_url=str(c.get("profile_url") or ""),
            recent_works=list(c.get("recent_works") or []),
            extra={"total_likes": c.get("total_likes"), "level": c.get("level")},
        )

    def fetch_community(self, item: ContentItem) -> Optional[CommunitySignals]:
        ctx = self.fetch_context(item)
        cm = ctx.get("community") or {}
        return CommunitySignals(
            views=cm.get("views"),
            likes=cm.get("likes"),
            coins=cm.get("coins"),
            favorites=cm.get("favorites"),
            shares=cm.get("shares"),
            danmaku=cm.get("danmaku"),
            comments_count=cm.get("comments_count"),
            pinned_comments=list(cm.get("pinned_comments") or []),
            top_comments=list(cm.get("top_comments") or []),
        )

    def fetch_transcript(self, item: ContentItem, work_dir: Path) -> Optional[Path]:
        return download_subtitles(
            url=item.url,
            task_dir=work_dir,
            cookies=self.cookies,
            cookies_from_browser=self.cookies_from_browser,
        )

    def fetch_audio(self, item: ContentItem, work_dir: Path) -> Optional[Path]:
        audio_path, _ = download_audio_for_asr(
            url=item.url,
            task_dir=work_dir,
            cookies=self.cookies,
            cookies_from_browser=self.cookies_from_browser,
            cache_dir=self.cache_dir,
            bvid=item.item_id,
            part=item.part,
        )
        return audio_path
