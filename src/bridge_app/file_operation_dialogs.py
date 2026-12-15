"""Small, explicit dark dialogs for safe file operations."""
from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from itertools import count
from pathlib import Path
import stat
from threading import Event
from uuid import uuid4

from .xmp_workflow import ConflictDecision, FileConflict

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, Signal, Slot
from PySide6.QtGui import QFontMetrics, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .thumbnailer import make_original_image, make_preview_image, make_thumbnail_image


_DIALOG_STYLE = """
QDialog { background: #121315; color: #D4D7DC; }
QLabel { color: #D4D7DC; }
QLabel#dialogHint { color: #9299A4; }
QFrame#conflictPreviewCard { background: #181A1D; border: 1px solid #343941; border-radius: 7px; }
QLabel[previewPlaceholder="true"] { background: #101113; color: #9299A4; border: 1px solid #343941; border-radius: 5px; }
QLabel[previewTitle="true"] { font-weight: 600; }
QLabel#conflict_source_preview:focus, QLabel#conflict_target_preview:focus { border: 2px solid #38BDF8; }
QLabel#dialogError { color: #FDA4AF; }
QLabel#rename_error, QLabel#destination_error { color: #FDA4AF; }
QLineEdit, QListWidget { background: #181A1D; color: #E5E7EB; border: 1px solid #343941; border-radius: 5px; padding: 7px; selection-background-color: #075985; }
QLineEdit:focus { border-color: #38BDF8; }
QPushButton { background: #1B1E22; color: #D4D7DC; border: 1px solid #343941; border-radius: 5px; padding: 7px 14px; min-width: 74px; }
QPushButton:hover { background: #252A32; border-color: #4B5563; }
QPushButton:focus { border-color: #38BDF8; }
QPushButton#rename_submit, QPushButton#transfer_submit, QPushButton#trash_confirm, QPushButton#conflict_keep_both, QPushButton#conflict_replace { background: #075985; border-color: #0284C7; color: #F0F9FF; font-weight: 600; }
QPushButton#rename_submit:hover, QPushButton#transfer_submit:hover, QPushButton#trash_confirm:hover, QPushButton#conflict_keep_both:hover, QPushButton#conflict_replace:hover { background: #0369A1; }
QPushButton#rename_submit:disabled, QPushButton#transfer_submit:disabled { background: #24272B; color: #737B87; border-color: #343941; }
"""


class _ConflictPreviewSignals(QObject):
    result = Signal(int, str, str, object, object)
    original_result = Signal(int, str, str, object, object, object)
    finished = Signal(object)


class _ConflictPreviewTask(QRunnable):
    def __init__(
        self, generation: int, role: str, path: Path, signature: tuple, cancel: Event,
        *, size: int = 240, high_resolution: bool = False, full_resolution: bool = False,
    ) -> None:
        super().__init__()
        self.generation = generation
        self.role = role
        self.path = path
        self.signature = signature
        self.cancel = cancel
        self.size = size
        self.high_resolution = high_resolution
        self.full_resolution = full_resolution
        self.signals = _ConflictPreviewSignals()
        self.setAutoDelete(False)

    def run(self) -> None:
        try:
            try:
                image = (
                    (make_original_image(self.path, cancel_event=self.cancel) if self.full_resolution
                     else make_preview_image(self.path, self.size, cancel_event=self.cancel) if self.high_resolution
                     else make_thumbnail_image(self.path, self.size, cancel_event=self.cancel))
                    if _preview_signature(self.path) == self.signature and not self.cancel.is_set()
                    else QImage()
                )
            except Exception:
                image = QImage()
            signal = self.signals.original_result if self.full_resolution else self.signals.result
            if self.full_resolution:
                signal.emit(self.generation, self.role, str(self.path), self.signature, image, self.cancel)
            else:
                signal.emit(self.generation, self.role, str(self.path), self.signature, image)
        finally:
            self.signals.finished.emit(self)


