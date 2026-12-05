"""Visual change gate using masked grayscale MAD and P95 patch delta."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import io
import math

import numpy as np
from PIL import Image


@dataclass(frozen=True)
class DiffResult:
    """Outcome of comparing a frame against a baseline frame."""

    should_trigger: bool
    mad: float
    p95_patch: float
    reason: str
    is_first_frame: bool = False


class VisualDiffGate:
    """Detects meaningful outdoor changes while ignoring masked clocks and logos."""

    def __init__(
        self,
        mad_threshold: float = 0.045,
        patch_threshold: float = 0.18,
        mask_regions: Sequence[tuple[float, float, float, float]] = (),
        analysis_size: tuple[int, int] = (320, 180),
        grid_shape: tuple[int, int] = (16, 9),
    ) -> None:
        width, height = analysis_size
        cols, rows = grid_shape
        if width % cols != 0 or height % rows != 0:
            raise ValueError("analysis_size must be evenly divisible by grid_shape")

        self.mad_threshold = float(mad_threshold)
        self.patch_threshold = float(patch_threshold)
        self.mask_regions = list(mask_regions)
        self.analysis_size = (int(width), int(height))
        self.grid_shape = (int(cols), int(rows))
        self._reference_luma: np.ndarray | None = None

    def reset(self) -> None:
        """Clear the stored reference frame."""
        self._reference_luma = None

    def _to_masked_luma(self, frame: bytes | Image.Image) -> tuple[np.ndarray, np.ndarray]:
        width, height = self.analysis_size

        if isinstance(frame, (bytes, bytearray)):
            with Image.open(io.BytesIO(frame)) as img:
                gray = img.convert("L").resize((width, height), Image.Resampling.BILINEAR)
                luma = np.asarray(gray, dtype=np.float32) / 255.0
        elif isinstance(frame, Image.Image):
            gray = frame.convert("L").resize((width, height), Image.Resampling.BILINEAR)
            luma = np.asarray(gray, dtype=np.float32) / 255.0
        else:
            raise TypeError(f"Unsupported frame type: {type(frame).__name__}")

        # Make writable copy before masking
        luma = luma.copy()
        unmasked = np.ones((height, width), dtype=bool)

        for x1, y1, x2, y2 in self.mask_regions:
            cx1, cy1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
            cx2, cy2 = max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))
            xs = max(0, min(width, math.floor(cx1 * width)))
            xe = max(0, min(width, math.ceil(cx2 * width)))
            ys = max(0, min(height, math.floor(cy1 * height)))
            ye = max(0, min(height, math.ceil(cy2 * height)))
            if xe > xs and ye > ys:
                luma[ys:ye, xs:xe] = 0.0
                unmasked[ys:ye, xs:xe] = False

        return luma, unmasked

    def _compute_metrics(self, diff: np.ndarray, unmasked: np.ndarray) -> DiffResult:
        cols, rows = self.grid_shape
        height, width = diff.shape
        patch_h = height // rows
        patch_w = width // cols

        mad = float(np.mean(diff[unmasked])) if np.any(unmasked) else float(np.mean(diff))
        patch_means = diff.reshape(rows, patch_h, cols, patch_w).mean(axis=(1, 3))
        p95_patch = float(np.percentile(patch_means, 95))

        mad_hit = mad >= self.mad_threshold
        patch_hit = p95_patch >= self.patch_threshold
        should_trigger = mad_hit or patch_hit

        if mad_hit and patch_hit:
            reason = "mad+p95_patch"
        elif mad_hit:
            reason = "mad"
        elif patch_hit:
            reason = "p95_patch"
        else:
            reason = "below_threshold"

        return DiffResult(
            should_trigger=should_trigger,
            mad=mad,
            p95_patch=p95_patch,
            reason=reason,
            is_first_frame=False,
        )

    def compare(self, frame_a: bytes | Image.Image, frame_b: bytes | Image.Image) -> DiffResult:
        """Compare two frames without mutating internal reference state."""
        luma_a, unmasked = self._to_masked_luma(frame_a)
        luma_b, _ = self._to_masked_luma(frame_b)
        diff = np.abs(luma_b - luma_a)
        return self._compute_metrics(diff, unmasked)

    def evaluate(self, frame: bytes | Image.Image) -> DiffResult:
        """Evaluate a new frame against the stored baseline and update on trigger."""
        luma, unmasked = self._to_masked_luma(frame)
        if self._reference_luma is None:
            self._reference_luma = luma
            return DiffResult(
                should_trigger=True,
                mad=1.0,
                p95_patch=1.0,
                reason="initial_frame",
                is_first_frame=True,
            )

        diff = np.abs(luma - self._reference_luma)
        result = self._compute_metrics(diff, unmasked)
        if result.should_trigger:
            self._reference_luma = luma
        return result
