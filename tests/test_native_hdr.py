"""Independent unit checks for the native HDR fail-closed gates."""
import os
import unittest
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from src.bridge_app import native_hdr


class AvailabilityGateTests(unittest.TestCase):
    def test_sdr_display_rejects_hdr_open(self):
        class Screen:
            def name(self):
                return "SDR panel"
        info = {"name": "SDR panel", "hdr_supported": False, "hdr_active": False}
        with patch.object(native_hdr, "display_for_screen", return_value=info):
            actual, reason = native_hdr.hdr_availability(Screen())
        self.assertEqual(actual, info)
        self.assertIn("不支援 HDR", reason)

    def test_unknown_display_state_fails_closed(self):
        class Screen:
            def name(self):
                return "Unknown panel"
        with patch.object(native_hdr, "display_for_screen", return_value=None):
            info, reason = native_hdr.hdr_availability(Screen())
        self.assertIsNone(info)
        self.assertTrue(reason)

    def test_active_hdr_requires_sdr_white_level(self):
        class Screen:
            def name(self):
                return "HDR panel"
        with patch.object(native_hdr, "display_for_screen", return_value={
            "name": "HDR panel", "hdr_supported": True, "hdr_active": True,
            "sdr_white_nits": None,
        }):
            info, reason = native_hdr.hdr_availability(Screen())
        self.assertIsNone(info["sdr_white_nits"])
        self.assertIn("白色亮度", reason)


if __name__ == "__main__":
    unittest.main()

class Real48MPMetadataTests(unittest.TestCase):
    def test_public_iphone14pro_dng_is_identified_as_48mp_proraw(self):
        from pathlib import Path
        from src.bridge_app.iphone_media import media_details
        path = Path(os.environ.get(
            "SEE_PRORAW_48MP_SAMPLE",
            r"",
        ))
        if not path.is_file():
            self.skipTest("independently sourced 48MP ProRAW sample is unavailable")
        details = media_details(path)
        self.assertTrue(details.get("proraw"), details)
        self.assertTrue(details.get("proraw_48mp"), details)
        self.assertGreaterEqual(details.get("raw_megapixels", 0), 47.0)
        self.assertEqual(details.get("kind"), "still")


class NativeHdrStateTests(unittest.TestCase):
    """Mocked state-machine coverage; this is not HDR hardware acceptance."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_view(self):
        view = native_hdr.NativeHdrView()
        self.addCleanup(view.close)
        return view

    def test_render_evidence_rejects_each_missing_native_hdr_capability(self):
        bad_evidence = (
            {"swapchain": "SDR", "float_texture": True, "scrgb_supported": True},
            {"swapchain": "HDRExtendedSrgbLinear", "float_texture": False, "scrgb_supported": True},
            {"swapchain": "HDRExtendedSrgbLinear", "float_texture": True, "scrgb_supported": False},
        )
        for evidence in bad_evidence:
            with self.subTest(evidence=evidence):
                view = self.make_view()
                view._active = True
                failures = []
                view.failed.connect(failures.append)
                view._render_checked(evidence)
                self.assertFalse(view._active)
                self.assertEqual(len(failures), 1)
                self.assertIn("scRGB", failures[0])

    def test_hiding_active_view_stops_timers_player_and_advances_generation(self):
        from unittest.mock import patch
        for action in ("hide", "close"):
            with self.subTest(action=action):
                view = self.make_view()
                view.show()
                self.app.processEvents()
                view._active = True
                view.monitor.start()
                view.timeout.start(60_000)
                generation = view._generation
                with patch.object(type(view.player), "stop", autospec=True) as stop_player:
                    getattr(view, action)()
                    self.app.processEvents()
                    self.assertFalse(view._active)
                    self.assertGreater(view._generation, generation)
                    self.assertFalse(view.monitor.isActive())
                    self.assertFalse(view.timeout.isActive())
                    stop_player.assert_called()

    def test_queued_decode_after_close_or_reopen_cannot_replace_current_photo(self):
        from src.bridge_app.native_hdr import DecodeSignals
        for lifecycle in ("closed", "reopened"):
            with self.subTest(lifecycle=lifecycle):
                view = self.make_view()
                view._active = True
                signals = DecodeSignals()
                old_generation = view._generation
                signals.setProperty("generation", old_generation)
                signals.ready.connect(view._photo_ready, Qt.ConnectionType.QueuedConnection)
                if lifecycle == "closed":
                    view._stop()
                else:
                    view._stop()
                    view._active = True
                    view.path = __import__("pathlib").Path("new-photo.heic")
                stale_image = QImage(2, 2, QImage.Format.Format_RGBA16FPx4_Premultiplied)
                stale_image.fill(0xFFFFFFFF)
                signals.ready.emit(stale_image, {"source": "stale"}, "")
                self.app.processEvents()
                self.assertTrue(view.provider.image.isNull())
                self.assertNotEqual(view.details, {"source": "stale"})
