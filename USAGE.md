# USAGE — `docparse` command and artifact reference

Produced by running the CLI in this repository (Python 3.13.14, win32). Output blocks are trimmed
(`…`); nothing is paraphrased. `cd submission; export PYTHONUTF8=1`.

`--version` → `docparse 1.0.0`. Log lines from `run`/`parse` go to **stderr**; stdout is the JSON
result (or the requested text). Exit codes: `0` ok · `1` pipeline error, failing validation check, or
`--grep` with no match · `2` usage problem (missing artifacts, out-of-range page, unknown id, missing
selftest script).

## 1. `run` — full pipeline from an evaluation input directory

```
docparse run [--input INPUT] [--out OUT] [--work WORK] [--pdf PDF]
             [--backend BACKEND] [--ocr {auto,off,force}] [--ocr-lang OCR_LANG]
             [--dpi DPI] [--fast]
```

| Flag | Default | Meaning |
| --- | --- | --- |
| `--input` | `/input` | directory with `case.json`/`input.json`/`task.json` and `task.md`/`task.txt`/`README.md` |
| `--out` | `/app/output` | artifact directory (created if absent) |
| `--work` | `<out>/../work` | accepted for compatibility; unused (OCR images go to `<out>/ocr_pages`) |
| `--pdf` | auto | explicit PDF, overriding the search (`case.json` keys `pdf/pdf_path/file/path/document/input_file/source_pdf`, then `*.pdf`, largest first) |
| `--backend` | `auto` | `pymupdf` \| `pdfplumber` \| `minipdf` \| `pypdf` \| `pypdf2` |
| `--ocr` | `auto` | `auto` \| `off` \| `force` (page selection is always “no text layer”) |
| `--ocr-lang` | `eng` | OCR language tag |
| `--dpi` | `300` | render DPI for OCR |
| `--fast` | off | skips the render/OCR stage; `parse.ocr.status = skipped_fast_mode` (no other stage is gated on it) |

Writes all artifacts (§9) plus `task_snapshot.md` / `case_snapshot.json` when present, and a JSON
summary on stdout. Real run on case `judge-colbert-001` (10-page paper):

```console
$ python scripts/docparse.py run --input /input --out /app/output
{"ok": true, "status": "success", "out": "..\\tmp\\docs_run",
 "counts": {"page_count": 10, "line_count": 935, "block_count": 115, "section_count": 26,
            "table_count": 3, "formula_count": 3, "figure_count": 6, "caption_count": 10,
            "reference_count": 42, "footnote_count": 27, "header_footer_count": 0,
            "table_cell_count": 101},
 "validation": {"anchor_verbatim": false, "reading_order_monotone": true,
                "no_header_footer_leak": true, "coverage_ok": true,
                "tables_ok": false, "formula_numbering_ok": false}}
```

Top-level keys of the resulting `result.json` (case has an `output_contract`):

```
['answer', 'key_results', 'evidence', 'limitations', '_docparse', 'status', 'document', 'parse',
 'sections', 'tables', 'formulas', 'figures', 'references', 'footnotes', 'evidence_summary',
 'validation', 'sources', 'uncertainty', 'changes', 'generated_at', 'wall_time_s', 'case_id']
```

Without a contract the parse record sits at the top level and `_docparse` carries only `case_id`,
`pipeline_version`, `contract_fields`.

## 2. `parse` — one PDF, no case or contract

```
docparse parse --pdf PDF --out OUT [--backend BACKEND] [--ocr {auto,off,force}]
               [--ocr-lang OCR_LANG] [--dpi DPI] [--fast]
```

```console
$ python scripts/docparse.py parse --pdf "/path/bert-acl.pdf" --out ../tmp/docs_check
{"ok": true, "status": "success",
 "counts": {"page_count": 8, "line_count": 668, "block_count": 105, "section_count": 18,
            "table_count": 3, "formula_count": 1, "figure_count": 2, "caption_count": 7,
            "reference_count": 35, "footnote_count": 5, "header_footer_count": 8,
            "table_cell_count": 83}}
```

