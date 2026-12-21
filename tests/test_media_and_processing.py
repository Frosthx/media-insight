"""Tests for media cache leases, OCR merging/budgeting, ASR language inference, cleaner, writer, taxonomy, and runners."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from core.cleaner import _clean_cue_text, _join_texts
from core.media_cache import cleanup_expired_media, hold_media_lease
from core.runners import SUPPORTED_CLIS, build_instruction
from core.taxonomy import normalize_and_register_style
from core.transcribers import combine_transcript_source, infer_transcript_source
from core.transcribers.mlx_asr import infer_asr_language_and_prompt
from core.transcribers.vision_ocr import (
    _extract_hardsub_line,
    _format_hardsub_transcript,
    _merge_temporal_entries,
    _select_within_budget,
    probe_video_hardsub,
)
from core.writer import load_and_normalize_insight
from server.config import load_settings


def test_media_cache_refcounted_lease_protects_parallel_readers(tmp_path: Path) -> None:
    entry = tmp_path / "BV1lease12345_p1"
    entry.mkdir()
    audio = entry / "audio.m4a"
    audio.write_bytes(b"payload")
    expired_ts = time.time() - 10 * 86400
    os.utime(audio, (expired_ts, expired_ts))
    os.utime(entry, (expired_ts, expired_ts))

    with hold_media_lease(entry.name):
        with hold_media_lease(entry.name):
            pass
        # Outer lease is still active after inner exits
        stats = cleanup_expired_media(tmp_path, ttl_days=3.0)
        assert stats["skipped_active"] == 1
        assert entry.exists()

    stats_after = cleanup_expired_media(tmp_path, ttl_days=3.0)
    assert stats_after["removed_dirs"] == 1
    assert not entry.exists()


def test_ocr_rolling_merge_and_uniform_timeline_budget() -> None:
    # A 24-second static slide should merge into 1 entry instead of repeating every 8s
    slides = [(float(t), "系统架构演进路线 2026") for t in range(0, 26, 2)]
    merged = _merge_temporal_entries(slides)
    assert len(merged) == 1
    assert merged[0][0] == 0.0

    # Uniform downsampling covers beginning, middle, and end within character budget
    entries = [(i * 10.0, "画面字幕", f"条目{i:03d}_" + "文" * 40) for i in range(300)]
    picked = _select_within_budget(entries, max_chars=2000)
    assert sum(len(line) + 1 for line in picked) <= 2000
    assert "条目000_" in picked[0]
    assert "条目299_" in picked[-1]


def test_asr_language_inference() -> None:
    zh_lang, zh_prompt = infer_asr_language_and_prompt({"title": "开源大模型横评", "tags": ["AI"]})
    assert zh_lang == "zh" and zh_prompt is not None

    en_lang, en_prompt = infer_asr_language_and_prompt(
        {"title": "Distributed Consensus Explained", "tags": ["systems", "raft"]}
    )
    assert en_lang is None and en_prompt is None


def test_cleaner_preserves_code_generics_and_braces() -> None:
    cleaned = _clean_cue_text("<i>List<string></i> and {key: val} {\\an8}<00:01.200>done")
    assert cleaned == "List<string> and {key: val} done"
    assert _join_texts(["他说“你好”", "然后出发"]) == "他说“你好”然后出发"


def test_writer_insight_normalization_and_taxonomy_hygiene(tmp_path: Path) -> None:
    ins_file = tmp_path / "insight.json"
    ins_file.write_text(
        "Prefix text\n```json\n"
        + json.dumps(
            {
                "content_style": "**科技评测**",
                "value_score": "7.5/10",
                "key_takeaways": "单条要点字符串不应被按字符拆开",
                "caveats": "单一提醒",
            },
            ensure_ascii=False,
        )
        + "\n```\nSuffix {ignored}",
        encoding="utf-8",
    )
    norm = load_and_normalize_insight(ins_file)
    assert norm is not None
    assert norm["value_score"] == 8
    assert norm["content_style"] == "科技评测"
    assert norm["key_takeaways"] == ["单条要点字符串不应被按字符拆开"]
    assert norm["caveats"] == ["单一提醒"]

    # Bool score must not coerce to 1
    ins_file.write_text(json.dumps({"value_score": True}), encoding="utf-8")
    norm_bool = load_and_normalize_insight(ins_file)
    assert norm_bool is not None and norm_bool["value_score"] is None

    # Taxonomy rejects generic noise
    for noise in ("未知", "其他", "N/A", "**暂无**"):
        assert normalize_and_register_style(noise, data_dir=tmp_path) == ""


def test_runner_is_paseo_only_and_marks_summarize_prompt(tmp_path: Path) -> None:
    assert SUPPORTED_CLIS == ("paseo",)
    inst = build_instruction("summary_auto.md", task_dir=tmp_path, insight_filename="insight.json")
    assert inst.startswith("[MEDIA_INSIGHT_SUMMARIZE]")
    assert "summary_auto.md" in inst
    assert "insight.json" in inst


def test_config_handles_blank_numeric_env_vars(monkeypatch) -> None:
    monkeypatch.setenv("BILI_SERVER_PORT", "")
    monkeypatch.setenv("BILI_TIMEOUT", "   ")
    monkeypatch.setenv("MEDIA_INSIGHT_MEDIA_TTL_DAYS", "")
    settings = load_settings()
    assert settings.port == 8787
    assert settings.timeout == 1800
    assert settings.idle_timeout == 900
    assert settings.ocr_max_duration == 0
    assert settings.media_ttl_days == 3.0


def test_mlx_asr_runs_in_isolated_subprocess_and_supports_cancel(tmp_path: Path, monkeypatch) -> None:
    import sys
    from core.transcribers import mlx_asr

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"RIFF0000WAVE")

    seen_pids: list[int | None] = []

    def _fake_subproc(
        *,
        audio_path: Path,
        model_repo: str,
        language: str | None,
        initial_prompt: str | None,
        duration_seconds: float | None = None,
        is_canceled=None,
        on_pid=None,
        on_progress=None,
    ):
        assert audio_path == audio
        assert "mlx_whisper" not in sys.modules
        if on_pid:
            on_pid(424242)
            on_pid(None)
        if on_progress:
            for pct in (1, 5, 10, 20, 22, 41, 65, 82, 95):
                on_progress(pct, pct * 10.0, 1000.0)
        return {
            "language": "zh",
            "segments": [
                {"start": 0.0, "end": 2.5, "text": "隔离进程测试字幕", "no_speech_prob": 0.05, "compression_ratio": 1.1}
            ],
        }

    monkeypatch.setattr(mlx_asr, "ensure_ffmpeg", lambda: "/opt/homebrew/bin/ffmpeg")
    monkeypatch.setattr(mlx_asr, "_ensure_hf_endpoint", lambda _m: None)
    monkeypatch.setattr(mlx_asr, "_run_mlx_transcribe_subprocess", _fake_subproc)

    log_msgs: list[str] = []
    live_msgs: list[str] = []
    t = mlx_asr.MlxWhisperTranscriber(model_repo="mlx-community/whisper-large-v3-turbo")
    srt_path, stats = t.transcribe_with_stats(
        audio_path=audio,
        output_dir=tmp_path,
        language="zh",
        progress_cb=log_msgs.append,
        live_progress_cb=live_msgs.append,
        on_pid=seen_pids.append,
    )
    assert seen_pids == [424242, None]
    assert srt_path.is_file()
    assert "隔离进程测试字幕" in srt_path.read_text(encoding="utf-8")
    assert stats["segments"] == 1
    assert "mlx_whisper" not in sys.modules
    # Logs only emit start + 20/40/60/80 milestones (no spam)
    milestone_logs = [m for m in log_msgs if "本地 ASR 进度" in m]
    assert len(milestone_logs) == 4
    assert all(f"{p}%" in m for p, m in zip((20, 40, 60, 80), milestone_logs))
    # Live UI progress updates in-place with formatted percentage & timestamps
    assert any("本地转写中 1%" in m for m in live_msgs)
    assert any("本地转写中 82%" in m for m in live_msgs)


def test_mlx_asr_uses_local_hf_snapshot_offline(tmp_path: Path, monkeypatch) -> None:
    from core.transcribers import mlx_asr

    snap = tmp_path / "models--mlx-community--whisper-large-v3-turbo" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    (snap / "config.json").write_text("{}", encoding="utf-8")
    (snap / "weights.safetensors").write_bytes(b"fake")

    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path))
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.delenv("HF_ENDPOINT", raising=False)

    found = mlx_asr._find_cached_hf_snapshot("mlx-community/whisper-large-v3-turbo")
    assert found == snap

    mlx_asr._ensure_hf_endpoint("mlx-community/whisper-large-v3-turbo")
    assert mlx_asr.os.environ.get("HF_HUB_OFFLINE") == "1"
    assert mlx_asr.os.environ.get("HF_HUB_DISABLE_TELEMETRY") == "1"


def test_hardsub_line_extraction_and_transcript_formatting(tmp_path: Path) -> None:
    # Bilingual hardsub in a cropped 960x130 strip: keep Chinese, drop Japanese & watermark
    obs = [
        {"text": "bilibili", "x": 0.85, "y": 0.70, "w": 0.12, "h": 0.18, "conf": 0.99},
        {"text": "食贫道", "x": 0.02, "y": 0.72, "w": 0.08, "h": 0.16, "conf": 0.99},
        # Short 3-char Chinese line has normalized h > w * 2 in a wide cropped strip — must NOT be dropped
        {"text": "明白了", "x": 0.44, "y": 0.36, "w": 0.08, "h": 0.24, "conf": 0.95},
        {"text": "わかりました", "x": 0.40, "y": 0.12, "w": 0.18, "h": 0.18, "conf": 0.98},
        # Full-height narrow vertical artifact should be dropped
        {"text": "竖列噪点", "x": 0.94, "y": 0.05, "w": 0.03, "h": 0.85, "conf": 0.90},
    ]
    line = _extract_hardsub_line(obs, watermarks={"食贫道"})
    assert line == "明白了"

    # Long hardsub transcript must NOT be capped at 8,000 chars
    entries = [(float(i * 5), f"第{i:03d}句纪录片完整硬字幕测试内容。") for i in range(600)]
    formatted = _format_hardsub_transcript(entries, timestamp_interval=30)
    assert formatted.startswith("[00:00]")
    assert "[49:55]" in formatted or "[49:30]" in formatted
    assert len(formatted) > 9000

    # Transcript source helpers recognize hardsub_ocr cleanly
    assert combine_transcript_source("hardsub_ocr", False) == "hardsub_ocr"
    assert combine_transcript_source("hardsub_ocr", True) == "hardsub_ocr"
    (tmp_path / "ocr_bottom_full.txt").write_text("[00:00] 测试\n", encoding="utf-8")
    (tmp_path / "transcript.txt").write_text("[00:00] 测试\n", encoding="utf-8")
    assert infer_transcript_source(tmp_path) == "hardsub_ocr"


def test_probe_video_hardsub_hit_and_reject(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    from core.transcribers import vision_ocr

    fake_video = tmp_path / "video.mp4"
    fake_video.write_bytes(b"fake-mp4")

    # Too short -> immediate negative
    short_res = probe_video_hardsub(fake_video, duration_seconds=45.0, task_dir=tmp_path)
    assert short_res["has_hardsub"] is False
    assert short_res["reason"] == "too_short_or_missing"

    def _fake_ffmpeg(cmd, **_kwargs):
        out_path = Path(cmd[-1])
        out_path.write_bytes(b"jpg")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(vision_ocr, "ensure_ffmpeg", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(vision_ocr, "ensure_vision_ocr_binary", lambda: tmp_path / "vision-ocr")
    monkeypatch.setattr(vision_ocr.subprocess, "run", _fake_ffmpeg)

    # Case 1: Aligned Chinese hardsubs across 10/14 anchors -> matched
    def _ocr_hit(*, frames_dir, **_kwargs):
        files = sorted(frames_dir.glob("probe_*.jpg"))
        results = []
        for idx, fp in enumerate(files):
            a_idx = idx // 2
            if a_idx < 10 and idx % 2 == 0:
                obs = [
                    {"text": "频道水印", "x": 0.02, "y": 0.80, "w": 0.1, "h": 0.12, "conf": 0.99},
                    {"text": f"这是第{a_idx}段纪录片硬字幕台词", "x": 0.2, "y": 0.16, "w": 0.6, "h": 0.18, "conf": 0.95},
                ]
            else:
                obs = [{"text": "频道水印", "x": 0.02, "y": 0.80, "w": 0.1, "h": 0.12, "conf": 0.99}]
            results.append({"file": fp.name, "skipped": False, "obs": obs})
        return results

    monkeypatch.setattr(vision_ocr, "_run_vision_ocr_cmd", _ocr_hit)
    res_hit = probe_video_hardsub(fake_video, duration_seconds=7200.0, task_dir=tmp_path)
    assert res_hit["has_hardsub"] is True
    assert res_hit["hits"] == 10
    assert res_hit["y_align"] == 1.0

    # Case 2: Only static watermark + 2 incidental captions -> rejected
    def _ocr_miss(*, frames_dir, **_kwargs):
        files = sorted(frames_dir.glob("probe_*.jpg"))
        results = []
        for idx, fp in enumerate(files):
            obs = [{"text": "频道水印", "x": 0.02, "y": 0.80, "w": 0.1, "h": 0.12, "conf": 0.99}]
            if idx in (2, 14):
                obs.append({"text": f"偶发底部标注文字{idx}", "x": 0.3, "y": 0.15, "w": 0.4, "h": 0.18, "conf": 0.9})
            results.append({"file": fp.name, "skipped": False, "obs": obs})
        return results

    monkeypatch.setattr(vision_ocr, "_run_vision_ocr_cmd", _ocr_miss)
    res_miss = probe_video_hardsub(fake_video, duration_seconds=7200.0, task_dir=tmp_path)
    assert res_miss["has_hardsub"] is False
    assert res_miss["hits"] == 2


def test_pipeline_hardsub_fast_track_and_quality_fallback(tmp_path: Path, monkeypatch) -> None:
    from core import pipeline
    from core.tracker import TaskTracker

    fake_video = tmp_path / "cached_video.mp4"
    fake_video.write_bytes(b"mp4")
    meta = {"bvid": "BV1test123456", "part": 1, "base_url": "https://www.bilibili.com/video/BV1test123456"}
    cfg = pipeline.PipelineConfig(
        prompts_dir=tmp_path / "prompts",
        media_cache_dir=tmp_path / "cache",
        credentials_dir=tmp_path / "creds",
    )
    hooks = pipeline.PipelineHooks(allocate_task_dir=lambda _b, _p, _t: tmp_path)

    def _make_tracker(d: Path) -> TaskTracker:
        d.mkdir(parents=True, exist_ok=True)
        return TaskTracker(d, bvid="BV1test123456", part=1, cli="paseo", model=None, prompt_name="auto", quiet=True)

    monkeypatch.setattr(pipeline, "download_video_for_ocr", lambda **_k: (fake_video, True))

    # 1) Probe miss -> returns None so pipeline falls back to ASR + full OCR
    tracker_miss = _make_tracker(tmp_path / "t_miss")
    monkeypatch.setattr(
        pipeline,
        "probe_video_hardsub",
        lambda **_k: {"has_hardsub": False, "anchors": 14, "samples": 28, "hits": 1, "hit_ratio": 0.071, "elapsed_seconds": 2.1},
    )
    out_miss = pipeline._try_hardsub_fast_track(
        metadata=meta,
        duration_sec=3600.0,
        task_dir=tmp_path / "t_miss",
        timestamp_interval=30,
        config=cfg,
        tracker=tracker_miss,
        hooks=hooks,
        run_label="test",
    )
    assert out_miss is None

    # 2) Probe hit + sufficient extracted chars -> returns transcript.txt
    task_hit_dir = tmp_path / "t_hit"
    tracker_hit = _make_tracker(task_hit_dir)
    monkeypatch.setattr(
        pipeline,
        "probe_video_hardsub",
        lambda **_k: {"has_hardsub": True, "anchors": 14, "samples": 28, "hits": 10, "hit_ratio": 0.714, "elapsed_seconds": 2.8},
    )

    def _fake_extract_ok(*, task_dir, **_k):
        p = task_dir / "transcript.txt"
        p.write_text("[00:00] 完整纪录片硬字幕正文\n", encoding="utf-8")
        return p, {"entries": 500, "char_count": 12000, "elapsed_seconds": 180.0}

    monkeypatch.setattr(pipeline, "extract_hardsub_transcript", _fake_extract_ok)
    out_hit = pipeline._try_hardsub_fast_track(
        metadata=meta,
        duration_sec=3600.0,
        task_dir=task_hit_dir,
        timestamp_interval=30,
        config=cfg,
        tracker=tracker_hit,
        hooks=hooks,
        run_label="test",
    )
    assert out_hit == task_hit_dir / "transcript.txt"

    # 3) Probe hit + suspiciously low char count (< 50 chars/min) -> fallback returns None
    task_low_dir = tmp_path / "t_low"
    tracker_low = _make_tracker(task_low_dir)

    def _fake_extract_low(*, task_dir, **_k):
        p = task_dir / "transcript.txt"
        p.write_text("[00:00] 极少字幕\n", encoding="utf-8")
        return p, {"entries": 12, "char_count": 180, "elapsed_seconds": 40.0}

    monkeypatch.setattr(pipeline, "extract_hardsub_transcript", _fake_extract_low)
    out_low = pipeline._try_hardsub_fast_track(
        metadata=meta,
        duration_sec=3600.0,
        task_dir=task_low_dir,
        timestamp_interval=30,
        config=cfg,
        tracker=tracker_low,
        hooks=hooks,
        run_label="test",
    )
    assert out_low is None


def test_mlx_asr_subprocess_aborts_on_progress_stall(tmp_path: Path, monkeypatch) -> None:
    import subprocess
    import sys
    import pytest
    from core.transcribers import mlx_asr

    audio = tmp_path / "stall.wav"
    audio.write_bytes(b"RIFF0000WAVE")

    real_popen = subprocess.Popen

    def _hanging_popen(_cmd, **kwargs):
        # Emit one progress tick at 7%, then hang indefinitely to simulate a stalled Whisper decoder
        script = (
            "import json, time; "
            "print(json.dumps({'type':'progress','pct':7,'done_sec':420.0,'total_sec':6000.0}), flush=True); "
            "time.sleep(30)"
        )
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(mlx_asr.importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setattr(mlx_asr.subprocess, "Popen", _hanging_popen)

    seen_pids: list[int | None] = []
    with pytest.raises(RuntimeError, match="进度停滞超时.*7%"):
        mlx_asr._run_mlx_transcribe_subprocess(
            audio_path=audio,
            model_repo="mlx-community/whisper-large-v3-turbo",
            language="zh",
            initial_prompt=None,
            duration_seconds=6000.0,
            on_pid=seen_pids.append,
            stall_timeout_sec=0.8,
        )
    assert len(seen_pids) == 2 and seen_pids[0] is not None and seen_pids[1] is None
