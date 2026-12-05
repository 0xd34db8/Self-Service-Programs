"""Prompt assembly, tolerant JSON extraction, and rolling scene memory."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from daemon.config import Settings
from daemon.llm.base import NoLocalModelError, ProviderError, VisionRequest
from daemon.llm.router import VisionRouter
from daemon.storage.db import CompanionStore

_DEFAULT_PROMPT_PATH = Path(__file__).resolve().parents[2] / "prompts" / "companion.md"
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class AmbientDecision:
    """Validated output from an ambient observation check."""

    should_speak: bool
    thought: str
    scene_summary: str
    provider: str = ""
    model: str = ""
    timestamp: str = ""


@dataclass(frozen=True)
class ChatReply:
    """Result from an interactive user chat turn."""

    reply: str
    provider: str
    model: str
    timestamp: str
    is_error: bool = False


def extract_ambient_json(raw_text: str) -> AmbientDecision:
    """Extract and validate ambient JSON defensively across varying vision models."""
    if not raw_text or not raw_text.strip():
        return AmbientDecision(should_speak=False, thought="", scene_summary="")

    candidates: list[str] = []
    for match in _FENCE_RE.findall(raw_text):
        if match.strip():
            candidates.append(match.strip())
    candidates.append(raw_text.strip())

    decoder = json.JSONDecoder()
    parsed: dict | None = None

    for candidate in candidates:
        idx = 0
        while True:
            start = candidate.find("{", idx)
            if start == -1:
                break
            try:
                obj, _ = decoder.raw_decode(candidate, start)
                if isinstance(obj, dict):
                    parsed = obj
                    break
            except json.JSONDecodeError:
                pass
            idx = start + 1
        if parsed is not None:
            break

    if parsed is None:
        return AmbientDecision(should_speak=False, thought="", scene_summary="")

    raw_speak = parsed.get("should_speak", False)
    if isinstance(raw_speak, str):
        should_speak = raw_speak.strip().lower() == "true"
    else:
        should_speak = bool(raw_speak)

    thought = str(parsed.get("thought") or "").strip()
    scene_summary = str(parsed.get("scene_summary") or "").strip()

    if should_speak and not thought:
        should_speak = False

    return AmbientDecision(
        should_speak=should_speak,
        thought=thought,
        scene_summary=scene_summary,
    )


def _format_local_time(tz_name: str) -> str:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M %Z")


def _format_recent_observations(observations: list[dict]) -> str:
    if not observations:
        return "- (No prior observations recorded yet.)"
    lines: list[str] = []
    for item in observations:
        ts = str(item.get("created_at") or "")
        summary = str(item.get("scene_summary") or "").strip()
        thought = str(item.get("thought") or "").strip()
        if thought:
            lines.append(f"- [{ts}] {summary} | Shared thought: \"{thought}\"")
        elif summary:
            lines.append(f"- [{ts}] {summary}")
    return "\n".join(lines) if lines else "- (No prior observations recorded yet.)"


class CompanionBrain:
    """Coordinates prompt context, LLM routing, JSON validation, and SQLite memory."""

    def __init__(
        self,
        *,
        router: VisionRouter,
        store: CompanionStore,
        settings: Settings,
        prompt_path: Path | None = None,
    ) -> None:
        self.router = router
        self.store = store
        self.settings = settings
        self.prompt_path = prompt_path or _DEFAULT_PROMPT_PATH

    def _load_template(self) -> str:
        if self.prompt_path.is_file():
            return self.prompt_path.read_text(encoding="utf-8")
        return (
            "You are observing {{LOCATION_NAME}} at {{LOCAL_TIME}} ({{TIMEZONE}}).\n"
            "Recent observations:\n{{RECENT_OBSERVATIONS}}"
        )

    async def build_system_prompt(self) -> str:
        """Assemble the companion system prompt with location, local time, and memory."""
        recent = await self.store.get_recent_observations(limit=20)
        template = self._load_template()
        return (
            template.replace("{{LOCATION_NAME}}", self.settings.location_name)
            .replace("{{LOCAL_TIME}}", _format_local_time(self.settings.location_timezone))
            .replace("{{TIMEZONE}}", self.settings.location_timezone)
            .replace("{{RECENT_OBSERVATIONS}}", _format_recent_observations(recent))
        )

    async def observe_ambient(self, image_bytes: bytes) -> AmbientDecision:
        """Evaluate the live frame in ambient mode and persist the resulting observation."""
        system_prompt = await self.build_system_prompt()
        user_prompt = (
            "Analyze the attached live camera frame using Mode 1 (Ambient Observation). "
            "Respond with ONE valid JSON object matching the required schema."
        )
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")

        try:
            response = await self.router.generate(
                VisionRequest(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    image_bytes=image_bytes,
                    mode="ambient",
                    temperature=0.25,
                )
            )
        except ProviderError:
            return AmbientDecision(
                should_speak=False,
                thought="",
                scene_summary="",
                timestamp=ts,
            )

        decision = extract_ambient_json(response.text)
        final_decision = AmbientDecision(
            should_speak=decision.should_speak,
            thought=decision.thought,
            scene_summary=decision.scene_summary,
            provider=response.provider,
            model=response.model,
            timestamp=ts,
        )

        await self.store.add_observation(
            should_speak=final_decision.should_speak,
            thought=final_decision.thought,
            scene_summary=final_decision.scene_summary,
            provider=final_decision.provider,
            model=final_decision.model,
            created_at=ts,
        )

        if final_decision.should_speak:
            await self.store.add_chat_message(
                role="ambient",
                content=final_decision.thought,
                provider=final_decision.provider,
                model=final_decision.model,
                created_at=ts,
            )

        return final_decision

    async def answer_chat(self, user_message: str, image_bytes: bytes) -> ChatReply:
        """Answer a direct user question grounded in the live frame and recent memory."""
        clean_msg = user_message.strip()
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await self.store.add_chat_message(role="user", content=clean_msg, created_at=ts)

        system_prompt = await self.build_system_prompt()
        user_prompt = (
            f"Mode 2 (Interactive Chat). User message: {clean_msg}\n"
            "Answer concisely in plain text based only on the live frame and recent window context."
        )

        try:
            response = await self.router.generate(
                VisionRequest(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    image_bytes=image_bytes,
                    mode="chat",
                    temperature=0.3,
                )
            )
        except NoLocalModelError as exc:
            reply_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            err_text = str(exc) or "no local model"
            await self.store.add_chat_message(
                role="assistant",
                content=err_text,
                provider="ollama",
                model="",
                is_error=True,
                created_at=reply_ts,
            )
            return ChatReply(
                reply=err_text,
                provider="ollama",
                model="",
                timestamp=reply_ts,
                is_error=True,
            )
        except ProviderError as exc:
            reply_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            err_msg = f"Unable to reach any configured vision provider ({exc})."
            await self.store.add_chat_message(
                role="assistant",
                content=err_msg,
                provider="router",
                model="",
                is_error=True,
                created_at=reply_ts,
            )
            return ChatReply(
                reply=err_msg,
                provider="router",
                model="",
                timestamp=reply_ts,
                is_error=True,
            )

        reply_ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        await self.store.add_chat_message(
            role="assistant",
            content=response.text,
            provider=response.provider,
            model=response.model,
            is_error=False,
            created_at=reply_ts,
        )
        return ChatReply(
            reply=response.text,
            provider=response.provider,
            model=response.model,
            timestamp=reply_ts,
            is_error=False,
        )
