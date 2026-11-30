"""Layout analysis: lines, column detection, reading order, paragraphs, margins.

The functions here are backend agnostic: they consume the page model produced by
``docparse_backends`` and return new page dicts with ``lines`` and ``blocks``.

Design notes
------------
* Columns are detected from the distribution of text-run **left edges**, not from run
  widths: a width estimate is a guess (some backends only report a baseline position),
  while left edges are exact.  Two-column, three-column and indented paragraphs are
  separated by clustering the left edges and keeping clusters that are far enough apart.
* Lines are clustered *inside* a column so the two columns of a paper can never be
  concatenated into one line.
* A line much wider than one column is full-width content (title, wide table, figure
  caption); it becomes a band separator, and the columns above and below it keep their
  own top-to-bottom order.
* Headers and footers are classified from repeated margin lines across the document and
  are kept, never deleted: they move to ``header_footer_lines`` and out of the body flow.
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import re
import unicodedata
from collections import Counter
from typing import Any, Iterable

LIGATURES = {
    "\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
    "\ufb05": "st", "\ufb06": "st",
}
SOFT_HYPHEN = "\u00ad"


def normalize_text(text: str) -> str:
    """Deterministic text normalisation used by the validator as well."""
    text = unicodedata.normalize("NFC", text or "")
    text = text.translate(LIGATURES)
    text = text.replace(SOFT_HYPHEN, "")
    text = text.replace("\u00a0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    return text.strip()


def verbatim_key(text: str) -> str:
    """Key used when checking that a quote really occurs on the page."""
    text = normalize_text(text)
    text = re.sub(r"-\s+(?=[a-z])", "", text)
    text = re.sub(r"\s+", "", text)
    return text


def _clean_run_text(text: str) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFC", text).translate(LIGATURES)
    text = text.replace(SOFT_HYPHEN, "").replace("\u00a0", " ")
    text = re.sub(r"[\r\n\t]+", " ", text)
    text = re.sub(r" {2,}", " ", text)
    return text


# --------------------------------------------------------------------------------------
# column detection
# --------------------------------------------------------------------------------------
def _union_height(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    intervals = sorted(intervals)
    merged = [list(intervals[0])]
    for a, b in intervals[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return sum(b - a for a, b in merged)


def detect_columns(page: dict[str, Any]) -> dict[str, Any] | None:
    """Detect column separators (gutters) from run intervals.

    A gutter is an x position that almost no text run crosses over most of the body
    height: a justified column touches it from both sides but never crosses it, while a
    title or a wide figure crosses it only over a small part of the page.  Using run
    intervals instead of estimated line widths keeps this robust for backends that only
    report a start position.
    """
    width = float(page.get("width") or 0)
    height = float(page.get("height") or 0)
    if width <= 0:
        return None
    runs = [r for r in page.get("runs", []) if r.get("text", "").strip()]
    if len(runs) < 10:
        return None
    body = [r for r in runs
            if (not height) or (0.06 * height <= (r["y0"] + r["y1"]) / 2 <= 0.94 * height)]
    if len(body) < 10:
        body = runs
    body_height = _union_height([(r["y0"], r["y1"]) for r in body]) or 1.0
    endpoints = sorted({round(r["x0"], 1) for r in body} | {round(r["x1"], 1) for r in body})
    total = len(body)
    candidates: list[dict[str, Any]] = []
    for a, b in zip(endpoints, endpoints[1:]):
        gap = b - a
        if gap < 0.2 or gap > 40:
            continue
        x = (a + b) / 2
        if x < width * 0.10 or x > width * 0.90:
            continue
        left = [r for r in body if r["x1"] <= x + 0.05]
        right = [r for r in body if r["x0"] >= x - 0.05]
        crossing = [r for r in body if not (r["x1"] <= x + 0.05) and not (r["x0"] >= x - 0.05)]
        share = min(len(left), len(right)) / total
        if share < 0.12:
            continue
        crossing_ratio = _union_height([(r["y0"], r["y1"]) for r in crossing]) / body_height
        if crossing_ratio > 0.32:
            continue
        candidates.append({"x": round(x, 2), "score": round(share - crossing_ratio * 0.9, 4),
                           "left_share": round(len(left) / total, 3),
                           "right_share": round(len(right) / total, 3),
                           "crossing_height_ratio": round(crossing_ratio, 3)})
    if not candidates:
        return None
    # keep the best separators that are far enough apart to be real column boundaries
    chosen: list[dict[str, Any]] = []
    for candidate in sorted(candidates, key=lambda c: -c["score"]):
        if all(abs(candidate["x"] - other["x"]) > width * 0.10 for other in chosen):
            chosen.append(candidate)
        if len(chosen) >= 3:
            break
    if not chosen:
        return None
    separators = sorted(c["x"] for c in chosen)
    segments = [0.0] + separators + [width]
    lefts: list[float] = []
    for low, high in zip(segments, segments[1:]):
        members = [r for r in body if low <= (r["x0"] + r["x1"]) / 2 < high]
        if len(members) < max(6, total * 0.05):
            return None
        starts = sorted(member["x0"] for member in members
                        if width * 0.04 <= member["x0"] <= width * 0.96)
        lefts.append(round(starts[0] if starts else 0.0, 2))
    if len(lefts) < 2:
        return None
    gaps = [round(lefts[i + 1] - lefts[i], 2) for i in range(len(lefts) - 1)]
    return {
        "lefts": lefts,
        "separators": separators,
        "separation": round(sum(gaps) / len(gaps), 2),
        "method": "gutter_crossing_analysis",
        "confidence": round(min(0.99, 0.5 + 0.5 * max(c["left_share"] for c in chosen)), 3),
        "gutter_evidence": chosen,
    }


def _column_segments(columns: dict[str, Any], width: float) -> list[tuple[float, float]]:
    separators = columns.get("separators") or []
    edges = [0.0] + list(separators) + [width]
    return list(zip(edges, edges[1:]))


def _column_for_center(center: float, columns: dict[str, Any], width: float) -> int:
    for index, (low, high) in enumerate(_column_segments(columns, width)):
        if low <= center < high:
            return index
    return 0


def assign_column(line_or_run: dict[str, Any], columns: dict[str, Any],
                  width: float) -> int:
    """Column index for a run/line, or -1 when it is full-width content."""
    center = (line_or_run["x0"] + line_or_run["x1"]) / 2
    line_width = line_or_run["x1"] - line_or_run["x0"]
    if width > 0 and line_width >= width * 0.72:
        return -1
    segments = _column_segments(columns, width)
    for index, (low, high) in enumerate(segments):
        segment_width = high - low
        if segment_width <= 0 or index == len(segments) - 1:
            continue
        separator = high
        if (line_or_run["x0"] < separator - 0.14 * segment_width and
                line_or_run["x1"] > separator + 0.14 * segment_width):
            return -1
    return _column_for_center(center, columns, width)


# --------------------------------------------------------------------------------------
# lines
# --------------------------------------------------------------------------------------
def _cluster_lines(runs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    runs = sorted(runs, key=lambda r: (round((r["y0"] + r["y1"]) / 2, 1), r["x0"]))
    lines: list[list[dict[str, Any]]] = []
    for run in runs:
        center = (run["y0"] + run["y1"]) / 2
        size = max(run.get("size", 0) or 0, 1.0)
        placed = False
        for line in reversed(lines[-8:]):
            ref = line[0]
            ref_center = (ref["y0"] + ref["y1"]) / 2
            ref_size = max(ref.get("size", 0) or 0, 1.0)
            overlap = min(run["y1"], ref["y1"]) - max(run["y0"], ref["y0"])
            size_ratio = min(size, ref_size) / max(size, ref_size, 1.0)
            tolerance = 0.45 * max(size, ref_size)
            # two runs that start at the same left edge but use different sizes are two
            # overlapping text objects (e.g. a heading and the first line of a list), not
            # one line with a superscript
            same_left_edge = abs(run["x0"] - ref["x0"]) < 1.5 and abs(size - ref_size) > 0.5
            if (not same_left_edge and size_ratio >= 0.78 and
                    (abs(center - ref_center) <= tolerance or
                     overlap > 0.55 * min(run["y1"] - run["y0"], ref["y1"] - ref["y0"]))):
                line.append(run)
                placed = True
                break
        if not placed:
            lines.append([run])
    return lines


def _line_from_runs(members: list[dict[str, Any]]) -> dict[str, Any] | None:
    members = sorted(members, key=lambda r: r["x0"])
    parts: list[str] = []
    prev_x1: float | None = None
    prev_size = 10.0
    for run in members:
        text = run["text"]
        if prev_x1 is not None:
            gap = run["x0"] - prev_x1
            ref = max(prev_size, run.get("size", 0) or 0, 1.0)
            if gap > 0.16 * ref and not parts[-1].endswith(" ") and not text.startswith(" "):
                parts.append(" ")
        parts.append(text)
        prev_x1 = run["x1"]
        prev_size = run.get("size", 0) or 0
    text = normalize_text("".join(parts))
    if not text:
        return None
    sizes = [r.get("size", 0) or 0 for r in members if r.get("text", "").strip()]
    fonts = Counter(r.get("font", "") for r in members)
    bold_chars = sum(len(r["text"].strip()) for r in members if r.get("bold"))
    total_chars = sum(len(r["text"].strip()) for r in members) or 1
    unmapped = sum(len(r["text"].strip()) for r in members if not r.get("mapped", True))
    return {
        "text": text,
        "x0": round(min(r["x0"] for r in members), 2),
        "y0": round(min(r["y0"] for r in members), 2),
        "x1": round(max(r["x1"] for r in members), 2),
        "y1": round(max(r["y1"] for r in members), 2),
        "size": round(max(sizes) if sizes else 0.0, 2),
        "font": fonts.most_common(1)[0][0] if fonts else "",
        "bold": bold_chars > total_chars * 0.55,
        "mapped_ratio": round(1.0 - unmapped / total_chars, 3),
        "runs": members,
        "role": "body",
    }


def build_lines(page: dict[str, Any], columns: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Cluster runs into visual lines.  Clustering happens per column."""
    runs = []
    width = float(page.get("width") or 0)
    height = float(page.get("height") or 0)
    dropped = 0
    for run in page.get("runs", []):
        text = _clean_run_text(run.get("text", ""))
        if not text.strip():
            continue
        item = dict(run)
        item["text"] = text
        if item["x1"] <= item["x0"]:
            item["x1"] = item["x0"] + 0.1
        if width > 0 and height > 0:
            if (item["x1"] < -8 or item["x0"] > width + 8
                    or item["y1"] < -8 or item["y0"] > height + 8
                    or (item["size"] > max(width, height) * 0.4)):
                dropped += 1
                continue
        runs.append(item)
    if dropped:
        page.setdefault("warnings", []).append(
            f"dropped {dropped} out-of-page text runs (uncomposed transform)")
    page["runs"] = runs
    if not runs:
        page["lines"] = []
        return []
    columns = columns or detect_columns(page)
    page["column_model"] = columns
    result: list[dict[str, Any]] = []
    if not columns:
        for members in _cluster_lines(runs):
            line = _line_from_runs(members)
            if line:
                line["column"] = 0
                result.append(line)
    else:
        buckets: dict[int, list[dict[str, Any]]] = {}
        for run in runs:
            index = _column_for_center((run["x0"] + run["x1"]) / 2, columns, width)
            buckets.setdefault(index, []).append(run)
        for index in sorted(buckets):
            for members in _cluster_lines(buckets[index]):
                line = _line_from_runs(members)
                if not line:
                    continue
                line["column"] = assign_column(line, columns, width)
                result.append(line)
    result.sort(key=lambda line: (line["y0"], line["x0"]))
    page["lines"] = result
    if columns:
        refresh_column_lefts(page, columns)
    return result


