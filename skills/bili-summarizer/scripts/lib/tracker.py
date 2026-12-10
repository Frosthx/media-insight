"""Task state machine (state.json) and structured NDJSON event stream (events.jsonl)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class TaskTracker:
    """Persists task lifecycle state and structured progress events inside task_dir."""

    def __init__(
        self,
        task_dir: Path,
        bvid: str,
        part: int,
        cli: str,
        model: Optional[str],
        prompt_name: str,
        quiet: bool = False,
        run_id: Optional[str] = None,
    ) -> None:
        self.task_dir = task_dir
        self.run_id = run_id
        self.state_path = task_dir / "state.json"
        self.events_path = (
            task_dir / f"events_{run_id}.jsonl" if run_id else task_dir / "events.jsonl"
        )
        self.quiet = quiet
        self._lock = threading.Lock()
        self._start_mono = time.monotonic()

        # Start each run with a clean event stream so reruns never mix historical logs
        try:
            self.events_path.write_text("", encoding="utf-8")
        except OSError:
            pass

        now = _now_iso()
        self.state: dict[str, Any] = {
            "task_id": run_id or task_dir.name,
            "bvid": bvid,
            "part": part,
            "cli": cli,
            "model": model or "default",
            "prompt": prompt_name,
            "status": "PENDING",
            "current_stage": "init",
            "pid": None,
            "started_at": now,
            "updated_at": now,
            "last_event_at": now,
            "finished_at": None,
            "elapsed_seconds": 0.0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0},
            "artifacts": {
                "state": str(self.state_path),
                "events": str(self.events_path),
            },
            "error_code": None,
            "error_message": None,
        }
        self._save_state_locked()

    def _save_state_locked(self) -> None:
        self.state["updated_at"] = _now_iso()
        self.state["elapsed_seconds"] = round(time.monotonic() - self._start_mono, 2)
        payload = json.dumps(self.state, ensure_ascii=False, indent=2) + "\n"
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.state_path.parent),
                prefix=f".{self.state_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(payload)
                fh.flush()
            os.replace(tmp_path, self.state_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def _append_event_locked(
        self,
        stage: str,
        event_type: str,
        detail: str = "",
        data: Optional[dict[str, Any]] = None,
    ) -> None:
        now = _now_iso()
        record: dict[str, Any] = {
            "ts": now,
            "stage": stage,
            "type": event_type,
            "elapsed_s": round(time.monotonic() - self._start_mono, 2),
        }
        if self.run_id:
            record["task_id"] = self.run_id
        if detail:
            record["detail"] = detail
        if data:
            record["data"] = data

        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()

        self.state["last_event_at"] = now

    def set_stage(
        self,
        stage: str,
        status: str,
        detail: str = "",
        data: Optional[dict[str, Any]] = None,
        print_line: Optional[str] = None,
    ) -> None:
        with self._lock:
            self.state["current_stage"] = stage
            self.state["status"] = status
            self._append_event_locked(stage=stage, event_type="stage", detail=detail, data=data)
            self._save_state_locked()
            if print_line and not self.quiet:
                print(print_line, flush=True)

    def emit(
        self,
        stage: str,
        event_type: str,
        detail: str = "",
        data: Optional[dict[str, Any]] = None,
        print_line: Optional[str] = None,
        update_state: bool = True,
    ) -> None:
        with self._lock:
            self._append_event_locked(stage=stage, event_type=event_type, detail=detail, data=data)
            if update_state:
                self._save_state_locked()
            if print_line and not self.quiet:
                print(print_line, flush=True)

    def set_pid(self, pid: Optional[int]) -> None:
        with self._lock:
            self.state["pid"] = pid
            self._save_state_locked()

    def set_artifact(self, key: str, path: Path) -> None:
        with self._lock:
            self.state["artifacts"][key] = str(path)
            self._save_state_locked()

    def add_tokens(self, tokens: dict[str, int]) -> None:
        with self._lock:
            for key in ("input", "output", "reasoning"):
                val = tokens.get(key)
                if isinstance(val, (int, float)) and val > 0:
                    self.state["tokens"][key] = int(self.state["tokens"].get(key, 0)) + int(val)
            self._save_state_locked()

    def mark_succeeded(self, summary_path: Path, detail: str = "completed") -> None:
        with self._lock:
            self.state["status"] = "SUCCEEDED"
            self.state["current_stage"] = "done"
            self.state["pid"] = None
            self.state["finished_at"] = _now_iso()
            self.state["artifacts"]["summary"] = str(summary_path)
            self._append_event_locked(
                stage="done",
                event_type="task_succeeded",
                detail=detail,
                data={"summary": str(summary_path)},
            )
            self._save_state_locked()

    def mark_failed(
        self,
        error_code: str,
        error_message: str,
        status: str = "FAILED",
    ) -> None:
        with self._lock:
            self.state["status"] = status
            self.state["pid"] = None
            self.state["finished_at"] = _now_iso()
            self.state["error_code"] = error_code
            self.state["error_message"] = error_message
            self._append_event_locked(
                stage=self.state.get("current_stage", "unknown"),
                event_type="task_failed",
                detail=error_message,
                data={"error_code": error_code, "status": status},
            )
            self._save_state_locked()
