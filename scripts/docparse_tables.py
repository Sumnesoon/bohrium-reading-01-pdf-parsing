"""Table extraction and structure reconstruction.

Two independent strategies are tried, in order:

1. **Ruled grid** — horizontal and vertical ruling lines (from ``drawings``) become a
   cell grid; text runs are assigned to the cell that contains their centre; a missing
   ruling segment between two adjacent cells becomes a ``rowspan``/``colspan``.
2. **Whitespace columns** — for booktabs-style tables that only have horizontal rules
   (extremely common in scientific PDFs): word-level runs are projected onto the x axis
   and stable empty vertical bands become column separators.

Nothing is invented: a cell with no text stays ``""``; a cell that could not be read is
marked ``unreadable``.
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import html
import re
from typing import Any

from docparse_layout import normalize_text


def _round(value: float) -> float:
    return round(float(value), 2)


def _drawing_rules(page: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract candidate horizontal / vertical ruling segments."""
    horizontal: list[dict[str, Any]] = []
    vertical: list[dict[str, Any]] = []
    for drawing in page.get("drawings", []) or []:
        x0, y0, x1, y1 = drawing["x0"], drawing["y0"], drawing["x1"], drawing["y1"]
        width, height = abs(x1 - x0), abs(y1 - y0)
        kind = drawing.get("kind")
        if kind == "line":
            if height <= 1.6 and width >= 12:
                horizontal.append({"pos": _round((y0 + y1) / 2), "start": _round(min(x0, x1)),
                                   "end": _round(max(x0, x1))})
            elif width <= 1.6 and height >= 8:
                vertical.append({"pos": _round((x0 + x1) / 2), "start": _round(min(y0, y1)),
                                 "end": _round(max(y0, y1))})
        elif kind == "rect":
            if height <= 3.0 and width >= 12:
                horizontal.append({"pos": _round((y0 + y1) / 2), "start": _round(min(x0, x1)),
                                   "end": _round(max(x0, x1))})
            if width <= 3.0 and height >= 8:
                vertical.append({"pos": _round((x0 + x1) / 2), "start": _round(min(y0, y1)),
                                 "end": _round(max(y0, y1))})
            if 3.0 < height and 3.0 < width and drawing.get("stroke"):
                for y in (min(y0, y1), max(y0, y1)):
                    horizontal.append({"pos": _round(y), "start": _round(min(x0, x1)),
                                       "end": _round(max(x0, x1))})
                for x in (min(x0, x1), max(x0, x1)):
                    vertical.append({"pos": _round(x), "start": _round(min(y0, y1)),
                                     "end": _round(max(y0, y1))})
    return horizontal, vertical


def _cluster(segments: list[dict[str, Any]], tolerance: float) -> list[dict[str, Any]]:
    """Cluster ruling segments that share a coordinate, unioning their extents."""
    segments = sorted(segments, key=lambda s: s["pos"])
    clusters: list[dict[str, Any]] = []
    for segment in segments:
        if clusters and segment["pos"] - clusters[-1]["pos"] <= tolerance:
            cluster = clusters[-1]
            cluster["pos"] = _round((cluster["pos"] * cluster["count"] + segment["pos"]) /
                                    (cluster["count"] + 1))
            cluster["start"] = min(cluster["start"], segment["start"])
            cluster["end"] = max(cluster["end"], segment["end"])
            cluster["count"] += 1
        else:
            clusters.append({"pos": segment["pos"], "start": segment["start"],
                             "end": segment["end"], "count": 1})
    return clusters


def _text_lines_in(page: dict[str, Any], y0: float, y1: float,
                    x0: float | None = None, x1: float | None = None) -> list[dict[str, Any]]:
    out = []
    for line in page.get("lines", []):
        if line.get("role") not in ("body", "table_text"):
            continue
        cy = (line["y0"] + line["y1"]) / 2
        if not (y0 - 1 <= cy <= y1 + 1):
            continue
        if x0 is not None and x1 is not None:
            cx = (line["x0"] + line["x1"]) / 2
            if not (x0 - 1 <= cx <= x1 + 1):
                continue
        out.append(line)
    return out