class _ConflictPreviewTaskManager(QObject):
    """Keep QRunnables alive independently of a dialog's lifetime."""

    def __init__(self) -> None:
        super().__init__()
        self.tasks: set[_ConflictPreviewTask] = set()
        self.pool = QThreadPool(self)
        self.pool.setMaxThreadCount(2)
        self.original_pool = QThreadPool(self)
        self.original_pool.setMaxThreadCount(1)

    def submit(self, task: _ConflictPreviewTask) -> None:
        self.tasks.add(task)
        task.signals.finished.connect(self._discard)
        (self.original_pool if task.full_resolution else self.pool).start(task)

    @Slot(object)
    def _discard(self, task: _ConflictPreviewTask) -> None:
        self.tasks.discard(task)


_CONFLICT_PREVIEW_TASKS = _ConflictPreviewTaskManager()
_CONFLICT_PREVIEW_GENERATIONS = count(1)


def _preview_signature(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    attributes = getattr(info, "st_file_attributes", 0)
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode) or attributes & 0x400:
        return None
    return (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ino, info.st_nlink, attributes)


class _ClickablePreviewLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
            event.accept()
            return
        super().keyPressEvent(event)


def _maximum_dialog_width(preferred: int) -> int:
    screen = QApplication.primaryScreen()
    if screen is None:
        return preferred
    return max(360, min(preferred, screen.availableGeometry().width() - 40))


def _maximum_dialog_height(preferred: int) -> int:
    screen = QApplication.primaryScreen()
    if screen is None:
        return preferred
    return max(280, min(preferred, screen.availableGeometry().height() - 40))


def _button_row(parent: QWidget, primary: QPushButton, cancel: QPushButton) -> QHBoxLayout:
    row = QHBoxLayout()
    row.addStretch(1)
    row.addWidget(cancel)
    row.addWidget(primary)
    return row


