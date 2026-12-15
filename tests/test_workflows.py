"""SEE workflow checks, using isolated Qt state and disposable fixtures.

Fixtures are retained under SEE_TEST_TEMP_ROOT (default system temporary directory) for inspection.
No user file or real recycle-bin operation is used by these tests.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import QEventLoop, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QPixmap, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton

from src.bridge_app import metadata, thumbnailer, ui, catalog, transfer_progress, xmp_workflow
from tests.file_dialog_test_support import patch_dialog


TEST_ROOT = Path(os.environ.get("SEE_TEST_TEMP_ROOT", tempfile.gettempdir()))


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        cls.session = Path(tempfile.mkdtemp(prefix="see-workflows-", dir=TEST_ROOT))
        cls.app = QApplication.instance() or QApplication([])
        print(f"SEE workflow fixtures: {cls.session}")

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="case-", dir=self.session))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.destination = self.root / "destination"
        self.destination.mkdir()
        self.state = self.root / "data" / ".bridge_state"
        self.cache = self.root / "data" / ".bridge_cache"
        self.a = self.assets / "a.png"
        self.b = self.assets / "b.png"
        Image.new("RGB", (16, 12), "red").save(self.a)
        Image.new("RGB", (16, 12), "blue").save(self.b)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {
            "STATE_DIR": self.state,
            "CACHE_DIR": self.cache,
            "RATINGS_FILE": self.state / "ratings.json",
            "LEGACY_RATINGS_FILE": self.root / "legacy" / "ratings.json",
        }.items():
            self.stack.enter_context(patch.object(metadata, name, value))
        self.stack.enter_context(patch.object(thumbnailer, "CACHE_DIR", self.cache))
        self.stack.enter_context(patch.object(ui, "SETTINGS_FILE", self.state / "settings.json"))
        self.stack.enter_context(patch.object(ui, "load_start_folder", return_value=self.assets))
        self.warning = self.stack.enter_context(patch.object(QMessageBox, "warning"))
        self.stack.enter_context(patch.object(QMessageBox, "information"))
        self.window = ui.BridgeWindow()
        self.addCleanup(self.close_window)

    def close_window(self) -> None:
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.window.thumb_timer.stop()
        self.window.lightbox.hide()
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def wait_lightbox(self, lightbox=None, timeout_ms: int = 6000) -> None:
        box = lightbox or self.window.lightbox
        def settled():
            return bool(box._preview_ready and box._active_decode_number is None and box._pending_decode is None and box._pending_intent is None)
        if settled():
            return
        loop = QEventLoop()
        poll, deadline = QTimer(), QTimer()
        poll.setInterval(5)
        poll.timeout.connect(lambda: loop.quit() if settled() else None)
        deadline.setSingleShot(True)
        deadline.timeout.connect(loop.quit)
        poll.start(); deadline.start(timeout_ms); loop.exec(); poll.stop(); deadline.stop()
        self.assertTrue(settled(), f"Lightbox decode did not settle within {timeout_ms} ms")

    def visible_paths(self) -> list[Path]:
        return [Path(self.window.asset_list.item(i).data(ui.PATH_ROLE)) for i in range(self.window.asset_list.count())]

    def select(self, *paths: Path) -> None:
        wanted = set(paths)
        self.window.asset_list.clearSelection()
        for i in range(self.window.asset_list.count()):
            item = self.window.asset_list.item(i)
            if Path(item.data(ui.PATH_ROLE)) in wanted:
                item.setSelected(True)

    def auto_close_transfer_result(self):
        """Keep the real worker/dialog, closing only after its real result arrives."""
        dialogs = []
        dialog_type = ui.TransferProgressDialog

        def factory(*args, **kwargs):
            dialog = dialog_type(*args, **kwargs)
            dialogs.append(dialog)
            return dialog

        def exec_transfer(dialog):
            timer = QTimer(dialog)
            timer.setInterval(5)
            timer.timeout.connect(lambda: dialog.accept() if dialog._result_ready else None)
            timer.start()
            try:
                return QDialog.exec(dialog)
            finally:
                timer.stop()

        return patch.object(ui, "TransferProgressDialog", side_effect=factory), patch.object(
            dialog_type, "exec", new=exec_transfer
        ), dialogs

    def seed_ratings(self) -> dict:
        data = {
            metadata.file_identity(self.a): {"rating": 4, "label": "紅色"},
            metadata.file_identity(self.b): {"rating": 2, "label": "藍色"},
        }
        metadata.write_ratings(data)
        self.window.adopt_catalog(metadata.read_ratings_snapshot())
        self.window.populate_assets()
        return data

    def test_rename_retains_rating_label_and_file_bytes(self) -> None:
        self.seed_ratings()
        before = self.a.read_bytes()
        old_key = metadata.file_identity(self.a)
        target = self.a.with_name("renamed.png")
        self.select(self.a)
        with patch_dialog(ui, "RenameDialog", new_name=target.name):
            self.window.rename_selected()
        self.assertFalse(self.a.exists())
        self.assertEqual(target.read_bytes(), before)
        saved = metadata.read_ratings()
        self.assertNotIn(old_key, saved)
        self.assertEqual(saved[metadata.file_identity(target)], {"rating": 4, "label": "紅色"})
        self.warning.assert_not_called()

    def test_invalid_and_colliding_renames_leave_original_and_ratings(self) -> None:
        before = dict(self.seed_ratings())
        original = self.a.read_bytes()
        for name in ("../escape.png", "b.png"):
            with self.subTest(name=name):
                self.select(self.a)
                with patch_dialog(ui, "RenameDialog", new_name=name):
                    self.window.rename_selected()
                self.assertEqual(self.a.read_bytes(), original)
                self.assertEqual(metadata.read_ratings(), before)
        self.assertEqual(self.warning.call_count, 2)

    def test_failed_rename_does_not_transfer_rating(self) -> None:
        before = dict(self.seed_ratings())
        self.select(self.a)
        with patch_dialog(ui, "RenameDialog", new_name="renamed.png"), patch.object(Path, "rename", side_effect=PermissionError("locked")):
            self.window.rename_selected()
        self.assertTrue(self.a.exists())
        self.assertEqual(metadata.read_ratings(), before)
        self.warning.assert_called_once()

    def test_windows_invalid_names_never_attempt_rename_or_change_ratings(self) -> None:
        before = dict(self.seed_ratings())
        original = self.a.read_bytes()
        invalid = (
            "bad\0name.png", "control\x1f.png", "control\x7f.png", "folder/name.png", "folder\\name.png",
            "stream:payload.png", "<bad>.png", 'quote".png', "pipe|.png", "query?.png", "star*.png",
            "trailing.png.", "trailing.png ", "CON", "con.png", "NUL.txt", "AUX", "PRN.jpg",
            "COM1.png", "LPT9.txt", "COM¹.png", "CONIN$", "CONOUT$", ".", "..",
        )
        for name in invalid:
            with self.subTest(name=repr(name)):
                self.warning.reset_mock()
                self.select(self.a)
                with patch_dialog(ui, "RenameDialog", new_name=name), patch.object(Path, "rename") as rename:
                    self.window.rename_selected()
                rename.assert_not_called()
                self.assertEqual(self.a.read_bytes(), original)
                self.assertEqual(metadata.read_ratings(), before)
                self.warning.assert_called_once()

    def test_rename_runtime_value_error_is_controlled(self) -> None:
        before = dict(self.seed_ratings())
        self.select(self.a)
        with patch_dialog(ui, "RenameDialog", new_name="renamed.png"), patch.object(Path, "rename", side_effect=ValueError("invalid path")):
            self.window.rename_selected()
        self.assertTrue(self.a.exists())
        self.assertEqual(metadata.read_ratings(), before)
        self.warning.assert_called_once()

    def test_batch_move_collision_preserves_every_source_and_destination(self) -> None:
        before = self.seed_ratings()
        blocked = self.destination / self.b.name
        blocked.write_bytes(b"existing destination bytes")
        original = self.a.read_bytes()
        self.select(self.a, self.b)
        transfer_patch, exec_patch, dialogs = self.auto_close_transfer_result()
        with patch_dialog(ui, "TransferDialog", destination=self.destination), transfer_patch, exec_patch, patch.object(
            transfer_progress.FileConflictDialog, "exec", return_value=QDialog.DialogCode.Rejected
        ):
            self.window.copy_or_move_selected(move=True)
        target = self.destination / self.a.name
        self.assertFalse(target.exists())
        self.assertEqual(self.a.read_bytes(), original)
        self.assertTrue(self.b.exists())
        self.assertEqual(blocked.read_bytes(), b"existing destination bytes")
        saved = metadata.read_ratings()
        self.assertEqual(saved, before)
        self.assertEqual(len(dialogs), 1)
        self.assertIsNone(dialogs[0].snapshot)
        self.assertTrue(dialogs[0].worker.cancelled)
        self.assertIsNone(dialogs[0].error)

    def test_failed_move_preserves_original_rating(self) -> None:
        before = dict(self.seed_ratings())
        self.select(self.a)
        transfer_patch, exec_patch, dialogs = self.auto_close_transfer_result()
        with patch_dialog(ui, "TransferDialog", destination=self.destination), transfer_patch, exec_patch, patch.object(xmp_workflow, "move_exclusive", side_effect=PermissionError("locked")):
            self.window.copy_or_move_selected(move=True)
        self.assertTrue(self.a.exists())
        self.assertFalse((self.destination / self.a.name).exists())
        self.assertEqual(metadata.read_ratings(), before)
        self.assertEqual(len(dialogs), 1)
        self.assertIsNone(dialogs[0].snapshot)
        self.assertIn("locked", dialogs[0].error)

    def test_copy_retains_source_and_collision_preserves_destination(self) -> None:
        before = dict(self.seed_ratings())
        original = self.a.read_bytes()
        self.select(self.a)
        transfer_patch, exec_patch, dialogs = self.auto_close_transfer_result()
        with patch_dialog(ui, "TransferDialog", destination=self.destination), transfer_patch, exec_patch:
            self.window.copy_or_move_selected(move=False)
        target = self.destination / self.a.name
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(self.a.read_bytes(), original)
        expected = dict(before)
        expected[metadata.file_identity(target)] = before[metadata.file_identity(self.a)]
        self.assertEqual(metadata.read_ratings(), expected)
        target.write_bytes(b"protected collision")
        self.select(self.a)
        transfer_patch, exec_patch, _ = self.auto_close_transfer_result()
        conflict_decisions = []

        def skip_conflict(dialog):
            conflict_decisions.append(dialog.conflict)
            dialog._choose("skip")
            return QDialog.DialogCode.Accepted

        with patch_dialog(ui, "TransferDialog", destination=self.destination), transfer_patch, exec_patch, patch.object(
            transfer_progress.FileConflictDialog, "exec", new=skip_conflict
        ):
            self.window.copy_or_move_selected(move=False)
        self.assertEqual(target.read_bytes(), b"protected collision")
        self.assertEqual(len(conflict_decisions), 1)

    def test_rating_change_immediately_updates_active_filter_and_clears_details(self) -> None:
        self.seed_ratings()
        self.window.rating_filter.setCurrentText("≥4★")
        self.select(self.a)
        self.window.rating_combo.setCurrentText("2")
        self.assertEqual(self.visible_paths(), [])
        self.assertIsNone(self.window.current_path())
        self.assertEqual(self.window.meta_table.rowCount(), 0)
        self.assertFalse(self.window.rating_combo.isEnabled())
        self.assertEqual(metadata.read_ratings()[metadata.file_identity(self.a)]["rating"], 2)

    def test_label_change_immediately_updates_active_label_filter(self) -> None:
        self.seed_ratings()
        self.window.label_filter.setCurrentText("紅色")
        self.select(self.a)
        self.window.label_combo.setCurrentText("藍色")
        self.assertEqual(self.visible_paths(), [])
        self.assertEqual(metadata.read_ratings()[metadata.file_identity(self.a)]["label"], "藍色")

    def test_rating_change_immediately_reorders_rating_sort(self) -> None:
        self.seed_ratings()
        self.window.sort_combo.setCurrentText("評分高到低")
        self.assertEqual(self.visible_paths(), [self.a, self.b])
        self.select(self.b)
        self.window.rating_combo.setCurrentText("5")
        self.assertEqual(self.visible_paths(), [self.b, self.a])
        self.assertEqual(self.window.current_path(), self.b)

    def test_rating_save_failure_warns_and_keeps_persisted_values(self) -> None:
        before = dict(self.seed_ratings())
        self.select(self.a)
        with patch.object(ui, "update_ratings", side_effect=PermissionError("read only")):
            self.window.rating_combo.setCurrentText("1")
        self.assertEqual(metadata.read_ratings(), before)
        self.assertEqual(self.window.ratings, before)
        self.assertEqual(self.window.rating_combo.currentText(), "4")
        self.warning.assert_called_once()

    def test_rating_persistence_failure_after_rename_is_explicit(self) -> None:
        self.seed_ratings()
        before = metadata.RATINGS_FILE.read_bytes()
        self.select(self.a)
        with patch_dialog(ui, "RenameDialog", new_name="renamed.png"), patch.object(catalog.CatalogTransaction, "commit", side_effect=PermissionError("read only")):
            self.window.rename_selected()
        target = self.a.with_name("renamed.png")
        self.assertFalse(target.exists())
        self.assertTrue(self.a.exists())
        self.assertIn(metadata.file_identity(self.a), self.window.ratings)
        self.assertEqual(metadata.RATINGS_FILE.read_bytes(), before)
        self.warning.assert_called_once()
        self.assertIn("整組檔案操作未完成", self.warning.call_args.args[2])

    def test_trash_cancel_performs_no_operation(self) -> None:
        self.select(self.a)
        from PySide6.QtWidgets import QDialog
        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Rejected), patch("send2trash.send2trash") as trash:
            self.window.delete_selected()
        trash.assert_not_called()
        self.assertTrue(self.a.exists())

    def test_missing_trash_dependency_keeps_files_and_warns(self) -> None:
        self.select(self.a)
        from PySide6.QtWidgets import QDialog
        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Accepted), patch.dict(sys.modules, {"send2trash": None}):
            self.window.delete_selected()
        self.assertTrue(self.a.exists())
        self.warning.assert_called_once()
        self.assertIn("Send2Trash", self.warning.call_args.args[2])

    def test_trash_uses_recycle_api_and_handles_failure_without_permanent_delete(self) -> None:
        self.select(self.a, self.b)
        from PySide6.QtWidgets import QDialog
        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Accepted), patch("send2trash.send2trash", side_effect=[None, PermissionError("locked")]) as trash:
            self.window.delete_selected()
        self.assertEqual([call.args[0] for call in trash.call_args_list], [str(self.a), str(self.b)])
        self.assertTrue(self.a.exists())  # Mocked recycle; no actual trash operation.
        self.assertTrue(self.b.exists())
        self.warning.assert_called_once()

    def test_actual_size_lazily_decodes_native_pixels_and_fit_works_afterwards(self) -> None:
        wide = self.assets / "wide.png"
        Image.new("RGB", (8000, 8), "green").save(wide)
        lightbox = self.window.lightbox
        with patch.object(thumbnailer, "make_viewer_original_image", wraps=thumbnailer.make_viewer_original_image) as native:
            lightbox.open_at([wide], 0)
            self.wait_lightbox(lightbox)
            native.assert_not_called()
            self.assertEqual(lightbox.pix_item.pixmap().width(), 6000)
            QTest.keyClick(lightbox, Qt.Key.Key_1)
            self.wait_lightbox(lightbox)
            self.assertEqual(lightbox.pix_item.pixmap().width(), 8000)
            self.assertEqual(lightbox.view.transform().m11(), 1.0)
            self.assertFalse(lightbox.fit_mode)
            self.assertIn("100% 原寸", lightbox.info_label.text())
            QTest.keyClick(lightbox, Qt.Key.Key_1)
            self.wait_lightbox(lightbox)
            self.assertEqual(native.call_count, 1)
            self.assertEqual(native.call_args.args[0], wide)
            QTest.keyClick(lightbox, Qt.Key.Key_F)
            self.wait_lightbox(lightbox)
            self.assertTrue(lightbox.fit_mode)
            self.assertLessEqual(lightbox.view.transform().m11(), 1.0)
            self.assertIn("滿版檢視", lightbox.info_label.text())

    def test_unavailable_native_resolution_preserves_fit_preview_and_reports_limit(self) -> None:
        lightbox = self.window.lightbox
        lightbox.open_at([self.a], 0)
        self.wait_lightbox(lightbox)
        before_pixmap = lightbox.pix_item.pixmap().cacheKey()
        before_transform = lightbox.view.transform()
        from PySide6.QtGui import QImage
        with patch.object(thumbnailer, "make_viewer_original_image", return_value=QImage()):
            QTest.keyClick(lightbox, Qt.Key.Key_1)
            self.wait_lightbox(lightbox)
        self.assertEqual(lightbox.pix_item.pixmap().cacheKey(), before_pixmap)
        self.assertEqual(lightbox.view.transform(), before_transform)
        self.assertTrue(lightbox.fit_mode)
        self.assertIn("未切換 100%", lightbox.info_label.text())

    def test_high_dpi_native_size_and_fit_map_to_physical_pixels(self) -> None:
        lightbox = self.window.lightbox
        with patch.object(lightbox.view.viewport(), "devicePixelRatioF", return_value=1.25):
            lightbox.open_at([self.a], 0)
            self.wait_lightbox(lightbox)
            # Small images must not be upscaled by the device pixel ratio.
            self.assertAlmostEqual(lightbox.view.transform().m11(), 0.8)
            lightbox.actual_size()
            self.wait_lightbox(lightbox)
            self.assertEqual(lightbox.pix_item.pixmap().devicePixelRatioF(), 1.0)
            self.assertAlmostEqual(lightbox.view.transform().m11(), 0.8)
            self.assertAlmostEqual(lightbox.view.transform().m11() * 1.25, 1.0)
            self.assertIn("100% 原寸", lightbox.info_label.text())
            QTest.keyClick(lightbox, Qt.Key.Key_Plus)
            self.wait_lightbox(lightbox)
            self.assertIn("125% 原寸", lightbox.info_label.text())
            QTest.keyClick(lightbox, Qt.Key.Key_F)
            self.wait_lightbox(lightbox)
            self.assertAlmostEqual(lightbox.view.transform().m11(), 0.8)
            self.assertTrue(lightbox.fit_mode)

    def test_native_decode_exception_preserves_preview(self) -> None:
        lightbox = self.window.lightbox
        lightbox.open_at([self.a], 0)
        self.wait_lightbox(lightbox)
        before = lightbox.pix_item.pixmap().cacheKey()
        with patch.object(thumbnailer, "make_viewer_original_image", side_effect=RuntimeError("decoder unavailable")):
            lightbox.actual_size()
            self.wait_lightbox(lightbox)
        self.assertEqual(lightbox.pix_item.pixmap().cacheKey(), before)
        self.assertTrue(lightbox.fit_mode)
        self.assertIn("無法載入原寸", lightbox.info_label.text())

    def test_next_image_returns_to_fit_and_native_decode_remains_lazy(self) -> None:
        lightbox = self.window.lightbox
        with patch.object(thumbnailer, "make_viewer_original_image", wraps=thumbnailer.make_viewer_original_image) as native:
            lightbox.open_at([self.a, self.b], 0)
            self.wait_lightbox(lightbox)
            lightbox.actual_size()
            self.wait_lightbox(lightbox)
            QTest.keyClick(lightbox, Qt.Key.Key_Right)
            self.wait_lightbox(lightbox)
            self.assertEqual(lightbox.index, 1)
            self.assertTrue(lightbox.fit_mode)
            self.assertFalse(lightbox.native_loaded)
            self.assertEqual(native.call_count, 1)
            self.assertEqual(native.call_args.args[0], self.a)

    def test_keyboard_zoom_remains_available_after_native_size(self) -> None:
        lightbox = self.window.lightbox
        lightbox.open_at([self.a], 0)
        self.wait_lightbox(lightbox)
        lightbox.actual_size()
        self.wait_lightbox(lightbox)
        for key, expected in ((Qt.Key.Key_Plus, 1.25), (Qt.Key.Key_Minus, 1.0)):
            QTest.keyClick(lightbox, key)
            self.wait_lightbox(lightbox)
            self.assertAlmostEqual(lightbox.view.transform().m11(), expected)
            self.assertIn(f"{expected * 100:.0f}% 原寸", lightbox.info_label.text())
        self.assertFalse(lightbox.fit_mode)

    def test_f11_and_escape_keep_existing_lightbox_shortcuts(self) -> None:
        lightbox = self.window.lightbox
        lightbox.open_at([self.a], 0)
        QTest.keyClick(lightbox, Qt.Key.Key_F11)
        self.assertTrue(self.window.isFullScreen())
        QTest.keyClick(lightbox, Qt.Key.Key_F11)
        self.assertFalse(self.window.isFullScreen())
        QTest.keyClick(lightbox, Qt.Key.Key_Escape)
        self.assertTrue(lightbox.isHidden())

    def test_breadcrumb_navigates_to_clicked_ancestor(self) -> None:
        nested = self.assets / "nested"
        nested.mkdir()
        self.window.open_folder(nested)
        buttons = self.window.breadcrumb.findChildren(QPushButton)
        parent = next(button for button in buttons if button.text() == self.assets.name)
        parent.click()
        self.assertEqual(self.window.current_folder, self.assets.resolve())


class RatingsStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        TEST_ROOT.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="see-ratings-", dir=TEST_ROOT))
        self.data = self.root / "configured-data"
        with patch.dict(os.environ, {"SEE_DATA_DIR": str(self.data)}):
            spec = importlib.util.spec_from_file_location("src.bridge_app._metadata_workflow_test", metadata.__file__)
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        self.legacy = self.root / "legacy" / "ratings.json"
        self.legacy.parent.mkdir()
        self.legacy.write_text(json.dumps({"old-path": {"rating": 5, "label": "紅色"}}, ensure_ascii=False), encoding="utf-8")
        self.module.LEGACY_RATINGS_FILE = self.legacy

    def test_configured_state_and_cache_and_read_only_legacy_fallback(self) -> None:
        before = self.legacy.read_bytes()
        self.assertEqual(self.module.STATE_DIR, self.data / ".bridge_state")
        self.assertEqual(self.module.CACHE_DIR, self.data / ".bridge_cache")
        saved = self.module.read_ratings()
        self.assertEqual(saved, {"old-path": {"rating": 5, "label": "紅色"}})
        self.assertEqual(self.legacy.read_bytes(), before)
        self.assertFalse(self.data.exists())
        self.module.write_ratings(saved, expected_revision=self.module.read_ratings_snapshot().revision)
        raw = self.module.RATINGS_FILE.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("紅色", raw.decode("utf-8"))
        self.assertTrue(self.module.STATE_DIR.is_dir())
        self.assertEqual(self.legacy.read_bytes(), before)

    def test_existing_new_store_wins_even_if_empty(self) -> None:
        for saved in ({"new-path": {"rating": 1, "label": "藍色"}}, {}):
            with self.subTest(saved=saved):
                self.module.write_ratings(saved, expected_revision=self.module.read_ratings_snapshot().revision)
                before = self.module.RATINGS_FILE.read_bytes()
                self.assertEqual(self.module.read_ratings(), saved)
                self.assertEqual(self.module.RATINGS_FILE.read_bytes(), before)

    def test_malformed_existing_new_store_does_not_resurrect_legacy(self) -> None:
        self.module.ensure_state_dirs()
        self.module.RATINGS_FILE.write_text("invalid json", encoding="utf-8")
        with self.assertRaises(catalog.CatalogError):
            self.module.read_ratings()
        self.assertEqual(self.module.RATINGS_FILE.read_text(encoding="utf-8"), "invalid json")

    def test_failed_atomic_save_preserves_existing_bytes(self) -> None:
        self.module.write_ratings({"saved": {"rating": 4}}, expected_revision=self.module.read_ratings_snapshot().revision)
        before = self.module.RATINGS_FILE.read_bytes()
        with patch.object(self.module.os, "replace", side_effect=PermissionError("read only")):
            with self.assertRaises(catalog.CatalogError):
                self.module.write_ratings({"replacement": {"rating": 1}}, expected_revision=self.module.read_ratings_snapshot().revision)
        self.assertEqual(self.module.RATINGS_FILE.read_bytes(), before)
        self.assertEqual(list(self.module.STATE_DIR.glob("see-*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
