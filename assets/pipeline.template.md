# Reading-answer pipeline template

Copy this checklist into your working notes (or into the answer artifact) and fill it item by item.
It keeps the answer, the evidence and the uncertainty in the same shape for every case: **question →
answer → evidence anchors → uncertainty**. Replace every `⟨…⟩` placeholder; delete rows that do not
apply, but do not delete the uncertainty section.

Case / document: ⟨case_id, file name⟩
Parse directory: ⟨/app/output⟩
Parse status: ⟨success | partial | unreadable | refused⟩  backend: ⟨minipdf | …⟩
Anchors: ⟨verified/checked⟩ (from `brief.md`)

---

## 0. Setup (before reading)

- [ ] `python3 scripts/docparse.py run --input /input --out /app/output` (or `parse --pdf … --out …`
      for one PDF; add `--fast` only if OCR is not needed and time is short)
- [ ] `python3 scripts/docparse.py brief --out /app/output --max-chars 6000`
- [ ] `python3 scripts/docparse.py validate --out /app/output` → note every REVIEW check
- [ ] Skim `validation_report.json`: `unverified_anchors`, `low_coverage_pages`, `table_findings`,
      `sections_without_content`
- [ ] Skim `result.json:parse.cross_page_continuations` (linked paragraphs whose raw text was **not**
      merged) and `parse.ocr` (`performed` only when OCR produced text)
- [ ] Write down the status and its reasons **before** answering, so the answer cannot silently
      contradict them

## 1. Question boundary

| # | The task asks for | Where it should come from | In scope? |
| --- | --- | --- | --- |
| 1 | ⟨question / required field⟩ | ⟨section/table/figure/page⟩ | ⟨yes/no + why⟩ |

- [ ] Restate the required `output_contract` fields; list the ones the source may not report
- [ ] List what is explicitly **out of scope** (e.g. opinions, translation, external knowledge)

## 2. Answer

### 2.1 Main answer
⟨The answer, in the contract's required field(s). One paragraph. No claim without an anchor below.⟩

### 2.2 Key results / structured fields

| # | Claim or number (verbatim as printed) | Setting / condition | Anchor id | Page |
| --- | --- | --- | --- | --- |
| 1 | ⟨"86.7"⟩ | ⟨dataset, model, metric⟩ | ⟨p004_b002⟩ | ⟨4⟩ |
| 2 | | | | |

- [ ] Numbers copied character by character from the page text (no rounding, no unit conversion)
- [ ] Comparative claims name both sides and the exact setting
- [ ] Every row has at least one anchor

## 3. Evidence anchors

For each anchor used above (copy from `evidence.jsonl` or from `show` output):

```json
{"anchor_id": "⟨p004_b002 or claim_001⟩", "kind": "⟨block|section_heading|table|formula|figure|reference|footnote⟩",
 "pdf_page": ⟨4⟩, "bbox": [⟨x0,y0,x1,y1⟩],
 "quote": "⟨verbatim fragment, no rewording⟩",
 "method": "⟨minipdf+layout | ruled_grid | whitespace_columns | equation_number | reference_line | …⟩",
 "verified": ⟨true|false⟩}
```

- [ ] `pdf_page` is the 1-based PDF page (printed page = `pdf_page + printed_page_offset`)
- [ ] `bbox` copied from the artifact, never typed by hand
- [ ] `quote` is a contiguous fragment that literally appears on that page
- [ ] Anchors you added yourself are searched for in `document.md`/`blocks.jsonl` before you set
      `verified: true` (`validate` does not re-check post-run anchors)

## 4. Uncertainty and limitations

| Item | Reason | Pages | Impact | How to verify |
| --- | --- | --- | --- | --- |
| ⟨low_text_coverage⟩ | ⟨captured < 75 % of text layer⟩ | ⟨21, 23, 26⟩ | ⟨medium⟩ | ⟨compare page image in ocr_pages/⟩ |
| ⟨not reported in the paper⟩ | ⟨no table/section states this⟩ | ⟨—⟩ | ⟨high⟩ | ⟨state that the source is silent⟩ |

- [ ] Every `partial`/`unreadable` reason from the parse appears here (or is resolved and explained)
- [ ] Anything the source does not report is listed here, **not** written into the answer
- [ ] `limitations` (the contract field) says the same thing in prose when the contract requires it
- [ ] `status` was not upgraded; if you lowered it, says why and record it in `changes.jsonl`

## 5. Finish

- [ ] `result.json` re-read end to end: no `null`/`""`/`[]` placeholder left where the task needed a value
- [ ] `python3 scripts/docparse.py validate --out /app/output` re-run; every REVIEW explained
- [ ] `changes.jsonl` has a row for material edits you made to the answer artifact
- [ ] Nothing written outside the required output directory
