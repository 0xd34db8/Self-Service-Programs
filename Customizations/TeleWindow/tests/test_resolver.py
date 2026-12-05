"""Unit tests for cached yt-dlp HLS resolution and async ffmpeg frame capture."""

from __future__ import annotations

import asyncio
import io
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image
import pytest

from daemon.stream.grabber import FrameGrabber, FrameGrabberError
from daemon.stream.resolver import StreamResolver, StreamResolverError


def _make_jpeg_bytes(width: int = 1920, height: int = 1080, color: tuple[int, int, int] = (40, 90, 140)) -> bytes:
    img = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeProcess:
    def __init__(
        self,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        delay: float = 0.0,
    ) -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self._delay = delay
        self.killed = False
        self.waited = False
        self.received_input: bytes | None = None

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        self.received_input = input
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.waited = True
        return -9


async def test_resolver_caches_for_two_hours_and_refreshes_on_expiry() -> None:
    clock = _FakeClock()
    calls: list[tuple[str, ...]] = []
    manifest_counter = 0

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        nonlocal manifest_counter
        calls.append(cmd)
        manifest_counter += 1
        return _FakeProcess(
            returncode=0,
            stdout=f"https://manifest.example.com/live_{manifest_counter}.m3u8\n".encode(),
        )

    resolver = StreamResolver(ttl_seconds=7200.0, timeout_seconds=10.0, yt_dlp_bin="yt-dlp", time_fn=clock)

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        url_1 = await resolver.resolve("https://www.youtube.com/watch?v=u7kCTaCX_J4")
        clock.advance(3600.0)
        url_2 = await resolver.resolve("https://www.youtube.com/watch?v=u7kCTaCX_J4")
        clock.advance(3601.0)
        url_3 = await resolver.resolve("https://www.youtube.com/watch?v=u7kCTaCX_J4")

    assert url_1 == "https://manifest.example.com/live_1.m3u8"
    assert url_2 == url_1
    assert url_3 == "https://manifest.example.com/live_2.m3u8"
    assert len(calls) == 2
    assert calls[0][0] == "yt-dlp"


async def test_resolver_invalidate_clears_cache() -> None:
    calls = 0

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        nonlocal calls
        calls += 1
        return _FakeProcess(returncode=0, stdout=f"https://manifest.example.com/v{calls}.m3u8\n".encode())

    resolver = StreamResolver(ttl_seconds=7200.0, yt_dlp_bin="yt-dlp")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        first = await resolver.resolve("https://www.youtube.com/watch?v=abc123")
        resolver.invalidate("https://www.youtube.com/watch?v=abc123")
        second = await resolver.resolve("https://www.youtube.com/watch?v=abc123")

    assert first != second
    assert calls == 2


async def test_resolver_timeout_kills_process() -> None:
    hanging_proc = _FakeProcess(delay=1.0)

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        return hanging_proc

    resolver = StreamResolver(timeout_seconds=0.05, yt_dlp_bin="yt-dlp")
    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        with pytest.raises(StreamResolverError, match="timed out"):
            await resolver.resolve("https://www.youtube.com/watch?v=slow")

    assert hanging_proc.killed is True
    assert hanging_proc.waited is True


async def test_grabber_fetches_only_last_hls_segment() -> None:
    requested_urls: list[str] = []
    sample_1080p = _make_jpeg_bytes(width=1920, height=1080)

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if str(request.url).endswith("index.m3u8"):
            playlist = (
                "#EXTM3U\n"
                "#EXT-X-TARGETDURATION:1\n"
                "#EXTINF:1.0,\n"
                "https://cdn.example.com/seg_1.ts\n"
                "#EXTINF:1.0,\n"
                "https://cdn.example.com/seg_2.ts\n"
                "#EXTINF:1.0,\n"
                "seg_3.ts\n"
            )
            return httpx.Response(200, text=playlist)
        if str(request.url) == "https://manifest.example.com/hls/seg_3.ts":
            return httpx.Response(200, content=b"FAKE_TS_BYTES_LATEST")
        return httpx.Response(404)

    resolver = AsyncMock(spec=StreamResolver)
    resolver.resolve.return_value = "https://manifest.example.com/hls/index.m3u8"

    captured_stdin: list[bytes | None] = []

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        proc = _FakeProcess(returncode=0, stdout=sample_1080p)
        original_communicate = proc.communicate

        async def wrapped_communicate(input: bytes | None = None) -> tuple[bytes, bytes]:
            captured_stdin.append(input)
            return await original_communicate(input=input)

        proc.communicate = wrapped_communicate  # type: ignore[method-assign]
        return proc

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        grabber = FrameGrabber(
            resolver=resolver,
            default_stream_url="https://www.youtube.com/watch?v=live123",
            ffmpeg_bin="ffmpeg",
            http_client=client,
        )
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            frame = await grabber.grab_frame()

    assert requested_urls == [
        "https://manifest.example.com/hls/index.m3u8",
        "https://manifest.example.com/hls/seg_3.ts",
    ]
    assert captured_stdin == [b"FAKE_TS_BYTES_LATEST"]
    assert frame.width == 1280
    assert frame.height == 720


