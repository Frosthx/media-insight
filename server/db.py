"""SQLite (WAL) task store, history index, startup recovery, and note auto-import."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

ACTIVE_STATUSES = (
    "QUEUED",
    "FETCHING_META",
    "ENRICHING",
    "FETCHING_SUB",
    "TRANSCRIBING",
    "EXTRACTING_OCR",
    "CLEANING",
    "RENDERING_PROMPT",
    "SUMMARIZING",
    "FINALIZING",
)

RUNNING_STATUSES = (
    "FETCHING_META",
    "ENRICHING",
    "FETCHING_SUB",
    "TRANSCRIBING",
    "EXTRACTING_OCR",
    "CLEANING",
    "RENDERING_PROMPT",
    "SUMMARIZING",
    "FINALIZING",
)

FAILED_STATUSES = (
    "FAILED",
    "TIMED_OUT",
    "NEEDS_ASR",
)

FRONTMATTER_KV_RE = re.compile(r"^([a-zA-Z0-9_]+):\s*(.+?)\s*$")


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def generate_task_id() -> str:
    return f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _parse_frontmatter(md_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    try:
        text = md_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    if not text.startswith("---"):
        return result
    parts = text.split("---", 2)
    if len(parts) < 3:
        return result
    for line in parts[1].splitlines():
        m = FRONTMATTER_KV_RE.match(line.strip())
        if m:
            key = m.group(1).strip()
            val = m.group(2).strip().strip('"').strip("'")
            result[key] = val
    return result


def extract_insight_columns(insight: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Extract queryable summary columns from a normalized insight dict."""
    if not isinstance(insight, dict):
        return {}
    raw_score = insight.get("value_score")
    score: Optional[int] = None
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        score = max(1, min(10, int(round(raw_score))))
    style = str(insight.get("content_style") or "").strip() or None
    watch_rec = str(insight.get("watch_recommendation") or "").strip() or None
    verdict = str(insight.get("value_verdict") or "").strip() or None
    motivations = insight.get("motivations") or []
    top_m = ""
    if isinstance(motivations, list) and motivations and isinstance(motivations[0], dict):
        top_m = str(motivations[0].get("type") or "").strip()
    return {
        "value_score": score,
        "content_style": style,
        "watch_recommendation": watch_rec,
        "top_motivation": top_m or None,
        "value_verdict": verdict,
    }


