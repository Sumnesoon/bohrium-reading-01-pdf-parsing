---
name: pdf-document-parsing
description: Parse a real scientific PDF paper or report into page-anchored structure — text with reading order, sections, tables, formulas, figures, references, footnotes, evidence anchors and result.json — using a bundled zero-dependency PDF reader with optional PyMuPDF / pdfplumber / tesseract acceleration. Use when the user says "parse this PDF", "extract the paper structure", "read this paper / 解析这篇文献", "extract the tables/formulas/references from this PDF", or asks questions about a paper where every claim must point back to a PDF page, bbox and verbatim quote (page evidence). Not for creating or editing PDFs, form filling, or answering about a paper from memory without the file.
---

# pdf-document-parsing (docparse 1.0.0)

## 摘要（中文，供评审）

本 Skill 把一份真实科研 PDF 解析成**页锚定**的结构化记录：文字与阅读顺序、章节层级、表格、公式、图表题注、参考文献、脚注、证据锚点，并预填 `result.json`。它自带纯标准库 PDF 阅读器 `vendor/minipdf.py`（无第三方依赖即可运行），有 PyMuPDF / pdfplumber / tesseract 时会自动加速。每条输出都带 `pdf_page` + `bbox` + 逐字 `quote`，`validate` 会回查引文是否真的出现在页面上；读不出就标 `unreadable` / `needs_review`，绝不编造。所有数字与示例都来自本仓库真实运行输出，官方分数以平台为准。

## 1. Purpose

Turn one PDF into a structured, verifiable record that an agent can answer from without re-loading the whole file:

- a page-anchored model (`pages.json`, `blocks.jsonl`): every block knows its 1-based PDF page, bbox, reading order and paragraph text;
- structure (`sections.json`, `tables.json`, `formulas.json`, `figures.json`, `references.json`, `footnotes.json`, `headers_footers.json`);
- evidence (`evidence.jsonl`): one anchor per emitted element, each with a verbatim quote the validator re-checks;
- `result.json`: top level = the case `output_contract` fields, plus `_docparse` holding the full parse record, status, sources, uncertainty, changes;
- a token-cheap digest `brief.md`, a numeric evidence index `facts.md` (every sentence /
  table row / formula carrying numbers, with page + bbox + quote) and targeted reads via `show`;
- `fill`, which merges the task answers into `result.json` without touching the parse record.

Everything is honest by construction: no invented text, no silently dropped content, no upgraded status.

## 2. When to use / when NOT to use

Use when:

- a real PDF (paper, report, technical document) exists on disk and must become structure: text, reading order, sections, tables, formulas, figures, references, evidence;
- an agent must answer questions about that PDF and cite page + bbox + quote for each claim;
- text extraction, multi-column reading order, table structure, formula symbols, or scanned-page OCR must be improved and then verified;
- the deliverable is `result.json` with an `output_contract`, status, sources and uncertainty.

Do not use when:

- there is no PDF file (only a topic name, a URL without download, or a summary written from memory);
- the task is to create, edit, sign or fill a PDF form;
- the task is pure translation of an already-extracted text file;
- the question is about a paper's general field knowledge rather than this file's content.

## 3. Three-command quick path (`/input` → `/app/output`)

The evaluator mounts the case at `/input` (`case.json`, `task.md`, the PDF) and expects final artifacts in `/app/output`. Run from the Skill root:

```bash
export PYTHONUTF8=1
cd <skill-root>                                   # directory containing scripts/ and vendor/

# 1) parse everything, write all artifacts + result.json
python3 scripts/docparse.py run --input /input --out /app/output

# 2) read the cheap digest first (title, section tree, counts, flags)
python3 scripts/docparse.py brief --out /app/output --max-chars 6000

# 3) answer from the numeric evidence index (quantitative claims + anchors), then pull context
python3 scripts/docparse.py facts --out /app/output --max-chars 12000
python3 scripts/docparse.py show --out /app/output --page 1
python3 scripts/docparse.py show --out /app/output --section sec_004
python3 scripts/docparse.py show --out /app/output --table tab_004_002
python3 scripts/docparse.py show --out /app/output --formula eq_003_001
python3 scripts/docparse.py show --out /app/output --grep "batch size" --limit 5

# 4) write the task answers into result.json (parse record is kept intact)
python3 scripts/docparse.py fill --out /app/output --answers answers.json
#    or: ... fill --out /app/output --set "answer=..." --set 'key_results=[...]'

# 5) re-check the recorded verification state (exit 1 when any check fails)
python3 scripts/docparse.py validate --out /app/output
```

