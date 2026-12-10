#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Single-entry workflow script for the bili-summarizer skill.

Pipeline:
1. Normalize Bilibili URL / BV ID & fetch metadata via yt-dlp
2. Create isolated per-task directory: <output-dir>/YYYYMMDD_<BV号>[_p<N>]
   with persisted state.json & events.jsonl
3. Download subtitles via yt-dlp (or invoke ASR extension hook if unavailable)
4. Clean raw subtitles into compact transcript.txt with sparse [MM:SS] timestamps
5. Render selected prompt template into prompt.rendered.md
6. Invoke opencode / pi / agy with cwd=task_dir (streaming JSON events + heartbeat)
7. Post-process and prepend standardized YAML Frontmatter
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
REPO_ROOT = SKILL_ROOT.parent.parent
PROMPTS_DIR = SKILL_ROOT / "resources" / "prompts"
DEFAULT_OUTPUT_DIR = Path.home() / ".local" / "share" / "media-insight" / "notes"

# Allow running directly via `uv run` or `python3` from any working directory
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if (REPO_ROOT / "core").is_dir() and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
    from core.net import install_ipv4_preference

    install_ipv4_preference()

from lib.asr import ASRNotImplementedError, get_asr_provider
from lib.cleaner import clean_subtitle_file
from lib.fetcher import FetchError, download_subtitles, fetch_metadata, normalize_source
from lib.runners import (
    SUPPORTED_CLIS,
    RunnerError,
    RunnerTimeoutError,
    build_cli_command,
    build_instruction,
    run_cli_summarizer,
)
from lib.tracker import TaskTracker
from lib.writer import (
    finalize_markdown,
    list_builtin_prompts,
    load_and_normalize_insight,
    load_prompt_template,
    render_prompt,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="summarize.py",
        description="抓取 B 站视频字幕并调用 opencode / pi / agy 生成结构化 Markdown 总结。",
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="B 站视频链接（支持普通链接、b23.tv 短链、?p=N 分P链接）或 BV 号",
    )
    parser.add_argument(
        "--cli",
        choices=SUPPORTED_CLIS,
        default="pi",
        help="用于分析总结的 AI CLI（默认: pi）",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="可选，透传给 CLI 的模型名称；不传时使用所选 CLI 的默认模型",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help=f"笔记根目录（默认: {DEFAULT_OUTPUT_DIR}），每次任务在目录下新建 YYYYMMDD_BV号 文件夹",
    )
    parser.add_argument(
        "--prompt",
        default="auto",
        help="分析模板名称（默认: auto 自适应深度情报，亦支持 legacy 模板或自定义 .md 路径）",
    )
    parser.add_argument(
        "--cookies-from-browser",
        default="edge",
        help='yt-dlp 读取浏览器 Cookie 的来源（默认: edge，支持 "edge:Profile 1"，传 none 禁用）',
    )
    parser.add_argument(
        "--cookies",
        default=None,
        help="可选，Netscape 格式 cookies.txt 文件路径（优先级高于 --cookies-from-browser）",
    )
    parser.add_argument(
        "--sub-langs",
        default="ai-zh,zh-CN,zh-Hans,zh-Hant,zh,en",
        help="yt-dlp 字幕语言优先级列表（默认: ai-zh,zh-CN,zh-Hans,zh-Hant,zh,en）",
    )
    parser.add_argument(
        "--timestamp-interval",
        type=int,
        default=30,
        help="清洗字幕时保留 [MM:SS] 时间戳的最小间隔秒数（默认: 30）",
    )
    parser.add_argument(
        "--reuse-transcript",
        action="store_true",
        help="若目标任务目录中已存在 transcript.txt，跳过抓取与清洗直接重跑总结",
    )
    parser.add_argument(
        "--no-enrich",
        action="store_true",
        help="跳过 UP 主画像、视频完整统计与热评补全（不生成 context.json）",
    )
    parser.add_argument(
        "--ocr",
        action="store_true",
        help="强制启用 macOS Vision OCR 提取画面硬字幕与花字（无平台字幕时已默认并行启用）",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="无平台字幕时禁用默认并行画面 OCR，仅跑本地 ASR",
    )
    parser.add_argument(
        "--no-asr",
        action="store_true",
        help="禁用无平台字幕时的本地 mlx-whisper ASR 兜底",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=int,
        default=15,
        help="CLI 静默思考/生成期间每隔多少秒输出一次心跳状态（默认: 15，0 为关闭）",
    )
    parser.add_argument(
        "--idle-timeout",
        type=int,
        default=180,
        help="CLI 连续无任何事件输出的最大等待秒数（默认: 180，0 为不限制）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="CLI 总结阶段的总时长上限秒数（默认: 600，0 为不限制）",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="静默模式：减少终端过程输出（仍完整记录 state.json / events.jsonl / run.log）",
    )
    parser.add_argument(
        "--extra-cli-arg",
        action="append",
        default=[],
        help="可重复传入，向目标 CLI 追加额外参数（例如 --extra-cli-arg=--verbose）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行抓取、清洗与 Prompt 渲染，打印将要执行的 CLI 命令但不调用 CLI",
    )
    parser.add_argument(
        "--list-prompts",
        action="store_true",
        help="列出所有内置总结 Prompt 模板并退出",
    )
    return parser.parse_args(argv)


