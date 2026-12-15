"""Decode legacy Apple HEIF HDR gain maps into linear, extended sRGB pixels."""
from __future__ import annotations

import math
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from PySide6.QtGui import QColorSpace, QImage


APPLE_AUX_GAIN_MAP = "urn:com:apple:photo:2020:aux:hdrgainmap"
APPLE_MAKER_NOTE = b"Apple iOS\0\0\x01MM"
MAX_FILE_BYTES = 128 * 1024 * 1024
MAX_SOURCE_PIXELS = 40_000_000
MAX_OUTPUT_PIXELS = 12_000_000
MAX_EDGE = 8192


class UnsupportedHDRPhotoError(ValueError):
    """The file is not a supported, structurally valid legacy Apple HDR photo."""


def _checked_pixels(width: int, height: int, cap: int, label: str) -> int:
    if width <= 0 or height <= 0 or width * height > cap:
        raise UnsupportedHDRPhotoError(f"{label} pixel limit exceeded")
    return width * height


def _maker_note_values(maker_note: bytes) -> tuple[float, float]:
    """Read Apple MakerNote tags 0x21 and 0x30 as signed TIFF rationals."""
    if not isinstance(maker_note, (bytes, bytearray, memoryview)):
        raise UnsupportedHDRPhotoError("Apple MakerNote is missing")
    data = memoryview(maker_note)
    if len(data) < 16 or bytes(data[:14]) != APPLE_MAKER_NOTE:
        raise UnsupportedHDRPhotoError("Unsupported Apple MakerNote header")

    # Apple starts its big-endian IFD immediately after the 14-byte signature.
    count = struct.unpack_from(">H", data, 14)[0]
    if count == 0 or count > 256 or 16 + count * 12 + 4 > len(data):
        raise UnsupportedHDRPhotoError("Invalid Apple MakerNote IFD")

    values: dict[int, float] = {}
    for index in range(count):
        entry = 16 + index * 12
        tag, value_type, value_count = struct.unpack_from(">HHI", data, entry)
        if tag not in (0x21, 0x30):
            continue
        # Apple writes both legacy values as one signed 64-bit rational.
        if value_type != 10 or value_count != 1:
            raise UnsupportedHDRPhotoError("Unsupported Apple HDR MakerNote value type")
        offset = struct.unpack_from(">I", data, entry + 8)[0]
        if offset > len(data) - 8:
            raise UnsupportedHDRPhotoError("Apple HDR MakerNote value is out of bounds")
        numerator, denominator = struct.unpack_from(">ii", data, offset)
        if denominator == 0:
            raise UnsupportedHDRPhotoError("Apple HDR MakerNote has a zero denominator")
        value = numerator / denominator
        if not math.isfinite(value):
            raise UnsupportedHDRPhotoError("Apple HDR MakerNote value is not finite")
        values[tag] = value

    if set(values) != {0x21, 0x30}:
        raise UnsupportedHDRPhotoError("Apple HDR MakerNote tags 33 and 48 are required")
    headroom_marker, gain_marker = values[0x21], values[0x30]
    if not 0.0 < headroom_marker <= 64.0 or not 0.0 <= gain_marker <= 8.0:
        raise UnsupportedHDRPhotoError("Apple HDR MakerNote values are outside supported bounds")
    return headroom_marker, gain_marker


def _headroom(maker33: float, maker48: float) -> float:
    """Apple's documented legacy MakerNote-to-headroom mapping."""
    if maker33 < 1.0:
        stops = -20.0 * maker48 + 1.8 if maker48 <= 0.01 else -0.101 * maker48 + 1.601
    else:
        stops = -70.0 * maker48 + 3.0 if maker48 <= 0.01 else -0.303 * maker48 + 2.303
    result = math.pow(2.0, max(stops, 0.0))
    if not math.isfinite(result) or result < 1.0 or result > 16.0:
        raise UnsupportedHDRPhotoError("Apple HDR headroom is outside supported bounds")
    return result


