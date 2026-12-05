"""Async ffmpeg single-frame capture with fast HLS tail-segment fetching and Pillow resize."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import re
import shutil
import time
from urllib.parse import urljoin

import httpx
from PIL import Image

from daemon.stream.resolver import StreamResolver, _kill_process

_EXT_X_MAP_RE = re.compile(r'#EXT-X-MAP:.*?URI="([^"]+)"')


class FrameGrabberError(RuntimeError):
    """Raised when ffmpeg or HLS fetching fails to capture or decode a frame."""


class _FFmpegExitError(FrameGrabberError):
    """Internal error indicating a retryable HLS fetch or ffmpeg exit failure."""


@dataclass(frozen=True)
class CapturedFrame:
    """Single captured JPEG frame and capture metadata."""

    jpeg_bytes: bytes
    width: int
    height: int
    stream_url: str
    manifest_url: str
    captured_at: float
    elapsed_ms: float


def _normalize_jpeg(raw_bytes: bytes, max_width: int) -> tuple[bytes, int, int]:
    """Convert raw image bytes to RGB JPEG resized proportionally to <= max_width."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgb = img.convert("RGB")
            if max_width > 0 and rgb.width > max_width:
                new_height = max(1, round(rgb.height * (max_width / rgb.width)))
                rgb = rgb.resize((max_width, new_height), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=85, optimize=True)
            return out.getvalue(), rgb.width, rgb.height
    except Exception as exc:
        raise FrameGrabberError(f"Failed to decode captured frame: {exc}") from exc


def _extract_non_comment_lines(playlist_text: str) -> list[str]:
    return [line.strip() for line in playlist_text.splitlines() if line.strip() and not line.strip().startswith("#")]


class FrameGrabber:
    """Captures single JPEG frames from a live HLS stream via tail-segment fetch + async ffmpeg."""

    def __init__(
        self,
        resolver: StreamResolver,
        default_stream_url: str,
        ffmpeg_bin: str | None = None,
        timeout_seconds: float = 12.0,
        default_max_width: int = 1280,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if timeout_seconds <= 0 or timeout_seconds > 12.0:
            raise ValueError("timeout_seconds must be within (0, 12.0]")
        self.resolver = resolver
        self.default_stream_url = default_stream_url
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
        self.timeout_seconds = float(timeout_seconds)
        self.default_max_width = int(default_max_width)
        self._owns_http_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.timeout_seconds,
        )

    async def aclose(self) -> None:
        """Close the owned async HTTP client."""
        if self._owns_http_client:
            await self._http_client.aclose()

    async def grab_frame(
        self,
        stream_url: str | None = None,
        max_width: int | None = None,
    ) -> CapturedFrame:
        """Capture and normalize a single live frame, refreshing expired manifests once."""
        target_url = (stream_url or self.default_stream_url).strip()
        if not target_url:
            raise ValueError("stream_url must not be empty")

        target_max_width = self.default_max_width if max_width is None else int(max_width)
        start = time.monotonic()

        manifest_url = await self.resolver.resolve(target_url)
        try:
            raw_bytes = await self._capture_raw_frame(manifest_url)
        except _FFmpegExitError:
            self.resolver.invalidate(target_url)
            manifest_url = await self.resolver.resolve(target_url, force_refresh=True)
            raw_bytes = await self._capture_raw_frame(manifest_url)

        jpeg_bytes, width, height = _normalize_jpeg(raw_bytes, target_max_width)
        elapsed_ms = (time.monotonic() - start) * 1000.0
        return CapturedFrame(
            jpeg_bytes=jpeg_bytes,
            width=width,
            height=height,
            stream_url=target_url,
            manifest_url=manifest_url,
            captured_at=time.time(),
            elapsed_ms=elapsed_ms,
        )

    async def _get_bytes(self, url: str, label: str) -> tuple[bytes, str]:
        try:
            resp = await self._http_client.get(url)
        except httpx.HTTPError as exc:
            raise _FFmpegExitError(f"{label} request failed: {exc}") from exc

        if resp.status_code != 200 or not resp.content:
            raise _FFmpegExitError(f"{label} returned HTTP {resp.status_code}")

        return resp.content, str(resp.url)

    async def _fetch_latest_hls_segment(self, manifest_url: str) -> bytes:
        raw_playlist, base_url = await self._get_bytes(manifest_url, "HLS manifest")
        playlist_text = raw_playlist.decode("utf-8", errors="replace")

        if "#EXT-X-STREAM-INF" in playlist_text:
            variants = _extract_non_comment_lines(playlist_text)
            if not variants:
                raise _FFmpegExitError("HLS master playlist contains no variants")
            variant_url = urljoin(base_url, variants[-1])
            raw_playlist, base_url = await self._get_bytes(variant_url, "HLS variant playlist")
            playlist_text = raw_playlist.decode("utf-8", errors="replace")

        init_bytes = b""
        map_matches = _EXT_X_MAP_RE.findall(playlist_text)
        if map_matches:
            map_url = urljoin(base_url, map_matches[-1])
            init_bytes, _ = await self._get_bytes(map_url, "HLS init segment")

        segments = _extract_non_comment_lines(playlist_text)
        if not segments:
            raise _FFmpegExitError("HLS media playlist contains no segments")

        segment_url = urljoin(base_url, segments[-1])
        segment_bytes, _ = await self._get_bytes(segment_url, "HLS media segment")
        return init_bytes + segment_bytes

    async def _capture_raw_frame(self, manifest_url: str) -> bytes:
        segment_bytes = await self._fetch_latest_hls_segment(manifest_url)
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            "pipe:0",
            "-frames:v",
            "1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "3",
            "pipe:1",
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise FrameGrabberError(f"ffmpeg executable not found: {self.ffmpeg_bin}") from exc

        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=segment_bytes),
                timeout=self.timeout_seconds,
            )
        except asyncio.TimeoutError as exc:
            await _kill_process(proc)
            raise FrameGrabberError(
                f"ffmpeg timed out after {self.timeout_seconds:.1f}s"
            ) from exc

        if proc.returncode != 0 or not stdout:
            err_msg = stderr.decode("utf-8", errors="replace").strip()
            raise _FFmpegExitError(
                f"ffmpeg exited with code {proc.returncode}: {err_msg or 'empty frame output'}"
            )

        return stdout
