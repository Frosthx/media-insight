"""Unified timestamped rotating logging for server, worker, and uvicorn."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

LOG_FORMAT = "%(asctime)s | %(levelname)-5s | %(name)-11s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


class QuietPollingAccessFilter(logging.Filter):
    """Drop repetitive 200 OK polling logs while keeping writes and errors."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            try:
                method, path, status_code = str(args[1]), str(args[2]), int(args[4])
            except (ValueError, TypeError):
                return True
            if status_code < 400 and method == "GET":
                if (
                    path == "/api/health"
                    or path.startswith("/api/tasks?")
                    or path == "/api/tasks"
                    or path.endswith("/events")
                    or "/events?" in path
                ):
                    return False
        return True


def resolve_log_file() -> Path:
    data_dir = Path(
        os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight")
    ).expanduser().resolve()
    default_log = str(data_dir / "logs" / "server.log")
    raw = os.getenv("BILI_LOG_FILE", default_log).strip()
    path = Path(raw or default_log).expanduser().resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def build_logging_config() -> dict[str, Any]:
    log_file = resolve_log_file()
    to_console = os.getenv("BILI_LOG_TO_CONSOLE", "1").strip() != "0"

    handlers: dict[str, Any] = {
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(log_file),
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 3,
            "encoding": "utf-8",
            "formatter": "standard",
        }
    }
    active_handlers = ["file"]
    if to_console:
        handlers["console"] = {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "standard",
        }
        active_handlers.append("console")

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "quiet_polling": {"()": QuietPollingAccessFilter},
        },
        "formatters": {
            "standard": {"format": LOG_FORMAT, "datefmt": DATE_FORMAT},
        },
        "handlers": handlers,
        "root": {"level": "INFO", "handlers": active_handlers},
        "loggers": {
            "uvicorn": {"level": "INFO", "handlers": active_handlers, "propagate": False},
            "uvicorn.error": {"level": "INFO", "handlers": active_handlers, "propagate": False},
            "uvicorn.access": {
                "level": "INFO",
                "handlers": active_handlers,
                "filters": ["quiet_polling"],
                "propagate": False,
            },
        },
    }
