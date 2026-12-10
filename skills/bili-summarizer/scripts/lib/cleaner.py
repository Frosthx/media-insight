"""Compatibility shim: canonical implementation lives in ``core.cleaner``."""

from core.cleaner import *  # noqa: F401, F403
from core.cleaner import _clean_cue_text, _dedupe_cues, _join_texts  # noqa: F401