`case_id` is the PDF stem; `--pdf` and `--out` are required.

## 3. `brief` — compact digest for the agent

```
docparse brief --out OUT [--max-chars MAX_CHARS]
```

`--max-chars` default `0` prints everything. Without artifacts: exit 2,
`brief.md missing under <dir>; run parse/run first`.

```console
$ python scripts/docparse.py brief --out ../tmp/docs_check --max-chars 700
# Parse brief

- status: **success**  backend: minipdf  pages: 8  language: en
- title: Inter-sentence Relation Extraction with Document-level Graph Convolutional Neural Network
- authors: Sunil Kumar Sahu, Fenia Christopoulou
- affiliations: National Centre | School of Computer Science, The Univ | Toyota Technological Institute, | Research Center (AIRC),
- counts: blocks=105 sections=18 tables=3 formulas=1 figures=2 references=35 footnotes=5
- anchors: 169/169 verified verbatim

## Abstract
Inter-sentence relation extraction deals with a number of complex semantic relationships in documents, which require 
```

Sections of `brief.md`: header (status/backend/pages/language), title, authors, affiliations, counts,
anchor ratio, Abstract (≤1200 chars), **Section tree** (page ranges + block counts), **Tables**,
**Formulas (first 20)**, **References (first 5)**, **Uncertainty / review flags**
(`[impact] item: reason (pages …)`), **Validation checks** (`PASS`/`REVIEW`), **How to fill
result.json**.

## 4. `show` — targeted excerpts with anchors

```
docparse show --out OUT [--section ID] [--page N] [--table ID] [--formula ID] [--grep PAT] [--limit N]
```

One selector; `--limit` default 10. Missing/ambiguous → exit 2 (`choose one of …`, `page out of
range`, `section/table/formula not found`); `--grep` with no hit → exit 1 (`no match`).

```console
$ python scripts/docparse.py show --out ../tmp/docs_check --page 1
# page 1 (columns={'lefts': [65.88, 274.38], 'separators': [304.75], 'separation': 208.5,
 'method': 'gutter_crossing_analysis', 'confidence': 0.746, …}, chars=3375)

[p001_b000 bbox=[89.01, 263.94, 273.26, 524.28]]
Abstract Inter-sentence relation extraction deals with a number of complex semantic relationships …

[p001_b001 bbox=[72.0, 538.67, 290.27, 747.0]]
1 Introduction Semantic relationships between named entities often span across multiple sentences. …

$ python scripts/docparse.py show --out ../tmp/docs_check --section sec_004
# 2.1 Input Layer (page 2-2)
# evidence: {"rule": "decimal_numbering", "font_size": 10.91, "body_font_size": 10.9, "bold": false, "quote": "2.1 Input Layer", "confidence": 0.75, "needs_review": false}

[p002_b013 p2 bbox=[307.28, 310.0, 525.54, 352.42]]
2.1 Input Layer In the input layer, we map each word i and its relative positions to the ﬁrst and second target entities
…

$ python scripts/docparse.py show --out ../tmp/docs_check --table tab_004_002
# tab_004_002 page 4-4 (7x5, whitespace_columns)
# caption: Table 1: Statistics of the CDR and CHR datasets. We used 100-dimentional word embeddings trained on PubMed with GloVe (Pennington et al., … If two3
| Data | Count | T rain | De v . | T est |
| --- | --- | --- | --- | --- |
|  | # Articles | 500 | 500 | 500 |
| CDR | # Positi v e pairs | 1,038 | 1,012 | 1,066 |
…

$ python scripts/docparse.py show --out ../tmp/docs_check --formula eq_003_001
{
  "formula_id": "eq_003_001", "number": "1", "pdf_page": 3,
  "bbox": [307.28, 170.12, 525.55, 181.97],
  "text_linear": "W ^{(0)} , W ^{(1)} are the parameters of tw o FFNNs for",
  "raw": "W , W are the parameters of two FFNNs for(0) (1)",
  "markup": "W ^{(0)} , W ^{(1)} are  the  parameters  of  tw o  FFNNs  for",
  "symbols": [], "font_size": 10.91, "centered": false,
  "evidence_rule": "equation_number", "needs_review": true,
  "latex_guess": {"latex": "W ^{(0)} , W ^{(1)} are the parameters of tw o FFNNs for", "confidence": 0.2, "note": "best-effort symbol transliteration; structure is not parsed into fractions/roots because glyph geometry alone is ambiguous"},
  "lines": [{"text": "W , W are the parameters of two FFNNs for(0) (1)"}]
}

$ python scripts/docparse.py show --out ../tmp/docs_check --grep "hyper-parameter" --limit 2
[p004_b010 p4 bbox=[307.28, 326.58, 525.54, 377.15]] edge types in the training set to choose the top-N edges in Section 2.3. We refer to the supplementary materials for the details of the training and hyper-parameter settings.

[p008_b000 p8 bbox=[72.0, 65.52, 251.99, 76.27]] A Training and Hyper-parameter
```

