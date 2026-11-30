# PDF 文档解析 Skill（阅读01｜文献文档解析）

**Public repository:** https://github.com/Sumnesoon/bohrium-reading-01-pdf-parsing

参赛作品：Bohrium「阅读01｜文献文档解析」(`product-arena-08-3027d350`)。
本仓库即提交的 Skill 包本体：`SKILL.md` 在根目录，可直接作为 skill 安装
（平台安装到 `/skills/weekly-skill`，入口 `python3 scripts/docparse.py run --input /input --out /app/output`）。

```
SKILL.md                 技能入口（YAML frontmatter + 调用协议）
scripts/                 docparse CLI + 后端/版面/结构/表格模块 + render_ocr
vendor/minipdf.py        纯标准库 PDF 阅读器（无第三方依赖也能运行）
references/              锚点格式、方法与局限、评测说明
examples/ assets/        最小调用示例、结果骨架、流程模板
tests/                   合成夹具生成、自检、baseline 对照、阅读器/OCR 检查
USAGE.md README.md       完整用法与架构说明
REVIEWER_GUIDE.md        评审 5 分钟导览
```

---

# docparse — page-anchored PDF document parsing for agents

`docparse` turns one scientific PDF into a **verified, structured, page-anchored record**: text and
reading order, section hierarchy, tables with merged cells, formulas with sub/superscript markup and
LaTeX hints, figure captions, references, footnotes, headers/footers, cross-page paragraph links, an
evidence anchor per element, and a prefilled `result.json` with status, sources, uncertainty and change
records.

It ships with its own pure-stdlib PDF reader, so it runs with **no third-party dependency at all**.
Optional readers (PyMuPDF, pdfplumber, pypdf) and OCR engines (tesseract, rapidocr, easyocr, Windows
WinRT) are probed and used when present — never assumed.

Challenge: Bohrium 「阅读01｜文献文档解析」 (`product-arena-08-3027d350`). The platform installs this
Skill as `/skills/weekly-skill` and runs official DSH on three hidden fixed cases
(`/input/case.json` + `task.md` + a real PDF); results go to `/app/output`.

## 1. The problem it solves

A PDF is a drawing program's output, not a document. A naive extractor returns a wall of text in
painting order: columns interleave, headings merge into paragraphs, table cells run together, ligatures
vanish, and nothing traces back to a page. `docparse` rebuilds the *document* model — page, column,
line, row, block, section, table, formula, anchor — and **proves** as much of it as it can against the
page text, marking the rest for review. Mapped to the challenge's four goals:

| Goal | What docparse does | Where it lands |
| --- | --- | --- |
| **提得全** | block text, captions, footnotes, references, headers/footers, figure text kept in dedicated artifacts; per-page coverage vs `text_layer_chars` | `blocks.jsonl`, `footnotes.json`, `references.json`, `headers_footers.json`, `validation_report.json:coverage` |
| **排得对** | gutter-crossing columns, per-column line clustering, full-width bands, front-matter zone, cross-column visual rows, paragraph joining + hyphenation, cross-page continuation links | `pages.json:columns`, `blocks.jsonl:order_evidence`, `result.json:parse.cross_page_continuations` |
| **拆得清** | multilevel sections with evidence, ruled-grid (`rowspan`/`colspan`) and whitespace tables, formula markup, symbol preservation, `latex_guess` | `sections.json`, `tables.json`, `formulas.json` |
| **核得回** | one anchor per element (`pdf_page` + `bbox` + verbatim `quote` + `method` + `verified`), re-checked by the validator; failures become `needs_review` | `evidence.jsonl`, `validation_report.json`, `result.json` |

## 2. Architecture

