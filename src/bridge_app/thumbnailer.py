from __future__ import annotations

import functools
import hashlib
import json
import math
import os
import shutil
import string
import subprocess
import sys
import time
import uuid
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, ImageCms
from PySide6.QtCore import QSize
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from .formats import CODEC_EXTS, classify
from .metadata import CACHE_DIR, ensure_state_dirs


def cache_path(path: Path, size: int) -> Path:
    ensure_state_dirs()
    stat = path.stat()
    key = f"iphone-color-v2|{path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}|{size}"
    digest = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()
    return CACHE_DIR / f"{digest}.png"


def _cancelled(cancel_event: object | None) -> bool:
    return bool(cancel_event is not None and cancel_event.is_set())


def make_thumbnail_image(path: Path, size: int, *, cancel_event: object | None = None) -> QImage:
    """Decode/cache pixels in a worker; QPixmap creation belongs on the GUI thread."""
    if size <= 0 or _cancelled(cancel_event):
        return QImage()
    try:
        # Keep this destination stable even if a test or app changes CACHE_DIR mid-decode.
        destination = cache_path(path, size)
        if _cancelled(cancel_event):
            return QImage()
        if destination.is_file():
            cached = QImage(str(destination))
            if not cached.isNull():
                return QImage() if _cancelled(cancel_event) else cached
        image = render_asset_image(path, size, cancel_event=cancel_event)
        if image.isNull() or _cancelled(cancel_event):
            return QImage()
        temporary = destination.with_name(f".{destination.stem}.{uuid.uuid4().hex}.tmp")
        try:
            if not _cancelled(cancel_event) and image.save(str(temporary), "PNG") and not _cancelled(cancel_event):
                os.replace(temporary, destination)
        except OSError:
            pass  # A usable decoded image still belongs to the caller.
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        return QImage() if _cancelled(cancel_event) else image
    except (OSError, RuntimeError, ValueError):
        return QImage()


def make_preview_image(path: Path, size: int = 900, *, cancel_event: object | None = None) -> QImage:
    if size <= 0 or _cancelled(cancel_event):
        return QImage()
    image = render_asset_image(path, size, prefer_embedded_raw=False, cancel_event=cancel_event)
    return QImage() if _cancelled(cancel_event) else image


def make_original_image(path: Path, *, cancel_event: object | None = None) -> QImage:
    """Decode full photo pixels for a true 1:1 comparison; never use a RAW thumbnail."""
    if _cancelled(cancel_event):
        return QImage()
    try:
        group = classify(path).group
        if group == "raw":
            image = render_raw_image(
                path, None, prefer_embedded=False, allow_embedded_fallback=False,
                cancel_event=cancel_event,
            )
        elif group == "image":
            image = render_codecs_image(path, None) if path.suffix.lower() in CODEC_EXTS else QImage()
            if image.isNull() and not _cancelled(cancel_event):
                image = render_pillow_image(path, None)
        else:
            return QImage()
        return QImage() if _cancelled(cancel_event) else image
    except Exception:
        return QImage()


def make_viewer_original_image(path: Path, *, cancel_event: object | None = None) -> QImage:
    """Decode source pixels for Lightbox in a worker, without narrowing comparison API."""
    if _cancelled(cancel_event):
        return QImage()
    try:
        group = classify(path).group
        if group == "raw":
            image = render_raw_image(
                path, None, prefer_embedded=False, allow_embedded_fallback=False,
                cancel_event=cancel_event,
            )
        elif group == "image":
            image = render_codecs_image(path, None) if path.suffix.lower() in CODEC_EXTS else QImage()
            if image.isNull() and not _cancelled(cancel_event):
                image = render_pillow_image(path, None)
        elif group == "psd":
            image = render_psd_image(path, None, cancel_event=cancel_event)
        elif group == "video":
            image = render_video_image(path, None, cancel_event=cancel_event)
        else:
            # PDF and other formats retain the bounded preview path only.
            return QImage()
        return QImage() if _cancelled(cancel_event) else image
    except Exception:
        return QImage()


def _pixmap(image: QImage) -> QPixmap:
    return QPixmap() if image.isNull() else QPixmap.fromImage(image)