Notes visible in the real output: the caption swallowed following body prose; the superscript markup
is right while `tw o` shows the bundled reader's letter-spacing artefact; `eq_003_001` is a body line
ending in `(1)` (a false positive of the `equation_number` rule — every formula is `needs_review`).

## 5. `validate` — re-check the recorded verification state

```
docparse validate --out OUT
```

Prints a summary of `validation_report.json`; exits 1 if any recorded check is false.

```console
$ python scripts/docparse.py validate --out ../tmp/docs_check; echo "exit=$?"
{
  "checks": {"anchor_verbatim": true, "reading_order_monotone": true,
             "no_header_footer_leak": true, "coverage_ok": true,
             "tables_ok": false, "formula_numbering_ok": true},
  "anchor_verbatim_ratio": 1.0, "low_coverage_pages": [], "unverified": 0,
  "order_violations": 0, "header_footer_leaks": 0,
  "table_findings": [{"table_id": "tab_003_001",
                      "issues": ["many_empty_cells", "heuristic_method_needs_review"]}, …]
}
exit=1
```

Anchor quotes are re-verified **during** `run`/`parse` (`build_evidence` → `validate_all`); `validate`
re-reads that report and does not re-parse the PDF. To re-verify after editing artifacts, rerun
`parse`/`run` (deterministic apart from `generated_at`/`wall_time_s`) or re-check quotes as in
[`references/anchor-format.md`](references/anchor-format.md).

## 6. `doctor` — probe every backend, renderer and OCR engine

```
docparse doctor          # no inputs, no artifacts; JSON on stdout
```

```console
$ python scripts/docparse.py doctor
{
  "python": "3.13.14", "platform": "win32",
  "backends": {
    "pymupdf": {"available": false, "version": null, "reason": "module not importable"},
    "pdfplumber": {"available": false, "version": null, "reason": "module not importable"},
    "pdfminer":  {"available": false, "version": null, "reason": "module not importable"},
    "pypdf":     {"available": true,  "version": "6.16.2", "reason": "import ok"},
    "pypdf2":    {"available": false, "version": null, "reason": "module not importable"},
    "minipdf":   {"available": true,  "version": "minipdf 1.0", "reason": "bundled vendor/minipdf.py"}
  },
  "available_backends": ["minipdf", "pypdf"],
  "render_ocr": { … },
  "modules": "ok"
}
```

On the development machine `render_ocr` reported `chosen_render = winrt`,
`chosen_ocr = winrt`, `can_preprocess = true`, `pil = 12.3.0`,
`render.winrt: Windows.Data.Pdf (PowerShell 5.1)`, `ocr.winrt: Windows.Media.Ocr`,
`languages: ["en-US", "zh-Hans-CN"]`, and the remediation list (`pip install pymupdf`, `pip install
pypdfium2`, `apt-get install poppler-utils|mupdf-tools|ghostscript|tesseract-ocr …`). If
`import render_ocr` itself fails, doctor reports `{"available": false, "reason": "<exception>"}`.
**Availability is environment dependent** — always run `doctor` before promising OCR.

