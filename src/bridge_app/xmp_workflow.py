"""Preview/confirm plans, catalog transactions and coupled asset/sidecar operations."""
from __future__ import annotations

import copy
import errno
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition, Event
from typing import Any, Callable

from .catalog import CatalogError, CatalogSnapshot, atomic_bytes, backup_bytes, digest, load_catalog, read_bytes, transaction
from .xmp_sidecar import MAX_XMP_BYTES, XmpError, embedded_packet, parse_packet, regular_asset, sidecar_bytes, sidecar_for, updated_packet, verify_guards


def _notify_progress(callback: Callable[[dict[str, Any]], None] | None, event: str, **values: Any) -> None:
    if callback is None:
        return
    try:
        callback({"event": event, **values})
    except Exception:
        # Progress is observational and must not change transaction behavior.
        pass


class TransferCancelled(Exception):
    """Raised at a safe point after a cooperative cancellation request."""


class TransferCancellationError(XmpError):
    """Cancellation could not fully restore the already completed file pairs."""


@dataclass(frozen=True)
class TransferControlState:
    pause_requested: bool
    paused: bool
    cancel_requested: bool
    committing: bool
    rolling_back: bool


class TransferControl:
    """Condition-based pause/cancel control with an atomic catalog-commit gate."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._pause_requested = False
        self._paused = False
        self._cancel_requested = False
        self._committing = False
        self._rolling_back = False

    def snapshot(self) -> TransferControlState:
        with self._condition:
            return TransferControlState(
                self._pause_requested, self._paused, self._cancel_requested,
                self._committing, self._rolling_back,
            )

    def request_pause(self) -> bool:
        with self._condition:
            if self._committing or self._rolling_back or self._cancel_requested:
                return False
            self._pause_requested = True
            self._condition.notify_all()
            return True

    def resume(self) -> bool:
        with self._condition:
            if self._committing or self._rolling_back or self._cancel_requested:
                return False
            self._pause_requested = False
            self._paused = False
            self._condition.notify_all()
            return True

    def cancel(self) -> bool:
        with self._condition:
            if self._committing or self._rolling_back:
                return False
            self._cancel_requested = True
            self._pause_requested = False
            self._condition.notify_all()
            return True

    def wake(self) -> None:
        with self._condition:
            self._condition.notify_all()

    def wait_for_event(self, event: Event) -> bool:
        with self._condition:
            while not event.is_set() and not self._cancel_requested:
                if self._pause_requested:
                    self._paused = True
                    self._condition.notify_all()
                    self._condition.wait()
                    continue
                self._condition.wait()
            self._paused = False
            self._condition.notify_all()
            return event.is_set() and not self._cancel_requested

    def checkpoint(self) -> None:
        with self._condition:
            while self._pause_requested and not self._cancel_requested and not self._committing:
                self._paused = True
                self._condition.notify_all()
                self._condition.wait()
            self._paused = False
            self._condition.notify_all()
            if self._cancel_requested and not self._committing:
                raise TransferCancelled("使用者要求取消")

    def enter_commit_gate(self) -> None:
        with self._condition:
            while self._pause_requested and not self._cancel_requested:
                self._paused = True
                self._condition.notify_all()
                self._condition.wait()
            self._paused = False
            if self._cancel_requested:
                raise TransferCancelled("使用者要求取消")
            self._committing = True
            self._pause_requested = False
            self._condition.notify_all()

    def begin_rollback(self) -> None:
        with self._condition:
            self._rolling_back = True
            self._pause_requested = False
            self._paused = False
            self._condition.notify_all()


def identity(path: Path) -> str:
    return str(path.resolve())


def association_guards(asset: Path) -> dict[Path, str]:
    return {candidate: digest(read_bytes(candidate, MAX_XMP_BYTES)) for candidate in (asset.with_name(asset.name + ".xmp"), asset.with_suffix(".xmp"))}


@dataclass
class XmpPlan:
    snapshot: CatalogSnapshot
    changes: dict[str, dict] = field(default_factory=dict)
    writes: dict[Path, tuple[bytes | None, bytes]] = field(default_factory=dict)
    guards: dict[Path, str] = field(default_factory=dict)
    associations: dict[Path, Path | None] = field(default_factory=dict)
    summary: list[str] = field(default_factory=list)
    embedded_guards: dict[Path, str] = field(default_factory=dict)
    source_guards: dict[Path, tuple] = field(default_factory=dict)

    def verify(self, published: set[Path] | None = None) -> None:
        published = published or set()
        for asset, expected in self.source_guards.items():
            regular_asset(asset)
            if stamp(asset) != expected:
                raise XmpError(f"來源影像在預覽後已改變；原操作已取消：{asset}")
        verify_guards({path: expected for path, expected in self.guards.items() if path not in published})
        for path in published:
            if digest(read_bytes(path, MAX_XMP_BYTES)) != digest(self.writes[path][1]):
                raise XmpError(f"已寫出的 XMP 在操作期間另有變更：{path}")
        for asset, associated in self.associations.items():
            new_target = asset.with_name(asset.name + ".xmp")
            expected = new_target if associated is None and new_target in published else associated
            if sidecar_for(asset) != expected:
                raise XmpError(f"來源或 XMP 關聯在預覽後改變：{asset}")
        for asset, expected in self.embedded_guards.items():
            if digest(embedded_packet(asset)) != expected:
                raise XmpError(f"內嵌 XMP 在預覽後改變：{asset}")


def preview_import(assets: list[Path], catalog: Path, legacy: Path) -> XmpPlan:
    plan = XmpPlan(load_catalog(catalog, legacy))
    for asset in assets:
        sidecar = sidecar_for(asset)
        plan.source_guards[asset] = stamp(asset)
        raw = sidecar_bytes(sidecar) if sidecar else embedded_packet(asset)
        if raw is None:
            raise XmpError(f"找不到唯一 XMP 副檔或可讀內嵌 XMP：{asset.name}")
        source_name = sidecar.name if sidecar else "內嵌 XMP（唯讀）"
        if sidecar is None:
            plan.embedded_guards[asset] = digest(raw)
        fields = parse_packet(raw).fields()
        if not fields:
            raise XmpError(f"XMP 沒有可匯入的 Rating／Label：{asset.name}")
        key = identity(asset)
        current = plan.snapshot.data.get(key, {})
        plan.changes[key] = fields
        plan.guards.update(association_guards(asset))
        plan.associations[asset] = sidecar
        changes = ", ".join(f"{name}: {current.get(name, '(未設定)')!r} → {value!r}" for name, value in fields.items())
        plan.summary.append(f"{asset.name} ← {source_name}\n  {changes}")
    return plan


def apply_import(plan: XmpPlan, catalog: Path, legacy: Path) -> CatalogSnapshot:
    with transaction(catalog, legacy, plan.snapshot.revision) as session:
        plan.verify()
        for key, fields in plan.changes.items():
            session.patch(key, fields)
        plan.verify()
        return session.commit()


def preview_export(assets: list[Path], catalog: Path, legacy: Path) -> XmpPlan:
    plan = XmpPlan(load_catalog(catalog, legacy))
    for asset in assets:
        associated = sidecar_for(asset)
        plan.source_guards[asset] = stamp(asset)
        target = associated or asset.with_name(asset.name + ".xmp")
        before = sidecar_bytes(target) if associated else None
        record = plan.snapshot.data.get(identity(asset), {})
        if "rating" not in record and "label" not in record:
            raise XmpError(f"本機目錄沒有可匯出的評分／標記；未用預設值清除 XMP：{asset.name}")
        rating, label = record.get("rating"), record.get("label")
        after = updated_packet(before, rating, label)
        previous = parse_packet(before).fields() if before else {}
        plan.writes[target] = (before, after)
        plan.guards.update(association_guards(asset))
        plan.associations[asset] = associated
        fields = {name: record[name] for name in ("rating", "label") if name in record}
        changes = ", ".join(f"{name}: {previous.get(name, '(未設定)')!r} → {value!r}" for name, value in fields.items())
        plan.summary.append(f"{asset.name} → {target.name} {'（更新並備份）' if before is not None else '（新增）'}\n  {changes}\n  本機未設定的欄位保留既有 XMP 值。")
    return plan


def atomic_new(path: Path, raw: bytes) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix="see-xmp-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # Exclusive atomic publication: a racing new file is never overwritten.
        os.link(temporary, path)
    except OSError as exc:
        raise XmpError(f"無法安全建立新 XMP：{path}：{exc}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def apply_export(plan: XmpPlan, catalog: Path, legacy: Path) -> list[Path]:
    changed = []
    backups = []
    with transaction(catalog, legacy, plan.snapshot.revision):
        plan.verify()
        for target, (before, after) in plan.writes.items():
            if before is not None:
                backups.append(backup_bytes(target, before, catalog.parent / "backups" / "xmp"))
        try:
            for target, (before, after) in plan.writes.items():
                plan.verify(set(changed))
                if digest(read_bytes(target, MAX_XMP_BYTES)) != digest(before):
                    raise XmpError(f"XMP 在寫入前改變：{target}")
                if before is None:
                    atomic_new(target, after)
                else:
                    atomic_bytes(target, after)
                changed.append(target)
                plan.verify(set(changed))
            if load_catalog(catalog, legacy).revision != plan.snapshot.revision:
                raise XmpError("目錄資料在匯出期間變更")
            plan.verify(set(changed))
        except Exception as exc:
            failures = []
            for target in reversed(changed):
                before, after = plan.writes[target]
                try:
                    if digest(read_bytes(target, MAX_XMP_BYTES)) != digest(after):
                        raise XmpError("檔案另有變更，未覆蓋")
                    if before is None:
                        target.unlink()
                    else:
                        atomic_bytes(target, before)
                except Exception as rollback:
                    failures.append(f"{target}：{rollback}")
            message = f"XMP 匯出未完成：{exc}"
            if failures:
                message += "\n部分回復失敗，請核對備份：\n" + "\n".join(failures)
            raise XmpError(message) from exc
    return backups


@dataclass
class FilePlan:
    operation: str
    snapshot: CatalogSnapshot
    photos: list[tuple[Path, Path]]
    pairs: list[tuple[Path, Path]]
    guards: dict[Path, tuple]
    associations: dict[Path, Path | None]
    destination_guards: dict[Path, str]
    skipped_photos: list[Path] = field(default_factory=list)
    replacements: list["ReplacementGroup"] = field(default_factory=list)


@dataclass(frozen=True)
class FileConflict:
    source: Path
    target: Path
    source_sidecar: Path | None
    target_sidecar: Path | None
    replace_allowed: bool
    replace_reason: str | None
    guards: dict[Path, tuple | None]


@dataclass(frozen=True)
class ConflictDecision:
    action: str
    apply_all: bool = False


@dataclass
class ReplacementGroup:
    source: Path
    targets: list[tuple[Path, tuple]]
    guards: dict[Path, tuple] = field(default_factory=dict)


def stamp(path: Path) -> tuple:
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def _conflict_guard(path: Path) -> tuple | None:
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return None
    attributes = getattr(stat, "st_file_attributes", 0)
    base = (stat.st_mode, stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_nlink, attributes)
    if path.suffix.lower() == ".xmp" and path.is_file() and not path.is_symlink() and not (attributes & 0x400):
        return (*base, digest(read_bytes(path, MAX_XMP_BYTES)))
    return base


def _verify_conflict_guards(guards: dict[Path, tuple | None]) -> None:
    for path, expected in guards.items():
        if _conflict_guard(path) != expected:
            raise XmpError(f"檔案在處理同名衝突時已改變，未執行操作：{path}")


def _sidecar_target_for(source_sidecar: Path | None, source: Path, target: Path) -> Path | None:
    if source_sidecar is None:
        return None
    return target.with_name(target.name + ".xmp") if source_sidecar.name == source.name + ".xmp" else target.with_suffix(".xmp")


def preview_file_operation(
    operation: str,
    sources: list[Path],
    catalog: Path,
    legacy: Path,
    *,
    destination: Path | None = None,
    rename: str | None = None,
    conflict_resolver: Callable[[FileConflict], ConflictDecision] | None = None,
) -> FilePlan:
    if operation not in ("copy", "move", "rename"):
        raise XmpError("不支援此檔案操作")
    snapshot = load_catalog(catalog, legacy)
    photos: list[tuple[Path, Path]] = []
    pairs: list[tuple[Path, Path]] = []
    guards: dict[Path, tuple] = {}
    associations: dict[Path, Path | None] = {}
    destination_guards: dict[Path, str] = {}
    skipped_photos: list[Path] = []
    replacements: list[ReplacementGroup] = []
    stem_targets: list[Path] = []
    reserved: set[str] = {str(path.resolve()).casefold() for path in sources}
    apply_all: ConflictDecision | None = None

    def key(path: Path) -> str:
        return str(path.resolve()).casefold()

    def candidate_sidecars(photo: Path) -> list[Path]:
        return [candidate for candidate in (photo.with_name(photo.name + ".xmp"), photo.with_suffix(".xmp")) if candidate.exists() or candidate.is_symlink()]

    def candidate_is_free(photo: Path, source: Path, source_sidecar: Path | None) -> bool:
        if photo.exists() or photo.is_symlink() or key(photo) in reserved or identity(photo) in snapshot.data:
            return False
        candidates = {photo.with_name(photo.name + ".xmp"), photo.with_suffix(".xmp")}
        if any(candidate.exists() or candidate.is_symlink() or key(candidate) in reserved for candidate in candidates):
            return False
        # A stem-level XMP (photo.xmp) cannot coexist safely with another
        # image using the same stem. Keep-both must reserve that stem too.
        if source_sidecar is not None and source_sidecar == source.with_suffix(".xmp"):
            siblings = [
                item for item in photo.parent.iterdir()
                if item != photo and item.suffix.lower() != ".xmp" and item.stem.casefold() == photo.stem.casefold()
            ]
            planned_siblings = [
                item for _, item in pairs
                if item.parent == photo.parent and item.suffix.lower() != ".xmp" and item.stem.casefold() == photo.stem.casefold()
            ]
            source_siblings = [
                item for item in sources
                if item.parent == photo.parent and item.suffix.lower() != ".xmp" and item.stem.casefold() == photo.stem.casefold()
            ]
            if siblings or planned_siblings or source_siblings:
                return False
        return True

    for source in sources:
        regular_asset(source)
        target = source.with_name(rename) if rename is not None else destination / source.name
        if target.suffix.lower() == ".xmp":
            raise XmpError("來源檔不能改名為保留的 .xmp 副檔格式")
        sidecar = sidecar_for(source)
        side_target = _sidecar_target_for(sidecar, source, target)
        target_side_candidates = candidate_sidecars(target)
        target_sidecar: Path | None = None
        replace_reason: str | None = None
        if target.exists() and not target.is_symlink() and target.is_file():
            try:
                target_sidecar = sidecar_for(target)
            except XmpError as exc:
                replace_reason = str(exc)
        elif target.exists() or target.is_symlink():
            replace_reason = "目的地是資料夾、連結或非一般檔案"
        elif target_side_candidates:
            replace_reason = "目的地已有未配對的 XMP"
        if target.is_file() and not target.is_symlink() and getattr(target.lstat(), "st_nlink", 1) > 1:
            replace_reason = "目的地與其他路徑共用同一檔案，不能安全取代"
        if target_sidecar is not None and target_sidecar.is_file() and getattr(target_sidecar.lstat(), "st_nlink", 1) > 1:
            replace_reason = "目的地 XMP 與其他路徑共用同一檔案，不能安全取代"
        batch_reserved = key(target) in reserved or (side_target is not None and key(side_target) in reserved)
        if batch_reserved and replace_reason is None:
            replace_reason = "此路徑已由本批其他檔案保留"
        replace_allowed = (
            target.is_file()
            and not target.is_symlink()
            and not (getattr(target.lstat(), "st_file_attributes", 0) & 0x400)
            and key(target) not in reserved
            and identity(target) not in {identity(item) for item in sources}
            and replace_reason is None
        )
        catalog_conflict = identity(target) in snapshot.data and identity(target) != identity(source)
        if catalog_conflict and not target.exists() and replace_reason is None:
            replace_reason = "目的地已有評分與標記"
        has_conflict = target.exists() or target.is_symlink() or bool(target_side_candidates) or catalog_conflict or batch_reserved
        decision: ConflictDecision | None = None
        conflict_guards: dict[Path, tuple | None] = {}
        if has_conflict and conflict_resolver is None:
            conflict_path = target if target.exists() or target.is_symlink() or catalog_conflict or batch_reserved or not target_side_candidates else target_side_candidates[0]
            raise XmpError(f"目的地已有檔案或 XMP，未覆蓋任何檔案：{conflict_path}")
        if has_conflict:
            conflict_guards = {source: _conflict_guard(source), target: _conflict_guard(target)}
            if sidecar is not None:
                conflict_guards[sidecar] = _conflict_guard(sidecar)
            for candidate in (target.with_name(target.name + ".xmp"), target.with_suffix(".xmp")):
                conflict_guards[candidate] = _conflict_guard(candidate)
            conflict = FileConflict(source, target, sidecar, target_sidecar, replace_allowed, replace_reason, conflict_guards)
            if apply_all is not None and (apply_all.action != "replace" or replace_allowed):
                decision = apply_all
            else:
                decision = conflict_resolver(conflict)
            if not isinstance(decision, ConflictDecision) or decision.action not in {"replace", "keep_both", "skip"}:
                raise XmpError("同名衝突選擇無效，未修改檔案")
            _verify_conflict_guards(conflict_guards)
            if decision.action == "replace" and not replace_allowed:
                raise XmpError(f"不能安全取代目的地：{replace_reason or target}")
            if decision.apply_all:
                apply_all = decision

        if decision is not None and decision.action == "skip":
            skipped_photos.append(source)
            continue
        if decision is not None and decision.action == "keep_both":
            suffix_index = 2
            while True:
                candidate = target.with_name(f"{target.stem} ({suffix_index}){target.suffix}")
                candidate_side = _sidecar_target_for(sidecar, source, candidate)
                if candidate_is_free(candidate, source, sidecar):
                    target, side_target = candidate, candidate_side
                    break
                suffix_index += 1

        allowed_replacing = set()
        if decision is not None and decision.action == "replace":
            allowed_replacing.add(target)
            if target_sidecar is not None:
                allowed_replacing.add(target_sidecar)

        photos.append((source, target))
        additions = [(source, target)]
        if sidecar is not None and side_target is not None:
            if side_target == target.with_suffix(".xmp"):
                stem_targets.append(target)
                siblings = [p for p in target.parent.iterdir() if p.is_file() and p.suffix.lower() != ".xmp" and p.stem.casefold() == target.stem.casefold() and p != source and p not in allowed_replacing]
                if siblings:
                    raise XmpError(f"目的地會造成共用 XMP 關聯：{side_target}")
            if sidecar != side_target:
                additions.append((sidecar, side_target))

        if decision is not None and decision.action == "replace":
            replacement_targets = [(target, tuple(conflict_guards[target][1:4]))]
            if target_sidecar is not None:
                replacement_targets.append((target_sidecar, tuple(conflict_guards[target_sidecar][1:4])))
            replacements.append(ReplacementGroup(
                source,
                replacement_targets,
                {path: conflict_guards[path] for path, _ in replacement_targets},
            ))
        for candidate in (target.with_name(target.name + ".xmp"), target.with_suffix(".xmp")):
            if conflict_guards and candidate in conflict_guards:
                state = conflict_guards[candidate]
                candidate_digest = state[-1] if state is not None and len(state) > 6 else digest(None)
                if candidate in allowed_replacing:
                    destination_guards[candidate] = candidate_digest
                    continue
                if state is not None:
                    raise XmpError(f"目的地已有無關的 XMP，未建立新的錯誤關聯：{candidate}")
                destination_guards[candidate] = digest(None)
                continue
            if candidate in allowed_replacing:
                destination_guards[candidate] = digest(read_bytes(candidate, MAX_XMP_BYTES))
                continue
            raw = read_bytes(candidate, MAX_XMP_BYTES)
            if raw is not None:
                raise XmpError(f"目的地已有無關的 XMP，未建立新的錯誤關聯：{candidate}")
            destination_guards[candidate] = digest(raw)
        associations[source] = sidecar
        for old, new in additions:
            if (new.exists() or new.is_symlink()) and new not in allowed_replacing:
                raise XmpError(f"目的地已有檔案或發生整組碰撞，未搬動任何檔案：{new}")
            if key(new) in reserved and new not in allowed_replacing:
                raise XmpError(f"本批次已保留此路徑，未搬動任何檔案：{new}")
            if key(new) in {key(existing) for _, existing in pairs}:
                raise XmpError(f"目的地已有整批路徑碰撞，未搬動任何檔案：{new}")
            reserved.add(key(new))
            original_guard = conflict_guards.get(old)
            guards[old] = tuple(original_guard[1:4]) if original_guard is not None else stamp(old)
            pairs.append((old, new))
    for target in stem_targets:
        if sum(other.parent == target.parent and other.stem.casefold() == target.stem.casefold() for _, other in photos) != 1:
            raise XmpError(f"整批目的地會讓多個來源共用 XMP：{target.stem}.xmp")
    return FilePlan(operation, snapshot, photos, pairs, guards, associations, destination_guards, skipped_photos, replacements)


def copy_exclusive(
    source: Path,
    target: Path,
    progress: Callable[[dict[str, Any]], None] | None = None,
    *,
    mode: str = "copy",
    control: TransferControl | None = None,
) -> tuple:
    temporary = None
    total_bytes = source.stat().st_size
    written = 0
    last_update = 0.0
    published = False
    published_stamp: tuple | None = None
    active_error: BaseException | None = None

    def notify_bytes(event: str) -> None:
        _notify_progress(
            progress, event, source=source, target=target, total_bytes=total_bytes,
            written=written, mode=mode, monotonic_time=time.monotonic(),
        )

    try:
        with source.open("rb") as input_stream, tempfile.NamedTemporaryFile(dir=target.parent, prefix="see-copy-", suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            if control is not None:
                control.checkpoint()
            notify_bytes("file_bytes_started")
            while True:
                if control is not None:
                    control.checkpoint()
                block = input_stream.read(1024 * 1024)
                if not block:
                    break
                view = memoryview(block)
                offset = 0
                while offset < len(view):
                    if control is not None:
                        control.checkpoint()
                    count = output.write(view[offset:])
                    if count is None or count <= 0:
                        raise OSError("Short write while copying to temporary file")
                    offset += count
                    written += count
                    now = time.monotonic()
                    if now - last_update >= 0.1:
                        notify_bytes("file_bytes_progress")
                        last_update = now
            # Force the final actual write count even for empty or very fast files.
            if control is not None:
                control.checkpoint()
            notify_bytes("file_bytes_written")
            notify_bytes("file_publish_started")
            output.flush()
            os.fsync(output.fileno())
        shutil.copystat(source, temporary)
        if control is not None:
            control.checkpoint()
        published_stamp = stamp(temporary)
        os.link(temporary, target)
        published = True
        return published_stamp
    except BaseException as exc:
        active_error = exc
        raise
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                residuals = [str(temporary)]
                if published and target.exists():
                    try:
                        if stamp(target) == published_stamp:
                            target.unlink()
                        else:
                            residuals.append(str(target) + "（目的地內容已改變，保留）")
                    except OSError:
                        residuals.append(str(target))
                message = f"無法清除暫存檔：{cleanup_error}；請核對路徑：" + "、".join(residuals)
                if isinstance(active_error, TransferCancelled) or (
                    control is not None and control.snapshot().cancel_requested
                ):
                    raise TransferCancellationError(message) from cleanup_error
                raise XmpError(message) from cleanup_error


def move_exclusive(
    source: Path,
    target: Path,
    progress: Callable[[dict[str, Any]], None] | None = None,
    *,
    control: TransferControl | None = None,
) -> tuple:
    source_stamp = stamp(source)
    try:
        if control is not None:
            control.checkpoint()
        if os.name == "nt":
            source.rename(target)  # Windows rename refuses an existing destination.
        else:
            os.link(source, target)
            try:
                source.unlink()
            except OSError:
                target.unlink()
                raise
        return source_stamp
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        copied = copy_exclusive(source, target, progress, mode="move-fallback", control=control)
        try:
            if control is not None:
                control.checkpoint()
            if not target.exists() or stamp(target) != copied:
                if control is not None and control.snapshot().cancel_requested:
                    raise TransferCancellationError(
                        f"取消時目的地已變更或消失，未移除來源：{source}；請核對目的地：{target}"
                    )
                raise XmpError(f"目的地在搬移期間改變，未移除來源：{source} → {target}")
            source.unlink()
        except Exception as exc:
            target_exists = target.exists()
            try:
                target_matches = target_exists and stamp(target) == copied
            except OSError:
                target_matches = False
            if not target_exists:
                if isinstance(exc, TransferCancelled) or (
                    control is not None and control.snapshot().cancel_requested
                ):
                    raise TransferCancellationError(
                        f"取消時目的地已消失，來源仍在：{source}；請核對目的地：{target}"
                    ) from exc
                raise
            if target_matches:
                try:
                    target.unlink()
                except OSError as cleanup_error:
                    if isinstance(exc, TransferCancelled):
                        raise TransferCancellationError(
                            f"取消時無法清理搬移目的檔：{target}；來源仍在：{source}；{cleanup_error}"
                        ) from exc
                    raise
            elif isinstance(exc, TransferCancelled) or (
                control is not None and control.snapshot().cancel_requested
            ):
                raise TransferCancellationError(
                    f"取消時目的地內容已改變，未移除且保留：{target}；來源仍在：{source}"
                ) from exc
            raise
        return copied


def apply_file_operation(
    plan: FilePlan,
    catalog: Path,
    legacy: Path,
    *,
    progress: Callable[[dict[str, Any]], None] | None = None,
    control: TransferControl | None = None,
) -> CatalogSnapshot:
    completed = []
    staged_replacements: list[tuple[Path, Path, Path, tuple]] = []
    replacement_dirs: list[Path] = []
    total = len(plan.pairs)
    _notify_progress(progress, "preflight_started_apply", total=total)
    with transaction(catalog, legacy, plan.snapshot.revision) as session:
        verify_guards(plan.destination_guards)
        replacement_targets = {path for group in plan.replacements for path, _ in group.targets}
        for group in plan.replacements:
            for path, expected in group.targets:
                if (
                    path.is_symlink()
                    or not path.is_file()
                    or (getattr(path.lstat(), "st_file_attributes", 0) & 0x400)
                    or getattr(path.lstat(), "st_nlink", 1) > 1
                    or stamp(path) != expected
                    or (group.guards and _conflict_guard(path) != group.guards[path])
                ):
                    raise XmpError(f"目的地在確認後已改變，未取代任何檔案：{path}")
        for source, sidecar in plan.associations.items():
            if sidecar_for(source) != sidecar:
                raise XmpError(f"XMP 關聯在確認後改變：{source}")
        for source, target in plan.pairs:
            if stamp(source) != plan.guards[source] or ((target.exists() or target.is_symlink()) and target not in replacement_targets):
                raise XmpError(f"來源或目的地在確認後改變：{source} → {target}")
        for source, target in plan.photos:
            associated = plan.associations[source]
            if associated is not None and associated.name != source.name + ".xmp":
                replacing_for_source = {
                    path for group in plan.replacements if group.source == source for path, _ in group.targets
                }
                siblings = [p for p in target.parent.iterdir() if p.is_file() and p.suffix.lower() != ".xmp" and p.stem.casefold() == target.stem.casefold() and p != source and p not in replacing_for_source]
                if siblings:
                    raise XmpError(f"目的地在確認後出現同名影像，未搬動任何檔案：{target.stem}.xmp")
        _notify_progress(progress, "preflight_completed", total=total)
        if control is not None:
            control.checkpoint()
        try:
            for group in plan.replacements:
                backup_dir = Path(tempfile.mkdtemp(prefix=".see-replace-", dir=group.targets[0][0].parent))
                replacement_dirs.append(backup_dir)
                for index, (original, expected) in enumerate(group.targets):
                    if (
                        not original.exists()
                        or original.is_symlink()
                        or getattr(original.lstat(), "st_nlink", 1) > 1
                        or stamp(original) != expected
                        or (group.guards and _conflict_guard(original) != group.guards[original])
                    ):
                        raise XmpError(f"目的地在取代前改變，未覆蓋：{original}")
                    backup = backup_dir / f"{index:04d}.bak"
                    os.rename(original, backup)
                    staged_replacements.append((group.source, original, backup, expected))
                    if stamp(backup) != expected:
                        raise XmpError(f"目的地在暫存時改變；已保留原內容於：{backup}")
                    if control is not None:
                        control.checkpoint()
            for index, (source, target) in enumerate(plan.pairs, start=1):
                if control is not None:
                    control.checkpoint()
                _notify_progress(
                    progress, "pair_started", index=index, total=total,
                    completed=len(completed), source=source, target=target,
                )
                transfer = copy_exclusive if plan.operation == "copy" else move_exclusive
                if progress is None and control is None:
                    actual_stamp = transfer(source, target)
                elif control is None:
                    actual_stamp = transfer(source, target, progress)
                else:
                    actual_stamp = transfer(source, target, progress, control=control)
                completed.append((source, target, actual_stamp if actual_stamp is not None else stamp(target)))
                _notify_progress(
                    progress, "pair_completed", index=index, total=total,
                    completed=len(completed), source=source, target=target,
                )
            own_targets = {target for _, target in plan.pairs}
            verify_guards({path: expected for path, expected in plan.destination_guards.items() if path not in own_targets and path not in replacement_targets})
            for source, target in plan.photos:
                associated = plan.associations[source]
                expected = None if associated is None else (target.with_name(target.name + ".xmp") if associated.name == source.name + ".xmp" else target.with_suffix(".xmp"))
                if sidecar_for(target) != expected:
                    raise XmpError(f"目的地 XMP 關聯在操作期間改變：{target}")
            for source, target in plan.photos:
                old = identity(source)
                if any(group.source == source for group in plan.replacements):
                    session.data.pop(identity(target), None)
                if old in session.data:
                    session.data[identity(target)] = copy.deepcopy(session.data[old])
                    if plan.operation != "copy":
                        session.data.pop(old)
            if control is not None:
                control.enter_commit_gate()
            _notify_progress(progress, "catalog_commit_started", total=total, completed=len(completed))
            snapshot = session.commit()
            _notify_progress(progress, "catalog_commit_completed", total=total, completed=len(completed))
            cleanup_warnings: list[str] = []
            for _, original, backup, expected in staged_replacements:
                try:
                    if not backup.exists() or stamp(backup) != expected:
                        cleanup_warnings.append(f"{backup}（暫存內容已改變，保留）")
                    else:
                        backup.unlink()
                except Exception as cleanup_error:
                    cleanup_warnings.append(f"{backup}：{cleanup_error}")
            for backup_dir in replacement_dirs:
                try:
                    backup_dir.rmdir()
                except Exception as cleanup_error:
                    cleanup_warnings.append(f"{backup_dir}：{cleanup_error}")
            if cleanup_warnings:
                _notify_progress(progress, "replacement_cleanup_warning", paths=tuple(cleanup_warnings))
            return snapshot
        except Exception as exc:
            failures = []
            rolled_back = 0
            if control is not None:
                control.begin_rollback()
            _notify_progress(progress, "rollback_started", total=total, completed=len(completed))
            for index, (source, target, expected) in enumerate(reversed(completed), start=1):
                _notify_progress(
                    progress, "rollback_pair_started", index=index, total=len(completed),
                    rolled_back=rolled_back, source=source, target=target,
                )
                try:
                    if not target.exists() or stamp(target) != expected:
                        raise XmpError("目的地另有變更，未自動回復")
                    if plan.operation == "copy":
                        target.unlink()
                    elif source.exists():
                        raise XmpError("原路徑已被其他檔案佔用")
                    else:
                        move_exclusive(target, source)
                    rolled_back += 1
                    _notify_progress(
                        progress, "rollback_pair_completed", index=index, total=len(completed),
                        rolled_back=rolled_back, source=source, target=target,
                    )
                except Exception as rollback:
                    failures.append(f"{source} ← {target}：{rollback}")
                    _notify_progress(
                        progress, "rollback_pair_failed", index=index, total=len(completed),
                        rolled_back=rolled_back, source=source, target=target, error=str(rollback),
                    )
            for source, original, backup, expected in reversed(staged_replacements):
                try:
                    if not backup.exists() or stamp(backup) != expected:
                        raise XmpError("暫存中的目的地內容已改變，保留備份未覆蓋：" + str(backup))
                    if original.exists() or original.is_symlink():
                        raise XmpError("原目的地已被其他檔案佔用，保留備份：" + str(original))
                    os.rename(backup, original)
                    if stamp(original) != expected:
                        raise XmpError("恢復後的目的地內容戳記不符：" + str(original))
                except Exception as restore_error:
                    failures.append(f"原目的地 {original}（備份 {backup}）：{restore_error}")
            for backup_dir in replacement_dirs:
                try:
                    backup_dir.rmdir()
                except OSError as cleanup_error:
                    if backup_dir.exists():
                        failures.append(f"暫存目錄 {backup_dir}：{cleanup_error}")
            _notify_progress(
                progress, "rollback_completed", total=total, completed=len(completed),
                rolled_back=rolled_back, failures=tuple(failures),
            )
            message = f"整組檔案操作未完成：{exc}"
            if failures:
                message += "\n部分回復失敗，請保留檔案並核對路徑：\n" + "\n".join(failures)
                if isinstance(exc, TransferCancelled):
                    raise TransferCancellationError(message) from exc
            if isinstance(exc, TransferCancellationError):
                raise TransferCancellationError(message) from exc
            if isinstance(exc, TransferCancelled):
                raise exc
            raise XmpError(message) from exc


def trash_group(sources: list[Path]) -> list[Path]:
    result = []
    for source in sources:
        regular_asset(source)
        associated = sidecar_for(source)
        for candidate in (source, associated):
            if candidate is not None and candidate not in result:
                result.append(candidate)
    return result
