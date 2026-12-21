"""Unified 6-stage media intelligence pipeline shared by both headless server and CLI."""

from __future__ import annotations

import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from core.cleaner import clean_subtitle_file
from core.runners import RunnerError, RunnerResult, RunnerTimeoutError, run_cli_summarizer
from core.sources.bilibili_auth import ensure_fresh_bilibili_cookies
from core.sources.bilibili_enricher import enrich_bilibili_context
from core.sources.bilibili_fetcher import (
    FetchError,
    download_subtitles,
    fetch_metadata,
    normalize_source,
)
from core.media_cache import hold_media_lease, media_cache_key
from core.tracker import TaskTracker
from core.transcribers import (
    ASRNotImplementedError,
    build_ocr_notes_from_frames,
    combine_transcript_source,
    detect_subtitle_source,
    download_video_for_ocr,
    extract_hardsub_transcript,
    extract_video_ocr,
    get_asr_provider,
    infer_transcript_source,
    probe_video_hardsub,
    scan_video_ocr_raw,
)
from core.writer import (
    finalize_markdown,
    load_and_normalize_insight,
    load_prompt_template,
    render_prompt,
)

logger = logging.getLogger("bili.pipeline")


def clone_reusable_inputs(src_dir: Path, dst_dir: Path) -> None:
    """Copy read-only fetched inputs so concurrent tasks and reruns never collide or overwrite."""
    if src_dir.resolve() == dst_dir.resolve():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for name in ("metadata.json", "context.json", "transcript.txt", "ocr_notes.txt", "ocr_bottom_full.txt"):
        src = src_dir / name
        if src.is_file() and src.stat().st_size > 0:
            shutil.copy2(src, dst_dir / name)
    for raw_sub in src_dir.glob("raw_sub.*"):
        if raw_sub.is_file() and raw_sub.stat().st_size > 0:
            shutil.copy2(raw_sub, dst_dir / raw_sub.name)


@dataclass(frozen=True)
class PipelineConfig:
    prompts_dir: Path
    media_cache_dir: Path
    credentials_dir: Path
    cookies_file: Optional[str] = None
    explicit_cookies_file: Optional[str] = None
    cookies_from_browser: Optional[str] = "edge"
    heartbeat_interval: int = 15
    idle_timeout: int = 900
    timeout: int = 1800
    ocr_max_duration: int = 0
    allow_custom_prompt_path: bool = False
    on_demand_cookie_refresh: bool = True
    notes_dir: Optional[Path] = None
    paseo_home: Optional[Path] = None
    paseo_profile: str = "Media Insight"
    paseo_workspace_title: str = "Media Insight"


@dataclass(frozen=True)
class PipelineRequest:
    source: str
    prompt: str = "auto"
    cli: str = "paseo"
    model: Optional[str] = None
    reuse_transcript: bool = True
    enable_ocr: bool = False
    disable_ocr: bool = False
    asr_provider: str = "mlx_whisper"
    sub_langs: str = "ai-zh,zh-CN,zh-Hans,zh-Hant,zh,en"
    timestamp_interval: int = 30
    extra_cli_args: list[str] = field(default_factory=list)
    skip_enrich: bool = False
    dry_run: bool = False
    existing_task_dir: Optional[Path] = None
    run_id: Optional[str] = None
    quiet: bool = True


@dataclass
class PipelineHooks:
    allocate_task_dir: Callable[[str, int], Path]
    is_canceled: Callable[[], bool] = lambda: False
    find_reusable_dir: Optional[Callable[[str, int], Optional[Path]]] = None
    make_tracker: Optional[Callable[[Path, dict[str, Any], str], TaskTracker]] = None
    on_progress: Optional[Callable[..., None]] = None
    on_log: Optional[Callable[[str], None]] = None


