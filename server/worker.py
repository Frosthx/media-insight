"""Background worker pool executing bili-summarizer tasks and syncing live progress to SQLite."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from .config import Settings
from .db import ACTIVE_STATUSES, TaskStore, now_iso

logger = logging.getLogger("bili.worker")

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


def _ensure_skill_importable(settings: Settings) -> None:
    scripts_dir = str(settings.skill_scripts_dir)
    if not settings.skill_scripts_dir.is_dir():
        raise RuntimeError(f"未找到全局 bili-summarizer Skill 目录: {settings.skill_dir}")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)


class TaskWorkerPool:
    """Pulls QUEUED tasks from TaskStore and runs the bili-summarizer pipeline."""

    def __init__(self, settings: Settings, store: TaskStore) -> None:
        self.settings = settings
        self.store = store
        _ensure_skill_importable(settings)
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
        # Escalate SIGKILL to any orphaned child process group still alive on shutdown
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
        # Fast path: atomically cancel if still QUEUED (prevents TOCTOU with worker claim & avoids leaking _canceled_ids)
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
            if not entry.is_dir():
                continue
            if not pattern.match(entry.name):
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
        """Copy read-only fetched inputs so concurrent tasks and reruns never collide or overwrite."""
        dst_dir.mkdir(parents=True, exist_ok=True)
        for name in ("metadata.json", "context.json", "transcript.txt", "ocr_notes.txt", "ocr_bottom_full.txt"):
            src = src_dir / name
            if src.is_file() and src.stat().st_size > 0:
                shutil.copy2(src, dst_dir / name)
        for raw_sub in src_dir.glob("raw_sub.*"):
            if raw_sub.is_file() and raw_sub.stat().st_size > 0:
                shutil.copy2(raw_sub, dst_dir / raw_sub.name)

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
        from lib.asr import ASRNotImplementedError, get_asr_provider
        from lib.cleaner import clean_subtitle_file
        from lib.fetcher import FetchError, download_subtitles, fetch_metadata, normalize_source
        from lib.runners import RunnerError, RunnerTimeoutError, run_cli_summarizer
        from lib.tracker import TaskTracker
        from lib.writer import (
            finalize_markdown,
            load_and_normalize_insight,
            load_prompt_template,
            render_prompt,
        )

        task_id = task["task_id"]
        start_mono = time.monotonic()

        def _sync_progress(**kwargs: Any) -> None:
            if self._is_canceled(task_id):
                return
            kwargs.setdefault("elapsed_seconds", round(time.monotonic() - start_mono, 2))
            self.store.update_task(task_id, guard_not_canceled=True, **kwargs)

        try:
            prompt_name, prompt_template = load_prompt_template(
                task["prompt"], self.settings.prompts_dir, allow_custom_path=False
            )
            canonical_url, parsed_bvid, parsed_part = normalize_source(task["source"])
        except (FileNotFoundError, FetchError) as exc:
            _sync_progress(
                status="FAILED",
                error_code="INVALID_INPUT",
                error_message=str(exc),
                progress_detail="参数或链接无效",
                finished_at=now_iso(),
            )
            return

        metadata: dict[str, Any] | None = None
        task_dir: Path | None = None
        reuse_requested = bool(task.get("reuse_transcript"))

        # Check reusable transcript source (across same-day or previous-day runs),
        # always cloning into an exclusive task_dir so historical summaries/insights are never overwritten.
        reusable_src: Path | None = None
        if reuse_requested and task.get("task_dir"):
            existing_dir = Path(task["task_dir"])
            if (
                (existing_dir / "metadata.json").is_file()
                and (existing_dir / "transcript.txt").is_file()
                and (existing_dir / "transcript.txt").stat().st_size > 0
            ):
                reusable_src = existing_dir
        if reusable_src is None and reuse_requested and parsed_bvid:
            reusable_src = self._find_reusable_dir(parsed_bvid, parsed_part or 1)

        if reusable_src is not None:
            try:
                loaded_meta = json.loads((reusable_src / "metadata.json").read_text(encoding="utf-8"))
                if isinstance(loaded_meta, dict) and loaded_meta.get("bvid"):
                    metadata = loaded_meta
                    task_dir = self._build_task_dir(
                        metadata["bvid"], int(metadata.get("part") or 1), task_id=task_id
                    )
                    self._clone_reusable_inputs(reusable_src, task_dir)
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("task=%s reusable dir %s unreadable, refetching: %s", task_id, reusable_src, exc)
                metadata = None
                task_dir = None

        # On-demand Bilibili cookie refresh (at most once per 24h when user runs a task)
        if not self.settings.cookies_file:
            try:
                from core.sources.bilibili_auth import ensure_fresh_bilibili_cookies

                refresh_res = ensure_fresh_bilibili_cookies(self.settings.credentials_dir)
                if refresh_res.get("refreshed"):
                    logger.info("task=%s bilibili cookies refreshed on demand", task_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("task=%s on-demand bilibili cookie check skipped: %s", task_id, exc)

        # 1. Fetch metadata
        if metadata is None:
            _sync_progress(
                status="FETCHING_META",
                current_stage="fetch_meta",
                progress_detail="正在获取 B 站视频元数据...",
            )
            try:
                metadata = fetch_metadata(
                    url=canonical_url,
                    cookies=self.settings.effective_cookies_file,
                    cookies_from_browser=self.settings.cookies_from_browser,
                    fallback_bvid=parsed_bvid,
                    fallback_part=parsed_part,
                )
            except FetchError as exc:
                msg = str(exc)
                err_code = (
                    "COOKIE_OR_KEYCHAIN_ERROR"
                    if "user interaction is not allowed" in msg.lower() or "keychain" in msg.lower()
                    else "FETCH_META_ERROR"
                )
                _sync_progress(
                    status="FAILED",
                    error_code=err_code,
                    error_message=msg,
                    progress_detail="获取元数据失败",
                    finished_at=now_iso(),
                )
                return

            task_dir = self._build_task_dir(
                metadata["bvid"], int(metadata.get("part") or 1), task_id=task_id
            )
            (task_dir / "metadata.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

        assert task_dir is not None
        _sync_progress(
            canonical_url=metadata["base_url"],
            bvid=metadata["bvid"],
            part=int(metadata.get("part") or 1),
            title=metadata["title"],
            author=metadata["author"],
            duration_str=metadata["duration_str"],
            task_dir=str(task_dir),
            progress_detail=STAGE_PROGRESS_LABELS["FETCHING_META"],
        )

        if self._is_canceled(task_id):
            return

        # Tracker synced to both per-task events_<task_id>.jsonl and SQLite (enum-level progress only)
        store = self.store
        pool_self = self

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

        tracker = SyncedTracker(
            task_dir=task_dir,
            bvid=metadata["bvid"],
            part=int(metadata.get("part") or 1),
            cli=task["cli"],
            model=task.get("model"),
            prompt_name=prompt_name,
            quiet=True,
            run_id=task_id,
        )
        tracker.set_artifact("metadata", task_dir / "metadata.json")

        # 1.5 Enrich context (video stats, creator profile & recent works, top comments)
        context_path = task_dir / "context.json"
        if reuse_requested and context_path.is_file() and context_path.stat().st_size > 0:
            tracker.set_artifact("context", context_path)
        else:
            tracker.set_stage("enrich", "ENRICHING", detail="正在补全 UP 主画像、视频统计与热评...")
            try:
                from core.sources.bilibili_enricher import enrich_bilibili_context

                context_data = enrich_bilibili_context(
                    bvid=metadata["bvid"],
                    metadata=metadata,
                    cookies_file=self.settings.effective_cookies_file,
                )
                context_path.write_text(
                    json.dumps(context_data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                tracker.set_artifact("context", context_path)
                enrichment_info = context_data.get("enrichment") or {}
                sources_ok = enrichment_info.get("sources_ok") or []
                enr_warnings = enrichment_info.get("warnings") or []
                tracker.emit(
                    stage="enrich",
                    event_type="stage_done",
                    detail=f"上下文补全完成 ({', '.join(sources_ok) or 'metadata-only'})",
                    data={"sources_ok": sources_ok, "warnings": enr_warnings},
                )
                if enr_warnings:
                    logger.warning("task=%s enrich partial warnings: %s", task_id, "; ".join(enr_warnings))
            except Exception as exc:  # noqa: BLE001
                logger.warning("task=%s enrich skipped due to error: %s", task_id, exc)
                tracker.emit(
                    stage="enrich",
                    event_type="warning",
                    detail=f"上下文补全跳过: {exc}",
                )

        if self._is_canceled(task_id):
            return

        # 2. Fetch subtitles; if absent, default to parallel Local ASR + macOS Vision OCR
        from core.transcribers import (
            build_ocr_notes_from_frames,
            combine_transcript_source,
            detect_subtitle_source,
            extract_video_ocr,
            infer_transcript_source,
            scan_video_ocr_raw,
        )

        transcript_path = task_dir / "transcript.txt"
        ocr_notes_path = task_dir / "ocr_notes.txt"
        explicit_ocr = bool(task.get("enable_ocr"))
        base_source = ""
        used_ocr = False
        duration_sec = float(metadata.get("duration_seconds") or 0.0)
        ocr_allowed_by_duration = (
            self.settings.ocr_max_duration <= 0
            or duration_sec <= 0
            or duration_sec <= self.settings.ocr_max_duration
        )

        if reuse_requested and transcript_path.is_file() and transcript_path.stat().st_size > 0:
            tracker.set_artifact("transcript", transcript_path)
            inferred = infer_transcript_source(task_dir, explicit=metadata.get("transcript_source"))
            base_source = inferred.replace("+ocr", "") if inferred != "ocr_only" else ""
            if ocr_notes_path.is_file() and ocr_notes_path.stat().st_size > 0:
                used_ocr = True
                tracker.set_artifact("ocr_notes", ocr_notes_path)
            tracker.set_stage("fetch_sub", "CLEANING", detail="复用已有清洗字幕")
            should_backfill_ocr = not used_ocr and (
                explicit_ocr or (base_source == "local_asr" and ocr_allowed_by_duration)
            )
            if should_backfill_ocr:
                tracker.set_stage("ocr", "EXTRACTING_OCR", detail="正在补齐视频画面字幕与花字 (macOS Vision OCR)...")
                try:
                    ocr_path, ocr_stats = extract_video_ocr(
                        url=metadata["base_url"],
                        task_dir=task_dir,
                        transcript_path=transcript_path,
                        cookies=self.settings.effective_cookies_file,
                        cookies_from_browser=self.settings.cookies_from_browser,
                        cache_dir=self.settings.media_cache_dir,
                        bvid=metadata.get("bvid"),
                        part=int(metadata.get("part") or 1),
                        progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                    )
                    tracker.set_artifact("ocr_notes", ocr_path)
                    used_ocr = True
                    tracker.emit(
                        stage="ocr",
                        event_type="stage_done",
                        detail=(
                            f"画面 OCR 完成（识别 {ocr_stats['ocr_scanned_frames']}/{ocr_stats['total_frames']} 帧，"
                            f"提取 {ocr_stats['kept_entries']} 条增量文字，耗时 {ocr_stats['elapsed_seconds']}s）"
                        ),
                        data=ocr_stats,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("task=%s optional OCR skipped: %s", task_id, exc)
                    tracker.emit(stage="ocr", event_type="warning", detail=f"画面 OCR 跳过，继续使用主轨: {exc}")
        else:
            tracker.set_stage("fetch_sub", "FETCHING_SUB", detail="正在通过 yt-dlp 下载字幕...")
            try:
                subtitle_path = download_subtitles(
                    url=metadata["base_url"],
                    task_dir=task_dir,
                    cookies=self.settings.effective_cookies_file,
                    cookies_from_browser=self.settings.cookies_from_browser,
                )
                if subtitle_path is not None:
                    base_source = detect_subtitle_source(subtitle_path)
                    tracker.set_artifact("raw_subtitle", subtitle_path)
                    tracker.set_stage("clean_sub", "CLEANING", detail=f"正在清洗字幕 ({subtitle_path.name})...")
                    cleaned_text, stats = clean_subtitle_file(subtitle_path, timestamp_interval=30)
                    transcript_path.write_text(cleaned_text, encoding="utf-8")
                    tracker.set_artifact("transcript", transcript_path)
                    tracker.emit(
                        stage="clean_sub",
                        event_type="stage_done",
                        detail=f"字幕清洗完成（{stats['blocks']} 段 / {stats['char_count']} 字）",
                        data=stats,
                    )
                    if explicit_ocr:
                        tracker.set_stage("ocr", "EXTRACTING_OCR", detail="正在提取视频画面字幕与花字 (macOS Vision OCR)...")
                        try:
                            ocr_path, ocr_stats = extract_video_ocr(
                                url=metadata["base_url"],
                                task_dir=task_dir,
                                transcript_path=transcript_path,
                                cookies=self.settings.effective_cookies_file,
                                cookies_from_browser=self.settings.cookies_from_browser,
                                cache_dir=self.settings.media_cache_dir,
                                bvid=metadata.get("bvid"),
                                part=int(metadata.get("part") or 1),
                                progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                            )
                            tracker.set_artifact("ocr_notes", ocr_path)
                            used_ocr = True
                            tracker.emit(
                                stage="ocr",
                                event_type="stage_done",
                                detail=(
                                    f"画面 OCR 完成（识别 {ocr_stats['ocr_scanned_frames']}/{ocr_stats['total_frames']} 帧，"
                                    f"提取 {ocr_stats['kept_entries']} 条增量文字，耗时 {ocr_stats['elapsed_seconds']}s）"
                                ),
                                data=ocr_stats,
                            )
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("task=%s explicit OCR skipped: %s", task_id, exc)
                            tracker.emit(stage="ocr", event_type="warning", detail=f"画面 OCR 跳过，继续使用平台字幕: {exc}")
                else:
                    # No platform subtitle -> default to parallel Local ASR + Vision OCR
                    run_parallel_ocr = explicit_ocr or ocr_allowed_by_duration
                    tracker.set_stage(
                        "asr",
                        "TRANSCRIBING",
                        detail=(
                            "无平台字幕，并行启动本地 ASR 与画面 OCR..."
                            if run_parallel_ocr
                            else "无平台字幕，正在下载音频并运行本地 ASR..."
                        ),
                    )
                    asr_provider = get_asr_provider("mlx_whisper")

                    def _run_asr() -> tuple[Path, dict[str, Any]]:
                        return asr_provider.transcribe(
                            url=metadata["base_url"],
                            task_dir=task_dir,
                            metadata=metadata,
                            cookies=self.settings.effective_cookies_file,
                            cookies_from_browser=self.settings.cookies_from_browser,
                            cache_dir=self.settings.media_cache_dir,
                            progress_cb=lambda msg: tracker.emit(stage="asr", event_type="progress", detail=msg),
                        )

                    def _run_ocr_scan() -> tuple[list[dict[str, Any]], dict[str, Any]]:
                        return scan_video_ocr_raw(
                            url=metadata["base_url"],
                            task_dir=task_dir,
                            cookies=self.settings.effective_cookies_file,
                            cookies_from_browser=self.settings.cookies_from_browser,
                            cache_dir=self.settings.media_cache_dir,
                            bvid=metadata.get("bvid"),
                            part=int(metadata.get("part") or 1),
                            progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                        )

                    ocr_frames: list[dict[str, Any]] | None = None
                    ocr_scan_meta: dict[str, Any] | None = None
                    ocr_error: Exception | None = None
                    asr_error: Exception | None = None
                    asr_result: tuple[Path, dict[str, Any]] | None = None

                    if run_parallel_ocr:
                        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="dual-track") as pool:
                            fut_asr = pool.submit(_run_asr)
                            fut_ocr = pool.submit(_run_ocr_scan)
                            try:
                                asr_result = fut_asr.result()
                            except Exception as exc:  # noqa: BLE001
                                asr_error = exc
                            try:
                                ocr_frames, ocr_scan_meta = fut_ocr.result()
                            except Exception as exc:  # noqa: BLE001
                                ocr_error = exc
                    else:
                        try:
                            asr_result = _run_asr()
                        except Exception as exc:  # noqa: BLE001
                            asr_error = exc

                    if asr_result is not None:
                        srt_path, asr_stats = asr_result
                        base_source = "local_asr"
                        tracker.set_artifact("raw_subtitle", srt_path)
                        cache_note = "（命中缓存）" if asr_stats.get("audio_cache_hit") else ""
                        tracker.emit(
                            stage="asr",
                            event_type="stage_done",
                            detail=(
                                f"本地 ASR 完成{cache_note}（{asr_stats['segments']} 段 / "
                                f"{asr_stats['char_count']} 字 / 耗时 {asr_stats['elapsed_seconds']}s）"
                            ),
                            data=asr_stats,
                        )
                        if srt_path.is_file() and srt_path.stat().st_size > 0:
                            tracker.set_stage("clean_sub", "CLEANING", detail=f"正在清洗字幕 ({srt_path.name})...")
                            cleaned_text, stats = clean_subtitle_file(srt_path, timestamp_interval=30)
                            transcript_path.write_text(cleaned_text, encoding="utf-8")
                            tracker.set_artifact("transcript", transcript_path)
                            tracker.emit(
                                stage="clean_sub",
                                event_type="stage_done",
                                detail=f"字幕清洗完成（{stats['blocks']} 段 / {stats['char_count']} 字）",
                                data=stats,
                            )
                        else:
                            transcript_path.write_text("", encoding="utf-8")
                            base_source = ""
                    elif ocr_frames is None:
                        raise asr_error or RuntimeError("本地 ASR 与画面 OCR 均失败")
                    else:
                        logger.warning("task=%s ASR failed, falling back to OCR-only: %s", task_id, asr_error)
                        tracker.emit(stage="asr", event_type="warning", detail=f"本地 ASR 失败，回退为画面 OCR: {asr_error}")
                        transcript_path.write_text("", encoding="utf-8")
                        base_source = ""

                    # Finalize OCR delta merge (<0.1s) if parallel OCR ran; or auto-run OCR if ASR had very little speech
                    has_usable_transcript = (
                        transcript_path.is_file()
                        and len(transcript_path.read_text(encoding="utf-8", errors="replace").strip()) >= 80
                    )
                    if ocr_frames is not None:
                        ocr_path, ocr_stats = build_ocr_notes_from_frames(
                            frame_results=ocr_frames,
                            task_dir=task_dir,
                            transcript_path=transcript_path if has_usable_transcript else None,
                            interval_sec=float((ocr_scan_meta or {}).get("interval_sec") or 2.0),
                            scan_meta=ocr_scan_meta,
                        )
                        tracker.set_artifact("ocr_notes", ocr_path)
                        used_ocr = True
                        v_note = "（命中缓存）" if ocr_stats.get("video_cache_hit") else ""
                        tracker.emit(
                            stage="ocr",
                            event_type="stage_done",
                            detail=(
                                f"画面 OCR 完成{v_note}（识别 {ocr_stats['ocr_scanned_frames']}/{ocr_stats['total_frames']} 帧，"
                                f"提取 {ocr_stats['kept_entries']} 条增量文字，耗时 {ocr_stats['elapsed_seconds']}s）"
                            ),
                            data=ocr_stats,
                        )
                        if not has_usable_transcript:
                            full_bottom = task_dir / "ocr_bottom_full.txt"
                            fallback_src = full_bottom if (full_bottom.is_file() and full_bottom.stat().st_size > 40) else ocr_path
                            transcript_path.write_text(fallback_src.read_text(encoding="utf-8"), encoding="utf-8")
                            tracker.set_artifact("transcript", transcript_path)
                            base_source = ""
                    elif ocr_error is not None:
                        logger.warning("task=%s parallel OCR skipped after error: %s", task_id, ocr_error)
                        tracker.emit(stage="ocr", event_type="warning", detail=f"画面 OCR 跳过，继续使用本地 ASR: {ocr_error}")
                    elif not has_usable_transcript:
                        # Long video (>ocr_max_duration) with nearly zero speech -> fallback to OCR
                        tracker.set_stage("ocr", "EXTRACTING_OCR", detail="检测到人声极少，回退启用画面 OCR...")
                        ocr_path, ocr_stats = extract_video_ocr(
                            url=metadata["base_url"],
                            task_dir=task_dir,
                            transcript_path=None,
                            cookies=self.settings.effective_cookies_file,
                            cookies_from_browser=self.settings.cookies_from_browser,
                            cache_dir=self.settings.media_cache_dir,
                            bvid=metadata.get("bvid"),
                            part=int(metadata.get("part") or 1),
                            progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                        )
                        tracker.set_artifact("ocr_notes", ocr_path)
                        used_ocr = True
                        full_bottom = task_dir / "ocr_bottom_full.txt"
                        fallback_src = full_bottom if (full_bottom.is_file() and full_bottom.stat().st_size > 40) else ocr_path
                        transcript_path.write_text(fallback_src.read_text(encoding="utf-8"), encoding="utf-8")
                        tracker.set_artifact("transcript", transcript_path)
                        base_source = ""
            except ASRNotImplementedError as exc:
                tracker.mark_failed("NO_SUBTITLE", str(exc), status="NEEDS_ASR")
                _sync_progress(
                    status="NEEDS_ASR",
                    error_code="NO_SUBTITLE",
                    error_message=str(exc),
                    progress_detail="该视频暂无字幕（ASR 扩展口未启用）",
                    finished_at=now_iso(),
                )
                return
            except (FetchError, ValueError, RuntimeError) as exc:
                msg = str(exc)
                err_code = (
                    "COOKIE_OR_KEYCHAIN_ERROR"
                    if "user interaction is not allowed" in msg.lower() or "keychain" in msg.lower()
                    else "FETCH_SUB_ERROR"
                )
                tracker.mark_failed(err_code, msg)
                _sync_progress(
                    status="FAILED",
                    error_code=err_code,
                    error_message=msg,
                    progress_detail="字幕抓取或本地转写失败",
                    finished_at=now_iso(),
                )
                return

        transcript_source = combine_transcript_source(base_source, used_ocr)
        if transcript_source:
            metadata["transcript_source"] = transcript_source
            (task_dir / "metadata.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _sync_progress(transcript_source=transcript_source)

        if self._is_canceled(task_id):
            tracker.mark_failed("USER_CANCELED", "用户取消任务", status="CANCELED")
            return

        # 3. Render prompt
        output_filename = f"summary_{prompt_name}.md"
        wants_insight = "{{INSIGHT_FILE}}" in prompt_template
        insight_filename = "insight.json" if wants_insight else None
        if insight_filename:
            # Never allow stale insight.json to bleed into this run
            (task_dir / insight_filename).unlink(missing_ok=True)
        rendered_prompt = render_prompt(
            template=prompt_template,
            metadata=metadata,
            output_filename=output_filename,
            insight_filename=insight_filename or "insight.json",
        )
        prompt_file = task_dir / "prompt.rendered.md"
        prompt_file.write_text(rendered_prompt, encoding="utf-8")
        tracker.set_artifact("prompt", prompt_file)
        tracker.set_stage("render_prompt", "RENDERING_PROMPT", detail=f"已渲染分析指令: {prompt_name}")

        # 4. Run AI CLI
        tracker.set_stage(
            "summarize",
            "SUMMARIZING",
            detail=f"正在调用 {task['cli']} 生成深度情报报告...",
        )
        try:
            result = run_cli_summarizer(
                cli=task["cli"],
                task_dir=task_dir,
                output_filename=output_filename,
                model=task.get("model"),
                tracker=tracker,
                heartbeat_interval=self.settings.heartbeat_interval,
                idle_timeout=self.settings.idle_timeout,
                timeout=self.settings.timeout,
                insight_filename=insight_filename,
                include_ocr=used_ocr,
            )
            if self._is_canceled(task_id):
                tracker.mark_failed("USER_CANCELED", "用户取消任务", status="CANCELED")
                return

            insight_data: Optional[dict[str, Any]] = None
            if insight_filename:
                insight_path = task_dir / insight_filename
                insight_data = load_and_normalize_insight(insight_path)
                if insight_data is not None:
                    tracker.set_artifact("insight", insight_path)

            tracker.set_stage("finalize", "FINALIZING", detail="正在注入 YAML Frontmatter...")
            finalize_markdown(
                output_path=result.output_file,
                metadata=metadata,
                cli=task["cli"],
                model=task.get("model"),
                prompt_name=prompt_name,
                insight=insight_data,
                transcript_source=transcript_source or None,
            )
            tracker.mark_succeeded(result.output_file)
            _sync_progress(
                status="SUCCEEDED",
                current_stage="done",
                progress_detail="总结已完成",
                pid=None,
                summary_path=str(result.output_file.resolve()),
                finished_at=now_iso(),
            )
        except RunnerTimeoutError as exc:
            if self._is_canceled(task_id):
                return
            tracker.mark_failed(exc.error_code, str(exc), status="TIMED_OUT")
            _sync_progress(
                status="TIMED_OUT",
                pid=None,
                error_code=exc.error_code,
                error_message=str(exc),
                progress_detail="总结超时中止",
                finished_at=now_iso(),
            )
        except RunnerError as exc:
            if self._is_canceled(task_id):
                return
            tracker.mark_failed(exc.error_code, str(exc), status="FAILED")
            _sync_progress(
                status="FAILED",
                pid=None,
                error_code=exc.error_code,
                error_message=str(exc),
                progress_detail="CLI 总结失败",
                finished_at=now_iso(),
            )
