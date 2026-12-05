"""Cached yt-dlp HLS manifest resolver with strict subprocess hygiene."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
import time


class StreamResolverError(RuntimeError):
    """Raised when yt-dlp fails to resolve a live stream manifest URL."""


@dataclass(frozen=True)
class CachedStreamUrl:
    """In-memory cached HLS manifest entry."""

    stream_url: str
    manifest_url: str
    resolved_at: float
    expires_at: float


def _default_yt_dlp_bin() -> str:
    """Locate yt-dlp executable in PATH or current Python environment."""
    from_path = shutil.which("yt-dlp")
    if from_path:
        return from_path

    exe_dir = Path(sys.executable).resolve().parent
    for candidate_name in ("yt-dlp.exe", "yt-dlp"):
        candidate = exe_dir / candidate_name
        if candidate.is_file():
            return str(candidate)

    return "yt-dlp"


async def _kill_process(proc: asyncio.subprocess.Process) -> None:
    """Terminate a timed-out subprocess cleanly without leaving zombies."""
    try:
        proc.kill()
    except ProcessLookupError:
        return
    await proc.wait()


class StreamResolver:
    """Resolves YouTube Live page URLs to HLS manifest URLs with a 2-hour TTL cache."""

    def __init__(
        self,
        ttl_seconds: float = 7200.0,
        timeout_seconds: float = 12.0,
        yt_dlp_bin: str | None = None,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_seconds <= 0 or timeout_seconds > 12.0:
            raise ValueError("timeout_seconds must be within (0, 12.0]")
        self.ttl_seconds = float(ttl_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self.yt_dlp_bin = yt_dlp_bin or _default_yt_dlp_bin()
        self._time_fn = time_fn
        self._cache: dict[str, CachedStreamUrl] = {}
        self._lock = asyncio.Lock()

    def invalidate(self, stream_url: str | None = None) -> None:
        """Evict a specific cached stream URL or clear all cached entries."""
        if stream_url is None:
            self._cache.clear()
            return
        self._cache.pop(stream_url.strip(), None)

    def get_cached(self, stream_url: str) -> CachedStreamUrl | None:
        """Return a non-expired cached entry if present."""
        key = stream_url.strip()
        entry = self._cache.get(key)
        if entry is None:
            return None
        if self._time_fn() >= entry.expires_at:
            self._cache.pop(key, None)
            return None
        return entry

    async def resolve(self, stream_url: str, force_refresh: bool = False) -> str:
        """Resolve a live stream URL to a playable HLS manifest URL."""
        key = stream_url.strip()
        if not key:
            raise ValueError("stream_url must not be empty")

        if not force_refresh:
            cached = self.get_cached(key)
            if cached is not None:
                return cached.manifest_url

        async with self._lock:
            if not force_refresh:
                cached = self.get_cached(key)
                if cached is not None:
                    return cached.manifest_url

            manifest_url = await self._fetch_manifest_url(key)
            now = self._time_fn()
            self._cache[key] = CachedStreamUrl(
                stream_url=key,
                manifest_url=manifest_url,
                resolved_at=now,
                expires_at=now + self.ttl_seconds,
            )
            return manifest_url

    async def _fetch_manifest_url(self, stream_url: str) -> str:
        cmd = [
            self.yt_dlp_bin,
            "-g",
            "-f",
            "bv*[height<=720][protocol^=m3u8]/bv*[height<=720]/b[height<=720]/bv*/b",
            "--no-playlist",
            "--no-warnings",
            stream_url,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise StreamResolverError(f"yt-dlp executable not found: {self.yt_dlp_bin}") from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            await _kill_process(proc)
            raise StreamResolverError(
                f"yt-dlp timed out after {self.timeout_seconds:.1f}s for {stream_url}"
            ) from exc

        if proc.returncode != 0:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise StreamResolverError(
                f"yt-dlp exited with code {proc.returncode}: {err_msg or 'unknown error'}"
            )

        lines = [line.strip() for line in stdout.decode("utf-8", errors="replace").splitlines() if line.strip()]
        if not lines or not lines[0].startswith(("http://", "https://")):
            raise StreamResolverError(f"yt-dlp returned invalid manifest URL for {stream_url}")

        return lines[0]
