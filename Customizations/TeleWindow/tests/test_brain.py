"""Unit tests for CompanionBrain JSON parsing, rolling memory, and FastAPI endpoints."""

from __future__ import annotations

import io
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from PIL import Image

from daemon.config import Settings
from daemon.llm.base import NoLocalModelError, VisionProvider, VisionRequest, VisionResponse
from daemon.llm.brain import CompanionBrain, extract_ambient_json
from daemon.llm.router import VisionRouter
from daemon.storage.db import CompanionStore


def _sample_jpeg() -> bytes:
    img = Image.new("RGB", (320, 180), color=(30, 60, 90))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _StubProvider(VisionProvider):
    def __init__(self, name: str = "gemini", model: str = "gemini-3.8-flash", text: str = "") -> None:
        self.name = name
        self.model = model
        self.text = text
        self.requests: list[VisionRequest] = []

    def is_configured(self) -> bool:
        return True

    async def generate(self, request: VisionRequest) -> VisionResponse:
        self.requests.append(request)
        return VisionResponse(text=self.text, provider=self.name, model=self.model, latency_ms=5.0)


class _NoLocalProvider(VisionProvider):
    name = "ollama"
    model = ""

    def is_configured(self) -> bool:
        return False

    async def generate(self, request: VisionRequest) -> VisionResponse:
        raise NoLocalModelError("no local model")


def test_extract_ambient_json_handles_fences_prose_and_malformed() -> None:
    plain = '{"should_speak": true, "thought": "Rain is starting.", "scene_summary": "Wet asphalt, light rain"}'
    d1 = extract_ambient_json(plain)
    assert d1.should_speak is True
    assert d1.thought == "Rain is starting."
    assert d1.scene_summary == "Wet asphalt, light rain"

    fenced = 'Sure, here is the check:\n```json\n{"should_speak": false, "thought": "", "scene_summary": "Quiet street"}\n```\nDone.'
    d2 = extract_ambient_json(fenced)
    assert d2.should_speak is False
    assert d2.scene_summary == "Quiet street"

    malformed = "I cannot determine JSON right now, sorry!"
    d3 = extract_ambient_json(malformed)
    assert d3.should_speak is False
    assert d3.thought == ""
    assert d3.scene_summary == ""

    empty_thought = '{"should_speak": true, "thought": "   ", "scene_summary": "Cloudy"}'
    d4 = extract_ambient_json(empty_thought)
    assert d4.should_speak is False


async def test_brain_injects_last_20_observations_and_surfaces_no_local_model() -> None:
    store = CompanionStore(db_path=":memory:")
    await store.init()
    try:
        for i in range(25):
            await store.add_observation(
                should_speak=(i == 24),
                thought=f"thought_{i}" if i == 24 else "",
                scene_summary=f"scene_summary_{i:02d}",
                provider="gemini",
                model="gemini-3.8-flash",
                created_at=f"2026-11-24T00:{i:02d}:00+00:00",
            )

        stub = _StubProvider(
            text='```json\n{"should_speak": true, "thought": "Headlights flickered on.", "scene_summary": "Dusk traffic with headlights"}\n```'
        )
        router = VisionRouter(providers={"gemini": stub}, chain=("gemini",))
        brain = CompanionBrain(router=router, store=store, settings=Settings())

        decision = await brain.observe_ambient(_sample_jpeg())
        assert decision.should_speak is True
        assert decision.thought == "Headlights flickered on."

        prompt_sent = stub.requests[0].system_prompt
        assert "scene_summary_04" not in prompt_sent  # Older than last 20
        assert "scene_summary_05" in prompt_sent
        assert "scene_summary_24" in prompt_sent

        recent_chat = await store.get_recent_chat_messages(limit=10)
        assert recent_chat[-1]["role"] == "ambient"
        assert recent_chat[-1]["content"] == "Headlights flickered on."

        # Verify chat surfaces 'no local model' cleanly when no local model is wired up
        no_local_router = VisionRouter(providers={"ollama": _NoLocalProvider()}, chain=("ollama",))
        brain_no_local = CompanionBrain(router=no_local_router, store=store, settings=Settings())
        reply = await brain_no_local.answer_chat("What is outside?", _sample_jpeg())
        assert reply.is_error is True
        assert reply.reply == "no local model"
    finally:
        await store.close()


def test_api_health_settings_and_observe_now_broadcasts_wallpaper_ws(tmp_path) -> None:
    from daemon.main import create_app
    from daemon.stream.grabber import CapturedFrame

    stub = _StubProvider(
        name="groq",
        model="meta-llama/llama-4-scout-17b-16e-instruct",
        text='{"should_speak": true, "thought": "Crosswalk crowd cleared out.", "scene_summary": "Quiet crosswalk"}',
    )
    router = VisionRouter(providers={"groq": stub, "ollama": _NoLocalProvider()}, chain=("groq", "ollama"))
    app = create_app(
        settings=Settings(llm_fallback_chain="groq,ollama"),
        db_path=":memory:",
        env_path=tmp_path / ".env",
        router=router,
        start_scheduler=False,
    )
    app.state.grabber.grab_frame = AsyncMock(
        return_value=CapturedFrame(
            jpeg_bytes=_sample_jpeg(),
            width=320,
            height=180,
            stream_url="https://www.youtube.com/watch?v=u7kCTaCX_J4",
            manifest_url="https://example.com/live.m3u8",
            captured_at=1.0,
            elapsed_ms=10.0,
        )
    )

    with TestClient(app) as client:
        health_resp = client.get("/api/health")
        assert health_resp.status_code == 200
        health = health_resp.json()
        assert health["providers"]["groq"]["status"] == "ready"
        assert health["providers"]["ollama"]["status"] == "unconfigured"

        # Update fallback chain via settings API
        put_resp = client.put(
            "/api/settings",
            json={"llm_fallback_chain": "ollama,groq", "ollama_model": "qwen3-vl:2b"},
        )
        assert put_resp.status_code == 200
        assert put_resp.json()["health"]["fallback_chain"] == ["ollama", "groq"]

        # Restore groq first and test /api/observe/now -> /ws/wallpaper toast broadcast
        client.put("/api/settings", json={"llm_fallback_chain": "groq,ollama"})

        with client.websocket_connect("/ws/wallpaper") as ws:
            status_msg = ws.receive_json()
            assert status_msg["type"] == "status"

            obs_resp = client.post("/api/observe/now")
            assert obs_resp.status_code == 200
            obs = obs_resp.json()
            assert obs["should_speak"] is True
            assert obs["provider"] == "groq"

            toast_msg = ws.receive_json()
            assert toast_msg["type"] == "ambient_thought"
            assert toast_msg["thought"] == "Crosswalk crowd cleared out."
            assert toast_msg["provider"] == "groq"

        chat_page = client.get("/chat")
        assert chat_page.status_code == 200
        assert "TeleWindow Companion" in chat_page.text
