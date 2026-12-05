"""Shared async OpenAI-compatible vision adapter for Groq and OpenRouter."""

from __future__ import annotations

import base64
import time

import httpx

from daemon.llm.base import ProviderError, VisionProvider, VisionRequest, VisionResponse


def _extract_message_text(payload: dict) -> str:
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content", "")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ]
        return "\n".join(parts).strip()
    return ""


class OpenAICompatProvider(VisionProvider):
    """Generic async OpenAI-compatible `/chat/completions` vision adapter."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        model: str,
        base_url: str,
        timeout_seconds: float = 15.0,
        extra_headers: dict[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = float(timeout_seconds)
        self.extra_headers = dict(extra_headers or {})
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self.timeout_seconds)

    def is_configured(self) -> bool:
        return bool(self.api_key.strip() and self.model.strip())

    async def generate(self, request: VisionRequest) -> VisionResponse:
        if not self.is_configured():
            raise ProviderError(
                f"{self.name} API key is not configured",
                provider=self.name,
                retryable=False,
            )

        start = time.monotonic()
        b64_image = base64.b64encode(request.image_bytes).decode("ascii")
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = {
            "model": self.model,
            "temperature": request.temperature,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": request.user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64_image}"},
                        },
                    ],
                },
            ],
        }

        try:
            resp = await self._client.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=self.timeout_seconds,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"{self.name} request timed out after {self.timeout_seconds:.1f}s",
                provider=self.name,
                status_code=504,
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"{self.name} HTTP error: {exc}",
                provider=self.name,
                retryable=True,
            ) from exc

        if resp.status_code != 200:
            raise ProviderError(
                f"{self.name} returned HTTP {resp.status_code}: {resp.text[:240]}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=True,
            )

        try:
            body = resp.json()
        except ValueError as exc:
            raise ProviderError(
                f"{self.name} returned invalid JSON",
                provider=self.name,
                retryable=True,
            ) from exc

        text = _extract_message_text(body)
        if not text:
            raise ProviderError(
                f"{self.name} returned an empty response",
                provider=self.name,
                retryable=True,
            )

        resolved_model = str(body.get("model") or self.model)
        return VisionResponse(
            text=text,
            provider=self.name,
            model=resolved_model,
            latency_ms=(time.monotonic() - start) * 1000.0,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class GroqProvider(OpenAICompatProvider):
    """Groq Free Tier vision provider adapter."""

    def __init__(
        self,
        api_key: str,
        model: str = "meta-llama/llama-4-scout-17b-16e-instruct",
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name="groq",
            api_key=api_key,
            model=model,
            base_url="https://api.groq.com/openai/v1",
            timeout_seconds=timeout_seconds,
            http_client=http_client,
        )


class OpenRouterProvider(OpenAICompatProvider):
    """OpenRouter Free Tier vision provider adapter."""

    def __init__(
        self,
        api_key: str,
        model: str = "openrouter/free",
        timeout_seconds: float = 15.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        super().__init__(
            name="openrouter",
            api_key=api_key,
            model=model,
            base_url="https://openrouter.ai/api/v1",
            timeout_seconds=timeout_seconds,
            extra_headers={"X-Title": "TeleWindow"},
            http_client=http_client,
        )
