from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# 讓 Pillow 認得 HEIC/HEIF（iPhone 照片、Canon .hif）；formats 被 thumbnailer 與
# metadata 共同 import，在這裡註冊一次即可全域生效。
HEIF_EXTS = {".heic", ".heif", ".hif"}
JXL_EXTS = {".jxl"}
CODEC_EXTS = {".exr", ".hdr", ".jxr"}

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
    HEIF_DECODER_AVAILABLE = True
except ImportError:
    HEIF_DECODER_AVAILABLE = False

try:
    import pillow_jxl  # noqa: F401 - import registers the Pillow decoder

    JXL_DECODER_AVAILABLE = True
except ImportError:
    JXL_DECODER_AVAILABLE = False

try:
    import imagecodecs

    AVAILABLE_CODEC_EXTS = {
        ext
        for ext, available in (
            (".exr", imagecodecs.EXR.available),
            (".hdr", imagecodecs.RGBE.available),
            (".jxr", imagecodecs.JPEGXR.available),
        )
        if available
    }
except (ImportError, AttributeError):
    AVAILABLE_CODEC_EXTS = set()


IMAGE_EXTS = {
    ".apng",
    ".jpg",
    ".jpeg",
    ".jpe",
    ".jfif",
    ".png",
    ".gif",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
    ".ico",
    ".cur",
    ".avif",
    ".avifs",
    ".dib",
    ".dds",
    ".icns",
    ".jp2",
    ".j2k",
    ".j2c",
    ".jpc",
    ".jpf",
    ".jpx",
    ".mpo",
    ".pbm",
    ".pgm",
    ".ppm",
    ".pnm",
    ".pcx",
    ".qoi",
    ".tga",
    ".icb",
    ".vda",
    ".vst",
    ".xbm",
    ".xpm",
    ".sgi",
    ".rgb",
    ".rgba",
    ".fit",
    ".fits",
} | HEIF_EXTS | JXL_EXTS | CODEC_EXTS
RAW_EXTS = {
    ".3fr",
    ".ari",
    ".arw",
    ".bay",
    ".cr2",
    ".cr3",
    ".crw",
    ".dcr",
    ".dng",
    ".erf",
    ".fff",
    ".iiq",
    ".k25",
    ".kdc",
    ".mef",
    ".mos",
    ".mrw",
    ".nef",
    ".nrw",
    ".orf",
    ".pef",
    ".raf",
    ".raw",
    ".rw2",
    ".rwl",
    ".sr2",
    ".srf",
    ".srw",
    ".x3f",
}
PSD_EXTS = {".psd", ".psb"}
PDF_EXTS = {".pdf"}
VIDEO_EXTS = {
    ".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".flv", ".mpeg", ".mpg",
    ".ts", ".mts", ".m2ts", ".3gp",
}
SVG_EXTS = {".svg", ".svgz"}
DOCUMENT_EXTS = {
    ".txt",
    ".md",
    ".rtf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".csv",
    ".json",
    ".xml",
    ".html",
    ".htm",
    ".zip",
    ".rar",
    ".7z",
    ".ai",
    ".eps",
}


@dataclass(frozen=True)
class FormatInfo:
    group: str
    display_name: str
    preview_kind: str


def classify(path: Path) -> FormatInfo:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS:
        return FormatInfo("image", "一般圖片", "image")
    if ext in RAW_EXTS:
        return FormatInfo("raw", "RAW 相機檔", "image")
    if ext in PSD_EXTS:
        return FormatInfo("psd", "Photoshop", "image")
    if ext in PDF_EXTS:
        return FormatInfo("pdf", "PDF", "image")
    if ext in VIDEO_EXTS:
        return FormatInfo("video", "影片", "image")
    if ext in SVG_EXTS:
        return FormatInfo("svg", "SVG 向量圖", "image")
    if ext in DOCUMENT_EXTS:
        return FormatInfo("document", "文件/資產", "icon")
    return FormatInfo("other", "其他檔案", "icon")


def is_supported_asset(path: Path) -> bool:
    return path.is_file() and classify(path).group != "other"
