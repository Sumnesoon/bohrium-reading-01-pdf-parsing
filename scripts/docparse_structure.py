"""Document structure: title, authors, abstract, sections, references, captions,
footnotes, figures and formula blocks.

Every structural element carries an evidence record (page, bbox, quote, rule) so a
reviewer can re-check the decision instead of trusting it.
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import re
import unicodedata
from collections import Counter
from typing import Any, Iterable

from docparse_layout import normalize_text, verbatim_key

ABSTRACT_RE = re.compile(r"^\s*(?:abstract|a\s*b\s*s\s*t\s*r\s*a\s*c\s*t|摘\s*要)\b[.:：]?\s*(.*)$",
                         re.IGNORECASE)
KEYWORDS_RE = re.compile(r"^\s*(?:key\s*words?|keywords|索引词|关键词)\s*[:\-–—]?\s*(.*)$",
                         re.IGNORECASE)
CAPTION_RE = re.compile(
    r"^\s*(?P<label>(?:figure|fig\.?|table|algorithm|listing|scheme|图|表|算法)\s*"
    r"(?P<number>\d{1,3}[A-Za-z]?|[IVXLC]{1,6}))\s*[.:：\-–—]?\s*(?P<rest>.*)$",
    re.IGNORECASE)
NUMBERED_HEADING_RE = re.compile(
    r"^(?P<number>(?:\d{1,2})(?:\.\d{1,2}){0,4}|[A-Z](?:\.\d{1,2}){0,4}|"
    r"[IVXLC]{1,6}(?:\.\d{1,2}){0,3})\.?\s+(?P<title>\S.*)$")
ROMAN_RE = re.compile(r"^[IVXLC]{1,6}$")
NAMED_HEADINGS = {
    "abstract", "introduction", "background", "related work", "related works",
    "preliminaries", "method", "methods", "methodology", "approach", "our approach",
    "model", "experiments", "experiment", "experimental setup", "experimental results",
    "evaluation", "results", "results and discussion", "discussion", "analysis",
    "ablation study", "ablation", "conclusion", "conclusions", "conclusion and future work",
    "future work", "references", "bibliography", "acknowledgments", "acknowledgements",
    "acknowledgment", "acknowledgement", "appendix", "appendices", "supplementary material",
    "supplementary materials", "limitations", "ethics statement", "broader impact",
    "摘要", "引言", "相关工作", "方法", "实验", "结果", "讨论", "结论", "参考文献", "致谢", "附录",
}
REFERENCES_TITLES = {"references", "bibliography", "参考文献", "literature cited"}
MATH_CHARS = set("∑∫∏√≈≤≥≠≡±∓×÷·⋅∂∇∞∈∉⊂⊃∪∩→←↔⇒⇔∀∃αβγδεζηθικλμνξοπρστυφχψω"
                 "ΓΔΘΛΞΠΣΦΨΩ¡¿")
MATH_FONT_RE = re.compile(r"(cmmi|cmsy|cmex|msam|msbm|symbol|math|stix|mt-?extra|lmroman)", re.I)


def _evidence(rule: str, line_or_block: dict[str, Any], quote: str, **extra: Any) -> dict[str, Any]:
    bbox = line_or_block.get("bbox")
    if bbox is None:
        bbox = [line_or_block.get("x0", 0), line_or_block.get("y0", 0),
                line_or_block.get("x1", 0), line_or_block.get("y1", 0)]
    evidence = {"rule": rule, "quote": quote[:240], "bbox": [round(float(v), 2) for v in bbox]}
    evidence.update(extra)
    return evidence


def _content_lines(page: dict[str, Any]) -> list[dict[str, Any]]:
    return [l for l in page.get("lines", []) if l.get("role") in ("body", "front_matter")]


def _is_math_line(line: dict[str, Any]) -> bool:
    text = line["text"]
    if not text:
        return False
    math = sum(1 for ch in text if ch in MATH_CHARS or unicodedata.category(ch) == "Sm")
    fonts = " ".join(str((r or {}).get("font", "")) for r in line.get("runs", []))
    if MATH_FONT_RE.search(fonts):
        return True
    return math >= 2 and math / max(len(text), 1) > 0.12


# --------------------------------------------------------------------------------------
# title / authors / abstract
# --------------------------------------------------------------------------------------
def detect_title(pages: list[dict[str, Any]], metadata: dict[str, Any]) -> dict[str, Any] | None:
    if not pages:
        return None
    page = pages[0]
    lines = [l for l in _content_lines(page) if l.get("role") == "front_matter"] or _content_lines(page)
    if not lines:
        return None
    top = min(l["y0"] for l in lines)
    page_height = page.get("height") or 800
    candidates = [l for l in lines if l["y0"] <= top + page_height * 0.22]
    if not candidates:
        return None
    largest = max(candidates, key=lambda l: (round(l["size"], 1), len(l["text"])))
    max_size = largest["size"]
    title_lines = [l for l in sorted(candidates, key=lambda l: l["y0"])
                   if abs(l["size"] - max_size) <= 0.35 and not CAPTION_RE.match(l["text"])]
    if not title_lines:
        return None
    # keep only the contiguous run that contains the largest line
    index = title_lines.index(largest)
    group = [largest]
    for line in reversed(title_lines[:index]):
        if largest["y0"] - line["y0"] < 3 * max_size:
            group.insert(0, line)
        else:
            break
    for line in title_lines[index + 1:]:
        if line["y0"] - group[-1]["y0"] < 3 * max_size:
            group.append(line)
        else:
            break
    text = normalize_text(" ".join(l["text"] for l in group))
    metadata_title = normalize_text(str(metadata.get("Title") or ""))
    confidence = 0.8
    note = None
    if metadata_title and verbatim_key(metadata_title)[:40] == verbatim_key(text)[:40]:
        confidence = 0.95
        note = "pdf_metadata_title_matches"
    elif metadata_title:
        note = "pdf_metadata_title_differs"
    return {
        "title": text,
        "pdf_page": page["pdf_page"],
        "bbox": [round(min(l["x0"] for l in group), 2), round(min(l["y0"] for l in group), 2),
                 round(max(l["x1"] for l in group), 2), round(max(l["y1"] for l in group), 2)],
        "font_size": group[0]["size"],
        "line_count": len(group),
        "confidence": confidence,
        "metadata_title": metadata_title or None,
        "note": note,
        "evidence": [_evidence("largest_font_on_first_page", l, l["text"]) for l in group],
    }


def detect_authors(pages: list[dict[str, Any]], title: dict[str, Any] | None) -> dict[str, Any]:
    """Author row / affiliation block / emails from the page-1 front matter."""
    result = {"authors": [], "author_line": None, "affiliations": [], "emails": [],
              "evidence": []}
    if not pages:
        return result
    page = pages[0]
    lines = sorted(_content_lines(page), key=lambda l: l["y0"])
    if not lines:
        return result
    title_bottom = (title or {}).get("bbox", [0, 0, 0, 0])[3] if title else -1
    abstract_y = None
    for line in lines:
        if ABSTRACT_RE.match(line["text"]):
            abstract_y = line["y0"]
            break
    window = [l for l in lines if l["y0"] > title_bottom + 1
              and (abstract_y is None or l["y0"] < abstract_y - 1)]
    email_re = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    for line in window:
        for email in email_re.findall(line["text"]):
            if email not in result["emails"]:
                result["emails"].append(email)
                result["evidence"].append(_evidence("email_pattern", line, email))
    # author row: the first non-email, non-affiliation line with several capitalised names
    name_line = None
    for line in window:
        text = line["text"]
        if email_re.search(text) or len(text) < 4:
            continue
        if re.match(r"^\s*(?:abstract|摘要)", text, re.I):
            continue
        if re.search(r"universit|institut|department|laborator|college|school|corporation|"
                     r"research|academy|company|大学|学院|研究所", text, re.I):
            continue
        tokens = [t for t in re.split(r"[,;]|\d|\*|†|‡", text) if len(t.strip()) > 2]
        capitals = sum(1 for t in tokens if re.match(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*", t.strip()))
        if capitals >= 2 or (capitals >= 1 and len(tokens) == 1):
            name_line = line
            result["author_line"] = text
            result["authors"] = [normalize_text(t) for t in tokens if t.strip()]
            result["evidence"].append(_evidence("author_name_pattern", line, text))
            break
    for line in window:
        if name_line is not None and line is name_line:
            continue
        if re.search(r"universit|institut|department|laborator|college|school|corporation|"
                     r"research|academy|company|大学|学院|研究所|center|centre", line["text"], re.I):
            result["affiliations"].append({"text": line["text"],
                                           "bbox": [line["x0"], line["y0"], line["x1"], line["y1"]],
                                           "pdf_page": line["pdf_page"] if "pdf_page" in line else page["pdf_page"]})
            result["evidence"].append(_evidence("affiliation_pattern", line, line["text"]))
    return result


def detect_abstract(pages: list[dict[str, Any]], body_size: float) -> dict[str, Any]:
    """Abstract text from the Abstract heading up to the next heading."""
    for page in pages[:3]:
        lines = sorted(_content_lines(page), key=lambda l: l.get("reading_order", 0))
        for index, line in enumerate(lines):
            match = ABSTRACT_RE.match(line["text"])
            if not match:
                continue
            parts = [match.group(1).strip()] if match.group(1).strip() else []
            collected = [line]
            prev = line
            for nxt in lines[index + 1:]:
                if CAPTION_RE.match(nxt["text"]) or _looks_like_heading(nxt, body_size, body_size):
                    break
                if abs((nxt.get("size") or 0) - (line.get("size") or 0)) > 0.32 * max(line.get("size", 10), 1):
                    break
                if nxt["y0"] < prev["y1"] - 60:
                    break
                if nxt["y0"] - prev["y1"] > 2.4 * max(line.get("size", 10), 1):
                    break
                parts.append(nxt["text"])
                collected.append(nxt)
                prev = nxt
                if len(" ".join(parts)) > 6000:
                    break
            text = normalize_text(" ".join(parts))
            if len(text) > 40:
                return {
                    "text": text,
                    "pdf_page": page["pdf_page"],
                    "bbox": [round(min(l["x0"] for l in collected), 2),
                             round(min(l["y0"] for l in collected), 2),
                             round(max(l["x1"] for l in collected), 2),
                             round(max(l["y1"] for l in collected), 2)],
                    "label_detected": True,
                    "evidence": [_evidence("abstract_heading", line, line["text"])],
                }
    if pages:
        page = pages[0]
        for block in page.get("blocks", [])[:6]:
            if len(block["text"]) > 200 and not CAPTION_RE.match(block["text"]):
                return {
                    "text": block["text"], "pdf_page": page["pdf_page"],
                    "bbox": block["bbox"], "label_detected": False,
                    "confidence": 0.4,
                    "evidence": [_evidence("widest_leading_paragraph_no_label", block,
                                           block["text"])],
                }
    return {"text": "", "pdf_page": None, "bbox": None, "label_detected": False,
            "confidence": 0.0, "evidence": []}


def detect_keywords(pages: list[dict[str, Any]]) -> list[str]:
    for page in pages[:3]:
        for line in page.get("lines", []):
            match = KEYWORDS_RE.match(line["text"])
            if match:
                raw = match.group(1) or ""
                return [normalize_text(part) for part in re.split(r"[;,，；]", raw) if part.strip()]
    return []


# --------------------------------------------------------------------------------------
# headings / sections
# --------------------------------------------------------------------------------------
def _looks_like_heading(line: dict[str, Any], body_size: float, max_size: float) -> bool:
    text = line["text"]
    if not text or len(text) > 160:
        return False
    if CAPTION_RE.match(text) or _is_math_line(line):
        return False
    if re.search(r"[=<>+\u2212\u00d7\u00f7\u2264\u2265\u2248\u2211\u222b]", text):
        return False
    if text.rstrip().endswith((".", "。", ";", "；", ",", "，")):
        return False
    size = line.get("size", 0) or 0
    # figure / table labels and margin stamps are set smaller than body text
    if body_size and size and size < body_size * 0.95:
        return False
    if re.search(r"arXiv:\d{4}\.\d{4,5}|doi:|https?://", text, re.I):
        return False
    if line.get("x0", 0) < 24:
        return False
    numeric_tokens = [tok for tok in text.split() if re.fullmatch(r"[-+]?\d[\d.,%]*", tok)]
    if len(numeric_tokens) >= 3:
        return False
    if len(text.split()) > 16:
        return False
    numbered = NUMBERED_HEADING_RE.match(text)
    lowered = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", text).strip().lower()
    named = lowered in NAMED_HEADINGS or lowered.rstrip(":") in NAMED_HEADINGS
    if numbered:
        # reject table-like / numeric lines and body sentences that merely start with a number
        rest = numbered.group("title")
        number = numbered.group("number")
        if not re.search(r"[A-Za-z\u4e00-\u9fff]", rest) or len(rest) < 2:
            return False
        parts = [part for part in number.split(".") if part]
        if not parts:
            return False
        if parts[0].isdigit() and not (1 <= int(parts[0]) <= 40):
            return False
        if any(part.isdigit() and int(part) > 60 for part in parts[1:]):
            return False
        if re.match(r"^\d", rest):
            return False
        if len(rest.split()) > 12 or len(rest) > 90:
            return False
        if re.search(r"\b(?:the|of|and|to|in|for|with|that|which|is|are|was|were|we|our)$",
                     rest.strip(), re.I):
            return False
        if rest[:1].islower() and not re.match(r"^[a-z]\s", rest):
            return False
        return True
    if named:
        return True
    if size >= body_size * 1.18 and len(text.split()) <= 14:
        return True
    if line.get("bold") and size >= body_size * 1.02 and len(text.split()) <= 12:
        return True
    return False


def _heading_level(line: dict[str, Any], body_size: float) -> tuple[int, str, str]:
    text = line["text"]
    match = NUMBERED_HEADING_RE.match(text)
    if match:
        number = match.group("number")
        if ROMAN_RE.fullmatch(number):
            return 1, number, "roman_numeral"
        depth = number.count(".")
        if re.match(r"^[A-Z](?:\.\d+)*$", number):
            return min(depth + 1, 4), number, "appendix_letter_numbering"
        return min(depth + 1, 4), number, "decimal_numbering"
    lowered = re.sub(r"^\s*", "", text).strip().lower().rstrip(":")
    if lowered in REFERENCES_TITLES:
        return 1, "", "references_title"
    if lowered in NAMED_HEADINGS:
        for level in (1,):
            return level, "", "named_heading"
    size = line.get("size", 0) or 0
    if size >= body_size * 1.3:
        return 1, "", "large_font_heading"
    if size >= body_size * 1.12:
        return 2, "", "medium_font_heading"
    return 2, "", "bold_heading"


def detect_sections(pages: list[dict[str, Any]], body_size: float) -> list[dict[str, Any]]:
    """Detect headings and build the section tree with page ranges."""
    found: list[dict[str, Any]] = []
    for page in pages:
        lines = sorted([l for l in page.get("lines", []) if l.get("role") == "body"],
                       key=lambda l: l.get("reading_order", 0))
        skip_next = False
        for idx, line in enumerate(lines):
            if skip_next:
                skip_next = False
                continue
            if not _looks_like_heading(line, body_size, body_size):
                continue
            title = normalize_text(line["text"])
            # a heading wrapped onto a second line ("3.4 Online Indexing: Computing & Storing" /
            # "Document Embeddings") shares size and weight with the next line
            if idx + 1 < len(lines):
                nxt = lines[idx + 1]
                gap = nxt["y0"] - line["y1"]
                same_size = abs((nxt.get("size") or 0) - (line.get("size") or 0)) <= 0.4
                short = len(nxt["text"].split()) <= 8
                if (same_size and short and gap <= 1.6 * max(line.get("size", 10), 1)
                        and not title.rstrip().endswith((".", "。", ":", "：", ";", "；"))
                        and nxt["text"][:1].isupper()
                        and not NUMBERED_HEADING_RE.match(nxt["text"])
                        and (nxt.get("bold") or (nxt.get("size") or 0) > body_size * 1.05)):
                    title = normalize_text(title + " " + nxt["text"])
                    skip_next = True
            run_in_body = None
            # a run-in heading is followed on the same line by the body text it introduces
            run_in = re.match(r"^(\d+(?:\.\d+)+)\s+([^.]{2,80})\.\s+(\S.{20,})$", title)
            if run_in:
                title = normalize_text(f"{run_in.group(1)} {run_in.group(2)}")
                run_in_body = run_in.group(3)
            level, number, rule = _heading_level({"text": title, "size": line["size"],
                                                  "bold": line.get("bold")}, body_size)
            found.append({
                "title": title,
                "level": level,
                "number": number,
                "run_in_body": run_in_body,
                "pdf_page": page["pdf_page"],
                "bbox": [line["x0"], line["y0"], line["x1"], line["y1"]],
                "font_size": line["size"],
                "bold": bool(line.get("bold")),
                "reading_order": line.get("reading_order", 0),
                "rule": rule,
                "confidence": round(min(0.95, 0.55 + (0.2 if number else 0) +
                                        (0.15 if line.get("bold") else 0) +
                                        (0.1 if line["size"] > body_size * 1.1 else 0)), 2),
            })
    # de-duplicate a heading detected twice (same text, same page, close y)
    deduped: list[dict[str, Any]] = []
    for item in found:
        if deduped and deduped[-1]["title"] == item["title"] and \
                deduped[-1]["pdf_page"] == item["pdf_page"] and \
                abs(deduped[-1]["bbox"][1] - item["bbox"][1]) < 6:
            continue
        deduped.append(item)
    sections: list[dict[str, Any]] = []
    for index, item in enumerate(deduped):
        section_id = f"sec_{index + 1:03d}"
        sections.append({
            "section_id": section_id,
            "title": item["title"],
            "level": item["level"],
            "number": item["number"] or None,
            "pdf_page_start": item["pdf_page"],
            "pdf_page_end": item["pdf_page"],
            "heading_bbox": item["bbox"],
            "run_in_body": item.get("run_in_body"),
            "segmentation_evidence": {
                "rule": item["rule"], "font_size": item["font_size"],
                "body_font_size": body_size, "bold": item["bold"],
                "quote": item["title"], "confidence": item["confidence"],
                "needs_review": item["confidence"] < 0.7,
            },
            "children": [],
        })
    if not sections:
        return [{
            "section_id": "sec_000", "title": "Document body", "level": 0, "number": None,
            "pdf_page_start": 1, "pdf_page_end": len(pages),
            "heading_bbox": None,
            "segmentation_evidence": {"rule": "no_heading_found", "needs_review": True,
                                      "confidence": 0.2},
            "children": [],
        }]
    if sections[0]["pdf_page_start"] > 1 or _first_content_before(pages, sections[0]):
        sections.insert(0, {
            "section_id": "sec_000", "title": "Front matter", "level": 0, "number": None,
            "pdf_page_start": 1, "pdf_page_end": sections[0]["pdf_page_start"],
            "heading_bbox": None,
            "segmentation_evidence": {"rule": "front_matter_before_first_heading",
                                      "needs_review": True, "confidence": 0.6},
            "children": [],
        })
    # tree
    stack: list[dict[str, Any]] = []
    for section in sections:
        while stack and stack[-1]["level"] >= section["level"]:
            stack.pop()
        if stack:
            stack[-1]["children"].append(section["section_id"])
            section["parent_id"] = stack[-1]["section_id"]
        else:
            section["parent_id"] = None
        stack.append(section)
    return sections


def _first_content_before(pages: list[dict[str, Any]], section: dict[str, Any]) -> bool:
    first = pages[0] if pages else None
    if not first:
        return False
    for block in first.get("blocks", []):
        if block["pdf_page"] < section["pdf_page_start"]:
            return True
        if block["pdf_page"] == section["pdf_page_start"] and block["bbox"][1] < section["heading_bbox"][1] - 2:
            return True
    return False


def assign_sections(pages: list[dict[str, Any]], sections: list[dict[str, Any]]) -> None:
    """Attach every block to a section and compute real page ranges."""
    ordered = sorted(sections, key=lambda s: (s["pdf_page_start"],
                                              (s["heading_bbox"] or [0, -1])[1]))
    heading_index: dict[tuple[int, float], str] = {}
    for section in sections:
        bbox = section.get("heading_bbox")
        if bbox:
            heading_index[(section["pdf_page_start"], round(bbox[1], 1))] = section["section_id"]
    current = ordered[0]["section_id"] if ordered else None
    for page in pages:
        for block in page.get("blocks", []):
            key = (block["pdf_page"], round(block["bbox"][1], 1))
            if key in heading_index:
                current = heading_index[key]
                block["is_heading"] = True
            block["section_id"] = current
    by_id = {s["section_id"]: s for s in sections}
    for section in sections:
        assigned = [b for page in pages for b in page.get("blocks", [])
                    if b.get("section_id") == section["section_id"]]
        if assigned:
            section["pdf_page_start"] = min(section["pdf_page_start"],
                                            min(b["pdf_page"] for b in assigned)) \
                if section["section_id"] != "sec_000" else section["pdf_page_start"]
            section["pdf_page_end"] = max(b["pdf_page"] for b in assigned)
            section["block_count"] = len(assigned)
        else:
            section["block_count"] = 0


# --------------------------------------------------------------------------------------
# references / footnotes / captions / figures / formulas
# --------------------------------------------------------------------------------------
REFERENCE_ENTRY_RE = re.compile(
    r"^\s*(?:\[(?P<num1>\d{1,3})\]|(?P<num2>\d{1,3})[.)]\s|[A-Z][a-z]+,\s+[A-Z]\.)")


AUTHOR_YEAR_RE = re.compile(
    r"^(?:\[\d{1,3}\]|\d{1,3}[.)]\s+)?[A-Z][\w\u2019'\-]+"
    r".{0,170}?(?:19|20)\d{2}[a-z]?[.]?\s")
BULLET_REF_RE = re.compile(r"^(?:\[\d{1,3}\]|\d{1,3}[.)])\s+\S")


def detect_references(pages: list[dict[str, Any]], sections: list[dict[str, Any]],
                      body_size: float = 10.0) -> dict[str, Any]:
    """Parse a reference list in reading order: numbered or author-year entries."""
    ref_section = None
    for section in sections:
        cleaned = re.sub(r"^\d+(?:\.\d+)*\.?\s*", "", section["title"]).strip().lower().rstrip(":")
        cleaned = re.sub(r"^[A-Z]\.?\s+", "", cleaned).strip()
        if cleaned in REFERENCES_TITLES:
            ref_section = section
            break
    entries: list[dict[str, Any]] = []
    if ref_section:
        # one document-wide reading-order stream so a two-column reference list and a
        # heading that sits physically above earlier content are both handled
        stream: list[tuple[int, dict[str, Any]]] = []
        for page in pages:
            for line in sorted([l for l in page.get("lines", []) if l.get("role") == "body"],
                               key=lambda l: l.get("reading_order", 0)):
                stream.append((page["pdf_page"], line))

        def position(section: dict[str, Any]) -> int | None:
            bbox = section.get("heading_bbox")
            if not bbox:
                return None
            for index, (page_number, line) in enumerate(stream):
                if page_number != section["pdf_page_start"]:
                    continue
                if abs(line["y0"] - bbox[1]) <= 3 and abs(line["x0"] - bbox[0]) <= 5:
                    return index
            return None

        start_index = position(ref_section)
        ordered_sections = sorted(sections, key=lambda x: (x["pdf_page_start"],
                                                          (x.get("heading_bbox") or [0, -1])[1]))
        following = None
        for index, section in enumerate(ordered_sections):
            if section["section_id"] == ref_section["section_id"]:
                following = ordered_sections[index + 1] if index + 1 < len(ordered_sections) else None
                break
        end_index = position(following) if following else None
        if start_index is None:
            start_index = 0
        selected = stream[start_index:(end_index if end_index is not None and end_index > start_index
                                       else len(stream))]
        if selected:
            tolerance = max(6.0, body_size * 0.6)
            margins: set[float] = set()
            for page in pages:
                model = page.get("column_model") or {}
                for left in model.get("lefts") or []:
                    margins.add(round(float(left), 2))
            if not margins:
                margins.add(round(min(line["x0"] for _, line in selected), 2))
            for page_number, line in selected[1:]:
                text = line["text"]
                if not text.strip():
                    continue
                at_margin = any(abs(line["x0"] - left) <= tolerance for left in margins)
                capitalised = sum(1 for word in text.split()[:8]
                                  if word[:1].isupper() and len(word) > 1)
                looks_like_start = bool(
                    BULLET_REF_RE.match(text) or AUTHOR_YEAR_RE.match(text) or
                    (re.match(r"^[A-Z][\w\u2019'\-]+", text) and capitalised >= 2))
                previous = entries[-1]["raw"].rstrip() if entries else ""
                previous_closed = bool(re.search(r"[.)\u201d\]]$", previous)) if previous else True
                if entries and not looks_like_start and not previous_closed:
                    starts_entry = False
                else:
                    starts_entry = bool(at_margin and looks_like_start) or bool(
                        at_margin and previous_closed and len(text) > 20)
                if starts_entry:
                    entries.append({
                        "reference_id": f"ref_{page_number:03d}_{len(entries) + 1:03d}",
                        "raw": text,
                        "pdf_page": page_number,
                        "bbox": [line["x0"], line["y0"], line["x1"], line["y1"]],
                        "line_count": 1,
                        "needs_review": len(text) < 25,
                    })
                elif entries:
                    entries[-1]["raw"] = normalize_text(entries[-1]["raw"] + " " + text)
                    entries[-1]["bbox"][3] = max(entries[-1]["bbox"][3], line["y1"])
                    entries[-1]["line_count"] += 1
            entries = [entry for entry in entries if len(entry["raw"]) >= 12]
    return {
        "section_id": ref_section["section_id"] if ref_section else None,
        "heading": ref_section["title"] if ref_section else None,
        "entries": entries,
        "entry_count": len(entries),
        "method": "reading_order_zone_between_references_and_next_heading",
    }


def detect_footnotes(pages: list[dict[str, Any]], body_size: float) -> list[dict[str, Any]]:
    footnotes: list[dict[str, Any]] = []
    for page in pages:
        height = page.get("height") or 0
        for line in page.get("lines", []):
            if line.get("role") != "body":
                continue
            size = line.get("size", body_size) or body_size
            in_bottom = height > 0 and line["y0"] > height * 0.80
            small = size <= body_size * 0.80
            marker = re.match(r"^\s*(?:\d{1,2}|[*†‡§¶])\s+[A-Za-z\u4e00-\u9fff]", line["text"]) is not None
            if (small and in_bottom) or (marker and size <= body_size * 0.92):
                footnotes.append({
                    "pdf_page": page["pdf_page"],
                    "text": line["text"],
                    "bbox": [line["x0"], line["y0"], line["x1"], line["y1"]],
                    "font_size": size,
                    "evidence_rule": "small_font_in_bottom_band" if small and in_bottom
                                     else "small_font_with_marker",
                    "needs_review": True,
                })
    return footnotes


def detect_captions(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captions: list[dict[str, Any]] = []
    for page in pages:
        lines = [row for row in page.get("rows", [])
                 if row.get("fragments", 1) >= 1]
        if not lines:
            lines = sorted([l for l in page.get("lines", []) if l.get("role") == "body"],
                           key=lambda l: l.get("reading_order", 0))
        for index, line in enumerate(lines):
            match = CAPTION_RE.match(line["text"])
            if not match:
                continue
            text_parts = [line["text"]]
            used = [line]
            for nxt in lines[index + 1:index + 4]:
                if CAPTION_RE.match(nxt["text"]) or _looks_like_heading(
                        nxt, 10.0, 10.0) or nxt["size"] > line["size"] * 1.1:
                    break
                if nxt["y0"] - used[-1]["y1"] > 2.2 * max(line["size"], 1):
                    break
                text_parts.append(nxt["text"])
                used.append(nxt)
            label = " ".join(match.group("label").split())
            kind = "table" if re.match(r"^(table|表)", label, re.I) else "figure"
            captions.append({
                "caption_id": f"cap_{page['pdf_page']:03d}_{len(captions) + 1:03d}",
                "kind": kind,
                "label": label,
                "number": match.group("number"),
                "text": normalize_text(" ".join(text_parts)),
                "pdf_page": page["pdf_page"],
                "bbox": [round(min(l["x0"] for l in used), 2),
                         round(min(l["y0"] for l in used), 2),
                         round(max(l["x1"] for l in used), 2),
                         round(max(l["y1"] for l in used), 2)],
                "line_count": len(used),
                "needs_review": len(" ".join(text_parts)) < 20,
            })
    return captions


def detect_figures(pages: list[dict[str, Any]], captions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pair figure captions with the nearest image/vector region on the same page."""
    figures: list[dict[str, Any]] = []
    for caption in captions:
        if caption["kind"] != "figure":
            continue
        page = next((p for p in pages if p["pdf_page"] == caption["pdf_page"]), None)
        if page is None:
            continue
        best = None
        for image in page.get("images", []):
            if image["x1"] - image["x0"] <= 1 or image["y1"] - image["y0"] <= 1:
                continue
            distance = abs(image["y1"] - caption["bbox"][1])
            if best is None or distance < best[0]:
                best = (distance, image)
        figures.append({
            "figure_id": f"fig_{caption['pdf_page']:03d}_{caption['number']}",
            "label": caption["label"],
            "number": caption["number"],
            "caption": caption["text"],
            "caption_bbox": caption["bbox"],
            "pdf_page": caption["pdf_page"],
            "image_bbox": [best[1]["x0"], best[1]["y0"], best[1]["x1"], best[1]["y1"]]
                          if best and best[0] < 400 else None,
            "caption_id": caption["caption_id"],
            "needs_review": best is None,
        })
    return figures


