import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PIL import Image
from PySide6.QtWidgets import QApplication
from src.bridge_app import thumbnailer


class OriginalPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        root = Path(os.environ.get("SEE_TEST_ROOT", Path(tempfile.gettempdir()) / "see-viewer-tests"))
        root.mkdir(parents=True, exist_ok=True)
        cls.fixture = tempfile.TemporaryDirectory(dir=root)
        cls.folder = Path(cls.fixture.name)

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def test_large_image_preserves_pixels_while_fit_is_bounded(self):
        path = self.folder / "large.png"
        image = Image.new("RGB", (8000, 80), "navy")
        image.putpixel((7999, 79), (255, 0, 0))
        image.save(path)
        before = path.read_bytes()
        preview = thumbnailer.make_preview(path, 6000)
        original = thumbnailer.make_original_preview(path)
        self.assertEqual(preview.width(), 6000)
        self.assertEqual((original.width(), original.height()), (8000, 80))
        self.assertEqual(original.toImage().pixelColor(7999, 79).getRgb()[:3], (255, 0, 0))
        self.assertEqual(path.read_bytes(), before)

    def test_exif_rotation_preserves_oriented_dimensions(self):
        path = self.folder / "rotated.jpg"
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (120, 70), "green").save(path, exif=exif)
        pix = thumbnailer.make_original_preview(path)
        self.assertEqual((pix.width(), pix.height()), (70, 120))

    def test_corrupt_and_vector_inputs_do_not_become_fake_originals(self):
        path = self.folder / "broken.png"
        path.write_bytes(b"not an image")
        self.assertTrue(thumbnailer.make_original_preview(path).isNull())
        self.assertTrue(thumbnailer.make_original_preview(self.folder / "a.svg").isNull())
        self.assertTrue(thumbnailer.make_original_preview(self.folder / "a.pdf").isNull())

    def test_raw_native_failure_does_not_substitute_embedded_thumbnail(self):
        raw = MagicMock()
        raw.postprocess.side_effect = RuntimeError("unsupported raw")
        module = MagicMock()
        module.imread.return_value.__enter__.return_value = raw
        with patch.dict("sys.modules", {"rawpy": module}):
            pix = thumbnailer.make_original_preview(self.folder / "photo.dng")
        self.assertTrue(pix.isNull())
        raw.extract_thumb.assert_not_called()
        self.assertFalse(raw.postprocess.call_args.kwargs["half_size"])


if __name__ == "__main__":
    unittest.main()