## 7. `tables` — dump tables

```
docparse tables --out OUT [--markdown]
```

Without `--markdown` it prints `tables.json`. With it, per table: `### id (page start-end)`, caption,
Markdown grid, blank line:

```console
$ python scripts/docparse.py tables --out ../tmp/docs_check --markdown | head -6
### tab_003_001 (page 3-3)

| head (1) (0) K |  |  |
| --- | --- | --- |
| x = W ReLU W x |  | ; |
| i head head i |  |  |
```

## 8. `selftest` — bundled synthetic fixtures

```
docparse selftest
```

Runs `<skill>/tests/selftest.py` as a subprocess and returns its exit code. That script generates the
six fixtures with `make_fixtures.py` when missing, runs the **real CLI** per fixture via `subprocess`,
and asserts the documented contract against `*.truth.json`:

```console
$ python scripts/docparse.py selftest; echo "exit=$?"
{
  "two_column": {"passed": true, "checks": [{"name": "process_exit_zero", "passed": true, "detail": "exit=0 stderr=[…]"}, …]},
  … {"long_doc": {"passed": true, "checks": […]}}
}[selftest] 6/6 fixtures passed
exit=0
```

Observed statuses: `two_column` success (16 checks), `booktabs` success (9), `formula_heavy` success
(9, symbols preserved), `image_only` **unreadable** (10, no text layer), `weird` success (8),
`long_doc` partial (8, page-1 coverage REVIEW) — 60 assertions, 0 failures. Other harnesses:
`tests/vendor_check.py` (reader baseline), `tests/render_check.py` (render/OCR paths),
`tests/bench.py` (baseline vs Skill).

## 9. Artifact schemas (field level)

UTF-8; written atomically (`.tmp` + rename); deterministic apart from `generated_at`/`wall_time_s`.
Coordinates are PDF points, **top-left** origin in the displayed page frame, `[x0,y0,x1,y1]` with
`x0≤x1`, `y0≤y1`. Pages are **1-based**.

**`pages.json`** — `{pdf, page_count, pages:[{pdf_page, width, height, rotation, text_layer_chars,
image_area_ratio, printed_page, columns, body_line_count, block_count, warnings}]}`. `columns` is
`null` for single-column pages and otherwise
`{lefts, separators, separation, method:"gutter_crossing_analysis", confidence, gutter_evidence}`.
`warnings` e.g. `dropped N out-of-page text runs (uncomposed transform)`. `needs_ocr`/`rotated_page`
are computed in layout but not serialised here yet — read `text_layer_chars`, `image_area_ratio`,
`rotation`, and `parse.ocr.requested_pages`.

**`blocks.jsonl`** — one object per line:

```json
{"block_id": "p001_b000", "pdf_page": 1, "bbox": [89.01, 263.94, 273.26, 524.28],
 "text": "Abstract Inter-sentence relation extraction deals with a number of complex semantic relationships …",
 "lines": [{"text": "Abstract", "bbox": [158.89, 263.94, 203.38, 274.69], "size": 11.96}, …],
 "size": 11.96, "bold": false, "line_count": 21, "reading_order": 0, "column": 0,
 "order_evidence": {"path": "root>col0", "rule": "column_top_to_bottom", "column": 0, "column_left": 65.88},
 "kind": "body", "section_id": "sec_001", "is_heading": true}
```

`order_evidence.rule` ∈ `front_matter_geometric`, `column_top_to_bottom`, `column_band_top_to_bottom`,
`full_width_element`, `geometric_fallback`, `ocr_only`; `column = -1` for full-width blocks; `kind` ∈
`body`, `body_ocr`; `lines[]` preserves original breaks so hyphenation can be undone.

**`sections.json`** — `{body_font_size, section_count, sections:[{section_id, title, level, number,
pdf_page_start, pdf_page_end, heading_bbox, run_in_body, segmentation_evidence, children, parent_id,
block_count}]}`; `segmentation_evidence = {rule, font_size, body_font_size, bold, quote, confidence,
needs_review}`. `rule` ∈ `decimal_numbering`, `roman_numeral`, `appendix_letter_numbering`,
`named_heading`, `references_title`, `large_font_heading`, `medium_font_heading`, `bold_heading`,
`front_matter_before_first_heading`, `no_heading_found`. `sec_000` is a synthetic container
("Front matter"/"Document body").

