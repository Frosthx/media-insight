"""Tests for Paseo profile loading, unified Paseo runner, and persistent per-report Q&A chat."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.paseo_client import (
    QNA_CTX_END,
    QNA_CTX_START,
    SUMMARIZE_PROMPT_MARKER,
    PaseoError,
    get_paseo_chat_messages,
    load_paseo_profile,
)
from core.runners import run_cli_summarizer
from server.config import Settings
from server.db import TaskStore
from server.main import create_app


def _write_paseo_config(paseo_home: Path) -> None:
    paseo_home.mkdir(parents=True, exist_ok=True)
    (paseo_home / "config.json").write_text(
        json.dumps(
            {
                "daemon": {
                    "agentProfiles": [
                        {
                            "id": "agent_profile_media_insight",
                            "name": "Media Insight",
                            "provider": "antigravity",
                            "model": "gemini-4-neon",
                            "modeId": "full-access",
                            "thinkingOptionId": "high",
                        }
                    ]
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _make_client(tmp_path: Path) -> tuple[TestClient, TaskStore, Path]:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    creds_dir = tmp_path / "creds"
    creds_dir.mkdir(parents=True, exist_ok=True)
    paseo_home = tmp_path / "paseo_home"
    _write_paseo_config(paseo_home)
    settings = Settings(
        host="127.0.0.1",
        port=8787,
        api_token=None,
        data_dir=tmp_path,
        notes_dir=notes_dir,
        db_path=tmp_path / "tasks.db",
        credentials_dir=creds_dir,
        media_cache_dir=cache_dir,
        skill_dir=Path(__file__).resolve().parents[1] / "skills" / "bili-summarizer",
        default_cli="paseo",
        default_prompt="auto",
        cookies_file=None,
        cookies_from_browser=None,
        heartbeat_interval=15,
        idle_timeout=180,
        timeout=600,
        max_workers=1,
        media_ttl_days=0.0,
        media_cleanup_hour=0,
        ocr_max_duration=3600,
        paseo_home=paseo_home,
        paseo_profile="Media Insight",
        paseo_workspace_title="Media Insight",
    )
    app = create_app(settings)
    return TestClient(app), app.state.store, notes_dir


def test_load_paseo_profile_by_name_and_missing_error(tmp_path: Path) -> None:
    _write_paseo_config(tmp_path)
    p = load_paseo_profile("media insight", paseo_home=tmp_path)
    assert p["provider"] == "antigravity"
    assert p["model"] == "gemini-4-neon"
    assert p["thinkingOptionId"] == "high"
    assert p["modeId"] == "full-access"

    with pytest.raises(PaseoError):
        load_paseo_profile("non-existent-profile", paseo_home=tmp_path)


def test_get_paseo_chat_messages_filters_bootstrap_and_merges_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    # Case 1: Summarization agent followed by user Q&A
    monkeypatch.setattr(
        "core.paseo_client.get_paseo_logs",
        lambda *_a, **_kw: [
            {"type": "user_message", "messageId": "m0", "text": f"{SUMMARIZE_PROMPT_MARKER}\n内部总结指令"},
            {"type": "reasoning", "text": "internal thought"},
            {"type": "assistant_message", "messageId": "m1", "text": "已完成"},
            {"type": "user_message", "messageId": "m2", "text": "这段话和作者观点的边界是什么？"},
            {"type": "assistant_message", "messageId": "m3", "text": "第一段回答"},
            {"type": "assistant_message", "messageId": "m4", "text": "第二段补充"},
        ],
    )
    msgs = get_paseo_chat_messages("agent_1")
    assert len(msgs) == 2
    assert msgs[0] == {"id": "m2", "role": "user", "text": "这段话和作者观点的边界是什么？"}
    assert msgs[1]["role"] == "assistant"
    assert "第一段回答" in msgs[1]["text"] and "第二段补充" in msgs[1]["text"]

    # Case 2: Lazy-bootstrapped legacy task strips [MEDIA_INSIGHT_QNA_CTX] preamble
    monkeypatch.setattr(
        "core.paseo_client.get_paseo_logs",
        lambda *_a, **_kw: [
            {
                "type": "user_message",
                "messageId": "u0",
                "text": f"{QNA_CTX_START}\n文件路径列表...\n{QNA_CTX_END}\n\n请核对热评原话",
            },
            {"type": "assistant_message", "messageId": "a0", "text": "已核对，共 1 条热评。"},
        ],
    )
    legacy_msgs = get_paseo_chat_messages("agent_legacy")
    assert legacy_msgs == [
        {"id": "u0", "role": "user", "text": "请核对热评原话"},
        {"id": "a0", "role": "assistant", "text": "已核对，共 1 条热评。"},
    ]


def test_paseo_runner_persists_agent_id_and_writes_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task_dir = tmp_path / "20261213_BV1PASEO1234"
    task_dir.mkdir()
    (task_dir / "metadata.json").write_text("{}", encoding="utf-8")
    (task_dir / "transcript.txt").write_text("hello", encoding="utf-8")
    (task_dir / "prompt.rendered.md").write_text("write summary", encoding="utf-8")

    created_callbacks: list[str] = []

    def _fake_start(**_kw: Any) -> tuple[str, dict[str, Any]]:
        (task_dir / "summary_auto.md").write_text("# 研报正文\n内容充足", encoding="utf-8")
        return (
            "agt_test_123",
            {
                "name": "Media Insight",
                "provider": "antigravity",
                "model": "gemini-4-neon",
                "thinkingOptionId": "high",
            },
        )

    monkeypatch.setattr("core.runners.start_paseo_agent", _fake_start)
    monkeypatch.setattr(
        "core.runners.inspect_paseo_agent",
        lambda *_a, **_kw: {"agent_id": "agt_test_123", "status": "idle", "last_usage": {"totalTokens": 1200}},
    )
    monkeypatch.setattr(
        "core.runners.get_paseo_logs",
        lambda *_a, **_kw: [{"type": "assistant_message", "text": "已完成"}],
    )

    res = run_cli_summarizer(
        cli="paseo",
        task_dir=task_dir,
        output_filename="summary_auto.md",
        on_agent_created=lambda aid, _p: created_callbacks.append(aid),
    )
    assert created_callbacks == ["agt_test_123"]
    assert res.agent_id == "agt_test_123"
    assert res.cli == "paseo"
    assert res.model == "antigravity/gemini-4-neon"
    assert res.tokens.get("totalTokens") == 1200


def test_chat_api_lazy_bootstrap_and_direct_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, store, notes_dir = _make_client(tmp_path)

    # /api/config exposes resolved Paseo profile
    r_cfg = client.get("/api/config")
    assert r_cfg.status_code == 200
    cfg = r_cfg.json()
    assert cfg["default_cli"] == "paseo"
    assert cfg["paseo_profile"]["name"] == "Media Insight"
    assert cfg["paseo_profile"]["model"] == "gemini-4-neon"

    # /js/chat.js is served
    assert client.get("/js/chat.js").status_code == 200

    # Seed a completed legacy task (no paseo_agent_id yet)
    t_dir = notes_dir / "20261213_BV1CHAT00001"
    t_dir.mkdir()
    summary_p = t_dir / "summary_auto.md"
    summary_p.write_text("# 测试研报\n正文", encoding="utf-8")
    (t_dir / "transcript.txt").write_text("[00:00] 测试逐字稿", encoding="utf-8")

    task = store.create_task(
        source="https://www.bilibili.com/video/BV1CHAT00001",
        canonical_url="https://www.bilibili.com/video/BV1CHAT00001",
        bvid="BV1CHAT00001",
        part=1,
        cli="paseo",
        model=None,
        prompt="auto",
        task_dir=str(t_dir),
        title="测试追问视频",
        author="测试UP",
    )
    store.update_task(task["task_id"], status="SUCCEEDED", summary_path=str(summary_p))

    # Before first question: status == "none"
    r0 = client.get(f"/api/tasks/{task['task_id']}/chat")
    assert r0.status_code == 200
    assert r0.json()["status"] == "none"
    assert r0.json()["messages"] == []

    # First question lazily creates a Paseo agent and persists paseo_agent_id
    started_prompts: list[str] = []
    sent_messages: list[tuple[str, str]] = []

    def _fake_start_agent(prompt: str, **_kw: Any) -> tuple[str, dict[str, Any]]:
        started_prompts.append(prompt)
        return "agt_bound_001", {"name": "Media Insight", "provider": "antigravity", "model": "gemini-4-neon"}

    def _fake_send(agent_id: str, message: str, **_kw: Any) -> dict[str, Any]:
        sent_messages.append((agent_id, message))
        return {"agentId": agent_id, "ok": True}

    monkeypatch.setattr("server.main.start_paseo_agent", _fake_start_agent)
    monkeypatch.setattr("server.main.send_paseo_message", _fake_send)
    monkeypatch.setattr(
        "server.main.inspect_paseo_agent",
        lambda aid, **_kw: {
            "agent_id": aid,
            "status": "idle",
            "archived": False,
            "provider": "antigravity",
            "model": "gemini-4-neon",
            "thinking": "high",
        },
    )
    monkeypatch.setattr(
        "server.main.get_paseo_chat_messages",
        lambda aid, **_kw: [
            {"id": "1", "role": "user", "text": "第一个追问"},
            {"id": "2", "role": "assistant", "text": "这是回复"},
        ],
    )

    r1 = client.post(
        f"/api/tasks/{task['task_id']}/chat",
        json={"message": "第一个追问", "quote": "研报里的一句话"},
    )
    assert r1.status_code == 200
    assert r1.json()["created"] is True
    assert r1.json()["agent_id"] == "agt_bound_001"
    assert QNA_CTX_START in started_prompts[0]
    assert "研报里的一句话" in started_prompts[0]
    assert store.get_task(task["task_id"])["paseo_agent_id"] == "agt_bound_001"

    # Second question directly continues in the same Paseo agent!
    r2 = client.post(f"/api/tasks/{task['task_id']}/chat", json={"message": "继续追问第二句"})
    assert r2.status_code == 200
    assert r2.json()["created"] is False
    assert r2.json()["agent_id"] == "agt_bound_001"
    assert sent_messages == [("agt_bound_001", "继续追问第二句")]

    # GET chat returns synced messages
    r3 = client.get(f"/api/tasks/{task['task_id']}/chat")
    assert r3.status_code == 200
    assert r3.json()["agent_id"] == "agt_bound_001"
    assert len(r3.json()["messages"]) == 2