def _orientation(image: Image.Image, orientation: int) -> Image.Image:
    if orientation not in range(1, 9):
        raise UnsupportedHDRPhotoError("Invalid EXIF orientation")
    exif = image.getexif()
    if orientation == 1:
        return image.copy()
    exif[274] = orientation
    image.info["exif"] = exif.tobytes()
    return ImageOps.exif_transpose(image)


def _linearize_srgb(values: np.ndarray) -> np.ndarray:
    low = values <= 0.04045
    values[low] /= 12.92
    values[~low] = ((values[~low] + 0.055) / 1.055) ** 2.4
    return values


def _linearize_rec709(values: np.ndarray) -> np.ndarray:
    low = values < 0.081
    values[low] /= 4.5
    values[~low] = ((values[~low] + 0.099) / 1.099) ** (1.0 / 0.45)
    return values


def _write_premultiplied_half_float(
    pixels: np.ndarray, rgb: np.ndarray, alpha: np.ndarray, white_scale: float = 1.0,
) -> None:
    if not np.isfinite(rgb).all() or not np.isfinite(alpha).all():
        raise UnsupportedHDRPhotoError("Decoded HDR pixels contain non-finite values")
    pixels[..., :3] = rgb * white_scale * alpha[..., None]
    pixels[..., 3] = alpha
    if not np.isfinite(pixels).all():
        raise UnsupportedHDRPhotoError("HDR pixels exceed the half-float output range")


def _premultiplied_half_float(rgb: np.ndarray, alpha: np.ndarray, white_scale: float = 1.0) -> np.ndarray:
    pixels = np.empty((*alpha.shape, 4), dtype=np.float16)
    _write_premultiplied_half_float(pixels, rgb, alpha, white_scale)
    return pixels


def _profile_kind(image: Image.Image) -> str:
    profile_bytes = image.info.get("icc_profile")
    if not profile_bytes:
        raise UnsupportedHDRPhotoError("An embedded sRGB or Display P3 profile is required")
    try:
        color_space = QColorSpace.fromIccProfile(bytes(profile_bytes))
    except Exception as exc:
        raise UnsupportedHDRPhotoError("Invalid embedded ICC profile") from exc
    if not color_space.isValid() or color_space.transferFunction() != QColorSpace.TransferFunction.SRgb:
        raise UnsupportedHDRPhotoError("Unsupported or invalid ICC primaries/transfer function")
    if color_space.primaries() == QColorSpace.Primaries.DciP3D65:
        return "display-p3"
    if color_space.primaries() == QColorSpace.Primaries.SRgb:
        return "srgb"
    raise UnsupportedHDRPhotoError("Unsupported base image ICC primaries")


def _output_size(width: int, height: int, max_edge: int) -> tuple[int, int]:
    if isinstance(max_edge, bool) or not isinstance(max_edge, int) or not 1 <= max_edge <= MAX_EDGE:
        raise ValueError(f"max_edge must be an integer from 1 through {MAX_EDGE}")
    scale = min(1.0, max_edge / max(width, height), math.sqrt(MAX_OUTPUT_PIXELS / (width * height)))
    out_width = max(1, int(round(width * scale)))
    out_height = max(1, int(round(height * scale)))
    while out_width * out_height > MAX_OUTPUT_PIXELS:
        if out_width >= out_height:
            out_width -= 1
        else:
            out_height -= 1
    return out_width, out_height


def _gainmap_image(heif, image_info: dict, expected_headroom: float) -> tuple[Image.Image, int]:
    aux = image_info.get("aux")
    item_ids = aux.get(APPLE_AUX_GAIN_MAP) if isinstance(aux, dict) else None
    if not isinstance(item_ids, (list, tuple)) or len(item_ids) != 1:
        raise UnsupportedHDRPhotoError("A single Apple HDR gain-map auxiliary image is required")
    item_id = item_ids[0]
    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id < 0:
        raise UnsupportedHDRPhotoError("Invalid Apple HDR gain-map item ID")
    try:
        aux_image = heif.get_aux_image(item_id)
        width, height = aux_image.size
        _checked_pixels(width, height, MAX_SOURCE_PIXELS, "Gain-map")
        if aux_image.mode != "L":
            raise UnsupportedHDRPhotoError("Apple HDR gain map must be a single-channel image")
        version, metadata_headroom = _gainmap_metadata(aux_image)
        if not math.isclose(metadata_headroom, expected_headroom, rel_tol=2e-4, abs_tol=2e-4):
            raise UnsupportedHDRPhotoError("Apple gain-map headroom disagrees with MakerNote values")
        data = bytes(aux_image.data)
        stride = aux_image.stride
        if stride < width or len(data) < stride * height:
            raise UnsupportedHDRPhotoError("Invalid Apple HDR gain-map pixel buffer")
        return Image.frombytes("L", (width, height), data, "raw", "L", stride, 1), version
    except UnsupportedHDRPhotoError:
        raise
    except Exception as exc:
        raise UnsupportedHDRPhotoError("Could not decode the Apple HDR gain map") from exc


