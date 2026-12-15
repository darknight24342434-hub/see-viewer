"""Pointer-anchored zoom and drag contracts; Qt events, isolated fixtures."""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QNativeGestureEvent, QPointingDevice, QWheelEvent
from PySide6.QtCore import QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QGraphicsView

import test_wheel_navigation as navigation


class MouseZoomTests(unittest.TestCase):
    setUpClass = classmethod(navigation.WheelNavigationTests.setUpClass.__func__)
    setUp = navigation.WheelNavigationTests.setUp
    close_window = navigation.WheelNavigationTests.close_window
    wait_lightbox = navigation.WheelNavigationTests.wait_lightbox

    def wheel(self, delta=120, control=True, point=None, pixels=0, x=0):
        point = point or QPoint(283, 221)
        event = QWheelEvent(QPointF(point), QPointF(self.box.view.viewport().mapToGlobal(point)), QPoint(0, pixels), QPoint(x, delta), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier if control else Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.box.view.viewport(), event)
        self.assertTrue(event.isAccepted())

    def source_point(self, point):
        p = self.box.view.mapToScene(point)
        rect = self.box.pix_item.boundingRect()
        return QPointF(p.x() / rect.width(), p.y() / rect.height())

    def assert_anchor(self, before, point):
        after = self.source_point(point)
        rect = self.box.pix_item.boundingRect()
        self.assertLessEqual(abs(after.x() - before.x()) * rect.width(), 1.0)
        self.assertLessEqual(abs(after.y() - before.y()) * rect.height(), 1.0)

    def drag(self):
        viewport = self.box.view.viewport()
        start, end = QPoint(450, 250), QPoint(520, 310)
        QTest.mousePress(viewport, Qt.MouseButton.LeftButton, pos=start)
        event = QMouseEvent(QEvent.Type.MouseMove, QPointF(end), QPointF(viewport.mapToGlobal(end)), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(viewport, event)
        QTest.mouseRelease(viewport, Qt.MouseButton.LeftButton, pos=end)

    def test_anchor_from_fit_through_async_native_and_zoom_out(self):
        point = QPoint(283, 221)
        before = self.source_point(point)
        zoom = self.box._active_zoom
        self.wheel(point=point)
        self.wait_lightbox()
        self.assertEqual(self.box.index, 0)
        self.assertAlmostEqual(self.box._active_zoom, zoom * 1.25)
        self.assert_anchor(before, point)
        self.wheel(-120, point=point)
        self.assert_anchor(before, point)
        self.assertAlmostEqual(self.box._active_zoom, zoom)

    def test_anchor_survives_preview_dimension_change_and_queued_detents(self):
        wide = self.root / "wide.png"
        Image.new("RGB", (8000, 800), "navy").save(wide)
        self.box.open_at([wide], 0)
        self.wait_lightbox()
        point = QPoint(283, 270)
        before = self.source_point(point)
        width = self.box.pix_item.boundingRect().width() * self.box.view.transform().m11()
        self.wheel(point=point)
        self.wheel(point=point)
        self.wait_lightbox()
        self.assertEqual(self.box.pix_item.pixmap().width(), 8000)
        self.assertAlmostEqual(self.box.pix_item.boundingRect().width() * self.box.view.transform().m11() / width, 1.25 ** 2)
        self.assert_anchor(before, point)

    def test_native_anchor_at_edges_with_fractional_dpr(self):
        self.box.actual_size()
        self.wait_lightbox()
        for dpr in (1.0, 1.25, 2.0):
            with patch.object(self.box.view.viewport(), "devicePixelRatioF", return_value=dpr):
                self.box.apply_view("manual", 1.0)
                for point in (QPoint(40, 40), QPoint(823, 470), QPoint(283, 221)):
                    before = self.source_point(point)
                    self.wheel(point=point)
                    self.assert_anchor(before, point)
                    self.wheel(-120, point=point)
                    self.assert_anchor(before, point)

    def test_ctrl_high_resolution_accumulates_without_navigation_residue(self):
        self.box.actual_size()
        self.wait_lightbox()
        for _ in range(3):
            self.wheel(30)
        self.assertAlmostEqual(self.box._active_zoom, 1)
        self.wheel(30)
        self.assertAlmostEqual(self.box._active_zoom, 1.25)
        for _ in range(4):
            self.wheel(0, pixels=-10)
        self.assertAlmostEqual(self.box._active_zoom, 1)
        self.wheel(-60, control=False)
        self.wheel(60)
        self.wheel(-60, control=False)
        self.assertEqual(self.box.index, 0)
        self.wheel(-60, control=False)
        self.assertEqual(self.box.index, 1)

    def test_fractional_pointer_burst_preserves_source_pixel_on_small_fit_scale(self):
        wide = self.root / "fractional_wide.png"
        Image.new("RGB", (8000, 800), "navy").save(wide)
        self.box.open_at([wide], 0)
        self.wait_lightbox()
        point = QPointF(283.4, 270.6)
        rect = self.box.pix_item.boundingRect()
        before = self.box.view.viewportTransform().inverted()[0].map(point)
        before = QPointF(before.x() / rect.width(), before.y() / rect.height())
        event = QWheelEvent(point, point, QPoint(), QPoint(0, 480), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(self.box.view.viewport(), event)
        self.wait_lightbox()
        rect = self.box.pix_item.boundingRect()
        after = self.box.view.viewportTransform().inverted()[0].map(point)
        self.assertLessEqual(abs(after.x() - before.x() * rect.width()), 1)
        self.assertLessEqual(abs(after.y() - before.y() * rect.height()), 1)

    def test_ctrl_horizontal_and_momentum_do_not_zoom(self):
        zoom = self.box._active_zoom
        self.wheel(0, x=120)
        self.assertAlmostEqual(self.box._active_zoom, zoom)
        self.assertIsNone(self.box._pending_intent)
        event = QWheelEvent(QPointF(200, 200), QPointF(200, 200), QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.ScrollMomentum, False)
        QApplication.sendEvent(self.box.view.viewport(), event)
        self.assertAlmostEqual(self.box._active_zoom, zoom)
        self.assertIsNone(self.box._pending_intent)

    def test_drag_moves_only_when_image_overflows_and_double_click_still_closes(self):
        self.assertEqual(self.box.view.dragMode(), QGraphicsView.DragMode.NoDrag)
        before = self.box.normalized_center()
        self.drag()
        self.assertEqual(self.box.normalized_center(), before)
        self.box.actual_size()
        self.wait_lightbox()
        self.box.zoom_by(2)
        before = self.box.normalized_center()
        self.assertEqual(self.box.view.dragMode(), QGraphicsView.DragMode.ScrollHandDrag)
        self.drag()
        after = self.box.normalized_center()
        self.assertLess(after.x(), before.x())
        self.assertLess(after.y(), before.y())
        QTest.mouseDClick(self.box.view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(300, 200))
        self.assertFalse(self.box.isVisible())

    def test_wheel_navigation_updates_title_and_respects_zoom_lock(self):
        self.wheel()
        self.wait_lightbox()
        zoom = self.box._active_zoom
        self.box.toggle_zoom_lock(True)
        self.wheel(-120, control=False)
        self.wait_lightbox()
        self.assertAlmostEqual(self.box._active_zoom, zoom)
        self.assertIn(self.paths[1].name, self.window.windowTitle())
        self.box.toggle_zoom_lock(False)
        self.wheel(-120, control=False)
        self.wait_lightbox()
        self.assertEqual(self.box._active_mode, "fit")
        self.assertIn(self.paths[2].name, self.window.windowTitle())
        self.wheel(-120, control=False)
        self.assertEqual(self.box.index, 2)

    def test_native_pinch_reuses_pointer_zoom(self):
        point = QPoint(283, 221)
        before = self.source_point(point)
        zoom = self.box._active_zoom
        event = QNativeGestureEvent(Qt.NativeGestureType.ZoomNativeGesture, QPointingDevice.primaryPointingDevice(), 2, QPointF(point), QPointF(point), QPointF(self.box.view.viewport().mapToGlobal(point)), 0.25, QPointF(), 1)
        QApplication.sendEvent(self.box.view.viewport(), event)
        self.wait_lightbox()
        self.assertTrue(event.isAccepted())
        self.assertAlmostEqual(self.box._active_zoom, zoom * 1.25)
        self.assert_anchor(before, point)


class OtherViewerZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_hdr_ctrl_wheel_uses_existing_zoom_and_plain_wheel_still_navigates(self):
        from src.bridge_app.native_hdr import NativeHdrView
        view = NativeHdrView()
        self.addCleanup(view.close)
        view._active = True
        root = view.rootObject()
        emitted = []
        view.wheelNavigateRequested.connect(emitted.append)
        for delta in (30, 30, 30, 30):
            event = QWheelEvent(QPointF(280, 230), QPointF(280, 230), QPoint(), QPoint(0, delta), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False)
            QApplication.sendEvent(view, event)
        self.assertAlmostEqual(root.property("zoom"), 1.25)
        self.assertAlmostEqual(root.property("photoPanX"), 80)
        self.assertEqual(emitted, [])
        QApplication.sendEvent(view, navigation.wheel_event(-120))
        view._wheel_timer.stop()
        view._flush_wheel()
        self.assertEqual(emitted, [1])
        view._is_video = True
        QApplication.sendEvent(view, event)
        self.assertAlmostEqual(root.property("zoom"), 1.25)

    def test_pdf_ctrl_wheel_reuses_existing_zoom_and_plain_wheel_scrolls(self):
        import tempfile
        import fitz
        from src.bridge_app.simple_viewers import PdfViewer
        # Retain fixtures as evidence, like the other viewer integration tests.
        temp = tempfile.mkdtemp(dir=os.environ.get("SEE_TEST_TEMP_ROOT"))
        path = Path(temp) / "pages.pdf"
        doc = fitz.open()
        for _ in range(3):
            doc.new_page()
        doc.save(path)
        doc.close()
        view = PdfViewer()
        self.addCleanup(view.close)
        self.addCleanup(view.document.close)
        view.open_path(path)
        self.app.processEvents()
        zoom = view.view.zoomFactor()
        event = QWheelEvent(QPointF(200, 200), QPointF(200, 200), QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton, Qt.KeyboardModifier.ControlModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(view.view.viewport(), event)
        self.app.processEvents()
        self.assertAlmostEqual(view.view.zoomFactor(), zoom * 1.25)
        self.assertEqual(view.zoom_mode.currentIndex(), 2)
        zoom = view.view.zoomFactor()
        QApplication.sendEvent(view.view.viewport(), navigation.wheel_event(-120))
        self.app.processEvents()
        self.assertAlmostEqual(view.view.zoomFactor(), zoom)
