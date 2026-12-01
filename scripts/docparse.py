#!/usr/bin/env python3
"""docparse — turn a scientific PDF into a verified, structured, page-anchored record.

Single entry point used by the agent.  Subcommands
   run      full pipeline from an evaluation input directory (case.json + task.md + PDF)
   parse    same pipeline for one PDF, no case/contract
   brief    compact digest for the agent (token friendly)
   show     targeted excerpts with anchors
   validate re-verify anchors, order, tables, coverage
   doctor   probe every backend / renderer / OCR engine
   tables   dump extracted tables as Markdown
   facts    print the numeric evidence index (facts.md)
   fill     merge the agent's answers into result.json (contract fields)
   selftest run the bundled synthetic fixtures

Outputs (under --out): result.json, document.md, brief.md, pages.json, blocks.jsonl,
sections.json, tables.json, formulas.json, figures.json, references.json, footnotes.json,
headers_footers.json, evidence.jsonl, validation_report.json, capabilities.json,
changes.jsonl, run.log
"""

from __future__ import annotations
import sys as _sys
_sys.dont_write_bytecode = True

import argparse
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import docparse_backends as backends
import docparse_layout as layout
import docparse_structure as structure
import docparse_tables as tables_mod

VERSION = "1.0.0"
STATUSES = ("success", "partial", "unreadable", "refused")


# --------------------------------------------------------------------------------------
# small io helpers
# --------------------------------------------------------------------------------------
def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    write_text(path, text)


