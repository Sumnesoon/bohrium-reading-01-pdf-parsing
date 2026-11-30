#!/usr/bin/env python3
"""selftest.py -- fixture based end-to-end self test for the docparse CLI.

Generates the synthetic fixtures with ``make_fixtures.py`` when they are missing, runs
the *real* CLI (``submission/scripts/docparse.py parse``) on each fixture through
``subprocess`` (no shell), and asserts the parser's documented output contract against
the known ground truth written by the fixture generator.

Usage::

    python submission/tests/selftest.py [--only NAME ...] [--keep]

Exit code is non-zero when any check fails.  A JSON summary is printed on stdout::

    {"two_column": {"passed": true, "checks": [{"name": ..., "passed": ...}]}, ...}
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent                 # submission/tests
SUBMISSION = HERE.parent                               # submission
ROOT = SUBMISSION.parent                               # reading01
CLI = SUBMISSION / "scripts" / "docparse.py"
VENDOR = SUBMISSION / "vendor" / "minipdf.py"
MAKE_FIXTURES = HERE / "make_fixtures.py"
FIXTURE_DIR = ROOT / "tmp" / "fixtures"
OUT_ROOT = ROOT / "tmp" / "selftest"

FIXTURES = ["two_column", "booktabs", "formula_heavy", "image_only", "weird", "long_doc"]


# --------------------------------------------------------------------------------------
# normalisation helpers (tolerant, never vacuous)
# --------------------------------------------------------------------------------------
def norm(text: str) -> str:
    """Normalise whitespace / unicode / case for tolerant comparisons."""
    text = unicodedata.normalize("NFC", text or "")
    text = text.replace("\u00a0", " ").replace("\u2212", "-")
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


def squeeze(text: str) -> str:
    """Whitespace-free normalised key (table cells, section titles)."""
    return re.sub(r"\s+", "", norm(text))


def is_subsequence(needles: list[str], haystack: list[str]) -> bool:
    iterator = iter(haystack)
    return all(any(candidate == needle for candidate in iterator) for needle in needles)


def matrix_of(table: dict) -> list[list[str]]:
    n_rows = int(table.get("n_rows") or 0)
    n_cols = int(table.get("n_cols") or 0)
    grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]
    for cell in table.get("cells", []):
        row, col = cell.get("row"), cell.get("col")
        if isinstance(row, int) and isinstance(col, int) \
                and 0 <= row < n_rows and 0 <= col < n_cols:
            grid[row][col] = cell.get("text") or ""
    return grid


def matrix_matches(got: list[list[str]], truth: list[list[str]]) -> list[str]:
    """Return human readable cell mismatches between two cell matrices."""
    problems: list[str] = []
    if len(got) != len(truth):
        problems.append("row count %d != %d" % (len(got), len(truth)))
    if got and truth and len(got[0]) != len(truth[0]):
        problems.append("column count %d != %d" % (len(got[0]), len(truth[0])))
    for row in range(min(len(got), len(truth))):
        for col in range(min(len(got[row]), len(truth[row]))):
            if squeeze(got[row][col]) != squeeze(truth[row][col]):
                problems.append("cell[%d][%d] %r != %r"
                                % (row, col, got[row][col], truth[row][col]))
    return problems


# --------------------------------------------------------------------------------------
# CLI driver
# --------------------------------------------------------------------------------------
def ensure_fixtures(only: list[str] | None = None) -> None:
    needed = only or FIXTURES
    missing = [name for name in needed
               if not (FIXTURE_DIR / (name + ".pdf")).exists()
               or not (FIXTURE_DIR / (name + ".truth.json")).exists()]
    if not missing:
        return
    print("[selftest] fixtures missing (%s): running make_fixtures.py"
          % ", ".join(missing), file=sys.stderr)
    completed = subprocess.run([sys.executable, str(MAKE_FIXTURES)],
                               capture_output=True, text=True, timeout=600)
    if completed.returncode != 0:
        raise SystemExit("make_fixtures.py failed:\n%s\n%s"
                         % (completed.stdout[-2000:], completed.stderr[-2000:]))


def run_cli(name: str) -> dict:
    pdf_path = FIXTURE_DIR / (name + ".pdf")
    out_dir = OUT_ROOT / name
    completed = subprocess.run(
        [sys.executable, str(CLI), "parse", "--pdf", str(pdf_path), "--out", str(out_dir)],
        capture_output=True, text=True, timeout=900)
    result: dict = {"exit_code": completed.returncode,
                    "stdout": completed.stdout[-4000:],
                    "stderr": completed.stderr[-4000:],
                    "out_dir": out_dir}
    return result


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


# --------------------------------------------------------------------------------------
# check recording
# --------------------------------------------------------------------------------------
class Checks:
    def __init__(self, fixture: str) -> None:
        self.fixture = fixture
        self.items: list[dict] = []

    def add(self, name: str, passed: bool, detail: str = "") -> bool:
        self.items.append({"name": name, "passed": bool(passed), "detail": detail})
        return bool(passed)

    def fail(self, name: str, detail: str) -> None:
        self.add(name, False, detail)

    @property
    def passed(self) -> bool:
        return all(item["passed"] for item in self.items)


def prepare(name: str, truth: dict) -> tuple[Checks, dict | None, dict | None, dict | None]:
    """Run the CLI and load artifacts; record structural failures."""
    checks = Checks(name)
    run = run_cli(name)
    ok_exit = checks.add("process_exit_zero", run["exit_code"] == 0,
                         "exit=%d stderr=%s" % (run["exit_code"], run["stderr"][-600:]))
    result_path = run["out_dir"] / "result.json"
    result = None
    parsed = False
    if ok_exit:
        parsed = checks.add("result_json_parses", result_path.exists(),
                            "found %s" % result_path if result_path.exists()
                            else "missing %s" % result_path)
    if parsed:
        try:
            result = load_json(result_path)
        except Exception as exc:
            checks.fail("result_json_parses", "invalid JSON: %s" % exc)
    pages = None
    if result is not None:
        pages_path = run["out_dir"] / "pages.json"
        if pages_path.exists():
            pages = load_json(pages_path)
    return checks, result, pages, {"run": run}


# --------------------------------------------------------------------------------------
# per-fixture checks
# --------------------------------------------------------------------------------------
def check_common(checks: Checks, result: dict, truth: dict,
                 require_anchors: bool = True) -> None:
    status = str(result.get("status") or "")
    checks.add("status_allowed", status in ("success", "partial", "unreadable"),
               "status=%r" % status)
    document = result.get("document") or {}
    page_count = document.get("pdf_page_count")
    checks.add("page_count_truth", page_count == truth.get("page_count"),
               "got=%r expected=%r" % (page_count, truth.get("page_count")))
    evidence = result.get("evidence_summary") or {}
    anchors = int(evidence.get("anchor_count") or 0)
    verified = int(evidence.get("verified_count") or 0)
    ratio = (verified / anchors) if anchors else 0.0
    if require_anchors:
        checks.add("evidence_anchor_ratio_0.95", ratio >= 0.95,
                   "verified=%d anchors=%d ratio=%.3f" % (verified, anchors, ratio))
    else:
        checks.add("evidence_summary_reported",
                   anchors == 0 and verified == 0,
                   "no text layer: anchors=%d verified=%d" % (anchors, verified))
    validation = result.get("validation") or {}
    gaps = validation.get("unverified_anchors") or []
    checks.add("no_unverified_anchors", len(gaps) == 0,
               "%d unverified anchors: %s" % (len(gaps), json.dumps(gaps[:3], ensure_ascii=False)))


def check_two_column(checks: Checks, result: dict, truth: dict) -> None:
    document = result.get("document") or {}
    title = document.get("title") or ""
    checks.add("title_contains_truth", squeeze(truth["title"]) in squeeze(title)
               or squeeze(title) in squeeze(truth["title"]) and bool(squeeze(title)),
               "title=%r expected to contain %r" % (title, truth["title"]))
    checks.add("title_exact_truth", squeeze(title) == squeeze(truth["title"]),
               "title=%r expected=%r (a doubled title means front-matter lines "
               "were emitted twice)" % (title, truth["title"]))
    sections = result.get("sections") or []
    titles = [squeeze(s.get("title") or "") for s in sections]
    expected = [squeeze(item) for item in truth["section_titles"]]
    checks.add("section_titles_in_order", is_subsequence(expected, titles),
               "expected subsequence %s in %s" % (expected, titles))
    # table matrix against the truth
    table_truth = truth["table"]["matrix"]
    matching = None
    detail = ""
    for table in result.get("tables") or []:
        grid = matrix_of(table)
        problems = matrix_matches(grid, table_truth)
        if not problems:
            matching = table
            break
        if matching is None and int(table.get("n_rows") or 0) == len(table_truth):
            detail = "%s: %s" % (table.get("table_id"), "; ".join(problems[:4]))
    checks.add("table_truth_matrix", matching is not None,
               ("table %s cells match" % (matching or {}).get("table_id")) if matching
               else ("no 3x3 table matched; last attempt %s" % detail))
    checks.add("table_caption_prefix",
               matching is not None and squeeze(matching.get("caption") or "").startswith(
                   squeeze(truth["table"]["caption_prefix"])),
               "caption=%r" % ((matching or {}).get("caption"),))
    numbers = [str(f.get("number")) for f in result.get("formulas") or []]
    checks.add("formula_number_present", "1" in numbers, "numbers=%s" % numbers)
    formula_text = squeeze(" ".join(str(f.get("raw") or "") + " " + str(f.get("text_linear") or "")
                                    for f in result.get("formulas") or []))
    checks.add("equation_text_preserved", "mc" in formula_text,
               "no formula keeps the 'E = mc' body; formulas=%s"
               % [f.get("raw") for f in result.get("formulas") or []][:3])
    figures = result.get("figures") or []
    checks.add("figure_caption_present",
               any(squeeze(f.get("caption") or "").startswith(
                   squeeze(truth["figure_caption_prefix"])) for f in figures),
               "captions=%s" % [f.get("caption") for f in figures][:3])
    # header / footer must be structured, never inside body paragraph blocks
    blocks = load_jsonl(OUT_ROOT / "two_column" / "blocks.jsonl")
    body_text = squeeze(" \n ".join(block.get("text") or "" for block in blocks))
    header_key = squeeze(truth["header"])
    leaks = []
    if header_key and header_key in body_text:
        leaks.append("header_text_in_blocks")
    for footer in truth["footer"]:
        if squeeze(footer) and squeeze(footer) in body_text:
            leaks.append("footer_%s_in_blocks" % squeeze(footer))
    checks.add("header_footer_not_in_blocks", not leaks, "; ".join(leaks) or "clean")
    items = ((result.get("parse") or {}).get("headers_footers") or [])
    hf_texts = squeeze(" ".join(item.get("text") or "" for item in items))
    checks.add("header_footer_detected", header_key in hf_texts,
               "detected header/footer texts=%s"
               % [item.get("text") for item in items][:4])


def check_booktabs(checks: Checks, result: dict, truth: dict) -> None:
    table_truth = truth["table"]["matrix"]
    matching = None
    detail = ""
    for table in result.get("tables") or []:
        problems = matrix_matches(matrix_of(table), table_truth)
        if not problems and int(table.get("n_rows") or 0) == 3 \
                and int(table.get("n_cols") or 0) == 4:
            matching = table
            break
        detail = "%s (%dx%d): %s" % (table.get("table_id"), table.get("n_rows") or 0,
                                     table.get("n_cols") or 0, "; ".join(problems[:4]))
    checks.add("table_3x4_truth_matrix", matching is not None,
               ("table %s cells match" % matching.get("table_id")) if matching
               else ("no matching 3x4 table; %s" % detail))
    checks.add("whitespace_strategy",
               (matching or {}).get("method") == "whitespace_columns",
               "method=%r" % ((matching or {}).get("method"),))
    checks.add("table_caption_prefix",
               matching is not None and squeeze(matching.get("caption") or "").startswith(
                   squeeze(truth["table"]["caption_prefix"])),
               "caption=%r" % ((matching or {}).get("caption"),))


def check_formula_heavy(checks: Checks, result: dict, truth: dict) -> None:
    formulas = result.get("formulas") or []
    numbers = [str(item.get("number")) for item in formulas if item.get("number")]
    present = [number for number in truth["equation_numbers"] if number in numbers]
    checks.add("equation_numbers_3_of_4", len(present) >= 3,
               "present=%s all=%s" % (present, numbers))
    linear = " ".join(str(item.get("text_linear") or "") for item in formulas)
    raw = " ".join(str(item.get("raw") or "") for item in formulas)
    haystack = unicodedata.normalize("NFC", linear + " " + raw)
    missing = [symbol for symbol in truth["symbol_subset_required"] if symbol not in haystack]
    checks.add("symbols_preserved", not missing,
               "missing=%s linear_sample=%r" % (missing, linear[:160]))
    checks.add("formula_count_ge_4", len(formulas) >= 4, "count=%d" % len(formulas))


def check_image_only(checks: Checks, result: dict, pages: dict | None, truth: dict) -> None:
    page_rows = (pages or {}).get("pages") or []
    chars = page_rows[0].get("text_layer_chars") if page_rows else None
    checks.add("text_layer_chars_zero", chars == truth["text_layer_chars"],
               "page1 text_layer_chars=%r" % (chars,))
    status = str(result.get("status") or "")
    checks.add("status_flags_missing_text", status in ("partial", "unreadable"),
               "status=%r" % status)
    uncertainty = result.get("uncertainty") or []
    flagged = [item for item in uncertainty
               if "text_layer" in str(item.get("item")) or "ocr" in str(item.get("item"))]
    checks.add("uncertainty_mentions_text_layer", bool(flagged),
               "items=%s" % [item.get("item") for item in uncertainty][:6])
    ocr = (result.get("parse") or {}).get("ocr") or {}
    requested = ocr.get("requested_pages") or []
    checks.add("ocr_requested_for_page", 1 in requested,
               "requested=%s reason=%r" % (requested, ocr.get("reason")))


def check_weird(checks: Checks, result: dict, truth: dict, run: dict) -> None:
    checks.add("page_count_two", (result.get("document") or {}).get("pdf_page_count") == 2,
               "pdf_page_count=%r" % ((result.get("document") or {}).get("pdf_page_count"),))
    warnings = []
    pages = load_json(OUT_ROOT / "weird" / "pages.json") if (
        OUT_ROOT / "weird" / "pages.json").exists() else {}
    for page in pages.get("pages") or []:
        warnings.extend(page.get("warnings") or [])
    checks.add("no_crash_markers", "Traceback" not in run["stderr"]
               and "error" not in run["stderr"].lower(),
               "stderr=%r warnings=%s" % (run["stderr"][-300:], warnings[:4]))


def check_long_doc(checks: Checks, result: dict, truth: dict) -> None:
    checks.add("page_count_twelve",
               (result.get("document") or {}).get("pdf_page_count") == truth["page_count"],
               "pdf_page_count=%r" % ((result.get("document") or {}).get("pdf_page_count"),))
    sections = [s for s in result.get("sections") or [] if int(s.get("level") or 0) > 0]
    checks.add("sections_found", len(sections) >= 1, "sections=%d" % len(sections))


# --------------------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------------------
def load_truth(name: str) -> dict:
    return load_json(FIXTURE_DIR / (name + ".truth.json"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="fixture based self test")
    parser.add_argument("--only", nargs="*", default=None, help="subset of fixtures")
    args = parser.parse_args(argv)
    names = args.only or FIXTURES
    ensure_fixtures(names)
    summary: dict[str, dict] = {}
    failures = 0
    for name in names:
        truth = load_truth(name)
        checks, result, pages, extra = prepare(name, truth)
        if result is not None:
            has_text_layer = truth.get("text_layer_chars", 1) != 0
            check_common(checks, result, truth, require_anchors=has_text_layer)
            if name == "two_column":
                check_two_column(checks, result, truth)
            elif name == "booktabs":
                check_booktabs(checks, result, truth)
            elif name == "formula_heavy":
                check_formula_heavy(checks, result, truth)
            elif name == "image_only":
                check_image_only(checks, result, pages, truth)
            elif name == "weird":
                check_weird(checks, result, truth, extra["run"])
            elif name == "long_doc":
                check_long_doc(checks, result, truth)
        summary[name] = {"passed": checks.passed, "checks": checks.items}
        if not checks.passed:
            failures += 1
        for item in checks.items:
            if not item["passed"]:
                print("[FAIL] %s :: %s -- %s" % (name, item["name"], item["detail"]),
                      file=sys.stderr)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("[selftest] %d/%d fixtures passed" % (len(names) - failures, len(names)),
          file=sys.stderr)
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
