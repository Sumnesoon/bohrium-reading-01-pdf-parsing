# Methods and limits — what is actually implemented

Parameters below were read from `scripts/docparse.py`, `docparse_backends.py`, `docparse_layout.py`,
`docparse_structure.py`, `docparse_tables.py`, `render_ocr.py`, `vendor/minipdf.py`. §9 lists
code ↔ `SPEC.md` divergences.

## 1. Backends (`docparse_backends.py`)

Priority `pymupdf → pdfplumber → minipdf → pypdf → pypdf2`; first importable backend that returns
pages wins, every page records `backend`. `probe()` reports `{available, version, reason}`.

| Backend | Model | Note |
| --- | --- | --- |
| `pymupdf` | `get_text("rawdict")` spans → runs, `get_drawings()`, `get_image_info()`, `rotation` | best fidelity |
| `pdfplumber` | `extract_words(extra_attrs=("size","fontname"))`, `lines`, `rects`, `images` | per-word boxes |
| `minipdf` | pure-stdlib content-stream interpreter | always available; `run["mapped"]=false` marks fallback-encoded glyphs |
| `pypdf` | visitor callback, position from `Tm × CTM`, Helvetica/Times width tables | approximate boxes |

A backend that raises is skipped and recorded in `Document.warnings`; if all fail →
`RuntimeError: No backend could read the PDF. <per-backend errors>`. Control: `--backend` (default
`auto`). Encryption is only read from the real `/Encrypt` dictionary on the `minipdf` path
(observed `AES-256 (R6/V5); a password is required`); the `pypdf` path tries an empty password and
reports `encrypted=False`.

## 2. Layout (`docparse_layout.py`)

### 2.1 Gutter-crossing columns — `detect_columns`
Needs ≥10 runs (body band 6–94 % of height). Candidate separator = consecutive run endpoints with
`0.2 ≤ gap ≤ 40 pt` and `0.10·W < x < 0.90·W`, `min(left,right)/N ≥ 0.12`, union crossing height
**≤ 0.32** of body height. Score `share − 0.9·crossing_ratio`; keep ≥`0.10·W` apart, max 3; every
segment needs ≥`max(6, 0.05·N)` runs; left edges then recomputed from line starts.
`confidence = min(0.99, 0.5 + 0.5·max(left_share))`. `assign_column` marks a line full-width when its
width ≥`0.72·W` or it crosses a separator by >`0.14` of the segment width on both sides.
*Failure*: narrow columns or figures crossing everywhere → `columns: null` (single column, geometric
order); a 3-column page may be read as 2 (observed page 5 of the ACL paper). *Knobs*: the 0.12 share,
0.32 crossing ratio, 0.10·W spacing.

### 2.2 Lines — `build_lines` / `_cluster_lines`
Runs are cleaned (NFC, ligature map, soft hyphen, NBSP, whitespace) and dropped when >8 pt outside the
page or `size > 0.4·max(W,H)` (warning `dropped N out-of-page text runs (uncomposed transform)`).
Clustering is per column: size ratio ≥`0.78` and (y-centre distance ≤`0.45·max(size)` or vertical
overlap >55 % of the smaller box), searching the last 8 lines. Gaps >`0.16·size` become spaces;
`bold` = >55 % bold characters. *Failure*: sub/superscripts start their own lines; tight leading
merges neighbours.

### 2.3 Body size / margins / figure text
- `estimate_body_size`: mode of rounded line sizes weighted by non-space characters, `10.0` if empty
  (observed 10.9 ACL, 9.0 ColBERT). A document dominated by one small size shifts every threshold.
- `classify_margins`: header `y1 ≤ 0.085·H`, footer `y0 ≥ 0.915·H`; key = `lower(digits → "#")`;
  *repeated* when seen on ≥`max(2, round(0.30·pages))` pages; page-number regex
  `^(page\s*)?(\d{1,4}|[ivxlcdm]{1,7})(\s*(/|of)\s*\d{1,4})?$` with ≤12 chars. Marked lines get
  `role: header|footer`, stay in `headers_footers.json`, leave the body flow.
  `printed_page_offset` = mode of `printed − pdf_page` when ≥`max(2, pages//2)` numeric footers
  (observed 4308). *Failure*: a real body line inside the footer band with a repeated digit key.
