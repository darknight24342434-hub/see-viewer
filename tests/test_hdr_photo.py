"""Tests for strict Apple legacy HEIF gain-map reconstruction."""
import os
import struct
import unittest
from types import SimpleNamespace
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PIL import Image
from PySide6.QtGui import QColorSpace, QImage

from src.bridge_app import hdr_photo


SAMPLES = Path(os.environ.get(
    "SEE_IPHONE_SAMPLE_DIR",
    r"",
))


def maker_note(maker33=(1, 1), maker48=(1, 4), *, type33=10, type48=10,
               denominator33=None, denominator48=None):
    """Build the Apple 14-byte header plus two signed-rational IFD entries."""
    raw = bytearray(64)
    raw[:14] = hdr_photo.APPLE_MAKER_NOTE
    struct.pack_into(">H", raw, 14, 2)
    values_start = 16 + 2 * 12 + 4
    for index, (tag, pair, kind, denominator_override) in enumerate((
        (0x21, maker33, type33, denominator33),
        (0x30, maker48, type48, denominator48),
    )):
        entry = 16 + index * 12
        struct.pack_into(">HHII", raw, entry, tag, kind, 1, values_start + index * 8)
        numerator, denominator = pair
        if denominator_override is not None:
            denominator = denominator_override
        struct.pack_into(">ii", raw, values_start + index * 8, numerator, denominator)
    return bytes(raw)


