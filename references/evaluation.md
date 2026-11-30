# Evaluation — how to check this Skill and reproduce the local measurements

This document says exactly what was measured, on which machine, with which harness, and which numbers
only the platform can produce. It contains no official score and no invented figure.

Environment used for every local number below: Python 3.13.14 on win32, backends `minipdf 1.0`
(bundled) and `pypdf 6.16.2` available, PyMuPDF and pdfplumber absent, Pillow 12.3.0 present, render
and OCR chosen backend = Windows WinRT (`Windows.Data.Pdf` / `Windows.Media.Ocr`, languages `en-US`,
`zh-Hans-CN`), tesseract/rapidocr/easyocr/pytesseract absent.

---

## 1. Test scripts and synthetic fixtures

| Path | What it does |
| --- | --- |
| `tests/make_fixtures.py` | dependency-free PDF **writer** (catalog/pages/page/font/content streams, classic xref, base-14 Helvetica + Times-Roman, WinAnsiEncoding, `BT/Tf/Td/Tj/TJ/ET`, `m/l/S/re/f`, `q/Q`, `cm`, optional FlateDecode) plus six deterministic fixture generators writing `<out>/<name>.pdf` + `<name>.truth.json` (fixed seeds, default `tmp/fixtures`) |
| `tests/selftest.py` | generates fixtures when missing, runs the **real CLI** (`scripts/docparse.py parse`) per fixture via `subprocess`, asserts the documented contract against `*.truth.json`, prints a JSON summary |
| `tests/bench.py` | 3-repetition baseline-vs-Skill benchmark over the fixtures plus five real papers with host-parser snapshots; writes `bench.json` + `bench.md` |
| `tests/vendor_check.py` | bundled `minipdf` vs `pypdf` on a fixed corpus (page counts, character similarity, run/drawing counts, wall time, hard failures) |
| `tests/render_check.py` | `render_ocr` capability + behaviour check, including the structured-error paths |

The six fixtures (built by `make_fixtures.py`):

| Fixture | Content | Ground truth in `<name>.truth.json` |
| --- | --- | --- |
| `two_column` | 2 pages: title/authors/abstract, 2 columns, full-width ruled 3×3 table + caption, `E = mc² (1)`, figure caption, chrome | columns, section titles, table matrix, formula numbers, margin strings |
| `booktabs` | 1 page: horizontal rules only, right-justified numerics | table matrix, caption prefix |
| `formula_heavy` | 1 page: 4 numbered equations with α β ∑ ∫ ≤ ≈ − and sub/superscripts | equation numbers, required symbol subset |
| `image_only` | 1 page, no text operators: vector fill + grayscale XObject | `text_layer_chars: 0`, raster flag, image bbox |
| `weird` | 2 pages: 90°-rotated run, off-media-box text, empty content stream | rotated text, outside text, empty page index |
| `long_doc` | 12 two-column pages | page count, columns, body size |

**Run it:**

```console
$ export PYTHONUTF8=1
$ python submission/scripts/docparse.py selftest; echo "exit=$?"
… JSON summary per fixture on stdout …
[selftest] 6/6 fixtures passed
exit=0
```

Observed result: **6/6 fixtures passed, 60 assertions, 0 failures.**

| Fixture | checks | status asserted | status observed |
| --- | --- | --- | --- |
| `two_column` | 16 | allowed | `success` |
| `booktabs` | 9 | allowed | `success` |
| `formula_heavy` | 9 | allowed | `success` (symbols preserved; markup sample `α + β ≤ ∑ _{i=1} ^{n} x _{i} (1) …`) |
| `image_only` | 10 | allowed | `unreadable` (no text layer, correctly not invented) |
| `weird` | 8 | allowed | `success` (rotated/off-page/empty page handled) |
| `long_doc` | 8 | allowed | `partial` (coverage REVIEW on page 1: `layer_chars 1838`, `captured_chars 44`) |

The `long_doc` case is a useful honest finding: its anchors are 31/31 verbatim and every other check
passes, but `coverage_ok` is false on page 1, so the pipeline reports `partial`. The coverage rule
compares captured characters with `text_layer_chars`; on this generated fixture the text layer count
is much larger than what is emitted, and the pipeline prefers to under-claim.

## 2. Reading-order agreement — `tools/order_check.py`

