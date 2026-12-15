"""Read-only PDF and video viewing, with explicit external application handoff."""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QFontMetrics, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QPushButton, QSizePolicy, QSlider, QSpinBox, QToolButton, QVBoxLayout,
    QWidget,
)

from .wheel_steps import WheelSteps
from .external_apps import ExternalAppError, launch_potplayer, launch_readall


def _button(text, callback, layout):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(callback)
    layout.addWidget(button)
    return button


def _tool_button(text, callback, layout, *, tooltip=None, name=None):
    button = QToolButton()
    button.setText(text)
    button.setToolTip(tooltip or text)
    button.setAccessibleName(name or text)
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    button.clicked.connect(callback)
    layout.addWidget(button)
    return button


def _shortcut(owner, key, callback):
    shortcut = QShortcut(QKeySequence(key), owner)
    shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
    shortcut.activated.connect(callback)
    return shortcut


class PreviewDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("see_preview")
        self.setStyleSheet(_VIEWER_QSS)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.resize(1100, 800)
        self.setMinimumSize(800, 600)
        self.path: Path | None = None
        self.status = _ElidedStatusLabel()
        self.status.setObjectName("StatusLabel")
        self.status.setWordWrap(False)
        self.status.setMinimumWidth(0)
        self.status.setMaximumWidth(230)
        self.status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(0, 0, 0, 0)
        self.root_layout.setSpacing(0)
        self.header = QWidget(self)
        self.header.setObjectName("HeaderBar")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(12, 4, 12, 4)
        header_layout.setSpacing(8)
        self.file_badge = QLabel()
        self.file_badge.setObjectName("FileBadge")
        self.file_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_layout.addWidget(self.file_badge)
        self.file_title = _ElidedLabel()
        self.file_title.setObjectName("FileNameLabel")
        self.file_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        header_layout.addWidget(self.file_title, 1)
        header_layout.addWidget(self.status)
        self.more_menu = QMenu(self)
        self.more_button = QToolButton()
        self.more_button.setObjectName("MoreButton")
        self.more_button.setText("更多")
        self.more_button.setToolTip("其他工具與次要功能")
        self.more_button.setAccessibleName("更多工具")
        self.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.more_button.setMenu(self.more_menu)
        self.more_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        header_layout.addWidget(self.more_button)
        self.fullscreen_button = QToolButton()
        self.fullscreen_button.setText("全螢幕")
        self.fullscreen_button.setToolTip("全螢幕檢視 (F11)")
        self.fullscreen_button.setAccessibleName("全螢幕檢視")
        self.fullscreen_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.fullscreen_button.clicked.connect(self.toggle_fullscreen)
        header_layout.addWidget(self.fullscreen_button)
        self.close_button = QToolButton()
        self.close_button.setText("✕")
        self.close_button.setToolTip("關閉 (Esc)")
        self.close_button.setAccessibleName("關閉檢視器")
        self.close_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.close_button.clicked.connect(self.close)
        header_layout.addWidget(self.close_button)
        self.root_layout.addWidget(self.header)
        _shortcut(self, "F11", self.toggle_fullscreen)

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self.fullscreen_button.setText("全螢幕")
            self.fullscreen_button.setToolTip("全螢幕檢視 (F11)")
            self.fullscreen_button.setAccessibleName("全螢幕檢視")
        else:
            self.showFullScreen()
            self.fullscreen_button.setText("退出全螢幕")
            self.fullscreen_button.setToolTip("退出全螢幕 (F11)")
            self.fullscreen_button.setAccessibleName("退出全螢幕")

    def reject(self):
        if self.isFullScreen():
            self.toggle_fullscreen()
        else:
            super().reject()

    def reveal(self):
        self.show()
        self.raise_()
        self.activateWindow()

    def set_file_info(self, path: Path, badge: str):
        self.file_badge.setText(badge)
        self.file_title.set_full_text(path.name)
        self.file_title.setToolTip(str(path))
        self.setWindowTitle(f"{path.name} — SEE {badge}")

    def add_content(self, widget: QWidget):
        widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.root_layout.addWidget(widget, 1)

    def add_footer(self, footer: QWidget):
        footer.setObjectName("FooterBar")
        self.root_layout.addWidget(footer)

    def handoff(self, launcher):
        if self.path is None:
            return False
        try:
            launcher(self.path)
            self.status.setText("已交給外部程式開啟。")
            return True
        except ExternalAppError as exc:
            self.status.setText(str(exc))
            return False


