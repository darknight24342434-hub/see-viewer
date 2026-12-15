"""iphone_metadata.py - Apple iPhone photo/video metadata utilities for SEE Windows photo viewer.

Pure standard-library module providing:
1. apple_content_identifier: Extract ContentIdentifier UUID from Apple iOS MakerNote bytes.
2. video_summary: Extract content identifier, HDR, transfer, Dolby Vision flags, and duration from ffprobe JSON.
3. hdr_sdr_filter: Build FFmpeg video filtergraph string for SDR tonemapping preview.
"""

from __future__ import annotations

import math
import struct
import uuid
from typing import Any, Mapping


def _clean_uuid(val: Any) -> str | None:
    """Validate and return canonical uppercase hyphenated UUID string, or None."""
    if not isinstance(val, str):
        return None
    raw = val.strip()
    if not raw:
        return None
    try:
        return str(uuid.UUID(raw)).upper()
    except (ValueError, AttributeError, TypeError):
        return None


def apple_content_identifier(data: bytes) -> str | None:
    """Parse Apple iOS MakerNote safely to extract ContentIdentifier (Tag 0x0011).

    Layout reference (ExifTool MakerNotes.pm / Apple.pm):
      - Header: b'Apple iOS\x00' (offset 0..9) or similar, endian at offset 12..14 ('II' or 'MM').
      - IFD0 begins at offset 14.
      - uint16 entry count (limit <= 1024).
      - 12-byte TIFF IFD entries: tag (2B), type (2B), count (4B), value/offset (4B).
      - Values <= 4 bytes inline at entry+8; values > 4 bytes offset relative to start of MakerNote.
      - Tag 0x0011: ASCII string ContentIdentifier (length <= 128).
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None

    buf = bytes(data)
    total_len = len(buf)
    if total_len < 16:
        return None

    if not buf.startswith(b"Apple iOS\x00"):
        return None

    endian_sig = buf[12:14]
    if endian_sig == b"II":
        endian = "<"
    elif endian_sig == b"MM":
        endian = ">"
    else:
        return None

    if total_len < 16:
        return None

    try:
        num_entries = struct.unpack_from(f"{endian}H", buf, 14)[0]
    except struct.error:
        return None

    if num_entries == 0 or num_entries > 1024:
        return None

    pos = 16
    for _ in range(num_entries):
        if pos + 12 > total_len:
            return None

        tag, field_type, count, val_or_offset = struct.unpack_from(f"{endian}HHII", buf, pos)
        pos += 12

        if tag == 0x0011:
            # Tag 0x0011 must be ASCII string (TIFF type 2)
            if field_type != 2:
                return None
            if count == 0 or count > 128:
                return None

            # If total byte count <= 4, value is inline at val_or_offset position in entry
            if count <= 4:
                raw_bytes = struct.pack(f"{endian}I", val_or_offset)[:count]
            else:
                offset = val_or_offset
                if offset < 0 or offset + count > total_len:
                    return None
                raw_bytes = buf[offset : offset + count]

            # Strip trailing null bytes/whitespace and decode as ASCII
            try:
                raw_str = raw_bytes.rstrip(b"\x00").decode("ascii")
            except UnicodeDecodeError:
                return None
            return _clean_uuid(raw_str)

    return None


def video_summary(probe: Mapping[str, Any] | None) -> dict[str, Any]:
    """Extract video summary and HDR metadata from ffprobe output dict.

    Returns:
      {
        'content_identifier': str | None,
        'hdr': bool,
        'transfer': str,
        'dolby_vision': bool,
        'duration': float
      }
    """
    res: dict[str, Any] = {
        "content_identifier": None,
        "hdr": False,
        "transfer": "",
        "dolby_vision": False,
        "duration": 0.0,
    }

    if not isinstance(probe, Mapping):
        return res

    # 1. Select first video stream
    video_stream: dict[str, Any] = {}
    streams = probe.get("streams")
    if isinstance(streams, list):
        for s in streams:
            if isinstance(s, dict) and s.get("codec_type") == "video":
                video_stream = s
                break

    # 2. Transfer characteristic and HDR detection
    raw_transfer = video_stream.get("color_transfer")
    transfer = raw_transfer.strip() if isinstance(raw_transfer, str) else ""
    res["transfer"] = transfer

    is_hdr = transfer.lower() in ("arib-std-b67", "smpte2084")

    # 3. Dolby Vision detection from side_data_list
    dolby_vision = False
    side_data_list = video_stream.get("side_data_list")
    if isinstance(side_data_list, list):
        for sd in side_data_list:
            if isinstance(sd, dict):
                s_type = sd.get("side_data_type")
                if isinstance(s_type, str) and "DOVI" in s_type.upper():
                    dolby_vision = True
                    break

    if dolby_vision:
        is_hdr = True

    res["hdr"] = is_hdr
    res["dolby_vision"] = dolby_vision

    # 4. Content identifier lookup
    cid: str | None = None
    format_dict = probe.get("format")
    format_tags = format_dict.get("tags") if isinstance(format_dict, dict) else None
    stream_tags = video_stream.get("tags") if isinstance(video_stream, dict) else None

    target_keys = (
        "com.apple.quicktime.content.identifier",
        "content.identifier",
    )

    # Search format tags first, then stream tags
    for tags in (format_tags, stream_tags):
        if isinstance(tags, dict):
            # Check exact keys case-insensitively
            tag_map = {str(k).lower(): v for k, v in tags.items()}
            for tk in target_keys:
                if tk in tag_map:
                    cid = _clean_uuid(tag_map[tk])
                    if cid:
                        break
        if cid:
            break

    res["content_identifier"] = cid

    # 5. Duration parsing (format.duration then video.duration)
    duration_val = 0.0
    candidate_durations = []
    if isinstance(format_dict, dict) and "duration" in format_dict:
        candidate_durations.append(format_dict.get("duration"))
    if "duration" in video_stream:
        candidate_durations.append(video_stream.get("duration"))

    for cand in candidate_durations:
        if cand is not None:
            try:
                parsed = float(cand)
                if not math.isnan(parsed) and not math.isinf(parsed) and parsed >= 0.0:
                    duration_val = parsed
                    break
            except (ValueError, TypeError):
                continue

    res["duration"] = duration_val
    return res


def hdr_sdr_filter(transfer: str, size: int | None) -> str:
    """Generate FFmpeg video filtergraph string for SDR tonemapping preview.

    - transfer: e.g. 'arib-std-b67' (HLG) or 'smpte2084' (PQ).
    - size: optional positive integer (1..16384) representing maximum output dimension.
    """
    if size is not None:
        if not isinstance(size, int) or isinstance(size, bool) or size < 1 or size > 16384:
            raise ValueError("size must be None or an integer between 1 and 16384")

    scale_filter = (
        f"scale=w='if(gt(iw,ih),{size},-2)':h='if(gt(iw,ih),-2,{size})':force_original_aspect_ratio=decrease"
        if size is not None
        else ""
    )

    t_clean = transfer.strip().lower() if isinstance(transfer, str) else ""
    is_hlg = t_clean == "arib-std-b67"
    is_pq = t_clean == "smpte2084"

    if not (is_hlg or is_pq):
        return scale_filter if scale_filter else "null"

    in_transfer = "arib-std-b67" if is_hlg else "smpte2084"
    filters: list[str] = []

    if scale_filter:
        filters.append(scale_filter)

    # Tonemapping pipeline: zscale to linear (npl=100) -> format gbrpf32le -> tonemap hable -> zscale to BT.709 limited -> format rgb24
    filters.extend([
        f"zscale=tin={in_transfer}:pin=bt2020:min=bt2020nc:t=linear:p=bt2020:m=bt2020nc:npl=100",
        "format=gbrpf32le",
        "tonemap=tonemap=hable:desat=0",
        "zscale=tin=linear:pin=bt2020:min=bt2020nc:t=bt709:p=bt709:m=bt709:range=limited",
        "format=rgb24",
    ])

    return ",".join(filters)
