"""Behavioral tests for staged preferences and safe persistence."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QSpinBox, QDialog, QMessageBox

from src.bridge_app import metadata, thumbnailer, ui
from src.bridge_app.settings import SettingsError
from src.bridge_app.viewer_state import ViewerState


class PreferencesUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        base = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        base.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="prefs-ui-", dir=base))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.settings_file = self.root / "state" / "settings.json"
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {
            "DATA_ROOT": self.root,
            "STATE_DIR": self.root / "state",
            "CACHE_DIR": self.root / "cache",
            "RATINGS_FILE": self.root / "state" / "ratings.json",
            "LEGACY_RATINGS_FILE": self.root / "legacy.json",
        }.items():
            self.stack.enter_context(patch.object(metadata, name, value))
        self.stack.enter_context(patch.object(ui, "SETTINGS_FILE", self.settings_file))
        self.stack.enter_context(patch.object(ui, "load_start_folder", return_value=self.assets))
        self.stack.enter_context(patch.object(thumbnailer, "CACHE_DIR", self.root / "cache"))
        self.stack.enter_context(patch.object(thumbnailer, "make_thumbnail_image", return_value=None))
        self.stack.enter_context(patch.object(thumbnailer, "make_preview_image", return_value=None))
        self.stack.enter_context(patch.object(QMessageBox, "warning"))
        self.window = None

    def start(self):
        self.window = ui.BridgeWindow()
        self.window.show()
        self.addCleanup(self.close_window)
        self.app.processEvents()
        return self.window

    def close_window(self):
        if self.window is not None:
            self.window.shutdown_background()
            self.window._decode_pool.waitForDone(3000)
            self.window.close()
            self.window.deleteLater()
            self.app.processEvents()

    @staticmethod
    def default_values(**overrides):
        values = {
            "thumb_size": 208,
            "details_panel_visible": False,
            "viewer_mode": "fit_width",
            "viewer_zoom_locked": True,
            "viewer_physical_zoom": 1.75,
        }
        values.update(overrides)
        return values

    def test_dialog_values_are_staged_and_keep_viewer_state_independent(self):
        initial = ViewerState("manual", True, 2.0)
        dialog = ui.PreferencesDialog(172, True, initial)
        original = initial.settings().copy()
        controls = {
            "thumb_size": dialog.findChild(QSpinBox, "thumb_size"),
            "details_panel_visible": dialog.findChild(QCheckBox, "details_panel_visible"),
            "viewer_mode": dialog.findChild(QComboBox, "viewer_mode"),
            "viewer_zoom_locked": dialog.findChild(QCheckBox, "viewer_zoom_locked"),
        }
        self.assertTrue(all(controls.values()), "Preferences controls need stable object names for UI discovery")
        self.assertEqual((controls["thumb_size"].minimum(), controls["thumb_size"].maximum()), (96, 320))
        controls["thumb_size"].setValue(245)
        controls["details_panel_visible"].setChecked(False)
        controls["viewer_zoom_locked"].setChecked(False)
        self.assertEqual(dialog.values(), {
            "thumb_size": 245,
            "details_panel_visible": False,
            "viewer_mode": "manual",
            "viewer_zoom_locked": False,
            "viewer_physical_zoom": 2.0,
        })
        self.assertEqual(initial.settings(), original)
        self.assertFalse(self.settings_file.exists())
        dialog.reject()
        self.assertFalse(self.settings_file.exists())

    def test_dialog_can_switch_named_mode_while_preserving_hidden_physical_zoom(self):
        dialog = ui.PreferencesDialog(172, True, ViewerState("fit", False, 1.6))
        mode = dialog.findChild(QComboBox, "viewer_mode")
        self.assertIsNotNone(mode)
        mode.setCurrentIndex(mode.findData("actual"))
        values = dialog.values()
        self.assertEqual(values["viewer_mode"], "actual")
        self.assertEqual(values["viewer_physical_zoom"], 1.0)

    def test_cancel_route_discards_staged_values_and_keeps_file_and_live_widgets(self):
        initial = {"thumb_size": 160, "details_panel_visible": True, "viewer_mode": "fit", "viewer_zoom_locked": False, "viewer_physical_zoom": 1.0, "private_extension": {"keep": 7}}
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(json.dumps(initial), encoding="utf-8")
        window = self.start()
        before_bytes = self.settings_file.read_bytes()
        before_ui = (window.thumb_size, window.details_panel.isVisible(), window.lightbox.state.settings())
        def edit_then_cancel(dialog):
            dialog.findChild(QSpinBox, "thumb_size").setValue(280)
            return QDialog.DialogCode.Rejected

        with patch.object(ui.PreferencesDialog, "exec", new=edit_then_cancel):
            self.assertFalse(window.open_preferences())
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)
        self.assertEqual((window.thumb_size, window.details_panel.isVisible(), window.lightbox.state.settings()), before_ui)

    def test_apply_route_merges_unknown_keys_and_reopens_with_applied_values(self):
        original = {
            "last_folder": str(self.assets),
            "custom_future_setting": ["preserve", 3],
            "thumb_size": 160,
            "viewer_mode": "fit_width",
            "viewer_zoom_locked": False,
            "viewer_physical_zoom": 1.75,
        }
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(json.dumps(original), encoding="utf-8")
        window = self.start()
        values = self.default_values()
        def edit_then_save(dialog):
            dialog.findChild(QSpinBox, "thumb_size").setValue(values["thumb_size"])
            dialog.findChild(QCheckBox, "details_panel_visible").setChecked(values["details_panel_visible"])
            mode = dialog.findChild(QComboBox, "viewer_mode")
            mode.setCurrentIndex(mode.findData(values["viewer_mode"]))
            dialog.findChild(QCheckBox, "viewer_zoom_locked").setChecked(values["viewer_zoom_locked"])
            dialog.save_button.click()
            return dialog.result()

        with patch.object(ui.PreferencesDialog, "exec", new=edit_then_save), patch.object(ui, "merge_settings", wraps=ui.merge_settings) as merge:
            self.assertTrue(window.open_preferences())
        merge.assert_called_once()
        stored = json.loads(self.settings_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["custom_future_setting"], ["preserve", 3])
        self.assertEqual(stored["last_folder"], str(self.assets))
        self.assertEqual({key: stored[key] for key in values}, values)
        self.assertEqual(window.thumb_size, 208)
        self.assertEqual(window.thumb_slider.value(), 208)
        self.assertTrue(window.details_panel.isHidden())
        self.assertEqual(window.lightbox.state.settings(), {
            "viewer_mode": "fit_width",
            "viewer_zoom_locked": True,
            "viewer_physical_zoom": 1.75,
        })

        reopened_values = []

        def cancel_reopened(dialog):
            reopened_values.append(dialog.values())
            return QDialog.DialogCode.Rejected

        with patch.object(ui.PreferencesDialog, "exec", new=cancel_reopened):
            self.assertFalse(window.open_preferences())
        self.assertEqual(reopened_values, [values])

        window.shutdown_background()
        window._decode_pool.waitForDone(3000)
        window.close()
        window.deleteLater()
        self.app.processEvents()
        reopened_window = ui.BridgeWindow()
        self.window = reopened_window
        reopened_window.show()
        self.app.processEvents()
        self.assertEqual(reopened_window.thumb_size, values["thumb_size"])
        self.assertEqual(reopened_window.details_panel_action.isChecked(), values["details_panel_visible"])
        self.assertEqual(reopened_window.lightbox.state.settings(), {
            "viewer_mode": values["viewer_mode"],
            "viewer_zoom_locked": values["viewer_zoom_locked"],
            "viewer_physical_zoom": values["viewer_physical_zoom"],
        })

    def test_validation_boundaries_reject_without_writing_or_changing_live_state(self):
        window = self.start()
        baseline = {"custom": "untouched"}
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(json.dumps(baseline), encoding="utf-8")
        original_bytes = self.settings_file.read_bytes()
        original_ui = (window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings())
        for invalid in (
            self.default_values(thumb_size=95),
            self.default_values(thumb_size=321),
            self.default_values(thumb_size=True),
            self.default_values(details_panel_visible=1),
            self.default_values(viewer_mode="unknown"),
            self.default_values(viewer_zoom_locked=1),
            self.default_values(viewer_physical_zoom=65.0),
            self.default_values(viewer_mode="actual", viewer_physical_zoom=2.0),
        ):
            with self.subTest(invalid=invalid):
                self.assertFalse(window.apply_preferences(invalid))
                self.assertEqual(self.settings_file.read_bytes(), original_bytes)
                self.assertEqual((window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings()), original_ui)

    def test_corrupt_settings_and_save_failure_leave_existing_bytes_and_live_ui_unchanged(self):
        window = self.start()
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        corrupt = b'{"thumb_size": '
        self.settings_file.write_bytes(corrupt)
        original_ui = (window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings())
        self.assertFalse(window.apply_preferences(self.default_values()))
        self.assertEqual(self.settings_file.read_bytes(), corrupt)
        self.assertEqual((window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings()), original_ui)

        self.settings_file.write_text('{"keep": true}', encoding="utf-8")
        before = self.settings_file.read_bytes()
        with patch.object(ui, "merge_settings", side_effect=SettingsError("disk full")) as merge:
            self.assertFalse(window.apply_preferences(self.default_values()))
        merge.assert_called_once()
        self.assertEqual(self.settings_file.read_bytes(), before)
        self.assertEqual((window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings()), original_ui)

    def test_save_button_failure_keeps_dialog_open_and_cancel_keeps_original_file_and_ui(self):
        window = self.start()
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        original = {"thumb_size": 170, "details_panel_visible": True, "viewer_mode": "fit", "viewer_zoom_locked": False, "viewer_physical_zoom": 1.0, "future_key": "preserve"}
        self.settings_file.write_text(json.dumps(original), encoding="utf-8")
        before_bytes = self.settings_file.read_bytes()
        before_ui = (window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings())
        dialog = ui.PreferencesDialog(window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state, window)
        def save(values):
            saved = window.apply_preferences(values)
            if not saved:
                dialog.set_error(window._preferences_error)
            return saved

        dialog.set_save_callback(save)
        dialog.show()
        self.app.processEvents()
        dialog.findChild(QSpinBox, "thumb_size").setValue(252)
        with patch.object(ui, "merge_settings", side_effect=SettingsError("disk full")) as merge:
            dialog.save_button.click()
        self.app.processEvents()
        merge.assert_called_once()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.findChild(QSpinBox, "thumb_size").value(), 252)
        self.assertTrue(dialog.error_label.isVisible(), f"Dialog={dialog.isVisible()} error={dialog.error_label.text()!r}")
        self.assertIn("disk full", dialog.error_label.text())
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)
        self.assertEqual((window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings()), before_ui)
        dialog.reject()
        self.app.processEvents()
        self.assertEqual(self.settings_file.read_bytes(), before_bytes)
        self.assertEqual((window.thumb_size, window.details_panel_action.isChecked(), window.lightbox.state.settings()), before_ui)


if __name__ == "__main__":
    unittest.main()