A **development diagnostic, not part of the Skill** (docstring says so). It measures how well
`docparse`'s per-page block order matches an independent parser's block order.

Method: join the snapshot's per-page `{page, text}` rows → build 8-word shingles from the docparse page
text (`[A-Za-z0-9\u4e00-\u9fff]+`, stride 2) → locate each shingle in the whitespace-normalised
snapshot text → if fewer than 5 were found report `monotone_ratio: null` → otherwise report the
fraction of consecutive found positions that are non-decreasing.

```console
$ python tools/order_check.py
{"bert-acl": 0.995}
{"lora-2106.09685": 0.997}
{"colbert": 0.999}
{"rag": 0.994}
{"recycled-attention-2411.05787": 0.995}
```

| Document | pages | mean monotone | min per-page |
| --- | --- | --- | --- |
| `bert-acl.pdf` | 8 | 0.995 | 0.976 |
| `lora-2106.09685.pdf` | 26 | 0.997 | 0.962 |
| `colbert.pdf` | 10 | 0.999 | 0.995 |
| `rag.pdf` | 19 | 0.994 | 0.981 |
| `recycled-attention-2411.05787.pdf` | 16 | 0.995 | 0.972 |

**How to read it.** It is agreement with *one independent parser snapshot*, not ground truth: shared
errors keep the ratio high. Pages with fewer than five matched shingles are excluded (7 of 79
per-page rows in the run above were `null`), so image-only and reference pages do not drag the mean
down; the mean is over comparable pages only. A ratio below 1.0 can come from either parser. It says
nothing about tables, formulas, sections or text fidelity — those have their own checks.

## 3. Reader baseline — `tests/vendor_check.py` (bundled reader vs pypdf)

Question: *is the zero-dependency bundled reader good enough to be the default when PyMuPDF and
pdfplumber are missing?* Compared against `pypdf` 6.16.2: page-count equality, character-level
similarity per page (`difflib` over whitespace-normalised text, scored against the better of pypdf's
plain and layout modes), run/drawing/image counts, wall time. Hard failures: page-count mismatch,
minipdf exception, mean similarity below 0.90 on a text-layer PDF, or a scan-only file that yields
text runs.

```console
$ python tests/vendor_check.py --json ../tmp/vendor_check.json
minipdf vendor check   |   pypdf 6.16.2
bert-acl             pass pages=8    runs=5836   draw=19    img=3    sim_plain=0.7237 sim_layout=0.8024 sim_best=0.9246 t=0.1035s
lora                 pass pages=26   runs=18455  draw=65261 img=27   sim_plain=0.967  sim_layout=0.9749 sim_best=0.9752 t=2.2041s
colbert              pass pages=10   runs=14689  draw=1252  img=17   sim_plain=0.9493 sim_layout=0.5382 sim_best=0.9493 t=0.2554s
rag                  pass pages=19   runs=13768  draw=387   img=2    sim_plain=0.9742 sim_layout=0.9697 sim_best=0.9797 t=0.2031s
recycled-attention   pass pages=16   runs=13198  draw=2705  img=2    sim_plain=0.7106 sim_layout=0.8601 sim_best=0.9333 t=0.36s
encrypted  pass pages=1 runs=0 img=0  needs_pass=True warnings=['encrypted with AES-256 (R6/V5); a password is required', …]
scan-only  pass pages=1 runs=0 img=1  sim_plain=1.0 sim_layout=1.0 sim_best=1.0
mean similarity over text-layer PDFs: 0.9524
status: pass
```

- Mean character similarity **0.9524**, minimum 0.9246 — above the 0.90 threshold, `status: pass`,
  exit 0; page counts matched pypdf everywhere; no exceptions.
- Weakest files are the ligature/two-column heavy ones (`bert-acl` 0.9246, `recycled-attention`
  0.9333), consistent with the ligature losses documented in `README.md` §7.
- The `encrypted` fixture is a real AES-256 (R6/V5) file: `needs_pass=True`, zero runs, no invented
  text — which `docparse` turns into `status: partial` plus an `encrypted_pdf` uncertainty item.
- The `scan-only` fixture yields one image and no text — the input the OCR path exists for.

## 4. Render/OCR capability and negative paths — `tests/render_check.py`