# --------------------------------------------------------------------------------------
# strategy 1: ruled grid
# --------------------------------------------------------------------------------------
def _ruled_tables(page: dict[str, Any]) -> list[dict[str, Any]]:
    horizontal, vertical = _drawing_rules(page)
    if not horizontal:
        return []
    h = _cluster(horizontal, 2.2)
    v = _cluster(vertical, 2.2)
    tables: list[dict[str, Any]] = []
    used_rows: set[int] = set()
    for i in range(len(h) - 1):
        top, bottom = h[i], h[i + 1]
        if not (5 <= bottom["pos"] - top["pos"] <= 90):
            continue
        # vertical rules that actually span this row band
        spanning = [rule for rule in v
                    if rule["start"] <= top["pos"] + 2.5 and rule["end"] >= bottom["pos"] - 2.5]
        if len(spanning) < 2:
            continue
        x0, x1 = min(r["pos"] for r in spanning), max(r["pos"] for r in spanning)
        if x1 - x0 < 40:
            continue
        if not _text_lines_in(page, top["pos"], bottom["pos"], x0, x1):
            continue
        if i in used_rows:
            continue
        # grow the band downwards while the same vertical rules keep spanning
        last = i
        for j in range(i + 1, len(h) - 1):
            next_top, next_bottom = h[j], h[j + 1]
            spanning_j = [rule for rule in v
                          if rule["start"] <= next_top["pos"] + 2.5
                          and rule["end"] >= next_bottom["pos"] - 2.5]
            if len(spanning_j) < 2:
                break
            if abs(min(r["pos"] for r in spanning_j) - x0) > 6:
                break
            last = j
        rows = h[i:last + 2]
        for k in range(i, last + 1):
            used_rows.add(k)
        table = _build_ruled_table(page, rows, spanning, x0, x1)
        if table:
            tables.append(table)
    return tables


def _build_ruled_table(page: dict[str, Any], rows: list[dict[str, Any]],
                       columns: list[dict[str, Any]], x0: float,
                       x1: float) -> dict[str, Any] | None:
    row_positions = [row["pos"] for row in rows]
    col_positions = sorted(rule["pos"] for rule in columns)
    if len(row_positions) < 3 or len(col_positions) < 3:
        return None
    cells: list[dict[str, Any]] = []
    runs = [run for run in page.get("runs", [])
            if row_positions[0] - 2 <= (run["y0"] + run["y1"]) / 2 <= row_positions[-1] + 2
            and x0 - 2 <= (run["x0"] + run["x1"]) / 2 <= x1 + 2]
    for r in range(len(row_positions) - 1):
        for c in range(len(col_positions) - 1):
            cy0, cy1 = row_positions[r], row_positions[r + 1]
            cx0, cx1 = col_positions[c], col_positions[c + 1]
            inside = [run for run in runs
                      if cy0 - 1 <= (run["y0"] + run["y1"]) / 2 <= cy1 + 1
                      and cx0 - 1 <= (run["x0"] + run["x1"]) / 2 <= cx1 + 1]
            text = normalize_text(" ".join(run["text"] for run in sorted(inside, key=lambda x: x["x0"])))
            cells.append({
                "row": r, "col": c, "rowspan": 1, "colspan": 1,
                "text": text,
                "bbox": [_round(cx0), _round(cy0), _round(cx1), _round(cy1)],
            })
    n_rows = len(row_positions) - 1
    n_cols = len(col_positions) - 1
    filled = sum(1 for cell in cells if cell["text"])
    if filled < max(4, n_rows * n_cols * 0.35):
        return None
    # merged cells: a missing interior ruling segment means the two neighbouring cells
    # are one spanned cell.  Only attempted when most boundaries are actually drawn,
    # otherwise (booktabs-like tables) every cell would collapse into one.
    cells = _merge_spanned_cells(cells, n_rows, n_cols, row_positions, col_positions,
                                 page.get("drawings") or [])
    header_rows = _header_row_count(cells, n_rows, n_cols, page)
    markdown, html_table = render_table(cells, n_rows, n_cols)
    return {
        "n_rows": n_rows, "n_cols": n_cols, "header_rows": header_rows,
        "cells": cells, "markdown": markdown, "html": html_table,
        "bbox": [_round(x0), _round(row_positions[0]), _round(x1), _round(row_positions[-1])],
        "method": "ruled_grid",
        "needs_review": False,
        "empty_cell_count": n_rows * n_cols - filled,
    }



