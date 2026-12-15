"""Dedicated linear scRGB Qt Quick output; Widgets remain the SDR fallback.

Qt 6.11's per-window HDR request is private API. Never treat the request as
proof: inspect the real swapchain on its render thread before showing media.
"""
from __future__ import annotations

from pathlib import Path
from threading import Event
import os

# Python render callbacks can contend for the GIL while the GUI waits on the
# threaded scenegraph. Keep SEE's Quick scenegraph on the GUI/render thread;
# decoding still runs in a bounded worker. This changes this process only.
os.environ["QSG_RENDER_LOOP"] = "basic"

from PySide6.QtCore import QByteArray, QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QImage, QRhiSwapChain, QRhiTexture
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtQuick import QQuickImageProvider, QQuickView

from .display_hdr import display_for_screen, display_for_window
from .wheel_steps import WheelSteps

WHEEL_COALESCE_MS = 80


def hdr_availability(screen, window=None) -> tuple[dict | None, str]:
    try:
        info = (display_for_window(int(window.winId())) if window is not None else
                display_for_screen(screen.name()) if screen is not None else None)
    except (OSError, AttributeError):
        info = None
    if not info or info.get("hdr_active") is not True:
        name = info.get("name", "目前螢幕") if info else "目前螢幕"
        if info and info.get("hdr_supported") is False:
            return info, f"{name} 不支援 HDR；繼續使用 SDR 相容顯示。"
        return info, f"{name} 尚未啟用 HDR，或無法確認顯示狀態；繼續使用 SDR 相容顯示。"
    if info.get("sdr_white_nits") is None:
        return info, "無法取得 HDR 螢幕的白色亮度設定；繼續使用 SDR 相容顯示。"
    return info, ""


class FloatImageProvider(QQuickImageProvider):
    def __init__(self):
        super().__init__(QQuickImageProvider.ImageType.Image)
        self.image = QImage()

    def requestImage(self, identifier, size, requested_size):
        # Image requests run synchronously on the GUI thread. No 8-bit pixmap
        # conversion, resizing, or QPainter step is allowed in this path.
        if size is not None:
            size.setWidth(self.image.width())
            size.setHeight(self.image.height())
        return self.image


class DecodeSignals(QObject):
    ready = Signal(object, dict, str)


class PhotoDecode(QRunnable):
    def __init__(self, path: Path, white_scale: float):
        super().__init__()
        self.path, self.white_scale = path, white_scale
        self.cancelled = Event()
        self.signals = DecodeSignals()

    def run(self):
        if self.cancelled.is_set():
            return
        try:
            from .hdr_photo import decode_hdr_photo
            image, details = decode_hdr_photo(self.path, max_edge=4096, white_scale=self.white_scale)
            if not self.cancelled.is_set():
                self.signals.ready.emit(image, details, "")
        except Exception as exc:
            self.signals.ready.emit(None, {}, str(exc))


