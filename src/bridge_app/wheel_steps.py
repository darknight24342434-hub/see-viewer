"""Turn wheel events into whole "next/previous item" steps.

Shared by the Lightbox, the main-window preview and the native HDR window so every
image screen answers the wheel the same way: one detent (120 angle units, or 40
touchpad pixels) is one image; high-resolution wheels accumulate; momentum is
ignored; horizontal scrolls do nothing.
"""
from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt

ANGLE_PER_STEP = 120
PIXELS_PER_STEP = 40


class WheelSteps:
    def __init__(self) -> None:
        self.remainder = 0
        self.unit = ""

    def reset(self) -> None:
        self.remainder = 0
        self.unit = ""

    def feed(self, event: Any, *, active: bool = True) -> int:
        """Return signed item steps for `event`: positive = next (wheel down)."""
        phase = event.phase()
        if phase == Qt.ScrollPhase.ScrollBegin:
            self.reset()
        if phase == Qt.ScrollPhase.ScrollMomentum:
            self.reset()
            return 0
        angle = event.angleDelta()
        pixels = event.pixelDelta()
        if not angle.isNull():
            delta, unit, threshold = angle.y(), "angle", ANGLE_PER_STEP
            if abs(angle.x()) > abs(delta):
                delta = 0
        else:
            delta, unit, threshold = pixels.y(), "pixel", PIXELS_PER_STEP
            if abs(pixels.x()) > abs(delta):
                delta = 0
        steps = 0
        if delta and active:
            if self.unit != unit:
                self.reset()
                self.unit = unit
            self.remainder += delta
            whole = abs(self.remainder) // threshold
            if whole:
                signed = whole if self.remainder > 0 else -whole
                self.remainder -= signed * threshold
                steps = -signed  # wheel up (positive delta) means previous
        if phase == Qt.ScrollPhase.ScrollEnd:
            self.reset()
        return steps