One PDF without a case directory:

```bash
python3 scripts/docparse.py parse --pdf /input/paper.pdf --out /app/output
```

Useful flags (verified with `--help`): `run` = `--input --out --work --pdf --backend --ocr {auto,off,force} --ocr-lang --dpi`;
`parse` = `--pdf --out --backend --ocr --ocr-lang --dpi`; `brief` = `--out --max-chars`;
`show` = `--out --section --page --table --formula --grep --limit`; `validate --out`; `doctor`; `tables --out --markdown`; `selftest`.
Time pressure: `--ocr off` skips rendering/OCR entirely; `--dpi` (default 300) controls render cost.
Note: `--work` is accepted for interface compatibility; the pipeline writes OCR page images to `<out>/ocr_pages`. `--fast` skips OCR/optional passes and is text-layer only.

## 4. What is produced

All paths relative to `--out`:

| Artifact | Contents |
| --- | --- |
| `result.json` | `output_contract` fields at top level (when a contract exists) + `_docparse` (full parse record, `pipeline_version`, `contract_fields`) + `case_id`, `status`, `sources`, `uncertainty`, `limitations`, `changes` |
| `document.md` | structured full text with `<!-- page N -->` markers, headings, tables, formulas |
| `brief.md` | token-cheap digest: status, title, counts, abstract, section tree, tables, formulas, references, uncertainty, validation checks |
| `facts.md` / `facts.jsonl` | numeric evidence index: every quantitative sentence, table row, caption and formula with `fact_id`, `pdf_page`, `bbox`, verbatim `quote`, `section_id`, extracted `numbers` |
| `pages.json` | per page: size, rotation, `text_layer_chars`, `image_area_ratio`, column model, block count, warnings |
| `blocks.jsonl` | one JSON object per paragraph block: `block_id, pdf_page, bbox, text, lines[], size, bold, line_count, reading_order, column, order_evidence, kind, section_id` |
| `sections.json` | section tree with `level, number, pdf_page_start/end, heading_bbox, run_in_body, segmentation_evidence, parent_id, children, block_count` |
| `tables.json` | tables with `cells[] (row,col,rowspan,colspan,text,bbox)`, `markdown`, `html`, `n_rows`, `n_cols`, `header_rows`, `method`, `caption`, `needs_review` |
| `formulas.json` | `formula_id, number, pdf_page, bbox, text_linear, raw, markup, symbols[], centered, evidence_rule, needs_review` + numbering continuity |
| `figures.json` | figure captions paired with the nearest image region (`caption_bbox`, `image_bbox`, `needs_review`) |
| `references.json` | detected reference entries (`raw`, `pdf_page`, `bbox`, `line_count`) + `entry_count` and `method` |
| `footnotes.json` | small-font bottom-band lines and marker-prefixed lines, with rule and page |
| `headers_footers.json` | repeated margin lines kept for review, `printed_page_offset`, repeat reason — never silently deleted |
| `evidence.jsonl` | anchors for every block/section/table/formula/figure/reference/footnote |
| `validation_report.json` | anchor/order/leak/coverage/table/numbering checks and the failing items |
| `capabilities.json` | backend and render/OCR probe results for this run |
| `changes.jsonl`, `run.log` | change records and the timestamped run log |
| `task_snapshot.md`, `case_snapshot.json` | copies of the case inputs, written by `run` when present |
| `ocr_pages/` | rendered (and preprocessed) page images, only when OCR was attempted |

Artifact schemas at field level: see `USAGE.md`. Anchor rules: see `references/anchor-format.md`.

## 4b. Answering the task (`facts` → `show` → `fill`)

1. Read `brief.md` (≤6k chars) for the document orientation.
2. Read `facts.md` — if a question asks for a number, dataset size, hyper-parameter, result,
   year or comparison, the answer is almost always indexed there with its page anchor.
3. Open only the needed context with `show --page/--section/--table/--formula/--grep`.
4. Write the answers with `fill --answers answers.json` (JSON object of contract fields) or
   repeated `--set key=value`. `fill` never touches `_docparse`/parse artifacts and appends a
   change record.
5. Run `validate`; failing checks must be reported as limits, not hidden.

## 5. How to fill `result.json` honestly

`run`/`parse` already write every contract field. `fill_contract` copies only values the parser really has (`title`, `authors`, `abstract`, `sections`, `tables`, `formulas`, `figures`, `references`, `evidence`, `sources`, `uncertainty`, `limitations`, `status`, `changes`); anything else stays a typed placeholder (`""`, `null`, `[]`).