async def test_grabber_invalidates_and_retries_once_on_ffmpeg_nonzero_exit() -> None:
    sample_1080p = _make_jpeg_bytes(width=1920, height=1080)
    yt_calls = 0
    manifest_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "index.m3u8" in url:
            manifest_requests.append(url)
            tag = "1" if "token_1" in url else "2"
            return httpx.Response(200, text=f"#EXTM3U\n#EXTINF:1.0,\nhttps://cdn.example.com/seg_{tag}.ts\n")
        if url.endswith("seg_1.ts"):
            return httpx.Response(200, content=b"BAD_TS")
        if url.endswith("seg_2.ts"):
            return httpx.Response(200, content=b"GOOD_TS")
        return httpx.Response(404)

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        nonlocal yt_calls
        if cmd[0] == "yt-dlp":
            yt_calls += 1
            return _FakeProcess(
                returncode=0,
                stdout=f"https://manifest.example.com/token_{yt_calls}/index.m3u8\n".encode(),
            )
        return _FakeProcess(returncode=0, stdout=sample_1080p)

    # First ffmpeg invocation fails; second succeeds
    ffmpeg_rc_iter = iter([1, 0])

    async def fake_exec_with_retry(*cmd: str, **kwargs: object) -> _FakeProcess:
        if cmd[0] == "yt-dlp":
            return await fake_exec(*cmd, **kwargs)
        rc = next(ffmpeg_rc_iter)
        if rc != 0:
            return _FakeProcess(returncode=rc, stderr=b"Invalid data found when processing input")
        return _FakeProcess(returncode=0, stdout=sample_1080p)

    resolver = StreamResolver(ttl_seconds=7200.0, yt_dlp_bin="yt-dlp")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        grabber = FrameGrabber(
            resolver=resolver,
            default_stream_url="https://www.youtube.com/watch?v=live123",
            ffmpeg_bin="ffmpeg",
            timeout_seconds=10.0,
            default_max_width=1280,
            http_client=client,
        )
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec_with_retry):
            frame = await grabber.grab_frame()

    assert yt_calls == 2
    assert manifest_requests == [
        "https://manifest.example.com/token_1/index.m3u8",
        "https://manifest.example.com/token_2/index.m3u8",
    ]
    assert frame.width == 1280
    assert frame.height == 720
    assert frame.manifest_url == "https://manifest.example.com/token_2/index.m3u8"


async def test_grabber_timeout_kills_ffmpeg_process() -> None:
    hanging_ffmpeg = _FakeProcess(delay=1.0)
    resolver = AsyncMock(spec=StreamResolver)
    resolver.resolve.return_value = "https://manifest.example.com/live.m3u8"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("live.m3u8"):
            return httpx.Response(200, text="#EXTM3U\n#EXTINF:1.0,\nhttps://cdn.example.com/seg.ts\n")
        return httpx.Response(200, content=b"SEG_BYTES")

    async def fake_exec(*cmd: str, **kwargs: object) -> _FakeProcess:
        return hanging_ffmpeg

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        grabber = FrameGrabber(
            resolver=resolver,
            default_stream_url="https://www.youtube.com/watch?v=live123",
            ffmpeg_bin="ffmpeg",
            timeout_seconds=0.05,
            http_client=client,
        )
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            with pytest.raises(FrameGrabberError, match="timed out"):
                await grabber.grab_frame()

    assert hanging_ffmpeg.killed is True
    assert hanging_ffmpeg.waited is True
