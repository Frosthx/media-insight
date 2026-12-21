"""Local Apple Silicon ASR transcription via mlx-whisper."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional

from core.media_cache import default_media_cache_dir, get_or_download_media, media_cache_key

from .base import Transcriber

_MLX_TRANSCRIBE_LOCK = threading.Lock()
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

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


def _find_cached_hf_snapshot(model_repo: str) -> Optional[Path]:
    """Return local HF snapshot directory if model config & weights are already cached."""
    if not model_repo or Path(model_repo).expanduser().is_dir():
        return Path(model_repo).expanduser() if model_repo else None
    cache_key = "models--" + model_repo.replace("/", "--")
    hub_cache = os.environ.get("HF_HUB_CACHE")
    if hub_cache:
        hub_root = Path(hub_cache).expanduser()
    elif os.environ.get("HF_HOME"):
        hub_root = Path(os.environ["HF_HOME"]).expanduser() / "hub"
    else:
        hub_root = Path.home() / ".cache" / "huggingface" / "hub"
    snapshots_dir = hub_root / cache_key / "snapshots"
    if not snapshots_dir.is_dir():
        return None
    weight_names = ("weights.safetensors", "model.safetensors", "weights.npz")
    candidates = sorted(
        (p for p in snapshots_dir.iterdir() if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for snap in candidates:
        if (snap / "config.json").is_file() and any((snap / w).is_file() for w in weight_names):
            return snap
    return None


def _ensure_hf_endpoint(model_repo: str) -> None:
    """Use offline mode when model is already cached; otherwise auto-fallback to hf-mirror.com."""
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    if _find_cached_hf_snapshot(model_repo) is not None:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        return
    if os.environ.get("HF_ENDPOINT"):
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


def _fmt_mmss(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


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


def _terminate_proc_group(proc: subprocess.Popen[str], grace_seconds: float = 2.0) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_mlx_transcribe_subprocess(
    audio_path: Path,
    model_repo: str,
    language: Optional[str],
    initial_prompt: Optional[str],
    duration_seconds: Optional[float] = None,
    is_canceled: Optional[Callable[[], bool]] = None,
    on_pid: Optional[Callable[[Optional[int]], None]] = None,
    on_progress: Optional[Callable[[int, float, float], None]] = None,
    stall_timeout_sec: Optional[float] = None,
) -> dict[str, Any]:
    """Run mlx_whisper.transcribe in an isolated short-lived subprocess so macOS
    reclaims 100% of Metal IOAccelerator VRAM when transcription finishes."""
    if importlib.util.find_spec("mlx_whisper") is None:
        raise RuntimeError(
            "未安装 mlx-whisper，无法运行本地 Apple Silicon ASR。请在项目根目录执行: uv add mlx-whisper"
        )

    req_path: Optional[Path] = None
    res_path: Optional[Path] = None
    proc: Optional[subprocess.Popen[str]] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="mi_asr_req_",
            suffix=".json",
            delete=False,
        ) as req_f:
            json.dump(
                {
                    "audio_path": str(audio_path.resolve()),
                    "model_repo": model_repo,
                    "language": language,
                    "initial_prompt": initial_prompt,
                },
                req_f,
                ensure_ascii=False,
            )
            req_path = Path(req_f.name)

        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="mi_asr_res_",
            suffix=".json",
            delete=False,
        ) as res_f:
            res_path = Path(res_f.name)

        worker_env = dict(os.environ)
        existing_py = worker_env.get("PYTHONPATH", "")
        py_parts = [p for p in existing_py.split(os.pathsep) if p]
        root_str = str(_PROJECT_ROOT)
        if root_str not in py_parts:
            py_parts.insert(0, root_str)
        worker_env["PYTHONPATH"] = os.pathsep.join(py_parts)
        worker_env["PYTHONUNBUFFERED"] = "1"

        cmd = [
            sys.executable,
            "-m",
            "core.transcribers.mlx_asr",
            "--worker",
            str(req_path),
            str(res_path),
        ]
        timeout_sec = max(900.0, min(3600.0, float(duration_seconds or 0.0) * 2.0 + 300.0))
        if stall_timeout_sec is None:
            env_stall = (os.environ.get("MEDIA_INSIGHT_ASR_STALL_TIMEOUT") or "").strip()
            try:
                stall_timeout = float(env_stall) if env_stall else 600.0
            except ValueError:
                stall_timeout = 600.0
        else:
            stall_timeout = float(stall_timeout_sec)
        start_mono = time.monotonic()

        proc = subprocess.Popen(
            cmd,
            cwd=root_str,
            env=worker_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        if on_pid is not None:
            on_pid(proc.pid)

        stdout_tail: list[str] = []
        stderr_tail: list[str] = []
        progress_lock = threading.Lock()
        progress_state: dict[str, float] = {
            "last_mono": start_mono,
            "done_sec": -1.0,
            "pct": -1.0,
        }

        def _drain_stdout() -> None:
            assert proc is not None and proc.stdout is not None
            try:
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if not line:
                        continue
                    if line.startswith("{") and '"type"' in line:
                        try:
                            ev = json.loads(line)
                            if isinstance(ev, dict) and ev.get("type") == "progress":
                                pct_v = int(ev.get("pct") or 0)
                                done_v = float(ev.get("done_sec") or 0.0)
                                total_v = float(ev.get("total_sec") or 0.0)
                                with progress_lock:
                                    if done_v > progress_state["done_sec"] or pct_v > progress_state["pct"]:
                                        progress_state["last_mono"] = time.monotonic()
                                        progress_state["done_sec"] = max(progress_state["done_sec"], done_v)
                                        progress_state["pct"] = max(progress_state["pct"], float(pct_v))
                                if on_progress is not None:
                                    on_progress(pct_v, done_v, total_v)
                                continue
                        except (ValueError, TypeError):
                            pass
                    stdout_tail.append(line)
                    if len(stdout_tail) > 40:
                        del stdout_tail[: len(stdout_tail) - 40]
            except OSError:
                pass

        def _drain_stderr() -> None:
            assert proc is not None and proc.stderr is not None
            try:
                for raw_line in proc.stderr:
                    line = raw_line.strip()
                    if not line:
                        continue
                    stderr_tail.append(line)
                    if len(stderr_tail) > 60:
                        del stderr_tail[: len(stderr_tail) - 60]
            except OSError:
                pass

        t_out = threading.Thread(target=_drain_stdout, name="mlx-asr-stdout", daemon=True)
        t_err = threading.Thread(target=_drain_stderr, name="mlx-asr-stderr", daemon=True)
        t_out.start()
        t_err.start()

        while True:
            if is_canceled and is_canceled():
                _terminate_proc_group(proc)
                raise RuntimeError("用户已中止本地 ASR 任务")
            try:
                proc.wait(timeout=0.4)
                break
            except subprocess.TimeoutExpired:
                now = time.monotonic()
                if (now - start_mono) >= timeout_sec:
                    _terminate_proc_group(proc)
                    raise RuntimeError(f"本地 ASR 子进程超时 (>{int(timeout_sec)}s)")
                if stall_timeout > 0:
                    with progress_lock:
                        idle_s = now - progress_state["last_mono"]
                        stuck_pct = int(progress_state["pct"])
                    if idle_s >= stall_timeout:
                        _terminate_proc_group(proc)
                        pct_hint = f"，停滞在 {stuck_pct}%" if stuck_pct >= 0 else "，尚未产出进度"
                        raise RuntimeError(f"本地 ASR 进度停滞超时（>{int(stall_timeout)}s 无进展{pct_hint}）")

        t_out.join(timeout=3.0)
        t_err.join(timeout=3.0)
        if proc.returncode != 0:
            err = ("\n".join(stderr_tail) or "\n".join(stdout_tail) or "").strip()
            raise RuntimeError(f"本地 ASR 子进程失败 (exit={proc.returncode}): {err[-600:]}")

        if not res_path.is_file() or res_path.stat().st_size == 0:
            raise RuntimeError("本地 ASR 子进程未输出有效结果文件。")
        return json.loads(res_path.read_text(encoding="utf-8"))
    finally:
        if on_pid is not None:
            on_pid(None)
        if proc is not None and proc.poll() is None:
            _terminate_proc_group(proc)
        if req_path is not None:
            req_path.unlink(missing_ok=True)
        if res_path is not None:
            res_path.unlink(missing_ok=True)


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
        live_progress_cb: Optional[Callable[[str], None]] = None,
        is_canceled: Optional[Callable[[], bool]] = None,
        on_pid: Optional[Callable[[Optional[int]], None]] = None,
    ) -> tuple[Path, dict[str, Any]]:
        ensure_ffmpeg()
        _ensure_hf_endpoint(self.model_repo)

        t0 = time.monotonic()
        if progress_cb:
            progress_cb(f"正在使用 {self.model_repo.split('/')[-1]} 进行本地语音识别...")

        last_live_mono = 0.0
        last_live_pct = -1
        next_milestone = 20

        def _handle_progress(pct: int, done_sec: float, total_sec: float) -> None:
            nonlocal last_live_mono, last_live_pct, next_milestone
            pct_clamped = max(0, min(99, int(pct)))
            now = time.monotonic()
            dur_txt = f"（{_fmt_mmss(done_sec)} / {_fmt_mmss(total_sec)}）" if total_sec > 0 else ""

            crossed_milestone = False
            while next_milestone <= 80 and pct_clamped >= next_milestone:
                crossed_milestone = True
                if progress_cb:
                    progress_cb(f"本地 ASR 进度 {next_milestone}%{dur_txt}")
                next_milestone += 20

            if live_progress_cb and pct_clamped >= 1:
                pct_delta = pct_clamped - last_live_pct
                if crossed_milestone or (pct_delta >= 2 and (last_live_pct < 0 or (now - last_live_mono) >= 12.0)) or (last_live_pct < 0 and pct_clamped >= 1):
                    last_live_mono = now
                    last_live_pct = pct_clamped
                    live_progress_cb(f"本地转写中 {pct_clamped}%{dur_txt}")

        with _MLX_TRANSCRIBE_LOCK:
            result = _run_mlx_transcribe_subprocess(
                audio_path=audio_path,
                model_repo=self.model_repo,
                language=language,
                initial_prompt=initial_prompt,
                duration_seconds=duration_seconds,
                is_canceled=is_canceled,
                on_pid=on_pid,
                on_progress=_handle_progress if (live_progress_cb or progress_cb) else None,
            )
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


def _install_worker_progress_tqdm(transcribe_mod: Any) -> None:
    """Scope progress capture strictly to mlx_whisper.transcribe's frame progress bar."""
    orig_tqdm_mod = getattr(transcribe_mod, "tqdm", None)
    orig_tqdm_cls = getattr(orig_tqdm_mod, "tqdm", None) if orig_tqdm_mod is not None else None
    if orig_tqdm_cls is None:
        return

    class _SilentFrameProgressBar:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.total = float(kwargs.get("total") or 0.0)
            self.disable = bool(kwargs.get("disable", False))
            self.n = 0.0
            self._last_pct = -1
            self._last_n = -1.0
            self._last_emit = 0.0

        def __enter__(self) -> "_SilentFrameProgressBar":
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

        def update(self, n: float = 1.0) -> None:
            if n:
                self.n += float(n)
            if self.disable or self.total <= 0:
                return
            pct = max(0, min(99, int((self.n / self.total) * 100.0)))
            now = time.monotonic()
            hit_milestone = (pct // 20) > max(0, self._last_pct // 20) and pct >= 20
            first_tick = self._last_pct < 0 and pct >= 1
            heartbeat_advance = self.n > self._last_n and (now - self._last_emit) >= 30.0
            if hit_milestone or first_tick or heartbeat_advance or (pct >= self._last_pct + 2 and (now - self._last_emit) >= 2.0):
                self._last_pct = pct
                self._last_n = self.n
                self._last_emit = now
                if hit_milestone:
                    try:
                        import mlx.core as mx  # type: ignore[import-untyped]

                        if hasattr(mx, "clear_cache"):
                            mx.clear_cache()
                    except Exception:  # noqa: BLE001
                        pass
                # Whisper uses HOP_LENGTH=160, SAMPLE_RATE=16000 => 100 mel frames / second
                done_sec = round(self.n / 100.0, 1)
                total_sec = round(self.total / 100.0, 1)
                print(
                    json.dumps(
                        {"type": "progress", "pct": pct, "done_sec": done_sec, "total_sec": total_sec},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

        def close(self) -> None:
            return None

    class _ScopedTqdmProxy:
        def tqdm(self, *args: Any, **kwargs: Any) -> Any:
            if kwargs.get("unit") == "frames" and kwargs.get("total"):
                return _SilentFrameProgressBar(*args, **kwargs)
            return orig_tqdm_cls(*args, **kwargs)

        def __getattr__(self, name: str) -> Any:
            return getattr(orig_tqdm_mod, name)

    transcribe_mod.tqdm = _ScopedTqdmProxy()


def _worker_main(req_file: Path, res_file: Path) -> int:
    """Isolated worker entrypoint executed in a short-lived subprocess."""
    ensure_brew_in_path()
    req = json.loads(req_file.read_text(encoding="utf-8"))
    model_repo = str(req.get("model_repo") or DEFAULT_ASR_MODEL).strip()
    _ensure_hf_endpoint(model_repo)

    # Cap MLX Metal cache to 2 GiB so multi-hour audio files don't balloon VRAM to 10+ GiB
    try:
        import mlx.core as mx  # type: ignore[import-untyped]

        if hasattr(mx, "set_cache_limit"):
            mx.set_cache_limit(2 * 1024 * 1024 * 1024)
    except Exception:  # noqa: BLE001
        pass

    import mlx_whisper  # type: ignore[import-untyped]

    try:
        transcribe_mod = importlib.import_module("mlx_whisper.transcribe")
        _install_worker_progress_tqdm(transcribe_mod)
    except Exception:  # noqa: BLE001
        pass

    local_snap = _find_cached_hf_snapshot(model_repo)
    resolved_model = str(local_snap) if local_snap is not None else model_repo

    kwargs: dict[str, Any] = {
        "path_or_hf_repo": resolved_model,
        "condition_on_previous_text": False,
        "verbose": False,
    }
    language = req.get("language")
    if isinstance(language, str) and language.strip() and language.strip().lower() != "auto":
        kwargs["language"] = language.strip()
    initial_prompt = req.get("initial_prompt")
    if isinstance(initial_prompt, str) and initial_prompt.strip():
        kwargs["initial_prompt"] = initial_prompt

    result = mlx_whisper.transcribe(str(req["audio_path"]), **kwargs)
    slim_segments = [
        {
            "start": s.get("start"),
            "end": s.get("end"),
            "text": s.get("text"),
            "no_speech_prob": s.get("no_speech_prob"),
            "compression_ratio": s.get("compression_ratio"),
        }
        for s in (result.get("segments") or [])
        if isinstance(s, dict)
    ]
    res_file.write_text(
        json.dumps(
            {
                "language": str(result.get("language") or ""),
                "segments": slim_segments,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        raise SystemExit(_worker_main(Path(sys.argv[2]), Path(sys.argv[3])))
    raise SystemExit("Usage: python -m core.transcribers.mlx_asr --worker <req.json> <res.json>")
