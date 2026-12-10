"""Local Apple Silicon ASR transcription via mlx-whisper."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from core.media_cache import default_media_cache_dir, get_or_download_media, media_cache_key

from .base import Transcriber

_MLX_TRANSCRIBE_LOCK = threading.Lock()

DEFAULT_ASR_MODEL = os.getenv(
    "MEDIA_INSIGHT_ASR_MODEL",
    "mlx-community/whisper-large-v3-turbo",
)

AUDIO_EXTS = {".m4a", ".mp3", ".opus", ".ogg", ".webm", ".wav", ".aac", ".flac", ".mp4"}


def ensure_brew_in_path() -> None:
    """Ensure Homebrew bin dirs are in PATH (critical under macOS launchd)."""
    current = os.environ.get("PATH", "")
    parts = current.split(":") if current else []
    for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
        if extra not in parts and Path(extra).is_dir():
            parts.insert(0, extra)
    os.environ["PATH"] = ":".join(parts)


def ensure_ffmpeg() -> str:
    ensure_brew_in_path()
    binary = shutil.which("ffmpeg")
    if not binary:
        raise RuntimeError(
            "未找到 ffmpeg，本地 ASR 与画面 OCR 需要 ffmpeg。请运行: brew install ffmpeg"
        )
    return binary


def _ensure_hf_endpoint(model_repo: str) -> None:
    """Auto-fallback to hf-mirror.com if huggingface.co is unreachable and model isn't cached."""
    if os.environ.get("HF_ENDPOINT"):
        return
    cache_key = "models--" + model_repo.replace("/", "--")
    hub_cache = os.environ.get("HF_HUB_CACHE")
    if hub_cache:
        hub_root = Path(hub_cache).expanduser()
    elif os.environ.get("HF_HOME"):
        hub_root = Path(os.environ["HF_HOME"]).expanduser() / "hub"
    else:
        hub_root = Path.home() / ".cache" / "huggingface" / "hub"
    cache_dir = hub_root / cache_key / "snapshots"
    if cache_dir.is_dir() and any(cache_dir.iterdir()):
        return
    try:
        req = urllib.request.Request("https://huggingface.co/api/models", method="HEAD")
        with urllib.request.urlopen(req, timeout=2.5):
            return
    except Exception:  # noqa: BLE001
        mirror = "https://hf-mirror.com"
        os.environ["HF_ENDPOINT"] = mirror
        # huggingface_hub reads ENDPOINT at import time; patch it directly if already imported
        hf_const = sys.modules.get("huggingface_hub.constants")
        if hf_const is not None and hasattr(hf_const, "ENDPOINT"):
            setattr(hf_const, "ENDPOINT", mirror)


_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_OR_KANA_RE = re.compile(r"[A-Za-z\u3040-\u30ff]")


def infer_asr_language_and_prompt(metadata: Optional[dict[str, Any]] = None) -> tuple[Optional[str], Optional[str]]:
    """Choose 'zh' + Chinese prompt when metadata looks Chinese; otherwise let Whisper auto-detect."""
    if not metadata:
        return "zh", build_asr_initial_prompt(None)
    sample = " ".join(
        [
            str(metadata.get("title") or ""),
            str(metadata.get("description") or "")[:200],
            " ".join(str(t) for t in (metadata.get("tags") or [])[:8]),
        ]
    )
    cjk_count = len(_CJK_CHAR_RE.findall(sample))
    other_count = len(_LATIN_OR_KANA_RE.findall(sample))
    # Purely non-CJK videos (e.g. raw English/Japanese uploads) should auto-detect language
    if cjk_count == 0 and other_count >= 6:
        return None, None
    return "zh", build_asr_initial_prompt(metadata)


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def build_asr_initial_prompt(metadata: Optional[dict[str, Any]] = None) -> str:
    """Build a concise Simplified Chinese prompt anchoring proper nouns from video metadata."""
    if not metadata:
        return "以下为简体中文视频解说内容，请使用标准简体中文和常用标点输出。"
    title = str(metadata.get("title") or "").strip()
    author = str(metadata.get("author") or "").strip()
    tags = [str(t).strip() for t in (metadata.get("tags") or []) if str(t).strip()][:8]
    pieces = ["以下为简体中文视频解说，请使用简体中文输出。"]
    if title:
        pieces.append(f"标题：{title}。")
    if author:
        pieces.append(f"UP主：{author}。")
    if tags:
        pieces.append(f"关键词：{'、'.join(tags)}。")
    return "".join(pieces)


