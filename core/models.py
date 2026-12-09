"""Platform-agnostic content intelligence data models.

Designed to normalize heterogeneous media sources (Bilibili video/audio,
YouTube, Xiaohongshu, Ximalaya, GCORES, Xiaoyuzhou, articles, etc.) into a
unified schema for downstream context enrichment and AI insight analysis.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


class ContentType(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"
    PODCAST = "podcast"
    ARTICLE = "article"
    NOTE = "note"


@dataclass
class CreatorProfile:
    """Normalized creator / UP / podcaster / author metadata."""

    platform: str
    creator_id: str
    name: str
    bio: str = ""
    verified_info: str = ""
    followers: Optional[int] = None
    total_works: Optional[int] = None
    profile_url: str = ""
    recent_works: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class CommunitySignals:
    """Audience engagement metrics and high-signal comments."""

    views: Optional[int] = None
    likes: Optional[int] = None
    coins: Optional[int] = None
    favorites: Optional[int] = None
    shares: Optional[int] = None
    danmaku: Optional[int] = None
    comments_count: Optional[int] = None
    pinned_comments: list[dict[str, Any]] = field(default_factory=list)
    top_comments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ContentItem:
    """Normalized representation of a single media piece."""

    platform: str
    content_type: ContentType
    item_id: str
    title: str
    url: str
    published_at: str = ""
    duration_seconds: Optional[float] = None
    description: str = ""
    tags: list[str] = field(default_factory=list)
    series_title: str = ""
    part: int = 1
    creator: Optional[CreatorProfile] = None
    community: Optional[CommunitySignals] = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class InsightReport:
    """Structured output of deep AI analysis alongside the full Markdown note."""

    tldr: str = ""
    value_score: Optional[int] = None
    value_verdict: str = ""
    watch_recommendation: str = ""
    creator_positioning: str = ""
    creator_motivations: list[dict[str, Any]] = field(default_factory=list)
    key_takeaways: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    markdown_path: str = ""
