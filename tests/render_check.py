"""Capability + behaviour check for scripts/render_ocr.py.

Prints JSON for probe() and doctor(), then exercises rendering, preprocessing, OCR and
the structured-error paths.  It never claims more than the machine can do: with no
render backend it reports ``skipped_with_reason`` and still exits 0, because the
negative-path assertions remain meaningful.

Run:  PYTHONUTF8=1 python tests/render_check.py
Exit: 0 when every executed assertion passed (skips are reported), 1 otherwise.
"""

from __future__ import annotations

import json
import shutil
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve()
WORKSPACE = HERE.parents[2]
SCRIPTS = WORKSPACE / "submission" / "scripts"
TMP = WORKSPACE / "tmp" / "render_check"
FIXTURE_DIR = Path(r"D:\波尔\bohrium\reading-10")
FIXTURES = {"scan-only.pdf": FIXTURE_DIR / "dev-tests" / "fixtures" / "scan-only.pdf",
            "bert-acl.pdf": FIXTURE_DIR / "papers" / "bert-acl.pdf"}

sys.dont_write_bytecode = True  # never leave __pycache__ inside the shipped Skill package
sys.path.insert(0, str(SCRIPTS))
import render_ocr as R  # noqa: E402

try:
    from PIL import Image
except Exception:  # pragma: no cover - environment dependent
    Image = None

PASS, FAIL, SKIP = "pass", "fail", "skip"
RESULTS: list[dict] = []
SKIPPED: list[dict] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    RESULTS.append({"check": name, "status": PASS if condition else FAIL, "detail": detail})
    return bool(condition)


def skip(name: str, reason: str) -> None:
    RESULTS.append({"check": name, "status": SKIP, "detail": reason})
    SKIPPED.append({"check": name, "reason": reason})


def ink_ratio(path: Path) -> float | None:
    """Fraction of dark pixels; None when Pillow cannot decode the image."""
    if Image is None:
        return None
    try:
        with Image.open(path) as handle:
            grey = handle.convert("L")
            grey.thumbnail((600, 600))
            pixels = list(getattr(grey, "get_flattened_data", grey.getdata)())
        return round(sum(1 for value in pixels if value < 200) / max(1, len(pixels)), 4)
    except Exception:
        return None


def render_dims(path: Path) -> tuple[int | None, int | None]:
    try:
        with path.open("rb") as handle:
            head = handle.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            import struct

            return struct.unpack(">II", head[16:24])
    except OSError:
        pass
    return None, None


RENDER_KEYS = {"pdf_page", "path", "dpi", "backend", "width", "height", "bytes", "ok", "error"}
OCR_KEYS = {"ok", "engine", "text", "confidence", "words", "error", "timed_out"}
PRE_KEYS = {"ok", "steps", "angle", "rotated", "width", "height"}
PDF_OCR_KEYS = {"pdf_page", "ok", "engine", "render_backend", "dpi", "text", "confidence", "preprocess", "error",
                "needs_review", "method"}


def exercise_probe_and_doctor() -> dict:
    probed = R.probe()
    doc = R.doctor()
    check("probe: render keys", all(k in probed["render"] for k in
                                    ("fitz", "pypdfium2", "pdftoppm", "mutool", "gs", "winrt")))
    check("probe: ocr keys", all(k in probed["ocr"] for k in
                                 ("tesseract", "rapidocr", "easyocr", "pytesseract", "ocrmypdf")))
    check("probe: backend entry shape", all(set(entry) >= {"available", "version", "reason"}
                                            for group in ("render", "ocr") for entry in probed[group].values()))
    check("probe: python/pil fields", isinstance(probed["python"], str) and "remediation" in probed)
    check("probe: chosen flags agree", (probed["chosen_render"] is None) == (R.select_render("auto")[0] is None)
          and (probed["chosen_ocr"] is None) == (R.select_ocr("auto")[0] is None))
    check("doctor: summary present", bool(doc.get("summary")) and "remediation" in doc)
    return probed


