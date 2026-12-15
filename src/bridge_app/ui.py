from __future__ import annotations

import os
import sys
from collections import OrderedDict, deque
from pathlib import Path
from threading import Event
from typing import Any
from weakref import ref as weakref_ref

from PySide6.QtCore import QDir, QEvent, QObject, QPointF, QRunnable, QSize, Qt, QThreadPool, QTimer, QItemSelectionModel, Signal, Slot
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QIcon, QImage, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFileSystemModel,
    QFormLayout,
    QFrame,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolBar,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid as qt_is_valid

from .formats import classify
from .printing import can_print, show_print_dialog, show_print_preview, print_icon
from . import metadata, thumbnailer
from .metadata import STATE_DIR, file_identity, get_file_metadata, read_ratings_snapshot, update_ratings
from .catalog import CatalogError, transaction
from . import xmp_workflow
from .thumbnailer import fallback_pixmap, make_preview, make_thumbnail
from .settings import SettingsError, merge_settings, read_settings
from .preferences_dialog import PreferencesDialog

_APP_ICON = Path(__file__).resolve().parent / "assets" / "see.ico"
_APP_USER_MODEL_ID = "F.AI.SEE.ImageViewer"
from .file_operation_dialogs import (
    FileOperationSummaryDialog,
    RenameDialog,
    RecycleConfirmationDialog,
    TransferDialog,
)
from .transfer_progress import TransferProgressDialog
from .theme import apply_theme, polish_window
from .viewer_state import FIT_MODES, ViewerState, bounded_zoom
from .wheel_steps import WheelSteps


PATH_ROLE = int(Qt.ItemDataRole.UserRole) + 1

# 這些副檔名沒有縮圖，但右側預覽直接顯示文字內文
TEXT_PREVIEW_EXTS = {
    ".txt", ".md", ".csv", ".json", ".xml", ".log", ".ini", ".cfg", ".yaml", ".yml",
    ".py", ".js", ".ts", ".html", ".htm", ".css", ".bat", ".cmd", ".ps1", ".sh", ".srt",
}
TEXT_PREVIEW_MAX_BYTES = 32 * 1024

SETTINGS_FILE = STATE_DIR / "settings.json"


