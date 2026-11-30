#!/usr/bin/env python3
"""vendor_check.py -- comparison harness for the bundled pure-stdlib PDF reader.

Compares ``vendor/minipdf.py`` against ``pypdf`` (v6.16) on a fixed corpus of
real PDFs:

* page count equality
* character level similarity of per-page text (difflib ratio over
  whitespace-normalised text; we score against the *better* of pypdf's
  ``plain`` and ``layout`` extraction modes, and also report the plain mode
  number on its own)
* run counts, drawings counts
* wall time and exceptions per file/backend

Exit status is non-zero when a hard failure occurs (page count mismatch,
minipdf exception, mean similarity below the 0.90 threshold on a text-layer
PDF, or a scan-only file that unexpectedly yields text runs).

Usage::

    python tests/vendor_check.py [--json out.json] [--quiet]
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import io
import json
import logging
import re
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
VENDOR = ROOT / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

import minipdf  # noqa: E402

try:
    import pypdf
    PYPDF_VERSION = getattr(pypdf, "__version__", "unknown")
except Exception:  # pragma: no cover
    pypdf = None
    PYPDF_VERSION = None

# pypdf's layout mode logs "Rotated text discovered ..." (and similar) to the
# pypdf logger; keep our JSON report clean and deterministic.
_log = logging.getLogger("pypdf")
_log.setLevel(logging.CRITICAL)
_log.propagate = False
_log.addHandler(logging.NullHandler())

SIM_THRESHOLD = 0.90

CORPUS = [
    {
        "name": "bert-acl",
        "path": r"D:\波尔\bohrium\reading-10\papers\bert-acl.pdf",
        "kind": "text",
    },
    {
        "name": "lora",
        "path": r"D:\波尔\bohrium\reading-10\papers\lora-2106.09685.pdf",
        "kind": "text",
    },
    {
        "name": "colbert",
        "path": r"D:\波尔\bohrium\reading-10\judge-eval\input\colbert.pdf",
        "kind": "text",
    },
    {
        "name": "rag",
        "path": r"D:\波尔\bohrium\reading-10\judge-v2\input\rag.pdf",
        "kind": "text",
    },
    {
        "name": "recycled-attention",
        "path": r"D:\波尔\skill-run-recycled-attention\input"
                r"\recycled-attention-2411.05787.pdf",
        "kind": "text",
    },
    {
        "name": "encrypted",
        "path": r"D:\波尔\bohrium\reading-10\dev-tests\fixtures\encrypted.pdf",
        "kind": "encrypted",
    },
    {
        "name": "scan-only",
        "path": r"D:\波尔\bohrium\reading-10\dev-tests\fixtures\scan-only.pdf",
        "kind": "scan",
    },
]

_WS_RE = re.compile(r"\s+")


def norm(text: str) -> str:
    """Whitespace-normalised text used for similarity scoring."""
    if not text:
        return ""
    return _WS_RE.sub(" ", text.replace("\u00a0", " ")).strip()


def ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def pypdf_pages(reader):
    """Return (page_count, [page objects]) tolerating encrypted files."""
    try:
        pages = list(reader.pages)
        return len(pages), pages
    except Exception:
        # page tree count without decrypting content
        try:
            root = reader.trailer["/Root"]
            count = root["/Pages"]["/Count"]
            count = count.get_object() if hasattr(count, "get_object") else count
            return int(count), []
        except Exception:
            raise


def run_minipdf(path: str) -> dict:
    res = {
        "pages": None,
        "texts": [],
        "runs": 0,
        "runs_per_page": [],
        "drawings": 0,
        "images": 0,
        "mapped_false_runs": 0,
        "seconds": None,
        "encrypted": None,
        "needs_pass": None,
        "metadata": {},
        "page_warnings": 0,
        "error": None,
        "warnings": [],
    }
    t0 = time.perf_counter()
    try:
        doc = minipdf.open_pdf(path)
    except Exception as exc:
        res["seconds"] = time.perf_counter() - t0
        res["error"] = "%s: %s" % (type(exc).__name__, exc)
        return res
    try:
        res["encrypted"] = bool(doc.encrypted)
        res["needs_pass"] = bool(doc.needs_pass)
        res["metadata"] = dict(doc.metadata or {})
        res["warnings"] = list(doc.warnings)
        res["pages"] = doc.page_count
        for i in range(doc.page_count):
            pg = doc.page(i)
            res["texts"].append(pg.extract_text())
            res["runs"] += len(pg.runs)
            res["runs_per_page"].append(len(pg.runs))
            res["drawings"] += len(pg.drawings)
            res["images"] += len(pg.images)
            res["mapped_false_runs"] += sum(
                1 for r in pg.runs if not r.get("mapped"))
            res["page_warnings"] += len(pg.warnings)
    except Exception as exc:
        res["error"] = "%s: %s" % (type(exc).__name__, exc)
    finally:
        try:
            doc.close()
        except Exception:
            pass
    res["seconds"] = time.perf_counter() - t0
    return res


def check_quick_text(path: str) -> dict:
    """quick_text(path) must agree with page(i).extract_text()."""
    out = {"ok": None, "error": None, "pages": None}
    try:
        qt = minipdf.quick_text(path)
        doc = minipdf.open_pdf(path)
        try:
            same = len(qt) == doc.page_count and all(
                qt[i] == doc.page(i).extract_text() for i in range(doc.page_count))
            out["ok"] = bool(same)
            out["pages"] = len(qt)
        finally:
            doc.close()
    except Exception as exc:
        out["error"] = "%s: %s" % (type(exc).__name__, exc)
    return out


def run_pypdf(path: str) -> dict:
    res = {
        "pages": None,
        "plain": [],
        "layout": [],
        "texts": [],
        "runs": None,
        "drawings": None,
        "seconds": None,
        "error": None,
        "encrypted": None,
        "metadata": {},
    }
    if pypdf is None:
        res["error"] = "pypdf not installed"
        return res
    t0 = time.perf_counter()
    try:
        reader = pypdf.PdfReader(path)
        res["encrypted"] = bool(reader.is_encrypted)
        try:
            res["metadata"] = {k.lstrip("/"): v for k, v in (reader.metadata or {}).items()}
        except Exception:
            res["metadata"] = {}
        count, pages = pypdf_pages(reader)
        res["pages"] = count
        for pg in pages:
            # pypdf prints "Rotated text discovered..." on stdout; keep our
            # report clean without touching pypdf's behaviour.
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    res["plain"].append(pg.extract_text() or "")
            except Exception:
                res["plain"].append("")
            try:
                with contextlib.redirect_stdout(buf):
                    res["layout"].append(
                        pg.extract_text(extraction_mode="layout") or "")
            except Exception:
                res["layout"].append("")
    except Exception as exc:
        res["error"] = "%s: %s" % (type(exc).__name__, exc)
    res["seconds"] = time.perf_counter() - t0
    n = min(len(res["plain"]), len(res["layout"]))
    res["texts"] = res["plain"]
    return res


def compare(entry: dict) -> dict:
    path = entry["path"]
    out: dict = {"name": entry["name"], "kind": entry["kind"], "path": path}
    if not Path(path).exists():
        out["status"] = "missing"
        out["error"] = "fixture not found"
        return out

    mp = run_minipdf(path)
    py = run_pypdf(path)
    out["minipdf"] = {
        "pages": mp["pages"],
        "runs": mp["runs"],
        "runs_per_page": mp["runs_per_page"],
        "drawings": mp["drawings"],
        "images": mp["images"],
        "mapped_false_runs": mp["mapped_false_runs"],
        "seconds": round(mp["seconds"], 4) if mp["seconds"] is not None else None,
        "encrypted": mp["encrypted"],
        "needs_pass": mp["needs_pass"],
        "metadata_keys": sorted(mp["metadata"].keys()),
        "warnings": mp["warnings"][:6],
        "page_warnings": mp["page_warnings"],
        "error": mp["error"],
    }
    out["pypdf"] = {
        "pages": py["pages"],
        "seconds": round(py["seconds"], 4) if py["seconds"] is not None else None,
        "encrypted": py["encrypted"],
        "metadata_keys": sorted((py["metadata"] or {}).keys()),
        "error": py["error"],
    }

    hard_fail = []
    if mp["error"]:
        hard_fail.append("minipdf raised: %s" % mp["error"])

    qt = check_quick_text(path)
    out["quick_text"] = qt
    if qt["error"]:
        hard_fail.append("quick_text raised: %s" % qt["error"])
    elif qt["ok"] is False:
        hard_fail.append("quick_text disagrees with page().extract_text()")

    # ---- page count -------------------------------------------------
    pages_equal = None
    if py["error"]:
        out["notes"] = ["pypdf baseline unavailable: %s" % py["error"]]
    elif mp["pages"] is not None and py["pages"] is not None:
        pages_equal = mp["pages"] == py["pages"]
        if not pages_equal:
            hard_fail.append("page count mismatch minipdf=%s pypdf=%s"
                             % (mp["pages"], py["pages"]))
    out["pages_equal"] = pages_equal

    # ---- text similarity --------------------------------------------
    sims_plain = []
    sims_layout = []
    sims_best = []
    n = min(len(mp["texts"]), len(py["plain"]), len(py["layout"]))
    for i in range(n):
        a = norm(mp["texts"][i])
        b = norm(py["plain"][i])
        c = norm(py["layout"][i])
        rp = ratio(a, b)
        rl = ratio(a, c)
        sims_plain.append(rp)
        sims_layout.append(rl)
        sims_best.append(max(rp, rl))
    out["similarity"] = {
        "pages_compared": n,
        "mean_vs_plain": round(sum(sims_plain) / len(sims_plain), 4) if sims_plain else None,
        "mean_vs_layout": round(sum(sims_layout) / len(sims_layout), 4) if sims_layout else None,
        "mean_best": round(sum(sims_best) / len(sims_best), 4) if sims_best else None,
        "min_best": round(min(sims_best), 4) if sims_best else None,
        "per_page_best": [round(x, 3) for x in sims_best],
        "per_page_vs_plain": [round(x, 3) for x in sims_plain],
        "per_page_vs_layout": [round(x, 3) for x in sims_layout],
    }
    out["char_counts"] = {
        "minipdf_total": sum(len(t) for t in mp["texts"]),
        "pypdf_plain_total": sum(len(t) for t in py["plain"]),
        "pypdf_layout_total": sum(len(t) for t in py["layout"]),
    }

    # ---- per-kind acceptance ----------------------------------------
    kind = entry["kind"]
    if kind == "text":
        mean_best = out["similarity"]["mean_best"]
        if mean_best is None:
            hard_fail.append("no comparable text pages")
        elif mean_best < SIM_THRESHOLD:
            hard_fail.append("mean similarity %.3f < %.2f" % (mean_best, SIM_THRESHOLD))
        out["passed"] = not hard_fail
    elif kind == "encrypted":
        ok = mp["error"] is None and (mp["pages"] or 0) >= 1
        if mp["error"] is not None:
            hard_fail.append("encrypted file crashed minipdf")
        if not ok:
            hard_fail.append("encrypted file yielded no pages")
        if mp["encrypted"] is not True:
            hard_fail.append("encrypted flag not set")
        out["passed"] = not hard_fail
    elif kind == "scan":
        if mp["runs"] != 0:
            hard_fail.append("scan-only file produced %d text runs" % mp["runs"])
        if (mp["texts"] and sum(len(t) for t in mp["texts"]) > 8):
            hard_fail.append("scan-only file produced text")
        if mp["pages"] != 1:
            hard_fail.append("scan-only page count %s != 1" % mp["pages"])
        out["passed"] = not hard_fail
    out["failures"] = hard_fail
    out["status"] = "pass" if not hard_fail else "FAIL"
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default=None, help="write the JSON summary here")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--only", default=None, help="comma separated corpus names")
    args = ap.parse_args()

    only = set(x.strip() for x in args.only.split(",")) if args.only else None
    corpus = [c for c in CORPUS if only is None or c["name"] in only]

    summary = {
        "minipdf": minipdf.probe(),
        "pypdf_version": PYPDF_VERSION,
        "threshold": SIM_THRESHOLD,
        "results": [],
    }
    hard = []
    for entry in corpus:
        try:
            res = compare(entry)
        except Exception:
            res = {"name": entry["name"], "status": "FAIL",
                   "failures": ["harness error: " + traceback.format_exc(limit=3)]}
        summary["results"].append(res)
        if res.get("failures"):
            hard.extend("%s: %s" % (res["name"], f) for f in res["failures"])

    text_sims = [r["similarity"]["mean_best"] for r in summary["results"]
                 if r.get("kind") == "text" and r.get("similarity", {}).get("mean_best") is not None]
    summary["mean_similarity_text_pdfs"] = (
        round(sum(text_sims) / len(text_sims), 4) if text_sims else None)
    summary["hard_failures"] = hard
    summary["status"] = "pass" if not hard else "FAIL"

    if not args.quiet:
        print("=" * 78)
        print("minipdf vendor check   |   pypdf %s" % PYPDF_VERSION)
        print("=" * 78)
        for r in summary["results"]:
            if r.get("status") == "missing":
                print("%-20s MISSING %s" % (r["name"], r["path"]))
                continue
            m = r.get("minipdf", {})
            s = r.get("similarity", {})
            print("%-20s %-4s pages=%-4s runs=%-6s draw=%-5s img=%-4s "
                  "sim_plain=%-6s sim_layout=%-6s sim_best=%-6s t=%ss"
                  % (r["name"], r.get("status"), m.get("pages"), m.get("runs"),
                     m.get("drawings"), m.get("images"),
                     s.get("mean_vs_plain"), s.get("mean_vs_layout"),
                     s.get("mean_best"), m.get("seconds")))
            if m.get("error"):
                print("    minipdf error: %s" % m["error"])
            if m.get("needs_pass"):
                print("    needs_pass=True warnings=%s" % (m.get("warnings"),))
            for f in r.get("failures", []):
                print("    !! %s" % f)
        print("-" * 78)
        print("mean similarity over text-layer PDFs: %s"
              % summary["mean_similarity_text_pdfs"])
        print("status: %s" % summary["status"])
        if hard:
            print("hard failures:")
            for f in hard:
                print("  - %s" % f)

    if args.json:
        Path(args.json).write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if summary["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