def exercise_negative(probed: dict) -> None:
    pdf = next((p for p in FIXTURES.values() if p.is_file()), None)
    missing = WORKSPACE / "tmp" / "render_check" / "does-not-exist.pdf"

    results = R.render_pages(missing, [1], TMP / "neg")
    check("neg: missing pdf raises no exception", isinstance(results, list) and len(results) == 1)
    check("neg: missing pdf structured error", results[0]["ok"] is False and bool(results[0]["error"])
          and set(results[0]) >= RENDER_KEYS)

    target = pdf or missing
    empty = R.render_pages(target, [], TMP / "neg")
    check("neg: zero pages -> one structured error entry", len(empty) == 1 and empty[0]["ok"] is False
          and bool(empty[0]["error"]))

    if pdf:
        over = R.render_pages(pdf, [99], TMP / "neg")
        check("neg: out-of-range page -> structured error", len(over) == 1 and over[0]["ok"] is False
              and bool(over[0]["error"]))
        if probed["chosen_render"] is not None:
            check("neg: out-of-range page names the range", "out of range" in (over[0]["error"] or ""),
                  over[0]["error"] or "")
        else:
            skip("neg: out-of-range page names the range",
                 "no render backend available, so the page range cannot be resolved on this machine")
        bogus = R.render_pages(pdf, [1], TMP / "neg", backend="not-a-backend")
        check("neg: bogus render backend reported", len(bogus) == 1 and bogus[0]["ok"] is False
              and "unknown render backend" in (bogus[0]["error"] or ""))
    else:
        skip("neg: page out of range", "no fixture PDF available on this machine")

    ocr_missing = R.ocr_image(TMP / "no-such-image.png")
    check("neg: ocr on missing image structured error", ocr_missing["ok"] is False and bool(ocr_missing["error"])
          and set(ocr_missing) >= OCR_KEYS)
    pre_missing = R.preprocess_image(TMP / "no-such-image.png", TMP / "out.png")
    check("neg: preprocess on missing image structured error", pre_missing["ok"] is False and set(pre_missing) >= PRE_KEYS)
    bogus_ocr = R.ocr_image(TMP / "no-such-image.png", backend="not-an-engine")
    check("neg: bogus ocr backend reported", bogus_ocr["ok"] is False and bool(bogus_ocr["error"]))


def exercise_render(probed: dict) -> dict[str, Path]:
    ok_images: dict[str, Path] = {}
    chosen = probed["chosen_render"]
    if chosen is None:
        skip("render: rasterise fixtures",
             "no render backend available (install pymupdf / pypdfium2 / poppler / mupdf / ghostscript, or run on "
             "Windows with PowerShell 5.1 for the WinRT helper)")
        return ok_images
    for name, pdf in FIXTURES.items():
        if not pdf.is_file():
            skip(f"render: {name}", f"fixture not present: {pdf}")
            continue
        out = TMP / name.replace(".pdf", "")
        try:
            pages = R.render_pages(pdf, [1, 2], out, dpi=200, backend="auto")
        except Exception:
            check(f"render: {name} raises no exception", False, traceback.format_exc()[-300:])
            continue
        check(f"render: {name} returns one entry per requested page", len(pages) == 2)
        check(f"render: {name} entry shape", all(set(entry) >= RENDER_KEYS for entry in pages))
        good = [entry for entry in pages if entry["ok"]]
        check(f"render: {name} produced at least one page", bool(good),
              "; ".join(f"page {e['pdf_page']}: {e['error']}" for e in pages if not e["ok"]))
        for entry in good:
            path = Path(entry["path"])
            ratio = ink_ratio(path)
            width, height = render_dims(path)
            check(f"render: {name} p{entry['pdf_page']} file exists non-empty",
                  path.is_file() and entry["bytes"] > 1000, f"{entry['bytes']} bytes")
            check(f"render: {name} p{entry['pdf_page']} png dimensions", bool(width and height and width > 200),
                  f"{width}x{height}")
            check(f"render: {name} p{entry['pdf_page']} not blank", bool(ratio and ratio > 0.002),
                  f"ink_ratio={ratio}")
            ok_images.setdefault(name, path)
        bad = [e for e in pages if not e["ok"]]
        if bad:
            expected = all(("out of range" in (e["error"] or "")) for e in bad)
            check(f"render: {name} unrendered pages explained", expected,
                  "; ".join(e["error"] or "" for e in bad))
    return ok_images


