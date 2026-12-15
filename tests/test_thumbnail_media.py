import concurrent.futures
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PIL import Image
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from src.bridge_app import thumbnailer
from src.bridge_app.formats import classify


class ThumbnailMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        root = Path(os.environ.get("SEE_TEST_ROOT", tempfile.gettempdir()))
        root.mkdir(parents=True, exist_ok=True)
        cls.fixture = tempfile.TemporaryDirectory(dir=root)
        cls.folder = Path(cls.fixture.name)

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def test_worker_image_is_owned_and_cached_without_pixmap(self):
        path = self.folder / "photo.png"
        Image.new("RGB", (151, 101), (13, 151, 240)).save(path)
        cache = self.folder / "cache"
        cache.mkdir(exist_ok=True)
        with patch.object(thumbnailer, "CACHE_DIR", cache), patch.object(thumbnailer, "ensure_state_dirs"):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                image = pool.submit(thumbnailer.make_thumbnail_image, path, 64).result(timeout=10)
            self.assertIsInstance(image, QImage)
            self.assertFalse(image.isNull())
            self.assertEqual((image.width(), image.height()), (64, 43))
            self.assertEqual(image.pixelColor(10, 10).getRgb()[:3], (13, 151, 240))
            self.assertEqual(len(list(cache.glob("*.png"))), 1)
            self.assertFalse(thumbnailer.make_thumbnail_image(path, 64).isNull())

    def test_cancel_and_unknown_return_null_image(self):
        path = self.folder / "mystery.xyz_unknown"
        path.write_bytes(b"not an image")
        self.assertEqual(classify(path).group, "other")
        self.assertTrue(thumbnailer.make_thumbnail_image(path, 64).isNull())
        cancelled = threading.Event()
        cancelled.set()
        self.assertTrue(thumbnailer.make_thumbnail_image(path, 64, cancel_event=cancelled).isNull())

    def test_cancel_during_decode_does_not_publish_cache(self):
        path = self.folder / "slow.png"
        Image.new("RGB", (32, 32), "red").save(path)
        cache = self.folder / "cancel_cache"
        cache.mkdir(exist_ok=True)
        started = threading.Event()
        release = threading.Event()
        cancelled = threading.Event()

        def delayed(*_args, **_kwargs):
            started.set()
            self.assertTrue(release.wait(5))
            return thumbnailer.pil_to_image(Image.new("RGB", (32, 32), "red"))

        with patch.object(thumbnailer, "CACHE_DIR", cache), patch.object(thumbnailer, "ensure_state_dirs"), \
                patch.object(thumbnailer, "render_asset_image", side_effect=delayed):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(thumbnailer.make_thumbnail_image, path, 64, cancel_event=cancelled)
                self.assertTrue(started.wait(5))
                cancelled.set()
                release.set()
                self.assertTrue(future.result(timeout=5).isNull())
        self.assertEqual(list(cache.iterdir()), [])

    def test_real_pdf_first_page_thumbnail(self):
        import fitz

        path = self.folder / "page.pdf"
        doc = fitz.open()
        page = doc.new_page(width=200, height=100)
        page.draw_rect(fitz.Rect(0, 0, 200, 100), fill=(1, 0, 0))
        doc.save(str(path))
        doc.close()
        image = thumbnailer.make_thumbnail_image(path, 80)
        self.assertEqual((image.width(), image.height()), (80, 40))
        self.assertGreater(image.pixelColor(40, 20).red(), 180)

    def test_two_pdf_files_decode_concurrently_in_isolated_processes(self):
        import fitz

        paths = []
        for name, rgb in (("red.pdf", (1, 0, 0)), ("blue.pdf", (0, 0, 1))):
            path = self.folder / name
            doc = fitz.open()
            page = doc.new_page(width=201, height=101)
            page.draw_rect(fitz.Rect(0, 0, 201, 101), fill=rgb)
            doc.save(str(path))
            doc.close()
            paths.append(path)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            images = list(pool.map(lambda path: thumbnailer.make_preview_image(path, 80), paths))
        self.assertTrue(all(not image.isNull() for image in images))
        self.assertTrue(all(max(image.width(), image.height()) <= 80 for image in images))
        self.assertGreater(images[0].pixelColor(30, 20).red(), 180)
        self.assertGreater(images[1].pixelColor(30, 20).blue(), 180)
        cancelled = threading.Event()
        cancelled.set()
        self.assertTrue(thumbnailer.make_preview_image(paths[0], 80, cancel_event=cancelled).isNull())

    def test_media_subprocess_timeout_and_cancel_terminate_child(self):
        command = [sys.executable, "-c", "import time; time.sleep(10)"]
        self.assertIsNone(thumbnailer._run_media_tool(command, timeout=0.2))
        cancelled = threading.Event()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(thumbnailer._run_media_tool, command, timeout=5, cancel_event=cancelled)
            cancelled.set()
            self.assertIsNone(future.result(timeout=2))

    def test_real_svg_renders_in_worker(self):
        path = self.folder / "shape.svg"
        path.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="120" height="60">'
                        '<rect width="120" height="60" fill="#0080ff"/></svg>', encoding="utf-8")
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            image = pool.submit(thumbnailer.make_thumbnail_image, path, 80).result(timeout=10)
        self.assertEqual((image.width(), image.height()), (80, 40))
        self.assertGreater(image.pixelColor(40, 20).blue(), 180)

    def test_real_video_frame_from_registered_ffmpeg(self):
        ffmpeg = thumbnailer._media_tool("ffmpeg")
        if not ffmpeg:
            self.skipTest("registered ffmpeg unavailable")
        path = self.folder / "red.mp4"
        command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi",
                   "-i", "color=c=red:s=160x90:d=1", "-c:v", "mpeg4", "-y", str(path)]
        subprocess.run(command, check=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            image = pool.submit(thumbnailer.make_thumbnail_image, path, 80).result(timeout=25)
        self.assertFalse(image.isNull())
        self.assertEqual((image.width(), image.height()), (80, 45))
        color = image.pixelColor(40, 20)
        self.assertGreater(color.red(), 170)
        self.assertLess(color.green(), 100)

    def test_real_heic_and_avif_when_encoders_available(self):
        source = Image.new("RGB", (129, 97), (22, 180, 40))
        decoded = 0
        for suffix, encoder in ((".heic", "HEIF"), (".avif", "AVIF")):
            with self.subTest(suffix=suffix):
                path = self.folder / ("encoded" + suffix)
                try:
                    source.save(path, format=encoder)
                except (OSError, ValueError, KeyError):
                    continue  # Optional encoder unavailable; classification still applies.
                image = thumbnailer.make_thumbnail_image(path, 64)
                self.assertFalse(image.isNull(), f"failed to decode real {suffix} fixture")
                self.assertEqual((image.width(), image.height()), (64, 48))
                decoded += 1
        if decoded == 0:
            self.skipTest("optional HEIC and AVIF fixture encoders unavailable")

    def test_real_raw_fixture_if_supplied(self):
        name = os.environ.get("SEE_RAW_TEST_FILE", "")
        if not name or not Path(name).is_file():
            self.skipTest("set SEE_RAW_TEST_FILE to a real RAW fixture")
        path = Path(name)
        image = thumbnailer.make_thumbnail_image(path, 96)
        self.assertFalse(image.isNull())
        self.assertLessEqual(max(image.width(), image.height()), 96)


if __name__ == "__main__":
    unittest.main()
