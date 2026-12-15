"""Bounded QImage workers, stale-result isolation and single-click viewer routing."""
from __future__ import annotations

import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from threading import Event, Lock
from unittest.mock import MagicMock, patch

from PIL import Image
from PySide6.QtCore import QPoint, QThread, QTimer, Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox
from shiboken6 import delete as delete_qobject
from src.bridge_app import external_apps, metadata, simple_viewers, thumbnailer, ui
from tests.file_dialog_test_support import patch_dialog


def colored(name="red", size=18):
    result = QImage(size, size, QImage.Format.Format_ARGB32)
    result.fill(QColor(name))
    return result


class BackgroundUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        test_root = Path(os.environ.get("SEE_TEST_ROOT", str(Path(tempfile.gettempdir()) / "see-viewer-tests")))
        test_root.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="see-background-ui-", dir=test_root))
        self.assets = self.root / "assets"
        self.assets.mkdir()
        self.a = self.assets / "a.png"
        self.b = self.assets / "b.png"
        Image.new("RGB", (10, 8), "red").save(self.a)
        Image.new("RGB", (10, 8), "blue").save(self.b)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.release = Event()
        self.addCleanup(self.release.set)
        for name, value in {"DATA_ROOT": self.root, "STATE_DIR": self.root / "state", "CACHE_DIR": self.root / "cache", "RATINGS_FILE": self.root / "state" / "ratings.json", "LEGACY_RATINGS_FILE": self.root / "legacy.json"}.items():
            self.stack.enter_context(patch.object(metadata, name, value))
        self.stack.enter_context(patch.object(ui, "SETTINGS_FILE", self.root / "state" / "settings.json"))
        self.stack.enter_context(patch.object(ui, "load_start_folder", return_value=self.assets))
        self.stack.enter_context(patch.object(thumbnailer, "CACHE_DIR", self.root / "cache"))
        self.warning = self.stack.enter_context(patch.object(QMessageBox, "warning"))
        self.window = None

    def start(self, loader=None, preview=None):
        if loader is not None:
            self.stack.enter_context(patch.object(thumbnailer, "make_thumbnail_image", side_effect=loader))
        if preview is not None:
            self.stack.enter_context(patch.object(thumbnailer, "make_preview_image", side_effect=preview))
        self.window = ui.BridgeWindow()
        self.window.show()
        self.addCleanup(self.close_window)
        return self.window

    def close_window(self):
        self.release.set()
        self.window.shutdown_background()
        self.window._decode_pool.waitForDone(3000)
        self.window.close()
        self.window.deleteLater()
        self.app.processEvents()

    def wait(self, condition, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            if condition():
                return
            QTest.qWait(5)
        self.fail("Background condition did not complete before test deadline")

    def item(self, path):
        return self.window._thumb_items[str(path)]

    def select(self, path):
        item = self.item(path)
        self.window.asset_list.clearSelection()
        self.window.asset_list.setCurrentItem(item)
        item.setSelected(True)

    def click(self, path, modifier=Qt.KeyboardModifier.NoModifier):
        item = self.item(path)
        self.window.asset_list.scrollToItem(item)
        self.app.processEvents()
        QTest.mouseClick(self.window.asset_list.viewport(), Qt.MouseButton.LeftButton, modifier, self.window.asset_list.visualItemRect(item).center())

    def test_open_automatically_processes_all_files_off_gui_with_only_two_inflight(self):
        for index in range(10):
            (self.assets / f"unknown-{index}.opaque").write_bytes(b"unknown")
        calls, threads, lock = [], [], Lock()

        def load(path, size, *, cancel_event):
            with lock:
                calls.append(path)
                threads.append(QThread.currentThread() == self.app.thread())
            self.release.wait(2)
            return QImage() if path.suffix == ".opaque" else colored()

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        self.assertEqual(len(window._inflight), 2)
        self.assertEqual(window._decode_pool.maxThreadCount(), 2)
        ticks = []
        heartbeat = QTimer(window)
        heartbeat.timeout.connect(lambda: ticks.append(1))
        heartbeat.start(5)
        QTest.qWait(35)
        heartbeat.stop()
        self.assertTrue(ticks)
        self.assertEqual(len(calls), 2)
        # Filtered-out files still finish without a click or manual refresh.
        window.filter_combo.setCurrentText("一般圖片")
        self.release.set()
        self.wait(lambda: len(window._thumb_completed) == 12)
        self.assertEqual(set(calls), set(window.assets))
        self.assertFalse(any(threads))
        self.assertEqual(len(window._thumb_failures), 10)
        window.filter_combo.setCurrentText("全部")
        unknown = self.assets / "unknown-0.opaque"
        self.assertFalse(self.item(unknown).icon().isNull())
        self.assertIn("格式圖示", window.statusBar().currentMessage())

    def test_folder_switch_cancels_old_workers_and_never_applies_to_same_named_new_items(self):
        other = self.root / "other"
        other.mkdir()
        for name in ("a.png", "b.png"):
            Image.new("RGB", (8, 7), "green").save(other / name)
        calls = []

        def load(path, size, *, cancel_event):
            calls.append((path, cancel_event))
            if path.parent == self.assets:
                self.release.wait(2)
                return colored("red")  # Deliberately ignore cancellation in decoder.
            return colored("green")

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        window.open_folder(other)
        self.assertTrue(all(cancel.is_set() for _, cancel in calls))
        self.assertEqual(len(window._inflight), 2)
        self.release.set()
        self.wait(lambda: len(window._thumb_completed) == 2 and not window._inflight)
        for key, image in window._thumb_cache.items():
            self.assertEqual(Path(key[2]).parent, other)
            self.assertEqual(image.pixelColor(0, 0), QColor("green"))

    def test_size_change_invalidates_old_results_and_requeues_all_files(self):
        calls = []

        def load(path, size, *, cancel_event):
            calls.append((size, cancel_event))
            if size == 170:
                self.release.wait(2)
            return colored(size=size)

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        window.on_thumb_size_changed(240)
        self.release.set()
        self.wait(lambda: len(window._thumb_completed) == 2 and not window._inflight)
        self.assertTrue(all(key[3] == 240 for key in window._thumb_cache))
        self.assertTrue(all(image.width() == 240 for image in window._thumb_cache.values()))

    def test_replaced_or_deleted_source_result_is_discarded(self):
        calls = []

        def load(path, size, *, cancel_event):
            calls.append(path)
            self.release.wait(2)
            return colored()

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        self.a.write_bytes(b"replaced source of different size")
        self.b.unlink()
        self.release.set()
        self.wait(lambda: not window._inflight)
        self.assertFalse(window._thumb_cache)
        self.assertFalse(window._thumb_completed)

    def test_old_selection_preview_cannot_replace_new_selection(self):
        calls = []

        def preview(path, size, *, cancel_event):
            calls.append((path, cancel_event))
            if path == self.a:
                self.release.wait(2)
                return colored("red")
            return colored("blue")

        window = self.start(lambda *args, **kwargs: QImage(), preview)
        self.wait(lambda: not window._inflight)
        self.select(self.a)
        self.wait(lambda: calls)
        self.select(self.b)
        self.assertTrue(calls[0][1].is_set())
        self.release.set()
        self.wait(lambda: not window._preview_image.isNull() and not window._inflight)
        self.assertEqual(window._preview_image.pixelColor(0, 0), QColor("blue"))
        self.assertEqual(window.current_path(), self.b)

    def test_close_cancels_without_waiting_for_decoder_and_late_results_do_nothing(self):
        calls = []

        def load(path, size, *, cancel_event):
            calls.append(cancel_event)
            self.release.wait(2)
            return colored()

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        before = time.monotonic()
        window.close()
        self.assertLess(time.monotonic() - before, 0.5)
        self.assertTrue(all(cancel.is_set() for cancel in calls))
        self.release.set()
        self.wait(lambda: not window._inflight)
        self.assertFalse(window._thumb_cache)

    def test_close_with_unfinished_jobs_and_deleted_signal_sources_finishes_safely(self):
        calls = []

        def load(path, size, *, cancel_event):
            calls.append(cancel_event)
            self.release.wait(2)
            return colored()

        window = self.start(load)
        self.wait(lambda: len(calls) == 2)
        window.close()
        self.assertTrue(all(cancel.is_set() for cancel in calls))
        for job in list(window._inflight.values()):
            delete_qobject(job.signals)
        self.release.set()
        self.wait(lambda: window._decode_pool.activeThreadCount() == 0)
        self.assertFalse(window._thumb_cache)

    def test_deleted_signal_source_runtime_error_only_suppressed_after_cancellation(self):
        cancel = Event()
        key = (1, "thumbnail", str(self.a), 170, ui.source_stamp(self.a))
        job = ui.DecodeJob(1, key, self.a, 170, cancel)
        delete_qobject(job.signals)
        with patch.object(thumbnailer, "make_thumbnail_image", return_value=colored()):
            with self.assertRaises(RuntimeError):
                job.run()
            cancel.set()
            job.run()

    def test_selection_does_not_open_viewers_and_single_click_routes_pdf_video_image(self):
        pdf = self.assets / "document.pdf"
        video = self.assets / "iphone.mov"
        unknown = self.assets / "unknown.bin"
        for path in (pdf, video, unknown):
            path.write_bytes(b"route test")
        window = self.start(lambda *args, **kwargs: QImage(), lambda *args, **kwargs: QImage())
        with patch.object(simple_viewers, "PdfViewer") as pdf_type, patch.object(simple_viewers, "VideoViewer") as video_type, patch.object(window.lightbox, "open_at") as image_open:
            self.select(video)
            self.select(pdf)
            pdf_type.assert_not_called()
            video_type.assert_not_called()
            self.click(pdf)
            pdf_type.assert_called_once_with(window)
            pdf_type.return_value.open_path.assert_called_once_with(pdf)
            pdf_type.return_value.setWindowModality.assert_called_once_with(Qt.WindowModality.NonModal)
            self.click(video)
            video_type.return_value.open_path.assert_called_once_with(video)
            self.click(self.a)
            self.assertEqual(set(image_open.call_args.args[0]), {self.a, self.b})
            self.click(unknown)
            self.assertEqual(image_open.call_count, 1)
            self.assertIn("此格式", window.statusBar().currentMessage())

    def test_ctrl_click_multiselect_does_not_play_and_viewer_instances_are_reused_closed(self):
        video = self.assets / "iphone.mov"
        video.write_bytes(b"route")
        window = self.start(lambda *args, **kwargs: QImage(), lambda *args, **kwargs: QImage())
        with patch.object(simple_viewers, "VideoViewer") as viewer_type:
            self.click(video, Qt.KeyboardModifier.ControlModifier)
            viewer_type.assert_not_called()
            self.click(video)
            self.click(video)
            viewer_type.assert_called_once()
            self.assertEqual(viewer_type.return_value.open_path.call_count, 2)
            window.close()
            viewer_type.return_value.close.assert_called_once()

    def test_real_context_menu_groups_actions_and_external_launch_requires_explicit_choice(self):
        video = self.assets / "iphone.mov"
        pdf = self.assets / "document.pdf"
        video.write_bytes(b"route")
        pdf.write_bytes(b"route")
        window = self.start(lambda *args, **kwargs: QImage(), lambda *args, **kwargs: QImage())
        holder = {}
        original_build = window.build_context_menu

        def capture(paths):
            menu, actions = original_build(paths)
            holder["actions"] = actions
            holder["menu"] = menu
            menu.exec = lambda *args: actions[self.chosen_action]
            return menu, actions

        with patch.object(window, "build_context_menu", side_effect=capture):
            video_menu, video_actions = window.build_context_menu([video])
            self.assertIsNotNone(video_menu)
            self.assertIsNotNone(video_actions["external_potplayer"])
            self.assertIsNone(video_actions["external_readall"])
            self.assertIsNotNone(video_actions["xmp_import"])
            self.assertEqual(video_actions["xmp_import"].parent().title(), "XMP 中繼資料")
            with patch.object(window, "launch_selected_external") as launch:
                self.assertFalse(launch.called, "Building a QMenu must never launch an external program")
                self.select(video)
                self.chosen_action = "external_potplayer"
                item = window._thumb_items[str(video)]
                pos = window.asset_list.visualItemRect(item).center()
                window.show_context_menu(pos)
                launch.assert_called_once_with("video")

            pdf_menu, pdf_actions = window.build_context_menu([pdf])
            self.assertIsNotNone(pdf_menu)
            self.assertIsNotNone(pdf_actions["external_readall"])
            self.assertIsNone(pdf_actions["external_potplayer"])
            with patch.object(window, "launch_selected_external") as launch:
                self.select(pdf)
                self.chosen_action = "external_readall"
                item = window._thumb_items[str(pdf)]
                pos = window.asset_list.visualItemRect(item).center()
                window.show_context_menu(pos)
                launch.assert_called_once_with("pdf")

            with patch.object(window, "import_selected_xmp") as import_xmp:
                self.chosen_action = "xmp_import"
                item = window._thumb_items[str(pdf)]
                pos = window.asset_list.visualItemRect(item).center()
                window.show_context_menu(pos)
                import_xmp.assert_called_once_with()

    def test_context_menu_right_click_selection_rules_and_folder_mixed_empty_area(self):
        sub = self.assets / "folder"
        sub.mkdir()
        third = self.assets / "c.png"
        Image.new("RGB", (10, 8), "green").save(third)
        window = self.start(lambda *args, **kwargs: QImage(), lambda *args, **kwargs: QImage())

        folder_menu, folder_actions = window.build_context_menu([sub])
        self.assertTrue(folder_actions["open"].isEnabled())
        self.assertFalse(folder_actions["rename"].isEnabled())
        mixed_menu, mixed_actions = window.build_context_menu([sub, self.a])
        self.assertTrue(mixed_menu)
        for key in ("open", "rename", "copy", "move"):
            self.assertFalse(mixed_actions[key].isEnabled(), key)
        self.assertFalse(mixed_actions["recycle"].isEnabled())
        self.assertIsNone(mixed_actions["external_potplayer"])
        self.assertIsNone(mixed_actions["external_readall"])
        self.assertIsNone(mixed_actions["xmp_import"])

        holder = {}
        original_build = window.build_context_menu

        def capture(paths):
            menu, actions = original_build(paths)
            holder["actions"] = actions
            menu.exec = lambda *args: actions[self.chosen_action]
            return menu, actions

        def right_click(path, key):
            holder.clear()
            self.chosen_action = key
            item = window._thumb_items[str(path)]
            pos = window.asset_list.visualItemRect(item).center()
            window.asset_list.customContextMenuRequested.emit(pos)

        window.asset_list.clearSelection()
        self.select(self.a)
        self.click(self.b, Qt.KeyboardModifier.ControlModifier)
        expected_multi = {self.a, self.b}
        with patch.object(window, "build_context_menu", side_effect=capture), patch.object(window, "copy_or_move_selected") as copy_move, patch.object(window, "rename_selected") as rename:
            right_click(self.b, "copy")
            copy_move.assert_called_once_with(move=False)
            self.assertEqual(set(window.selected_paths()), expected_multi)

            right_click(third, "rename")
            rename.assert_called_once_with()
            self.assertEqual(window.selected_paths(), [third])

            folder_item = next(
                window.asset_list.item(index)
                for index in range(window.asset_list.count())
                if window.asset_list.item(index).data(ui.PATH_ROLE) == str(sub)
            )
            folder_pos = window.asset_list.visualItemRect(folder_item).center()
            with patch.object(window, "open_folder") as open_folder:
                self.chosen_action = "open"
                window.asset_list.customContextMenuRequested.emit(folder_pos)
                open_folder.assert_called_once_with(sub)

            # A blank viewport location must not reuse the previous selection/menu.
            viewport = window.asset_list.viewport()
            blank = next((QPoint(x, y)
                          for y in range(viewport.height() - 1, -1, -5)
                          for x in range(viewport.width() - 1, -1, -5)
                          if window.asset_list.itemAt(x, y) is None), None)
            self.assertIsNotNone(blank, "The compact fixture should leave an empty area in the asset grid")
            exec_count = len([call for call in window.build_context_menu.mock_calls])
            holder.clear()
            window.asset_list.customContextMenuRequested.emit(blank)
            self.assertNotIn("actions", holder)
            self.assertEqual(len([call for call in window.build_context_menu.mock_calls]), exec_count)

    def test_recycle_confirmation_cancel_keeps_original_file(self):
        window = self.start(lambda *args, **kwargs: QImage(), lambda *args, **kwargs: QImage())
        self.select(self.a)
        from PySide6.QtWidgets import QDialog
        with patch_dialog(ui, "RecycleConfirmationDialog", result=QDialog.DialogCode.Rejected) as question:
            window.delete_selected()
        question.assert_called_once()
        self.assertTrue(self.a.exists())

    def test_large_text_read_is_bounded_and_html_like_content_stays_plain(self):
        text = self.assets / "large.html"
        text.write_bytes(b"<script>inert</script>" + b"x" * (ui.TEXT_PREVIEW_MAX_BYTES * 4))
        with text.open("rb") as stream:
            reader = MagicMock()
            reader.read.side_effect = stream.read
            handle = MagicMock()
            handle.__enter__.return_value = reader
            with patch.object(Path, "open", return_value=handle):
                ui.read_text_snippet(text)
            reader.read.assert_called_once_with(ui.TEXT_PREVIEW_MAX_BYTES + 1)
        window = self.start(lambda *args, **kwargs: QImage())
        self.select(text)
        self.assertEqual(window.preview_label.textFormat(), Qt.TextFormat.PlainText)
        self.assertTrue(window.preview_label.text().startswith("<script>inert</script>"))
        self.assertLess(len(window.preview_label.text()), ui.TEXT_PREVIEW_MAX_BYTES + 100)


if __name__ == "__main__":
    unittest.main()