def detect_formulas(pages: list[dict[str, Any]], body_size: float) -> list[dict[str, Any]]:
    """Numbered or display formulas with preserved symbol text and linear markup."""
    formulas: list[dict[str, Any]] = []
    number_re = re.compile(r"(?:\((?P<n1>\d{1,3}[a-z]?)\)|\[(?P<n2>\d{1,3})\])$")
    for page in pages:
        lines = page.get("rows") or sorted(
            [l for l in page.get("lines", []) if l.get("role") == "body"],
            key=lambda l: l.get("reading_order", 0))
        page_width = page.get("width") or 0
        for index, line in enumerate(lines):
            text = line["text"]
            if not text:
                continue
            number_match = number_re.search(text.strip())
            math_score = sum(1 for ch in text if ch in MATH_CHARS or
                             unicodedata.category(ch) in ("Sm", "Mn"))
            centered = page_width > 0 and abs((line["x0"] + line["x1"]) / 2 - page_width / 2) < page_width * 0.12
            if len(text) > 180:
                continue
            display = number_match or (centered and math_score >= 2)
            if not display:
                continue
            if CAPTION_RE.match(text) or text.count(".") > len(text) * 0.2:
                continue
            words = re.findall(r"[A-Za-z]{3,}", text)
            if len(words) > 6 and math_score < 3:
                continue
            if text.count("%") >= 1 and len(re.findall(r"\d+\.\d+", text)) >= 2:
                continue
            fonts = " ".join(str((r or {}).get("font", "")) for r in line.get("runs", []))
            math_font = bool(MATH_FONT_RE.search(fonts))
            if not (math_score >= 1 or math_font or number_match):
                continue
            if re.search(r"\b(?:Table|Figure|where|and the|which is|we use|the model)\b", text):
                continue
            # value rows of a results table look like formulas to a poor font mapper
            numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", text)
            if not number_match and not math_font and len(numbers) >= 2 and math_score < 4:
                continue
            if not number_match and (line["x1"] - line["x0"]) > (page.get("width") or 1) * 0.6:
                continue
            if not number_match and len(words) > 3 and not math_font:
                continue
            linear, markup = linearize_formula(line)
            formulas.append({
                "formula_id": f"eq_{page['pdf_page']:03d}_{len(formulas) + 1:03d}",
                "number": (number_match.group("n1") or number_match.group("n2")) if number_match else None,
                "pdf_page": page["pdf_page"],
                "bbox": [line["x0"], line["y0"], line["x1"], line["y1"]],
                "text_linear": linear,
                "raw": text,
                "markup": markup,
                "symbols": sorted({ch for ch in text if ch in MATH_CHARS}),
                "font_size": line["size"],
                "centered": bool(centered),
                "evidence_rule": "equation_number" if number_match else "centered_math_line",
                "needs_review": True,
            })
    # numbering continuity
    numbers = []
    for formula in formulas:
        if formula["number"] and formula["number"].isdigit():
            numbers.append(int(formula["number"]))
    gaps = []
    for previous, current in zip(numbers, numbers[1:]):
        if current != previous + 1:
            gaps.append({"after": previous, "next": current})
    return formulas, {"numbers_seen": numbers,
                      "continuity_gaps": gaps,
                      "note": "gaps are reported, not repaired"}


