#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Single-entry CLI workflow script for the bili-summarizer skill.

Delegates execution to ``core.pipeline.run_media_pipeline`` so CLI and headless
server stay 100% consistent in behavior (on-demand cookie refresh, dual-track
ASR + Vision OCR, duration guard, insight normalization, and frontmatter).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
REPO_ROOT = SKILL_ROOT.parent.parent
PROMPTS_DIR = SKILL_ROOT / "resources" / "prompts"

if (REPO_ROOT / "core").is_dir() and str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from core.media_cache import default_media_cache_dir
from core.net import install_ipv4_preference
from core.pipeline import PipelineConfig, PipelineHooks, PipelineRequest, run_media_pipeline
from core.runners import SUPPORTED_CLIS
from core.writer import list_builtin_prompts

install_ipv4_preference()


def _default_data_dir() -> Path:
    return Path(
        os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight") or "~/.local/share/media-insight"
    ).expanduser().resolve()


DEFAULT_OUTPUT_DIR = _default_data_dir() / "notes"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="summarize.py",
        description="抓取 B 站视频字幕并通过 Paseo Profile 生成结构化 Markdown 深度研报。",
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="B 站视频链接（支持普通链接、b23.tv 短链、?p=N 分P链接）或 BV 号",
    )
    parser.add_argument("--cli", choices=SUPPORTED_CLIS, default="paseo", help="AI 执行引擎（统一为 paseo）")
    parser.add_argument("--paseo-profile", default="Media Insight", help="Paseo Agent Profile 名称（默认: Media Insight）")
    parser.add_argument("--model", default=None, help="保留兼容参数（实际模型由 Paseo Profile 决定）")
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
    parser.add_argument("--no-enrich", action="store_true", help="跳过 UP 主画像、视频完整统计与热评补全")
    parser.add_argument(
        "--ocr",
        action="store_true",
        help="强制启用 macOS Vision OCR 提取画面硬字幕与花字（无平台字幕时已默认并行启用）",
    )
    parser.add_argument("--no-ocr", action="store_true", help="无平台字幕时禁用默认并行画面 OCR，仅跑本地 ASR")
    parser.add_argument("--no-asr", action="store_true", help="禁用无平台字幕时的本地 mlx-whisper ASR 兜底")
    parser.add_argument("--heartbeat-interval", type=int, default=15, help="心跳间隔秒数（默认: 15，0 为关闭）")
    parser.add_argument("--idle-timeout", type=int, default=180, help="无事件最大等待秒数（默认: 180，0 为不限制）")
    parser.add_argument("--timeout", type=int, default=600, help="CLI 总结总时长上限秒数（默认: 600，0 为不限制）")
    parser.add_argument("--quiet", action="store_true", help="静默模式：减少终端过程输出")
    parser.add_argument("--extra-cli-arg", action="append", default=[], help="向目标 CLI 追加额外参数")
    parser.add_argument("--dry-run", action="store_true", help="仅执行抓取、清洗与 Prompt 渲染，不调用 CLI")
    parser.add_argument("--list-prompts", action="store_true", help="列出所有内置总结 Prompt 模板并退出")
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

    data_dir = _default_data_dir()
    credentials_dir = data_dir / "credentials"
    explicit_cookies = args.cookies
    effective_cookies = explicit_cookies
    if not effective_cookies:
        managed_cookie = credentials_dir / "bilibili_cookies.txt"
        if managed_cookie.is_file():
            effective_cookies = str(managed_cookie)

    try:
        ocr_max_duration = max(0, int(os.getenv("MEDIA_INSIGHT_OCR_MAX_DURATION", "3600") or "3600"))
    except ValueError:
        ocr_max_duration = 3600

    config = PipelineConfig(
        prompts_dir=PROMPTS_DIR,
        media_cache_dir=default_media_cache_dir(),
        credentials_dir=credentials_dir,
        cookies_file=effective_cookies,
        explicit_cookies_file=explicit_cookies,
        cookies_from_browser=args.cookies_from_browser,
        heartbeat_interval=args.heartbeat_interval,
        idle_timeout=args.idle_timeout,
        timeout=args.timeout,
        ocr_max_duration=ocr_max_duration,
        allow_custom_prompt_path=True,
        on_demand_cookie_refresh=True,
        notes_dir=args.output_dir,
        paseo_profile=args.paseo_profile,
    )
    req = PipelineRequest(
        source=args.source,
        prompt=args.prompt,
        cli=args.cli,
        model=args.model,
        reuse_transcript=bool(args.reuse_transcript),
        enable_ocr=bool(args.ocr),
        disable_ocr=bool(args.no_ocr),
        asr_provider="unimplemented" if args.no_asr else "mlx_whisper",
        sub_langs=args.sub_langs,
        timestamp_interval=args.timestamp_interval,
        extra_cli_args=list(args.extra_cli_arg or []),
        skip_enrich=bool(args.no_enrich),
        dry_run=bool(args.dry_run),
        quiet=bool(args.quiet),
    )

    output_root = args.output_dir.expanduser().resolve()

    def _find_cli_reusable(bvid: str, part: int) -> Path | None:
        candidate = build_task_dir(output_root, bvid, part)
        if (candidate / "metadata.json").is_file() and (candidate / "transcript.txt").is_file():
            return candidate
        return None

    hooks = PipelineHooks(
        allocate_task_dir=lambda bvid, part: build_task_dir(output_root, bvid, part),
        find_reusable_dir=_find_cli_reusable if args.reuse_transcript else None,
        on_log=lambda msg: print(msg, flush=True),
    )

    outcome = run_media_pipeline(req=req, config=config, hooks=hooks)
    if outcome.status == "SUCCEEDED":
        if not args.quiet:
            if args.dry_run:
                print(f"[dry-run] 已准备目录与指令: {outcome.task_dir}")
            else:
                print(f"完成！总结已保存至: {outcome.summary_path} (耗时 {outcome.elapsed_seconds:.1f}s)")
        return 0

    print(f"错误 ({outcome.error_code or outcome.status})：{outcome.error_message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
