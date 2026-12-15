"""Behavioral regression checks for user-facing PDF and video controls."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path
import unittest
from unittest.mock import patch

import fitz
from PySide6.QtCore import QSize, Qt
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.bridge_app import simple_viewers


class ViewerControlBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.root = Path(os.environ.get("SEE_TEST_ROOT", Path(os.environ.get("TEMP", ".")) / "see-viewer-tests"))
        cls.root.mkdir(parents=True, exist_ok=True)
        cls.pdf = cls.root / "controls-fixture.pdf"
        if not cls.pdf.exists():
            doc = fitz.open()
            for number in range(3):
                page = doc.new_page(width=612, height=792)
                page.draw_rect(fitz.Rect(0, 0, 612, 792), color=None, fill=(0.98, 0.97, 0.94))
                page.insert_text((48, 64), f"Controls page {number + 1}", fontsize=20)
            doc.save(cls.pdf)
            doc.close()
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise unittest.SkipTest("ffmpeg is required for generated video fixtures")
        cls.ffmpeg = Path(ffmpeg)
        cls.video = cls.root / "viewer-controls-keyboard.mp4"
        if not cls.video.exists():
            result = subprocess.run(
                [str(cls.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "lavfi", "-i", "testsrc=size=320x180:rate=15", "-t", "3",
                 "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(cls.video)],
                capture_output=True, text=True, timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                raise RuntimeError(f"Could not generate keyboard playback fixture: {result.stderr[-500:]}")

    def wait_until(self, predicate, timeout_ms=5000):
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            QTest.qWait(20)
        return bool(predicate())

    def test_page_field_commit_and_navigation_stay_within_document(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        viewer.open_path(self.pdf)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 3))
        self.assertEqual(viewer.page.value(), 1)

        viewer.page.setFocus()
        viewer.page.selectAll()
        QTest.keyClicks(viewer.page, "3")
        QTest.keyClick(viewer.page, Qt.Key.Key_Return)
        self.assertTrue(self.wait_until(lambda: viewer.page.value() == 3))
        self.assertEqual(viewer.view.pageNavigator().currentPage(), 2)

        viewer.next_button.click()
        self.assertEqual(viewer.page.value(), 3)
        viewer.previous_button.click()
        self.assertEqual(viewer.page.value(), 2)
        viewer.go_page(0)
        self.assertEqual(viewer.page.value(), 1)
        viewer.go_page(99)
        self.assertEqual(viewer.page.value(), 3)

    def test_more_speed_menu_tracks_combo_and_player_rate(self):
        viewer = simple_viewers.VideoViewer()
        self.addCleanup(viewer.close)
        viewer.volume.setValue(25)
        self.assertAlmostEqual(viewer.audio.volume(), 0.25)
        viewer.volume.setValue(0)
        self.assertEqual(viewer.audio.volume(), 0)
        action = viewer._speed_actions[4]  # 1.5x
        action.trigger()
        self.assertEqual(viewer.speed.currentData(), 1.5)
        self.assertAlmostEqual(viewer.player.playbackRate(), 1.5)
        self.assertTrue(action.isChecked())
        self.assertFalse(viewer._speed_actions[2].isChecked())

        viewer.speed.setCurrentIndex(5)  # Also verify reverse synchronization.
        self.assertEqual(viewer.player.playbackRate(), 2.0)
        self.assertTrue(viewer._speed_actions[5].isChecked())
        self.assertFalse(action.isChecked())

    def test_opening_video_does_not_launch_external_player_and_close_releases_source(self):
        missing = self.root / "nonexistent-controls-sample.mp4"
        viewer = simple_viewers.VideoViewer()
        self.addCleanup(viewer.close)
        with patch.object(simple_viewers, "launch_potplayer") as potplayer:
            viewer.open_path(missing)
            potplayer.assert_not_called()
        self.assertIsNone(viewer.path)
        self.assertEqual(viewer.status.text(), "影片已移動或不存在。")

        # A valid local URL is enough to exercise the explicit open/close path;
        # actual codec playback is covered by the existing media integration test.
        media = self.root / "close-release-probe.mp4"
        media.write_bytes(b"synthetic-not-a-video")
        with patch.object(simple_viewers, "launch_potplayer") as potplayer:
            viewer.open_path(media)
            potplayer.assert_not_called()
            viewer.close()
            self.app.processEvents()
            self.assertEqual(viewer.player.playbackState(), QMediaPlayer.PlaybackState.StoppedState)
            self.assertTrue(viewer.player.source().isEmpty())

    def test_space_toggles_once_when_play_button_has_focus(self):
        viewer = simple_viewers.VideoViewer()
        self.addCleanup(viewer.close)
        viewer.open_path(self.video)
        self.assertTrue(self.wait_until(lambda: viewer.player.duration() >= 2800))
        self.assertTrue(self.wait_until(lambda: viewer.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState))
        viewer.play_button.setFocus()
        self.assertTrue(self.wait_until(viewer.play_button.hasFocus))

        QTest.keyClick(viewer.play_button, Qt.Key.Key_Space)
        self.assertTrue(self.wait_until(lambda: viewer.player.playbackState() == QMediaPlayer.PlaybackState.PausedState),
                        "Space with play button focus must pause exactly once")
        QTest.keyClick(viewer.play_button, Qt.Key.Key_Space)
        self.assertTrue(self.wait_until(lambda: viewer.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState),
                        "Space with play button focus must resume exactly once")

    def test_long_filename_keeps_full_path_without_consuming_control_width(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        long_path = self.root / (("a-very-long-media-filename-" * 8) + ".pdf")
        viewer.resize(800, 600)
        viewer.set_file_info(long_path, "PDF")
        self.app.processEvents()
        self.assertEqual(viewer.file_title._full_text, long_path.name)
        self.assertEqual(viewer.file_title.toolTip(), str(long_path))
        self.assertLessEqual(viewer.status.maximumWidth(), 230)
        self.assertLess(viewer.file_title.fontMetrics().horizontalAdvance(viewer.file_title.text()),
                        viewer.file_title.width() + 2)
        self.assertGreater(viewer.more_button.width(), 0)
        self.assertGreater(viewer.close_button.width(), 0)

    def test_pdf_page_render_preserves_document_color_and_password_entry_mode(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        viewer.open_path(self.pdf)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 3))
        image = viewer.document.render(0, QSize(128, 128))
        self.assertFalse(image.isNull())
        # A dark viewer shell must not recolor the PDF's light page surface.
        color = image.pixelColor(image.width() // 2, image.height() // 2)
        self.assertGreater(color.red(), 220)
        self.assertGreater(color.green(), 215)
        self.assertGreater(color.blue(), 205)
        from PySide6.QtWidgets import QLineEdit
        self.assertEqual(viewer.password.echoMode(), QLineEdit.EchoMode.Password)


if __name__ == "__main__":
    unittest.main()