Exercises, on this machine: real rasterisation, preprocessing (`steps`, deskew angle, binarisation
mode), a real OCR call, and every structured-error path (missing PDF, missing image, zero pages,
out-of-range page, bogus render backend, bogus OCR backend, `ocr_pdf` over a text page). It is
capability-gated: unavailable steps become `skipped_with_reason` and it still exits 0, because the
negative-path assertions remain meaningful.

```console
$ PYTHONUTF8=1 python tests/render_check.py
… 61 check entries …
{"…": …, "verdict": "success"}          # exit 0
```

Observed: **61/61 checks pass**, with live WinRT evidence (`"detail": "ocr:winrt@200dpi"`) and the
page-range error `page 99 out of range: scan-only.pdf has 1 page(s) (counted via winrt)`. On a
container with no render backend it degrades to skips instead of failing.

## 5. Baseline vs Skill — `tests/bench.py`

Baseline = what a plain agent does without the Skill: per page
`pypdf.PdfReader(...).pages[i].extract_text()` concatenated with newlines (falls back to the bundled
`minipdf.extract_text()` if pypdf is missing, and the report says which was used). Skill = the real
CLI `python submission/scripts/docparse.py parse --pdf … --out …`. Three repetitions per document.

Metrics (defined in the generated `bench.md`): wall time (median of 3; the Skill number includes CLI
start-up), reading-order agreement (same shingle logic as `order_check.py`; baseline scored on its raw
per-page text, Skill on `blocks.jsonl`), table cell accuracy on fixtures with a known matrix,
formula-number recall on `formula_heavy`, anchor verbatim ratio from the Skill's own validation
report, header/footer leakage, and structure counts. The baseline scores 0 on every structure metric
**by construction** (it emits a flat string) — the benchmark states this explicitly rather than
fabricating a baseline number.

The complete `tmp/bench/bench.md` run (21:15, all 11 documents):

| document | kind | pages | skill median s | baseline median s | anchors verbatim | sections/tables/formulas/figures/refs |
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

Secondary metrics from the same run:

- table cell accuracy 1.000 (exact) on `two_column` and `booktabs`; formula-number recall 1.000 on
  `formula_heavy`; header/footer leakage 0 for the Skill everywhere (baseline 3 on `two_column`);
- straddling blocks/lines across gutters, Skill vs baseline: `two_column` 0/19, `long_doc` 0/230,
  `bert-acl` 3/95, `lora` 31/177, `colbert` 0/206, `recycled-attention` 8/203;
- truth-anchored reading order (synthetic only), Skill vs baseline: `two_column` 1.000/0.455,
  `booktabs` 1.000/1.000, `long_doc` 0.875/1.000, **`formula_heavy` 0.429/1.000** — an honest
  weakness: on a single-column equation-dense page the flat baseline text order matches the fixture's
  expected unit order better than the row/band model;
- host-snapshot reading order on real papers, Skill vs baseline: bert-acl 0.996/0.996,
  lora 0.997/0.999, colbert 1.000/1.000, rag 0.995/0.994, recycled-attention 0.995/0.997 (i.e. on
  this metric the flat baseline is already competitive — the Skill's advantage is structure, anchors
  and column integrity, not this number).

Caveats: the baseline scores 0 on every structure metric **by construction** (it emits a flat string),
and the wall times include per-document CLI start-up, so the ratios are not speed claims. Re-run
`python tests/bench.py` and read `tmp/bench/bench.json` for every repetition, argv, exit code and
per-page score.

## 6. Artifact-level checks inside the pipeline (per run, deterministic)

Every `run`/`parse` records these in `validation_report.json`; `validate --out <dir>` prints them and
exits 1 if any is false:

| Check | Rule |
| --- | --- |
| `anchor_verbatim` | every anchor quote matches the page's line/run inventory after normalisation |
| `reading_order_monotone` | no block starts more than 6 pt above the previous block in the same column |
| `no_header_footer_leak` | no repeated margin text appears inside a body block |
| `coverage_ok` | no page captures less than 75 % of its text-layer characters |
| `tables_ok` | no degenerate grid, no >45 % empty cells, no heuristic method needing review |
| `formula_numbering_ok` | formula numbers are consecutive, with no gaps |

