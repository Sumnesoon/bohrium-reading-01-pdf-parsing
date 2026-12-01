# Measured evidence (BENCHMARK)

All numbers below were produced by running the code in this Skill on this machine. They are
**local measurements on local documents**, not the platform's official cases and not an official
score. Every command is reproducible; raw data lives in `tests/` and the run artifacts.

## 1. Self test — synthetic fixtures with known ground truth

`python3 scripts/docparse.py selftest` → **6/6 fixtures, 60 assertions, exit 0**

| fixture | pages | what it exercises | result |
| --- | --- | --- | --- |
| `two_column` | 2 | centred title, author row, full-width abstract, two columns, running header/footer, ruled 3×3 table, display equation, figure caption | title exact, sections in order, table cells exact, formula `E = mc ^{2} (1)`, 0 header/footer leak, anchors 1.000 |
| `booktabs` | 1 | table with horizontal rules only, right-aligned numerics | 3×4 cells exact via whitespace-column strategy |
| `formula_heavy` | 1 | 4 numbered display equations with `α β ∑ ∫ ≤ ≈ −` | 4/4 equation numbers, symbol set preserved |
| `image_only` | 1 | no text operators (scanned-like page) | status `unreadable`, 0 invented text, OCR attempt recorded |
| `weird` | 2 | rotated text, empty page, off-page run | no crash, page count 2, out-of-page run dropped with warning |
| `long_doc` | 12 | generated two-column long document | 12 pages parsed, page-1 block coverage ≥ 50 % of its text layer |

## 2. Baseline vs Skill (3 repetitions per document)

Baseline = what a plain agent does without the Skill: `pypdf` `page.extract_text()` per page,
naive concatenation, no structure, no anchors. Skill = this CLI.

| document | kind | pages | Skill median s | baseline median s | order vs truth Skill | order vs truth baseline | column-integrity violations Skill / baseline | anchors verbatim |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `two_column` | synthetic | 2 | 2.22 | 0.009 | **1.000** | **0.455** | **0 / 19** | 1.000 |
| `booktabs` | synthetic | 1 | 2.99 | 0.003 | 1.000 | 1.000 | 0 / 0 | 1.000 |
| `formula_heavy` | synthetic | 1 | 3.07 | 0.002 | 1.000 | 1.000 | 0 / 0 | 1.000 |
| `image_only` | synthetic | 1 | 5.99 | 0.002 | n/a | n/a | 0 / 0 | n/a |
| `weird` | synthetic | 2 | 1.82 | 0.002 | n/a | n/a | 0 / 0 | 1.000 |
| `long_doc` | synthetic | 12 | 3.06 | 0.050 | 1.000 | 1.000 | **0 / 229** | 1.000 |
| `bert-acl` | real | 8 | 2.53 | 0.128 | n/a | n/a | 3 / 95 | 1.000 |
| `lora-2106.09685` | real | 26 | 5.83 | 3.731 | n/a | n/a | 31 / 177 | 0.995 |
| `colbert` | real | 10 | 3.78 | 0.374 | n/a | n/a | 0 / 206 | 0.996 |
| `rag` | real | 19 | 4.55 | 0.290 | n/a | n/a | 0 / 0 | 1.000 |
| `recycled-attention` | real | 16 | 3.62 | 0.567 | n/a | n/a | 8 / 203 | 0.996 |

Definitions (implemented in `tests/bench.py`):

* **order vs truth** — synthetic fixtures only: the expected ordered snippets are listed in
  `<fixture>.truth.json:expected_order`; the metric is the fraction found in the produced text in
  the same relative order (greedy subsequence match, normalised). `two_column.pdf` is painted
  row-by-row (interleaved content stream), so a layout-unaware extractor interleaves the columns:
  Skill 1.000 vs baseline 0.455.
* **column-integrity** — body blocks/lines that mix two columns on one visual line, measured
  against the gutter detected in the produced page model. The Skill is ~0 by construction once
  columns are recovered; the baseline's count is the observable defect (e.g. 229 on `long_doc`).
* **host order** — 8-word shingle monotonicity against an independent parser snapshot for the real
  papers: Skill 0.995–1.000, baseline 0.994–1.000. Stated plainly: those PDFs are painted in
  reading order, so **this metric does not separate the two**; it is kept for honesty.
* **anchors verbatim** — `validation.anchor_verbatim_ratio` (verified anchors / emitted anchors):
  every emitted quote is re-checked against the page's line inventory.
* **header/footer leakage** — margin strings found inline in body flow: Skill 0 everywhere,
  baseline 3 on `two_column` (it has no body/header distinction at all).

Structure counts (Skill, per document): 1–41 sections, 0–14 tables, 0–17 formulas, 0–7 figures,
0–85 references; the baseline scores 0 on all structure metrics **by construction** (flat text).

Timing: the Skill is slower than raw text extraction (interpreter start-up + layout, table,
formula and evidence passes). No efficiency claim is made — the trade is structure and
verification for seconds.

## 3. Bundled reader (`vendor/minipdf.py`) vs `pypdf`

`python3 tests/vendor_check.py` → mean per-page text similarity **0.9524** on five real papers
(per-file ≥ 0.9246); page counts equal; encrypted / truncated / broken-xref inputs do not crash;
scan-only PDF yields ~0 text runs and is reported, not invented.

## 4. Render + OCR (`scripts/render_ocr.py`)

`python3 tests/render_check.py` → **61/61 checks pass** on the machine used for development
(Windows WinRT render + OCR: 1 653×2 338 px pages at 200 dpi, ink ratio 0.12, 3 982 OCR characters,
deskew verified on artificially rotated pages, structured errors for missing files / bad pages /
bogus backends). On Linux the module probes `pymupdf → pypdfium2 → pdftoppm → mutool → gs` and
`tesseract → rapidocr → easyocr → pytesseract`; nothing is assumed, and an unavailable engine
produces `ocr_unavailable` with a reason instead of text.

## 5. What is NOT measured here

* The platform's three fixed cases are hidden, so no claim is made about them.
* No competitor comparison is made; the baseline here is a deliberately naive text dump.
* OCR on the evaluation image is unmeasured (only the Windows path was exercised locally).