def download_audio_for_asr(
    url: str,
    task_dir: Path,
    cookies: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    bvid: Optional[str] = None,
    part: int = 1,
) -> tuple[Path, bool]:
    """Acquire audio-only stream via shared single-flight media cache.

    Returns:
        (audio_file_path, cache_hit)
    """
    ensure_brew_in_path()
    yt_dlp = shutil.which("yt-dlp")
    if not yt_dlp:
        raise RuntimeError("未找到 yt-dlp，无法下载音频。")

    target_cache_dir = cache_dir or default_media_cache_dir()
    key = media_cache_key(bvid=bvid, part=part, fallback_url=url)

    def _download(staging_dir: Path) -> Path:
        fmt_selector = (
            "bestaudio[ext=m4a][url!*=mcdn.bilivideo.cn]"
            "/bestaudio[url!*=mcdn.bilivideo.cn]"
            "/bestaudio[ext=m4a]/bestaudio/best"
        )
        base_cmd = [
            yt_dlp,
            "-4",
            "--socket-timeout",
            "20",
            "--retries",
            "3",
            "--fragment-retries",
            "3",
            "-f",
            fmt_selector,
            "--no-playlist",
            "--no-warnings",
            "--output",
            str(staging_dir / "audio.%(ext)s"),
        ]
        if cookies and Path(cookies).expanduser().is_file():
            base_cmd.extend(["--cookies", str(Path(cookies).expanduser())])
        elif cookies_from_browser and cookies_from_browser.lower() not in {"none", "off", "false"}:
            base_cmd.extend(["--cookies-from-browser", cookies_from_browser])
        base_cmd.extend(["--", url])

        last_err = ""
        for attempt in range(2):
            for stale in staging_dir.glob("audio.*"):
                stale.unlink(missing_ok=True)
            try:
                proc = subprocess.run(base_cmd, capture_output=True, text=True, timeout=600)
            except subprocess.TimeoutExpired:
                last_err = "yt-dlp 下载音频超时 (>600s)"
                if attempt == 0:
                    continue
                break
            candidates = [
                p
                for p in staging_dir.glob("audio.*")
                if p.is_file()
                and p.suffix.lower() in AUDIO_EXTS
                and not p.name.endswith(".part")
                and p.stat().st_size > 0
            ]
            if proc.returncode == 0 and candidates:
                candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
                return candidates[0]
            last_err = (proc.stderr or proc.stdout).strip() or f"exit={proc.returncode}"
            if attempt == 0 and ("timed out" in last_err.lower() or "mcdn" in last_err.lower()):
                continue
            break

        raise RuntimeError(f"yt-dlp 下载音频失败:\n{last_err}")

    return get_or_download_media(
        cache_dir=target_cache_dir,
        cache_key=key,
        kind="audio",
        valid_exts=AUDIO_EXTS,
        downloader=_download,
    )