- `mark_figure_text`: line centre inside an image box (≥60 % horizontal overlap) → `figure_text`;
  vector graphics use a 40 pt grid where a cell is graphical at ≥6 drawings (needs ≥12 drawings
  >2 pt) and a line is figure text at ≥50 % covered cells. *Failure*: tick labels just outside an
  image stay body text; large vector-drawn tables can be marked as figure text.

### 2.4 Reading order — `order_page`
1. **Front matter** (page 1, or page 2 with >10 body lines): everything above an `Abstract`/`摘要`
   label (≤48 chars, top 35 %); without a label, while lines are narrow (≤`1.15·separation`) and at
   the left margin (`|x0−lefts[0]| ≤ max(9, 0.06·separation)`). Ordered geometrically
   (`front_matter_geometric`).
2. **Body**: full-width lines are *spans*; with no spans each column is emitted top→bottom
   (`column_top_to_bottom`); otherwise each span closes a band, bands run in y order, inside a band
   columns left→right top→bottom (`column_band_top_to_bottom`), and the span itself is emitted at its
   position (`full_width_element`).
3. Fallback `geometric_fallback` when no columns, ≤2 body lines, or depth >5.
`order_evidence` records `path, rule, column, band, column_left` (+`width_ratio` for spans).
*Failure*: false span lines shift band boundaries; violations (y-step >6 pt inside a column) are
reported but a wrong band boundary is not.

### 2.5 Visual rows — `build_rows`
Lines overlapping vertically by >55 % of the smaller box are grouped into a **row** across columns,
fragments joined with a gap >`0.18·size` → space. `page["rows"]` feeds caption and formula detection
so gutter-split table rows and centred equations reassemble. *Failure*: two unrelated short lines on
one baseline can be joined.

### 2.6 Paragraph blocks — `build_blocks`
Join while gap ≤`1.45·median line height`, size difference ≤`0.35·max(size)`, same column, size jump
≤`1.12×`, same band, and not (indent >`1.6·body_size` while the previous line does not end in
`- , ;`). Text joins with a space; a line ending in `-` before a lowercase letter is de-hyphenated,
then a final `-\s+(?=[a-z])` pass. `lines[]` keeps original breaks. *Failure*: small-gap,
non-indented paragraphs merge; deep indentation splits a block; nothing merges across columns.

### 2.7 Cross-page continuation — `link_cross_page_continuations`
Last body block of page N links to the first body block of page N+1 when the tail does not end in
`. ! ? 。 ！ ？ : ： ; ；`, both are in the same section, and the head starts lowercase or with
`(`, `[`, `“`. Emitted as `{from_block, to_block, from_page, to_page, joined_preview, note}` in
`parse.cross_page_continuations`; blocks also get `continues_to`/`continues_from`. **Raw text is never
merged.** *Failure*: a stylistically unfinished tail links to an unrelated next block; check
`joined_preview`. *Knobs*: the `SENTENCE_END` set and the head test.

## 3. Structure (`docparse_structure.py`)

- **Title**: largest size among front-matter lines within `0.22·H`, plus contiguous lines within
  `±0.35` size and `< 3·max_size`. `confidence 0.95` when PDF `/Title` matches the first 40
  normalised chars, else `0.8` (`pdf_metadata_title_differs`). An earlier duplicated-title case is
  fixed; a two-column author block can still shorten `authors`.
- **Authors**: window between title bottom and the abstract label; first line with ≥2 capitalised name
  tokens becomes `author_line`; affiliations match
  `universit|institut|department|laborator|college|school|corporation|research|academy|company|大学|学院|研究所|center|centre`;
  emails via an ASCII email regex. *Observed*: duplicated affiliation lines.
- **Abstract**: `^abstract|摘要`, then following lines while not captions/headings, size within
  `0.32`, no upward jump >60 pt, within `2.4·size` of the previous line, ≤6000 chars, >40 chars.
  Without a label: first >200-char block on page 1 with `confidence 0.4`.