def make_thumbnail(path: Path, size: int) -> QPixmap:
    image = make_thumbnail_image(path, size)
    return _pixmap(image) if not image.isNull() else fallback_pixmap(path, size)


def make_preview(path: Path, size: int = 900) -> QPixmap:
    image = make_preview_image(path, size)
    return _pixmap(image) if not image.isNull() else fallback_pixmap(path, min(size, 512))


def make_original_preview(path: Path) -> QPixmap:
    """Decode source pixels on demand; never present a fallback icon as 100%."""
    group = classify(path).group
    if group == "image":
        return render_codecs(path, None) if path.suffix.lower() in CODEC_EXTS else render_pillow(path, None)
    if group == "raw":
        return render_raw(path, None, prefer_embedded=False)
    if group == "psd":
        return render_psd(path, None)
    if group == "video":
        return render_video(path, None)
    return QPixmap()


def render_asset(path: Path, size: int, prefer_embedded_raw: bool = True) -> QPixmap:
    return _pixmap(render_asset_image(path, size, prefer_embedded_raw=prefer_embedded_raw))


def render_asset_image(
    path: Path, size: int, prefer_embedded_raw: bool = True, *, cancel_event: object | None = None
) -> QImage:
    if _cancelled(cancel_event):
        return QImage()
    group = classify(path).group
    if group == "svg":
        image = render_svg_image(path, size)
    elif group == "pdf":
        image = render_pdf_image(path, size, cancel_event=cancel_event)
    elif group == "video":
        image = render_video_image(path, size, cancel_event=cancel_event)
    elif group == "raw":
        image = render_raw_image(path, size, prefer_embedded=prefer_embedded_raw, cancel_event=cancel_event)
    elif group == "psd":
        image = render_psd_image(path, size, cancel_event=cancel_event)
    elif group == "image":
        image = render_codecs_image(path, size) if path.suffix.lower() in CODEC_EXTS else QImage()
        if image.isNull():
            image = render_pillow_image(path, size)
    else:
        image = QImage()
    return QImage() if _cancelled(cancel_event) else image


def render_pillow(path: Path, size: int | None) -> QPixmap:
    return _pixmap(render_pillow_image(path, size))


def render_pillow_image(path: Path, size: int | None) -> QImage:
    try:
        with Image.open(path) as source:
            if getattr(source, "is_animated", False):
                source.seek(0)
            img = ImageOps.exif_transpose(source)
            if size is not None:
                img.thumbnail((size, size), Image.Resampling.LANCZOS)
            img = to_srgb(img)
            return pil_to_image(img)
    except Exception:
        return QImage()


def to_srgb(img: Image.Image) -> Image.Image:
    """Honor Display P3/other embedded profiles on SEE's SDR pixel surface."""
    profile = img.info.get("icc_profile")
    if not profile:
        return img
    try:
        return ImageCms.profileToProfile(img, ImageCms.ImageCmsProfile(BytesIO(profile)),
                                         ImageCms.createProfile("sRGB"), outputMode="RGBA" if "A" in img.getbands() else "RGB")
    except (ValueError, OSError, ImageCms.PyCMSError):
        return img


def render_codecs(path: Path, size: int | None) -> QPixmap:
    return _pixmap(render_codecs_image(path, size))


def render_codecs_image(path: Path, size: int | None) -> QImage:
    try:
        import imagecodecs
        import numpy as np

        pixels = imagecodecs.imread(path)
        if pixels.ndim == 3 and pixels.shape[2] > 4:
            pixels = pixels[:, :, :3]
        if pixels.dtype.kind == "f":
            pixels = np.nan_to_num(pixels, nan=0.0, posinf=1.0, neginf=0.0)
            pixels = np.maximum(pixels, 0.0)
            pixels = np.power(pixels / (1.0 + pixels), 1.0 / 2.2)
            pixels = (pixels * 255.0).clip(0, 255).astype("uint8")
        elif pixels.dtype != np.uint8:
            pixels = (pixels.astype("float32") / np.iinfo(pixels.dtype).max * 255.0).clip(0, 255).astype("uint8")
        img = Image.fromarray(pixels)
        if size is not None:
            img.thumbnail((size, size), Image.Resampling.LANCZOS)
        return pil_to_image(img)
    except Exception:
        return QImage()