class MlxWhisperTranscriber(Transcriber):
    """Apple Silicon MLX Whisper transcriber outputting standard .srt files."""

    name = "mlx_whisper"

    def __init__(self, model_repo: Optional[str] = None) -> None:
        self.model_repo = (model_repo or DEFAULT_ASR_MODEL).strip()

    def transcribe(
        self,
        audio_path: Path,
        output_dir: Path,
        language: str = "zh",
        initial_prompt: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> Path:
        srt_path, _ = self.transcribe_with_stats(
            audio_path=audio_path,
            output_dir=output_dir,
            language=language,
            initial_prompt=initial_prompt,
            duration_seconds=duration_seconds,
            progress_cb=progress_cb,
        )
        return srt_path

    def transcribe_with_stats(
        self,
        audio_path: Path,
        output_dir: Path,
        language: Optional[str] = "zh",
        initial_prompt: Optional[str] = None,
        duration_seconds: Optional[float] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> tuple[Path, dict[str, Any]]:
        ensure_ffmpeg()
        _ensure_hf_endpoint(self.model_repo)
        try:
            import mlx_whisper  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RuntimeError(
                "未安装 mlx-whisper，无法运行本地 Apple Silicon ASR。请在项目根目录执行: uv add mlx-whisper"
            ) from exc

        t0 = time.monotonic()
        if progress_cb:
            progress_cb(f"正在使用 {self.model_repo.split('/')[-1]} 进行本地语音识别...")

        kwargs: dict[str, Any] = {
            "path_or_hf_repo": self.model_repo,
            "condition_on_previous_text": False,
            "verbose": False,
        }
        if language and language.lower() != "auto":
            kwargs["language"] = language
        if initial_prompt:
            kwargs["initial_prompt"] = initial_prompt

        with _MLX_TRANSCRIBE_LOCK:
            try:
                result = mlx_whisper.transcribe(str(audio_path), **kwargs)
            finally:
                try:
                    import mlx.core as mx  # type: ignore[import-untyped]

                    if hasattr(mx, "clear_cache"):
                        mx.clear_cache()
                    elif hasattr(mx, "metal") and hasattr(mx.metal, "clear_cache"):
                        mx.metal.clear_cache()
                except Exception:  # noqa: BLE001
                    pass
        segments = result.get("segments") or []

        srt_entries: list[str] = []
        speech_seconds = 0.0
        total_chars = 0
        last_text = ""
        repeat_streak = 0

        for seg in segments:
            text = str(seg.get("text") or "").strip()
            if not text:
                continue
            no_speech = float(seg.get("no_speech_prob") or 0.0)
            comp_ratio = float(seg.get("compression_ratio") or 0.0)
            if no_speech > 0.88 and len(text) <= 8:
                continue
            if comp_ratio > 2.8 and len(text) > 20:
                continue
            # Suppress identical Whisper loop hallucinations (>2 consecutive repeats)
            if text == last_text:
                repeat_streak += 1
                if repeat_streak >= 2:
                    continue
            else:
                last_text = text
                repeat_streak = 0

            start = max(0.0, float(seg.get("start") or 0.0))
            end = max(start + 0.2, float(seg.get("end") or (start + 1.0)))
            speech_seconds += max(0.0, end - start)
            total_chars += len(text)
            idx = len(srt_entries) + 1
            srt_entries.append(
                f"{idx}\n{_format_srt_timestamp(start)} --> {_format_srt_timestamp(end)}\n{text}\n"
            )

        srt_path = output_dir / "raw_sub.asr.srt"
        srt_path.write_text("\n".join(srt_entries), encoding="utf-8")

        elapsed = round(time.monotonic() - t0, 2)
        total_dur = float(duration_seconds or 0.0)
        if total_dur <= 0 and segments:
            total_dur = max(float(s.get("end") or 0.0) for s in segments)
        speech_ratio = round(min(1.0, speech_seconds / total_dur), 3) if total_dur > 0 else 0.0

        stats = {
            "provider": self.name,
            "model": self.model_repo,
            "detected_language": str(result.get("language") or language or ""),
            "segments": len(srt_entries),
            "char_count": total_chars,
            "speech_seconds": round(speech_seconds, 1),
            "speech_ratio": speech_ratio,
            "elapsed_seconds": elapsed,
        }
        return srt_path, stats
