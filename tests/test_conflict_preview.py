"""Independent checks for asynchronous source/destination previews in conflicts."""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QLabel

from src.bridge_app import file_operation_dialogs as dialogs, xmp_workflow


class ConflictPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get(
            "SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")
        ))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="conflict-preview-", dir=base))

    def tearDown(self):
        dialogs._CONFLICT_PREVIEW_TASKS  # keep task manager alive through queued callbacks
        QApplication.processEvents()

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

    def wait_until(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            time.sleep(0.01)
        self.app.processEvents()
        return bool(predicate())

    def write_image(self, path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, color).save(path, format="PNG")

    def test_real_source_and_destination_images_render_on_correct_cards_with_aspect_ratio(self):
        source = self.root / "source red.png"
        target = self.root / "target blue.png"
        self.write_image(source, (80, 40), (230, 20, 30))
        self.write_image(target, (30, 60), (20, 40, 230))
        dialog = dialogs.FileConflictDialog(self.conflict(source, target))
        dialog.show()
        self.assertTrue(self.wait_until(lambda:
            not dialog.findChild(QLabel, "conflict_source_preview").pixmap().isNull()
            and not dialog.findChild(QLabel, "conflict_target_preview").pixmap().isNull()
        ))
        source_pix = dialog.findChild(QLabel, "conflict_source_preview").pixmap()
        target_pix = dialog.findChild(QLabel, "conflict_target_preview").pixmap()
        self.assertGreater(source_pix.width() / source_pix.height(), 1.8)
        self.assertLess(target_pix.width() / target_pix.height(), 0.6)
        source_pixel = source_pix.toImage().pixelColor(source_pix.width() // 2, source_pix.height() // 2)
        target_pixel = target_pix.toImage().pixelColor(target_pix.width() // 2, target_pix.height() // 2)
        self.assertGreater(source_pixel.red(), source_pixel.blue())
        self.assertGreater(target_pixel.blue(), target_pixel.red())
        dialog.reject()
        self.app.processEvents()

    def test_metadata_uses_local_seconds_exact_bytes_and_plain_text_names(self):
        source = self.root / "source & bold.png"
        target = self.root / "target & bold.png"
        self.write_image(source, (17, 13), (1, 2, 3))
        self.write_image(target, (19, 11), (4, 5, 6))
        fixed_ns = 1_700_000_000_000_000_000
        os.utime(source, ns=(fixed_ns, fixed_ns))
        dialog = dialogs.FileConflictDialog(self.conflict(source, target))
        source_name = dialog.findChild(QLabel, "conflict_source_name")
        metadata = dialog.findChild(QLabel, "conflict_source_metadata")
        self.assertEqual(source_name.textFormat(), Qt.TextFormat.PlainText)
        self.assertEqual(source_name.text(), f"來源：{source.name}")
        self.assertEqual(source_name.toolTip(), str(source))
        actual = source.stat()
        expected_time = datetime.fromtimestamp(actual.st_mtime_ns / 1_000_000_000).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(expected_time, metadata.text())
        self.assertIn(str(actual.st_size), metadata.toolTip())
        self.assertIn("bytes", metadata.toolTip())
        self.assertIn(str(source), metadata.toolTip())
        dialog.close()

    def test_missing_corrupt_and_unknown_files_show_explicit_preview_states(self):
        missing = self.root / "missing.png"
        corrupt = self.root / "corrupt.png"
        unknown = self.root / "unknown.unsupported"
        corrupt.write_bytes(b"not a png")
        unknown.write_bytes(b"unknown type")
        dialog = dialogs.FileConflictDialog(self.conflict(missing, corrupt))
        corrupt_preview = dialog.findChild(QLabel, "conflict_target_preview")
        self.assertIn("無法讀取", dialog.findChild(QLabel, "conflict_source_metadata").text())
        self.assertTrue(self.wait_until(lambda: corrupt_preview.text() == "無法預覽"))
        dialog.close()
        unknown_dialog = dialogs.FileConflictDialog(self.conflict(unknown, corrupt))
        unknown_preview = unknown_dialog.findChild(QLabel, "conflict_source_preview")
        self.assertTrue(self.wait_until(lambda: unknown_preview.text() == "無法預覽"))
        unknown_dialog.close()

    def test_directory_and_reparse_signatures_never_reach_decoder(self):
        directory = self.root / "directory.png"
        directory.mkdir()
        special = self.root / "reparse-image.png"
        self.write_image(special, (8, 8), (7, 8, 9))
        original_lstat = Path.lstat

        def fake_lstat(path, *args, **kwargs):
            if path == special:
                return SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o600, st_size=64, st_mtime_ns=1,
                    st_ino=2, st_nlink=1, st_file_attributes=0x400,
                )
            return original_lstat(path, *args, **kwargs)

        with patch.object(Path, "lstat", fake_lstat), patch.object(
            dialogs, "make_thumbnail_image"
        ) as decoder:
            dialog = dialogs.FileConflictDialog(self.conflict(directory, special))
            self.app.processEvents()
            self.assertEqual(decoder.call_count, 0)
            self.assertEqual(dialog.findChild(QLabel, "conflict_source_preview").text(), "不預覽連結或特殊檔案")
            self.assertEqual(dialog.findChild(QLabel, "conflict_target_preview").text(), "不預覽連結或特殊檔案")
            dialog.close()

    def test_slow_decode_does_not_block_dialog_or_heartbeat_and_cancel_invalidates_callback(self):
        source = self.root / "slow-source.png"
        target = self.root / "slow-target.png"
        self.write_image(source, (8, 8), (100, 0, 0))
        self.write_image(target, (8, 8), (0, 0, 100))
        entered = threading.Event()
        release = threading.Event()
        cancel_events = []
        result = QImage(8, 8, QImage.Format.Format_RGB32)
        result.fill(Qt.GlobalColor.red)

        def slow_decode(path, size, *, cancel_event=None):
            cancel_events.append(cancel_event)
            entered.set()
            release.wait(4)
            return result

        heartbeat = []
        timer = QTimer()
        timer.setInterval(10)
        timer.timeout.connect(lambda: heartbeat.append(time.monotonic()))
        with patch.object(dialogs, "make_thumbnail_image", side_effect=slow_decode):
            dialog = dialogs.FileConflictDialog(self.conflict(source, target))
            timer.start()
            dialog.show()
            self.assertTrue(entered.wait(2), "decoder did not start on a worker")
            self.assertTrue(self.wait_until(lambda: len(heartbeat) >= 3))
            self.assertTrue(self.wait_until(lambda: len(cancel_events) == 2))
            started = time.monotonic()
            dialog.reject()
            self.assertLess(time.monotonic() - started, 0.5, "cancel waited for the decoder")
            self.assertTrue(all(token.is_set() for token in cancel_events))
            dialog.deleteLater()
            self.app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            release.set()
            self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))
            self.assertGreaterEqual(len(heartbeat), 3)
        timer.stop()

    def test_skip_while_decode_is_running_closes_prompt_and_cancels_work(self):
        source = self.root / "skip-source.png"
        target = self.root / "skip-target.png"
        self.write_image(source, (8, 8), (150, 0, 0))
        self.write_image(target, (8, 8), (0, 0, 150))
        entered = threading.Event()
        release = threading.Event()
        cancel_events = []
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.green)

        def slow_decode(path, size, *, cancel_event=None):
            cancel_events.append(cancel_event)
            entered.set()
            release.wait(4)
            return image

        with patch.object(dialogs, "make_thumbnail_image", side_effect=slow_decode):
            dialog = dialogs.FileConflictDialog(self.conflict(source, target))
            dialog.show()
            self.assertTrue(entered.wait(2))
            self.assertTrue(self.wait_until(lambda: len(cancel_events) == 2))
            dialog.skip_button.click()
            self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
            self.assertTrue(all(token.is_set() for token in cancel_events))
            release.set()
            self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))

    def test_stale_callback_after_file_changes_is_discarded(self):
        source = self.root / "changing.png"
        target = self.root / "target.png"
        self.write_image(source, (8, 8), (90, 0, 0))
        self.write_image(target, (8, 8), (0, 0, 90))
        entered = threading.Event()
        release = threading.Event()
        result = QImage(8, 8, QImage.Format.Format_RGB32)
        result.fill(Qt.GlobalColor.red)

        def slow_decode(path, size, *, cancel_event=None):
            if path == source:
                entered.set()
                release.wait(4)
            return result

        original_signature = dialogs._preview_signature
        now_unsafe = threading.Event()

        def dynamic_signature(path):
            if path == source and now_unsafe.is_set():
                return None
            return original_signature(path)

        with patch.object(dialogs, "make_thumbnail_image", side_effect=slow_decode), patch.object(
            dialogs, "_preview_signature", side_effect=dynamic_signature
        ):
            dialog = dialogs.FileConflictDialog(self.conflict(source, target))
            dialog.show()
            self.assertTrue(entered.wait(2))
            release.set()
            now_unsafe.set()
            label = dialog.findChild(QLabel, "conflict_source_preview")
            self.assertTrue(self.wait_until(lambda: label.text() == "檔案已變更，無法顯示預覽"))
            self.assertFalse(label.pixmap())
            dialog.reject()
            self.assertTrue(self.wait_until(lambda: not dialogs._CONFLICT_PREVIEW_TASKS.tasks))


if __name__ == "__main__":
    unittest.main()