- **Keywords**: `keywords|key words|索引词|关键词`, split on `;,，；`.
- **Heading test**: numbered (`\d{1,2}(\.\d{1,2}){0,4}`, `[A-Z]…`, `[IVXLC]…`) or named (≈40 English/
  Chinese titles) or size ≥`1.18·body` with ≤14 words or bold ≥`1.02·body` with ≤12 words. Rejected:
  >160 chars; ends in `. 。 ; ； , ，`; size <`0.95·body`; `arXiv:|doi:|http`; `x0 < 24`; ≥3 numeric
  tokens; >16 words; numbered rest >12 words/>90 chars, first component outside 1–40, later >60,
  starts with a digit, ends with `the of and to in for with that which is are was were we our`, or
  lowercase unless `a …`.
- **Levels**: roman → 1; `A(.n)` → depth+1 (≤4); decimal → depth+1 (≤4); references title → 1; named
  → 1; size ≥`1.3·body` → 1; ≥`1.12·body` → 2; else bold → 2. Confidence
  `min(0.95, 0.55 + 0.2·numbered + 0.15·bold + 0.1·size>1.1·body)`; `needs_review` if <0.7.
- **Wrapped heading**: next line same size ±0.4, ≤8 words, gap ≤`1.6·size`, current not ending in
  punctuation, next starts uppercase, not numbered, bold or >`1.05·body` → joined. **Run-in
  heading**: `^(\d+(?:\.\d+)+)\s+([^.]{2,80})\.\s+(\S.{20,})$` → title + `run_in_body`. Duplicates
  (same title/page/6 pt) dropped; `sec_000` synthesises "Front matter"/"Document body".
  `assign_sections` attaches blocks by `(page, round(y0,1))` and computes page ranges/`block_count`.
  *Observed*: `sections_without_content` when a heading's region was claimed by tables/figures.
- **References**: section found by name; band = its heading to the next section's heading; a line
  starts an entry only at the list margin (`x0 ≤ min + max(6, 0.6·body)`) matching `[n]`/`n.`/`n)` or
  an author-year start (`[^.]{0,140}?` + `19|20\d\d`); other lines append to the previous entry
  (`raw`, bbox extended, `line_count++`). Entries <12 chars dropped; `needs_review` if <25 chars.
- **Footnotes**: `size ≤0.80·body` and `y0 >0.80·H`, or a `digit/*/†/‡/§/¶` marker with
  `size ≤0.92·body`; rules `small_font_in_bottom_band` / `small_font_with_marker`; always
  `needs_review` (observed 27 on the ColBERT case, all bottom-band).
- **Captions**: `figure|fig.|table|algorithm|listing|scheme|图|表|算法` + number; up to 3 following
  lines join while not captions/headings, size ≤`1.1×`, gap ≤`2.2·size`; `needs_review` if <20 chars.
  Caption lines become `role: caption` and leave the paragraph blocks.
- **Figures**: caption paired with the nearest image `y1` within 400 pt, else `needs_review`.
- **Formulas**: detection runs on `page["rows"]`. A row is a formula when it ends with `(n)`/`[n]`, or
  is centred (`|centre − W/2| < 0.12·W`) with `math_score ≥ 2` (`MATH_CHARS`, categories `Sm`/`Mn`).
  Guards: ≤180 chars; not a caption; ≤20 % dots; not >6 words with score <3; not a `%`-row with ≥2
  decimals; not containing `Table|Figure|where|and the|which is|we use|the model`; width ≤`0.6·W`
  unless numbered; ≤3 words unless a math font (`cmmi|cmsy|cmex|msam|msbm|symbol|math|stix|mt-extra|
  lmroman`); value rows with ≥2 numbers and score <4 rejected.
  `linearize_formula` sorts runs by x, `base_size = max(size)`, baseline = median `y1` of runs with
  size ≥`0.92·base_size`. A run with `size ≤ base_size − 0.6` is a superscript if its centre is
  >`0.55·base_size` above the baseline, else a subscript (`^{…}`/`_{…}`); a larger run is `^{…}`.
  `raw` untouched; `symbols` lists present math glyphs. `latex_guess` transliterates with
  `LATEX_SYMBOLS` (`α→\alpha`, `−→-`, `×→\times`, `≤→\leq`, `∑→\sum`, `∫→\int`, `√→\sqrt`, …) and
  returns `{latex, confidence, note}` with `confidence = min(0.7, 0.2 + 0.08·min(replacements,6)
  (+0.1 if centered))`; no fractions/roots, never replaces `text_linear`. Numbering gaps are reported,
  not repaired. *Failure*: unnumbered display maths in a non-math font is missed; body lines ending in
  `(1)` become false positives (observed `eq_003_001`); `latex_guess` inherits backend glyph artefacts
  (observed `"E _{q} : = Normalize ¹ CNN ¹ BERT ¹ …"`). Every formula is `needs_review: true`.