```
/input/case.json + task.md + paper.pdf
   │  docparse.py run --input --out
   ▼
[1] backends: pymupdf → pdfplumber → minipdf (stdlib) → pypdf
    PageModel: runs, drawings, images, rotation, text_layer_chars, image_area_ratio, warnings
   ▼
[2] layout: detect_columns → build_lines (per column) → mark_figure_text → estimate_body_size
    → classify_margins → order_page → build_rows → build_blocks
   ▼
[3] structure + tables: captions → tables (cells must not be claimed by captions) → caption lines
    marked → title/authors/abstract/keywords → sections + evidence → references → footnotes →
    figures → formulas (on visual rows) + latex_guess → link_cross_page_continuations;
    ruled_grid (rowspan/colspan) | whitespace_columns → markdown/html/cells + merges
   ▼
[4] OCR (render_ocr.py), only pages with <40 layer chars and >20% image area, skipped by --fast:
    fitz|pypdfium2|pdftoppm|mutool|gs|pdf2image|winrt → preprocess (gray→autocontrast→upscale→
    denoise→deskew→binarize→crop) → tesseract|rapidocr|easyocr|pytesseract|winrt
   ▼
[5] evidence + validation: anchors → verbatim quote check → order monotonicity → header/footer leak
    → coverage → table sanity → formula numbering → decide_status → uncertainty
   ▼
result.json, document.md, brief.md, pages.json, blocks.jsonl, sections.json, tables.json,
formulas.json, figures.json, references.json, footnotes.json, headers_footers.json, evidence.jsonl,
validation_report.json, capabilities.json, changes.jsonl, run.log (+ ocr_pages/)
```

Agent loop: `run` → `brief` → `show` → fill `result.json` → `validate`. `--fast` skips the render/OCR
stage (nothing else is gated on it in this revision).

## 3. File layout

```
submission/                 ← Skill root, installed as /skills/weekly-skill
├── SKILL.md  README.md  USAGE.md
├── references/    anchor-format.md  method-and-limits.md  evaluation.md
├── examples/      minimal_example.md  result_skeleton.json
├── assets/        pipeline.template.md
├── scripts/       docparse.py  docparse_backends.py  docparse_layout.py  docparse_structure.py
│                  docparse_tables.py  render_ocr.py  winrt_pdf.ps1
├── vendor/        minipdf.py   (pure-stdlib PDF reader)
└── tests/         make_fixtures.py  selftest.py  bench.py  vendor_check.py  render_check.py
tools/order_check.py          development-only order diagnostic (repo root, not shipped)
```

Fixtures built by `tests/make_fixtures.py` (each `<name>.pdf` + `<name>.truth.json`):

| Fixture | Builds | Ground truth |
| --- | --- | --- |
| `two_column` | 2 pages: title/authors/abstract, two columns, full-width ruled 3×3 table, `E = mc² (1)`, figure caption, header/footer chrome | columns, section titles, table matrix, formula number, margin strings |
| `booktabs` | 1 page, horizontal rules only, right-justified numerics | table matrix, caption prefix |
| `formula_heavy` | 1 page, 4 numbered equations with α β ∑ ∫ ≤ ≈ − and sub/superscripts | equation numbers, required symbol subset |
| `image_only` | 1 page, no text operators (vector fill + grayscale image) | `text_layer_chars: 0`, image bbox |
| `weird` | 2 pages: 90°-rotated run, off-media-box text, empty content stream | must not crash |
| `long_doc` | 12 two-column pages | page count, columns, body size |

## 4. Install

Required: **nothing beyond CPython 3.9+ and the standard library** (`vendor/minipdf.py` imports only
stdlib, no network). `python3 scripts/docparse.py doctor` prints what the machine can do. Optional
accelerators, all probed at runtime:

```bash
pip install pymupdf            # best text/drawing/image fidelity
pip install pdfplumber         # alternative word/line/rect model
pip install pypdf              # text-only fallback with approximate boxes
pip install pypdfium2 pillow   # rendering; Pillow also enables OCR preprocessing
# render CLIs: poppler-utils | mupdf-tools | ghostscript
# OCR: tesseract-ocr (+ tesseract-ocr-chi-sim) | rapidocr-onnxruntime | easyocr
```

Windows needs no wheels and no poppler: `scripts/winrt_pdf.ps1` uses PowerShell 5.1 with
`Windows.Data.Pdf` / `Windows.Media.Ocr`. Paths use `pathlib`; every render/OCR subprocess has a hard
timeout; `render_ocr.py` returns error objects instead of raising.

## 5. Quick start

```bash
export PYTHONUTF8=1 && cd submission

# evaluation layout
python3 scripts/docparse.py run --input /input --out /app/output
python3 scripts/docparse.py brief --out /app/output --max-chars 6000
python3 scripts/docparse.py show  --out /app/output --page 1
python3 scripts/docparse.py validate --out /app/output

# one PDF, optional fast text-layer pass, table dump
python3 scripts/docparse.py parse --pdf "/path/paper.pdf" --out /tmp/out
python3 scripts/docparse.py parse --pdf "/path/paper.pdf" --out /tmp/out_fast --fast
python3 scripts/docparse.py tables --out /tmp/out --markdown

# capabilities, self test, benchmark
python3 scripts/docparse.py doctor
python3 scripts/docparse.py selftest
python3 tests/bench.py
```

