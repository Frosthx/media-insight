"""FastAPI HTTP server exposing async Bilibili summarization and multi-platform Web UI."""

from __future__ import annotations

import hmac
import json
import logging
import re
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from core import __version__
from core.media_cache import MediaCleanupScheduler, cleanup_expired_media
from core.net import install_ipv4_preference
from core.runners import SUPPORTED_CLIS
from core.sources.bilibili_auth import (
    clear_bilibili_auth,
    ensure_fresh_bilibili_cookies,
    generate_qr_login,
    get_bilibili_auth_status,
    get_cached_qr_poll,
    refresh_bilibili_cookies_if_needed,
    start_qr_background_watcher,
    stop_qr_background_watcher,
)
from core.sources.bilibili_collection import inspect_bilibili_source, is_collection_source
from core.sources.bilibili_fetcher import FetchError, normalize_source
from core.sources.bilibili_watch_later import (
    fetch_watch_later_items,
    invalidate_watch_later_cache,
    remove_from_watch_later,
)
from core.transcribers import TRANSCRIPT_SOURCE_LABELS, infer_transcript_source
from core.writer import list_builtin_prompts

from .config import Settings, load_settings
from .db import ACTIVE_STATUSES, TaskStore
from .logging_config import build_logging_config
from .worker import TaskWorkerPool

logger = logging.getLogger("bili.server")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"
FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n+", re.DOTALL)
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")


def _normalize_model(raw: Optional[str]) -> Optional[str]:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if not MODEL_NAME_RE.fullmatch(cleaned):
        raise HTTPException(
            status_code=400,
            detail="模型名称格式不合法（仅允许字母、数字及 ._:/@-，且不能以 - 开头）",
        )
    return cleaned


class CreateTaskRequest(BaseModel):
    source: str = Field(..., min_length=1, description="B站分享文案、链接或 BV 号")
    prompt: Optional[str] = Field(default=None, description="内置模板名称（默认 auto）")
    cli: Optional[str] = Field(default=None, description="AI CLI（默认 pi）")
    model: Optional[str] = Field(default=None, description="可选模型名")
    reuse_transcript: bool = Field(default=True, description="默认复用已有清洗字幕/转写文本")
    enable_ocr: bool = Field(default=False, description="强制开启画面 OCR（无平台字幕时已默认并行启用）")


class RerunTaskRequest(BaseModel):
    prompt: Optional[str] = None
    cli: Optional[str] = None
    model: Optional[str] = None
    reuse_transcript: bool = True
    enable_ocr: bool = False


class InspectSourceRequest(BaseModel):
    source: str = Field(..., min_length=1, description="B站视频、分P、合集、系列或收藏夹链接")


class BatchTaskItem(BaseModel):
    source: str = Field(..., min_length=1)
    title: Optional[str] = None
    author: Optional[str] = None
    duration_str: Optional[str] = None


class BatchCreateTasksRequest(BaseModel):
    items: list[BatchTaskItem] = Field(..., min_length=1, max_length=50)
    prompt: Optional[str] = Field(default=None, description="内置模板名称（默认 auto）")
    cli: Optional[str] = Field(default=None, description="AI CLI（默认 pi）")
    model: Optional[str] = Field(default=None, description="可选模型名")
    reuse_transcript: bool = Field(default=True)
    enable_ocr: bool = Field(default=False)


class WatchLaterRemoveItem(BaseModel):
    bvid: Optional[str] = None
    aid: Optional[int] = None


class WatchLaterRemoveRequest(BaseModel):
    bvid: Optional[str] = None
    aid: Optional[int] = None
    items: Optional[list[WatchLaterRemoveItem]] = Field(default=None, max_length=50)