**`tables.json`** — `{table_count, tables:[…], detection:{table_count, merged_across_pages}}`;
each table: `table_id, page_start, page_end, n_rows, n_cols, header_rows, bbox, cells[], markdown,
html, method, needs_review, empty_cell_count, caption, caption_id, section_id` (+ `merged_from`,
`merge_confidence`, `fragments_merged` when merged). Cell = `{row, col, rowspan, colspan, text, bbox}`.
`method` ∈ `ruled_grid`, `whitespace_columns`; `rowspan`/`colspan` >1 only for ruled grids (see
`references/method-and-limits.md` §4). `table_id` = `tab_<page:03d>_<n:03d>`, not contiguous after
merges — always read ids from `brief.md`/`tables.json`.

**`formulas.json`** — `{formula_count, formulas:[…], numbering:{numbers_seen, continuity_gaps, note}}`;
each formula: `formula_id, number, pdf_page, bbox, text_linear, raw, markup, symbols[], font_size,
centered, evidence_rule, needs_review, latex_guess{latex, confidence, note}, lines[]`. Sub/superscript
markup comes from run size + baseline offset; `latex_guess` never replaces `text_linear`;
`evidence_rule` ∈ `equation_number`, `centered_math_line`; every formula is `needs_review: true`.

**`figures.json`** — `{figure_count, figures:[{figure_id, label, number, caption, caption_bbox,
pdf_page, image_bbox, caption_id, needs_review}], captions:[{caption_id, kind, label, number, text,
pdf_page, bbox, line_count, needs_review}]}`; `kind` ∈ `figure`, `table`; `image_bbox` is `null` when
no image is within 400 pt of the caption.

**`references.json`** — `{section_id, heading, entry_count, method, entries:[{reference_id, raw,
pdf_page, bbox, line_count, needs_review}]}`; entries start at the list margin and match a numbered or
author-year pattern; continuations are appended to `raw`.

**`footnotes.json`** — `{footnote_count, footnotes:[{pdf_page, text, bbox, font_size, evidence_rule,
needs_review}]}`; `evidence_rule` ∈ `small_font_in_bottom_band`, `small_font_with_marker`.
**`headers_footers.json`** — `{count, items:[{pdf_page, zone, text, bbox, reason, repeated_on_pages}],
printed_page_offset, note}`; `zone` ∈ `header`, `footer`; `reason` ∈ `repeated_across_pages`,
`page_number_pattern`.

**`evidence.jsonl`** — one anchor per line:

```json
{"anchor_id": "p001_b000", "kind": "block", "pdf_page": 1, "bbox": [89.01, 263.94, 273.26, 524.28],
 "quote": "Abstract Inter-sentence relation extraction deals with a number of complex semantic relationships in documents, which require local, non-local, syntactic and semantic dependencies. Existing methods do not fully exploit such dependencies. We",
 "method": "minipdf+layout", "verified": true}
```

`kind` ∈ `block`, `section_heading`, `table`, `formula`, `figure`, `reference`, `footnote`;
`anchor_id` equals the element id. Rules: [`references/anchor-format.md`](references/anchor-format.md).

**`validation_report.json`** — `anchors_checked`, `anchors_verified`, `anchor_verbatim_ratio`,
`per_page_anchor_ratio` (present here, omitted from `result.json`), `unverified_anchors` (≤200),
`reading_order_violations` (≤100), `header_footer_leaks` (≤50), `coverage[]`
(`{pdf_page, layer_chars, captured_chars, ratio}`), `low_coverage_pages` (<0.75),
`table_findings` (`degenerate_grid`, `many_empty_cells`, `heuristic_method_needs_review`),
`formula_numbering_gaps`, `sections_without_content`, `checks`.

