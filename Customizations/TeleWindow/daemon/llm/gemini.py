"""Google AI Studio (Gemini Free Tier) vision adapter via google-genai."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import time

from google import genai
from google.genai import types

from daemon.llm.base import ProviderError, VisionProvider, VisionRequest, VisionResponse


def _detect_status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
    text = str(exc).upper()
    if "429" in text or "RESOURCE_EXHAUSTED" in text or "RATE_LIMIT" in text:
        return 429
    if "503" in text or "UNAVAILABLE" in text or "OVERLOADED" in text:
        return 503
    return None


class GeminiProvider(VisionProvider):
    """Vision adapter for Gemini Free Tier models."""

    name = "gemini"

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-3.8-flash",
        timeout_seconds: float = 15.0,
        generate_fn: Callable[[VisionRequest], Awaitable[str]] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.timeout_seconds = float(timeout_seconds)
        self._generate_fn = generate_fn
        self._client: genai.Client | None = None

    def is_configured(self) -> bool:
        return bool(self.api_key.strip() and self.model.strip())

    def _get_client(self) -> genai.Client:
        if self._client is None:
            self._client = genai.Client(api_key=self.api_key)
        return self._client

    async def _call_sdk(self, request: VisionRequest) -> str:
        client = self._get_client()
        contents = [
            types.Part.from_bytes(data=request.image_bytes, mime_type="image/jpeg"),
            request.user_prompt,
        ]
        config = types.GenerateContentConfig(
            system_instruction=request.system_prompt,
            temperature=request.temperature,
        )
        response = await client.aio.models.generate_content(
            model=self.model,
            contents=contents,
            config=config,
        )
        return (getattr(response, "text", None) or "").strip()

    async def generate(self, request: VisionRequest) -> VisionResponse:
        if not self.is_configured():
            raise ProviderError("Gemini API key is not configured", provider=self.name, retryable=False)

        start = time.monotonic()
        try:
            coro = self._generate_fn(request) if self._generate_fn else self._call_sdk(request)
            text = await asyncio.wait_for(coro, timeout=self.timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise ProviderError(
                f"Gemini request timed out after {self.timeout_seconds:.1f}s",
                provider=self.name,
                status_code=504,
                retryable=True,
            ) from exc
        except ProviderError:
            raise
        except Exception as exc:
            status_code = _detect_status_code(exc)
            raise ProviderError(
                f"Gemini request failed: {exc}",
                provider=self.name,
                status_code=status_code,
                retryable=True,
            ) from exc

        if not text:
            raise ProviderError("Gemini returned an empty response", provider=self.name, retryable=True)

        return VisionResponse(
            text=text,
            provider=self.name,
            model=self.model,
            latency_ms=(time.monotonic() - start) * 1000.0,
        )

    async def aclose(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None
