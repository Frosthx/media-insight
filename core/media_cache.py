"""Shared single-flight media cache for downloaded audio/video streams with TTL cleanup.

Features:
- Per-(media_key, kind) single-flight locking: concurrent or repeated tasks for the same
  video download audio/video at most ONCE.
- Atomic temp-file rename so readers never observe half-downloaded files.
- Touch mtime on cache hits so recently used media stays alive.
- Scheduled daily cleanup (default 00:00 local time, default TTL 3 days) that skips
  in-use entries and cleans stale partial downloads.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger("bili.media_cache")

SAFE_KEY_RE = re.compile(r"[^0-9A-Za-z_-]+")

_GLOBAL_LOCKS_GUARD = threading.Lock()
_INFLIGHT_LOCKS: dict[str, threading.Lock] = {}
_ACTIVE_COUNTS: dict[str, int] = {}


def _acquire_active_key(cache_key: str) -> None:
    with _GLOBAL_LOCKS_GUARD:
        _ACTIVE_COUNTS[cache_key] = _ACTIVE_COUNTS.get(cache_key, 0) + 1


def _release_active_key(cache_key: str) -> None:
    with _GLOBAL_LOCKS_GUARD:
        remaining = _ACTIVE_COUNTS.get(cache_key, 0) - 1
        if remaining <= 0:
            _ACTIVE_COUNTS.pop(cache_key, None)
        else:
            _ACTIVE_COUNTS[cache_key] = remaining


@contextlib.contextmanager
def hold_media_lease(cache_key: str) -> Iterator[None]:
    """Keep a reference-counted lease on ``cache_key`` so cleanup cannot delete it mid-use."""
    _acquire_active_key(cache_key)
    try:
        yield
    finally:
        _release_active_key(cache_key)


def _get_key_lock(lock_key: str) -> threading.Lock:
    with _GLOBAL_LOCKS_GUARD:
        lock = _INFLIGHT_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _INFLIGHT_LOCKS[lock_key] = lock
        return lock


def media_cache_key(bvid: Optional[str], part: int = 1, fallback_url: str = "") -> str:
    """Build a filesystem-safe cache directory name for a video/audio item."""
    if bvid and bvid.strip():
        clean = SAFE_KEY_RE.sub("_", bvid.strip())
        return f"{clean}_p{max(1, int(part or 1))}"
    import hashlib

    digest = hashlib.sha1(fallback_url.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"url_{digest}_p{max(1, int(part or 1))}"


def default_media_cache_dir() -> Path:
    env_dir = os.getenv("MEDIA_INSIGHT_MEDIA_CACHE_DIR", "").strip()
    if env_dir:
        path = Path(env_dir).expanduser().resolve()
    else:
        data_dir = Path(
            os.getenv("MEDIA_INSIGHT_DATA_DIR", "~/.local/share/media-insight")
        ).expanduser().resolve()
        path = (data_dir / "media_cache").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _find_cached_file(entry_dir: Path, kind: str, valid_exts: set[str]) -> Optional[Path]:
    if not entry_dir.is_dir():
        return None
    candidates = [
        p
        for p in entry_dir.glob(f"{kind}.*")
        if p.is_file()
        and p.suffix.lower() in valid_exts
        and not p.name.endswith(".part")
        and p.stat().st_size > 0
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_size, reverse=True)
    return candidates[0]


def _touch(path: Path) -> None:
    try:
        os.utime(path, None)
        if path.parent.is_dir():
            os.utime(path.parent, None)
    except OSError:
        pass


def get_or_download_media(
    cache_dir: Path,
    cache_key: str,
    kind: str,
    valid_exts: set[str],
    downloader: Callable[[Path], Path],
) -> tuple[Path, bool]:
    """Return ``(cached_file_path, cache_hit)`` using per-(key, kind) single-flight locking.

    ``downloader(staging_dir)`` should download the stream into ``staging_dir`` and return
    the resulting file path. The file is atomically moved into ``cache_dir / cache_key``.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    entry_dir = cache_dir / cache_key
    lock_key = f"{entry_dir.resolve()}::{kind}"
    key_lock = _get_key_lock(lock_key)

    with hold_media_lease(cache_key), key_lock:
        existing = _find_cached_file(entry_dir, kind, valid_exts)
        if existing is not None:
            _touch(existing)
            return existing, True

        entry_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = entry_dir / f".staging_{kind}_{os.getpid()}_{threading.get_ident()}"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            downloaded = downloader(staging_dir)
            if not downloaded.is_file() or downloaded.stat().st_size <= 0:
                raise RuntimeError(f"下载的 {kind} 文件为空或不存在: {downloaded}")
            ext = downloaded.suffix.lower() or (".m4a" if kind == "audio" else ".mp4")
            target = entry_dir / f"{kind}{ext}"
            # Remove any stale files with different extension for the same kind
            for old in entry_dir.glob(f"{kind}.*"):
                if old != target and old.is_file():
                    old.unlink(missing_ok=True)
            downloaded.replace(target)
            _touch(target)
            return target, False
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)


