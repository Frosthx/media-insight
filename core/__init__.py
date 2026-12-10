"""Core domain models and extensible pipeline abstractions for media-insight."""

__version__ = "0.2.0"

from .models import (
    CommunitySignals,
    ContentItem,
    ContentType,
    CreatorProfile,
    InsightReport,
)

__all__ = [
    "__version__",
    "CommunitySignals",
    "ContentItem",
    "ContentType",
    "CreatorProfile",
    "InsightReport",
]