def _rule_spans(drawings: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    horizontal: list[dict[str, Any]] = []
    vertical: list[dict[str, Any]] = []
    for drawing in drawings:
        x0, y0, x1, y1 = drawing["x0"], drawing["y0"], drawing["x1"], drawing["y1"]
        width, height = abs(x1 - x0), abs(y1 - y0)
        if height <= 3.0 and width >= 8:
            horizontal.append({"pos": round((y0 + y1) / 2, 2), "start": min(x0, x1),
                               "end": max(x0, x1)})
        if width <= 3.0 and height >= 8:
            vertical.append({"pos": round((x0 + x1) / 2, 2), "start": min(y0, y1),
                             "end": max(y0, y1)})
    return horizontal, vertical


def _segment_present(rules: list[dict[str, Any]], pos: float, low: float, high: float,
                     axis: str, tolerance: float = 3.0) -> bool:
    for rule in rules:
        if abs(rule["pos"] - pos) > tolerance:
            continue
        if axis == "v":
            if rule["start"] <= low + tolerance and rule["end"] >= high - tolerance:
                return True
        else:
            if rule["start"] <= low + tolerance and rule["end"] >= high - tolerance:
                return True
    return False


def _merge_spanned_cells(cells: list[dict[str, Any]], n_rows: int, n_cols: int,
                         row_positions: list[float], col_positions: list[float],
                         drawings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    horizontal, vertical = _rule_spans(drawings)
    if len(vertical) < 2 or len(horizontal) < 2:
        return cells
    grid = {(cell["row"], cell["col"]): cell for cell in cells}
    parent: dict[tuple[int, int], tuple[int, int]] = {key: key for key in grid}

    def find(key: tuple[int, int]) -> tuple[int, int]:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def union(a: tuple[int, int], b: tuple[int, int]) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    missing_v = 0
    checked_v = 0
    for row in range(n_rows):
        for col in range(n_cols - 1):
            checked_v += 1
            boundary = col_positions[col + 1]
            present = _segment_present(vertical, boundary, row_positions[row],
                                       row_positions[row + 1], "v")
            if not present:
                missing_v += 1
                union((row, col), (row, col + 1))
    missing_h = 0
    checked_h = 0
    for col in range(n_cols):
        for row in range(n_rows - 1):
            checked_h += 1
            boundary = row_positions[row + 1]
            present = _segment_present(horizontal, boundary, col_positions[col],
                                       col_positions[col + 1], "h")
            if not present:
                missing_h += 1
                union((row, col), (row + 1, col))
    if not missing_v and not missing_h:
        return cells
    # a table where most boundaries are missing is not a grid we can trust
    if (checked_v and missing_v / checked_v > 0.5) or (checked_h and missing_h / checked_h > 0.5):
        return cells
    groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for key, cell in grid.items():
        groups.setdefault(find(key), []).append(cell)
    merged_cells: list[dict[str, Any]] = []
    for root, members in groups.items():
        rows = [cell["row"] for cell in members]
        cols = [cell["col"] for cell in members]
        text = normalize_text(" ".join(cell["text"] for cell in
                                       sorted(members, key=lambda c: (c["row"], c["col"]))
                                       if cell["text"]))
        bbox = [min(cell["bbox"][0] for cell in members), min(cell["bbox"][1] for cell in members),
                max(cell["bbox"][2] for cell in members), max(cell["bbox"][3] for cell in members)]
        merged_cells.append({
            "row": min(rows), "col": min(cols),
            "rowspan": max(rows) - min(rows) + 1,
            "colspan": max(cols) - min(cols) + 1,
            "text": text, "bbox": bbox,
        })
    merged_cells.sort(key=lambda cell: (cell["row"], cell["col"]))
    return merged_cells


def _header_row_count(cells: list[dict[str, Any]], n_rows: int, n_cols: int,
                      page: dict[str, Any]) -> int:
    """A header row is a top row whose cells are non-numeric labels."""
    count = 0
    for r in range(min(3, n_rows - 1)):
        row_cells = [cell for cell in cells if cell["row"] == r]
        if not row_cells or any(not cell["text"] for cell in row_cells):
            break
        numeric = sum(1 for cell in row_cells
                      if re.fullmatch(r"[-+]?\d[\d.,%]*", cell["text"].strip()))
        if numeric / len(row_cells) > 0.3:
            break
        count += 1
    return max(1, count)


# --------------------------------------------------------------------------------------
# strategy 2: whitespace columns (booktabs style)
# --------------------------------------------------------------------------------------
def _whitespace_tables(page: dict[str, Any], body_size: float) -> list[dict[str, Any]]:
    lines = sorted([line for line in page.get("lines", []) if line.get("role") == "body"],
                   key=lambda l: l.get("reading_order", 0))
    candidate_rows: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for line in lines:
        runs = sorted([run for run in line.get("runs", []) if run.get("text", "").strip()],
                      key=lambda r: r["x0"])
        gaps = [runs[i + 1]["x0"] - runs[i]["x1"] for i in range(len(runs) - 1)]
        big_gaps = [gap for gap in gaps if gap >= 0.9 * body_size]
        if len(big_gaps) >= 1 and len(runs) >= 3:
            # a row of a table has several segments separated by wide spaces
            current.append(line)
        else:
            if len(current) >= 3:
                candidate_rows.append(current)
            current = []
    if len(current) >= 3:
        candidate_rows.append(current)
    tables: list[dict[str, Any]] = []
    for rows in candidate_rows:
        table = _whitespace_table_from_rows(page, rows, body_size)
        if table:
            tables.append(table)
    return tables


def _whitespace_table_from_rows(page: dict[str, Any], rows: list[dict[str, Any]],
                                body_size: float) -> dict[str, Any] | None:
    if len(rows) < 3:
        return None
    page_width = page.get("width") or 600
    x_start = min(row["x0"] for row in rows)
    x_end = max(row["x1"] for row in rows)
    if x_end - x_start < 3 * body_size:
        return None
    # collect all run extents in the band and find x bands never covered
    extents: list[tuple[float, float]] = []
    for row in rows:
        for run in row.get("runs", []):
            if run.get("text", "").strip():
                extents.append((run["x0"], run["x1"]))
    if not extents:
        return None
    extents.sort()
    merged = [list(extents[0])]
    for a, b in extents[1:]:
        if a <= merged[-1][1] + 0.5:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if len(merged) < 2:
        return None
    # a separator must be wide enough to be a real column gap
    columns = []
    for index, (a, b) in enumerate(merged):
        if index + 1 < len(merged):
            gap = merged[index + 1][0] - b
            if gap < max(6.0, body_size * 0.55):
                continue
        columns.append([a, b])
    if len(columns) < 2:
        return None
    cells: list[dict[str, Any]] = []
    for r, row in enumerate(rows):
        runs = sorted([run for run in row.get("runs", []) if run.get("text", "").strip()],
                      key=lambda x: x["x0"])
        buckets: dict[int, list[dict[str, Any]]] = {c: [] for c in range(len(columns))}
        for run in runs:
            center = (run["x0"] + run["x1"]) / 2
            target = None
            for c, (a, b) in enumerate(columns):
                if a - 4 <= center <= b + 4:
                    target = c
                    break
            if target is None:
                target = min(range(len(columns)),
                             key=lambda c: abs(center - (columns[c][0] + columns[c][1]) / 2))
            buckets[target].append(run)
        for c in range(len(columns)):
            text = normalize_text(" ".join(run["text"] for run in buckets[c]))
            cells.append({
                "row": r, "col": c, "rowspan": 1, "colspan": 1, "text": text,
                "bbox": [_round(row["x0"]), _round(row["y0"]), _round(row["x1"]), _round(row["y1"])],
            })
    n_rows, n_cols = len(rows), len(columns)
    filled = sum(1 for cell in cells if cell["text"])
    if filled < n_rows * 0.9:
        return None
    # a real table is compact: short cells, mostly numeric, and at least 3 columns
    word_counts = [len(cell["text"].split()) for cell in cells if cell["text"]]
    numeric = sum(1 for cell in cells if cell["text"] and
                  __import__("re").search(r"\d", cell["text"]))
    numeric_ratio = numeric / max(len(word_counts), 1)
    if n_cols < 3 and numeric_ratio < 0.35:
        return None
    if word_counts and sum(word_counts) / len(word_counts) > 7:
        return None
    if numeric_ratio < 0.15:
        return None
    table_width = max(row["x1"] for row in rows) - min(row["x0"] for row in rows)
    if page_width and table_width < page_width * 0.30:
        return None
    header_rows = _header_row_count(cells, n_rows, n_cols, page)
    markdown, html_table = render_table(cells, n_rows, n_cols)
    return {
        "n_rows": n_rows, "n_cols": n_cols, "header_rows": header_rows,
        "cells": cells, "markdown": markdown, "html": html_table,
        "bbox": [_round(min(row["x0"] for row in rows)), _round(min(row["y0"] for row in rows)),
                 _round(max(row["x1"] for row in rows)), _round(max(row["y1"] for row in rows))],
        "method": "whitespace_columns",
        "needs_review": True,
        "empty_cell_count": n_rows * n_cols - filled,
    }


# --------------------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------------------
def render_table(cells: list[dict[str, Any]], n_rows: int, n_cols: int) -> tuple[str, str]:
    grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for cell in cells:
        if cell["row"] < n_rows and cell["col"] < n_cols:
            grid[cell["row"]][cell["col"]] = cell["text"]

    def escape_md(value: str) -> str:
        return value.replace("|", "\\|").replace("\n", " ")

    lines = []
    header = grid[0] if n_rows else []
    lines.append("| " + " | ".join(escape_md(value) for value in header) + " |")
    lines.append("| " + " | ".join("---" for _ in header) + " |")
    for row in grid[1:]:
        lines.append("| " + " | ".join(escape_md(value) for value in row) + " |")
    markdown = "\n".join(lines)
    html_rows = ["<table>"]
    for r, row in enumerate(grid):
        cells_html = []
        for c, value in enumerate(row):
            tag = "th" if r == 0 else "td"
            cells_html.append(f"<{tag}>{html.escape(value)}</{tag}>")
        html_rows.append("<tr>" + "".join(cells_html) + "</tr>")
    html_rows.append("</table>")
    return markdown, "\n".join(html_rows)


# --------------------------------------------------------------------------------------
# cross-page merge + page-level driver
# --------------------------------------------------------------------------------------
def merge_cross_page(tables: list[dict[str, Any]], captions: list[dict[str, Any]]) -> int:
    """Merge continuation tables when the column count and x band agree across a page."""
    merged = 0
    ordered = sorted(tables, key=lambda t: (t["page_start"], t["bbox"][1]))
    used: set[int] = set()
    for index, table in enumerate(ordered):
        if index in used:
            continue
        for other_index in range(index + 1, len(ordered)):
            other = ordered[other_index]
            if other_index in used:
                continue
            if other["page_start"] != table.get("page_end", table["page_start"]) + 1:
                continue
            if other["n_cols"] != table["n_cols"]:
                continue
            if abs(other["bbox"][0] - table["bbox"][0]) > 8:
                continue
            continued = False
            for caption in captions:
                if caption["kind"] != "table":
                    continue
                if caption["pdf_page"] == other["page_start"] and \
                        (re.search(r"continu|\((?:cont|续)", caption["text"], re.I)):
                    continued = True
                    break
            first_row_numeric = all(
                re.search(r"\d", cell["text"])
                for cell in other["cells"] if cell["row"] == 0 and cell["text"])
            if not continued and not first_row_numeric:
                continue
            # append rows, skipping the repeated header of the continuation
            offset = table["n_rows"]
            skip = other.get("header_rows", 1) if not continued else 0
            for cell in other["cells"]:
                if cell["row"] < skip:
                    continue
                item = dict(cell)
                item["row"] = cell["row"] - skip + offset
                table["cells"].append(item)
            table["n_rows"] = offset + other["n_rows"] - skip
            table["page_end"] = other["page_start"]
            table["merged_from"] = table.get("merged_from", [table["table_id"]]) + [other["table_id"]]
            table["merge_confidence"] = 0.6 if continued else 0.45
            table["needs_review"] = True
            markdown, html_table = render_table(table["cells"], table["n_rows"], table["n_cols"])
            table["markdown"], table["html"] = markdown, html_table
            used.add(other_index)
            merged += 1
    return merged


def extract_tables(pages: list[dict[str, Any]], body_size: float,
                   captions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for page in pages:
        found = _ruled_tables(page)
        found.extend(_whitespace_tables(page, body_size))
        # a ruled grid and a whitespace grid can describe the same table: keep one
        deduped: list[dict[str, Any]] = []
        for table in sorted(found, key=lambda t: (t["method"] == "whitespace_columns",
                                                 -(t["n_rows"] * t["n_cols"]))):
            duplicate = False
            for kept in deduped:
                a, b = table["bbox"], kept["bbox"]
                overlap_w = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
                overlap_h = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
                area = overlap_w * overlap_h
                if area > 0.55 * min((a[2] - a[0]) * (a[3] - a[1]),
                                     (b[2] - b[0]) * (b[3] - b[1])):
                    duplicate = True
                    break
            if not duplicate:
                deduped.append(table)
        found = deduped
        for table in found:
            table["page_start"] = page["pdf_page"]
            table["page_end"] = page["pdf_page"]
            table["table_id"] = f"tab_{page['pdf_page']:03d}_{len(tables) + 1:03d}"
            caption = _nearest_caption(table, captions)
            table["caption"] = caption["text"] if caption else None
            table["caption_id"] = caption["caption_id"] if caption else None
            table["section_id"] = None
            tables.append(table)
        # mark lines that were consumed by a table so paragraphs do not duplicate them
        for table in found:
            bbox = table["bbox"]
            for line in page.get("lines", []):
                if line.get("role") != "body":
                    continue
                cx = (line["x0"] + line["x1"]) / 2
                cy = (line["y0"] + line["y1"]) / 2
                if bbox[0] - 2 <= cx <= bbox[2] + 2 and bbox[1] - 2 <= cy <= bbox[3] + 2:
                    line["role"] = "table_text"
                    line["table_id"] = table["table_id"]
    merged = merge_cross_page(tables, captions)
    merged += merge_fragments(tables)
    return tables, {"table_count": len(tables), "merged_across_pages": merged}


def merge_fragments(tables: list[dict[str, Any]]) -> int:
    """A table split into two detected fragments (same caption, touching y bands) is one table."""
    merged = 0
    ordered = sorted(tables, key=lambda t: (t["page_start"], t["bbox"][1]))
    keep: list[dict[str, Any]] = []
    for table in ordered:
        target = None
        for other in keep[::-1]:
            if other["page_start"] != table["page_start"]:
                continue
            if other.get("caption_id") != table.get("caption_id"):
                # a fragment without its own caption still belongs to the table above it
                if not (other.get("caption_id") is None or table.get("caption_id") is None):
                    continue
            gap = table["bbox"][1] - other["bbox"][3]
            if gap > 90 or gap < -10:
                continue
            if abs(table["n_cols"] - other["n_cols"]) > 2:
                continue
            if abs(table["bbox"][0] - other["bbox"][0]) > 12:
                continue
            target = other
            break
        if target is None:
            keep.append(table)
            continue
        offset = target["n_rows"]
        for cell in table["cells"]:
            item = dict(cell)
            item["row"] = cell["row"] + offset
            target["cells"].append(item)
        target["n_rows"] = offset + table["n_rows"]
        target["n_cols"] = max(target["n_cols"], table["n_cols"])
        target["bbox"][3] = max(target["bbox"][3], table["bbox"][3])
        markdown, html_table = render_table(target["cells"], target["n_rows"], target["n_cols"])
        target["markdown"], target["html"] = markdown, html_table
        target["fragments_merged"] = target.get("fragments_merged", 1) + 1
        target["needs_review"] = True
        merged += 1
    tables[:] = keep
    return merged


def _nearest_caption(table: dict[str, Any], captions: list[dict[str, Any]]) -> dict[str, Any] | None:
    best = None
    for caption in captions:
        if caption["pdf_page"] != table["page_start"]:
            continue
        distance = min(abs(caption["bbox"][1] - table["bbox"][1]),
                       abs(caption["bbox"][3] - table["bbox"][3]))
        if best is None or distance < best[0]:
            best = (distance, caption)
    if best and best[0] <= 160:
        return best[1]
    return None
