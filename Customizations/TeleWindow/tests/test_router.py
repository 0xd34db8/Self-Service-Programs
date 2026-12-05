"""Unit tests for VisionRouter failover, circuit breaker, VRAM controls, and local model errors."""

from __future__ import annotations

import base64
import io
import json

import httpx
from PIL import Image
import pytest

from daemon.config import Settings
from daemon.llm.base import NoLocalModelError, ProviderError, VisionProvider, VisionRequest, VisionResponse
from daemon.llm.ollama import OllamaProvider
from daemon.llm.router import VisionRouter


def _sample_jpeg(width: int = 1280, height: int = 720) -> bytes:
    img = Image.new("RGB", (width, height), color=(25, 45, 70))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeProvider(VisionProvider):
    def __init__(
        self,
        name: str,
        model: str,
        *,
        configured: bool = True,
        behavior: list[VisionResponse | Exception] | None = None,
    ) -> None:
        self.name = name
        self.model = model
        self._configured = configured
        self._behavior = list(behavior or [])
        self.calls: list[VisionRequest] = []

    def is_configured(self) -> bool:
        return self._configured

    async def generate(self, request: VisionRequest) -> VisionResponse:
        self.calls.append(request)
        if not self._behavior:
            return VisionResponse(text=f"ok from {self.name}", provider=self.name, model=self.model, latency_ms=10.0)
        next_item = self._behavior.pop(0) if len(self._behavior) > 1 else self._behavior[0]
        if isinstance(next_item, Exception):
            raise next_item
        return next_item


def _req(mode: str = "chat") -> VisionRequest:
    return VisionRequest(
        system_prompt="sys",
        user_prompt="what is outside?",
        image_bytes=_sample_jpeg(320, 180),
        mode=mode,  # type: ignore[arg-type]
    )


async def test_429_503_failover_chain_and_unconfigured_skip() -> None:
    clock = _FakeClock()
    gemini = _FakeProvider(
        "gemini",
        "gemini-3.8-flash",
        behavior=[ProviderError("rate limit", provider="gemini", status_code=429)],
    )
    groq = _FakeProvider(
        "groq",
        "meta-llama/llama-4-scout-17b-16e-instruct",
        behavior=[ProviderError("service unavailable", provider="groq", status_code=503)],
    )
    openrouter = _FakeProvider("openrouter", "openrouter/free", configured=False)
    ollama = _FakeProvider(
        "ollama",
        "qwen3-vl:4b",
        behavior=[VisionResponse(text="rainy street", provider="ollama", model="qwen3-vl:4b", latency_ms=50.0)],
    )

    router = VisionRouter(
        providers={"gemini": gemini, "groq": groq, "openrouter": openrouter, "ollama": ollama},
        chain=("gemini", "groq", "openrouter", "ollama"),
        cooldown_rate_limit_s=180.0,
        ollama_allow_ambient=False,
        time_fn=clock,
    )

    resp = await router.generate(_req(mode="chat"))
    assert resp.provider == "ollama"
    assert resp.text == "rainy street"
    assert len(gemini.calls) == 1
    assert len(groq.calls) == 1
    assert len(openrouter.calls) == 0
    assert len(ollama.calls) == 1

    statuses = router.get_provider_statuses()
    assert statuses["gemini"]["status"] == "cooldown"
    assert statuses["groq"]["status"] == "cooldown"
    assert statuses["openrouter"]["status"] == "unconfigured"
    assert statuses["ollama"]["status"] == "ready"


