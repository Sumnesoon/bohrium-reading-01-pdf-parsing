# Minimal end-to-end example

**示例（示意），不是平台案例结果。**
Every output block in this file is a *trimmed illustration* taken from a local run on this machine
with the real CLI; it is not a platform case, not a whiteboard comparison, and not an official score.
Counts and ids in your run will differ with the PDF and the installed backends.

---

## 1. Input

For a reproduction on your own machine, any real paper works; this example uses an 8-page two-column
ACL paper present on the development machine (`bert-acl.pdf`).

If you have no PDF at hand, the input model in one sentence is a page like:

> Page 1 of an 8-page, 612 × 792 pt two-column paper. A full-width title block and author line sit in
> the top 22 % of the page. Below them the abstract spans the full width, followed by two body columns
> with a vertical gutter near `x ≈ 305 pt`; each column is ≈ 210 pt wide. A full-width table sits at
> the bottom of page 3, figures interrupt the columns, page numbers `4309…` are printed centred near
> `y ≈ 778 pt`, and a `References` list starts on page 6. Page 8 is a one-column appendix.

That description is the shape the layout code reconstructs: columns from gutter crossings, full-width
elements as bands, margins as repeated/`page-number` lines.

## 2. The exact commands

```bash
export PYTHONUTF8=1
cd submission

# one parse, all artifacts
python3 scripts/docparse.py parse --pdf "/path/to/paper.pdf" --out /tmp/paper_out

# the cheap digest
python3 scripts/docparse.py brief --out /tmp/paper_out --max-chars 6000

# one page, with anchors
python3 scripts/docparse.py show --out /tmp/paper_out --page 1

# the recorded verification state (exit 1 when a check is false)
python3 scripts/docparse.py validate --out /tmp/paper_out
```

For the evaluation layout the same first step is
`python3 scripts/docparse.py run --input /input --out /app/output`. Add `--fast` for a
text-layer-only pass that skips OCR.

## 3. Trimmed illustrative output

**示例（示意），不是平台案例结果。**

`parse` (stdout; log lines were printed to stderr and are omitted):

```json
{"ok": true, "status": "success",
 "counts": {"page_count": 8, "line_count": 668, "block_count": 105, "section_count": 18,
            "table_count": 3, "formula_count": 1, "figure_count": 2, "caption_count": 7,
            "reference_count": 35, "footnote_count": 5, "header_footer_count": 8,
            "table_cell_count": 83}}
```

`brief --max-chars 6000` (first lines):

```markdown
# Parse brief

- status: **success**  backend: minipdf  pages: 8  language: en
- title: Inter-sentence Relation Extraction with Document-level Graph Convolutional Neural Network
- authors: Sunil Kumar Sahu, Fenia Christopoulou
- counts: blocks=105 sections=18 tables=3 formulas=1 figures=2 references=35 footnotes=5
- anchors: 169/169 verified verbatim

## Section tree
- [sec_001] Abstract (p1, blocks=1)
- [sec_002] 1 Introduction (p1-2, blocks=10)
- [sec_003] 2 Proposed Model (p2, blocks=10)
  - [sec_004] 2.1 Input Layer (p2, blocks=8)
  - [sec_005] 2.2 Graph Construction (p2-4, blocks=41)
  …
```

`show --out /tmp/paper_out --page 1` (trimmed):

```text
# page 1 (columns={'lefts': [65.88, 274.38], 'separators': [304.75], 'separation': 208.5,
 'method': 'gutter_crossing_analysis', 'confidence': 0.746, …}, chars=3375)

[p001_b000 bbox=[89.01, 263.94, 273.26, 524.28]]
Abstract Inter-sentence relation extraction deals with a number of complex semantic relationships …

[p001_b001 bbox=[72.0, 538.67, 290.27, 747.0]]
1 Introduction Semantic relationships between named entities often span across multiple sentences. …
```

`validate --out /tmp/paper_out` (trimmed; `exit=1` because one check is REVIEW):

```json
{"checks": {"anchor_verbatim": true, "reading_order_monotone": true,
            "no_header_footer_leak": true, "coverage_ok": true,
            "tables_ok": false, "formula_numbering_ok": true},
 "anchor_verbatim_ratio": 1.0,
 "low_coverage_pages": [], "unverified": 0, "order_violations": 0,
 "header_footer_leaks": 0,
 "table_findings": [{"table_id": "tab_003_001",
                     "issues": ["many_empty_cells", "heuristic_method_needs_review"]}, …]}
```

`result.json` (excerpt; with a case contract the answer fields appear at the top level, without a
contract the parse record does):

```json
{
  "case_id": "bert-acl",
  "status": "success",
  "document": {
    "title": "Inter-sentence Relation Extraction with Document-level Graph Convolutional Neural Network",
    "title_confidence": 0.95,
    "authors": ["Sunil Kumar Sahu", "Fenia Christopoulou"],
    "abstract": "Inter-sentence relation extraction deals with a number of complex semantic …",
    "language": "en",
    "pdf_page_count": 8,
    "backend": "minipdf",
    "encrypted": false,
    "needs_pass": false
  },
  "evidence_summary": {"anchor_count": 169, "verified_count": 169},
  "sources": [{"type": "pdf", "pages": 8, "backend": "minipdf",
               "printed_page_offset": 4308,
               "note": "page anchors are 1-based PDF page indices; printed page = pdf_page + offset"}],
  "parse": {"cross_page_continuations": [
    {"from_block": "p001_b007", "to_block": "p002_b000", "from_page": 1, "to_page": 2,
     "joined_preview": "… pose a novel model for inter-sentence RE …",
     "note": "raw text is NOT merged; both blocks keep page anchors"}]},
  "_docparse": {"case_id": "bert-acl", "pipeline_version": "1.0.0", "contract_fields": []}
}
```

One real anchor from `evidence.jsonl`:

```json
{"anchor_id": "p001_b000", "kind": "block", "pdf_page": 1,
 "bbox": [89.01, 263.94, 273.26, 524.28],
 "quote": "Abstract Inter-sentence relation extraction deals with a number of complex semantic relationships in documents, which require local, non-local, syntactic and semantic dependencies. Existing methods do not fully exploit such dependencies. We",
 "method": "minipdf+layout", "verified": true}
```

## 4. What to check in the output

1. `brief.md` status and counts — do they match the page count and the structure you can see?
2. `validation_report.json` — which check is REVIEW, and does the reason match the artifact?
3. `show --page N` — are the two columns separate, and is the order top-to-bottom per column?
4. `evidence.jsonl` — do the quotes look like text you can find on that page?
5. `result.json` — are all contract fields present, and is `status` justified by the flags?

A full contract run (`run --input /input --out /app/output`) is shown with real output in
[`../USAGE.md`](../USAGE.md) §1; the field-level schemas are in §9 of the same file.
