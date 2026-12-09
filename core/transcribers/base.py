"""Abstract interface for local and cloud ASR transcription engines."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class Transcriber(ABC):
    """Convert an audio/video file into a timestamped transcript."""

    name: str = "base"

    @abstractmethod
    def transcribe(self, audio_path: Path, output_dir: Path, language: str = "zh") -> Path:
        """Transcribe audio_path and return the path to a timestamped transcript file."""
