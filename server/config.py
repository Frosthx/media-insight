"""Environment-driven configuration for bili-summarizer-server."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    data_dir: Path
    skill_dir: Path
    notes_dir: Path
    db_path: Path
    credentials_dir: Path
    media_cache_dir: Path
    default_cli: str
    default_prompt: str
    cookies_from_browser: str
    cookies_file: str | None
    api_token: str | None
    heartbeat_interval: int
    idle_timeout: int
    timeout: int
    max_workers: int
    media_ttl_days: float
    media_cleanup_hour: int
    ocr_max_duration: int

    @property
    def prompts_dir(self) -> Path:
        return self.skill_dir / "resources" / "prompts"

    @property
    def skill_scripts_dir(self) -> Path:
        return self.skill_dir / "scripts"

    @property
    def effective_cookies_file(self) -> str | None:
        """Prefer explicit BILI_COOKIES_FILE, else managed QR login cookie file."""
        if self.cookies_file:
            return self.cookies_file
        managed = self.credentials_dir / "bilibili_cookies.txt"
        if managed.is_file():
            return str(managed)
        return None


PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCAL_SKILL_DIR = PROJECT_ROOT / "skills" / "bili-summarizer"


def _resolve_skill_dir() -> Path:
    env_val = os.getenv("MEDIA_INSIGHT_SKILL_DIR") or os.getenv("BILI_SKILL_DIR")
    if env_val and env_val.strip():
        return Path(env_val.strip()).expanduser().resolve()
    if LOCAL_SKILL_DIR.is_dir():
        return LOCAL_SKILL_DIR.resolve()
    return Path("~/.agents/skills/bili-summarizer").expanduser().resolve()


def load_settings() -> Settings:
    data_dir = Path(
        os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight")
    ).expanduser().resolve()
    notes_dir_raw = os.getenv("BILI_NOTES_DIR", "").strip()
    notes_dir = (
        Path(notes_dir_raw).expanduser().resolve()
        if notes_dir_raw
        else (data_dir / "notes").resolve()
    )
    skill_dir = _resolve_skill_dir()
    db_path_raw = os.getenv("BILI_DB_PATH", "").strip()
    db_path = (
        Path(db_path_raw).expanduser().resolve()
        if db_path_raw
        else (data_dir / "tasks.db").resolve()
    )
    credentials_dir = (data_dir / "credentials").resolve()
    media_cache_raw = os.getenv("MEDIA_INSIGHT_MEDIA_CACHE_DIR", "").strip()
    media_cache_dir = (
        Path(media_cache_raw).expanduser().resolve()
        if media_cache_raw
        else (data_dir / "media_cache").resolve()
    )
    notes_dir.mkdir(parents=True, exist_ok=True)
    credentials_dir.mkdir(parents=True, exist_ok=True)
    media_cache_dir.mkdir(parents=True, exist_ok=True)

    cookies_file_raw = os.getenv("BILI_COOKIES_FILE", "").strip()
    api_token_raw = os.getenv("BILI_API_TOKEN", "").strip()
    max_workers_raw = (
        os.getenv("MEDIA_INSIGHT_MAX_WORKERS") or os.getenv("BILI_MAX_WORKERS") or "2"
    ).strip()

    return Settings(
        host=os.getenv("BILI_SERVER_HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(os.getenv("BILI_SERVER_PORT", "8787")),
        data_dir=data_dir,
        skill_dir=skill_dir,
        notes_dir=notes_dir,
        db_path=db_path,
        credentials_dir=credentials_dir,
        media_cache_dir=media_cache_dir,
        default_cli=os.getenv("BILI_DEFAULT_CLI", "pi").strip() or "pi",
        default_prompt=os.getenv("BILI_DEFAULT_PROMPT", "auto").strip() or "auto",
        cookies_from_browser=os.getenv("BILI_COOKIES_FROM_BROWSER", "edge").strip(),
        cookies_file=cookies_file_raw or None,
        api_token=api_token_raw or None,
        heartbeat_interval=int(os.getenv("BILI_HEARTBEAT_INTERVAL", "15")),
        idle_timeout=int(os.getenv("BILI_IDLE_TIMEOUT", "180")),
        timeout=int(os.getenv("BILI_TIMEOUT", "600")),
        max_workers=max(1, int(max_workers_raw or "2")),
        media_ttl_days=max(0.0, float(os.getenv("MEDIA_INSIGHT_MEDIA_TTL_DAYS", "3"))),
        media_cleanup_hour=max(0, min(23, int(os.getenv("MEDIA_INSIGHT_CLEANUP_HOUR", "0")))),
        ocr_max_duration=max(0, int(os.getenv("MEDIA_INSIGHT_OCR_MAX_DURATION", "3600"))),
    )
