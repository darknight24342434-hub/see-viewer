from __future__ import annotations

import os
import copy
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import ExifTags, Image

from .formats import CODEC_EXTS, classify
from .catalog import CatalogConflict, CatalogSnapshot, load_catalog, patch_catalog, transaction


PROJECT_ROOT = Path(__file__).resolve().parents[2]
_configured_data_root = os.environ.get("SEE_DATA_DIR", "").strip()
DATA_ROOT = Path(_configured_data_root).expanduser() if _configured_data_root else PROJECT_ROOT
STATE_DIR = DATA_ROOT / ".bridge_state"
CACHE_DIR = DATA_ROOT / ".bridge_cache"
RATINGS_FILE = STATE_DIR / "ratings.json"
LEGACY_RATINGS_FILE = PROJECT_ROOT / ".bridge_state" / "ratings.json"


def ensure_state_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{size} B"


def read_ratings() -> dict[str, dict[str, Any]]:
    return read_ratings_snapshot().data


def read_ratings_snapshot() -> CatalogSnapshot:
    return load_catalog(RATINGS_FILE, LEGACY_RATINGS_FILE)


def update_ratings(expected: str, changes: dict[str, dict]) -> CatalogSnapshot:
    return patch_catalog(RATINGS_FILE, LEGACY_RATINGS_FILE, expected, changes)


def write_ratings(data: dict[str, dict[str, Any]], expected_revision: str | None = None) -> None:
    """Explicit replacement API; existing data requires a caller-owned revision.

    Normal UI edits/imports use update_ratings field deltas instead.
    """
    snapshot = read_ratings_snapshot()
    if snapshot.raw is not None and expected_revision is None:
        raise CatalogConflict("整份目錄替換需要明確的目前版本；一般修改請使用欄位更新")
    with transaction(RATINGS_FILE, LEGACY_RATINGS_FILE, expected_revision or snapshot.revision) as session:
        session.data = copy.deepcopy(data)
        session.commit()


def file_identity(path: Path) -> str:
    return str(path.resolve())


def get_file_metadata(path: Path, rating_data: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    stat = path.stat()
    info = classify(path)
    data: dict[str, Any] = {
        "檔名": path.name,
        "路徑": str(path),
        "類型": info.display_name,
        "副檔名": path.suffix.lower() or "(無)",
        "大小": human_size(stat.st_size),
        "位元組": stat.st_size,
        "建立時間": datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M:%S"),
        "修改時間": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        data["唯讀"] = not os.access(path, os.W_OK)
    except OSError:
        data["唯讀"] = False

    if rating_data:
        saved = rating_data.get(file_identity(path), {})
        data["評分"] = "已拒絕" if saved.get("rating") == -1 else saved.get("rating", 0)
        data["標記"] = saved.get("label", "")
    else:
        data["評分"] = 0
        data["標記"] = ""

    image_meta = get_image_metadata(path)
    data.update(image_meta)
    return data


def get_image_metadata(path: Path) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if path.suffix.lower() in CODEC_EXTS:
        try:
            import imagecodecs

            pixels = imagecodecs.imread(path)
            height, width = pixels.shape[:2]
            return {"尺寸": f"{width} x {height}", "寬度": width, "高度": height, "影像格式": path.suffix[1:].upper()}
        except Exception:
            return meta
    if classify(path).group == "raw":
        try:
            import rawpy

            with rawpy.imread(str(path)) as raw:
                width = raw.sizes.width
                height = raw.sizes.height
                meta["尺寸"] = f"{width} x {height}"
                meta["寬度"] = width
                meta["高度"] = height
                meta["影像格式"] = "RAW"
        except Exception:
            pass
        return meta
    try:
        with Image.open(path) as img:
            meta["尺寸"] = f"{img.width} x {img.height}"
            meta["寬度"] = img.width
            meta["高度"] = img.height
            meta["色彩模式"] = img.mode
            meta["影像格式"] = img.format
            exif = img.getexif()
            if exif:
                for tag_id, value in exif.items():
                    name = ExifTags.TAGS.get(tag_id, str(tag_id))
                    if name in {
                        "Make",
                        "Model",
                        "LensModel",
                        "DateTimeOriginal",
                        "FNumber",
                        "ExposureTime",
                        "ISOSpeedRatings",
                        "FocalLength",
                        "Software",
                        "Orientation",
                    }:
                        meta[f"EXIF {name}"] = str(value)
    except Exception:
        pass
    return meta