Flags, schemas, failure handling: [`USAGE.md`](USAGE.md).

## 6. Measured results (local or platform-reported; nothing invented)

The official challenge score does not exist here: the platform grades three hidden cases against a
no-Skill baseline, and that grading was still in draft when this was written.

**Self test** — `python3 scripts/docparse.py selftest` → `[selftest] 6/6 fixtures passed`, exit 0;
60 assertions, 0 failures. Per fixture: `two_column` success (16 checks), `booktabs` success (9),
`formula_heavy` success (9, symbols preserved), `image_only` **unreadable** (10, no text layer),
`weird` success (8), `long_doc` partial (8, page-1 coverage REVIEW).

**Reading-order agreement — local check against an independent parser snapshot**
(`tools/order_check.py`, 8-word shingles, monotone fraction):

```
{"bert-acl": 0.995}  {"lora-2106.09685": 0.997}  {"colbert": 0.999}
{"rag": 0.994}       {"recycled-attention-2411.05787": 0.995}
```

Mean monotone **0.994–0.999** over five papers (5–26 pages), per-page minima 0.962–0.995. Pages with
fewer than 5 matched shingles report `null` and are excluded, so this is agreement with one snapshot
on comparable pages — not ground truth.

**End-to-end parses** (real CLI runs):

| Run | Input | status | pages | blocks | sections | tables | formulas | refs | anchors verified |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `parse` | `bert-acl.pdf` | `success` | 8 | 105 | 18 | 3 | 1 | 35 | 169/169 = 1.0 |
| `run` | `colbert.pdf` (judge-eval case) | `success` | 10 | 115 | 26 | 3 | 3 | 42 | 221/222 = 0.9955 |
| `parse` | `lora-2106.09685.pdf` | `partial` | 26 | 584 | 39 | 13 | 17 | 62 | 768/771 = 0.9961 |

`lora` is `partial` because of low character coverage on image/vector-only pages (reported in
`validation_report.json:low_coverage_pages`). The ACL parse also produced one cross-page link
(`p001_b007 → p002_b000`, raw text never merged).

**Baseline benchmark** — `python3 tests/bench.py`, baseline = plain `pypdf` per-page `extract_text()`,
Skill = the real CLI, median of 3. Complete `tmp/bench/bench.md` run (21:15, all 11 documents):

| document | kind | pages | skill s | baseline s | anchors verbatim | structure (sections/tables/formulas/figures/refs) |
| --- | --- | --- | --- | --- | --- | --- |
| `two_column` | synthetic | 2 | 4.764 | 0.013 | 1.000 | 3/1/1/1/0 |
| `booktabs` | synthetic | 1 | 5.106 | 0.003 | 1.000 | 1/1/0/0/0 |
| `formula_heavy` | synthetic | 1 | 5.523 | 0.003 | 1.000 | 1/1/4/0/0 |
| `image_only` | synthetic | 1 | 5.742 | 0.002 | n/a | 0/0/0/0/0 |
| `weird` | synthetic | 2 | 2.239 | 0.003 | 1.000 | 1/0/0/0/0 |
| `long_doc` | synthetic | 12 | 2.373 | 0.060 | 1.000 | 1/0/0/1/0 |
| `bert-acl` | real | 8 | 7.024 | 0.161 | 1.000 | 18/3/1/2/35 |
| `lora-2106.09685` | real | 26 | 11.308 | 4.508 | 0.995 | 41/14/17/7/62 |
| `colbert` | real | 10 | 7.781 | 0.486 | 0.996 | 26/3/3/6/42 |
| `rag` | real | 19 | 6.594 | 0.389 | 1.000 | 36/6/1/5/21 |
| `recycled-attention-2411.05787` | real | 16 | 7.451 | 0.733 | 0.996 | 31/9/1/3/85 |

