"""Behavior checks for the dark file-operation dialogs.

All paths are temporary fixtures; no test sends files to the real Recycle Bin.
"""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QLineEdit

from src.bridge_app.file_operation_dialogs import (
    FileOperationSummaryDialog,
    RecycleConfirmationDialog,
    RenameDialog,
    TransferDialog,
)


class FileOperationDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="see-file-dialogs-", dir=base))
        self.photo = self.root / "📷旅程照片.jpg"
        self.photo.write_bytes(b"fixture")

    def track(self, dialog):
        self.addCleanup(self.dispose, dialog)
        return dialog

    def dispose(self, dialog):
        try:
            dialog.close()
            dialog.deleteLater()
        except RuntimeError:
            return
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.app.processEvents()

    def test_rename_selects_stem_and_preserves_extension_contract(self):
        dialog = self.track(RenameDialog(self.photo, lambda name: None))
        edit = dialog.findChild(QLineEdit, "rename_name")
        self.assertEqual(edit.text(), self.photo.name)
        self.assertEqual(edit.selectedText(), self.photo.stem)
        self.assertEqual(dialog.findChild(type(dialog.submit_button), "rename_submit").text(), "改名")
        self.assertEqual(dialog.findChild(type(dialog.cancel_button), "rename_cancel").text(), "取消")
        dialog.close()

    def test_rename_invalid_reserved_and_conflict_errors_stay_inline(self):
        conflict = self.root / "existing.jpg"
        conflict.write_bytes(b"keep")

        def validate(name: str) -> str | None:
            candidate = self.photo.with_name(name)
            if name == "CON.jpg":
                return "Windows 保留名稱"
            if candidate.exists():
                return "同名檔案已存在"
            return None

        dialog = self.track(RenameDialog(self.photo, validate))
        edit = dialog.findChild(QLineEdit, "rename_name")
        submit = dialog.findChild(type(dialog.submit_button), "rename_submit")
        error = dialog.findChild(type(dialog.error_label), "rename_error")
        dialog.show()
        for name, expected in (("CON.jpg", "Windows 保留名稱"), ("existing.jpg", "同名檔案已存在")):
            edit.setText(name)
            self.app.processEvents()
            self.assertEqual(error.text(), expected)
            self.assertFalse(submit.isEnabled())
            self.assertEqual(edit.text(), name)
            self.assertTrue(dialog.isVisible())
        edit.setText("new.jpg")
        self.app.processEvents()
        self.assertEqual(error.text(), "")
        self.assertTrue(submit.isEnabled())
        self.assertTrue(conflict.exists())
        dialog.close()

    def test_xmp_summary_uses_cancel_default_and_escape_rejects(self):
        dialog = self.track(FileOperationSummaryDialog("改名", [f"{self.photo} → {self.root / 'new.jpg'}"]))
        cancel = dialog.findChild(type(dialog.cancel_button), "operation_summary_cancel")
        proceed = dialog.findChild(type(dialog.continue_button), "operation_summary_continue")
        items = dialog.findChild(type(dialog.summary_list), "operation_summary_list")
        self.assertEqual(items.count(), 1)
        self.assertEqual(items.item(0).toolTip(), items.item(0).text())
        self.assertTrue(cancel.isDefault())
        self.assertFalse(proceed.isDefault())
        dialog.show()
        self.app.processEvents()
        self.assertIs(dialog.focusWidget(), cancel)
        QTest.keyClick(dialog, Qt.Key.Key_Return)
        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)

    def test_rename_cancel_and_escape_reject_without_touching_fixture(self):
        before = self.photo.read_bytes()
        dialog = self.track(RenameDialog(self.photo, lambda _name: None))
        dialog.show()
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        self.assertEqual(self.photo.read_bytes(), before)

    def test_transfer_lists_full_paths_and_keeps_destination_validation_inline(self):
        destination = self.root / "destination"
        destination.mkdir()
        dialog = self.track(TransferDialog(
            "copy", [self.photo], self.root,
            lambda path: None if path.is_dir() else "目的資料夾不存在",
        ))
        selection = dialog.findChild(type(dialog.selection_list), "transfer_selection")
        path_edit = dialog.findChild(type(dialog.destination_edit), "destination_path")
        error = dialog.findChild(type(dialog.error_label), "destination_error")
        submit = dialog.findChild(type(dialog.submit_button), "transfer_submit")
        self.assertEqual(selection.count(), 1)
        self.assertEqual(selection.item(0).text(), self.photo.name)
        self.assertEqual(selection.item(0).toolTip(), str(self.photo))
        path_edit.setText(str(self.root / "missing"))
        self.app.processEvents()
        self.assertEqual(error.text(), "請選擇已存在的資料夾。")
        self.assertFalse(submit.isEnabled())
        self.assertEqual(path_edit.text(), str(self.root / "missing"))
        path_edit.setText(str(destination))
        self.app.processEvents()
        self.assertEqual(error.text(), "")
        self.assertTrue(submit.isEnabled())
        self.assertEqual(dialog.destination, destination)
        dialog.close()

    def test_transfer_cancel_is_rejection_and_does_not_copy_or_move(self):
        destination = self.root / "destination"
        destination.mkdir()
        dialog = self.track(TransferDialog("move", [self.photo], self.root, lambda _path: None))
        dialog.show()
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        self.assertTrue(self.photo.exists())
        self.assertFalse((destination / self.photo.name).exists())

    def test_transfer_empty_relative_and_submit_time_conflicts_are_rejected_inline(self):
        destination = self.root / "destination"
        destination.mkdir()
        conflict_created = False

        def validate(path: Path) -> str | None:
            if conflict_created:
                return "目的地已出現同名檔案"
            return None

        dialog = self.track(TransferDialog("copy", [self.photo], self.root, validate))
        edit = dialog.findChild(QLineEdit, "destination_path")
        error = dialog.findChild(QLabel, "destination_error")
        submit = dialog.findChild(type(dialog.submit_button), "transfer_submit")
        edit.setText("")
        self.app.processEvents()
        self.assertFalse(submit.isEnabled())
        self.assertTrue(error.text())
        edit.setText("relative-folder")
        self.app.processEvents()
        self.assertFalse(submit.isEnabled())
        edit.setText(str(destination))
        self.app.processEvents()
        self.assertTrue(submit.isEnabled())
        dialog.show()
        conflict_created = True
        QTest.mouseClick(submit, Qt.MouseButton.LeftButton)
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(error.text(), "目的地已出現同名檔案")
        self.assertTrue(self.photo.exists())
        self.assertFalse((destination / self.photo.name).exists())
        dialog.close()

    def test_rename_submit_rechecks_name_collision_after_edit(self):
        target = self.photo.with_name("📷新檔名.jpg")
        dialog = self.track(RenameDialog(self.photo, lambda name: "同名檔案已存在" if self.photo.with_name(name).exists() else None))
        edit = dialog.findChild(QLineEdit, "rename_name")
        submit = dialog.findChild(type(dialog.submit_button), "rename_submit")
        error = dialog.findChild(QLabel, "rename_error")
        edit.setText(target.name)
        target.write_bytes(b"pre-existing")
        dialog.show()
        QTest.mouseClick(submit, Qt.MouseButton.LeftButton)
        self.assertEqual(dialog.result(), 0)
        self.assertEqual(error.text(), "同名檔案已存在")
        self.assertTrue(self.photo.exists())
        self.assertEqual(target.read_bytes(), b"pre-existing")
        dialog.close()

    def test_recycle_dialog_lists_xmp_association_and_defaults_to_cancel(self):
        sidecar = self.photo.with_name(self.photo.name + ".xmp")
        sidecar.write_text("<xmp/>", encoding="utf-8")
        dialog = self.track(RecycleConfirmationDialog([self.photo], [self.photo, sidecar]))
        count = dialog.findChild(type(dialog.count_label), "trash_count")
        listing = dialog.findChild(type(dialog.path_list), "trash_paths")
        cancel = dialog.findChild(type(dialog.cancel_button), "trash_cancel")
        confirm = dialog.findChild(type(dialog.confirm_button), "trash_confirm")
        self.assertIn("1 個選取檔案", count.text())
        self.assertIn("XMP", count.text())
        self.assertEqual(listing.count(), 2)
        self.assertEqual([Path(listing.item(i).toolTip()) for i in range(listing.count())], [self.photo, sidecar])
        self.assertTrue(listing.item(1).text().endswith("（XMP）"))
        self.assertTrue(cancel.isDefault())
        self.assertFalse(confirm.isDefault())
        dialog.show()
        self.app.processEvents()
        self.assertIs(dialog.focusWidget(), cancel)
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        self.assertEqual(dialog.result(), dialog.DialogCode.Rejected)
        self.assertTrue(self.photo.exists())
        self.assertTrue(sidecar.exists())

    def test_long_paths_remain_available_for_scrolling_and_tooltip_readback(self):
        deep = self.root
        deep = deep / ("very-long-folder-" + "x" * 36)
        deep.mkdir(parents=True)
        long_path = deep / (("長檔名" + "y" * 75) + ".jpg")
        long_path.write_bytes(b"fixture")
        rename = self.track(RenameDialog(long_path, lambda _name: None))
        source = rename.findChild(QLabel, "source_path")
        self.assertEqual(source.toolTip(), str(long_path))
        self.assertLessEqual(len(source.text()), len(str(long_path)))
        trash = self.track(RecycleConfirmationDialog([long_path], [long_path]))
        listing = trash.findChild(type(trash.path_list), "trash_paths")
        self.assertEqual(listing.item(0).toolTip(), str(long_path))
        self.assertGreaterEqual(listing.verticalScrollBar().maximum(), 0)
        rename.close()
        trash.close()


if __name__ == "__main__":
    unittest.main()
