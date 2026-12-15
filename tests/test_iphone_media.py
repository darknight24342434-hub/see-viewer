"""Independent acceptance tests for iPhone media metadata and pairing."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageCms

from src.bridge_app import iphone_media, thumbnailer


SAMPLES = Path(os.environ.get(
    "SEE_IPHONE_SAMPLE_DIR",
    r"",
))


class LivePhotoPairingTests(unittest.TestCase):
    def test_pairs_matching_ids_after_rename(self):
        details = {
            "renamed-still.heic": {"kind": "still", "content_identifier": "ABCD"},
            "camera-roll-export.mov": {"kind": "video", "content_identifier": "ABCD"},
        }
        self.assertEqual(iphone_media.pair_live_photos(details), {
            "renamed-still.heic": "camera-roll-export.mov",
            "camera-roll-export.mov": "renamed-still.heic",
        })

    def test_same_basename_with_mismatched_ids_is_not_a_pair(self):
        details = {
            "IMG_1.HEIC": {"kind": "still", "content_identifier": "AAAA"},
            "IMG_1.MOV": {"kind": "video", "content_identifier": "BBBB"},
        }
        self.assertEqual(iphone_media.pair_live_photos(details), {})

    def test_duplicate_ids_are_ambiguous_and_not_paired(self):
        details = {
            "a.heic": {"kind": "still", "content_identifier": "same"},
            "b.heic": {"kind": "still", "content_identifier": "same"},
            "c.mov": {"kind": "video", "content_identifier": "same"},
        }
        self.assertEqual(iphone_media.pair_live_photos(details), {})

    def test_both_real_public_live_photo_pairs_have_matching_ids(self):
        paths = (("IMG_1635.HEIC", "IMG_1635.MOV"), ("IMG_3853.HEIC", "IMG_3853.MOV"))
        if not all((SAMPLES / name).is_file() for pair in paths for name in pair):
            self.skipTest("public iPhone Live Photo fixtures are unavailable")
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except ImportError:
            self.skipTest("pillow-heif unavailable")
        details = {str(SAMPLES / name): iphone_media.media_details(SAMPLES / name)
                   for pair in paths for name in pair}
        pairs = iphone_media.pair_live_photos(details)
        for still_name, video_name in paths:
            still, video = str(SAMPLES / still_name), str(SAMPLES / video_name)
            self.assertTrue(details[still].get("content_identifier"), still)
            self.assertEqual(details[still]["content_identifier"], details[video]["content_identifier"])
            self.assertEqual(pairs[still], video)
            self.assertEqual(pairs[video], still)
        self.assertTrue(details[str(SAMPLES / "IMG_1635.HEIC")].get("gain_map"))
        self.assertTrue(details[str(SAMPLES / "IMG_3853.HEIC")].get("gain_map"))


class IPhoneMetadataAcceptanceTests(unittest.TestCase):
    def test_genuine_proraw_is_not_a_generic_dng(self):
        path = SAMPLES / "Apple-iPhone-12-Pro.DNG"
        if not path.is_file():
            self.skipTest("public iPhone ProRAW fixture is unavailable")
        details = iphone_media.media_details(path)
        self.assertTrue(details.get("proraw"), details)
        self.assertIn("iPhone", details.get("camera", ""))
        self.assertEqual(details.get("kind"), "still")

    def test_real_iphone_hdr_video_renders_through_thumbnail_route(self):
        path = SAMPLES / "iPhone-13-Pro-4K60-DolbyVision-HLG.mov"
        if not path.is_file():
            self.skipTest("public iPhone HDR video fixture is unavailable")
        if not thumbnailer._media_tool("ffmpeg") or not thumbnailer._media_tool("ffprobe"):
            self.skipTest("registered FFmpeg tools unavailable")
        details = iphone_media.media_details(path)
        self.assertTrue(details.get("hdr"), details)
        self.assertTrue(details.get("dolby_vision"), details)
        image = thumbnailer.render_video_image(path, 320)
        self.assertFalse(image.isNull())
        self.assertEqual((image.width(), image.height()), (320, 180))

    def test_changed_file_fingerprint_invalidates_still_metadata(self):
        test_root = Path(os.environ.get("SEE_TEST_ROOT", tempfile.gettempdir()))
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=test_root) as temp:
            path = Path(temp) / "metadata.jpg"
            Image.new("RGB", (12, 8), "red").save(path)
            iphone_media._still_details.cache_clear()
            first = iphone_media.media_details(path)
            first_info = iphone_media._still_details.cache_info()
            path.write_bytes(path.read_bytes() + b" ")
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
            second = iphone_media.media_details(path)
            second_info = iphone_media._still_details.cache_info()
            self.assertEqual(first["kind"], "still")
            self.assertEqual(second["kind"], "still")
            self.assertEqual(second_info.misses, first_info.misses + 1)

    def test_cancelled_optional_probe_returns_safely_and_worker_still_decodes(self):
        import threading
        from PySide6.QtWidgets import QApplication

        QApplication.instance() or QApplication([])
        test_root = Path(os.environ.get("SEE_TEST_ROOT", tempfile.gettempdir()))
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=test_root) as temp:
            path = Path(temp) / "normal.jpg"
            Image.new("RGB", (16, 10), (90, 120, 150)).save(path)
            cancelled = threading.Event()
            cancelled.set()
            self.assertEqual(iphone_media.media_details(path, cancel_event=cancelled), {})
            rendered = thumbnailer.render_pillow_image(path, 64)
            self.assertFalse(rendered.isNull())
            self.assertEqual((rendered.width(), rendered.height()), (16, 10))


class P3ConversionAcceptanceTests(unittest.TestCase):
    def test_display_p3_profile_converts_pixels_to_srgb_reference(self):
        profile_path = Path(__file__).parent / "fixtures" / "DisplayP3-v4.icc"
        if not profile_path.is_file():
            self.skipTest("Display P3 ICC reference profile unavailable")
        profile_bytes = profile_path.read_bytes()
        p3 = ImageCms.ImageCmsProfile(__import__("io").BytesIO(profile_bytes))
        srgb = ImageCms.createProfile("sRGB")
        source = Image.new("RGB", (1, 1), (255, 128, 0))
        source.info["icc_profile"] = profile_bytes
        expected = ImageCms.profileToProfile(source, p3, srgb, outputMode="RGB")
        converted = thumbnailer.to_srgb(source)
        self.assertEqual(converted.getpixel((0, 0)), expected.getpixel((0, 0)))
        self.assertNotEqual(converted.getpixel((0, 0)), source.getpixel((0, 0)))


if __name__ == "__main__":
    unittest.main()