class NativeHdrView(QQuickView):
    failed = Signal(str)
    renderChecked = Signal(dict)
    navigateRequested = Signal(int)
    wheelNavigateRequested = Signal(int)  # merged wheel steps; stops at first/last photo

    def __init__(self, screen=None):
        super().__init__()
        self.path = None
        self.details = {}
        self.render_evidence = {}
        self._last_render = None
        self._active = False
        self._job = None
        self._generation = 0
        self._is_video = False
        self._opened_screen = ""
        self._white_nits = None
        self.decode_pool = QThreadPool(self)
        self.decode_pool.setMaxThreadCount(1)
        # One wheel detent = one photo.  Detents arriving within WHEEL_COALESCE_MS
        # of each other are merged so a fast spin loads only the final photo.
        self._wheel = WheelSteps()
        self._zoom_wheel = WheelSteps()
        self._wheel_control = False
        self._wheel_pending = 0
        self._wheel_timer = QTimer(self)
        self._wheel_timer.setSingleShot(True)
        self._wheel_timer.setInterval(WHEEL_COALESCE_MS)
        self._wheel_timer.timeout.connect(self._flush_wheel)
        if screen is not None:
            self.setScreen(screen)
        self.setProperty("_qt_sg_hdr_format", QByteArray(b"scrgb"))
        self.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.resize(1200, 800)
        if screen is not None:
            center = screen.availableGeometry().center()
            self.setPosition(center.x() - self.width() // 2, center.y() - self.height() // 2)
        self.provider = FloatImageProvider()
        self.engine().addImageProvider("hdr", self.provider)
        self.setSource(QUrl.fromLocalFile(str(Path(__file__).with_name("native_hdr.qml"))))
        self.player = self.rootObject().findChild(QMediaPlayer, "hdrPlayer") if self.rootObject() else None
        self.renderChecked.connect(self._render_checked, Qt.ConnectionType.QueuedConnection)
        self.beforeRendering.connect(self._check_render_thread, Qt.ConnectionType.DirectConnection)
        self.sceneGraphError.connect(lambda error, message: self._fail(f"HDR 顯示初始化失敗：{message}"))
        self.visibleChanged.connect(self._visibility_changed)
        self.screenChanged.connect(lambda _: self._check_display())
        self.monitor = QTimer(self)
        self.monitor.setInterval(1000)
        self.monitor.timeout.connect(self._check_display)
        self.timeout = QTimer(self)
        self.timeout.setSingleShot(True)
        self.timeout.setInterval(10000)
        self.timeout.timeout.connect(lambda: self._fail("無法確認 HDR 輸出；請使用 SDR 相容顯示。"))
        if self.player is not None:
            self.player.errorOccurred.connect(lambda error, message: self._fail(f"HDR 影片無法播放：{message}"))

    def open_path(self, path: Path, *, video: bool = False) -> bool:
        info, reason = hdr_availability(self.screen(), self)
        if reason:
            self.failed.emit(reason)
            return False
        if self.status() != QQuickView.Status.Ready or self.player is None:
            self.failed.emit("HDR 檢視器無法初始化；請使用 SDR 相容顯示。")
            return False
        self._stop()
        self.path = Path(path).resolve()
        if not self.path.is_file():
            self.failed.emit("檔案已移動或不存在。")
            return False
        self._active = True
        self._opened_screen = info["gdi_name"]
        self._white_nits = info["sdr_white_nits"]
        self._is_video = video
        self._last_render = None
        self.render_evidence = {}
        self.rootObject().setProperty("videoMode", video)
        self.rootObject().setProperty("ready", False)
        self.rootObject().setProperty("note", "正在確認 HDR 輸出…")
        self.setTitle(f"{self.path.name} — SEE HDR")
        self.monitor.start()
        self.timeout.start()
        self.show()
        self.requestActivate()
        self.update()
        if not video:
            generation = self._generation
            self._job = PhotoDecode(self.path, info["sdr_white_nits"] / 80.0)
            # Keep callbacks on the GUI thread, including when a window closes
            # before its worker finishes. The job owns its signals until done.
            self._job.signals.ready.connect(self._photo_ready, Qt.ConnectionType.QueuedConnection)
            self._job.signals.setProperty("generation", generation)
            self.decode_pool.start(self._job)
        return True

    def _check_render_thread(self):
        try:
            chain, rhi = self.swapChain(), self.rhi()
            if chain is None or rhi is None:
                return
            evidence = {"swapchain": chain.format().name,
                        "float_texture": rhi.isTextureFormatSupported(QRhiTexture.Format.RGBA16F),
                        "scrgb_supported": chain.isFormatSupported(QRhiSwapChain.Format.HDRExtendedSrgbLinear)}
        except Exception as exc:
            evidence = {"error": str(exc)}
        if evidence != self._last_render:
            self._last_render = evidence
            self.renderChecked.emit(evidence)

    @Slot(dict)
    def _render_checked(self, evidence):
        self.render_evidence = evidence
        if not self._active:
            return
        if (evidence.get("swapchain") != "HDRExtendedSrgbLinear"
                or not evidence.get("float_texture") or not evidence.get("scrgb_supported")):
            self._fail("顯示裝置未提供 scRGB HDR 輸出；繼續使用 SDR 相容顯示。")
            return
        self.timeout.stop()
        if self._is_video:
            if self.player.source().isEmpty():
                self.rootObject().setProperty("ready", True)
                self.rootObject().setProperty("note", "HDR · scRGB · 空白鍵暫停 · ← → 跳 5 秒 · Esc 關閉")
                self.player.setSource(QUrl.fromLocalFile(str(self.path)))
                self.player.play()
        elif not self.provider.image.isNull():
            self._show_photo()

    @Slot(object, dict, str)
    def _photo_ready(self, image, details, error):
        sender = self.sender()
        if not self._active or sender is None or sender.property("generation") != self._generation:
            return
        if error or image is None or image.isNull():
            self._fail(f"這張照片暫時無法重建 HDR：{error}。繼續使用 SDR 相容顯示。")
            return
        self.provider.image = image
        self.details = details
        if self.render_evidence.get("swapchain") == "HDRExtendedSrgbLinear":
            self._show_photo()

    def _show_photo(self):
        self.rootObject().setProperty("photoSource", f"image://hdr/photo{self._generation}")
        self.rootObject().setProperty("ready", True)
        self.rootObject().setProperty("note", "HDR · Apple 增益圖 · scRGB · Ctrl＋滾輪／+ / − 縮放 · F 適合視窗 · Esc 關閉")

    def _check_display(self):
        if not self._active:
            return
        info, reason = hdr_availability(self.screen(), self)
        if not reason and (info.get("gdi_name") != self._opened_screen or info.get("sdr_white_nits") != self._white_nits):
            reason = "已切換螢幕，請重新開啟 HDR 顯示以套用該螢幕亮度。"
        if reason:
            self._fail(reason)

    def _visibility_changed(self, visible):
        if not visible:
            self._stop()

    def _flush_wheel(self):
        offset, self._wheel_pending = self._wheel_pending, 0
        if offset and self._active and not self._is_video:
            self.wheelNavigateRequested.emit(offset)

    def _stop(self):
        self._active = False
        self._wheel.reset()
        self._zoom_wheel.reset()
        self._wheel_control = False
        self._wheel_pending = 0
        self._wheel_timer.stop()
        self._generation += 1
        self.monitor.stop()
        self.timeout.stop()
        if self._job is not None:
            self._job.cancelled.set()
        self.decode_pool.clear()
        if self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        if self.rootObject() is not None:
            self.rootObject().setProperty("ready", False)
            self.rootObject().setProperty("photoSource", "")
        self.provider.image = QImage()

    def _fail(self, reason):
        if not self._active:
            return
        self._stop()
        self.hide()
        self.failed.emit(reason)

    def zoom_by(self, factor, position):
        root = self.rootObject()
        if root is None:
            return
        previous = float(root.property("zoom"))
        zoom = max(0.25, min(8.0, previous * factor))
        x, y = position.x() - self.width() / 2, position.y() - (self.height() - 40) / 2
        root.setProperty("photoPanX", x - (x - float(root.property("photoPanX"))) * zoom / previous)
        root.setProperty("photoPanY", y - (y - float(root.property("photoPanY"))) * zoom / previous)
        root.setProperty("zoom", zoom)

    def event(self, event):
        if event.type() == QEvent.Type.NativeGesture and getattr(self, "_active", False) and not self._is_video:
            if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                self.zoom_by(max(0.01, 1.0 + event.value()), event.position())
                event.accept()
                return True
        if event.type() == QEvent.Type.Wheel and getattr(self, "_active", False) and not self._is_video:
            control = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            if control != self._wheel_control:
                self._wheel.reset()
                self._zoom_wheel.reset()
                self._wheel_control = control
            if control:
                steps = self._zoom_wheel.feed(event)
                if steps:
                    self.zoom_by(1.25 ** (-steps), event.position())
                event.accept()
                return True
            steps = self._wheel.feed(event)
            if steps:
                self._wheel_pending += steps
                self._wheel_timer.start()
            event.accept()
            return True
        if event.type() == QEvent.Type.KeyPress and getattr(self, "_active", False) and not self._is_video:
            if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                self.navigateRequested.emit(-1 if event.key() == Qt.Key.Key_Left else 1)
                event.accept()
                return True
        return super().event(event)
