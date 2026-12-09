"""Abstract interface for platform-specific content source adapters."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional

from core.models import CommunitySignals, ContentItem, CreatorProfile


class SourceAdapter(ABC):
    """Base contract for fetching normalized media content from any platform."""

    platform: str = "unknown"

    @abstractmethod
    def can_handle(self, raw_source: str) -> bool:
        """Return True if this adapter recognizes the URL, ID, or share text."""

    @abstractmethod
    def fetch_item(self, raw_source: str) -> ContentItem:
        """Fetch core metadata for the content item."""

    def fetch_creator(self, item: ContentItem) -> Optional[CreatorProfile]:
        """Optional hook: fetch creator profile and recent publishing history."""
        return item.creator

    def fetch_community(self, item: ContentItem) -> Optional[CommunitySignals]:
        """Optional hook: fetch engagement stats, pinned and top comments."""
        return item.community

    def fetch_transcript(self, item: ContentItem, work_dir: Path) -> Optional[Path]:
        """Optional hook: download native subtitles / transcript if available."""
        return None

    def fetch_audio(self, item: ContentItem, work_dir: Path) -> Optional[Path]:
        """Optional hook: download audio stream for downstream ASR transcription."""
        return None