def build_task_dir(output_root: Path, bvid: str, part: int) -> Path:
    date_prefix = datetime.now().strftime("%Y%m%d")
    folder_name = f"{date_prefix}_{bvid}" if part <= 1 else f"{date_prefix}_{bvid}_p{part}"
    task_dir = output_root.expanduser().resolve() / folder_name
    task_dir.mkdir(parents=True, exist_ok=True)
    return task_dir


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.list_prompts:
        prompts = list_builtin_prompts(PROMPTS_DIR)
        print("内置 Prompt 模板（位于 resources/prompts/）：")
        for name in prompts:
            print(f"  - {name}")
        return 0

    if not args.source:
        print("错误：请提供 B 站视频链接或 BV 号（或使用 --list-prompts 查看模板）。", file=sys.stderr)
        return 1

    try:
        prompt_name, prompt_template = load_prompt_template(
            args.prompt, PROMPTS_DIR, allow_custom_path=True
        )
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    # 1. Normalize input & resolve metadata
    try:
        canonical_url, parsed_bvid, parsed_part = normalize_source(args.source)
    except FetchError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    metadata: dict | None = None
    task_dir: Path | None = None
    reused_meta = False

    if args.reuse_transcript and parsed_bvid:
        candidate_dir = build_task_dir(args.output_dir, parsed_bvid, parsed_part or 1)
        meta_file = candidate_dir / "metadata.json"
        transcript_file = candidate_dir / "transcript.txt"
        if meta_file.is_file() and transcript_file.is_file():
            metadata = json.loads(meta_file.read_text(encoding="utf-8"))
            task_dir = candidate_dir
            reused_meta = True

    # Prefer explicit --cookies, else managed QR cookie under ~/.local/share/media-insight/credentials/
    effective_cookies = args.cookies
    if not effective_cookies:
        managed_cookie = Path.home() / ".local" / "share" / "media-insight" / "credentials" / "bilibili_cookies.txt"
        if managed_cookie.is_file():
            effective_cookies = str(managed_cookie)

    if metadata is None:
        if not args.quiet:
            print(f"[1/4] 获取视频元数据: {canonical_url}", flush=True)
        try:
            metadata = fetch_metadata(
                url=canonical_url,
                cookies=effective_cookies,
                cookies_from_browser=args.cookies_from_browser,
                fallback_bvid=parsed_bvid,
                fallback_part=parsed_part,
            )
        except FetchError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1

        task_dir = build_task_dir(args.output_dir, metadata["bvid"], int(metadata.get("part") or 1))
        meta_path = task_dir / "metadata.json"
        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    else:
        assert task_dir is not None
        meta_path = task_dir / "metadata.json"

    assert task_dir is not None
    tracker = TaskTracker(
        task_dir=task_dir,
        bvid=metadata["bvid"],
        part=int(metadata.get("part") or 1),
        cli=args.cli,
        model=args.model,
        prompt_name=prompt_name,
        quiet=args.quiet,
    )
    tracker.set_artifact("metadata", meta_path)

    if reused_meta:
        tracker.set_stage(
            "fetch_meta",
            "FETCHING_META",
            detail="reused existing metadata.json",
            data={"title": metadata["title"]},
            print_line=f"[1/4] 复用已有元数据与字幕: {task_dir}",
        )
    else:
        tracker.set_stage(
            "fetch_meta",
            "FETCHING_META",
            detail="fetched metadata",
            data={"title": metadata["title"], "duration": metadata["duration_str"]},
            print_line=(
                f"      任务目录: {task_dir}\n"
                f"      标题: {metadata['title']} | UP主: {metadata['author']} | 时长: {metadata['duration_str']}"
            ),
        )

    # 1.5 Enrich context (UP creator profile, recent works, full stats & top comments)
    context_path = task_dir / "context.json"
    if not args.no_enrich:
        if args.reuse_transcript and context_path.is_file() and context_path.stat().st_size > 0:
            tracker.set_artifact("context", context_path)
            tracker.emit(
                stage="enrich",
                event_type="stage_done",
                detail="reused existing context.json",
                print_line=f"      复用已有上下文文件: {context_path.name}",
            )
        else:
            tracker.set_stage(
                "enrich",
                "ENRICHING",
                detail="enriching creator profile, stats, and comments",
                print_line="      正在补全 UP 主画像、视频数据与热评...",
            )
            try:
                from core.sources.bilibili_enricher import enrich_bilibili_context

                context_data = enrich_bilibili_context(
                    bvid=metadata["bvid"],
                    metadata=metadata,
                    cookies_file=effective_cookies,
                )
                context_path.write_text(
                    json.dumps(context_data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                tracker.set_artifact("context", context_path)
                creator_info = context_data.get("creator") or {}
                comm_info = context_data.get("community") or {}
                enr_info = context_data.get("enrichment") or {}
                tracker.emit(
                    stage="enrich",
                    event_type="stage_done",
                    detail=f"sources={','.join(enr_info.get('sources_ok') or [])}",
                    data=enr_info,
                    print_line=(
                        f"      上下文已写入 {context_path.name} "
                        f"(粉丝: {creator_info.get('followers') or '未知'} | "
                        f"近期投稿: {len(creator_info.get('recent_works') or [])} | "
                        f"置顶/热评: {len(comm_info.get('pinned_comments') or [])}/{len(comm_info.get('top_comments') or [])})"
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                tracker.emit(
                    stage="enrich",
                    event_type="warning",
                    detail=f"context enrichment skipped: {exc}",
                    print_line=f"      [警告] 上下文补全跳过（不影响后续总结）: {exc}",
                )

    from core.media_cache import default_media_cache_dir
    from core.transcribers import (
        build_ocr_notes_from_frames,
        combine_transcript_source,
        detect_subtitle_source,
        extract_video_ocr,
        infer_transcript_source,
        scan_video_ocr_raw,
    )

    media_cache_dir = default_media_cache_dir()
    transcript_path = task_dir / "transcript.txt"
    ocr_notes_path = task_dir / "ocr_notes.txt"
    explicit_ocr = bool(args.ocr)
    base_source = ""
    used_ocr = False

    # 2. Download & clean subtitles (or run parallel local ASR + Vision OCR fallback)
    if args.reuse_transcript and transcript_path.is_file() and transcript_path.stat().st_size > 0:
        tracker.set_artifact("transcript", transcript_path)
        inferred = infer_transcript_source(task_dir, explicit=metadata.get("transcript_source"))
        base_source = inferred.replace("+ocr", "") if inferred != "ocr_only" else ""
        if ocr_notes_path.is_file() and ocr_notes_path.stat().st_size > 0:
            used_ocr = True
            tracker.set_artifact("ocr_notes", ocr_notes_path)
        tracker.set_stage(
            "fetch_sub",
            "CLEANING",
            detail="reused existing transcript.txt",
            print_line=f"[2/4] 跳过抓取，复用字幕文件: {transcript_path.name}",
        )
    else:
        tracker.set_stage(
            "fetch_sub",
            "FETCHING_SUB",
            detail="downloading subtitles via yt-dlp",
            print_line="[2/4] 抓取并清洗字幕...",
        )
        try:
            subtitle_path = download_subtitles(
                url=metadata["base_url"],
                task_dir=task_dir,
                cookies=effective_cookies,
                cookies_from_browser=args.cookies_from_browser,
                sub_langs=args.sub_langs,
            )
            if subtitle_path is not None:
                base_source = detect_subtitle_source(subtitle_path)
                tracker.set_artifact("raw_subtitle", subtitle_path)
                tracker.set_stage("clean_sub", "CLEANING", detail=f"cleaning {subtitle_path.name}")
                cleaned_text, stats = clean_subtitle_file(
                    subtitle_path=subtitle_path,
                    timestamp_interval=args.timestamp_interval,
                )
                transcript_path.write_text(cleaned_text, encoding="utf-8")
                tracker.set_artifact("transcript", transcript_path)
                tracker.emit(
                    stage="clean_sub",
                    event_type="stage_done",
                    detail=f"{stats['blocks']} blocks / {stats['char_count']} chars",
                    data=stats,
                    print_line=(
                        f"      字幕来源: {stats['source_file']} -> "
                        f"清洗后 {stats['blocks']} 段 / {stats['char_count']} 字符"
                    ),
                )
                if explicit_ocr:
                    ocr_path, ocr_stats = extract_video_ocr(
                        url=metadata["base_url"],
                        task_dir=task_dir,
                        transcript_path=transcript_path,
                        cookies=effective_cookies,
                        cookies_from_browser=args.cookies_from_browser,
                        cache_dir=media_cache_dir,
                        bvid=metadata.get("bvid"),
                        part=int(metadata.get("part") or 1),
                    )
                    tracker.set_artifact("ocr_notes", ocr_path)
                    used_ocr = True
            else:
                provider_name = "unimplemented" if args.no_asr else "mlx_whisper"
                run_parallel_ocr = (not args.no_ocr) and (not args.no_asr)
                tracker.set_stage(
                    "asr",
                    "TRANSCRIBING",
                    detail="running parallel local ASR + Vision OCR" if run_parallel_ocr else "running local ASR",
                    print_line=(
                        "      无平台字幕，并行启动本地 MLX-Whisper ASR 与 macOS Vision OCR..."
                        if run_parallel_ocr
                        else "      无平台字幕，启动本地 MLX-Whisper 语音转写..."
                    ),
                )
                asr_provider = get_asr_provider(provider_name)

                def _run_asr():
                    return asr_provider.transcribe(
                        url=metadata["base_url"],
                        task_dir=task_dir,
                        metadata=metadata,
                        cookies=effective_cookies,
                        cookies_from_browser=args.cookies_from_browser,
                        cache_dir=media_cache_dir,
                    )

                def _run_ocr():
                    return scan_video_ocr_raw(
                        url=metadata["base_url"],
                        task_dir=task_dir,
                        cookies=effective_cookies,
                        cookies_from_browser=args.cookies_from_browser,
                        cache_dir=media_cache_dir,
                        bvid=metadata.get("bvid"),
                        part=int(metadata.get("part") or 1),
                    )

                ocr_frames = None
                ocr_meta = None
                if run_parallel_ocr:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fut_asr = pool.submit(_run_asr)
                        fut_ocr = pool.submit(_run_ocr)
                        subtitle_path, asr_stats = fut_asr.result()
                        try:
                            ocr_frames, ocr_meta = fut_ocr.result()
                        except Exception as exc:  # noqa: BLE001
                            tracker.emit(stage="ocr", event_type="warning", detail=f"OCR skipped: {exc}")
                else:
                    subtitle_path, asr_stats = _run_asr()

                base_source = "local_asr"
                tracker.set_artifact("raw_subtitle", subtitle_path)
                tracker.emit(
                    stage="asr",
                    event_type="stage_done",
                    detail=f"ASR done ({asr_stats['segments']} segs / {asr_stats['char_count']} chars / {asr_stats['elapsed_seconds']}s)",
                    data=asr_stats,
                    print_line=(
                        f"      本地 ASR 完成: {asr_stats['segments']} 段 / "
                        f"{asr_stats['char_count']} 字 / 耗时 {asr_stats['elapsed_seconds']}s"
                    ),
                )
                if subtitle_path.is_file() and subtitle_path.stat().st_size > 0:
                    cleaned_text, stats = clean_subtitle_file(
                        subtitle_path=subtitle_path,
                        timestamp_interval=args.timestamp_interval,
                    )
                    transcript_path.write_text(cleaned_text, encoding="utf-8")
                    tracker.set_artifact("transcript", transcript_path)
                else:
                    transcript_path.write_text("", encoding="utf-8")
                    base_source = ""

                if ocr_frames is not None:
                    has_usable = len(transcript_path.read_text(encoding="utf-8").strip()) >= 80
                    ocr_path, ocr_stats = build_ocr_notes_from_frames(
                        frame_results=ocr_frames,
                        task_dir=task_dir,
                        transcript_path=transcript_path if has_usable else None,
                        interval_sec=float((ocr_meta or {}).get("interval_sec") or 2.0),
                        scan_meta=ocr_meta,
                    )
                    tracker.set_artifact("ocr_notes", ocr_path)
                    used_ocr = True
                    if not has_usable:
                        full_bottom = task_dir / "ocr_bottom_full.txt"
                        fallback_src = full_bottom if (full_bottom.is_file() and full_bottom.stat().st_size > 40) else ocr_path
                        transcript_path.write_text(fallback_src.read_text(encoding="utf-8"), encoding="utf-8")
                        base_source = ""
        except ASRNotImplementedError as exc:
            tracker.mark_failed("NO_SUBTITLE", str(exc), status="NEEDS_ASR")
            print(f"\n[无字幕提示]\n{exc}", file=sys.stderr)
            return 2
        except (FetchError, ValueError, RuntimeError) as exc:
            tracker.mark_failed("FETCH_OR_CLEAN_ERROR", str(exc))
            print(f"错误：{exc}", file=sys.stderr)
            return 1

    transcript_source = combine_transcript_source(base_source, used_ocr)
    if transcript_source:
        metadata["transcript_source"] = transcript_source
        meta_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 3. Render prompt template into task_dir
    output_filename = f"summary_{prompt_name}.md"
    wants_insight = "{{INSIGHT_FILE}}" in prompt_template
    insight_filename = "insight.json" if wants_insight else None
    rendered_prompt = render_prompt(
        template=prompt_template,
        metadata=metadata,
        output_filename=output_filename,
        insight_filename=insight_filename or "insight.json",
    )
    prompt_file = task_dir / "prompt.rendered.md"
    prompt_file.write_text(rendered_prompt, encoding="utf-8")
    tracker.set_artifact("prompt", prompt_file)
    tracker.set_stage(
        "render_prompt",
        "RENDERING_PROMPT",
        detail=f"rendered {prompt_name}",
        print_line=f"[3/4] 已生成分析指令: {prompt_file.name}（模式: {prompt_name}）",
    )

    if args.dry_run:
        instruction = build_instruction(
            output_filename,
            task_dir=task_dir,
            insight_filename=insight_filename,
            include_ocr=used_ocr,
        )
        cmd = build_cli_command(
            cli=args.cli,
            instruction=instruction,
            model=args.model,
            extra_args=args.extra_cli_arg,
        )
        tracker.emit(stage="dry_run", event_type="dry_run", detail="skipped CLI execution")
        print("[4/4] --dry-run 模式，不调用 CLI。将执行的命令如下：", flush=True)
        print(f"      CWD: {task_dir}", flush=True)
        print("      CMD: " + " ".join(shlex.quote(part) for part in cmd), flush=True)
        return 0

    # 4. Invoke AI CLI (streaming JSON events + heartbeat) & finalize YAML Frontmatter
    model_desc = args.model or "CLI 默认模型"
    tracker.set_stage(
        "summarize",
        "SUMMARIZING",
        detail=f"running {args.cli} ({model_desc})",
        print_line=f"[4/4] 调用 {args.cli}（模型: {model_desc}）生成深度情报报告（实时事件流 + {args.heartbeat_interval}s 心跳）...",
    )
    insight_data = None
    try:
        result = run_cli_summarizer(
            cli=args.cli,
            task_dir=task_dir,
            output_filename=output_filename,
            model=args.model,
            extra_args=args.extra_cli_arg,
            tracker=tracker,
            heartbeat_interval=args.heartbeat_interval,
            idle_timeout=args.idle_timeout,
            timeout=args.timeout,
            insight_filename=insight_filename,
            include_ocr=used_ocr,
        )
        if insight_filename:
            insight_path = task_dir / insight_filename
            insight_data = load_and_normalize_insight(insight_path)
            if insight_data is not None:
                tracker.set_artifact("insight", insight_path)

        tracker.set_stage("finalize", "FINALIZING", detail="injecting YAML Frontmatter")
        finalize_markdown(
            output_path=result.output_file,
            metadata=metadata,
            cli=args.cli,
            model=args.model,
            prompt_name=prompt_name,
            insight=insight_data,
            transcript_source=transcript_source or None,
        )
        tracker.mark_succeeded(result.output_file)
    except KeyboardInterrupt:
        tracker.mark_failed("USER_INTERRUPTED", "用户中断执行", status="CANCELED")
        print("\n已中止任务，子进程组已清理。", file=sys.stderr)
        return 130
    except RunnerTimeoutError as exc:
        tracker.mark_failed(exc.error_code, str(exc), status="TIMED_OUT")
        print(f"错误：{exc}", file=sys.stderr)
        return 124
    except RunnerError as exc:
        tracker.mark_failed(exc.error_code, str(exc), status="FAILED")
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    fallback_note = "（已自动从结构化回复提取写入）" if result.used_stdout_fallback else ""
    tokens_note = ""
    if any(result.tokens.values()):
        tokens_note = (
            f" | tokens in:{result.tokens['input']} "
            f"out:{result.tokens['output']} reasoning:{result.tokens['reasoning']}"
        )
    print(f"\n完成！耗时 {result.duration_seconds:.1f}s{tokens_note}{fallback_note}", flush=True)
    print(f"任务目录: {task_dir}", flush=True)
    print(f"总结文件: {result.output_file}", flush=True)
    print(f"状态/事件: {tracker.state_path.name} / {tracker.events_path.name}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