async def test_cooldown_expiry_restores_primary_provider() -> None:
    clock = _FakeClock()
    gemini = _FakeProvider(
        "gemini",
        "gemini-3.8-flash",
        behavior=[
            ProviderError("rate limit", provider="gemini", status_code=429),
            VisionResponse(text="recovered gemini", provider="gemini", model="gemini-3.8-flash", latency_ms=12.0),
        ],
    )
    groq = _FakeProvider(
        "groq",
        "llama-4-scout",
        behavior=[VisionResponse(text="from groq", provider="groq", model="llama-4-scout", latency_ms=20.0)],
    )

    router = VisionRouter(
        providers={"gemini": gemini, "groq": groq},
        chain=("gemini", "groq"),
        cooldown_rate_limit_s=180.0,
        time_fn=clock,
    )

    r1 = await router.generate(_req(mode="chat"))
    assert r1.provider == "groq"

    clock.advance(60.0)
    r2 = await router.generate(_req(mode="chat"))
    assert r2.provider == "groq"
    assert len(gemini.calls) == 1  # Still in cooldown; not invoked

    clock.advance(121.0)  # Past 180s cooldown
    assert router.get_provider_statuses()["gemini"]["status"] == "ready"
    r3 = await router.generate(_req(mode="chat"))
    assert r3.provider == "gemini"
    assert r3.text == "recovered gemini"
    assert len(gemini.calls) == 2


async def test_ollama_allow_ambient_false_skips_local_on_ambient_only() -> None:
    gemini = _FakeProvider(
        "gemini",
        "gemini-3.8-flash",
        behavior=[ProviderError("503", provider="gemini", status_code=503)],
    )
    ollama = _FakeProvider(
        "ollama",
        "qwen3-vl:4b",
        behavior=[VisionResponse(text="local reply", provider="ollama", model="qwen3-vl:4b", latency_ms=40.0)],
    )
    router = VisionRouter(
        providers={"gemini": gemini, "ollama": ollama},
        chain=("gemini", "ollama"),
        ollama_allow_ambient=False,
    )

    with pytest.raises(ProviderError):
        await router.generate(_req(mode="ambient"))
    assert len(ollama.calls) == 0

    chat_resp = await router.generate(_req(mode="chat"))
    assert chat_resp.provider == "ollama"
    assert len(ollama.calls) == 1


async def test_no_local_model_error_when_unwired_or_unreachable() -> None:
    ollama_disabled = OllamaProvider(enabled=False, model="")
    router = VisionRouter(providers={"ollama": ollama_disabled}, chain=("ollama",))

    with pytest.raises(NoLocalModelError, match="no local model"):
        await router.generate(_req(mode="chat"))

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(failing_handler)) as client:
        ollama_offline = OllamaProvider(enabled=True, model="qwen3-vl:4b", http_client=client)
        router2 = VisionRouter(providers={"ollama": ollama_offline}, chain=("ollama",))
        with pytest.raises(NoLocalModelError, match="no local model"):
            await router2.generate(_req(mode="chat"))


async def test_ollama_vram_controls_and_custom_chain_override() -> None:
    seen_payloads: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_payloads.append(payload)
        return httpx.Response(200, json={"model": "qwen3-vl:2b", "message": {"content": "clear sky"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(ok_handler)) as client:
        ollama = OllamaProvider(
            enabled=True,
            model="qwen3-vl:2b",
            num_ctx=4096,
            keep_alive="2m",
            max_image_width=768,
            http_client=client,
        )
        req = VisionRequest(
            system_prompt="sys",
            user_prompt="look",
            image_bytes=_sample_jpeg(1280, 720),
            mode="chat",
        )
        resp = await ollama.generate(req)

    assert resp.text == "clear sky"
    payload = seen_payloads[0]
    assert payload["keep_alive"] == "2m"
    assert payload["options"]["num_ctx"] == 4096
    decoded_img = base64.b64decode(payload["messages"][1]["images"][0])
    with Image.open(io.BytesIO(decoded_img)) as im:
        assert im.width <= 768

    # Verify custom settings override reorders chain and updates models dynamically
    cfg = Settings(
        llm_fallback_chain="openrouter,groq,ollama",
        openrouter_api_key="or-key",
        openrouter_model="qwen/qwen2.5-vl-72b-instruct:free",
        ollama_model="qwen3-vl:2b",
    )
    router = VisionRouter.from_settings(Settings())
    router.update_from_settings(cfg)
    assert router.chain == ["openrouter", "groq", "ollama"]
    assert router.providers["openrouter"].model == "qwen/qwen2.5-vl-72b-instruct:free"
    assert router.providers["ollama"].model == "qwen3-vl:2b"
