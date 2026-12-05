"""Core abstractions and typed errors for multi-provider vision LLMs."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class VisionRequest:
    """Normalized multimodal prompt request sent to any vision provider."""

    system_prompt: str
    user_prompt: str
    image_bytes: bytes
    mode: Literal["ambient", "chat"] = "chat"
    temperature: float = 0.3


@dataclass(frozen=True)
class VisionResponse:
    """Normalized text response returned by a vision provider."""

    text: str
    provider: str
    model: str
    latency_ms: float


class ProviderError(RuntimeError):
    """Typed error raised by vision providers on rate limits, timeouts, or failures."""

    def __init__(
        self,
        message: str,
        *,
        provider: str,
        status_code: int | None = None,
        retryable: bool = True,
        is_rate_limit: bool | None = None,
        is_no_local_model: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.provider = provider
        self.status_code = status_code
        self.retryable = retryable
        self.is_rate_limit = (
            bool(status_code in (429, 503)) if is_rate_limit is None else bool(is_rate_limit)
        )
        self.is_no_local_model = bool(is_no_local_model)


class NoLocalModelError(ProviderError):
    """Raised when local Ollama inference is needed or requested without a wired local model."""

    def __init__(
        self,
        message: str = "no local model",
        *,
        provider: str = "ollama",
        status_code: int | None = None,
    ) -> None:
        super().__init__(
            message,
            provider=provider,
            status_code=status_code,
            retryable=True,
            is_rate_limit=False,
            is_no_local_model=True,
        )


class VisionProvider(ABC):
    """Abstract base class for vision model adapters."""

    name: str
    model: str

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True when the provider has enough configuration to attempt requests."""

    @abstractmethod
    async def generate(self, request: VisionRequest) -> VisionResponse:
        """Execute a multimodal vision generation request."""

    async def aclose(self) -> None:
        """Release underlying HTTP or SDK resources."""
        return None
