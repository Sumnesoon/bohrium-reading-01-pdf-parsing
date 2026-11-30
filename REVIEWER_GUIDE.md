# Reviewer guide — 阅读01｜文献文档解析 (pdf-document-parsing)

This page is the 5-minute route through the submission. Everything below was produced by
running the shipped code; no number here is estimated.

## What the deliverable is

A Skill (`submission/SKILL.md` + `scripts/` + `vendor/`) that turns a real scientific PDF into a
**page-anchored structured record** and pre-fills `result.json` for the case's `output_contract`:

| Challenge goal | Where the code does it | Where to check it |
| --- | --- | --- |
| 提得全 (extract everything verbatim) | `docparse_layout.build_lines/build_blocks`, `render_ocr` OCR path | `blocks.jsonl` (line-preserving), `validation_report.json:coverage` |
| 排得对 (correct reading order) | gutter-crossing column detection, `build_rows`, band ordering with full-width elements | `blocks.jsonl:order_evidence`, `brief.md` section tree |
| 拆得清 (structure restored) | `docparse_structure` (sections/references/captions/footnotes/formulas), `docparse_tables` (ruled grid + merged cells + whitespace columns) | `sections.json`, `tables.json`, `formulas.json` |
| 核得回 (every claim points back) | `evidence.jsonl`, `validate` re-checks every quote against the page line inventory | `validation_report.json:anchor_verbatim_ratio` |

## The three commands an agent runs

```bash
python3 scripts/docparse.py run --input /input --out /app/output      # parse + result.json
python3 scripts/docparse.py brief --out /app/output --max-chars 6000  # cheap digest
python3 scripts/docparse.py show --out /app/output --page 3           # targeted read
```

`doctor` prints every backend actually available; `capabilities.json` records the same per run.

## Evidence produced in this submission

- `results/metrics.json` — five real papers parsed by the shipped CLI, with per-case status,
  counts and validation verdicts.
- `results/reading_order_agreement.json` — 8-word shingle monotonicity of the produced order
  against an independent parser snapshot: **0.994–0.999** mean per document (5 documents).
- `results/bench.json` / `bench.md` — baseline (raw `pypdf.extract_text()`) vs this Skill on the
  same documents, 3 repetitions: structure counts, table cell accuracy on synthetic ground truth,
  formula-number recall, anchor verbatim ratio and header/footer leakage.
- `execution/run.log` — the genuine logs of those runs.
- `trace/trace.jsonl` (also `traces/trace.jsonl`) — the agent's native session converted 1:1 into
  typed ARM steps (tool calls paired with results; artifact steps point at files in this bundle).
- `characterization.json` — deviations and failure modes stated as measured.

## Honest limits

- The platform's three fixed cases are hidden; all numbers above are **local** measurements on a
  local corpus (ACL/arXiv papers + synthetic fixtures). They are not an official score.
- The bundled `minipdf` reader is a from-scratch pure-stdlib reader: mean text similarity 0.9524 vs
  `pypdf` on five real PDFs (per-file ≥ 0.9246); ligatures and some positional swaps remain.
- Tables without rulings fall back to whitespace columns and are flagged `needs_review`.
- OCR works only where a render + OCR engine exists (this development machine: Windows WinRT).
  The evaluation image is expected to use poppler/tesseract; the code probes both and reports
  `ocr_unavailable` instead of inventing text.
- **No public GitHub repository link is included**: this environment has no GitHub credentials, so
  the work could not be published. The Skill directory is self-contained and can be pushed as-is;
  the repository layout is exactly `submission/` (SKILL.md at its root).
