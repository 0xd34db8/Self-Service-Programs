"""Native Ollama /api/chat adapter with 6 GB VRAM safety controls."""

from __future__ import annotations

import base64
import io
import time

import httpx
from PIL import Image

from daemon.llm.base import NoLocalModelError, ProviderError, VisionProvider, VisionRequest, VisionResponse


def _downscale_for_vram(image_bytes: bytes, max_width: int) -> str:
    """Resize JPEG bytes proportionally to <= max_width and return base64."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB")
            if max_width > 0 and rgb.width > max_width:
                new_height = max(1, round(rgb.height * (max_width / rgb.width)))
                rgb = rgb.resize((max_width, new_height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=85, optimize=True)
            return base64.b64encode(out.getvalue()).decode("ascii")
    except Exception:
        return base64.b64encode(image_bytes).decode("ascii")


class OllamaProvider(VisionProvider):
    """Local Ollama adapter configured for safe 6 GB VRAM sharing."""

    name = "ollama"

    def __init__(
        self,
        *,
        enabled: bool = True,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen3-vl:4b",
        num_ctx: int = 4096,
        keep_alive: str = "2m",
        max_image_width: int = 768,
        timeout_seconds: float = 35.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.num_ctx = int(num_ctx)
        self.keep_alive = keep_alive
        self.max_image_width = int(max_image_width)
        self.timeout_seconds = float(timeout_seconds)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=self.timeout_seconds)

    def is_configured(self) -> bool:
        return bool(self.enabled and self.model and self.model.strip())

    async def generate(self, request: VisionRequest) -> VisionResponse:
        if not self.is_configured():
            raise NoLocalModelError("no local model")

        start = time.monotonic()
        b64_image = _downscale_for_vram(request.image_bytes, self.max_image_width)
        payload = {
            "model": self.model,
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "num_ctx": self.num_ctx,
                "temperature": request.temperature,
            },
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {
                    "role": "user",
                    "content": request.user_prompt,
                    "images": [b64_image],
                },
            ],
        }

        try:
            resp = await self._client.post(
                f"{self.base_url}/api/chat",
                json=payload,
                timeout=self.timeout_seconds,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise NoLocalModelError("no local model") from exc
        except httpx.TimeoutException as exc:
            raise ProviderError(
                f"Ollama request timed out after {self.timeout_seconds:.1f}s",
                provider=self.name,
                status_code=504,
                retryable=True,
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Ollama HTTP error: {exc}",
                provider=self.name,
                retryable=True,
            ) from exc

        if resp.status_code == 404:
            raise NoLocalModelError("no local model", status_code=404)

        if resp.status_code != 200:
            raise ProviderError(
                f"Ollama returned HTTP {resp.status_code}: {resp.text[:240]}",
                provider=self.name,
                status_code=resp.status_code,
                retryable=True,
            )

        try:
            body = resp.json()
        except ValueError as exc:
            raise ProviderError("Ollama returned invalid JSON", provider=self.name, retryable=True) from exc

        if body.get("error"):
            err_text = str(body["error"]).lower()
            if "not found" in err_text or "pull" in err_text:
                raise NoLocalModelError("no local model")
            raise ProviderError(f"Ollama error: {body['error']}", provider=self.name, retryable=True)

        message = body.get("message") or {}
        text = str(message.get("content") or body.get("response") or "").strip()
        if not text:
            raise ProviderError("Ollama returned an empty response", provider=self.name, retryable=True)

        return VisionResponse(
            text=text,
            provider=self.name,
            model=str(body.get("model") or self.model),
            latency_ms=(time.monotonic() - start) * 1000.0,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
