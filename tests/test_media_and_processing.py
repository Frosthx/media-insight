"""Tests for media cache leases, OCR merging/budgeting, ASR language inference, cleaner, writer, taxonomy, and runners."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from core.cleaner import _clean_cue_text, _join_texts
from core.media_cache import cleanup_expired_media, hold_media_lease
from core.runners import _parse_agy_event, _parse_pi_event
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


def test_runner_streaming_delta_vs_final_message() -> None:
    pi_delta = _parse_pi_event(
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": "你"}}
    )
    pi_final = _parse_pi_event(
        {"type": "message_end", "message": {"role": "assistant", "content": [{"type": "text", "text": "你好世界"}]}}
    )
    assert pi_delta.is_delta is True and pi_delta.assistant_text == "你"
    assert pi_final.is_delta is False and pi_final.assistant_text == "你好世界"

    agy_delta = _parse_agy_event({"type": "delta", "delta": "abc"})
    agy_result = _parse_agy_event({"type": "result", "result": "abcdef"})
    assert agy_delta.is_delta is True
    assert agy_result.is_delta is False


def test_config_handles_blank_numeric_env_vars(monkeypatch) -> None:
    monkeypatch.setenv("BILI_SERVER_PORT", "")
    monkeypatch.setenv("BILI_TIMEOUT", "   ")
    monkeypatch.setenv("MEDIA_INSIGHT_MEDIA_TTL_DAYS", "")
    settings = load_settings()
    assert settings.port == 8787
    assert settings.timeout == 600
    assert settings.media_ttl_days == 3.0