@dataclass
class PipelineOutcome:
    status: str  # SUCCEEDED | CANCELED | FAILED | TIMED_OUT | NEEDS_ASR
    task_dir: Optional[Path] = None
    summary_path: Optional[Path] = None
    metadata: Optional[dict[str, Any]] = None
    insight: Optional[dict[str, Any]] = None
    transcript_source: str = ""
    runner_result: Optional[RunnerResult] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    elapsed_seconds: float = 0.0


def _classify_fetch_error(msg: str, default_code: str) -> str:
    lower = msg.lower()
    if "user interaction is not allowed" in lower or "keychain" in lower:
        return "COOKIE_OR_KEYCHAIN_ERROR"
    return default_code


def _run_ocr_step(
    *,
    metadata: dict[str, Any],
    task_dir: Path,
    transcript_path: Optional[Path],
    config: PipelineConfig,
    tracker: TaskTracker,
    stage_detail: str,
    skip_warning_prefix: str,
    run_label: str,
) -> Optional[Path]:
    tracker.set_stage("ocr", "EXTRACTING_OCR", detail=stage_detail)
    try:
        ocr_path, ocr_stats = extract_video_ocr(
            url=metadata["base_url"],
            task_dir=task_dir,
            transcript_path=transcript_path,
            cookies=config.cookies_file,
            cookies_from_browser=config.cookies_from_browser,
            cache_dir=config.media_cache_dir,
            bvid=metadata.get("bvid"),
            part=int(metadata.get("part") or 1),
            progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
        )
        tracker.set_artifact("ocr_notes", ocr_path)
        tracker.emit(
            stage="ocr",
            event_type="stage_done",
            detail=(
                f"画面 OCR 完成（识别 {ocr_stats['ocr_scanned_frames']}/{ocr_stats['total_frames']} 帧，"
                f"提取 {ocr_stats['kept_entries']} 条增量文字，耗时 {ocr_stats['elapsed_seconds']}s）"
            ),
            data=ocr_stats,
        )
        return ocr_path
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s OCR skipped: %s", run_label, exc)
        tracker.emit(stage="ocr", event_type="warning", detail=f"{skip_warning_prefix}: {exc}")
        return None


