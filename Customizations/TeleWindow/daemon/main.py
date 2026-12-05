"""FastAPI application, WebSocket hub, REST API, and static chat UI."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from daemon.config import Settings, get_settings, persist_env_updates
from daemon.llm.brain import AmbientDecision, CompanionBrain
from daemon.llm.router import VisionRouter
from daemon.storage.db import CompanionStore
from daemon.stream.grabber import FrameGrabber, FrameGrabberError
from daemon.stream.resolver import StreamResolver, StreamResolverError
from daemon.vision.diff_gate import VisualDiffGate
from daemon.vision.scheduler import AmbientScheduler

_ROOT_DIR = Path(__file__).resolve().parents[1]
_CHAT_HTML_PATH = Path(__file__).resolve().parent / "static" / "chat.html"
_LOGO_SVG_PATH = Path(__file__).resolve().parent / "static" / "logo.svg"
_WALLPAPER_DIR = _ROOT_DIR / "wallpaper"


class ChatRequest(BaseModel):
    message: str


class MuteRequest(BaseModel):
    minutes: int = 60


class SettingsUpdateRequest(BaseModel):
    llm_fallback_chain: str | list[str] | None = None
    gemini_api_key: str | None = None
    gemini_model: str | None = None
    groq_api_key: str | None = None
    groq_model: str | None = None
    openrouter_api_key: str | None = None
    openrouter_model: str | None = None
    ollama_enabled: bool | None = None
    ollama_model: str | None = None
    ollama_allow_ambient: bool | None = None
    default_stream_url: str | None = None
    location_name: str | None = None
    location_timezone: str | None = None


def _mask_secret(secret: str) -> str:
    clean = secret.strip()
    if not clean:
        return ""
    if len(clean) <= 4:
        return "****"
    return f"...{clean[-4:]}"


class WebSocketHub:
    """Tracks active WebSocket clients for wallpaper toasts and chat windows."""

    def __init__(self) -> None:
        self.wallpaper_clients: set[WebSocket] = set()
        self.chat_clients: set[WebSocket] = set()

    async def broadcast(self, clients: set[WebSocket], payload: dict[str, Any]) -> None:
        stale: list[WebSocket] = []
        for ws in list(clients):
            try:
                await ws.send_json(payload)
            except Exception:
                stale.append(ws)
        for ws in stale:
            clients.discard(ws)


def _decision_to_dict(decision: AmbientDecision) -> dict[str, Any]:
    return {
        "should_speak": decision.should_speak,
        "thought": decision.thought,
        "scene_summary": decision.scene_summary,
        "provider": decision.provider,
        "model": decision.model,
        "timestamp": decision.timestamp,
    }


def create_app(
    settings: Settings | None = None,
    *,
    db_path: str | Path = "data/telewindow.db",
    env_path: str | Path = ".env",
    router: VisionRouter | None = None,
    start_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI companion daemon application."""
    cfg = settings or get_settings()
    resolver = StreamResolver(
        ttl_seconds=cfg.hls_cache_ttl_seconds,
        timeout_seconds=cfg.subprocess_timeout_seconds,
    )
    grabber = FrameGrabber(
        resolver=resolver,
        default_stream_url=cfg.default_stream_url,
        timeout_seconds=cfg.subprocess_timeout_seconds,
        default_max_width=cfg.snapshot_max_width,
    )
    store = CompanionStore(db_path=db_path)
    active_router = router or VisionRouter.from_settings(cfg)
    diff_gate = VisualDiffGate(
        mad_threshold=cfg.diff_mad_threshold,
        patch_threshold=cfg.diff_patch_threshold,
        mask_regions=cfg.get_mask_regions(),
    )
    brain = CompanionBrain(router=active_router, store=store, settings=cfg)
    hub = WebSocketHub()

    async def broadcast_ambient(decision: AmbientDecision) -> None:
        if not decision.should_speak:
            return
        await hub.broadcast(
            hub.wallpaper_clients,
            {
                "type": "ambient_thought",
                "thought": decision.thought,
                "scene_summary": decision.scene_summary,
                "provider": decision.provider,
                "model": decision.model,
                "timestamp": decision.timestamp,
            },
        )
        await hub.broadcast(
            hub.chat_clients,
            {
                "type": "ambient_thought",
                "content": decision.thought,
                "scene_summary": decision.scene_summary,
                "provider": decision.provider,
                "model": decision.model,
                "timestamp": decision.timestamp,
            },
        )

    scheduler = AmbientScheduler(
        grabber=grabber,
        diff_gate=diff_gate,
        brain=brain,
        settings=cfg,
        broadcast_fn=broadcast_ambient,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await store.init()
        if start_scheduler:
            scheduler.start()
        try:
            yield
        finally:
            await scheduler.stop()
            await store.close()
            await active_router.aclose()
            await grabber.aclose()

    application = FastAPI(
        title="TeleWindow Companion Daemon",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.settings = cfg
    application.state.resolver = resolver
    application.state.grabber = grabber
    application.state.store = store
    application.state.router = active_router
    application.state.diff_gate = diff_gate
    application.state.brain = brain
    application.state.scheduler = scheduler
    application.state.hub = hub

    def _build_health() -> dict[str, Any]:
        current_cfg = application.state.settings
        return {
            "status": "ok",
            "fallback_chain": active_router.chain,
            "providers": active_router.get_provider_statuses(),
            "scheduler": scheduler.get_status(),
            "location": {
                "name": current_cfg.location_name,
                "timezone": current_cfg.location_timezone,
            },
        }

    def _serialize_settings() -> dict[str, Any]:
        current_cfg = application.state.settings
        return {
            "llm_fallback_chain": current_cfg.llm_fallback_chain,
            "has_gemini_key": bool(current_cfg.gemini_api_key.strip()),
            "gemini_key_preview": _mask_secret(current_cfg.gemini_api_key),
            "gemini_model": current_cfg.gemini_model,
            "has_groq_key": bool(current_cfg.groq_api_key.strip()),
            "groq_key_preview": _mask_secret(current_cfg.groq_api_key),
            "groq_model": current_cfg.groq_model,
            "has_openrouter_key": bool(current_cfg.openrouter_api_key.strip()),
            "openrouter_key_preview": _mask_secret(current_cfg.openrouter_api_key),
            "openrouter_model": current_cfg.openrouter_model,
            "ollama_enabled": current_cfg.ollama_enabled,
            "ollama_model": current_cfg.ollama_model,
            "ollama_allow_ambient": current_cfg.ollama_allow_ambient,
            "default_stream_url": current_cfg.default_stream_url,
            "location_name": current_cfg.location_name,
            "location_timezone": current_cfg.location_timezone,
        }

    @application.get("/api/snapshot")
    async def get_snapshot(
        url: str | None = Query(default=None, description="Optional YouTube Live URL override"),
        max_width: int = Query(default=cfg.snapshot_max_width, ge=160, le=3840),
    ) -> Response:
        """Grab and return a single <=720p JPEG frame from the active live stream."""
        try:
            frame = await grabber.grab_frame(stream_url=url, max_width=max_width)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (StreamResolverError, FrameGrabberError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        return Response(
            content=frame.jpeg_bytes,
            media_type="image/jpeg",
            headers={
                "X-Frame-Width": str(frame.width),
                "X-Frame-Height": str(frame.height),
                "X-Elapsed-Ms": f"{frame.elapsed_ms:.1f}",
                "Cache-Control": "no-store",
            },
        )

    @application.get("/api/health")
    async def get_health() -> dict[str, Any]:
        """Return per-provider availability, cooldown state, and scheduler status."""
        return _build_health()

    @application.get("/api/settings")
    async def get_runtime_settings() -> dict[str, Any]:
        """Return user-customizable fallback chain, models, and stream settings."""
        return _serialize_settings()

    @application.put("/api/settings")
    async def put_runtime_settings(payload: SettingsUpdateRequest) -> dict[str, Any]:
        """Update fallback chain, models, API keys, or stream metadata and persist to .env."""
        updates: dict[str, Any] = {}
        raw = payload.model_dump(exclude_none=True)

        for key_field in ("gemini_api_key", "groq_api_key", "openrouter_api_key"):
            if key_field in raw:
                val = str(raw.pop(key_field)).strip()
                if val:
                    updates[key_field] = val

        if "llm_fallback_chain" in raw:
            chain_val = raw["llm_fallback_chain"]
            if isinstance(chain_val, list):
                updates["llm_fallback_chain"] = ",".join(str(x).strip().lower() for x in chain_val if str(x).strip())
            else:
                updates["llm_fallback_chain"] = str(chain_val).strip()
            raw.pop("llm_fallback_chain")

        updates.update(raw)
        if updates:
            updated = application.state.settings.model_copy(update=updates)
            application.state.settings = updated
            active_router.update_from_settings(updated)
            grabber.default_stream_url = updated.default_stream_url
            brain.settings = updated
            scheduler.settings = updated
            persist_env_updates(updates, env_path=Path(env_path))

        return {
            "settings": _serialize_settings(),
            "health": _build_health(),
        }

    @application.post("/api/observe/now")
    async def observe_now() -> dict[str, Any]:
        """Grab a live frame immediately and trigger an ambient observation check."""
        await store.init()
        try:
            frame = await grabber.grab_frame(stream_url=application.state.settings.default_stream_url)
        except (StreamResolverError, FrameGrabberError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        decision = await brain.observe_ambient(frame.jpeg_bytes)
        if decision.should_speak:
            await broadcast_ambient(decision)
        return _decision_to_dict(decision)

    @application.post("/api/chat")
    async def post_chat(body: ChatRequest) -> dict[str, Any]:
        """Answer an interactive user message grounded in the current live frame."""
        await store.init()
        message = body.message.strip()
        if not message:
            raise HTTPException(status_code=400, detail="message must not be empty")

        try:
            frame = await grabber.grab_frame(stream_url=application.state.settings.default_stream_url)
        except (StreamResolverError, FrameGrabberError) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        reply = await brain.answer_chat(message, frame.jpeg_bytes)
        payload = {
            "type": "assistant_reply",
            "content": reply.reply,
            "provider": reply.provider,
            "model": reply.model,
            "timestamp": reply.timestamp,
            "is_error": reply.is_error,
        }
        await hub.broadcast(hub.chat_clients, payload)
        return payload

    @application.post("/api/mute")
    async def mute_ambient(body: MuteRequest | None = None, minutes: int | None = Query(default=None)) -> dict[str, Any]:
        """Mute ambient wallpaper observations for N minutes (0 unmutes)."""
        duration = minutes if minutes is not None else (body.minutes if body else 60)
        scheduler.mute_for(duration)
        return scheduler.get_status()

    @application.get("/chat")
    async def serve_chat_ui() -> FileResponse:
        """Serve the shared companion chat web UI."""
        if not _CHAT_HTML_PATH.is_file():
            raise HTTPException(status_code=404, detail="chat.html not found")
        return FileResponse(_CHAT_HTML_PATH, headers={"Cache-Control": "no-store"})

    @application.get("/logo.svg")
    async def serve_logo_svg() -> FileResponse:
        """Serve the TeleWindow SVG monogram logo."""
        if not _LOGO_SVG_PATH.is_file():
            raise HTTPException(status_code=404, detail="logo.svg not found")
        return FileResponse(_LOGO_SVG_PATH, media_type="image/svg+xml")

    @application.websocket("/ws/wallpaper")
    async def ws_wallpaper(websocket: WebSocket) -> None:
        await websocket.accept()
        hub.wallpaper_clients.add(websocket)
        try:
            await websocket.send_json({"type": "status", "connected": True})
            while True:
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            hub.wallpaper_clients.discard(websocket)

    @application.websocket("/ws/chat")
    async def ws_chat(websocket: WebSocket) -> None:
        await store.init()
        await websocket.accept()
        hub.chat_clients.add(websocket)
        try:
            history = await store.get_recent_chat_messages(limit=50)
            await websocket.send_json(
                {
                    "type": "init",
                    "history": history,
                    "health": _build_health(),
                }
            )
            while True:
                data = await websocket.receive_json()
                msg_type = data.get("type")
                if msg_type == "ping":
                    await websocket.send_json({"type": "pong"})
                    continue

                if msg_type == "user_msg":
                    content = str(data.get("content") or "").strip()
                    if not content:
                        continue
                    try:
                        frame = await grabber.grab_frame(
                            stream_url=application.state.settings.default_stream_url
                        )
                    except (StreamResolverError, FrameGrabberError) as exc:
                        await websocket.send_json(
                            {
                                "type": "assistant_reply",
                                "content": f"Live frame unavailable: {exc}",
                                "provider": "stream",
                                "model": "",
                                "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                "is_error": True,
                            }
                        )
                        continue

                    reply = await brain.answer_chat(content, frame.jpeg_bytes)
                    await hub.broadcast(
                        hub.chat_clients,
                        {
                            "type": "assistant_reply",
                            "content": reply.reply,
                            "provider": reply.provider,
                            "model": reply.model,
                            "timestamp": reply.timestamp,
                            "is_error": reply.is_error,
                        },
                    )
        except WebSocketDisconnect:
            pass
        finally:
            hub.chat_clients.discard(websocket)

    if _WALLPAPER_DIR.is_dir():
        application.mount(
            "/wallpaper",
            StaticFiles(directory=str(_WALLPAPER_DIR), html=True),
            name="wallpaper",
        )

    return application


app = create_app()
