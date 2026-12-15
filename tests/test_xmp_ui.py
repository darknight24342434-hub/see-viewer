"""Explicit XMP actions with isolated offscreen Qt state."""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from PySide6.QtWidgets import QApplication, QMessageBox, QDialog
from src.bridge_app import metadata, thumbnailer, ui, xmp_sidecar as x
from tests.file_dialog_test_support import patch_dialog


class XmpUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="see-xmp-ui-", dir=tempfile.gettempdir()))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.photo = self.assets / "photo.jpg"
        Image.new("RGB", (7, 5), "red").save(self.photo)
        self.sidecar = self.photo.with_name(self.photo.name + ".xmp")
        self.state = self.root / "data" / ".bridge_state"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {"STATE_DIR": self.state, "RATINGS_FILE": self.state / "ratings.json", "LEGACY_RATINGS_FILE": self.root / "legacy.json"}.items():
            self.stack.enter_context(patch.object(metadata, name, value))
        self.stack.enter_context(patch.object(thumbnailer, "CACHE_DIR", self.root / "cache"))
        self.stack.enter_context(patch.object(ui, "SETTINGS_FILE", self.state / "settings.json"))
        self.stack.enter_context(patch.object(ui, "load_start_folder", return_value=self.assets))
        self.warning = self.stack.enter_context(patch.object(QMessageBox, "warning"))
        self.stack.enter_context(patch.object(QMessageBox, "information"))
        self.window = ui.BridgeWindow()
        self.addCleanup(self.close_window)
        self.select()

    def close_window(self):
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.window.thumb_timer.stop()
        self.window.lightbox.hide()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def select(self):
        self.window.asset_list.setCurrentRow(0)
        self.window.asset_list.item(0).setSelected(True)
        self.window.on_selection_changed()

    def test_import_one_confirm_preserves_image_custom_label_and_rejected_display(self):
        before = self.photo.read_bytes()
        self.sidecar.write_bytes(x.updated_packet(None, -1, "任意 中文 <label>"))
        with patch.object(self.window, "confirm_changes", return_value=True) as confirm:
            self.window.import_selected_xmp()
        confirm.assert_called_once()
        self.assertIn("→", "\n".join(confirm.call_args.args[1]))
        self.assertEqual(metadata.read_ratings()[metadata.file_identity(self.photo)], {"rating": -1, "label": "任意 中文 <label>"})
        self.assertEqual(self.window.rating_combo.currentData(), -1)
        self.assertEqual(self.window.label_combo.currentText(), "任意 中文 <label>")
        self.assertIn("已拒絕", self.window.asset_list.item(0).text())
        self.window.rating_filter.setCurrentText("已拒絕")
        self.assertEqual(self.window.asset_list.count(), 1)
        self.assertEqual(self.photo.read_bytes(), before)
        self.warning.assert_not_called()

    def test_import_cancel_and_export_cancel_have_no_effects(self):
        self.sidecar.write_bytes(x.updated_packet(None, 3, "new"))
        original = self.sidecar.read_bytes()
        with patch.object(self.window, "confirm_changes", return_value=False) as confirm:
            self.window.import_selected_xmp()
        confirm.assert_called_once()
        self.assertFalse(metadata.RATINGS_FILE.exists())
        self.window.rating_combo.setCurrentText("2")
        with patch.object(self.window, "confirm_changes", return_value=False) as confirm:
            self.window.export_selected_xmp()
        confirm.assert_called_once()
        self.assertEqual(self.sidecar.read_bytes(), original)

    def test_export_one_confirm_and_missing_local_fields_warning(self):
        with patch.object(self.window, "confirm_changes", return_value=True) as confirm:
            self.window.export_selected_xmp()
        confirm.assert_not_called()
        self.assertFalse(self.sidecar.exists())
        self.warning.assert_called_once()
        self.window.rating_combo.setCurrentText("5")
        with patch.object(self.window, "confirm_changes", return_value=True) as confirm:
            self.window.export_selected_xmp()
        confirm.assert_called_once()
        self.assertEqual(x.parse_packet(self.sidecar.read_bytes()).rating, 5)

    def test_external_change_during_confirmation_aborts_and_preserves_external_bytes(self):
        self.sidecar.write_bytes(x.updated_packet(None, 4, "original"))
        changed = x.updated_packet(None, 1, "external")

        def change_then_confirm(*args):
            self.sidecar.write_bytes(changed)
            return True

        with patch.object(self.window, "confirm_changes", side_effect=change_then_confirm):
            self.window.import_selected_xmp()
        self.assertFalse(metadata.RATINGS_FILE.exists())
        self.assertEqual(self.sidecar.read_bytes(), changed)
        self.warning.assert_called_once()

    def test_custom_label_filter_handles_names_equal_to_filter_commands(self):
        for label in ("無標記", "標記:全部", "custom 🌏"):
            with self.subTest(label=label):
                self.window.label_filter.setCurrentIndex(0)
                self.select()
                with patch.object(ui.QInputDialog, "getText", return_value=(label, True)):
                    self.window.choose_custom_label()
                self.assertEqual(metadata.read_ratings()[metadata.file_identity(self.photo)]["label"], label)
                index = self.window.label_filter.findData(label)
                self.assertGreaterEqual(index, 0)
                self.window.label_filter.setCurrentIndex(index)
                self.assertEqual(self.window.asset_list.count(), 1)
                self.window.label_filter.setCurrentIndex(self.window.label_filter.findData(""))
                self.assertEqual(self.window.asset_list.count(), 0)

    def test_corrupt_catalog_is_readonly_and_existing_bytes_remain(self):
        self.state.mkdir(parents=True, exist_ok=True)
        metadata.RATINGS_FILE.write_bytes(b"malformed bytes")
        self.window.open_folder(self.assets)
        self.assertIsNone(self.window.catalog_snapshot)
        self.select()
        self.window.rating_combo.setCurrentText("4")
        self.sidecar.write_bytes(x.updated_packet(None, 3))
        with patch.object(self.window, "confirm_changes", return_value=True) as confirm:
            self.window.import_selected_xmp()
        confirm.assert_not_called()
        self.assertEqual(metadata.RATINGS_FILE.read_bytes(), b"malformed bytes")
        self.assertGreaterEqual(self.warning.call_count, 2)

    def test_stale_ui_rating_does_not_overwrite_external_unknown_fields(self):
        external = {metadata.file_identity(self.photo): {"rating": 5, "future": ["keep"]}}
        self.state.mkdir(parents=True, exist_ok=True)
        metadata.RATINGS_FILE.write_text(json.dumps(external), encoding="utf-8")
        before = metadata.RATINGS_FILE.read_bytes()
        self.window.rating_combo.setCurrentText("1")
        self.assertEqual(metadata.RATINGS_FILE.read_bytes(), before)
        self.warning.assert_called_once()

    def test_rating_control_does_not_invent_an_empty_local_label(self):
        self.window.rating_combo.setCurrentText("3")
        self.assertEqual(metadata.read_ratings()[metadata.file_identity(self.photo)], {"rating": 3})
        self.sidecar.write_bytes(x.updated_packet(None, 1, "existing custom"))
        with patch.object(self.window, "confirm_changes", return_value=True):
            self.window.export_selected_xmp()
        self.assertEqual(x.parse_packet(self.sidecar.read_bytes()).fields(), {"rating": 3, "label": "existing custom"})

    def test_pair_rename_cancel_keeps_photo_sidecar_and_metadata(self):
        self.sidecar.write_bytes(x.updated_packet(None, 3))
        with patch_dialog(ui, "RenameDialog", new_name="new.jpg"), patch_dialog(ui, "FileOperationSummaryDialog", result=QDialog.DialogCode.Rejected) as confirm:
            self.window.rename_selected()
        confirm.assert_called_once()
        self.assertTrue(self.photo.exists())
        self.assertTrue(self.sidecar.exists())
        self.assertFalse(self.photo.with_name("new.jpg").exists())

    def test_trash_late_raw_shared_stem_refuses_before_first_recycle(self):
        stem = self.photo.with_suffix(".xmp")
        stem.write_bytes(x.updated_packet(None, 3))
        before = self.photo.read_bytes(), stem.read_bytes()

        def confirm_with_new_raw():
            self.photo.with_suffix(".raw").write_bytes(b"unselected raw")

        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Accepted, on_exec=confirm_with_new_raw), patch("send2trash.send2trash") as recycle:
            self.window.delete_selected()
        recycle.assert_not_called()
        self.assertEqual((self.photo.read_bytes(), stem.read_bytes()), before)
        self.warning.assert_called_once()

    def test_trash_new_sidecar_does_not_silently_expand_confirmation(self):
        def confirm_with_new_sidecar():
            self.sidecar.write_bytes(x.updated_packet(None, 3))

        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Accepted, on_exec=confirm_with_new_sidecar), patch("send2trash.send2trash") as recycle:
            self.window.delete_selected()
        recycle.assert_not_called()
        self.assertTrue(self.photo.exists())
        self.assertTrue(self.sidecar.exists())
        self.warning.assert_called_once()

    def test_trash_photo_or_sidecar_stamp_change_refuses_before_first_recycle(self):
        self.sidecar.write_bytes(x.updated_packet(None, 3))
        for target in (self.photo, self.sidecar):
            with self.subTest(target=target.name):
                self.warning.reset_mock()

                def confirm_with_change():
                    target.write_bytes(target.read_bytes() + b"changed")

                with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Accepted, on_exec=confirm_with_change), patch("send2trash.send2trash") as recycle:
                    self.window.delete_selected()
                recycle.assert_not_called()
                self.assertTrue(self.photo.exists())
                self.assertTrue(self.sidecar.exists())
                self.warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()