def _gainmap_metadata(aux_image) -> tuple[int, float]:
    """Read the Apple HDRGainMap XMP version/headroom attached to the aux item."""
    metadata = getattr(aux_image._c_image, "metadata", None)
    if not isinstance(metadata, (list, tuple)):
        raise UnsupportedHDRPhotoError("Apple gain-map XMP metadata is missing")
    matching = [item for item in metadata if isinstance(item, dict)
                and item.get("type") == "mime"
                and "rdf+xml" in str(item.get("content_type", "")).casefold()]
    if len(matching) != 1:
        raise UnsupportedHDRPhotoError("A single Apple gain-map XMP record is required")
    try:
        xmp = bytes(matching[0]["data"])
        if not xmp or len(xmp) > 1024 * 1024:
            raise UnsupportedHDRPhotoError("Apple gain-map XMP exceeds the metadata limit")
        root = ET.fromstring(xmp)
    except (KeyError, TypeError, ValueError, ET.ParseError) as exc:
        raise UnsupportedHDRPhotoError("Invalid Apple gain-map XMP metadata") from exc
    namespace = "{http://ns.apple.com/HDRGainMap/1.0/}"
    versions = [element.text for element in root.iter(namespace + "HDRGainMapVersion")]
    headrooms = [element.text for element in root.iter(namespace + "HDRGainMapHeadroom")]
    if len(versions) != 1 or len(headrooms) != 1:
        raise UnsupportedHDRPhotoError("Apple HDRGainMapVersion and Headroom metadata are required")
    try:
        version = int(versions[0])
        headroom = float(headrooms[0])
    except (TypeError, ValueError, OverflowError) as exc:
        raise UnsupportedHDRPhotoError("Invalid Apple gain-map version or headroom") from exc
    # Legacy Apple HEIF gain maps in the supported HDRGainMap 2.0 format use
    # the published 1/4-resolution, Rec.709-encoded luminance representation.
    if version != 0x00020000 or not math.isfinite(headroom) or headroom < 1.0 or headroom > 16.0:
        raise UnsupportedHDRPhotoError("Unsupported Apple HDRGainMap version or headroom")
    return version, headroom


