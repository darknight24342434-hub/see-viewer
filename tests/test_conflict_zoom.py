"""Behavioral checks for enlarged conflict comparison and returned decisions."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QEvent, Qt, QTimer, QPoint
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QDialog, QGraphicsView, QLabel, QPushButton

from src.bridge_app import file_operation_dialogs as dialogs, xmp_workflow
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class ConflictZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-zoom-", dir=base))

    def conflict(self, source: Path, target: Path, *, replace_allowed=True) -> xmp_workflow.FileConflict:
        return xmp_workflow.FileConflict(
            source=source,
            target=target,
            source_sidecar=None,
            target_sidecar=None,
            replace_allowed=replace_allowed,
            replace_reason="安全條件不符" if not replace_allowed else "",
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

    def wait_for_preview_tasks(self):
        self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))

    def find_zoom(self, parent):
        return parent.findChild(QDialog, "conflictZoomDialog")

    def schedule_zoom_action(self, parent, action: str, *, apply_all=True):
        def choose_when_open():
            zoom = self.find_zoom(parent)
            if zoom is None or not zoom.isVisible():
                QTimer.singleShot(10, choose_when_open)
                return
            checkbox = zoom.findChild(QCheckBox, "zoom_conflict_apply_all")
            checkbox.setChecked(apply_all)
            button = zoom.findChild(QPushButton, f"zoom_conflict_{action}")
            if button is None or not button.isEnabled():
                raise AssertionError(f"zoom decision button is missing or disabled: {action}")
            button.click()

        QTimer.singleShot(0, choose_when_open)

    def test_enlarged_source_and_target_decode_above_thumbnail_resolution_with_fit_zoom_and_drag(self):
        source = self.root / "wide source.png"
        target = self.root / "tall destination.png"
        self.write_image(source, (2048, 1024), (225, 15, 20))
        self.write_image(target, (1024, 2048), (15, 25, 225))
        conflict = self.conflict(source, target)
        zoom = ConflictZoomDialog(conflict)
        zoom.show()
        source_view = zoom.findChild(QGraphicsView, "conflictZoom來源View")
        target_view = zoom.findChild(QGraphicsView, "conflictZoom目的地View")
        self.assertIsNotNone(source_view)
        self.assertIsNotNone(target_view)
        self.assertTrue(self.wait_until(lambda:
            bool(source_view.scene().items()) and bool(target_view.scene().items())
        ))
        source_pix = source_view.scene().items()[0].pixmap()
        target_pix = target_view.scene().items()[0].pixmap()
        self.assertGreater(source_pix.width(), 240)
        self.assertGreater(target_pix.height(), 240)
        self.assertGreater(source_pix.width() / source_pix.height(), 1.9)
        self.assertLess(target_pix.width() / target_pix.height(), 0.6)
        source_center = source_pix.toImage().pixelColor(source_pix.width() // 2, source_pix.height() // 2)
        target_center = target_pix.toImage().pixelColor(target_pix.width() // 2, target_pix.height() // 2)
        self.assertGreater(source_center.red(), source_center.blue())
        self.assertGreater(target_center.blue(), target_center.red())
        source_name = zoom.findChild(QLabel, "conflictZoom來源Name")
        target_name = zoom.findChild(QLabel, "conflictZoom目的地Name")
        self.assertIn("來源", source_name.text())
        self.assertIn(source.name, source_name.toolTip())
        self.assertIn("目的地", target_name.text())
        self.assertIn(target.name, target_name.toolTip())

        initial_scale = source_view.transform().m11()
        zoom.findChild(QPushButton, "conflictZoomIn").click()
        self.assertGreater(source_view.transform().m11(), initial_scale)
        self.assertGreater(source_view.horizontalScrollBar().maximum(), 0)
        before_pan = source_view.horizontalScrollBar().value()
        start = source_view.viewport().rect().center()
        QTest.mousePress(source_view.viewport(), Qt.MouseButton.LeftButton, pos=start)
        QTest.mouseMove(source_view.viewport(), start + QPoint(-50, -25), 50)
        QTest.mouseRelease(source_view.viewport(), Qt.MouseButton.LeftButton, pos=start + QPoint(-50, -25))
        self.assertNotEqual(source_view.horizontalScrollBar().value(), before_pan)
        zoom.findChild(QPushButton, "conflictZoomFit").click()
        for role, view in (("source", source_view), ("target", target_view)):
            pane = zoom._panes[role]
            self.assertAlmostEqual(pane.zoom_multiplier, 1.0, places=4)
            self.assertAlmostEqual(pane.normalized_center[0], 0.5, delta=0.03)
            self.assertAlmostEqual(pane.normalized_center[1], 0.5, delta=0.03)
            item_bounds = view.mapFromScene(view.scene().items()[0].boundingRect()).boundingRect()
            viewport_bounds = view.viewport().rect().adjusted(-2, -2, 2, 2)
            self.assertTrue(
                viewport_bounds.contains(item_bounds),
                f"{role} image should fit inside its viewport after Fit",
            )
        zoom.reject()
        self.wait_for_preview_tasks()

    def test_each_parent_thumbnail_supports_mouse_or_keyboard_zoom_entry_and_escape_returns_pending(self):
        source = self.root / "source.png"
        target = self.root / "target.png"
        self.write_image(source, (400, 200), (210, 20, 20))
        self.write_image(target, (200, 400), (20, 20, 210))
        parent = dialogs.FileConflictDialog(self.conflict(source, target))
        parent.show()
        self.assertTrue(self.wait_until(lambda: all(
            not parent.findChild(QLabel, f"conflict_{role}_preview").pixmap().isNull()
            for role in ("source", "target")
        )))

        source_thumb = parent.findChild(QLabel, "conflict_source_preview")
        source_thumb.setFocus()
        QTimer.singleShot(0, lambda: self._close_zoom_with_back_when_visible(parent))
        QTest.mouseClick(source_thumb, Qt.MouseButton.LeftButton)
        self.assertTrue(parent.isVisible())
        self.assertIsNone(parent.decision)
        self.assertEqual(parent.result(), 0)
        self.wait_for_preview_tasks()

        target_thumb = parent.findChild(QLabel, "conflict_target_preview")
        target_thumb.setFocus()
        QTimer.singleShot(0, lambda: self._close_zoom_with_escape_when_visible(parent))
        QTest.keyClick(target_thumb, Qt.Key.Key_Return)
        self.assertTrue(parent.isVisible())
        self.assertIsNone(parent.decision)
        self.assertEqual(parent.result(), 0)
        parent.reject()
        self.wait_for_preview_tasks()

    def _close_zoom_with_back_when_visible(self, parent):
        zoom = self.find_zoom(parent)
        if zoom is None or not zoom.isVisible():
            QTimer.singleShot(10, lambda: self._close_zoom_with_back_when_visible(parent))
            return
        zoom.findChild(QPushButton, "zoom_conflict_cancel").click()

    def _close_zoom_with_escape_when_visible(self, parent):
        zoom = self.find_zoom(parent)
        if zoom is None or not zoom.isVisible():
            QTimer.singleShot(10, lambda: self._close_zoom_with_escape_when_visible(parent))
            return
        QTest.keyClick(zoom, Qt.Key.Key_Escape)

    def test_zoom_decision_returns_once_and_preserves_apply_all_for_each_choice(self):
        for action in ("skip", "keep_both", "replace"):
            with self.subTest(action=action):
                source = self.root / f"{action}-source.png"
                target = self.root / f"{action}-target.png"
                self.write_image(source, (64, 32), (180, 20, 20))
                self.write_image(target, (32, 64), (20, 20, 180))
                parent = dialogs.FileConflictDialog(self.conflict(source, target))
                finish_codes = []
                parent.finished.connect(finish_codes.append)
                parent.show()
                self.schedule_zoom_action(parent, action, apply_all=True)
                QTest.mouseClick(parent.findChild(QLabel, "conflict_source_preview"), Qt.MouseButton.LeftButton)
                self.assertEqual(parent.result(), QDialog.DialogCode.Accepted)
                self.assertEqual(len(finish_codes), 1)
                self.assertEqual(parent.decision.action, action)
                self.assertTrue(parent.decision.apply_all)
                self.assertTrue(parent.apply_all.isChecked())
                self.wait_for_preview_tasks()

    def test_unsafe_replace_is_disabled_and_escape_keeps_parent_conflict_open(self):
        source = self.root / "unsafe-source.png"
        target = self.root / "unsafe-target.png"
        self.write_image(source, (64, 32), (180, 20, 20))
        self.write_image(target, (32, 64), (20, 20, 180))
        parent = dialogs.FileConflictDialog(self.conflict(source, target, replace_allowed=False))
        parent.show()

        def press_escape_when_open():
            zoom = self.find_zoom(parent)
            if zoom is None or not zoom.isVisible():
                QTimer.singleShot(10, press_escape_when_open)
                return
            replace = zoom.findChild(QPushButton, "zoom_conflict_replace")
            self.assertFalse(replace.isEnabled())
            QTest.keyClick(zoom, Qt.Key.Key_Escape)

        QTimer.singleShot(0, press_escape_when_open)
        QTest.mouseClick(parent.findChild(QLabel, "conflict_target_preview"), Qt.MouseButton.LeftButton)
        self.assertTrue(parent.isVisible())
        self.assertEqual(parent.result(), 0)
        self.assertIsNone(parent.decision)
        self.assertFalse(parent.replace_button.isEnabled())
        self.assertEqual(source.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(target.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        parent.reject()
        self.wait_for_preview_tasks()

    def test_slow_zoom_decode_can_be_decided_without_waiting_and_late_result_is_safe_after_delete(self):
        source = self.root / "slow-source.png"
        target = self.root / "slow-target.png"
        self.write_image(source, (512, 256), (190, 10, 10))
        self.write_image(target, (256, 512), (10, 10, 190))
        parent = dialogs.FileConflictDialog(self.conflict(source, target))
        parent.show()
        self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))
        entered = threading.Event()
        release = threading.Event()
        tokens = []
        result = QImage(32, 32, QImage.Format.Format_RGB32)
        result.fill(Qt.GlobalColor.green)

        def slow_preview(path, size, *, cancel_event=None):
            tokens.append(cancel_event)
            entered.set()
            release.wait(4)
            return result

        def choose_while_loading():
            zoom = self.find_zoom(parent)
            if zoom is None or not zoom.isVisible() or len(tokens) < 2:
                QTimer.singleShot(10, choose_while_loading)
                return
            zoom.findChild(QPushButton, "zoom_conflict_keep_both").click()

        with patch.object(dialogs, "make_preview_image", side_effect=slow_preview):
            QTimer.singleShot(0, choose_while_loading)
            QTest.mouseClick(parent.findChild(QLabel, "conflict_source_preview"), Qt.MouseButton.LeftButton)
            self.assertTrue(entered.is_set())
            self.assertEqual(parent.decision.action, "keep_both")
            self.assertTrue(all(token.is_set() for token in tokens))
            parent.deleteLater()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            release.set()
            self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))

    def test_missing_and_corrupt_sources_have_clear_fallback_and_changed_input_is_rejected(self):
        missing = self.root / "missing.png"
        corrupt = self.root / "corrupt.png"
        corrupt.write_bytes(b"not an image")
        zoom = ConflictZoomDialog(self.conflict(missing, corrupt))
        zoom.show()
        missing_status = zoom.findChild(QLabel, "conflictZoom來源Status")
        corrupt_status = zoom.findChild(QLabel, "conflictZoom目的地Status")
        self.assertTrue(missing_status.text())
        self.assertTrue(self.wait_until(lambda: corrupt_status.text() == "無法預覽此檔案"))
        zoom.reject()
        self.wait_for_preview_tasks()

        source = self.root / "changing.png"
        target = self.root / "valid.png"
        self.write_image(source, (512, 256), (190, 10, 10))
        self.write_image(target, (256, 512), (10, 10, 190))
        entered = threading.Event()
        release = threading.Event()
        result = QImage(16, 16, QImage.Format.Format_RGB32)
        result.fill(Qt.GlobalColor.red)

        def blocked_preview(path, size, *, cancel_event=None):
            if path == source:
                entered.set()
                release.wait(4)
            return result

        with patch.object(dialogs, "make_preview_image", side_effect=blocked_preview):
            changing_zoom = ConflictZoomDialog(self.conflict(source, target))
            changing_zoom.show()
            self.assertTrue(entered.wait(2))
            source.write_bytes(b"new source bytes after zoom decode started")
            release.set()
            status = changing_zoom.findChild(QLabel, "conflictZoom來源Status")
            self.assertTrue(self.wait_until(lambda: "已變更" in status.text()))
            self.assertFalse(changing_zoom._panes["source"].view.scene().items())
            changing_zoom.reject()
            self.wait_for_preview_tasks()


if __name__ == "__main__":
    unittest.main()
