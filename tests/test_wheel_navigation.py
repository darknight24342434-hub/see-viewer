"""Real Qt wheel/key events, with source images and settings isolated in temporary storage."""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from src.bridge_app import thumbnailer, ui


class WheelNavigationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="see-wheel-", dir=os.environ.get("SEE_TEST_TEMP_ROOT", tempfile.gettempdir())))
        self.paths = []
        for index, size in enumerate(((800, 600), (1200, 900), (600, 800))):
            path = self.root / f"{index}.png"
            Image.new("RGB", size, (index * 80, 50, 90)).save(path)
            self.paths.append(path)
        self.settings_patch = patch.object(ui, "SETTINGS_FILE", self.root / "state" / "settings.json")
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.cache_patch = patch.object(thumbnailer, "CACHE_DIR", self.root / "cache")
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)
        self.window = ui.BridgeWindow()
        self.window.resize(900, 650)
        self.window.show()
        self.box = ui.Lightbox(self.window)
        self.box.open_at(self.paths, 0)
        self.wait_lightbox()
        self.addCleanup(self.close_window)

    def wait_lightbox(self, timeout_ms=6000):
        def settled():
            return bool(self.box._preview_ready and self.box._active_decode_number is None and self.box._pending_decode is None and self.box._pending_intent is None)
        if settled():
            return
        loop = QEventLoop()
        poll, deadline = QTimer(), QTimer()
        poll.setInterval(5)
        poll.timeout.connect(lambda: loop.quit() if settled() else None)
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        poll.start(); deadline.start(timeout_ms); loop.exec(); poll.stop(); deadline.stop()
        self.assertTrue(settled(), f"Lightbox decode did not settle within {timeout_ms} ms")

    def close_window(self):
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.box.hide()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def wheel(self, y=0, *, x=0, pixel_y=0, pixel_x=0, phase=Qt.ScrollPhase.NoScrollPhase, modifiers=Qt.KeyboardModifier.NoModifier, receiver=None):
        event = QWheelEvent(QPointF(50, 50), QPointF(50, 50), QPoint(pixel_x, pixel_y), QPoint(x, y), Qt.MouseButton.NoButton, modifiers, phase, False)
        event.setAccepted(False)
        QApplication.sendEvent(receiver or self.box.view.viewport(), event)
        self.assertTrue(event.isAccepted())

    def test_up_previous_down_next_stop_at_ends_and_consume_once_without_native_zoom(self):
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload, patch.object(thumbnailer, "make_original_preview", wraps=thumbnailer.make_original_preview) as native:
            self.wheel(120)  # first image: wheel up stays, no wrap, no decode
            self.assertEqual(self.box.index, 0)
            reload.assert_not_called()
            self.assertIn("已是第一張", self.box.info_label.text())
            self.wheel(-120)
            self.assertEqual(self.box.index, 1)
            self.assertTrue(self.box.fit_mode)
            self.wheel(120)
            self.assertEqual(self.box.index, 0)
            self.assertEqual(reload.call_count, 2)
            native.assert_not_called()
        self.assertIn("滾輪↑前張 ↓後張", self.box.info_label.text())

    def test_last_image_wheel_down_stays_and_burst_clamps_to_last_in_one_decode(self):
        self.box.open_at(self.paths, 2)
        self.wait_lightbox()
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            self.wheel(-120)
            self.assertEqual(self.box.index, 2)
            reload.assert_not_called()
            self.assertIn("已是最後一張", self.box.info_label.text())
        self.box.open_at(self.paths, 0)
        self.wait_lightbox()
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            self.wheel(-600)  # five detents at once from the first of three images
            self.assertEqual(self.box.index, 2)
            reload.assert_called_once()
            self.wheel(-120)
            self.assertEqual(self.box.index, 2)
            reload.assert_called_once()

    def test_keyboard_arrows_keep_wrapping(self):
        QTest.keyClick(self.box, Qt.Key.Key_Left)
        self.assertEqual(self.box.index, 2)
        QTest.keyClick(self.box, Qt.Key.Key_Right)
        self.assertEqual(self.box.index, 0)

    def test_toolbar_and_info_bar_pass_wheel_to_lightbox(self):
        # A real (spontaneous) wheel over a toolbar control reaches the Lightbox
        # only if the child ignores it; the info bar is mouse-transparent.
        for child in (self.box.zoom_in_button, self.box.mode_buttons["fit"], self.box.zoom_lock_button, self.box.viewer_toolbar):
            event = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(child, event)
            self.assertFalse(event.isAccepted(), type(child).__name__)
        self.assertTrue(self.box.info_label.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents))
        self.assertNotEqual(self.box.childAt(self.box.info_label.geometry().center()), self.box.info_label)
        self.wheel(-120, receiver=self.box)
        self.assertEqual(self.box.index, 1)

    def test_ctrl_wheel_zooms_with_keyboard_factor_without_navigation(self):
        self.box.actual_size()
        self.wait_lightbox()
        self.wheel(120, modifiers=Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(self.box.index, 0)
        self.assertEqual(self.box.state.mode, "manual")
        self.assertTrue(self.box.native_loaded)
        self.assertAlmostEqual(self.box._active_zoom, 1.25)
        self.wheel(-120, modifiers=Qt.KeyboardModifier.ControlModifier)
        self.assertAlmostEqual(self.box._active_zoom, 1.0)

    def test_horizontal_and_zero_events_have_no_navigation_zoom_scroll_or_decode(self):
        self.box.actual_size()
        self.wait_lightbox()
        self.box.view.centerOn(600, 400)
        transform, center = self.box.view.transform(), self.box.normalized_center()
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            for values in ({}, {"x": 120}, {"pixel_x": 40}, {"x": 120, "pixel_y": 40}, *[{"x": 120, "y": 30}] * 4):
                self.wheel(**values)
            reload.assert_not_called()
        self.assertEqual(self.box.index, 0)
        self.assertEqual(self.box.view.transform(), transform)
        self.assertEqual(self.box.normalized_center(), center)

    def test_wheel_without_images_and_single_image_wrap_are_safe(self):
        self.box.paths = []
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            self.wheel(120)
            reload.assert_not_called()
        self.box.open_at([self.paths[0]], 0)
        self.wheel(-120)
        self.assertEqual(self.box.index, 0)
        self.assertEqual(self.box.state.mode, "fit")

    def test_high_resolution_angle_accumulates_signed_steps_and_coalesces_burst(self):
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            for delta in (-30, -30, -30):
                self.wheel(delta)
            self.assertEqual(self.box.index, 0)
            reload.assert_not_called()
            self.wheel(-30)
            self.assertEqual(self.box.index, 1)
            self.wheel(360)
            self.assertEqual(self.box.index, 0)  # Clamped at the first image in one final decode.
            self.assertEqual(reload.call_count, 2)
            self.wheel(60)
            self.wheel(-60)
            self.assertEqual(reload.call_count, 2)

    def test_pixel_only_accumulates_and_does_not_double_count_angle_plus_pixels(self):
        for _ in range(3):
            self.wheel(pixel_y=-10)
        self.assertEqual(self.box.index, 0)
        self.wheel(pixel_y=-10)
        self.assertEqual(self.box.index, 1)
        with patch.object(self.box, "reload", wraps=self.box.reload) as reload:
            self.wheel(-120, pixel_y=-40)
            self.assertEqual(self.box.index, 2)
            reload.assert_called_once()

    def test_angle_and_pixel_units_do_not_share_residue(self):
        self.wheel(-60)
        self.wheel(pixel_y=-20)
        self.assertEqual(self.box.index, 0)
        self.wheel(-60)
        self.assertEqual(self.box.index, 0)
        self.wheel(-60)
        self.assertEqual(self.box.index, 1)

    def test_phase_boundaries_reset_fractional_residue_and_momentum_is_ignored(self):
        self.wheel(-60, phase=Qt.ScrollPhase.ScrollUpdate)
        self.wheel(phase=Qt.ScrollPhase.ScrollEnd)
        self.wheel(phase=Qt.ScrollPhase.ScrollBegin)
        self.wheel(-60, phase=Qt.ScrollPhase.ScrollUpdate)
        self.assertEqual(self.box.index, 0)
        self.wheel(-120, phase=Qt.ScrollPhase.ScrollMomentum)
        self.assertEqual(self.box.index, 0)
        self.wheel(-60, phase=Qt.ScrollPhase.ScrollUpdate)
        self.assertEqual(self.box.index, 0)
        self.wheel(-60, phase=Qt.ScrollPhase.ScrollUpdate)
        self.assertEqual(self.box.index, 1)

    def test_reopen_hide_and_keyboard_navigation_reset_partial_gesture(self):
        for reset in (lambda: self.box.open_at(self.paths, 0), lambda: (self.box.hide(), self.box.show()), lambda: QTest.keyClick(self.box, Qt.Key.Key_Right)):
            self.box.open_at(self.paths, 0)
            self.wheel(-60)
            reset()
            index = self.box.index
            self.wheel(-60)
            self.assertEqual(self.box.index, index)

    def test_lightbox_background_wheel_uses_same_handler_and_lock_preserves_zoom(self):
        self.box.actual_size()
        self.wait_lightbox()
        QTest.keyClick(self.box, Qt.Key.Key_Plus)
        self.wait_lightbox()
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox()
        self.wheel(-120, receiver=self.box)
        self.wait_lightbox()
        self.assertEqual(self.box.index, 1)
        self.assertAlmostEqual(self.box._active_zoom, 1.25)
        self.assertTrue(self.box.native_loaded)
        self.assertEqual(self.box.state.mode, "manual")

    def test_main_plus_shift_equal_and_numpad_keys_zoom_without_navigation(self):
        self.box.actual_size()
        self.wait_lightbox()
        for key, modifiers in ((Qt.Key.Key_Plus, Qt.KeyboardModifier.NoModifier), (Qt.Key.Key_Equal, Qt.KeyboardModifier.ShiftModifier), (Qt.Key.Key_Plus, Qt.KeyboardModifier.KeypadModifier)):
            self.box.actual_size()
            self.wait_lightbox()
            QTest.keyClick(self.box, key, modifiers)
            self.wait_lightbox()
            self.assertAlmostEqual(self.box._active_zoom, 1.25)
            self.assertEqual(self.box.index, 0)
            QTest.keyClick(self.box, Qt.Key.Key_Minus, modifiers & Qt.KeyboardModifier.KeypadModifier)
            self.wait_lightbox()
            self.assertAlmostEqual(self.box._active_zoom, 1.0)

    def test_unmodified_equal_and_modified_zoom_shortcuts_do_not_zoom(self):
        self.box.actual_size()
        self.wait_lightbox()
        for key, modifier in ((Qt.Key.Key_Equal, Qt.KeyboardModifier.NoModifier), (Qt.Key.Key_Plus, Qt.KeyboardModifier.ControlModifier), (Qt.Key.Key_Minus, Qt.KeyboardModifier.AltModifier)):
            QTest.keyClick(self.box, key, modifier)
            self.assertAlmostEqual(self.box._active_zoom, 1.0)
            self.assertEqual(self.box.index, 0)

    def test_toolbar_zoom_matches_keyboard_and_respects_dpr_and_limits(self):
        with patch.object(self.box.view.viewport(), "devicePixelRatioF", return_value=1.25):
            self.box.actual_size()
            self.wait_lightbox()
            self.box.zoom_in_button.click()
            self.wait_lightbox()
            self.assertAlmostEqual(self.box.view.transform().m11() * 1.25, 1.25)
            self.box.zoom_out_button.click()
            self.wait_lightbox()
            self.assertAlmostEqual(self.box.view.transform().m11() * 1.25, 1.0)
            self.box.apply_view("manual", 64)
            QTest.keyClick(self.box, Qt.Key.Key_Plus)
            self.assertAlmostEqual(self.box._active_zoom, 64)
            self.box.apply_view("manual", 0.01)
            QTest.keyClick(self.box, Qt.Key.Key_Minus)
            self.assertAlmostEqual(self.box._active_zoom, 0.01)


def wheel_event(y=0, *, pixel_y=0, x=0):
    event = QWheelEvent(QPointF(20, 20), QPointF(20, 20), QPoint(0, pixel_y), QPoint(x, y), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    event.setAccepted(False)
    return event


class PreviewWheelTests(unittest.TestCase):
    """Main window: wheel over the right-hand preview selects previous/next file."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="see-preview-wheel-", dir=os.environ.get("SEE_TEST_TEMP_ROOT", tempfile.gettempdir())))
        self.folder = self.root / "photos"
        (self.folder / "sub").mkdir(parents=True)
        for index in range(4):
            Image.new("RGB", (400, 300), (index * 60, 80, 120)).save(self.folder / f"{index}.png")
        self.text = self.folder / "zz_notes.txt"
        self.text.write_text("\n".join(f"line {i}" for i in range(400)), encoding="utf-8")
        for target, name in ((ui, "SETTINGS_FILE"), (thumbnailer, "CACHE_DIR")):
            patcher = patch.object(target, name, self.root / ("state/settings.json" if name == "SETTINGS_FILE" else "cache"))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.window = ui.BridgeWindow()
        self.window.resize(1200, 800)
        self.window.show()
        self.window.open_folder(self.folder)
        self.app.processEvents()
        self.addCleanup(self.close_window)

    def close_window(self):
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def names(self):
        path = self.window.current_path()
        return path.name if path else None

    def send(self, event, receiver=None):
        QApplication.sendEvent(receiver or self.window.preview_scroll.viewport(), event)
        return event

    def select(self, name):
        for row in range(self.window.asset_list.count()):
            if Path(self.window.asset_list.item(row).data(ui.PATH_ROLE)).name == name:
                self.window.asset_list.setCurrentRow(row)
                return
        self.fail(name)

    def test_wheel_down_up_moves_file_selection_and_preview(self):
        self.select("0.png")
        with patch.object(self.window, "update_preview", wraps=self.window.update_preview) as preview:
            self.assertTrue(self.send(wheel_event(-120)).isAccepted())
            self.assertEqual(self.names(), "1.png")
            preview.assert_called_with(self.folder / "1.png")
            self.send(wheel_event(-120))
            self.assertEqual(self.names(), "2.png")
            self.send(wheel_event(120))
            self.assertEqual(self.names(), "1.png")
        self.assertFalse(self.window.lightbox.isVisible())

    def test_wheel_on_preview_label_propagates_to_same_handler(self):
        self.select("0.png")
        self.window.preview_label.setPixmap(QPixmap(50, 50))
        event = wheel_event(-120)
        QApplication.sendEvent(self.window.preview_label, event)
        self.assertFalse(event.isAccepted())  # QLabel ignores → Qt propagates to the viewport
        self.send(wheel_event(-120))
        self.assertEqual(self.names(), "1.png")

    def test_folders_are_skipped_and_ends_do_not_wrap(self):
        self.text.write_text("short note", encoding="utf-8")  # fits: wheel keeps navigating
        self.select("sub")
        self.send(wheel_event(120))
        self.assertEqual(self.names(), "sub")  # no file before the folder
        self.send(wheel_event(-120))
        self.assertEqual(self.names(), "0.png")
        self.send(wheel_event(120))
        self.assertEqual(self.names(), "0.png")
        self.assertIn("第一個", self.window.statusBar().currentMessage())
        self.select("3.png")
        self.send(wheel_event(-120))
        self.assertEqual(self.names(), "zz_notes.txt")
        self.app.processEvents()
        self.send(wheel_event(-120))
        self.assertEqual(self.names(), "zz_notes.txt")
        self.assertIn("最後一個", self.window.statusBar().currentMessage())

    def test_high_resolution_pixel_and_burst(self):
        self.select("0.png")
        for _ in range(3):
            self.send(wheel_event(-40))
        self.assertEqual(self.names(), "1.png")
        for _ in range(3):
            self.send(wheel_event(pixel_y=-10))
        self.assertEqual(self.names(), "1.png")  # 30 px is not yet a step
        self.send(wheel_event(pixel_y=-10))
        self.assertEqual(self.names(), "2.png")  # 40 px = one step
        self.select("0.png")
        self.send(wheel_event(-120 * 5))
        self.assertEqual(self.names(), "zz_notes.txt")  # clamped at the last file
        self.send(wheel_event(x=120))
        self.assertEqual(self.names(), "zz_notes.txt")

    def test_long_text_preview_keeps_normal_scrolling(self):
        self.select("zz_notes.txt")
        self.app.processEvents()
        bar = self.window.preview_scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        event = self.send(wheel_event(-120))
        self.assertEqual(self.names(), "zz_notes.txt")
        self.assertGreater(bar.value(), 0)

    def test_thumbnail_grid_wheel_does_not_change_selection(self):
        self.select("1.png")
        self.send(wheel_event(-120), self.window.asset_list.viewport())
        self.assertEqual(self.names(), "1.png")


class NativeHdrWheelTests(unittest.TestCase):
    """HDR window wheel logic (mocked display; not HDR hardware acceptance)."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from src.bridge_app import native_hdr
        self.native_hdr = native_hdr
        self.view = native_hdr.NativeHdrView()
        self.addCleanup(self.view.close)
        self.view._active = True
        self.view._is_video = False
        self.emits = []
        self.view.wheelNavigateRequested.connect(self.emits.append)

    def pump(self, ms):
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def send(self, *args, **kwargs):
        event = wheel_event(*args, **kwargs)
        QApplication.sendEvent(self.view, event)
        self.assertTrue(event.isAccepted())

    def flush(self):
        self.pump(self.native_hdr.WHEEL_COALESCE_MS + 60)

    def test_one_detent_is_one_photo_in_both_directions(self):
        self.send(-120)
        self.flush()
        self.send(120)
        self.flush()
        self.assertEqual(self.emits, [1, -1])

    def test_notch_by_notch_scrolling_is_not_swallowed(self):
        for _ in range(3):
            self.send(-120)
            self.pump(self.native_hdr.WHEEL_COALESCE_MS + 40)
        self.flush()
        self.assertEqual(self.emits, [1, 1, 1])

    def test_fast_spin_is_merged_into_one_request(self):
        for _ in range(5):
            self.send(-120)
        self.flush()
        self.assertEqual(self.emits, [5])

    def test_high_resolution_and_pixel_deltas_accumulate(self):
        for _ in range(4):
            self.send(-30)
        self.flush()
        for _ in range(4):
            self.send(pixel_y=10)
        self.flush()
        self.send(x=120)
        self.flush()
        self.assertEqual(self.emits, [1, -1])

    def test_video_and_stopped_view_ignore_wheel(self):
        self.view._is_video = True
        QApplication.sendEvent(self.view, wheel_event(-120))
        self.flush()
        self.view._is_video = False
        self.send(-120)
        self.view._stop()
        self.flush()
        self.assertEqual(self.emits, [])

    def test_window_wheel_stops_at_last_photo_without_closing_hdr(self):
        host = type("Host", (), {})()
        host.lightbox = type("Box", (), {})()
        host.lightbox.paths = [Path("a.jpg"), Path("b.jpg")]
        host.lightbox.index = 1
        host._media_details = {}
        host.open_native_hdr = lambda path: self.fail("non-HDR photo must not reopen HDR")
        calls = []
        host.lightbox.navigate = lambda offset, wrap=True: calls.append((offset, wrap))
        host.native_hdr_viewer = self.view
        host.navigate_hdr = lambda offset, wrap=True: ui.BridgeWindow.navigate_hdr(host, offset, wrap=wrap)
        with patch.object(self.view, "close") as close:
            ui.BridgeWindow.wheel_navigate_hdr(host, 1)
            close.assert_not_called()
            self.assertEqual(calls, [])
            host.lightbox.index = 0
            ui.BridgeWindow.wheel_navigate_hdr(host, 1)
            close.assert_called_once()
            self.assertEqual(calls, [(1, False)])


if __name__ == "__main__":
    unittest.main()