def _read_insight_columns(task_dir: Path) -> dict[str, Any]:
    ins_path = task_dir / "insight.json"
    if not ins_path.is_file():
        return {}
    try:
        data = json.loads(ins_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return extract_insight_columns(data)


class TaskStore:
    """Thread-safe SQLite store backing async task queueing and full history lookup."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    canonical_url TEXT,
                    bvid TEXT,
                    part INTEGER NOT NULL DEFAULT 1,
                    title TEXT,
                    author TEXT,
                    duration_str TEXT,
                    cli TEXT NOT NULL,
                    model TEXT,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL,
                    current_stage TEXT,
                    progress_detail TEXT,
                    pid INTEGER,
                    task_dir TEXT,
                    summary_path TEXT,
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    updated_at TEXT NOT NULL,
                    finished_at TEXT,
                    elapsed_seconds REAL NOT NULL DEFAULT 0,
                    reuse_transcript INTEGER NOT NULL DEFAULT 0,
                    enable_ocr INTEGER NOT NULL DEFAULT 0,
                    transcript_source TEXT,
                    archived INTEGER NOT NULL DEFAULT 0,
                    value_score INTEGER,
                    content_style TEXT,
                    watch_recommendation TEXT,
                    top_motivation TEXT,
                    value_verdict TEXT,
                    paseo_agent_id TEXT,
                    is_read INTEGER NOT NULL DEFAULT 0,
                    read_progress REAL NOT NULL DEFAULT 0,
                    last_read_at TEXT
                )
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "archived" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
            if "enable_ocr" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN enable_ocr INTEGER NOT NULL DEFAULT 0")
            if "transcript_source" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN transcript_source TEXT")
            if "value_score" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN value_score INTEGER")
            if "content_style" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN content_style TEXT")
            if "watch_recommendation" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN watch_recommendation TEXT")
            if "top_motivation" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN top_motivation TEXT")
            if "value_verdict" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN value_verdict TEXT")
            if "paseo_agent_id" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN paseo_agent_id TEXT")
            if "is_read" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN is_read INTEGER NOT NULL DEFAULT 0")
            if "read_progress" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN read_progress REAL NOT NULL DEFAULT 0")
            if "last_read_at" not in cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN last_read_at TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_bvid ON tasks(bvid)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_summary_path ON tasks(summary_path)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_archived ON tasks(archived)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_content_style ON tasks(content_style)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_value_score ON tasks(value_score)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_author ON tasks(author)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_paseo_agent_id ON tasks(paseo_agent_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_is_read ON tasks(is_read)")

    @staticmethod
    def _row_to_dict(row: sqlite3.Row | None) -> Optional[dict[str, Any]]:
        if row is None:
            return None
        d = dict(row)
        d["reuse_transcript"] = bool(d.get("reuse_transcript"))
        d["enable_ocr"] = bool(d.get("enable_ocr", 0))
        d["archived"] = bool(d.get("archived", 0))
        d["is_read"] = bool(d.get("is_read", 0))
        d["read_progress"] = round(max(0.0, min(100.0, float(d.get("read_progress") or 0.0))), 1)
        if d.get("status") in RUNNING_STATUSES and d.get("started_at"):
            try:
                started_dt = datetime.fromisoformat(str(d["started_at"]))
                live_sec = max(0.0, (datetime.now() - started_dt).total_seconds())
                stored_sec = float(d.get("elapsed_seconds") or 0.0)
                if live_sec > stored_sec:
                    d["elapsed_seconds"] = round(live_sec, 2)
            except ValueError:
                pass
        if d.get("status") == "SUCCEEDED" and any(
            d.get(k) not in (None, "")
            for k in ("value_score", "content_style", "watch_recommendation", "top_motivation")
        ):
            d["insight_summary"] = {
                "value_score": d.get("value_score"),
                "content_style": d.get("content_style") or "",
                "watch_recommendation": d.get("watch_recommendation") or "",
                "top_motivation": d.get("top_motivation") or "",
            }
        return d

    def create_task(
        self,
        source: str,
        canonical_url: str,
        bvid: Optional[str],
        part: int,
        cli: str,
        model: Optional[str],
        prompt: str,
        reuse_transcript: bool = False,
        enable_ocr: bool = False,
        task_dir: Optional[str] = None,
        title: Optional[str] = None,
        author: Optional[str] = None,
        duration_str: Optional[str] = None,
    ) -> dict[str, Any]:
        task_id = generate_task_id()
        now = now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, source, canonical_url, bvid, part, title, author, duration_str,
                    cli, model, prompt, status, current_stage, progress_detail,
                    task_dir, created_at, updated_at, reuse_transcript, enable_ocr
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', 'queued', '等待执行', ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    source,
                    canonical_url,
                    bvid,
                    part,
                    title,
                    author,
                    duration_str,
                    cli,
                    model,
                    prompt,
                    task_dir,
                    now,
                    now,
                    1 if reuse_transcript else 0,
                    1 if enable_ocr else 0,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return self._row_to_dict(row)  # type: ignore[return-value]

    def get_task(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_dict(row)

    def find_active_duplicate(
        self,
        bvid: Optional[str],
        canonical_url: str,
        part: int,
        prompt: str,
        cli: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        model_norm = (model or "").strip()
        with self._lock, self._connect() as conn:
            if bvid:
                row = conn.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE bvid = ? AND part = ? AND prompt = ?
                      AND (? IS NULL OR cli = ?)
                      AND COALESCE(model, '') = ?
                      AND status IN ({placeholders})
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (bvid, part, prompt, cli, cli, model_norm, *ACTIVE_STATUSES),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE canonical_url = ? AND prompt = ?
                      AND (? IS NULL OR cli = ?)
                      AND COALESCE(model, '') = ?
                      AND status IN ({placeholders})
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (canonical_url, prompt, cli, cli, model_norm, *ACTIVE_STATUSES),
                ).fetchone()
        return self._row_to_dict(row)

    def create_or_get_active_task(
        self,
        source: str,
        canonical_url: str,
        bvid: Optional[str],
        part: int,
        cli: str,
        model: Optional[str],
        prompt: str,
        reuse_transcript: bool = False,
        enable_ocr: bool = False,
        task_dir: Optional[str] = None,
        title: Optional[str] = None,
        author: Optional[str] = None,
        duration_str: Optional[str] = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically return an active duplicate task or create a new QUEUED task."""
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        model_norm = (model or "").strip()
        task_id = generate_task_id()
        now = now_iso()
        with self._lock, self._connect() as conn:
            if bvid:
                existing = conn.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE bvid = ? AND part = ? AND prompt = ?
                      AND (? IS NULL OR cli = ?)
                      AND COALESCE(model, '') = ?
                      AND status IN ({placeholders})
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (bvid, part, prompt, cli, cli, model_norm, *ACTIVE_STATUSES),
                ).fetchone()
            else:
                existing = conn.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE canonical_url = ? AND prompt = ?
                      AND (? IS NULL OR cli = ?)
                      AND COALESCE(model, '') = ?
                      AND status IN ({placeholders})
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (canonical_url, prompt, cli, cli, model_norm, *ACTIVE_STATUSES),
                ).fetchone()
            if existing is not None:
                return self._row_to_dict(existing), True  # type: ignore[return-value]

            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, source, canonical_url, bvid, part, title, author, duration_str,
                    cli, model, prompt, status, current_stage, progress_detail,
                    task_dir, created_at, updated_at, reuse_transcript, enable_ocr
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', 'queued', '等待执行', ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    source,
                    canonical_url,
                    bvid,
                    part,
                    title,
                    author,
                    duration_str,
                    cli,
                    model,
                    prompt,
                    task_dir,
                    now,
                    now,
                    1 if reuse_transcript else 0,
                    1 if enable_ocr else 0,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        assert row is not None
        return self._row_to_dict(row), False  # type: ignore[return-value]

    def update_task(
        self,
        task_id: str,
        guard_not_canceled: bool = False,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        if not fields:
            return self.get_task(task_id)
        allowed = {
            "canonical_url",
            "bvid",
            "part",
            "title",
            "author",
            "duration_str",
            "cli",
            "model",
            "prompt",
            "status",
            "current_stage",
            "progress_detail",
            "pid",
            "task_dir",
            "summary_path",
            "error_code",
            "error_message",
            "started_at",
            "updated_at",
            "finished_at",
            "elapsed_seconds",
            "reuse_transcript",
            "enable_ocr",
            "transcript_source",
            "archived",
            "value_score",
            "content_style",
            "watch_recommendation",
            "top_motivation",
            "value_verdict",
            "paseo_agent_id",
        }
        filtered = {k: v for k, v in fields.items() if k in allowed}
        filtered.setdefault("updated_at", now_iso())
        if "reuse_transcript" in filtered:
            filtered["reuse_transcript"] = 1 if filtered["reuse_transcript"] else 0
        if "enable_ocr" in filtered:
            filtered["enable_ocr"] = 1 if filtered["enable_ocr"] else 0
        if "archived" in filtered:
            filtered["archived"] = 1 if filtered["archived"] else 0

        assignments = ", ".join(f"{k} = ?" for k in filtered.keys())
        values = list(filtered.values()) + [task_id]
        where_clause = "WHERE task_id = ? AND status != 'CANCELED'" if guard_not_canceled else "WHERE task_id = ?"

        with self._lock, self._connect() as conn:
            conn.execute(f"UPDATE tasks SET {assignments} {where_clause}", values)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_dict(row)

    def cancel_queued_task(self, task_id: str) -> tuple[Optional[dict[str, Any]], bool]:
        """Atomically cancel a task only if it is still QUEUED.

        Returns ``(task_row, canceled_from_queue)``.
        """
        now = now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = 'CANCELED',
                    current_stage = 'canceled',
                    progress_detail = '用户已取消任务',
                    error_code = 'USER_CANCELED',
                    error_message = '用户取消了排队中的任务',
                    pid = NULL,
                    finished_at = ?,
                    updated_at = ?
                WHERE task_id = ? AND status = 'QUEUED'
                """,
                (now, now, task_id),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_dict(row), cur.rowcount > 0

    def claim_next_queued_task(self) -> Optional[dict[str, Any]]:
        now = now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tasks WHERE status = 'QUEUED' ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            task_id = row["task_id"]
            conn.execute(
                """
                UPDATE tasks
                SET status = 'FETCHING_META',
                    current_stage = 'fetch_meta',
                    progress_detail = '开始执行任务...',
                    started_at = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (now, now, task_id),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_dict(updated)

    def update_read_state(
        self,
        task_id: str,
        *,
        is_read: Optional[bool] = None,
        read_progress: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Update per-task read status and reading scroll progress (0..100)."""
        now = now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                return None
            cur_read = bool(row["is_read"])
            cur_prog = float(row["read_progress"] or 0.0)

            next_read = cur_read
            next_prog = cur_prog

            if is_read is not None:
                next_read = bool(is_read)
                if next_read:
                    next_prog = 100.0 if read_progress is None else max(0.0, min(100.0, float(read_progress)))
                else:
                    next_prog = 0.0 if read_progress is None else max(0.0, min(100.0, float(read_progress)))
            elif read_progress is not None:
                clamped = round(max(0.0, min(100.0, float(read_progress))), 1)
                next_prog = clamped
                if clamped >= 85.0:
                    next_read = True

            conn.execute(
                "UPDATE tasks SET is_read = ?, read_progress = ?, last_read_at = ? WHERE task_id = ?",
                (1 if next_read else 0, round(next_prog, 1), now, task_id),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return self._row_to_dict(updated)

    def mark_all_read(self) -> int:
        """Mark all non-archived succeeded unread tasks as read."""
        now = now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET is_read = 1, read_progress = 100.0, last_read_at = ?
                WHERE archived = 0 AND status = 'SUCCEEDED' AND is_read = 0
                """,
                (now,),
            )
            return int(cur.rowcount or 0)

    def list_tasks(
        self,
        query: str = "",
        status: str = "",
        style: str = "",
        author: str = "",
        min_score: Optional[int] = None,
        read_state: str = "",
        sort: str = "newest",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[int, list[dict[str, Any]]]:
        clauses: list[str] = []
        params: list[Any] = []

        q = query.strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(title LIKE ? OR author LIKE ? OR bvid LIKE ? OR source LIKE ? "
                "OR content_style LIKE ? OR value_verdict LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])

        st = status.strip().upper()
        if st == "ARCHIVED":
            clauses.append("archived = 1")
        else:
            clauses.append("archived = 0")
            if st == "ACTIVE":
                placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
                clauses.append(f"status IN ({placeholders})")
                params.extend(ACTIVE_STATUSES)
            elif st == "FAILED":
                placeholders = ",".join("?" for _ in FAILED_STATUSES)
                clauses.append(f"status IN ({placeholders})")
                params.extend(FAILED_STATUSES)
            elif st:
                clauses.append("status = ?")
                params.append(st)

        style_clean = style.strip()
        if style_clean:
            clauses.append("content_style = ?")
            params.append(style_clean)

        author_clean = author.strip()
        if author_clean:
            clauses.append("author = ?")
            params.append(author_clean)

        if min_score is not None:
            clauses.append("value_score >= ?")
            params.append(int(min_score))

        rs = read_state.strip().lower()
        if rs == "unread":
            clauses.append("status = 'SUCCEEDED' AND is_read = 0")
        elif rs == "read":
            clauses.append("status = 'SUCCEEDED' AND is_read = 1")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sort_key = (sort or "newest").strip().lower()
        if sort_key == "score_desc":
            order_by = "(value_score IS NULL) ASC, value_score DESC, created_at DESC"
        elif sort_key == "oldest":
            order_by = "created_at ASC"
        else:
            order_by = "created_at DESC"

        with self._lock, self._connect() as conn:
            total = int(
                conn.execute(f"SELECT COUNT(*) FROM tasks {where}", params).fetchone()[0]
            )
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()

        return total, [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def get_facets(self, archived: bool = False) -> dict[str, Any]:
        """Return distinct styles, authors, and summary counts for sidebar filtering."""
        arch_val = 1 if archived else 0
        active_ph = ",".join("?" for _ in ACTIVE_STATUSES)
        failed_ph = ",".join("?" for _ in FAILED_STATUSES)
        with self._lock, self._connect() as conn:
            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE archived = ?",
                    (arch_val,),
                ).fetchone()[0]
            )
            scored_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE archived = ? AND value_score IS NOT NULL",
                    (arch_val,),
                ).fetchone()[0]
            )
            succeeded_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE archived = ? AND status = 'SUCCEEDED'",
                    (arch_val,),
                ).fetchone()[0]
            )
            high_score_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE archived = ? AND status = 'SUCCEEDED' AND value_score >= 8",
                    (arch_val,),
                ).fetchone()[0]
            )
            active_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM tasks WHERE archived = 0 AND status IN ({active_ph})",
                    ACTIVE_STATUSES,
                ).fetchone()[0]
            )
            failed_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM tasks WHERE archived = 0 AND status IN ({failed_ph})",
                    FAILED_STATUSES,
                ).fetchone()[0]
            )
            unread_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE archived = 0 AND status = 'SUCCEEDED' AND is_read = 0",
                ).fetchone()[0]
            )
            style_rows = conn.execute(
                """
                SELECT content_style AS name, COUNT(*) AS cnt
                FROM tasks
                WHERE archived = ? AND content_style IS NOT NULL AND TRIM(content_style) != ''
                GROUP BY content_style
                ORDER BY cnt DESC, name ASC
                """,
                (arch_val,),
            ).fetchall()
            author_rows = conn.execute(
                """
                SELECT author AS name, COUNT(*) AS cnt
                FROM tasks
                WHERE archived = ? AND author IS NOT NULL AND TRIM(author) != ''
                GROUP BY author
                ORDER BY cnt DESC, name ASC
                LIMIT 40
                """,
                (arch_val,),
            ).fetchall()
        return {
            "total": total,
            "scored_count": scored_count,
            "succeeded_count": succeeded_count,
            "high_score_count": high_score_count,
            "active_count": active_count,
            "failed_count": failed_count,
            "unread_count": unread_count,
            "styles": [{"name": str(r["name"]), "count": int(r["cnt"])} for r in style_rows],
            "authors": [{"name": str(r["name"]), "count": int(r["cnt"])} for r in author_rows],
        }

    def get_existing_status_map(
        self, pairs: list[tuple[str, int]]
    ) -> dict[tuple[str, int], dict[str, Any]]:
        """Look up latest non-archived task status for a batch of (bvid, part) pairs."""
        unique_bvids = sorted({b for b, _ in pairs if b})
        if not unique_bvids:
            return {}
        target_set = {(b, max(1, int(p or 1))) for b, p in pairs if b}
        placeholders = ",".join("?" for _ in unique_bvids)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT task_id, bvid, part, status, value_score, content_style, created_at
                FROM tasks
                WHERE archived = 0 AND bvid IN ({placeholders})
                ORDER BY created_at DESC
                """,
                unique_bvids,
            ).fetchall()

        active_set = set(ACTIVE_STATUSES)
        result: dict[tuple[str, int], dict[str, Any]] = {}
        for row in rows:
            key = (str(row["bvid"]), max(1, int(row["part"] or 1)))
            if key not in target_set:
                continue
            status = str(row["status"])
            info = {
                "task_id": str(row["task_id"]),
                "status": status,
                "value_score": row["value_score"],
                "content_style": row["content_style"] or "",
            }
            prev = result.get(key)
            if prev is None:
                result[key] = info
            elif prev["status"] not in active_set and status in active_set:
                result[key] = info
            elif prev["status"] not in active_set and prev["status"] != "SUCCEEDED" and status == "SUCCEEDED":
                result[key] = info
        return result

    def backfill_cached_fields(self, infer_source_fn: Any = None) -> int:
        """Backfill insight_summary columns & transcript_source from disk once on startup."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT task_id, task_dir, transcript_source, value_score, content_style
                FROM tasks
                WHERE status = 'SUCCEEDED'
                  AND task_dir IS NOT NULL
                  AND (
                    (value_score IS NULL AND content_style IS NULL)
                    OR transcript_source IS NULL
                    OR TRIM(transcript_source) = ''
                  )
                """
            ).fetchall()

        if not rows:
            return 0

        updates: list[tuple[Any, ...]] = []
        for row in rows:
            task_dir = Path(str(row["task_dir"]))
            if not task_dir.is_dir():
                continue
            ins_cols = _read_insight_columns(task_dir) if (row["value_score"] is None and row["content_style"] is None) else {}
            ts_src = str(row["transcript_source"] or "").strip()
            if not ts_src and callable(infer_source_fn):
                try:
                    ts_src = str(infer_source_fn(task_dir, explicit=None) or "").strip()
                except Exception:  # noqa: BLE001
                    ts_src = ""
            if not ins_cols and not ts_src:
                continue
            updates.append(
                (
                    ins_cols.get("value_score", row["value_score"]),
                    ins_cols.get("content_style", row["content_style"]),
                    ins_cols.get("watch_recommendation"),
                    ins_cols.get("top_motivation"),
                    ins_cols.get("value_verdict"),
                    ts_src or None,
                    str(row["task_id"]),
                )
            )

        if not updates:
            return 0

        with self._lock, self._connect() as conn:
            for vals in updates:
                conn.execute(
                    """
                    UPDATE tasks
                    SET value_score = COALESCE(?, value_score),
                        content_style = COALESCE(?, content_style),
                        watch_recommendation = COALESCE(?, watch_recommendation),
                        top_motivation = COALESCE(?, top_motivation),
                        value_verdict = COALESCE(?, value_verdict),
                        transcript_source = COALESCE(?, transcript_source)
                    WHERE task_id = ?
                    """,
                    vals,
                )
        return len(updates)

    def count_tasks_in_dir(self, task_dir: str, exclude_task_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE task_dir = ? AND task_id != ?",
                (task_dir, exclude_task_id),
            ).fetchone()
            return int(row[0]) if row else 0

    def count_tasks_with_summary_path(self, summary_path: str, exclude_task_id: str) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE summary_path = ? AND task_id != ?",
                (summary_path, exclude_task_id),
            ).fetchone()
            return int(row[0]) if row else 0

    def has_active_task_in_dir(self, task_dir: str, exclude_task_id: str) -> bool:
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT 1 FROM tasks WHERE task_dir = ? AND task_id != ? AND status IN ({placeholders}) LIMIT 1",
                (task_dir, exclude_task_id, *ACTIVE_STATUSES),
            ).fetchone()
            return row is not None

    def delete_task(self, task_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            return cur.rowcount > 0

    def recover_interrupted_tasks(self) -> int:
        """Mark all in-progress tasks from before a server restart as FAILED.

        On startup, no worker thread from a prior server process can still supervise
        in-flight tasks, so every row in RUNNING_STATUSES must be recovered unconditionally.
        """
        placeholders = ",".join("?" for _ in RUNNING_STATUSES)
        now = now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE tasks
                SET status = 'FAILED',
                    pid = NULL,
                    error_code = 'SERVER_RESTARTED',
                    error_message = '服务重启导致该任务中断，可直接点击重跑。',
                    progress_detail = '服务重启中断',
                    finished_at = ?,
                    updated_at = ?
                WHERE status IN ({placeholders})
                """,
                (now, now, *RUNNING_STATUSES),
            )
            return int(cur.rowcount or 0)

    def import_existing_notes(self, notes_dir: Path) -> int:
        """Scan notes_dir/* outside the DB lock and register new summary_*.md files into SQLite."""
        if not notes_dir.is_dir():
            return 0

        # Snapshot existing summary paths and active task dirs under lock (fast DB-only query)
        placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
        with self._lock, self._connect() as conn:
            existing_paths = {
                row[0]
                for row in conn.execute(
                    "SELECT summary_path FROM tasks WHERE summary_path IS NOT NULL"
                ).fetchall()
            }
            active_dirs = {
                str(Path(row[0]).resolve())
                for row in conn.execute(
                    f"SELECT task_dir FROM tasks WHERE task_dir IS NOT NULL AND status IN ({placeholders})",
                    ACTIVE_STATUSES,
                ).fetchall()
                if row[0]
            }

        # Scan filesystem & parse metadata/frontmatter OUTSIDE self._lock so API/workers never stall
        pending_records: list[dict[str, Any]] = []
        try:
            folders = sorted(notes_dir.iterdir())
        except OSError:
            return 0

        for folder in folders:
            if not folder.is_dir():
                continue
            try:
                folder_resolved = str(folder.resolve())
            except OSError:
                continue
            if folder_resolved in active_dirs:
                continue

            meta_path = folder / "metadata.json"
            if not meta_path.is_file():
                continue
            try:
                metadata = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(metadata, dict):
                continue

            state_data: dict[str, Any] = {}
            state_path = folder / "state.json"
            if state_path.is_file():
                try:
                    loaded_state = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded_state, dict):
                        state_data = loaded_state
                except (OSError, json.JSONDecodeError):
                    pass

            for md_path in sorted(folder.glob("summary_*.md")):
                try:
                    md_str = str(md_path.resolve())
                    st = md_path.stat()
                except OSError:
                    continue
                if md_str in existing_paths or st.st_size == 0:
                    continue

                fm = _parse_frontmatter(md_path)
                prompt_name = fm.get("prompt") or md_path.stem.removeprefix("summary_") or "default"
                cli_name = fm.get("cli") or str(state_data.get("cli") or "pi")
                model_val = fm.get("model")
                if model_val in {"", "default", None}:
                    model_val = None

                created_raw = fm.get("created") or state_data.get("started_at") or ""
                if created_raw and " " in created_raw and "T" not in created_raw:
                    created_iso = created_raw.replace(" ", "T")
                elif created_raw:
                    created_iso = str(created_raw)
                else:
                    created_iso = datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")

                bvid = str(metadata.get("bvid") or fm.get("bvid") or "")
                try:
                    part = max(1, int(metadata.get("part") or fm.get("part") or 1))
                except (ValueError, TypeError):
                    part = 1
                try:
                    elapsed = float(state_data.get("elapsed_seconds") or 0.0)
                except (ValueError, TypeError):
                    elapsed = 0.0

                url = str(metadata.get("base_url") or metadata.get("webpage_url") or fm.get("url") or "")
                title = str(metadata.get("title") or fm.get("title") or bvid or folder.name)
                author = str(metadata.get("author") or fm.get("author") or "")
                duration_str = str(metadata.get("duration_str") or fm.get("duration") or "")
                transcript_source = fm.get("transcript_source") or str(
                    metadata.get("transcript_source") or ""
                )
                ins_cols = _read_insight_columns(folder)

                pending_records.append(
                    {
                        "base_task_id": f"import_{folder.name}_{prompt_name}",
                        "source": url or bvid,
                        "canonical_url": url,
                        "bvid": bvid,
                        "part": part,
                        "title": title,
                        "author": author,
                        "duration_str": duration_str,
                        "cli": cli_name,
                        "model": model_val,
                        "prompt": prompt_name,
                        "task_dir": folder_resolved,
                        "summary_path": md_str,
                        "created_iso": created_iso,
                        "elapsed": elapsed,
                        "transcript_source": transcript_source or None,
                        "value_score": ins_cols.get("value_score"),
                        "content_style": ins_cols.get("content_style"),
                        "watch_recommendation": ins_cols.get("watch_recommendation"),
                        "top_motivation": ins_cols.get("top_motivation"),
                        "value_verdict": ins_cols.get("value_verdict"),
                    }
                )
                existing_paths.add(md_str)

        if not pending_records:
            return 0

        imported = 0
        with self._lock, self._connect() as conn:
            # Re-check existing paths & active dirs atomically before inserting
            current_paths = {
                row[0]
                for row in conn.execute(
                    "SELECT summary_path FROM tasks WHERE summary_path IS NOT NULL"
                ).fetchall()
            }
            current_active_dirs = {
                str(Path(row[0]).resolve())
                for row in conn.execute(
                    f"SELECT task_dir FROM tasks WHERE task_dir IS NOT NULL AND status IN ({placeholders})",
                    ACTIVE_STATUSES,
                ).fetchall()
                if row[0]
            }
            for rec in pending_records:
                if rec["summary_path"] in current_paths or rec["task_dir"] in current_active_dirs:
                    continue
                task_id = rec["base_task_id"]
                if conn.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                    task_id = f"{task_id}_{uuid.uuid4().hex[:4]}"
                conn.execute(
                    """
                    INSERT INTO tasks (
                        task_id, source, canonical_url, bvid, part, title, author, duration_str,
                        cli, model, prompt, status, current_stage, progress_detail,
                        task_dir, summary_path, created_at, started_at, updated_at, finished_at,
                        elapsed_seconds, reuse_transcript, transcript_source,
                        value_score, content_style, watch_recommendation, top_motivation, value_verdict
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SUCCEEDED', 'done', '已从本地笔记自动导入',
                              ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        rec["source"],
                        rec["canonical_url"],
                        rec["bvid"],
                        rec["part"],
                        rec["title"],
                        rec["author"],
                        rec["duration_str"],
                        rec["cli"],
                        rec["model"],
                        rec["prompt"],
                        rec["task_dir"],
                        rec["summary_path"],
                        rec["created_iso"],
                        rec["created_iso"],
                        rec["created_iso"],
                        rec["created_iso"],
                        rec["elapsed"],
                        rec["transcript_source"],
                        rec["value_score"],
                        rec["content_style"],
                        rec["watch_recommendation"],
                        rec["top_motivation"],
                        rec["value_verdict"],
                    ),
                )
                current_paths.add(rec["summary_path"])
                imported += 1

        return imported
