from pathlib import Path
import unittest

from src.bridge_app.formats import classify, is_supported_asset


class FormatTests(unittest.TestCase):
    def test_classify_core_formats(self) -> None:
        self.assertEqual(classify(Path("a.jpg")).group, "image")
        self.assertEqual(classify(Path("a.nef")).group, "raw")
        self.assertEqual(classify(Path("a.psd")).group, "psd")
        self.assertEqual(classify(Path("a.pdf")).group, "pdf")
        self.assertEqual(classify(Path("a.mp4")).group, "video")
        self.assertEqual(classify(Path("a.svg")).group, "svg")
        self.assertEqual(classify(Path("a.docx")).group, "document")

    def test_unknown_is_other(self) -> None:
        self.assertEqual(classify(Path("a.unknown_ext")).group, "other")

    def test_additional_image_formats_are_not_hidden_as_other(self) -> None:
        for extension in (".heic", ".avif", ".jxl", ".jp2", ".qoi", ".tga", ".dds", ".ppm", ".exr", ".hdr", ".jxr"):
            with self.subTest(extension=extension):
                self.assertEqual(classify(Path("sample" + extension)).group, "image")


if __name__ == "__main__":
    unittest.main()
