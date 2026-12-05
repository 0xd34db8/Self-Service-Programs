"""Unit tests for the masked grayscale MAD + P95 patch visual diff gate."""

from __future__ import annotations

import io

from PIL import Image, ImageDraw

from daemon.config import parse_mask_regions
from daemon.vision.diff_gate import VisualDiffGate


DEFAULT_MASKS = parse_mask_regions("0.0,0.0,0.22,0.22;0.0,0.90,1.0,1.0")


def _encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def _base_scene(width: int = 320, height: int = 180, bg: int = 60) -> Image.Image:
    return Image.new("RGB", (width, height), color=(bg, bg, bg))


def test_masked_clock_and_ticker_changes_do_not_trigger() -> None:
    frame_a = _base_scene()
    frame_b = _base_scene()

    # Draw bright ticking clock inside top-left mask (0.0..0.22, 0.0..0.22)
    # and scrolling ticker inside bottom mask (0.0..1.0, 0.90..1.0)
    draw = ImageDraw.Draw(frame_b)
    draw.rectangle([4, 4, 60, 32], fill=(255, 255, 255))
    draw.rectangle([10, 165, 310, 178], fill=(240, 240, 240))

    gate = VisualDiffGate(
        mad_threshold=0.045,
        patch_threshold=0.18,
        mask_regions=DEFAULT_MASKS,
    )
    result = gate.compare(_encode_png(frame_a), _encode_png(frame_b))

    assert result.should_trigger is False
    assert result.mad == 0.0
    assert result.p95_patch == 0.0
    assert result.reason == "below_threshold"


def test_global_scene_shift_triggers_via_mad() -> None:
    frame_a = _base_scene(bg=40)
    frame_b = _base_scene(bg=120)

    gate = VisualDiffGate(
        mad_threshold=0.045,
        patch_threshold=0.18,
        mask_regions=DEFAULT_MASKS,
    )
    result = gate.compare(frame_a, frame_b)

    assert result.should_trigger is True
    assert result.mad > 0.25
    assert "mad" in result.reason


def test_localized_patch_shift_triggers_via_p95_without_global_mad() -> None:
    frame_a = _base_scene(bg=50)
    frame_b = _base_scene(bg=50)

    # Modify a 100x40 block (10 patches of 20x20 out of 144 total patches)
    # outside masked regions so global MAD stays < 0.045 while P95 patch > 0.18.
    draw = ImageDraw.Draw(frame_b)
    draw.rectangle([120, 40, 219, 79], fill=(160, 160, 160))

    gate = VisualDiffGate(
        mad_threshold=0.045,
        patch_threshold=0.18,
        mask_regions=DEFAULT_MASKS,
    )
    result = gate.compare(frame_a, frame_b)

    assert result.mad < 0.045
    assert result.p95_patch >= 0.18
    assert result.should_trigger is True
    assert result.reason == "p95_patch"


def test_stateful_evaluate_sequence() -> None:
    gate = VisualDiffGate(
        mad_threshold=0.045,
        patch_threshold=0.18,
        mask_regions=DEFAULT_MASKS,
    )

    f1 = _base_scene(bg=60)
    f2_clock_only = _base_scene(bg=60)
    ImageDraw.Draw(f2_clock_only).rectangle([6, 6, 55, 30], fill=(255, 255, 255))

    f3_real_event = _base_scene(bg=60)
    ImageDraw.Draw(f3_real_event).rectangle([100, 40, 239, 119], fill=(220, 220, 220))

    r1 = gate.evaluate(f1)
    assert r1.should_trigger is True
    assert r1.is_first_frame is True

    r2 = gate.evaluate(f2_clock_only)
    assert r2.should_trigger is False
    assert r2.is_first_frame is False

    r3 = gate.evaluate(f3_real_event)
    assert r3.should_trigger is True
    assert r3.is_first_frame is False
