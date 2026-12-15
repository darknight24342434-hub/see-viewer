"""SEE integrated printing with live preview and direct Windows queue output."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tempfile

from PIL import Image
from PySide6.QtCore import QMarginsF, QRectF, Qt, QTimer, Signal, QBuffer, QIODevice
from PySide6.QtGui import QImage, QPainter, QPageLayout, QPageSize, QIcon, QPixmap, QPalette
from PySide6.QtPrintSupport import QPrinter, QPrinterInfo, QPrintDialog, QAbstractPrintDialog
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QSpinBox, QVBoxLayout, QWidget, QApplication,
)

from .formats import classify
from . import thumbnailer


def print_icon():
    color = QApplication.palette().color(QPalette.ColorRole.ButtonText).name()
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">
    <g fill="none" stroke="{color}" stroke-width="1.8" stroke-linejoin="round">
    <path d="M6 8V3h12v5M6 17H3V9h18v8h-3M6 14h12v7H6z"/>
    <path d="M16 11h2M8 17h8"/></g></svg>'''
    pixmap = QPixmap()
    pixmap.loadFromData(svg.encode(), "SVG")
    return QIcon(pixmap)


def can_print(paths):
    return bool(paths) and all(Path(p).is_file() and classify(Path(p)).group in
                               {"image", "raw", "psd", "svg", "pdf"} for p in paths)


def parse_pages(text, count):
    """One-based, stable, duplicate-free ranges; invalid input never prints all."""
    if not text.strip():
        return list(range(count))
    selected = set()
    try:
        for part in text.split(","):
            bounds = [int(n.strip()) for n in part.split("-")]
            if len(bounds) == 1:
                bounds *= 2
            if len(bounds) != 2 or not 1 <= bounds[0] <= bounds[1] <= count:
                raise ValueError
            selected.update(range(bounds[0] - 1, bounds[1]))
    except ValueError:
        raise ValueError(f"頁碼請輸入 1–{count}，例如 2-3 或 1,3-5。") from None
    return sorted(selected)


@dataclass
class PrintPage:
    path: Path
    number: int = -1
    width: float = 0
    height: float = 0
    dpi: tuple = (96.0, 96.0)


class PrintDocument:
    """Decode one source page at a time; PDF rasterization uses 300 DPI."""
    def __init__(self, paths, password=""):
        import fitz
        if not can_print(paths):
            raise ValueError("只能列印圖片或 PDF；影片及資料夾不支援列印。")
        self.pages = []
        self.password = password
        for value in paths:
            path = Path(value)
            if classify(path).group == "pdf":
                with fitz.open(path) as doc:
                    if doc.needs_pass and not doc.authenticate(password):
                        raise ValueError("請先在 PDF 檢視器解鎖文件。")
                    if not doc.permissions & fitz.PDF_PERM_PRINT:
                        raise ValueError("此 PDF 不允許列印。")
                    for number, page in enumerate(doc):
                        self.pages.append(PrintPage(path, number, page.rect.width, page.rect.height))
            else:
                self.pages.append(PrintPage(path))
        if not self.pages:
            raise ValueError("文件沒有可列印的頁面。")

    def image(self, page):
        if page.number >= 0:
            import fitz
            with fitz.open(page.path) as doc:
                if doc.needs_pass and not doc.authenticate(self.password):
                    raise ValueError("PDF 解鎖失敗。")
                pix = doc[page.number].get_pixmap(dpi=300, alpha=False, colorspace=fitz.csRGB)
                return QImage(pix.samples, pix.width, pix.height, pix.stride, QImage.Format.Format_RGB888).copy()
        if classify(page.path).group == "svg":
            image = thumbnailer.render_svg_image(page.path, 3508)
        else:
            image = thumbnailer.make_viewer_original_image(page.path)
        if image.isNull():
            raise ValueError(f"無法解碼原圖：{page.path.name}")
        # Pillow's decoder drops DPI when copying pixels into QImage.
        try:
            with Image.open(page.path) as source:
                dpi = source.info.get("dpi", (96, 96))
                if min(dpi) > 0:
                    page.dpi = tuple(float(n) for n in dpi[:2])
                    if source.getexif().get(274) in (5, 6, 7, 8):
                        page.dpi = page.dpi[::-1]
        except (OSError, ValueError, TypeError):
            pass
        return image


def image_rect(image, area, mode="fit", dpi=(96, 96), resolution=300):
    width, height = image.width(), image.height()
    if mode == "original":
        width, height = width * resolution / dpi[0], height * resolution / dpi[1]
    else:
        scale = min(area.width() / width, area.height() / height)
        width, height = width * scale, height * scale
    return QRectF((area.width() - width) / 2, (area.height() - height) / 2, width, height)


def render_document(printer, document, indices=None, *, mode="fit", orientation="auto", copies=1):
    indices = list(range(len(document.pages))) if indices is None else list(indices)
    if not indices or any(i < 0 or i >= len(document.pages) for i in indices):
        raise ValueError("沒有有效的列印頁碼。")
    painter = QPainter()
    original_layout = QPageLayout(printer.pageLayout())
    try:
        for _ in range(copies):
            for index in indices:
                page = document.pages[index]
                image = document.image(page)
                if printer.colorMode() == QPrinter.ColorMode.GrayScale:
                    image = image.convertToFormat(QImage.Format.Format_Grayscale8)
                landscape = (page.width > page.height if page.number >= 0 else image.width() > image.height())
                chosen = (QPageLayout.Orientation.Landscape if landscape else QPageLayout.Orientation.Portrait)
                if orientation != "auto":
                    chosen = (QPageLayout.Orientation.Landscape if orientation == "landscape" else QPageLayout.Orientation.Portrait)
                layout = QPageLayout(original_layout)
                layout.setOrientation(chosen)
                # QPreviewPrintEngine may return False despite accepting the
                # layout. abort() on that preview engine crashes Qt on Windows.
                printer.setPageLayout(layout)
                if not painter.isActive():
                    if not painter.begin(printer):
                        raise RuntimeError("無法開始列印；請確認輸出檔或印表機。")
                    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                    painter.setRenderHint(QPainter.RenderHint.LosslessImageRendering)
                elif not printer.newPage():
                    raise RuntimeError("無法新增列印頁面。")
                area = printer.pageLayout().paintRectPixels(printer.resolution())
                target = image_rect(image, area, mode if page.number < 0 else "fit", page.dpi, printer.resolution())
                painter.drawImage(target, image)
    finally:
        if painter.isActive():
            painter.end()


class PdfPrintPreview(QWidget):
    """Preview the exact PDF pages, including mixed page sizes/orientations.

    QPrintPreviewWidget uses one sheet geometry for every page. QtPdf preserves
    the actual per-page geometry from the same QPrinter renderer used to print.
    """
    paintRequested = Signal(object)

    def __init__(self, printer, parent=None):
        super().__init__(parent)
        from PySide6.QtPdf import QPdfDocument
        from PySide6.QtPdfWidgets import QPdfView
        self.source_printer = printer
        self._temporary = tempfile.TemporaryDirectory(prefix="see-print-preview-")
        self._path = Path(self._temporary.name) / "preview.pdf"
        self.document = QPdfDocument(self)
        self._buffer = QBuffer(self)
        self.view = QPdfView(self)
        self.view.setDocument(self.document)
        self.view.setPageMode(QPdfView.PageMode.MultiPage)
        self.view.setZoomMode(QPdfView.ZoomMode.FitInView)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.view)
        self._ready = False

    def updatePreview(self):
        self.document.close()
        self._buffer.close()
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        printer.setResolution(300)
        printer.setColorMode(self.source_printer.colorMode())
        printer.setPageLayout(self.source_printer.pageLayout())
        printer.setOutputFileName(str(self._path))
        self.paintRequested.emit(printer)
        del printer  # Finalize PDF output before handing bytes to QtPdf.
        if not self.parentWidget().error and self._path.is_file():
            self._buffer.setData(self._path.read_bytes())
            self._buffer.open(QIODevice.OpenModeFlag.ReadOnly)
            self.document.load(self._buffer)
        self._ready = True

    def showEvent(self, event):
        super().showEvent(event)
        if not self._ready:
            self.updatePreview()

    def pageCount(self):
        return self.document.pageCount()

    def setAllPagesViewMode(self):
        pass  # QPdfView is already in MultiPage mode.

    def fitInView(self):
        self.view.setZoomMode(self.view.ZoomMode.FitInView)

    def zoomIn(self):
        self._zoom(1.25)

    def zoomOut(self):
        self._zoom(0.8)

    def _zoom(self, factor):
        zoom = self.view.zoomFactor()
        self.view.setZoomMode(self.view.ZoomMode.Custom)
        self.view.setZoomFactor(max(0.05, min(8, zoom * factor)))

    def release(self):
        self.document.close()
        self._buffer.close()
        self._temporary.cleanup()


class PrintPreviewDialog(QDialog):
    """One screen; an immutable PDF is both the preview and the print source."""
    def __init__(self, paths, parent=None, *, password=""):
        super().__init__(parent)
        self.setWindowTitle("列印 — SEE")
        self.resize(1180, 830)
        self.setMinimumSize(920, 650)
        self.document = PrintDocument(paths, password)
        self.printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        self.printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
        self.printer.setResolution(300)
        self.printer.setPageMargins(QMarginsF(10,10,10,10), QPageLayout.Unit.Millimeter)
        self.error = ""
        self._settings = {}
        self._preview_indices = []
        self._current_source = 0
        self._building = True
        root = QVBoxLayout(self)
        body = QHBoxLayout()
        panel = QWidget()
        panel.setFixedWidth(300)
        left = QVBoxLayout(panel)
        left.setContentsMargins(4,4,12,4)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapAllRows)
        left.addLayout(form)
        self.destination = QComboBox()
        self.destination.addItem("輸出 PDF 檔案", "")
        for info in QPrinterInfo.availablePrinters():
            self.destination.addItem(info.printerName(), info.printerName())
        default = QPrinterInfo.defaultPrinter().printerName()
        if default:
            self.destination.setCurrentIndex(max(0,self.destination.findData(default)))
        form.addRow("印表機", self.destination)
        self.printer_status = QLabel()
        self.printer_status.setWordWrap(True)
        form.addRow(self.printer_status)
        self.properties_button = QPushButton("印表機內容…")
        self.properties_button.clicked.connect(self.printer_properties)
        form.addRow(self.properties_button)
        self.copies = QSpinBox()
        self.copies.setRange(1,999)
        form.addRow("份數（逐份列印）", self.copies)
        self.range_choice = QComboBox()
        for label,value in (("全部頁面","all"),("目前頁","current"),("指定頁碼","custom")):
            self.range_choice.addItem(label,value)
        form.addRow("頁面範圍", self.range_choice)
        self.range_edit = QLineEdit()
        self.range_edit.setPlaceholderText(f"1–{len(self.document.pages)}；例 2-3 或 1,3-5")
        self.range_edit.setEnabled(False)
        form.addRow(self.range_edit)
        self.orientation = QComboBox()
        for label,value in (("自動（依每頁內容）","auto"),("直式","portrait"),("橫式","landscape")):
            self.orientation.addItem(label,value)
        form.addRow("方向",self.orientation)
        self.paper = QComboBox()
        for label,code in (("A4",QPageSize.PageSizeId.A4),("A3",QPageSize.PageSizeId.A3),
                           ("A5",QPageSize.PageSizeId.A5),("Letter",QPageSize.PageSizeId.Letter),
                           ("Legal",QPageSize.PageSizeId.Legal)):
            self.paper.addItem(label,code)
        form.addRow("紙張大小",self.paper)
        self.mode = QComboBox()
        self.mode.addItem("符合紙張（等比例置中）","fit")
        self.mode.addItem("原始大小（超出紙張會裁切）","original")
        self.mode.setEnabled(any(p.number<0 for p in self.document.pages))
        form.addRow("圖片縮放",self.mode)
        note = QLabel("PDF 依紙張縮放，300 DPI 輸出。\n原始大小依檔案 DPI；無資料採 96 DPI。")
        note.setWordWrap(True)
        left.addWidget(note)
        left.addStretch()
        body.addWidget(panel)
        right = QVBoxLayout()
        self.preview = PdfPrintPreview(self.printer,self)
        self.preview.paintRequested.connect(self.paint_preview)
        self.preview.view.setPageMode(self.preview.view.PageMode.SinglePage)
        self.preview.view.setStyleSheet("QPdfView { background: #424242; }")
        right.addWidget(self.preview,1)
        navigation = QHBoxLayout()
        self.previous_button = QPushButton("上一頁")
        self.next_button = QPushButton("下一頁")
        self.previous_button.clicked.connect(lambda:self.go_page(-1))
        self.next_button.clicked.connect(lambda:self.go_page(1))
        self.page_label = QLabel("第 0／共 0 頁")
        navigation.addWidget(self.previous_button)
        navigation.addWidget(self.page_label)
        navigation.addWidget(self.next_button)
        navigation.addStretch()
        for title,callback in (("縮小",self.preview.zoomOut),("放大",self.preview.zoomIn),("整頁",self.preview.fitInView)):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False,fn=callback:fn())
            navigation.addWidget(button)
        right.addLayout(navigation)
        body.addLayout(right,1)
        root.addLayout(body,1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        bottom = QHBoxLayout()
        bottom.addStretch()
        self.print_button = QPushButton("列印")
        self.print_button.setIcon(print_icon())
        self.print_button.setAutoDefault(False)
        self.print_button.clicked.connect(self.print_now)
        bottom.addWidget(self.print_button)
        self.cancel_button = QPushButton("取消")
        self.cancel_button.clicked.connect(self.reject)
        bottom.addWidget(self.cancel_button)
        root.addLayout(bottom)
        self.preview.view.pageNavigator().currentPageChanged.connect(self.update_page_label)
        for combo in (self.destination,self.paper,self.orientation,self.mode,self.range_choice):
            combo.currentIndexChanged.connect(self.refresh)
        self.copies.valueChanged.connect(self.refresh)
        self.range_edit.textChanged.connect(self.custom_range_changed)
        self._building = False
        self.refresh()

    def custom_range_changed(self):
        if self.range_edit.text().strip() and self.range_choice.currentData() != "custom":
            self.range_choice.setCurrentIndex(2)
        else:
            self.refresh()

    def selected_pages(self):
        selection = self.range_choice.currentData()
        if selection == "current":
            return [self._current_source]
        if selection == "custom":
            if not self.range_edit.text().strip():
                raise ValueError("請輸入指定頁碼。")
            return parse_pages(self.range_edit.text(),len(self.document.pages))
        return list(range(len(self.document.pages)))

    def configure(self):
        name = self.destination.currentData()
        # Preview is always file output; opening/changing settings cannot spool.
        self.printer.setPageSize(QPageSize(self.paper.currentData()))
        self.properties_button.setEnabled(bool(name))
        self.range_edit.setEnabled(self.range_choice.currentData()=="custom")
        if name:
            info = QPrinterInfo.printerInfo(name)
            states = {QPrinter.PrinterState.Idle:"就緒", QPrinter.PrinterState.Active:"列印中",
                      QPrinter.PrinterState.Aborted:"已中止",QPrinter.PrinterState.Error:"錯誤"}
            state = "離線" if info.isRemote() and info.state()==QPrinter.PrinterState.Error else states.get(info.state(),"未知")
            details = ""
            if not info.isNull():
                from .windows_printing import driver_settings, settings_summary
                try:
                    if name not in self._settings:
                        self._settings[name] = driver_settings(name)
                    options = settings_summary(self._settings[name])
                    self.printer.setColorMode(QPrinter.ColorMode.GrayScale if options['color']==1 else QPrinter.ColorMode.Color)
                    duplex = {1:"單面",2:"雙面長邊",3:"雙面短邊"}.get(options['duplex'],"驅動預設")
                    quality = str(options['quality'])+" DPI" if options['quality']>0 else "驅動品質"
                    details = f"\n{duplex} · {quality}"
                except Exception as exc:
                    details = f"\n驅動設定暫無法讀取：{exc}"
            self.printer_status.setText(f"狀態：{state}\n{info.location()}{details}")
        else:
            self.printer.setColorMode(QPrinter.ColorMode.Color)
            self.printer_status.setText("狀態：輸出 PDF 檔案")

    def refresh(self,*_):
        if self._building:
            return
        self.configure()
        self.preview.updatePreview()
        self.preview.fitInView()
        self.update_page_label(0)

    def paint_preview(self,printer):
        try:
            pages = self.selected_pages()
            render_document(printer,self.document,pages,mode=self.mode.currentData(),
                            orientation=self.orientation.currentData(),copies=self.copies.value())
            self._preview_indices = pages*self.copies.value()
            self.error = ""
            self.status.setText(f"{len(pages)} 頁 × {self.copies.value()} 份；預覽即列印內容。")
            self.print_button.setEnabled(True)
        except Exception as exc:
            self.error = str(exc)
            self._preview_indices = []
            self.status.setText(self.error)
            self.print_button.setEnabled(False)

    def update_page_label(self,page=0):
        count = self.preview.pageCount()
        page = max(0,min(page,count-1))
        if self._preview_indices and page<len(self._preview_indices):
            self._current_source = self._preview_indices[page]
        self.page_label.setText(f"第 {page+1 if count else 0}／共 {count} 頁")
        self.previous_button.setEnabled(page>0)
        self.next_button.setEnabled(page+1<count)

    def go_page(self,delta):
        from PySide6.QtCore import QPointF
        navigator = self.preview.view.pageNavigator()
        page = max(0,min(self.preview.pageCount()-1,navigator.currentPage()+delta))
        navigator.jump(page,QPointF())

    def printer_properties(self):
        from .windows_printing import driver_settings, settings_summary
        name = self.destination.currentData()
        if not name:
            return
        try:
            result = driver_settings(name,self._settings.get(name),hwnd=int(self.winId()),prompt=True)
            if result is None:
                return
            self._settings[name] = result
            options = settings_summary(result)
            self.printer.setColorMode(QPrinter.ColorMode.GrayScale if options['color']==1 else QPrinter.ColorMode.Color)
            self._building = True
            try:
                # Windows stock IDs differ from Qt IDs.
                stock = {9:0,8:1,11:2,1:3,5:4}
                if options['paper'] in stock:
                    self.paper.setCurrentIndex(stock[options['paper']])
                elif options['width']>0 and options['length']>0:
                    from PySide6.QtCore import QSizeF
                    custom = QPageSize(QSizeF(options['width']/10,options['length']/10),QPageSize.Unit.Millimeter,"驅動自訂紙張")
                    self.paper.addItem(custom.name(),custom)
                    self.paper.setCurrentIndex(self.paper.count()-1)
                self.orientation.setCurrentIndex(2 if options['orientation']==2 else 1)
                if options['copies']>0:
                    self.copies.setValue(options['copies'])
            finally:
                self._building = False
            self.refresh()
        except Exception as exc:
            QMessageBox.warning(self,"印表機內容",str(exc))

    def print_now(self):
        try:
            # Rebuild from all current controls before capturing immutable bytes.
            self.refresh()
            if self.error:
                raise ValueError(self.error)
            data = self.preview._path.read_bytes()
            name = self.destination.currentData()
            if not name:
                filename,_ = QFileDialog.getSaveFileName(self,"輸出列印 PDF","SEE-print.pdf","PDF (*.pdf)")
                if not filename:
                    return
                target = Path(filename).with_suffix(".pdf")
                if any(target.resolve()==p.path.resolve() for p in self.document.pages):
                    raise ValueError("輸出位置不可覆蓋列印來源。")
                target.write_bytes(data)
            else:
                from .windows_printing import driver_settings, print_pdf
                settings = self._settings.get(name) or driver_settings(name)
                print_pdf(name,data,settings)
            self.status.setText("已送出列印。")
        except Exception as exc:
            QMessageBox.warning(self,"列印失敗",str(exc))

    def done(self,result):
        self.preview.release()
        super().done(result)


def show_print_dialog(paths,parent=None,*,password=""):
    try:
        return PrintPreviewDialog(paths,parent,password=password).exec()
    except Exception as exc:
        QMessageBox.warning(parent,"無法列印",str(exc))
        return None


def show_print_preview(paths,parent=None,*,password=""):
    return show_print_dialog(paths,parent,password=password)