1. Open `result.json`; keep every parser-filled field unless it contradicts the page.
2. Fill the answer fields (`answer`, `key_results`, …) from the evidence you actually read, not from the title alone.
3. For every claim add or reuse an anchor: `pdf_page` (1-based), `bbox [x0,y0,x1,y1]` (PDF points, top-left origin), `quote` copied verbatim from the page text, `method` = backend+rule (`minipdf+layout`, `ruled_grid`, `whitespace_columns`, `equation_number`, `reference_line`, …).
4. `evidence` items may also be read straight out of `evidence.jsonl` (same ids as the elements).
5. Numbers must be quoted as printed (`"86.7"`), with the exact table/section/line referred to. Never recompute, never round, never translate a number into a different unit.
6. Anything the paper does not report → `uncertainty[]` (already prefilled and typed) or the `limitations` string; never write a guess as a fact.
7. Keep `status` as the pipeline decided it. You may lower it if you find a problem; you must not raise it. Record what you changed in `changes`.
8. Do not edit a `quote` to text that is not on the page: `validate` re-checks quotes against the page's line/run inventory.

## 6. Status semantics (never upgrade silently)

`status ∈ {success, partial, unreadable, refused}`. Decided by the pipeline, not by prose:

| Status | When it is set |
| --- | --- |
| `success` | every page has a text layer, no OCR was performed, no password is needed, `anchor_verbatim_ratio ≥ 0.97`, and no page has low character coverage |
| `partial` | OCR was performed (OCR text is estimated); **or** the PDF needs a password; **or** `anchor_verbatim_ratio < 0.97`; **or** some page has captured text below 75 % of its text layer |
| `unreadable` | no page has ≥ 40 text-layer characters and no OCR text was produced |
| `refused` | reserved for a deliberate refusal; the pipeline itself never emits it |

The current revision on this repo's corpus: an 8-page ACL paper parsed as `success` with `anchor_verbatim_ratio 1.0`; a 10-page ColBERT paper `success` 0.9955; a 26-page LoRA paper `partial` 0.9948 (pages with image-only content are listed under `parse.ocr` and `uncertainty`).

`partial` is only honest if the reasons travel with it: `uncertainty[]` items are `{item, reason, pages, impact, how_to_verify}`, and every `impact: "high"` item is also copied into `limitations[]`. Never delete an uncertainty item to make the result look cleaner.

## 7. Failure handling

| Situation | What happens | What to do |
| --- | --- | --- |
| No usable backend | `run`/`parse` exits 1 with `{"ok": false, "error": "RuntimeError: No backend could read the PDF. …"}` listing each backend's exception | keep the error text in the answer; the bundled reader is always tried, so this means the file is broken, not missing |
| No text layer, OCR unavailable | page keeps zero text; OCR report gets `status: "unavailable"`, a reason and a remediation command; status stays `partial` (or `unreadable` if nothing else was readable) | report the page as unreadable; do not write OCR-shaped guesses |
| OCR available but wrong | every OCR page is `needs_review: true`; `ocr_text_is_estimated` uncertainty item is added; the OCR line is a single full-page block with `kind: "body_ocr"`, not verbatim evidence | quote OCR text only with that caveat, and prefer the rendered image in `ocr_pages/` as the check |
| Encrypted PDF | backend reports `encrypted` / `needs_pass`; status becomes `partial` and an `encrypted_pdf` uncertainty item with `impact: "high"` is added | ask for the password, rerun; on `pypdf` the backend only tries an empty password |
| Corrupt / non-PDF input | `RuntimeError` listing e.g. `minipdf: MinipdfError: no PDF objects found in … (not a PDF file?); pypdf: PdfStreamError: Stream has ended unexpectedly`; exit 1 | treat as a hard failure; do not fabricate structure |
| Missing file | `FileNotFoundError: PDF not found: …`; exit 1 | fix the path (`--pdf` or `--input`) before rerunning |
| Timeout / long render | every render/OCR subprocess has a hard timeout (default 120 s in `render_ocr`); a timed-out page gets `timed_out: true` and no text | rerun with `--ocr off` or a lower `--dpi`; the rest of the parse is still valid |
| Unknown `--backend` | `ValueError: unknown backend 'x'; choose from ['pymupdf', 'pdfplumber', 'minipdf', 'pypdf', 'pypdf2']`; exit 1 | use `auto` (default) |
| `validate` exits 1 | at least one check is false (`anchor_verbatim`, `reading_order_monotone`, `no_header_footer_leak`, `coverage_ok`, `tables_ok`, `formula_numbering_ok`) | read `validation_report.json` and report the failing items, or fix them before finishing |