## 4. Tables (`docparse_tables.py`)

**Ruled grid.** Candidates from drawings: `line` height ≤1.6 pt / width ≥12 pt (h) or width ≤1.6 pt /
height ≥8 pt (v); thin `rect` edges (≤3 pt) and stroked rectangles contribute both axes. Cluster
tolerance 2.2 pt, extents unioned. A row band needs height 5–90 pt, ≥2 vertical rules spanning it
(±2.5 pt), x span ≥40 pt, text inside, and can grow downwards while the same rules span it (left edge
within 6 pt). Grid needs ≥3 row and ≥3 column positions and `filled ≥ max(4, 0.35·cells)`; runs are
assigned by centre containment (1 pt).

**Merged cells** (`_merge_spanned_cells`): rule spans are re-read (height/width ≤3 pt, length ≥8 pt,
3 pt tolerance). For each interior vertical boundary, the segment must be drawn across that row band;
if missing, the two cells are unioned; the same for interior horizontal boundaries per column. If
>50 % of checked boundaries in an axis are missing (booktabs), the merge is abandoned and a plain grid
returned. Union groups become cells with `rowspan`/`colspan` and union bbox; Markdown/HTML carry the
span attributes.

**Whitespace columns.** A line is a row candidate with ≥3 runs and ≥1 gap ≥`0.9·body`; ≥3 consecutive
rows form a table. Word extents unioned (0.5 pt); a column gap needs ≥`max(6, 0.55·body)`. Accept:
x extent ≥`3·body` and ≥30 % of page width; rows ≥90 % filled; `<3` columns require ≥35 % numeric
cells; mean words/cell ≤7; ≥15 % numeric cells. Always `needs_review: true`.

`render_table` emits GFM (pipes escaped) and `<table>` HTML using **row 0 as header** even when
`header_rows > 1`; `header_rows` counts leading rows with no empty cell and ≤30 % numeric values
(≤3). Overlaps >55 % of the smaller area are deduplicated preferring `ruled_grid`/larger grids. A
caption within 160 pt is attached. **Cross-page merge**: `page_start == previous.page_end + 1`, equal
`n_cols`, left edges within 8 pt, and a `continu|(cont|续)` caption (confidence 0.6) or an all-numeric
first row (0.45); the repeated header is skipped. **Fragment merge**: same page, same caption id or one
missing, gap −10…+90 pt, `|Δn_cols| ≤ 2`, left edges within 12 pt; sets `fragments_merged`.

*Failure*: heavy merging can exceed the 50 % budget; aligned prose with ≥3 short numeric rows can
become a whitespace table; a dense numeric value row can fail the ratio test; the first row is always
the Markdown header. *Ordering*: tables are extracted before caption lines are marked, so caption
bboxes never claim cells. *Observed*: caption continuation can absorb the paragraph after a caption
(`tab_004_002`).

## 5. OCR (`render_ocr.py` + `attempt_ocr`)

Triggered for pages with `text_layer_chars < 40` **and** `image_area_ratio > 0.2` (SPEC says 0.25),
unless `--ocr off` or `--fast`. Render order `fitz → pypdfium2 → pdftoppm → mutool → gs → pdf2image →
winrt`; OCR order `tesseract → rapidocr → easyocr → pytesseract → winrt`. Hard timeout
`DEFAULT_TIMEOUT = 120 s` (30 s probes). `--fast` sets `ocr.status = "skipped_fast_mode"` with
`reason: "--fast"` and writes no page images.

Preprocessing steps are reported: grayscale → autocontrast(cutoff 1) → upscale (dpi <150:
`min(4, 300/dpi)`; width <1000 px: `min(3, 1000/width)`) LANCZOS → median 3×3 → deskew −10…+10° in 1°
steps by projection-profile variance (thumbnail 700×1400, skipped if the score spread <2 %) →
binarize (adaptive box radius `max(3, min(size)/60)`, offset 10; or Otsu) → crop to ink bbox (12 px
pad) only when ink ≥25 % of the page. Without Pillow every step is skipped with `ok:false` and a
reason; OCR still runs on the raw render.