class _ElidedLabel(QLabel):
    """A resize-aware filename label; its tooltip retains the complete path."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._full_text = ""

    def set_full_text(self, text: str):
        self._full_text = text
        self.setToolTip(text)
        self._refresh_text()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_text()

    def _refresh_text(self):
        width = max(0, self.contentsRect().width())
        QLabel.setText(self, QFontMetrics(self.font()).elidedText(
            self._full_text, Qt.TextElideMode.ElideMiddle, width,
        ))


class _ElidedStatusLabel(QLabel):
    """Keep full status text available while eliding it in the header."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self._full_text = ""

    def setText(self, text):
        self._full_text = str(text)
        self.setToolTip(self._full_text)
        self.setAccessibleDescription(self._full_text)
        self._refresh_text()

    def text(self):
        return self._full_text

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._refresh_text()

    def _refresh_text(self):
        width = max(0, self.contentsRect().width())
        QLabel.setText(self, QFontMetrics(self.font()).elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, width,
        ))


_VIEWER_QSS = """
QDialog#see_preview { background-color: #121315; color: #D4D7DC; font-family: 'Microsoft JhengHei UI'; font-size: 10pt; }
QWidget#HeaderBar, QWidget#FooterBar { background-color: #181A1D; }
QWidget#HeaderBar { border-bottom: 1px solid #23272D; min-height: 38px; max-height: 42px; }
QWidget#FooterBar { border-top: 1px solid #23272D; }
QLabel#FileNameLabel { color: #F1F5F9; font-weight: 500; background: transparent; }
QLabel#FileBadge { background-color: #23272D; color: #38BDF8; border-radius: 4px; padding: 2px 6px; font-size: 9pt; font-weight: bold; }
QLabel#StatusLabel, QLabel#TimeLabel { color: #94A3B8; font-size: 9pt; background: transparent; }
QToolButton { background-color: #23272D; color: #E2E8F0; border: 1px solid #2C323B; border-radius: 5px; padding: 3px 8px; min-height: 24px; }
QToolButton:hover { background-color: #2C323B; color: #FFFFFF; border-color: #38BDF8; }
QToolButton:pressed { background-color: #1A1D22; border-color: #0284C7; }
QToolButton:focus { border-color: #38BDF8; outline: none; }
QToolButton:disabled { background-color: #16181B; color: #475569; border-color: #1E2227; }
QLineEdit, QSpinBox, QComboBox { background-color: #121315; color: #F1F5F9; border: 1px solid #2C323B; border-radius: 5px; padding: 3px 6px; selection-background-color: #0284C7; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: #38BDF8; }
QMenu { background-color: #181A1D; color: #E2E8F0; border: 1px solid #2C323B; padding: 4px; }
QMenu::item { padding: 6px 20px 6px 12px; border-radius: 4px; }
QMenu::item:selected { background-color: #23272D; color: #38BDF8; }
QMenu::separator { height: 1px; background-color: #23272D; margin: 4px 6px; }
QSlider::groove:horizontal { height: 4px; background: #23272F; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #0284C7; border-radius: 2px; }
QSlider::handle:horizontal { background: #CBD5E1; width: 12px; margin-top: -4px; margin-bottom: -4px; border-radius: 6px; }
QSlider::handle:horizontal:hover { background: #38BDF8; }
QFrame#ControlSeparator { color: #2C323B; max-width: 1px; }
"""


