"""Job-local Windows driver settings and direct GDI printing of preview pages.

DEVMODE (including driver-private bytes) stays in memory. No SetPrinter,
SetDefaultPrinter or persistent driver-settings mutation is used.
"""
import ctypes as C
from ctypes import wintypes as W


class DEVMODE(C.Structure):
    _fields_ = [('device', W.WCHAR*32), ('spec', W.WORD), ('version', W.WORD),
                ('size', W.WORD), ('extra', W.WORD), ('fields', W.DWORD),
                ('orientation', W.SHORT), ('paper', W.SHORT), ('length', W.SHORT),
                ('width', W.SHORT), ('scale', W.SHORT), ('copies', W.SHORT),
                ('source', W.SHORT), ('quality', W.SHORT), ('color', W.SHORT),
                ('duplex', W.SHORT), ('yres', W.SHORT), ('tt', W.SHORT),
                ('collate', W.SHORT), ('form', W.WCHAR*32), ('logpixels', W.WORD),
                ('bits', W.DWORD), ('pwidth', W.DWORD), ('pheight', W.DWORD),
                ('displayflags', W.DWORD), ('frequency', W.DWORD),
                ('icm', W.DWORD), ('intent', W.DWORD), ('media', W.DWORD),
                ('dither', W.DWORD), ('reserved1', W.DWORD), ('reserved2', W.DWORD),
                ('panwidth', W.DWORD), ('panheight', W.DWORD)]


def api():
    spool = C.WinDLL('winspool.drv', use_last_error=True)
    gdi = C.WinDLL('gdi32', use_last_error=True)
    signatures = [
        (spool.OpenPrinterW, [W.LPWSTR, C.POINTER(W.HANDLE), C.c_void_p], W.BOOL),
        (spool.ClosePrinter, [W.HANDLE], W.BOOL),
        (spool.DocumentPropertiesW, [W.HWND, W.HANDLE, W.LPWSTR, C.c_void_p, C.c_void_p, W.DWORD], W.LONG),
        (gdi.CreateDCW, [W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_void_p], W.HDC),
        (gdi.ResetDCW, [W.HDC, C.c_void_p], W.HDC),
        (gdi.DeleteDC, [W.HDC], W.BOOL),
        (gdi.GetDeviceCaps, [W.HDC, C.c_int], C.c_int),
        (gdi.StartDocW, [W.HDC, C.c_void_p], C.c_int),
        (gdi.StartPage, [W.HDC], C.c_int), (gdi.EndPage, [W.HDC], C.c_int),
        (gdi.EndDoc, [W.HDC], C.c_int), (gdi.AbortDoc, [W.HDC], C.c_int),
        (gdi.SetStretchBltMode, [W.HDC, C.c_int], C.c_int),
        (gdi.StretchDIBits, [W.HDC]+[C.c_int]*8+[C.c_void_p, C.c_void_p, W.UINT, W.DWORD], C.c_int),
    ]
    for fn, args, result in signatures:
        fn.argtypes, fn.restype = args, result
    return spool, gdi


def driver_settings(name, previous=None, *, hwnd=0, prompt=False):
    spool, _ = api()
    handle = W.HANDLE()
    if not spool.OpenPrinterW(name, C.byref(handle), None):
        raise C.WinError(C.get_last_error())
    try:
        size = spool.DocumentPropertiesW(hwnd, handle, name, None, None, 0)
        if size < C.sizeof(DEVMODE):
            raise RuntimeError('無法讀取印表機驅動設定。')
        output = C.create_string_buffer(size)
        source = C.create_string_buffer(previous) if previous else None
        flags = 2 | (8 if source else 0) | (4 if prompt else 0)
        result = spool.DocumentPropertiesW(hwnd, handle, name, output, source, flags)
        if result == 2 and prompt:
            return None
        if result != 1:
            raise RuntimeError('印表機驅動設定失敗。')
        return output.raw
    finally:
        spool.ClosePrinter(handle)


