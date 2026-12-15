"""Regression tests for native-resolution result presentation failures."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from threading import Event
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QApplication

from src.bridge_app import file_operation_dialogs as dialogs, conflict_zoom as zoom_module, xmp_workflow
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class ConflictPresentationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="presentation-", dir=base))
        self.source = self.root / "source.png"
        self.target = self.root / "target.png"
        Image.new("RGB", (640, 480), (40, 90, 130)).save(self.source)
        Image.new("RGB", (480, 320), (130, 90, 40)).save(self.target)
        self.conflict = xmp_workflow.FileConflict(
            source=self.source, target=self.target, source_sidecar=None,
            target_sidecar=None, replace_allowed=True, replace_reason="", guards={},
        )

    def wait_until(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            self.app.processEvents()
            time.sleep(0.005)
        self.app.processEvents()
        return bool(predicate())

    @staticmethod
    def image(width=640, height=480, color=Qt.GlobalColor.darkGreen):
        result = QImage(width, height, QImage.Format.Format_RGB32)
        result.fill(color)
        return result

    def make_dialog(self, sync=False):
        preview = self.image(160, 120, Qt.GlobalColor.darkCyan)
        with patch.object(dialogs, "make_preview_image", return_value=preview):
            dialog = ConflictZoomDialog(self.conflict)
            dialog.show()
            dialog.sync_toggle.setChecked(sync)
            self.assertTrue(self.wait_until(lambda: all(
                pane._preview_pixmap is not None for pane in dialog._panes.values()
            )))
        return dialog

    def deliver_original_result(self, dialog, role="source", image=None):
        path = dialog._panes[role].path
        token = Event()
        signature = zoom_module._preview_signature(path)
        dialog._original_desired[role] = True
        dialog._original_cancels[role] = token
        dialog._original_tasks[role] = object()
        dialog._on_original_ready(
            dialog._generation, role, str(path), signature,
            image if image is not None else self.image(), token,
        )

    def assert_failure_restored_preview(self, dialog, role="source"):
        pane = dialog._panes[role]
        self.assertFalse(dialog._original_desired[role])
        self.assertFalse(pane.is_original_size)
        self.assertIsNone(pane.original_image)
        self.assertIsNone(pane.original_signature)
        self.assertIsNotNone(pane._preview_pixmap)
        self.assertIs(pane._display_pixmap, pane._preview_pixmap)
        self.assertIsNotNone(pane._item)
        self.assertFalse(pane._item.pixmap().isNull())
        self.assertEqual((pane._item.pixmap().width(), pane._item.pixmap().height()), (160, 120))
        self.assertTrue(pane.status_label.text())

    def test_null_qpixmap_conversion_keeps_preview_and_healthy_retry_redecodes(self):
        dialog = self.make_dialog(sync=False)
        pane = dialog._panes["source"]
        original_from_image = QPixmap.fromImage
        with patch.object(QPixmap, "fromImage", return_value=QPixmap()):
            self.deliver_original_result(dialog)
        self.assert_failure_restored_preview(dialog)
        self.assertIsNone(dialog._original_tasks.get("source"))
        self.assertIsNone(dialog._original_cancels.get("source"))

        decoded = []
        def decode(path, *, cancel_event=None):
            decoded.append(Path(path))
            return self.image()
        with patch.object(dialogs, "make_original_image", side_effect=decode):
            self.assertTrue(dialog._ensure_original("source"))
            self.assertTrue(self.wait_until(lambda:
                pane.is_original_size and pane.original_image is not None
                and not pane.original_image.isNull()
                and pane._item is not None and not pane._item.pixmap().isNull()
                and (pane._item.pixmap().width(), pane._item.pixmap().height()) == (640, 480)
            ))
        self.assertEqual(decoded, [self.source])
        self.assertTrue(dialog._original_desired["source"])
        dialog.reject()
        self.app.processEvents()

    def test_qpixmap_conversion_exceptions_restore_preview_and_allow_retry(self):
        for exc in (RuntimeError("injected conversion failure"), MemoryError("injected allocation failure")):
            with self.subTest(error=type(exc).__name__):
                dialog = self.make_dialog(sync=False)
                pane = dialog._panes["source"]
                with patch.object(QPixmap, "fromImage", side_effect=exc):
                    self.deliver_original_result(dialog)
                self.assert_failure_restored_preview(dialog)
                self.assertIsNone(dialog._original_tasks.get("source"))
                self.assertIsNone(dialog._original_cancels.get("source"))

                decode_calls = []
                def decode(path, *, cancel_event=None):
                    decode_calls.append(Path(path))
                    return self.image()
                with patch.object(dialogs, "make_original_image", side_effect=decode):
                    self.assertTrue(dialog._ensure_original("source"))
                    self.assertTrue(self.wait_until(lambda:
                        pane.is_original_size and pane.original_image is not None
                        and not pane.original_image.isNull()
                        and pane._item is not None and (pane._item.pixmap().width(), pane._item.pixmap().height()) == (640, 480)
                    ))
                self.assertEqual(decode_calls, [self.source])
                dialog.reject()
                self.app.processEvents()

    def test_synchronized_failure_cancels_both_native_intents_but_independent_failure_is_local(self):
        dialog = self.make_dialog(sync=True)
        peer_token = Event()
        dialog._original_desired["target"] = True
        dialog._original_cancels["target"] = peer_token
        dialog._original_tasks["target"] = object()
        with patch.object(QPixmap, "fromImage", side_effect=RuntimeError("injected")):
            self.deliver_original_result(dialog, "source")
        self.assert_failure_restored_preview(dialog, "source")
        self.assertFalse(dialog._original_desired["target"])
        self.assertTrue(peer_token.is_set())
        self.assertIsNone(dialog._original_tasks.get("target"))
        self.assertIsNone(dialog._original_cancels.get("target"))
        self.assertFalse(dialog._panes["target"].is_original_size)
        self.assertIs(dialog._panes["target"]._display_pixmap, dialog._panes["target"]._preview_pixmap)
        dialog.reject()
        self.app.processEvents()

        dialog = self.make_dialog(sync=False)
        peer = dialog._panes["target"]
        peer_pixmap = QPixmap.fromImage(self.image(200, 100, Qt.GlobalColor.blue))
        peer.original_image = peer_pixmap
        peer.original_signature = zoom_module._preview_signature(peer.path)
        peer.is_original_size = True
        peer.show_original()
        dialog._original_desired["target"] = True
        peer_before = peer._item.pixmap()
        peer_before_size = (peer_before.width(), peer_before.height())
        peer_before_pixel = peer_before.toImage().pixelColor(20, 20).rgba()
        with patch.object(QPixmap, "fromImage", side_effect=RuntimeError("injected")):
            self.deliver_original_result(dialog, "source")
        self.assert_failure_restored_preview(dialog, "source")
        self.assertTrue(dialog._original_desired["target"])
        self.assertTrue(peer.is_original_size)
        self.assertIs(peer.original_image, peer_pixmap)
        self.assertIs(peer._display_pixmap, peer_pixmap)
        self.assertEqual((peer._item.pixmap().width(), peer._item.pixmap().height()), peer_before_size)
        self.assertEqual(peer._item.pixmap().toImage().pixelColor(20, 20).rgba(), peer_before_pixel)
        dialog.reject()
        self.app.processEvents()


if __name__ == "__main__":
    unittest.main()