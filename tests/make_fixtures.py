#!/usr/bin/env python3
"""make_fixtures.py -- synthetic PDF fixtures with known ground truth.

Contains a minimal, dependency-free PDF *writer* (catalog / pages / page / font /
content-stream objects, classic xref table, Helvetica + Times-Roman base-14 fonts,
WinAnsiEncoding, ``BT/Tf/Td/Tj/TJ/ET``, ``m/l/S/re/f``, ``q/Q``, ``cm`` and optional
FlateDecode via zlib) and a generator for the six fixtures used by ``selftest.py``
and ``bench.py``.

Every fixture is written as ``<out>/<name>.pdf`` next to ``<out>/<name>.truth.json``
holding the ground truth.  Output is deterministic (fixed seeds), no third-party
imports are used by the writer.

Usage::

    python submission/tests/make_fixtures.py [--out DIR] [--only NAME ...]
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
import zlib
from pathlib import Path

PAGE_W = 612.0            # US Letter, points
PAGE_H = 792.0
MARGIN = 72.0
COL_GAP = 12.0
COL_W = (PAGE_W - 2 * MARGIN - COL_GAP) / 2.0     # 228
COL_LEFT = MARGIN                                  # 72
COL_RIGHT = MARGIN + COL_W + COL_GAP               # 312
BODY_SIZE = 10.0
LEADING = 12.0
HEADER_TEXT = "Reading01 Workshop on Document Parsing"

# Helvetica advance widths / 1000 for ASCII 32..126 (Adobe AFM).
HELV_W = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]

# Glyphs that WinAnsiEncoding cannot address; mapped to codes 128.. in a
# /Differences encoding on a base-14 Helvetica font (see PDFWriter.add_font).
SYMBOL_GLYPHS = [
    ("\u2212", "minus"), ("\u2264", "lessequal"), ("\u2265", "greaterequal"),
    ("\u2248", "approxequal"), ("\u2260", "notequal"), ("\u2211", "summation"),
    ("\u222b", "integral"), ("\u03b1", "alpha"), ("\u03b2", "beta"),
    ("\u03b3", "gamma"), ("\u03b4", "delta"), ("\u03b8", "theta"),
    ("\u03bb", "lambda"), ("\u03bc", "mu"), ("\u03c0", "pi"),
    ("\u03c3", "sigma"), ("\u03c9", "omega"), ("\u2202", "partialdiff"),
    ("\u2207", "nabla"), ("\u221e", "infinity"), ("\u00d7", "multiply"),
    ("\u22c5", "dotmath"), ("\u2192", "arrowright"), ("\u2208", "element"),
    ("\u221a", "radical"), ("\u00b1", "plusminus"), ("\u03c6", "phi"),
    ("\u03c1", "rho"), ("\u03b7", "eta"), ("\u03c4", "tau"),
]
SYM_CODE = {ch: 128 + index for index, (ch, _name) in enumerate(SYMBOL_GLYPHS)}
SYM_DIFFERENCES = [(128 + index, name) for index, (_ch, name) in enumerate(SYMBOL_GLYPHS)]


# --------------------------------------------------------------------------------------
# measurement / string encoding
# --------------------------------------------------------------------------------------
def char_width(ch: str) -> float:
    if 32 <= ord(ch) <= 126:
        return float(HELV_W[ord(ch) - 32])
    if ch in SYM_CODE:
        return 600.0
    return 500.0


def text_width(text: str, size: float) -> float:
    return sum(char_width(ch) for ch in text) * size / 1000.0


def wrap_text(text: str, width: float, size: float) -> list[str]:
    """Greedy word wrap using the embedded Helvetica metrics."""
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = word if not current else current + " " + word
        if text_width(candidate, size) <= width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def encode_text(text: str, font: str) -> bytes:
    """Encode a unicode string into the single-byte code space of ``font``."""
    out = bytearray()
    for ch in text:
        if font == "F4" and ch in SYM_CODE:
            out.append(SYM_CODE[ch])
        elif 32 <= ord(ch) <= 126:
            out.append(ord(ch))
        elif 160 <= ord(ch) <= 255:
            out.append(ord(ch))
        else:
            out.append(ord("?"))
    return bytes(out)


def pdf_literal(raw: bytes) -> str:
    """Escape bytes for a PDF literal string token (``(...)``)."""
    pieces: list[str] = []
    for byte in raw:
        if byte in (0x28, 0x29, 0x5C):            # ( ) backslash
            pieces.append("\\" + chr(byte))
        elif byte < 32 or byte >= 127:
            pieces.append("\\%03o" % byte)
        else:
            pieces.append(chr(byte))
    return "".join(pieces)


# --------------------------------------------------------------------------------------
# PDF writer
# --------------------------------------------------------------------------------------
class PDFWriter:
    """Tiny classic-xref PDF writer (objects are numbered from 1)."""

    def __init__(self) -> None:
        self._objects: list[bytes] = [
            b"<< /Type /Catalog /Pages 2 0 R >>",   # object 1
            b"",                                     # object 2 (pages tree, filled later)
        ]
        self._fonts: list[tuple[str, int]] = []
        self._xobjects: list[tuple[str, int]] = []
        self._pages: list[dict] = []

    # -- object helpers ---------------------------------------------------
    def _add(self, data: bytes) -> int:
        self._objects.append(data)
        return len(self._objects)

    def _set(self, number: int, data: bytes) -> None:
        self._objects[number - 1] = data

    def _add_stream(self, raw: bytes, extra: bytes = b"") -> int:
        head = b"<< /Length " + str(len(raw)).encode() + extra + b" >>"
        return self._add(head + b"\nstream\n" + raw + b"\nendstream")

    # -- resources --------------------------------------------------------
    def add_font(self, resource: str, base_font: str,
                 differences: list[tuple[int, str]] | None = None) -> int:
        if differences:
            array = " ".join("%d /%s" % (code, name) for code, name in differences)
            encoding = ("<< /Type /Encoding /BaseEncoding /WinAnsiEncoding "
                        "/Differences [" + array + "] >>").encode()
        else:
            encoding = b"/WinAnsiEncoding"
        obj = self._add(b"<< /Type /Font /Subtype /Type1 /BaseFont /" +
                        base_font.encode() + b" /Encoding " + encoding + b" >>")
        self._fonts.append((resource, obj))
        return obj

    def add_gray_image(self, resource: str, pixels: bytes, width: int, height: int) -> int:
        extra = (" /Type /XObject /Subtype /Image /Width %d /Height %d"
                 " /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode"
                 % (width, height)).encode()
        obj = self._add_stream(zlib.compress(pixels, 9), extra)
        self._xobjects.append((resource, obj))
        return obj

    def add_page(self, content: bytes, width: float = PAGE_W, height: float = PAGE_H,
                 rotate: int = 0) -> None:
        stream = self._add_stream(zlib.compress(content, 9), b" /Filter /FlateDecode")
        self._pages.append({"content": stream, "w": width, "h": height, "rotate": rotate})

    # -- serialisation ----------------------------------------------------
    def _resource_dict(self) -> bytes:
        fonts = " ".join("/%s %d 0 R" % (name, num) for name, num in self._fonts)
        xobjects = " ".join("/%s %d 0 R" % (name, num) for name, num in self._xobjects)
        parts = [b"<<"]
        if fonts:
            parts.append(b" /Font << " + fonts.encode() + b" >>")
        if xobjects:
            parts.append(b" /XObject << " + xobjects.encode() + b" >>")
        parts.append(b" >>")
        return b"".join(parts)

    def to_bytes(self) -> bytes:
        resources = self._resource_dict()
        page_numbers: list[int] = []
        for page in self._pages:
            body = ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %g %g]"
                    % (page["w"], page["h"])).encode()
            body += b" /Resources " + resources
            body += (" /Contents %d 0 R" % page["content"]).encode()
            if page["rotate"]:
                body += (" /Rotate %d" % page["rotate"]).encode()
            body += b" >>"
            page_numbers.append(self._add(body))
        kids = " ".join("%d 0 R" % number for number in page_numbers)
        self._set(2, ("<< /Type /Pages /Kids [" + kids + "] /Count %d >>"
                      % len(page_numbers)).encode())
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0] * (len(self._objects) + 1)
        for number, data in enumerate(self._objects, start=1):
            offsets[number] = len(out)
            out += str(number).encode() + b" 0 obj\n" + data + b"\nendobj\n"
        xref_at = len(out)
        size = len(self._objects) + 1
        out += b"xref\n0 " + str(size).encode() + b"\n0000000000 65535 f \n"
        for number in range(1, size):
            out += ("%010d 00000 n \n" % offsets[number]).encode()
        out += (b"trailer\n<< /Size " + str(size).encode() + b" /Root 1 0 R >>\n"
                b"startxref\n" + str(xref_at).encode() + b"\n%%EOF\n")
        return bytes(out)

    def write(self, path: Path) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = self.to_bytes()
        path.write_bytes(data)
        return len(data)


class Content:
    """Content-stream builder using top-left origin y coordinates."""

    def __init__(self, height: float = PAGE_H) -> None:
        self.height = height
        self.parts: list[str] = []

    # y conversions ------------------------------------------------------
    def _baseline(self, y_top: float, size: float) -> float:
        return self.height - (y_top + 0.75 * size)

    def _y(self, y_top: float) -> float:
        return self.height - y_top

    # text ---------------------------------------------------------------
    def text(self, x: float, y_top: float, text: str, size: float = BODY_SIZE,
             font: str = "F1") -> None:
        if not text:
            return
        if font != "F4" and any(ch in SYM_CODE for ch in text):
            font = "F4"
        literal = pdf_literal(encode_text(text, font))
        self.parts.append(
            "BT /%s %g Tf 1 0 0 1 %.2f %.2f Tm (%s) Tj ET"
            % (font, size, x, self._baseline(y_top, size), literal))

    def text_centered(self, y_top: float, text: str, size: float = BODY_SIZE,
                      font: str = "F1") -> None:
        self.text((PAGE_W - text_width(text, size)) / 2.0, y_top, text, size, font)

    def block(self, x: float, y_top: float, text: str, width: float,
              size: float = BODY_SIZE, font: str = "F1",
              leading: float = LEADING) -> float:
        y = y_top
        for line in wrap_text(text, width, size):
            self.text(x, y, line, size, font)
            y += leading
        return y

    def script_runs(self, y_top: float, items: list[tuple[str, float, float]],
                    size: float = 12.0, font: str = "F4",
                    align: str = "center") -> float:
        """Draw a run sequence; items are ``(text, size_delta, y_offset)``.

        ``y_offset`` > 0 moves a run down (subscript), < 0 moves it up.
        Returns the total width used.
        """
        total = sum(text_width(text, size + delta) for text, delta, _dy in items)
        x = (PAGE_W - total) / 2.0 if align == "center" else 0.0
        ops = ["BT"]
        cursor = x
        for text, delta, dy in items:
            font_size = size + delta
            literal = pdf_literal(encode_text(text, font))
            ops.append("/%s %g Tf 1 0 0 1 %.2f %.2f Tm (%s) Tj"
                       % (font, font_size, cursor,
                          self._baseline(y_top + dy, font_size), literal))
            cursor += text_width(text, font_size)
        ops.append("ET")
        self.parts.append(" ".join(ops))
        return total

    def equation(self, y_top: float, items: list[tuple[str, float, float]],
                 number: str, size: float = 12.0) -> float:
        """Centred display equation with its number at the right margin."""
        self.script_runs(y_top, items, size=size, font="F4")
        number_x = PAGE_W - MARGIN - text_width(number, size)
        self.text(number_x, y_top, number, size, "F4")
        return number_x

    # graphics -----------------------------------------------------------
    def line(self, x0: float, y0: float, x1: float, y1: float,
             width: float = 0.7) -> None:
        self.parts.append("%g w %.2f %.2f m %.2f %.2f l S"
                          % (width, x0, self._y(y0), x1, self._y(y1)))

    def hline(self, x0: float, x1: float, y: float, width: float = 0.7) -> None:
        self.line(x0, y, x1, y, width)

    def vline(self, x: float, y0: float, y1: float, width: float = 0.7) -> None:
        self.line(x, y0, x, y1, width)

    def rect(self, x: float, y_top: float, width: float, height: float,
             fill: bool = True, gray: float = 0.85, stroke: bool = False) -> None:
        ops = ["q", "%g g" % gray, "%.2f %.2f %.2f %.2f re"
               % (x, self._y(y_top + height), width, height)]
        ops.append("B" if (fill and stroke) else ("f" if fill else "S"))
        ops.append("Q")
        self.parts.append(" ".join(ops))

    def image(self, resource: str, x: float, y_top: float, width: float,
              height: float) -> None:
        self.parts.append("q %.2f 0 0 %.2f %.2f %.2f cm /%s Do Q"
                          % (width, height, x, self._y(y_top + height), resource))

    def raw(self, operator: str) -> None:
        self.parts.append(operator)

    def data(self) -> bytes:
        return ("\n".join(self.parts) + "\n").encode("latin-1", "replace")


# --------------------------------------------------------------------------------------
# deterministic prose
# --------------------------------------------------------------------------------------
VOCAB = (
    "retrieval document parser layout column anchor evidence table formula section "
    "baseline method result metric model token span reading order gutter paragraph "
    "heading reference figure caption experiment dataset annotation embedding encoder "
    "decoder attention query corpus benchmark evaluation accuracy latency precision "
    "recall threshold segment hierarchy structure validation coverage symbol number"
).split()


def make_paragraph(rng: random.Random, sentences: int = 4) -> str:
    chunks: list[str] = []
    for _ in range(sentences):
        words = [rng.choice(VOCAB) for _ in range(rng.randint(9, 16))]
        words[0] = words[0].capitalize()
        chunks.append(" ".join(words) + ".")
    return " ".join(chunks)


def new_writer() -> tuple[PDFWriter, dict[str, str]]:
    writer = PDFWriter()
    writer.add_font("F1", "Helvetica")
    writer.add_font("F2", "Helvetica-Bold")
    writer.add_font("F3", "Times-Roman")
    writer.add_font("F4", "Helvetica", SYM_DIFFERENCES)
    return writer, {"F1": "F1", "F2": "F2", "F3": "F3", "F4": "F4"}


def chrome(content: Content, page_no: int) -> None:
    """Running header and page-number footer."""
    content.text(MARGIN, 30, HEADER_TEXT, 9, "F3")
    content.text_centered(757, "Page %d" % page_no, 9, "F1")



def paragraph_items(x: float, y_top: float, text: str, width: float,
                    size: float = BODY_SIZE, font: str = "F1",
                    leading: float = LEADING) -> tuple[list[dict], float]:
    """Wrap a paragraph into positioned text items without painting them yet."""
    items: list[dict] = []
    y = y_top
    for line in wrap_text(text, width, size):
        items.append({"x": x, "y": y, "text": line, "size": size, "font": font})
        y += leading
    return items, y


def paint_by_position(content: Content, items: list[dict]) -> None:
    """Paint text items in visual top-to-bottom / left-to-right order.

    A generator that emits columns row by row (the content stream interleaves the
    columns) exercises reading-order reconstruction: the *paint order* is not the
    reading order, only the geometry is.
    """
    for item in sorted(items, key=lambda it: (round(it["y"], 2), it["x"])):
        content.text(item["x"], item["y"], item["text"], item["size"], item["font"])


def head_words(text: str, count: int = 10) -> str:
    return " ".join(text.split()[:count])


# --------------------------------------------------------------------------------------
# fixture 1: two_column.pdf
# --------------------------------------------------------------------------------------
TITLE_TWO_COL = "Reading Order in Two Column Documents"
AUTHORS_TWO_COL = "Ada Lovelace and Grace Hopper"
AFFIL_TWO_COL = "Institute for Document Analysis, Example University"
ABSTRACT_TWO_COL = (
    "Two column academic PDFs interleave body text, wide tables and display equations. "
    "We describe a deterministic fixture generator together with a parser that recovers "
    "columns, ruled tables, numbered formulas and captions with verifiable evidence "
    "anchors instead of guessing."
)
TABLE_TWO_COL = [
    ["Method", "Accuracy", "Latency"],
    ["Baseline", "81.2", "12.4"],
    ["Ours", "84.7", "9.8"],
]
CAPTION_TABLE_1 = "Table 1: Results of the baseline comparison on the held out split."
CAPTION_FIGURE_1 = "Figure 1: Architecture of the proposed parsing pipeline."


def build_two_column() -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    rng = random.Random(20261130)

    # ---- page 1 -------------------------------------------------------------------
    page1 = Content()
    chrome(page1, 1)
    page1.text_centered(95, TITLE_TWO_COL, 18, "F2")
    page1.text_centered(130, AUTHORS_TWO_COL, 10.5, "F1")
    page1.text_centered(147, AFFIL_TWO_COL, 9.5, "F1")
    page1.text(MARGIN, 176, "Abstract", 11, "F2")
    page1.block(MARGIN, 194, ABSTRACT_TWO_COL, PAGE_W - 2 * MARGIN, BODY_SIZE, "F1")
    # left column: two paragraphs; right column: numbered section + paragraph.
    # The columns are painted row by row (interleaved content stream) so that the
    # paint order is NOT the reading order -- only the geometry is.
    p1_left_a = make_paragraph(rng, 3)
    p1_left_b = make_paragraph(rng, 3)
    p1_right = make_paragraph(rng, 5)
    left_items, bottom = paragraph_items(COL_LEFT, 244, p1_left_a, COL_W)
    left2_items, _ = paragraph_items(COL_LEFT, bottom + 8, p1_left_b, COL_W)
    # right-column body lines share the left column's baselines (same leading), so a
    # row-interleaved content stream genuinely conjoins the two columns per visual row
    right_items, _ = paragraph_items(COL_RIGHT, 256, p1_right, COL_W)
    heading_item = {"x": COL_RIGHT, "y": 244, "text": "1 Introduction",
                    "size": 12, "font": "F2"}
    paint_by_position(page1, left_items + left2_items + right_items + [heading_item])
    writer.add_page(page1.data())

    # ---- page 2 -------------------------------------------------------------------
    page2 = Content()
    chrome(page2, 2)
    p2_left_a = make_paragraph(rng, 4)
    p2_left_b = make_paragraph(rng, 3)
    p2_right = make_paragraph(rng, 6)
    left_items, bottom = paragraph_items(COL_LEFT, 80, p2_left_a, COL_W)
    left2_items, bottom2 = paragraph_items(COL_LEFT, bottom + 8, p2_left_b, COL_W)
    right_items, right_bottom = paragraph_items(COL_RIGHT, 92, p2_right, COL_W)
    heading_item = {"x": COL_RIGHT, "y": 80, "text": "2 Methods",
                    "size": 12, "font": "F2"}
    paint_by_position(page2, left_items + left2_items + right_items + [heading_item])
    # full-width ruled table with caption above it; positions follow the column text
    caption_y = max(bottom2, right_bottom) + 16.0
    page2.text(110, caption_y, CAPTION_TABLE_1, 9, "F1")
    table_top = caption_y + 34.0
    x_left, x_right = 110.0, 500.0
    row_tops = [table_top + 24.0 * index for index in range(4)]
    col_xs = [110.0, 240.0, 370.0, 500.0]
    for y in row_tops:
        page2.hline(x_left, x_right, y)
    for x in col_xs:
        page2.vline(x, row_tops[0], row_tops[-1])
    for row_index, row in enumerate(TABLE_TWO_COL):
        for col_index, cell in enumerate(row):
            page2.text(col_xs[col_index] + 8, row_tops[row_index] + 7, cell, 9, "F1")
    # display equation E = mc^2 (1), number at the right margin
    equation_y = row_tops[-1] + 40.0
    page2.equation(equation_y, [("E = mc", 0.0, 0.0), ("2", -2.0, -2.0)], "(1)", 12)
    # figure caption (no raster image on this page: the figure is still reported)
    page2.text(110, equation_y + 44.0, CAPTION_FIGURE_1, 9, "F1")
    writer.add_page(page2.data())

    truth = {
        "fixture": "two_column.pdf",
        "page_count": 2,
        "title": TITLE_TWO_COL,
        "authors": AUTHORS_TWO_COL,
        "abstract_prefix": "Two column academic PDFs",
        "section_titles": ["1 Introduction", "2 Methods"],
        "table": {"caption_prefix": "Table 1:", "n_rows": 3, "n_cols": 3,
                  "matrix": TABLE_TWO_COL},
        "figure_caption_prefix": "Figure 1:",
        "formula_numbers": ["1"],
        "header": HEADER_TEXT,
        "footer": ["Page 1", "Page 2"],
        "columns": 2,
        "paint_order_interleaved": True,
        # Expected reading order: verbatim snippets that must appear in this relative
        # order in a correct linearisation (title/front matter, then page 1 left
        # column, page 1 right column, page 2 left column, page 2 right column).
        "expected_order": [
            TITLE_TWO_COL,
            head_words(AUTHORS_TWO_COL, 4),
            head_words(ABSTRACT_TWO_COL, 10),
            head_words(p1_left_a, 10),
            head_words(p1_left_b, 10),
            "1 Introduction",
            head_words(p1_right, 10),
            head_words(p2_left_a, 10),
            head_words(p2_left_b, 10),
            "2 Methods",
            head_words(p2_right, 10),
        ],
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# fixture 2: booktabs.pdf  (horizontal rules only, right-justified numerics)
# --------------------------------------------------------------------------------------
TABLE_BOOKTABS = [
    ["Model", "BLEU", "Rouge", "Latency"],
    ["Baseline", "31.2", "48.7", "120"],
    ["Ours", "33.8", "50.1", "96"],
]
CAPTION_TABLE_2 = "Table 2: Ablation of the proposed table extractor."


def build_booktabs() -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    rng = random.Random(20261201)
    page = Content()
    page.text_centered(90, "Ablation Study of Table Extractors", 16, "F2")
    intro = make_paragraph(rng, 2)
    page.block(MARGIN, 120, intro, PAGE_W - 2 * MARGIN, BODY_SIZE)
    page.text(90, 170, CAPTION_TABLE_2, 9, "F3")
    # right-aligned columns: left edge for the label column, right edges for numerics
    right_edges = [90.0, 250.0, 360.0, 490.0]
    row_tops = [200.0, 220.0, 244.0]
    for row_index, row in enumerate(TABLE_BOOKTABS):
        for col_index, cell in enumerate(row):
            if col_index == 0:
                x = right_edges[0]
            else:
                x = right_edges[col_index] - text_width(cell, 9.0)
            page.text(x, row_tops[row_index], cell, 9, "F1")
    # booktabs style: top rule, rule under the header, bottom rule
    page.hline(90, 490, 196, 0.9)
    page.hline(90, 490, 214, 0.6)
    page.hline(90, 490, 262, 0.9)
    closing = make_paragraph(rng, 2)
    page.block(MARGIN, 290, closing, PAGE_W - 2 * MARGIN, BODY_SIZE)
    writer.add_page(page.data())
    truth = {
        "fixture": "booktabs.pdf",
        "page_count": 1,
        "table": {"caption_prefix": "Table 2:", "n_rows": 3, "n_cols": 4,
                  "matrix": TABLE_BOOKTABS,
                  "column_alignment": "right_justified_numeric"},
        "single_column": True,
        "expected_order": ["Ablation Study of Table Extractors",
                           head_words(intro, 10), head_words(closing, 10)],
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# fixture 3: formula_heavy.pdf
# --------------------------------------------------------------------------------------
EQUATIONS_FORMULA_HEAVY = [
    ([("\u03b1 + \u03b2 \u2264 \u2211", 0.0, 0.0), ("i=1", -2.0, 2.0),
      ("n", -2.0, -2.0), (" x", 0.0, 0.0), ("i", -2.0, 2.0)], "(1)"),
    ([("\u03b2 \u2212 \u03b1 \u2248 0", 0.0, 0.0), (",  x \u2208 R", 0.0, 0.0)], "(2)"),
    ([("\u222b", 0.0, 0.0), ("0", -2.0, 2.0), ("1", -2.0, -2.0),
      (" f(x) dx = \u03bc", 0.0, 0.0)], "(3)"),
    ([("\u03c3 \u2264 \u221a", 0.0, 0.0), ("2", -2.0, -2.0),
      (" \u03c0 and \u03b1 \u2248 \u03b2", 0.0, 0.0)], "(4)"),
]


def build_formula_heavy() -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    rng = random.Random(20261202)
    page = Content()
    page.text_centered(80, "Preserved Symbols in Display Equations", 16, "F2")
    intro = make_paragraph(rng, 2)
    page.block(MARGIN, 110, intro, PAGE_W - 2 * MARGIN, BODY_SIZE)
    y = 170.0
    for items, number in EQUATIONS_FORMULA_HEAVY:
        page.equation(y, items, number, 12)
        y += 55.0
    closing = ("The symbol inventory above is kept in NFC form: Greek letters, sums, "
               "integrals and ordering relations survive the linearisation step.")
    page.block(MARGIN, y + 10, closing, PAGE_W - 2 * MARGIN, BODY_SIZE)
    writer.add_page(page.data())
    truth = {
        "fixture": "formula_heavy.pdf",
        "page_count": 1,
        "equation_numbers": ["1", "2", "3", "4"],
        "symbols": ["\u03b1", "\u03b2", "\u2211", "\u222b", "\u2264", "\u2248", "\u2212"],
        "symbol_subset_required": ["\u03b1", "\u2211", "\u2264", "\u2212"],
        "subscript_or_superscript_runs": True,
        "single_column": True,
        "expected_order": ["Preserved Symbols in Display Equations",
                           head_words(intro, 10),
                           head_words(closing, 10)],
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# fixture 4: image_only.pdf  (no text operators at all)
# --------------------------------------------------------------------------------------
def build_image_only() -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    width = height = 64
    pixels = bytes(((x * 4 + y * 3) % 256) for y in range(height) for x in range(width))
    writer.add_gray_image("Im1", pixels, width, height)
    page = Content()
    # a large filled rectangle plus a 340x340 placeholder scan region; no BT..ET at all
    page.rect(60, 60, 492, 672, fill=True, gray=0.9, stroke=True)
    page.image("Im1", 136, 200, 340, 340)
    writer.add_page(page.data())
    truth = {
        "fixture": "image_only.pdf",
        "page_count": 1,
        "text_layer_chars": 0,
        "has_raster_image": True,
        "image_bbox_px": [136, 200, 340, 340],
        "note": "page contains no text operators; only vector fill and a grayscale XObject",
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# fixture 5: weird.pdf  (rotated text, empty content stream page, off-page text)
# --------------------------------------------------------------------------------------
ROTATED_TEXT = "Rotated ninety degrees for the parser"


def build_weird() -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    rng = random.Random(20261203)
    page1 = Content()
    page1.block(MARGIN, 80, make_paragraph(rng, 3), PAGE_W - 2 * MARGIN, BODY_SIZE)
    # rotated 90 degrees through the text matrix: BT /F1 12 Tf 0 1 -1 0 x y Tm (..) Tj ET
    literal = pdf_literal(encode_text(ROTATED_TEXT, "F1"))
    page1.parts.append("BT /F1 12 Tf 0 1 -1 0 300 300 Tm (%s) Tj ET" % literal)
    # a line of text drawn completely outside the media box (x > width)
    page1.text(650, 160, "This line lives outside the media box.", 10, "F1")
    writer.add_page(page1.data())
    # page 2: an empty content stream
    writer.add_page(b"")
    truth = {
        "fixture": "weird.pdf",
        "page_count": 2,
        "rotated_text": ROTATED_TEXT,
        "rotation_degrees": 90,
        "outside_text": "This line lives outside the media box.",
        "empty_content_page": 2,
        "note": "must not crash: rotated run, empty content stream, off-page run",
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# fixture 6: long_doc.pdf  (12 two-column pages, timing)
# --------------------------------------------------------------------------------------
def build_long_doc(pages: int = 12) -> tuple[PDFWriter, dict]:
    writer, _fonts = new_writer()
    rng = random.Random(20261204)
    captured: dict[tuple[int, int], str] = {}
    for page_no in range(1, pages + 1):
        page = Content()
        chrome(page, page_no)
        if page_no == 1:
            page.text_centered(90, "A Long Two Column Document for Timing", 18, "F2")
            page.text_centered(122, "Grace Hopper and Ada Lovelace", 10.5, "F1")
        top = 150.0 if page_no == 1 else 80.0
        for column_index, column_x in enumerate((COL_LEFT, COL_RIGHT)):
            # page 2 has a numbered heading above the right column: start its body one
            # line lower so the heading is a separate visual line
            y = 92.0 if (page_no == 2 and column_index == 1) else top
            for paragraph_index in range(3):
                text = make_paragraph(rng, 3)
                if paragraph_index == 0:
                    captured[(page_no, column_index)] = text
                y = page.block(column_x, y, text, COL_W, BODY_SIZE)
                y += 8.0
        if page_no == 2:
            page.text(COL_RIGHT, 80, "2 Experiments", 12, "F2")
        writer.add_page(page.data())
    expected_order = []
    for page_no in (2, 5, 8, 12):
        if page_no > pages:
            continue
        for column_index in (0, 1):
            text = captured.get((page_no, column_index))
            if text:
                expected_order.append(head_words(text, 10))
    truth = {
        "fixture": "long_doc.pdf",
        "page_count": pages,
        "columns": 2,
        "body_font_size": BODY_SIZE,
        "purpose": "timing corpus for bench.py",
        "expected_order": expected_order,
    }
    return writer, truth


# --------------------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------------------
FIXTURES = {
    "two_column": build_two_column,
    "booktabs": build_booktabs,
    "formula_heavy": build_formula_heavy,
    "image_only": build_image_only,
    "weird": build_weird,
    "long_doc": build_long_doc,
}


def default_out() -> Path:
    return Path(__file__).resolve().parents[2] / "tmp" / "fixtures"


def generate(out: Path, only: list[str] | None = None) -> dict[str, dict]:
    out.mkdir(parents=True, exist_ok=True)
    written: dict[str, dict] = {}
    for name, builder in FIXTURES.items():
        if only and name not in only:
            continue
        writer, truth = builder()
        pdf_path = out / (name + ".pdf")
        size = writer.write(pdf_path)
        truth = dict(truth)
        truth["bytes"] = size
        (out / (name + ".truth.json")).write_text(
            json.dumps(truth, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written[name] = truth
    return written


def verify(out: Path, written: dict[str, dict]) -> list[str]:
    """Independent readability check with pypdf and the bundled minipdf."""
    problems: list[str] = []
    minipdf = None
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor"))
        import minipdf as minipdf_module          # type: ignore
        minipdf = minipdf_module
    except Exception as exc:                      # pragma: no cover - optional
        problems.append("minipdf unavailable: %s" % exc)
    pypdf_reader = None
    try:
        from pypdf import PdfReader              # type: ignore
        pypdf_reader = PdfReader
    except Exception:
        pass
    for name, truth in written.items():
        pdf_path = out / (name + ".pdf")
        if pypdf_reader is not None:
            try:
                count = len(pypdf_reader(str(pdf_path)).pages)
                if count != truth["page_count"]:
                    problems.append("%s: pypdf page_count %d != %d"
                                    % (name, count, truth["page_count"]))
            except Exception as exc:
                problems.append("%s: pypdf failed: %s" % (name, exc))
        if minipdf is not None:
            try:
                document = minipdf.Document(str(pdf_path))
                if len(document) != truth["page_count"]:
                    problems.append("%s: minipdf page_count %d != %d"
                                    % (name, len(document), truth["page_count"]))
                document.close()
            except Exception as exc:
                problems.append("%s: minipdf failed: %s" % (name, exc))
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="write synthetic PDF fixtures")
    parser.add_argument("--out", default=None, help="output directory")
    parser.add_argument("--only", nargs="*", default=None, help="subset of fixture names")
    parser.add_argument("--skip-verify", action="store_true")
    args = parser.parse_args(argv)
    out = Path(args.out) if args.out else default_out()
    written = generate(out, args.only)
    summary = {"out": str(out), "fixtures": {}}
    problems = [] if args.skip_verify else verify(out, written)
    for name, truth in written.items():
        summary["fixtures"][name] = {
            "pdf": str(out / (name + ".pdf")),
            "truth": str(out / (name + ".truth.json")),
            "bytes": truth["bytes"],
            "page_count": truth["page_count"],
        }
    summary["problems"] = problems
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
