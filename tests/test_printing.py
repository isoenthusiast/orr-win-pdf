"""Printing tests:  python -m unittest discover -s tests -v

Nothing here puts ink on paper.  The Windows Print dialog is exercised with
``PD_RETURNDEFAULT`` (the same call, minus the dialog), the GDI drawing path
is exercised against an off-screen bitmap, and the page maths is tested on its
own - so the suite stays green on a machine with no printer at all.
"""
from __future__ import annotations

import ctypes
import os
import sys
import tempfile
import unittest
from ctypes import wintypes

import pymupdf

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pdfedit import printing  # noqa: E402
from pdfedit.engine import PdfDocument  # noqa: E402


def make_pdf(path, pages=1):
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((56, 80), f"Page {i + 1}", fontsize=20)
    doc.save(path)
    doc.close()
    return path


class PageRangeTest(unittest.TestCase):
    """Which pages the dialog's answer means."""

    def test_all_pages_when_the_pages_radio_is_not_used(self):
        self.assertEqual(printing.pages_to_print(0, 1, 1, 3), [0, 1, 2])

    def test_a_range_is_one_based_and_inclusive(self):
        flags = printing.PD_PAGENUMS
        self.assertEqual(printing.pages_to_print(flags, 2, 3, 5), [1, 2])
        self.assertEqual(printing.pages_to_print(flags, 1, 1, 5), [0])

    def test_a_range_beyond_the_document_is_clamped(self):
        flags = printing.PD_PAGENUMS
        self.assertEqual(printing.pages_to_print(flags, 0, 99, 2), [0, 1])
        self.assertEqual(printing.pages_to_print(flags, 4, 9, 2), [1])

    def test_a_backwards_range_still_prints_one_page(self):
        flags = printing.PD_PAGENUMS
        self.assertEqual(printing.pages_to_print(flags, 3, 1, 5), [2])

    def test_an_empty_document_prints_nothing(self):
        self.assertEqual(printing.pages_to_print(0, 1, 1, 0), [])
        self.assertEqual(printing.pages_to_print(printing.PD_PAGENUMS, 1, 1, 0),
                         [])


