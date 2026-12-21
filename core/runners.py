"""Paseo-backed AI runner for Media Insight summarization.

Replaces per-CLI subprocess adapters with a single unified Paseo Agent runtime
configured via a named Paseo profile (default: ``Media Insight``) inside a
dedicated Paseo workspace. The created ``agent_id`` is persisted on the task so
the user can directly continue follow-up Q&A in the exact same conversation.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .paseo_client import (
    SUMMARIZE_PROMPT_MARKER,
    PaseoError,
    get_paseo_logs,
    inspect_paseo_agent,
    start_paseo_agent,
    stop_paseo_agent,
)
from .tracker import TaskTracker

SUPPORTED_CLIS = ("paseo",)


class RunnerError(RuntimeError):
    """Raised when invoking the Paseo AI runtime fails."""

    def __init__(self, message: str, error_code: str = "PASEO_RUNNER_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


class RunnerTimeoutError(RunnerError):
    """Raised when the Paseo agent hits idle or total hard timeout."""


@dataclass
class RunnerResult:
    cli: str
    model: Optional[str]
    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_seconds: float
    output_file: Path
    agent_id: Optional[str] = None
    used_stdout_fallback: bool = False
    tokens: dict[str, int] = field(default_factory=dict)


def build_instruction(
    output_filename: str,
    task_dir: Optional[Path] = None,
    insight_filename: Optional[str] = None,
    include_ocr: bool = False,
) -> str:
    """Build a concise, unambiguous summarization instruction with exact task paths."""
    if task_dir is not None:
        base = task_dir.resolve()
        prompt_path = base / "prompt.rendered.md"
        meta_path = base / "metadata.json"
        context_path = base / "context.json"
        transcript_path = base / "transcript.txt"
        ocr_path = base / "ocr_notes.txt"
        out_path = base / output_filename

        input_files = [str(meta_path)]
        if context_path.is_file():
            input_files.append(str(context_path))
        input_files.append(str(transcript_path))
        if include_ocr and ocr_path.is_file() and ocr_path.stat().st_size > 0:
            input_files.append(str(ocr_path))
        inputs_desc = "、".join(input_files)

        if insight_filename:
            insight_path = base / insight_filename
            outputs_desc = (
                f"将最终纯净的 Markdown 报告正文写入 {out_path}，"
                f"并同时将合法 JSON 结构化摘要写入 {insight_path}"
            )
        else:
            outputs_desc = f"将最终纯净的 Markdown 总结正文写入 {out_path}"

        return (
            f"{SUMMARIZE_PROMPT_MARKER}\n"
            f"本次任务的工作目录为 {base}。请严格按照 {prompt_path} 的全部要求，"
            f"阅读 {inputs_desc}，并{outputs_desc}。"
            "禁止联网、禁止调用其他技能、禁止搜索或修改工作目录之外的任何文件。"
            "写完目标文件后，只需简短回复“已完成”即可。"
        )

    ocr_hint = "、ocr_notes.txt（若存在）" if include_ocr else ""
    if insight_filename:
        return (
            f"{SUMMARIZE_PROMPT_MARKER}\n"
            f"请严格按照当前目录下 prompt.rendered.md 的全部要求，阅读当前目录中的 "
            f"metadata.json、context.json（若存在）、transcript.txt{ocr_hint}，"
            f"将最终纯净的 Markdown 报告正文写入 {output_filename}，"
            f"并同时将合法 JSON 结构化摘要写入 {insight_filename}。"
            "禁止联网、禁止调用其他技能、禁止修改其他文件。"
        )
    return (
        f"{SUMMARIZE_PROMPT_MARKER}\n"
        f"请严格按照当前目录下 prompt.rendered.md 的全部要求，阅读当前目录中的 "
        f"metadata.json、context.json（若存在）、transcript.txt{ocr_hint}，并将最终纯净的 Markdown 总结正文写入 "
        f"当前目录下的 {output_filename}。禁止联网、禁止调用其他技能、禁止修改其他文件。"
    )


def build_cli_command(
    cli: str = "paseo",
    instruction: str = "",
    model: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
    profile_name: str = "Media Insight",
) -> list[str]:
    """Return a human-readable dry-run command summary for Paseo."""
    cmd = ["paseo", "run", "--profile", profile_name]
    if model:
        cmd.extend(["--model", model])
    if extra_args:
        cmd.extend(extra_args)
    if instruction:
        cmd.append(instruction)
    return cmd


def _summarize_timeline_item(item: dict[str, Any]) -> str:
    ev_type = str(item.get("type") or "")
    if ev_type == "tool_call":
        name = str(item.get("name") or "tool")
        status = str(item.get("status") or "")
        return f"工具调用: {name}" + (f" [{status}]" if status else "")
    if ev_type == "reasoning":
        text = str(item.get("text") or "")
        return f"深度思考中（{len(text)} 字符）" if text else "深度思考中..."
    if ev_type == "assistant_message":
        text = str(item.get("text") or "")
        return f"模型输出（{len(text)} 字符）" if text else ""
    if ev_type == "error":
        return f"Agent 报错: {item.get('message') or item.get('text') or item}"
    return ""


def _extract_last_assistant_text(items: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for it in items:
        if str(it.get("type") or "") == "assistant_message":
            txt = str(it.get("text") or "").strip()
            if txt:
                chunks.append(txt)
    return "\n\n".join(chunks).strip()


def run_cli_summarizer(
    cli: str,
    task_dir: Path,
    output_filename: str,
    model: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
    tracker: Optional[TaskTracker] = None,
    heartbeat_interval: int = 15,
    idle_timeout: int = 900,
    timeout: int = 1800,
    insight_filename: Optional[str] = None,
    include_ocr: bool = False,
    *,
    notes_dir: Optional[Path] = None,
    video_title: Optional[str] = None,
    task_id: Optional[str] = None,
    paseo_profile: str = "Media Insight",
    paseo_workspace_title: str = "Media Insight",
    paseo_home: Optional[Path] = None,
    on_agent_created: Optional[Callable[[str, dict[str, Any]], None]] = None,
    is_canceled: Optional[Callable[[], bool]] = None,
) -> RunnerResult:
    """Run summarization via a dedicated Paseo Agent and wait until completion."""
    del cli, model, extra_args  # Downstream provider/model are owned by the Paseo Profile

    output_file = task_dir / output_filename
    output_file.unlink(missing_ok=True)

    instruction = build_instruction(
        output_filename,
        task_dir=task_dir,
        insight_filename=insight_filename,
        include_ocr=include_ocr,
    )
    resolved_notes_dir = (notes_dir or task_dir.parent).resolve()
    agent_title = (video_title or task_dir.name).strip()
    if len(agent_title) > 96:
        agent_title = agent_title[:95] + "…"

    labels: dict[str, str] = {"source": "media-insight"}
    if task_id:
        labels["media_insight_task"] = task_id

    start_mono = time.monotonic()
    try:
        agent_id, profile = start_paseo_agent(
            prompt=instruction,
            title=agent_title,
            notes_dir=resolved_notes_dir,
            profile_name=paseo_profile,
            workspace_title=paseo_workspace_title,
            labels=labels,
            paseo_home=paseo_home,
        )
    except PaseoError as exc:
        raise RunnerError(str(exc), error_code=exc.error_code) from exc

    resolved_model = (
        f"{profile['provider']}/{profile['model']}"
        if profile.get("model")
        else str(profile.get("provider") or "paseo")
    )
    if on_agent_created is not None:
        on_agent_created(agent_id, profile)

    if tracker:
        tracker.emit(
            stage="summarize",
            event_type="process_started",
            detail=f"已启动 Paseo 会话 ({profile['name']} · {resolved_model})",
            data={"agent_id": agent_id, "profile": profile["name"], "model": resolved_model},
        )

    last_activity_mono = start_mono
    last_heartbeat_mono = start_mono
    last_output_size = 0
    seen_log_count = 0
    last_status = "running"
    consecutive_inspect_errors = 0
    final_items: list[dict[str, Any]] = []

    while True:
        if is_canceled and is_canceled():
            stop_paseo_agent(agent_id, paseo_home=paseo_home)
            raise RunnerError("用户已中止任务", error_code="USER_CANCELED")

        now = time.monotonic()
        elapsed = now - start_mono

        if timeout > 0 and elapsed >= timeout:
            stop_paseo_agent(agent_id, paseo_home=paseo_home)
            raise RunnerTimeoutError(
                f"Paseo 总结总耗时超过 {timeout}s，已中止会话 {agent_id}。",
                error_code="HARD_TIMEOUT",
            )

        if output_file.is_file():
            try:
                cur_size = output_file.stat().st_size
                if cur_size > last_output_size:
                    last_output_size = cur_size
                    last_activity_mono = now
            except OSError:
                pass

        try:
            info = inspect_paseo_agent(agent_id, paseo_home=paseo_home)
            consecutive_inspect_errors = 0
            last_status = info["status"]
        except PaseoError as exc:
            consecutive_inspect_errors += 1
            if consecutive_inspect_errors >= 5:
                raise RunnerError(f"无法持续获取 Paseo 会话状态: {exc}", error_code=exc.error_code) from exc
            time.sleep(1.5)
            continue

        # Poll timeline logs to detect liveness and mirror progress
        try:
            items = get_paseo_logs(agent_id, tail=200, paseo_home=paseo_home)
            final_items = items
            if len(items) > seen_log_count:
                new_items = items[seen_log_count:]
                seen_log_count = len(items)
                last_activity_mono = now
                if tracker:
                    for it in new_items[-4:]:
                        summary = _summarize_timeline_item(it)
                        if summary:
                            tracker.emit(
                                stage="summarize",
                                event_type=str(it.get("type") or "activity"),
                                detail=summary,
                            )
        except PaseoError:
            pass

        if last_status in {"idle", "done", "completed"}:
            break

        if last_status in {"error", "failed"}:
            err_detail = ""
            for it in reversed(final_items):
                if str(it.get("type") or "") == "error":
                    err_detail = str(it.get("message") or it.get("text") or "")
                    break
            raise RunnerError(
                f"Paseo Agent 执行失败: {err_detail or last_status}",
                error_code="PASEO_AGENT_FAILED",
            )

        if idle_timeout > 0 and (now - last_activity_mono) >= idle_timeout:
            stop_paseo_agent(agent_id, paseo_home=paseo_home)
            raise RunnerTimeoutError(
                f"Paseo 总结连续 {idle_timeout}s 无新进展，已中止会话 {agent_id}。",
                error_code="IDLE_TIMEOUT",
            )

        if tracker and heartbeat_interval > 0 and (now - last_heartbeat_mono) >= heartbeat_interval:
            last_heartbeat_mono = now
            tracker.emit(
                stage="summarize",
                event_type="heartbeat",
                detail=f"Paseo 深度分析中（{profile['name']} · 已耗时 {int(elapsed)}s）",
            )

        time.sleep(1.5)

    duration = round(time.monotonic() - start_mono, 2)
    assistant_text = _extract_last_assistant_text(final_items)
    used_stdout_fallback = False

    if not output_file.is_file() or output_file.stat().st_size == 0:
        if len(assistant_text) >= 120:
            output_file.write_text(assistant_text + "\n", encoding="utf-8")
            used_stdout_fallback = True
            if tracker:
                tracker.emit(
                    stage="summarize",
                    event_type="stdout_fallback",
                    detail=f"Agent 未直接落盘，已自动提取回复写入 {output_filename}（{len(assistant_text)} 字）",
                )
        else:
            raise RunnerError(
                f"Paseo 会话 {agent_id} 已结束，但未生成非空报告文件 {output_filename}。",
                error_code="EMPTY_OUTPUT",
            )

    tokens: dict[str, int] = {}
    try:
        final_info = inspect_paseo_agent(agent_id, paseo_home=paseo_home)
        usage = final_info.get("last_usage")
        if isinstance(usage, dict):
            for k in ("inputTokens", "outputTokens", "totalTokens"):
                if isinstance(usage.get(k), int):
                    tokens[k] = usage[k]
    except PaseoError:
        pass

    return RunnerResult(
        cli="paseo",
        model=resolved_model,
        command=["paseo", "run", "--profile", profile["name"], "--agent-id", agent_id],
        returncode=0,
        stdout=assistant_text,
        stderr="",
        duration_seconds=duration,
        output_file=output_file,
        agent_id=agent_id,
        used_stdout_fallback=used_stdout_fallback,
        tokens=tokens,
    )
