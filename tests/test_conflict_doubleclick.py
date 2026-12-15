"""Real Qt mouse-delivery tests for conflict-comparison double-click toggling."""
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
from PySide6.QtWidgets import QApplication, QCheckBox, QGraphicsView

from src.bridge_app import file_operation_dialogs as dialogs, xmp_workflow
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class ConflictDoubleClickTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-doubleclick-", dir=base))
        self._dialogs = []

    def tearDown(self):
        for dialog in self._dialogs:
            dialog.reject()
        self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks)

    def wait_until(self, predicate, timeout=8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def make_photo(self, path: Path, size=(2800, 1800)):
        path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", size, (40, 70, 100))
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 40, 90, 110), fill=(235, 20, 30))
        draw.rectangle((size[0] // 2, size[1] // 2, size[0] // 2 + 80, size[1] // 2 + 80), fill=(20, 230, 40))
        image.save(path, format="PNG")
        return path

    def make_dialog(self, *, target_kind="image", source_size=(2800, 1800)):
        source = self.make_photo(self.root / "source.png", source_size)
        if target_kind == "image":
            target = self.make_photo(self.root / "target.png", (3200, 2000))
        elif target_kind == "pdf":
            target = self.root / "unsupported.pdf"
            target.write_bytes(b"not a pdf; classified only to verify unsupported handling")
        else:
            target = self.root / "unsupported.mov"
            target.write_bytes(b"not a movie; classified only to verify unsupported handling")
        conflict = xmp_workflow.FileConflict(
            source=source, target=target, source_sidecar=None, target_sidecar=None,
            replace_allowed=True, replace_reason="", guards={},
        )
        dialog = ConflictZoomDialog(conflict)
        self._dialogs.append(dialog)
        dialog.show()
        source_view = dialog.findChild(QGraphicsView, "conflictZoom來源View")
        target_view = dialog.findChild(QGraphicsView, "conflictZoom目的地View")
        self.assertIsNotNone(source_view)
        self.assertIsNotNone(target_view)
        self.assertTrue(self.wait_until(lambda: dialog._panes["source"]._preview_pixmap is not None))
        if target_kind == "image":
            self.assertTrue(self.wait_until(lambda: dialog._panes["target"]._preview_pixmap is not None))
        self.app.processEvents()
        return dialog, source_view, target_view

    def double_click(self, view, button=Qt.MouseButton.LeftButton, position=None):
        point = position or view.viewport().rect().center()
        QTest.mouseDClick(view.viewport(), button, pos=point, delay=30)
        self.app.processEvents()

    def settle_native(self, dialog, roles=("source", "target")):
        def settled():
            for role in roles:
                pane = dialog._panes[role]
                if pane.original_image is None or not pane.is_original_size:
                    return False
                physical = pane.view.transform().m11() * pane.view.devicePixelRatioF()
                if abs(physical - pane.original_zoom_ratio) > 0.02:
                    return False
            return True
        self.assertTrue(self.wait_until(settled), "full-resolution state did not settle after mouse double-click")

    def settle_fit(self, dialog, roles=("source", "target")):
        self.assertTrue(self.wait_until(lambda: all(
            not dialog._panes[role].is_original_size and not dialog._original_desired[role]
            for role in roles
        )), "double-click did not return the selected pane(s) to fit")

    def test_sync_double_click_on_either_photo_enters_then_returns_both_to_fit(self):
        dialog, source_view, target_view = self.make_dialog()
        self.assertTrue(dialog.findChild(QCheckBox, "conflictSyncToggle").isChecked())
        self.double_click(source_view)
        self.settle_native(dialog)
        self.assertEqual(dialog._panes["source"].original_image.width(), 2800)
        self.assertEqual(dialog._panes["target"].original_image.width(), 3200)

        # A native-mode double click must toggle back to fit on both sides.
        self.double_click(target_view)
        self.settle_fit(dialog)
        for pane in dialog._panes.values():
            self.assertAlmostEqual(pane.zoom_multiplier, 1.0, delta=0.02)

    def test_independent_double_click_uses_clicked_side_even_when_other_was_initially_active(self):
        dialog, source_view, target_view = self.make_dialog()
        sync = dialog.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        dialog.findChild(QGraphicsView, "conflictZoom來源View").setFocus()
        self.app.processEvents()
        self.assertEqual(dialog._active_role, "source")

        self.double_click(target_view)
        self.settle_native(dialog, ("target",))
        self.assertIsNone(dialog._panes["source"].original_image)
        self.assertFalse(dialog._panes["source"].is_original_size)
        self.assertEqual(dialog._active_role, "target")

        self.double_click(source_view)
        self.settle_native(dialog, ("source",))
        self.assertEqual(dialog._active_role, "source")
        self.assertTrue(dialog._panes["target"].is_original_size)
        self.assertTrue(dialog._panes["source"].is_original_size)

        self.double_click(target_view)
        self.settle_fit(dialog, ("target",))
        self.assertTrue(dialog._panes["source"].is_original_size)

    def test_pending_decode_double_click_cancels_and_stale_result_cannot_restore_native(self):
        dialog, source_view, _target_view = self.make_dialog()
        sync = dialog.findChild(QCheckBox, "conflictSyncToggle")
        sync.setChecked(False)
        started = threading.Event()
        release = threading.Event()
        decoder = dialogs.make_original_image

        def delayed(path, *, cancel_event=None):
            started.set()
            release.wait(5.0)
            return decoder(path, cancel_event=cancel_event)

        with patch.object(dialogs, "make_original_image", side_effect=delayed):
            self.double_click(source_view)
            self.assertTrue(started.wait(5.0), "double-click did not start full-resolution decode")
            token = dialog._original_cancels["source"]
            self.assertTrue(dialog._original_desired["source"])
            self.double_click(source_view)
            self.assertTrue(token.is_set(), "second double-click did not cancel pending decode")
            self.assertTrue(self.wait_until(lambda: not dialog._original_desired["source"]))
            release.set()
            self.assertTrue(self.wait_until(lambda: not dialog._original_tasks))
        self.assertFalse(dialog._panes["source"].is_original_size)
        self.assertIsNone(dialog._panes["source"].original_image)

    def test_single_click_right_double_click_and_blank_view_area_do_not_toggle(self):
        dialog, source_view, _target_view = self.make_dialog()
        QTest.mouseClick(source_view.viewport(), Qt.MouseButton.LeftButton, pos=source_view.viewport().rect().center())
        self.app.processEvents()
        self.assertFalse(any(dialog._original_desired.values()))
        self.assertFalse(any(pane.is_original_size for pane in dialog._panes.values()))

        self.double_click(source_view, Qt.MouseButton.RightButton)
        self.assertFalse(any(dialog._original_desired.values()))
        self.assertFalse(any(pane.is_original_size for pane in dialog._panes.values()))

    def test_unsupported_pdf_and_video_double_click_never_claim_original_photo_pixels(self):
        for kind in ("pdf", "video"):
            with self.subTest(kind=kind):
                dialog, _source_view, target_view = self.make_dialog(target_kind=kind)
                self.double_click(target_view)
                self.app.processEvents()
                self.assertFalse(dialog._original_desired["target"])
                self.assertFalse(dialog._panes["target"].is_original_size)
                self.assertIsNone(dialog._panes["target"].original_image)

    def test_verified_letterbox_blank_double_click_does_not_toggle(self):
        dialog, source_view, _target_view = self.make_dialog(source_size=(3600, 900))
        candidates = [source_view.viewport().rect().topLeft() + QPoint(2, 2),
                      source_view.viewport().rect().topRight() + QPoint(-3, 2),
                      source_view.viewport().rect().bottomLeft() + QPoint(2, -3),
                      source_view.viewport().rect().bottomRight() + QPoint(-3, -3)]
        blank = next((point for point in candidates if source_view.itemAt(point) is None), None)
        self.assertIsNotNone(blank, "wide image should leave a letterbox area inside the viewport")
        self.double_click(source_view, position=blank)
        self.assertFalse(any(dialog._original_desired.values()))
        self.assertFalse(any(pane.is_original_size for pane in dialog._panes.values()))


if __name__ == "__main__":
    unittest.main()