def exercise_preprocess(images: dict[str, Path], probed: dict) -> dict[str, Path]:
    prepared: dict[str, Path] = {}
    if not images:
        skip("preprocess: fixtures", "no rendered page available")
        return prepared
    if probed["pil"] is None:
        skip("preprocess: fixtures", "Pillow missing; preprocess_image must report ok=False with a reason")
        return prepared
    # graceful degradation: with Pillow unavailable the report must say so, never pretend
    original = R._has_module
    R._has_module = lambda name: False if name == "PIL" else original(name)
    try:
        degraded = R.preprocess_image(next(iter(images.values())), TMP / "no_pillow.png")
        check("preprocess: degrades without Pillow", degraded["ok"] is False and "Pillow" in (degraded.get("error") or ""),
              json.dumps(degraded, ensure_ascii=False)[:200])
    finally:
        R._has_module = original
    for name, image in images.items():
        target = TMP / "preprocessed" / (name.replace(".pdf", "") + ".png")
        report = R.preprocess_image(image, target, upscale_min_dpi=200)
        check(f"preprocess: {name} ok", bool(report.get("ok")), json.dumps(report, ensure_ascii=False)[:300])
        check(f"preprocess: {name} keys + steps", set(report) >= PRE_KEYS and bool(report["steps"]))
        check(f"preprocess: {name} output written", target.is_file() and report["width"] > 0 and report["height"] > 0,
              f"{report.get('width')}x{report.get('height')}")
        if report.get("ok"):
            prepared[name] = target
    return prepared


def exercise_ocr(images: dict[str, Path], prepared: dict[str, Path], probed: dict) -> None:
    if probed["chosen_ocr"] is None:
        skip("ocr: read rendered pages",
             "no OCR engine available (install tesseract / rapidocr / easyocr; on Windows the WinRT helper "
             "provides Windows.Media.Ocr)")
        return
    if not images:
        skip("ocr: read rendered pages", "no rendered page available")
        return
    for name, image in images.items():
        source = prepared.get(name, image)
        result = R.ocr_image(source, backend="auto", lang="auto")
        check(f"ocr: {name} entry shape", set(result) >= OCR_KEYS)
        check(f"ocr: {name} no exception + engine named", result["ok"] is True and bool(result["engine"]),
              json.dumps({k: v for k, v in result.items() if k != "words"}, ensure_ascii=False)[:300])
        check(f"ocr: {name} text non-empty", len(result["text"].strip()) > 0)
        if name == "bert-acl.pdf":
            check("ocr: text page yields >0 chars (required assertion)", len(result["text"].strip()) > 0,
                  f"{len(result['text'])} chars")
        if result["words"]:
            first = result["words"][0]
            check(f"ocr: {name} word boxes", {"text", "x0", "y0", "x1", "y1", "conf"} <= set(first))
    # language fallback must be reported rather than silently swapped
    plan_lang, fallback, note = R._tess_lang_plan("chi_sim", ["eng"])
    check("ocr: language fallback reported", plan_lang == "eng" and fallback is True, note)