def build_rows(page: dict[str, Any]) -> list[dict[str, Any]]:
    """Group visual lines that share a baseline into rows spanning all columns.

    A full-width table row or a centred display equation is laid out as several
    column-local line fragments; the row view reassembles them without touching the
    reading order of ordinary body text.
    """
    lines = [l for l in page.get("lines", []) if l.get("role") in ("body", "table_text")]
    if not lines:
        page["rows"] = []
        return []
    ordered = sorted(lines, key=lambda l: (l["y0"] + l["y1"]) / 2)
    groups: list[list[dict[str, Any]]] = []
    for line in ordered:
        if groups:
            ref = groups[-1][0]
            overlap = min(line["y1"], ref["y1"]) - max(line["y0"], ref["y0"])
            height = min(line["y1"] - line["y0"], ref["y1"] - ref["y0"])
            if overlap > 0.55 * max(height, 0.5):
                groups[-1].append(line)
                continue
        groups.append([line])
    rows: list[dict[str, Any]] = []
    for members in groups:
        members.sort(key=lambda l: l["x0"])
        text_parts: list[str] = []
        prev = None
        for line in members:
            if prev is not None:
                gap = line["x0"] - prev["x1"]
                ref = max(prev.get("size", 0) or 0, line.get("size", 0) or 0, 1.0)
                if gap > 0.18 * ref:
                    text_parts.append(" ")
            text_parts.append(line["text"])
            prev = line
        rows.append({
            "text": normalize_text("".join(text_parts)),
            "x0": round(min(l["x0"] for l in members), 2),
            "y0": round(min(l["y0"] for l in members), 2),
            "x1": round(max(l["x1"] for l in members), 2),
            "y1": round(max(l["y1"] for l in members), 2),
            "fragments": len(members),
            "lines": members,
            "size": round(max((l.get("size", 0) or 0) for l in members), 2),
            "column": members[0].get("column"),
        })
    page["rows"] = rows
    return rows


