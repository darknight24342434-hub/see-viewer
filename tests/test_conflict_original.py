"""Behavioral checks for the conflict comparison's true photo 1:1 mode."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QGraphicsView, QLabel, QPushButton

from src.bridge_app import file_operation_dialogs as dialogs, thumbnailer, xmp_workflow
from src.bridge_app import conflict_zoom as zoom_module
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class ConflictOriginalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-original-", dir=base))

    def conflict(self, source: Path, target: Path) -> xmp_workflow.FileConflict:
        return xmp_workflow.FileConflict(
            source=source,
            target=target,
            source_sidecar=None,
            target_sidecar=None,
            replace_allowed=True,
            replace_reason="",
            guards={},
        )

    def write_pattern_image(self, path: Path, size: tuple[int, int]) -> dict[tuple[int, int], tuple[int, int, int]]:
        path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", size, (21, 33, 45))
        draw = ImageDraw.Draw(image)
        markers = {
            (17, 23): (240, 20, 30),
            (size[0] // 2, size[1] // 2): (16, 230, 44),
            (size[0] - 31, size[1] - 37): (22, 37, 235),
            (size[0] // 3, size[1] // 4): (248, 201, 18),
        }
        for (x, y), color in markers.items():
            draw.rectangle((x, y, x + 5, y + 5), fill=color)
        image.save(path, format="PNG")
        return markers

    def wait_until(self, predicate, timeout=8.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def wait_tasks(self):
        self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))

    def wait_original_state(self, zoom, roles=("source", "target")):
        def ready():
            for role in roles:
                pane = zoom._panes[role]
                if pane.original_image is None or not pane.is_original_size:
                    return False
                physical_scale = pane.view.transform().m11() * pane.view.devicePixelRatioF()
                if abs(physical_scale - pane.original_zoom_ratio) > 0.02:
                    return False
            return True
        self.assertTrue(self.wait_until(ready), "native image/physical scale did not settle")

    def make_zoom(self, source_size=(2880, 1920), target_size=(3600, 2400)):
        source = self.root / "source-pattern.png"
        target = self.root / "target-pattern.png"
        self.source_markers = self.write_pattern_image(source, source_size)
        self.target_markers = self.write_pattern_image(target, target_size)
        zoom = ConflictZoomDialog(self.conflict(source, target))
        zoom.show()
        source_view = zoom.findChild(QGraphicsView, "conflictZoom來源View")
        target_view = zoom.findChild(QGraphicsView, "conflictZoom目的地View")
        button = zoom.findChild(QPushButton, "conflictZoomOriginal1to1")
        self.assertIsNotNone(source_view)
        self.assertIsNotNone(target_view)
        self.assertIsNotNone(button)
        self.assertTrue(self.wait_until(lambda: all(
            pane._preview_pixmap is not None for pane in zoom._panes.values()
        )))
        self.app.processEvents()
        return zoom, source_view, target_view, button

    def close_zoom(self, zoom):
        if zoom is not None:
            zoom.reject()
        self.wait_tasks()

    def click_side(self, view):
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=view.viewport().rect().center())
        self.app.processEvents()

    def drag(self, view, dx=-70, dy=-35):
        start = view.viewport().rect().center()
        end = start + QPoint(dx, dy)
        before = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), end, 40)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()
        return before, (view.horizontalScrollBar().value(), view.verticalScrollBar().value())

    def test_full_resolution_decode_keeps_native_dimensions_pixels_and_one_dpr_pixmap(self):
        zoom, source_view, target_view, button = self.make_zoom()
        source_preview = zoom._panes["source"]._preview_pixmap
        self.assertLessEqual(max(source_preview.width(), source_preview.height()), 2048)
        self.click_side(source_view)
        button.click()
        self.wait_original_state(zoom)
        for role, view, path, markers in (
            ("source", source_view, zoom.conflict.source, self.source_markers),
            ("target", target_view, zoom.conflict.target, self.target_markers),
        ):
            pane = zoom._panes[role]
            native = pane.original_image
            self.assertEqual((native.width(), native.height()), Image.open(path).size)
            self.assertEqual(native.devicePixelRatio(), 1.0)
            self.assertTrue(pane.is_original_size)
            self.assertAlmostEqual(pane.original_zoom_ratio, 1.0, delta=0.01)
            decoded = native.toImage()
            for (x, y), rgb in markers.items():
                color = decoded.pixelColor(x, y)
                self.assertEqual((color.red(), color.green(), color.blue()), rgb)
            self.assertAlmostEqual(view.transform().m11() * view.devicePixelRatioF(), 1.0, delta=0.02)
            self.assertIn(f"{native.width()} × {native.height()} px", pane.status_label.text())
        self.assertIn("已載入", zoom.findChild(QLabel, "conflictZoomOriginalStatus").text())
        self.close_zoom(zoom)

    def test_synchronized_original_uses_native_one_to_one_for_different_dimensions_and_syncs_pan(self):
        zoom, source_view, target_view, button = self.make_zoom((2880, 1920), (3600, 2400))
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        self.assertTrue(sync.isChecked())
        self.click_side(source_view)
        button.click()
        self.wait_original_state(zoom)
        for pane in zoom._panes.values():
            self.assertTrue(pane.is_original_size)
            self.assertAlmostEqual(pane.original_zoom_ratio, 1.0, delta=0.01)
        self.assertAlmostEqual(source_view.transform().m11() * source_view.devicePixelRatioF(), 1.0, delta=0.02)
        self.assertAlmostEqual(target_view.transform().m11() * target_view.devicePixelRatioF(), 1.0, delta=0.02)
        self.drag(source_view, -100, -60)
        self.assertNotEqual(zoom._panes["source"].normalized_center, (0.5, 0.5))
        self.assertAlmostEqual(zoom._panes["source"].normalized_center[0], zoom._panes["target"].normalized_center[0], delta=0.03)
        self.assertAlmostEqual(zoom._panes["source"].normalized_center[1], zoom._panes["target"].normalized_center[1], delta=0.03)
        self.close_zoom(zoom)

    def test_original_zoom_fit_and_sync_toggle_keep_ratio_and_mode_consistent(self):
        zoom, source_view, target_view, button = self.make_zoom()
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        self.click_side(source_view)
        button.click()
        self.wait_original_state(zoom)
        zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.assertTrue(self.wait_until(lambda: all(abs(pane.original_zoom_ratio - 1.25) < 0.02 for pane in zoom._panes.values())))
        self.assertTrue(all(pane.is_original_size for pane in zoom._panes.values()))
        self.assertAlmostEqual(zoom._panes["source"].original_zoom_ratio, 1.25, delta=0.02)
        self.assertAlmostEqual(zoom._panes["target"].original_zoom_ratio, 1.25, delta=0.02)
        sync.setChecked(False)
        self.click_side(target_view)
        self.assertEqual(zoom._active_role, "target", "target-pane click did not update the active side")
        zoom.findChild(QPushButton, "conflictZoomOut").click()
        self.assertAlmostEqual(zoom._panes["target"].original_zoom_ratio, 1.0, delta=0.02)
        self.assertAlmostEqual(zoom._panes["source"].original_zoom_ratio, 1.25, delta=0.02)
        sync.setChecked(True)
        self.assertTrue(
            self.wait_until(lambda: all(abs(pane.original_zoom_ratio - 1.0) < 0.02 for pane in zoom._panes.values())),
            f"sync did not adopt target state; active={zoom._active_role}, "
            f"ratios={[(role, pane.original_zoom_ratio, pane.is_original_size) for role, pane in zoom._panes.items()]}",
        )
        self.assertAlmostEqual(zoom._panes["source"].original_zoom_ratio, 1.0, delta=0.02)
        self.assertAlmostEqual(zoom._panes["target"].original_zoom_ratio, 1.0, delta=0.02)
        zoom.findChild(QPushButton, "conflictZoomFit").click()
        self.assertTrue(self.wait_until(lambda: not any(pane.is_original_size for pane in zoom._panes.values())))
        self.assertTrue(all(abs(pane.zoom_multiplier - 1.0) < 0.02 for pane in zoom._panes.values()))
        self.close_zoom(zoom)

    def test_independent_mode_only_loads_and_scales_active_side_and_dpr_mapping_is_physical(self):
        zoom, source_view, target_view, button = self.make_zoom((3000, 1800), (3400, 2100))
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        calls = []
        decoder = thumbnailer.make_original_image

        def record(path, *, cancel_event=None):
            calls.append(Path(path))
            return decoder(path, cancel_event=cancel_event)

        with patch.object(dialogs, "make_original_image", side_effect=record):
            self.click_side(target_view)
            button.click()
            self.wait_original_state(zoom, ("target",))
        self.assertIsNone(zoom._panes["source"].original_image)
        self.assertFalse(zoom._panes["source"].is_original_size)
        self.assertEqual(calls, [zoom.conflict.target])
        target_state = zoom._panes["target"].normalized_center
        source_state = zoom._panes["source"].normalized_center
        source_scroll = (source_view.horizontalScrollBar().value(), source_view.verticalScrollBar().value())
        zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.assertAlmostEqual(zoom._panes["target"].original_zoom_ratio, 1.25, delta=0.02)
        self.assertFalse(zoom._panes["source"].is_original_size)
        self.assertEqual(zoom._panes["source"].normalized_center, source_state)
        before, after = self.drag(target_view, -80, -50)
        self.assertNotEqual(before, after)
        self.assertNotEqual(zoom._panes["target"].normalized_center, target_state)
        self.assertEqual(zoom._panes["source"].normalized_center, source_state)
        self.assertEqual(
            (source_view.horizontalScrollBar().value(), source_view.verticalScrollBar().value()),
            source_scroll,
        )
        for dpr in (1.0, 1.25, 2.0):
            self.assertAlmostEqual(zoom_module._physical_pixel_scale(dpr), 1.0 / dpr, places=6)
            self.assertAlmostEqual(zoom_module._physical_pixel_scale(dpr, 1.5), 1.5 / dpr, places=6)
        pane = zoom._panes["target"]
        self.assertEqual(pane.original_image.devicePixelRatio(), 1.0)
        self.assertAlmostEqual(target_view.transform().m11(), 1.25 / target_view.devicePixelRatioF(), delta=0.02)
        self.close_zoom(zoom)

    def test_original_decoder_uses_full_raw_debayer_without_embedded_thumbnail(self):
        raw = self.root / "fixture.dng"
        raw.write_bytes(b"bounded raw decode contract fixture")
        result = QImage(2700, 1800, QImage.Format.Format_RGB32)
        result.fill(Qt.GlobalColor.green)
        with patch.object(thumbnailer, "render_raw_image", return_value=result) as render:
            decoded = thumbnailer.make_original_image(raw)
        self.assertEqual((decoded.width(), decoded.height()), (2700, 1800))
        kwargs = render.call_args.kwargs
        self.assertIsNone(render.call_args.args[1])
        self.assertFalse(kwargs["prefer_embedded"])
        self.assertFalse(kwargs["allow_embedded_fallback"])

    def test_pending_load_fit_cancels_stale_result_and_newer_request_wins_then_close_is_safe(self):
        zoom, source_view, target_view, button = self.make_zoom((2880, 1920), (3400, 2200))
        entered = threading.Event()
        release = threading.Event()
        calls = []
        original = dialogs.make_original_image

        def delayed(path, *, cancel_event=None):
            path = Path(path)
            calls.append(path)
            entered.set()
            release.wait(5.0)
            return original(path, cancel_event=cancel_event)

        with patch.object(dialogs, "make_original_image", side_effect=delayed):
            self.click_side(source_view)
            button.click()
            self.assertTrue(entered.wait(5.0), "the original-resolution worker did not start")
            first_cancel = zoom._original_cancels["source"]
            zoom.findChild(QPushButton, "conflictZoomFit").click()
            self.assertTrue(first_cancel.is_set())
            zoom.findChild(QCheckBox, "conflictSyncToggle").setChecked(False)
            self.click_side(target_view)
            button.click()
            release.set()
            self.assertTrue(self.wait_until(lambda: not zoom._original_tasks))
            self.app.processEvents()
        self.assertFalse(zoom._panes["source"].is_original_size)
        self.assertIsNone(zoom._panes["source"].original_image)
        self.assertTrue(zoom._panes["target"].is_original_size)
        self.assertEqual(zoom._panes["target"].original_image.width(), 3400)
        self.close_zoom(zoom)

    def test_close_during_slow_original_load_and_unsupported_or_failed_input_never_claim_1to1(self):
        zoom, source_view, _target_view, button = self.make_zoom()
        entered = threading.Event()
        release = threading.Event()
        original = dialogs.make_original_image

        def delayed(path, *, cancel_event=None):
            entered.set()
            release.wait(5.0)
            return original(path, cancel_event=cancel_event)

        with patch.object(dialogs, "make_original_image", side_effect=delayed):
            self.click_side(source_view)
            button.click()
            self.assertTrue(entered.wait(5.0))
            zoom.reject()
            release.set()
            self.wait_tasks()
        self.assertIsNone(zoom._panes["source"].original_image)

        source = self.root / "ordinary.png"
        self.write_pattern_image(source, (800, 600))
        pdf = self.root / "unsupported.pdf"
        pdf.write_bytes(b"not a PDF but classified as one")
        unsupported = ConflictZoomDialog(self.conflict(source, pdf))
        unsupported.show()
        self.assertTrue(self.wait_until(lambda: unsupported._panes["source"]._preview_pixmap is not None))
        target_view = unsupported.findChild(QGraphicsView, "conflictZoom目的地View")
        original_button = unsupported.findChild(QPushButton, "conflictZoomOriginal1to1")
        self.click_side(target_view)
        self.assertFalse(original_button.isEnabled())
        self.assertFalse(unsupported._panes["target"].is_original_size)
        self.assertIsNone(unsupported._panes["target"].original_image)
        self.close_zoom(unsupported)

        movie = self.root / "unsupported.mov"
        movie.write_bytes(b"not a movie but classified as video")
        with patch.object(dialogs, "make_preview_image", return_value=QImage()):
            unsupported_video = ConflictZoomDialog(self.conflict(source, movie))
            unsupported_video._activate_pane("target")
            video_button = unsupported_video.findChild(QPushButton, "conflictZoomOriginal1to1")
            self.assertFalse(video_button.isEnabled())
            self.assertFalse(unsupported_video._panes["target"].is_original_size)
            self.assertIsNone(unsupported_video._panes["target"].original_image)
            self.close_zoom(unsupported_video)

        failed, failed_source_view, _failed_target_view, failed_button = self.make_zoom()
        failed.findChild(QCheckBox, "conflictSyncToggle").setChecked(False)
        with patch.object(dialogs, "make_original_image", return_value=QImage()):
            self.click_side(failed_source_view)
            failed_button.click()
            self.assertTrue(self.wait_until(lambda: "無法載入" in failed.findChild(QLabel, "conflictZoomOriginalStatus").text()))
        self.assertFalse(failed._panes["source"].is_original_size)
        self.assertIsNone(failed._panes["source"].original_image)
        self.assertIn("保留目前預覽", failed._panes["source"].status_label.text())
        self.close_zoom(failed)

    def test_sync_enable_while_other_side_has_pending_original_cancels_that_intent(self):
        zoom, source_view, target_view, button = self.make_zoom()
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        entered = threading.Event()
        release = threading.Event()
        original = dialogs.make_original_image

        def delayed(path, *, cancel_event=None):
            entered.set()
            release.wait(5.0)
            return original(path, cancel_event=cancel_event)

        with patch.object(dialogs, "make_original_image", side_effect=delayed):
            self.click_side(source_view)
            button.click()
            self.assertTrue(entered.wait(5.0))
            stale_token = zoom._original_cancels["source"]
            self.click_side(target_view)
            sync.setChecked(True)
            self.assertTrue(stale_token.is_set())
            release.set()
            self.wait_tasks()
        self.assertFalse(any(pane.is_original_size for pane in zoom._panes.values()))
        self.assertTrue(all(pane.original_image is None for pane in zoom._panes.values()))
        self.close_zoom(zoom)

    def test_changed_file_does_not_reuse_cached_original_pixels(self):
        zoom, source_view, _target_view, button = self.make_zoom()
        zoom.findChild(QCheckBox, "conflictSyncToggle").setChecked(False)
        self.click_side(source_view)
        button.click()
        self.wait_original_state(zoom, ("source",))
        pane = zoom._panes["source"]
        stale_pixmap = pane.original_image
        replacement = Image.new("RGB", (2880, 1920), (190, 12, 77))
        replacement.save(zoom.conflict.source, format="PNG")
        self.click_side(source_view)
        button.click()
        self.assertTrue(self.wait_until(lambda: "變更" in zoom.findChild(QLabel, "conflictZoomOriginalStatus").text()))
        self.assertFalse(pane.is_original_size)
        self.assertIsNone(pane.original_image)
        self.assertIsNot(pane._display_pixmap, stale_pixmap)
        self.close_zoom(zoom)

    def test_late_failed_preview_callback_cannot_overwrite_successful_original_status(self):
        source = self.root / "slow-source.png"
        target = self.root / "slow-target.png"
        self.source_markers = self.write_pattern_image(source, (3000, 1800))
        self.target_markers = self.write_pattern_image(target, (3200, 2000))
        entered = threading.Event()
        release = threading.Event()

        def slow_failed_preview(path, size, *, cancel_event=None):
            entered.set()
            release.wait(5.0)
            return QImage()

        with patch.object(dialogs, "make_preview_image", side_effect=slow_failed_preview):
            zoom = ConflictZoomDialog(self.conflict(source, target))
            zoom.show()
            zoom.findChild(QCheckBox, "conflictSyncToggle").setChecked(False)
            source_view = zoom.findChild(QGraphicsView, "conflictZoom來源View")
            button = zoom.findChild(QPushButton, "conflictZoomOriginal1to1")
            self.assertTrue(entered.wait(5.0))
            self.click_side(source_view)
            button.click()
            self.wait_original_state(zoom, ("source",))
            ready_status = zoom.findChild(QLabel, "conflictZoomOriginalStatus").text()
            release.set()
            self.wait_tasks()
            self.assertEqual(zoom.findChild(QLabel, "conflictZoomOriginalStatus").text(), ready_status)
            self.assertTrue(zoom._panes["source"].is_original_size)
            self.assertEqual(zoom._panes["source"].status_label.text(), "原始尺寸 1:1 · 3000 × 1800 px")
            self.close_zoom(zoom)


if __name__ == "__main__":
    unittest.main()
