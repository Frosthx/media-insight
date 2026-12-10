"""Prompt template rendering and final Markdown post-processing."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

FENCE_WRAPPER_RE = re.compile(r"^\s*```(?:markdown|md)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)
JSON_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n(.*?)\n```\s*$", re.DOTALL | re.IGNORECASE)
FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n+", re.DOTALL)


def list_builtin_prompts(prompts_dir: Path) -> list[str]:
    if not prompts_dir.exists():
        return []
    return sorted(p.stem for p in prompts_dir.glob("*.md") if p.is_file())


def load_prompt_template(
    prompt_arg: str,
    prompts_dir: Path,
    allow_custom_path: bool = False,
) -> tuple[str, str]:
    """Load a built-in prompt template by name, or (for CLI) a custom file by path.

    Returns:
        (prompt_name, template_text)
    """
    if allow_custom_path:
        candidate_path = Path(prompt_arg).expanduser()
        if candidate_path.is_file():
            stem = re.sub(r"[^0-9A-Za-z_-]", "_", candidate_path.stem) or "custom"
            return stem, candidate_path.read_text(encoding="utf-8")

    if re.fullmatch(r"[0-9A-Za-z_-]+", prompt_arg):
        prompts_root = prompts_dir.resolve()
        builtin_path = (prompts_root / f"{prompt_arg}.md").resolve()
        if builtin_path.parent == prompts_root and builtin_path.is_file():
            return prompt_arg, builtin_path.read_text(encoding="utf-8")

    available = ", ".join(list_builtin_prompts(prompts_dir)) or "(none)"
    raise FileNotFoundError(
        f"未找到总结模板 '{prompt_arg}'。内置模板可选: {available}"
        + ("，或传入自定义 .md 文件路径。" if allow_custom_path else "。")
    )


def render_prompt(
    template: str,
    metadata: dict[str, Any],
    output_filename: str,
    insight_filename: str = "insight.json",
) -> str:
    """Substitute video metadata placeholders into the prompt template."""
    base_url = str(metadata.get("base_url") or metadata.get("webpage_url") or "")
    time_sep = "&" if "?" in base_url else "?"
    try:
        from core.taxonomy import format_styles_for_prompt

        content_styles = format_styles_for_prompt()
    except Exception:  # noqa: BLE001
        content_styles = "动漫杂谈 / 影视解说 / 游戏考据 / 游戏评测 / 游戏实况 / 科技评测 / 技术教程 / 行业观察 / 深度对谈 / 科普纪实 / 旅行Vlog / 资讯速览 / 整活二创"

    replacements = {
        "{{TITLE}}": str(metadata.get("title") or ""),
        "{{AUTHOR}}": str(metadata.get("author") or ""),
        "{{DURATION}}": str(metadata.get("duration_str") or "未知"),
        "{{BASE_URL}}": base_url,
        "{{BVID}}": str(metadata.get("bvid") or ""),
        "{{TIME_SEP}}": time_sep,
        "{{OUTPUT_FILE}}": output_filename,
        "{{INSIGHT_FILE}}": insight_filename,
        "{{CONTENT_STYLES}}": content_styles,
    }
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(key, value)
    return rendered


def _coerce_str_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        cleaned = raw.strip()
        return [cleaned] if cleaned else []
    return []


def load_and_normalize_insight(insight_path: Path) -> Optional[dict[str, Any]]:
    """Tolerantly read, clean, normalize, and persist structured insight.json if present."""
    if not insight_path.is_file():
        return None
    raw = insight_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return None
    fence_match = JSON_FENCE_RE.search(raw)
    if fence_match:
        raw = fence_match.group(1).strip()
    parsed: Any = None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # Salvage first valid JSON object block even when prose/braces surround it
        decoder = json.JSONDecoder()
        for idx, ch in enumerate(raw):
            if ch != "{":
                continue
            try:
                candidate, _ = decoder.raw_decode(raw, idx)
                if isinstance(candidate, dict):
                    parsed = candidate
                    break
            except json.JSONDecodeError:
                continue
    if not isinstance(parsed, dict):
        return None

    score_raw = parsed.get("value_score")
    score: Optional[int] = None
    if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool):
        score = max(1, min(10, int(round(score_raw))))
    elif isinstance(score_raw, str):
        m = re.search(r"(?<!\d)(10(?:\.0+)?|[1-9](?:\.\d+)?)(?!\d)", score_raw)
        if m:
            score = max(1, min(10, int(round(float(m.group(1))))))

    motivations_clean: list[dict[str, str]] = []
    raw_motivations = parsed.get("motivations")
    if isinstance(raw_motivations, list):
        for item in raw_motivations:
            if isinstance(item, dict):
                m_type = str(item.get("type") or "").strip()
                conf = str(item.get("confidence") or "").strip()
                ev = str(item.get("evidence") or "").strip()
                if m_type or ev:
                    motivations_clean.append({"type": m_type, "confidence": conf, "evidence": ev})

    raw_style = str(parsed.get("content_style") or "").strip()
    try:
        from core.taxonomy import normalize_and_register_style

        norm_style = normalize_and_register_style(raw_style)
    except Exception:  # noqa: BLE001
        norm_style = raw_style

    normalized: dict[str, Any] = {
        "content_style": norm_style,
        "tldr": str(parsed.get("tldr") or "").strip(),
        "value_score": score,
        "value_verdict": str(parsed.get("value_verdict") or "").strip(),
        "watch_recommendation": str(parsed.get("watch_recommendation") or "").strip(),
        "creator_positioning": str(parsed.get("creator_positioning") or "").strip(),
        "motivations": motivations_clean,
        "key_takeaways": _coerce_str_list(parsed.get("key_takeaways")),
        "caveats": _coerce_str_list(parsed.get("caveats")),
    }

    insight_path.write_text(
        json.dumps(normalized, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return normalized


def _yaml_quote(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("\t", " ")
        .strip()
    )
    return f'"{escaped}"'


def build_frontmatter(
    metadata: dict[str, Any],
    cli: str,
    model: Optional[str],
    prompt_name: str,
    insight: Optional[dict[str, Any]] = None,
    transcript_source: Optional[str] = None,
) -> str:
    lines = [
        "---",
        f"title: {_yaml_quote(str(metadata.get('title') or ''))}",
        f"author: {_yaml_quote(str(metadata.get('author') or ''))}",
        f"bvid: {_yaml_quote(str(metadata.get('bvid') or ''))}",
        f"part: {int(metadata.get('part') or 1)}",
        f"url: {_yaml_quote(str(metadata.get('base_url') or metadata.get('webpage_url') or ''))}",
        f"duration: {_yaml_quote(str(metadata.get('duration_str') or '未知'))}",
        f"prompt: {_yaml_quote(prompt_name)}",
        f"cli: {_yaml_quote(cli)}",
        f"model: {_yaml_quote(model or 'default')}",
    ]
    if transcript_source:
        lines.append(f"transcript_source: {_yaml_quote(transcript_source)}")
    if insight:
        if insight.get("content_style"):
            lines.append(f"content_style: {_yaml_quote(str(insight['content_style']))}")
        if insight.get("value_score") is not None:
            lines.append(f"value_score: {int(insight['value_score'])}")
        if insight.get("watch_recommendation"):
            lines.append(f"watch_recommendation: {_yaml_quote(str(insight['watch_recommendation']))}")
    lines.extend(
        [
            f"created: {_yaml_quote(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))}",
            "---",
        ]
    )
    return "\n".join(lines) + "\n\n"


def finalize_markdown(
    output_path: Path,
    metadata: dict[str, Any],
    cli: str,
    model: Optional[str],
    prompt_name: str,
    insight: Optional[dict[str, Any]] = None,
    transcript_source: Optional[str] = None,
) -> None:
    """Clean accidental wrapper fences/frontmatter and prepend standardized YAML Frontmatter."""
    raw = output_path.read_text(encoding="utf-8", errors="replace").strip()

    # Unwrap accidental outer ```markdown ... ``` fence
    fence_match = FENCE_WRAPPER_RE.match(raw)
    if fence_match:
        raw = fence_match.group(1).strip()

    # Strip any model-generated YAML frontmatter so script-owned metadata is authoritative
    raw = FRONTMATTER_RE.sub("", raw).strip()

    frontmatter = build_frontmatter(
        metadata=metadata,
        cli=cli,
        model=model,
        prompt_name=prompt_name,
        insight=insight,
        transcript_source=transcript_source,
    )
    output_path.write_text(frontmatter + raw + "\n", encoding="utf-8")
