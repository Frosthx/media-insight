"""Tests for SQLite insight persistence, faceted search/filtering, and Bilibili collection picking."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from core.sources.bilibili_collection import (
    _detect_collection_target,
    inspect_bilibili_source,
    is_collection_source,
)
from core.sources.bilibili_fetcher import FetchError
from server.config import Settings
from server.db import TaskStore
from server.main import create_app


def _make_client(tmp_path: Path) -> tuple[TestClient, TaskStore, Path]:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    creds_dir = tmp_path / "creds"
    creds_dir.mkdir(parents=True, exist_ok=True)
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
        default_cli="pi",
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
    )
    app = create_app(settings)
    return TestClient(app), app.state.store, notes_dir


def test_db_insight_persistence_backfill_filters_and_facets(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    notes_dir = tmp_path / "notes"
    d1 = notes_dir / "20261210_BV1AAA111111"
    d1.mkdir(parents=True)
    (d1 / "insight.json").write_text(
        json.dumps(
            {
                "value_score": 9,
                "content_style": "动漫杂谈",
                "watch_recommendation": "值得全看",
                "value_verdict": "深度解析童年记忆与现实落差",
                "motivations": [{"type": "纯内容输出", "confidence": "高"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    t1 = store.create_task(
        source="BV1AAA111111",
        canonical_url="https://www.bilibili.com/video/BV1AAA111111",
        bvid="BV1AAA111111",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
        task_dir=str(d1),
        title="大雄的人生",
        author="瓶子君152",
    )
    store.update_task(t1["task_id"], status="SUCCEEDED", summary_path=str(d1 / "summary_auto.md"))

    t2 = store.create_task(
        source="BV1BBB222222",
        canonical_url="https://www.bilibili.com/video/BV1BBB222222",
        bvid="BV1BBB222222",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
        title="数码评测对比",
        author="柴知道",
    )
    store.update_task(
        t2["task_id"],
        status="SUCCEEDED",
        value_score=6,
        content_style="科技评测",
        watch_recommendation="挑重点段看",
        top_motivation="商业评测",
        value_verdict="中规中矩的参数横评",
    )

    # Backfill reads insight.json for t1 once and persists columns into SQLite
    updated = store.backfill_cached_fields()
    assert updated == 1

    refreshed_t1 = store.get_task(t1["task_id"])
    assert refreshed_t1 is not None
    assert refreshed_t1["insight_summary"]["value_score"] == 9
    assert refreshed_t1["insight_summary"]["content_style"] == "动漫杂谈"
    assert refreshed_t1["insight_summary"]["top_motivation"] == "纯内容输出"

    # Second backfill is a no-op because SQLite columns are already populated
    assert store.backfill_cached_fields() == 0

    # Filtering by style, author, min_score, verdict keyword, and score_desc sort
    total_style, by_style = store.list_tasks(style="动漫杂谈")
    assert total_style == 1 and by_style[0]["bvid"] == "BV1AAA111111"

    total_score, by_score = store.list_tasks(min_score=8)
    assert total_score == 1 and by_score[0]["bvid"] == "BV1AAA111111"

    total_verdict, by_verdict = store.list_tasks(query="现实落差")
    assert total_verdict == 1 and by_verdict[0]["bvid"] == "BV1AAA111111"

    total_sorted, sorted_items = store.list_tasks(sort="score_desc")
    assert total_sorted == 2
    assert [it["bvid"] for it in sorted_items] == ["BV1AAA111111", "BV1BBB222222"]

    facets = store.get_facets(archived=False)
    assert facets["total"] == 2
    assert facets["scored_count"] == 2
    assert facets["succeeded_count"] == 2
    assert facets["high_score_count"] == 1
    assert facets["active_count"] == 0
    assert facets["failed_count"] == 0
    assert {s["name"]: s["count"] for s in facets["styles"]} == {"动漫杂谈": 1, "科技评测": 1}
    assert {a["name"]: a["count"] for a in facets["authors"]} == {"瓶子君152": 1, "柴知道": 1}

    # NEEDS_ASR & TIMED_OUT should align with FAILED filter and failed_count
    t3 = store.create_task(
        source="BV1CCC333333",
        canonical_url="https://www.bilibili.com/video/BV1CCC333333",
        bvid="BV1CCC333333",
        part=1,
        cli="paseo",
        model=None,
        prompt="auto",
        title="无字幕测试",
    )
    store.update_task(t3["task_id"], status="NEEDS_ASR")
    failed_total, failed_items = store.list_tasks(status="FAILED")
    assert failed_total == 1 and failed_items[0]["task_id"] == t3["task_id"]
    assert store.get_facets(archived=False)["failed_count"] == 1


def test_collection_url_detection_and_ssrf_guard() -> None:
    assert is_collection_source("https://space.bilibili.com/12345/channel/collectiondetail?sid=998")
    assert is_collection_source("https://space.bilibili.com/12345/lists/998?type=season")
    assert is_collection_source("https://space.bilibili.com/12345/lists/777?type=series")
    assert is_collection_source("https://space.bilibili.com/12345/favlist?fid=555")
    assert is_collection_source("https://www.bilibili.com/medialist/detail/ml555")
    assert not is_collection_source("https://www.bilibili.com/video/BV1xx411c7mD")

    assert _detect_collection_target("https://space.bilibili.com/12345/lists/998?type=series") == {
        "kind": "series",
        "mid": "12345",
        "sid": "998",
        "ambiguous": False,
    }
    assert _detect_collection_target("https://www.bilibili.com/list/ml98765") == {
        "kind": "favlist",
        "fid": "98765",
    }

    with pytest.raises(FetchError):
        inspect_bilibili_source("https://evil.example.com/video/BV1xx411c7mD")


def test_inspect_multi_part_and_ugc_season_mocked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_view: dict[str, Any] = {
        "code": 0,
        "data": {
            "bvid": "BV1MULTI1234",
            "title": "深度系列课",
            "owner": {"name": "讲师UP"},
            "duration": 900,
            "pages": [
                {"page": 1, "part": "第一讲", "duration": 420},
                {"page": 2, "part": "第二讲", "duration": 480},
            ],
            "ugc_season": {
                "title": "完整合集",
                "ep_count": 2,
                "sections": [
                    {
                        "episodes": [
                            {"bvid": "BV1MULTI1234", "title": "第一期", "arc": {"duration": 900}},
                            {"bvid": "BV1OTHER6789", "title": "第二期", "arc": {"duration": 600}},
                        ]
                    }
                ],
            },
        },
    }
    monkeypatch.setattr("core.sources.bilibili_collection._build_cookie_header", lambda *a, **kw: "")
    monkeypatch.setattr("core.sources.bilibili_collection._fetch_json_with_412_retry", lambda *a, **kw: fake_view)

    res = inspect_bilibili_source("https://www.bilibili.com/video/BV1MULTI1234?p=2")
    assert res["default_group"] == "parts"
    assert len(res["groups"]) == 2
    parts_group, season_group = res["groups"]
    assert parts_group["kind"] == "multi_part"
    assert len(parts_group["items"]) == 2
    assert parts_group["items"][1]["url"] == "https://www.bilibili.com/video/BV1MULTI1234?p=2"
    assert parts_group["items"][1]["is_current"] is True
    assert season_group["kind"] == "season"
    assert len(season_group["items"]) == 2


def test_api_facets_inspect_and_batch_submit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, store, _ = _make_client(tmp_path)

    # Seed one existing succeeded task so inspect annotates it
    existing = store.create_task(
        source="https://www.bilibili.com/video/BV1AAA111111",
        canonical_url="https://www.bilibili.com/video/BV1AAA111111",
        bvid="BV1AAA111111",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
        title="已总结的第1集",
        author="测试UP",
    )
    store.update_task(
        existing["task_id"],
        status="SUCCEEDED",
        value_score=8,
        content_style="科普纪实",
    )

    # Facets endpoint returns persisted style & author counts
    r_facets = client.get("/api/tasks/facets")
    assert r_facets.status_code == 200
    assert r_facets.json()["styles"] == [{"name": "科普纪实", "count": 1}]

    # Single-submit rejects collection links with clear guidance
    r_col = client.post(
        "/api/tasks",
        json={"source": "https://space.bilibili.com/12345/lists/998?type=season"},
    )
    assert r_col.status_code == 400
    assert "选集" in r_col.json()["detail"]

    # Mock inspect_bilibili_source inside server.main
    monkeypatch.setattr(
        "server.main.inspect_bilibili_source",
        lambda source, cookies_file=None: {
            "resolved_url": "https://space.bilibili.com/12345/lists/998?type=season",
            "title": "测试合集",
            "author": "测试UP",
            "default_group": "season",
            "groups": [
                {
                    "key": "season",
                    "kind": "season",
                    "label": "合集 (2)",
                    "title": "测试合集",
                    "author": "测试UP",
                    "total": 2,
                    "items": [
                        {
                            "bvid": "BV1AAA111111",
                            "part": 1,
                            "index": 1,
                            "badge": "#1",
                            "title": "已总结的第1集",
                            "url": "https://www.bilibili.com/video/BV1AAA111111",
                            "duration_str": "10:00",
                        },
                        {
                            "bvid": "BV1BBB222222",
                            "part": 1,
                            "index": 2,
                            "badge": "#2",
                            "title": "待总结的第2集",
                            "url": "https://www.bilibili.com/video/BV1BBB222222",
                            "duration_str": "12:00",
                        },
                    ],
                }
            ],
        },
    )
    r_inspect = client.post(
        "/api/bilibili/inspect",
        json={"source": "https://space.bilibili.com/12345/lists/998?type=season"},
    )
    assert r_inspect.status_code == 200
    items = r_inspect.json()["groups"][0]["items"]
    assert items[0]["existing_task"]["status"] == "SUCCEEDED"
    assert items[0]["existing_task"]["value_score"] == 8
    assert items[1]["existing_task"] is None

    # Batch submit creates new tasks, deduplicates duplicates, and isolates invalid URLs
    r_batch = client.post(
        "/api/tasks/batch",
        json={
            "items": [
                {"source": "https://www.bilibili.com/video/BV1BBB222222", "title": "第2集", "author": "测试UP"},
                {"source": "https://www.bilibili.com/video/BV1BBB222222", "title": "第2集重复"},
                {"source": "https://evil.example.com/nope"},
            ]
        },
    )
    assert r_batch.status_code == 202
    payload = r_batch.json()
    assert len(payload["created"]) == 1
    assert payload["created"][0]["title"] == "第2集"
    assert len(payload["deduplicated"]) == 1
    assert len(payload["failed"]) == 1

    # New JS module is served
    assert client.get("/js/picker.js").status_code == 200


def test_watch_later_client_and_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from core.sources.bilibili_watch_later import (
        fetch_watch_later_items,
        invalidate_watch_later_cache,
        remove_from_watch_later,
    )

    invalidate_watch_later_cache()
    cookie_file = tmp_path / "bili.txt"
    cookie_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    monkeypatch.setattr(
        "core.sources.bilibili_watch_later._load_netscape_cookies",
        lambda _p: {"SESSDATA": "fake-sess", "bili_jct": "fake-csrf"},
    )
    monkeypatch.setattr(
        "core.sources.bilibili_watch_later._build_cookie_header",
        lambda *_a, **_kw: "SESSDATA=fake-sess; bili_jct=fake-csrf",
    )
    monkeypatch.setattr(
        "core.sources.bilibili_watch_later._fetch_json_with_412_retry",
        lambda *_a, **_kw: {
            "code": 0,
            "data": {
                "count": 2,
                "list": [
                    {
                        "aid": 1001,
                        "bvid": "BV1WL0000001",
                        "title": "稍后再看测试1",
                        "pic": "http://i0.hdslb.com/bfs/archive/abc.jpg",
                        "duration": 305,
                        "progress": -1,
                        "add_at": 1700000001,
                        "videos": 2,
                        "owner": {"name": "UP甲"},
                    },
                    {
                        "aid": 1002,
                        "bvid": "BV1WL0000002",
                        "title": "稍后再看测试2",
                        "duration": 620,
                        "progress": 0,
                        "add_at": 1700000002,
                        "videos": 1,
                        "owner": {"name": "UP乙"},
                    },
                ],
            },
        },
    )

    items = fetch_watch_later_items(str(cookie_file), force_refresh=True)
    assert len(items) == 2
    assert items[0]["viewed"] is True
    assert items[0]["aid"] == 1001
    assert items[0]["cover"] == "https://i0.hdslb.com/bfs/archive/abc.jpg@240w_150h_1c.webp"
    assert items[1]["author"] == "UP乙"

    posted_forms: list[dict[str, str]] = []

    def _fake_post(_url: str, form_data: dict[str, str], *_a: Any, **_kw: Any) -> dict[str, Any]:
        posted_forms.append(dict(form_data))
        return {"code": 0, "message": "0"}

    monkeypatch.setattr("core.sources.bilibili_watch_later._post_form_with_412_retry", _fake_post)

    rem = remove_from_watch_later([{"bvid": "BV1WL0000001", "aid": 1001}], str(cookie_file))
    assert len(rem["removed"]) == 1
    assert rem["failed"] == []
    assert rem["remaining_count"] == 1
    assert posted_forms == [{"aid": "1001", "csrf": "fake-csrf"}]

    # Cached list now only contains the remaining item
    cached_items = fetch_watch_later_items(str(cookie_file), force_refresh=False)
    assert [it["bvid"] for it in cached_items] == ["BV1WL0000002"]

    # FastAPI endpoints integration
    client, store, _ = _make_client(tmp_path)
    existing = store.create_task(
        source="https://www.bilibili.com/video/BV1WL0000002",
        canonical_url="https://www.bilibili.com/video/BV1WL0000002",
        bvid="BV1WL0000002",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
        title="稍后再看测试2",
    )
    store.update_task(existing["task_id"], status="SUCCEEDED", value_score=9)

    monkeypatch.setattr("server.main.fetch_watch_later_items", lambda **_kw: [dict(cached_items[0])])
    monkeypatch.setattr(
        "server.main.remove_from_watch_later",
        lambda targets, cookies_file=None: {
            "removed": [{"bvid": t.get("bvid"), "aid": t.get("aid")} for t in targets],
            "failed": [],
            "remaining_count": 0,
        },
    )

    r_ids = client.get("/api/bilibili/watch-later/ids")
    assert r_ids.status_code == 200
    assert r_ids.json()["logged_in"] is True
    assert r_ids.json()["bvids"] == ["BV1WL0000002"]
    assert r_ids.json()["bvid_to_aid"] == {"BV1WL0000002": 1002}
    assert r_ids.json()["summarized_count"] == 1
    assert r_ids.json()["preview"] == []

    r_wl = client.get("/api/bilibili/watch-later")
    assert r_wl.status_code == 200
    wl_items = r_wl.json()["groups"][0]["items"]
    assert len(wl_items) == 1
    assert wl_items[0]["existing_task"]["status"] == "SUCCEEDED"
    assert wl_items[0]["existing_task"]["value_score"] == 9

    r_rm = client.post("/api/bilibili/watch-later/remove", json={"bvid": "BV1WL0000002", "aid": 1002})
    assert r_rm.status_code == 200
    assert r_rm.json()["remaining_count"] == 0
    assert len(r_rm.json()["removed"]) == 1

    # Reject empty remove request
    assert client.post("/api/bilibili/watch-later/remove", json={}).status_code == 400
    invalidate_watch_later_cache()


def test_read_state_progress_mark_all_and_batch_actions(tmp_path: Path) -> None:
    client, store, notes_dir = _make_client(tmp_path)

    d1 = notes_dir / "20261220_BV1READ00001"
    d1.mkdir(parents=True)
    (d1 / "summary_auto.md").write_text("# Report 1\n", encoding="utf-8")

    t1 = store.create_task(
        source="BV1READ00001",
        canonical_url="https://www.bilibili.com/video/BV1READ00001",
        bvid="BV1READ00001",
        part=1,
        cli="paseo",
        model=None,
        prompt="auto",
        task_dir=str(d1),
        title="报告 1",
    )
    store.update_task(t1["task_id"], status="SUCCEEDED", summary_path=str(d1 / "summary_auto.md"))

    t2 = store.create_task(
        source="BV1READ00002",
        canonical_url="https://www.bilibili.com/video/BV1READ00002",
        bvid="BV1READ00002",
        part=1,
        cli="paseo",
        model=None,
        prompt="auto",
        title="报告 2",
    )
    store.update_task(t2["task_id"], status="SUCCEEDED")

    t3 = store.create_task(
        source="BV1READ00003",
        canonical_url="https://www.bilibili.com/video/BV1READ00003",
        bvid="BV1READ00003",
        part=1,
        cli="paseo",
        model=None,
        prompt="auto",
        title="执行中任务",
    )
    store.update_task(t3["task_id"], status="SUMMARIZING")

    # Both completed tasks default to unread
    facets = client.get("/api/tasks/facets").json()
    assert facets["unread_count"] == 2
    unread_list = client.get("/api/tasks?read_state=unread").json()
    assert unread_list["total"] == 2

    # Partial progress keeps unread, >=85% auto-marks read
    r_mid = client.post(f"/api/tasks/{t1['task_id']}/read", json={"read_progress": 42.5})
    assert r_mid.status_code == 200
    assert r_mid.json()["task"]["is_read"] is False
    assert r_mid.json()["task"]["read_progress"] == 42.5

    r_auto = client.post(f"/api/tasks/{t1['task_id']}/read", json={"read_progress": 88.0})
    assert r_auto.status_code == 200
    assert r_auto.json()["task"]["is_read"] is True
    assert client.get("/api/tasks/facets").json()["unread_count"] == 1

    # Explicit mark unread resets progress to 0
    r_un = client.post(f"/api/tasks/{t1['task_id']}/read", json={"is_read": False})
    assert r_un.status_code == 200
    assert r_un.json()["task"]["is_read"] is False
    assert r_un.json()["task"]["read_progress"] == 0.0

    # Mark all read marks all non-archived succeeded unread tasks
    r_all = client.post("/api/tasks/mark-all-read")
    assert r_all.status_code == 200
    assert r_all.json()["updated"] == 2
    assert client.get("/api/tasks/facets").json()["unread_count"] == 0

    # Batch actions: mark_unread, archive (skips active), unarchive, delete (removes local dir & skips active)
    r_bu = client.post(
        "/api/tasks/batch-action",
        json={"task_ids": [t1["task_id"], t2["task_id"], t3["task_id"]], "action": "mark_unread"},
    )
    assert r_bu.status_code == 200
    assert r_bu.json()["updated_count"] == 2
    assert r_bu.json()["skipped_count"] == 1

    r_ba = client.post(
        "/api/tasks/batch-action",
        json={"task_ids": [t2["task_id"], t3["task_id"]], "action": "archive"},
    )
    assert r_ba.status_code == 200
    assert r_ba.json()["updated_count"] == 1
    assert r_ba.json()["skipped_count"] == 1
    assert store.get_task(t2["task_id"])["archived"] is True

    r_bua = client.post(
        "/api/tasks/batch-action",
        json={"task_ids": [t2["task_id"]], "action": "unarchive"},
    )
    assert r_bua.status_code == 200
    assert store.get_task(t2["task_id"])["archived"] is False

    r_bd = client.post(
        "/api/tasks/batch-action",
        json={"task_ids": [t1["task_id"], t3["task_id"]], "action": "delete"},
    )
    assert r_bd.status_code == 200
    assert r_bd.json()["updated_count"] == 1
    assert r_bd.json()["skipped_count"] == 1
    assert store.get_task(t1["task_id"]) is None
    assert not d1.exists()
    assert store.get_task(t3["task_id"]) is not None
