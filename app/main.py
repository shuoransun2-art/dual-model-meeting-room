"""Starlette + Uvicorn local loopback web server for GPT × Gemini Meeting Room."""
from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.adapters.gemini_adapter import GeminiAdapter
from app.adapters.gpt_adapter import GPTAdapter
from app.attachments import AttachmentManager
from app.config import (
    DATA_DIR,
    DEFAULT_HOST,
    DEFAULT_PORT,
    detect_binaries,
    ensure_data_dirs,
    load_or_create_session_token,
    write_server_info,
)
from app.events import EventBus
from app.models_catalog import ModelCatalogManager
from app.orchestrator import MeetingOrchestrator
from app.storage import MeetingStore, now_iso

STATIC_DIR = Path(__file__).resolve().parent / "static"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _is_valid_loopback_origin(url_val: Optional[str]) -> bool:
    if not url_val:
        return True
    try:
        parsed = urlparse(url_val)
        return parsed.scheme in ("http", "https") and (parsed.hostname in _LOOPBACK_HOSTS)
    except Exception:
        return False


class LoopbackSecurityMiddleware(BaseHTTPMiddleware):
    """Restrict access to loopback Host/Origin and require X-Room-Token on mutating APIs."""

    def __init__(self, app, session_token: str):
        super().__init__(app)
        self.session_token = session_token

    async def dispatch(self, request: Request, call_next):
        host_header = (request.headers.get("host") or "").split(":")[0].strip().lower()
        if host_header and host_header not in _LOOPBACK_HOSTS and host_header != "testserver":
            return JSONResponse({"error": "仅允许本机回环地址访问"}, status_code=403)

        origin = request.headers.get("origin")
        if origin and not _is_valid_loopback_origin(origin):
            return JSONResponse({"error": "非法跨源请求"}, status_code=403)

        referer = request.headers.get("referer")
        if referer and not _is_valid_loopback_origin(referer):
            return JSONResponse({"error": "非法来源引用"}, status_code=403)

        path = request.url.path
        if path.startswith("/api/") and path != "/api/health":
            token = request.headers.get("x-room-token") or request.query_params.get("token")
            if request.method in ("POST", "PUT", "PATCH", "DELETE") or path.startswith("/api/events") or "/raw" in path:
                if token != self.session_token:
                    return JSONResponse({"error": "会话校验失败，请刷新页面后重试"}, status_code=403)

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response


class RoomContext:
    """Dependency container so tests can inject custom adapters/data_dir cleanly."""

    def __init__(
        self,
        data_dir: Optional[Path] = None,
        gpt_adapter: Optional[GPTAdapter] = None,
        gemini_adapter: Optional[GeminiAdapter] = None,
        auto_refresh_catalog: bool = True,
        enable_prewarm: bool = True,
    ):
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.session_token = load_or_create_session_token(self.data_dir)
        self.binaries = detect_binaries()
        self.event_bus = EventBus()
        self.store = MeetingStore(self.data_dir)
        self.recovered_meetings = self.store.recover_inflight_after_restart()

        self.gpt_adapter = gpt_adapter or GPTAdapter(self.binaries.codex, enable_warm_standby=enable_prewarm)
        self.gemini_adapter = gemini_adapter or GeminiAdapter(self.binaries.agy)

        self.catalog = ModelCatalogManager(
            cache_dir=self.data_dir / "cache",
            event_bus=self.event_bus,
            gpt_binary=getattr(self.gpt_adapter, "binary", self.binaries.codex),
            gemini_binary=getattr(self.gemini_adapter, "binary", self.binaries.agy),
            gpt_discover_fn=self.gpt_adapter.discover_models,
            gemini_discover_fn=self.gemini_adapter.discover_models,
        )
        self.attachments = AttachmentManager(
            store_dir=self.data_dir / "attachments_store",
            event_bus=self.event_bus,
        )
        self.orchestrator = MeetingOrchestrator(
            store=self.store,
            event_bus=self.event_bus,
            catalog=self.catalog,
            attachments=self.attachments,
            isolated_turns_dir=self.data_dir / "isolated_turns",
            gpt_runner=self.gpt_adapter.stream_turn,
            gemini_runner=self.gemini_adapter.stream_turn,
        )
        self.auto_refresh_catalog = auto_refresh_catalog
        self.enable_prewarm = enable_prewarm