def decode_hdr_photo(path: str | Path, max_edge: int = 4096, *, white_scale: float = 1.0) -> tuple[QImage, dict]:
    """Return an extended-linear-sRGB half-float QImage and decode details.

    ``white_scale`` expresses SDR reference white in the caller's scRGB scale;
    it is applied to RGB only. Unsupported metadata is rejected rather than
    approximated with an unrelated gain-map convention.
    """
    if isinstance(white_scale, bool) or not isinstance(white_scale, (int, float)):
        raise ValueError("white_scale must be finite and between 0.1 and 20")
    white_scale = float(white_scale)
    if not math.isfinite(white_scale) or not 0.1 <= white_scale <= 20.0:
        raise ValueError("white_scale must be finite and between 0.1 and 20")

    path = Path(path)
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise UnsupportedHDRPhotoError("HEIF file exceeds the byte limit")
        import pillow_heif

        pillow_heif.register_heif_opener()
        # Check dimensions from the HEIF header before decoding full pixel buffers.
        with Image.open(path) as probe:
            width, height = probe.size
        _checked_pixels(width, height, MAX_SOURCE_PIXELS, "Source")
        maker_note = _read_maker_note(path)
        maker33, maker48 = _maker_note_values(maker_note)
        headroom = _headroom(maker33, maker48)

        heif = pillow_heif.open_heif(path, convert_hdr_to_8bit=False)
        if heif.size != (width, height):
            raise UnsupportedHDRPhotoError("HEIF dimensions changed during decode")
        base = heif.to_pillow()
        profile = _profile_kind(base)
        orientation = int(base.getexif().get(274, 1))
        base = _orientation(base, orientation).convert("RGBA")
        gain, gainmap_version = _gainmap_image(heif, heif.info, headroom)
        gain_map_source_size = gain.size
        gain = _orientation(gain, orientation)

        out_width, out_height = _output_size(*base.size, max_edge)
        if base.size != (out_width, out_height):
            base = base.resize((out_width, out_height), Image.Resampling.LANCZOS)
        if gain.size != (out_width, out_height):
            gain = gain.resize((out_width, out_height), Image.Resampling.LANCZOS)

        fmt = QImage.Format.Format_RGBA16FPx4_Premultiplied
        image = QImage(out_width, out_height, fmt)
        if image.isNull():
            raise UnsupportedHDRPhotoError("Qt could not allocate the HDR output image")
        image_bits = image.bits()
        output_pixels = np.frombuffer(image_bits, dtype=np.float16).reshape(
            out_height, image.bytesPerLine() // 8, 4,
        )[:, :out_width]

        floor, peak = math.inf, -math.inf
        for top in range(0, out_height, 64):
            bottom = min(out_height, top + 64)
            rgba = np.asarray(base.crop((0, top, out_width, bottom)), dtype=np.uint8).astype(np.float32) / 255.0
            rgb = _linearize_srgb(rgba[..., :3])
            alpha = rgba[..., 3]
            if profile == "display-p3":
                # Display P3 and sRGB share a transfer curve; convert linear
                # primaries into linear sRGB without clipping out-of-gamut RGB.
                red, green, blue = rgb[..., 0].copy(), rgb[..., 1].copy(), rgb[..., 2].copy()
                rgb[..., 0] = 1.22474527 * red - 0.22490437 * green
                rgb[..., 1] = -0.04205793 * red + 1.04208100 * green
                rgb[..., 2] = -0.01964228 * red - 0.07865490 * green + 1.09853720 * blue
                del red, green, blue

            gain_values = np.asarray(gain.crop((0, top, out_width, bottom)), dtype=np.uint8).astype(np.float32) / 255.0
            _linearize_rec709(gain_values)
            gain_values *= headroom - 1.0
            gain_values += 1.0
            rgb *= gain_values[..., None]
            floor = min(floor, float(np.min(rgb)) * white_scale)
            peak = max(peak, float(np.max(rgb)) * white_scale)
            _write_premultiplied_half_float(output_pixels[top:bottom], rgb, alpha, white_scale)
            del rgba, rgb, alpha, gain_values

        image.setColorSpace(QColorSpace(QColorSpace.NamedColorSpace.SRgbLinear))
        details = {
            "format": "linear-sRGB",
            "source_profile": profile,
            "headroom": headroom,
            "gain_map_version": gainmap_version,
            "maker33": maker33,
            "maker48": maker48,
            "white_scale": white_scale,
            "width": out_width,
            "height": out_height,
            "min_rgb": floor,
            "max_rgb": peak,
            "gain_map_source_size": gain_map_source_size,
            "orientation": orientation,
        }
        return image, details
    except UnsupportedHDRPhotoError:
        raise
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        raise UnsupportedHDRPhotoError(f"Could not decode Apple HDR photo: {exc}") from exc


def _read_maker_note(path: Path) -> bytes:
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            exif_ifd = exif.get_ifd(34665)
            maker_note = exif_ifd.get(37500)
    except Exception as exc:
        raise UnsupportedHDRPhotoError("Could not read HEIF EXIF MakerNote") from exc
    if not isinstance(maker_note, bytes):
        raise UnsupportedHDRPhotoError("Apple MakerNote is missing")
    return maker_note
