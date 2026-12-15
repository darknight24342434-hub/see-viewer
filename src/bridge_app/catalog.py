"""Strict JSON catalog transactions with cooperative OS locks and revision checks."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_CATALOG_BYTES = 16 * 1024 * 1024


class CatalogError(ValueError):
    pass


class CatalogConflict(CatalogError):
    pass


def digest(raw: bytes | None) -> str:
    return "missing" if raw is None else hashlib.sha256(raw).hexdigest()


def read_bytes(path: Path, maximum: int = MAX_CATALOG_BYTES) -> bytes | None:
    try:
        if path.is_symlink() or (getattr(path.lstat(), "st_file_attributes", 0) & 0x400):
            raise CatalogError(f"不支援連結或重新解析點：{path}")
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CatalogError(f"無法讀取 {path}：{exc}") from exc
    if len(raw) > maximum:
        raise CatalogError(f"檔案超過 {maximum} bytes：{path}")
    return raw


def unique_object(pairs: list[tuple[str, Any]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CatalogError(f"目錄 JSON 有重複鍵：{key}")
        result[key] = value
    return result


def validate_catalog(data: Any) -> None:
    if not isinstance(data, dict):
        raise CatalogError("目錄資料必須是 JSON 物件")
    for key, record in data.items():
        # Future top-level non-path fields are retained without reinterpretation.
        if not Path(key).is_absolute():
            continue
        if not isinstance(record, dict):
            raise CatalogError(f"檔案目錄記錄不是物件：{key}")
        rating = record.get("rating", 0)
        if isinstance(rating, bool) or not isinstance(rating, int) or not -1 <= rating <= 5:
            raise CatalogError(f"評分必須是 -1 或整數 0..5：{key}")
        if not isinstance(record.get("label", ""), str):
            raise CatalogError(f"標記必須是文字：{key}")


@dataclass
class CatalogSnapshot:
    data: dict[str, Any]
    revision: str
    source: Path
    raw: bytes | None


def load_catalog(path: Path, legacy: Path | None = None) -> CatalogSnapshot:
    target_raw = read_bytes(path)
    source = path
    raw = target_raw
    if raw is None and legacy is not None and legacy != path:
        source = legacy
        raw = read_bytes(legacy)
    revision = f"{digest(target_raw)}:{source.resolve()}:{digest(raw)}"
    if raw is None:
        data = {}
    else:
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=lambda value: (_ for _ in ()).throw(CatalogError(f"非法 JSON 數值：{value}")))
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise CatalogError(f"目錄資料損壞，未改寫原檔：{source}：{exc}") from exc
    validate_catalog(data)
    return CatalogSnapshot(data, revision, source, raw)


def backup_bytes(path: Path, raw: bytes, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"{path.name}.{uuid.uuid4().hex}.before"
    with backup.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return backup


def atomic_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="see-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise CatalogError(f"無法原子儲存 {path}：{exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def catalog_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = (path.parent / (path.name + ".lock")).open("a+b")
    locked = False
    try:
        if stream.seek(0, 2) == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise CatalogConflict("另一個 SEE 正在更新目錄；請重新整理後再試") from exc
        yield
    finally:
        if locked:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        stream.close()


class CatalogTransaction:
    def __init__(self, path: Path, legacy: Path | None, snapshot: CatalogSnapshot):
        self.path, self.legacy, self.snapshot = path, legacy, snapshot
        self.data = copy.deepcopy(snapshot.data)

    def patch(self, key: str, changes: dict[str, Any]) -> None:
        existing = self.data.get(key, {})
        if not isinstance(existing, dict):
            raise CatalogError(f"無法更新非物件記錄：{key}")
        self.data[key] = {**existing, **changes}

    def commit(self) -> CatalogSnapshot:
        validate_catalog(self.data)
        if load_catalog(self.path, self.legacy).revision != self.snapshot.revision:
            raise CatalogConflict("目錄已在預覽後變更；原操作已取消，請重新整理")
        if self.data == self.snapshot.data and self.snapshot.source == self.path and self.snapshot.raw is not None:
            return self.snapshot
        try:
            raw = json.dumps(self.data, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError, RecursionError) as exc:
            raise CatalogError(f"目錄資料無法安全序列化，原檔未改寫：{exc}") from exc
        if len(raw) > MAX_CATALOG_BYTES:
            raise CatalogError("更新後的目錄資料超過容量上限")
        if self.snapshot.raw is not None:
            backup_bytes(self.snapshot.source, self.snapshot.raw, self.path.parent / "backups" / "catalog")
        if load_catalog(self.path, self.legacy).revision != self.snapshot.revision:
            raise CatalogConflict("目錄在儲存前變更；原操作已取消")
        atomic_bytes(self.path, raw)
        return load_catalog(self.path, self.legacy)


@contextmanager
def transaction(path: Path, legacy: Path | None, expected: str):
    with catalog_lock(path):
        snapshot = load_catalog(path, legacy)
        if snapshot.revision != expected:
            raise CatalogConflict("目錄已變更；請重新整理後再試，避免覆蓋其他變更")
        yield CatalogTransaction(path, legacy, snapshot)


def patch_catalog(path: Path, legacy: Path | None, expected: str, changes: dict[str, dict]) -> CatalogSnapshot:
    with transaction(path, legacy, expected) as session:
        for key, fields in changes.items():
            session.patch(key, fields)
        return session.commit()