def create_app(ctx: Optional[RoomContext] = None) -> Starlette:
    if ctx is None:
        ensure_data_dirs()
        ctx = RoomContext()

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        if ctx.auto_refresh_catalog:
            ctx.catalog.refresh_async()
        if ctx.enable_prewarm and hasattr(ctx.gpt_adapter, "prewarm_async"):
            ctx.gpt_adapter.prewarm_async()
        try:
            yield
        finally:
            if hasattr(ctx.gpt_adapter, "shutdown"):
                ctx.gpt_adapter.shutdown()

    async def index_page(request: Request) -> Response:
        html_path = STATIC_DIR / "index.html"
        html = html_path.read_text(encoding="utf-8")
        html = html.replace("__ROOM_SESSION_TOKEN__", ctx.session_token)
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": (
                    "default-src 'self'; "
                    "img-src 'self' data: blob:; "
                    "style-src 'self' 'unsafe-inline'; "
                    "script-src 'self' 'unsafe-inline'; "
                    "connect-src 'self';"
                ),
            },
        )

    async def api_health(request: Request) -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "service": "dual-model-meeting-room",
            "pid": os.getpid(),
            "time": now_iso(),
            "recovered_meetings": ctx.recovered_meetings,
        })

    async def api_bootstrap(request: Request) -> JSONResponse:
        meetings = ctx.store.list_meetings()
        catalog = ctx.catalog.get_catalog()
        return JSONResponse({
            "catalog": catalog,
            "meetings": meetings,
            "recovered_meetings": ctx.recovered_meetings,
            "event_seq": ctx.event_bus.current_seq(),
        })

    async def api_get_catalog(request: Request) -> JSONResponse:
        return JSONResponse({"catalog": ctx.catalog.get_catalog()})

    async def api_refresh_catalog(request: Request) -> JSONResponse:
        body: Dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            pass
        provider = body.get("provider")
        sync = bool(body.get("sync", False))
        providers = [provider] if provider in ("gpt", "gemini") else ["gpt", "gemini"]
        if sync:
            for p in providers:
                await asyncio.to_thread(ctx.catalog.refresh_provider, p)
        else:
            ctx.catalog.refresh_async(providers)
        return JSONResponse({"catalog": ctx.catalog.get_catalog()})

    async def api_list_meetings(request: Request) -> JSONResponse:
        return JSONResponse({"meetings": ctx.store.list_meetings()})

    async def api_create_meeting(request: Request) -> JSONResponse:
        body: Dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            pass
        selected_models = body.get("selected_models")
        if not selected_models:
            selected_models = {
                "gpt": ctx.catalog.default_selection("gpt"),
                "gemini": ctx.catalog.default_selection("gemini"),
            }
        meeting = ctx.store.create_meeting(
            title=body.get("title"),
            selected_models=selected_models,
            mode=body.get("mode", "discuss"),
        )
        return JSONResponse({"meeting": meeting}, status_code=201)

    async def api_get_meeting(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        meeting = ctx.store.get_meeting(mid)
        if not meeting:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        # Ensure defaults filled if models were previously empty and catalog has since loaded
        sel = meeting.get("selected_models") or {}
        changed = False
        for p in ("gpt", "gemini"):
            if not (sel.get(p) or {}).get("model_id"):
                d = ctx.catalog.default_selection(p)
                if d.get("model_id"):
                    sel[p] = d
                    changed = True
        if changed:
            meeting["selected_models"] = sel
            ctx.store.save_meeting(meeting)
        active = ctx.orchestrator.get_active_status(mid)
        return JSONResponse({
            "meeting": meeting,
            "active": active,
            "preview": ctx.orchestrator.preview_dispatch(meeting),
        })

    async def api_update_meeting(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        body = await request.json()

        def _mut(m: Dict[str, Any]) -> None:
            if "title" in body and isinstance(body["title"], str):
                t = body["title"].strip()
                if t:
                    m["title"] = t[:80]
                    m["title_auto"] = False
            if "mode" in body and body["mode"] in ("discuss", "quick", "only_gpt", "only_gemini"):
                m["mode"] = body["mode"]
            if "selected_models" in body and isinstance(body["selected_models"], dict):
                sm = m.setdefault("selected_models", {})
                for p in ("gpt", "gemini"):
                    if p in body["selected_models"] and isinstance(body["selected_models"][p], dict):
                        patch = body["selected_models"][p]
                        cur = sm.get(p) or {}
                        cur.update({
                            k: patch[k]
                            for k in ("model_id", "display_name", "reasoning_effort")
                            if k in patch
                        })
                        sm[p] = cur

        try:
            updated = ctx.store.mutate_meeting(mid, _mut)
        except FileNotFoundError:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        return JSONResponse({
            "meeting": updated,
            "preview": ctx.orchestrator.preview_dispatch(updated),
        })

    async def api_delete_meeting(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        ctx.orchestrator.stop_meeting_active(mid)
        ok = ctx.store.delete_meeting(mid)
        if not ok:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        return JSONResponse({"deleted": True})

    async def api_preview_dispatch(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        meeting = ctx.store.get_meeting(mid)
        if not meeting:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        mode = request.query_params.get("mode")
        query = request.query_params.get("q", "")
        return JSONResponse({"preview": ctx.orchestrator.preview_dispatch(meeting, mode=mode, query=query)})

    async def api_send_message(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        if not ctx.store.get_meeting(mid):
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        body = await request.json()
        content = str(body.get("content") or "")
        mode = body.get("mode")
        quoted_ids = body.get("quoted_message_ids") or []
        strategy = body.get("interjection_strategy") or "soft_interject"
        if strategy not in ("soft_interject", "interrupt_and_reask"):
            strategy = "soft_interject"
        try:
            res = ctx.orchestrator.submit_user_message(
                meeting_id=mid,
                content=content,
                mode=mode,
                quoted_message_ids=quoted_ids,
                interjection_strategy=strategy,
            )
            return JSONResponse(res, status_code=202)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_stop(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        body: Dict[str, Any] = {}
        try:
            body = await request.json()
        except Exception:
            pass
        res = ctx.orchestrator.stop_meeting_active(mid, message_id=body.get("message_id"))
        return JSONResponse(res)

    async def api_pause_discussion(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        try:
            res = ctx.orchestrator.pause_discussion(mid)
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)

    async def api_resume_discussion(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        try:
            res = ctx.orchestrator.resume_discussion(mid)
            return JSONResponse(res, status_code=202)
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_retry_message(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        msg_id = request.path_params["message_id"]
        try:
            res = ctx.orchestrator.retry_message(mid, msg_id)
            return JSONResponse(res, status_code=202)
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_ask_peer(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        msg_id = request.path_params["message_id"]
        try:
            res = ctx.orchestrator.ask_peer_response(mid, msg_id)
            return JSONResponse(res, status_code=202)
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_manual_review(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        round_id = request.path_params["round_id"]
        try:
            res = ctx.orchestrator.trigger_manual_review(mid, round_id)
            return JSONResponse(res, status_code=202)
        except (FileNotFoundError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def api_get_receipt(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        rid = request.path_params["receipt_id"]
        doc = ctx.store.load_receipt(mid, rid)
        if not doc:
            return JSONResponse({"error": "未找到该调用回执"}, status_code=404)
        return JSONResponse({"receipt": doc})

    # ------------------ Attachment Endpoints ------------------

    async def api_upload_attachment(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        if not ctx.store.get_meeting(mid):
            return JSONResponse({"error": "会议不存在"}, status_code=404)

        ctype = (request.headers.get("content-type") or "").lower()
        # Support raw binary streaming upload via X-Filename header (ideal for >=100 MiB files without RAM buffering!)
        if "multipart/form-data" not in ctype:
            raw_fname = request.headers.get("x-filename") or request.query_params.get("filename") or "upload.bin"
            from urllib.parse import unquote
            fname = unquote(raw_fname)

            # Stream chunks directly to temp file in background thread via queue
            import queue as _q
            chunk_q: _q.Queue = _q.Queue(maxsize=32)

            async def _pump():
                try:
                    async for ch in request.stream():
                        if ch:
                            await asyncio.to_thread(chunk_q.put, ch)
                finally:
                    await asyncio.to_thread(chunk_q.put, None)

            def _iter_chunks():
                while True:
                    item = chunk_q.get()
                    if item is None:
                        break
                    yield item

            def _on_att_done(updated_att: Dict[str, Any]) -> None:
                def _upd(m: Dict[str, Any]) -> None:
                    for i, a in enumerate(m.get("attachments") or []):
                        if a["id"] == updated_att["id"]:
                            m["attachments"][i] = updated_att
                            break
                try:
                    ctx.store.mutate_meeting(mid, _upd)
                except Exception:
                    pass

            pump_task = asyncio.create_task(_pump())
            rec = await asyncio.to_thread(
                ctx.attachments.ingest_stream,
                mid,
                fname,
                _iter_chunks(),
                ctype or None,
                _on_att_done,
            )
            await pump_task
        else:
            form = await request.form()
            up = form.get("file")
            if up is None or not hasattr(up, "file"):
                return JSONResponse({"error": "缺少上传文件"}, status_code=400)
            fname = getattr(up, "filename", "upload.bin") or "upload.bin"
            mime = getattr(up, "content_type", None)

            def _iter_spooled():
                while True:
                    data = up.file.read(65536)
                    if not data:
                        break
                    yield data

            def _on_att_done(updated_att: Dict[str, Any]) -> None:
                def _upd(m: Dict[str, Any]) -> None:
                    for i, a in enumerate(m.get("attachments") or []):
                        if a["id"] == updated_att["id"]:
                            m["attachments"][i] = updated_att
                            break
                try:
                    ctx.store.mutate_meeting(mid, _upd)
                except Exception:
                    pass

            rec = await asyncio.to_thread(
                ctx.attachments.ingest_stream,
                mid,
                fname,
                _iter_spooled(),
                mime,
                _on_att_done,
            )
            await up.close()

        def _attach(m: Dict[str, Any]) -> None:
            atts = m.setdefault("attachments", [])
            # Avoid duplicate insertion if on_ready_cb already ran
            if not any(a["id"] == rec["id"] for a in atts):
                atts.append(rec)
            m["material_version"] = int(m.get("material_version") or 0) + 1

        ctx.store.mutate_meeting(mid, _attach)
        ctx.event_bus.publish(mid, "attachment_added", {"meeting_id": mid, "attachment": rec})
        return JSONResponse({"attachment": rec}, status_code=201)

    async def api_update_attachment(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        att_id = request.path_params["attachment_id"]
        body = await request.json()
        found_att: Optional[Dict[str, Any]] = None

        def _mut(m: Dict[str, Any]) -> None:
            nonlocal found_att
            for a in m.get("attachments") or []:
                if a["id"] == att_id:
                    if "range_override" in body:
                        a["range_override"] = (str(body["range_override"]) if body["range_override"] is not None else "").strip() or None
                    if "pdf_render_pages" in body and isinstance(body["pdf_render_pages"], list):
                        a["pdf_render_pages"] = [int(x) for x in body["pdf_render_pages"] if str(x).isdigit()][:8]
                    m["material_version"] = int(m.get("material_version") or 0) + 1
                    found_att = a
                    break

        try:
            ctx.store.mutate_meeting(mid, _mut)
        except FileNotFoundError:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        if not found_att:
            return JSONResponse({"error": "附件不存在"}, status_code=404)
        return JSONResponse({"attachment": found_att})

    async def api_cancel_attachment(request: Request) -> JSONResponse:
        att_id = request.path_params["attachment_id"]
        cancelled = ctx.attachments.cancel_parse(att_id)
        return JSONResponse({"cancelled": cancelled})

    async def api_delete_attachment(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        att_id = request.path_params["attachment_id"]
        ctx.attachments.cancel_parse(att_id)

        def _mut(m: Dict[str, Any]) -> None:
            before = len(m.get("attachments") or [])
            m["attachments"] = [a for a in (m.get("attachments") or []) if a["id"] != att_id]
            if len(m["attachments"]) != before:
                m["material_version"] = int(m.get("material_version") or 0) + 1

        try:
            ctx.store.mutate_meeting(mid, _mut)
        except FileNotFoundError:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        ctx.event_bus.publish(mid, "attachment_removed", {"meeting_id": mid, "attachment_id": att_id})
        return JSONResponse({"deleted": True})

    async def api_attachment_raw(request: Request) -> Response:
        """Serve ONLY an attachment explicitly belonging to this meeting (strict scope isolation)."""
        mid = request.path_params["meeting_id"]
        att_id = request.path_params["attachment_id"]
        meeting = ctx.store.get_meeting(mid)
        if not meeting:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        att = next((a for a in meeting.get("attachments") or [] if a["id"] == att_id), None)
        if not att or not att.get("sha256"):
            return JSONResponse({"error": "附件不存在或未就绪"}, status_code=404)
        ext = att.get("ext") or Path(att["filename"]).suffix.lower()
        raw_path = ctx.attachments.raw_file_path(att["sha256"], ext).resolve()
        # Strict containment check inside attachments_store
        if ctx.attachments.store_dir not in raw_path.parents or not raw_path.is_file():
            return JSONResponse({"error": "附件路径越界或不存在"}, status_code=403)
        return FileResponse(raw_path, media_type=att.get("media_type") or "application/octet-stream")

    async def api_attachment_source(request: Request) -> JSONResponse:
        mid = request.path_params["meeting_id"]
        att_id = request.path_params["attachment_id"]
        locator = request.query_params.get("locator", "")
        meeting = ctx.store.get_meeting(mid)
        if not meeting:
            return JSONResponse({"error": "会议不存在"}, status_code=404)
        att = next((a for a in meeting.get("attachments") or [] if a["id"] == att_id), None)
        if not att:
            return JSONResponse({"error": "附件不存在"}, status_code=404)
        try:
            data = await asyncio.to_thread(ctx.attachments.read_source_excerpt, att, locator)
            return JSONResponse(data)
        except Exception as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # ------------------ SSE Events Endpoint ------------------

    async def api_events(request: Request) -> StreamingResponse:
        scope = request.query_params.get("scope", "global")
        if scope != "global" and not re.match(r"^mtg_[a-f0-9]+$", scope):
            return JSONResponse({"error": "无效事件频道"}, status_code=400)
        last_id_raw = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
        last_id = int(last_id_raw) if (last_id_raw and str(last_id_raw).isdigit()) else None

        async def _gen():
            async for chunk in ctx.event_bus.subscribe(scope, last_event_id=last_id):
                yield chunk

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    routes = [
        Route("/", index_page),
        Route("/api/health", api_health),
        Route("/api/bootstrap", api_bootstrap),
        Route("/api/catalog", api_get_catalog),
        Route("/api/catalog/refresh", api_refresh_catalog, methods=["POST"]),
        Route("/api/meetings", api_list_meetings, methods=["GET"]),
        Route("/api/meetings", api_create_meeting, methods=["POST"]),
        Route("/api/meetings/{meeting_id}", api_get_meeting, methods=["GET"]),
        Route("/api/meetings/{meeting_id}", api_update_meeting, methods=["PATCH"]),
        Route("/api/meetings/{meeting_id}", api_delete_meeting, methods=["DELETE"]),
        Route("/api/meetings/{meeting_id}/preview", api_preview_dispatch, methods=["GET"]),
        Route("/api/meetings/{meeting_id}/messages", api_send_message, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/stop", api_stop, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/pause", api_pause_discussion, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/resume", api_resume_discussion, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/messages/{message_id}/retry", api_retry_message, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/messages/{message_id}/ask-peer", api_ask_peer, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/rounds/{round_id}/review", api_manual_review, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/receipts/{receipt_id}", api_get_receipt, methods=["GET"]),
        Route("/api/meetings/{meeting_id}/attachments", api_upload_attachment, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/attachments/{attachment_id}", api_update_attachment, methods=["PATCH"]),
        Route("/api/meetings/{meeting_id}/attachments/{attachment_id}", api_delete_attachment, methods=["DELETE"]),
        Route("/api/meetings/{meeting_id}/attachments/{attachment_id}/cancel", api_cancel_attachment, methods=["POST"]),
        Route("/api/meetings/{meeting_id}/attachments/{attachment_id}/raw", api_attachment_raw, methods=["GET"]),
        Route("/api/meetings/{meeting_id}/attachments/{attachment_id}/source", api_attachment_source, methods=["GET"]),
        Route("/api/events", api_events, methods=["GET"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    app = Starlette(debug=False, routes=routes, lifespan=lifespan)
    app.add_middleware(LoopbackSecurityMiddleware, session_token=ctx.session_token)
    app.state.ctx = ctx
    return app


def run_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"安全限制：仅允许绑定本机回环地址，拒绝绑定 {host}")
    ensure_data_dirs()
    write_server_info(host, port, os.getpid())
    app = create_app()
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="GPT × Gemini 会议室本地服务")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    run_server(host=args.host, port=args.port)
