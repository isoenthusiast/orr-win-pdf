"""Printing - the document as the user sees it, on paper.

Windows does the work.  The flow is deliberately short:

1. flatten the current edits into a temporary PDF - exactly what Save writes,
   so paper and file can never disagree;
2. show the ordinary Windows **Print** dialog (``PrintDlgW`` from
   ``comdlg32``).  Printer, copies, page range, paper size and orientation all
   come from there, so this module keeps no settings of its own to maintain;
3. rasterise each page with PyMuPDF at the printer's own resolution and hand
   the bitmap to GDI, which is what the spooler expects.

There is no new dependency: ``ctypes`` ships with Python, PyMuPDF and Pillow
are already required, and Windows owns both the dialog and the spooler.  That
matters for the packaged build - nothing extra to bundle, and nothing extra to
go missing on somebody else's PC.

Copies and collation are left to the printer driver
(``PD_USEDEVMODECOPIESANDCOLLATE``): the driver prints the right number of
copies, and this module never risks the duplicate copies that Windows warns
about when an application renders copies itself.
"""

from __future__ import annotations

import ctypes
import os
import sys
import tempfile
from ctypes import wintypes
from dataclasses import dataclass

import pymupdf

__all__ = ["PrintError", "PrintJob", "print_document", "pages_to_print",
           "fit_on_paper", "bitmap_size", "render_page", "draw_bitmap"]

# --------------------------------------------------------------------------
# Windows constants (commdlg.h / wingdi.h)
# --------------------------------------------------------------------------
PD_PAGENUMS = 0x00000002                  # the "Pages" radio button
PD_NOSELECTION = 0x00000004               # we have no "selection" to print
PD_RETURNDC = 0x00000100                  # hand back a printer device context
PD_RETURNDEFAULT = 0x00000400             # no dialog: use the default printer
PD_USEDEVMODECOPIESANDCOLLATE = 0x00040000
PD_HIDEPRINTTOFILE = 0x00100000           # we would have to prompt for a file

PDERR_NODEFAULTPRINTER = 0x1008

HORZRES = 8                               # printable width, pixels
VERTRES = 10                              # printable height, pixels
LOGPIXELSX = 88                           # pixels per inch, horizontally
LOGPIXELSY = 90                           # pixels per inch, vertically

HALFTONE = 4                              # SetStretchBltMode: interpolate

#: Never build a bitmap bigger than this.  An A4 page at 600 dpi is ~35
#: megapixels, which is ~100 MB per copy of the bitmap; 16 MP keeps a page
#: around 50 MB and still rasterises A4 near 360 dpi - far sharper than any
#: text needs.  The bitmap is stretched onto the page, so this costs a little
#: sharpness and never changes the printed size.
MAX_PIXELS = 16_000_000


class PrintError(Exception):
    """Something Windows or the printer refused, in words a person can act on."""


@dataclass
class PrintJob:
    """What was sent to the spooler."""

    printer: str
    pages: list[int]                      # zero-based page numbers

    @property
    def page_count(self) -> int:
        return len(self.pages)


# --------------------------------------------------------------------------
# Windows structures
# --------------------------------------------------------------------------
class _PRINTDLGW(ctypes.Structure):
    """``PRINTDLGW`` - the Print dialog's input and output.

    The field order is the one in commdlg.h; getting it wrong makes Windows
    read garbage, so it is spelled out rather than derived.
    """

    _fields_ = [
        ("lStructSize", wintypes.DWORD),
        ("hwndOwner", wintypes.HWND),
        ("hDevMode", wintypes.HANDLE),
        ("hDevNames", wintypes.HANDLE),
        ("hDC", wintypes.HDC),
        ("Flags", wintypes.DWORD),
        ("nFromPage", wintypes.WORD),
        ("nToPage", wintypes.WORD),
        ("nMinPage", wintypes.WORD),
        ("nMaxPage", wintypes.WORD),
        ("nCopies", wintypes.WORD),
        ("hInstance", wintypes.HANDLE),
        ("lCustData", wintypes.LPARAM),
        ("lpfnPrintHook", ctypes.c_void_p),
        ("lpfnSetupHook", ctypes.c_void_p),
        ("lpPrintTemplateName", wintypes.LPCWSTR),
        ("lpSetupTemplateName", wintypes.LPCWSTR),
        ("hPrintTemplate", wintypes.HANDLE),
        ("hSetupTemplate", wintypes.HANDLE),
    ]


class _DOCINFOW(ctypes.Structure):
    """``DOCINFOW`` - the name Windows shows in the print queue."""

    _fields_ = [
        ("cbSize", ctypes.c_int),
        ("lpszDocName", wintypes.LPCWSTR),
        ("lpszOutput", wintypes.LPCWSTR),
        ("lpszDatatype", wintypes.LPCWSTR),
        ("fwType", wintypes.DWORD),
    ]