def log(message: str, out: Path | None = None) -> None:
    stamp = utc_now()
    line = f"[{stamp}] {message}"
    print(line, file=sys.stderr)
    if out is not None:
        try:
            with open(out / "run.log", "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass


def add_change(out: Path, event: str, detail: str, files: Iterable[str] = ()) -> None:
    path = out / "changes.jsonl"
    row = {"timestamp": utc_now(), "event": event, "detail": detail, "files": list(files)}
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception:
        pass


# --------------------------------------------------------------------------------------
# case / contract handling
# --------------------------------------------------------------------------------------
CONTRACT_KEYS = ("output_contract", "outputContract", "output_schema", "outputSchema")
CONTRACT_METADATA = {"$schema", "$id", "title", "description", "type", "version",
                     "additionalProperties", "required", "properties"}


def discover_contract(case: Any) -> Any:
    if not isinstance(case, dict):
        return None
    for key in CONTRACT_KEYS:
        if key in case:
            return case[key]
    for key in ("task", "contract", "execution", "output", "inputs", "spec"):
        nested = case.get(key)
        found = discover_contract(nested)
        if found is not None:
            return found
    return None


def contract_fields(contract: Any) -> dict[str, Any]:
    if not isinstance(contract, dict):
        return {}
    if isinstance(contract.get("properties"), dict):
        fields = dict(contract["properties"])
        for required in contract.get("required", []) or []:
            fields.setdefault(str(required), {})
        return fields
    if isinstance(contract.get("fields"), dict):
        return contract["fields"]
    if isinstance(contract.get("fields"), list):
        out = {}
        for item in contract["fields"]:
            if isinstance(item, dict):
                out[str(item.get("name") or item.get("id") or "")] = item
            else:
                out[str(item)] = {}
        return out
    if isinstance(contract.get("required"), list) and not contract.get("properties"):
        return {str(item): {} for item in contract["required"]}
    return {k: v for k, v in contract.items() if k not in CONTRACT_METADATA}


def placeholder_for(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return None
    for key in ("default", "const"):
        if key in schema:
            return schema[key]
    kind = schema.get("type")
    if kind == "object" or isinstance(schema.get("properties"), dict):
        return contract_skeleton(schema)
    if kind == "array":
        return []
    return None


def contract_skeleton(contract: Any) -> dict[str, Any]:
    fields = contract_fields(contract)
    required = set()
    if isinstance(contract, dict):
        required = {str(item) for item in (contract.get("required") or [])}
    out = {}
    for name, schema in fields.items():
        if required and name not in required:
            continue
        out[name] = placeholder_for(schema)
    return out


def load_case(input_dir: Path) -> dict[str, Any]:
    case: dict[str, Any] = {}
    for name in ("case.json", "input.json", "task.json"):
        path = input_dir / name
        if path.exists():
            try:
                case = json.loads(path.read_text(encoding="utf-8-sig"))
            except Exception:
                case = {}
            break
    task_text = ""
    for name in ("task.md", "task.txt", "README.md"):
        path = input_dir / name
        if path.exists():
            try:
                task_text = path.read_text(encoding="utf-8-sig")
            except Exception:
                task_text = ""
            break
    return {"case": case, "task_text": task_text}


def find_pdf(input_dir: Path, case: dict[str, Any], explicit: str | None = None) -> Path:
    if explicit:
        return Path(explicit)
    candidates: list[Path] = []
    for key in ("pdf", "pdf_path", "file", "path", "document", "input_file", "source_pdf"):
        value = case.get(key)
        if isinstance(value, str):
            for base in (input_dir, input_dir.parent, Path.cwd()):
                candidate = (base / value) if not Path(value).is_absolute() else Path(value)
                if candidate.exists():
                    return candidate
    candidates.extend(sorted(input_dir.glob("*.pdf")))
    candidates.extend(sorted(input_dir.rglob("*.pdf")))
    if not candidates:
        raise FileNotFoundError(f"no PDF found under {input_dir}")
    candidates.sort(key=lambda p: (-p.stat().st_size, str(p)))
    return candidates[0]


def detect_language(text: str) -> str:
    if not text:
        return "unknown"
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    latin = sum(1 for ch in text if ch.isascii() and ch.isalpha())
    if cjk > latin * 0.35:
        return "zh"
    if latin:
        return "en"
    return "unknown"


# --------------------------------------------------------------------------------------
# pipeline
# --------------------------------------------------------------------------------------
def rebuild_blocks(page: dict[str, Any], body_size: float) -> None:
    """Re-group paragraphs after lines were claimed by tables/figures."""
    layout.build_blocks(page, body_size)
    for index, block in enumerate(page.get("blocks", [])):
        block["reading_order"] = index


def mark_caption_lines(pages: list[dict[str, Any]], captions: list[dict[str, Any]]) -> int:
    """Captions are structured elements, not paragraph text; keep them out of blocks."""
    marked = 0
    for caption in captions:
        page = next((p for p in pages if p["pdf_page"] == caption["pdf_page"]), None)
        if page is None:
            continue
        bbox = caption["bbox"]
        for line in page.get("lines", []):
            if line.get("role") not in ("body", "table_text"):
                continue
            cx = (line["x0"] + line["x1"]) / 2
            cy = (line["y0"] + line["y1"]) / 2
            if bbox[0] - 2 <= cx <= bbox[2] + 2 and bbox[1] - 2 <= cy <= bbox[3] + 2:
                line["role"] = "caption"
                line["caption_id"] = caption["caption_id"]
                marked += 1
    return marked


def run_pipeline(pdf_path: Path, out: Path, options: dict[str, Any]) -> dict[str, Any]:
    started = time.time()
    out.mkdir(parents=True, exist_ok=True)
    (out / "run.log").write_text("", encoding="utf-8")
    log(f"docparse {VERSION} pipeline start; pdf={pdf_path}", out)
    capabilities = {"backends": backends.probe(), "python": sys.version.split()[0]}
    try:
        import render_ocr
        capabilities["render_ocr"] = render_ocr.probe()
    except Exception as exc:
        capabilities["render_ocr"] = {"available": False,
                                      "reason": f"render_ocr module unavailable: {exc}"}

    document = backends.open_document(pdf_path, prefer=options.get("backend", "auto"))
    log(f"opened with backend={document.backend} pages={document.page_count} "
        f"encrypted={document.encrypted} needs_pass={document.needs_pass}", out)
    pages = document.pages
    if not pages:
        raise RuntimeError("PDF has no readable pages")

    layout_info = layout.analyze_document(pages)
    body_size = layout_info["body_font_size"]
    captions = structure.detect_captions(pages)
    # tables first: table cells must not be claimed by a caption whose bbox overlaps them
    table_rows, table_meta = tables_mod.extract_tables(pages, body_size, captions)
    marked_captions = mark_caption_lines(pages, captions)
    rebuilt = set()
    if table_rows or marked_captions:
        for page in pages:
            if page["pdf_page"] in rebuilt:
                continue
            if any(t["page_start"] == page["pdf_page"] for t in table_rows) or                     any(c["pdf_page"] == page["pdf_page"] for c in captions):
                rebuild_blocks(page, body_size)
                rebuilt.add(page["pdf_page"])
    if table_rows:
        log(f"tables: {table_meta['table_count']} extracted, "
            f"{table_meta['merged_across_pages']} merged across pages", out)
    sections = structure.detect_sections(pages, body_size)
    structure.assign_sections(pages, sections)
    title = structure.detect_title(pages, document.metadata)
    authors = structure.detect_authors(pages, title)
    abstract = structure.detect_abstract(pages, body_size)
    keywords = structure.detect_keywords(pages)
    references = structure.detect_references(pages, sections, body_size)
    footnotes = structure.detect_footnotes(pages, body_size)
    formulas, formula_meta = structure.detect_formulas(pages, body_size)
    for formula in formulas:
        formula["latex_guess"] = structure.latex_guess(formula)
        formula.setdefault("lines", [{"text": formula.get("raw", "")}])
    continuations = structure.link_cross_page_continuations(pages)
    figures = structure.detect_figures(pages, captions)

    # ---- targeted reads / OCR for pages without a usable text layer
    ocr_requests = [p["pdf_page"] for p in pages
                    if p["text_layer_chars"] < 40 and (p.get("image_area_ratio") or 0) > 0.2]
    ocr_report = {"requested_pages": ocr_requests, "performed": False, "pages": [],
                  "status": "not_needed", "reason": None}
    if options.get("fast"):
        ocr_report["status"] = "skipped_fast_mode"
        ocr_report["reason"] = "--fast"
    elif ocr_requests and options.get("ocr", "auto") != "off":
        ocr_report = attempt_ocr(pdf_path, pages, ocr_requests, out, options)
    elif ocr_requests:
        ocr_report["status"] = "skipped_by_option"
        ocr_report["reason"] = "--ocr off"

    # ---- evidence + validation
    evidence = build_evidence(pages, sections, table_rows, formulas, figures, references,
                              footnotes)
    validation = validate_all(pages, sections, table_rows, formulas, evidence, footnotes,
                              layout_info)
    counts = {
        "page_count": len(pages),
        "line_count": sum(len([l for l in p.get("lines", []) if l.get("role") == "body"])
                          for p in pages),
        "block_count": sum(len(p.get("blocks", [])) for p in pages),
        "section_count": len([s for s in sections if s["level"] > 0]),
        "table_count": len(table_rows),
        "formula_count": len(formulas),
        "figure_count": len(figures),
        "caption_count": len(captions),
        "reference_count": references["entry_count"],
        "footnote_count": len(footnotes),
        "header_footer_count": len(layout_info["margins"]["headers_footers"]),
        "table_cell_count": sum(t["n_rows"] * t["n_cols"] for t in table_rows),
    }
    status = decide_status(pages, validation, ocr_report, document)
    uncertainty = build_uncertainty(pages, validation, ocr_report, document, layout_info,
                                    table_rows, formulas, sections, references)
    limitations = [item["reason"] for item in uncertainty if item.get("impact") == "high"]

    result = {
        "case_id": options.get("case_id"),
        "status": status,
        "document": {
            "title": title["title"] if title else None,
            "title_confidence": title["confidence"] if title else 0.0,
            "authors": authors["authors"],
            "author_line": authors["author_line"],
            "affiliations": [item["text"] for item in authors["affiliations"]],
            "emails": authors["emails"],
            "abstract": abstract.get("text"),
            "abstract_label_detected": abstract.get("label_detected"),
            "keywords": keywords,
            "language": detect_language(abstract.get("text") or
                                        (pages[0]["lines"][0]["text"] if pages[0]["lines"] else "")),
            "pdf_page_count": len(pages),
            "metadata": document.metadata,
            "backend": document.backend,
            "encrypted": document.encrypted,
            "needs_pass": document.needs_pass,
        },
        "parse": {
            "counts": counts,
            "body_font_size": body_size,
            "columns": layout_info["columns"],
            "headers_footers": layout_info["margins"]["headers_footers"],
            "printed_page_offset": layout_info["margins"]["page_offset"],
            "ocr": ocr_report,
            "formula_numbering": formula_meta,
        "cross_page_continuations": continuations,
            "table_detection": table_meta,
        },
        "sections": sections,
        "tables": table_rows,
        "formulas": formulas,
        "figures": figures,
        "references": references,
        "footnotes": footnotes,
        "facts_summary": {"count": 0},
        "evidence_summary": {
            "anchor_count": len(evidence),
            "verified_count": sum(1 for item in evidence if item.get("verified")),
        },
        "validation": {key: value for key, value in validation.items()
                       if key not in ("per_page_anchor_ratio",)},
        "pages_summary": [{
            "pdf_page": p["pdf_page"], "chars": p.get("text_layer_chars", 0),
            "needs_ocr": bool(p.get("needs_ocr")),
            "rotated_page": bool(p.get("rotated_page")),
            "printed_page": layout_info["margins"]["page_numbers"].get(p["pdf_page"]),
            "columns": len(((p.get("column_model") or {}).get("lefts") or [1])),
        } for p in pages],
        "sources": build_sources(pdf_path, document, layout_info),
        "uncertainty": uncertainty,
        "limitations": limitations,
        "changes": ["generated by docparse " + VERSION,
                    f"backend={document.backend}",
                    f"status={status}"],
        "generated_at": utc_now(),
        "wall_time_s": round(time.time() - started, 3),
    }

    # ---- write artifacts
    write_json(out / "pages.json", {
        "pdf": pdf_path.name, "page_count": len(pages),
        "pages": [{
            "pdf_page": p["pdf_page"], "width": p["width"], "height": p["height"],
            "rotation": p.get("rotation", 0), "text_layer_chars": p["text_layer_chars"],
            "image_area_ratio": p.get("image_area_ratio", 0.0),
            "printed_page": (layout_info["margins"]["page_numbers"].get(p["pdf_page"])),
            "rotated_page": bool(p.get("rotated_page")),
            "needs_ocr": bool(p.get("needs_ocr")),
            "figure_text_lines": len(p.get("figure_text_lines") or []),
            "columns": p.get("column_model"),
            "body_line_count": p.get("body_line_count", 0),
            "block_count": len(p.get("blocks", [])),
            "warnings": p.get("warnings", []),
        } for p in pages],
    })
    write_jsonl(out / "blocks.jsonl", [block for page in pages for block in page.get("blocks", [])])
    write_json(out / "sections.json", {"body_font_size": body_size,
                                       "section_count": len(sections), "sections": sections})
    write_json(out / "tables.json", {"table_count": len(table_rows), "tables": table_rows,
                                     "detection": table_meta})
    write_json(out / "formulas.json", {"formula_count": len(formulas), "formulas": formulas,
                                       "numbering": formula_meta})
    write_json(out / "figures.json", {"figure_count": len(figures), "figures": figures,
                                      "captions": captions})
    write_json(out / "references.json", references)
    write_json(out / "footnotes.json", {"footnote_count": len(footnotes),
                                        "footnotes": footnotes})
    write_json(out / "headers_footers.json", {
        "count": len(layout_info["margins"]["headers_footers"]),
        "items": layout_info["margins"]["headers_footers"],
        "printed_page_offset": layout_info["margins"]["page_offset"],
        "note": "kept for review, excluded from body flow; never silently deleted",
    })
    write_jsonl(out / "evidence.jsonl", evidence)
    write_json(out / "validation_report.json", validation)
    write_json(out / "capabilities.json", capabilities)
    write_text(out / "document.md", render_document_md(result, pages, table_rows))
    facts = build_facts(pages, sections, table_rows, formulas)
    write_jsonl(out / "facts.jsonl", facts)
    write_text(out / "facts.md", render_facts_md(facts, (result["document"] or {}).get("title")))
    result["facts_summary"] = {"count": len(facts),
                               "kinds": {kind: sum(1 for f in facts if f["kind"] == kind)
                                         for kind in ("sentence", "table_row", "table_caption",
                                                      "formula")}}
    brief = render_brief(result)
    write_text(out / "brief.md", brief)
    add_change(out, "pipeline_complete", f"{counts}", ["result.json", "document.md", "brief.md"])

    # ---- result.json with contract fields at top level
    contract = options.get("contract")
    contract_values = fill_contract(contract, result)
    merged = dict(contract_values)
    reserved = set(merged) | {"case_id"}
    for key, value in result.items():
        if key in reserved:
            merged.setdefault("_docparse", {})
            merged["_docparse"][key] = value
        else:
            merged[key] = value
    merged["case_id"] = options.get("case_id") or result.get("case_id") or pdf_path.stem
    merged.setdefault("_docparse", {})["pipeline_version"] = VERSION
    merged["_docparse"].setdefault("contract_fields", sorted(contract_fields(contract)) if contract else [])
    write_json(out / "result.json", merged)
    log(f"pipeline done in {result['wall_time_s']}s; status={status}; "
        f"blocks={counts['block_count']} tables={counts['table_count']} "
        f"formulas={counts['formula_count']} refs={counts['reference_count']}", out)
    return result


def attempt_ocr(pdf_path: Path, pages: list[dict[str, Any]], page_numbers: list[int],
                out: Path, options: dict[str, Any]) -> dict[str, Any]:
    report: dict[str, Any] = {"requested_pages": page_numbers, "performed": False,
                              "pages": [], "status": "unavailable", "reason": None}
    try:
        import render_ocr
    except Exception as exc:
        report["reason"] = f"render_ocr module unavailable: {exc}"
        return report
    work = out / "ocr_pages"
    language = options.get("ocr_lang") or "eng"
    try:
        rendered = render_ocr.render_pages(pdf_path, page_numbers, work,
                                           dpi=options.get("dpi", 300))
    except Exception as exc:
        report["reason"] = f"render failed: {type(exc).__name__}: {exc}"
        return report
    good = [item for item in rendered if item.get("ok")]
    report["rendered"] = rendered
    if not good:
        report["reason"] = ("no render backend available; install one of "
                            "pymupdf/pypdfium2/poppler-utils/mupdf or run on Windows")
        return report
    ocr_engine = None
    for item in good:
        try:
            result = render_ocr.ocr_image(item["path"], lang=language)
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if result.get("ok") and result.get("text"):
            ocr_engine = result.get("engine")
            text = layout.normalize_text(result["text"])
            page = next(p for p in pages if p["pdf_page"] == item["pdf_page"])
            page["ocr_text"] = text
            page["ocr_engine"] = ocr_engine
            page["ocr_needs_review"] = True
            page["runs"] = page.get("runs", [])
            page["lines"] = [{
                "text": text, "x0": 0.0, "y0": 0.0,
                "x1": page["width"], "y1": page["height"],
                "size": 10.0, "font": f"ocr:{ocr_engine}", "bold": False,
                "mapped_ratio": None, "runs": [], "role": "body",
                "column": 0, "reading_order": 0,
            }]
            page["blocks"] = [{
                "block_id": f"p{page['pdf_page']:03d}_ocr000",
                "pdf_page": page["pdf_page"], "bbox": [0.0, 0.0, page["width"], page["height"]],
                "text": text, "lines": [], "size": 10.0, "bold": False, "line_count": 1,
                "reading_order": 0, "column": 0,
                "order_evidence": {"rule": "ocr_only"}, "kind": "body_ocr",
            }]
            report["pages"].append({
                "pdf_page": item["pdf_page"], "engine": ocr_engine,
                "chars": len(text), "confidence": result.get("confidence"),
                "method": f"ocr:{ocr_engine}@{item.get('dpi')}dpi",
                "needs_review": True,
                "preprocess": result.get("preprocess"),
            })
            log(f"OCR page {item['pdf_page']} with {ocr_engine}: {len(text)} chars", out)
        else:
            report["pages"].append({"pdf_page": item["pdf_page"], "engine": None,
                                    "error": result.get("error"), "ok": False})
    produced = [row for row in report["pages"] if row.get("chars")]
    report["performed"] = bool(produced)
    report["attempted_pages"] = [row["pdf_page"] for row in report["pages"]]
    report["status"] = "partial" if produced else "unavailable"
    if not produced:
        report["reason"] = ("rendered pages but no OCR engine produced text"
                            if report["pages"] else "no OCR engine produced text")
    return report


# --------------------------------------------------------------------------------------
# evidence
# --------------------------------------------------------------------------------------
def _element_anchor(element_id: str, page: int, bbox: list[float], quote: str,
                    method: str, kind: str) -> dict[str, Any]:
    return {"anchor_id": element_id, "kind": kind, "pdf_page": page,
            "bbox": [round(float(v), 2) for v in bbox] if bbox else None,
            "quote": (quote or "")[:240], "method": method, "verified": None}


def build_evidence(pages: list[dict[str, Any]], sections: list[dict[str, Any]],
                   tables: list[dict[str, Any]], formulas: list[dict[str, Any]],
                   figures: list[dict[str, Any]], references: dict[str, Any],
                   footnotes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    evidence: list[dict[str, Any]] = []
    for page in pages:
        for block in page.get("blocks", []):
            evidence.append(_element_anchor(
                block["block_id"], block["pdf_page"], block["bbox"], block["text"],
                f"{page.get('backend', '')}+layout", "block"))
    for section in sections:
        bbox = section.get("heading_bbox")
        if not bbox:
            continue
        evidence.append(_element_anchor(section["section_id"], section["pdf_page_start"], bbox,
                                        section["title"],
                                        section["segmentation_evidence"].get("rule", "heading"),
                                        "section_heading"))
    for table in tables:
        cell_text = " ".join(cell["text"] for cell in table["cells"] if cell["text"])
        anchor = _element_anchor(table["table_id"], table["page_start"], table["bbox"],
                                 cell_text[:240] if cell_text else (table.get("caption") or ""),
                                 table["method"], "table")
        anchor["cells"] = [cell["text"] for cell in table["cells"] if cell.get("text")]
        anchor["pages"] = list(range(table["page_start"], table["page_end"] + 1))
        evidence.append(anchor)
    for formula in formulas:
        anchor = _element_anchor(formula["formula_id"], formula["pdf_page"],
                                 formula["bbox"], formula["raw"],
                                 formula["evidence_rule"], "formula")
        anchor["source_line_keys"] = [
            layout.verbatim_key(member["text"]) for member in
            (formula.get("lines") or []) if member.get("text")]
        evidence.append(anchor)
    for figure in figures:
        evidence.append(_element_anchor(figure["figure_id"], figure["pdf_page"],
                                        figure["caption_bbox"], figure["caption"],
                                        "caption_bbox_pairing", "figure"))
    for entry in references["entries"]:
        evidence.append(_element_anchor(entry["reference_id"], entry["pdf_page"], entry["bbox"],
                                        entry["raw"], "reference_line", "reference"))
    for index, footnote in enumerate(footnotes):
        evidence.append(_element_anchor(f"footnote_{index + 1:03d}", footnote["pdf_page"],
                                        footnote["bbox"], footnote["text"],
                                        footnote["evidence_rule"], "footnote"))
    return evidence


def _page_line_keys(pages: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Per-page verbatim inventory: individual line keys plus one ordered haystack."""
    keys: dict[int, dict[str, Any]] = {}
    for page in pages:
        bucket = set()
        ordered = []
        for line in sorted(page.get("lines", []), key=lambda l: l.get("reading_order", 0)):
            key = layout.verbatim_key(line["text"])
            if key:
                bucket.add(key)
                ordered.append(key)
        for run in page.get("runs", []):
            key = layout.verbatim_key(run.get("text", ""))
            if key:
                bucket.add(key)
        keys[page["pdf_page"]] = {"lines": bucket, "haystack": "".join(ordered)}
    return keys


def _element_line_keys(element: dict[str, Any]) -> list[str]:
    keys = []
    text = element.get("text") or element.get("raw") or ""
    for line in element.get("lines", []) or []:
        key = layout.verbatim_key(line.get("text", ""))
        if key:
            keys.append(key)
    if not keys and text:
        key = layout.verbatim_key(text)
        if key:
            keys.append(key)
    return keys


def validate_all(pages: list[dict[str, Any]], sections: list[dict[str, Any]],
                 tables: list[dict[str, Any]], formulas: list[dict[str, Any]],
                 evidence: list[dict[str, Any]], footnotes: list[dict[str, Any]],
                 layout_info: dict[str, Any]) -> dict[str, Any]:
    page_keys = _page_line_keys(pages)
    per_page: dict[int, dict[str, int]] = {}
    unverified: list[dict[str, Any]] = []
    for item in evidence:
        page = item["pdf_page"]
        inventory = page_keys.get(page) or {"lines": set(), "haystack": ""}
        bucket = inventory["lines"]
        haystack = inventory["haystack"]
        if item["kind"] == "table":
            page_haystacks = [ (page_keys.get(number) or {"haystack": ""})["haystack"]
                               for number in (item.get("pages") or [page]) ]
            combined = "".join(page_haystacks)
            cells = [layout.verbatim_key(cell) for cell in item.get("cells", []) if cell]
            matched = sum(1 for cell_key in cells if cell_key and cell_key in combined)
            verified = bool(cells) and matched / len(cells) >= 0.85
            stats_extra = {"cell_match_ratio": round(matched / max(len(cells), 1), 3)}
        else:
            quote_key = layout.verbatim_key(item["quote"])
            joined = "".join(item.get("source_line_keys") or [])
            verified = bool(quote_key) and (
                quote_key in haystack or quote_key in bucket or
                (bool(joined) and (quote_key == joined or quote_key in joined or
                                  joined in quote_key)) or
                any(quote_key in key or key in quote_key
                    for key in bucket if len(key) > 6))
        item["verified"] = verified
        stats = per_page.setdefault(page, {"checked": 0, "verified": 0})
        stats["checked"] += 1
        if verified:
            stats["verified"] += 1
        else:
            unverified.append({"anchor_id": item["anchor_id"], "kind": item["kind"],
                               "pdf_page": page, "reason": "quote not found in page text",
                               "quote": item["quote"][:120]})
    per_page_ratio = {page: round(stats["verified"] / max(stats["checked"], 1), 4)
                      for page, stats in per_page.items()}
    # reading-order monotonicity inside a column
    order_violations: list[dict[str, Any]] = []
    for page in pages:
        blocks = page.get("blocks", [])
        previous: dict[Any, dict[str, Any]] = {}
        for block in blocks:
            column = block.get("column")
            if column is None or column < 0:
                continue
            last = previous.get(column)
            if last is not None and block["bbox"][1] < last["bbox"][1] - 6:
                order_violations.append({
                    "pdf_page": page["pdf_page"], "column": column,
                    "previous_block": last["block_id"], "block": block["block_id"],
                    "previous_y": last["bbox"][1], "y": block["bbox"][1],
                })
            previous[column] = block
    # header / footer leakage into paragraphs
    header_texts = {layout.verbatim_key(item["text"])
                    for item in layout_info["margins"]["headers_footers"] if item["text"]}
    leaks = []
    for page in pages:
        for block in page.get("blocks", []):
            key = layout.verbatim_key(block["text"])
            if key and any(header and header in key and len(header) > 8 for header in header_texts):
                leaks.append({"pdf_page": page["pdf_page"], "block_id": block["block_id"],
                              "text": block["text"][:120]})
    # coverage: characters captured vs characters in the text layer
    coverage = []
    for page in pages:
        captured = sum(len(block["text"]) for block in page.get("blocks", []))
        captured += sum(len(line["text"]) for line in page.get("lines", [])
                        if line.get("role") in ("table_text", "header", "footer", "figure_text"))
        layer = page.get("text_layer_chars", 0)
        ratio = round(min(captured / layer, 1.0), 3) if layer else None
        coverage.append({"pdf_page": page["pdf_page"], "layer_chars": layer,
                         "captured_chars": captured, "ratio": ratio})
    low_coverage = [row for row in coverage if row["ratio"] is not None and row["ratio"] < 0.75]
    # table sanity
    table_findings = []
    for table in tables:
        issues = []
        if table["n_rows"] < 2 or table["n_cols"] < 2:
            issues.append("degenerate_grid")
        if table["n_rows"] * table["n_cols"] and \
                table["empty_cell_count"] / (table["n_rows"] * table["n_cols"]) > 0.45:
            issues.append("many_empty_cells")
        if table.get("n_rows") * table["n_cols"] and \
                all(not cell["text"] for cell in table["cells"][: max(table["n_cols"], 1)]):
            issues.append("empty_first_row")
        # needs_review on a whitespace-inferred table is expected and is reported through
        # uncertainty[], not as a validation failure
        if issues:
            table_findings.append({"table_id": table["table_id"], "issues": issues})
    # formula numbering gaps
    numbering = []
    numbers = [int(f["number"]) for f in formulas if f.get("number") and f["number"].isdigit()]
    for previous, current in zip(numbers, numbers[1:]):
        if current != previous + 1:
            numbering.append({"after": previous, "next": current})
    # sections without content
    empty_sections = [section["section_id"] for section in sections
                      if section.get("block_count") == 0 and section["level"] > 0]
    total_checked = sum(stats["checked"] for stats in per_page.values())
    total_verified = sum(stats["verified"] for stats in per_page.values())
    return {
        "anchors_checked": total_checked,
        "anchors_verified": total_verified,
        "anchor_verbatim_ratio": round(total_verified / max(total_checked, 1), 4),
        "per_page_anchor_ratio": per_page_ratio,
        "unverified_anchors": unverified[:200],
        "reading_order_violations": order_violations[:100],
        "header_footer_leaks": leaks[:50],
        "coverage": coverage,
        "low_coverage_pages": low_coverage,
        "table_findings": table_findings,
        "formula_numbering_gaps": numbering,
        "sections_without_content": empty_sections,
        "checks": {
            "anchor_verbatim": total_verified == total_checked,
            "reading_order_monotone": not order_violations,
            "no_header_footer_leak": not leaks,
            "coverage_ok": not low_coverage,
            "tables_ok": not table_findings,
            "formula_numbering_ok": not numbering,
        },
    }


def build_sources(pdf_path: Path, document: Any, layout_info: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "type": "pdf",
        "path": str(pdf_path),
        "pages": document.page_count,
        "backend": document.backend,
        "extraction": "text layer",
        "printed_page_offset": layout_info["margins"]["page_offset"],
        "note": "page anchors are 1-based PDF page indices; printed page = pdf_page + offset",
    }]


def decide_status(pages: list[dict[str, Any]], validation: dict[str, Any],
                  ocr_report: dict[str, Any], document: Any) -> str:
    text_pages = [p for p in pages if p.get("text_layer_chars", 0) >= 40]
    if not text_pages and not ocr_report.get("performed"):
        return "unreadable"
    if document.needs_pass:
        return "partial"
    if ocr_report.get("performed"):
        return "partial"
    if validation["anchor_verbatim_ratio"] >= 0.97 and not validation["low_coverage_pages"]:
        return "success"
    if validation["anchor_verbatim_ratio"] >= 0.8:
        return "partial"
    return "partial"


def build_uncertainty(pages: list[dict[str, Any]], validation: dict[str, Any],
                      ocr_report: dict[str, Any], document: Any,
                      layout_info: dict[str, Any], tables: list[dict[str, Any]],
                      formulas: list[dict[str, Any]], sections: list[dict[str, Any]],
                      references: dict[str, Any]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if document.encrypted:
        items.append({"item": "encrypted_pdf", "reason": "the PDF has an /Encrypt dictionary",
                      "pages": [], "impact": "high" if document.needs_pass else "low",
                      "how_to_verify": "open the file with the password and rerun"})
    no_text = [p["pdf_page"] for p in pages if p.get("text_layer_chars", 0) < 40]
    if no_text:
        items.append({
            "item": "pages_without_text_layer", "reason": "no extractable text",
            "pages": no_text,
            "impact": "low" if ocr_report.get("performed") else "high",
            "how_to_verify": "inspect ocr_pages/*.png and validation_report.json",
        })
    if ocr_report.get("performed"):
        items.append({
            "item": "ocr_text_is_estimated",
            "reason": "OCR output can misread glyphs; it is never byte-identical to the page",
            "pages": [row["pdf_page"] for row in ocr_report.get("pages", [])],
            "impact": "medium", "how_to_verify": "compare against ocr_pages/*.png",
        })
    if validation["low_coverage_pages"]:
        items.append({
            "item": "low_text_coverage",
            "reason": "captured characters cover less than 75% of the text layer on these pages",
            "pages": [row["pdf_page"] for row in validation["low_coverage_pages"]],
            "impact": "medium",
            "how_to_verify": "compare document.md against the page image",
        })
    if validation["unverified_anchors"]:
        items.append({
            "item": "anchors_not_verbatim",
            "reason": "some anchors could not be matched back to the page line inventory",
            "pages": sorted({row["pdf_page"] for row in validation["unverified_anchors"]}),
            "impact": "medium", "how_to_verify": "see validation_report.json:unverified_anchors",
        })
    if validation["reading_order_violations"]:
        items.append({
            "item": "reading_order_violation",
            "reason": "block y-order is not monotone inside a column on some pages",
            "pages": sorted({row["pdf_page"] for row in validation["reading_order_violations"]}),
            "impact": "medium", "how_to_verify": "see validation_report.json",
        })
    review_tables = [t["table_id"] for t in tables if t.get("needs_review")]
    if review_tables:
        items.append({"item": "heuristic_table_grid", "reason": "no ruling lines: columns were "
                      "inferred from whitespace", "pages": [], "impact": "medium",
                      "how_to_verify": f"review {', '.join(review_tables[:5])}"})
    low_conf_sections = [s["section_id"] for s in sections
                         if s.get("segmentation_evidence", {}).get("needs_review")]
    if low_conf_sections:
        items.append({"item": "low_confidence_headings",
                      "reason": "heading detection is heuristic",
                      "pages": [], "impact": "low",
                      "how_to_verify": f"review {', '.join(low_conf_sections[:8])}"})
    if not references["entry_count"]:
        items.append({"item": "references_not_parsed",
                      "reason": "no reference list detected or no entry matched the pattern",
                      "pages": [], "impact": "medium",
                      "how_to_verify": "search document.md for the References heading"})
    if document.backend in ("pypdf", "pypdf2"):
        items.append({"item": "degraded_backend",
                      "reason": "only a text-only backend was available: glyph boxes are "
                                "estimated and drawing-based tables may be missing",
                      "pages": [], "impact": "medium",
                      "how_to_verify": "install pymupdf or pdfplumber and rerun"})
    return items


# --------------------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------------------
def fill_contract(contract: Any, result: dict[str, Any]) -> dict[str, Any]:
    """Prefill contract fields from the parse; never fabricate an answer."""
    values = contract_skeleton(contract)
    if not values:
        return {}
    document = result["document"]
    fill_map = {
        "case_id": result.get("case_id"),
        "title": document.get("title"),
        "authors": document.get("authors"),
        "abstract": document.get("abstract"),
        "sections": [{"section_id": s["section_id"], "title": s["title"], "level": s["level"],
                      "pdf_page_start": s["pdf_page_start"], "pdf_page_end": s["pdf_page_end"]}
                     for s in result["sections"]],
        "tables": [{"table_id": t["table_id"], "caption": t.get("caption"),
                    "page_start": t["page_start"], "page_end": t["page_end"],
                    "n_rows": t["n_rows"], "n_cols": t["n_cols"],
                    "markdown": t["markdown"]} for t in result["tables"]],
        "formulas": [{"formula_id": f["formula_id"], "number": f["number"],
                      "pdf_page": f["pdf_page"], "text_linear": f["text_linear"]}
                     for f in result["formulas"]],
        "figures": [{"figure_id": f["figure_id"], "label": f["label"],
                     "caption": f["caption"], "pdf_page": f["pdf_page"]}
                    for f in result["figures"]],
        "references": result["references"]["entries"],
        "evidence": result["evidence_summary"],
        "sources": result["sources"],
        "uncertainty": result["uncertainty"],
        "limitations": result["limitations"],
        "status": result["status"],
        "changes": result["changes"],
    }
    for name, schema in contract_fields(contract).items():
        if name in fill_map and fill_map[name] is not None:
            values[name] = fill_map[name]
            continue
        lowered = name.lower()
        for key, value in fill_map.items():
            if value is not None and (lowered == key or lowered.startswith(key) or
                                      key in lowered):
                values[name] = value
                break
    return values


def _md_escape(text: str) -> str:
    return re.sub(r"([\\`*_])", r"\\\1", text or "")


def render_document_md(result: dict[str, Any], pages: list[dict[str, Any]],
                       tables: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    document = result["document"]
    lines.append(f"# {document.get('title') or 'Untitled document'}")
    lines.append("")
    if document.get("author_line"):
        lines.append(document["author_line"])
    for affiliation in document.get("affiliations", []) or []:
        lines.append(f"- {affiliation}")
    if document.get("emails"):
        lines.append(f"- {', '.join(document['emails'])}")
    lines.append("")
    lines.append(f"*backend: {document.get('backend')} | pages: {document.get('pdf_page_count')} "
                 f"| status: {result.get('status')}*")
    lines.append("")
    if document.get("abstract"):
        lines.append("## Abstract")
        lines.append("")
        lines.append(document["abstract"])
        lines.append("")
    section_by_id = {s["section_id"]: s for s in result["sections"]}
    table_by_page: dict[int, list[dict[str, Any]]] = {}
    for table in tables:
        table_by_page.setdefault(table["page_start"], []).append(table)
    for page in pages:
        lines.append("")
        lines.append(f"<!-- page {page['pdf_page']} -->")
        lines.append("")
        for block in page.get("blocks", []):
            section = section_by_id.get(block.get("section_id"))
            is_heading = block.get("is_heading")
            if is_heading and section:
                level = min(max(section["level"], 1), 5)
                lines.append(f"{'#' * (level + 1)} {section['title']}")
                lines.append("")
                continue
            text = block["text"]
            if structure.CAPTION_RE.match(text):
                lines.append(f"*{text}*")
                lines.append("")
            else:
                lines.append(text)
                lines.append("")
        for table in table_by_page.get(page["pdf_page"], []):
            caption = table.get("caption")
            lines.append(f"**{caption or table['table_id']}**")
            lines.append("")
            lines.append(table["markdown"])
            lines.append("")
            lines.append(f"*({table['table_id']} | page {table['page_start']} | "
                         f"{table['n_rows']}x{table['n_cols']} | method: {table['method']})*")
            lines.append("")
    formulas = result["formulas"]
    if formulas:
        lines.append("")
        lines.append("## Extracted formulas")
        lines.append("")
        for formula in formulas:
            label = f"({formula['number']})" if formula.get("number") else formula["formula_id"]
            lines.append(f"$$ {formula['text_linear']} $$ {label}")
            lines.append("")
    return "\n".join(lines)


def render_brief(result: dict[str, Any]) -> str:
    document = result["document"]
    counts = result["parse"]["counts"]
    lines: list[str] = []
    lines.append("# Parse brief")
    lines.append("")
    lines.append(f"- status: **{result['status']}**  backend: {document.get('backend')}  "
                 f"pages: {counts['page_count']}  language: {document.get('language')}")
    lines.append(f"- title: {document.get('title')}")
    if document.get("authors"):
        lines.append(f"- authors: {', '.join(document['authors'][:8])}")
    if document.get("affiliations"):
        lines.append(f"- affiliations: {' | '.join(document['affiliations'][:4])}")
    lines.append(f"- counts: blocks={counts['block_count']} sections={counts['section_count']} "
                 f"tables={counts['table_count']} formulas={counts['formula_count']} "
                 f"figures={counts['figure_count']} references={counts['reference_count']} "
                 f"footnotes={counts['footnote_count']}")
    facts_summary = result.get("facts_summary") or {}
    if facts_summary.get("count"):
        lines.append(f"- numeric evidence index: {facts_summary['count']} facts "
                     f"({', '.join(f'{k}={v}' for k, v in (facts_summary.get('kinds') or {}).items() if v)}) -> facts.md")
    lines.append(f"- anchors: {result['evidence_summary']['verified_count']}"
                 f"/{result['evidence_summary']['anchor_count']} verified verbatim")
    abstract = document.get("abstract") or ""
    if abstract:
        lines.append("")
        lines.append("## Abstract")
        lines.append(abstract[:1200] + (" …" if len(abstract) > 1200 else ""))
    lines.append("")
    lines.append("## Section tree")
    for section in result["sections"]:
        indent = "  " * max(section["level"] - 1, 0)
        page_range = (f"p{section['pdf_page_start']}"
                      if section["pdf_page_start"] == section["pdf_page_end"]
                      else f"p{section['pdf_page_start']}-{section['pdf_page_end']}")
        lines.append(f"{indent}- [{section['section_id']}] {section['title']} "
                     f"({page_range}, blocks={section.get('block_count', 0)})")
    if result["tables"]:
        lines.append("")
        lines.append("## Tables")
        for table in result["tables"]:
            lines.append(f"- {table['table_id']} p{table['page_start']}-{table['page_end']} "
                         f"{table['n_rows']}x{table['n_cols']} method={table['method']} "
                         f"caption={(table.get('caption') or '')[:110]}")
    if result["formulas"]:
        lines.append("")
        lines.append("## Formulas (first 20)")
        for formula in result["formulas"][:20]:
            number = f"({formula['number']})" if formula.get("number") else "-"
            lines.append(f"- {formula['formula_id']} p{formula['pdf_page']} {number} "
                         f"{formula['text_linear'][:110]}")
    if result["references"]["entry_count"]:
        lines.append("")
        lines.append(f"## References ({result['references']['entry_count']} entries, "
                     f"section={result['references']['section_id']})")
        for entry in result["references"]["entries"][:5]:
            lines.append(f"- p{entry['pdf_page']} {entry['raw'][:110]}")
    flags = result["uncertainty"]
    if flags:
        lines.append("")
        lines.append("## Uncertainty / review flags")
        for item in flags:
            pages = item.get("pages") or []
            lines.append(f"- [{item['impact']}] {item['item']}: {item['reason']}"
                         + (f" (pages {pages[:8]})" if pages else ""))
    checks = result["validation"].get("checks", {})
    lines.append("")
    lines.append("## Validation checks")
    for name, ok in checks.items():
        lines.append(f"- {'PASS' if ok else 'REVIEW'} {name}")
    lines.append("")
    lines.append("## How to fill result.json")
    lines.append("1. `result.json` already holds every output_contract field with parse "
                 "scaffolding; replace the task-specific `answer`/`key_results` fields with the "
                 "actual reading answer.")
    lines.append("2. Use `evidence.jsonl` anchors (pdf_page + bbox + quote) for every claim; "
                 "list what the paper does not report under `uncertainty`/`limitations`.")
    lines.append("3. Read more with `show --section/--page/--table/--formula/--grep` instead of "
                 "loading whole files.")
    lines.append("4. `facts.md` indexes every quantitative sentence/table row/formula with its "
                 "page anchor; answer from it first, then confirm context with `show`.")
    lines.append("5. Write your answers with `fill --answers answers.json` (or `--set key=value`) "
                 "so result.json keeps the parse record intact.")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------
# CLI commands
# --------------------------------------------------------------------------------------
def command_run(args: argparse.Namespace) -> int:
    input_dir = Path(args.input)
    out = Path(args.out)
    work = Path(args.work) if args.work else out.parent / "work"
    loaded = load_case(input_dir)
    case = loaded["case"]
    pdf = find_pdf(input_dir, case, args.pdf)
    contract = discover_contract(case) or discover_contract(loaded["task_text"]) or None
    case_id = (case.get("case_id") or case.get("id") or case.get("task_id")
               or pdf.stem)
    options = {
        "case_id": str(case_id),
        "contract": contract,
        "ocr": args.ocr,
        "ocr_lang": args.ocr_lang,
        "dpi": args.dpi,
        "backend": args.backend,
        "task_text": loaded["task_text"],
    }
    log(f"case_id={case_id} pdf={pdf} contract_fields="
        f"{sorted(contract_fields(contract)) if contract else 'none'}", out)
    if loaded["task_text"]:
        write_text(out / "task_snapshot.md", loaded["task_text"])
    if case:
        write_json(out / "case_snapshot.json", case)
    result = run_pipeline(pdf, out, options)
    # a fill-in template for the task answer, so the agent only edits this file
    fields = sorted(contract_fields(contract)) if contract else []
    if not fields:
        fields = ["answer", "key_results", "evidence", "uncertainty", "limitations", "sources"]
    current = json.loads((out / "result.json").read_text(encoding="utf-8"))
    # prefill what the pipeline already derived; only genuinely open fields stay null
    template = {name: current.get(name) for name in fields}
    template["_instructions"] = (
        "Replace every null with the answer derived from the PDF (use facts.md and evidence "
        "anchors; put unanswerable items under uncertainty/limitations instead of guessing), "
        "then run: docparse.py fill --out <out> --answers answers.template.json")
    write_json(out / "answers.template.json", template)
    print(json.dumps({"ok": True, "status": result["status"], "out": str(out),
                      "counts": result["parse"]["counts"],
                      "facts": result.get("facts_summary"),
                      "validation": result["validation"].get("checks"),
                      "next_steps": [
                          f"read {out / 'brief.md'} (compact digest)",
                          f"answer from {out / 'facts.md'} + `show` anchors",
                          f"fill {out / 'answers.template.json'} (nulls = still to answer), "
                          f"then: docparse.py fill --out {out} --answers answers.template.json",
                          f"re-check: docparse.py validate --out {out}",
                      ]},
                     ensure_ascii=False, indent=2))
    return 0


def command_parse(args: argparse.Namespace) -> int:
    pdf = Path(args.pdf)
    out = Path(args.out)
    options = {"case_id": pdf.stem, "contract": None, "ocr": args.ocr,
               "ocr_lang": args.ocr_lang, "dpi": args.dpi, "backend": args.backend,
               "fast": bool(getattr(args, "fast", False))}
    result = run_pipeline(pdf, out, options)
    print(json.dumps({"ok": True, "status": result["status"], "counts": result["parse"]["counts"]},
                     ensure_ascii=False, indent=2))
    return 0


def command_brief(args: argparse.Namespace) -> int:
    out = Path(args.out)
    brief = out / "brief.md"
    if not brief.exists():
        print(f"brief.md missing under {out}; run parse/run first", file=sys.stderr)
        return 2
    text = brief.read_text(encoding="utf-8")
    if args.max_chars:
        text = text[: args.max_chars]
    print(text)
    return 0


def command_show(args: argparse.Namespace) -> int:
    out = Path(args.out)
    if args.section:
        data = json.loads((out / "sections.json").read_text(encoding="utf-8"))
        section = next((s for s in data["sections"] if s["section_id"] == args.section), None)
        if not section:
            print("section not found", file=sys.stderr)
            return 2
        blocks = [json.loads(line) for line in
                  (out / "blocks.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        selected = [b for b in blocks if b.get("section_id") == section["section_id"]]
        print(f"# {section['title']} (page {section['pdf_page_start']}-{section['pdf_page_end']})")
        print(f"# evidence: {json.dumps(section['segmentation_evidence'], ensure_ascii=False)}")
        for block in selected:
            print(f"\n[{block['block_id']} p{block['pdf_page']} "
                  f"bbox={block['bbox']}]\n{block['text']}")
        return 0
    if args.page:
        pages = json.loads((out / "pages.json").read_text(encoding="utf-8"))["pages"]
        page = next((p for p in pages if p["pdf_page"] == args.page), None)
        if not page:
            print("page out of range", file=sys.stderr)
            return 2
        blocks = [json.loads(line) for line in
                  (out / "blocks.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        print(f"# page {args.page} (columns={page.get('columns')}, "
              f"chars={page['text_layer_chars']})")
        for block in [b for b in blocks if b["pdf_page"] == args.page]:
            print(f"\n[{block['block_id']} bbox={block['bbox']}]\n{block['text']}")
        return 0
    if args.table:
        data = json.loads((out / "tables.json").read_text(encoding="utf-8"))
        table = next((t for t in data["tables"] if t["table_id"] == args.table), None)
        if not table:
            print("table not found", file=sys.stderr)
            return 2
        print(f"# {table['table_id']} page {table['page_start']}-{table['page_end']} "
              f"({table['n_rows']}x{table['n_cols']}, {table['method']})")
        print(f"# caption: {table.get('caption')}")
        print(table["markdown"])
        return 0
    if args.formula:
        data = json.loads((out / "formulas.json").read_text(encoding="utf-8"))
        formula = next((f for f in data["formulas"] if f["formula_id"] == args.formula), None)
        if not formula:
            print("formula not found", file=sys.stderr)
            return 2
        print(json.dumps(formula, ensure_ascii=False, indent=2))
        return 0
    if args.grep:
        pattern = re.compile(args.grep, re.IGNORECASE)
        blocks = [json.loads(line) for line in
                  (out / "blocks.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
        hits = 0
        for block in blocks:
            if pattern.search(block["text"]):
                hits += 1
                print(f"[{block['block_id']} p{block['pdf_page']} bbox={block['bbox']}] "
                      f"{block['text'][:400]}\n")
                if hits >= args.limit:
                    break
        if not hits:
            print("no match", file=sys.stderr)
            return 1
        return 0
    print("choose one of --section/--page/--table/--formula/--grep", file=sys.stderr)
    return 2


def command_validate(args: argparse.Namespace) -> int:
    out = Path(args.out)
    report = json.loads((out / "validation_report.json").read_text(encoding="utf-8"))
    print(json.dumps({"checks": report.get("checks"),
                      "anchor_verbatim_ratio": report.get("anchor_verbatim_ratio"),
                      "low_coverage_pages": report.get("low_coverage_pages"),
                      "unverified": len(report.get("unverified_anchors", [])),
                      "order_violations": len(report.get("reading_order_violations", [])),
                      "header_footer_leaks": len(report.get("header_footer_leaks", [])),
                      "table_findings": report.get("table_findings"),
                      }, ensure_ascii=False, indent=2))
    return 0 if all(report.get("checks", {}).values()) else 1


def command_doctor(args: argparse.Namespace) -> int:
    info: dict[str, Any] = {"python": sys.version.split()[0], "platform": sys.platform,
                            "backends": backends.probe(),
                            "available_backends": backends.available_backends()}
    try:
        import render_ocr
        info["render_ocr"] = render_ocr.doctor() if hasattr(render_ocr, "doctor") else render_ocr.probe()
    except Exception as exc:
        info["render_ocr"] = {"available": False, "reason": str(exc)}
    try:
        import docparse_layout  # noqa: F401
        import docparse_structure  # noqa: F401
        import docparse_tables  # noqa: F401
        info["modules"] = "ok"
    except Exception as exc:
        info["modules"] = f"import error: {exc}"
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def command_tables(args: argparse.Namespace) -> int:
    out = Path(args.out)
    data = json.loads((out / "tables.json").read_text(encoding="utf-8"))
    if not args.markdown:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    for table in data["tables"]:
        print(f"### {table['table_id']} (page {table['page_start']}-{table['page_end']})")
        print(table.get("caption") or "")
        print(table["markdown"])
        print()
    return 0


def command_selftest(args: argparse.Namespace) -> int:
    script = HERE.parent / "tests" / "selftest.py"
    if not script.exists():
        print(f"selftest script missing at {script}", file=sys.stderr)
        return 2
    import subprocess
    return subprocess.call([sys.executable, str(script)])


UNIT_RE = re.compile(
    r"(?<![A-Za-z])(?:\d+(?:\.\d+)?)\s*(?:%|ms\b|s\b|GB\b|GiB\b|MB\b|MiB\b|KB\b|"
    r"TB\b|FLOPs?\b|B\b|K\b|M\b|pt\b|px\b|\u00d7|x\b|\u00b0|\u03bcs\b|ns\b|"
    r"hours?\b|minutes?\b|seconds?\b|epochs?\b|steps?\b|layers?\b|params?\b)")


def build_facts(pages: list[dict[str, Any]], sections: list[dict[str, Any]],
                tables: list[dict[str, Any]], formulas: list[dict[str, Any]],
                limit: int = 400) -> list[dict[str, Any]]:
    """Index the sentences, table rows and formulas that carry quantitative claims.

    The agent answers questions such as "what dataset size / accuracy / hyper-parameter" by
    reading this index instead of scanning the whole document; every fact keeps its page,
    bbox and verbatim quote so the answer can cite it.
    """
    facts: list[dict[str, Any]] = []
    section_titles = {section["section_id"]: section["title"] for section in sections}

    def add(kind: str, page: int, bbox: list[float], quote: str, section_id: str | None,
            extra: dict[str, Any] | None = None) -> None:
        if len(facts) >= limit or not quote:
            return
        item = {"fact_id": f"fact_{len(facts) + 1:04d}", "kind": kind, "pdf_page": page,
                "bbox": [round(float(v), 2) for v in bbox] if bbox else None,
                "quote": quote[:400],
                "section_id": section_id,
                "section_title": section_titles.get(section_id or "", None),
                "numbers": re.findall(r"[-+]?\d[\d,]*(?:\.\d+)?", quote)[:12]}
        if extra:
            item.update(extra)
        facts.append(item)

    for page in pages:
        for block in page.get("blocks", []):
            text = block.get("text") or ""
            if len(text) < 12:
                continue
            for sentence in re.split(r"(?<=[.!?\u3002\uff01\uff1f])\s+|\n", text):
                sentence = sentence.strip()
                if len(sentence) < 12:
                    continue
                # publication years and page ranges are not quantitative claims
                substantive = re.sub(r"\((?:19|20)\d{2}[a-z]?\)|(?:19|20)\d{2}(?=[.,;)\s])|"
                                     r"\bpages?\s+\d[\d\u2013\-]*|arXiv:\d{4}\.\d{4,5}", "",
                                     sentence)
                numbers = re.findall(r"[-+]?\d[\d,]*(?:\.\d+)?", substantive)
                if not numbers:
                    continue
                if re.match(r"^\s*(?:Proceedings|In\s+Proceedings|arXiv|Association for)",
                            sentence, re.IGNORECASE) and len(numbers) < 2:
                    continue
                if len(numbers) < 2 and not UNIT_RE.search(sentence):
                    continue
                add("sentence", block["pdf_page"], block["bbox"], sentence,
                    block.get("section_id"))
    for table in tables:
        caption = table.get("caption") or table["table_id"]
        add("table_caption", table["page_start"], table["bbox"], caption, table.get("section_id"))
        header = [cell["text"] for cell in table["cells"] if cell["row"] == 0]
        for row in range(1, table["n_rows"]):
            cells = [cell["text"] for cell in table["cells"] if cell["row"] == row]
            if not any(re.search(r"\d", cell) for cell in cells):
                continue
            line = " | ".join(cells)
            if header and row == 1:
                line = " | ".join(f"{h}: {c}" for h, c in zip(header, cells) if h or c)
            add("table_row", table["page_start"], table["bbox"],
                f"{table['table_id']} r{row}: {line}", table.get("section_id"))
    for formula in formulas:
        if formula.get("numbers") or re.search(r"\d", formula.get("raw", "")):
            number = f"({formula['number']})" if formula.get("number") else formula["formula_id"]
            add("formula", formula["pdf_page"], formula["bbox"],
                f"{number} {formula['text_linear']}", formula.get("section_id"))
    return facts


def render_facts_md(facts: list[dict[str, Any]], title: str | None) -> str:
    lines = ["# Numeric evidence index", "",
             f"Document: {title or 'untitled'} — {len(facts)} quantitative facts with page anchors.",
             "Every line is a verbatim quote (or a table row) extracted from the PDF; cite the",
             "page and quote when answering. Use `show --page/--section/--grep` for context.", ""]
    current = object()
    for fact in facts:
        section = fact.get("section_title") or "(front matter / unattributed)"
        if section != current:
            lines.append(f"## {section}")
            lines.append("")
            current = section
        anchor = f"p{fact['pdf_page']}"
        lines.append(f"- [{fact['fact_id']} {anchor}] {fact['quote']}")
    lines.append("")
    return "\n".join(lines)


def command_facts(args: argparse.Namespace) -> int:
    out = Path(args.out)
    path = out / "facts.md"
    if not path.exists():
        print(f"facts.md missing under {out}; run parse/run first", file=sys.stderr)
        return 2
    text = path.read_text(encoding="utf-8")
    if args.max_chars:
        text = text[: args.max_chars]
    print(text)
    return 0


def command_fill(args: argparse.Namespace) -> int:
    """Merge the agent's answers into result.json without touching the parse record."""
    out = Path(args.out)
    result_path = out / "result.json"
    if not result_path.exists():
        print(f"result.json missing under {out}; run parse/run first", file=sys.stderr)
        return 2
    result = json.loads(result_path.read_text(encoding="utf-8"))
    updates: dict[str, Any] = {}
    if args.answers:
        payload = json.loads(Path(args.answers).read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            print("--answers must contain a JSON object", file=sys.stderr)
            return 2
        updates.update(payload)
    for pair in args.set or []:
        if "=" not in pair:
            print(f"--set expects key=value, got {pair!r}", file=sys.stderr)
            return 2
        key, value = pair.split("=", 1)
        stripped = value.strip()
        if stripped.startswith(("[", "{")):
            try:
                updates[key] = json.loads(stripped)
                continue
            except Exception:
                pass
        updates[key] = value
    if not updates:
        print("nothing to fill: pass --answers FILE and/or --set key=value", file=sys.stderr)
        return 2
    for key, value in updates.items():
        result[key] = value
    meta = result.setdefault("_docparse", {})
    changes = meta.setdefault("change_records", [])
    changes.append({"at": utc_now(), "event": "answers_filled",
                    "fields": sorted(updates), "note": "values supplied by the agent"})
    write_json(result_path, result)
    print(json.dumps({"ok": True, "filled_fields": sorted(updates), "path": str(result_path)},
                     ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="docparse", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=f"docparse {VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="full pipeline from an evaluation input directory")
    run.add_argument("--input", default="/input")
    run.add_argument("--out", default="/app/output")
    run.add_argument("--work", default=None)
    run.add_argument("--pdf", default=None)
    run.add_argument("--backend", default="auto")
    run.add_argument("--ocr", default="auto", choices=["auto", "off", "force"])
    run.add_argument("--ocr-lang", default="eng")
    run.add_argument("--dpi", type=int, default=300)
    run.add_argument("--fast", action="store_true",
                     help="skip OCR and optional passes (text-layer only)")
    run.set_defaults(func=command_run)

    parse = sub.add_parser("parse", help="full pipeline for one PDF")
    parse.add_argument("--pdf", required=True)
    parse.add_argument("--out", required=True)
    parse.add_argument("--backend", default="auto")
    parse.add_argument("--ocr", default="auto", choices=["auto", "off", "force"])
    parse.add_argument("--ocr-lang", default="eng")
    parse.add_argument("--dpi", type=int, default=300)
    parse.add_argument("--fast", action="store_true",
                       help="skip OCR and optional passes (text-layer only)")
    parse.set_defaults(func=command_parse)

    brief = sub.add_parser("brief", help="print the compact digest")
    brief.add_argument("--out", required=True)
    brief.add_argument("--max-chars", type=int, default=0)
    brief.set_defaults(func=command_brief)

    show = sub.add_parser("show", help="targeted excerpts with anchors")
    show.add_argument("--out", required=True)
    show.add_argument("--section", default=None)
    show.add_argument("--page", type=int, default=None)
    show.add_argument("--table", default=None)
    show.add_argument("--formula", default=None)
    show.add_argument("--grep", default=None)
    show.add_argument("--limit", type=int, default=10)
    show.set_defaults(func=command_show)

    validate = sub.add_parser("validate", help="re-read the validation report")
    validate.add_argument("--out", required=True)
    validate.set_defaults(func=command_validate)

    doctor = sub.add_parser("doctor", help="probe backends and OCR")
    doctor.set_defaults(func=command_doctor)

    tables = sub.add_parser("tables", help="dump tables")
    tables.add_argument("--out", required=True)
    tables.add_argument("--markdown", action="store_true")
    tables.set_defaults(func=command_tables)

    facts = sub.add_parser("facts", help="print the numeric evidence index")
    facts.add_argument("--out", required=True)
    facts.add_argument("--max-chars", type=int, default=0)
    facts.set_defaults(func=command_facts)

    fill = sub.add_parser("fill", help="merge agent answers into result.json")
    fill.add_argument("--out", required=True)
    fill.add_argument("--answers", default=None, help="JSON object file with field values")
    fill.add_argument("--set", action="append", default=None,
                      help="key=value (repeatable; JSON values accepted)")
    fill.set_defaults(func=command_fill)

    selftest = sub.add_parser("selftest", help="run bundled fixtures")
    selftest.set_defaults(func=command_selftest)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                         ensure_ascii=False), file=sys.stderr)
        if os.environ.get("DOCPARSE_DEBUG"):
            raise
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
