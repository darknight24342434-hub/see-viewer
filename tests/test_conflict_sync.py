"""User-level synchronization checks for the enlarged conflict comparison."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import Qt, QPoint
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QGraphicsView, QLabel, QPushButton

from src.bridge_app import file_operation_dialogs as dialogs, xmp_workflow
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class ConflictSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-sync-", dir=base))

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

    def write_image(self, path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(path, format="PNG")

    def wait_until(self, predicate, timeout=5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def wait_for_tasks(self):
        self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))

    def make_zoom(self, source_size=(1600, 900), target_size=(800, 450)):
        source = self.root / f"source-{source_size[0]}x{source_size[1]}.png"
        target = self.root / f"target-{target_size[0]}x{target_size[1]}.png"
        self.write_image(source, source_size, (220, 20, 20))
        self.write_image(target, target_size, (20, 20, 220))
        zoom = ConflictZoomDialog(self.conflict(source, target))
        zoom.show()
        source_view = zoom.findChild(QGraphicsView, "conflictZoom來源View")
        target_view = zoom.findChild(QGraphicsView, "conflictZoom目的地View")
        self.assertIsNotNone(source_view)
        self.assertIsNotNone(target_view)
        self.assertTrue(self.wait_until(lambda:
            bool(source_view.scene().items()) and bool(target_view.scene().items())
        ))
        self.app.processEvents()
        return zoom, source_view, target_view

    @staticmethod
    def actual_center(view: QGraphicsView) -> tuple[float, float]:
        items = view.scene().items()
        if not items:
            return (0.5, 0.5)
        bounds = items[0].boundingRect()
        center = view.mapToScene(view.viewport().rect().center())
        return (
            max(0.0, min(1.0, (center.x() - bounds.left()) / bounds.width())),
            max(0.0, min(1.0, (center.y() - bounds.top()) / bounds.height())),
        )

    def drag(self, view: QGraphicsView, dx=-70, dy=-35):
        start = view.viewport().rect().center()
        end = start + QPoint(dx, dy)
        before = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
        QTest.mousePress(view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(view.viewport(), end, 50)
        QTest.mouseRelease(view.viewport(), Qt.MouseButton.LeftButton, pos=end)
        self.app.processEvents()
        after = (view.horizontalScrollBar().value(), view.verticalScrollBar().value())
        return before, after

    @staticmethod
    def close_zoom(zoom):
        zoom.reject()

    def test_default_sync_matches_relative_zoom_and_mouse_pan_for_different_resolutions(self):
        zoom, source_view, target_view = self.make_zoom((1600, 900), (800, 450))
        toggle = zoom.findChild(QCheckBox, "conflictSyncToggle")
        self.assertTrue(toggle.isChecked())
        self.assertAlmostEqual(zoom._panes["source"].zoom_multiplier, 1.0, places=4)
        self.assertAlmostEqual(zoom._panes["target"].zoom_multiplier, 1.0, places=4)
        self.assertEqual(zoom.findChild(QLabel, "conflictActivePane").text().split("：")[-1].rstrip("）"), "來源")

        for _ in range(5):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
            self.app.processEvents()
        self.assertAlmostEqual(
            zoom._panes["source"].zoom_multiplier,
            zoom._panes["target"].zoom_multiplier,
            delta=0.02,
        )
        before_center = self.actual_center(source_view)
        before, after = self.drag(source_view, -80, -35)
        self.assertNotEqual(before, after, "a real mouse drag should move the source scrollbars")
        self.assertNotEqual(self.actual_center(source_view), before_center)
        self.assertAlmostEqual(zoom._panes["source"].normalized_center[0], zoom._panes["target"].normalized_center[0], delta=0.03)
        self.assertAlmostEqual(zoom._panes["source"].normalized_center[1], zoom._panes["target"].normalized_center[1], delta=0.03)
        self.assertAlmostEqual(self.actual_center(source_view)[0], self.actual_center(target_view)[0], delta=0.04)
        self.assertAlmostEqual(self.actual_center(source_view)[1], self.actual_center(target_view)[1], delta=0.04)
        zoom.reject()
        self.wait_for_tasks()

    def test_independent_mode_buttons_shortcuts_fit_and_mouse_pan_only_change_active_side(self):
        zoom, source_view, target_view = self.make_zoom((1600, 900), (900, 1600))
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        self.assertIn("各自操作", zoom.findChild(QLabel, "conflictActivePane").text())

        QTest.mouseClick(target_view.viewport(), Qt.MouseButton.LeftButton, pos=target_view.viewport().rect().center())
        self.assertIn("目的地", zoom.findChild(QLabel, "conflictActivePane").text())
        source_before = zoom._panes["source"].zoom_multiplier
        target_before = zoom._panes["target"].zoom_multiplier
        zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.assertGreater(zoom._panes["target"].zoom_multiplier, target_before)
        self.assertAlmostEqual(zoom._panes["source"].zoom_multiplier, source_before, places=4)

        target_state = (zoom._panes["target"].zoom_multiplier, zoom._panes["target"].normalized_center)
        QTest.mouseClick(source_view.viewport(), Qt.MouseButton.LeftButton, pos=source_view.viewport().rect().center())
        self.assertIn("來源", zoom.findChild(QLabel, "conflictActivePane").text())
        source_before = zoom._panes["source"].zoom_multiplier
        QTest.keyClick(source_view, Qt.Key.Key_Plus)
        self.app.processEvents()
        self.assertGreater(zoom._panes["source"].zoom_multiplier, source_before)
        self.assertAlmostEqual(zoom._panes["target"].zoom_multiplier, target_state[0], places=4)
        zoom.findChild(QPushButton, "conflictZoomFit").click()
        self.assertAlmostEqual(zoom._panes["source"].zoom_multiplier, 1.0, places=4)
        self.assertAlmostEqual(zoom._panes["target"].zoom_multiplier, target_state[0], places=4)

        QTest.mouseClick(target_view.viewport(), Qt.MouseButton.LeftButton, pos=target_view.viewport().rect().center())
        for _ in range(5):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
        source_state = zoom._panes["source"].normalized_center
        source_scroll = (
            source_view.horizontalScrollBar().value(),
            source_view.verticalScrollBar().value(),
        )
        before_scroll = (target_view.horizontalScrollBar().value(), target_view.verticalScrollBar().value())
        _, after_scroll = self.drag(target_view, -90, -55)
        self.assertNotEqual(before_scroll, after_scroll, "a real target drag should change its scrollbars")
        self.assertEqual(zoom._panes["source"].normalized_center, source_state)
        self.assertEqual(
            (source_view.horizontalScrollBar().value(), source_view.verticalScrollBar().value()),
            source_scroll,
            "target panning must not change the inactive source view's scroll position",
        )
        self.assertNotEqual(zoom._panes["target"].normalized_center, zoom._panes["source"].normalized_center)
        zoom.reject()
        self.wait_for_tasks()

    def test_turning_sync_on_adopts_active_state_and_repeated_toggles_do_not_drift(self):
        zoom, source_view, target_view = self.make_zoom((1600, 900), (900, 1600))
        sync = zoom.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        for _ in range(4):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
        QTest.mouseClick(target_view.viewport(), Qt.MouseButton.LeftButton, pos=target_view.viewport().rect().center())
        for _ in range(5):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.drag(target_view, -80, -40)
        self.app.processEvents()
        target = zoom._panes["target"]
        source = zoom._panes["source"]
        active_state = (target.zoom_multiplier, target.normalized_center)
        self.assertNotAlmostEqual(source.zoom_multiplier, active_state[0], delta=0.05)

        sync.setChecked(True)
        self.app.processEvents()
        self.assertAlmostEqual(source.zoom_multiplier, active_state[0], delta=0.02)
        self.assertAlmostEqual(target.zoom_multiplier, active_state[0], delta=0.02)
        for _ in range(4):
            sync.setChecked(False)
            sync.setChecked(True)
            self.app.processEvents()
        self.assertAlmostEqual(target.zoom_multiplier, active_state[0], delta=0.03)
        self.assertAlmostEqual(source.zoom_multiplier, active_state[0], delta=0.03)
        self.assertAlmostEqual(source.normalized_center[0], target.normalized_center[0], delta=0.03)
        self.assertAlmostEqual(source.normalized_center[1], target.normalized_center[1], delta=0.03)
        zoom.reject()
        self.wait_for_tasks()

    def test_aspect_ratio_edge_pan_clamps_each_image_center_without_invalid_scroll_values(self):
        zoom, source_view, target_view = self.make_zoom((2400, 900), (900, 2400))
        for _ in range(7):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
        for _ in range(5):
            self.drag(source_view, -120, -100)
        self.app.processEvents()
        for role, view in (("source", source_view), ("target", target_view)):
            center = zoom._panes[role].normalized_center
            rendered_center = self.actual_center(view)
            self.assertGreaterEqual(center[0], 0.0)
            self.assertLessEqual(center[0], 1.0)
            self.assertGreaterEqual(center[1], 0.0)
            self.assertLessEqual(center[1], 1.0)
            self.assertGreaterEqual(rendered_center[0], 0.0)
            self.assertLessEqual(rendered_center[0], 1.0)
            self.assertGreaterEqual(rendered_center[1], 0.0)
            self.assertLessEqual(rendered_center[1], 1.0)
            self.assertAlmostEqual(center[0], rendered_center[0], delta=0.08)
            self.assertAlmostEqual(center[1], rendered_center[1], delta=0.08)
            self.assertGreaterEqual(view.horizontalScrollBar().value(), view.horizontalScrollBar().minimum())
            self.assertLessEqual(view.horizontalScrollBar().value(), view.horizontalScrollBar().maximum())
            self.assertGreaterEqual(view.verticalScrollBar().value(), view.verticalScrollBar().minimum())
            self.assertLessEqual(view.verticalScrollBar().value(), view.verticalScrollBar().maximum())
        zoom.reject()
        self.wait_for_tasks()

    def test_delayed_second_decode_adopts_current_synced_zoom_and_pan_instead_of_resetting(self):
        source = self.root / "delayed-source.png"
        target = self.root / "delayed-target.png"
        self.write_image(source, (1600, 900), (220, 20, 20))
        self.write_image(target, (800, 450), (20, 20, 220))
        target_started = threading.Event()
        release_target = threading.Event()
        original_preview = dialogs.make_preview_image

        def delayed_preview(path, size, *, cancel_event=None):
            if path == target:
                target_started.set()
                release_target.wait(5)
            return original_preview(path, size, cancel_event=cancel_event)

        with patch.object(dialogs, "make_preview_image", side_effect=delayed_preview):
            zoom = ConflictZoomDialog(self.conflict(source, target))
            zoom.show()
            source_view = zoom.findChild(QGraphicsView, "conflictZoom來源View")
            target_view = zoom.findChild(QGraphicsView, "conflictZoom目的地View")
            self.assertTrue(self.wait_until(lambda: bool(source_view.scene().items())))
            self.assertTrue(target_started.wait(3))
            for _ in range(5):
                zoom.findChild(QPushButton, "conflictZoomIn").click()
            self.drag(source_view, -75, -35)
            self.app.processEvents()
            expected_zoom = zoom._panes["source"].zoom_multiplier
            expected_center = zoom._panes["source"].normalized_center
            zoom.resize(900, 620)
            self.app.processEvents()
            self.assertAlmostEqual(zoom._panes["source"].zoom_multiplier, expected_zoom, delta=0.03)
            self.assertAlmostEqual(zoom._panes["source"].normalized_center[0], expected_center[0], delta=0.04)
            self.assertAlmostEqual(zoom._panes["source"].normalized_center[1], expected_center[1], delta=0.04)
            release_target.set()
            self.assertTrue(self.wait_until(lambda: bool(target_view.scene().items())))
            self.assertAlmostEqual(zoom._panes["target"].zoom_multiplier, expected_zoom, delta=0.03)
            self.assertAlmostEqual(zoom._panes["target"].normalized_center[0], expected_center[0], delta=0.03)
            self.assertAlmostEqual(zoom._panes["target"].normalized_center[1], expected_center[1], delta=0.03)
            zoom.reject()
            self.wait_for_tasks()

    def test_resize_preserves_synced_state_and_empty_views_tolerate_controls_and_close(self):
        zoom, source_view, target_view = self.make_zoom((1600, 900), (800, 450))
        for _ in range(4):
            zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.drag(source_view, -55, -30)
        self.app.processEvents()
        source_state = (zoom._panes["source"].zoom_multiplier, zoom._panes["source"].normalized_center)
        zoom.resize(900, 620)
        self.app.processEvents()
        self.assertAlmostEqual(zoom._panes["source"].zoom_multiplier, source_state[0], delta=0.02)
        self.assertAlmostEqual(zoom._panes["target"].zoom_multiplier, source_state[0], delta=0.02)
        self.assertAlmostEqual(zoom._panes["source"].normalized_center[0], source_state[1][0], delta=0.04)
        self.assertAlmostEqual(zoom._panes["target"].normalized_center[1], source_state[1][1], delta=0.04)
        zoom.reject()
        self.wait_for_tasks()

        bad_source = self.root / "broken-source.png"
        bad_target = self.root / "broken-target.png"
        bad_source.write_bytes(b"broken")
        bad_target.write_bytes(b"broken")
        empty_zoom = ConflictZoomDialog(self.conflict(bad_source, bad_target))
        empty_zoom.show()
        empty_zoom.findChild(QCheckBox, "conflictSyncToggle").setChecked(False)
        empty_zoom.findChild(QPushButton, "conflictZoomIn").click()
        empty_zoom.findChild(QPushButton, "conflictZoomFit").click()
        empty_zoom.findChild(QCheckBox, "conflictSyncToggle").setChecked(True)
        self.assertTrue(self.wait_until(lambda:
            empty_zoom.findChild(QLabel, "conflictZoom來源Status").text() == "無法預覽此檔案"
            and empty_zoom.findChild(QLabel, "conflictZoom目的地Status").text() == "無法預覽此檔案"
        ))
        self.assertIsNone(empty_zoom.decision)
        empty_zoom.reject()
        self.wait_for_tasks()


if __name__ == "__main__":
    unittest.main()
