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
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from core import __version__
from core.media_cache import MediaCleanupScheduler, cleanup_expired_media
from core.net import install_ipv4_preference
from core.paseo_client import (
    QNA_CTX_END,
    QNA_CTX_START,
    PaseoError,
    get_paseo_chat_messages,
    inspect_paseo_agent,
    load_paseo_profile,
    send_paseo_message,
    start_paseo_agent,
    stop_paseo_agent,
)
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
    has_warm_watch_later_cache,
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


class TaskChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000, description="追问内容")
    quote: Optional[str] = Field(default=None, max_length=2000, description="可选划词引用片段")


class UpdateReadStateRequest(BaseModel):
    is_read: Optional[bool] = Field(default=None, description="显式设置已读或未读")
    read_progress: Optional[float] = Field(default=None, ge=0.0, le=100.0, description="阅读滚动百分比 0-100")


class BatchActionRequest(BaseModel):
    task_ids: list[str] = Field(..., min_length=1, max_length=200)
    action: str = Field(..., description="mark_read / mark_unread / archive / unarchive / delete")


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
    app.add_middleware(GZipMiddleware, minimum_size=1024)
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

    def _get_paseo_profile_summary() -> dict[str, Any]:
        try:
            p = load_paseo_profile(settings.paseo_profile, settings.paseo_home)
            return {
                "name": p["name"],
                "provider": p["provider"],
                "model": p.get("model"),
                "thinking": p.get("thinkingOptionId"),
                "mode": p.get("modeId"),
                "available": True,
            }
        except PaseoError as exc:
            return {
                "name": settings.paseo_profile,
                "provider": None,
                "model": None,
                "thinking": None,
                "mode": None,
                "available": False,
                "error": str(exc),
            }

    @app.get("/api/config", dependencies=[Depends(require_auth)])
    def get_config() -> dict[str, Any]:
        return {
            "prompts": list_builtin_prompts(settings.prompts_dir),
            "clis": list(SUPPORTED_CLIS),
            "default_cli": "paseo",
            "default_prompt": settings.default_prompt,
            "paseo_profile": _get_paseo_profile_summary(),
            "paseo_workspace": settings.paseo_workspace_title,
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
        cli = "paseo"
        _normalize_model(req.model)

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

        task, deduplicated = store.create_or_get_active_task(
            source=req.source.strip(),
            canonical_url=canonical_url,
            bvid=bvid,
            part=part or 1,
            cli=cli,
            model=None,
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
        eff_cookies = settings.effective_cookies_file
        if not settings.cookies_file and (refresh or not has_warm_watch_later_cache(eff_cookies)):
            try:
                ensure_fresh_bilibili_cookies(settings.credentials_dir)
                eff_cookies = settings.effective_cookies_file
            except Exception as exc:  # noqa: BLE001
                logger.warning("watch-later cookie check skipped: %s", exc)
        try:
            items = fetch_watch_later_items(
                cookies_file=eff_cookies,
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
            return {
                "logged_in": False,
                "count": 0,
                "summarized_count": 0,
                "bvids": [],
                "bvid_to_aid": {},
                "preview": [],
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("watch-later ids fetch failed: %s", exc)
            return {
                "logged_in": True,
                "count": 0,
                "summarized_count": 0,
                "bvids": [],
                "bvid_to_aid": {},
                "preview": [],
                "error": str(exc),
            }

        bvids = [str(it["bvid"]) for it in items if it.get("bvid")]
        bvid_to_aid = {
            str(it["bvid"]): int(it["aid"])
            for it in items
            if it.get("bvid") and it.get("aid")
        }
        pairs = [(b, 1) for b in bvids]
        status_map = store.get_existing_status_map(pairs)
        active_set = set(ACTIVE_STATUSES)
        summarized_count = 0
        preview: list[dict[str, Any]] = []
        for it in items:
            bvid = str(it.get("bvid") or "")
            ex = status_map.get((bvid, 1)) if bvid else None
            st = ex.get("status") if ex else None
            if st == "SUCCEEDED":
                summarized_count += 1
            if len(preview) < 4 and st != "SUCCEEDED" and st not in active_set:
                preview.append(
                    {
                        "bvid": bvid,
                        "index": it.get("index"),
                        "title": it.get("title") or bvid,
                        "author": it.get("author") or "",
                        "duration_str": it.get("duration_str") or "",
                        "cover": it.get("cover") or "",
                    }
                )
        return {
            "logged_in": True,
            "count": len(bvids),
            "summarized_count": summarized_count,
            "bvids": bvids,
            "bvid_to_aid": bvid_to_aid,
            "preview": preview,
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
        cli = "paseo"
        _normalize_model(req.model)
        prompt = (req.prompt or settings.default_prompt).strip()
        builtin_prompts = list_builtin_prompts(settings.prompts_dir)
        if prompt not in builtin_prompts:
            raise HTTPException(
                status_code=400, detail=f"未找到内置模板: {prompt}，可选: {', '.join(builtin_prompts)}"
            )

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
                model=None,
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
        status_filter: str = Query(default="", alias="status", description="状态过滤，支持 ACTIVE / FAILED / ARCHIVED"),
        style: str = Query(default="", description="内容分类过滤"),
        author: str = Query(default="", description="UP主过滤"),
        min_score: Optional[int] = Query(default=None, ge=1, le=10, description="最低 AI 价值评分"),
        read_state: str = Query(default="", description="阅读状态过滤：unread / read"),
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
            read_state=read_state,
            sort=sort_norm,
            limit=limit,
            offset=offset,
        )
        return {"total": total, "items": [_attach_insight_summary(t) for t in items]}

    @app.post("/api/tasks/mark-all-read", dependencies=[Depends(require_auth)])
    def mark_all_tasks_read() -> dict[str, Any]:
        updated = store.mark_all_read()
        logger.info("mark-all-read updated=%d", updated)
        return {"updated": updated}

    @app.post("/api/tasks/batch-action", dependencies=[Depends(require_auth)])
    def batch_task_action(req: BatchActionRequest) -> dict[str, Any]:
        action = req.action.strip().lower()
        if action not in {"mark_read", "mark_unread", "archive", "unarchive", "delete"}:
            raise HTTPException(status_code=400, detail=f"不支持的批量操作: {req.action}")

        seen: set[str] = set()
        updated_ids: list[str] = []
        skipped_ids: list[str] = []

        for raw_id in req.task_ids:
            tid = str(raw_id or "").strip()
            if not tid or tid in seen:
                continue
            seen.add(tid)
            task = store.get_task(tid)
            if not task:
                skipped_ids.append(tid)
                continue
            is_active = task["status"] in ACTIVE_STATUSES
            if action == "mark_read":
                if task["status"] != "SUCCEEDED":
                    skipped_ids.append(tid)
                    continue
                store.update_read_state(tid, is_read=True)
                updated_ids.append(tid)
            elif action == "mark_unread":
                if task["status"] != "SUCCEEDED":
                    skipped_ids.append(tid)
                    continue
                store.update_read_state(tid, is_read=False)
                updated_ids.append(tid)
            elif action == "archive":
                if is_active:
                    skipped_ids.append(tid)
                    continue
                store.update_task(tid, archived=True)
                updated_ids.append(tid)
            elif action == "unarchive":
                store.update_task(tid, archived=False)
                updated_ids.append(tid)
            elif action == "delete":
                if is_active:
                    skipped_ids.append(tid)
                    continue
                _delete_task_and_files(task)
                updated_ids.append(tid)

        logger.info(
            "batch-action action=%s updated=%d skipped=%d",
            action,
            len(updated_ids),
            len(skipped_ids),
        )
        return {
            "action": action,
            "updated_count": len(updated_ids),
            "skipped_count": len(skipped_ids),
            "updated_ids": updated_ids,
            "skipped_ids": skipped_ids,
        }

    @app.get("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    def get_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        return _attach_insight_summary(task)

    @app.post("/api/tasks/{task_id}/read", dependencies=[Depends(require_auth)])
    def update_task_read_state(task_id: str, req: UpdateReadStateRequest) -> dict[str, Any]:
        if req.is_read is None and req.read_progress is None:
            raise HTTPException(status_code=400, detail="请提供 is_read 或 read_progress")
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        updated = store.update_read_state(
            task_id,
            is_read=req.is_read,
            read_progress=req.read_progress,
        )
        assert updated is not None
        return {"task": _attach_insight_summary(updated)}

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
        _normalize_model(req.model)
        prompt = (req.prompt or old["prompt"] or settings.default_prompt).strip()
        builtin_prompts = list_builtin_prompts(settings.prompts_dir)
        if prompt not in builtin_prompts:
            raise HTTPException(status_code=400, detail=f"未找到内置模板: {prompt}")

        new_task = store.create_task(
            source=old["canonical_url"] or old["source"],
            canonical_url=old["canonical_url"] or old["source"],
            bvid=old.get("bvid"),
            part=int(old.get("part") or 1),
            cli="paseo",
            model=None,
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

    # ---------- Per-Task Persistent Paseo Follow-up Chat ----------
    def _build_legacy_qna_bootstrap(task: dict[str, Any], formatted_question: str) -> str:
        task_dir_raw = task.get("task_dir")
        base_dir = _resolve_in_notes_dir(task_dir_raw) if task_dir_raw else None
        files_list: list[str] = []
        if base_dir and base_dir.is_dir():
            summary_raw = task.get("summary_path")
            summary_p = _resolve_in_notes_dir(summary_raw) if summary_raw else None
            if summary_p and summary_p.is_file():
                files_list.append(f"研报正文：{summary_p}")
            for fname, label in (
                ("transcript.txt", "完整逐字稿"),
                ("context.json", "UP 主背景与评论区原声"),
                ("ocr_notes.txt", "画面 OCR 增量文字"),
                ("metadata.json", "视频元数据"),
            ):
                p = base_dir / fname
                if p.is_file() and p.stat().st_size > 0:
                    files_list.append(f"{label}：{p}")
        files_block = "\n".join(f"- {line}" for line in files_list) or "- （暂无本地文件）"
        title = str(task.get("title") or task.get("bvid") or task.get("task_id") or "")
        author = str(task.get("author") or "")
        return (
            f"{QNA_CTX_START}\n"
            f"你正在担任 Media Insight 深度研报的随身解读助手。用户正在阅读视频「{title}」"
            f"{f'（UP主：{author}）' if author else ''}的研报，并准备针对内容进行多轮追问。\n"
            f"请按需阅读以下本地原始素材来准确、有据地回答问题（必要时直接核对逐字稿和原评论，不要编造；"
            f"除非用户明确要求，不要修改本地文件，也不要调用无关技能）：\n"
            f"{files_block}\n"
            f"{QNA_CTX_END}\n\n"
            f"{formatted_question}"
        )

    @app.get("/api/tasks/{task_id}/chat", dependencies=[Depends(require_auth)])
    def get_task_chat(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        profile_summary = _get_paseo_profile_summary()
        agent_id = (task.get("paseo_agent_id") or "").strip()
        if not agent_id:
            return {
                "task_id": task_id,
                "agent_id": None,
                "status": "none",
                "messages": [],
                "profile": profile_summary,
            }
        try:
            info = inspect_paseo_agent(agent_id, paseo_home=settings.paseo_home)
            messages = get_paseo_chat_messages(agent_id, paseo_home=settings.paseo_home)
            st = "archived" if info.get("archived") else info.get("status", "idle")
            return {
                "task_id": task_id,
                "agent_id": agent_id,
                "status": st,
                "provider": info.get("provider") or "",
                "model": info.get("model") or "",
                "thinking": info.get("thinking") or "",
                "messages": messages,
                "profile": profile_summary,
            }
        except PaseoError as exc:
            return {
                "task_id": task_id,
                "agent_id": agent_id,
                "status": "unavailable",
                "error": str(exc),
                "messages": [],
                "profile": profile_summary,
            }

    @app.post("/api/tasks/{task_id}/chat", dependencies=[Depends(require_auth)])
    def send_task_chat(task_id: str, req: TaskChatRequest) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] in ACTIVE_STATUSES:
            raise HTTPException(status_code=409, detail="该视频仍在总结中，请等待总结完成后再追问")

        user_msg = req.message.strip()
        if not user_msg:
            raise HTTPException(status_code=400, detail="追问内容不能为空")
        quote_raw = (req.quote or "").strip()
        if quote_raw:
            quoted_lines = "\n".join(f"> {line}" for line in quote_raw.splitlines())
            formatted = f"> 引用研报片段：\n{quoted_lines}\n\n{user_msg}"
        else:
            formatted = user_msg

        existing_agent_id = (task.get("paseo_agent_id") or "").strip()
        can_reuse = False
        if existing_agent_id:
            try:
                info = inspect_paseo_agent(existing_agent_id, paseo_home=settings.paseo_home)
                can_reuse = not info.get("archived")
            except PaseoError:
                can_reuse = False

        try:
            if can_reuse:
                send_paseo_message(
                    existing_agent_id,
                    formatted,
                    wait=False,
                    behavior="queue",
                    paseo_home=settings.paseo_home,
                )
                return {
                    "task_id": task_id,
                    "agent_id": existing_agent_id,
                    "status": "running",
                    "created": False,
                }

            bootstrap = _build_legacy_qna_bootstrap(task, formatted)
            agent_title = str(task.get("title") or task.get("bvid") or task_id).strip()
            new_agent_id, profile = start_paseo_agent(
                prompt=bootstrap,
                title=agent_title[:96],
                notes_dir=settings.notes_dir,
                profile_name=settings.paseo_profile,
                workspace_title=settings.paseo_workspace_title,
                labels={"source": "media-insight", "media_insight_task": task_id},
                paseo_home=settings.paseo_home,
            )
            store.update_task(task_id, paseo_agent_id=new_agent_id)
            return {
                "task_id": task_id,
                "agent_id": new_agent_id,
                "status": "running",
                "created": True,
                "profile": profile["name"],
            }
        except PaseoError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/tasks/{task_id}/chat/stop", dependencies=[Depends(require_auth)])
    def stop_task_chat(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        agent_id = (task.get("paseo_agent_id") or "").strip()
        if not agent_id:
            return {"stopped": False, "agent_id": None}
        stopped = stop_paseo_agent(agent_id, paseo_home=settings.paseo_home)
        return {"stopped": stopped, "agent_id": agent_id}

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

    def _delete_task_and_files(task: dict[str, Any]) -> tuple[bool, bool]:
        task_id = str(task["task_id"])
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
        return removed_dir, removed_file

    @app.delete("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
    def delete_task(task_id: str) -> dict[str, Any]:
        task = store.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="任务不存在")
        if task["status"] in ACTIVE_STATUSES:
            raise HTTPException(status_code=409, detail="进行中的任务无法删除，请先中止")

        removed_dir, removed_file = _delete_task_and_files(task)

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
