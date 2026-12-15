"""Fit-mode and zoom-lock checks with temporary state and fixtures."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QImage, QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from src.bridge_app import metadata, settings, thumbnailer, ui
from src.bridge_app.viewer_state import ViewerState


class ViewerModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        root = Path(os.environ.get("SEE_TEST_TEMP_ROOT", tempfile.gettempdir()))
        root.mkdir(parents=True, exist_ok=True)
        cls.session = Path(tempfile.mkdtemp(prefix="see-viewer-modes-", dir=root))
        cls.images = cls.session / "images"
        cls.images.mkdir()
        cls.landscape = cls.images / "landscape.png"
        cls.portrait = cls.images / "portrait.png"
        cls.square = cls.images / "square.png"
        cls.small = cls.images / "small.png"
        for path, size in ((cls.landscape, (4000, 1000)), (cls.portrait, (1000, 4000)), (cls.square, (2400, 2400)), (cls.small, (20, 10))):
            Image.new("RGB", size, "navy").save(path)
        cls.vector = cls.images / "vector.svg"
        cls.vector.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="30" height="20"><rect width="30" height="20" fill="red"/></svg>', encoding="utf-8")
        print(f"SEE viewer-mode fixtures: {cls.session}")

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="state-", dir=self.session))
        self.state_dir = self.root / ".bridge_state"
        self.cache_dir = self.root / ".bridge_cache"
        self.path = self.state_dir / "settings.json"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {
            "STATE_DIR": self.state_dir, "CACHE_DIR": self.cache_dir,
            "RATINGS_FILE": self.state_dir / "ratings.json",
            "LEGACY_RATINGS_FILE": self.root / "absent-legacy.json",
        }.items():
            self.stack.enter_context(patch.object(metadata, name, value))
        self.stack.enter_context(patch.object(thumbnailer, "CACHE_DIR", self.cache_dir))
        self.stack.enter_context(patch.object(ui, "SETTINGS_FILE", self.path))
        self.stack.enter_context(patch.object(ui, "load_start_folder", return_value=self.images))
        self.warning = self.stack.enter_context(patch.object(QMessageBox, "warning"))
        self.window = ui.BridgeWindow()
        self.box = self.window.lightbox
        self.dpr = 1.0
        self.stack.enter_context(patch.object(self.box.view.viewport(), "devicePixelRatioF", side_effect=lambda: self.dpr))
        self.addCleanup(self.close_window)

    def close_window(self) -> None:
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.window.thumb_timer.stop()
        self.box._display_timer.stop()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def wait_lightbox(self, box: ui.Lightbox, timeout_ms: int = 6000) -> None:
        def settled() -> bool:
            return bool(
                box._preview_ready
                and box._active_decode_number is None
                and box._pending_decode is None
                and box._pending_intent is None
            )

        if settled():
            return
        loop = QEventLoop()
        poll = QTimer()
        poll.setInterval(5)
        poll.timeout.connect(lambda: loop.quit() if settled() else None)
        deadline = QTimer()
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        poll.start()
        deadline.start(timeout_ms)
        loop.exec()
        poll.stop()
        deadline.stop()
        self.assertTrue(settled(), f"Lightbox decode did not settle within {timeout_ms} ms")

    def open_lightbox(self, box: ui.Lightbox, paths: list[Path], index: int = 0) -> None:
        box.open_at(paths, index)
        self.wait_lightbox(box)

    def wheel(self, delta: int) -> None:
        event = QWheelEvent(QPointF(15, 15), QPointF(15, 15), QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.box.view.viewport(), event)

    def effective_zoom(self) -> float:
        return self.box.view.transform().m11() * self.dpr

    def test_width_height_modes_fit_requested_axis_for_portrait_landscape_and_dpr(self) -> None:
        for dpr in (1.0, 1.25, 2.0):
            for path in (self.landscape, self.portrait):
                with self.subTest(dpr=dpr, path=path.name):
                    self.dpr = dpr
                    self.open_lightbox(self.box, [path], 0)
                    for mode, key in (("fit_width", Qt.Key.Key_W), ("fit_height", Qt.Key.Key_H)):
                        QTest.keyClick(self.box, key)
                        self.wait_lightbox(self.box)
                        rect = self.box.pix_item.boundingRect()
                        viewport = self.box.view.viewport()
                        expected = min((viewport.width() / rect.width()) if mode == "fit_width" else (viewport.height() / rect.height()), 1 / dpr)
                        self.assertAlmostEqual(self.box.view.transform().m11(), expected)
                        self.assertEqual(self.box.state.mode, mode)
                        self.assertTrue(self.box.mode_buttons[mode].isChecked())
                        self.assertTrue(self.box.fit_mode)

    def test_small_images_are_not_upscaled_by_any_fit_mode(self) -> None:
        for dpr in (1.0, 1.25, 2.0):
            self.dpr = dpr
            self.open_lightbox(self.box, [self.small], 0)
            for mode in ("fit", "fit_width", "fit_height"):
                self.box.mode_buttons[mode].click()
                self.wait_lightbox(self.box)
                self.assertAlmostEqual(self.effective_zoom(), 1.0)

    def test_width_height_buttons_and_shortcuts_do_not_conflict_with_modifiers(self) -> None:
        self.open_lightbox(self.box, [self.landscape], 0)
        self.box.mode_buttons["fit_width"].click()
        self.wait_lightbox(self.box)
        self.assertEqual(self.box.state.mode, "fit_width")
        QTest.keyClick(self.box, Qt.Key.Key_H)
        self.wait_lightbox(self.box)
        self.assertEqual(self.box.state.mode, "fit_height")
        QTest.keyClick(self.box, Qt.Key.Key_W, Qt.KeyboardModifier.ControlModifier)
        self.wait_lightbox(self.box)
        self.assertEqual(self.box.state.mode, "fit_height")
        QTest.keyClick(self.box, Qt.Key.Key_L)
        self.wait_lightbox(self.box)
        self.assertTrue(self.box.state.zoom_locked)
        self.assertTrue(self.box.zoom_lock_button.isChecked())
        self.box.zoom_lock_button.click()
        self.wait_lightbox(self.box)
        self.assertFalse(self.box.state.zoom_locked)

    def test_locked_numeric_zoom_survives_dimensions_and_wrap_then_unlock_returns_to_fit(self) -> None:
        self.dpr = 1.25
        self.open_lightbox(self.box, [self.landscape, self.portrait], 0)
        self.box.actual_size()
        self.wait_lightbox(self.box)
        QTest.keyClick(self.box, Qt.Key.Key_Plus)
        self.wait_lightbox(self.box)
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox(self.box)
        with patch.object(thumbnailer, "make_viewer_original_image", wraps=thumbnailer.make_viewer_original_image) as native:
            for expected in (1, 0):
                QTest.keyClick(self.box, Qt.Key.Key_Right)
                self.wait_lightbox(self.box)
                self.assertEqual(self.box.index, expected)
                self.assertTrue(self.box.native_loaded)
                self.assertAlmostEqual(self.effective_zoom(), 1.25)
                self.assertEqual(self.box.state.mode, "manual")
                self.assertIn("125% 原寸", self.box.info_label.text())
            self.assertEqual(native.call_count, 2)
            self.box.toggle_zoom_lock(False)
            self.wait_lightbox(self.box)
            QTest.keyClick(self.box, Qt.Key.Key_Left)
            self.wait_lightbox(self.box)
            self.assertEqual(self.box.index, 1)
            self.assertEqual(self.box.state.mode, "fit")
            self.assertFalse(self.box.native_loaded)
            self.assertEqual(native.call_count, 2)

    def test_locked_fit_modes_preserve_intent_and_resize_recomputes_axis(self) -> None:
        self.open_lightbox(self.box, [self.landscape, self.portrait], 0)
        for mode in ("fit_width", "fit_height"):
            self.box.select_mode(mode)
            self.wait_lightbox(self.box)
            self.box.toggle_zoom_lock(True)
            self.wait_lightbox(self.box)
            self.box.navigate(1)
            self.wait_lightbox(self.box)
            self.assertEqual(self.box._active_mode, mode)
            self.assertTrue(self.box.native_loaded)
            self.window.show()
            self.box.resize(800, 700)
            self.app.processEvents()
            rect = self.box.pix_item.boundingRect()
            viewport = self.box.view.viewport()
            expected = min(viewport.width() / rect.width(), 1.0) if mode == "fit_width" else min(viewport.height() / rect.height(), 1.0)
            self.assertAlmostEqual(self.box.view.transform().m11(), expected)

    def test_failed_native_locked_next_is_honest_and_next_raster_recovers(self) -> None:
        self.open_lightbox(self.box, [self.landscape, self.vector, self.portrait], 0)
        self.box.actual_size()
        self.wait_lightbox(self.box)
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox(self.box)
        self.box.navigate(1)
        self.wait_lightbox(self.box)
        self.assertTrue(self.box.state.zoom_locked)
        self.assertEqual(self.box.state.mode, "actual")
        self.assertEqual(self.box._active_mode, "fit")
        self.assertFalse(self.box.native_loaded)
        self.assertIn("未切換 100%", self.box.info_label.text())
        self.assertFalse(self.box.mode_buttons["actual"].isChecked())
        self.box.navigate(1)
        self.wait_lightbox(self.box)
        self.assertTrue(self.box.native_loaded)
        self.assertAlmostEqual(self.effective_zoom(), 1.0)
        self.assertIn("100% 原寸", self.box.info_label.text())
        self.assertNotIn("無法載入", self.box.info_label.text())

    def test_dpr_events_preserve_native_and_manual_physical_zoom_and_center(self) -> None:
        self.window.resize(900, 650)
        self.window.show()
        self.open_lightbox(self.box, [self.square], 0)
        self.box.actual_size()
        self.wait_lightbox(self.box)
        for manual in (False, True):
            if manual:
                QTest.keyClick(self.box, Qt.Key.Key_Plus)
                self.wait_lightbox(self.box)
            physical = 1.25 if manual else 1.0
            self.box.view.centerOn(1320, 1320)
            before = self.box.normalized_center()
            for dpr in (1.25, 2.0, 1.0):
                self.dpr = dpr
                QApplication.sendEvent(self.window, QEvent(QEvent.Type.DevicePixelRatioChange))
                self.app.processEvents()
                self.assertAlmostEqual(self.effective_zoom(), physical)
                center = self.box.normalized_center()
                self.assertAlmostEqual(center.x(), before.x(), delta=0.004)
                self.assertAlmostEqual(center.y(), before.y(), delta=0.004)

    def test_dpr_change_recomputes_small_image_fit_cap(self) -> None:
        self.open_lightbox(self.box, [self.small], 0)
        self.box.fit_width()
        self.wait_lightbox(self.box)
        for dpr in (1.25, 2.0, 1.0):
            self.dpr = dpr
            QApplication.sendEvent(self.box, QEvent(QEvent.Type.DevicePixelRatioChange))
            self.app.processEvents()
            self.assertAlmostEqual(self.effective_zoom(), 1.0)
            self.assertEqual(self.box._active_mode, "fit_width")

    def test_keyboard_zoom_promotes_bounded_preview_without_zoom_jump(self) -> None:
        wide = self.root / "wide.png"
        Image.new("RGB", (8000, 8), "navy").save(wide)
        self.open_lightbox(self.box, [wide], 0)
        before_width = self.box.pix_item.boundingRect().width() * self.box.view.transform().m11()
        self.wheel(0)
        self.assertFalse(self.box.native_loaded)
        QTest.keyClick(self.box, Qt.Key.Key_Plus)
        self.wait_lightbox(self.box)
        self.assertTrue(self.box.native_loaded)
        after_width = self.box.pix_item.boundingRect().width() * self.box.view.transform().m11()
        self.assertAlmostEqual(after_width / before_width, 1.25)
        self.assertEqual(self.box.state.mode, "manual")

    def test_unavailable_preview_keyboard_zoom_is_not_persisted_as_source_zoom_or_locked(self) -> None:
        self.open_lightbox(self.box, [self.vector], 0)
        QTest.keyClick(self.box, Qt.Key.Key_Plus)
        self.wait_lightbox(self.box)
        self.assertFalse(self.box.native_loaded)
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox(self.box)
        self.assertFalse(self.box.state.zoom_locked)
        self.assertFalse(self.box.zoom_lock_button.isChecked())
        saved = settings.read_settings(self.path)
        self.assertEqual(saved["viewer_mode"], "fit")
        self.assertFalse(saved["viewer_zoom_locked"])
        self.assertNotIn("125% 原寸", self.box.info_label.text())

    def test_viewer_and_folder_saves_merge_unknown_fields_and_restore_locked_mode(self) -> None:
        initial = {"last_folder": str(self.images), "unrelated": {"retained": [1, 2]}, "future_viewer_option": "keep"}
        self.path.write_text(json.dumps(initial), encoding="utf-8")
        self.open_lightbox(self.box, [self.landscape], 0)
        self.box.fit_height()
        self.wait_lightbox(self.box)
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox(self.box)
        new_folder = self.root / "another-folder"
        new_folder.mkdir()
        self.window.open_folder(new_folder)
        saved = settings.read_settings(self.path)
        self.assertEqual(saved["last_folder"], str(new_folder.resolve()))
        self.assertEqual(saved["unrelated"], initial["unrelated"])
        self.assertEqual(saved["future_viewer_option"], "keep")
        fresh = ui.Lightbox(self.window)
        self.open_lightbox(fresh, [self.portrait], 0)
        self.assertEqual(fresh.state.mode, "fit_height")
        self.assertTrue(fresh.state.zoom_locked)
        self.assertEqual(fresh._active_mode, "fit_height")
        self.assertFalse(self.path.read_bytes().startswith(b"\xef\xbb\xbf"))

    def test_manual_native_zoom_is_restored_by_new_viewer(self) -> None:
        self.open_lightbox(self.box, [self.landscape], 0)
        self.box.actual_size()
        self.wait_lightbox(self.box)
        QTest.keyClick(self.box, Qt.Key.Key_Plus)
        self.wait_lightbox(self.box)
        self.box.toggle_zoom_lock(True)
        self.wait_lightbox(self.box)
        fresh = ui.Lightbox(self.window)
        self.open_lightbox(fresh, [self.portrait], 0)
        self.assertTrue(fresh.native_loaded)
        self.assertEqual(fresh.state.mode, "manual")
        self.assertTrue(fresh.state.zoom_locked)
        self.assertAlmostEqual(fresh.view.transform().m11() * fresh.view.viewport().devicePixelRatioF(), 1.25)

    def test_invalid_viewer_settings_are_visible_and_do_not_crash_or_rewrite(self) -> None:
        for change in ({"viewer_mode": "unknown"}, {"viewer_mode": []}, {"viewer_zoom_locked": "false"}, {"viewer_physical_zoom": True}, {"viewer_physical_zoom": float("nan")}, {"viewer_physical_zoom": 1000}, {"viewer_physical_zoom": 10 ** 1000}, {"viewer_mode": "actual", "viewer_physical_zoom": 2}):
            with self.subTest(change=change):
                self.path.write_text(json.dumps(change), encoding="utf-8")
                before = self.path.read_bytes()
                self.warning.reset_mock()
                fresh = ui.Lightbox(self.window)
                self.assertEqual(fresh.state, ViewerState())
                self.assertEqual(self.path.read_bytes(), before)
                self.warning.assert_called_once()

    def test_corrupt_existing_settings_are_not_overwritten_by_viewer_or_folder_save(self) -> None:
        self.path.write_bytes(b"{invalid json")
        before = self.path.read_bytes()
        fresh = ui.Lightbox(self.window)
        self.open_lightbox(fresh, [self.landscape], 0)
        fresh.fit_width()
        self.wait_lightbox(fresh)
        ui.save_start_folder(self.images, self.window)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertGreaterEqual(self.warning.call_count, 3)

    def test_atomic_settings_failure_preserves_previous_bytes_and_reports_error(self) -> None:
        self.open_lightbox(self.box, [self.landscape], 0)
        before = self.path.read_bytes()
        with patch.object(settings.os, "replace", side_effect=PermissionError("locked settings")):
            self.box.fit_width()
            self.wait_lightbox(self.box)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.box._active_mode, "fit_width")
        self.assertEqual(list(self.state_dir.glob("settings-*.tmp")), [])
        self.warning.assert_called_once()
        self.assertEqual(self.warning.call_args.args[1], "檢視設定未儲存")

    def test_axis_fit_uses_original_pixels_beyond_bounded_preview(self) -> None:
        self.window.resize(1500, 1050)
        wide = self.root / "wide-native.png"
        tall = self.root / "tall-native.png"
        Image.new("RGB", (8000, 800), "navy").save(wide)
        Image.new("RGB", (800, 8000), "navy").save(tall)
        for path, mode, axis in ((wide, "fit_height", "height"), (tall, "fit_width", "width")):
            for dpr in (1.0, 1.25, 2.0):
                with self.subTest(mode=mode, dpr=dpr):
                    self.dpr = dpr
                    self.box.state.mode = "fit"
                    self.open_lightbox(self.box, [path], 0)
                    self.assertEqual(getattr(self.box.pix_item.pixmap(), axis)(), 600)
                    self.box.select_mode(mode)
                    self.wait_lightbox(self.box)
                    self.assertTrue(self.box.native_loaded)
                    source = getattr(self.box.pix_item.pixmap(), axis)()
                    viewport = getattr(self.box.view.viewport(), axis)()
                    displayed = source * self.box.view.transform().m11() * dpr
                    self.assertEqual(source, 800)
                    self.assertAlmostEqual(displayed, min(viewport * dpr, 800))

    def test_axis_fit_decode_failure_preserves_preview_without_false_native(self) -> None:
        self.open_lightbox(self.box, [self.landscape], 0)
        before = self.box.pix_item.pixmap().cacheKey()
        transform = self.box.view.transform()
        with patch.object(thumbnailer, "make_viewer_original_image", return_value=QImage()):
            self.box.fit_width()
            self.wait_lightbox(self.box)
        self.assertEqual(self.box.pix_item.pixmap().cacheKey(), before)
        self.assertEqual(self.box.view.transform(), transform)
        self.assertFalse(self.box.native_loaded)
        self.assertEqual(self.box._active_mode, "fit")
        self.assertIn("無法載入原寸", self.box.info_label.text())


if __name__ == "__main__":
    unittest.main()