def render_raw(path: Path, size: int | None, prefer_embedded: bool = True) -> QPixmap:
    return _pixmap(render_raw_image(path, size, prefer_embedded=prefer_embedded))


def render_raw_image(
    path: Path, size: int | None, prefer_embedded: bool = True, *,
    allow_embedded_fallback: bool = True, cancel_event: object | None = None,
) -> QImage:
    try:
        if _cancelled(cancel_event):
            return QImage()
        import rawpy

        with rawpy.imread(str(path)) as raw:
            def embedded_image() -> Image.Image:
                thumb = raw.extract_thumb()
                if thumb.format == rawpy.ThumbFormat.JPEG:
                    with Image.open(BytesIO(thumb.data)) as embedded:
                        return to_srgb(ImageOps.exif_transpose(embedded)).copy()
                return Image.fromarray(thumb.data)

            img = None
            if prefer_embedded:
                try:
                    img = embedded_image()
                except Exception:
                    pass
            if img is None:
                try:
                    if _cancelled(cancel_event):
                        return QImage()
                    rgb = raw.postprocess(
                        use_camera_wb=True,
                        half_size=size is not None and size <= 1600,
                        no_auto_bright=True,
                    )
                    img = Image.fromarray(rgb)
                except Exception:
                    if size is None or not allow_embedded_fallback:
                        return QImage()
                    img = embedded_image()
            if _cancelled(cancel_event):
                return QImage()
            if size is not None:
                img.thumbnail((size, size), Image.Resampling.LANCZOS)
            return QImage() if _cancelled(cancel_event) else pil_to_image(img)
    except Exception:
        return QImage()


def render_psd(path: Path, size: int | None) -> QPixmap:
    return _pixmap(render_psd_image(path, size))


def render_psd_image(path: Path, size: int | None, *, cancel_event: object | None = None) -> QImage:
    if _cancelled(cancel_event):
        return QImage()
    try:
        from psd_tools import PSDImage

        img = PSDImage.open(path).composite()
        if img is None or _cancelled(cancel_event):
            return QImage()
        if size is not None:
            img.thumbnail((size, size), Image.Resampling.LANCZOS)
        return QImage() if _cancelled(cancel_event) else pil_to_image(img)
    except Exception:
        return render_pillow_image(path, size)


def render_pdf(path: Path, size: int) -> QPixmap:
    return _pixmap(render_pdf_image(path, size))


def render_pdf_image(path: Path, size: int, *, cancel_event: object | None = None) -> QImage:
    if size <= 0 or _cancelled(cancel_event):
        return QImage()
    worker = Path(__file__).with_name("pdf_thumbnail_worker.py")
    output = _run_media_tool(
        [sys.executable, str(worker), str(path), str(size)], timeout=15.0, cancel_event=cancel_event
    )
    return QImage.fromData(output, "PNG").copy() if output and not _cancelled(cancel_event) else QImage()


@functools.lru_cache(maxsize=1)
def _toolpaths_file() -> Path | None:
    configured = os.environ.get("SEE_TOOLPATHS_JSON")
    if configured and Path(configured).is_file():
        return Path(configured)
    for start in (Path(__file__).resolve(), Path.cwd()):
        for parent in start.parents:
            candidate = parent / "System" / "toolpaths.json"
            if candidate.is_file():
                return candidate
    if os.name == "nt":
        # Installed SEE can live on another disk: discover the registered AI root.
        for letter in string.ascii_uppercase:
            candidate = Path(f"{letter}:/AI/System/toolpaths.json")
            if candidate.is_file():
                return candidate
    return None


@functools.lru_cache(maxsize=2)
def _media_tool(name: str) -> str | None:
    registry = _toolpaths_file()
    if registry is not None:
        try:
            entry = json.loads(registry.read_text(encoding="utf-8"))["tools"][name]
            for value in [entry.get("preferred"), *entry.get("search", [])]:
                if value:
                    candidate = Path(os.path.expandvars(value))
                    if candidate.is_file():
                        return str(candidate)
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return shutil.which(name)


