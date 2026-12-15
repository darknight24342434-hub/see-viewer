"""High-resolution, read-only comparison for a file conflict decision."""
from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
from threading import Event

from PySide6.QtCore import QPointF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QFontMetrics, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QGraphicsPixmapItem,
    QGraphicsScene,
    QGraphicsView,
    QHBoxLayout,
    QCheckBox,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .xmp_workflow import ConflictDecision, FileConflict
from .file_operation_dialogs import (
    _CONFLICT_PREVIEW_GENERATIONS,
    _CONFLICT_PREVIEW_TASKS,
    _ConflictPreviewTask,
    _format_file_size,
    _preview_signature,
)
from .formats import classify


_ZOOM_STYLE = """
QDialog { background: #121315; color: #D4D7DC; }
QLabel { color: #D4D7DC; }
QLabel#zoomHint { color: #9299A4; }
QGraphicsView { background: #0D0E10; border: 1px solid #343941; border-radius: 6px; }
QPushButton { background: #1B1E22; color: #D4D7DC; border: 1px solid #343941; border-radius: 5px; padding: 7px 13px; min-width: 72px; }
QPushButton:hover { background: #252A32; border-color: #4B5563; }
QPushButton:focus { border-color: #38BDF8; }
QPushButton#zoom_conflict_keep_both, QPushButton#zoom_conflict_replace { background: #075985; border-color: #0284C7; color: #F0F9FF; font-weight: 600; }
QPushButton#zoom_conflict_replace:disabled { background: #24272B; color: #737B87; border-color: #343941; }
"""


def _physical_pixel_scale(device_pixel_ratio: float, physical_zoom_ratio: float = 1.0) -> float:
    """Map image pixels to logical coordinates so one image pixel is one screen pixel."""
    dpr = float(device_pixel_ratio)
    ratio = float(physical_zoom_ratio)
    if not math.isfinite(dpr) or dpr <= 0.0:
        dpr = 1.0
    if not math.isfinite(ratio) or ratio <= 0.0:
        ratio = 1.0
    return ratio / dpr