def settings_summary(data):
    dm = DEVMODE.from_buffer_copy(data)
    return dict(duplex=dm.duplex, quality=dm.quality, color=dm.color,
                paper=dm.paper, width=dm.width, length=dm.length,
                orientation=dm.orientation, copies=dm.copies)


def page_settings(data, width_pt, height_pt):
    """Preserve all private driver options; preview owns sheet geometry/copies."""
    buffer = C.create_string_buffer(data, len(data))
    dm = DEVMODE.from_buffer(buffer)
    landscape = width_pt > height_pt
    dm.fields |= 0x1 | 0x2 | 0x4 | 0x8 | 0x10 | 0x100 | 0x8000
    dm.orientation = 2 if landscape else 1
    dm.paper = 256  # DMPAPER_USER; dimensions describe portrait stock.
    dm.width = round(min(width_pt, height_pt)*254/72)
    dm.length = round(max(width_pt, height_pt)*254/72)
    # Standard stock IDs improve compatibility with class drivers.
    for stock, w, h in ((9,2100,2970),(8,2970,4200),(11,1480,2100),(1,2159,2794),(5,2159,3556)):
        if abs(dm.width-w) <= 3 and abs(dm.length-h) <= 3:
            dm.paper = stock
            break
    dm.scale, dm.copies, dm.collate = 100, 1, 0
    return buffer.raw


def print_pdf(name, pdf_bytes, settings, *, output=None):
    """Send the immutable preview to one Windows job; no printer picker.

    output is only used by verification with Microsoft Print to PDF.
    """
    import fitz
    from PIL import Image
    import io
    _, gdi = api()
    class DOCINFO(C.Structure):
        _fields_ = [('size', C.c_int), ('name', W.LPCWSTR), ('output', W.LPCWSTR),
                    ('datatype', W.LPCWSTR), ('flags', W.DWORD)]
    def checked(value):
        if value <= 0:
            raise RuntimeError('Windows 印表機未完成列印；請檢查佇列與連線。')
        return value
    dc = None
    started = False
    with fitz.open(stream=pdf_bytes, filetype='pdf') as doc:
        if not doc.page_count:
            raise ValueError('沒有預覽頁面。')
        try:
            initial = C.create_string_buffer(page_settings(settings, doc[0].rect.width, doc[0].rect.height))
            dc = gdi.CreateDCW('WINSPOOL', name, None, initial)
            if not dc:
                raise C.WinError(C.get_last_error())
            info = DOCINFO(C.sizeof(DOCINFO), 'SEE', str(output) if output else None, None, 0)
            checked(gdi.StartDocW(dc, C.byref(info)))
            started = True
            for number, page in enumerate(doc):
                mode = C.create_string_buffer(page_settings(settings, page.rect.width, page.rect.height))
                if number:
                    updated = gdi.ResetDCW(dc, mode)
                    if not updated:
                        raise RuntimeError('印表機不接受頁面設定。')
                    dc = updated
                checked(gdi.StartPage(dc))
                pix = page.get_pixmap(dpi=300, alpha=False, colorspace=fitz.csRGB)
                image = Image.frombytes('RGB', (pix.width, pix.height), pix.samples)
                stream = io.BytesIO()
                image.save(stream, format='BMP')
                dib = stream.getvalue()[14:]
                bits = C.create_string_buffer(dib[40:])
                header = C.create_string_buffer(dib[:40])
                gdi.SetStretchBltMode(dc, 4)  # HALFTONE
                width, height = gdi.GetDeviceCaps(dc,110), gdi.GetDeviceCaps(dc,111)
                x, y = -gdi.GetDeviceCaps(dc,112), -gdi.GetDeviceCaps(dc,113)
                checked(gdi.StretchDIBits(dc,x,y,width,height,0,0,pix.width,pix.height,bits,header,0,0x00CC0020))
                checked(gdi.EndPage(dc))
            checked(gdi.EndDoc(dc))
            started = False
        finally:
            if dc:
                if started:
                    gdi.AbortDoc(dc)
                gdi.DeleteDC(dc)
