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

    content_style: str = ""
    tldr: str = ""
    value_score: Optional[int] = None
    value_verdict: str = ""
    watch_recommendation: str = ""
    creator_positioning: str = ""
    motivations: list[dict[str, Any]] = field(default_factory=list)
    key_takeaways: list[str] = field(default_factory=list)
    caveats: list[str] = field(default_factory=list)
    markdown_path: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any], markdown_path: str = "") -> "InsightReport":
        return cls(
            content_style=str(data.get("content_style") or "").strip(),
            tldr=str(data.get("tldr") or "").strip(),
            value_score=data.get("value_score"),
            value_verdict=str(data.get("value_verdict") or "").strip(),
            watch_recommendation=str(data.get("watch_recommendation") or "").strip(),
            creator_positioning=str(data.get("creator_positioning") or "").strip(),
            motivations=list(data.get("motivations") or []),
            key_takeaways=list(data.get("key_takeaways") or []),
            caveats=list(data.get("caveats") or []),
            markdown_path=markdown_path,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "content_style": self.content_style,
            "tldr": self.tldr,
            "value_score": self.value_score,
            "value_verdict": self.value_verdict,
            "watch_recommendation": self.watch_recommendation,
            "creator_positioning": self.creator_positioning,
            "motivations": self.motivations,
            "key_takeaways": self.key_takeaways,
            "caveats": self.caveats,
        }