class PdfViewer(PreviewDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        from PySide6.QtPdf import QPdfDocument
        from PySide6.QtPdfWidgets import QPdfView
        self.document = QPdfDocument(self)
        self._navigation_serial = 0
        self.view = QPdfView(self)
        self._zoom_wheel = WheelSteps()
        self.view.viewport().installEventFilter(self)
        self.view.setDocument(self.document)
        self.view.setPageMode(QPdfView.PageMode.MultiPage)
        self.view.setZoomMode(QPdfView.ZoomMode.FitInView)
        self.add_content(self.view)

        self.password_bar = QWidget(self)
        self.password_bar.setObjectName("PasswordBar")
        password_bar = QHBoxLayout(self.password_bar)
        password_bar.setContentsMargins(12, 6, 12, 6)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setPlaceholderText("此 PDF 需要密碼")
        self.password.setAccessibleName("PDF 密碼")
        self.password.returnPressed.connect(self.unlock)
        password_bar.addWidget(self.password)
        self.unlock_button = _button("開啟", self.unlock, password_bar)
        self.root_layout.addWidget(self.password_bar)

        footer = QWidget(self)
        bar = QHBoxLayout(footer)
        bar.setContentsMargins(12, 8, 12, 8)
        bar.setSpacing(6)
        self.previous_button = _tool_button("上一頁", lambda: self.go_page(self.page.value()-1), bar)
        self.page = QSpinBox()
        self.page.setRange(1, 1)
        self.page.setToolTip("輸入頁碼")
        self.page.setAccessibleName("PDF 頁碼")
        self.page.setFixedWidth(74)
        self.page.valueChanged.connect(self.go_page)
        bar.addWidget(self.page)
        self.page_count = QLabel("/ 0")
        self.page_count.setAccessibleName("PDF 總頁數")
        bar.addWidget(self.page_count)
        self.next_button = _tool_button("下一頁", lambda: self.go_page(self.page.value()+1), bar)
        self._add_separator(bar)
        _tool_button("−", lambda: self.zoom_by(0.8), bar, tooltip="縮小（Ctrl＋滾輪）", name="縮小")
        self.zoom_mode = QComboBox()
        self.zoom_mode.addItem("整頁", QPdfView.ZoomMode.FitInView)
        self.zoom_mode.addItem("適寬", QPdfView.ZoomMode.FitToWidth)
        self.zoom_mode.addItem("自訂", QPdfView.ZoomMode.Custom)
        self.zoom_mode.setToolTip("頁面縮放方式")
        self.zoom_mode.setAccessibleName("頁面縮放方式")
        self.zoom_mode.setFixedWidth(82)
        self.zoom_mode.currentIndexChanged.connect(self._zoom_mode_changed)
        bar.addWidget(self.zoom_mode)
        _tool_button("+", lambda: self.zoom_by(1.25), bar, tooltip="放大（Ctrl＋滾輪）", name="放大")
        bar.addStretch(1)
        self.add_footer(footer)
        self.document.statusChanged.connect(self.document_status)
        self.view.pageNavigator().currentPageChanged.connect(self.page_changed)
        _shortcut(self, "+", lambda: self.zoom_by(1.25))
        _shortcut(self, "Shift+=", lambda: self.zoom_by(1.25))
        _shortcut(self, "-", lambda: self.zoom_by(0.8))
        _shortcut(self, "PgDown", lambda: self.go_page(self.page.value()+1))
        _shortcut(self, "PgUp", lambda: self.go_page(self.page.value()-1))
        self.password.setVisible(False)
        self.unlock_button.setVisible(False)
        self.password_bar.setVisible(False)
        self.more_menu.addAction("用 READALL 開啟", lambda: self.handoff(launch_readall))
        self.print_button = _tool_button("列印", self.print_document, bar, tooltip="列印（Ctrl+P）；同一畫面即時預覽")
        from .printing import print_icon
        self.print_button.setIcon(print_icon())
        _shortcut(self, "Ctrl+P", self.print_document)
        _shortcut(self, "Ctrl+Shift+P", self.preview_document)
        self.more_menu.addAction("預覽列印…（Ctrl+Shift+P）", self.preview_document)

    def print_document(self):
        from .printing import show_print_dialog
        if self.path is not None:
            show_print_dialog([self.path], self, password=self.document.password())

    def preview_document(self):
        from .printing import show_print_preview
        if self.path is not None:
            show_print_preview([self.path], self, password=self.document.password())

    @staticmethod
    def _add_separator(layout):
        separator = QFrame()
        separator.setObjectName("ControlSeparator")
        separator.setFrameShape(QFrame.Shape.VLine)
        separator.setFrameShadow(QFrame.Shadow.Plain)
        layout.addWidget(separator)

    def _zoom_mode_changed(self, index):
        if index == 0:
            self.view.setZoomMode(self.view.ZoomMode.FitInView)
        elif index == 1:
            self.view.setZoomMode(self.view.ZoomMode.FitToWidth)
        # Index 2 means the current manual/custom zoom; leave it untouched.

    def open_path(self, path: Path):
        self._navigation_serial += 1
        self.document.close()
        self.document.setPassword("")
        self.password.clear()
        self.path = Path(path).resolve()
        self.set_file_info(self.path, "PDF")
        self.view.setZoomMode(self.view.ZoomMode.FitInView)
        self.zoom_mode.setCurrentIndex(0)
        self.status.setText("正在開啟 PDF…")
        self.document.load(str(self.path))
        self.document_status(self.document.status())
        if self.document.pageCount():
            self.go_page(1)
        self.reveal()

    def document_status(self, state):
        from PySide6.QtPdf import QPdfDocument
        ready = state == QPdfDocument.Status.Ready
        count = self.document.pageCount() if ready else 0
        self.page.blockSignals(True)
        self.page.setRange(1, max(1, count))
        self.page.blockSignals(False)
        self.page.setEnabled(ready and count > 0)
        self.previous_button.setEnabled(ready and count > 0)
        self.next_button.setEnabled(ready and count > 0)
        self.page_count.setText(f"/ {count}")
        needs_password = self.document.error() == QPdfDocument.Error.IncorrectPassword
        self.password.setVisible(needs_password)
        self.unlock_button.setVisible(needs_password)
        self.password_bar.setVisible(needs_password)
        if ready:
            self.status.setText("滾輪捲動 · Ctrl＋滾輪／+/− 縮放")
            self.password.clear()
            if count:
                self.go_page(1)
        elif needs_password:
            self.status.setText("PDF 已加密，請輸入密碼；密碼不會儲存。")
        elif state == QPdfDocument.Status.Error:
            self.status.setText(f"無法顯示這份 PDF（{self.document.error().name}），可嘗試用 READALL 開啟。")

    def unlock(self):
        if self.path is not None:
            password = self.password.text()
            self.document.close()
            self.document.setPassword(password)
            self.document.load(str(self.path))
            self.document_status(self.document.status())

    def go_page(self, page):
        count = self.document.pageCount()
        if count:
            self.view.pageNavigator().jump(max(0, min(count-1, page-1)), QPointF())

    def page_changed(self, page):
        self.page.blockSignals(True)
        self.page.setValue(page+1)
        self.page.blockSignals(False)

    def eventFilter(self, obj, event):
        if obj is self.view.viewport():
            if event.type() == QEvent.Type.Wheel:
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    steps = self._zoom_wheel.feed(event, active=bool(self.document.pageCount()))
                    if steps:
                        self.zoom_by(1.25 ** (-steps))
                    event.accept()
                    return True
                self._zoom_wheel.reset()
            if event.type() == QEvent.Type.NativeGesture and event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self.zoom_by(max(0.01, 1.0 + event.value()))
                event.accept()
                return True
        return super().eventFilter(obj, event)

    def zoom_by(self, factor):
        if self.document.pageCount():
            navigator = self.view.pageNavigator()
            page, location = navigator.currentPage(), navigator.currentLocation()
            current = self.view.zoomFactor()
            zoom = max(0.1, min(8.0, current*factor))
            self.view.setZoomMode(self.view.ZoomMode.Custom)
            self.zoom_mode.setCurrentIndex(2)
            self.view.setZoomFactor(zoom)
            navigator.jump(page, location, zoom)
            self._navigation_serial += 1
            serial = self._navigation_serial
            def restore():
                if serial == self._navigation_serial and self.document.pageCount() > page:
                    navigator.jump(page, location, zoom)
            # QPdfView recalculates its multipage scroll layout on the next turn.
            QTimer.singleShot(0, restore)

    def hideEvent(self, event):
        self._zoom_wheel.reset()
        self._navigation_serial += 1
        self.document.close()
        self.document.setPassword("")
        self.password.clear()
        super().hideEvent(event)


def time_text(milliseconds: int) -> str:
    seconds = max(0, milliseconds // 1000)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


class VideoViewer(PreviewDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
        from PySide6.QtMultimediaWidgets import QVideoWidget
        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.5)
        self.player.setAudioOutput(self.audio)
        self.video = QVideoWidget(self)
        self.player.setVideoOutput(self.video)
        self.add_content(self.video)
        self.seek = QSlider(Qt.Orientation.Horizontal)
        self.seek.setRange(0, 10000)
        self.seek.setEnabled(False)
        self.seek.setToolTip("影片播放位置；方向鍵可微調")
        self.seek.setAccessibleName("影片播放位置")
        self.seek.sliderReleased.connect(self.seek_to_slider)
        self.seek.valueChanged.connect(self.seek_value_changed)
        footer = QWidget(self)
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(12, 6, 12, 8)
        footer_layout.setSpacing(4)
        footer_layout.addWidget(self.seek)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.play_button = _tool_button("暫停", self.toggle_play, bar, tooltip="播放或暫停 (Space)", name="播放或暫停")
        self.clock = QLabel("00:00 / 00:00")
        self.clock.setObjectName("TimeLabel")
        self.clock.setAccessibleName("目前時間與片長")
        bar.addWidget(self.clock)
        bar.addStretch()
        self.volume_label = QLabel("音量")
        self.volume_label.setObjectName("TimeLabel")
        bar.addWidget(self.volume_label)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(50)
        self.volume.setMaximumWidth(120)
        self.volume.setToolTip("音量")
        self.volume.setAccessibleName("音量")
        self.volume.valueChanged.connect(lambda value: self.audio.setVolume(value/100))
        bar.addWidget(self.volume)
        self.speed = QComboBox(self)
        for value in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
            self.speed.addItem(f"{value:g}×", value)
        self.speed.setCurrentIndex(2)
        self.speed.currentIndexChanged.connect(lambda _: self.player.setPlaybackRate(self.speed.currentData()))
        self.speed.hide()  # Compatibility backing control; exposed in the More menu.
        speed_menu = self.more_menu.addMenu("播放速度")
        self._speed_actions = []
        for index in range(self.speed.count()):
            action = speed_menu.addAction(self.speed.itemText(index))
            action.setCheckable(True)
            action.setChecked(index == self.speed.currentIndex())
            action.triggered.connect(lambda checked=False, i=index: self._select_speed(i))
            self._speed_actions.append(action)
        self.speed.currentIndexChanged.connect(self._sync_speed_actions)
        self.more_menu.addSeparator()
        self.more_menu.addAction("後退 5 秒", lambda: self.skip(-5000))
        self.more_menu.addAction("前進 5 秒", lambda: self.skip(5000))
        self.more_menu.addAction("用 PotPlayer 播放", self.open_potplayer)

        footer_layout.addLayout(bar)
        self.add_footer(footer)
        self.hdr_button = QToolButton()
        self.hdr_button.setText("HDR 顯示")
        self.hdr_button.setToolTip("以原生 HDR 視窗顯示這段影片")
        self.hdr_button.setAccessibleName("HDR 顯示")
        self.hdr_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.hdr_button.clicked.connect(self.open_native_hdr)
        self.header.layout().insertWidget(2, self.hdr_button)
        self.hdr_button.hide()
        self.player.durationChanged.connect(self.update_position)
        self.player.positionChanged.connect(self.update_position)
        self.player.seekableChanged.connect(self.seek.setEnabled)
        self.player.playbackStateChanged.connect(self.update_play_state)
        self.player.errorOccurred.connect(self.playback_error)
        self.video.videoSink().videoFrameChanged.connect(self.frame_format_changed)
        self._hdr_noted = False
        _shortcut(self, "Space", self.toggle_play)
        _shortcut(self, "Left", lambda: self.skip(-5000))
        _shortcut(self, "Right", lambda: self.skip(5000))

    def _select_speed(self, index):
        self.speed.setCurrentIndex(index)
        self._sync_speed_actions(index)

    def _sync_speed_actions(self, index):
        for action_index, action in enumerate(self._speed_actions):
            action.setChecked(action_index == index)

    def open_path(self, path: Path):
        self.player.stop()
        self.player.setSource(QUrl())
        self.path = Path(path).resolve()
        self._hdr_noted = False
        badge = self.path.suffix.lstrip(".").upper() or "影片"
        self.set_file_info(self.path, badge[:5])
        self.hdr_button.hide()
        self.status.setText("Space 播放/暫停 · ← → 跳轉")
        self.seek.setValue(0)
        self.seek.setEnabled(False)
        self.reveal()
        if not self.path.is_file():
            self.path = None
            self.status.setText("影片已移動或不存在。")
            return
        self.player.setSource(QUrl.fromLocalFile(str(self.path)))
        self.player.setPlaybackRate(self.speed.currentData())
        self.player.play()

    def frame_format_changed(self, frame):
        if self._hdr_noted or not frame.isValid():
            return
        from PySide6.QtMultimedia import QVideoFrameFormat
        transfer = frame.surfaceFormat().colorTransfer()
        if transfer in (QVideoFrameFormat.ColorTransfer.ColorTransfer_ST2084,
                        QVideoFrameFormat.ColorTransfer.ColorTransfer_STD_B67):
            self._hdr_noted = True
            self.hdr_button.show()
            from .native_hdr import hdr_availability
            info, reason = hdr_availability(self.screen(), self)
            self.status.setText("HDR 影片 · " + (reason or "可開啟 HDR 顯示"))

    def open_native_hdr(self):
        owner = self.parentWidget()
        if self.path is not None and owner is not None and hasattr(owner, "open_native_hdr"):
            if owner.open_native_hdr(self.path):
                self.player.pause()

    def toggle_play(self):
        from PySide6.QtMultimedia import QMediaPlayer
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        elif not self.player.source().isEmpty():
            self.player.play()

    def update_play_state(self, state):
        from PySide6.QtMultimedia import QMediaPlayer
        self.play_button.setText("暫停" if state == QMediaPlayer.PlaybackState.PlayingState else "播放")

    def update_position(self, *args):
        duration = self.player.duration()
        position = self.player.position()
        self.clock.setText(f"{time_text(position)} / {time_text(duration)}")
        if not self.seek.isSliderDown():
            self.seek.blockSignals(True)
            self.seek.setValue(int(position*10000/duration) if duration else 0)
            self.seek.blockSignals(False)

    def seek_value_changed(self, value):
        # Groove clicks and keyboard steps do not emit sliderReleased.
        # Dragging is applied on release; position feedback blocks signals.
        if not self.seek.isSliderDown():
            self.seek_to_slider()

    def seek_to_slider(self):
        if self.player.isSeekable() and self.player.duration() > 0:
            self.player.setPosition(int(self.seek.value()*self.player.duration()/10000))

    def skip(self, milliseconds):
        if self.player.isSeekable():
            self.player.setPosition(max(0, min(self.player.duration(), self.player.position()+milliseconds)))

    def playback_error(self, error, message):
        self.status.setText(f"無法播放這個影片：{message}。可按「用 PotPlayer 播放」。")

    def open_potplayer(self):
        if self.handoff(launch_potplayer):
            self.player.pause()

    def hideEvent(self, event):
        self.player.stop()
        self.player.setSource(QUrl())
        super().hideEvent(event)
