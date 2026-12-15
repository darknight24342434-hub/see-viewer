"""Pure-data tests for iPhone media metadata parsing and SDR filter selection."""

from __future__ import annotations

import math
import struct
import unittest
from pathlib import Path

from src.bridge_app.iphone_metadata import (
    apple_content_identifier,
    hdr_sdr_filter,
    video_summary,
)


def _maker_note(identifier: str, endian: str = "<") -> bytes:
    """Build the minimal Apple MakerNote layout consumed by the parser."""
    encoded = identifier.encode("ascii") + b"\x00"
    header = b"Apple iOS\x00\x00\x01" + (b"II" if endian == "<" else b"MM")
    entry = struct.pack(f"{endian}HHII", 0x0011, 2, len(encoded), 28)
    return header + struct.pack(f"{endian}H", 1) + entry + encoded


class AppleContentIdentifierTests(unittest.TestCase):
    def test_parses_uuid_in_both_tiff_byte_orders(self) -> None:
        expected = "CEEE58DF-95FE-4D41-8B9A-F0AF1103A2DC"
        for endian in ("<", ">"):
            with self.subTest(endian=endian):
                self.assertEqual(apple_content_identifier(_maker_note(expected, endian)), expected)

    def test_accepts_bytes_like_and_normalizes_uuid(self) -> None:
        note = _maker_note("ceee58df-95fe-4d41-8b9a-f0af1103a2dc")
        self.assertEqual(apple_content_identifier(memoryview(note)), "CEEE58DF-95FE-4D41-8B9A-F0AF1103A2DC")

    def test_rejects_bad_signature_endian_count_and_truncation(self) -> None:
        note = _maker_note("CEEE58DF-95FE-4D41-8B9A-F0AF1103A2DC")
        self.assertIsNone(apple_content_identifier(b""))
        self.assertIsNone(apple_content_identifier(b"not an Apple note" + note))
        self.assertIsNone(apple_content_identifier(note[:12] + b"XX" + note[14:]))
        self.assertIsNone(apple_content_identifier(note[:14] + b"\x01\x04" + note[16:]))
        self.assertIsNone(apple_content_identifier(note[:-2]))

    def test_rejects_huge_count_and_out_of_bounds_value(self) -> None:
        header = b"Apple iOS\x00\x00\x01II"
        huge_count = header + struct.pack("<H", 1025)
        self.assertIsNone(apple_content_identifier(huge_count))
        bad_entry = struct.pack("<HHII", 0x0011, 2, 37, 0xFFFFFFF0)
        bad_offset = header + struct.pack("<H", 1) + bad_entry
        self.assertIsNone(apple_content_identifier(bad_offset))

    def test_rejects_non_ascii_uuid_and_wrong_field_type(self) -> None:
        header = b"Apple iOS\x00\x00\x01II"
        entry = struct.pack("<HHII", 0x0011, 2, 4, 0xFFFFFFFF)
        inline_non_uuid = header + struct.pack("<H", 1) + entry
        self.assertIsNone(apple_content_identifier(inline_non_uuid))
        wrong_type = header + struct.pack("<H", 1) + struct.pack("<HHII", 0x0011, 7, 8, 28) + b"12345678"
        self.assertIsNone(apple_content_identifier(wrong_type))

    @unittest.skipUnless(
        Path(r"\IMG_1635.HEIC").is_file(),
        "optional iPhone sample fixture is unavailable",
    )
    def test_reads_identifier_from_actual_iphone_makernote(self) -> None:
        from PIL import Image
        from PIL.ExifTags import IFD
        import pillow_heif

        pillow_heif.register_heif_opener()
        path = Path(r"\IMG_1635.HEIC")
        with Image.open(path) as image:
            maker_note = image.getexif().get_ifd(IFD.Exif).get(37500, b"")
        self.assertEqual(apple_content_identifier(maker_note), "CEEE58DF-95FE-4D41-8B9A-F0AF1103A2DC")


class VideoSummaryTests(unittest.TestCase):
    def test_reads_realistic_live_photo_metadata_shape(self) -> None:
        summary = video_summary({
            "streams": [
                {"codec_type": "audio", "duration": "2.1"},
                {
                    "codec_type": "video",
                    "color_transfer": "arib-std-b67",
                    "duration": "1.9",
                    "side_data_list": [{"side_data_type": "DOVI configuration record"}],
                    "tags": {"content.identifier": "ceee58df-95fe-4d41-8b9a-f0af1103a2dc"},
                },
            ],
            "format": {"duration": "2.0", "tags": {"com.apple.quicktime.content.identifier": "invalid"}},
        })
        self.assertEqual(summary["content_identifier"], "CEEE58DF-95FE-4D41-8B9A-F0AF1103A2DC")
        self.assertEqual(summary["transfer"], "arib-std-b67")
        self.assertTrue(summary["hdr"])
        self.assertTrue(summary["dolby_vision"])
        self.assertEqual(summary["duration"], 2.0)

    def test_invalid_durations_fall_through_then_default_to_zero(self) -> None:
        for bad in ("nan", "inf", "-1", "not a number", None, []):
            with self.subTest(value=bad):
                result = video_summary({"format": {"duration": bad}, "streams": [{"codec_type": "video", "duration": bad}]})
                self.assertEqual(result["duration"], 0.0)
                self.assertTrue(math.isfinite(result["duration"]))
        result = video_summary({"format": {"duration": "NaN"}, "streams": [{"codec_type": "video", "duration": "1.25"}]})
        self.assertEqual(result["duration"], 1.25)

    def test_empty_or_wrong_probe_types_return_safe_defaults(self) -> None:
        expected = {"content_identifier": None, "hdr": False, "transfer": "", "dolby_vision": False, "duration": 0.0}
        for probe in (None, [], {}, {"streams": "invalid", "format": []}):
            with self.subTest(probe=probe):
                self.assertEqual(video_summary(probe), expected)

    def test_hdr_transfer_and_dolby_detection(self) -> None:
        self.assertFalse(video_summary({"streams": [{"codec_type": "video", "color_transfer": "bt709"}]})["hdr"])
        self.assertTrue(video_summary({"streams": [{"codec_type": "video", "color_transfer": "smpte2084"}]})["hdr"])
        self.assertTrue(video_summary({"streams": [{"codec_type": "video", "side_data_list": [{"side_data_type": "DOVI configuration record"}]}]})["hdr"])


class HdrSdrFilterTests(unittest.TestCase):
    def test_hlg_and_pq_filtergraphs_include_linear_tonemap_and_sdr_output(self) -> None:
        for transfer in ("arib-std-b67", "smpte2084"):
            with self.subTest(transfer=transfer):
                graph = hdr_sdr_filter(transfer, 1280)
                self.assertIn(f"tin={transfer}", graph)
                self.assertIn("format=gbrpf32le", graph)
                self.assertIn("tonemap=tonemap=hable", graph)
                self.assertIn("t=bt709", graph)
                self.assertIn("format=rgb24", graph)

    def test_sdr_passthrough_and_size_validation(self) -> None:
        self.assertEqual(hdr_sdr_filter("bt709", None), "null")
        self.assertIn("scale=", hdr_sdr_filter("bt709", 720))
        for size in (0, -1, 16385, True, 720.5, "720"):
            with self.subTest(size=size), self.assertRaises(ValueError):
                hdr_sdr_filter("arib-std-b67", size)


if __name__ == "__main__":
    unittest.main()