Observed across the runs cited here: anchor ratios 0.9948–1.0 (platform-reported on the same five
cases) and 1.0 / 0.9955 / 0.9961 on the three local runs in §1 and README;
`reading_order_monotone` and `no_header_footer_leak` PASS
everywhere; `tables_ok` REVIEW everywhere the whitespace strategy fired; `coverage_ok` REVIEW on
image/vector-only pages (e.g. `lora` pages 21/23/26, the `long_doc` fixture page 1).

## 7. Platform bundle validation (attempt `129590`)

Recorded in `tmp/upload2.json` / `tmp/upload-response.json`. These are **platform-computed bundle
dimensions, not the challenge grade**: the attempt is still `draft`, `scoreIsFinal: false`,
`displayScore: null`, queued for the LLM judge.

- `bundleStatus: "ready"`, validation `completeness: 1.0`, `valid: true`, no violations, no errors
  (the earlier upload had one manifest schema error — `handoff.blocked_by: expected string, got list`).
- scorecard: `packaging 1.0`, `executability 1.0`, `trace_quality 1.0`, `result_fidelity 0.9067`,
  and `output_coverage 0.0` in the same object.
- trace admitted: `step_count 389`, `typed_step_count 389`, 5 distinct step types, 296 distinct
  timestamps, `186/187` tool calls paired, narrative 5746 chars, trace score `0.9`. Warning:
  `total cost_usd=0.0000 below 0.01 floor — likely synthetic trace`.
- platform characterization of the five local runs: anchor verbatim ratios bert-acl `1.0`,
  lora `0.9948`, colbert `0.9955`, rag `1.0`, recycled-attention `0.9957` (reference 1.0,
  tolerance 0.03; scores 1.0/0.8267/0.85/1.0/0.8567), page counts 8/26/10/19/16, statuses
  `success/partial/success/success/success`.

Treat `0.9067` as a packaging/fidelity signal for the uploaded bundle only. It is not a quality
score for the three hidden cases, and the trace warning means cost metadata is not informative.

## 8. What is local-only vs what the platform measures

**Local / platform-bundle (everything in this document):** reading-order agreement against one
independent parser snapshot; bundled reader vs pypdf similarity; fixture self-test results; benchmark
tables; per-run counts, anchor ratios, coverage and validation checks; capability probing (machine
dependent, says nothing about the evaluation image); the bundle-validation dimensions above.

**Platform-only (never claim these here):** the three hidden fixed cases and their PDFs/task texts; the
official score, per-dimension marks and whiteboard comparison; the no-Skill vs Skill-Agent gain figure;
the judge's verdict and the runtime/request accounting of the official run.

The honest local claim: *on five real papers reading order agreed with one independent parser snapshot
at 0.994–0.999 mean monotone ratio on comparable pages; the zero-dependency reader reached 0.9524 mean
character similarity against pypdf (threshold 0.90); six synthetic fixtures pass 60 contract
assertions, including `image_only` → `unreadable`; on the same corpus the Skill's column integrity is
0–31 straddling blocks vs the baseline's 19–230, and its truth-anchored order is 0.875–1.000 except
`formula_heavy` (0.429 vs 1.000); every parse reports its own anchor/coverage/table checks and its
status without upgrading.* Nothing about the official benchmark follows from that.

## 9. Reproducing the local numbers, step by step

```bash
export PYTHONUTF8=1
cd submission

python3 scripts/docparse.py doctor                        # 1. capability baseline
python3 scripts/docparse.py selftest                      # 2. fixtures + contract assertions
python3 scripts/docparse.py parse --pdf <paper.pdf> --out ../tmp/run1     # 3. parse
python3 scripts/docparse.py brief --out ../tmp/run1 --max-chars 6000      # 4. digest
python3 scripts/docparse.py validate --out ../tmp/run1                    # 5. checks (exit 1 = REVIEW)
python3 scripts/docparse.py run --input <case-dir> --out ../tmp/run2      # 6. contract run

python3 tests/vendor_check.py --json ../tmp/vendor_check.json             # 7. reader baseline
python3 tests/render_check.py                                             # 8. render/OCR paths
python3 tests/bench.py                                                    # 9. baseline vs Skill
python tools/order_check.py                                               # 10. order diagnostic (repo root)
```

Determinism: repeating steps 3 or 6 produces byte-identical artifacts except `generated_at` and
`wall_time_s` in `result.json` (and `changes.jsonl` timestamps), so two runs diff cleanly and a diff
is a useful regression signal.