**`result.json`** — with a contract: contract fields at top level plus `_docparse`
(`case_id, pipeline_version, contract_fields`, and a copy of parse keys that collide with contract
fields); without: the parse record at top level. Parse keys: `status`, `document`
(`title, title_confidence, authors, author_line, affiliations, emails, abstract,
abstract_label_detected, keywords, language, pdf_page_count, metadata, backend, encrypted,
needs_pass`), `parse` (`counts, body_font_size, columns, headers_footers, printed_page_offset, ocr,
formula_numbering, table_detection`, `cross_page_continuations`), `sections`, `tables`, `formulas`,
`figures`, `references`, `footnotes`, `evidence_summary`, `validation`, `sources`, `uncertainty`,
`limitations`, `changes`, `generated_at`, `wall_time_s`, `case_id`.

`parse.cross_page_continuations` = `[{from_block, to_block, from_page, to_page, joined_preview, note}]`;
the two blocks also carry `continues_to`/`continues_from`; raw text is never merged. Real example
(`bert-acl`): `{"from_block": "p001_b007", "to_block": "p002_b000", "from_page": 1, "to_page": 2,
"joined_preview": "for Computational Linguistics, pages 4309–4316 …", "note": "raw text is NOT merged;
both blocks keep page anchors"}`.

`parse.ocr` = `{requested_pages, attempted_pages, performed, pages[], status, reason}` + render
details; `performed` is true **only** when characters were produced; `status` ∈ `not_needed`,
`skipped_by_option`, `skipped_fast_mode`, `unavailable`, `partial`; page rows carry
`{pdf_page, engine, chars, confidence, method, needs_review, preprocess}` or `{ok:false, error}`.

**`capabilities.json`** = `{backends: <probe()>, python, render_ocr: <probe()>}` captured at run time.
**`changes.jsonl`** rows = `{timestamp, event, detail, files}`. **`run.log`** = timestamped lines (also
on stderr).

## 10. Working inside the `/input` → `/app/output` contract

1. `python3 scripts/docparse.py run --input /input --out /app/output` — everything lands under
   `/app/output`, including `result.json` with every `output_contract` field.
2. Read `brief.md` first, then `show` for details.
3. Edit `result.json` **in place**: replace placeholders (`null`/`""`/`[]`) with the real answer and
   key results; keep the parser-filled document/structure fields; add anchors to `evidence` (copy them
   from `evidence.jsonl`).
4. Keep `status` honest; put what the source does not report into `uncertainty`/`limitations`, and
   append a row to `changes.jsonl` when you materially change the file.
5. Re-run `validate --out /app/output` and fix or report anything that fails.
6. Write nothing outside `/app/output`; OCR scratch images already live in `/app/output/ocr_pages`.

## 11. Reading a failure

- `{"ok": false, "error": "FileNotFoundError: PDF not found: …"}` → wrong `--pdf`/`--input`.
- `RuntimeError: No backend could read the PDF. minipdf: MinipdfError: no PDF objects found … (not a
  PDF file?); pypdf: PdfStreamError: Stream has ended unexpectedly` → corrupt/non-PDF input.
- `ValueError: unknown backend 'x'; choose from ['pymupdf', 'pdfplumber', 'minipdf', 'pypdf',
  'pypdf2']` → fix `--backend`.
- `brief.md missing under <dir>; run parse/run first` (exit 2) → no artifacts yet or wrong `--out`
  (relative paths resolve from your current directory).
- `validate` exit 1 → read `validation_report.json`; the failing check names the artifact to inspect
  (`unverified_anchors`, `reading_order_violations`, `header_footer_leaks`, `low_coverage_pages`,
  `table_findings`, `formula_numbering_gaps`).
- `status: "unreadable"` → no page had ≥40 text-layer characters and OCR produced nothing; inspect
  `parse.ocr` (`status`, `attempted_pages`, `reason`, remediation); `skipped_fast_mode` means `--fast`.
- `status: "partial"` → read `uncertainty[]`; every `impact: "high"` item is also in `limitations[]`.