Honest readings from the same run: table cell accuracy 1.000 (exact) on the fixtures with a known
matrix and formula recall 1.000 on `formula_heavy`; header/footer leakage 0 for the Skill everywhere
(baseline 3 on `two_column`); straddling blocks/lines on gutter pages 0/0 (`two_column`, `long_doc`)
and 3/95 (`bert-acl`) for the Skill vs 19/230/95 for the baseline. Truth-anchored reading order:
1.000 (`two_column`), 1.000 (`booktabs`), 0.875 (`long_doc`) but only **0.429** on `formula_heavy`,
where the baseline's flat order matches the fixture better — a real weakness on equation-dense
single-column pages. Baseline structure metrics are 0 **by construction**, and wall times include CLI
start-up, so ratios are not speed claims. Details in `tmp/bench/bench.json`.

**Reader baseline** — `tests/vendor_check.py`: bundled `minipdf` vs `pypdf` 6.16.2, mean character
similarity over text-layer PDFs **0.9524** (min 0.9246, threshold 0.90, `status: pass`); the encrypted
fixture (AES-256 R6/V5) reports `needs_pass=True` with zero runs.

**Render/OCR** — `tests/render_check.py`: **61/61 checks pass**, verdict `success`, with live WinRT
rasterisation/OCR (`ocr:winrt@200dpi`) and structured errors
(`page 99 out of range: scan-only.pdf has 1 page(s) (counted via winrt)`).

**Platform bundle validation** (upload attempt `129590`; platform-computed bundle dimensions, **not** a
grade — the attempt was `draft`, queued for the LLM judge):

- `bundleStatus: ready`, `completeness: 1.0`, `valid: true`, no violations;
- scorecard `packaging 1.0`, `executability 1.0`, `trace_quality 1.0`, `result_fidelity 0.9067`
  (`output_coverage 0.0` sits in the same scorecard);
- trace admitted: 389 typed steps, 5 step types, 296 timestamps, 186/187 tool calls paired, trace
  score 0.9; warning `total cost_usd=0.0000 below 0.01 floor — likely synthetic trace`;
- platform characterization of our five local runs: anchor ratios bert-acl 1.0, lora 0.9948,
  colbert 0.9955, rag 1.0, recycled-attention 0.9957 (reference 1.0, tolerance 0.03); statuses
  success/partial/success/success/success.

**Not measured here:** the official score, the case-level baseline comparison, the judge's verdict.

## 7. Honest limitations

Full parameters in [`references/method-and-limits.md`](references/method-and-limits.md).

- **Text fidelity** depends on the backend. The bundled reader drops some ligatures (`eective`,
  `ne-tuning`) and letter-spaces cells (`T rain`, `Positi v e`); those artefacts also reach
  `latex_guess`. Install PyMuPDF/pdfplumber for clean text.
- **Title** = largest font group on page 1 (an earlier duplicated-title case is fixed); a two-column
  author block can still shorten `authors`. Check `title_confidence`/`metadata_title`.
- **Tables**: ruled grids reconstruct `rowspan`/`colspan` but fall back to a plain grid when >50 % of
  one axis's boundaries are missing (booktabs); whitespace tables are always `needs_review`; only row 0
  becomes the Markdown header even when `header_rows > 1`; empty cells stay `""` (no `unreadable`
  marking). Caption continuation can absorb the paragraph after a caption.
- **References** are pattern-based and can return `entry_count: 0` for unmatched lists.
- **Formulas**: numbering gaps are reported, never repaired; `latex_guess` only transliterates symbols
  (no fractions/roots, `confidence ≤ 0.7`); a body line ending in `(1)` can be a false positive.
- **Cross-page links** are recommendations; raw text is never merged, and the rule only links the last
  block of a page to the first of the next when the sentence is unfinished and the next starts
  lowercase.
- **OCR is environment dependent.** Locally only WinRT was available (`en-US`, `zh-Hans-CN`);
  tesseract/rapidocr/easyocr/pytesseract were absent. Probe with `doctor` before trusting OCR.
- **Reading order** is checked for internal monotonicity and measured against one parser snapshot, not
  human ground truth.
- **`needs_ocr`/`rotated_page`** are computed in layout but not serialised into `pages.json` yet.
- **Status honesty**: `partial` always carries pages/reasons; `refused` is declared but never emitted;
  the `pypdf` backend never reports `encrypted` (the bundled reader does).
- **Still absent**: pdfplumber `find_tables` as a primary strategy, `{"unreadable": true}` cell
  marking, any aggregated score inside the Skill; `--work` is accepted but unused.
