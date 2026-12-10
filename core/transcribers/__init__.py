"""Local and cloud transcription engines + visual OCR helpers."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from .asr import (
    ASRNotImplementedError,
    BaseASRProvider,
    MlxWhisperASRProvider,
    UnimplementedASRProvider,
    get_asr_provider,
)
from .base import Transcriber
from .mlx_asr import (
    MlxWhisperTranscriber,
    build_asr_initial_prompt,
    download_audio_for_asr,
    infer_asr_language_and_prompt,
)
from .vision_ocr import build_ocr_notes_from_frames, extract_video_ocr, scan_video_ocr_raw

TRANSCRIPT_SOURCE_LABELS: dict[str, str] = {
    "bili_ai": "B站AI字幕",
    "bili_cc": "B站CC字幕",
    "bili_ai+ocr": "B站AI字幕 + 画面OCR",
    "bili_cc+ocr": "B站CC字幕 + 画面OCR",
    "local_asr": "本地ASR",
    "local_asr+ocr": "本地ASR + 画面OCR",
    "ocr_only": "画面OCR",
}


def detect_subtitle_source(subtitle_path: Optional[Path]) -> str:
    """Classify a downloaded/generated raw subtitle file into canonical transcript_source."""
    if not subtitle_path:
        return ""
    name = subtitle_path.name.lower()
    if ".asr." in name:
        return "local_asr"
    if ".ai-" in name or ".ai." in name:
        return "bili_ai"
    return "bili_cc"


def combine_transcript_source(base_source: str, used_ocr: bool) -> str:
    """Combine a base text source with optional OCR visual track."""
    base = (base_source or "").strip()
    if not used_ocr:
        return base
    if not base:
        return "ocr_only"
    if base.endswith("+ocr") or base == "ocr_only":
        return base
    return f"{base}+ocr"


def infer_transcript_source(task_dir: Optional[Path], explicit: Optional[str] = None) -> str:
    """Resolve transcript_source from explicit value, metadata.json, or raw files on disk."""
    if explicit and explicit.strip():
        return explicit.strip()
    if not task_dir or not task_dir.is_dir():
        return ""

    # Check raw_sub.* files
    raw_subs = sorted(
        p for p in task_dir.glob("raw_sub.*") if p.is_file() and p.stat().st_size > 0
    )
    base = ""
    if raw_subs:
        # Prefer non-asr only if no explicit record; otherwise pick first valid
        preferred = sorted(raw_subs, key=lambda p: (".asr." in p.name.lower(), p.name))
        base = detect_subtitle_source(preferred[0])

    ocr_file = task_dir / "ocr_notes.txt"
    has_ocr = ocr_file.is_file() and ocr_file.stat().st_size > 0
    return combine_transcript_source(base, has_ocr)


__all__ = [
    "ASRNotImplementedError",
    "BaseASRProvider",
    "MlxWhisperASRProvider",
    "MlxWhisperTranscriber",
    "TRANSCRIPT_SOURCE_LABELS",
    "Transcriber",
    "UnimplementedASRProvider",
    "build_asr_initial_prompt",
    "build_ocr_notes_from_frames",
    "combine_transcript_source",
    "detect_subtitle_source",
    "download_audio_for_asr",
    "extract_video_ocr",
    "get_asr_provider",
    "infer_asr_language_and_prompt",
    "infer_transcript_source",
    "scan_video_ocr_raw",
]
