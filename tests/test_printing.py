from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import fitz
from PIL import Image, ImageDraw
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage, QKeySequence
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from src.bridge_app import printing as p


class PrintingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.root = Path(tempfile.mkdtemp(prefix="printing-"))
        cls.portrait = cls.root / "portrait.png"
        cls.landscape = cls.root / "landscape.png"
        for path, size in ((cls.portrait, (600, 900)), (cls.landscape, (900, 600))):
            im = Image.new("RGB", size, "#ddeeff")
            draw = ImageDraw.Draw(im)
            draw.rectangle((3, 3, size[0]-4, size[1]-4), outline="red", width=15)
            draw.text((40, 40), path.stem, fill="black", font_size=50)
            im.save(path, dpi=(300, 300))
        cls.pdf = cls.root / "source.pdf"
        with fitz.open() as doc:
            for n in range(4):
                page = doc.new_page(width=400, height=600)
                page.draw_rect(page.rect, fill=(0.9, 0.95, 1))
                page.insert_text((40, 90), f"SOURCE PAGE {n+1}", fontsize=28)
            doc.save(cls.pdf)

    def output(self, name, paths, **kw):
        target = self.root / (name + ".pdf")
        printer = QPrinter()
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setResolution(300)
        printer.setOutputFileName(str(target))
        p.render_document(printer, p.PrintDocument(paths), **kw)
        return fitz.open(target)

    def test_ranges_validate_and_deduplicate(self):
        self.assertEqual(p.parse_pages("2-3", 4), [1, 2])
        self.assertEqual(p.parse_pages("3,1-2,2", 4), [0, 1, 2])
        for text in ("0", "5", "3-2", "x", "1,", "1-2-3"):
            with self.assertRaises(ValueError):
                p.parse_pages(text, 4)

    def test_password_and_pdf_print_permissions(self):
        locked = self.root / "locked.pdf"
        denied = self.root / "denied.pdf"
        with fitz.open(self.pdf) as doc:
            doc.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner", permissions=fitz.PDF_PERM_PRINT)
            doc.save(denied, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner", permissions=fitz.PDF_PERM_COPY)
        with self.assertRaises(ValueError):
            p.PrintDocument([locked])
        self.assertEqual(len(p.PrintDocument([locked], password="secret").pages), 4)
        with self.assertRaises(ValueError):
            p.PrintDocument([denied], password="secret")

    def test_fit_center_original_dpi_and_orientation(self):
        image = QImage(600, 900, QImage.Format.Format_RGB888)
        area = QRect(0, 0, 2000, 3000)
        fit = p.image_rect(image, area)
        original = p.image_rect(image, area, "original", (300, 300), 300)
        self.assertEqual((original.width(), original.height()), (600, 900))
        self.assertAlmostEqual(fit.width()/fit.height(), 2/3)
        self.assertEqual(original.center(), fit.center())
        for name, path, landscape in (("portrait", self.portrait, False), ("landscape", self.landscape, True)):
            with self.output(name, [path]) as doc:
                self.assertEqual(doc.page_count, 1)
                self.assertEqual(doc[0].rect.width > doc[0].rect.height, landscape)
                self.assertGreater(len(doc[0].get_images()), 0)
        with self.output("original", [self.portrait], mode="original") as doc:
            rect = doc[0].get_image_rects(doc[0].get_images()[0][0])[0]
            self.assertAlmostEqual(rect.width, 600/300*72, delta=0.1)
        with self.output("manual_portrait", [self.landscape], orientation="portrait") as doc:
            self.assertLess(doc[0].rect.width, doc[0].rect.height)

    def test_mixed_multi_page_range_and_copies(self):
        with self.output("multi", [self.portrait, self.landscape, self.portrait]) as doc:
            self.assertEqual(doc.page_count, 3)
            self.assertEqual([pg.rect.width > pg.rect.height for pg in doc], [False, True, False])
        with self.output("range", [self.pdf], indices=p.parse_pages("2-3", 4)) as doc:
            self.assertEqual(doc.page_count, 2)
        with self.output("copies", [self.portrait], copies=2) as doc:
            self.assertEqual(doc.page_count, 2)

    def test_original_decoder_and_video_gate(self):
        for suffix in (".heic", ".cr3", ".psd"):
            path = self.root / ("source" + suffix)
            path.touch()
            document = p.PrintDocument([path])
            image = QImage(2000, 3000, QImage.Format.Format_RGB888)
            with patch.object(p.thumbnailer, "make_viewer_original_image", return_value=image) as decode:
                self.assertEqual(document.image(document.pages[0]).size(), image.size())
                decode.assert_called_once_with(path)
        video = self.root / "movie.mp4"
        video.touch()
        self.assertFalse(p.can_print([video]))
        self.assertFalse(p.can_print([self.portrait, video]))
        with self.assertRaises(ValueError):
            p.PrintDocument([video])

    def test_preview_is_safe_and_invalid_range_disables_print(self):
        formats = []
        original = p.render_document
        def render(printer, *args, **kwargs):
            formats.append(printer.outputFormat())
            return original(printer, *args, **kwargs)
        with patch.object(p, "render_document", side_effect=render):
            dialog = p.PrintPreviewDialog([self.pdf])
            dialog.destination.setCurrentIndex(0)
            dialog.show()
            self.app.processEvents()
            self.assertFalse(dialog.error)
            self.assertEqual(dialog.preview.pageCount(), 4)
            dialog.range_edit.setText("2-3")
            self.app.processEvents()
            self.assertEqual(dialog.preview.pageCount(), 2)
            dialog.range_edit.setText("bad")
            self.assertFalse(dialog.print_button.isEnabled())
            self.assertTrue(dialog.error)
            self.assertTrue(all(f == QPrinter.OutputFormat.PdfFormat for f in formats))
            dialog.close()
        dialog = p.PrintPreviewDialog([self.portrait, self.landscape, self.portrait])
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.preview.pageCount(), 3)
        sizes = [dialog.preview.document.pagePointSize(i) for i in range(3)]
        self.assertEqual([size.width() > size.height() for size in sizes], [False, True, False])
        dialog.close()

    def test_cli_opens_integrated_screen(self):
        from src.bridge_app import ui
        with patch.object(ui, "QApplication", return_value=self.app), patch.object(ui, "apply_theme"), patch.object(ui, "show_print_dialog") as preview, patch.object(ui, "BridgeWindow") as window:
            self.assertEqual(ui.run(["SEE", "--print", str(self.portrait)]), 0)
            preview.assert_called_once_with([self.portrait])
            window.assert_not_called()

    def test_ui_entry_points_and_shortcut(self):
        from src.bridge_app import ui, simple_viewers
        from PySide6.QtWidgets import QListWidgetItem
        state = self.root / "state"
        with patch.object(ui, "load_start_folder", return_value=self.root), patch.object(ui, "SETTINGS_FILE", state / "settings.json"):
            window = ui.BridgeWindow()
            try:
                window.show()
                self.assertTrue(any(a.text() == "檔案" for a in window.menuBar().actions()))
                self.assertFalse(window.print_action.icon().isNull())
                self.assertEqual(window.print_preview_action.text(), "預覽列印…")
                self.assertEqual(window.print_preview_action.shortcut().toString(), "Ctrl+Shift+P")
                window.asset_list.clear()
                item = QListWidgetItem("portrait")
                item.setData(ui.PATH_ROLE, str(self.portrait))
                window.asset_list.addItem(item)
                item.setSelected(True)
                self.app.processEvents()
                window.activateWindow()  # offscreen test process only
                window.asset_list.setFocus()
                self.app.processEvents()
                with patch.object(ui, "show_print_dialog") as preview:
                    QTest.keyClick(window.asset_list, Qt.Key.Key_P, Qt.KeyboardModifier.ControlModifier)
                    self.app.processEvents()
                    preview.assert_called_once_with([self.portrait], window)
                with patch.object(ui, "show_print_preview") as preview:
                    QTest.keyClick(window.asset_list, Qt.Key.Key_P, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
                    self.app.processEvents()
                    preview.assert_called_once_with([self.portrait], window)
                menu, actions = window.build_context_menu([self.portrait])
                self.assertTrue(actions["print"].isEnabled())
                menu.deleteLater()
                video = self.root / "movie.mp4"
                video.touch()
                menu, actions = window.build_context_menu([video])
                self.assertFalse(actions["print"].isEnabled())
                menu.deleteLater()
                window.lightbox.paths = [self.landscape]
                window.lightbox.sync_controls()
                with patch.object(ui, "show_print_dialog") as preview:
                    window.lightbox.print_button.click()
                    preview.assert_called_once_with([self.landscape], window.lightbox)
                with patch.object(ui, "show_print_preview") as preview:
                    window.lightbox.preview_current()
                    preview.assert_called_once_with([self.landscape], window.lightbox)
            finally:
                window.shutdown_background()
                window._decode_pool.waitForDone(10000)
                window.close()
            pdf = simple_viewers.PdfViewer()
            pdf.path = self.pdf
            with patch.object(p, "show_print_dialog") as preview:
                pdf.print_button.click()
                preview.assert_called_once()
            with patch.object(p, "show_print_preview") as preview:
                next(action for action in pdf.more_menu.actions() if action.text().startswith("預覽列印")).trigger()
                preview.assert_called_once_with([self.pdf], pdf, password=pdf.document.password())
            pdf.close()

    def test_all_entry_functions_use_same_screen_and_cancel_never_spools(self):
        with patch.object(p.PrintPreviewDialog, "exec", return_value=p.QDialog.DialogCode.Rejected) as execute:
            with patch.object(p, "render_document") as render:
                p.show_print_dialog([self.portrait])
                p.show_print_preview([self.portrait])
                self.assertEqual(execute.call_count, 2)
                self.assertTrue(all(call.args[0].outputFormat()==QPrinter.OutputFormat.PdfFormat for call in render.call_args_list))
        dialog=p.PrintPreviewDialog([self.portrait])
        with patch("src.bridge_app.windows_printing.print_pdf") as send:
            dialog.cancel_button.click()
            send.assert_not_called()

    def test_integrated_navigation_current_copies_and_exact_pdf_export(self):
        dialog=p.PrintPreviewDialog([self.pdf])
        try:
            default=QPrinterInfo.defaultPrinter().printerName()
            if default:
                self.assertEqual(dialog.destination.currentData(),default)
            dialog.destination.setCurrentIndex(0)
            dialog.show()
            self.app.processEvents()
            dialog.go_page(2)
            self.app.processEvents()
            self.assertEqual(dialog._current_source,2)
            self.assertIn("第 3／共 4 頁",dialog.page_label.text())
            dialog.range_choice.setCurrentIndex(1)
            self.assertEqual(dialog.selected_pages(),[2])
            self.assertEqual(dialog.preview.pageCount(),1)
            dialog.range_edit.setText("2-3")
            dialog.copies.setValue(2)
            self.assertEqual(dialog.preview.pageCount(),4)
            target=self.root/"integrated_range.pdf"
            with patch.object(p.QFileDialog,"getSaveFileName",return_value=(str(target),"PDF")), patch.object(p.QPrintDialog,"exec",side_effect=AssertionError("No second printer picker")):
                dialog.print_now()
            with fitz.open(target) as output,fitz.open(dialog.preview._path) as preview:
                self.assertEqual(output.page_count,4)
                for a,b in zip(output,preview):
                    self.assertEqual(a.get_pixmap().samples,b.get_pixmap().samples)
            self.assertEqual(target.read_bytes(),dialog.preview._path.read_bytes())
        finally:
            dialog.reject()

    def test_selected_printer_direct_send_retains_private_driver_settings(self):
        from src.bridge_app import windows_printing as w
        dialog=p.PrintPreviewDialog([self.portrait])
        try:
            dialog.destination.addItem("Test virtual printer","test-virtual")
            dialog.destination.setCurrentIndex(dialog.destination.count()-1)
            private=b"test-private-driver-buffer"
            dialog._settings["test-virtual"]=private
            with patch.object(w,"print_pdf") as send,patch.object(p.QPrintDialog,"exec",side_effect=AssertionError("second dialog")),patch.object(w,"driver_settings") as defaults:
                dialog.print_now()
                send.assert_called_once()
                self.assertEqual(send.call_args.args[0],"test-virtual")
                self.assertEqual(send.call_args.args[1],dialog.preview._path.read_bytes())
                self.assertEqual(send.call_args.args[2],private)
                defaults.assert_not_called()
        finally:
            dialog.reject()

    def test_driver_properties_cancel_keeps_settings_and_page_devmode(self):
        import ctypes
        from src.bridge_app import windows_printing as w
        self.assertEqual(ctypes.sizeof(w.DEVMODE),220)
        raw=ctypes.create_string_buffer(252)
        dm=w.DEVMODE.from_buffer(raw)
        dm.size=220;dm.extra=32;dm.duplex=2;dm.quality=600
        raw[220:252]=b"X"*32
        updated=w.page_settings(raw.raw,842,595)
        options=w.settings_summary(updated)
        self.assertEqual(options["orientation"],2)
        self.assertEqual(options["paper"],9)
        self.assertEqual(options["duplex"],2)
        self.assertEqual(options["quality"],600)
        self.assertEqual(options["copies"],1)
        self.assertEqual(updated[220:],b"X"*32)
        dialog=p.PrintPreviewDialog([self.portrait])
        try:
            dialog.destination.addItem("Test","test")
            dialog.destination.setCurrentIndex(dialog.destination.count()-1)
            with patch.object(w,"driver_settings",return_value=None) as driver:
                dialog.printer_properties()
                self.assertTrue(driver.call_args.kwargs["prompt"])
                self.assertNotIn("test",dialog._settings)
        finally:
            dialog.reject()


if __name__ == "__main__":
    unittest.main(verbosity=2)