def refresh_column_lefts(page: dict[str, Any], columns: dict[str, Any]) -> None:
    """Recompute each column's left margin from *line* starts (runs may be per word)."""
    width = float(page.get("width") or 0)
    segments = _column_segments(columns, width)
    lefts = []
    for index, (low, high) in enumerate(segments):
        members = [line for line in page.get("lines", [])
                   if low <= (line["x0"] + line["x1"]) / 2 < high
                   and line["x0"] >= width * 0.04
                   and assign_column(line, columns, width) >= 0]
        if not members:
            lefts.append(columns["lefts"][index] if index < len(columns["lefts"]) else 0.0)
            continue
        starts = sorted(line["x0"] for line in members)
        lefts.append(round(starts[0], 2))
    columns["lefts"] = lefts
    gaps = [round(lefts[i + 1] - lefts[i], 2) for i in range(len(lefts) - 1)]
    if gaps:
        columns["separation"] = round(sum(gaps) / len(gaps), 2)


# --------------------------------------------------------------------------------------
# body font size and margins
# --------------------------------------------------------------------------------------
def _vector_graphic_cells(page: dict[str, Any], cell: float = 40.0) -> set[tuple[int, int]]:
    """Coarse grid cells covered by many vector drawings (charts, diagrams, plots)."""
    drawings = [d for d in page.get("drawings", []) or []
                if (d["x1"] - d["x0"]) > 2 or (d["y1"] - d["y0"]) > 2]
    if len(drawings) < 12:
        return set()
    counts: Counter[tuple[int, int]] = Counter()
    for drawing in drawings:
        for gx in range(int(drawing["x0"] // cell), int(drawing["x1"] // cell) + 1):
            for gy in range(int(drawing["y0"] // cell), int(drawing["y1"] // cell) + 1):
                counts[(gx, gy)] += 1
    return {key for key, value in counts.items() if value >= 6}


def mark_figure_text(page: dict[str, Any], body_size: float = 0.0) -> int:
    """Text drawn inside an image/vector figure is not body prose; keep it apart.

    Only type smaller than the body size is treated as figure/chart labelling: an
    algorithm box or a framed callout contains real body text and must stay readable.
    """
    images = page.get("images") or []
    graphical = _vector_graphic_cells(page)
    cell = 40.0
    if graphical:
        for line in page.get("lines", []):
            if line.get("role") != "body":
                continue
            if body_size and (line.get("size") or 0) > body_size * 0.88:
                continue
            cells = [(gx, gy)
                     for gx in range(int(line["x0"] // cell), int(line["x1"] // cell) + 1)
                     for gy in range(int(line["y0"] // cell), int(line["y1"] // cell) + 1)]
            if cells and sum(1 for key in cells if key in graphical) / len(cells) >= 0.5:
                line["role"] = "figure_text"
                line["figure_region"] = "vector_graphics"
    if not images:
        return sum(1 for l in page.get("lines", []) if l.get("role") == "figure_text")
    marked = 0
    for line in page.get("lines", []):
        if line.get("role") != "body":
            continue
        cx = (line["x0"] + line["x1"]) / 2
        cy = (line["y0"] + line["y1"]) / 2
        for image in images:
            x0, y0, x1, y1 = image["x0"], image["y0"], image["x1"], image["y1"]
            if x1 - x0 <= 1 or y1 - y0 <= 1:
                continue
            if x0 - 2 <= cx <= x1 + 2 and y0 - 2 <= cy <= y1 + 2:
                overlap = (min(line["x1"], x1) - max(line["x0"], x0)) / max(line["x1"] - line["x0"], 1)
                if overlap >= 0.6:
                    line["role"] = "figure_text"
                    line["figure_region"] = [x0, y0, x1, y1]
                    marked += 1
                break
    if marked:
        page["figure_text_lines"] = [{"text": l["text"],
                                      "bbox": [l["x0"], l["y0"], l["x1"], l["y1"]]}
                                     for l in page["lines"] if l.get("role") == "figure_text"]
    return marked


def estimate_body_size(pages: list[dict[str, Any]]) -> float:
    counter: Counter[float] = Counter()
    for page in pages:
        for line in page.get("lines", []):
            key = round(line.get("size", 0) or 0, 1)
            if key <= 0:
                continue
            counter[key] += len(line["text"].strip())
    if not counter:
        return 10.0
    return counter.most_common(1)[0][0]


def classify_margins(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Mark repeated top/bottom margin lines as header/footer.  Keeps the text."""
    page_count = len(pages)
    if not page_count:
        return {"headers_footers": [], "page_offset": 0, "page_numbers": {}}
    records: list[dict[str, Any]] = []
    for page in pages:
        height = page.get("height") or 0.0
        if height <= 0:
            continue
        top_zone = height * 0.085
        bottom_zone = height * 0.915
        for line in page.get("lines", []):
            if line["y1"] <= top_zone:
                zone = "header"
            elif line["y0"] >= bottom_zone:
                zone = "footer"
            else:
                continue
            key = re.sub(r"\d+", "#", normalize_text(line["text"])).lower()
            records.append({"page": page["pdf_page"], "zone": zone, "key": key,
                            "text": line["text"], "line": line})
    by_key: dict[tuple[str, str], set[int]] = {}
    for rec in records:
        by_key.setdefault((rec["zone"], rec["key"]), set()).add(rec["page"])
    threshold = max(2, int(round(page_count * 0.3)))
    repeated = {key for key, pages_seen in by_key.items() if len(pages_seen) >= threshold}
    page_number_re = re.compile(r"^(?:page\s*)?([0-9]{1,4}|[ivxlcdm]{1,7})"
                                r"(?:\s*(?:/|of)\s*[0-9]{1,4})?$", re.IGNORECASE)
    marked: list[dict[str, Any]] = []
    page_numbers: dict[int, int] = {}
    for rec in records:
        key = (rec["zone"], rec["key"])
        is_page_number = bool(page_number_re.match(rec["text"].strip())) and len(rec["text"].strip()) <= 12
        if key in repeated or is_page_number:
            rec["line"]["role"] = rec["zone"]
            rec["line"]["margin_reason"] = ("repeated_across_pages" if key in repeated
                                            else "page_number_pattern")
            marked.append({"pdf_page": rec["page"], "zone": rec["zone"], "text": rec["text"],
                           "bbox": [rec["line"]["x0"], rec["line"]["y0"],
                                    rec["line"]["x1"], rec["line"]["y1"]],
                           "reason": rec["line"]["margin_reason"],
                           "repeated_on_pages": sorted(by_key.get(key, ())) if key in repeated else [],
                           })
            if is_page_number and rec["zone"] == "footer":
                try:
                    page_numbers[rec["page"]] = int(rec["text"].strip())
                except ValueError:
                    pass
    offset = 0
    if len(page_numbers) >= max(2, page_count // 2):
        deltas = Counter(printed - page for page, printed in page_numbers.items())
        offset = deltas.most_common(1)[0][0]
    return {"headers_footers": marked, "page_offset": int(offset),
            "page_numbers": page_numbers}


# --------------------------------------------------------------------------------------
# reading order
# --------------------------------------------------------------------------------------
def order_page(page: dict[str, Any], depth: int = 0, path: str = "root") -> list[dict[str, Any]]:
    """Column-aware reading order for one page; every line records its evidence."""
    lines = [l for l in page.get("lines", []) if l.get("role") == "body"]
    if not lines:
        return []
    columns = page.get("column_model")
    width = float(page.get("width") or 0)
    if not columns or len(lines) <= 2 or depth > 5:
        ordered = sorted(lines, key=lambda l: (round(l["y0"], 1), l["x0"]))
        for line in ordered:
            line["order_evidence"] = {"path": path, "rule": "geometric_fallback"}
        return ordered
    lefts = columns["lefts"]
    col_count = len(lefts)
    separation = columns["separation"]
    margin_tolerance = max(9.0, separation * 0.06)
    # --- front matter: title / author row / affiliations above the abstract label.
    # Ordered geometrically (y, then x) because it is not columnar body text.
    page_height = float(page.get("height") or 0)
    abstract_y: float | None = None
    first_page = page.get("pdf_page") == 1
    if first_page:
        for line in sorted(lines, key=lambda l: l["y0"]):
            if re.match(r"^\s*(?:abstract|摘\s*要)\b", line["text"], re.IGNORECASE) and \
                    len(line["text"]) <= 48 and \
                    (not page_height or line["y0"] <= page_height * 0.35):
                abstract_y = line["y0"]
                break
    zone_allowed = bool(first_page and separation >= width * 0.12)
    if not first_page:
        abstract_y = None
    top_matter: list[dict[str, Any]] = []
    body_candidates: list[dict[str, Any]] = []
    if abstract_y is not None:
        for line in sorted(lines, key=lambda l: (l["y0"], l["x0"])):
            (top_matter if line["y0"] < abstract_y - 1 else body_candidates).append(line)
    else:
        zone_open = zone_allowed
        for line in sorted(lines, key=lambda l: (l["y0"], l["x0"])):
            narrow = (line["x1"] - line["x0"]) <= separation * 1.15
            at_margin = abs(line["x0"] - lefts[0]) <= margin_tolerance
            if zone_open and not (narrow and at_margin):
                top_matter.append(line)
            else:
                zone_open = False
                body_candidates.append(line)
    if len(top_matter) > 0.6 * len(lines):
        # the zone rule misfired (e.g. an unreliable column margin): treat everything as body
        body_candidates = sorted(top_matter + body_candidates,
                                 key=lambda item: (round(item["y0"], 1), item["x0"]))
        top_matter = []
    for line in top_matter:
        line["order_evidence"] = {"path": f"{path}>top_matter", "rule": "front_matter_geometric"}
        line["role"] = "front_matter" if line.get("role") == "body" else line.get("role")
    # --- body: column assignment, full-width bands
    span_lines: list[dict[str, Any]] = []
    column_lines: dict[int, list[dict[str, Any]]] = {i: [] for i in range(col_count)}
    for line in body_candidates:
        index = assign_column(line, columns, width)
        if index < 0:
            span_lines.append(line)
        else:
            column_lines[index].append(line)
    ordered_body: list[dict[str, Any]] = []
    if not span_lines:
        for index in range(col_count):
            for line in sorted(column_lines[index], key=lambda l: l["y0"]):
                line["order_evidence"] = {
                    "path": f"{path}>col{index}", "rule": "column_top_to_bottom",
                    "column": index, "column_left": lefts[index],
                }
                ordered_body.append(line)
        return top_matter + ordered_body
    span_lines.sort(key=lambda l: l["y0"])
    bands: list[tuple[float, float, dict | None]] = []
    cursor = -1e9
    for span in span_lines:
        bands.append((cursor, span["y0"], span))
        cursor = span["y1"]
    bands.append((cursor, 1e9, None))
    for band_index, (low, high, span) in enumerate(bands):
        for index in range(col_count):
            members = [l for l in column_lines[index]
                       if low <= (l["y0"] + l["y1"]) / 2 < high]
            for line in sorted(members, key=lambda l: l["y0"]):
                line["order_evidence"] = {
                    "path": f"{path}>band{band_index}>col{index}",
                    "rule": "column_band_top_to_bottom",
                    "column": index, "band": band_index, "column_left": lefts[index],
                }
                ordered_body.append(line)
        if span is not None:
            span["order_evidence"] = {
                "path": f"{path}>span{band_index}", "rule": "full_width_element",
                "band": band_index,
                "width_ratio": round((span["x1"] - span["x0"]) / width, 3) if width else None,
            }
            ordered_body.append(span)
    return top_matter + ordered_body


# --------------------------------------------------------------------------------------
# blocks
# --------------------------------------------------------------------------------------
def _median(values: list[float], default: float = 0.0) -> float:
    values = sorted(v for v in values if v)
    if not values:
        return default
    return values[len(values) // 2]


def build_blocks(page: dict[str, Any], body_size: float) -> list[dict[str, Any]]:
    """Group ordered body lines into paragraph blocks (headings stay separate)."""
    lines = [l for l in page.get("lines", []) if l.get("role") == "body"]
    if not lines:
        page["blocks"] = []
        return []
    heights = [l["y1"] - l["y0"] for l in lines]
    line_height = _median(heights, body_size * 1.2)
    blocks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for line in lines:
        if not current:
            current = [line]
            continue
        prev = current[-1]
        gap = line["y0"] - prev["y1"]
        same_size = abs(line["size"] - prev["size"]) <= 0.35 * max(prev["size"], 1)
        same_column = prev.get("column") == line.get("column")
        size_jump = (line["size"] / max(prev["size"], 0.1)) > 1.12
        indented = (line["x0"] - prev["x0"]) > 1.6 * max(body_size, 1)
        continues_sentence = not prev["text"].rstrip().endswith(("-", ",", ";"))
        new_band = (prev.get("order_evidence", {}).get("band") !=
                    line.get("order_evidence", {}).get("band"))
        if (gap <= 1.45 * line_height and same_size and same_column and not size_jump
                and not new_band and not (indented and continues_sentence)):
            current.append(line)
            continue
        blocks.append(current)
        current = [line]
    if current:
        blocks.append(current)

    result: list[dict[str, Any]] = []
    for index, members in enumerate(blocks):
        text_parts: list[str] = []
        for line in members:
            text = line["text"]
            if text_parts:
                prev_text = text_parts[-1]
                if prev_text.endswith("-") and re.match(r"^[a-z]", text):
                    text_parts[-1] = prev_text[:-1] + text
                else:
                    text_parts.append(text)
            else:
                text_parts.append(text)
        text = normalize_text(" ".join(text_parts))
        text = re.sub(r"-\s+(?=[a-z])", "", text)
        result.append({
            "block_id": f"p{page['pdf_page']:03d}_b{index:03d}",
            "pdf_page": page["pdf_page"],
            "bbox": [round(min(l["x0"] for l in members), 2),
                     round(min(l["y0"] for l in members), 2),
                     round(max(l["x1"] for l in members), 2),
                     round(max(l["y1"] for l in members), 2)],
            "text": text,
            "lines": [{"text": l["text"], "bbox": [l["x0"], l["y0"], l["x1"], l["y1"]],
                       "size": l["size"]} for l in members],
            "size": round(max(l["size"] for l in members), 2),
            "bold": any(l.get("bold") for l in members),
            "line_count": len(members),
            "reading_order": index,
            "column": members[0].get("column"),
            "order_evidence": members[0].get("order_evidence", {}),
            "kind": "body",
        })
    page["blocks"] = result
    return result


# --------------------------------------------------------------------------------------
# document driver
# --------------------------------------------------------------------------------------
def analyze_document(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute body font size, margins, lines, columns, reading order and blocks."""
    for page in pages:
        build_lines(page)
    body_size = estimate_body_size(pages)
    for page in pages:
        mark_figure_text(page, body_size)
    margins = classify_margins(pages)
    column_summary: list[dict[str, Any]] = []
    for page in pages:
        ordered = order_page(page)
        for index, line in enumerate(ordered):
            line["reading_order"] = index
        margin_lines = [l for l in page.get("lines", [])
                        if l.get("role") not in ("body", "front_matter")]
        page["lines"] = margin_lines + ordered
        page["body_line_count"] = len(ordered)
        columns = page.get("column_model")
        column_summary.append({
            "pdf_page": page["pdf_page"],
            "columns": len(columns["lefts"]) if columns else 1,
            "column_lefts": columns["lefts"] if columns else [],
            "confidence": columns["confidence"] if columns else 1.0,
            "body_lines": len(ordered),
        })
        build_rows(page)
        build_blocks(page, body_size)
    for page in pages:
        page["body_font_size"] = body_size
        page["needs_ocr"] = bool(page.get("text_layer_chars", 0) < 40 and
                                 (page.get("image_area_ratio") or 0) > 0.2)
        page["rotated_page"] = bool(abs(float(page.get("rotation") or 0)) % 360 > 0.5)
    return {"body_font_size": body_size, "margins": margins, "columns": column_summary}
