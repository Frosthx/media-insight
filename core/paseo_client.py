"""Paseo daemon client for Media Insight summarization and persistent per-report Q&A."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional

SUMMARIZE_PROMPT_MARKER = "[MEDIA_INSIGHT_SUMMARIZE]"
QNA_CTX_START = "[MEDIA_INSIGHT_QNA_CTX]"
QNA_CTX_END = "[/MEDIA_INSIGHT_QNA_CTX]"
QNA_CTX_RE = re.compile(r"\[MEDIA_INSIGHT_QNA_CTX\][\s\S]*?\[/MEDIA_INSIGHT_QNA_CTX\]\s*", re.MULTILINE)

_STRIPPED_ENV_KEYS = (
    "PASEO_AGENT_ID",
    "PASEO_WORKSPACE_ID",
    "BILI_API_TOKEN",
    "MEDIA_INSIGHT_API_TOKEN",
    "BILI_COOKIES_FILE",
    "BILI_COOKIES_FROM_BROWSER",
)

_WS_LOCK = threading.Lock()
_WS_CACHE: dict[tuple[str, str], str] = {}


class PaseoError(RuntimeError):
    """Raised when communicating with the local Paseo daemon fails."""

    def __init__(self, message: str, error_code: str = "PASEO_ERROR") -> None:
        super().__init__(message)
        self.error_code = error_code


def _default_paseo_home(paseo_home: Optional[Path] = None) -> Path:
    if paseo_home is not None:
        return Path(paseo_home).expanduser().resolve()
    env_home = (os.getenv("PASEO_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".paseo").resolve()


def _build_paseo_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)

    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    extra_dirs = (
        str(Path.home() / ".local" / "bin"),
        "/Applications/Paseo.app/Contents/Resources/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
    )
    for d in extra_dirs:
        if d not in parts and Path(d).is_dir():
            parts.insert(0, d)
    env["PATH"] = os.pathsep.join(parts)
    return env


def ensure_paseo() -> str:
    """Locate the Paseo CLI binary."""
    env = _build_paseo_env()
    binary = shutil.which("paseo", path=env.get("PATH"))
    if not binary:
        raise PaseoError(
            "未找到 paseo 命令。请确认 Paseo 已安装且位于 PATH（~/.local/bin/paseo）。",
            error_code="PASEO_NOT_FOUND",
        )
    return binary


def _run_paseo_cmd(
    args: list[str],
    paseo_home: Optional[Path] = None,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    binary = ensure_paseo()
    home = _default_paseo_home(paseo_home)
    cmd = [binary, "--home", str(home), *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=_build_paseo_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PaseoError(f"Paseo 命令执行超时 (>{int(timeout)}s): {' '.join(args[:3])}", error_code="PASEO_TIMEOUT") from exc
    except OSError as exc:
        raise PaseoError(f"无法启动 Paseo CLI: {exc}", error_code="PASEO_SPAWN_ERROR") from exc


def _parse_json_stdout(stdout: str, context: str) -> Any:
    raw = (stdout or "").strip()
    if not raw:
        raise PaseoError(f"{context} 返回空输出", error_code="PASEO_INVALID_JSON")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Handle occasional leading/trailing non-JSON log lines
        for idx, ch in enumerate(raw):
            if ch in "{[":
                try:
                    obj, _ = json.JSONDecoder().raw_decode(raw, idx)
                    return obj
                except json.JSONDecodeError:
                    continue
        raise PaseoError(f"{context} 返回非 JSON 内容: {raw[:240]}", error_code="PASEO_INVALID_JSON")


def load_paseo_profile(
    profile_name: str = "Media Insight",
    paseo_home: Optional[Path] = None,
) -> dict[str, Any]:
    """Read a named Paseo agent profile from <paseo_home>/config.json."""
    home = _default_paseo_home(paseo_home)
    cfg_path = home / "config.json"
    if not cfg_path.is_file():
        raise PaseoError(
            f"未找到 Paseo 配置文件: {cfg_path}，请确认 Paseo daemon 已初始化。",
            error_code="PASEO_CONFIG_MISSING",
        )
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PaseoError(f"读取 Paseo 配置失败: {exc}", error_code="PASEO_CONFIG_ERROR") from exc

    profiles = (data.get("daemon") or {}).get("agentProfiles") or []
    target = (profile_name or "Media Insight").strip().lower()
    matched: Optional[dict[str, Any]] = None
    for p in profiles:
        if not isinstance(p, dict):
            continue
        p_id = str(p.get("id") or "").strip().lower()
        p_name = str(p.get("name") or "").strip().lower()
        if target and (p_id == target or p_name == target):
            matched = p
            break

    if matched is None:
        available = [str(p.get("name") or p.get("id") or "") for p in profiles if isinstance(p, dict)]
        hint = f"（当前已配置: {', '.join(available)}）" if available else "（当前尚未配置任何 Profile）"
        raise PaseoError(
            f"未在 Paseo 中找到名为「{profile_name}」的 Agent Profile {hint}。",
            error_code="PASEO_PROFILE_NOT_FOUND",
        )

    provider = str(matched.get("provider") or "").strip()
    if not provider:
        raise PaseoError(
            f"Paseo Profile「{matched.get('name') or profile_name}」缺少 provider 字段。",
            error_code="PASEO_PROFILE_INVALID",
        )
    return {
        "id": str(matched.get("id") or ""),
        "name": str(matched.get("name") or profile_name),
        "provider": provider,
        "model": str(matched.get("model") or "").strip() or None,
        "modeId": str(matched.get("modeId") or "").strip() or None,
        "thinkingOptionId": str(matched.get("thinkingOptionId") or "").strip() or None,
        "systemPrompt": str(matched.get("systemPrompt") or "").strip() or None,
        "notes": str(matched.get("notes") or "").strip(),
    }


def ensure_paseo_workspace(
    notes_dir: Path,
    title: str = "Media Insight",
    paseo_home: Optional[Path] = None,
    force_refresh: bool = False,
) -> str:
    """Find or create the dedicated visible Paseo workspace rooted at notes_dir."""
    home = _default_paseo_home(paseo_home)
    notes_resolved = Path(notes_dir).expanduser().resolve()
    notes_resolved.mkdir(parents=True, exist_ok=True)
    cache_key = (str(home), f"{title}|{notes_resolved}")

    if not force_refresh:
        with _WS_LOCK:
            cached_id = _WS_CACHE.get(cache_key)
            if cached_id:
                return cached_id

    proc = _run_paseo_cmd(["workspace", "ls", "--json"], paseo_home=home, timeout=20.0)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise PaseoError(f"查询 Paseo Workspace 列表失败（请确认 Paseo.app 正在运行）: {err}", error_code="PASEO_UNREACHABLE")

    workspaces = _parse_json_stdout(proc.stdout, "paseo workspace ls")
    if isinstance(workspaces, list):
        for ws in workspaces:
            if not isinstance(ws, dict):
                continue
            ws_id = str(ws.get("workspaceId") or ws.get("id") or "").strip()
            ws_name = str(ws.get("name") or ws.get("title") or "").strip()
            ws_cwd_raw = str(ws.get("cwd") or "").strip()
            cwd_matches = False
            if ws_cwd_raw:
                try:
                    cwd_matches = Path(ws_cwd_raw).expanduser().resolve() == notes_resolved
                except OSError:
                    cwd_matches = False
            if ws_id and (ws_name == title or cwd_matches):
                with _WS_LOCK:
                    _WS_CACHE[cache_key] = ws_id
                return ws_id

    create_proc = _run_paseo_cmd(
        [
            "workspace",
            "create",
            "--isolation",
            "local",
            "--path",
            str(notes_resolved),
            "--title",
            title,
            "--no-background",
            "--json",
        ],
        paseo_home=home,
        timeout=25.0,
    )
    if create_proc.returncode != 0:
        err = (create_proc.stderr or create_proc.stdout).strip()
        raise PaseoError(f"创建 Paseo Workspace「{title}」失败: {err}", error_code="PASEO_WORKSPACE_ERROR")

    created = _parse_json_stdout(create_proc.stdout, "paseo workspace create")
    ws_id = str((created or {}).get("workspaceId") or (created or {}).get("id") or "").strip()
    if not ws_id:
        raise PaseoError("Paseo workspace create 未返回 workspaceId。", error_code="PASEO_WORKSPACE_ERROR")

    with _WS_LOCK:
        _WS_CACHE[cache_key] = ws_id
    return ws_id


def invalidate_workspace_cache() -> None:
    with _WS_LOCK:
        _WS_CACHE.clear()


def start_paseo_agent(
    prompt: str,
    title: str,
    notes_dir: Path,
    profile_name: str = "Media Insight",
    workspace_title: str = "Media Insight",
    labels: Optional[dict[str, str]] = None,
    paseo_home: Optional[Path] = None,
) -> tuple[str, dict[str, Any]]:
    """Create and launch a Paseo agent in the dedicated workspace using the configured profile.

    Returns ``(agent_id, profile_dict)``.
    """
    home = _default_paseo_home(paseo_home)
    profile = load_paseo_profile(profile_name=profile_name, paseo_home=home)
    workspace_id = ensure_paseo_workspace(notes_dir=notes_dir, title=workspace_title, paseo_home=home)

    full_prompt = prompt
    if profile.get("systemPrompt"):
        full_prompt = f"{profile['systemPrompt']}\n\n{prompt}"

    def _build_args(ws_id: str) -> list[str]:
        args = [
            "run",
            "--no-wait",
            "--json",
            "--workspace",
            ws_id,
            "--provider",
            profile["provider"],
            "--title",
            title[:120],
        ]
        if profile.get("model"):
            args.extend(["--model", str(profile["model"])])
        if profile.get("thinkingOptionId"):
            args.extend(["--thinking", str(profile["thinkingOptionId"])])
        if profile.get("modeId"):
            args.extend(["--mode", str(profile["modeId"])])
        for k, v in (labels or {}).items():
            if k and v:
                args.extend(["--label", f"{k}={v}"])
        args.append(full_prompt)
        return args

    proc = _run_paseo_cmd(_build_args(workspace_id), paseo_home=home, timeout=45.0)
    if proc.returncode != 0 and "workspace" in f"{proc.stderr}\n{proc.stdout}".lower():
        # Cached workspace may have been archived manually; re-resolve once
        workspace_id = ensure_paseo_workspace(
            notes_dir=notes_dir,
            title=workspace_title,
            paseo_home=home,
            force_refresh=True,
        )
        proc = _run_paseo_cmd(_build_args(workspace_id), paseo_home=home, timeout=45.0)

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise PaseoError(f"启动 Paseo Agent 失败: {err}", error_code="PASEO_RUN_ERROR")

    payload = _parse_json_stdout(proc.stdout, "paseo run")
    agent_id = str(
        (payload or {}).get("agentId")
        or (payload or {}).get("id")
        or (payload or {}).get("Id")
        or ""
    ).strip()
    if not agent_id:
        raise PaseoError(f"paseo run 未返回 agentId: {proc.stdout[:240]}", error_code="PASEO_RUN_ERROR")
    return agent_id, profile


def inspect_paseo_agent(agent_id: str, paseo_home: Optional[Path] = None) -> dict[str, Any]:
    """Inspect a Paseo agent and normalize status/metadata fields."""
    proc = _run_paseo_cmd(["inspect", "--json", agent_id], paseo_home=paseo_home, timeout=15.0)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise PaseoError(f"查询 Paseo Agent 失败: {err}", error_code="PASEO_AGENT_NOT_FOUND")

    raw = _parse_json_stdout(proc.stdout, "paseo inspect")
    if not isinstance(raw, dict):
        raise PaseoError("paseo inspect 返回格式异常", error_code="PASEO_INVALID_JSON")

    status_raw = str(raw.get("Status") or raw.get("status") or "unknown").strip().lower()
    archived = bool(raw.get("Archived") if "Archived" in raw else raw.get("archived", False))
    return {
        "agent_id": str(raw.get("Id") or raw.get("id") or raw.get("agentId") or agent_id),
        "status": status_raw,
        "archived": archived,
        "provider": str(raw.get("Provider") or raw.get("provider") or ""),
        "model": str(raw.get("Model") or raw.get("model") or ""),
        "mode": str(raw.get("Mode") or raw.get("mode") or ""),
        "thinking": str(raw.get("Thinking") or raw.get("thinking") or ""),
        "name": str(raw.get("Name") or raw.get("name") or ""),
        "cwd": str(raw.get("Cwd") or raw.get("cwd") or ""),
        "updated_at": str(raw.get("UpdatedAt") or raw.get("updatedAt") or ""),
        "last_usage": raw.get("LastUsage") or raw.get("lastUsage") or None,
    }


def send_paseo_message(
    agent_id: str,
    message: str,
    wait: bool = False,
    behavior: str = "queue",
    paseo_home: Optional[Path] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Send a follow-up message to an existing Paseo agent via --prompt-file."""
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="mi_paseo_msg_",
            suffix=".txt",
            delete=False,
        ) as tf:
            tf.write(message)
            tmp_path = Path(tf.name)

        args = [
            "send",
            agent_id,
            "--prompt-file",
            str(tmp_path),
            "--behavior",
            behavior,
            "--json",
        ]
        if not wait:
            args.append("--no-wait")
        proc = _run_paseo_cmd(args, paseo_home=paseo_home, timeout=timeout)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip()
            raise PaseoError(f"发送消息给 Paseo Agent 失败: {err}", error_code="PASEO_SEND_ERROR")
        try:
            return _parse_json_stdout(proc.stdout, "paseo send")
        except PaseoError:
            return {"agentId": agent_id, "ok": True}
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def stop_paseo_agent(agent_id: str, paseo_home: Optional[Path] = None) -> bool:
    """Interrupt a running Paseo agent (no-op for idle agents)."""
    if not agent_id:
        return False
    try:
        proc = _run_paseo_cmd(["stop", agent_id], paseo_home=paseo_home, timeout=15.0)
        return proc.returncode == 0
    except PaseoError:
        return False