class RenameDialog(QDialog):
    """Rename one file while keeping validation feedback beside the input."""

    def __init__(
        self,
        path: Path,
        validate_name: Callable[[str], str | None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.path = Path(path)
        self.validate_name = validate_name
        self.setWindowTitle("改名")
        self.setMaximumSize(_maximum_dialog_width(600), _maximum_dialog_height(640))
        self.setMinimumWidth(min(480, self.maximumWidth()))
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        path_label = QLabel()
        path_label.setObjectName("source_path")
        path_label.setTextFormat(Qt.TextFormat.PlainText)
        path_label.setText(QFontMetrics(path_label.font()).elidedText(
            str(self.path), Qt.TextElideMode.ElideMiddle, self.maximumWidth() - 64,
        ))
        path_label.setToolTip(str(self.path))
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(QLabel("來源檔案"))
        layout.addWidget(path_label)
        self.name_edit = QLineEdit(self.path.name)
        self.name_edit.setObjectName("rename_name")
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.setAccessibleName("新檔名")
        layout.addWidget(self.name_edit)
        self.error_label = QLabel()
        self.error_label.setObjectName("rename_error")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)

        self.submit_button = QPushButton("改名")
        self.submit_button.setObjectName("rename_submit")
        self.submit_button.setProperty("class", "primaryAction")
        self.submit_button.setDefault(True)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("rename_cancel")
        layout.addLayout(_button_row(self, self.submit_button, self.cancel_button))
        self.name_edit.textChanged.connect(self._validate)
        self.submit_button.clicked.connect(self._submit)
        self.cancel_button.clicked.connect(self.reject)
        self.name_edit.setFocus()
        stem = self.path.stem if self.path.suffix else self.path.name
        stem_length = len(stem.encode("utf-16-le")) // 2
        self.name_edit.setSelection(0, stem_length)
        self._validate(self.name_edit.text())

    @property
    def new_name(self) -> str:
        return self.name_edit.text()

    def _validate(self, value: str) -> None:
        error = self.validate_name(value)
        if not value.strip():
            error = error or "請輸入新檔名。"
        unchanged = value == self.path.name
        if unchanged:
            error = None
        self.error_label.setText(error or "")
        self.submit_button.setEnabled(not bool(error) and not unchanged)

    def _submit(self) -> None:
        self._validate(self.name_edit.text())
        if self.submit_button.isEnabled():
            self.accept()


class TransferDialog(QDialog):
    """Choose and validate a destination before copy or move is committed."""

    def __init__(
        self,
        operation: str,
        paths: Sequence[Path],
        initial_directory: Path,
        validate_destination: Callable[[Path], str | None],
        parent: QWidget | None = None,
    ) -> None:
        if operation not in {"copy", "move"}:
            raise ValueError("operation must be 'copy' or 'move'")
        super().__init__(parent)
        self.operation = operation
        self.paths = tuple(Path(path) for path in paths)
        self.validate_destination = validate_destination
        verb = "搬移" if operation == "move" else "複製"
        self.setWindowTitle(f"{verb}檔案")
        self.setMaximumSize(_maximum_dialog_width(680), _maximum_dialog_height(680))
        self.setMinimumSize(min(540, self.maximumWidth()), min(360, self.maximumHeight()))
        self.resize(min(600, self.maximumWidth()), min(400, self.maximumHeight()))
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        selection_label = QLabel(f"已選取 {len(self.paths)} 個檔案")
        selection_label.setObjectName("transfer_selection_count")
        layout.addWidget(selection_label)
        self.selection_list = QListWidget()
        self.selection_list.setObjectName("transfer_selection")
        self.selection_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        for path in self.paths:
            item = QListWidgetItem(path.name)
            item.setToolTip(str(path))
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            self.selection_list.addItem(item)
        layout.addWidget(self.selection_list, 1)

        layout.addWidget(QLabel("目的資料夾"))
        destination_row = QHBoxLayout()
        self.destination_edit = QLineEdit(str(initial_directory))
        self.destination_edit.setObjectName("destination_path")
        self.destination_edit.setAccessibleName("目的資料夾路徑")
        self.browse_button = QPushButton("瀏覽…")
        self.browse_button.setObjectName("destination_browse")
        destination_row.addWidget(self.destination_edit, 1)
        destination_row.addWidget(self.browse_button)
        layout.addLayout(destination_row)
        self.error_label = QLabel()
        self.error_label.setObjectName("destination_error")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setWordWrap(True)
        layout.addWidget(self.error_label)
        self.submit_button = QPushButton(verb)
        self.submit_button.setObjectName("transfer_submit")
        self.submit_button.setProperty("class", "primaryAction")
        self.submit_button.setDefault(True)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("transfer_cancel")
        layout.addLayout(_button_row(self, self.submit_button, self.cancel_button))

        self.destination_edit.textChanged.connect(self._validate)
        self.browse_button.clicked.connect(self._browse)
        self.submit_button.clicked.connect(self._submit)
        self.cancel_button.clicked.connect(self.reject)
        self.destination_edit.setFocus()
        self._validate(self.destination_edit.text())

    @property
    def destination(self) -> Path:
        return Path(self.destination_edit.text().strip()).expanduser()

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(
            self,
            "選擇目的資料夾",
            str(self.destination),
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks,
        )
        if chosen:
            self.destination_edit.setText(chosen)

    def _validate(self, _value: str) -> None:
        if not self.destination_edit.text().strip():
            self.error_label.setText("請選擇目的資料夾。")
            self.submit_button.setEnabled(False)
            return
        try:
            destination = self.destination
            if not destination.is_absolute():
                error = "請輸入完整的資料夾路徑。"
            elif not destination.exists() or not destination.is_dir():
                error = "請選擇已存在的資料夾。"
            else:
                error = None
        except Exception as exc:
            error = str(exc)
        self.error_label.setText(error or "")
        self.submit_button.setEnabled(not bool(error))

    def _submit(self) -> None:
        self._validate(self.destination_edit.text())
        if not self.submit_button.isEnabled():
            return
        try:
            error = self.validate_destination(self.destination)
        except Exception as exc:
            error = str(exc)
        self.error_label.setText(error or "")
        if not error:
            self.accept()


class RecycleConfirmationDialog(QDialog):
    """Explicit, cancel-by-default confirmation for moving files to the Recycle Bin."""

    def __init__(
        self,
        photos: Sequence[Path],
        trash_paths: Sequence[Path],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.photos = tuple(Path(path) for path in photos)
        self.trash_paths = tuple(Path(path) for path in trash_paths)
        self.setWindowTitle("移至資源回收筒")
        self.setMaximumSize(_maximum_dialog_width(640), _maximum_dialog_height(680))
        self.setMinimumSize(min(500, self.maximumWidth()), min(340, self.maximumHeight()))
        self.resize(560, 420)
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        self.count_label = QLabel(
            f"將把 {len(self.photos)} 個選取檔案及其 XMP 關聯（共 {len(self.trash_paths)} 個項目）移至資源回收筒。"
        )
        self.count_label.setObjectName("trash_count")
        self.count_label.setWordWrap(True)
        layout.addWidget(self.count_label)
        self.path_list = QListWidget()
        self.path_list.setObjectName("trash_paths")
        self.path_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        photo_set = set(self.photos)
        for path in self.trash_paths:
            label = path.name if path in photo_set else f"{path.name}  （XMP）"
            item = QListWidgetItem(label)
            item.setToolTip(str(path))
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            self.path_list.addItem(item)
        layout.addWidget(self.path_list, 1)
        hint = QLabel("這項操作會使用資源回收筒；取消或按 Esc 不會移動檔案。")
        hint.setObjectName("dialogHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.confirm_button = QPushButton("移至資源回收筒")
        self.confirm_button.setObjectName("trash_confirm")
        self.confirm_button.setProperty("class", "primaryAction")
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("trash_cancel")
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus()
        layout.addLayout(_button_row(self, self.confirm_button, self.cancel_button))
        self.confirm_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self.cancel_button.setFocus)


class FileOperationSummaryDialog(QDialog):
    """Review XMP-linked changes before completing a rename, copy, or move."""

    def __init__(
        self,
        operation: str,
        summary: Sequence[str],
        parent: QWidget | None = None,
    ) -> None:
        if operation not in {"改名", "複製", "搬移"}:
            raise ValueError("unsupported file operation")
        super().__init__(parent)
        self.operation = operation
        self.setWindowTitle(f"確認{operation}與 XMP")
        self.setMaximumSize(_maximum_dialog_width(680), _maximum_dialog_height(680))
        self.setMinimumSize(min(520, self.maximumWidth()), min(360, self.maximumHeight()))
        self.resize(min(600, self.maximumWidth()), min(460, self.maximumHeight()))
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        hint = QLabel("請確認影像與 XMP 副檔的變更路徑；確認後才會執行。")
        hint.setObjectName("dialogHint")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.summary_list = QListWidget()
        self.summary_list.setObjectName("operation_summary_list")
        self.summary_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.summary_list.setMaximumHeight(240)
        for line in summary:
            item = QListWidgetItem(line)
            item.setToolTip(line)
            self.summary_list.addItem(item)
        layout.addWidget(self.summary_list, 1)
        self.continue_button = QPushButton(f"繼續{operation}")
        self.continue_button.setObjectName("operation_summary_continue")
        self.continue_button.setProperty("class", "primaryAction")
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setObjectName("operation_summary_cancel")
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus()
        layout.addLayout(_button_row(self, self.continue_button, self.cancel_button))
        self.continue_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self.cancel_button.setFocus)


class FileConflictDialog(QDialog):
    """Choose how to handle one photo and its associated XMP files."""

    def __init__(self, conflict: FileConflict, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.conflict = conflict
        self.decision: ConflictDecision | None = None
        self._preview_generation = next(_CONFLICT_PREVIEW_GENERATIONS)
        self._preview_cancels: dict[str, Event] = {}
        self._preview_tasks: dict[str, _ConflictPreviewTask] = {}
        self._preview_labels: dict[str, QLabel] = {}
        self._zoom_dialog: QDialog | None = None
        self.setWindowTitle("已有同名檔案")
        self.setMaximumSize(_maximum_dialog_width(760), _maximum_dialog_height(700))
        self.setMinimumSize(min(560, self.maximumWidth()), min(500, self.maximumHeight()))
        self.resize(min(700, self.maximumWidth()), min(520, self.maximumHeight()))
        self.setStyleSheet(_DIALOG_STYLE)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 16)
        layout.setSpacing(10)
        heading = QLabel("目的地已有同名檔案")
        heading.setObjectName("dialogHint")
        heading.setWordWrap(True)
        layout.addWidget(heading)
        preview_row = QHBoxLayout()
        preview_row.setSpacing(12)
        preview_row.addWidget(self._preview_card("source", "來源", conflict.source), 1)
        preview_row.addWidget(self._preview_card("target", "目的地", conflict.target), 1)
        layout.addLayout(preview_row)
        self.conflict_list = QListWidget()
        self.conflict_list.setObjectName("conflict_paths")
        self.conflict_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.conflict_list.setMaximumHeight(86)
        for role, path in (("來源", conflict.source), ("目的地", conflict.target)):
            size = ""
            try:
                size = f"（{_format_file_size(path.stat().st_size)}）"
            except OSError:
                pass
            item = QListWidgetItem(f"{role}：{path.name}{size}")
            item.setToolTip(str(path))
            item.setData(Qt.ItemDataRole.UserRole, str(path))
            self.conflict_list.addItem(item)
        for role, path in (("來源 XMP", conflict.source_sidecar), ("目的地 XMP", conflict.target_sidecar)):
            if path is not None:
                item = QListWidgetItem(f"{role}：{path.name}")
                item.setToolTip(str(path))
                item.setData(Qt.ItemDataRole.UserRole, str(path))
                self.conflict_list.addItem(item)
        if conflict.source_sidecar is None and conflict.target_sidecar is None:
            self.conflict_list.hide()
        layout.addWidget(self.conflict_list)
        if conflict.replace_reason:
            note_text = f"目前無法安全取代：{conflict.replace_reason}"
        else:
            note_text = "取代會一併處理目的地現有的 XMP 與評分標記。"
        note = QLabel(note_text)
        note.setObjectName("dialogHint")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.apply_all = QCheckBox("套用到全部（本次操作）")
        self.apply_all.setObjectName("conflict_apply_all")
        layout.addWidget(self.apply_all)

        row = QHBoxLayout()
        self.cancel_button = QPushButton("取消此操作")
        self.cancel_button.setObjectName("conflict_cancel")
        self.cancel_button.setDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        row.addWidget(self.cancel_button)
        row.addStretch(1)
        self.skip_button = QPushButton("略過")
        self.skip_button.setObjectName("conflict_skip")
        self.skip_button.clicked.connect(lambda: self._choose("skip"))
        row.addWidget(self.skip_button)
        self.keep_both_button = QPushButton("保留兩份")
        self.keep_both_button.setObjectName("conflict_keep_both")
        self.keep_both_button.setProperty("class", "primaryAction")
        self.keep_both_button.clicked.connect(lambda: self._choose("keep_both"))
        row.addWidget(self.keep_both_button)
        self.replace_button = QPushButton("取代")
        self.replace_button.setObjectName("conflict_replace")
        self.replace_button.setEnabled(conflict.replace_allowed)
        self.replace_button.setProperty("class", "primaryAction")
        self.replace_button.clicked.connect(lambda: self._choose("replace"))
        row.addWidget(self.replace_button)
        layout.addLayout(row)
        self._start_preview("source", conflict.source)
        self._start_preview("target", conflict.target)

    def _preview_card(self, role: str, title: str, path: Path) -> QFrame:
        card = QFrame()
        card.setObjectName("conflictPreviewCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 9, 10, 10)
        card_layout.setSpacing(5)
        title_label = QLabel()
        title_label.setObjectName(f"conflict_{role}_name")
        title_label.setProperty("previewTitle", True)
        title_label.setTextFormat(Qt.TextFormat.PlainText)
        title_label.setText(QFontMetrics(title_label.font()).elidedText(
            f"{title}：{path.name}", Qt.TextElideMode.ElideMiddle, 260,
        ))
        title_label.setToolTip(str(path))
        card_layout.addWidget(title_label)
        image_label = _ClickablePreviewLabel("載入預覽…")
        image_label.setObjectName(f"conflict_{role}_preview")
        image_label.setProperty("previewPlaceholder", True)
        image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        image_label.setFixedSize(200, 150)
        image_label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        image_label.setAccessibleName(f"放大比較{title}縮圖")
        image_label.setAccessibleDescription("按 Enter、Space 或點擊開啟高解析度比較預覽")
        image_label.setCursor(Qt.CursorShape.PointingHandCursor)
        image_label.clicked.connect(lambda selected_role=role: self._open_zoom(selected_role))
        image_label.setToolTip(str(path))
        card_layout.addWidget(image_label, 0, Qt.AlignmentFlag.AlignHCenter)
        self._preview_labels[role] = image_label

        metadata_label = QLabel()
        metadata_label.setObjectName(f"conflict_{role}_metadata")
        metadata_label.setTextFormat(Qt.TextFormat.PlainText)
        metadata_label.setWordWrap(True)
        signature = _preview_signature(path)
        if signature is None:
            metadata_label.setText("無法讀取一般檔案資訊")
            image_label.setText("不預覽連結或特殊檔案")
        else:
            size_bytes = signature[1]
            try:
                modified = datetime.fromtimestamp(signature[2] / 1_000_000_000).astimezone().strftime("%Y-%m-%d %H:%M:%S")
            except (OSError, OverflowError, ValueError):
                modified = "無法讀取"
            metadata_label.setText(f"大小：{_format_file_size(size_bytes)}\n修改：{modified}")
            metadata_label.setToolTip(f"精確大小：{size_bytes:,} bytes\n完整路徑：{path}")
        card_layout.addWidget(metadata_label)
        return card

    def _start_preview(self, role: str, path: Path) -> None:
        signature = _preview_signature(path)
        if signature is None:
            return
        expected = self.conflict.guards.get(path)
        if expected is not None and tuple(expected[:6]) != signature:
            self._preview_labels[role].setText("檔案已變更，無法顯示預覽")
            return
        cancel = Event()
        task = _ConflictPreviewTask(self._preview_generation, role, path, signature, cancel)
        task.signals.result.connect(self._on_preview_ready)
        self._preview_cancels[role] = cancel
        self._preview_tasks[role] = task
        _CONFLICT_PREVIEW_TASKS.submit(task)

    @Slot(int, str, str, object, object)
    def _on_preview_ready(self, generation: int, role: str, path_text: str, signature: object, image: object) -> None:
        if generation != self._preview_generation:
            return
        cancel = self._preview_cancels.get(role)
        label = self._preview_labels.get(role)
        if cancel is None or label is None or cancel.is_set():
            return
        path = Path(path_text)
        current = _preview_signature(path)
        expected = self.conflict.guards.get(path)
        if current is None or current != signature or (expected is not None and tuple(expected[:6]) != current):
            label.setText("檔案已變更，無法顯示預覽")
            return
        if not isinstance(image, QImage) or image.isNull():
            label.setText("無法預覽")
            return
        label.setProperty("previewPlaceholder", False)
        pixmap = QPixmap.fromImage(image).scaled(
            label.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
        )
        label.setPixmap(pixmap)

    def _cancel_previews(self) -> None:
        for cancel in self._preview_cancels.values():
            cancel.set()

    def done(self, result: int) -> None:
        if self._zoom_dialog is not None and self._zoom_dialog.isVisible():
            self._zoom_dialog.reject()
        self._cancel_previews()
        super().done(result)

    def _open_zoom(self, role: str) -> None:
        if self._zoom_dialog is not None:
            return
        from .conflict_zoom import ConflictZoomDialog

        dialog = ConflictZoomDialog(
            self.conflict, self.apply_all.isChecked(), initial_role=role, parent=self,
        )
        self._zoom_dialog = dialog
        try:
            result = dialog.exec()
            self.apply_all.setChecked(dialog.apply_all.isChecked())
            if result == QDialog.DialogCode.Accepted and dialog.decision is not None:
                self._choose(dialog.decision.action, apply_all=dialog.decision.apply_all)
        finally:
            self._zoom_dialog = None
            dialog.deleteLater()

    def _choose(self, action: str, *, apply_all: bool | None = None) -> None:
        if self.decision is not None:
            return
        self.decision = ConflictDecision(action, self.apply_all.isChecked() if apply_all is None else apply_all)
        self.accept()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self.cancel_button.setFocus)


def _format_file_size(value: int) -> str:
    amount = float(max(0, value))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
