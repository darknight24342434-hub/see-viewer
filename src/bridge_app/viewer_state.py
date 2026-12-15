"""Named viewer intent and physical-pixel zoom, independent of Qt matrices."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

FIT_MODES = frozenset({"fit", "fit_width", "fit_height"})
MODES = FIT_MODES | {"actual", "manual"}
MIN_ZOOM = 0.01
MAX_ZOOM = 64.0


def bounded_zoom(value: float) -> float:
    return max(MIN_ZOOM, min(MAX_ZOOM, value))


@dataclass
class ViewerState:
    mode: str = "fit"
    zoom_locked: bool = False
    physical_zoom: float = 1.0

    @classmethod
    def from_settings(cls, data: dict[str, Any]) -> "ViewerState":
        mode = data.get("viewer_mode", "fit")
        locked = data.get("viewer_zoom_locked", False)
        zoom = data.get("viewer_physical_zoom", 1.0)
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError("viewer_mode 無效")
        if not isinstance(locked, bool):
            raise ValueError("viewer_zoom_locked 必須是布林值")
        if isinstance(zoom, bool) or not isinstance(zoom, (int, float)) or not MIN_ZOOM <= zoom <= MAX_ZOOM or not math.isfinite(zoom):
            raise ValueError("viewer_physical_zoom 必須介於 0.01 與 64")
        if mode == "actual" and zoom != 1.0:
            raise ValueError("原寸模式的 viewer_physical_zoom 必須是 1")
        return cls(mode, locked, float(zoom))

    def settings(self) -> dict[str, Any]:
        return {
            "viewer_mode": self.mode,
            "viewer_zoom_locked": self.zoom_locked,
            "viewer_physical_zoom": self.physical_zoom,
        }