OCR output becomes one full-page line and one block (`kind: body_ocr`, `method: ocr:<engine>@<dpi>dpi`),
always `needs_review: true`. The report has `requested_pages`, `rendered`, `pages`, `attempted_pages`
(every invoked page), `performed` (**true only if characters were produced**), `status`
(`not_needed | skipped_by_option | skipped_fast_mode | unavailable | partial`), `reason`, preprocess
trace. *Failure*: no renderer (page untouched, `unavailable` + remediation); no engine (empty text);
attempted-but-empty pages appear in `attempted_pages` with `performed: false`.

## 6. Evidence, coverage, status

`build_evidence` anchors every block, section heading, table, formula, figure, reference and footnote;
`_element_anchor` truncates quotes to 240 chars and sets `verified: null`. `validate_all` normalises
quotes with `verbatim_key` (see `anchor-format.md`) and matches them against the page's lines **and
runs**, with containment for keys >6 chars; flags order violations (y0 >6 pt above the previous block
in the same column), header/footer leaks, per-page coverage `captured/text_layer_chars` capped at 1.0
(<0.75 = low), table findings (`n_rows<2` or `n_cols<2`, empty ratio >45 %, `needs_review`), formula
gaps and empty sections, and writes the six `checks` plus `anchor_verbatim_ratio`. `decide_status` and
`build_uncertainty` are described in `SKILL.md` §6. Observed: ratios 1.0 (169/169 ACL),
0.9955 (221/222 ColBERT), 0.9961 (768/771 26-page lora); `reading_order_monotone` and
`no_header_footer_leak` PASS everywhere; `tables_ok` REVIEW wherever the whitespace strategy fired;
`coverage_ok` REVIEW on image/vector-only pages. Platform bundle validation recorded 0.9948–1.0.

## 7. Determinism

`write_json`/`write_text`/`write_jsonl` write `<name>.tmp` then rename. Identical input yields
identical artifacts except `generated_at` and `wall_time_s` (and `changes.jsonl` timestamps).
`PROBE_CACHE` speeds repeated probes without leaking into artifacts beyond `capabilities.json`.

## 8. Not implemented

pdfplumber `find_tables` (tables always come from the two bundled strategies); `{"unreadable": true}`
cell marking (empty cells stay `""`); an aggregated scorecard/grade inside the Skill; `--work` (parsed
but unused); `--lang` (the flag is `--ocr-lang`); `--ocr force` does not force OCR on pages that
already have a text layer.

Implemented and exercised by the tests: cross-page linking, `rotated_page`/`needs_ocr` (computed in
layout, **not serialised into `pages.json`** in this revision), merged cells, `--fast`, `latex_guess`,
baseline-aware sub/superscript markup, the visual-row view, and the six synthetic fixtures.

## 9. Code ↔ `SPEC.md` divergences observed

| SPEC | Code |
| --- | --- |
| `quote` ≤200 chars | `quote[:240]` |
| OCR trigger `image_area_ratio > 0.25` | `> 0.2` |
| `run --lang auto` | `--ocr-lang` (default `eng`); no `--lang` |
| `run --work /app/work` | accepted but unused |
| `brief --max-chars 6000` default | default `0` = no truncation |
| `validate` re-verifies every anchor | re-reads `validation_report.json`; verification happens in `run`/`parse` |
| §5 pdfplumber `find_tables` primary | not used |
| §5 `{"text":"","unreadable":true}` cells | not implemented |
| §8 `status: "ocr_unavailable"` | OCR report `status: "unavailable"`; pipeline stays `unreadable`/`partial` |
| §9 `status` includes `refused` | declared, never emitted |
| §2 pypdf `backend_quality:"degraded"` / `layout_confidence:"low"` | absent; visible via `backend` + `uncertainty[degraded_backend]` |
| §10 `REVIEWER_GUIDE.md`, `assets/*.json`, `scripts/minipdf_bridge.py` | not present; `assets/pipeline.template.md` and `examples/result_skeleton.json` instead |
| §3/§6 `rotated_page`, `needs_ocr`, `latex_guess`, `--fast`, merged cells, cross-page linking | implemented (see §8 for the serialisation caveat) |
