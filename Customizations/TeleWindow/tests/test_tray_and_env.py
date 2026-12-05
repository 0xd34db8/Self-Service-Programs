"""Unit tests for .env persistence, secret masking, and Windows tray helpers."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
import httpx

from companion_ui.tray_app import CompanionClient, WindowBridge, compute_popover_geometry, create_tray_icon
from daemon.config import Settings, persist_env_updates
from daemon.main import create_app


def test_persist_env_updates_seeds_from_template_and_preserves_other_lines(tmp_path: Path) -> None:
    template = tmp_path / ".env.example"
    template.write_text(
        "# Header comment\n"
        "LLM_FALLBACK_CHAIN=gemini,groq,openrouter,ollama\n"
        "GEMINI_API_KEY=\n"
        "OLLAMA_ENABLED=true\n",
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"

    persist_env_updates(
        {
            "gemini_api_key": "secret-gemini-1234",
            "ollama_enabled": False,
            "ollama_model": "qwen3-vl:2b",
        },
        env_path=env_file,
        template_path=template,
    )

    text = env_file.read_text(encoding="utf-8")
    assert "# Header comment" in text
    assert "GEMINI_API_KEY=secret-gemini-1234" in text
    assert "OLLAMA_ENABLED=false" in text
    assert "OLLAMA_MODEL=qwen3-vl:2b" in text
    assert "LLM_FALLBACK_CHAIN=gemini,groq,openrouter,ollama" in text


def test_put_settings_persists_keys_to_env_and_masks_get_settings(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    app = create_app(
        settings=Settings(),
        db_path=":memory:",
        env_path=env_file,
        start_scheduler=False,
    )

    with TestClient(app) as client:
        resp = client.put(
            "/api/settings",
            json={
                "gemini_api_key": "AIzaTestKey9876",
                "llm_fallback_chain": "gemini,ollama",
                "ollama_model": "qwen3-vl:2b",
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["health"]["providers"]["gemini"]["status"] == "ready"
        assert body["settings"]["has_gemini_key"] is True
        assert body["settings"]["gemini_key_preview"] == "...9876"
        assert "AIzaTestKey9876" not in json.dumps(body)

        get_resp = client.get("/api/settings")
        assert get_resp.status_code == 200
        assert "AIzaTestKey9876" not in get_resp.text
        assert get_resp.json()["has_gemini_key"] is True

        logo_resp = client.get("/logo.svg")
        assert logo_resp.status_code == 200
        assert "<svg" in logo_resp.text

    persisted = env_file.read_text(encoding="utf-8")
    assert "GEMINI_API_KEY=AIzaTestKey9876" in persisted
    assert "LLM_FALLBACK_CHAIN=gemini,ollama" in persisted
    assert "OLLAMA_MODEL=qwen3-vl:2b" in persisted


def test_tray_icon_geometry_bridge_and_companion_client() -> None:
    icon = create_tray_icon(64)
    assert icon.size == (64, 64)
    assert icon.mode == "RGBA"

    x, y, w, h = compute_popover_geometry(1920, 1080)
    assert w == 420 and h == 580
    assert x == 1920 - 420 - 16
    assert y == 1080 - 580 - 64

    hidden = False

    def mark_hidden() -> None:
        nonlocal hidden
        hidden = True

    bridge = WindowBridge(on_hide=mark_hidden)
    bridge.hide_window()
    assert hidden is True

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/health":
            return httpx.Response(
                200,
                json={
                    "fallback_chain": ["gemini", "ollama"],
                    "providers": {
                        "gemini": {"status": "ready"},
                        "ollama": {"status": "ready"},
                    },
                },
            )
        if request.url.path == "/api/observe/now":
            return httpx.Response(200, json={"should_speak": False})
        if request.url.path == "/api/mute":
            return httpx.Response(200, json={"muted": True})
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = CompanionClient("http://127.0.0.1:8765", http_client=http_client)
        assert client.is_healthy() is True
        assert client.check_window_now() == {"should_speak": False}
        assert client.mute_ambient(60) == {"muted": True}
        assert client.get_provider_status_summary() == "gemini: ready | ollama: ready"

    assert calls == [
        ("GET", "/api/health"),
        ("POST", "/api/observe/now"),
        ("POST", "/api/mute"),
        ("GET", "/api/health"),
    ]
