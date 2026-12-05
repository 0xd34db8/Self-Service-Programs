"""Ordered multi-provider vision router with circuit breaker cooldowns."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import time
from typing import Any

from daemon.config import Settings
from daemon.llm.base import NoLocalModelError, ProviderError, VisionProvider, VisionRequest, VisionResponse
from daemon.llm.gemini import GeminiProvider
from daemon.llm.ollama import OllamaProvider
from daemon.llm.openai_compat import GroqProvider, OpenRouterProvider


class VisionRouter:
    """Routes vision requests across a configurable fallback chain with circuit breakers."""

    def __init__(
        self,
        providers: Mapping[str, VisionProvider],
        chain: Sequence[str] = ("gemini", "groq", "openrouter", "ollama"),
        *,
        cooldown_rate_limit_s: float = 180.0,
        cooldown_error_s: float = 60.0,
        ollama_allow_ambient: bool = False,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.providers: dict[str, VisionProvider] = dict(providers)
        self.chain: list[str] = [item.strip().lower() for item in chain if item.strip()]
        self.cooldown_rate_limit_s = float(cooldown_rate_limit_s)
        self.cooldown_error_s = float(cooldown_error_s)
        self.ollama_allow_ambient = bool(ollama_allow_ambient)
        self._time_fn = time_fn
        self._cooldown_until: dict[str, float] = {}
        self._last_errors: dict[str, str] = {}

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> VisionRouter:
        """Build a VisionRouter and provider instances from runtime Settings."""
        providers: dict[str, VisionProvider] = {
            "gemini": GeminiProvider(
                api_key=settings.gemini_api_key,
                model=settings.gemini_model,
                timeout_seconds=settings.llm_cloud_timeout_s,
            ),
            "groq": GroqProvider(
                api_key=settings.groq_api_key,
                model=settings.groq_model,
                timeout_seconds=settings.llm_cloud_timeout_s,
            ),
            "openrouter": OpenRouterProvider(
                api_key=settings.openrouter_api_key,
                model=settings.openrouter_model,
                timeout_seconds=settings.llm_cloud_timeout_s,
            ),
            "ollama": OllamaProvider(
                enabled=settings.ollama_enabled,
                base_url=settings.ollama_base_url,
                model=settings.ollama_model,
                num_ctx=settings.ollama_num_ctx,
                keep_alive=settings.ollama_keep_alive,
                max_image_width=settings.ollama_max_image_width,
                timeout_seconds=settings.llm_ollama_timeout_s,
            ),
        }
        return cls(
            providers=providers,
            chain=settings.get_fallback_chain() or ["gemini", "groq", "openrouter", "ollama"],
            cooldown_rate_limit_s=settings.llm_cooldown_rate_limit_s,
            cooldown_error_s=settings.llm_cooldown_error_s,
            ollama_allow_ambient=settings.ollama_allow_ambient,
            time_fn=time_fn,
        )

    def update_from_settings(self, settings: Settings) -> None:
        """Apply user settings updates dynamically without recreating the router."""
        next_chain = settings.get_fallback_chain()
        if next_chain:
            self.chain = next_chain
        self.cooldown_rate_limit_s = float(settings.llm_cooldown_rate_limit_s)
        self.cooldown_error_s = float(settings.llm_cooldown_error_s)
        self.ollama_allow_ambient = bool(settings.ollama_allow_ambient)

        if isinstance(gemini := self.providers.get("gemini"), GeminiProvider):
            if gemini.model != settings.gemini_model or gemini.api_key != settings.gemini_api_key:
                self._cooldown_until.pop("gemini", None)
                self._last_errors.pop("gemini", None)
            gemini.api_key = settings.gemini_api_key
            gemini.model = settings.gemini_model

        if isinstance(groq := self.providers.get("groq"), GroqProvider):
            if groq.model != settings.groq_model or groq.api_key != settings.groq_api_key:
                self._cooldown_until.pop("groq", None)
                self._last_errors.pop("groq", None)
            groq.api_key = settings.groq_api_key
            groq.model = settings.groq_model

        if isinstance(openrouter := self.providers.get("openrouter"), OpenRouterProvider):
            if openrouter.model != settings.openrouter_model or openrouter.api_key != settings.openrouter_api_key:
                self._cooldown_until.pop("openrouter", None)
                self._last_errors.pop("openrouter", None)
            openrouter.api_key = settings.openrouter_api_key
            openrouter.model = settings.openrouter_model

        if isinstance(ollama := self.providers.get("ollama"), OllamaProvider):
            if ollama.model != settings.ollama_model or ollama.enabled != settings.ollama_enabled:
                self._cooldown_until.pop("ollama", None)
                self._last_errors.pop("ollama", None)
            ollama.enabled = settings.ollama_enabled
            ollama.base_url = settings.ollama_base_url.rstrip("/")
            ollama.model = settings.ollama_model
            ollama.num_ctx = settings.ollama_num_ctx
            ollama.keep_alive = settings.ollama_keep_alive
            ollama.max_image_width = settings.ollama_max_image_width

    def get_provider_statuses(self) -> dict[str, dict[str, Any]]:
        """Return health status ('ready', 'cooldown', 'unconfigured') per provider."""
        now = self._time_fn()
        ordered_names = list(dict.fromkeys([*self.chain, *self.providers.keys()]))
        statuses: dict[str, dict[str, Any]] = {}

        for name in ordered_names:
            provider = self.providers.get(name)
            if provider is None:
                continue
            if not provider.is_configured():
                state = "unconfigured"
                remaining = 0.0
            else:
                until = self._cooldown_until.get(name, 0.0)
                if now < until:
                    state = "cooldown"
                    remaining = round(until - now, 1)
                else:
                    self._cooldown_until.pop(name, None)
                    state = "ready"
                    remaining = 0.0

            statuses[name] = {
                "status": state,
                "model": provider.model,
                "cooldown_remaining_s": remaining,
                "last_error": self._last_errors.get(name, ""),
            }

        return statuses

    async def generate(self, request: VisionRequest) -> VisionResponse:
        """Try configured, non-cooled-down providers in chain order until one succeeds."""
        saw_no_local_model = False
        errors: list[str] = []

        for name in self.chain:
            provider = self.providers.get(name)
            if provider is None:
                continue

            if name == "ollama" and request.mode == "ambient" and not self.ollama_allow_ambient:
                continue

            if not provider.is_configured():
                if name == "ollama":
                    saw_no_local_model = True
                    self._last_errors[name] = "no local model"
                continue

            now = self._time_fn()
            if now < self._cooldown_until.get(name, 0.0):
                if name == "ollama" and self._last_errors.get(name) == "no local model":
                    saw_no_local_model = True
                continue

            try:
                response = await provider.generate(request)
                self._cooldown_until.pop(name, None)
                self._last_errors.pop(name, None)
                return response
            except NoLocalModelError as exc:
                saw_no_local_model = True
                self._last_errors[name] = str(exc)
                self._cooldown_until[name] = self._time_fn() + self.cooldown_error_s
                errors.append(f"{name}: {exc}")
            except ProviderError as exc:
                cooldown = self.cooldown_rate_limit_s if exc.is_rate_limit else self.cooldown_error_s
                self._last_errors[name] = str(exc)
                self._cooldown_until[name] = self._time_fn() + cooldown
                errors.append(f"{name}: {exc}")

        if saw_no_local_model:
            cloud_errors = [err for err in errors if not err.startswith("ollama:")]
            if cloud_errors:
                raise NoLocalModelError(f"no local model ({'; '.join(cloud_errors)})")
            raise NoLocalModelError("no local model")

        detail = "; ".join(errors) if errors else "no providers ready"
        raise ProviderError(f"All vision providers unavailable: {detail}", provider="router")

    async def aclose(self) -> None:
        """Close all registered provider clients."""
        for provider in self.providers.values():
            await provider.aclose()
