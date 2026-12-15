"""Read-only iPhone metadata and identifier-based Live Photo pairing."""
from __future__ import annotations

import functools
import json
from pathlib import Path

from PIL import Image, TiffImagePlugin

from .formats import HEIF_EXTS, classify
from .iphone_metadata import apple_content_identifier, video_summary


def fingerprint(path: Path) -> tuple:
    stat = path.stat()
    return str(path.resolve()), stat.st_size, stat.st_mtime_ns


def media_details(path: Path, *, cancel_event=None) -> dict:
    try:
        if cancel_event is not None and cancel_event.is_set():
            return {}
        key = fingerprint(path)
        if classify(path).group == "video":
            # Cancellation is deliberately not part of the cache key.
            return probe_video(path, cancel_event=cancel_event)
        return dict(_still_details(*key))
    except (OSError, ValueError):
        return {}


@functools.lru_cache(maxsize=256)
def _still_details(filename: str, size: int, modified: int) -> dict:
    path = Path(filename)
    if path.suffix.lower() not in HEIF_EXTS | {".jpg", ".jpeg", ".dng"}:
        return {}
    result = {"kind": "still", "content_identifier": None, "hdr": False, "proraw": False}
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            result["camera"] = str(exif.get(272, ""))
            result["content_identifier"] = apple_content_identifier(exif.get_ifd(34665).get(37500, b""))
            aux = image.info.get("aux", {})
            result["gain_map"] = any("hdrgainmap" in key.lower() or "21496" in key for key in aux)
            nclx = image.info.get("nclx_profile", {})
            transfer = nclx.get("transfer_characteristics") if isinstance(nclx, dict) else None
            result["hdr"] = result["gain_map"] or transfer in (16, 18)
            result["transfer"] = {16: "smpte2084", 18: "arib-std-b67"}.get(transfer, "")
            if path.suffix.lower() == ".dng":
                # An iPhone DNG alone is not proof of ProRAW: inspect its linear raw IFD.
                tags = image.tag_v2
                apple = str(tags.get(271, "")).strip() == "Apple" and "iPhone" in str(tags.get(272, ""))
                linear = tags.get(262) == 34892
                raw_dimensions = (int(tags.get(256, 0)), int(tags.get(257, 0))) if linear else (0, 0)
                with path.open("rb") as stream:
                    header = stream.read(8)
                    offsets = tags.get(330, ())
                    if isinstance(offsets, int):
                        offsets = (offsets,)
                    for offset in offsets[:16]:
                        if not isinstance(offset, int) or not 8 <= offset < size:
                            continue
                        stream.seek(offset)
                        sub = TiffImagePlugin.ImageFileDirectory_v2(header)
                        sub.load(stream)
                        linear = linear or sub.get(262) == 34892
                        if sub.get(262) == 34892:
                            candidate = (int(sub.get(256, 0)), int(sub.get(257, 0)))
                            if candidate[0] * candidate[1] > raw_dimensions[0] * raw_dimensions[1]:
                                raw_dimensions = candidate
                result["proraw"] = bool(apple and linear and tags.get(50706) and "Apple" in str(tags.get(50936, "")))
                if result["proraw"]:
                    result["raw_width"], result["raw_height"] = raw_dimensions
                    result["raw_megapixels"] = round(raw_dimensions[0] * raw_dimensions[1] / 1_000_000, 1)
                    result["proraw_48mp"] = 47_000_000 <= raw_dimensions[0] * raw_dimensions[1] <= 50_000_000
    except Exception:
        # Malformed optional metadata must not prevent ordinary viewing.
        pass
    result["display_note"] = display_note(result)
    return result


# Cache only successful probes. Cancelled or transient failures must be retryable.
_video_cache: dict[tuple, dict] = {}


def probe_video(path: Path, *, cancel_event=None) -> dict:
    from .thumbnailer import _media_tool, _run_media_tool
    try:
        key = fingerprint(path)
    except OSError:
        return {}
    if key in _video_cache:
        return dict(_video_cache[key])
    tool = _media_tool("ffprobe")
    if not tool:
        return {}
    output = _run_media_tool([tool, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                             timeout=6.0, cancel_event=cancel_event)
    if not output:
        return {}
    try:
        result = video_summary(json.loads(output))
    except (ValueError, TypeError):
        return {}
    result["kind"] = "video"
    result["display_note"] = display_note(result)
    if len(_video_cache) >= 256:
        _video_cache.pop(next(iter(_video_cache)), None)
    _video_cache[key] = result
    return dict(result)


def display_note(info: dict) -> str:
    if info.get("proraw"):
        if info.get("proraw_48mp"):
            return f"Apple ProRAW 48MP · {info['raw_width']} × {info['raw_height']} · 相機原始資料預覽"
        return "Apple ProRAW · 相機原始資料預覽"
    if info.get("gain_map"):
        return "HDR 照片 · SDR 相容顯示"
    if info.get("hdr"):
        source = "Dolby Vision / " if info.get("dolby_vision") else ""
        return source + "HDR · 縮圖使用 SDR 色調轉換"
    return ""


def pair_live_photos(details: dict[str, dict]) -> dict[str, str]:
    """Pair unique still/movie IDs; never infer pairing from a shared basename."""
    by_id: dict[str, dict[str, list[str]]] = {}
    for path, info in details.items():
        identifier = info.get("content_identifier")
        kind = info.get("kind")
        if not identifier or kind not in ("still", "video"):
            continue
        group = by_id.setdefault(identifier, {"still": [], "video": []})
        group[kind].append(path)
    pairs = {}
    for group in by_id.values():
        if len(group["still"]) == len(group["video"]) == 1:
            still, video = group["still"][0], group["video"][0]
            pairs[still] = video
            pairs[video] = still
    return pairs
