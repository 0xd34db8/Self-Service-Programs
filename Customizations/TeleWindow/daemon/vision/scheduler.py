"""Periodic ambient observation scheduler with cooldowns, mute, and quiet hours."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
import time
from typing import Any
from zoneinfo import ZoneInfo

from daemon.config import Settings
from daemon.llm.brain import AmbientDecision, CompanionBrain
from daemon.stream.grabber import FrameGrabber, FrameGrabberError
from daemon.stream.resolver import StreamResolverError
from daemon.vision.diff_gate import VisualDiffGate


class AmbientScheduler:
    """Runs periodic visual diff checks and dispatches ambient observations."""

    def __init__(
        self,
        *,
        grabber: FrameGrabber,
        diff_gate: VisualDiffGate,
        brain: CompanionBrain,
        settings: Settings,
        broadcast_fn: Callable[[AmbientDecision], Awaitable[None]] | None = None,
        quiet_hours: tuple[int, int] | None = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.grabber = grabber
        self.diff_gate = diff_gate
        self.brain = brain
        self.settings = settings
        self.broadcast_fn = broadcast_fn
        self.quiet_hours = quiet_hours
        self._time_fn = time_fn

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._mute_until: float = 0.0
        self._last_spoke_at: float = 0.0
        self._last_check_at: float = 0.0

    def mute_for(self, minutes: int = 60) -> float:
        """Mute ambient observations for `minutes` (0 unmutes immediately)."""
        if minutes <= 0:
            self._mute_until = 0.0
            return 0.0
        self._mute_until = self._time_fn() + (minutes * 60.0)
        return float(minutes * 60.0)

    def is_muted(self) -> bool:
        return self._time_fn() < self._mute_until

    def _in_quiet_hours(self) -> bool:
        if self.quiet_hours is None:
            return False
        start_hr, end_hr = self.quiet_hours
        try:
            hour = datetime.now(ZoneInfo(self.settings.location_timezone)).hour
        except Exception:
            hour = datetime.now().hour
        if start_hr <= end_hr:
            return start_hr <= hour < end_hr
        return hour >= start_hr or hour < end_hr

    def get_status(self) -> dict[str, Any]:
        now = self._time_fn()
        mute_rem = max(0.0, self._mute_until - now)
        return {
            "running": self._task is not None and not self._task.done(),
            "muted": mute_rem > 0.0,
            "mute_remaining_s": round(mute_rem, 1),
            "check_interval_seconds": self.settings.check_interval_seconds,
            "min_speak_cooldown_seconds": self.settings.min_speak_cooldown_seconds,
        }

    async def run_once(self, force: bool = False) -> AmbientDecision | None:
        """Run one capture -> diff gate -> LLM observation cycle."""
        now = self._time_fn()
        self._last_check_at = now

        if not force and (self.is_muted() or self._in_quiet_hours()):
            return None

        try:
            frame = await self.grabber.grab_frame(stream_url=self.settings.default_stream_url)
        except (StreamResolverError, FrameGrabberError):
            return None

        diff = self.diff_gate.evaluate(frame.jpeg_bytes)
        silence_elapsed = (now - self._last_spoke_at) if self._last_spoke_at > 0 else 0.0
        heartbeat_due = silence_elapsed >= (self.settings.max_silence_minutes * 60.0)

        if not force and not diff.should_trigger and not heartbeat_due:
            return None

        decision = await self.brain.observe_ambient(frame.jpeg_bytes)
        if not decision.should_speak:
            return decision

        cooldown_active = (
            self._last_spoke_at > 0
            and (now - self._last_spoke_at) < self.settings.min_speak_cooldown_seconds
        )
        if not force and cooldown_active:
            return AmbientDecision(
                should_speak=False,
                thought=decision.thought,
                scene_summary=decision.scene_summary,
                provider=decision.provider,
                model=decision.model,
                timestamp=decision.timestamp,
            )

        self._last_spoke_at = now
        if self.broadcast_fn is not None:
            await self.broadcast_fn(decision)
        return decision

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=float(self.settings.check_interval_seconds),
                )
            except asyncio.TimeoutError:
                await self.run_once(force=False)

    def start(self) -> None:
        """Start the periodic ambient polling background task."""
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="ambient-scheduler")

    async def stop(self) -> None:
        """Stop the periodic background task gracefully."""
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