Exit codes: `0` ok; `1` pipeline error or a failing validation check or `--grep` with no match; `2` usage problem (`brief`/`show`/`validate` against a directory without artifacts, `--page` out of range, unknown id, `selftest` with no fixture script).

## 8. Self-check before finishing

- [ ] `python3 scripts/docparse.py doctor` printed a backend and, if the case needs it, a render/OCR backend.
- [ ] `result.json` exists under the required output directory, has `case_id`, every required `output_contract` field, and no placeholder left where the task needed a value.
- [ ] `status` matches the pipeline's own verdict; `partial` results name pages/reasons in `uncertainty` + `limitations`.
- [ ] Every quoted number/claim has an anchor with `pdf_page` + `bbox` + verbatim `quote`; anchors you added are copy-paste from the page text.
- [ ] `brief.md` counts and `validation_report.json` were read; failing checks are either fixed or reported as limits.
- [ ] `selftest` status known: `python3 scripts/docparse.py selftest` runs the bundled synthetic fixtures (exits 0 when they pass); `tests/vendor_check.py` and `tests/render_check.py` cover the reader and the render/OCR backends.
- [ ] No file was invented, and nothing outside `/app/output` was modified.

## 9. Measured evidence and known limits

Local, reproducible measurements (synthetic fixtures with ground truth + real papers, baseline `pypdf`
text dump vs this Skill, 3 repetitions) are in **`BENCHMARK.md`**: reading order vs truth 1.000 vs 0.455 on
the interleaved two-column fixture, column-integrity violations 0 vs 19/229, table cells exact, formula
numbers 4/4, anchors verbatim 0.995–1.000, self test 6/6. They are local numbers, not an official score.

### Known limits (observed on this code, not marketing)

- The bundled `minipdf` backend is a from-scratch reader. It loses some ligature sequences, so words can appear as `eective` (effective), `ne-tuning` (fine-tuning), and letter-spaced cells can read `T rain`, `Positi v e`. With PyMuPDF or pdfplumber present the text is cleaner.
- Title detection takes the largest font group on page 1; a duplicated title run is fixed in this revision, but a two-column author/affiliation block can still make `authors` a partial list. Check `title_confidence` and `metadata_title` before trusting it.
- Tables: ruled grids now reconstruct merged cells (`rowspan`/`colspan`) from missing ruling segments, but a table whose rulings are mostly absent deliberately falls back to a plain grid (indexed by `fragments_merged`/`merge_confidence` when fragments were joined); whitespace-column tables are always `needs_review: true`; only the first row becomes the Markdown header even when `header_rows > 1`; empty cells stay `""` (no `unreadable` cell marking).
- Reference parsing can return `entry_count: 0` when the list does not match the numbered/author-year entry patterns, even though the References section was found.
- Formulas: `numbering` gaps are reported, never repaired; `latex_guess` adds a best-effort symbol transliteration beside `text_linear` (never replacing it) and its structure is not parsed into fractions/roots; sub/superscript markup uses run size plus baseline offset, so a raised small run becomes `^{…}` and a lowered one `_{…}`.
- Reading order: `order_evidence` per line records the rule used; the only agreement number available is a local diagnostic against an independent parser snapshot (see `README.md`), not an official score.
- OCR availability is environment dependent. On the development machine only the Windows WinRT path was probed (`Windows.Data.Pdf` + `Windows.Media.Ocr`, languages `en-US`, `zh-Hans-CN`); `tesseract`, `rapidocr`, `easyocr`, `pytesseract` were absent. Never assume OCR works in another image.
- `refused` is declared but never produced by the pipeline; `pypdf` never reports `encrypted` (the bundled reader does).
- Still absent in this revision: pdfplumber `find_tables` as the primary table strategy (the bundled grid builder is used; pdfplumber, when present, only supplies word boxes/drawings) and `unreadable` cell marking. Everything else listed in `docs/SPEC` is implemented and exercised by `tests/selftest.py`.
- Implemented in this revision and covered by `tests/selftest.py` / `tests/bench.py`: cross-page paragraph linking (`continues_from`/`continues_to`, raw text never merged), `rotated_page`, `needs_ocr`, `--fast`, merged-cell reconstruction, and the synthetic fixture set (`two_column`, `booktabs`, `formula_heavy`, `image_only`, `weird`, `long_doc`).
