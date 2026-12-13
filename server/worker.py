"""Background worker pool executing media-insight tasks and syncing live progress to SQLite."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from core.paseo_client import stop_paseo_agent
from core.pipeline import (
    PipelineConfig,
    PipelineHooks,
    PipelineRequest,
    clone_reusable_inputs,
    run_media_pipeline,
)
from core.tracker import TaskTracker

from .config import Settings
from .db import ACTIVE_STATUSES, TaskStore, now_iso

logger = logging.getLogger("bili.worker")

TERMINAL_STATUSES = {"SUCCEEDED", "FAILED", "TIMED_OUT", "NEEDS_ASR", "CANCELED"}

STAGE_PROGRESS_LABELS: dict[str, str] = {
    "QUEUED": "排队等待中",
    "FETCHING_META": "获取视频信息",
    "ENRICHING": "补全 UP 主与热评",
    "FETCHING_SUB": "抓取平台字幕",
    "TRANSCRIBING": "本地转写与画面识别",
    "EXTRACTING_OCR": "提取画面文字",
    "CLEANING": "整理字幕文本",
    "RENDERING_PROMPT": "准备分析指令",
    "SUMMARIZING": "AI 总结中",
    "FINALIZING": "整理并归档",
    "SUCCEEDED": "总结已完成",
    "FAILED": "执行失败",
    "TIMED_OUT": "执行超时",
    "NEEDS_ASR": "暂无可用字幕",
    "CANCELED": "已取消",
}


class TaskWorkerPool:
    """Pulls QUEUED tasks from TaskStore and executes them via ``core.pipeline``."""

    def __init__(self, settings: Settings, store: TaskStore) -> None:
        self.settings = settings
        self.store = store
        self._stop_event = threading.Event()
        self._wakeup = threading.Event()
        self._threads: list[threading.Thread] = []
        self._canceled_ids: set[str] = set()
        self._active_pids: dict[str, int] = {}
        self._cancel_lock = threading.Lock()
        self._dir_alloc_lock = threading.Lock()

    @staticmethod
    def _signal_pgid(pid: int, sig: int) -> None:
        try:
            os.killpg(int(pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(int(pid), sig)
            except OSError:
                pass

    @classmethod
    def _terminate_pgid_with_escalation(cls, pid: int, grace_seconds: float = 3.0) -> None:
        cls._signal_pgid(pid, signal.SIGTERM)

        def _escalate() -> None:
            deadline = time.monotonic() + grace_seconds
            while time.monotonic() < deadline:
                try:
                    os.kill(int(pid), 0)
                except OSError:
                    return
                time.sleep(0.2)
            cls._signal_pgid(pid, signal.SIGKILL)

        threading.Thread(target=_escalate, name=f"kill-pgid-{pid}", daemon=True).start()

    def start(self) -> None:
        self._stop_event.clear()
        for idx in range(self.settings.max_workers):
            t = threading.Thread(target=self._loop, name=f"bili-worker-{idx}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop_event.set()
        self._wakeup.set()
        with self._cancel_lock:
            pids = list(self._active_pids.values())
        for pid in pids:
            self._signal_pgid(pid, signal.SIGTERM)
        for t in self._threads:
            t.join(timeout=3.0)
        with self._cancel_lock:
            remaining_pids = set(pids) | set(self._active_pids.values())
            self._active_pids.clear()
        for pid in remaining_pids:
            try:
                os.kill(int(pid), 0)
                self._signal_pgid(pid, signal.SIGKILL)
            except OSError:
                pass
        self._threads.clear()

    def notify(self) -> None:
        self._wakeup.set()

    def cancel_task(self, task_id: str) -> Optional[dict[str, Any]]:
        task, canceled_from_queue = self.store.cancel_queued_task(task_id)
        if not task:
            return None
        if canceled_from_queue:
            return task
        if task["status"] not in ACTIVE_STATUSES:
            return task

        with self._cancel_lock:
            self._canceled_ids.add(task_id)
            pid = self._active_pids.get(task_id) or task.get("pid")

        if pid:
            self._terminate_pgid_with_escalation(int(pid), grace_seconds=3.0)

        paseo_agent_id = task.get("paseo_agent_id")
        if paseo_agent_id:
            threading.Thread(
                target=stop_paseo_agent,
                args=(str(paseo_agent_id), self.settings.paseo_home),
                daemon=True,
            ).start()

        return self.store.update_task(
            task_id,
            status="CANCELED",
            current_stage="canceled",
            progress_detail="正在中止任务...",
            error_code="USER_CANCELED",
            error_message="用户手动中止任务",
            pid=None,
            finished_at=now_iso(),
        )

    def _is_canceled(self, task_id: str) -> bool:
        with self._cancel_lock:
            return task_id in self._canceled_ids

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                task = self.store.claim_next_queued_task()
            except Exception as exc:  # noqa: BLE001
                logger.exception("failed to claim queued task: %s", exc)
                self._wakeup.wait(timeout=2.0)
                self._wakeup.clear()
                continue
            if task is None:
                self._wakeup.wait(timeout=2.0)
                self._wakeup.clear()
                continue
            logger.info(
                "task=%s start bvid=%s cli=%s prompt=%s",
                task["task_id"],
                task.get("bvid") or "-",
                task["cli"],
                task["prompt"],
            )
            try:
                self._execute_task(task)
                final = self.store.get_task(task["task_id"])
                if final:
                    if final["status"] == "SUCCEEDED":
                        logger.info(
                            "task=%s done status=SUCCEEDED bvid=%s elapsed=%.1fs",
                            final["task_id"],
                            final.get("bvid") or "-",
                            float(final.get("elapsed_seconds") or 0),
                        )
                    else:
                        logger.warning(
                            "task=%s done status=%s bvid=%s code=%s msg=%s",
                            final["task_id"],
                            final["status"],
                            final.get("bvid") or "-",
                            final.get("error_code") or "-",
                            (final.get("error_message") or "").replace("\n", " ")[:240],
                        )
            except Exception as exc:  # noqa: BLE001
                logger.exception("task=%s unexpected error: %s", task["task_id"], exc)
                if not self._is_canceled(task["task_id"]):
                    self.store.update_task(
                        task["task_id"],
                        guard_not_canceled=True,
                        status="FAILED",
                        pid=None,
                        error_code="UNEXPECTED_ERROR",
                        error_message=str(exc),
                        progress_detail=f"异常失败: {exc}",
                        finished_at=now_iso(),
                    )
            finally:
                with self._cancel_lock:
                    self._canceled_ids.discard(task["task_id"])
                    self._active_pids.pop(task["task_id"], None)

    def _find_reusable_dir(self, bvid: str, part: int) -> Optional[Path]:
        """Find the newest existing task directory for exact (bvid, part) with a valid transcript."""
        part_num = max(1, int(part or 1))
        if part_num <= 1:
            pattern = re.compile(rf"^\d{{8}}_{re.escape(bvid)}(?!_p\d+)(?:_[0-9A-Za-z-]+)?$")
        else:
            pattern = re.compile(rf"^\d{{8}}_{re.escape(bvid)}_p{part_num}(?:_[0-9A-Za-z-]+)?$")

        candidates: list[Path] = []
        for entry in self.settings.notes_dir.iterdir():
            if not entry.is_dir() or not pattern.match(entry.name):
                continue
            meta_file = entry / "metadata.json"
            tr_file = entry / "transcript.txt"
            if not (meta_file.is_file() and tr_file.is_file() and tr_file.stat().st_size > 0):
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                if meta.get("bvid") != bvid or int(meta.get("part") or 1) != part_num:
                    continue
            except (OSError, ValueError, TypeError):
                continue
            candidates.append(entry)
        if not candidates:
            return None
        candidates.sort(key=lambda p: (p / "transcript.txt").stat().st_mtime, reverse=True)
        return candidates[0]

    def _clone_reusable_inputs(self, src_dir: Path, dst_dir: Path) -> None:
        clone_reusable_inputs(src_dir, dst_dir)

    def _build_task_dir(self, bvid: str, part: int, task_id: str = "") -> Path:
        """Atomically allocate an exclusive task directory so tasks/reruns never overwrite each other."""
        date_prefix = datetime.now().strftime("%Y%m%d")
        part_num = max(1, int(part or 1))
        base_name = f"{date_prefix}_{bvid}" if part_num <= 1 else f"{date_prefix}_{bvid}_p{part_num}"
        suffix = task_id.split("_")[-1] if task_id else str(os.getpid())

        with self._dir_alloc_lock:
            primary = self.settings.notes_dir / base_name
            if not primary.exists():
                primary.mkdir(parents=True, exist_ok=False)
                return primary

            candidate = self.settings.notes_dir / f"{base_name}_{suffix}"
            counter = 2
            while candidate.exists():
                candidate = self.settings.notes_dir / f"{base_name}_{suffix}_{counter}"
                counter += 1
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate

    def _execute_task(self, task: dict[str, Any]) -> None:
        task_id = task["task_id"]
        start_mono = time.monotonic()
        store = self.store
        pool_self = self

        def _sync_progress(**kwargs: Any) -> None:
            if pool_self._is_canceled(task_id):
                return
            kwargs.setdefault("elapsed_seconds", round(time.monotonic() - start_mono, 2))
            if kwargs.get("status") in TERMINAL_STATUSES:
                kwargs.setdefault("finished_at", now_iso())
            store.update_task(task_id, guard_not_canceled=True, **kwargs)

        def _make_tracker(task_dir: Path, metadata: dict[str, Any], prompt_name: str) -> TaskTracker:
            class SyncedTracker(TaskTracker):
                def set_stage(self, stage: str, status: str, detail: str = "", data: Any = None, print_line: Optional[str] = None) -> None:
                    super().set_stage(stage, status, detail=detail, data=data, print_line=None)
                    if pool_self._is_canceled(task_id):
                        return
                    store.update_task(
                        task_id,
                        guard_not_canceled=True,
                        status=status,
                        current_stage=stage,
                        progress_detail=STAGE_PROGRESS_LABELS.get(status, status),
                        elapsed_seconds=round(time.monotonic() - start_mono, 2),
                    )

                def emit(self, stage: str, event_type: str, detail: str = "", data: Any = None, print_line: Optional[str] = None, update_state: bool = True) -> None:
                    super().emit(stage, event_type, detail=detail, data=data, print_line=None, update_state=update_state)
                    if pool_self._is_canceled(task_id):
                        return
                    store.update_task(
                        task_id,
                        guard_not_canceled=True,
                        elapsed_seconds=round(time.monotonic() - start_mono, 2),
                    )

                def set_pid(self, pid: Optional[int]) -> None:
                    super().set_pid(pid)
                    should_kill = False
                    with pool_self._cancel_lock:
                        if pid is None:
                            pool_self._active_pids.pop(task_id, None)
                        else:
                            if task_id in pool_self._canceled_ids or pool_self._stop_event.is_set():
                                should_kill = True
                            else:
                                pool_self._active_pids[task_id] = int(pid)
                    if should_kill and pid is not None:
                        pool_self._terminate_pgid_with_escalation(int(pid), grace_seconds=2.0)
                        return
                    store.update_task(task_id, guard_not_canceled=True, pid=pid)

            return SyncedTracker(
                task_dir=task_dir,
                bvid=metadata["bvid"],
                part=int(metadata.get("part") or 1),
                cli=task["cli"],
                model=task.get("model"),
                prompt_name=prompt_name,
                quiet=True,
                run_id=task_id,
            )

        config = PipelineConfig(
            prompts_dir=self.settings.prompts_dir,
            media_cache_dir=self.settings.media_cache_dir,
            credentials_dir=self.settings.credentials_dir,
            cookies_file=self.settings.effective_cookies_file,
            explicit_cookies_file=self.settings.cookies_file,
            cookies_from_browser=self.settings.cookies_from_browser,
            heartbeat_interval=self.settings.heartbeat_interval,
            idle_timeout=self.settings.idle_timeout,
            timeout=self.settings.timeout,
            ocr_max_duration=self.settings.ocr_max_duration,
            allow_custom_prompt_path=False,
            on_demand_cookie_refresh=True,
            notes_dir=self.settings.notes_dir,
            paseo_home=self.settings.paseo_home,
            paseo_profile=self.settings.paseo_profile,
            paseo_workspace_title=self.settings.paseo_workspace_title,
        )
        req = PipelineRequest(
            source=task["source"],
            prompt=task["prompt"],
            cli=task["cli"],
            model=task.get("model"),
            reuse_transcript=bool(task.get("reuse_transcript")),
            enable_ocr=bool(task.get("enable_ocr")),
            existing_task_dir=Path(task["task_dir"]) if task.get("task_dir") else None,
            run_id=task_id,
            quiet=True,
        )
        hooks = PipelineHooks(
            allocate_task_dir=lambda bvid, part: self._build_task_dir(bvid, part, task_id=task_id),
            is_canceled=lambda: self._is_canceled(task_id),
            find_reusable_dir=self._find_reusable_dir,
            make_tracker=_make_tracker,
            on_progress=_sync_progress,
        )
        run_media_pipeline(req=req, config=config, hooks=hooks)