def create_app(custom_settings: Optional[Settings] = None) -> FastAPI:
    install_ipv4_preference()
    settings = custom_settings or load_settings()

    store = TaskStore(settings.db_path)
    worker_pool = TaskWorkerPool(settings, store)
    media_cleaner = MediaCleanupScheduler(
        cache_dir=settings.media_cache_dir,
        ttl_days=settings.media_ttl_days,
        cleanup_hour=settings.media_cleanup_hour,
    )
    sync_lock = threading.Lock()
    last_notes_mtime: list[float] = [-1.0]

    def _auto_sync_notes_if_changed() -> int:
        try:
            current_mtime = settings.notes_dir.stat().st_mtime
        except OSError:
            return 0
        if current_mtime == last_notes_mtime[0]:
            return 0
        with sync_lock:
            if current_mtime == last_notes_mtime[0]:
                return 0
            imported = store.import_existing_notes(settings.notes_dir)
            last_notes_mtime[0] = current_mtime
            if imported:
                logger.info("auto-imported %d new notes from %s", imported, settings.notes_dir)
            return imported

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        recovered = store.recover_interrupted_tasks()
        imported = _auto_sync_notes_if_changed()
        backfilled = store.backfill_cached_fields(infer_source_fn=infer_transcript_source)
        logger.info(
            "started on http://%s:%s (workers=%d, imported=%d, backfilled=%d, recovered=%d, notes=%s, media_ttl=%.1fd@%02d:00)",
            settings.host,
            settings.port,
            settings.max_workers,
            imported,
            backfilled,
            recovered,
            settings.notes_dir,
            settings.media_ttl_days,
            settings.media_cleanup_hour,
        )
        if settings.host not in {"127.0.0.1", "localhost", "::1"} and not settings.api_token:
            logger.warning(
                "SECURITY WARNING: server listening on %s without BILI_API_TOKEN set!",
                settings.host,
            )
        media_cleaner.start()
        worker_pool.start()
        try:
            yield
        finally:
            stop_qr_background_watcher()
            worker_pool.stop()
            media_cleaner.stop()
            logger.info("server stopped")

    app = FastAPI(
        title="Media Insight Server",
        version=__version__,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.worker_pool = worker_pool

    def require_auth(
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> None:
        token = settings.api_token
        if not token:
            return
        if x_api_key and hmac.compare_digest(x_api_key, token):
            return
        if authorization and authorization.startswith("Bearer ") and hmac.compare_digest(authorization[7:], token):
            return
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="缺少或无效的访问令牌（X-API-Key / Bearer Token）",
        )

    def _resolve_in_notes_dir(raw_path: str) -> Optional[Path]:
        try:
            resolved = Path(raw_path).resolve()
            notes_root = settings.notes_dir.resolve()
            if resolved == notes_root or resolved.is_relative_to(notes_root):
                return resolved
        except OSError:
            return None
        return None

    # ---------- Static PWA Pages ----------
    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/styles.css", include_in_schema=False)
    def serve_styles() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "styles.css",
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/js/{filename:path}", include_in_schema=False)
    def serve_js_module(filename: str) -> FileResponse:
        js_root = (STATIC_DIR / "js").resolve()
        candidate = (js_root / filename).resolve()
        if not candidate.is_relative_to(js_root) or candidate.suffix != ".js" or not candidate.is_file():
            raise HTTPException(status_code=404, detail="JS module not found")
        return FileResponse(
            candidate,
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/manifest.json", include_in_schema=False)
    def serve_manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def serve_sw() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
        )

    @app.get("/icon-192.png", include_in_schema=False)
    def serve_icon_192() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png")

    @app.get("/icon-512.png", include_in_schema=False)
    def serve_icon_512() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png")

    @app.get("/vendor/mermaid.min.js", include_in_schema=False)
    def serve_mermaid_vendor() -> FileResponse:
        vendor_path = STATIC_DIR / "vendor" / "mermaid.min.js"
        if not vendor_path.is_file():
            raise HTTPException(status_code=404, detail="Mermaid vendor asset not found")
        return FileResponse(
            vendor_path,
            media_type="application/javascript",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    # ---------- Meta & Health ----------
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "auth_enabled": bool(settings.api_token),
            "default_cli": settings.default_cli,
            "default_prompt": settings.default_prompt,
        }

    @app.get("/api/config", dependencies=[Depends(require_auth)])
    def get_config() -> dict[str, Any]:
        return {
            "prompts": list_builtin_prompts(settings.prompts_dir),
            "clis": list(SUPPORTED_CLIS),
            "default_cli": settings.default_cli,
            "default_prompt": settings.default_prompt,
            "auth_enabled": bool(settings.api_token),
            "max_workers": settings.max_workers,
            "media_ttl_days": settings.media_ttl_days,
            "media_cleanup_hour": settings.media_cleanup_hour,
        }

    @app.post("/api/media-cache/cleanup", dependencies=[Depends(require_auth)])
    def trigger_media_cache_cleanup(ttl_days: Optional[float] = Query(default=None, ge=0)) -> dict[str, Any]:
        days = settings.media_ttl_days if ttl_days is None else float(ttl_days)
        return cleanup_expired_media(settings.media_cache_dir, ttl_days=days)

    # ---------- Task Endpoints ----------
    @app.post("/api/tasks", status_code=status.HTTP_202_ACCEPTED, dependencies=[Depends(require_auth)])
    def create_task(req: CreateTaskRequest) -> JSONResponse:
        cli = (req.cli or settings.default_cli).strip()
        if cli not in SUPPORTED_CLIS:
            raise HTTPException(
                status_code=400, detail=f"不支持的 cli: {cli}，可选: {', '.join(SUPPORTED_CLIS)}"
            )

        prompt = (req.prompt or settings.default_prompt).strip()
        builtin_prompts = list_builtin_prompts(settings.prompts_dir)
        if prompt not in builtin_prompts:
            raise HTTPException(
                status_code=400, detail=f"未找到内置模板: {prompt}，可选: {', '.join(builtin_prompts)}"
            )

        if is_collection_source(req.source):
            raise HTTPException(
                status_code=400,
                detail="该链接为 B 站合集/列表/收藏夹，请使用「选集」功能挑选要总结的视频。",
            )

        try:
            canonical_url, bvid, part = normalize_source(req.source)
        except FetchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        model = _normalize_model(req.model)
        task, deduplicated = store.create_or_get_active_task(
            source=req.source.strip(),
            canonical_url=canonical_url,
            bvid=bvid,
            part=part or 1,
            cli=cli,
            model=model,
            prompt=prompt,
            reuse_transcript=req.reuse_transcript,
            enable_ocr=req.enable_ocr,
        )
        if deduplicated:
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={"deduplicated": True, "task": task},
            )
        worker_pool.notify()
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={"deduplicated": False, "task": task},
        )

    @app.post("/api/bilibili/inspect", dependencies=[Depends(require_auth)])
    def inspect_bilibili(req: InspectSourceRequest) -> dict[str, Any]:
        try:
            result = inspect_bilibili_source(
                req.source,
                cookies_file=settings.effective_cookies_file,
            )
        except FetchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"解析 B 站分 P / 合集失败: {exc}") from exc

        pairs: list[tuple[str, int]] = []
        for group in result.get("groups") or []:
            for item in group.get("items") or []:
                bvid = str(item.get("bvid") or "").strip()
                if bvid:
                    pairs.append((bvid, int(item.get("part") or 1)))
        status_map = store.get_existing_status_map(pairs)
        for group in result.get("groups") or []:
            for item in group.get("items") or []:
                key = (str(item.get("bvid") or "").strip(), int(item.get("part") or 1))
                item["existing_task"] = status_map.get(key)
        return result

    @app.get("/api/bilibili/watch-later", dependencies=[Depends(require_auth)])
    def get_bilibili_watch_later(refresh: bool = Query(default=False)) -> dict[str, Any]:
        if not settings.cookies_file:
            try:
                ensure_fresh_bilibili_cookies(settings.credentials_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning("watch-later cookie check skipped: %s", exc)
        try:
            items = fetch_watch_later_items(
                cookies_file=settings.effective_cookies_file,
                force_refresh=refresh,
            )
        except FetchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"获取 B 站稍后再看失败: {exc}") from exc

        pairs = [(str(it["bvid"]), 1) for it in items if it.get("bvid")]
        status_map = store.get_existing_status_map(pairs)
        for it in items:
            it["existing_task"] = status_map.get((str(it["bvid"]), 1))

        return {
            "resolved_url": "https://www.bilibili.com/watchlater/#/list",
            "title": "B 站稍后再看",
            "author": "",
            "default_group": "watch_later",
            "total": len(items),
            "groups": [
                {
                    "key": "watch_later",
                    "kind": "watch_later",
                    "label": f"稍后再看 ({len(items)})",
                    "title": "B 站稍后再看",
                    "author": "",
                    "total": len(items),
                    "items": items,
                }
            ],
        }

    @app.get("/api/bilibili/watch-later/ids", dependencies=[Depends(require_auth)])
    def get_bilibili_watch_later_ids(refresh: bool = Query(default=False)) -> dict[str, Any]:
        try:
            items = fetch_watch_later_items(
                cookies_file=settings.effective_cookies_file,
                force_refresh=refresh,
            )
        except FetchError:
            return {"logged_in": False, "count": 0, "bvids": [], "bvid_to_aid": {}}
        except Exception as exc:  # noqa: BLE001
            logger.warning("watch-later ids fetch failed: %s", exc)
            return {"logged_in": True, "count": 0, "bvids": [], "bvid_to_aid": {}, "error": str(exc)}

        bvids = [str(it["bvid"]) for it in items if it.get("bvid")]
        bvid_to_aid = {
            str(it["bvid"]): int(it["aid"])
            for it in items
            if it.get("bvid") and it.get("aid")
        }
        return {
            "logged_in": True,
            "count": len(bvids),
            "bvids": bvids,
            "bvid_to_aid": bvid_to_aid,
        }

    @app.post("/api/bilibili/watch-later/remove", dependencies=[Depends(require_auth)])
    def remove_bilibili_watch_later(req: WatchLaterRemoveRequest) -> dict[str, Any]:
        targets: list[dict[str, Any]] = []
        if req.items:
            for item in req.items:
                if item.bvid or item.aid:
                    targets.append({"bvid": item.bvid, "aid": item.aid})
        elif req.bvid or req.aid:
            targets.append({"bvid": req.bvid, "aid": req.aid})

        if not targets:
            raise HTTPException(status_code=400, detail="请提供至少一个要移出稍后再看的视频 bvid 或 aid")
        if len(targets) > 50:
            raise HTTPException(status_code=400, detail="单次最多批量移出 50 个稍后再看视频")

        if not settings.cookies_file:
            try:
                ensure_fresh_bilibili_cookies(settings.credentials_dir)
            except Exception as exc:  # noqa: BLE001
                logger.warning("watch-later remove cookie check skipped: %s", exc)

        try:
            res = remove_from_watch_later(
                targets=targets,
                cookies_file=settings.effective_cookies_file,
            )
        except FetchError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"移出稍后再看失败: {exc}") from exc

        logger.info(
            "watch-later remove: removed=%d failed=%d remaining=%s",
            len(res["removed"]),
            len(res["failed"]),
            res.get("remaining_count"),
        )
        return res

    @app.post(
        "/api/tasks/batch",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_auth)],
    )
    def create_tasks_batch(req: BatchCreateTasksRequest) -> dict[str, Any]:
        cli = (req.cli or settings.default_cli).strip()
        if cli not in SUPPORTED_CLIS:
            raise HTTPException(
                status_code=400, detail=f"不支持的 cli: {cli}，可选: {', '.join(SUPPORTED_CLIS)}"
            )
        prompt = (req.prompt or settings.default_prompt).strip()
        builtin_prompts = list_builtin_prompts(settings.prompts_dir)
        if prompt not in builtin_prompts:
            raise HTTPException(
                status_code=400, detail=f"未找到内置模板: {prompt}，可选: {', '.join(builtin_prompts)}"
            )
        model = _normalize_model(req.model)

        created: list[dict[str, Any]] = []
        deduplicated: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []

        for item in req.items:
            raw_src = item.source.strip()
            try:
                canonical_url, bvid, part = normalize_source(raw_src)
            except FetchError as exc:
                failed.append({"source": raw_src, "error": str(exc)})
                continue
            task, is_dup = store.create_or_get_active_task(
                source=raw_src,
                canonical_url=canonical_url,
                bvid=bvid,
                part=part or 1,
                cli=cli,
                model=model,
                prompt=prompt,
                reuse_transcript=req.reuse_transcript,
                enable_ocr=req.enable_ocr,
                title=(item.title or "").strip() or None,
                author=(item.author or "").strip() or None,
                duration_str=(item.duration_str or "").strip() or None,
            )
            if is_dup:
                deduplicated.append(task)
            else:
                created.append(task)

        if created:
            worker_pool.notify()

        return {
            "created": created,
            "deduplicated": deduplicated,
            "failed": failed,
        }

    def _attach_insight_summary(task: dict[str, Any], allow_disk_fallback: bool = False) -> dict[str, Any]:
        enriched = dict(task)
        task_dir_raw = task.get("task_dir")
        base_dir = Path(task_dir_raw) if task_dir_raw else None

        # Prefer persisted SQLite transcript_source; only touch disk when explicitly allowed
        explicit_src = (task.get("transcript_source") or "").strip()
        if explicit_src:
            src = explicit_src
        elif allow_disk_fallback and task.get("status") not in ACTIVE_STATUSES:
            src = infer_transcript_source(base_dir, explicit=None)
        else:
            src = ""

        if src:
            enriched["transcript_source"] = src
            enriched["transcript_source_label"] = TRANSCRIPT_SOURCE_LABELS.get(src, src)
        else:
            enriched["transcript_source_label"] = ""

        # insight_summary is already attached directly from SQLite columns by TaskStore._row_to_dict()
        if (
            allow_disk_fallback
            and not enriched.get("insight_summary")
            and base_dir
            and task.get("status") == "SUCCEEDED"
        ):
            ins_path = base_dir / "insight.json"
            if ins_path.is_file():
                try:
                    ins = json.loads(ins_path.read_text(encoding="utf-8"))
                    if isinstance(ins, dict):
                        motivations = ins.get("motivations") or []
                        top_m = (
                            motivations[0].get("type", "")
                            if motivations and isinstance(motivations[0], dict)
                            else ""
                        )
                        enriched["insight_summary"] = {
                            "value_score": ins.get("value_score"),
                            "content_style": ins.get("content_style") or "",
                            "watch_recommendation": ins.get("watch_recommendation") or "",
                            "top_motivation": top_m,
                        }
                except Exception:  # noqa: BLE001
                    pass
        return enriched

    @app.get("/api/tasks/facets", dependencies=[Depends(require_auth)])
    def get_task_facets(archived: bool = Query(default=False)) -> dict[str, Any]:
        _auto_sync_notes_if_changed()
        return store.get_facets(archived=archived)

    @app.get("/api/tasks", dependencies=[Depends(require_auth)])
    def list_tasks(
        q: str = Query(default="", description="按标题/UP主/BV号/分类/结论搜索"),
        status_filter: str = Query(default="", alias="status", description="状态过滤，支持 ACTIVE / ARCHIVED"),
        style: str = Query(default="", description="内容分类过滤"),
        author: str = Query(default="", description="UP主过滤"),
        min_score: Optional[int] = Query(default=None, ge=1, le=10, description="最低 AI 价值评分"),
        sort: str = Query(default="newest", description="排序方式：newest / score_desc / oldest"),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        _auto_sync_notes_if_changed()
        sort_norm = sort if sort in {"newest", "score_desc", "oldest"} else "newest"
        total, items = store.list_tasks(
            query=q,
            status=status_filter,
            style=style,
            author=author,
            min_score=min_score,
            sort=sort_norm,
            limit=limit,
            offset=offset,
        )
        return {"total": total, "items": [_attach_insight_summary(t) for t in items]}

    @app.get("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    def get_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        return task

    @app.get("/api/tasks/{task_id}/result", dependencies=[Depends(require_auth)])
    def get_task_result(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        summary_path_raw = task.get("summary_path")
        if not summary_path_raw:
            raise HTTPException(status_code=409, detail=f"任务尚未产出总结（当前状态: {task['status']}）")
        summary_path = _resolve_in_notes_dir(summary_path_raw)
        if not summary_path or not summary_path.is_file():
            raise HTTPException(status_code=404, detail="本地总结文件不存在或已被移动")

        raw_markdown = summary_path.read_text(encoding="utf-8", errors="replace")
        body_markdown = FRONTMATTER_RE.sub("", raw_markdown).strip()

        context_data: Optional[dict[str, Any]] = None
        insight_data: Optional[dict[str, Any]] = None
        ocr_notes_text: Optional[str] = None
        task_dir_raw = task.get("task_dir")
        base_dir = _resolve_in_notes_dir(task_dir_raw) if task_dir_raw else None
        if base_dir:
            ctx_path = base_dir / "context.json"
            if ctx_path.is_file():
                try:
                    context_data = json.loads(ctx_path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    context_data = None
            ins_path = base_dir / "insight.json"
            if ins_path.is_file():
                try:
                    insight_data = json.loads(ins_path.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    insight_data = None
            ocr_path = base_dir / "ocr_notes.txt"
            if ocr_path.is_file() and ocr_path.stat().st_size > 0:
                try:
                    ocr_notes_text = ocr_path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    ocr_notes_text = None

        enriched_task = _attach_insight_summary(task, allow_disk_fallback=True)
        return {
            "task": enriched_task,
            "filename": summary_path.name,
            "markdown": raw_markdown,
            "body_markdown": body_markdown,
            "context": context_data,
            "insight": insight_data,
            "ocr_notes": ocr_notes_text,
        }

    @app.get("/api/tasks/{task_id}/download", dependencies=[Depends(require_auth)])
    def download_task_result(task_id: str) -> FileResponse:
        task = store.get_task(task_id)
        if not task or not task.get("summary_path"):
            raise HTTPException(status_code=404, detail="总结文件不存在")
        path = _resolve_in_notes_dir(task["summary_path"])
        if not path or not path.is_file():
            raise HTTPException(status_code=404, detail="本地总结文件不存在")
        dl_name = f"{task.get('bvid') or task_id}_{path.name}"
        return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=dl_name)

    @app.get("/api/tasks/{task_id}/events", dependencies=[Depends(require_auth)])
    def get_task_events(
        task_id: str,
        tail: int = Query(default=60, ge=1, le=500),
    ) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        task_dir_raw = task.get("task_dir")
        if not task_dir_raw:
            return {"events": []}
        base_dir = _resolve_in_notes_dir(task_dir_raw)
        if not base_dir:
            return {"events": []}
        per_task_events = base_dir / f"events_{task_id}.jsonl"
        legacy_events = base_dir / "events.jsonl"

        if per_task_events.is_file():
            lines = per_task_events.read_text(encoding="utf-8", errors="replace").splitlines()
            events: list[dict[str, Any]] = []
            for line in lines[-tail:]:
                try:
                    events.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            return {"events": events}

        if not legacy_events.is_file():
            return {"events": []}

        # Legacy fallback: isolate events belonging to this task's execution window
        started_at = str(task.get("started_at") or "")
        finished_at = str(task.get("finished_at") or "")
        events = []
        for line in legacy_events.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            ev_tid = ev.get("task_id")
            if ev_tid and ev_tid != task_id:
                continue
            ts = str(ev.get("ts") or "")
            if started_at and ts and ts < started_at:
                continue
            if finished_at and ts and ts > finished_at:
                continue
            events.append(ev)
        return {"events": events[-tail:]}

    @app.post(
        "/api/tasks/{task_id}/rerun",
        status_code=status.HTTP_202_ACCEPTED,
        dependencies=[Depends(require_auth)],
    )
    def rerun_task(task_id: str, req: RerunTaskRequest) -> JSONResponse:
        old = store.get_task(task_id)
        if not old:
            raise HTTPException(status_code=404, detail="原任务不存在")
        cli = (req.cli or old["cli"] or settings.default_cli).strip()
        if cli not in SUPPORTED_CLIS:
            raise HTTPException(status_code=400, detail=f"不支持的 cli: {cli}")
        prompt = (req.prompt or old["prompt"] or settings.default_prompt).strip()
        builtin_prompts = list_builtin_prompts(settings.prompts_dir)
        if prompt not in builtin_prompts:
            raise HTTPException(status_code=400, detail=f"未找到内置模板: {prompt}")

        resolved_model = _normalize_model(req.model) if req.model is not None else _normalize_model(old.get("model"))
        new_task = store.create_task(
            source=old["canonical_url"] or old["source"],
            canonical_url=old["canonical_url"] or old["source"],
            bvid=old.get("bvid"),
            part=int(old.get("part") or 1),
            cli=cli,
            model=resolved_model,
            prompt=prompt,
            reuse_transcript=req.reuse_transcript,
            enable_ocr=req.enable_ocr,
            task_dir=None,
            title=old.get("title"),
            author=old.get("author"),
            duration_str=old.get("duration_str"),
        )
        worker_pool.notify()
        return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"task": new_task})

    @app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(require_auth)])
    def cancel_task(task_id: str) -> dict[str, Any]:
        task = worker_pool.cancel_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        return {"task": task}

    @app.post("/api/tasks/{task_id}/archive", dependencies=[Depends(require_auth)])
    def archive_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] in ACTIVE_STATUSES:
            raise HTTPException(status_code=409, detail="进行中的任务无法归档，请先中止")
        updated = store.update_task(task_id, archived=True)
        logger.info("task=%s archived bvid=%s", task_id, task.get("bvid") or "-")
        return {"task": updated}

    @app.post("/api/tasks/{task_id}/unarchive", dependencies=[Depends(require_auth)])
    def unarchive_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        updated = store.update_task(task_id, archived=False)
        logger.info("task=%s unarchived bvid=%s", task_id, task.get("bvid") or "-")
        return {"task": updated}

    @app.delete("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    def delete_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] in ACTIVE_STATUSES:
            raise HTTPException(status_code=409, detail="进行中的任务无法删除，请先中止")

        notes_root = settings.notes_dir.resolve()
        removed_dir = False
        removed_file = False
        task_dir_raw = task.get("task_dir")
        summary_path_raw = task.get("summary_path")

        store.delete_task(task_id)

        if task_dir_raw:
            try:
                target_dir = Path(task_dir_raw).resolve()
                if target_dir.parent == notes_root and target_dir.is_dir():
                    siblings = store.count_tasks_in_dir(task_dir_raw, task_id)
                    if siblings == 0:
                        shutil.rmtree(target_dir)
                        removed_dir = True
                    elif summary_path_raw:
                        sp = Path(summary_path_raw).resolve()
                        if (
                            sp.parent == target_dir
                            and sp.is_file()
                            and store.count_tasks_with_summary_path(summary_path_raw, task_id) == 0
                        ):
                            sp.unlink()
                            removed_file = True
            except OSError as exc:
                logger.warning("task=%s failed to remove local files: %s", task_id, exc)

        logger.info(
            "task=%s deleted permanently bvid=%s removed_dir=%s removed_file=%s",
            task_id,
            task.get("bvid") or "-",
            removed_dir,
            removed_file,
        )
        return {
            "deleted": True,
            "task_id": task_id,
            "removed_dir": removed_dir,
            "removed_file": removed_file,
        }

    @app.post("/api/sync-notes", dependencies=[Depends(require_auth)])
    def sync_notes() -> dict[str, Any]:
        imported = store.import_existing_notes(settings.notes_dir)
        return {"imported": imported}

    # ---------- Bilibili Headless QR Auth ----------
    @app.get("/api/auth/bilibili/status", dependencies=[Depends(require_auth)])
    def bilibili_auth_status() -> dict[str, Any]:
        if not settings.cookies_file:
            try:
                res = ensure_fresh_bilibili_cookies(settings.credentials_dir)
                if res.get("refreshed"):
                    logger.info("bilibili cookies refreshed on demand during status check")
            except Exception as exc:  # noqa: BLE001
                logger.warning("on-demand bilibili cookie check skipped: %s", exc)
        return get_bilibili_auth_status(
            credentials_dir=settings.credentials_dir,
            explicit_cookies_file=settings.cookies_file,
        )

    @app.post("/api/auth/bilibili/qr", dependencies=[Depends(require_auth)])
    def bilibili_auth_qr() -> dict[str, Any]:
        try:
            qr = generate_qr_login()
            start_qr_background_watcher(
                qrcode_key=qr["qrcode_key"],
                credentials_dir=settings.credentials_dir,
            )
            return qr
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"生成 B 站登录二维码失败: {exc}") from exc

    @app.get("/api/auth/bilibili/qr/poll", dependencies=[Depends(require_auth)])
    def bilibili_auth_qr_poll(qrcode_key: str = Query(..., min_length=4)) -> dict[str, Any]:
        try:
            return get_cached_qr_poll(qrcode_key=qrcode_key, credentials_dir=settings.credentials_dir)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"轮询扫码状态失败: {exc}") from exc

    @app.post("/api/auth/bilibili/refresh", dependencies=[Depends(require_auth)])
    def bilibili_auth_refresh(force: bool = Query(default=False)) -> dict[str, Any]:
        try:
            res = refresh_bilibili_cookies_if_needed(
                credentials_dir=settings.credentials_dir,
                force=force,
            )
            logger.info(
                "bilibili manual cookie check: checked=%s refreshed=%s reason=%s",
                res.get("checked"),
                res.get("refreshed"),
                res.get("reason"),
            )
            return res
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"检查或刷新 B 站凭证失败: {exc}") from exc

    @app.delete("/api/auth/bilibili", dependencies=[Depends(require_auth)])
    def bilibili_auth_logout() -> dict[str, Any]:
        removed = clear_bilibili_auth(settings.credentials_dir)
        invalidate_watch_later_cache()
        logger.info("bilibili managed credentials cleared removed=%s", removed)
        return {"cleared": removed}

    return app


_LAZY_APP: Optional[FastAPI] = None


def __getattr__(name: str) -> Any:
    global _LAZY_APP
    if name == "app":
        if _LAZY_APP is None:
            _LAZY_APP = create_app()
        return _LAZY_APP
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def run() -> None:
    import uvicorn

    settings = load_settings()
    app_instance = create_app(settings)
    uvicorn.run(
        app_instance,
        host=settings.host,
        port=settings.port,
        log_config=build_logging_config(),
    )


if __name__ == "__main__":
    run()
