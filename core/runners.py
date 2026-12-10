"""Adapters for invoking AI CLIs (opencode, pi, agy) with streaming JSON events,
periodic heartbeats during quiet reasoning, timeouts, and process-group cleanup.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Optional

from .tracker import TaskTracker

SUPPORTED_CLIS = ("opencode", "pi", "agy")

ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

# Server-only secrets/config stripped from untrusted AI CLI child processes
_STRIPPED_SERVER_ENV_KEYS = (
    "BILI_API_TOKEN",
    "MEDIA_INSIGHT_API_TOKEN",
    "BILI_COOKIES_FILE",
    "BILI_COOKIES_FROM_BROWSER",
)


class RunnerError(RuntimeError):
    """Raised when invoking the configured AI CLI fails."""

    def __init__(self, message: str, error_code: str = "CLI_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


class RunnerTimeoutError(RunnerError):
    """Raised when the CLI hits idle or total hard timeout."""


@dataclass
class NormalizedEvent:
    kind: str  # step_start | thinking | tool_call | tool_result | text | step_finish | error | raw
    summary: str = ""
    assistant_text: str = ""
    is_delta: bool = False
    tokens: dict[str, int] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)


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
    used_stdout_fallback: bool = False
    tokens: dict[str, int] = field(default_factory=dict)


def build_instruction(
    output_filename: str,
    task_dir: Optional[Path] = None,
    insight_filename: Optional[str] = None,
    include_ocr: bool = False,
) -> str:
    """Short, unambiguous instruction telling the CLI exact file paths inside task_dir."""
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
            f"本次任务的工作目录为 {base}。请严格按照 {prompt_path} 的全部要求，"
            f"阅读 {inputs_desc}，并{outputs_desc}。"
            "禁止联网、禁止调用其他技能、禁止搜索或修改工作目录之外的任何文件。"
        )

    ocr_hint = "、ocr_notes.txt（若存在）" if include_ocr else ""
    if insight_filename:
        return (
            f"请严格按照当前目录下 prompt.rendered.md 的全部要求，阅读当前目录中的 "
            f"metadata.json、context.json（若存在）、transcript.txt{ocr_hint}，"
            f"将最终纯净的 Markdown 报告正文写入 {output_filename}，"
            f"并同时将合法 JSON 结构化摘要写入 {insight_filename}。"
            "禁止联网、禁止调用其他技能、禁止修改其他文件。"
        )
    return (
        f"请严格按照当前目录下 prompt.rendered.md 的全部要求，阅读当前目录中的 "
        f"metadata.json、context.json（若存在）、transcript.txt{ocr_hint}，并将最终纯净的 Markdown 总结正文写入 "
        f"当前目录下的 {output_filename}。禁止联网、禁止调用其他技能、禁止修改其他文件。"
    )


def build_cli_command(
    cli: str,
    instruction: str,
    model: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
) -> list[str]:
    """Construct the non-interactive streaming-JSON command line for opencode / pi / agy."""
    if cli not in SUPPORTED_CLIS:
        raise RunnerError(f"不支持的 CLI: {cli}。可选: {', '.join(SUPPORTED_CLIS)}", error_code="UNSUPPORTED_CLI")

    extra = list(extra_args or [])

    if cli == "opencode":
        cmd = ["opencode", "run", "--standalone", "--format", "json", "--thinking", "--auto", "--archived"]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra)
        cmd.append(instruction)
        return cmd

    if cli == "pi":
        cmd = ["pi", "--mode", "json", "--no-session"]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra)
        cmd.append(instruction)
        return cmd

    if cli == "agy":
        cmd = [
            "agy",
            "--print",
            instruction,
            "--output-format",
            "stream-json",
            "--mode",
            "accept-edits",
            "--disable-slash-commands",
        ]
        if model:
            cmd.extend(["--model", model])
        cmd.extend(extra)
        return cmd

    raise RunnerError(f"未实现的 CLI 适配器: {cli}", error_code="UNSUPPORTED_CLI")


def _strip_ansi(text: str) -> str:
    return ANSI_ESCAPE_RE.sub("", text)


def _compact_tool_target(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in ("filePath", "file_path", "path", "Path", "filename", "command", "pattern"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            text = val.strip()
            if "/" in text:
                text = Path(text).name
            return text[:60]
    return ""


def _parse_opencode_event(payload: dict[str, Any]) -> NormalizedEvent:
    ev_type = str(payload.get("type") or "")
    part = payload.get("part") if isinstance(payload.get("part"), dict) else {}

    if ev_type == "step_start":
        return NormalizedEvent(kind="step_start", summary="开始新推理步骤")

    if ev_type == "reasoning":
        text = str(part.get("text") or "")
        return NormalizedEvent(
            kind="thinking",
            summary=f"推理完成（{len(text)} 字符）" if text else "推理中...",
            data={"chars": len(text)},
        )

    if ev_type in {"tool_use", "tool", "tool_call"}:
        tool_name = str(part.get("tool") or part.get("name") or payload.get("tool") or "tool")
        state = part.get("state") if isinstance(part.get("state"), dict) else {}
        status = str(state.get("status") or part.get("status") or "")
        target = _compact_tool_target(state.get("input") or part.get("input"))
        target_str = f" ({target})" if target else ""
        status_str = f" [{status}]" if status else ""
        return NormalizedEvent(
            kind="tool_call",
            summary=f"工具调用: {tool_name}{target_str}{status_str}",
            data={"tool": tool_name, "target": target, "status": status},
        )

    if ev_type == "text":
        text = str(part.get("text") or payload.get("text") or "")
        return NormalizedEvent(
            kind="text",
            summary=f"收到模型回复（{len(text)} 字符）",
            assistant_text=text,
            data={"chars": len(text)},
        )

    if ev_type == "step_finish":
        tokens_raw = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        tokens = {
            "input": int(tokens_raw.get("input") or 0),
            "output": int(tokens_raw.get("output") or 0),
            "reasoning": int(tokens_raw.get("reasoning") or 0),
        }
        reason = str(part.get("reason") or "done")
        return NormalizedEvent(
            kind="step_finish",
            summary=(
                f"步骤结束 ({reason}) | tokens in:{tokens['input']} "
                f"out:{tokens['output']} reasoning:{tokens['reasoning']}"
            ),
            tokens=tokens,
            data={"reason": reason, "tokens": tokens},
        )

    if ev_type == "error":
        err = payload.get("error") or part.get("error") or payload.get("message") or str(payload)
        return NormalizedEvent(kind="error", summary=f"CLI 报错: {err}", data={"error": str(err)})

    return NormalizedEvent(kind="raw", summary=f"事件: {ev_type}" if ev_type else "")


def _parse_pi_event(payload: dict[str, Any]) -> NormalizedEvent:
    ev_type = str(payload.get("type") or "")

    if ev_type == "tool_execution_start":
        tool_name = str(payload.get("toolName") or payload.get("tool") or "tool")
        target = _compact_tool_target(payload.get("args") or payload.get("input"))
        suffix = f" ({target})" if target else ""
        return NormalizedEvent(
            kind="tool_call",
            summary=f"工具调用: {tool_name}{suffix}",
            data={"tool": tool_name, "target": target},
        )

    if ev_type == "tool_execution_end":
        tool_name = str(payload.get("toolName") or payload.get("tool") or "tool")
        is_err = bool(payload.get("isError"))
        return NormalizedEvent(
            kind="tool_result",
            summary=f"工具完成: {tool_name}" + (" [失败]" if is_err else ""),
            data={"tool": tool_name, "is_error": is_err},
        )

    if ev_type in {"message_update", "message_end"}:
        delta = payload.get("assistantMessageEvent") if isinstance(payload.get("assistantMessageEvent"), dict) else {}
        delta_type = str(delta.get("type") or "")
        if delta_type == "text_delta":
            chunk = str(delta.get("delta") or "")
            return NormalizedEvent(kind="text", summary="", assistant_text=chunk, is_delta=True)
        if delta_type == "thinking_start":
            return NormalizedEvent(kind="thinking", summary="开始思考...")
        if delta_type == "thinking_end":
            return NormalizedEvent(kind="thinking", summary="思考完成")
        # Full message fallback on message_end
        msg = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        if ev_type == "message_end" and msg.get("role") == "assistant":
            content = msg.get("content")
            if isinstance(content, list):
                texts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
                joined = "".join(texts)
                if joined:
                    return NormalizedEvent(
                        kind="text",
                        summary=f"收到模型回复（{len(joined)} 字符）",
                        assistant_text=joined,
                    )
        return NormalizedEvent(kind="raw", summary="")

    if ev_type in {"turn_end", "agent_end"}:
        return NormalizedEvent(kind="step_finish", summary=f"执行事件: {ev_type}")

    if ev_type == "error":
        return NormalizedEvent(kind="error", summary=f"CLI 报错: {payload.get('error') or payload}")

    return NormalizedEvent(kind="raw", summary="")


def _parse_agy_event(payload: dict[str, Any]) -> NormalizedEvent:
    ev_type = str(payload.get("type") or payload.get("event") or "")

    if ev_type in {"tool_use", "tool_call"}:
        tool_name = str(payload.get("name") or payload.get("tool") or "tool")
        target = _compact_tool_target(payload.get("input") or payload.get("args"))
        suffix = f" ({target})" if target else ""
        return NormalizedEvent(
            kind="tool_call",
            summary=f"工具调用: {tool_name}{suffix}",
            data={"tool": tool_name, "target": target},
        )

    if ev_type in {"tool_result"}:
        tool_name = str(payload.get("name") or payload.get("tool") or "tool")
        return NormalizedEvent(kind="tool_result", summary=f"工具完成: {tool_name}")

    if ev_type in {"thinking", "thought", "reasoning"}:
        text = str(payload.get("text") or payload.get("content") or "")
        return NormalizedEvent(
            kind="thinking",
            summary=f"推理中（{len(text)} 字符）" if text else "推理中...",
        )

    if ev_type in {"assistant", "message", "text", "result", "delta"}:
        text = ""
        if isinstance(payload.get("result"), str):
            text = payload["result"]
        elif isinstance(payload.get("text"), str):
            text = payload["text"]
        elif isinstance(payload.get("delta"), str):
            text = payload["delta"]
        elif isinstance(payload.get("content"), str):
            text = payload["content"]
        elif isinstance(payload.get("message"), dict):
            content = payload["message"].get("content")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "".join(
                    str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("type") == "text"
                )
        if text:
            is_delta = ev_type == "delta"
            summary = f"收到模型回复（{len(text)} 字符）" if not is_delta else ""
            return NormalizedEvent(kind="text", summary=summary, assistant_text=text, is_delta=is_delta)
        if ev_type == "result":
            return NormalizedEvent(kind="step_finish", summary="执行完成")

    if ev_type == "error":
        return NormalizedEvent(kind="error", summary=f"CLI 报错: {payload.get('error') or payload.get('message') or payload}")

    return NormalizedEvent(kind="raw", summary="")


def parse_cli_event(cli: str, line: str) -> Optional[NormalizedEvent]:
    """Parse one stdout line from opencode / pi / agy into a normalized event."""
    cleaned = _strip_ansi(line).strip()
    if not cleaned:
        return None

    if cleaned.startswith("{") and cleaned.endswith("}"):
        try:
            payload = json.loads(cleaned)
        except json.JSONDecodeError:
            return NormalizedEvent(kind="raw", summary=cleaned[:120], assistant_text=cleaned)

        if isinstance(payload, dict):
            if cli == "opencode":
                return _parse_opencode_event(payload)
            if cli == "pi":
                return _parse_pi_event(payload)
            if cli == "agy":
                return _parse_agy_event(payload)

    return NormalizedEvent(kind="raw", summary=cleaned[:120], assistant_text=cleaned)


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Safely terminate the subprocess and its entire process group."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except PermissionError:
        proc.terminate()

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)

    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.kill()


def run_cli_summarizer(
    cli: str,
    task_dir: Path,
    output_filename: str,
    model: Optional[str] = None,
    extra_args: Optional[list[str]] = None,
    tracker: Optional[TaskTracker] = None,
    heartbeat_interval: int = 15,
    idle_timeout: int = 180,
    timeout: int = 600,
    insight_filename: Optional[str] = None,
    include_ocr: bool = False,
) -> RunnerResult:
    """Execute the chosen AI CLI inside task_dir with live event streaming,
    periodic heartbeats during quiet reasoning, and process-group timeout protection.
    """
    binary = shutil.which(cli)
    if not binary:
        raise RunnerError(
            f"未在 PATH 中找到 '{cli}' 命令。请确认已安装 '{cli}' 并将其加入 PATH，或通过 --cli 切换到其他已安装的 CLI。",
            error_code="CLI_NOT_FOUND",
        )

    instruction = build_instruction(
        output_filename,
        task_dir=task_dir,
        insight_filename=insight_filename,
        include_ocr=include_ocr,
    )
    command = build_cli_command(cli=cli, instruction=instruction, model=model, extra_args=extra_args)

    output_file = task_dir / output_filename
    before_mtime = output_file.stat().st_mtime if output_file.exists() else None
    log_path = task_dir / "run.log"
    if tracker:
        tracker.set_artifact("run_log", log_path)

    cmd_str = " ".join(shlex.quote(part) for part in command)

    stdout_raw_chunks: list[str] = []
    stderr_raw_chunks: list[str] = []
    delta_chunks: list[str] = []
    final_messages: list[str] = []
    total_tokens = {"input": 0, "output": 0, "reasoning": 0}

    state_lock = threading.Lock()
    start_mono = time.monotonic()
    last_activity_mono = start_mono
    last_display_mono = start_mono
    last_phase_hint = "初始化 / 思考中"
    timeout_error: list[RunnerTimeoutError] = []
    log_closed = False
    stop_monitor = threading.Event()

    with log_path.open("w", encoding="utf-8") as log_file:
        log_file.write(f"Command: {cmd_str}\nCWD: {task_dir}\n\n===== LIVE RAW LOG =====\n")
        log_file.flush()

        child_env = os.environ.copy()
        for secret_key in _STRIPPED_SERVER_ENV_KEYS:
            child_env.pop(secret_key, None)
        child_env["PWD"] = str(task_dir.resolve())

        proc = subprocess.Popen(
            command,
            cwd=str(task_dir),
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            start_new_session=True,
        )
        if tracker:
            tracker.set_pid(proc.pid)

        def _pump_stdout(pipe: Optional[IO[str]]) -> None:
            nonlocal last_activity_mono, last_display_mono, last_phase_hint
            if pipe is None:
                return
            try:
                for line in pipe:
                    now = time.monotonic()
                    event = parse_cli_event(cli, line)
                    with state_lock:
                        stdout_raw_chunks.append(line)
                        if not log_closed:
                            log_file.write(line)
                            log_file.flush()
                        last_activity_mono = now

                        if event:
                            if event.assistant_text:
                                if event.is_delta:
                                    delta_chunks.append(event.assistant_text)
                                else:
                                    final_messages.append(event.assistant_text)
                            if event.tokens:
                                for k in ("input", "output", "reasoning"):
                                    total_tokens[k] += int(event.tokens.get(k) or 0)
                                if tracker:
                                    tracker.add_tokens(event.tokens)
                            if event.summary:
                                last_phase_hint = event.summary
                                last_display_mono = now
                                elapsed = int(now - start_mono)
                                line_out = f"      [{cli} +{elapsed:3d}s] {event.summary}"
                                if tracker:
                                    tracker.emit(
                                        stage="summarize",
                                        event_type=event.kind,
                                        detail=event.summary,
                                        data=event.data,
                                        print_line=line_out,
                                    )
                                else:
                                    print(line_out, flush=True)
            finally:
                pipe.close()

        def _pump_stderr(pipe: Optional[IO[str]]) -> None:
            nonlocal last_activity_mono
            if pipe is None:
                return
            try:
                for line in pipe:
                    now = time.monotonic()
                    with state_lock:
                        stderr_raw_chunks.append(line)
                        if not log_closed:
                            log_file.write(f"[stderr] {line}")
                            log_file.flush()
                        last_activity_mono = now
            finally:
                pipe.close()

        def _monitor() -> None:
            nonlocal last_display_mono
            while not stop_monitor.wait(1.0):
                if proc.poll() is not None:
                    return
                now = time.monotonic()
                with state_lock:
                    elapsed = now - start_mono
                    idle_s = now - last_activity_mono
                    quiet_s = now - last_display_mono
                    hint = last_phase_hint

                # Check output file growth as a real liveness indicator too
                file_note = ""
                try:
                    st = output_file.stat()
                    if (before_mtime is None or st.st_mtime > before_mtime) and st.st_size > 0:
                        file_note = f"，已检测到 {output_filename} ({st.st_size} 字节)"
                except OSError:
                    pass

                if timeout > 0 and elapsed >= timeout:
                    err = RunnerTimeoutError(
                        f"CLI '{cli}' 超过总时长上限（{timeout}s），已中止进程组。日志: {log_path}",
                        error_code="CLI_HARD_TIMEOUT",
                    )
                    with state_lock:
                        timeout_error.append(err)
                    _terminate_process_group(proc)
                    return

                if idle_timeout > 0 and idle_s >= idle_timeout:
                    err = RunnerTimeoutError(
                        f"CLI '{cli}' 已连续 {int(idle_s)}s 无任何事件输出（超过 --idle-timeout={idle_timeout}s），"
                        f"已中止进程组。详细日志: {log_path}",
                        error_code="CLI_IDLE_TIMEOUT",
                    )
                    with state_lock:
                        timeout_error.append(err)
                    _terminate_process_group(proc)
                    return

                if heartbeat_interval > 0 and quiet_s >= heartbeat_interval:
                    with state_lock:
                        last_display_mono = now
                    msg = (
                        f"      [{cli} +{int(elapsed):3d}s] 运行中（静默 {int(idle_s)}s，"
                        f"上一状态: {hint}{file_note}）..."
                    )
                    idle_int = int(idle_s)
                    elapsed_int = int(elapsed)
                    hb_detail = (
                        f"正在流式生成中（累计耗时 {elapsed_int}s）"
                        if idle_int <= 2
                        else f"等待模型响应（已静默 {idle_int}s，累计耗时 {elapsed_int}s）"
                    )
                    if tracker:
                        tracker.emit(
                            stage="summarize",
                            event_type="heartbeat",
                            detail=hb_detail,
                            data={"elapsed_s": round(elapsed, 1), "idle_s": round(idle_s, 1)},
                            print_line=msg,
                        )
                    else:
                        print(msg, flush=True)

        t_out = threading.Thread(target=_pump_stdout, args=(proc.stdout,), daemon=True)
        t_err = threading.Thread(target=_pump_stderr, args=(proc.stderr,), daemon=True)
        t_mon = threading.Thread(target=_monitor, daemon=True)
        t_out.start()
        t_err.start()
        t_mon.start()

        try:
            returncode = proc.wait()
        except KeyboardInterrupt:
            stop_monitor.set()
            _terminate_process_group(proc)
            if tracker:
                tracker.set_pid(None)
            raise
        finally:
            stop_monitor.set()
            t_out.join(timeout=5.0)
            t_err.join(timeout=5.0)
            t_mon.join(timeout=2.0)
            if tracker:
                tracker.set_pid(None)

        elapsed = time.monotonic() - start_mono
        with state_lock:
            stdout_text = "".join(stdout_raw_chunks)
            stderr_text = "".join(stderr_raw_chunks)
            recorded_timeout = timeout_error[0] if timeout_error else None
            final_msgs_snapshot = list(final_messages)
            delta_snapshot = list(delta_chunks)

        if recorded_timeout is not None:
            with state_lock:
                log_file.write(
                    f"\n===== SUMMARY =====\nStatus: TIMEOUT ({recorded_timeout.error_code})\n"
                    f"DurationSeconds: {elapsed:.2f}\n"
                )
                log_closed = True
            raise recorded_timeout

        file_written = False
        try:
            st_out = output_file.stat()
            if st_out.st_size > 0 and (before_mtime is None or st_out.st_mtime > before_mtime):
                file_written = True
        except OSError:
            file_written = False

        used_fallback = False
        if not file_written and returncode == 0:
            # Prefer complete assistant messages; fall back to concatenated streaming deltas
            fallback_body = "\n\n".join(t.strip() for t in final_msgs_snapshot if t.strip()).strip()
            if not fallback_body:
                fallback_body = "".join(delta_snapshot).strip()
            if fallback_body:
                output_file.write_text(fallback_body + "\n", encoding="utf-8")
                file_written = True
                used_fallback = True

        with state_lock:
            log_file.write(
                f"\n===== SUMMARY =====\n"
                f"ExitCode: {returncode}\n"
                f"DurationSeconds: {elapsed:.2f}\n"
                f"UsedStdoutFallback: {used_fallback}\n"
                f"Tokens: {json.dumps(total_tokens)}\n"
            )
            log_closed = True

    if returncode != 0:
        raise RunnerError(
            f"CLI '{cli}' 执行失败（退出码 {returncode}）。详细日志已保存到: {log_path}",
            error_code="CLI_NONZERO_EXIT",
        )

    if not file_written:
        raise RunnerError(
            f"CLI '{cli}' 正常退出，但未生成有效的 {output_filename} 且未提取到正文。请查看日志: {log_path}",
            error_code="CLI_EMPTY_OUTPUT",
        )

    return RunnerResult(
        cli=cli,
        model=model,
        command=command,
        returncode=returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        duration_seconds=elapsed,
        output_file=output_file,
        used_stdout_fallback=used_fallback,
        tokens=total_tokens,
    )
