"""Application configuration loaded from environment variables and runtime overrides."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def parse_mask_regions(raw: str) -> list[tuple[float, float, float, float]]:
    """Parse semicolon-separated normalized mask boxes (x1,y1,x2,y2 in [0.0, 1.0])."""
    regions: list[tuple[float, float, float, float]] = []
    if not raw or not raw.strip():
        return regions

    for chunk in raw.split(";"):
        part = chunk.strip()
        if not part:
            continue
        coords = [float(item.strip()) for item in part.split(",")]
        if len(coords) != 4:
            raise ValueError(f"Mask region must have 4 comma-separated floats, got: {part!r}")
        x1, y1, x2, y2 = (max(0.0, min(1.0, c)) for c in coords)
        if x1 >= x2 or y1 >= y2:
            raise ValueError(f"Mask region requires x1 < x2 and y1 < y2, got: {part!r}")
        regions.append((x1, y1, x2, y2))

    return regions


class Settings(BaseSettings):
    """Runtime settings for the TeleWindow companion daemon."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Vision LLM fallback chain ($0 default, user-configurable)
    llm_fallback_chain: str = "gemini,groq,openrouter,ollama"

    # Cloud vision providers
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.8-flash"

    groq_api_key: str = ""
    groq_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"

    openrouter_api_key: str = ""
    openrouter_model: str = "openrouter/free"

    # Local Ollama fallback (6 GB VRAM safety controls)
    ollama_enabled: bool = True
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3-vl:4b"
    ollama_num_ctx: int = 4096
    ollama_keep_alive: str = "2m"
    ollama_max_image_width: int = 768
    ollama_allow_ambient: bool = False

    # Circuit breaker cooldowns and timeouts
    llm_cooldown_rate_limit_s: float = 180.0
    llm_cooldown_error_s: float = 60.0
    llm_cloud_timeout_s: float = 15.0
    llm_ollama_timeout_s: float = 35.0

    # Active live stream defaults
    default_stream_url: str = "https://www.youtube.com/watch?v=u7kCTaCX_J4"
    location_name: str = "JR Shinjuku Station South Exit, Tokyo"
    location_timezone: str = "Asia/Tokyo"

    # Local FastAPI server
    daemon_host: str = "127.0.0.1"
    daemon_port: int = 8765

    # Ambient observation and visual diff gate tuning
    check_interval_seconds: int = 240
    min_speak_cooldown_seconds: int = 900
    max_silence_minutes: int = 45
    diff_mad_threshold: float = 0.045
    diff_patch_threshold: float = 0.18
    mask_regions: str = "0.0,0.0,0.22,0.22;0.0,0.90,1.0,1.0"

    # Pipeline defaults
    hls_cache_ttl_seconds: int = 7200
    subprocess_timeout_seconds: float = Field(default=12.0, gt=0.0, le=12.0)
    snapshot_max_width: int = 1280

    def get_mask_regions(self) -> list[tuple[float, float, float, float]]:
        """Return parsed normalized mask rectangles."""
        return parse_mask_regions(self.mask_regions)

    def get_fallback_chain(self) -> list[str]:
        """Return ordered provider names from the configured fallback chain."""
        return [item.strip().lower() for item in self.llm_fallback_chain.split(",") if item.strip()]


_settings: Settings | None = None


def get_settings() -> Settings:
    """Return the cached singleton Settings instance."""
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def update_settings(**overrides: object) -> Settings:
    """Apply runtime overrides to the singleton Settings instance."""
    global _settings
    current = get_settings()
    _settings = current.model_copy(update=overrides)
    return _settings


def _format_env_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value).replace("\r", "").replace("\n", "")
    return text


def persist_env_updates(
    updates: dict[str, object],
    env_path: Path = Path(".env"),
    template_path: Path = Path(".env.example"),
) -> None:
    """Persist updated configuration values into the gitignored .env file."""
    if not updates:
        return

    env_map = {key.upper(): _format_env_value(val) for key, val in updates.items()}

    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif template_path.is_file():
        lines = template_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    seen: set[str] = set()
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _ = line.split("=", 1)
        clean_key = key.strip().upper()
        if clean_key in env_map:
            new_lines.append(f"{clean_key}={env_map[clean_key]}")
            seen.add(clean_key)
        else:
            new_lines.append(line)

    for key, value in env_map.items():
        if key not in seen:
            new_lines.append(f"{key}={value}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
