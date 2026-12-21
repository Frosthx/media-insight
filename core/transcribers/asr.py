"""ASR (Speech-to-Text) fallback providers for videos without platform subtitles."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Optional


class ASRNotImplementedError(NotImplementedError):
    """Raised when a video has no subtitles and no ASR provider is configured."""


class BaseASRProvider(ABC):
    """Abstract interface for speech-to-text fallback providers."""

    name: str = "base"

    @abstractmethod
    def transcribe(
        self,
        url: str,
        task_dir: Path,
        metadata: dict[str, Any],
        cookies: Optional[str] = None,
        cookies_from_browser: Optional[str] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        live_progress_cb: Optional[Callable[[str], None]] = None,
        cache_dir: Optional[Path] = None,
        is_canceled: Optional[Callable[[], bool]] = None,
        on_pid: Optional[Callable[[Optional[int]], None]] = None,
    ) -> tuple[Path, dict[str, Any]]:
        """Acquire cached audio and return (srt_path, stats_dict)."""


class UnimplementedASRProvider(BaseASRProvider):
    """Placeholder provider used when ASR is explicitly disabled."""

    name = "unimplemented"

    def transcribe(
        self,
        url: str,
        task_dir: Path,
        metadata: dict[str, Any],
        cookies: Optional[str] = None,
        cookies_from_browser: Optional[str] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        live_progress_cb: Optional[Callable[[str], None]] = None,
        cache_dir: Optional[Path] = None,
        is_canceled: Optional[Callable[[], bool]] = None,
        on_pid: Optional[Callable[[Optional[int]], None]] = None,
    ) -> tuple[Path, dict[str, Any]]:
        bvid = metadata.get("bvid", "unknown")
        raise ASRNotImplementedError(
            f"视频 {bvid} 未检测到可用字幕（CC / AI 字幕），且本地 ASR 已禁用。\n"
            f"元数据已保留在: {task_dir / 'metadata.json'}"
        )


class MlxWhisperASRProvider(BaseASRProvider):
    """Local Apple Silicon MLX Whisper ASR fallback backed by shared media cache."""

    name = "mlx_whisper"

    def __init__(self, model_repo: Optional[str] = None) -> None:
        self.model_repo = model_repo

    def transcribe(
        self,
        url: str,
        task_dir: Path,
        metadata: dict[str, Any],
        cookies: Optional[str] = None,
        cookies_from_browser: Optional[str] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        live_progress_cb: Optional[Callable[[str], None]] = None,
        cache_dir: Optional[Path] = None,
        is_canceled: Optional[Callable[[], bool]] = None,
        on_pid: Optional[Callable[[Optional[int]], None]] = None,
    ) -> tuple[Path, dict[str, Any]]:
        from core.media_cache import hold_media_lease, media_cache_key
        from core.transcribers.mlx_asr import (
            MlxWhisperTranscriber,
            download_audio_for_asr,
            infer_asr_language_and_prompt,
        )

        part_num = int(metadata.get("part") or 1)
        cache_key = media_cache_key(bvid=metadata.get("bvid"), part=part_num, fallback_url=url)
        with hold_media_lease(cache_key):
            if progress_cb:
                progress_cb("无平台字幕，正在获取音频流进行本地 ASR...")
            audio_path, cache_hit = download_audio_for_asr(
                url=url,
                task_dir=task_dir,
                cookies=cookies,
                cookies_from_browser=cookies_from_browser,
                cache_dir=cache_dir,
                bvid=metadata.get("bvid"),
                part=part_num,
            )
            if progress_cb and cache_hit:
                progress_cb("命中音频本地缓存，跳过重复下载，开始本地 ASR...")
            transcriber = MlxWhisperTranscriber(model_repo=self.model_repo)
            language, initial_prompt = infer_asr_language_and_prompt(metadata)
            srt_path, stats = transcriber.transcribe_with_stats(
                audio_path=audio_path,
                output_dir=task_dir,
                language=language,
                initial_prompt=initial_prompt,
                duration_seconds=metadata.get("duration_seconds"),
                progress_cb=progress_cb,
                live_progress_cb=live_progress_cb,
                is_canceled=is_canceled,
                on_pid=on_pid,
            )
            stats["audio_cache_hit"] = cache_hit
            return srt_path, stats


def get_asr_provider(provider_name: str = "mlx_whisper") -> BaseASRProvider:
    """Factory returning the configured ASR provider."""
    providers: dict[str, type[BaseASRProvider]] = {
        "mlx_whisper": MlxWhisperASRProvider,
        "unimplemented": UnimplementedASRProvider,
    }
    cls = providers.get(provider_name)
    if cls is None:
        supported = ", ".join(sorted(providers.keys()))
        raise ValueError(
            f"Unsupported ASR provider '{provider_name}'. Supported: {supported}"
        )
    return cls()