def _dir_size_and_latest_mtime(path: Path) -> tuple[int, float]:
    total = 0
    latest = path.stat().st_mtime
    for root, _dirs, files in os.walk(path):
        for fname in files:
            fpath = Path(root) / fname
            try:
                st = fpath.stat()
                total += st.st_size
                if st.st_mtime > latest:
                    latest = st.st_mtime
            except OSError:
                continue
    return total, latest


def cleanup_expired_media(
    cache_dir: Path,
    ttl_days: float = 3.0,
    now_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Delete media cache folders older than ``ttl_days`` and stale staging dirs."""
    now = time.time() if now_ts is None else float(now_ts)
    if not cache_dir.is_dir():
        return {
            "cache_dir": str(cache_dir),
            "ttl_days": ttl_days,
            "removed_dirs": 0,
            "freed_bytes": 0,
            "remaining_dirs": 0,
            "skipped_active": 0,
        }

    cutoff = now - max(0.0, float(ttl_days)) * 86400.0
    stale_staging_cutoff = now - 7200.0  # 2h for orphaned .staging_* dirs
    removed_dirs = 0
    freed_bytes = 0
    remaining_dirs = 0
    skipped_active = 0

    for entry in sorted(cache_dir.iterdir()):
        if not entry.is_dir():
            continue
        with _GLOBAL_LOCKS_GUARD:
            is_active = _ACTIVE_COUNTS.get(entry.name, 0) > 0
        if is_active:
            skipped_active += 1
            remaining_dirs += 1
            continue

        # Clean orphaned staging subdirectories inside any entry
        for sub in list(entry.glob(".staging_*")):
            try:
                if sub.is_dir() and sub.stat().st_mtime < stale_staging_cutoff:
                    sz, _ = _dir_size_and_latest_mtime(sub)
                    shutil.rmtree(sub, ignore_errors=True)
                    freed_bytes += sz
            except OSError:
                pass

        if ttl_days <= 0:
            remaining_dirs += 1
            continue

        try:
            size_bytes, latest_mtime = _dir_size_and_latest_mtime(entry)
        except OSError:
            continue

        if latest_mtime < cutoff:
            with _GLOBAL_LOCKS_GUARD:
                if _ACTIVE_COUNTS.get(entry.name, 0) > 0:
                    skipped_active += 1
                    remaining_dirs += 1
                    continue
                try:
                    shutil.rmtree(entry)
                    removed_dirs += 1
                    freed_bytes += size_bytes
                except OSError as exc:
                    logger.warning("failed to remove expired media dir %s: %s", entry, exc)
                    remaining_dirs += 1
        else:
            remaining_dirs += 1

    return {
        "cache_dir": str(cache_dir),
        "ttl_days": ttl_days,
        "removed_dirs": removed_dirs,
        "freed_bytes": freed_bytes,
        "remaining_dirs": remaining_dirs,
        "skipped_active": skipped_active,
    }


def seconds_until_next_hour(target_hour: int = 0, now_dt: Optional[datetime] = None) -> float:
    """Compute seconds until the next local occurrence of ``target_hour:00:00``."""
    hour = max(0, min(23, int(target_hour)))
    now = now_dt or datetime.now()
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


class MediaCleanupScheduler:
    """Background daemon running media cache cleanup at startup and daily at ``cleanup_hour``."""

    def __init__(
        self,
        cache_dir: Path,
        ttl_days: float = 3.0,
        cleanup_hour: int = 0,
    ) -> None:
        self.cache_dir = cache_dir
        self.ttl_days = float(ttl_days)
        self.cleanup_hour = max(0, min(23, int(cleanup_hour)))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.ttl_days <= 0:
            logger.info("media cache auto-cleanup disabled (ttl_days=%s)", self.ttl_days)
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="media-cache-cleaner", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def run_once(self) -> dict[str, Any]:
        stats = cleanup_expired_media(self.cache_dir, ttl_days=self.ttl_days)
        if stats["removed_dirs"] or stats["freed_bytes"]:
            logger.info(
                "media cache cleanup removed=%d dirs freed=%.2fMB remaining=%d",
                stats["removed_dirs"],
                stats["freed_bytes"] / (1024 * 1024),
                stats["remaining_dirs"],
            )
        return stats

    def _run_loop(self) -> None:
        # Catch up any expired media on server startup (e.g., if Mac slept past midnight)
        try:
            self.run_once()
        except Exception as exc:  # noqa: BLE001
            logger.warning("startup media cache cleanup failed: %s", exc)

        while not self._stop.is_set():
            wait_s = seconds_until_next_hour(self.cleanup_hour)
            if self._stop.wait(timeout=wait_s):
                break
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.warning("scheduled media cache cleanup failed: %s", exc)