class _ImagePane(QWidget):
    def __init__(self, role: str, title: str, path: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.role = role
        self.path = path
        self.zoom_multiplier = 1.0
        self.is_original_size = False
        self.original_zoom_ratio = 1.0
        self.normalized_center = (0.5, 0.5)
        self._item: QGraphicsPixmapItem | None = None
        self._preview_pixmap: QPixmap | None = None
        self.original_image: QPixmap | None = None
        self.original_signature: tuple | None = None
        self._display_pixmap: QPixmap | None = None
        self._closed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        self.title_label = QLabel()
        self.title_label.setObjectName(f"conflictZoom{title}Name")
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setWordWrap(False)
        self.title_label.setText(QFontMetrics(self.title_label.font()).elidedText(
            f"{title}：{path.name}", Qt.TextElideMode.ElideMiddle, 460,
        ))
        self.title_label.setToolTip(str(path))
        self.title_label.setAccessibleName(f"{title}檔案名稱")
        layout.addWidget(self.title_label)
        self.view = _ComparisonView(role, self)
        self.view.setObjectName(f"conflictZoom{title}View")
        self.view.setScene(QGraphicsScene(self.view))
        self.view.setDragMode(QGraphicsView.DragMode.ScrollHandDrag)
        self.view.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.view.setResizeAnchor(QGraphicsView.ViewportAnchor.AnchorViewCenter)
        self.view.setMinimumSize(260, 220)
        self.view.setAccessibleName(f"{title}高解析度預覽，可拖移檢視細節")
        try:
            photo_1to1 = classify(path).group in {"image", "raw"}
        except Exception:
            photo_1to1 = False
        self.view.setToolTip(
            "左鍵雙擊影像切換原始尺寸 1:1 與適合視窗"
            if photo_1to1 else "此檔案類型不提供照片原始尺寸 1:1"
        )
        self.view.horizontalScrollBar().valueChanged.connect(lambda _value: self.view.changed.emit(role))
        self.view.verticalScrollBar().valueChanged.connect(lambda _value: self.view.changed.emit(role))
        layout.addWidget(self.view, 1)
        self.status_label = QLabel("載入高解析度預覽…")
        self.status_label.setObjectName(f"conflictZoom{title}Status")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        self.metadata_label = QLabel(self._metadata(path))
        self.metadata_label.setObjectName(f"conflictZoom{title}Metadata")
        self.metadata_label.setTextFormat(Qt.TextFormat.PlainText)
        self.metadata_label.setWordWrap(True)
        signature = _preview_signature(path)
        if signature is not None:
            self.metadata_label.setToolTip(f"精確大小：{signature[1]:,} bytes\n完整路徑：{path}")
        layout.addWidget(self.metadata_label)

    @staticmethod
    def _metadata(path: Path) -> str:
        signature = _preview_signature(path)
        if signature is None:
            return "無法讀取一般檔案資訊"
        try:
            modified = datetime.fromtimestamp(signature[2] / 1_000_000_000).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            modified = "無法讀取"
        return f"大小：{_format_file_size(signature[1])}　修改：{modified}"

    def set_status(self, text: str) -> None:
        self.status_label.setText(text)

    def _set_display_pixmap(self, pixmap: QPixmap) -> None:
        dialog, previous_guard = self._begin_programmatic_update()
        try:
            scene = self.view.scene()
            scene.clear()
            self._display_pixmap = pixmap
            self._item = scene.addPixmap(pixmap)
            scene.setSceneRect(self._item.boundingRect())
        finally:
            self._end_programmatic_update(dialog, previous_guard)
        self.reapply_state()

    def set_image(self, image) -> None:
        if image.isNull():
            return
        self._preview_pixmap = QPixmap.fromImage(image)
        self._preview_pixmap.setDevicePixelRatio(1.0)
        if not self.is_original_size:
            self._set_display_pixmap(self._preview_pixmap)
            self.status_label.setText("高解析度預覽")

    def set_original_image(self, image) -> bool:
        if image.isNull():
            return False
        # Conversion may fail even after decoding succeeded. Keep the preview
        # and native cache untouched until a usable display pixmap exists.
        try:
            pixmap = QPixmap.fromImage(image)
        except (RuntimeError, MemoryError):
            return False
        if pixmap.isNull():
            return False
        pixmap.setDevicePixelRatio(1.0)
        self.original_image = pixmap
        self.is_original_size = True
        self._set_display_pixmap(pixmap)
        self.update_original_status()
        return True

    def update_original_status(self) -> None:
        if self.original_image is None:
            return
        width, height = self.original_image.width(), self.original_image.height()
        if abs(self.original_zoom_ratio - 1.0) < 0.005:
            mode = "原始尺寸 1:1"
        else:
            mode = f"原始尺寸 · {self.original_zoom_ratio:.0%}"
        self.status_label.setText(f"{mode} · {width} × {height} px")

    def show_original(self) -> bool:
        if self.original_image is None:
            return False
        self.is_original_size = True
        self._set_display_pixmap(self.original_image)
        self.update_original_status()
        return True

    def show_preview(self) -> None:
        self.is_original_size = False
        if self._preview_pixmap is not None:
            self._set_display_pixmap(self._preview_pixmap)
            self.status_label.setText("高解析度預覽")
        elif self.original_image is not None and self._display_pixmap is self.original_image:
            self.status_label.setText("完整照片像素 · 適合視窗")
        else:
            self.status_label.setText("高解析度預覽")

    def fit(self) -> None:
        self.is_original_size = False
        if self._item is None:
            self.zoom_multiplier = 1.0
            self.normalized_center = (0.5, 0.5)
            return
        self.zoom_multiplier = 1.0
        self.normalized_center = (0.5, 0.5)
        self.show_preview()
        self.reapply_state()

    def set_view_state(self, multiplier: float, center: tuple[float, float]) -> None:
        self.is_original_size = False
        if self._preview_pixmap is not None and self._display_pixmap is not self._preview_pixmap:
            self.show_preview()
        self.zoom_multiplier = max(0.1, min(8.0, float(multiplier)))
        self.normalized_center = (
            max(0.0, min(1.0, float(center[0]))),
            max(0.0, min(1.0, float(center[1]))),
        )
        self.reapply_state()
        self.capture_view_state()

    def set_original_view_state(self, ratio: float, center: tuple[float, float]) -> None:
        self.original_zoom_ratio = max(0.01, min(8.0, float(ratio)))
        self.normalized_center = (
            max(0.0, min(1.0, float(center[0]))),
            max(0.0, min(1.0, float(center[1]))),
        )
        if self.original_image is not None:
            self.is_original_size = True
            self.show_original()
        elif self._item is not None:
            self.status_label.setText("正在載入原始尺寸…")

    def reapply_state(self) -> None:
        if self._closed or self._item is None:
            return
        bounds = self._item.boundingRect()
        viewport = self.view.viewport().size()
        if bounds.width() <= 0 or bounds.height() <= 0 or viewport.width() <= 0 or viewport.height() <= 0:
            return
        fit_scale = min(viewport.width() / bounds.width(), viewport.height() / bounds.height())
        dialog, previous_guard = self._begin_programmatic_update()
        try:
            self.view.resetTransform()
            if self.is_original_size:
                scale = _physical_pixel_scale(self.view.devicePixelRatioF(), self.original_zoom_ratio)
            else:
                scale = fit_scale * self.zoom_multiplier
            self.view.scale(scale, scale)
            self.view.centerOn(QPointF(
                bounds.left() + bounds.width() * self.normalized_center[0],
                bounds.top() + bounds.height() * self.normalized_center[1],
            ))
        finally:
            self._end_programmatic_update(dialog, previous_guard)

    def capture_view_state(self) -> None:
        if self._item is None:
            return
        bounds = self._item.boundingRect()
        if bounds.width() <= 0 or bounds.height() <= 0:
            return
        viewport = self.view.viewport().size()
        current_scale = self.view.transform().m11()
        if self.is_original_size:
            self.original_zoom_ratio = max(0.01, min(8.0, current_scale * self.view.devicePixelRatioF()))
            self.update_original_status()
        else:
            fit_scale = min(viewport.width() / bounds.width(), viewport.height() / bounds.height())
            if fit_scale > 0:
                self.zoom_multiplier = max(0.1, min(8.0, current_scale / fit_scale))
        center = self.view.mapToScene(self.view.viewport().rect().center())
        center_x = 0.5 if bounds.width() * current_scale <= viewport.width() + 1 else (center.x() - bounds.left()) / bounds.width()
        center_y = 0.5 if bounds.height() * current_scale <= viewport.height() + 1 else (center.y() - bounds.top()) / bounds.height()
        self.normalized_center = (
            max(0.0, min(1.0, center_x)),
            max(0.0, min(1.0, center_y)),
        )

    def _begin_programmatic_update(self):
        dialog = self.parentWidget()
        previous = getattr(dialog, "_syncing_views", False)
        if dialog is not None:
            dialog._syncing_views = True
        return dialog, previous

    @staticmethod
    def _end_programmatic_update(dialog, previous: bool) -> None:
        if dialog is not None:
            dialog._syncing_views = previous

    def schedule_reapply(self) -> None:
        if not self._closed:
            # Bind the callback to the pane lifetime so Qt drops it on destruction.
            QTimer.singleShot(0, self, self.reapply_state)

    def zoom(self, factor: float) -> None:
        self.capture_view_state()
        if self.is_original_size:
            self.original_zoom_ratio = max(0.01, min(8.0, self.original_zoom_ratio * factor))
            self.reapply_state()
            self.update_original_status()
        else:
            self.set_view_state(self.zoom_multiplier * factor, self.normalized_center)

class _ComparisonView(QGraphicsView):
    interaction = Signal(str)
    changed = Signal(str)
    imageDoubleClicked = Signal(str)

    def __init__(self, role: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.role = role

    def mousePressEvent(self, event) -> None:
        self.interaction.emit(self.role)
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:
        self.interaction.emit(self.role)
        pane = self.parentWidget()
        position = event.position().toPoint()
        hit_image = pane is not None and pane._item is not None and self.itemAt(position) is pane._item
        if event.button() == Qt.MouseButton.LeftButton and hit_image:
            self.imageDoubleClicked.emit(self.role)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def focusInEvent(self, event) -> None:
        self.interaction.emit(self.role)
        super().focusInEvent(event)

    def resizeEvent(self, event) -> None:
        pane = self.parentWidget()
        dialog = pane.parentWidget() if pane is not None else None
        previous_guard = getattr(dialog, "_syncing_views", False)
        if dialog is not None:
            dialog._syncing_views = True
        try:
            super().resizeEvent(event)
        finally:
            if dialog is not None:
                dialog._syncing_views = previous_guard
        if pane is not None:
            pane.schedule_reapply()


class ConflictZoomDialog(QDialog):
    """A modal, read-only zoom comparison that returns one conflict decision."""

    def __init__(
        self,
        conflict: FileConflict,
        apply_all: bool = False,
        *,
        initial_role: str = "source",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.conflict = conflict
        self.decision: ConflictDecision | None = None
        self._generation = next(_CONFLICT_PREVIEW_GENERATIONS)
        self._cancels: dict[str, Event] = {}
        self._tasks: dict[str, _ConflictPreviewTask] = {}
        self._original_cancels: dict[str, Event] = {}
        self._original_tasks: dict[str, _ConflictPreviewTask] = {}
        self._original_desired = {"source": False, "target": False}
        self._syncing_views = False
        self._screen_handle = None
        self._active_role = initial_role if initial_role in ("source", "target") else "source"
        self._panes = {
            "source": _ImagePane("source", "來源", conflict.source, self),
            "target": _ImagePane("target", "目的地", conflict.target, self),
        }
        for pane in self._panes.values():
            pane.view.interaction.connect(self._activate_pane)
            pane.view.changed.connect(self._pane_view_changed)
            pane.view.imageDoubleClicked.connect(self._toggle_original_for_role)
        self.setObjectName("conflictZoomDialog")
        self.setWindowTitle("比較來源與目的地")
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        max_width = max(620, available.width() - 40) if available is not None else 1440
        max_height = max(480, available.height() - 40) if available is not None else 1000
        self.setMaximumSize(max_width, max_height)
        self.setMinimumSize(min(700, max_width), min(480, max_height))
        self.resize(min(1120, max_width), min(760, max_height))
        self.setStyleSheet(_ZOOM_STYLE)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(8)
        hint = QLabel("照片雙擊：原始尺寸 1:1／適合視窗 · 拖移查看細節")
        hint.setObjectName("zoomHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        panes = QHBoxLayout()
        panes.setSpacing(10)
        panes.addWidget(self._panes["source"], 1)
        panes.addWidget(self._panes["target"], 1)
        layout.addLayout(panes, 1)

        mode_row = QHBoxLayout()
        self.sync_toggle = QCheckBox("同步縮放與拖移")
        self.sync_toggle.setObjectName("conflictSyncToggle")
        self.sync_toggle.setAccessibleName("同步縮放與拖移")
        self.sync_toggle.setAccessibleDescription(
            "勾選時同步來源與目的地縮放及位置；適合視窗按相對倍率同步，原始尺寸按各自每像素實體比例同步"
        )
        self.sync_toggle.setChecked(True)
        self.sync_toggle.toggled.connect(self._sync_mode_changed)
        mode_row.addWidget(self.sync_toggle)
        mode_row.addStretch(1)
        self.active_pane_label = QLabel()
        self.active_pane_label.setObjectName("conflictActivePane")
        self.active_pane_label.setAccessibleName("目前操作側")
        self.active_pane_label.setTextFormat(Qt.TextFormat.PlainText)
        mode_row.addWidget(self.active_pane_label)
        layout.addLayout(mode_row)
        self._update_active_label()

        controls = QHBoxLayout()
        self.original_size_button = QPushButton("原始尺寸 1:1")
        self.original_size_button.setObjectName("conflictZoomOriginal1to1")
        self.original_size_button.setAccessibleName("載入原始尺寸 1:1")
        self.original_size_button.setToolTip("背景載入照片完整像素；每個影像像素對應一個螢幕實體像素")
        self.original_size_button.clicked.connect(self.show_original_size)
        controls.addWidget(self.original_size_button)
        self.original_status_label = QLabel()
        self.original_status_label.setObjectName("conflictZoomOriginalStatus")
        self.original_status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.original_status_label.setAccessibleName("原始尺寸載入狀態")
        controls.addWidget(self.original_status_label, 1)
        controls.addStretch(1)
        self.zoom_out_button = QPushButton("−")
        self.zoom_out_button.setObjectName("conflictZoomOut")
        self.zoom_out_button.setAccessibleName("縮小預覽")
        self.zoom_out_button.clicked.connect(lambda: self._zoom(0.8))
        controls.addWidget(self.zoom_out_button)
        self.fit_button = QPushButton("適合視窗")
        self.fit_button.setObjectName("conflictZoomFit")
        self.fit_button.clicked.connect(self._fit)
        controls.addWidget(self.fit_button)
        self.zoom_in_button = QPushButton("＋")
        self.zoom_in_button.setObjectName("conflictZoomIn")
        self.zoom_in_button.setAccessibleName("放大預覽")
        self.zoom_in_button.clicked.connect(lambda: self._zoom(1.25))
        controls.addWidget(self.zoom_in_button)
        layout.addLayout(controls)
        self.zoom_in_shortcuts = []
        for index, key in enumerate(("+", "=")):
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.setObjectName(f"conflictZoomShortcutIn{index}")
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda: self._zoom(1.25))
            self.zoom_in_shortcuts.append(shortcut)
        self.zoom_out_shortcut = QShortcut(QKeySequence("-"), self)
        self.zoom_out_shortcut.setObjectName("conflictZoomShortcutOut")
        self.zoom_out_shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self.zoom_out_shortcut.activated.connect(lambda: self._zoom(0.8))

        self.apply_all = QCheckBox("套用到全部（本次操作）")
        self.apply_all.setObjectName("zoom_conflict_apply_all")
        self.apply_all.setChecked(apply_all)
        layout.addWidget(self.apply_all)
        buttons = QHBoxLayout()
        self.cancel_button = QPushButton("返回")
        self.cancel_button.setObjectName("zoom_conflict_cancel")
        self.cancel_button.setDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        buttons.addStretch(1)
        self.skip_button = QPushButton("略過")
        self.skip_button.setObjectName("zoom_conflict_skip")
        self.skip_button.clicked.connect(lambda: self._choose("skip"))
        buttons.addWidget(self.skip_button)
        self.keep_both_button = QPushButton("保留兩份")
        self.keep_both_button.setObjectName("zoom_conflict_keep_both")
        self.keep_both_button.clicked.connect(lambda: self._choose("keep_both"))
        buttons.addWidget(self.keep_both_button)
        self.replace_button = QPushButton("取代")
        self.replace_button.setObjectName("zoom_conflict_replace")
        self.replace_button.setEnabled(conflict.replace_allowed)
        self.replace_button.setToolTip(conflict.replace_reason or "取代目的地檔案及其關聯資料")
        self.replace_button.clicked.connect(lambda: self._choose("replace"))
        buttons.addWidget(self.replace_button)
        layout.addLayout(buttons)

        self._start_preview("source", conflict.source)
        self._start_preview("target", conflict.target)
        self._update_active_label()
        self._panes.get(initial_role, self._panes["source"]).view.setFocus()

    def _start_preview(self, role: str, path: Path) -> None:
        pane = self._panes[role]
        signature = _preview_signature(path)
        if signature is None:
            pane.set_status("不預覽連結或特殊檔案")
            return
        expected = self.conflict.guards.get(path)
        if expected is not None and tuple(expected[:6]) != signature:
            pane.set_status("檔案已變更，請返回重新確認。")
            return
        cancel = Event()
        task = _ConflictPreviewTask(
            self._generation, role, path, signature, cancel, size=2048, high_resolution=True,
        )
        task.signals.result.connect(self._on_preview_ready)
        self._cancels[role] = cancel
        self._tasks[role] = task
        _CONFLICT_PREVIEW_TASKS.submit(task)

    @Slot(int, str, str, object, object)
    def _on_preview_ready(self, generation: int, role: str, path_text: str, signature: object, image: object) -> None:
        if generation != self._generation:
            return
        pane = self._panes.get(role)
        cancel = self._cancels.get(role)
        if pane is None or cancel is None or cancel.is_set():
            return
        if pane.is_original_size:
            return
        path = Path(path_text)
        current = _preview_signature(path)
        expected = self.conflict.guards.get(path)
        if current is None or current != signature or (expected is not None and tuple(expected[:6]) != current):
            pane.set_status("檔案已變更，請返回重新確認。")
            return
        if not hasattr(image, "isNull") or image.isNull():
            if self._original_desired[role]:
                return
            pane.set_status("無法預覽此檔案")
            return
        pane.set_image(image)
        if self._original_desired[role] and pane.original_image is None:
            pane.set_status("正在載入原始尺寸…")

    def _cancel_original_load(self, role: str) -> None:
        self._original_desired[role] = False
        cancel = self._original_cancels.pop(role, None)
        if cancel is not None:
            cancel.set()
        self._original_tasks.pop(role, None)

    def _set_original_summary(self, role: str, text: str) -> None:
        if role == self._active_role:
            self.original_status_label.setText(text)

    def _ensure_original(self, role: str) -> bool:
        pane = self._panes[role]
        self._original_desired[role] = True
        try:
            supported = classify(pane.path).group in {"image", "raw"}
        except Exception:
            supported = False
        if not supported:
            self._restore_preview_after_original_failure(role, "此檔案類型不支援照片原始尺寸 1:1")
            return False
        signature = _preview_signature(pane.path)
        expected = self.conflict.guards.get(pane.path)
        if signature is None:
            self._restore_preview_after_original_failure(role, "無法安全讀取這個檔案")
            return False
        if expected is not None and tuple(expected[:6]) != signature:
            self._restore_preview_after_original_failure(role, "檔案已變更，請返回重新確認。")
            return False
        if pane.original_image is not None and pane.original_signature == signature:
            pane.set_original_view_state(pane.original_zoom_ratio, pane.normalized_center)
            self._set_original_summary(role, "原始尺寸已載入")
            return True
        if pane.original_image is not None:
            pane.original_image = None
            pane.original_signature = None
            self._restore_preview_after_original_failure(role, "檔案已變更，請返回重新確認。")
            return False
        current_cancel = self._original_cancels.get(role)
        if current_cancel is not None and not current_cancel.is_set():
            pane.set_status("正在載入原始尺寸…")
            self._set_original_summary(role, f"正在載入{pane.title_label.text().split('：', 1)[0]}原始尺寸…")
            return True
        cancel = Event()
        task = _ConflictPreviewTask(
            self._generation, role, pane.path, signature, cancel,
            full_resolution=True,
        )
        task.signals.original_result.connect(self._on_original_ready)
        self._original_cancels[role] = cancel
        self._original_tasks[role] = task
        pane.set_status("正在載入原始尺寸…")
        self._set_original_summary(role, f"正在載入{pane.title_label.text().split('：', 1)[0]}原始尺寸…")
        _CONFLICT_PREVIEW_TASKS.submit(task)
        return True

    @Slot(int, str, str, object, object, object)
    def _on_original_ready(
        self, generation: int, role: str, path_text: str, signature: object,
        image: object, token: Event,
    ) -> None:
        if generation != self._generation or role not in self._panes:
            return
        if self._original_cancels.get(role) is not token or token.is_set() or not self._original_desired[role]:
            return
        pane = self._panes[role]
        path = Path(path_text)
        current = _preview_signature(path)
        expected = self.conflict.guards.get(path)
        if current is None or current != signature or (expected is not None and tuple(expected[:6]) != current):
            self._original_cancels.pop(role, None)
            self._original_tasks.pop(role, None)
            self._restore_preview_after_original_failure(role, "檔案已變更，請返回重新確認。")
            return
        self._original_cancels.pop(role, None)
        self._original_tasks.pop(role, None)
        if not hasattr(image, "isNull") or image.isNull():
            self._restore_preview_after_original_failure(
                role, "無法載入原始尺寸：無法解碼完整照片像素，保留目前預覽"
            )
            return
        if not pane.set_original_image(image):
            pane.original_image = None
            pane.original_signature = None
            self._restore_preview_after_original_failure(
                role, "無法顯示原始尺寸；保留目前預覽，請重試。"
            )
            return
        pane.original_signature = tuple(signature)
        pane.set_original_view_state(pane.original_zoom_ratio, pane.normalized_center)
        self._set_original_summary(role, f"已載入 {image.width()} × {image.height()} px")

    def _restore_preview_after_original_failure(self, role: str, message: str) -> None:
        roles = tuple(self._panes) if self.sync_toggle.isChecked() else (role,)
        for affected in roles:
            if affected != role:
                self._cancel_original_load(affected)
            else:
                self._original_desired[affected] = False
            pane = self._panes[affected]
            pane.is_original_size = False
            pane.show_preview()
            pane.reapply_state()
            pane.set_status(message if affected == role else "原始尺寸載入失敗；保留目前預覽")
        self._set_original_summary(role, message)

    def _zoom(self, factor: float) -> None:
        active = self._panes[self._active_role]
        active.capture_view_state()
        if active.is_original_size or self._original_desired[self._active_role]:
            ratio = max(0.01, min(8.0, active.original_zoom_ratio * factor))
            if self.sync_toggle.isChecked():
                center = active.normalized_center
                for role, pane in self._panes.items():
                    pane.set_original_view_state(ratio, center)
                    self._ensure_original(role)
            else:
                active.set_original_view_state(ratio, active.normalized_center)
                self._ensure_original(self._active_role)
            return
        state = (active.zoom_multiplier * factor, active.normalized_center)
        if self.sync_toggle.isChecked():
            self._apply_state_to_both(*state)
        else:
            self._syncing_views = True
            try:
                active.set_view_state(*state)
            finally:
                self._syncing_views = False

    def _fit(self) -> None:
        active = self._panes[self._active_role]
        if self.sync_toggle.isChecked():
            roles = tuple(self._panes)
        else:
            roles = (self._active_role,)
        for role in roles:
            self._cancel_original_load(role)
        self._syncing_views = True
        try:
            active.fit()
            if self.sync_toggle.isChecked():
                other = self._panes["target" if self._active_role == "source" else "source"]
                other.set_view_state(active.zoom_multiplier, active.normalized_center)
        finally:
            self._syncing_views = False
        self.original_status_label.clear()

    @Slot()
    def show_original_size(self) -> None:
        active = self._panes[self._active_role]
        active.capture_view_state()
        if self.sync_toggle.isChecked():
            center = active.normalized_center
            ratio = 1.0
            self._syncing_views = True
            try:
                for role, pane in self._panes.items():
                    pane.set_original_view_state(ratio, center)
                    self._ensure_original(role)
            finally:
                self._syncing_views = False
        else:
            active.original_zoom_ratio = 1.0
            active.set_original_view_state(1.0, active.normalized_center)
            self._ensure_original(self._active_role)
        self._update_active_label()

    def _apply_state_to_both(self, multiplier: float, center: tuple[float, float]) -> None:
        self._syncing_views = True
        try:
            for pane in self._panes.values():
                pane.set_view_state(multiplier, center)
        finally:
            self._syncing_views = False

    @Slot(bool)
    def _sync_mode_changed(self, enabled: bool) -> None:
        if enabled:
            active = self._panes[self._active_role]
            active.capture_view_state()
            if active.is_original_size or self._original_desired[self._active_role]:
                self._syncing_views = True
                try:
                    for role, pane in self._panes.items():
                        pane.set_original_view_state(active.original_zoom_ratio, active.normalized_center)
                        self._ensure_original(role)
                finally:
                    self._syncing_views = False
            else:
                for role in self._panes:
                    self._cancel_original_load(role)
                self._apply_state_to_both(active.zoom_multiplier, active.normalized_center)
        else:
            other_role = "target" if self._active_role == "source" else "source"
            if (self._panes[self._active_role].is_original_size
                    or self._original_desired[self._active_role]):
                self._cancel_original_load(other_role)
                other = self._panes[other_role]
                if other.original_image is None:
                    other.is_original_size = False
                    other.show_preview()
        self._update_active_label()

    @Slot(str)
    def _activate_pane(self, role: str) -> None:
        if role not in self._panes:
            return
        self._active_role = role
        self._update_active_label()

    @Slot(str)
    def _toggle_original_for_role(self, role: str) -> None:
        if role not in self._panes:
            return
        # Set the clicked side first so sync/independent behavior follows this gesture.
        self._activate_pane(role)
        try:
            if classify(self._panes[role].path).group not in {"image", "raw"}:
                return
            if self.sync_toggle.isChecked() and any(
                classify(pane.path).group not in {"image", "raw"} for pane in self._panes.values()
            ):
                return
        except Exception:
            return
        pane = self._panes[role]
        if pane.is_original_size or self._original_desired[role]:
            self._fit()
        else:
            self.show_original_size()

    @Slot(str)
    def _pane_view_changed(self, role: str) -> None:
        if self._syncing_views or role not in self._panes:
            return
        pane = self._panes[role]
        pane.capture_view_state()
        if self.sync_toggle.isChecked():
            other = self._panes["target" if role == "source" else "source"]
            self._syncing_views = True
            try:
                if pane.is_original_size or self._original_desired[role]:
                    other.set_original_view_state(pane.original_zoom_ratio, pane.normalized_center)
                    self._ensure_original(other.role)
                else:
                    other.set_view_state(pane.zoom_multiplier, pane.normalized_center)
            finally:
                self._syncing_views = False

    def _update_active_label(self) -> None:
        role_label = "來源" if self._active_role == "source" else "目的地"
        if self.sync_toggle.isChecked():
            text = f"同步中 · 操作側：來源與目的地（最後互動：{role_label}）"
            description = "同步模式；來源與目的地跟隨最後互動側"
        else:
            text = f"各自操作 · 目前操作側：{role_label}"
            description = f"各自操作模式；縮放與拖移只作用於{role_label}"
        self.active_pane_label.setText(text)
        self.active_pane_label.setAccessibleDescription(description)
        if not hasattr(self, "original_size_button"):
            return
        try:
            supported = classify(self._panes[self._active_role].path).group in {"image", "raw"}
        except Exception:
            supported = False
        self.original_size_button.setEnabled(supported)
        self.original_size_button.setToolTip(
            "背景載入照片完整像素；每個影像像素對應一個螢幕實體像素"
            if supported else "PDF 與影片沒有照片原始尺寸 1:1 預覽"
        )

    def _choose(self, action: str) -> None:
        if self.decision is not None:
            return
        self.decision = ConflictDecision(action, self.apply_all.isChecked())
        self.accept()

    def _cancel_previews(self) -> None:
        for cancel in self._cancels.values():
            cancel.set()
        for cancel in self._original_cancels.values():
            cancel.set()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None and handle is not self._screen_handle:
            self._screen_handle = handle
            handle.screenChanged.connect(self._screen_changed)

    @Slot(object)
    def _screen_changed(self, _screen: object) -> None:
        # A monitor/DPI change alters the logical scale for the same physical pixels.
        for pane in self._panes.values():
            pane.schedule_reapply()

    def done(self, result: int) -> None:
        for pane in self._panes.values():
            pane._closed = True
        self._cancel_previews()
        super().done(result)
