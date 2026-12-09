"""Controlled, extensible content-style taxonomy persisted under MEDIA_INSIGHT_DATA_DIR.

- Ships with a curated base set of crisp Chinese category enums (e.g. 动漫杂谈, 科技评测, 行业观察).
- Injected dynamically into the analysis prompt so the LLM reuses existing canonical labels.
- Allows organic incremental growth: if the LLM introduces a clean new category not yet in the
  registry, it is normalized and appended so future videos reuse the exact same enum value.
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Optional

DEFAULT_CONTENT_STYLES: tuple[str, ...] = (
    "动漫杂谈",
    "影视解说",
    "游戏考据",
    "游戏评测",
    "游戏实况",
    "科技评测",
    "技术教程",
    "行业观察",
    "深度对谈",
    "科普纪实",
    "旅行Vlog",
    "资讯速览",
    "整活二创",
)

# Common LLM phrasing variants mapped cleanly onto canonical enums
STYLE_ALIASES: dict[str, str] = {
    "行业观点": "行业观察",
    "行业评论": "行业观察",
    "行业观点/评论": "行业观察",
    "产品评测": "科技评测",
    "数码评测": "科技评测",
    "纪实/科普": "科普纪实",
    "娱乐二创": "整活二创",
    "娱乐/剧情二创": "整活二创",
    "娱乐实况": "游戏实况",
    "怀旧游戏考据": "游戏考据",
    "动漫人物志": "动漫杂谈",
    "动漫评述": "动漫杂谈",
}

PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_TAXONOMY_LOCK = threading.Lock()


def taxonomy_file_path(data_dir: Optional[Path] = None) -> Path:
    if data_dir is not None:
        base = data_dir
    else:
        base = Path(
            os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight")
        ).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    return base / "content_styles.json"


def _save_styles_locked(path: Path, styles: list[str]) -> None:
    payload = {
        "schema_version": "1.0",
        "styles": styles,
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_content_styles(data_dir: Optional[Path] = None) -> list[str]:
    """Load canonical content styles, initializing from DEFAULT_CONTENT_STYLES on first use."""
    path = taxonomy_file_path(data_dir)
    with _TAXONOMY_LOCK:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                items = raw.get("styles") if isinstance(raw, dict) else raw
                if isinstance(items, list):
                    cleaned = [str(x).strip() for x in items if str(x).strip()]
                    if cleaned:
                        return list(dict.fromkeys(cleaned))
            except (OSError, json.JSONDecodeError):
                pass
        styles = list(DEFAULT_CONTENT_STYLES)
        _save_styles_locked(path, styles)
        return styles


def format_styles_for_prompt(data_dir: Optional[Path] = None) -> str:
    return " / ".join(load_content_styles(data_dir))


def normalize_and_register_style(
    raw_style: str,
    data_dir: Optional[Path] = None,
) -> str:
    """Clean an LLM-output content_style, map known aliases, and register clean new enums."""
    text = PAREN_RE.sub("", str(raw_style or "")).strip()
    if not text:
        return ""

    # Exact alias match before splitting slashes
    if text in STYLE_ALIASES:
        text = STYLE_ALIASES[text]

    styles = load_content_styles(data_dir)
    if text in styles:
        return text

    # If the LLM combined two styles with "/" or "·", prefer direct canonical hit before alias match
    if "/" in text or "·" in text or "｜" in text or "|" in text:
        parts = [p.strip() for p in re.split(r"[/·｜|]+", text) if p.strip()]
        for part in parts:
            if part in styles:
                return part
        for part in parts:
            mapped = STYLE_ALIASES.get(part, part)
            if mapped in styles:
                return mapped
        if parts:
            text = STYLE_ALIASES.get(parts[0], parts[0])

    # Register genuinely new concise category (2..8 chars) into content_styles.json for future reuse
    if 2 <= len(text) <= 8 and text not in styles:
        path = taxonomy_file_path(data_dir)
        with _TAXONOMY_LOCK:
            current = list(styles)
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    items = raw.get("styles") if isinstance(raw, dict) else raw
                    if isinstance(items, list):
                        current = [str(x).strip() for x in items if str(x).strip()]
                except (OSError, json.JSONDecodeError):
                    pass
            if text not in current:
                current.append(text)
                _save_styles_locked(path, current)

    return text
