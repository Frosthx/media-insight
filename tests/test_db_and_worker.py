"""Tests for SQLite TaskStore concurrency/state machine and TaskWorkerPool directory isolation."""

from __future__ import annotations

import json
import os
from pathlib import Path

from server.config import Settings
from server.db import TaskStore
from server.worker import TaskWorkerPool


def _make_settings(root: Path) -> Settings:
    notes_dir = root / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = root / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    creds_dir = root / "creds"
    creds_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        host="127.0.0.1",
        port=8787,
        api_token="",
        data_dir=root,
        notes_dir=notes_dir,
        db_path=root / "tasks.db",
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
        max_workers=2,
        media_ttl_days=3.0,
        media_cleanup_hour=0,
        ocr_max_duration=3600,
    )


def test_atomic_dedupe_and_cancel_guards(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    t1, dup1 = store.create_or_get_active_task(
        source="BV1xx411c7mD",
        canonical_url="https://www.bilibili.com/video/BV1xx411c7mD",
        bvid="BV1xx411c7mD",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
    )
    assert dup1 is False

    t1_again, dup2 = store.create_or_get_active_task(
        source="BV1xx411c7mD",
        canonical_url="https://www.bilibili.com/video/BV1xx411c7mD",
        bvid="BV1xx411c7mD",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
    )
    assert dup2 is True
    assert t1_again["task_id"] == t1["task_id"]

    # Atomic queued cancellation
    canceled_row, from_queue = store.cancel_queued_task(t1["task_id"])
    assert from_queue is True
    assert canceled_row is not None and canceled_row["status"] == "CANCELED"

    # Second cancel_queued_task is a no-op
    _, from_queue_again = store.cancel_queued_task(t1["task_id"])
    assert from_queue_again is False

    # guard_not_canceled prevents worker from resurrecting a CANCELED task
    guarded = store.update_task(t1["task_id"], guard_not_canceled=True, status="SUMMARIZING")
    assert guarded is not None and guarded["status"] == "CANCELED"


def test_unconditional_startup_recovery_even_with_alive_pid(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks.db")
    t, _ = store.create_or_get_active_task(
        source="BV1yy411c7mD",
        canonical_url="https://www.bilibili.com/video/BV1yy411c7mD",
        bvid="BV1yy411c7mD",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
    )
    # Simulate orphaned CLI child still alive by storing current test PID
    store.update_task(t["task_id"], status="SUMMARIZING", pid=os.getpid())
    recovered = store.recover_interrupted_tasks()
    assert recovered == 1
    row = store.get_task(t["task_id"])
    assert row is not None
    assert row["status"] == "FAILED"
    assert row["error_code"] == "SERVER_RESTARTED"
    assert row["pid"] is None


def test_multipart_reusable_dir_isolation_and_exclusive_allocation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = TaskStore(settings.db_path)
    pool = TaskWorkerPool(settings, store)

    # Create Part 2 folder only
    p2_dir = settings.notes_dir / "20261210_BV1multi12345_p2"
    p2_dir.mkdir()
    (p2_dir / "metadata.json").write_text(json.dumps({"bvid": "BV1multi12345", "part": 2}), encoding="utf-8")
    (p2_dir / "transcript.txt").write_text("[00:00] part 2 transcript\n", encoding="utf-8")

    # Part 1 MUST NOT match Part 2 folder
    assert pool._find_reusable_dir("BV1multi12345", 1) is None
    assert pool._find_reusable_dir("BV1multi12345", 2) == p2_dir

    # Exclusive directory allocation prevents concurrent / rerun collisions
    d1 = pool._build_task_dir("BV1excl123456", 1, task_id="20261210_000001_aaaaaa")
    d2 = pool._build_task_dir("BV1excl123456", 1, task_id="20261210_000002_bbbbbb")
    assert d1 != d2
    assert d1.is_dir() and d2.is_dir()


def test_import_existing_notes_skips_active_and_handles_bad_fields(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    store = TaskStore(settings.db_path)

    # Active folder should NOT be imported mid-run
    active_dir = settings.notes_dir / "20261210_BV1actv123456"
    active_dir.mkdir()
    (active_dir / "metadata.json").write_text(json.dumps({"bvid": "BV1actv123456", "part": 1}), encoding="utf-8")
    (active_dir / "summary_auto.md").write_text("# WIP\n", encoding="utf-8")
    t_active, _ = store.create_or_get_active_task(
        source="BV1actv123456",
        canonical_url="https://www.bilibili.com/video/BV1actv123456",
        bvid="BV1actv123456",
        part=1,
        cli="pi",
        model=None,
        prompt="auto",
        task_dir=str(active_dir.resolve()),
    )
    assert t_active["status"] == "QUEUED"

    # Historical folder with non-numeric part/elapsed should still import safely
    done_dir = settings.notes_dir / "20261209_BV1done123456"
    done_dir.mkdir()
    (done_dir / "metadata.json").write_text(
        json.dumps({"bvid": "BV1done123456", "part": "bad", "title": "Historical"}),
        encoding="utf-8",
    )
    (done_dir / "state.json").write_text(json.dumps({"elapsed_seconds": "NaN-ish"}), encoding="utf-8")
    (done_dir / "summary_auto.md").write_text("---\nprompt: auto\n---\n# Done\n", encoding="utf-8")

    imported = store.import_existing_notes(settings.notes_dir)
    assert imported == 1
    assert store.count_tasks_with_summary_path(str((done_dir / "summary_auto.md").resolve()), exclude_task_id="other") == 1