def _formula_runs(line: dict[str, Any]) -> list[dict[str, Any]]:
    runs = list(line.get("runs") or [])
    if runs:
        return runs
    collected: list[dict[str, Any]] = []
    for member in line.get("lines") or []:
        collected.extend(member.get("runs") or [])
    return collected


def linearize_formula(line: dict[str, Any]) -> tuple[str, str]:
    """Build a linear form with explicit sub/superscript markup from run geometry."""
    runs = sorted(_formula_runs(line), key=lambda r: r.get("x0", 0))
    if not runs:
        return line["text"], ""
    sizes = [r.get("size", 0) or 0 for r in runs if r.get("text", "").strip()]
    base_size = max(sizes) if sizes else (line.get("size", 10) or 10)
    body_runs = [r for r in runs if (r.get("size", 0) or 0) >= base_size * 0.92]
    baseline = (sorted((r["y1"] for r in body_runs))[len(body_runs) // 2]
                if body_runs else line.get("y1", 0))
    tokens: list[str] = []
    for run in runs:
        text = run.get("text", "")
        if not text:
            continue
        size = run.get("size", 0) or 0
        delta = size - base_size
        centre = (run["y0"] + run["y1"]) / 2
        if delta <= -0.6 and text.strip():
            # a raised small run is a superscript, a lowered one a subscript
            raised = centre < baseline - 0.55 * base_size
            tokens.append(("^{" if raised else "_{") + text.strip() + "}")
        elif delta >= 0.6 and text.strip():
            tokens.append("^{" + text.strip() + "}")
        else:
            tokens.append(text)
    linear = normalize_text(" ".join(tokens))
    markup = " ".join(tokens)
    return linear, markup


# --------------------------------------------------------------------------------------
# cross-page continuation and LaTeX hints
# --------------------------------------------------------------------------------------
SENTENCE_END = (".", "!", "?", "。", "！", "？", ":", "：", ";", "；")


def link_cross_page_continuations(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Link a paragraph that continues on the next page without merging the raw text."""
    links: list[dict[str, Any]] = []
    for index in range(len(pages) - 1):
        page, nxt = pages[index], pages[index + 1]
        current = [b for b in page.get("blocks", []) if b.get("kind", "body").startswith("body")]
        following = [b for b in nxt.get("blocks", []) if b.get("kind", "body").startswith("body")]
        if not current or not following:
            continue
        tail, head = current[-1], following[0]
        tail_text = tail["text"].rstrip()
        if not tail_text or tail_text.endswith(SENTENCE_END):
            continue
        if head.get("section_id") != tail.get("section_id"):
            continue
        if head["text"][:1].islower() or re.match(r"^[a-z(\[\u201c]", head["text"]):
            tail["continues_to"] = head["block_id"]
            head["continues_from"] = tail["block_id"]
            links.append({"from_block": tail["block_id"], "to_block": head["block_id"],
                          "from_page": page["pdf_page"], "to_page": nxt["pdf_page"],
                          "joined_preview": normalize_text(tail_text[-120:] + " " +
                                                          head["text"][:120]),
                          "note": "raw text is NOT merged; both blocks keep page anchors"})
    return links


LATEX_SYMBOLS = {
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta",
    "ε": r"\epsilon", "ζ": r"\zeta", "η": r"\eta", "θ": r"\theta",
    "ι": r"\iota", "κ": r"\kappa", "λ": r"\lambda", "μ": r"\mu",
    "ν": r"\nu", "ξ": r"\xi", "π": r"\pi", "ρ": r"\rho",
    "σ": r"\sigma", "τ": r"\tau", "υ": r"\upsilon", "φ": r"\phi",
    "χ": r"\chi", "ψ": r"\psi", "ω": r"\omega",
    "Γ": r"\Gamma", "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda",
    "Ξ": r"\Xi", "Π": r"\Pi", "Σ": r"\Sigma", "Φ": r"\Phi",
    "Ψ": r"\Psi", "Ω": r"\Omega",
    "−": "-", "×": r"\times", "÷": r"\div", "±": r"\pm",
    "≤": r"\leq", "≥": r"\geq", "≠": r"\neq", "≈": r"\approx",
    "≡": r"\equiv", "∑": r"\sum", "∏": r"\prod", "∫": r"\int",
    "√": r"\sqrt", "∂": r"\partial", "∇": r"\nabla", "∞": r"\infty",
    "∈": r"\in", "→": r"\to", "←": r"\leftarrow", "⇒": r"\Rightarrow",
    "·": r"\cdot", "⋯": r"\cdots", "…": r"\ldots",
}


def latex_guess(formula: dict[str, Any]) -> dict[str, Any]:
    """Conservative LaTeX hint beside text_linear; never replaces the extracted text."""
    source = formula.get("text_linear") or formula.get("raw") or ""
    if not source:
        return {"latex": "", "confidence": 0.0, "note": "empty formula"}
    converted = source
    replacements = 0
    for symbol, latex in LATEX_SYMBOLS.items():
        if symbol in converted:
            converted = converted.replace(symbol, latex + " ")
            replacements += 1
    converted = re.sub(r"\s+", " ", converted).strip()
    confidence = 0.2 + min(replacements, 6) * 0.08
    if formula.get("centered"):
        confidence += 0.1
    return {"latex": converted, "confidence": round(min(confidence, 0.7), 2),
            "note": "best-effort symbol transliteration; structure is not parsed into "
                    "fractions/roots because glyph geometry alone is ambiguous"}