def _try_hardsub_fast_track(
    *,
    metadata: dict[str, Any],
    duration_sec: float,
    task_dir: Path,
    timestamp_interval: int,
    config: PipelineConfig,
    tracker: TaskTracker,
    hooks: PipelineHooks,
    run_label: str,
) -> Optional[Path]:
    """Probe bottom 24% subtitle band (~2s); if continuous Chinese hardsubs exist, run fast-track OCR."""
    if duration_sec < 90.0:
        return None
    cache_key = media_cache_key(
        bvid=metadata.get("bvid"),
        part=int(metadata.get("part") or 1),
        fallback_url=metadata["base_url"],
    )
    try:
        with hold_media_lease(cache_key):
            tracker.set_stage(
                "ocr",
                "EXTRACTING_OCR",
                detail="无平台字幕，正在获取低清视频流并检测画面硬字幕...",
            )
            video_path, cache_hit = download_video_for_ocr(
                url=metadata["base_url"],
                task_dir=task_dir,
                cookies=config.cookies_file,
                cookies_from_browser=config.cookies_from_browser,
                cache_dir=config.media_cache_dir,
                bvid=metadata.get("bvid"),
                part=int(metadata.get("part") or 1),
            )
            probe = probe_video_hardsub(
                video_path=video_path,
                duration_seconds=duration_sec,
                task_dir=task_dir,
                is_canceled=hooks.is_canceled,
            )
            if not probe.get("has_hardsub"):
                tracker.emit(
                    stage="ocr",
                    event_type="progress",
                    detail=(
                        f"硬字幕探针未命中连续字幕（{probe.get('hits', 0)}/{probe.get('anchors', probe.get('samples', 0))} 采样点，"
                        f"耗时 {probe.get('elapsed_seconds', 0)}s），采用本地 ASR + 全画面 OCR"
                    ),
                    data=probe,
                )
                return None

            tracker.emit(
                stage="ocr",
                event_type="progress",
                detail=(
                    f"探针命中全片硬字幕（{probe['hits']}/{probe.get('anchors', probe['samples'])} 采样点，"
                    f"命中率 {int(round(probe['hit_ratio'] * 100))}%），"
                    "启用底部字幕带极速 OCR 快轨（跳过本地 ASR）"
                ),
                data=probe,
            )
            hs_path, hs_stats = extract_hardsub_transcript(
                video_path=video_path,
                task_dir=task_dir,
                interval_sec=1.5,
                timestamp_interval=timestamp_interval,
                progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                is_canceled=hooks.is_canceled,
            )
            min_expected_chars = max(120, int((duration_sec / 60.0) * 50))
            if hs_stats["char_count"] >= min_expected_chars and hs_stats["entries"] >= 10:
                tracker.set_artifact("transcript", hs_path)
                cache_note = "（命中视频缓存）" if cache_hit else ""
                tracker.emit(
                    stage="ocr",
                    event_type="stage_done",
                    detail=(
                        f"硬字幕快轨完成{cache_note}（{hs_stats['entries']} 条 / "
                        f"{hs_stats['char_count']} 字 / 跳过本地 ASR / 耗时 {hs_stats['elapsed_seconds']}s）"
                    ),
                    data=hs_stats,
                )
                return hs_path

            tracker.emit(
                stage="ocr",
                event_type="warning",
                detail=(
                    f"硬字幕快轨有效字数偏低（{hs_stats['char_count']} 字），"
                    "自动退化为本地 ASR + 全画面 OCR"
                ),
            )
            return None
    except Exception as exc:  # noqa: BLE001
        if hooks.is_canceled():
            raise
        logger.warning("%s hardsub fast-track probe skipped, falling back to ASR+OCR: %s", run_label, exc)
        tracker.emit(
            stage="ocr",
            event_type="warning",
            detail=f"硬字幕快轨探测跳过，退化为本地 ASR + 全画面 OCR: {exc}",
        )
        return None


