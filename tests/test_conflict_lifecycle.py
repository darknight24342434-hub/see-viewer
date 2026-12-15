"""Close/cancel safety for queued conflict-preview callbacks."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, Qt, Slot, qInstallMessageHandler
from PySide6.QtGui import QImage, QResizeEvent
from PySide6.QtWidgets import QApplication

from src.bridge_app import file_operation_dialogs as dialogs, xmp_workflow
from src.bridge_app.conflict_zoom import ConflictZoomDialog


class _OriginalResultObserver(QObject):
    """A GUI-thread receiver proving queued results survive sender cancellation."""

    def __init__(self):
        super().__init__()
        self.results = []

    @Slot(int, str, str, object, object, object)
    def receive(self, generation, role, path, signature, image, token):
        self.results.append({
            "generation": generation,
            "role": role,
            "path": path,
            "token_cancelled": token.is_set(),
            "gui_thread": QThread.currentThread() == QApplication.instance().thread(),
        })


class ConflictLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-lifecycle-", dir=base))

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

    def test_close_cancels_queued_resize_and_screen_reapply_before_scene_teardown(self):
        source = self.root / "source.png"
        target = self.root / "target.png"
        Image.new("RGB", (900, 600), (30, 70, 110)).save(source)
        Image.new("RGB", (800, 500), (110, 70, 30)).save(target)
        entered = threading.Event()
        release = threading.Event()
        qt_messages = []

        def message_handler(_mode, _context, message):
            qt_messages.append(str(message))

        previous_handler = qInstallMessageHandler(message_handler)
        observer = _OriginalResultObserver()
        dialog = None
        try:
            def fake_preview(_path, _size, *, cancel_event=None):
                image = QImage(640, 420, QImage.Format.Format_RGB32)
                image.fill(Qt.GlobalColor.darkCyan)
                return image

            def gated_original(_path, *, cancel_event=None):
                entered.set()
                release.wait(5.0)
                image = QImage(900, 600, QImage.Format.Format_RGB32)
                image.fill(Qt.GlobalColor.darkGreen)
                return image

            conflict = xmp_workflow.FileConflict(source, target, None, None, True, "", {})
            with patch.object(dialogs, "make_preview_image", side_effect=fake_preview), \
                    patch.object(dialogs, "make_original_image", side_effect=gated_original):
                dialog = ConflictZoomDialog(conflict)
                dialog.show()
                dialog.sync_toggle.setChecked(False)
                self.assertTrue(self.wait_until(lambda: all(
                    pane._preview_pixmap is not None for pane in dialog._panes.values()
                )), "preview did not settle")

                dialog._activate_pane("source")
                dialog.show_original_size()
                self.assertTrue(entered.wait(3.0), "native decoder did not start")
                task = dialog._original_tasks["source"]
                token = dialog._original_cancels["source"]
                task.signals.original_result.connect(observer.receive, Qt.ConnectionType.QueuedConnection)

                # Exercise both zero-delay scheduling sites before the receiver and its
                # QGraphicsScene are destroyed. The worker is still gated at this point.
                pane = dialog._panes["source"]
                pane.view.resizeEvent(QResizeEvent(pane.view.size(), pane.view.size()))
                dialog._screen_changed(None)
                dialog.reject()
                dialog.deleteLater()
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                self.assertTrue(token.is_set(), "closing the dialog did not cancel its worker")

                try:
                    self.app.processEvents()
                except RuntimeError as exc:
                    self.fail(f"queued reapply accessed a deleted graphics item: {exc}")

                release.set()
                self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks),
                                "global preview task manager did not drain")
                self.assertEqual(len(observer.results), 1)
                self.assertTrue(observer.results[0]["token_cancelled"])
                self.assertTrue(observer.results[0]["gui_thread"])
                lifetime_warnings = [
                    message for message in qt_messages
                    if any(marker in message.casefold() for marker in (
                        "internal c++ object", "destroyed while thread",
                        "cannot be stopped", "timers cannot",
                    ))
                ]
                self.assertEqual(lifetime_warnings, [])
        finally:
            release.set()
            if dialog is not None:
                try:
                    dialog.reject()
                    dialog.deleteLater()
                except RuntimeError:
                    pass
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks)
            qInstallMessageHandler(previous_handler)


if __name__ == "__main__":
    unittest.main()
