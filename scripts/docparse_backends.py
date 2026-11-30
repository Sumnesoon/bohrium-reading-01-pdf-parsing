"""Backend abstraction for PDF document parsing.

Every backend converts one PDF page into the same word/line/drawing/image model so the
layout, table and structure modules never depend on a particular library.

Public API
----------
probe()                      -> dict of backend availability
open_document(path, prefer)  -> Document (iterable of PageModel dicts)
Document.close()
Document.page_count, .metadata, .encrypted, .needs_pass, .backend, .warnings

Word dict:  {"text","x0","y0","x1","y1","size","font","bold","italic","flags","seq","mapped"}
Origin is top-left, units are PDF points, y0 < y1.
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import io
import math
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable

# --------------------------------------------------------------------------------------
# Compact standard-font advance widths (per 1000 units) so text-only backends still get
# usable glyph boxes.  Values follow the Adobe core-14 AFM widths for the printable ASCII
# range 32..126 of Helvetica and Times-Roman.
# --------------------------------------------------------------------------------------
_HELV = (
    "278 278 355 556 556 889 667 191 333 333 389 584 278 333 278 278 "
    "556 556 556 556 556 556 556 556 556 556 278 278 584 584 584 556 "
    "1015 667 667 722 722 667 611 778 722 278 500 667 556 833 722 778 "
    "667 778 722 667 611 722 667 944 667 667 611 278 278 278 469 556 "
    "333 556 556 500 556 556 278 556 556 222 222 500 222 833 556 556 "
    "556 556 333 500 278 556 500 722 500 500 500 334 260 334 584"
)
_TIMES = (
    "250 333 408 500 500 833 778 180 333 333 500 564 250 333 250 278 "
    "500 500 500 500 500 500 500 500 500 500 278 278 564 564 564 444 "
    "921 722 667 667 722 611 556 722 722 333 389 722 611 889 722 722 "
    "556 722 667 556 611 722 722 944 722 722 611 333 278 333 469 500 "
    "333 444 500 444 500 444 333 500 500 278 278 500 278 778 500 500 "
    "500 500 333 389 278 500 500 722 500 500 444 480 200 480 541"
)
_HELV_W = [int(v) for v in _HELV.split()]
_TIMES_W = [int(v) for v in _TIMES.split()]


def glyph_width(ch: str, font: str = "", size: float = 10.0) -> float:
    """Best-effort advance width in points for one character."""
    code = ord(ch)
    name = (font or "").lower()
    if "courier" in name or "mono" in name:
        return 0.6 * size
    table = _TIMES_W if ("time" in name or "serif" in name or "roman" in name) else _HELV_W
    if 32 <= code <= 126:
        return table[code - 32] / 1000.0 * size
    if ch in "\u00a0 \u2009\u200a":
        return 0.28 * size
    if code > 0x2E80:  # CJK: full width
        return 1.0 * size
    return 0.5 * size


def text_width(text: str, font: str = "", size: float = 10.0) -> float:
    return sum(glyph_width(ch, font, size) for ch in text)


# --------------------------------------------------------------------------------------
# probes
# --------------------------------------------------------------------------------------
def _module_version(name: str) -> str | None:
    try:
        mod = __import__(name)
        return str(getattr(mod, "__version__", "") or getattr(mod, "VersionBind", "") or "")
    except Exception:
        return None


def _has_module(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


def probe() -> dict[str, dict[str, Any]]:
    info: dict[str, dict[str, Any]] = {}
    for module, alias in (("fitz", "pymupdf"), ("pymupdf", "pymupdf"), ("pdfplumber", "pdfplumber"),
                          ("pdfminer", "pdfminer"), ("pypdf", "pypdf"), ("PyPDF2", "pypdf2")):
        if module in info:
            continue
        version = _module_version(module)
        ok = version is not None
        info[alias if alias not in info else module] = {
            "available": ok,
            "version": version,
            "reason": "import ok" if ok else "module not importable",
        }
    # bundled pure-python reader lives next to this package (../vendor/minipdf.py)
    vendor = Path(__file__).resolve().parent.parent / "vendor" / "minipdf.py"
    if vendor.exists():
        sys.path.insert(0, str(vendor.parent))
        version = _module_version("minipdf")
        info["minipdf"] = {
            "available": version is not None,
            "version": version,
            "reason": "bundled vendor/minipdf.py" if version else "bundled file failed to import",
        }
    else:
        info["minipdf"] = {"available": False, "version": None,
                           "reason": f"bundled reader missing at {vendor}"}
    return info


BACKEND_ORDER = ("pymupdf", "pdfplumber", "minipdf", "pypdf", "pypdf2")
BACKEND_MODULES = {
    "pymupdf": ("fitz", "pymupdf"),
    "pdfplumber": ("pdfplumber",),
    "minipdf": ("minipdf",),
    "pypdf": ("pypdf",),
    "pypdf2": ("PyPDF2",),
}


def _import_backend(name: str):
    for module in BACKEND_MODULES.get(name, ()):
        try:
            return __import__(module)
        except Exception:
            continue
    return None


def available_backends() -> list[str]:
    return [name for name in BACKEND_ORDER if _import_backend(name) is not None]


# --------------------------------------------------------------------------------------
# page model helpers
# --------------------------------------------------------------------------------------
def _rect(x0: float, y0: float, x1: float, y1: float) -> list[float]:
    return [round(min(x0, x1), 3), round(min(y0, y1), 3),
            round(max(x0, x1), 3), round(max(y0, y1), 3)]


def _run(text: str, x0: float, y0: float, x1: float, y1: float, size: float,
         font: str = "", flags: int = 0, seq: int = 0, mapped: bool = True) -> dict[str, Any]:
    return {
        "text": text,
        "x0": round(float(x0), 3), "y0": round(float(y0), 3),
        "x1": round(float(x1), 3), "y1": round(float(y1), 3),
        "size": round(float(size or 0.0), 2),
        "font": font or "",
        "bold": bool(flags & 16) or bool(re.search(r"bold|black|heavy|semib", font or "", re.I)),
        "italic": bool(flags & 2) or bool(re.search(r"italic|oblique", font or "", re.I)),
        "flags": int(flags or 0),
        "seq": seq,
        "mapped": bool(mapped),
    }


class PageModel(dict):
    """dict subclass purely for readability: page rows are plain JSON-able dicts."""


def _blank_page(pdf_page: int) -> PageModel:
    return PageModel({
        "pdf_page": pdf_page, "width": 0.0, "height": 0.0, "rotation": 0.0,
        "runs": [], "drawings": [], "images": [], "text_layer_chars": 0,
        "image_area_ratio": 0.0, "backend": "", "warnings": [],
    })


def _finalize_page(page: PageModel) -> PageModel:
    page["text_layer_chars"] = sum(len(r["text"].strip()) for r in page["runs"])
    if page["runs"]:
        page["rotation"] = round(float(page.get("rotation") or 0.0), 2)
    page["backend"] = page.get("backend", "")
    try:
        area = max(page["width"] * page["height"], 1.0)
        image_area = 0.0
        for im in page["images"]:
            image_area += max(0.0, (im["x1"] - im["x0"])) * max(0.0, (im["y1"] - im["y0"]))
        page["image_area_ratio"] = round(min(image_area / area, 1.0), 4)
    except Exception:
        page["image_area_ratio"] = 0.0
    return page


# --------------------------------------------------------------------------------------
# backend: PyMuPDF
# --------------------------------------------------------------------------------------
def _fitz_pages(path: Path, fitz, max_pages: int | None, warnings: list[str]) -> list[PageModel]:
    doc = fitz.open(str(path))
    pages: list[PageModel] = []
    count = doc.page_count if max_pages is None else min(doc.page_count, max_pages)
    for index in range(count):
        page = doc[index]
        rows = PageModel({
            "pdf_page": index + 1, "width": float(page.rect.width), "height": float(page.rect.height),
            "rotation": float(page.rotation or 0), "runs": [], "drawings": [], "images": [],
            "backend": "pymupdf", "warnings": [],
        })
        try:
            data = page.get_text("dict")
        except Exception as exc:  # pragma: no cover - defensive
            rows["warnings"].append(f"get_text failed: {exc}")
            data = {"blocks": []}
        seq = 0
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "")
                    if not text:
                        continue
                    bbox = span.get("bbox") or (0, 0, 0, 0)
                    rows["runs"].append(_run(
                        text, bbox[0], bbox[1], bbox[2], bbox[3],
                        float(span.get("size", 0) or 0), str(span.get("font", "")),
                        int(span.get("flags", 0) or 0), seq,
                    ))
                    seq += 1
        try:
            for item in page.get_drawings():
                rect = item.get("rect")
                if rect is None:
                    continue
                points: list[tuple[float, float]] = []
                for segment in item.get("items", []):
                    if not segment:
                        continue
                    kind = segment[0]
                    if kind == "l":
                        points.extend([(segment[1].x, segment[1].y), (segment[2].x, segment[2].y)])
                    elif kind == "re":
                        r = segment[1]
                        rows["drawings"].append({
                            "kind": "rect", "x0": round(r.x0, 2), "y0": round(r.y0, 2),
                            "x1": round(r.x1, 2), "y1": round(r.y1, 2),
                            "stroke": bool(item.get("color")), "fill": bool(item.get("fill")),
                            "line_width": round(float(item.get("width", 0) or 0), 2),
                        })
                    elif kind == "c":
                        points.append((segment[-1].x, segment[-1].y))
                if len(points) >= 2:
                    xs = [p[0] for p in points]
                    ys = [p[1] for p in points]
                    rows["drawings"].append({
                        "kind": "line", "x0": round(min(xs), 2), "y0": round(min(ys), 2),
                        "x1": round(max(xs), 2), "y1": round(max(ys), 2),
                        "stroke": True, "fill": False,
                        "line_width": round(float(item.get("width", 0) or 0), 2),
                    })
        except Exception as exc:
            rows["warnings"].append(f"get_drawings failed: {exc}")
        try:
            for info in page.get_image_info(xrefs=True):
                bbox = info.get("bbox") or (0, 0, 0, 0)
                rows["images"].append({
                    "x0": round(bbox[0], 2), "y0": round(bbox[1], 2),
                    "x1": round(bbox[2], 2), "y1": round(bbox[3], 2),
                    "width": info.get("width"), "height": info.get("height"),
                })
        except Exception:
            pass
        pages.append(_finalize_page(rows))
    metadata = {}
    try:
        metadata = {str(k): str(v) for k, v in (doc.metadata or {}).items() if v}
    except Exception:
        pass
    doc.close()
    return pages, metadata


# --------------------------------------------------------------------------------------
# backend: pdfplumber
# --------------------------------------------------------------------------------------
def _pdfplumber_pages(path: Path, module, max_pages: int | None,
                      warnings: list[str]) -> tuple[list[PageModel], dict]:
    pages: list[PageModel] = []
    with module.open(str(path)) as pdf:
        count = len(pdf.pages) if max_pages is None else min(len(pdf.pages), max_pages)
        for index in range(count):
            page = pdf.pages[index]
            rows = PageModel({
                "pdf_page": index + 1, "width": float(page.width), "height": float(page.height),
                "rotation": float(getattr(page, "rotation", 0) or 0),
                "runs": [], "drawings": [], "images": [], "backend": "pdfplumber", "warnings": [],
            })
            try:
                words = page.extract_words(extra_attrs=["size", "fontname"], keep_blank_chars=False,
                                           use_text_flow=False)
            except Exception as exc:
                rows["warnings"].append(f"extract_words failed: {exc}")
                words = []
            for seq, word in enumerate(words):
                size = float(word.get("size", 0) or 0)
                font = str(word.get("fontname", ""))
                rows["runs"].append(_run(
                    word.get("text", ""), word["x0"], word["top"], word["x1"], word["bottom"],
                    size, font, 0, seq,
                ))
            for attr, kind in (("lines", "line"), ("rects", "rect"), ("curves", "curve")):
                try:
                    for item in getattr(page, attr, []) or []:
                        x0, y0, x1, y1 = item["x0"], item["top"], item["x1"], item["bottom"]
                        if kind == "line":
                            # horizontal/vertical ruling lines keep their true extent
                            if abs((item.get("y0", y0)) - (item.get("y1", y1))) < 0.4:
                                y1 = y0
                            elif abs((item.get("x0", x0)) - (item.get("x1", x1))) < 0.4:
                                x1 = x0
                        rows["drawings"].append({
                            "kind": kind, "x0": round(x0, 2), "y0": round(y0, 2),
                            "x1": round(x1, 2), "y1": round(y1, 2),
                            "stroke": bool(item.get("stroking_color")),
                            "fill": bool(item.get("non_stroking_color")),
                            "line_width": round(float(item.get("linewidth", 0) or 0), 2),
                        })
                except Exception:
                    pass
            for item in getattr(page, "images", []) or []:
                rows["images"].append({
                    "x0": round(float(item["x0"]), 2), "y0": round(float(item["top"]), 2),
                    "x1": round(float(item["x1"]), 2), "y1": round(float(item["bottom"]), 2),
                    "width": item.get("srcsize", (None, None))[0] if item.get("srcsize") else None,
                    "height": item.get("srcsize", (None, None))[1] if item.get("srcsize") else None,
                })
            pages.append(_finalize_page(rows))
        metadata = {}
        try:
            metadata = {str(k): str(v) for k, v in (pdf.metadata or {}).items() if v}
        except Exception:
            pass
    return pages, metadata


# --------------------------------------------------------------------------------------
# backend: bundled minipdf
# --------------------------------------------------------------------------------------
def _minipdf_pages(path: Path, module, max_pages: int | None,
                   warnings: list[str]) -> tuple[list[PageModel], dict]:
    doc = module.open_pdf(str(path))
    pages: list[PageModel] = []
    count = doc.page_count if max_pages is None else min(doc.page_count, max_pages)
    for index in range(count):
        raw = doc.page(index)
        rows = PageModel({
            "pdf_page": index + 1, "width": float(raw.width), "height": float(raw.height),
            "rotation": float(getattr(raw, "rotation", 0) or 0),
            "runs": [], "drawings": [], "images": [],
            "backend": "minipdf", "warnings": list(getattr(raw, "warnings", []) or []),
        })
        for seq, run in enumerate(getattr(raw, "runs", []) or []):
            rows["runs"].append(_run(
                run.get("text", ""), run.get("x0", 0), run.get("y0", 0),
                run.get("x1", 0), run.get("y1", 0), float(run.get("size", 0) or 0),
                str(run.get("font", "")),
                (16 if run.get("bold") else 0) | (2 if run.get("italic") else 0),
                seq, bool(run.get("mapped", True)),
            ))
        for item in getattr(raw, "drawings", []) or []:
            rows["drawings"].append({
                "kind": str(item.get("kind", "line")),
                "x0": round(float(item.get("x0", 0)), 2), "y0": round(float(item.get("y0", 0)), 2),
                "x1": round(float(item.get("x1", 0)), 2), "y1": round(float(item.get("y1", 0)), 2),
                "stroke": bool(item.get("stroke")), "fill": bool(item.get("fill")),
                "line_width": round(float(item.get("line_width", 0) or 0), 2),
            })
        for item in getattr(raw, "images", []) or []:
            rows["images"].append({
                "x0": round(float(item.get("x0", 0)), 2), "y0": round(float(item.get("y0", 0)), 2),
                "x1": round(float(item.get("x1", 0)), 2), "y1": round(float(item.get("y1", 0)), 2),
                "width": item.get("width"), "height": item.get("height"),
            })
        pages.append(_finalize_page(rows))
    metadata = {str(k): str(v) for k, v in (getattr(doc, "metadata", {}) or {}).items() if v}
    warnings.extend(list(getattr(doc, "warnings", []) or []))
    doc.close()
    return pages, metadata


# --------------------------------------------------------------------------------------
# backend: pypdf / PyPDF2 (text only, approximate boxes)
# --------------------------------------------------------------------------------------
def _pypdf_pages(path: Path, module, max_pages: int | None,
                 warnings: list[str]) -> tuple[list[PageModel], dict]:
    reader = module.PdfReader(str(path))
    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception:
            warnings.append("PDF is encrypted; pypdf could not decrypt with an empty password.")
    pages: list[PageModel] = []
    all_pages = reader.pages
    count = len(all_pages) if max_pages is None else min(len(all_pages), max_pages)
    for index in range(count):
        page = all_pages[index]
        box = page.mediabox
        width, height = float(box.width), float(box.height)
        rotation = float(getattr(page, "rotation", 0) or 0)
        rows = PageModel({
            "pdf_page": index + 1, "width": width, "height": height, "rotation": rotation,
            "runs": [], "drawings": [], "images": [], "backend": "pypdf", "warnings": [],
        })
        runs: list[dict[str, Any]] = []

        def visitor_text(text: str, cm: Any, tm: Any, font_dict: Any, font_size: Any) -> None:
            if not text:
                return
            try:
                # device position is Tm x CTM, not Tm alone (many PDFs translate the
                # column with cm before setting the text matrix)
                c = [float(v) for v in cm]
                t = [float(v) for v in tm]
                x = c[0] * t[4] + c[2] * t[5] + c[4]
                baseline_pdf = c[1] * t[4] + c[3] * t[5] + c[5]
                det = abs(c[0] * c[3] - c[1] * c[2]) * abs(t[0] * t[3] - t[1] * t[2])
                scale = math.sqrt(det) if det > 0 else 1.0
                size = abs(float(font_size or 0)) * scale
            except (TypeError, ValueError, IndexError):
                return
            if size <= 0:
                size = 10.0
            font = ""
            try:
                font = str((font_dict or {}).get("/BaseFont", ""))
            except Exception:
                font = ""
            advance = text_width(text, font, size)
            y0 = height - (baseline_pdf + 0.78 * size)
            y1 = height - (baseline_pdf - 0.22 * size)
            runs.append(_run(text, x, y0, x + advance, y1, size, font, 0, len(runs)))

        # track the graphics state so path operators can become ruling lines
        ctm_stack: list[list[float]] = []
        ctm = [1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
        path_points: list[tuple[float, float]] = []
        path_rects: list[tuple[float, float, float, float]] = []

        def multiply(a: list[float], b: list[float]) -> list[float]:
            return [a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3],
                    a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
                    a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5]]

        def apply(x: float, y: float) -> tuple[float, float]:
            return (ctm[0] * x + ctm[2] * y + ctm[4], ctm[1] * x + ctm[3] * y + ctm[5])

        def visitor_operand_before(operator: Any, operands: Any, cm: Any, tm: Any) -> None:
            nonlocal ctm, path_points, path_rects
            op = operator if isinstance(operator, str) else operator.decode("latin-1", "ignore")
            try:
                if op == "q":
                    ctm_stack.append(list(ctm))
                elif op == "Q":
                    if ctm_stack:
                        ctm = ctm_stack.pop()
                elif op == "cm" and len(operands) == 6:
                    values = [float(v) for v in operands]
                    ctm = multiply(values, ctm)
                elif op == "m" and len(operands) >= 2:
                    path_points = [apply(float(operands[0]), float(operands[1]))]
                elif op == "l" and len(operands) >= 2:
                    path_points.append(apply(float(operands[0]), float(operands[1])))
                elif op == "re" and len(operands) >= 4:
                    x, y, w, h = (float(v) for v in operands[:4])
                    corners = [apply(x, y), apply(x + w, y), apply(x + w, y + h), apply(x, y + h)]
                    xs = [p[0] for p in corners]
                    ys = [p[1] for p in corners]
                    path_rects.append((min(xs), min(ys), max(xs), max(ys)))
                elif op in ("c", "v", "y") and len(operands) >= 2:
                    path_points.append(apply(float(operands[-2]), float(operands[-1])))
            except Exception:
                pass

        def visitor_operand_after(operator: Any, operands: Any, cm: Any, tm: Any) -> None:
            nonlocal path_points, path_rects
            op = operator if isinstance(operator, str) else operator.decode("latin-1", "ignore")
            if op not in ("S", "s", "f", "F", "f*", "B", "B*", "b", "b*"):
                return
            for (x0, y0, x1, y1) in path_rects:
                rows["drawings"].append({
                    "kind": "rect",
                    "x0": round(min(x0, x1), 2), "y0": round(height - max(y0, y1), 2),
                    "x1": round(max(x0, x1), 2), "y1": round(height - min(y0, y1), 2),
                    "stroke": op not in ("f", "F", "f*"), "fill": op in ("f", "F", "f*", "B", "B*", "b", "b*"),
                    "line_width": 0.0,
                })
            if len(path_points) >= 2:
                xs = [p[0] for p in path_points]
                ys = [p[1] for p in path_points]
                if (max(ys) - min(ys)) <= 1.2 or (max(xs) - min(xs)) <= 1.2:
                    rows["drawings"].append({
                        "kind": "line",
                        "x0": round(min(xs), 2), "y0": round(height - max(ys), 2),
                        "x1": round(max(xs), 2), "y1": round(height - min(ys), 2),
                        "stroke": op not in ("f", "F", "f*"), "fill": False, "line_width": 0.0,
                    })
            path_points = []
            path_rects = []

        try:
            page.extract_text(visitor_text=visitor_text,
                              visitor_operand_before=visitor_operand_before,
                              visitor_operand_after=visitor_operand_after)
        except TypeError:
            try:
                page.extract_text(visitor_text=visitor_text)
            except Exception as exc:
                rows["warnings"].append(f"extract_text failed: {exc}")
        except Exception as exc:
            rows["warnings"].append(f"extract_text failed: {exc}")
        if rotation:
            for run in runs:
                # rotate boxes into the upright page frame
                x0, y0, x1, y1 = run["x0"], run["y0"], run["x1"], run["y1"]
                if rotation % 360 == 90:
                    run.update({"x0": y0, "x1": y1, "y0": width - x1, "y1": width - x0})
                elif rotation % 360 == 180:
                    run.update({"x0": width - x1, "x1": width - x0,
                                "y0": height - y1, "y1": height - y0})
                elif rotation % 360 == 270:
                    run.update({"x0": height - y1, "x1": height - y0,
                                "y0": x0, "y1": x1})
            if rotation % 360 in (90, 270):
                rows["width"], rows["height"] = height, width
        # pypdf only reports images via page.images; keep it cheap and optional
        try:
            for image in page.images:
                name = ""
                rows["images"].append({"x0": 0.0, "y0": 0.0, "x1": 0.0, "y1": 0.0,
                                       "width": None, "height": None, "name": name})
        except Exception:
            pass
        rows["runs"] = runs
        pages.append(_finalize_page(rows))
    metadata = {}
    try:
        metadata = {str(k).lstrip("/"): str(v) for k, v in (reader.metadata or {}).items() if v}
    except Exception:
        pass
    return pages, metadata


# --------------------------------------------------------------------------------------
# Document facade
# --------------------------------------------------------------------------------------
class Document:
    def __init__(self, path: Path, pages: list[PageModel], metadata: dict,
                 backend: str, encrypted: bool, needs_pass: bool, warnings: list[str]):
        self.path = path
        self.pages = pages
        self.metadata = metadata
        self.backend = backend
        self.encrypted = encrypted
        self.needs_pass = needs_pass
        self.warnings = warnings
        self.page_count = len(pages)

    def page(self, one_based: int) -> PageModel:
        return self.pages[one_based - 1]

    def close(self) -> None:  # symmetry; backends close eagerly
        return None


def _open_with(name: str, path: Path, max_pages: int | None, warnings: list[str]):
    module = _import_backend(name)
    if module is None:
        raise RuntimeError(f"backend {name} is not importable")
    if name == "pymupdf":
        pages, metadata = _fitz_pages(path, module, max_pages, warnings)
        encrypted = False
        needs_pass = False
    elif name == "pdfplumber":
        pages, metadata = _pdfplumber_pages(path, module, max_pages, warnings)
        encrypted = False
        needs_pass = False
    elif name == "minipdf":
        pages, metadata = _minipdf_pages(path, module, max_pages, warnings)
        doc_probe = pages
        encrypted = bool(getattr(module, "open_pdf", None)) and False
        needs_pass = False
    else:
        pages, metadata = _pypdf_pages(path, module, max_pages, warnings)
        encrypted = False
        needs_pass = False
    return pages, metadata, encrypted, needs_pass


def open_document(path: str | Path, prefer: str = "auto", max_pages: int | None = None) -> Document:
    """Open a PDF with the best available backend.  Falls back on failure, never on quality."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"PDF not found: {path}")
    warnings: list[str] = []
    order = list(BACKEND_ORDER)
    if prefer and prefer != "auto":
        if prefer not in order:
            raise ValueError(f"unknown backend {prefer!r}; choose from {order}")
        order = [prefer] + [name for name in order if name != prefer]
    errors: list[str] = []
    for name in order:
        if _import_backend(name) is None:
            continue
        try:
            pages, metadata, encrypted, needs_pass = _open_with(name, path, max_pages, warnings)
        except Exception as exc:
            errors.append(f"{name}: {type(exc).__name__}: {exc}")
            continue
        if name == "minipdf":
            try:
                module = _import_backend("minipdf")
                probe_doc = module.open_pdf(str(path))
                encrypted = bool(getattr(probe_doc, "encrypted", False))
                needs_pass = bool(getattr(probe_doc, "needs_pass", False))
                probe_doc.close()
            except Exception:
                pass
        if not pages:
            errors.append(f"{name}: produced no pages")
            continue
        return Document(path, pages, metadata, name, encrypted, needs_pass, warnings + errors)
    raise RuntimeError("No backend could read the PDF. " + "; ".join(errors or ["no backend available"]))


if __name__ == "__main__":  # tiny manual check
    import json
    target = sys.argv[1] if len(sys.argv) > 1 else ""
    print(json.dumps(probe(), indent=2, ensure_ascii=False))
    if target:
        doc = open_document(target)
        print(f"backend={doc.backend} pages={doc.page_count} "
              f"chars={sum(p['text_layer_chars'] for p in doc.pages)}")
