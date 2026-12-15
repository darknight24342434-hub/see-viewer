"""Lightbox background decode regressions. All decoder payloads are synthetic."""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from threading import Event, Timer
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QThread, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMainWindow

from src.bridge_app import metadata, thumbnailer, ui
from src.bridge_app.viewer_state import ViewerState


class ViewerOriginalDispatchTests(unittest.TestCase):
    """Verify the new worker-safe source-pixel decoder routes without decoding RAW files."""

    def image(self, color=Qt.GlobalColor.green):
        value = QImage(80, 60, QImage.Format.Format_RGB32)
        value.fill(color)
        return value

    def test_original_dispatch_routes_image_raw_psd_video_and_keeps_pdf_preview_only(self):
        cancel = Event()
        image = self.image()
        with patch.object(thumbnailer, "render_raw_image", return_value=image) as raw, \
             patch.object(thumbnailer, "render_psd_image", return_value=image) as psd, \
             patch.object(thumbnailer, "render_video_image", return_value=image) as video, \
             patch.object(thumbnailer, "render_pillow_image", return_value=image) as pillow, \
             patch.object(thumbnailer, "render_codecs_image", return_value=QImage()) as codecs:
            self.assertEqual(thumbnailer.make_viewer_original_image(Path("synthetic.dng"), cancel_event=cancel).size(), image.size())
            raw.assert_called_once_with(Path("synthetic.dng"), None, prefer_embedded=False,
                                        allow_embedded_fallback=False, cancel_event=cancel)
            self.assertEqual(thumbnailer.make_viewer_original_image(Path("synthetic.psd"), cancel_event=cancel).size(), image.size())
            psd.assert_called_once_with(Path("synthetic.psd"), None, cancel_event=cancel)
            self.assertEqual(thumbnailer.make_viewer_original_image(Path("synthetic.mov"), cancel_event=cancel).size(), image.size())
            video.assert_called_once_with(Path("synthetic.mov"), None, cancel_event=cancel)
            self.assertEqual(thumbnailer.make_viewer_original_image(Path("synthetic.jpg"), cancel_event=cancel).size(), image.size())
            pillow.assert_called_once_with(Path("synthetic.jpg"), None)
            self.assertTrue(thumbnailer.make_viewer_original_image(Path("synthetic.pdf"), cancel_event=cancel).isNull())
            codecs.assert_not_called()

    def test_original_dispatch_short_circuits_and_discards_result_when_cancelled(self):
        cancel = Event()
        cancel.set()
        with patch.object(thumbnailer, "render_raw_image") as raw, \
             patch.object(thumbnailer, "render_pillow_image") as pillow:
            self.assertTrue(thumbnailer.make_viewer_original_image(Path("synthetic.dng"), cancel_event=cancel).isNull())
            self.assertTrue(thumbnailer.make_viewer_original_image(Path("synthetic.jpg"), cancel_event=cancel).isNull())
            raw.assert_not_called()
            pillow.assert_not_called()

        cancel.clear()
        image = self.image()
        def cancel_during_decode(path, size, *, prefer_embedded, allow_embedded_fallback, cancel_event):
            cancel_event.set()
            return image
        with patch.object(thumbnailer, "render_raw_image", side_effect=cancel_during_decode) as raw:
            result = thumbnailer.make_viewer_original_image(Path("synthetic.nef"), cancel_event=cancel)
        self.assertTrue(result.isNull())
        raw.assert_called_once()


class LightboxAsyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)
        cls._previous_excepthook = sys.excepthook
        cls._eventloop_exceptions = []
        def capture_exception(exc_type, exc_value, traceback):
            cls._eventloop_exceptions.append(f"{exc_type.__name__}: {exc_value}")
        sys.excepthook = capture_exception

    @classmethod
    def tearDownClass(cls):
        sys.excepthook = cls._previous_excepthook

    def assert_no_eventloop_exceptions(self):
        self.assertEqual(self._eventloop_exceptions, [], "Qt callback exception leaked to sys.excepthook")

    def setUp(self):
        self._eventloop_exceptions.clear()
        self.addCleanup(self.assert_no_eventloop_exceptions)
        root = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        root.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="lightbox-async-", dir=root))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.paths = [self.assets / f"image-{i}.png" for i in range(4)]
        for i, path in enumerate(self.paths):
            Image.new("RGB", (240 + i * 10, 160), (30 + i * 40, 60, 90)).save(path)
        self.stack = []
        self.cancel_events = []
        self.window = None
        self.lightbox = None

    def wait_until(self, predicate, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            QTest.qWait(5)
        self.app.processEvents()
        return bool(predicate())

    def open_window(self, preview_decoder=None, native_decoder=None):
        def preview(path, size, *, cancel_event=None):
            self.cancel_events.append(cancel_event)
            if preview_decoder:
                return preview_decoder(Path(path), size, cancel_event)
            return self.image_for_path(Path(path), 160, 100)
        def native(path, *, cancel_event=None):
            self.cancel_events.append(cancel_event)
            if native_decoder:
                return native_decoder(Path(path), cancel_event)
            return self.image_for_path(Path(path), 320, 200)
        self.stack.extend([
            patch.object(metadata, "STATE_DIR", self.root / "state"),
            patch.object(metadata, "CACHE_DIR", self.root / "cache"),
            patch.object(metadata, "RATINGS_FILE", self.root / "state" / "ratings.json"),
            patch.object(metadata, "LEGACY_RATINGS_FILE", self.root / "legacy.json"),
            patch.object(ui, "SETTINGS_FILE", self.root / "state" / "settings.json"),
            patch.object(ui, "load_start_folder", return_value=self.assets),
            patch.object(thumbnailer, "CACHE_DIR", self.root / "cache"),
            patch.object(thumbnailer, "make_thumbnail_image", return_value=QImage()),
            patch.object(thumbnailer, "make_preview_image", side_effect=preview),
            patch.object(thumbnailer, "make_viewer_original_image", side_effect=native),
        ])
        for item in self.stack:
            item.start()
        self.window = ui.BridgeWindow()
        self.window.show()
        self.lightbox = self.window.lightbox
        self.addCleanup(self.close_window)
        self.assertTrue(self.wait_until(lambda: not self.window._inflight))
        return self.window, self.lightbox

    @staticmethod
    def image_for_path(path, width, height):
        image = QImage(width, height, QImage.Format.Format_RGB32)
        # Deterministic per-path color lets tests prove latest-result ownership.
        color = QColor.fromRgb((sum(path.name.encode("utf-8")) * 11) % 255, 70, 130)
        image.fill(color)
        return image

    def close_window(self):
        if self.window is not None:
            try:
                self.window.shutdown_background()
                self.window._decode_pool.waitForDone(3000)
                self.window.close()
                self.window.deleteLater()
                self.app.processEvents()
            except RuntimeError:
                pass
        for context in reversed(self.stack):
            try:
                context.stop()
            except RuntimeError:
                pass
        self.stack.clear()
        self.window = None

    def wait_lightbox(self, box=None, timeout=6):
        box = box or self.lightbox
        return self.wait_until(lambda: box is not None and box.pix_item is not None
                               and not box.pix_item.pixmap().isNull(), timeout)

    def test_open_does_not_block_gui_event_loop_while_preview_decode_is_gated(self):
        entered = Event()
        release = Event()
        decoder_threads = []
        def blocked(path, size, cancel_event=None):
            decoder_threads.append(QThread.currentThread() == self.app.thread())
            entered.set()
            release.wait(2)  # Deliberately ignores cancellation while gated.
            return self.image_for_path(Path(path), 160, 100)
        fallback = Timer(2.5, release.set)
        fallback.daemon = True
        fallback.start()
        self.addCleanup(fallback.cancel)
        _, box = self.open_window()
        original_box_preview = ui.make_preview
        with patch.object(ui, "make_preview", side_effect=blocked), \
             patch.object(thumbnailer, "make_preview_image", side_effect=blocked):
            ticks = []
            timer = QTimer(box)
            timer.timeout.connect(lambda: ticks.append(time.monotonic()))
            timer.start(10)
            box.open_at(self.paths, 0)
            self.assertTrue(entered.wait(1))
            QTest.qWait(80)
            timer.stop()
            self.assertGreaterEqual(len(ticks), 3, "GUI timer should continue while decode is held")
            self.assertTrue(decoder_threads)
            self.assertFalse(any(decoder_threads), "image decode must not run on the GUI thread")
            release.set()
            self.assertTrue(self.wait_lightbox(box))
        self.assertIsNotNone(original_box_preview)

    def test_rapid_mixed_format_navigation_coalesces_and_only_latest_image_is_applied(self):
        entered = Event()
        release = Event()
        calls = []
        def blocked_first(path, size, cancel_event=None):
            path = Path(path)
            calls.append((path, cancel_event))
            if path == self.paths[0]:
                entered.set()
                release.wait(3)  # Intentionally ignores cancellation.
            color = QColor(*{self.paths[0]: (220, 20, 30), self.paths[2]: (20, 30, 220)}.get(path, (20, 180, 60)))
            image = QImage(180, 120, QImage.Format.Format_RGB32)
            image.fill(color)
            return image
        extra = self.assets / "middle.pdf"
        extra.write_bytes(b"synthetic PDF routed through gated preview")
        sequence = [self.paths[0], extra, self.paths[2]]
        _, box = self.open_window(preview_decoder=blocked_first)
        box.open_at(sequence, 0)
        self.assertTrue(entered.wait(2))
        box.navigate(1)
        box.navigate(1)
        self.assertEqual(box.index, 2)
        release.set()
        self.assertTrue(self.wait_until(lambda: len(calls) >= 2 and box._preview_ready and box._active_decode_number is None))
        self.assertEqual([p for p, _ in calls], [self.paths[0], self.paths[2]])
        image = box.pix_item.pixmap().toImage()
        self.assertEqual((image.width(), image.height()), (180, 120))
        self.assertEqual(image.pixelColor(10, 10), QColor(20, 30, 220))
        QTest.qWait(80)
        self.assertEqual(box.index, 2)
        self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), QColor(20, 30, 220))

    def test_hide_drops_late_result_and_reopen_starts_fresh_request(self):
        first_entered = Event()
        release_first = Event()
        calls = []
        def preview(path, size, cancel_event=None):
            path = Path(path)
            calls.append((path, cancel_event))
            if len(calls) == 1:
                first_entered.set()
                release_first.wait(3)  # Ignores cancellation to test stale delivery.
                image = QImage(170, 110, QImage.Format.Format_RGB32)
                image.fill(QColor("red"))
                return image
            image = QImage(170, 110, QImage.Format.Format_RGB32)
            image.fill(QColor("blue"))
            return image
        _, box = self.open_window(preview_decoder=preview)
        box.open_at([self.paths[0]], 0)
        self.assertTrue(first_entered.wait(2))
        self.assertEqual(len(calls), 1)
        box.hide()
        self.app.processEvents()
        self.assertTrue(calls[0][1].is_set())
        self.assertFalse(box._session_active)
        fallback_before = box.pix_item.pixmap().toImage().pixelColor(10, 10)
        release_first.set()
        self.assertTrue(self.wait_until(lambda: box._active_decode_number is None))
        self.assertFalse(box._preview_ready)
        self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), fallback_before)

        box.open_at([self.paths[0]], 0)
        self.assertTrue(self.wait_until(lambda: len(calls) == 2 and box._preview_ready and box._active_decode_number is None))
        self.assertTrue(box.isVisible())
        self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), QColor("blue"))

    def test_actual_fit_actual_while_native_decode_pending_keeps_latest_zoom_and_lock_intent(self):
        native_entered = Event()
        release_first = Event()
        native_calls = []
        def native(path, cancel_event=None):
            native_calls.append(cancel_event)
            if len(native_calls) == 1:
                native_entered.set()
                release_first.wait(3)  # Ignore cancellation; latest intent must still run next.
                color = QColor("red")
            else:
                color = QColor("blue")
            image = QImage(320, 200, QImage.Format.Format_RGB32)
            image.fill(color)
            return image
        _, box = self.open_window(native_decoder=native)
        box.open_at([self.paths[0]], 0)
        self.assertTrue(self.wait_until(lambda: box._preview_ready and box._active_decode_number is None))
        box.actual_size()
        self.assertTrue(native_entered.wait(2))
        box.fit_view()
        box.actual_size()
        box.zoom_in()
        box.zoom_out()
        box.toggle_zoom_lock(True)
        first_cancel = native_calls[0]
        self.assertTrue(first_cancel.is_set(), "superseded native decode should be asked to cancel")
        release_first.set()
        self.assertTrue(self.wait_until(lambda: len(native_calls) >= 2 and box.native_loaded and box._active_decode_number is None))
        self.assertEqual(box._active_mode, "manual")
        self.assertEqual(box.state.mode, "manual")
        self.assertTrue(box.state.zoom_locked)
        self.assertTrue(box.zoom_lock_button.isChecked())
        self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), QColor("blue"))

    def test_pending_actual_lock_and_navigation_preserve_latest_intent(self):
        entered = Event()
        release = Event()
        calls = []

        def native(path, cancel_event=None):
            path = Path(path)
            calls.append(path)
            if path == self.paths[0]:
                entered.set()
                release.wait(3)  # Deliberately ignores cancellation.
            image = QImage(320, 200, QImage.Format.Format_RGB32)
            image.fill(QColor("red") if path == self.paths[0] else QColor("blue"))
            return image

        _, box = self.open_window(native_decoder=native)
        box.open_at(self.paths[:2], 0)
        self.assertTrue(self.wait_until(lambda: box._preview_ready and box._active_decode_number is None))
        box.actual_size()
        self.assertTrue(entered.wait(2))
        box.toggle_zoom_lock(True)
        self.assertTrue(box.zoom_lock_button.isChecked())
        box.navigate(1)
        self.assertEqual(box.index, 1)
        release.set()
        settled = self.wait_until(lambda: box._preview_ready and box._active_decode_number is None
                                  and box.native_loaded and box._pending_intent is None)
        self.assertTrue(settled, f"latest locked intent did not settle: state={box.state}, mode={box._active_mode}, zoom={box._active_zoom}, native={box.native_loaded}, active={box._active_decode_number}/{box._active_decode_key}, pending={box._pending_intent}, calls={calls}, status={box.info_label.text()!r}")
        self.assertEqual(calls, [self.paths[0], self.paths[1]])
        self.assertTrue(box.state.zoom_locked, "the pending lock choice must commit on the destination image")
        self.assertEqual(box._active_mode, "actual")
        self.assertAlmostEqual(box._active_zoom, 1.0, delta=0.03)
        self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), QColor("blue"))

    def test_pending_actual_zoom_lock_and_navigation_preserve_manual_scale(self):
        entered = Event()
        release = Event()
        calls = []

        def native(path, cancel_event=None):
            path = Path(path)
            calls.append(path)
            if path == self.paths[0]:
                entered.set()
                release.wait(3)
            image = QImage(320, 200, QImage.Format.Format_RGB32)
            image.fill(QColor("red") if path == self.paths[0] else QColor("blue"))
            return image

        _, box = self.open_window(native_decoder=native)
        box.open_at(self.paths[:2], 0)
        self.assertTrue(self.wait_until(lambda: box._preview_ready and box._active_decode_number is None))
        box.actual_size()
        self.assertTrue(entered.wait(2))
        box.zoom_in()
        box.toggle_zoom_lock(True)
        box.navigate(1)
        release.set()
        settled = self.wait_until(lambda: box._preview_ready and box._active_decode_number is None
                                  and box.native_loaded and box._pending_intent is None)
        self.assertTrue(settled, f"pending manual locked intent did not settle: mode={box._active_mode}, zoom={box._active_zoom}, pending={box._pending_intent}, calls={calls}")
        self.assertEqual(calls, [self.paths[0], self.paths[1]])
        self.assertTrue(box.state.zoom_locked)
        self.assertEqual(box._active_mode, "manual")
        self.assertAlmostEqual(box._active_zoom, 1.25, delta=0.03)

    def test_native_pixmap_conversion_null_and_exceptions_preserve_preview_then_retry(self):
        for fault in ("null", "runtime", "memory"):
            with self.subTest(fault=fault):
                settings_path = self.root / "state" / "settings.json"
                settings_path.unlink(missing_ok=True)
                native_calls = []
                def native(path, cancel_event=None):
                    native_calls.append(path)
                    return self.image_for_path(Path(path), 320, 200)
                _, box = self.open_window(native_decoder=native)
                try:
                    box.open_at([self.paths[0]], 0)
                    self.assertTrue(self.wait_until(lambda: box._preview_ready and box._active_decode_number is None))
                    self.assertFalse(box.native_loaded, "each fault injection must begin with preview-only state")
                    self.assertEqual(native_calls, [])
                    preview_before = box.pix_item.pixmap().toImage().pixelColor(10, 10)
                    if fault == "null":
                        conversion = patch.object(QPixmap, "fromImage", return_value=QPixmap())
                    elif fault == "runtime":
                        conversion = patch.object(QPixmap, "fromImage", side_effect=RuntimeError("injected QPixmap conversion error"))
                    else:
                        conversion = patch.object(QPixmap, "fromImage", side_effect=MemoryError("injected QPixmap allocation error"))
                    with conversion:
                        box.actual_size()
                        finished = self.wait_until(lambda: box._active_decode_number is None
                                                   and box._pending_intent is None and box._unavailable)
                        self.assertTrue(finished, f"conversion failure did not settle: number={box._active_decode_number}, key={box._active_decode_key}, pending={box._pending_intent}, unavailable={box._unavailable}, calls={native_calls}, status={box.info_label.text()!r}")
                    self.assertEqual(len(native_calls), 1)
                    self.assertFalse(box.native_loaded)
                    self.assertEqual(box.pix_item.pixmap().toImage().pixelColor(10, 10), preview_before)
                    box.actual_size()
                    self.assertTrue(self.wait_until(lambda: box.native_loaded and box._active_decode_number is None))
                    self.assertEqual(len(native_calls), 2)
                    self.assertEqual((box.pix_item.pixmap().width(), box.pix_item.pixmap().height()), (320, 200))
                finally:
                    self.close_window()

    def test_stale_source_stamp_does_not_leave_permanent_loading_status(self):
        entered = Event()
        release = Event()
        def decoder(path, size, cancel_event=None):
            entered.set()
            release.wait(3)
            return self.image_for_path(Path(path), 180, 100)
        _, box = self.open_window(preview_decoder=decoder)
        box.open_at([self.paths[0]], 0)
        self.assertTrue(entered.wait(2))
        loading_text = box.info_label.text()
        self.paths[0].write_bytes(b"replaced while decode was pending with different-sized content")
        release.set()
        self.assertTrue(self.wait_until(lambda: box._active_decode_number is None))
        self.assertTrue(box._preview_ready, "stale completion should leave a retryable placeholder/preview state")
        self.assertNotEqual(loading_text, box.info_label.text(), "stale source completion must replace the permanent loading status")
        self.assertTrue(box.info_label.text())

    def test_separate_lightbox_routes_completion_to_owner_and_hide_drops_main_result(self):
        gates = {self.paths[0]: (Event(), Event()), self.paths[1]: (Event(), Event())}
        calls = []
        def decoder(path, size, cancel_event=None):
            path = Path(path)
            entered, release = gates[path]
            calls.append((path, cancel_event))
            entered.set()
            release.wait(3)
            image = QImage(160, 100, QImage.Format.Format_RGB32)
            image.fill(QColor("red") if path == self.paths[0] else QColor("blue"))
            return image
        _, main_box = self.open_window(preview_decoder=decoder)
        extra = ui.Lightbox(self.window)
        self.addCleanup(lambda: extra.close() if extra is not None else None)
        main_box.open_at([self.paths[0]], 0)
        extra.open_at([self.paths[1]], 0)
        self.assertTrue(gates[self.paths[0]][0].wait(2))
        self.assertTrue(gates[self.paths[1]][0].wait(2))
        gates[self.paths[0]][1].set()
        gates[self.paths[1]][1].set()
        self.assertTrue(self.wait_until(lambda: main_box._preview_ready and extra._preview_ready and main_box._active_decode_number is None and extra._active_decode_number is None))
        self.assertEqual(main_box.pix_item.pixmap().toImage().pixelColor(10, 10), QColor("red"))
        self.assertEqual(extra.pix_item.pixmap().toImage().pixelColor(10, 10), QColor("blue"))

        # Deleting a second viewer while its non-cancellable decoder is running must not
        # route that late completion into the main Lightbox or crash the Qt event loop.
        extra.close()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        orphan_entered = Event()
        orphan_release = Event()
        orphan_cancel = []
        def orphan_decoder(path, size, cancel_event=None):
            orphan_cancel.append(cancel_event)
            orphan_entered.set()
            orphan_release.wait(3)
            return self.image_for_path(Path(path), 160, 100)
        with patch.object(thumbnailer, "make_preview_image", side_effect=orphan_decoder):
            orphan = ui.Lightbox(self.window)
            orphan.open_at([self.paths[2]], 0)
            self.assertTrue(orphan_entered.wait(2))
            orphan.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.assertTrue(orphan_cancel[0].is_set(), "destroyed viewer should signal cancellation to its running decode")
            orphan_release.set()
            self.assertTrue(self.wait_until(lambda: not self.window._inflight))
        self.assertEqual(main_box.current_path if hasattr(main_box, "current_path") else main_box.paths[0], self.paths[0])

    def test_main_lightbox_doubleclick_still_hides_and_invalidates_load(self):
        entered = Event()
        release = Event()
        def decoder(path, size, cancel_event=None):
            entered.set()
            release.wait(3)
            return self.image_for_path(Path(path), 160, 100)
        _, box = self.open_window(preview_decoder=decoder)
        box.open_at([self.paths[0]], 0)
        self.assertTrue(entered.wait(2))
        QTest.mouseDClick(box.view.viewport(), Qt.MouseButton.LeftButton, pos=box.view.viewport().rect().center())
        self.app.processEvents()
        self.assertFalse(box.isVisible())
        self.assertFalse(box._session_active)
        self.assertTrue(self.cancel_events[-1].is_set())
        release.set()
        self.assertTrue(self.wait_until(lambda: box._active_decode_number is None))
        self.assertFalse(box._preview_ready)


if __name__ == "__main__":
    unittest.main()