def exercise_cli_shapes(images: dict[str, Path]) -> None:
    """poppler / mupdf / ghostscript cannot run here, so their call shapes are stubbed.

    The evaluation image is Linux and will most likely render with pdftoppm or PyMuPDF; this
    check proves the argument lists, the single-file output naming and the ok/error handling
    are right without pretending a real rasterisation happened.
    """
    pdf = FIXTURES["bert-acl.pdf"]
    if not pdf.is_file():
        skip("cli shapes: pdftoppm/mutool/gs", f"fixture not present: {pdf}")
        return
    out = TMP / "cli_shapes"
    out.mkdir(parents=True, exist_ok=True)
    stamp = images.get("bert-acl.pdf") or images.get("scan-only.pdf")
    if stamp is not None:
        shutil.copyfile(stamp, out / "stamp.png")
    elif Image is not None:
        Image.new("L", (400, 400), 255).save(out / "stamp.png")
    else:
        skip("cli shapes: pdftoppm/mutool/gs", "no PNG available to stub the renderer output with")
        return

    seen: list[list[str]] = []
    real_which, real_run = R._which, R._run

    def fake_which(command: str) -> str | None:
        return f"/usr/bin/{command}" if command in ("pdftoppm", "mutool", "gs") else real_which(command)

    def fake_run(cmd, timeout=120, **kwargs) -> dict:
        seen.append([str(part) for part in cmd])
        if cmd[0].endswith("pdftoppm"):
            target = Path(cmd[-1]).with_suffix(".png")
        elif cmd[0].endswith("mutool"):
            target = Path(cmd[3])
        else:
            target = next((Path(str(p).split("=", 1)[1]) for p in cmd if str(p).startswith("-sOutputFile=")), None)
        if target is not None:
            shutil.copyfile(out / "stamp.png", target)
        return {"cmd": [str(p) for p in cmd], "rc": 0, "stdout": "", "stderr": "", "timed_out": False, "error": None}

    try:
        R._which, R._run = fake_which, fake_run
        for name in ("pdftoppm", "mutool", "gs"):
            items = R._render_cli(name, pdf, [1], out, 200.0, 30, {})
            check(f"cli shapes: {name} -> one ok entry", len(items) == 1 and items[0]["ok"] is True
                  and str(items[0]["path"]).endswith("page_0001.png"),
                  json.dumps([{k: str(v) for k, v in item.items()} for item in items])[:200])
    finally:
        R._which, R._run = real_which, real_run

    joined = [" ".join(cmd) for cmd in seen]
    check("cli shapes: pdftoppm -f/-l/-r/-singlefile/-png", any("-f 1 -l 1 -r 200 -singlefile -png" in line for line in joined),
          json.dumps(joined, ensure_ascii=False)[:300])
    check("cli shapes: mutool draw -o <png> -r", any(" draw -o " in line and " -r 200 " in line for line in joined))
    check("cli shapes: gs png16m + -sOutputFile + page range",
          any("-sDEVICE=png16m" in line and "-sOutputFile=" in line and "-dFirstPage=1" in line for line in joined))
    check("cli shapes: argument lists only, PDF passed as a bare argument",
          all(isinstance(cmd, list) and str(pdf) in cmd for cmd in seen), json.dumps(seen, ensure_ascii=False)[:300])


def exercise_ocr_pdf(images: dict[str, Path], probed: dict) -> None:
    if probed["chosen_render"] is None or probed["chosen_ocr"] is None:
        skip("ocr_pdf: end-to-end", "needs both a render backend and an OCR backend")
        return
    pdf = FIXTURES["bert-acl.pdf"]
    if not pdf.is_file():
        skip("ocr_pdf: end-to-end", f"fixture not present: {pdf}")
        return
    pages = R.ocr_pdf(pdf, [1], TMP / "ocr_pdf", dpi=200, lang="auto", backend="auto")
    check("ocr_pdf: one entry per page", len(pages) == 1)
    check("ocr_pdf: entry shape", all(set(entry) >= PDF_OCR_KEYS for entry in pages))
    entry = pages[0]
    check("ocr_pdf: needs_review always true", entry["needs_review"] is True)
    check("ocr_pdf: method records engine and dpi", entry["method"].startswith("ocr:") and entry["method"].endswith("dpi"),
          entry["method"])
    check("ocr_pdf: text page read", entry["ok"] is True and len(entry["text"].strip()) > 0)
    check("ocr_pdf: preprocess reported", isinstance(entry["preprocess"], dict) and "steps" in entry["preprocess"])


def main() -> int:
    TMP.mkdir(parents=True, exist_ok=True)
    probed = exercise_probe_and_doctor()
    print("=== probe() ===")
    print(json.dumps(probed, ensure_ascii=False, indent=2))
    print("=== doctor() ===")
    print(json.dumps(R.doctor(), ensure_ascii=False, indent=2))

    images = exercise_render(probed)
    prepared = exercise_preprocess(images, probed)
    exercise_ocr(images, prepared, probed)
    exercise_cli_shapes(images)
    exercise_ocr_pdf(images, probed)
    exercise_negative(probed)

    failures = [item for item in RESULTS if item["status"] == FAIL]
    summary = {
        "module": str(SCRIPTS / "render_ocr.py"),
        "helper": str(SCRIPTS / "winrt_pdf.ps1"),
        "tmp_dir": str(TMP),
        "checks_total": len(RESULTS),
        "passed": sum(1 for item in RESULTS if item["status"] == PASS),
        "failed": len(failures),
        "skipped": len(SKIPPED),
        "skipped_with_reason": SKIPPED,
        "failures": failures,
        "results": RESULTS,
        "verdict": "success" if not failures else "failed",
    }
    print("=== render_check summary ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