def _run_media_tool(
    command: list[str], *, timeout: float, cancel_event: object | None = None
) -> bytes | None:
    if _cancelled(cancel_event):
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, shell=False, creationflags=flags,
        )
    except OSError:
        return None
    deadline = time.monotonic() + timeout
    try:
        while True:
            if _cancelled(cancel_event) or time.monotonic() >= deadline:
                process.kill()
                process.communicate()
                return None
            try:
                output, _ = process.communicate(timeout=min(0.2, max(0.01, deadline - time.monotonic())))
                return output if process.returncode == 0 else None
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def _video_seek_seconds(path: Path, cancel_event: object | None) -> float:
    from .iphone_media import probe_video
    duration = probe_video(path, cancel_event=cancel_event).get("duration", 0.0)
    return min(max(duration * 0.1, 0.0), 30.0)


def render_video(path: Path, size: int | None) -> QPixmap:
    return _pixmap(render_video_image(path, size))


def render_video_image(path: Path, size: int | None, *, cancel_event: object | None = None) -> QImage:
    ffmpeg = _media_tool("ffmpeg")
    if not ffmpeg or _cancelled(cancel_event):
        return QImage()
    seek = _video_seek_seconds(path, cancel_event)
    if _cancelled(cancel_event):
        return QImage()
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-ss", f"{seek:.3f}", "-i", str(path), "-map", "0:v:0", "-an", "-sn", "-frames:v", "1"]
    from .iphone_media import probe_video
    from .iphone_metadata import hdr_sdr_filter
    info = probe_video(path, cancel_event=cancel_event)
    command += ["-vf", hdr_sdr_filter(info.get("transfer", ""), size)]
    command += ["-f", "image2pipe", "-vcodec", "png", "pipe:1"]
    output = _run_media_tool(command, timeout=12.0, cancel_event=cancel_event)
    if not output and seek > 0 and not _cancelled(cancel_event):
        command[6] = "0.000"
        output = _run_media_tool(command, timeout=8.0, cancel_event=cancel_event)
    return QImage.fromData(output, "PNG").copy() if output and not _cancelled(cancel_event) else QImage()


def render_svg(path: Path, size: int) -> QPixmap:
    return _pixmap(render_svg_image(path, size))


def render_svg_image(path: Path, size: int) -> QImage:
    try:
        renderer = QSvgRenderer(str(path))
        if not renderer.isValid():
            return QImage()
        default = renderer.defaultSize()
        if default.isEmpty():
            default = QSize(size, size)
        scale = min(size / default.width(), size / default.height())
        target = QSize(max(1, int(default.width() * scale)), max(1, int(default.height() * scale)))
        image = QImage(target, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor("transparent"))
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        return image
    except Exception:
        return QImage()


def pil_to_image(img: Image.Image) -> QImage:
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    # Qt must own its pixel bytes before the temporary Pillow buffer is released.
    if img.mode == "RGB":
        data = img.tobytes("raw", "RGB")
        image = QImage(data, img.width, img.height, img.width * 3, QImage.Format.Format_RGB888)
    else:
        data = img.tobytes("raw", "RGBA")
        image = QImage(data, img.width, img.height, img.width * 4, QImage.Format.Format_RGBA8888)
    return image.copy()


def pil_to_pixmap(img: Image.Image) -> QPixmap:
    return _pixmap(pil_to_image(img))


def fallback_pixmap(path: Path, size: int) -> QPixmap:
    pix = QPixmap(size, size)
    pix.fill(QColor("#20242b"))
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#313946"))
    painter.setPen(QColor("#687386"))
    painter.drawRoundedRect(12, 12, size - 24, size - 24, 8, 8)
    painter.setPen(QColor("#d7dce5"))
    font = painter.font()
    font.setPointSize(max(8, min(18, size // 9)))
    font.setBold(True)
    painter.setFont(font)
    label = path.suffix.upper().lstrip(".") or "FILE"
    painter.drawText(pix.rect(), int(0x84), label[:8])
    painter.end()
    return pix
