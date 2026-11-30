# Anchor and evidence format

Every element `docparse` emits — block, section heading, table, formula, figure, reference, footnote
— gets exactly one **anchor**: a small record that says *where on the page this came from*, *what it
literally says there*, *which method produced it*, and *whether the validator could match the quote
back to the page*.

Anchors are written to `evidence.jsonl` (one JSON object per line) and summarised in
`result.json` (`evidence_summary`) and `brief.md` (`- anchors: 169/169 verified verbatim`).

## 1. The anchor object

```json
{
  "anchor_id": "p001_b000",
  "kind": "block",
  "pdf_page": 1,
  "bbox": [53.37, 172.29, 295.56, 229.02],
  "quote": "ABSTRACT Recent progress in Natural Language Understanding (NLU) is driving fast-paced …",
  "method": "minipdf+layout",
  "verified": true
}
```

| Field | Type | Rules |
| --- | --- | --- |
| `anchor_id` | string | The element's own id: `p{page:03d}_b{index:03d}` (block), `sec_{n:03d}`, `tab_{page:03d}_{n:03d}`, `eq_{page:03d}_{n:03d}`, `fig_{page:03d}_{number}`, `ref_{page:03d}_{n:03d}`, `footnote_{n:03d}` |
| `kind` | string | `block` \| `section_heading` \| `table` \| `formula` \| `figure` \| `reference` \| `footnote` |
| `pdf_page` | int | **1-based PDF page index** — the physical page, not the printed folio |
| `bbox` | `[x0,y0,x1,y1]` | PDF points, **top-left origin**, in the page's displayed frame; each value rounded to 2 decimals; `x0<=x1`, `y0<=y1`; `null` when unavailable |
| `quote` | string | Text taken from the page, truncated to 240 characters (`quote[:240]`) |
| `method` | string | How the element was found (see §2); block anchors use `"<backend>+layout"` |
| `verified` | bool \| null | `null` until `validate_all` runs; then `true`/`false` |

Anchors are *not* page-images or offsets into a file: they are page + rectangle + text, so a reviewer
can open the PDF at `pdf_page`, look at `bbox`, and compare `quote` character by character.

### Coordinate system

- Origin is top-left of the **displayed** page frame; `y` grows downwards. This is the frame all
  backends are normalised to (`vendor/minipdf.py` docstring: "top-left origin in PDF points (the
  rotated / displayed page frame), with `y0 < y1`").
- Units are PDF points (1/72 inch); a US Letter page is `612 × 792`.
- Page size and rotation are in `pages.json` (`width`, `height`, `rotation`, default `0.0`).
- `bbox` values are rounded to 2 decimals; use them for locating, not for exact arithmetic.
- `run["seq"]` (paint order) exists in the raw model but is not part of the anchor.

### Printed page vs PDF page

`headers_footers.json:printed_page_offset` holds the mode of `printed_footer_number − pdf_page`
when at least half the pages carry a numeric footer. `sources[]` in `result.json` states the
convention:

```json
{"type": "pdf", "path": "…", "pages": 8, "backend": "minipdf", "extraction": "text layer",
 "printed_page_offset": 4308,
 "note": "page anchors are 1-based PDF page indices; printed page = pdf_page + offset"}
```

Cite `pdf_page` in answers (it is what every artifact indexes), and mention the printed page only when
the paper's own numbering matters.

## 2. `method` values

| Element | `method` value(s) |
| --- | --- |
| block | `"<backend>+layout"` — e.g. `minipdf+layout`, `pymupdf+layout`, `pypdf+layout` |
| section heading | the section's `segmentation_evidence.rule`: `decimal_numbering`, `named_heading`, `large_font_heading`, `bold_heading`, … |
| table | `ruled_grid` or `whitespace_columns` |
| formula | `equation_number` or `centered_math_line` |
| figure | `caption_bbox_pairing` |
| reference | `reference_line` |
| footnote | `small_font_in_bottom_band` or `small_font_with_marker` |

`method` is a record of *how the element was decided*, not of correctness; heuristic methods are the
ones that also carry `needs_review: true` on the element.

## 3. How the validator re-checks a quote

`validate_all` (in `scripts/docparse.py`) builds a per-page key set from **every line and every run**
of that page, then checks each anchor's quote against it. Both sides go through
`docparse_layout.verbatim_key`:

1. `unicodedata.normalize("NFC", text)`;
2. map presentation-form ligatures `ﬀﬁﬂﬃﬄﬅﬆ` → `ff fi fl ffi ffl st st`;
3. remove soft hyphens `U+00AD`;
4. NBSP → space; collapse runs of spaces/tabs to one space; turn newlines into spaces; strip;
5. remove a hyphen followed by whitespace and a lowercase letter (`"inter- nal"` → `"internal"`);
6. **remove all whitespace**, so word wrapping, column breaks and spacing differences do not matter.