class _DEVNAMES(ctypes.Structure):
    """``DEVNAMES`` - offsets (in characters) of the printer's names."""

    _fields_ = [
        ("wDriverOffset", wintypes.WORD),
        ("wDeviceOffset", wintypes.WORD),
        ("wOutputOffset", wintypes.WORD),
        ("wDefault", wintypes.WORD),
    ]


# --------------------------------------------------------------------------
# the Windows libraries, loaded on first use
# --------------------------------------------------------------------------
_API: tuple | None = None


def _api() -> tuple:
    """``(gdi32, comdlg32, kernel32)``, loaded once.

    Loading them lazily keeps this module importable - and its pure helpers
    testable - on a machine that is not Windows.
    """
    global _API
    if _API is None:
        gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        comdlg32 = ctypes.WinDLL("comdlg32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        comdlg32.PrintDlgW.argtypes = [ctypes.POINTER(_PRINTDLGW)]
        comdlg32.PrintDlgW.restype = wintypes.BOOL
        comdlg32.CommDlgExtendedError.restype = wintypes.DWORD

        gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.GetDeviceCaps.restype = ctypes.c_int
        gdi32.StartDocW.argtypes = [wintypes.HDC,
                                    ctypes.POINTER(_DOCINFOW)]
        gdi32.StartDocW.restype = ctypes.c_int
        for name in ("StartPage", "EndPage", "EndDoc", "AbortDoc"):
            fn = getattr(gdi32, name)
            fn.argtypes = [wintypes.HDC]
            fn.restype = ctypes.c_int
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL
        gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.SetStretchBltMode.restype = ctypes.c_int

        kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
        kernel32.GlobalUnlock.restype = wintypes.BOOL
        kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
        kernel32.GlobalFree.restype = wintypes.HANDLE

        _API = (gdi32, comdlg32, kernel32)
    return _API


def _windows_only() -> None:
    if not sys.platform.startswith("win"):
        raise PrintError("Printing is a Windows feature.")


# --------------------------------------------------------------------------
# the parts that are just arithmetic - no Windows involved
# --------------------------------------------------------------------------
def pages_to_print(flags: int, first: int, last: int, page_count: int) -> list[int]:
    """The zero-based pages the dialog asked for.

    ``first`` and ``last`` are 1-based, the way the dialog counts, and are
    clamped to the document so a stale answer can never print a page that is
    not there.
    """
    if page_count <= 0:
        return []
    if not flags & PD_PAGENUMS:
        return list(range(page_count))
    first = max(1, min(first or 1, page_count))
    last = max(first, min(last or page_count, page_count))
    return list(range(first - 1, last))


def fit_on_paper(page_w: float, page_h: float, area_w: int, area_h: int,
                 dpi_x: int, dpi_y: int) -> tuple[int, int, int, int]:
    """Where a page lands on the paper, as ``(x, y, width, height)`` pixels.

    The page prints at its real size, is shrunk only when it does not fit, and
    is centred on the printable area - the same rule every reader uses.  The
    size returned here is the *printed* size and is never reduced to save
    memory; :func:`bitmap_size` decides how many pixels to rasterise for it.
    """
    if page_w <= 0 or page_h <= 0 or area_w <= 0 or area_h <= 0:
        return (0, 0, 0, 0)

    width = page_w * (dpi_x / 72.0)          # PDF points -> device pixels
    height = page_h * (dpi_y / 72.0)
    shrink = min(1.0, area_w / width, area_h / height)
    w = max(1, int(round(width * shrink)))
    h = max(1, int(round(height * shrink)))
    return ((area_w - w) // 2, (area_h - h) // 2, w, h)


def bitmap_size(dest_w: int, dest_h: int,
                max_pixels: int = MAX_PIXELS) -> tuple[int, int]:
    """How big a bitmap to rasterise for a ``dest_w`` x ``dest_h`` destination.

    Same shape as the destination, and never more than ``max_pixels`` - an A4
    page at 600 dpi is ~35 megapixels, which is ~100 MB per copy of the
    bitmap.  A smaller bitmap is stretched onto the full destination by GDI,
    so the page still prints at its proper size, just rasterised a little
    coarser.
    """
    if dest_w <= 0 or dest_h <= 0:
        return (0, 0)
    pixels = dest_w * dest_h
    if pixels <= max_pixels:
        return (dest_w, dest_h)
    factor = (max_pixels / pixels) ** 0.5
    return (max(1, int(dest_w * factor)), max(1, int(dest_h * factor)))


def render_page(pdf: pymupdf.Document, index: int, width: int, height: int):
    """One page of ``pdf`` as a bitmap of about ``width`` x ``height`` pixels.

    PyMuPDF rasterises at this size, so the page is antialiased by the PDF
    engine; GDI only ever stretches a bitmap that was capped for memory.
    """
    from PIL import Image

    page = pdf[index]
    rect = page.rect                       # the visible box, rotation applied
    zoom_x = width / rect.width if rect.width else 1.0
    zoom_y = height / rect.height if rect.height else 1.0
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom_x, zoom_y), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def draw_bitmap(hdc: int, image, x: int, y: int,
                width: int | None = None, height: int | None = None) -> None:
    """Paint ``image`` onto a device context, top-left at ``x, y``.

    ``width``/``height`` are the size to print at; when they differ from the
    bitmap's own size GDI stretches it, so a bitmap that was rasterised
    coarser for memory still fills the page.  Pillow's ``ImageWin`` owns the
    DIB, so there is no bitmap plumbing here.
    """
    from PIL import ImageWin

    width = image.width if width is None else width
    height = image.height if height is None else height
    if (width, height) != (image.width, image.height):
        # HALFTONE interpolates; the default mode would print it blocky.
        gdi32, _, _ = _api()
        gdi32.SetStretchBltMode(hdc, HALFTONE)
    ImageWin.Dib(image).draw(hdc, (x, y, x + width, y + height))


# --------------------------------------------------------------------------
# the Windows Print dialog
# --------------------------------------------------------------------------
def _owner_hwnd(parent) -> int:
    """The window that owns the dialog: an HWND, or a Tk widget's."""
    if parent is None:
        return 0
    if isinstance(parent, int):
        return parent
    try:
        return int(parent.winfo_id())
    except Exception:
        return 0


def _printer_name(devnames: int) -> str:
    """The printer the user chose, read out of the dialog's ``DEVNAMES``."""
    if not devnames:
        return ""
    _, _, kernel32 = _api()
    base = kernel32.GlobalLock(devnames)
    if not base:
        return ""
    try:
        names = _DEVNAMES.from_address(base)
        if not names.wDeviceOffset:
            return ""
        # the offsets count characters, not bytes
        return ctypes.wstring_at(base + names.wDeviceOffset
                                 * ctypes.sizeof(ctypes.c_wchar))
    except Exception:
        return ""
    finally:
        kernel32.GlobalUnlock(devnames)


class _Printer:
    """The printer Windows handed us: a device context and the dialog's answers.

    Windows allocated the context and the two name blocks; :meth:`close`
    gives them back.
    """

    def __init__(self, hdc: int, flags: int, first: int, last: int,
                 name: str, handles: tuple[int, ...]):
        self.hdc = hdc
        self.flags = flags
        self.first = first
        self.last = last
        self.name = name
        self._handles = handles

    def paper(self) -> tuple[int, int, int, int]:
        """``(printable width, printable height, dpi x, dpi y)`` in pixels."""
        gdi32, _, _ = _api()
        hdc = self.hdc
        return (gdi32.GetDeviceCaps(hdc, HORZRES),
                gdi32.GetDeviceCaps(hdc, VERTRES),
                gdi32.GetDeviceCaps(hdc, LOGPIXELSX),
                gdi32.GetDeviceCaps(hdc, LOGPIXELSY))

    def close(self) -> None:
        gdi32, _, kernel32 = _api()
        if self.hdc:
            gdi32.DeleteDC(self.hdc)
            self.hdc = 0
        for handle in self._handles:
            if handle:
                kernel32.GlobalFree(handle)
        self._handles = ()


def ask_windows(parent=None, page_count: int = 1,
                show_dialog: bool = True) -> _Printer | None:
    """Show the Windows Print dialog and return the chosen printer.

    Returns ``None`` when the user cancels.  With ``show_dialog=False`` the
    default printer is used without asking - which is how the tests exercise
    this path without a dialog to click.
    """
    _windows_only()
    gdi32, comdlg32, kernel32 = _api()

    pd = _PRINTDLGW()
    pd.lStructSize = ctypes.sizeof(_PRINTDLGW)
    pd.hwndOwner = _owner_hwnd(parent)
    pd.Flags = (PD_RETURNDC | PD_USEDEVMODECOPIESANDCOLLATE
                | PD_NOSELECTION | PD_HIDEPRINTTOFILE)
    if not show_dialog:
        pd.Flags |= PD_RETURNDEFAULT
    pd.nMinPage = 1
    pd.nMaxPage = max(1, min(page_count, 0xFFFF))
    pd.nFromPage = 1
    pd.nToPage = max(1, min(page_count, 0xFFFF))

    if not comdlg32.PrintDlgW(ctypes.byref(pd)):
        code = comdlg32.CommDlgExtendedError()
        if code == 0:
            return None                     # the user pressed Cancel
        if code == PDERR_NODEFAULTPRINTER:
            raise PrintError(
                "Windows does not have a printer set up.\n\n"
                "Add one in Settings ▸ Printers & scanners, then try again.")
        raise PrintError(
            "Windows could not open the print dialog "
            f"(error 0x{code:04X}).\n\n"
            "Check that a printer is installed and switched on, then try again.")

    if not pd.hDC:
        _release(pd)
        raise PrintError(
            "Windows did not hand back a printer to print on.\n\n"
            "The printer driver may be missing or out of date.")

    return _Printer(hdc=pd.hDC, flags=pd.Flags, first=pd.nFromPage,
                    last=pd.nToPage, name=_printer_name(pd.hDevNames),
                    handles=(pd.hDevMode or 0, pd.hDevNames or 0))


def _release(pd: _PRINTDLGW) -> None:
    """Give back what the dialog allocated when we cannot use it."""
    _, _, kernel32 = _api()
    for handle in (pd.hDevMode, pd.hDevNames):
        if handle:
            kernel32.GlobalFree(handle)


# --------------------------------------------------------------------------
# the print job
# --------------------------------------------------------------------------
def _flatten(doc) -> str:
    """The document with every edit burned in, as a temporary file.

    This is the same export Save uses, so what comes out of the printer is
    what would have been written to disk.
    """
    fd, path = tempfile.mkstemp(prefix="pdfsign_print_", suffix=".pdf")
    os.close(fd)
    try:
        doc.export(path)
    except Exception:
        _remove(path)
        raise
    return path


def _remove(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _send(printer: _Printer, doc, pages: list[int], job_name: str) -> None:
    """Rasterise ``pages`` of the flattened document and spool them."""
    gdi32, _, _ = _api()
    hdc = printer.hdc
    area_w, area_h, dpi_x, dpi_y = printer.paper()
    if area_w <= 0 or area_h <= 0 or dpi_x <= 0 or dpi_y <= 0:
        raise PrintError(
            "The printer did not report a printable page.\n\n"
            "Its driver may need reinstalling.")

    path = _flatten(doc)
    try:
        pdf = pymupdf.open(path)
        try:
            info = _DOCINFOW()
            info.cbSize = ctypes.sizeof(_DOCINFOW)
            info.lpszDocName = job_name
            if gdi32.StartDocW(hdc, ctypes.byref(info)) <= 0:
                raise PrintError(
                    "Windows would not start the print job.\n\n"
                    "The printer may be switched off, out of paper, or "
                    "busy with another job.")
            try:
                for index in pages:
                    if gdi32.StartPage(hdc) <= 0:
                        raise PrintError(
                            f"Windows refused page {index + 1}.\n\n"
                            "The printer may be out of paper or switched off.")
                    try:
                        rect = pdf[index].rect
                        x, y, w, h = fit_on_paper(rect.width, rect.height,
                                                  area_w, area_h,
                                                  dpi_x, dpi_y)
                        bw, bh = bitmap_size(w, h)
                        image = render_page(pdf, index, bw, bh)
                        draw_bitmap(hdc, image, x, y, w, h)
                    finally:
                        gdi32.EndPage(hdc)
            except Exception:
                gdi32.AbortDoc(hdc)           # do not leave half a job queued
                raise
            gdi32.EndDoc(hdc)
        finally:
            pdf.close()
    finally:
        _remove(path)


def print_document(doc, parent=None, show_dialog: bool = True) -> PrintJob | None:
    """Print ``doc`` - edits, page turns and all - through Windows.

    ``parent`` is the window that owns the Print dialog (a Tk widget or an
    HWND).  Returns a :class:`PrintJob` describing what was sent, or ``None``
    if the user cancelled the dialog.
    """
    _windows_only()

    page_count = doc.page_count
    if page_count <= 0:
        raise PrintError("This PDF has no pages to print.")

    printer = ask_windows(parent, page_count, show_dialog=show_dialog)
    if printer is None:
        return None
    try:
        pages = pages_to_print(printer.flags, printer.first, printer.last,
                               page_count)
        if not pages:
            raise PrintError("No pages were selected to print.")
        job_name = f"PDF Sign & Fill - {os.path.basename(doc.path)}"
        _send(printer, doc, pages, job_name)
    finally:
        printer.close()
    return PrintJob(printer=printer.name or "the printer", pages=pages)