def qimage_float_pixels(image: QImage) -> np.ndarray:
    bits = image.constBits()
    return np.frombuffer(bits, dtype=np.float16).reshape(image.height(), image.bytesPerLine() // 8, 4)


class AppleMetadataTests(unittest.TestCase):
    def test_parses_signed_rational_apple_fields(self):
        self.assertEqual(hdr_photo._maker_note_values(maker_note((101, 100), (1, 2))), (1.01, 0.5))

    def test_rejects_wrong_header_missing_fields_and_wrong_types(self):
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._maker_note_values(b"not an Apple MakerNote")
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._maker_note_values(maker_note(type48=11))

    def test_rejects_bad_rational_denominator_and_out_of_range_values(self):
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._maker_note_values(maker_note(denominator48=0))
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._maker_note_values(maker_note((1, 1), (9, 1)))
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._maker_note_values(hdr_photo.APPLE_MAKER_NOTE + b"\x00")

    def test_uses_apple_piecewise_headroom_formula(self):
        self.assertAlmostEqual(hdr_photo._headroom(0.9, 0.01), 2 ** 1.6)
        self.assertAlmostEqual(hdr_photo._headroom(0.9, 0.5), 2 ** 1.5505)
        self.assertAlmostEqual(hdr_photo._headroom(1.0, 0.01), 2 ** 2.3)
        self.assertAlmostEqual(hdr_photo._headroom(1.0, 0.5), 2 ** 2.1515)

    def test_output_size_caps_edge_and_pixel_count(self):
        width, height = hdr_photo._output_size(4284, 5712, 4096)
        self.assertLessEqual(max(width, height), 4096)
        self.assertLessEqual(width * height, hdr_photo.MAX_OUTPUT_PIXELS)
        with self.assertRaises(ValueError):
            hdr_photo._output_size(100, 100, 0)

    def test_requires_supported_version_and_matching_headroom_metadata(self):
        def fake_aux(version="131072", headroom="4.5"):
            xmp = (f'<x:xmpmeta xmlns:x="adobe:ns:meta/" '
                   f'xmlns:g="http://ns.apple.com/HDRGainMap/1.0/">'
                   f'<g:HDRGainMapVersion>{version}</g:HDRGainMapVersion>'
                   f'<g:HDRGainMapHeadroom>{headroom}</g:HDRGainMapHeadroom>'
                   f'</x:xmpmeta>').encode()
            return SimpleNamespace(_c_image=SimpleNamespace(metadata=[{
                "type": "mime", "content_type": "application/rdf+xml", "data": xmp,
            }]))
        self.assertEqual(hdr_photo._gainmap_metadata(fake_aux()), (131072, 4.5))
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._gainmap_metadata(fake_aux(version="65536"))

    def test_same_orientation_transform_is_applied_to_base_and_gain_map(self):
        source = np.arange(6, dtype=np.uint8).reshape(2, 3)
        for orientation in range(2, 9):
            with self.subTest(orientation=orientation):
                base = Image.fromarray(source, mode="L")
                gain = Image.fromarray(source, mode="L")
                np.testing.assert_array_equal(
                    np.asarray(hdr_photo._orientation(base, orientation)),
                    np.asarray(hdr_photo._orientation(gain, orientation)),
                )

    def test_premultiplies_rgb_but_leaves_alpha_unscaled(self):
        rgb = np.array([[[2.0, 1.0, 0.5], [3.0, 2.0, 1.0]]], dtype=np.float32)
        alpha = np.array([[0.5, 0.25]], dtype=np.float32)
        pixels = hdr_photo._premultiplied_half_float(rgb, alpha, white_scale=1.5)
        np.testing.assert_allclose(pixels[0, 0], [1.5, 0.75, 0.375, 0.5], atol=0.001)
        np.testing.assert_allclose(pixels[0, 1], [1.125, 0.75, 0.375, 0.25], atol=0.001)

    def test_rejects_short_auxiliary_pixel_buffer(self):
        xmp = (b'<x:xmpmeta xmlns:x="adobe:ns:meta/" '
               b'xmlns:g="http://ns.apple.com/HDRGainMap/1.0/">'
               b'<g:HDRGainMapVersion>131072</g:HDRGainMapVersion>'
               b'<g:HDRGainMapHeadroom>4.5</g:HDRGainMapHeadroom></x:xmpmeta>')
        auxiliary = SimpleNamespace(
            size=(2, 2), mode="L", data=b"\x01", stride=2,
            _c_image=SimpleNamespace(metadata=[{
                "type": "mime", "content_type": "application/rdf+xml", "data": xmp,
            }]),
        )
        heif = SimpleNamespace(get_aux_image=lambda item_id: auxiliary)
        with self.assertRaises(hdr_photo.UnsupportedHDRPhotoError):
            hdr_photo._gainmap_image(
                heif, {"aux": {hdr_photo.APPLE_AUX_GAIN_MAP: [7]}}, 4.5,
            )


class RealAppleHDRTests(unittest.TestCase):
    def test_real_apple_heic_gain_maps_decode_to_extended_linear_srgb(self):
        try:
            import pillow_heif  # noqa: F401
        except ImportError:
            self.skipTest("pillow-heif unavailable")
        paths = [SAMPLES / "IMG_1635.HEIC", SAMPLES / "IMG_3853.HEIC"]
        if not all(path.is_file() for path in paths):
            self.skipTest("public iPhone HDR fixture files are unavailable")
        for path in paths:
            with self.subTest(path=path.name):
                image, details = hdr_photo.decode_hdr_photo(path, max_edge=512)
                self.assertFalse(image.isNull())
                self.assertEqual(image.format(), QImage.Format.Format_RGBA16FPx4_Premultiplied)
                self.assertEqual(image.colorSpace().transferFunction(), QColorSpace.TransferFunction.Linear)
                self.assertEqual(image.colorSpace().primaries(), QColorSpace.Primaries.SRgb)
                self.assertEqual(details["format"], "linear-sRGB")
                self.assertEqual(details["source_profile"], "display-p3")
                self.assertEqual(details["orientation"], 1)
                self.assertLessEqual(max(image.width(), image.height()), 512)
                values = qimage_float_pixels(image)[:, :image.width()]
                self.assertTrue(np.isfinite(values).all())
                self.assertGreater(float(values[..., :3].max()), 1.0)
                self.assertGreaterEqual(details["headroom"], 1.0)
                self.assertGreater(details["max_rgb"], 1.0)

    def test_white_scale_changes_rgb_and_preserves_alpha(self):
        path = SAMPLES / "IMG_1635.HEIC"
        if not path.is_file():
            self.skipTest("public iPhone HDR fixture file is unavailable")
        image_one, _ = hdr_photo.decode_hdr_photo(path, max_edge=64, white_scale=1.0)
        image_two, details = hdr_photo.decode_hdr_photo(path, max_edge=64, white_scale=1.5)
        one, two = qimage_float_pixels(image_one), qimage_float_pixels(image_two)
        np.testing.assert_allclose(two[..., :3], one[..., :3] * 1.5, rtol=0.002, atol=0.002)
        np.testing.assert_array_equal(two[..., 3], one[..., 3])
        self.assertEqual(details["white_scale"], 1.5)

    def test_rejects_invalid_white_scale(self):
        with self.assertRaises(ValueError):
            hdr_photo.decode_hdr_photo(SAMPLES / "IMG_1635.HEIC", white_scale=float("nan"))


if __name__ == "__main__":
    unittest.main()
