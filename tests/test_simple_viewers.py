"""Real QtPdf and QtMultimedia checks for the simple preview dialogs."""
from __future__ import annotations

import os
import hashlib
import shutil
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import QCoreApplication, QPoint, Qt, QUrl
from PySide6.QtCore import QSize
from PySide6.QtMultimedia import QMediaPlayer, QVideoSink
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from src.bridge_app import simple_viewers


class SimpleViewerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.temp_root = Path(os.environ.get("SEE_TEST_TEMP_ROOT", tempfile.gettempdir())) / "see-viewer-tests"
        cls.temp_root.mkdir(parents=True, exist_ok=True)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise unittest.SkipTest("ffmpeg is required for generated video fixtures")
        cls.ffmpeg = Path(ffmpeg)
        cls.session = Path(tempfile.mkdtemp(prefix="qt-preview-", dir=cls.temp_root))
        cls.video_h264 = cls.session / "h264 sample.mp4"
        cls.video_hevc = cls.session / "hevc sample.mov"
        cls._make_video(cls.video_h264, "libx264", "yuv420p")
        cls._make_video(cls.video_hevc, "libx265", "yuv420p")
        cls.pdf3 = cls.session / "three pages.pdf"
        cls.pdf14 = cls.session / "fourteen pages.pdf"
        cls.encrypted = cls.session / "encrypted.pdf"
        cls.corrupt = cls.session / "corrupt.pdf"
        cls._make_pdf(cls.pdf3, 3)
        cls._make_pdf(cls.pdf14, 14)
        cls.pdf_samples = ((cls.pdf3, 3), (cls.pdf14, 14))
        cls.pdf_sample_hashes = {path: cls._sha256(path) for path, _ in cls.pdf_samples}
        doc = fitz.open()
        doc.new_page()
        doc.save(cls.encrypted, encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="secret")
        doc.close()
        cls.corrupt.write_bytes(b"not a PDF\x00broken")

    @classmethod
    def _make_pdf(cls, path: Path, count: int):
        doc = fitz.open()
        for index in range(count):
            page = doc.new_page(width=300 + index, height=400)
            page.insert_text((40, 60), f"SEE page {index + 1}")
        doc.save(path)
        doc.close()

    @classmethod
    def _make_video(cls, path: Path, codec: str, pix_fmt: str):
        command = [str(cls.ffmpeg), "-hide_banner", "-loglevel", "error", "-y",
                   "-f", "lavfi", "-i", "testsrc=size=320x180:rate=15",
                   "-t", "10", "-an", "-c:v", codec, "-pix_fmt", pix_fmt,
                   "-movflags", "+faststart", str(path)]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise unittest.SkipTest(f"Could not encode {codec}: {result.stderr[-500:]}")

    def wait_until(self, predicate, timeout=12):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return True
            self.app.processEvents()
            time.sleep(0.04)
        return bool(predicate())

    def test_qtpdf_page_navigation_zoom_error_password_and_release(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        viewer.open_path(self.pdf3)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 3))
        self.assertEqual(viewer.page_count.text(), "/ 3")
        viewer.go_page(3)
        self.assertTrue(self.wait_until(lambda: viewer.page.value() == 3))
        viewer.go_page(99)
        self.assertTrue(self.wait_until(lambda: viewer.page.value() == 3))
        original_zoom = viewer.view.zoomFactor()
        viewer.zoom_by(1.25)
        self.assertGreater(viewer.view.zoomFactor(), original_zoom)

        viewer.open_path(self.pdf14)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 14))
        viewer.go_page(14)
        self.assertTrue(self.wait_until(lambda: viewer.page.value() == 14))

        viewer.open_path(self.corrupt)
        self.assertTrue(self.wait_until(lambda: viewer.status.text().startswith("無法顯示")))
        self.assertEqual(viewer.document.pageCount(), 0)

        viewer.open_path(self.encrypted)
        self.assertTrue(self.wait_until(lambda: viewer.password.isVisible()))
        self.assertIn("已加密", viewer.status.text())
        viewer.password.setText("secret")
        viewer.unlock()
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 1))
        viewer.hide()
        self.app.processEvents()
        self.assertEqual(viewer.document.pageCount(), 0)
        self.assertEqual(viewer.document.password(), "")

    def test_pdf_zoom_keeps_page_and_old_deferred_restore_cannot_touch_new_document(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        viewer.open_path(self.pdf14)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 14))
        viewer.go_page(2)
        self.assertTrue(self.wait_until(lambda: viewer.view.pageNavigator().currentPage() == 1))
        viewer.zoom_by(1.25)
        self.assertTrue(self.wait_until(lambda: viewer.view.pageNavigator().currentPage() == 1))
        self.assertEqual(viewer.page.value(), 2)

        # Schedule an old-document restoration, reopen immediately, and move
        # within the new document before the queued timer can run.
        viewer.go_page(5)
        self.assertTrue(self.wait_until(lambda: viewer.view.pageNavigator().currentPage() == 4))
        viewer.zoom_by(1.25)
        viewer.open_path(self.pdf3)
        self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == 3))
        viewer.go_page(3)
        self.assertTrue(self.wait_until(lambda: viewer.view.pageNavigator().currentPage() == 2))
        self.app.processEvents()
        self.assertEqual(viewer.view.pageNavigator().currentPage(), 2)
        self.assertEqual(viewer.page.value(), 3)

    def test_readall_sample_pdfs_load_page_count_and_render_without_source_changes(self):
        viewer = simple_viewers.PdfViewer()
        self.addCleanup(viewer.close)
        for path, expected_pages in self.pdf_samples:
            with self.subTest(sample=path.name):
                viewer.open_path(path)
                self.assertTrue(self.wait_until(lambda: viewer.document.pageCount() == expected_pages),
                                f"Expected {expected_pages} pages in {path}")
                self.assertEqual(viewer.page_count.text(), f"/ {expected_pages}")
                image = viewer.document.render(0, QSize(256, 256))
                self.assertFalse(image.isNull(), f"QtPdf returned a null first-page image for {path}")
                self.assertGreater(image.width(), 0)
                self.assertGreater(image.height(), 0)
        self.assertEqual({path: self._sha256(path) for path, _ in self.pdf_samples}, self.pdf_sample_hashes)

    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def test_qmediaplayer_real_frames_position_seek_pause_close_for_h264_and_hevc(self):
        for video_path in (self.video_h264, self.video_hevc):
            with self.subTest(codec=video_path.suffix):
                viewer = simple_viewers.VideoViewer()
                sink = QVideoSink(viewer)
                frames = []
                sink.videoFrameChanged.connect(lambda frame, output=frames: output.append(frame))
                viewer.player.setVideoSink(sink)
                viewer.audio.setVolume(0)
                viewer.volume.setValue(0)
                viewer.open_path(video_path)
                self.assertTrue(self.wait_until(lambda: viewer.player.duration() >= 2800),
                                f"No duration for {video_path.name}; status={viewer.status.text()}")
                self.assertTrue(self.wait_until(lambda: any(frame.isValid() for frame in frames)),
                                f"No decoded QVideoFrame for {video_path.name}; status={viewer.status.text()}")
                viewer.player.setPosition(500)
                viewer.player.play()
                self.assertTrue(self.wait_until(
                    lambda: viewer.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                    and viewer.player.position() > 150
                ))
                before_pause = viewer.player.position()
                viewer.toggle_play()
                self.assertTrue(self.wait_until(lambda: viewer.player.playbackState() == QMediaPlayer.PlaybackState.PausedState))
                paused_at = viewer.player.position()
                QCoreApplication.processEvents()
                time.sleep(0.2)
                self.app.processEvents()
                self.assertLessEqual(abs(viewer.player.position() - paused_at), 150)
                self.assertGreaterEqual(paused_at, before_pause - 150)
                viewer.player.setPosition(1800)
                self.assertTrue(self.wait_until(lambda: abs(viewer.player.position() - 1800) < 250))

                # Player progress must update the slider without emitting a
                # reverse seek; user keyboard and groove actions must seek.
                slider_changes = []
                viewer.seek.valueChanged.connect(slider_changes.append)
                viewer.player.setPosition(int(viewer.player.duration() * 0.4))
                self.assertTrue(self.wait_until(lambda: abs(viewer.seek.value() - 4000) < 100))
                self.assertEqual(slider_changes, [], "player progress fed back through seek.valueChanged")
                viewer.seek.setSingleStep(1000)
                viewer.seek.setFocus()
                previous_position = viewer.player.position()
                QTest.keyClick(viewer.seek, Qt.Key.Key_Right)
                self.assertTrue(self.wait_until(lambda: viewer.seek.value() >= 4900))
                self.assertTrue(self.wait_until(lambda: abs(viewer.player.position() - viewer.seek.value()*viewer.player.duration()/10000) < 250))
                self.assertGreater(viewer.player.position(), previous_position)

                viewer.seek.setFocus()
                track_click = QPoint(int(viewer.seek.width() * 0.82), viewer.seek.height() // 2)
                QTest.mouseClick(viewer.seek, Qt.MouseButton.LeftButton, pos=track_click)
                self.assertTrue(self.wait_until(lambda: viewer.seek.value() > 6500))
                self.assertTrue(self.wait_until(lambda: abs(viewer.player.position() - viewer.seek.value()*viewer.player.duration()/10000) < 250))
                viewer.close()
                self.app.processEvents()
                self.assertEqual(viewer.player.playbackState(), QMediaPlayer.PlaybackState.StoppedState)
                self.assertTrue(viewer.player.source().isEmpty())
                viewer.deleteLater()
                self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