def get_paseo_logs(
    agent_id: str,
    tail: int = 200,
    filter_type: Optional[str] = None,
    paseo_home: Optional[Path] = None,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch timeline items from Paseo for an agent."""
    args = ["logs", "--json", "--tail", str(max(1, int(tail)))]
    if filter_type:
        args.extend(["--filter", filter_type])
    args.append(agent_id)
    proc = _run_paseo_cmd(args, paseo_home=paseo_home, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise PaseoError(f"读取 Paseo 会话记录失败: {err}", error_code="PASEO_LOGS_ERROR")
    data = _parse_json_stdout(proc.stdout, "paseo logs")
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [it for it in data["items"] if isinstance(it, dict)]
    if isinstance(data, list):
        return [it for it in data if isinstance(it, dict)]
    return []


def get_paseo_chat_messages(
    agent_id: str,
    paseo_home: Optional[Path] = None,
    skip_summarize_turn: bool = True,
) -> list[dict[str, Any]]:
    """Return clean user/assistant Q&A turns from a Paseo agent timeline.

    - Skips reasoning items.
    - When the first turn is an internal summarization task (marked with
      ``[MEDIA_INSIGHT_SUMMARIZE]``), hides that initial bootstrap turn so the
      follow-up drawer starts cleanly at the first user question.
    - Strips ``[MEDIA_INSIGHT_QNA_CTX]...[/MEDIA_INSIGHT_QNA_CTX]`` preamble from
      lazy-bootstrapped legacy report chats while preserving the user's real question.
    - Merges consecutive assistant text chunks within the same turn into one bubble.
    """
    raw_items = get_paseo_logs(agent_id, tail=400, filter_type="text", paseo_home=paseo_home)
    messages: list[dict[str, Any]] = []
    skipping_initial_turn = False
    seen_first_user = False

    for idx, item in enumerate(raw_items):
        ev_type = str(item.get("type") or "")
        text = str(item.get("text") or "").strip()
        if not text:
            continue

        if ev_type == "user_message":
            if not seen_first_user:
                seen_first_user = True
                if skip_summarize_turn and (
                    text.startswith(SUMMARIZE_PROMPT_MARKER)
                    or "请严格按照" in text[:160]
                    and "prompt.rendered.md" in text[:280]
                ):
                    skipping_initial_turn = True
                    continue
            else:
                skipping_initial_turn = False

            cleaned = QNA_CTX_RE.sub("", text).strip()
            if not cleaned:
                continue
            messages.append(
                {
                    "id": str(item.get("messageId") or item.get("clientMessageId") or f"u_{idx}"),
                    "role": "user",
                    "text": cleaned,
                }
            )
            continue

        if ev_type == "assistant_message":
            if skipping_initial_turn:
                continue
            if messages and messages[-1]["role"] == "assistant":
                messages[-1]["text"] = f"{messages[-1]['text']}\n\n{text}"
            else:
                messages.append(
                    {
                        "id": str(item.get("messageId") or f"a_{idx}"),
                        "role": "assistant",
                        "text": text,
                    }
                )

    return messages
