"""Integration tests for FastAPI routes, auth, validation, and static PWA modules."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from core import __version__
from server.config import Settings
from server.main import create_app


def _make_client(tmp_path: Path, api_token: str | None = None) -> TestClient:
    notes_dir = tmp_path / "notes"
    notes_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    creds_dir = tmp_path / "creds"
    creds_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        host="127.0.0.1",
        port=8787,
        api_token=api_token,
        data_dir=tmp_path,
        notes_dir=notes_dir,
        db_path=tmp_path / "tasks.db",
        credentials_dir=creds_dir,
        media_cache_dir=cache_dir,
        skill_dir=Path(__file__).resolve().parents[1] / "skills" / "bili-summarizer",
        default_cli="pi",
        default_prompt="auto",
        cookies_file=None,
        cookies_from_browser=None,
        heartbeat_interval=15,
        idle_timeout=180,
        timeout=600,
        max_workers=1,
        media_ttl_days=0.0,
        media_cleanup_hour=0,
        ocr_max_duration=3600,
    )
    app = create_app(settings)
    return TestClient(app)


def test_health_and_static_assets(tmp_path: Path) -> None:
    client = _make_client(tmp_path)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["version"] == __version__

    assert client.get("/").status_code == 200
    assert client.get("/styles.css").status_code == 200
    assert client.get("/js/app.js").status_code == 200
    assert client.get("/js/markdown.js").status_code == 200
    assert client.get("/vendor/mermaid.min.js").status_code == 200
    assert client.get("/sw.js").status_code == 200
    # Path traversal out of static/js must return 404
    assert client.get("/js/../index.html").status_code == 404


def test_task_validation_and_token_auth(tmp_path: Path) -> None:
    client = _make_client(tmp_path, api_token="secret-token-123")

    # Unauthorized without token
    assert client.get("/api/tasks").status_code == 401
    assert client.get("/api/tasks", headers={"X-API-Key": "wrong"}).status_code == 401

    headers = {"X-API-Key": "secret-token-123"}
    assert client.get("/api/tasks", headers=headers).status_code == 200

    # SSRF rejected with 400
    r_ssrf = client.post(
        "/api/tasks",
        headers=headers,
        json={"source": "http://127.0.0.1:8787/api/health"},
    )
    assert r_ssrf.status_code == 400

    # Invalid CLI model flag rejected with 400
    r_model = client.post(
        "/api/tasks",
        headers=headers,
        json={"source": "BV1xx411c7mD", "model": "--dangerous-flag"},
    )
    assert r_model.status_code == 400