def run_media_pipeline(
    req: PipelineRequest,
    config: PipelineConfig,
    hooks: PipelineHooks,
) -> PipelineOutcome:
    """Execute the complete fetch -> enrich -> subtitle/ASR+OCR -> render -> AI CLI -> finalize flow."""
    start_mono = time.monotonic()
    run_label = f"task={req.run_id}" if req.run_id else "cli"

    def _elapsed() -> float:
        return round(time.monotonic() - start_mono, 2)

    def _emit_progress(**kwargs: Any) -> None:
        if hooks.on_progress:
            kwargs.setdefault("elapsed_seconds", _elapsed())
            hooks.on_progress(**kwargs)

    def _log(msg: str) -> None:
        if hooks.on_log and not req.quiet:
            hooks.on_log(msg)

    # 0. Validate prompt & normalize source
    try:
        prompt_name, prompt_template = load_prompt_template(
            req.prompt,
            config.prompts_dir,
            allow_custom_path=config.allow_custom_prompt_path,
        )
        canonical_url, parsed_bvid, parsed_part = normalize_source(req.source)
    except (FileNotFoundError, FetchError) as exc:
        _emit_progress(
            status="FAILED",
            error_code="INVALID_INPUT",
            error_message=str(exc),
            progress_detail="参数或链接无效",
        )
        return PipelineOutcome(
            status="FAILED",
            error_code="INVALID_INPUT",
            error_message=str(exc),
            elapsed_seconds=_elapsed(),
        )

    # Check reusable transcript source
    metadata: Optional[dict[str, Any]] = None
    task_dir: Optional[Path] = None
    reusable_src: Optional[Path] = None

    if req.reuse_transcript and req.existing_task_dir:
        existing = req.existing_task_dir
        if (
            (existing / "metadata.json").is_file()
            and (existing / "transcript.txt").is_file()
            and (existing / "transcript.txt").stat().st_size > 0
        ):
            reusable_src = existing

    if reusable_src is None and req.reuse_transcript and parsed_bvid and hooks.find_reusable_dir:
        reusable_src = hooks.find_reusable_dir(parsed_bvid, parsed_part or 1)

    if reusable_src is not None:
        try:
            loaded_meta = json.loads((reusable_src / "metadata.json").read_text(encoding="utf-8"))
            if isinstance(loaded_meta, dict) and loaded_meta.get("bvid"):
                metadata = loaded_meta
                task_dir = hooks.allocate_task_dir(metadata["bvid"], int(metadata.get("part") or 1))
                clone_reusable_inputs(reusable_src, task_dir)
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("%s reusable dir %s unreadable, refetching: %s", run_label, reusable_src, exc)
            metadata = None
            task_dir = None

    # On-demand Bilibili cookie refresh (at most once per 24h when using managed QR cookies)
    if config.on_demand_cookie_refresh and not config.explicit_cookies_file:
        try:
            refresh_res = ensure_fresh_bilibili_cookies(config.credentials_dir)
            if refresh_res.get("refreshed"):
                logger.info("%s bilibili cookies refreshed on demand", run_label)
        except Exception as exc:  # noqa: BLE001
            logger.warning("%s on-demand bilibili cookie check skipped: %s", run_label, exc)

    # 1. Fetch metadata
    if metadata is None:
        _log(f"[1/4] 获取视频元数据: {canonical_url}")
        _emit_progress(
            status="FETCHING_META",
            current_stage="fetch_meta",
            progress_detail="正在获取 B 站视频元数据...",
        )
        try:
            metadata = fetch_metadata(
                url=canonical_url,
                cookies=config.cookies_file,
                cookies_from_browser=config.cookies_from_browser,
                fallback_bvid=parsed_bvid,
                fallback_part=parsed_part,
            )
        except FetchError as exc:
            msg = str(exc)
            err_code = _classify_fetch_error(msg, "FETCH_META_ERROR")
            _emit_progress(
                status="FAILED",
                error_code=err_code,
                error_message=msg,
                progress_detail="获取元数据失败",
            )
            return PipelineOutcome(
                status="FAILED",
                error_code=err_code,
                error_message=msg,
                elapsed_seconds=_elapsed(),
            )

        task_dir = hooks.allocate_task_dir(metadata["bvid"], int(metadata.get("part") or 1))
        (task_dir / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    assert task_dir is not None
    _emit_progress(
        canonical_url=metadata["base_url"],
        bvid=metadata["bvid"],
        part=int(metadata.get("part") or 1),
        title=metadata["title"],
        author=metadata["author"],
        duration_str=metadata["duration_str"],
        task_dir=str(task_dir),
    )

    if hooks.is_canceled():
        return PipelineOutcome(status="CANCELED", task_dir=task_dir, metadata=metadata, elapsed_seconds=_elapsed())

    if hooks.make_tracker:
        tracker = hooks.make_tracker(task_dir, metadata, prompt_name)
    else:
        tracker = TaskTracker(
            task_dir=task_dir,
            bvid=metadata["bvid"],
            part=int(metadata.get("part") or 1),
            cli=req.cli,
            model=req.model,
            prompt_name=prompt_name,
            quiet=req.quiet,
            run_id=req.run_id,
        )
    tracker.set_artifact("metadata", task_dir / "metadata.json")

    # 1.5 Enrich context (video stats, creator profile & recent works, top comments)
    context_path = task_dir / "context.json"
    if not req.skip_enrich:
        if req.reuse_transcript and context_path.is_file() and context_path.stat().st_size > 0:
            tracker.set_artifact("context", context_path)
        else:
            tracker.set_stage("enrich", "ENRICHING", detail="正在补全 UP 主画像、视频统计与热评...")
            try:
                context_data = enrich_bilibili_context(
                    bvid=metadata["bvid"],
                    metadata=metadata,
                    cookies_file=config.cookies_file,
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
                    logger.warning("%s enrich partial warnings: %s", run_label, "; ".join(enr_warnings))
            except Exception as exc:  # noqa: BLE001
                logger.warning("%s enrich skipped due to error: %s", run_label, exc)
                tracker.emit(stage="enrich", event_type="warning", detail=f"上下文补全跳过: {exc}")

    if hooks.is_canceled():
        return PipelineOutcome(status="CANCELED", task_dir=task_dir, metadata=metadata, elapsed_seconds=_elapsed())

    # 2. Fetch subtitles; if absent, default to parallel Local ASR + macOS Vision OCR
    transcript_path = task_dir / "transcript.txt"
    ocr_notes_path = task_dir / "ocr_notes.txt"
    explicit_ocr = bool(req.enable_ocr) and not bool(req.disable_ocr)
    base_source = ""
    used_ocr = False
    duration_sec = float(metadata.get("duration_seconds") or 0.0)
    ocr_allowed_by_duration = (
        not req.disable_ocr
        and (
            config.ocr_max_duration <= 0
            or duration_sec <= 0
            or duration_sec <= config.ocr_max_duration
        )
    )

    if req.reuse_transcript and transcript_path.is_file() and transcript_path.stat().st_size > 0:
        tracker.set_artifact("transcript", transcript_path)
        inferred = infer_transcript_source(task_dir, explicit=metadata.get("transcript_source"))
        base_source = inferred.replace("+ocr", "") if inferred not in {"ocr_only", "hardsub_ocr"} else inferred
        if base_source == "ocr_only":
            base_source = ""
        if ocr_notes_path.is_file() and ocr_notes_path.stat().st_size > 0:
            used_ocr = True
            tracker.set_artifact("ocr_notes", ocr_notes_path)
        tracker.set_stage("fetch_sub", "CLEANING", detail="复用已有清洗字幕")
        should_backfill_ocr = not used_ocr and (
            explicit_ocr or (base_source == "local_asr" and ocr_allowed_by_duration)
        )
        if should_backfill_ocr:
            ocr_path = _run_ocr_step(
                metadata=metadata,
                task_dir=task_dir,
                transcript_path=transcript_path,
                config=config,
                tracker=tracker,
                stage_detail="正在补齐视频画面字幕与花字 (macOS Vision OCR)...",
                skip_warning_prefix="画面 OCR 跳过，继续使用主轨",
                run_label=run_label,
            )
            used_ocr = ocr_path is not None
    else:
        tracker.set_stage("fetch_sub", "FETCHING_SUB", detail="正在通过 yt-dlp 下载字幕...")
        try:
            subtitle_path = download_subtitles(
                url=metadata["base_url"],
                task_dir=task_dir,
                cookies=config.cookies_file,
                cookies_from_browser=config.cookies_from_browser,
                sub_langs=req.sub_langs,
            )
            if subtitle_path is not None:
                base_source = detect_subtitle_source(subtitle_path)
                tracker.set_artifact("raw_subtitle", subtitle_path)
                tracker.set_stage("clean_sub", "CLEANING", detail=f"正在清洗字幕 ({subtitle_path.name})...")
                cleaned_text, stats = clean_subtitle_file(
                    subtitle_path, timestamp_interval=req.timestamp_interval
                )
                transcript_path.write_text(cleaned_text, encoding="utf-8")
                tracker.set_artifact("transcript", transcript_path)
                tracker.emit(
                    stage="clean_sub",
                    event_type="stage_done",
                    detail=f"字幕清洗完成（{stats['blocks']} 段 / {stats['char_count']} 字）",
                    data=stats,
                )
                if explicit_ocr:
                    ocr_path = _run_ocr_step(
                        metadata=metadata,
                        task_dir=task_dir,
                        transcript_path=transcript_path,
                        config=config,
                        tracker=tracker,
                        stage_detail="正在提取视频画面字幕与花字 (macOS Vision OCR)...",
                        skip_warning_prefix="画面 OCR 跳过，继续使用平台字幕",
                        run_label=run_label,
                    )
                    used_ocr = ocr_path is not None
            else:
                run_parallel_ocr = explicit_ocr or ocr_allowed_by_duration
                hardsub_path = (
                    _try_hardsub_fast_track(
                        metadata=metadata,
                        duration_sec=duration_sec,
                        task_dir=task_dir,
                        timestamp_interval=req.timestamp_interval,
                        config=config,
                        tracker=tracker,
                        hooks=hooks,
                        run_label=run_label,
                    )
                    if (run_parallel_ocr and not req.disable_ocr)
                    else None
                )
                if hardsub_path is not None:
                    base_source = "hardsub_ocr"
                    used_ocr = False
                else:
                    tracker.set_stage(
                        "asr",
                        "TRANSCRIBING",
                        detail=(
                            "无平台字幕，并行启动本地 ASR 与画面 OCR..."
                            if run_parallel_ocr
                            else "无平台字幕，正在下载音频并运行本地 ASR..."
                        ),
                    )
                    asr_provider = get_asr_provider(req.asr_provider)

                    def _run_asr() -> tuple[Path, dict[str, Any]]:
                        return asr_provider.transcribe(
                            url=metadata["base_url"],
                            task_dir=task_dir,
                            metadata=metadata,
                            cookies=config.cookies_file,
                            cookies_from_browser=config.cookies_from_browser,
                            cache_dir=config.media_cache_dir,
                            progress_cb=lambda msg: tracker.emit(stage="asr", event_type="progress", detail=msg),
                            live_progress_cb=lambda detail: _emit_progress(progress_detail=detail),
                            is_canceled=hooks.is_canceled,
                            on_pid=tracker.set_pid,
                        )

                    def _run_ocr_scan() -> tuple[list[dict[str, Any]], dict[str, Any]]:
                        return scan_video_ocr_raw(
                            url=metadata["base_url"],
                            task_dir=task_dir,
                            cookies=config.cookies_file,
                            cookies_from_browser=config.cookies_from_browser,
                            cache_dir=config.media_cache_dir,
                            bvid=metadata.get("bvid"),
                            part=int(metadata.get("part") or 1),
                            progress_cb=lambda msg: tracker.emit(stage="ocr", event_type="progress", detail=msg),
                        )

                    ocr_frames: Optional[list[dict[str, Any]]] = None
                    ocr_scan_meta: Optional[dict[str, Any]] = None
                    ocr_error: Optional[Exception] = None
                    asr_error: Optional[Exception] = None
                    asr_result: Optional[tuple[Path, dict[str, Any]]] = None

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
                        cache_note = "（命中音频缓存）" if asr_stats.get("audio_cache_hit") else ""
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
                            cleaned_text, stats = clean_subtitle_file(
                                srt_path, timestamp_interval=req.timestamp_interval
                            )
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
                        logger.warning("%s ASR failed, falling back to OCR-only: %s", run_label, asr_error)
                        tracker.emit(stage="asr", event_type="warning", detail=f"本地 ASR 失败，回退为画面 OCR: {asr_error}")
                        transcript_path.write_text("", encoding="utf-8")
                        base_source = ""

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
                        logger.warning("%s parallel OCR skipped after error: %s", run_label, ocr_error)
                        tracker.emit(stage="ocr", event_type="warning", detail=f"画面 OCR 跳过，继续使用本地 ASR: {ocr_error}")
                    elif not has_usable_transcript and not req.disable_ocr:
                        ocr_path = _run_ocr_step(
                            metadata=metadata,
                            task_dir=task_dir,
                            transcript_path=None,
                            config=config,
                            tracker=tracker,
                            stage_detail="检测到人声极少，回退启用画面 OCR...",
                            skip_warning_prefix="画面 OCR 跳过",
                            run_label=run_label,
                        )
                        if ocr_path is not None:
                            used_ocr = True
                            full_bottom = task_dir / "ocr_bottom_full.txt"
                            fallback_src = full_bottom if (full_bottom.is_file() and full_bottom.stat().st_size > 40) else ocr_path
                            transcript_path.write_text(fallback_src.read_text(encoding="utf-8"), encoding="utf-8")
                            tracker.set_artifact("transcript", transcript_path)
                            base_source = ""

                if not (transcript_path.is_file() and transcript_path.stat().st_size > 0):
                    raise RuntimeError("未能从该视频提取到任何有效语音或画面文字内容。")
        except ASRNotImplementedError as exc:
            tracker.mark_failed("NO_SUBTITLE", str(exc), status="NEEDS_ASR")
            _emit_progress(
                status="NEEDS_ASR",
                error_code="NO_SUBTITLE",
                error_message=str(exc),
                progress_detail="该视频暂无字幕（ASR 扩展口未启用）",
            )
            return PipelineOutcome(
                status="NEEDS_ASR",
                task_dir=task_dir,
                metadata=metadata,
                error_code="NO_SUBTITLE",
                error_message=str(exc),
                elapsed_seconds=_elapsed(),
            )
        except (FetchError, ValueError, RuntimeError) as exc:
            msg = str(exc)
            err_code = _classify_fetch_error(msg, "FETCH_SUB_ERROR")
            tracker.mark_failed(err_code, msg)
            _emit_progress(
                status="FAILED",
                error_code=err_code,
                error_message=msg,
                progress_detail="字幕抓取或本地转写失败",
            )
            return PipelineOutcome(
                status="FAILED",
                task_dir=task_dir,
                metadata=metadata,
                error_code=err_code,
                error_message=msg,
                elapsed_seconds=_elapsed(),
            )

    transcript_source = combine_transcript_source(base_source, used_ocr)
    if transcript_source:
        metadata["transcript_source"] = transcript_source
        (task_dir / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _emit_progress(transcript_source=transcript_source)

    if hooks.is_canceled():
        tracker.mark_failed("USER_CANCELED", "用户取消任务", status="CANCELED")
        return PipelineOutcome(
            status="CANCELED",
            task_dir=task_dir,
            metadata=metadata,
            transcript_source=transcript_source,
            elapsed_seconds=_elapsed(),
        )

    # 3. Render prompt
    output_filename = f"summary_{prompt_name}.md"
    wants_insight = "{{INSIGHT_FILE}}" in prompt_template
    insight_filename = "insight.json" if wants_insight else None
    if insight_filename:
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

    # 4. Dry-run short-circuit or invoke AI CLI
    if req.dry_run:
        from core.runners import build_cli_command, build_instruction

        instruction = build_instruction(
            output_filename,
            task_dir=task_dir,
            insight_filename=insight_filename,
            include_ocr=used_ocr,
        )
        cmd = build_cli_command(
            cli=req.cli,
            instruction=instruction,
            model=req.model,
            extra_args=req.extra_cli_args or None,
        )
        tracker.emit(stage="dry_run", event_type="info", detail=f"dry-run: {' '.join(cmd)}")
        return PipelineOutcome(
            status="SUCCEEDED",
            task_dir=task_dir,
            summary_path=task_dir / output_filename,
            metadata=metadata,
            transcript_source=transcript_source,
            elapsed_seconds=_elapsed(),
        )

    tracker.set_stage(
        "summarize",
        "SUMMARIZING",
        detail=f"正在通过 Paseo ({config.paseo_profile}) 生成深度情报报告...",
    )
    try:
        def _on_agent_created(agent_id: str, profile: dict[str, Any]) -> None:
            resolved_model = (
                f"{profile['provider']}/{profile['model']}"
                if profile.get("model")
                else str(profile.get("provider") or "paseo")
            )
            _emit_progress(paseo_agent_id=agent_id, cli="paseo", model=resolved_model)

        result = run_cli_summarizer(
            cli=req.cli,
            task_dir=task_dir,
            output_filename=output_filename,
            model=req.model,
            extra_args=req.extra_cli_args or None,
            tracker=tracker,
            heartbeat_interval=config.heartbeat_interval,
            idle_timeout=config.idle_timeout,
            timeout=config.timeout,
            insight_filename=insight_filename,
            include_ocr=used_ocr,
            notes_dir=config.notes_dir or task_dir.parent,
            video_title=str(metadata.get("title") or metadata.get("bvid") or ""),
            task_id=req.run_id,
            paseo_profile=config.paseo_profile,
            paseo_workspace_title=config.paseo_workspace_title,
            paseo_home=config.paseo_home,
            on_agent_created=_on_agent_created,
            is_canceled=hooks.is_canceled,
        )
        if hooks.is_canceled():
            tracker.mark_failed("USER_CANCELED", "用户取消任务", status="CANCELED")
            return PipelineOutcome(
                status="CANCELED",
                task_dir=task_dir,
                metadata=metadata,
                transcript_source=transcript_source,
                elapsed_seconds=_elapsed(),
            )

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
            cli=result.cli,
            model=result.model,
            prompt_name=prompt_name,
            insight=insight_data,
            transcript_source=transcript_source or None,
        )
        tracker.mark_succeeded(result.output_file)
        insight_progress_fields: dict[str, Any] = {}
        if isinstance(insight_data, dict):
            motivations = insight_data.get("motivations") or []
            top_m = (
                str(motivations[0].get("type") or "").strip()
                if isinstance(motivations, list) and motivations and isinstance(motivations[0], dict)
                else ""
            )
            insight_progress_fields = {
                "value_score": insight_data.get("value_score"),
                "content_style": str(insight_data.get("content_style") or "").strip() or None,
                "watch_recommendation": str(insight_data.get("watch_recommendation") or "").strip() or None,
                "top_motivation": top_m or None,
                "value_verdict": str(insight_data.get("value_verdict") or "").strip() or None,
            }
        _emit_progress(
            status="SUCCEEDED",
            current_stage="done",
            progress_detail="总结已完成",
            pid=None,
            summary_path=str(result.output_file.resolve()),
            **insight_progress_fields,
        )
        return PipelineOutcome(
            status="SUCCEEDED",
            task_dir=task_dir,
            summary_path=result.output_file.resolve(),
            metadata=metadata,
            insight=insight_data,
            transcript_source=transcript_source,
            runner_result=result,
            elapsed_seconds=_elapsed(),
        )
    except RunnerTimeoutError as exc:
        if hooks.is_canceled():
            return PipelineOutcome(status="CANCELED", task_dir=task_dir, metadata=metadata, elapsed_seconds=_elapsed())
        tracker.mark_failed(exc.error_code, str(exc), status="TIMED_OUT")
        _emit_progress(
            status="TIMED_OUT",
            pid=None,
            error_code=exc.error_code,
            error_message=str(exc),
            progress_detail="总结超时中止",
        )
        return PipelineOutcome(
            status="TIMED_OUT",
            task_dir=task_dir,
            metadata=metadata,
            error_code=exc.error_code,
            error_message=str(exc),
            elapsed_seconds=_elapsed(),
        )
    except RunnerError as exc:
        if hooks.is_canceled():
            return PipelineOutcome(status="CANCELED", task_dir=task_dir, metadata=metadata, elapsed_seconds=_elapsed())
        tracker.mark_failed(exc.error_code, str(exc), status="FAILED")
        _emit_progress(
            status="FAILED",
            pid=None,
            error_code=exc.error_code,
            error_message=str(exc),
            progress_detail="CLI 总结失败",
        )
        return PipelineOutcome(
            status="FAILED",
            task_dir=task_dir,
            metadata=metadata,
            error_code=exc.error_code,
            error_message=str(exc),
            elapsed_seconds=_elapsed(),
        )