def load_start_folder() -> Path:
    """上次開的資料夾優先；再來是環境變數 SEE_START_FOLDER；都沒有才用家目錄。"""
    try:
        data = read_settings(SETTINGS_FILE)
        value = data.get("last_folder", "")
        last = Path(value) if isinstance(value, str) and value.strip() else None
        if last is not None and last.is_dir():
            return last
    except SettingsError as exc:
        QMessageBox.warning(None, "設定讀取失敗", str(exc))
    configured = os.environ.get("SEE_START_FOLDER", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_dir():
            return candidate
    return Path.home()


def save_start_folder(folder: Path, parent: QWidget | None = None) -> None:
    try:
        merge_settings(SETTINGS_FILE, {"last_folder": str(folder)})
    except SettingsError as exc:
        QMessageBox.warning(parent, "設定未儲存", str(exc))


def read_text_snippet(path: Path) -> str | None:
    if path.suffix.lower() not in TEXT_PREVIEW_EXTS:
        return None
    try:
        with path.open("rb") as stream:
            raw = stream.read(TEXT_PREVIEW_MAX_BYTES + 1)
    except OSError:
        return None
    truncated = len(raw) > TEXT_PREVIEW_MAX_BYTES
    raw = raw[:TEXT_PREVIEW_MAX_BYTES]
    for enc in ("utf-8-sig", "cp950"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    if truncated:
        text += "\n\n…（檔案較大，僅預覽前 32KB）"
    return text


def source_stamp(path: Path) -> tuple:
    try:
        value = path.stat()
        return value.st_size, value.st_mtime_ns, value.st_ino
    except OSError:
        return ()


class DecodeSignals(QObject):
    completed = Signal(int, object, object, str)
    media_ready = Signal(object, object)


class DecodeJob(QRunnable):
    """Only QImage decoding runs here. Items, icons and pixmaps stay on the GUI thread."""
    def __init__(self, number: int, key: tuple, path: Path, size: int, cancel: Event):
        super().__init__()
        self.number, self.key, self.path, self.size, self.cancel = number, key, path, size, cancel
        self.signals = DecodeSignals()

    def run(self) -> None:
        result, error = QImage(), ""
        try:
            if not self.cancel.is_set():
                kind = self.key[1]
                if kind == "lightbox_native":
                    result = thumbnailer.make_viewer_original_image(self.path, cancel_event=self.cancel)
                else:
                    loader = thumbnailer.make_preview_image if kind in ("preview", "lightbox_preview") else thumbnailer.make_thumbnail_image
                    result = loader(self.path, self.size, cancel_event=self.cancel)
                if not isinstance(result, QImage):
                    result = QImage()
                if self.cancel.is_set():
                    result = QImage()
        except Exception as exc:
            error = str(exc)
        details = {}
        if not self.cancel.is_set() and self.key[1] == "thumbnail":
            try:
                from .iphone_media import media_details
                details = media_details(self.path, cancel_event=self.cancel)
            except Exception:
                pass  # Optional metadata cannot prevent completion of a decode job.
        try:
            if details and not self.cancel.is_set():
                self.signals.media_ready.emit(self.key, details)
            self.signals.completed.emit(self.number, self.key, result, error)
        except RuntimeError:
            # Qt may destroy the signal source while an already-cancelled job exits.
            if not self.cancel.is_set():
                raise


class Lightbox(QWidget):
    """Named viewer modes; numeric zoom is measured in physical source pixels."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.paths: list[Path] = []
        self.index = 0
        try:
            self.state = ViewerState.from_settings(read_settings(SETTINGS_FILE))
        except (SettingsError, ValueError) as exc:
            self.state = ViewerState()
            QMessageBox.warning(self, "檢視設定無效", f"{exc}\n本次先使用滿版檢視；原設定檔未改寫。")
        self._active_mode = "fit"
        self._active_zoom = 1.0
        self._unavailable = False
        self._decode_generation = 0
        self._decode_serial = 0
        self._active_decode_number: int | None = None
        self._active_decode_key: tuple | None = None
        self._active_decode_cancel: Event | None = None
        # The destroyed callback captures only this plain-Python holder, never
        # the QObject wrapper, so it remains safe after Qt invalidates `self`.
        self._decode_lifecycle = {"cancel": None}
        lifecycle = self._decode_lifecycle
        self.destroyed.connect(
            lambda *_args, holder=lifecycle: holder["cancel"].set()
            if holder["cancel"] is not None else None
        )
        self._pending_decode: tuple | None = None
        self._pending_intent: dict[str, Any] | None = None
        self._preview_ready = False
        self._session_active = False
        self._dpr_pending = False
        self._wheel = WheelSteps()
        self._zoom_wheel = WheelSteps()
        self._wheel_control = False
        self.native_loaded = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.scene = QGraphicsScene(self)
        self.pix_item = self.scene.addPixmap(QPixmap())
        self.view = QGraphicsView(self.scene, self)
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.NoAnchor)
        self.view.setBackgroundBrush(QColor(9, 11, 15))
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # 鍵盤事件留給 Lightbox 本體
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.viewport().installEventFilter(self)

        self.viewer_toolbar = QWidget(self)
        tools = QHBoxLayout(self.viewer_toolbar)
        tools.setContentsMargins(0, 0, 0, 0)
        tools.setSpacing(4)
        self.mode_buttons = {}
        for mode, text in (("fit", "滿版 F"), ("fit_width", "適寬 W"), ("fit_height", "適高 H"), ("actual", "原寸 1")):
            button = QPushButton(text, self.viewer_toolbar)
            button.setCheckable(True)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(lambda checked=False, chosen=mode: self.select_mode(chosen))
            self.mode_buttons[mode] = button
            tools.addWidget(button)
        self.zoom_out_button = QPushButton("縮小 −", self.viewer_toolbar)
        self.zoom_in_button = QPushButton("放大 +", self.viewer_toolbar)
        for button, action in ((self.zoom_out_button, self.zoom_out), (self.zoom_in_button, self.zoom_in)):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(action)
            button.setToolTip(button.text() + "（Ctrl＋滾輪）")
            tools.addWidget(button)
        self.zoom_lock_button = QPushButton("鎖定縮放 L", self.viewer_toolbar)
        self.zoom_lock_button.setCheckable(True)
        self.zoom_lock_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.zoom_lock_button.clicked.connect(self.toggle_zoom_lock)
        tools.addWidget(self.zoom_lock_button)
        self.live_button = QPushButton("▶ Live Photo", self.viewer_toolbar)
        self.live_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.live_button.clicked.connect(self.play_live_photo)
        self.live_button.hide()
        tools.addWidget(self.live_button)
        self.hdr_button = QPushButton("HDR 顯示", self.viewer_toolbar)
        self.hdr_button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hdr_button.setToolTip("在已啟用 HDR 的螢幕開啟高動態範圍照片")
        self.hdr_button.clicked.connect(lambda: self.parentWidget().open_native_hdr(self.paths[self.index]) if self.paths else None)
        self.hdr_button.hide()
        tools.addWidget(self.hdr_button)
        self.print_button = QPushButton("列印", self.viewer_toolbar)
        self.print_button.setIcon(print_icon())
        self.print_button.setToolTip("列印目前圖片（Ctrl+P）；同一畫面即時預覽")
        self.print_button.clicked.connect(self.print_current)
        tools.addWidget(self.print_button)
        tools.addStretch(1)

        self.info_label = QLabel(self)
        self.info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.info_label.setTextFormat(Qt.TextFormat.PlainText)
        self.info_label.setWordWrap(True)
        self._display_timer = QTimer(self)
        self._display_timer.setSingleShot(True)
        self._display_timer.timeout.connect(self.reapply_display)
        self.sync_controls()
        self.hide()

    def print_current(self) -> None:
        if self.paths and can_print([self.paths[self.index]]):
            show_print_dialog([self.paths[self.index]], self)

    def preview_current(self) -> None:
        if self.paths and can_print([self.paths[self.index]]):
            show_print_preview([self.paths[self.index]], self)

    @property
    def fit_mode(self) -> bool:
        return self._active_mode in FIT_MODES

    def sync_controls(self) -> None:
        requested_mode = self._pending_intent.get("mode") if self._pending_intent else self._active_mode
        requested_lock = self._pending_intent.get("lock_update") if self._pending_intent else None
        for mode, button in self.mode_buttons.items():
            button.setChecked(mode == requested_mode)
        self.zoom_lock_button.setChecked(self.state.zoom_locked if requested_lock is None else bool(requested_lock))
        self.print_button.setEnabled(bool(self.paths) and can_print([self.paths[self.index]]))

    def persist_viewer_state(self) -> None:
        try:
            settings = self.state.settings()
            if self.state.mode == "manual" and not self.native_loaded:
                # A vector/fallback preview has no source-pixel zoom to restore.
                settings.update(viewer_mode="fit", viewer_physical_zoom=1.0, viewer_zoom_locked=False)
            merge_settings(SETTINGS_FILE, settings)
        except SettingsError as exc:
            QMessageBox.warning(self, "檢視設定未儲存", f"{exc}\n目前檢視仍可使用；重開程式會沿用上次成功儲存的設定。")

    def normalized_center(self) -> QPointF:
        rect = self.scene.sceneRect()
        point = self.view.mapToScene(self.view.viewport().rect().center())
        return QPointF(
            max(0.0, min(1.0, (point.x() - rect.left()) / max(1.0, rect.width()))),
            max(0.0, min(1.0, (point.y() - rect.top()) / max(1.0, rect.height()))),
        )

    def _mode_requires_native(self, mode: str) -> bool:
        if mode in ("actual", "manual"):
            return True
        return bool(
            self.paths
            and mode in ("fit_width", "fit_height")
            and classify(self.paths[self.index]).group in ("image", "raw", "psd")
        )

    def _cancel_active_decode(self) -> None:
        if self._active_decode_cancel is not None:
            self._active_decode_cancel.set()

    def cancel_pending_decodes(self) -> None:
        """Invalidate this Lightbox session; running C decoders may finish later."""
        self._session_active = False
        self._decode_generation += 1
        self._decode_serial += 1
        self._pending_intent = None
        self._pending_decode = None
        self._cancel_active_decode()
        self.sync_controls()

    def _queue_decode(self, kind: str, size: int) -> None:
        if not self.paths or not self._session_active:
            return
        path = self.paths[self.index]
        self._decode_serial += 1
        cancel = Event()
        key = (
            self._decode_generation,
            f"lightbox_{kind}",
            str(path),
            size,
            source_stamp(path),
            self._decode_serial,
            self.index,
        )
        self._pending_decode = (key, path, size, cancel)
        if self._active_decode_number is not None:
            self._cancel_active_decode()
            return
        self._start_pending_decode()

    def _start_pending_decode(self) -> None:
        if self._active_decode_number is not None or self._pending_decode is None:
            return
        key, path, size, cancel = self._pending_decode
        self._pending_decode = None
        if not self._session_active or cancel.is_set():
            return
        owner = self.parentWidget()
        if owner is None or not qt_is_valid(owner):
            cancel.set()
            return
        number = owner.start_lightbox_decode(self, key, path, size, cancel)
        if number is None:
            cancel.set()
            return
        self._active_decode_number = number
        self._active_decode_key = key
        self._active_decode_cancel = cancel
        self._decode_lifecycle["cancel"] = cancel

    def _request_native(self) -> None:
        if self.native_loaded or not self.paths or not self._session_active:
            return
        if self._active_decode_key and self._active_decode_key[1] == "lightbox_native":
            return
        if self._active_decode_key and self._active_decode_key[1] == "lightbox_preview":
            # Let the current preview finish first, then promote its dimensions to native.
            return
        if self._pending_decode and self._pending_decode[0][1] == "lightbox_preview":
            return
        self._queue_decode("native", 0)

    def _apply_pending_intent(self) -> bool:
        intent = self._pending_intent
        if intent is None:
            return False
        mode = intent["mode"]
        if self._mode_requires_native(mode) and not self.native_loaded:
            self._request_native()
            return False
        if not self._preview_ready and not self.native_loaded:
            return False
        zoom = intent["zoom"]
        if intent.get("zoom_from_preview"):
            if not self.native_loaded:
                return False
            native_width = max(1.0, float(self.pix_item.pixmap().width()))
            zoom = (
                float(intent["preview_zoom"])
                * float(intent["preview_width"])
                / native_width
                * float(intent["factor_product"])
            )
        if not self.apply_view(
            mode,
            zoom,
            center=intent["center"],
            require_native=self._mode_requires_native(mode),
        ):
            return False
        self._restore_zoom_anchor(intent.get("anchor"))
        if intent.get("commit_state", True):
            self.state.mode = mode
            if mode == "actual":
                self.state.physical_zoom = 1.0
            elif mode not in FIT_MODES:
                self.state.physical_zoom = self._active_zoom
            if intent.get("lock_update") is not None:
                self.state.zoom_locked = bool(intent["lock_update"])
            if intent.get("persist", True):
                self.persist_viewer_state()
        self._pending_intent = None
        self._unavailable = False
        self.sync_controls()
        self.update_info()
        return True

    def _set_intent(
        self,
        mode: str,
        zoom: float,
        *,
        center: QPointF | None = None,
        persist: bool = True,
        lock_update: bool | None = None,
        commit_state: bool = True,
        zoom_from_preview: bool = False,
        factor_product: float = 1.0,
    ) -> None:
        position = QPointF(center) if center is not None else self.normalized_center()
        if lock_update is None and self._pending_intent is not None:
            # Preserve an uncommitted lock toggle when a later zoom/mode intent
            # replaces the pending request.
            lock_update = self._pending_intent.get("lock_update")
        preview_width = max(1.0, float(self.pix_item.pixmap().width())) if self._preview_ready else None
        preview_zoom = self._active_zoom if self._preview_ready else None
        self._pending_intent = {
            "mode": mode,
            "zoom": zoom,
            "center": position,
            "persist": persist,
            "lock_update": lock_update,
            "commit_state": commit_state,
            "zoom_from_preview": zoom_from_preview,
            "factor_product": factor_product,
            "preview_width": preview_width,
            "preview_zoom": preview_zoom,
        }
        self.sync_controls()
        if not self._mode_requires_native(mode) and self._active_decode_key and self._active_decode_key[1] == "lightbox_native":
            self._decode_serial += 1
            self._pending_decode = None
            self._cancel_active_decode()
        if self._mode_requires_native(mode) and not self.native_loaded:
            if self._preview_ready:
                self._request_native()
            # If a preview is still running, its completion will start native decode.
        elif self._preview_ready or self.native_loaded:
            self._apply_pending_intent()
        elif not self._active_decode_key:
            self._queue_decode("preview", 6000)
        self.update_info()

    def _decode_finished(self, number: int, key: tuple, image: QImage, error: str) -> None:
        if number != self._active_decode_number:
            return
        finished_cancel = self._active_decode_cancel
        was_cancelled = finished_cancel.is_set() if finished_cancel is not None else False
        self._active_decode_number = None
        self._active_decode_key = None
        self._active_decode_cancel = None
        if self._decode_lifecycle["cancel"] is finished_cancel:
            self._decode_lifecycle["cancel"] = None
        current = bool(
            self._session_active
            and not was_cancelled
            and key[0] == self._decode_generation
            and key[5] == self._decode_serial
            and self.paths
            and key[6] == self.index
            and key[2] == str(self.paths[self.index])
            and key[4] == source_stamp(Path(key[2]))
        )
        kind = key[1]
        if current:
            if kind == "lightbox_preview":
                try:
                    pix = QPixmap.fromImage(image) if not image.isNull() else QPixmap()
                except (RuntimeError, MemoryError):
                    pix = QPixmap()
                if pix.isNull():
                    try:
                        pix = fallback_pixmap(Path(key[2]), 512)
                    except (RuntimeError, MemoryError):
                        pix = QPixmap()
                if pix.isNull():
                    # Keep the preinstalled path-specific placeholder and never promote it to native.
                    self._preview_ready = True
                    self.native_loaded = False
                    self._unavailable = True
                    self._pending_intent = None
                    self.sync_controls()
                    self.update_info("預覽無法顯示；仍保留格式占位圖")
                    self._start_pending_decode()
                    return
                self.pix_item.setPixmap(pix)
                self.scene.setSceneRect(self.pix_item.boundingRect())
                self.native_loaded = False
                self._preview_ready = True
                self._unavailable = False
                center = self._pending_intent["center"] if self._pending_intent else QPointF(0.5, 0.5)
                self.apply_view("fit", center=center)
                intent = self._pending_intent
                if intent and intent.get("zoom_from_preview"):
                    intent["preview_width"] = max(1.0, float(pix.width()))
                    intent["preview_zoom"] = self._active_zoom
                if intent:
                    self._apply_pending_intent()
                elif self.state.mode != "fit":
                    self._set_intent(self.state.mode, self.state.physical_zoom, center=center, persist=False, commit_state=False)
                else:
                    self.update_info()
            elif kind == "lightbox_native":
                try:
                    pix = QPixmap.fromImage(image) if not image.isNull() else QPixmap()
                except (RuntimeError, MemoryError):
                    pix = QPixmap()
                if pix.isNull():
                    self._unavailable = True
                    intent = self._pending_intent
                    if intent and intent["mode"] == "manual" and intent.get("zoom_from_preview") and self._preview_ready:
                        self._pending_intent = None
                        self.apply_view("manual", self._active_zoom * float(intent["factor_product"]), center=intent["center"], allow_preview=True)
                        self._restore_zoom_anchor(intent.get("anchor"))
                        self.state.mode = "manual"
                        self.state.physical_zoom = self._active_zoom
                        self.state.zoom_locked = False
                        self.persist_viewer_state()
                    else:
                        self._pending_intent = None
                        self.sync_controls()
                    self.update_info("無法載入原寸；仍顯示預覽，未切換 100%" + (f"（{error}）" if error else ""))
                else:
                    self.pix_item.setPixmap(pix)
                    self.scene.setSceneRect(self.pix_item.boundingRect())
                    self.native_loaded = True
                    self._preview_ready = True
                    self._unavailable = False
                    if self._pending_intent:
                        self._apply_pending_intent()
                    else:
                        self.apply_view(self.state.mode, self.state.physical_zoom, center=QPointF(0.5, 0.5), require_native=True)
        elif (
            self._session_active
            and key[0] == self._decode_generation
            and key[5] == self._decode_serial
            and self.paths
            and key[6] == self.index
            and key[2] == str(self.paths[self.index])
        ):
            # Same request and same selection, but its source changed while the
            # worker decoded it. Leave the target placeholder visible and make
            # the terminal state explicit; a later user action can retry.
            self._pending_intent = None
            self._pending_decode = None
            self._preview_ready = True
            self.native_loaded = False
            self._unavailable = True
            self.sync_controls()
            self.update_info("檔案在背景載入期間已變更；請重新開啟以載入最新內容")
        self._start_pending_decode()
        if (
            self._session_active
            and self._pending_decode is None
            and self._pending_intent is not None
            and self._mode_requires_native(self._pending_intent["mode"])
            and not self.native_loaded
        ):
            self._request_native()

    def apply_view(self, mode: str, zoom: float = 1.0, *, center: QPointF | None = None, require_native: bool = False, mouse_anchor: bool = False, allow_preview: bool = False) -> bool:
        if not self.paths:
            return False
        needs_native = require_native or self._mode_requires_native(mode)
        if needs_native and not self.native_loaded and not (allow_preview and mode == "manual"):
            return False
        rect = self.pix_item.boundingRect()
        pw, ph = max(1.0, rect.width()), max(1.0, rect.height())
        vw = max(1.0, float(self.view.viewport().width()))
        vh = max(1.0, float(self.view.viewport().height()))
        dpr = self.view.viewport().devicePixelRatioF()
        if mode == "fit":
            scale = min(vw / pw, vh / ph, 1.0 / dpr)
        elif mode == "fit_width":
            scale = min(vw / pw, 1.0 / dpr)
        elif mode == "fit_height":
            scale = min(vh / ph, 1.0 / dpr)
        else:
            scale = bounded_zoom(zoom) / dpr
        # Manual zoom needs a little virtual margin so an off-centre pixel can
        # remain under the pointer even when one image axis fits the viewport.
        margin_x, margin_y = (vw / scale / 2, vh / scale / 2) if mode == "manual" else (0, 0)
        self.view.setSceneRect(rect.adjusted(-margin_x, -margin_y, margin_x, margin_y))
        overflowing = pw * scale > vw + 1 or ph * scale > vh + 1
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag if overflowing else QGraphicsView.DragMode.NoDrag)
        if mouse_anchor:
            self.view.scale(scale / self.view.transform().m11(), scale / self.view.transform().m22())
        else:
            self.view.resetTransform()
            self.view.scale(scale, scale)
            position = center if center is not None else QPointF(0.5, 0.5)
            self.view.centerOn(rect.left() + pw * position.x(), rect.top() + ph * position.y())
        self._active_mode = mode
        self._active_zoom = scale * dpr
        self.sync_controls()
        self.update_info()
        return True

    def select_mode(self, mode: str) -> None:
        zoom = 1.0 if mode == "actual" else self.state.physical_zoom
        if not self.paths:
            return
        center = self.normalized_center()
        if self._mode_requires_native(mode) and not self.native_loaded and self._pending_intent and self._pending_intent.get("mode") == mode:
            return
        self._set_intent(mode, zoom, center=center)

    def toggle_zoom_lock(self, checked: bool | None = None) -> None:
        locked = not self.state.zoom_locked if checked is None else checked
        center = self.normalized_center()
        if self._pending_intent is not None:
            # Locking does not alter the pending zoom/FOV interpretation. It
            # only changes the lock bit to commit alongside that request.
            self._pending_intent["lock_update"] = bool(locked)
            self.sync_controls()
            self.update_info()
            return
        if locked and self._active_mode == "manual" and not self.native_loaded:
            self._set_intent("manual", self._active_zoom, center=center, lock_update=True, zoom_from_preview=True)
            return
        self.state.zoom_locked = bool(locked)
        self.sync_controls()
        self.persist_viewer_state()
        self.update_info()

    def open_at(self, paths: list[Path], index: int) -> None:
        if not paths:
            return
        self.paths = paths
        self.index = index % len(paths)
        self._session_active = True
        self.reset_wheel_navigation()
        self.setGeometry(self.parentWidget().rect())
        self.show()
        self.raise_()
        self.setFocus()
        self.reload(center=QPointF(0.5, 0.5))

    def reload(self, *, center: QPointF | None = None, intent_override: dict[str, Any] | None = None) -> None:
        if not self.paths:
            self.hide()
            return
        self.index %= len(self.paths)
        path = self.paths[self.index]
        self.parentWidget().setWindowTitle(f"{path.name} — SEE")
        self._session_active = True
        self._decode_generation += 1
        self._decode_serial += 1
        self._pending_intent = None
        self._pending_decode = None
        self._cancel_active_decode()
        position = QPointF(center) if center is not None else QPointF(0.5, 0.5)
        pix = fallback_pixmap(path, 512)
        self.pix_item.setPixmap(pix)
        self.native_loaded = False
        self._preview_ready = False
        self._unavailable = False
        self.scene.setSceneRect(self.pix_item.boundingRect())
        self._relayout()
        self.apply_view("fit", center=position)
        restore_intent = intent_override or (
            {"mode": self.state.mode, "zoom": self.state.physical_zoom}
            if self.state.mode != "fit" else None
        )
        if restore_intent:
            self._pending_intent = {
                **restore_intent,
                "center": position,
                "persist": bool(intent_override.get("persist", False)) if intent_override else False,
                "lock_update": restore_intent.get("lock_update"),
                "commit_state": bool(intent_override.get("commit_state", False)) if intent_override else False,
                "zoom_from_preview": restore_intent.get("zoom_from_preview", False),
                "factor_product": restore_intent.get("factor_product", 1.0),
                "preview_width": None,
                "preview_zoom": None,
            }
        self._queue_decode("preview", 6000)
        self.sync_controls()
        self.update_info("正在背景載入預覽…")

    def update_info(self, status: str = "") -> None:
        if not self.paths:
            return
        path = self.paths[self.index]
        if not status:
            if self._pending_intent is not None:
                status = "正在背景載入原寸…" if self._mode_requires_native(self._pending_intent["mode"]) and not self.native_loaded else "正在背景載入預覽…"
            elif not self._preview_ready and not self.native_loaded:
                status = "正在背景載入預覽…"
            elif self._unavailable:
                status = "無法載入原寸；仍顯示預覽，未切換 100%"
            elif self._active_mode in FIT_MODES:
                status = {"fit": "滿版檢視", "fit_width": "適合寬度", "fit_height": "適合高度"}[self._active_mode]
            else:
                status = f"{self._active_zoom * 100:.0f}% 原寸" if self.native_loaded else "預覽縮放"
        lock = " · 縮放已鎖定" if self.state.zoom_locked else ""
        owner = self.parentWidget()
        pairs = getattr(owner, "_live_pairs", {})
        self.live_button.setVisible(str(path) in pairs)
        self.hdr_button.setVisible(bool(getattr(owner, "_media_details", {}).get(str(path), {}).get("gain_map")))
        detail = getattr(owner, "_media_details", {}).get(str(path), {}).get("display_note", "")
        if detail:
            status += " · " + detail
        self.info_label.setText(
            f"{self.index + 1} / {len(self.paths)}    {path.name}    {status}{lock}\n"
            "滾輪↑前張 ↓後張 · Ctrl＋滾輪／+/−縮放 · 1原寸 · F適合視窗 · F11全螢幕 · Esc回縮圖"
        )

    def play_live_photo(self) -> None:
        if self.paths:
            self.parentWidget().open_live_photo(self.paths[self.index])

    def fit_view(self) -> None:
        self.select_mode("fit")

    def fit_width(self) -> None:
        self.select_mode("fit_width")

    def fit_height(self) -> None:
        self.select_mode("fit_height")

    def actual_size(self) -> None:
        self.select_mode("actual")

    def zoom_in(self) -> None:
        self.zoom_by(1.25)

    def zoom_out(self) -> None:
        self.zoom_by(0.8)

    def _restore_zoom_anchor(self, anchor: tuple | None) -> None:
        if anchor is None:
            return
        normalized, position = anchor
        rect = self.pix_item.boundingRect()
        target = QPointF(rect.left() + normalized.x() * rect.width(), rect.top() + normalized.y() * rect.height())
        current = self.view.viewportTransform().inverted()[0].map(position)
        center = self.view.mapToScene(self.view.viewport().rect().center())
        self.view.centerOn(center + target - current)
        # Scrollbars use integer logical pixels; keep the fractional remainder
        # in the transform so even a low fit scale keeps the source pixel fixed.
        correction = self.view.viewportTransform().inverted()[0].map(position) - target
        self.view.translate(correction.x(), correction.y())

    def zoom_by(self, factor: float, *, anchor: QPointF | None = None) -> None:
        saved_anchor = None
        if anchor is not None and self.paths:
            rect = self.pix_item.boundingRect()
            point = self.view.viewportTransform().inverted()[0].map(anchor)
            saved_anchor = (QPointF((point.x() - rect.left()) / max(1.0, rect.width()), (point.y() - rect.top()) / max(1.0, rect.height())), QPointF(anchor))
        self._zoom_by(factor)
        if self._pending_intent is not None:
            self._pending_intent["anchor"] = saved_anchor
        else:
            self._restore_zoom_anchor(saved_anchor)

    def _zoom_by(self, factor: float) -> None:
        if not self.paths:
            return
        center = self.normalized_center()
        if self.native_loaded:
            if self.apply_view("manual", self._active_zoom * factor, center=center, allow_preview=True):
                self.state.mode = "manual"
                self.state.physical_zoom = self._active_zoom
                self.persist_viewer_state()
            return
        if self._unavailable:
            if self.apply_view("manual", self._active_zoom * factor, center=center, allow_preview=True):
                self.state.mode = "manual"
                self.state.physical_zoom = self._active_zoom
                self.state.zoom_locked = False
                self.persist_viewer_state()
                self.sync_controls()
            return
        intent = self._pending_intent
        if intent and intent.get("mode") == "manual" and intent.get("zoom_from_preview"):
            intent["factor_product"] *= factor
            intent["center"] = QPointF(center)
        elif intent and intent.get("mode") == "manual":
            intent["zoom"] *= factor
            intent["center"] = QPointF(center)
        elif self._pending_intent and self._pending_intent.get("mode") == "actual":
            intent = self._pending_intent
            intent.update(mode="manual", zoom=1.0 * factor, zoom_from_preview=False)
            intent["center"] = QPointF(center)
        else:
            zoom_from_preview = not self._preview_ready or self._active_mode in FIT_MODES
            self._set_intent(
                "manual",
                self.state.physical_zoom * factor,
                center=center,
                zoom_from_preview=zoom_from_preview,
                factor_product=factor,
            )
            intent = self._pending_intent
        if intent is not None:
            if self._preview_ready and intent.get("zoom_from_preview"):
                intent["preview_width"] = max(1.0, float(self.pix_item.pixmap().width()))
                intent["preview_zoom"] = self._active_zoom
            if self._preview_ready:
                self._request_native()
            self.sync_controls()
            self.update_info()

    def reset_wheel_navigation(self) -> None:
        self._wheel.reset()
        self._zoom_wheel.reset()
        self._wheel_control = False

    def wheel_navigation(self, event: Any, *, viewport: bool = True) -> None:
        # Consume every wheel event so QGraphicsView cannot scroll/zoom a second time.
        event.accept()
        control = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
        if control != self._wheel_control:
            self._wheel.reset()
            self._zoom_wheel.reset()
            self._wheel_control = control
        if control:
            steps = self._zoom_wheel.feed(event, active=bool(self.paths))
            if steps:
                position = event.position() if viewport else QPointF(self.view.viewport().mapFromGlobal(event.globalPosition().toPoint()))
                if not self.view.viewport().rect().contains(position.toPoint()):
                    position = QPointF(self.view.viewport().rect().center())
                self.zoom_by(1.25 ** (-steps), anchor=position)
            return
        steps = self._wheel.feed(event, active=bool(self.paths))
        if steps:
            # Coalesce multiple detents: load only the final image, without a queue.
            # The wheel stops at the first/last image instead of wrapping around.
            if not self.navigate(steps, from_wheel=True, wrap=False):
                self._wheel.reset()

    def wheelEvent(self, event: Any) -> None:
        self.wheel_navigation(event, viewport=False)

    def hideEvent(self, event: Any) -> None:
        self.reset_wheel_navigation()
        self.cancel_pending_decodes()
        if self.isHidden():
            self.parentWidget().setWindowTitle("SEE")
        super().hideEvent(event)

    def _relayout(self) -> None:
        w, h = self.width(), self.height()
        self.viewer_toolbar.setGeometry(8, 4, max(1, w - 16), 40)
        self.view.setGeometry(0, 48, w, max(1, h - 108))
        self.info_label.setGeometry(12, h - 56, max(1, w - 24), 50)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if self.isVisible() and self.paths:
            center = self.normalized_center()
            self._relayout()
            if self._pending_intent is not None:
                self._pending_intent["center"] = QPointF(center)
            self.apply_view(self._active_mode, self._active_zoom, center=center)

    def schedule_display_update(self) -> None:
        if not self._dpr_pending:
            self._dpr_pending = True
            self._display_timer.start(0)

    def reapply_display(self) -> None:
        self._dpr_pending = False
        if self.paths:
            center = self.normalized_center()
            if self._pending_intent is not None:
                self._pending_intent["center"] = QPointF(center)
            self.apply_view(self._active_mode, self._active_zoom, center=center)

    def event(self, event: Any) -> bool:
        if event.type() == QEvent.Type.NativeGesture and self._native_zoom(event, viewport=False):
            return True
        result = super().event(event)
        if event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal) and getattr(self, "paths", None):
            self.schedule_display_update()
        return result

    def _native_zoom(self, event: Any, *, viewport: bool = True) -> bool:
        if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
            position = event.position() if viewport else QPointF(self.view.viewport().mapFromGlobal(event.globalPosition().toPoint()))
            self.zoom_by(max(0.01, 1.0 + event.value()), anchor=position)
            event.accept()
            return True
        return False

    def eventFilter(self, obj: Any, event: Any) -> bool:
        if obj is self.view.viewport():
            if event.type() == QEvent.Type.NativeGesture and self._native_zoom(event):
                return True
            if event.type() == QEvent.Type.Wheel:
                self.wheel_navigation(event)
                return True
            if event.type() == QEvent.Type.DevicePixelRatioChange:
                self.schedule_display_update()
            if event.type() == QEvent.Type.MouseButtonDblClick:
                self.hide()
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event: Any) -> None:
        key = event.key()
        if event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier):
            super().keyPressEvent(event)
            return
        if key == Qt.Key.Key_Escape:
            self.hide()
        elif key in (Qt.Key.Key_Left, Qt.Key.Key_Up):
            self.navigate(-1)
        elif key in (Qt.Key.Key_Right, Qt.Key.Key_Down):
            self.navigate(1)
        elif key == Qt.Key.Key_Plus or (key == Qt.Key.Key_Equal and event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            self.zoom_in()
        elif key == Qt.Key.Key_Minus:
            self.zoom_out()
        elif key == Qt.Key.Key_1:
            self.actual_size()
        elif key == Qt.Key.Key_F:
            self.fit_view()
        elif key == Qt.Key.Key_W:
            self.fit_width()
        elif key == Qt.Key.Key_H:
            self.fit_height()
        elif key == Qt.Key.Key_L:
            self.toggle_zoom_lock()
        elif key == Qt.Key.Key_F11:
            win = self.window()
            if win.isFullScreen():
                win.showNormal()
            else:
                win.showFullScreen()

    def navigate(self, offset: int, *, from_wheel: bool = False, wrap: bool = True) -> bool:
        """Move by `offset` images; returns False when nothing changed."""
        if not from_wheel:
            self.reset_wheel_navigation()
        if not self.paths:
            return False
        if not wrap:
            target = max(0, min(len(self.paths) - 1, self.index + offset))
            if target == self.index:
                self.update_info("已是第一張" if offset < 0 else "已是最後一張")
                return False
            offset = target - self.index
        effective_locked = self.state.zoom_locked
        if self._pending_intent is not None and self._pending_intent.get("lock_update") is not None:
            effective_locked = bool(self._pending_intent["lock_update"])
        center = self.normalized_center() if effective_locked else QPointF(0.5, 0.5)
        carry_intent = None
        if effective_locked and self._pending_intent is not None:
            carry_intent = dict(self._pending_intent)
        self.index = (self.index + offset) % len(self.paths)
        if not effective_locked:
            self.state.mode = "fit"
            self.persist_viewer_state()
        self.reload(center=center, intent_override=carry_intent)
        return True


class BridgeWindow(QMainWindow):
    def event(self, event: Any) -> bool:
        result = super().event(event)
        lightbox = getattr(self, "lightbox", None)
        if lightbox is not None and event.type() in (QEvent.Type.DevicePixelRatioChange, QEvent.Type.ScreenChangeInternal):
            lightbox.schedule_display_update()
        return result

    def __init__(self, start_folder: Path | None = None) -> None:
        super().__init__()
        self.setWindowIcon(QIcon(str(_APP_ICON)))
        self.setWindowTitle("SEE")
        self.resize(1480, 900)
        self.current_folder = start_folder if start_folder is not None else load_start_folder()
        self.assets: list[Path] = []
        self._media_details: dict[str, dict] = {}
        self._media_stamps: dict[str, tuple] = {}
        self._live_pairs: dict[str, str] = {}
        self.subfolders: list[Path] = []
        self.thumbnail_queue = deque()
        self._generation = 0
        self._generation_cancel = Event()
        self._preview_cancel = Event()
        self._preview_request = 0
        self._preview_pending = None
        self._preview_key = None
        self._preview_image = QImage()
        self._pending_keys = set()
        self._inflight = {}
        self._lightbox_owners = {}
        self._job_number = 0
        self._closed = False
        self._transfer_active = False
        self._thumb_items = {}
        self._thumb_cache = OrderedDict()
        self._thumb_completed = set()
        self._thumb_failures = set()
        # Application lifetime avoids QThreadPool's destructor waiting in closeEvent.
        self._decode_pool = QThreadPool(QApplication.instance())
        self._decode_pool.setMaxThreadCount(2)
        startup_settings = self._read_preference_settings()
        thumb_size = startup_settings.get("thumb_size", 170)
        self.thumb_size = thumb_size if type(thumb_size) is int and 96 <= thumb_size <= 320 else 170
        details_visible = startup_settings.get("details_panel_visible", True)
        self._details_panel_visible = details_visible if type(details_visible) is bool else True
        self._preferences_error = ""
        self.ratings = {}
        self.catalog_snapshot = None
        self.refresh_catalog()

        self.folder_model = QFileSystemModel(self)
        self.folder_model.setFilter(QDir.Filter.AllDirs | QDir.Filter.NoDotAndDotDot | QDir.Filter.Drives)
        self.folder_model.setRootPath(str(Path.home()))

        self.folder_tree = QTreeView()
        self.folder_tree.setModel(self.folder_model)
        self.folder_tree.setHeaderHidden(True)
        for column in range(1, self.folder_model.columnCount()):
            self.folder_tree.hideColumn(column)
        self.folder_tree.selectionModel().currentChanged.connect(self.on_tree_selected)

        self.asset_list = QListWidget()
        self.asset_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.asset_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.asset_list.setMovement(QListWidget.Movement.Static)
        self.asset_list.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.asset_list.setSpacing(10)
        self.asset_list.itemSelectionChanged.connect(self.on_selection_changed)
        # 單擊即放大（鍵盤上下鍵只換選取/右側預覽，不觸發放大；Ctrl/Shift 多選也不觸發）
        self.asset_list.itemClicked.connect(self.open_lightbox)
        self.asset_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.asset_list.customContextMenuRequested.connect(self.show_context_menu)
        QShortcut(QKeySequence(Qt.Key.Key_Delete), self.asset_list, self.delete_selected)
        QShortcut(QKeySequence(Qt.Key.Key_F2), self.asset_list, self.rename_selected)

        self.preview_label = QLabel("選取檔案以預覽")
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setMinimumHeight(320)
        self.preview_label.setTextFormat(Qt.TextFormat.PlainText)
        self.preview_scroll = QScrollArea()
        self.preview_scroll.setWidgetResizable(True)
        self.preview_scroll.setWidget(self.preview_label)
        # 滑鼠在右側預覽圖上滾輪＝選上一個／下一個檔案（縮圖格線維持原本捲動）
        self._preview_wheel = WheelSteps()
        self._preview_shows_text = False
        self.preview_scroll.viewport().installEventFilter(self)

        self.meta_table = QTableWidget(0, 2)
        self.meta_table.setHorizontalHeaderLabels(["欄位", "值"])
        self.meta_table.horizontalHeader().setStretchLastSection(True)
        self.meta_table.verticalHeader().setVisible(False)
        self.meta_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        self.rating_combo = QComboBox()
        self.rating_combo.setEnabled(False)
        self.rating_combo.addItem("已拒絕", -1)
        for rating in range(6):
            self.rating_combo.addItem(str(rating), rating)
        self.rating_combo.currentTextChanged.connect(self.save_current_rating)
        self.label_combo = QComboBox()
        self.label_combo.setEnabled(False)
        self.label_combo.addItems(["", "紅色", "黃色", "綠色", "藍色", "待處理", "已選用"])
        self.label_combo.currentTextChanged.connect(self.save_current_rating)

        controls = QWidget()
        controls_layout = QFormLayout(controls)
        controls_layout.setContentsMargins(6, 6, 6, 6)
        controls_layout.addRow("評分", self.rating_combo)
        controls_layout.addRow("標記", self.label_combo)
        self.custom_label_button = QPushButton("自訂標記…")
        self.custom_label_button.clicked.connect(self.choose_custom_label)
        controls_layout.addRow("", self.custom_label_button)
        xmp_controls = QWidget()
        xmp_layout = QHBoxLayout(xmp_controls)
        xmp_layout.setContentsMargins(0, 0, 0, 0)
        self.import_xmp_button = QPushButton("匯入 XMP…")
        self.export_xmp_button = QPushButton("匯出 XMP…")
        self.import_xmp_button.clicked.connect(self.import_selected_xmp)
        self.export_xmp_button.clicked.connect(self.export_selected_xmp)
        xmp_layout.addWidget(self.import_xmp_button)
        xmp_layout.addWidget(self.export_xmp_button)
        controls_layout.addRow("所選檔案", xmp_controls)

        right_panel = QWidget()
        right_panel.setObjectName("details_panel")
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(8, 8, 8, 8)
        right_layout.addWidget(self.preview_scroll, 4)
        right_layout.addWidget(controls)
        right_layout.addWidget(self.meta_table, 3)
        self.details_panel = right_panel

        # 麵包屑路徑列（點任一段跳到該層）
        self.breadcrumb = QWidget()
        self.breadcrumb_layout = QHBoxLayout(self.breadcrumb)
        self.breadcrumb_layout.setContentsMargins(6, 3, 6, 3)
        self.breadcrumb_layout.setSpacing(2)

        middle_panel = QWidget()
        middle_layout = QVBoxLayout(middle_panel)
        middle_layout.setContentsMargins(0, 0, 0, 0)
        middle_layout.setSpacing(0)
        middle_layout.addWidget(self.breadcrumb)
        middle_layout.addWidget(self.asset_list)

        splitter = QSplitter()
        splitter.addWidget(self.folder_tree)
        splitter.addWidget(middle_panel)
        splitter.addWidget(right_panel)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 3)
        splitter.setStretchFactor(2, 2)
        splitter.setSizes([220, 900, 360])
        self.setCentralWidget(splitter)

        self.lightbox = Lightbox(self)
        self.pdf_viewer = None
        self.video_viewer = None
        self.native_hdr_viewer = None

        self.search_box = QLineEdit()
        self.search_box.setPlaceholderText("搜尋檔名")
        self.search_box.setToolTip("只依檔名篩選")
        self.search_box.textChanged.connect(self.populate_assets)
        self.filter_combo = QComboBox()
        self.filter_combo.addItems(["全部", "一般圖片", "RAW", "PSD", "PDF", "影片", "SVG", "文件", "其他"])
        self.filter_combo.currentTextChanged.connect(self.populate_assets)
        self.sort_combo = QComboBox()
        self.sort_combo.addItems(["檔名 A-Z", "修改時間新到舊", "大小大到小", "類型", "評分高到低"])
        self.sort_combo.currentTextChanged.connect(self.populate_assets)
        self.rating_filter = QComboBox()
        self.rating_filter.addItems(["評分:全部", "≥1★", "≥2★", "≥3★", "≥4★", "5★", "已拒絕"])
        self.rating_filter.currentTextChanged.connect(self.populate_assets)
        self.label_filter = QComboBox()
        self.label_filter.addItems(["標記:全部", "紅色", "黃色", "綠色", "藍色", "待處理", "已選用", "無標記"])
        self.label_filter.currentTextChanged.connect(self.populate_assets)
        self.thumb_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.thumb_slider.setRange(96, 320)
        self.thumb_slider.setValue(self.thumb_size)
        self.thumb_slider.setFixedWidth(160)
        self.thumb_slider.valueChanged.connect(self.on_thumb_size_changed)

        self.build_toolbar()

        self.thumb_timer = QTimer(self)
        self.thumb_timer.timeout.connect(self.process_thumbnail_batch)
        self.open_folder(self.current_folder)

    def build_toolbar(self) -> None:
        self.toolbar = QToolBar("瀏覽", self)
        self.toolbar.setObjectName("primary_toolbar")
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.toolbar)

        self.open_folder_action = QAction("開啟資料夾", self)
        self.open_folder_action.triggered.connect(self.choose_folder)
        self.toolbar.addAction(self.open_folder_action)
        self.refresh_action = QAction("重新整理", self)
        self.refresh_action.triggered.connect(lambda: self.open_folder(self.current_folder))
        self.toolbar.addAction(self.refresh_action)
        self.print_action = QAction(print_icon(), "列印…", self)
        self.print_action.setShortcut(QKeySequence("Ctrl+P"))
        self.print_action.triggered.connect(self.print_selected)
        self.toolbar.addAction(self.print_action)
        file_menu = self.menuBar().addMenu("檔案")
        file_menu.addAction(self.open_folder_action)
        file_menu.addAction(self.print_action)
        self.print_preview_action = QAction("預覽列印…", self)
        self.print_preview_action.setShortcut(QKeySequence("Ctrl+Shift+P"))
        self.print_preview_action.triggered.connect(self.preview_selected)
        file_menu.addAction(self.print_preview_action)
        file_menu.addSeparator()
        file_menu.addAction("結束", self.close)
        self.asset_list.itemSelectionChanged.connect(self.update_print_action)
        self.update_print_action()
        self.toolbar.addSeparator()
        search_label = QLabel("檔名", self.toolbar)
        search_label.setObjectName("toolbarLabel")
        self.toolbar.addWidget(search_label)
        self.toolbar.addWidget(self.search_box)

        self.filters_toolbar = QToolBar("篩選與排列", self)
        self.filters_toolbar.setObjectName("filter_toolbar")
        self.filters_toolbar.setMovable(False)
        self.filters_toolbar.setFloatable(False)
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.filters_toolbar)
        for label_text, widget in (
            ("類型", self.filter_combo),
            ("排序", self.sort_combo),
            ("評分", self.rating_filter),
            ("標記", self.label_filter),
        ):
            label = QLabel(label_text, self.filters_toolbar)
            label.setObjectName("toolbarLabel")
            self.filters_toolbar.addWidget(label)
            self.filters_toolbar.addWidget(widget)
            if widget is not self.label_filter:
                self.filters_toolbar.addSeparator()
        self.details_panel_action = QAction("資訊", self)
        self.details_panel_action.setCheckable(True)
        self.details_panel_action.setChecked(self._details_panel_visible)
        self.details_panel_action.setShortcut(QKeySequence("Ctrl+I"))
        self.details_panel_action.setToolTip("顯示或隱藏右側資訊面板")
        self.details_panel_action.toggled.connect(self._set_details_panel_visible)
        self.addAction(self.details_panel_action)
        self.toolbar.addSeparator()
        thumb_label = QLabel("縮圖", self.toolbar)
        thumb_label.setObjectName("toolbarLabel")
        self.toolbar.addWidget(thumb_label)
        self.toolbar.addWidget(self.thumb_slider)
        self.toolbar.addAction(self.details_panel_action)
        self.settings_action = QAction("設定", self)
        self.settings_action.setShortcut(QKeySequence("Ctrl+,"))
        self.settings_action.setToolTip("縮圖、資訊面板與圖片檢視設定")
        self.settings_action.triggered.connect(self.open_preferences)
        self.toolbar.addAction(self.settings_action)
        self.details_panel.setVisible(self._details_panel_visible)

    @staticmethod
    def _read_preference_settings() -> dict[str, Any]:
        try:
            return read_settings(SETTINGS_FILE)
        except SettingsError:
            # Other startup paths already report the invalid file; never rewrite it here.
            return {}

    def open_preferences(self) -> bool:
        dialog = PreferencesDialog(
            self.thumb_size,
            self.details_panel_action.isChecked(),
            self.lightbox.state,
            self,
        )
        saved = {"value": False}

        def save(values):
            saved["value"] = self.apply_preferences(values)
            if not saved["value"]:
                dialog.set_error(self._preferences_error)
            return saved["value"]

        dialog.set_save_callback(save)
        result = dialog.exec()
        if result == QDialog.DialogCode.Accepted:
            # Also supports a programmatic accept route; the dialog's Save button
            # already persists through the callback and must not write twice.
            values = dialog.values() if not saved["value"] else None
            dialog.deleteLater()
            return saved["value"] or self.apply_preferences(values)
        dialog.deleteLater()
        return False

    def apply_preferences(self, values: dict[str, object]) -> bool:
        required = {
            "thumb_size", "details_panel_visible", "viewer_mode",
            "viewer_zoom_locked", "viewer_physical_zoom",
        }
        if not isinstance(values, dict) or not required.issubset(values):
            self._preferences_error = "設定內容不完整。"
            return False
        size = values["thumb_size"]
        visible = values["details_panel_visible"]
        if type(size) is not int or not 96 <= size <= 320:
            self._preferences_error = "縮圖尺寸必須介於 96 到 320 像素。"
            return False
        if type(visible) is not bool:
            self._preferences_error = "資訊面板設定無效。"
            return False
        try:
            state = ViewerState.from_settings(values)
            if state.zoom_locked and self.lightbox._active_mode == "manual" and not self.lightbox.native_loaded:
                raise ValueError("目前手動縮放仍使用預覽影像；請先切換檢視模式再鎖定倍率。")
            merge_settings(SETTINGS_FILE, {
                "thumb_size": size,
                "details_panel_visible": visible,
                **state.settings(),
            })
        except (SettingsError, ValueError) as exc:
            self._preferences_error = str(exc)
            return False

        self._preferences_error = ""
        size_changed = size != self.thumb_size
        self.thumb_size = size
        self.thumb_slider.blockSignals(True)
        self.thumb_slider.setValue(size)
        self.thumb_slider.blockSignals(False)
        self.details_panel_action.blockSignals(True)
        self.details_panel_action.setChecked(visible)
        self.details_panel_action.blockSignals(False)
        self._set_details_panel_visible(visible, persist=False)
        self.lightbox.state = state
        self.lightbox.sync_controls()
        if size_changed:
            self.on_thumb_size_changed(size)
        return True

    def _set_details_panel_visible(self, visible: bool, *, persist: bool = True) -> None:
        self._details_panel_visible = bool(visible)
        self.details_panel.setVisible(self._details_panel_visible)
        if persist:
            try:
                merge_settings(SETTINGS_FILE, {"details_panel_visible": self._details_panel_visible})
            except SettingsError as exc:
                QMessageBox.warning(self, "設定未儲存", str(exc))

    def choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "選擇資料夾", str(self.current_folder))
        if folder:
            self.open_folder(Path(folder))

    def update_breadcrumb(self) -> None:
        while self.breadcrumb_layout.count():
            child = self.breadcrumb_layout.takeAt(0)
            if child.widget():
                child.widget().deleteLater()
        parts = self.current_folder.parts
        cumulative = Path(parts[0]) if parts else self.current_folder
        for i, part in enumerate(parts):
            if i > 0:
                cumulative = cumulative / part
                sep = QLabel("›")
                sep.setStyleSheet("color:#687386;")
                self.breadcrumb_layout.addWidget(sep)
            btn = QPushButton(part.rstrip("\\/") or part)
            btn.setFlat(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton{background:transparent;border:none;color:#8bbdf0;padding:2px 4px;}"
                "QPushButton:hover{color:#cfe3f7;text-decoration:underline;}"
            )
            target = Path(cumulative)
            btn.clicked.connect(lambda checked=False, p=target: self.open_folder(p))
            self.breadcrumb_layout.addWidget(btn)
        self.breadcrumb_layout.addStretch(1)

    def on_tree_selected(self, current: Any, previous: Any = None) -> None:
        path = Path(self.folder_model.filePath(current))
        if path.is_dir():
            self.open_folder(path)

    def open_folder(self, folder: Path) -> None:
        try:
            folder = folder.resolve()
            if not folder.is_dir():
                return
            self.cancel_background_generation()
            self.current_folder = folder
            self.refresh_catalog()
            self.setWindowTitle("SEE")
            entries = list(folder.iterdir())
            self.assets = [p for p in entries if p.is_file()]
            self.subfolders = sorted(
                (p for p in entries if p.is_dir() and not p.name.startswith(".")),
                key=lambda p: p.name.lower(),
            )
            tree_index = self.folder_model.index(str(folder))
            if tree_index.isValid():
                self.folder_tree.setCurrentIndex(tree_index)
            self.update_breadcrumb()
            save_start_folder(folder, self)
            self.populate_assets()
            for path in self.assets:
                self.enqueue_thumbnail(path)
            self.process_thumbnail_batch()
        except Exception as exc:
            QMessageBox.warning(self, "無法開啟資料夾", str(exc))

    def populate_assets(self) -> None:
        selected = self.current_path()
        self.asset_list.blockSignals(True)
        self.asset_list.clear()
        self._thumb_items = {}
        self.asset_list.setIconSize(QSize(self.thumb_size, self.thumb_size))
        self.asset_list.setGridSize(QSize(self.thumb_size + 44, self.thumb_size + 58))

        # 資料夾排最前面（單擊即進入），受搜尋字過濾但不受類型篩選影響
        query = self.search_box.text().strip().lower()
        folder_icon = self.style().standardIcon(self.style().StandardPixmap.SP_DirIcon)
        for sub in self.subfolders:
            if query and query not in sub.name.lower():
                continue
            item = QListWidgetItem()
            item.setText(f"📁 {sub.name}")
            item.setData(PATH_ROLE, str(sub))
            item.setToolTip(str(sub))
            item.setIcon(folder_icon)
            self.asset_list.addItem(item)

        assets = self.filtered_assets()
        for path in assets:
            item = QListWidgetItem()
            item.setText(self.display_name(path))
            item.setData(PATH_ROLE, str(path))
            item.setToolTip(str(path))
            key = self.thumbnail_key(path)
            cached = self._thumb_cache.get(key)
            if key in self._thumb_failures:
                item.setToolTip(f"{path}\n無可用縮圖，顯示格式圖示")
            item.setIcon(QIcon(QPixmap.fromImage(cached)) if cached is not None else QIcon(fallback_pixmap(path, self.thumb_size)))
            self.asset_list.addItem(item)
            self._thumb_items[str(path)] = item
            if cached is None:
                self.enqueue_thumbnail(path)
            if selected and selected == path:
                item.setSelected(True)

        self.asset_list.blockSignals(False)
        self.on_selection_changed()
        if self.thumbnail_queue:
            self.thumb_timer.start(1)

    def filtered_assets(self) -> list[Path]:
        query = self.search_box.text().strip().lower()
        filter_text = self.filter_combo.currentText()
        assets = []
        rating_text = self.rating_filter.currentText()
        min_rating = 0
        if rating_text.startswith("≥"):
            min_rating = int(rating_text[1])
        elif rating_text == "5★":
            min_rating = 5
        label_value = self.label_filter.currentData()
        for path in self.assets:
            info = classify(path)
            if query and query not in path.name.lower():
                continue
            saved = self.ratings.get(file_identity(path), {})
            if rating_text == "已拒絕" and saved.get("rating", 0) != -1:
                continue
            if min_rating and int(saved.get("rating", 0) or 0) < min_rating:
                continue
            if label_value is not None:
                current_label = str(saved.get("label", "") or "")
                if label_value == "":
                    if current_label:
                        continue
                elif label_value != current_label:
                    continue
            if filter_text != "全部":
                wanted = {
                    "一般圖片": "image",
                    "RAW": "raw",
                    "PSD": "psd",
                    "PDF": "pdf",
                    "影片": "video",
                    "SVG": "svg",
                    "文件": "document",
                    "其他": "other",
                }.get(filter_text)
                if info.group != wanted:
                    continue
            assets.append(path)

        sort_text = self.sort_combo.currentText()
        if sort_text == "修改時間新到舊":
            return sorted(assets, key=lambda p: p.stat().st_mtime, reverse=True)
        if sort_text == "大小大到小":
            return sorted(assets, key=lambda p: p.stat().st_size, reverse=True)
        if sort_text == "類型":
            return sorted(assets, key=lambda p: (classify(p).group, p.name.lower()))
        if sort_text == "評分高到低":
            return sorted(assets, key=lambda p: self.ratings.get(file_identity(p), {}).get("rating", 0), reverse=True)
        return sorted(assets, key=lambda p: p.name.lower())

    def display_name(self, path: Path) -> str:
        saved = self.ratings.get(file_identity(path), {})
        rating = int(saved.get("rating", 0) or 0)
        label = saved.get("label", "")
        prefix = "✕ 已拒絕 " if rating == -1 else (f"{rating}★ " if rating else "")
        suffix = f"\n[{label}]" if label else ""
        live = " ◉ LIVE" if str(path) in self._live_pairs else ""
        return f"{prefix}{path.name}{live}{suffix}"

    def thumbnail_key(self, path: Path) -> tuple:
        return self._generation, "thumbnail", str(path), self.thumb_size, source_stamp(path)

    def enqueue_thumbnail(self, path: Path) -> None:
        key = self.thumbnail_key(path)
        if key not in self._pending_keys and key not in self._thumb_cache and key not in self._thumb_failures:
            self.thumbnail_queue.append((key, path, self.thumb_size, self._generation_cancel))
            self._pending_keys.add(key)

    def cancel_background_generation(self) -> None:
        self._generation_cancel.set()
        self._preview_cancel.set()
        self._generation += 1
        self._generation_cancel = Event()
        self._preview_cancel = Event()
        self._preview_request += 1
        self._preview_pending = None
        self._preview_key = None
        self._preview_image = QImage()
        self.thumbnail_queue.clear()
        self._pending_keys.clear()
        self._thumb_cache.clear()
        self._thumb_completed.clear()
        self._thumb_failures.clear()
        self._media_details.clear()
        self._media_stamps.clear()
        self._live_pairs.clear()

    def process_thumbnail_batch(self) -> None:
        self.thumb_timer.stop()
        if self._closed:
            return
        while len(self._inflight) < 2:
            if self._preview_pending is not None:
                key, path, size, cancel = self._preview_pending
                self._preview_pending = None
            elif self.thumbnail_queue:
                key, path, size, cancel = self.thumbnail_queue.popleft()
            else:
                break
            if cancel.is_set() or key[0] != self._generation:
                self._pending_keys.discard(key)
                continue
            self._job_number += 1
            job = DecodeJob(self._job_number, key, path, size, cancel)
            job.signals.completed.connect(self.decode_finished, Qt.ConnectionType.QueuedConnection)
            job.signals.media_ready.connect(self.media_ready, Qt.ConnectionType.QueuedConnection)
            self._inflight[job.number] = job
            self._decode_pool.start(job)

    def start_lightbox_decode(self, lightbox: Lightbox, key: tuple, path: Path, size: int, cancel: Event) -> int | None:
        if self._closed or cancel.is_set():
            cancel.set()
            return None
        self._job_number += 1
        job = DecodeJob(self._job_number, key, path, size, cancel)
        job.signals.completed.connect(self.decode_finished, Qt.ConnectionType.QueuedConnection)
        self._inflight[job.number] = job
        self._lightbox_owners[job.number] = weakref_ref(lightbox)
        self._pending_keys.add(key)
        self._decode_pool.start(job)
        return job.number

    @Slot(object, object)
    def media_ready(self, key: tuple, details: dict) -> None:
        if self._closed or key[0] != self._generation or source_stamp(Path(key[2])) != key[4]:
            return
        from .iphone_media import pair_live_photos
        self._media_details[key[2]] = details
        self._media_stamps[key[2]] = key[4]
        previous = self._live_pairs
        self._live_pairs = pair_live_photos(self._media_details)
        for filename in set(previous) | set(self._live_pairs) | {key[2]}:
            item = self._thumb_items.get(filename)
            if item is not None:
                item.setText(self.display_name(Path(filename)))
                note = self._media_details.get(filename, {}).get("display_note", "")
                if filename in self._live_pairs:
                    note += "\nLive Photo：照片與動態片段識別碼吻合"
                item.setToolTip(filename + ("\n" + note if note else ""))
        if self.lightbox.isVisible():
            self.lightbox.update_info()

    def open_live_photo(self, path: Path) -> None:
        partner = self._live_pairs.get(str(path))
        if not partner:
            return
        # An indexed pair may have changed on disk since the background scan.
        if any(source_stamp(Path(name)) != self._media_stamps.get(name) for name in (str(path), partner)):
            self.statusBar().showMessage("Live Photo 檔案已變更，請重新整理資料夾。")
            return
        movie = path if classify(path).group == "video" else Path(partner)
        from .simple_viewers import VideoViewer
        if self.video_viewer is None:
            self.video_viewer = VideoViewer(self)
        self.video_viewer.open_path(movie)
        self.video_viewer.setWindowTitle(f"{path.stem} — SEE Live Photo")

    @Slot(int, object, object, str)
    def decode_finished(self, number: int, key: tuple, image: QImage, error: str) -> None:
        self._inflight.pop(number, None)
        self._pending_keys.discard(key)
        if key[1] in ("lightbox_preview", "lightbox_native"):
            owner_ref = self._lightbox_owners.pop(number, None)
            owner = owner_ref() if owner_ref is not None else None
            if not self._closed and owner is not None and qt_is_valid(owner):
                owner._decode_finished(number, key, image, error)
            if not self._closed:
                self.process_thumbnail_batch()
            return
        if self._closed:
            return
        current = key[0] == self._generation and source_stamp(Path(key[2])) == key[4]
        if current and key[1] == "thumbnail" and key[3] == self.thumb_size:
            self._thumb_completed.add(key)
            if image.isNull():
                self._thumb_failures.add(key)
            else:
                self._thumb_cache[key] = image
                self._thumb_cache.move_to_end(key)
                while len(self._thumb_cache) > 128:
                    self._thumb_cache.popitem(last=False)
            item = self._thumb_items.get(key[2])
            if item is not None:
                if not image.isNull():
                    item.setIcon(QIcon(QPixmap.fromImage(image)))
                else:
                    item.setToolTip(f"{key[2]}\n無可用縮圖，顯示格式圖示" + (f"\n{error}" if error else ""))
            self.statusBar().showMessage(f"縮圖處理 {len(self._thumb_completed)}/{len(self.assets)}（格式圖示 {len(self._thumb_failures)}）")
        elif current and key[1] == "preview" and key == self._preview_key and self.current_path() == Path(key[2]):
            self._preview_image = image
            if image.isNull():
                self.preview_label.setPixmap(QPixmap())
                self.preview_label.setText(f"{Path(key[2]).name}\n此格式無可用內建預覽；可用右鍵選擇外部程式。")
            else:
                self.render_preview_image()
        self.process_thumbnail_batch()

    def on_thumb_size_changed(self, value: int) -> None:
        self.cancel_background_generation()
        self.thumb_size = value
        self.populate_assets()
        for path in self.assets:
            self.enqueue_thumbnail(path)
        self.process_thumbnail_batch()

    def current_path(self) -> Path | None:
        items = self.asset_list.selectedItems()
        if not items:
            return None
        value = items[0].data(PATH_ROLE)
        return Path(value) if value else None

    def on_selection_changed(self) -> None:
        self._preview_shows_text = False
        path = self.current_path()
        if not path:
            self.cancel_selected_preview()
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setText("選取檔案以預覽")
            self.meta_table.setRowCount(0)
            self.rating_combo.setEnabled(False)
            self.label_combo.setEnabled(False)
            return
        if path.is_dir():
            self.cancel_selected_preview()
            self.rating_combo.setEnabled(False)
            self.label_combo.setEnabled(False)
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.preview_label.setText(f"📁 {path.name}\n（單擊進入資料夾）")
            self.meta_table.setRowCount(0)
            return
        self.rating_combo.setEnabled(True)
        self.label_combo.setEnabled(True)
        self.update_preview(path)
        self.update_metadata(path)
        self.update_rating_controls(path)

    def eventFilter(self, obj: Any, event: Any) -> bool:
        preview_scroll = getattr(self, "preview_scroll", None)
        if (
            preview_scroll is not None
            and event.type() == QEvent.Type.Wheel
            and obj is preview_scroll.viewport()
            and self.preview_wheel_navigation(event)
        ):
            return True
        return super().eventFilter(obj, event)

    def preview_wheel_navigation(self, event: Any) -> bool:
        """Wheel over the preview selects the previous/next file; True when consumed."""
        if self._preview_shows_text and self.preview_scroll.verticalScrollBar().maximum() > 0:
            return False  # 長文字預覽：滾輪照常捲動內文
        event.accept()
        steps = self._preview_wheel.feed(event, active=bool(self._thumb_items))
        if steps and not self.select_adjacent_file(steps):
            self._preview_wheel.reset()
        return True

    def select_adjacent_file(self, steps: int) -> bool:
        """Select the file `steps` items away (folders skipped, no wrap); False at the ends."""
        count = self.asset_list.count()
        row = self.asset_list.currentRow()
        if row < 0 and self.current_path() is not None:
            row = self.asset_list.row(self.asset_list.selectedItems()[0])
        direction = 1 if steps > 0 else -1
        remaining = abs(steps)
        target = row
        probe = row if row >= 0 else (-1 if direction > 0 else count)
        while remaining:
            probe += direction
            if probe < 0 or probe >= count:
                break
            if self.asset_list.item(probe).data(PATH_ROLE) in self._thumb_items:
                target = probe
                remaining -= 1
        if target == row or target < 0:
            self.statusBar().showMessage("已是第一個檔案" if direction < 0 else "已是最後一個檔案", 2000)
            return False
        self.asset_list.setCurrentRow(target)
        self.asset_list.scrollToItem(self.asset_list.item(target))
        return True

    def open_lightbox(self, item: QListWidgetItem) -> None:
        mods = QApplication.keyboardModifiers()
        if mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            return  # 多選操作中，不觸發放大
        clicked = item.data(PATH_ROLE)
        if not clicked:
            return
        path = Path(clicked)
        if path.is_dir():
            self.open_folder(path)
            return
        group = classify(path).group
        if group in ("pdf", "video"):
            try:
                from .simple_viewers import PdfViewer, VideoViewer
                name, viewer_type = ("pdf_viewer", PdfViewer) if group == "pdf" else ("video_viewer", VideoViewer)
                viewer = getattr(self, name)
                if viewer is None:
                    viewer = viewer_type(self)
                    viewer.setWindowModality(Qt.WindowModality.NonModal)
                    setattr(self, name, viewer)
                viewer.open_path(path)
            except Exception as exc:
                QMessageBox.warning(self, "無法開啟檢視器", str(exc))
            return
        image_groups = {"image", "raw", "psd", "svg"}
        if group not in image_groups:
            self.statusBar().showMessage("此格式提供文字預覽或格式圖示；可用右鍵選擇外部程式。")
            return
        paths = [p for p in self.filtered_assets() if classify(p).group in image_groups]
        idx = 0
        for i, p in enumerate(paths):
            if str(p) == clicked:
                idx = i
                break
        self.lightbox.open_at(paths, idx)

    def open_native_hdr(self, path: Path) -> bool:
        from .native_hdr import NativeHdrView, hdr_availability
        info, reason = hdr_availability(self.screen(), self)
        if reason:
            self.native_hdr_failed(reason)
            return False
        try:
            if self.native_hdr_viewer is None:
                self.native_hdr_viewer = NativeHdrView(self.screen())
                self.native_hdr_viewer.failed.connect(self.native_hdr_failed)
                self.native_hdr_viewer.navigateRequested.connect(self.navigate_hdr)
                self.native_hdr_viewer.wheelNavigateRequested.connect(self.wheel_navigate_hdr)
            else:
                self.native_hdr_viewer.close()
                self.native_hdr_viewer.setScreen(self.screen())
                center = self.screen().availableGeometry().center()
                self.native_hdr_viewer.setPosition(center.x() - self.native_hdr_viewer.width() // 2,
                                                   center.y() - self.native_hdr_viewer.height() // 2)
            return self.native_hdr_viewer.open_path(path, video=classify(path).group == "video")
        except Exception as exc:
            self.native_hdr_failed(f"HDR 顯示無法開啟：{exc}；繼續使用 SDR 相容顯示。")
            return False

    def native_hdr_failed(self, reason: str) -> None:
        self.statusBar().showMessage(reason, 15000)
        if self.lightbox.isVisible():
            self.lightbox.update_info(reason)
            self.lightbox.info_label.setToolTip(reason)
        if self.video_viewer is not None and self.video_viewer.isVisible():
            self.video_viewer.status.setText(reason)

    def wheel_navigate_hdr(self, offset: int) -> None:
        self.navigate_hdr(offset, wrap=False)

    def navigate_hdr(self, offset: int, *, wrap: bool = True) -> None:
        if not self.lightbox.paths:
            if self.native_hdr_viewer is not None:
                self.native_hdr_viewer.close()
            return
        if not wrap:
            target = max(0, min(len(self.lightbox.paths) - 1, self.lightbox.index + offset))
            if target == self.lightbox.index:
                return  # 已在第一／最後一張：HDR 視窗留著不關
        if self.native_hdr_viewer is not None:
            self.native_hdr_viewer.close()
        self.lightbox.navigate(offset, wrap=wrap)
        path = self.lightbox.paths[self.lightbox.index]
        if self._media_details.get(str(path), {}).get("gain_map"):
            self.open_native_hdr(path)

    def update_preview(self, path: Path) -> None:
        # 文字類檔案：直接顯示內文（make_preview 對文件類只會回退成圖示，所以要先判斷）
        snippet = read_text_snippet(path)
        if snippet is not None:
            self.cancel_selected_preview()
            self.preview_label.setPixmap(QPixmap())
            self.preview_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            self.preview_label.setWordWrap(True)
            self.preview_label.setFont(QFont("Consolas", 10))
            self.preview_label.setMinimumHeight(0)  # Short text must not inherit the image pane minimum.
            self.preview_label.setText(snippet)
            self._preview_shows_text = True
            return
        self._preview_shows_text = False
        self.preview_label.setMinimumHeight(320)
        stamp = source_stamp(path)
        if self._preview_key is not None and self._preview_key[0] == self._generation and self._preview_key[2:5] == (str(path), 980, stamp):
            if not self._preview_image.isNull():
                self.render_preview_image()
            return
        self.cancel_selected_preview()
        key = (self._generation, "preview", str(path), 980, stamp, self._preview_request)
        self._preview_key = key
        self._preview_pending = (key, path, 980, self._preview_cancel)
        self._pending_keys.add(key)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setWordWrap(True)
        self.preview_label.setPixmap(QPixmap())
        self.preview_label.setText(f"{path.name}\n正在背景載入預覽…")
        self.thumb_timer.start(1)

    def cancel_selected_preview(self) -> None:
        self._preview_cancel.set()
        self._preview_cancel = Event()
        self._preview_request += 1
        if self._preview_pending is not None:
            self._pending_keys.discard(self._preview_pending[0])
        self._preview_pending = None
        self._preview_key = None
        self._preview_image = QImage()

    def render_preview_image(self) -> None:
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setText("")
        scaled = QPixmap.fromImage(self._preview_image).scaled(
            self.preview_scroll.viewport().size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.preview_label.setPixmap(scaled)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        if getattr(self, "lightbox", None) is not None and self.lightbox.isVisible():
            self.lightbox.setGeometry(self.rect())
        path = self.current_path()
        if path:
            self.update_preview(path)

    def shutdown_background(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._generation_cancel.set()
        self._preview_cancel.set()
        for job in self._inflight.values():
            job.cancel.set()
        for owner_ref in tuple(self._lightbox_owners.values()):
            owner = owner_ref()
            if owner is not None and qt_is_valid(owner):
                owner.cancel_pending_decodes()
        self.thumbnail_queue.clear()
        self._preview_pending = None
        self.thumb_timer.stop()

    def closeEvent(self, event: Any) -> None:
        if self._transfer_active:
            event.ignore()
            return
        self.shutdown_background()
        for viewer in (self.pdf_viewer, self.video_viewer, self.native_hdr_viewer):
            if viewer is not None:
                viewer.close()
        super().closeEvent(event)

    def update_metadata(self, path: Path) -> None:
        meta = get_file_metadata(path, self.ratings)
        self.meta_table.setRowCount(len(meta))
        for row, (key, value) in enumerate(meta.items()):
            self.meta_table.setItem(row, 0, QTableWidgetItem(str(key)))
            self.meta_table.setItem(row, 1, QTableWidgetItem(str(value)))
        self.meta_table.resizeColumnsToContents()

    def update_rating_controls(self, path: Path) -> None:
        self.rating_combo.blockSignals(True)
        self.label_combo.blockSignals(True)
        saved = self.ratings.get(file_identity(path), {})
        self.rating_combo.setCurrentIndex(self.rating_combo.findData(saved.get("rating", 0)))
        label = str(saved.get("label", ""))
        if self.label_combo.findText(label) < 0:
            self.label_combo.addItem(label)
        self.label_combo.setCurrentText(label)
        self.rating_combo.blockSignals(False)
        self.label_combo.blockSignals(False)

    def refresh_catalog(self) -> bool:
        try:
            self.adopt_catalog(read_ratings_snapshot())
            return True
        except (CatalogError, OSError) as exc:
            self.catalog_snapshot = None
            self.ratings = {}
            QMessageBox.warning(self, "目錄資料唯讀", f"{exc}\n評分儲存與 XMP 操作已停用；請修復資料後重新整理。原始位元組未改寫。")
            return False

    def adopt_catalog(self, snapshot) -> None:
        self.catalog_snapshot = snapshot
        self.ratings = snapshot.data
        if hasattr(self, "label_filter"):
            self.sync_label_options()

    def sync_label_options(self) -> None:
        base = ["", "紅色", "黃色", "綠色", "藍色", "待處理", "已選用"]
        custom = sorted({record.get("label", "") for key, record in self.ratings.items() if Path(key).is_absolute() and isinstance(record, dict) and isinstance(record.get("label", ""), str)} - set(base))
        current = self.label_combo.currentText()
        self.label_combo.blockSignals(True)
        self.label_combo.clear()
        self.label_combo.addItems(base + custom)
        self.label_combo.setCurrentText(current if current in base + custom else "")
        self.label_combo.blockSignals(False)
        current_filter = self.label_filter.currentData()
        self.label_filter.blockSignals(True)
        self.label_filter.clear()
        self.label_filter.addItem("標記:全部", None)
        for value in base[1:] + custom:
            display = f"標記：{value}" if value in ("標記:全部", "無標記") else value
            self.label_filter.addItem(display, value)
        self.label_filter.addItem("無標記", "")
        index = self.label_filter.findData(current_filter)
        self.label_filter.setCurrentIndex(max(0, index))
        self.label_filter.blockSignals(False)

    def choose_custom_label(self) -> None:
        if self.current_path() is None:
            return
        text, accepted = QInputDialog.getText(self, "自訂標記", "標記文字（可留空清除）：", text=self.label_combo.currentText())
        if accepted:
            if self.label_combo.findText(text) < 0:
                self.label_combo.addItem(text)
            self.label_combo.setCurrentText(text)

    def confirm_changes(self, title: str, summary: list[str]) -> bool:
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"請核對這 {len(summary)} 組變更。\n來源影像內容不會改寫；覆寫既有目錄／XMP 內容前會備份。")
        dialog.setInformativeText("\n\n".join(summary)[:1200] + ("\n完整差異請展開詳細資料。" if len("\n\n".join(summary)) > 1200 else ""))
        dialog.setDetailedText("\n\n".join(summary))
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        dialog.setDefaultButton(QMessageBox.StandardButton.No)
        return dialog.exec() == QMessageBox.StandardButton.Yes

    def confirm_file_operation(self, operation: str, summary: list[str]) -> bool:
        dialog = FileOperationSummaryDialog(operation, summary, self)
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def xmp_selection(self) -> list[Path]:
        paths = self.selected_paths()
        if not paths or len(paths) > 200:
            raise CatalogError("請選取 1..200 個檔案")
        return paths

    def import_selected_xmp(self) -> None:
        try:
            plan = xmp_workflow.preview_import(self.xmp_selection(), metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE)
            if not self.confirm_changes("匯入 XMP 至本機目錄", plan.summary):
                return
            self.adopt_catalog(xmp_workflow.apply_import(plan, metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE))
            self.populate_assets()
            self.on_selection_changed()
        except (CatalogError, OSError) as exc:
            QMessageBox.warning(self, "XMP 匯入取消", str(exc))

    def export_selected_xmp(self) -> None:
        try:
            plan = xmp_workflow.preview_export(self.xmp_selection(), metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE)
            if not self.confirm_changes("匯出 XMP 副檔", plan.summary):
                return
            backups = xmp_workflow.apply_export(plan, metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE)
            QMessageBox.information(self, "XMP 匯出完成", f"已匯出 {len(plan.writes)} 個副檔；既有副檔備份 {len(backups)} 份。影像內容未改寫。\n備份：{metadata.RATINGS_FILE.parent / 'backups' / 'xmp'}")
            self.open_folder(self.current_folder)
        except (CatalogError, OSError) as exc:
            QMessageBox.warning(self, "XMP 匯出取消", str(exc))

    # ── 檔案管理（2026-07-06 批核：全做；刪除一律進資源回收筒） ──

    def selected_paths(self) -> list[Path]:
        out = []
        for item in self.asset_list.selectedItems():
            value = item.data(PATH_ROLE)
            if value:
                out.append(Path(value))
        return out

    def update_print_action(self) -> None:
        paths = ([self.lightbox.paths[self.lightbox.index]]
                 if self.lightbox.isVisible() and self.lightbox.paths else self.selected_paths())
        self.print_action.setEnabled(can_print(paths))
        self.print_preview_action.setEnabled(can_print(paths))

    def preview_selected(self) -> None:
        if self.lightbox.isVisible() and self.lightbox.paths:
            self.lightbox.preview_current()
        else:
            paths = self.selected_paths()
            if can_print(paths):
                show_print_preview(paths, self)

    def print_selected(self) -> None:
        if self.lightbox.isVisible() and self.lightbox.paths:
            self.lightbox.print_current()
        else:
            paths = self.selected_paths()
            if can_print(paths):
                show_print_dialog(paths, self)

    def build_context_menu(self, paths: list[Path]) -> tuple[QMenu | None, dict[str, QAction | None]]:
        """Build a dark, grouped context menu without performing any file action."""
        action_map: dict[str, QAction | None] = {
            key: None for key in (
                "print", "open", "live", "rename", "copy", "move", "recycle",
                "external_potplayer", "external_readall", "xmp_import", "xmp_export",
            )
        }
        paths = [Path(path) for path in paths]
        if not paths:
            return None, action_map

        all_files = all(path.is_file() for path in paths)
        one_folder = len(paths) == 1 and paths[0].is_dir()
        menu = QMenu(self)
        menu.setObjectName("see_context_menu")
        menu.setToolTipsVisible(True)
        title = ((paths[0].name or str(paths[0])) if len(paths) == 1 else f"{len(paths)} 個項目")
        display_title = title.replace("&", "&&")
        header = menu.addSection(QFontMetrics(menu.font()).elidedText(
            display_title, Qt.TextElideMode.ElideMiddle, 320,
        ))
        if len(paths) == 1:
            header.setToolTip(str(paths[0]))
        action_map["open"] = menu.addAction("在 SEE 開啟資料夾" if one_folder else "用預設程式開啟")
        action_map["open"].setEnabled(one_folder or all_files)
        action_map["print"] = menu.addAction("列印…（Ctrl+P）")
        action_map["print"].setEnabled(can_print(paths))

        if len(paths) == 1 and str(paths[0]) in self._live_pairs:
            action_map["live"] = menu.addAction("播放 Live Photo 動態片段")

        action_map["rename"] = menu.addAction("改名（F2）")
        action_map["rename"].setEnabled(len(paths) == 1 and paths[0].is_file())
        menu.addSeparator()
        action_map["copy"] = menu.addAction(f"複製到…（{len(paths)} 個）")
        action_map["move"] = menu.addAction(f"搬移到…（{len(paths)} 個）")
        action_map["copy"].setEnabled(all_files)
        action_map["move"].setEnabled(all_files)
        action_map["recycle"] = menu.addAction(f"移至資源回收筒（{len(paths)} 個，Del）")
        action_map["recycle"].setEnabled(all_files)

        if all_files:
            groups = {classify(path).group for path in paths}
            external_menu = None
            if groups == {"video"}:
                external_menu = menu.addMenu("外部程式")
                external_menu.setObjectName("see_context_menu")
                action_map["external_potplayer"] = external_menu.addAction("使用 PotPlayer 播放")
            elif groups == {"pdf"}:
                external_menu = menu.addMenu("外部程式")
                external_menu.setObjectName("see_context_menu")
                action_map["external_readall"] = external_menu.addAction("使用 READALL 開啟")

            menu.addSeparator()
            xmp_menu = menu.addMenu("XMP 中繼資料")
            xmp_menu.setObjectName("see_context_menu")
            action_map["xmp_import"] = xmp_menu.addAction("匯入所選 XMP…")
            action_map["xmp_export"] = xmp_menu.addAction("匯出所選 XMP…")
            can_edit_xmp = self.catalog_snapshot is not None and len(paths) <= 200
            action_map["xmp_import"].setEnabled(can_edit_xmp)
            action_map["xmp_export"].setEnabled(can_edit_xmp)
        return menu, action_map

    def show_context_menu(self, pos: Any) -> None:
        item = self.asset_list.itemAt(pos)
        if item is None:
            return
        if not item.isSelected():
            self.asset_list.clearSelection()
            item.setSelected(True)
        self.asset_list.setCurrentItem(item, QItemSelectionModel.SelectionFlag.NoUpdate)
        paths = self.selected_paths()
        menu, actions = self.build_context_menu(paths)
        if menu is None:
            return
        try:
            chosen = menu.exec(self.asset_list.viewport().mapToGlobal(pos))
            self._dispatch_context_action(chosen, actions, paths)
        finally:
            menu.deleteLater()

    def _dispatch_context_action(self, chosen: QAction | None, actions: dict[str, QAction | None], paths: list[Path]) -> None:
        if chosen is None or not chosen.isEnabled():
            return
        if chosen is actions["open"] and chosen is not None and chosen.isEnabled():
            if len(paths) == 1 and paths[0].is_dir():
                self.open_folder(paths[0])
            else:
                for path in paths:
                    try:
                        os.startfile(str(path))
                    except OSError:
                        pass
        elif chosen is actions["print"] and chosen is not None:
            show_print_dialog(paths, self)
        elif chosen is actions["live"] and chosen is not None:
            self.open_live_photo(paths[0])
        elif chosen is actions["rename"] and chosen is not None and chosen.isEnabled():
            self.rename_selected()
        elif chosen is actions["copy"] and chosen is not None and chosen.isEnabled():
            self.copy_or_move_selected(move=False)
        elif chosen is actions["move"] and chosen is not None and chosen.isEnabled():
            self.copy_or_move_selected(move=True)
        elif chosen is actions["recycle"] and chosen is not None:
            self.delete_selected()
        elif chosen is actions["external_potplayer"] and chosen is not None:
            self.launch_selected_external("video")
        elif chosen is actions["external_readall"] and chosen is not None:
            self.launch_selected_external("pdf")
        elif chosen is actions["xmp_import"] and chosen is not None:
            self.import_selected_xmp()
        elif chosen is actions["xmp_export"] and chosen is not None:
            self.export_selected_xmp()

    def launch_selected_external(self, group: str) -> None:
        from . import external_apps
        launch = external_apps.launch_potplayer if group == "video" else external_apps.launch_readall
        failures = []
        for path in self.selected_paths():
            if classify(path).group != group:
                continue
            try:
                launch(path)
            except external_apps.ExternalAppError as exc:
                failures.append(f"{path.name}：{exc}")
        if failures:
            QMessageBox.warning(self, "外部程式未開啟", "\n".join(failures[:15]))

    def rename_selected(self) -> None:
        paths = self.selected_paths()
        if len(paths) != 1:
            QMessageBox.information(self, "改名", "改名一次只能選一個檔案。")
            return
        path = paths[0]
        if path.is_dir():
            return
        dialog = RenameDialog(path, lambda name: self._validate_rename_name(path, name), self)
        try:
            result = dialog.exec()
            new_name = dialog.new_name
        finally:
            dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            return
        error = self._validate_rename_name(path, new_name)
        if error:
            QMessageBox.warning(self, "改名失敗", error)
            return
        try:
            plan = xmp_workflow.preview_file_operation("rename", paths, metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE, rename=new_name)
            if len(plan.pairs) > len(paths) and not self.confirm_file_operation("改名", [f"{source} → {dest}" for source, dest in plan.pairs]):
                return
            self.adopt_catalog(xmp_workflow.apply_file_operation(plan, metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE))
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "改名失敗", str(exc))
            return
        self.open_folder(self.current_folder)

    @staticmethod
    def _validate_rename_name(path: Path, new_name: str) -> str | None:
        if not new_name or new_name != new_name.strip():
            return "檔名不可為空，也不可在開頭或結尾留空格。"
        reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
        reserved.update(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³")
        device_name = new_name.split(".", 1)[0].rstrip(" ").upper()
        if (
            new_name in {".", ".."}
            or new_name.endswith((".", " "))
            or device_name in reserved
            or any(ord(char) < 32 or ord(char) == 127 or char in '<>:"/\\|?*' for char in new_name)
        ):
            return "檔名無效：不可使用控制字元、<>:\"/\\|?*、結尾的點或空格，或 Windows 保留裝置名稱（例如 CON、NUL）。"
        if new_name == path.name:
            return "檔名沒有變更。"
        try:
            target = path.with_name(new_name)
        except ValueError as exc:
            return f"檔名無效：{exc}"
        if target.exists() or target.is_symlink():
            return f"同名檔案已存在：{new_name}"
        return None

    def copy_or_move_selected(self, move: bool) -> None:
        paths = [p for p in self.selected_paths() if p.is_file()]
        if not paths:
            return
        verb = "搬移" if move else "複製"
        operation = "move" if move else "copy"

        dialog = TransferDialog(operation, paths, self.current_folder, lambda _destination: None, self)
        try:
            result = dialog.exec()
            dest = dialog.destination
        finally:
            dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            return
        progress = TransferProgressDialog(operation, paths, dest, metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE, self)
        self._transfer_active = True
        try:
            progress.start()
            progress.exec()
            snapshot = progress.snapshot
        finally:
            self._transfer_active = False
            progress.deleteLater()
        if snapshot is not None:
            self.adopt_catalog(snapshot)
        self.open_folder(self.current_folder)

    def delete_selected(self) -> None:
        paths = [p for p in self.selected_paths() if p.is_file()]
        if not paths:
            return
        photos = list(paths)
        try:
            paths = xmp_workflow.trash_group(photos)
            trash_stamps = {path: xmp_workflow.stamp(path) for path in paths}
            trash_associations = {path: xmp_workflow.sidecar_for(path) for path in photos}
        except (CatalogError, OSError) as exc:
            QMessageBox.warning(self, "刪除取消", str(exc))
            return
        dialog = RecycleConfirmationDialog(photos, paths, self)
        try:
            result = dialog.exec()
        finally:
            dialog.deleteLater()
        if result != QDialog.DialogCode.Accepted:
            return
        try:
            if xmp_workflow.trash_group(photos) != paths:
                raise CatalogError("回收範圍在確認後改變；未移除任何檔案，請重新確認")
            for path, associated in trash_associations.items():
                if xmp_workflow.sidecar_for(path) != associated:
                    raise CatalogError(f"XMP 關聯在確認後改變；未移除任何檔案：{path}")
            for path, expected in trash_stamps.items():
                if xmp_workflow.stamp(path) != expected:
                    raise CatalogError(f"檔案在確認後改變；未移除任何檔案：{path}")
        except (CatalogError, OSError) as exc:
            QMessageBox.warning(self, "回收取消", str(exc))
            return
        try:
            from send2trash import send2trash
        except ImportError:
            QMessageBox.warning(self, "無法刪除", "缺少 Send2Trash 套件，無法送到資源回收筒。請先安裝專案 requirements.txt 的相依套件；檔案尚未刪除。")
            return

        errors = []
        for p in paths:
            try:
                send2trash(str(p))
            except OSError as exc:
                errors.append(f"{p.name}（{exc}）")
        if errors:
            QMessageBox.warning(self, "部分刪除失敗", "\n".join(errors[:15]) + "\n若影像已移除而 XMP 留下，請勿將該副檔套用至未來同名檔案。")
        removed = [path for path in photos if not path.exists()]
        if removed:
            try:
                snapshot = read_ratings_snapshot()
                with transaction(metadata.RATINGS_FILE, metadata.LEGACY_RATINGS_FILE, snapshot.revision) as session:
                    for path in removed:
                        session.data.pop(file_identity(path), None)
                    self.adopt_catalog(session.commit())
            except (CatalogError, OSError) as exc:
                QMessageBox.warning(self, "回收後目錄未更新", f"檔案已送回收筒，但目錄未能更新：{exc}\n請勿重用原檔名，修復後重新整理。")
        self.open_folder(self.current_folder)

    def save_current_rating(self) -> None:
        path = self.current_path()
        if not path or not path.is_file():
            return
        key = file_identity(path)
        # A control edit changes that field only; an untouched default is not a clear.
        if self.sender() is self.label_combo:
            fields = {"label": self.label_combo.currentText()}
        elif self.sender() is self.rating_combo:
            fields = {"rating": self.rating_combo.currentData()}
        else:
            fields = {"rating": self.rating_combo.currentData(), "label": self.label_combo.currentText()}
        try:
            if self.catalog_snapshot is None:
                raise CatalogError("目錄資料唯讀；修復後請重新整理")
            self.adopt_catalog(update_ratings(self.catalog_snapshot.revision, {key: fields}))
        except (CatalogError, OSError) as exc:
            QMessageBox.warning(self, "評分未儲存", str(exc))
            self.update_rating_controls(path)
            return
        self.populate_assets()
        self.on_selection_changed()


def run(argv: list[str] | None = None) -> int:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(_APP_USER_MODEL_ID)
    arguments = list(sys.argv if argv is None else argv)
    app = QApplication(arguments[:1])
    app.setApplicationName("SEE")
    icon = QIcon(str(_APP_ICON))
    app.setWindowIcon(icon)
    apply_theme(app)
    print_requested = "--print" in arguments[1:]
    paths = [Path(value).expanduser().absolute() for value in arguments[1:] if value != "--print"]
    if print_requested:
        if not can_print(paths):
            QMessageBox.warning(None, "SEE 列印", "請選擇可列印的圖片或 PDF。")
            return 1
        show_print_dialog(paths)
        return 0
    image_groups = {"image", "raw", "psd", "svg"}
    for path in paths:
        if not path.is_file() or classify(path).group not in image_groups | {"video", "pdf"}:
            QMessageBox.warning(None, "SEE", f"Cannot open this file:\n{path}")
            return 1
    window = BridgeWindow(start_folder=paths[0].parent if paths else None)
    polish_window(window)
    window.show()
    if paths:
        path = paths[0]
        window.setWindowTitle(f"{path.name} — SEE")
        group = classify(path).group
        if group in {"video", "pdf"}:
            from .simple_viewers import PdfViewer, VideoViewer

            name, viewer_type = ("pdf_viewer", PdfViewer) if group == "pdf" else ("video_viewer", VideoViewer)
            viewer = viewer_type(window)
            viewer.setWindowModality(Qt.WindowModality.NonModal)
            setattr(window, name, viewer)
            viewer.open_path(path)
        else:
            # Keep folder navigation when opening a single associated image.
            selected = paths if len(paths) > 1 else [p for p in window.assets if classify(p).group in image_groups]
            if path not in selected:
                selected.insert(0, path)
            window.lightbox.open_at(selected, selected.index(path))
    return app.exec()