An anchor counts as verified when

```
quote_key in page_keys(page)                              # exact after normalisation
   OR  any(quote_key in key or key in quote_key           # containment either way
           for key in page_keys(page) if len(key) > 6)
```

Consequences worth knowing:

- A quote that is a **substring of a long page line** verifies (containment clause). Shortening an
  over-eager quote to a literally present fragment is a legitimate fix.
- A quote that **contains** a whole page line also verifies, which is why a multi-line block that
  stitches several lines together still passes.
- A quote assembled from runs that never occur together as one line (split equations, a header joined
  to a paragraph) **fails**. Real example from an earlier revision of the 8-page ACL paper: block
  `p003_b002` had the quote `@ A u2 (i)` and was reported as
  `{"anchor_id": "p003_b002", "kind": "block", "pdf_page": 3, "reason": "quote not found in page text"}`.
  The same paper parses with 169/169 verified anchors in the current revision — the rule is stable,
  the detection is not.
- Verification never repairs anything: `verified` is `false`, the anchor is listed in
  `validation_report.json:unverified_anchors`, the affected element is flagged for review, and the
  page is added to the `anchors_not_verbatim` uncertainty item. Nothing is silently rewritten.

Ratios are aggregated as `anchors_verified / anchors_checked` plus `per_page_anchor_ratio`; a page
where nothing could be checked has ratio `0` by `max(checked, 1)`.

## 4. What to do when an anchor fails

1. Look at `validation_report.json:unverified_anchors` (up to 200 entries:
   `anchor_id, kind, pdf_page, reason, quote[:120]`) and at the same id in `evidence.jsonl`.
2. Locate the page with `python3 scripts/docparse.py show --out <dir> --page <N>` and compare the
   quote with the block text and bboxes.
3. Then do one of:
   - **Re-anchor**: replace `quote` with a fragment that literally appears on the page (run the
     `verbatim_key` normalisation mentally: case and punctuation are preserved, whitespace is not).
     Keep `pdf_page` and narrow `bbox` to the fragment's line.
   - **Downgrade**: if the text cannot be read (bad glyph mapping, image-only page), keep the anchor
     with `verified: false` and make sure the element/task answer says so (`needs_review: true`,
     `uncertainty`, `limitations`). Never replace it with an OCR-shaped guess.
   - **Delete**: if the element should not have been emitted at all (e.g. a decorative stamp treated
     as text), remove the anchor *and* the element, and record the change in `changes.jsonl`.
4. Never edit `quote` to text that is not on the page. `quote` is the thing a reviewer will compare
   against the PDF; a wrong-but-plausible quote is worse than an admitted gap.

## 5. Anchors you add yourself (answers, claims)

When you write the reading answer into `result.json`, give every claim an anchor in the same shape:

```json
{"anchor_id": "claim_001", "kind": "block", "pdf_page": 4,
 "bbox": [307.28, 145.2, 525.54, 377.15],
 "quote": "we merged the training and development sets to train the models",
 "method": "minipdf+layout", "verified": true}
```

- Copy `pdf_page`, `bbox`, `quote` from the block/section/table you actually read (`evidence.jsonl`,
  `show --grep`, `blocks.jsonl`). Do not hand-write coordinates.
- `quote` must be a contiguous verbatim fragment of that element's text. You may trim the tail; do not
  re-order words, change a symbol, or fix a typo.
- `verified` should be `true` only if the fragment appears in the page's text. `validate` re-reads the
  report produced during the parse, so it will **not** re-check anchors you add afterwards; self-check
  by searching `document.md` / `blocks.jsonl` for the fragment before claiming it.
- One claim may carry several anchors (e.g. header row of a table + the numeric cell).
- Claims the paper does not support get **no** anchor: they belong in `uncertainty` / `limitations`.

## 6. Determinism and limits

- Anchor order follows element order: page → blocks, sections, tables, formulas, figures, references,
  footnotes. Identical input gives identical anchors; only `generated_at`/`wall_time_s` change.
- `quote` is capped at 240 characters, so long blocks are anchored by their beginning — add a narrower
  anchor when the claim needs a later sentence.
- Anchor ids are per page/document and move when detection changes; always resolve ids through the
  current `brief.md`/`tables.json`/`sections.json`.
- `verified` covers *text occurrence*, not *interpretation*: a quote can verify while the section level
  or table column split is still wrong. Structural correctness is covered by the other checks
  (`reading_order_monotone`, `tables_ok`, `coverage_ok`, …) and by reviewing `needs_review` flags.