class FitOnPaperTest(unittest.TestCase):
    """Where a page lands on the paper, in device pixels."""

    def test_a_page_that_fits_is_printed_at_its_real_size(self):
        # 200 pt square at 300 dpi is 833 px, well inside a 2400 x 3200 area
        x, y, w, h = printing.fit_on_paper(200, 200, 2400, 3200, 300, 300)
        self.assertAlmostEqual(w, 833, delta=2)
        self.assertAlmostEqual(h, 833, delta=2)

    def test_a_page_that_does_not_fit_is_shrunk_keeping_its_shape(self):
        # A4 (595 x 842) onto a small 600 x 600 px area at 72 dpi
        x, y, w, h = printing.fit_on_paper(595, 842, 600, 600, 72, 72)
        self.assertLessEqual(w, 600)
        self.assertLessEqual(h, 600)
        self.assertAlmostEqual(w / h, 595 / 842, delta=0.01)

    def test_the_page_is_centred(self):
        x, y, w, h = printing.fit_on_paper(200, 200, 2400, 3200, 300, 300)
        self.assertEqual(x, (2400 - w) // 2)
        self.assertEqual(y, (3200 - h) // 2)

    def test_the_printed_size_is_never_reduced_to_save_memory(self):
        # A4 at 600 dpi is ~35 megapixels, far past the bitmap budget - but
        # the page must still be printed at its real size, not shrunk.
        x, y, w, h = printing.fit_on_paper(595, 842, 4960, 7016, 600, 600)
        self.assertGreater(w, 4900)
        self.assertGreater(h, 6900)
        self.assertAlmostEqual(w / h, 595 / 842, delta=0.01)

    def test_a_nonsense_page_or_paper_yields_nothing(self):
        self.assertEqual(printing.fit_on_paper(0, 0, 100, 100, 72, 72),
                         (0, 0, 0, 0))
        self.assertEqual(printing.fit_on_paper(595, 842, 0, 0, 72, 72),
                         (0, 0, 0, 0))


class BitmapSizeTest(unittest.TestCase):
    """How many pixels to rasterise for a destination on the paper."""

    def test_a_small_destination_is_rasterised_exactly(self):
        self.assertEqual(printing.bitmap_size(800, 600), (800, 600))

    def test_a_huge_destination_is_rasterised_coarser_but_keeps_its_shape(self):
        w, h = printing.bitmap_size(4961, 7016)
        self.assertLessEqual(w * h, printing.MAX_PIXELS)
        self.assertAlmostEqual(w / h, 4961 / 7016, delta=0.01)

    def test_nothing_comes_from_nothing(self):
        self.assertEqual(printing.bitmap_size(0, 100), (0, 0))
        self.assertEqual(printing.bitmap_size(100, 0), (0, 0))


class RenderTest(unittest.TestCase):
    """A page rasterised at the size the printer asked for."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pdfedit_print_")
        cls.pdf_path = make_pdf(os.path.join(cls.tmp, "doc.pdf"), pages=2)

    def test_the_bitmap_comes_out_at_the_requested_size(self):
        pdf = pymupdf.open(self.pdf_path)
        try:
            image = printing.render_page(pdf, 0, 595, 842)
            self.assertEqual(image.size, (595, 842))
            self.assertEqual(image.mode, "RGB")
        finally:
            pdf.close()

    def test_the_page_keeps_its_shape_when_the_size_is_odd(self):
        pdf = pymupdf.open(self.pdf_path)
        try:
            image = printing.render_page(pdf, 1, 300, 900)
            self.assertAlmostEqual(image.width / image.height, 300 / 900,
                                   delta=0.02)
        finally:
            pdf.close()


class FlattenTest(unittest.TestCase):
    """What goes to the printer is what Save would have written."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pdfedit_flatten_")
        self.src = make_pdf(os.path.join(self.tmp, "form.pdf"))
        with open(self.src, "rb") as fh:
            self.before = fh.read()

    def test_the_print_copy_carries_the_edits(self):
        doc = PdfDocument(self.src)
        doc.add_text(0, 100, 300, "Signed by Ed", size=14)
        path = printing._flatten(doc)
        try:
            self.assertTrue(os.path.exists(path))
            printed = pymupdf.open(path)
            try:
                self.assertIn("Signed by Ed", printed[0].get_text())
            finally:
                printed.close()
        finally:
            os.remove(path)
            doc.close()

    def test_the_file_the_user_opened_is_not_touched(self):
        doc = PdfDocument(self.src)
        doc.add_text(0, 100, 300, "Signed by Ed", size=14)
        path = printing._flatten(doc)
        try:
            with open(self.src, "rb") as fh:
                self.assertEqual(fh.read(), self.before)
        finally:
            os.remove(path)
            doc.close()

    def test_a_turned_page_is_turned_on_paper_too(self):
        doc = PdfDocument(self.src)
        doc.rotate_page(0, 90)
        path = printing._flatten(doc)
        try:
            printed = pymupdf.open(path)
            try:
                rect = printed[0].rect
                self.assertGreater(rect.width, rect.height,
                                   "a page turned a quarter turn is landscape")
            finally:
                printed.close()
        finally:
            os.remove(path)
            doc.close()


@unittest.skipUnless(sys.platform.startswith("win"), "Windows only")
class WindowsPrintTest(unittest.TestCase):
    """The real Windows calls - but never a real print job."""

    @classmethod
    def setUpClass(cls):
        cls.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        cls.user32 = ctypes.WinDLL("user32", use_last_error=True)
        cls.gdi32.CreateDCW.restype = wintypes.HDC
        cls.gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        cls.gdi32.CreateCompatibleDC.restype = wintypes.HDC
        cls.gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int,
                                                    ctypes.c_int]
        cls.gdi32.CreateCompatibleBitmap.restype = wintypes.HANDLE
        cls.gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        cls.gdi32.SelectObject.restype = wintypes.HANDLE
        cls.gdi32.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        cls.gdi32.GetPixel.restype = wintypes.DWORD
        cls.gdi32.DeleteDC.argtypes = [wintypes.HDC]
        cls.gdi32.DeleteObject.argtypes = [wintypes.HANDLE]

    def _offscreen(self, width, height):
        """A bitmap nobody can see, to draw on instead of a printer."""
        screen = self.gdi32.CreateDCW("DISPLAY", None, None, None)
        if not screen:
            self.skipTest("no display device context available")
        mem = self.gdi32.CreateCompatibleDC(screen)
        bitmap = self.gdi32.CreateCompatibleBitmap(screen, width, height)
        self.gdi32.SelectObject(mem, bitmap)
        self.gdi32.DeleteDC(screen)
        return mem, bitmap

    def test_a_bitmap_reaches_a_windows_device_context(self):
        from PIL import Image

        mem, bitmap = self._offscreen(64, 64)
        try:
            black = Image.new("RGB", (40, 40), (0, 0, 0))
            white = Image.new("RGB", (40, 40), (255, 255, 255))
            printing.draw_bitmap(mem, black, 0, 0)
            printing.draw_bitmap(mem, white, 40, 40)
            self.assertEqual(self.gdi32.GetPixel(mem, 10, 10), 0x000000)
            self.assertEqual(self.gdi32.GetPixel(mem, 50, 50), 0xFFFFFF)
        finally:
            self.gdi32.DeleteDC(mem)
            self.gdi32.DeleteObject(bitmap)

    def test_a_coarser_bitmap_is_stretched_onto_the_whole_page(self):
        """The memory cap must not make the page print smaller."""
        from PIL import Image

        mem, bitmap = self._offscreen(120, 120)
        try:
            # a fresh GDI bitmap is not white, so lay down a known background
            printing.draw_bitmap(mem, Image.new("RGB", (120, 120),
                                                (255, 255, 255)), 0, 0)
            black = Image.new("RGB", (30, 30), (0, 0, 0))
            printing.draw_bitmap(mem, black, 10, 10, 100, 100)
            self.assertEqual(self.gdi32.GetPixel(mem, 15, 15), 0x000000)
            self.assertEqual(self.gdi32.GetPixel(mem, 100, 100), 0x000000,
                             "the stretched bitmap must reach the far corner")
            self.assertEqual(self.gdi32.GetPixel(mem, 5, 5), 0xFFFFFF,
                             "nothing may be painted outside the destination")
        finally:
            self.gdi32.DeleteDC(mem)
            self.gdi32.DeleteObject(bitmap)

    def test_windows_hands_back_the_default_printer_without_a_dialog(self):
        try:
            printer = printing.ask_windows(page_count=3, show_dialog=False)
        except printing.PrintError as exc:
            self.skipTest(f"no usable printer on this machine: {exc}")
        try:
            self.assertIsNotNone(printer)
            self.assertTrue(printer.hdc)
            area_w, area_h, dpi_x, dpi_y = printer.paper()
            self.assertGreater(area_w, 0)
            self.assertGreater(area_h, 0)
            self.assertGreater(dpi_x, 0)
            self.assertGreater(dpi_y, 0)
        finally:
            printer.close()
        self.assertEqual(printer.hdc, 0, "the device context was not released")

    def test_a_document_without_pages_is_refused_before_any_dialog(self):
        class NoPages:
            page_count = 0

        with self.assertRaises(printing.PrintError):
            printing.print_document(NoPages(), show_dialog=False)

    def test_printing_is_refused_off_windows(self):
        original = sys.platform
        try:
            sys.platform = "linux"
            with self.assertRaises(printing.PrintError):
                printing.print_document(object())
        finally:
            sys.platform = original

    def test_a_whole_job_reaches_the_spooler_and_prints_at_true_size(self):
        """StartDoc, every page, EndDoc - against a printer that writes a file.

        Uses Windows' built-in "Microsoft Print to PDF" driver with the output
        named up front, so the job is real, no dialog appears and no paper is
        used.  This is the test that catches a page printed at the wrong size
        or in the wrong place, which nothing else can see.
        """
        import time

        from PIL import Image

        name = "Microsoft Print to PDF"
        self.gdi32.CreateDCW.restype = wintypes.HDC
        self.gdi32.CreateDCW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR,
                                         wintypes.LPCWSTR, ctypes.c_void_p]
        hdc = self.gdi32.CreateDCW("WINSPOOL", name, None, None)
        if not hdc:
            self.skipTest(f'"{name}" is not installed on this machine')

        tmp = tempfile.mkdtemp(prefix="pdfedit_spool_")
        src = make_pdf(os.path.join(tmp, "form.pdf"), pages=2)
        out = os.path.join(tmp, "spooled.pdf")
        doc = PdfDocument(src)
        doc.add_text(0, 100, 400, "Signed by Ed", size=18)

        # the app lets Windows ask where a file goes; here it is named up front
        original_docinfo = printing._DOCINFOW
        original_api = printing._API

        class DocInfoWithOutput(original_docinfo):
            def __init__(self):
                super().__init__()
                self.lpszOutput = out

        printing._DOCINFOW = DocInfoWithOutput
        printing._API = None               # rebind StartDocW to the subclass
        printer = printing._Printer(hdc=hdc, flags=0, first=1, last=2,
                                    name=name, handles=())
        try:
            printing._send(printer, doc, [0, 1], "test job")
        finally:
            printer.close()
            doc.close()
            printing._DOCINFOW = original_docinfo
            printing._API = original_api

        for _ in range(60):                # the spooler writes in its own time
            if os.path.exists(out) and os.path.getsize(out) > 0:
                time.sleep(1.0)
                break
            time.sleep(0.5)
        self.assertTrue(os.path.exists(out), "the spooler produced no file")

        printed = pymupdf.open(out)
        try:
            self.assertEqual(printed.page_count, 2)
            pix = printed[0].get_pixmap(alpha=False)
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            self.assertAlmostEqual(image.width / image.height, 595 / 842,
                                   delta=0.02)
            ink = image.convert("L").point(lambda v: 255 if v < 200 else 0)
            left, top, right, bottom = ink.getbbox()
            # the heading sits at (56, 62)-(130, 80) on the page: if the page
            # were printed shrunk or shifted, the ink would start elsewhere
            self.assertLess(left, 80, "the page is not printed at its real size")
            self.assertLess(top, 90, "the page is not printed at its real size")
            self.assertGreater(bottom, 350, "the added text is missing")
        finally:
            printed.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
