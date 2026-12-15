"""Small staged preferences dialog for browsing and image viewing."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QSlider,
    QSpinBox,
    QVBoxLayout,
)

from .viewer_state import ViewerState


_PREFERENCES_QSS = """
QDialog#PreferencesDialog { background-color: #121315; color: #D4D7DC; font-family: 'Microsoft JhengHei UI'; font-size: 10pt; }
QGroupBox { background-color: #181A1D; border: 1px solid #2A2D32; border-radius: 5px; margin-top: 12px; padding: 12px 10px 10px; font-weight: 600; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; color: #D4D7DC; }
QLabel { color: #D4D7DC; background: transparent; }
QLabel#PreferencesError { color: #FCA5A5; }
QCheckBox { spacing: 7px; }
QComboBox, QSpinBox { background-color: #121315; color: #D4D7DC; border: 1px solid #3A4049; border-radius: 4px; padding: 4px 7px; min-height: 24px; }
QComboBox:focus, QSpinBox:focus { border-color: #38BDF8; }
QComboBox QAbstractItemView { background-color: #181A1D; color: #D4D7DC; selection-background-color: #25313D; selection-color: #7DD3FC; }
QSlider::groove:horizontal { height: 4px; background: #2A2E35; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #0284C7; border-radius: 2px; }
QSlider::handle:horizontal { background: #CBD5E1; width: 12px; margin: -4px 0; border-radius: 6px; }
QSlider::handle:horizontal:hover { background: #38BDF8; }
QPushButton { background-color: #25292F; color: #E2E8F0; border: 1px solid #3A4049; border-radius: 5px; padding: 5px 14px; min-width: 72px; }
QPushButton:hover { background-color: #303640; border-color: #38BDF8; }
QPushButton:focus { border-color: #38BDF8; }
"""


class PreferencesDialog(QDialog):
    """Edit a copy of the current preferences; persistence is supplied by the caller."""

    def __init__(self, thumb_size: int, details_visible: bool, viewer_state: ViewerState, parent=None):
        super().__init__(parent)
        self.setObjectName("PreferencesDialog")
        self.setWindowTitle("SEE 設定")
        self.setModal(True)
        self.setStyleSheet(_PREFERENCES_QSS)
        self.setSizeGripEnabled(True)
        self.setMinimumSize(500, 360)
        self.resize(560, 430)
        self._viewer_state = ViewerState.from_settings(viewer_state.settings())
        self._save_callback: Callable[[dict[str, object]], bool] | None = None
        self._saved = False

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 12)
        root.setSpacing(10)

        browse_group = QGroupBox("瀏覽", self)
        browse_form = QFormLayout(browse_group)
        browse_form.setContentsMargins(12, 16, 12, 12)
        browse_form.setHorizontalSpacing(14)
        browse_form.setVerticalSpacing(12)
        size_row = QHBoxLayout()
        self.thumb_slider = QSlider(Qt.Orientation.Horizontal, browse_group)
        self.thumb_slider.setObjectName("thumb_size_slider")
        self.thumb_slider.setRange(96, 320)
        self.thumb_slider.setValue(thumb_size)
        self.thumb_slider.setAccessibleName("縮圖尺寸滑桿")
        self.thumb_size = QSpinBox(browse_group)
        self.thumb_size.setObjectName("thumb_size")
        self.thumb_size.setRange(96, 320)
        self.thumb_size.setSuffix(" px")
        self.thumb_size.setValue(thumb_size)
        self.thumb_size.setAccessibleName("縮圖像素大小")
        self.thumb_slider.valueChanged.connect(self.thumb_size.setValue)
        self.thumb_size.valueChanged.connect(self.thumb_slider.setValue)
        size_row.addWidget(self.thumb_slider, 1)
        size_row.addWidget(self.thumb_size)
        browse_form.addRow("縮圖尺寸", size_row)
        self.details_panel_visible = QCheckBox("顯示右側資訊面板", browse_group)
        self.details_panel_visible.setObjectName("details_panel_visible")
        self.details_panel_visible.setAccessibleName("顯示右側資訊面板")
        self.details_panel_visible.setChecked(details_visible)
        browse_form.addRow("資訊面板", self.details_panel_visible)
        root.addWidget(browse_group)

        image_group = QGroupBox("圖片檢視", self)
        image_form = QFormLayout(image_group)
        image_form.setContentsMargins(12, 16, 12, 12)
        image_form.setHorizontalSpacing(14)
        image_form.setVerticalSpacing(12)
        self.viewer_mode = QComboBox(image_group)
        self.viewer_mode.setObjectName("viewer_mode")
        self.viewer_mode.setAccessibleName("圖片預設檢視模式")
        if self._viewer_state.mode == "manual":
            self.viewer_mode.addItem("目前自訂縮放（保留倍率）", "manual")
        for mode, label in (
            ("fit", "配合視窗"),
            ("fit_width", "適合寬度"),
            ("fit_height", "適合高度"),
            ("actual", "原始大小 1:1"),
        ):
            self.viewer_mode.addItem(label, mode)
        index = self.viewer_mode.findData(self._viewer_state.mode)
        if index < 0:
            index = self.viewer_mode.findData("fit")
        self.viewer_mode.setCurrentIndex(index)
        if self._viewer_state.mode == "manual":
            self.viewer_mode.setToolTip("目前正在手動縮放；儲存時保留現有倍率，或選擇其他預設模式。")
        image_form.addRow("開啟相片時的檢視模式", self.viewer_mode)
        self.viewer_zoom_locked = QCheckBox("切換相片時保持目前倍率", image_group)
        self.viewer_zoom_locked.setObjectName("viewer_zoom_locked")
        self.viewer_zoom_locked.setAccessibleName("切換相片時保持目前倍率")
        self.viewer_zoom_locked.setChecked(self._viewer_state.zoom_locked)
        image_form.addRow("縮放", self.viewer_zoom_locked)
        root.addWidget(image_group)

        self.error_label = QLabel(self)
        self.error_label.setObjectName("PreferencesError")
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.hide()
        root.addWidget(self.error_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self.save_button = self.button_box.button(QDialogButtonBox.StandardButton.Save)
        self.save_button.setText("儲存")
        self.save_button.setAccessibleName("儲存設定")
        self.cancel_button = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.cancel_button.setText("取消")
        self.cancel_button.setAccessibleName("取消設定")
        self.button_box.rejected.connect(self.reject)
        self.save_button.clicked.connect(self._save)
        root.addWidget(self.button_box)

    def set_save_callback(self, callback: Callable[[dict[str, object]], bool]) -> None:
        self._save_callback = callback

    def values(self) -> dict[str, object]:
        mode = self.viewer_mode.currentData()
        zoom = 1.0 if mode == "actual" else self._viewer_state.physical_zoom
        return {
            "thumb_size": self.thumb_size.value(),
            "details_panel_visible": self.details_panel_visible.isChecked(),
            "viewer_mode": mode,
            "viewer_zoom_locked": self.viewer_zoom_locked.isChecked(),
            "viewer_physical_zoom": zoom,
        }

    def set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))

    def _save(self) -> None:
        if self._save_callback is None:
            self.set_error("無法儲存設定：尚未連接儲存處理程序。")
            return
        if self._save_callback(self.values()):
            self._saved = True
            super().accept()
