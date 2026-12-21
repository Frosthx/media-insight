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
from core.transcribers.mlx_asr import infer_asr_language_and_prompt
from core.transcribers.vision_ocr import _merge_temporal_entries, _select_within_budget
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
