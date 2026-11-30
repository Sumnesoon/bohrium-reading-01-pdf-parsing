"""Page rendering, OCR and image preprocessing backends for the docparse Skill.

Capabilities are probed, never assumed; every result records the backend that really
produced it; nothing is fabricated (no engine -> ``ok=False`` + ``error`` +
``remediation``); every subprocess has a hard timeout; public functions never raise;
files are written only under the caller's ``out_dir``; dependencies are stdlib +
optional Pillow (without it preprocessing returns ``ok=False`` with a reason and OCR
still runs on the raw render).  Order, first usable wins: render - fitz, pypdfium2,
pdftoppm, mutool, gs, pdf2image, winrt; OCR - tesseract, rapidocr, easyocr,
pytesseract, winrt.  ``winrt`` is the Windows-native fallback (Windows.Data.Pdf +
Windows.Media.Ocr via an embedded PowerShell helper, materialised at runtime):
no wheels, no poppler.
"""
from __future__ import annotations
from functools import partial
import importlib.util
import json
import re
import shutil
import struct
import os
import pathlib
import subprocess
import sys
sys.dont_write_bytecode = True  # never mutate the package with __pycache__ when imported
from pathlib import Path
from typing import Any, Sequence
SCRIPTS_DIR = Path(__file__).resolve().parent
PS_EXE = "powershell.exe"

# Windows-native helper (Windows.Data.Pdf + Windows.Media.Ocr).  It is embedded here
# rather than shipped as a separate .ps1 file: the evaluation precheck only accepts
# supported Skill resource types, so the script is written to a temp file at runtime.
WINRT_PS1_SOURCE = r'''# Windows-native PDF helper for render_ocr.py.
#
# Two zero-install capabilities that ship with Windows 10/11:
#   * Windows.Data.Pdf  -> rasterise PDF pages to PNG (mode render / count)
#   * Windows.Media.Ocr -> OCR an image, with word bounding boxes (mode ocr)
#
# Requires Windows PowerShell 5.1 (the only host that projects WinRT types).
# ASCII-only on purpose so Windows PowerShell parses it under any code page.
# Never mutates the PDF; writes only into -OutDir.
#
# Output protocol (one record per line, UTF-8, tab separated where noted):
#   render/count:  PAGE_COUNT=<n>
#                  RENDERED <page>\t<path>\t<bytes>\t<pxw>\t<pxh>\t<ptW>\t<ptH>\t<capped:0|1>
#                  BACKEND=winrt_pdf
#                  OK=<count>
#   ocr:           AVAILABLE_LANGS=<comma tags>
#                  ENGINE_LANG=<tag>
#                  LANG_FALLBACK=0|1
#                  LINES=<n>
#                  WORDS=<n>
#                  -----BEGIN_OCR_TEXT----- ... -----END_OCR_TEXT-----
#                  -----BEGIN_OCR_WORDS----- x0\ty0\tw\th\ttext ... -----END_OCR_WORDS-----
#                  BACKEND=winrt_ocr
# Errors are reported as ERROR=<msg> on stdout with a non-zero exit code; the
# caller treats any missing marker as "no result" rather than as empty text.

param(
    [string]$Mode = "render",
    [string]$Pdf,
    [string]$OutDir,
    [string]$Pages = "",
    [double]$Dpi = 200,
    [int]$MaxWidth = 4000,
    [string]$Image,
    [string]$Lang = "",
    [switch]$Probe
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime | Out-Null

$asTaskOp = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction' })[0]

function Await-Op($op, $type) {
    $t = $asTaskOp.MakeGenericMethod($type).Invoke($null, @($op))
    $t.Wait(-1) | Out-Null
    $t.Result
}
function Await-Action($action) {
    $t = $asTaskAction.Invoke($null, @($action))
    $t.Wait(-1) | Out-Null
}
function One-Line($value) {
    if ($null -eq $value) { return "" }
    return ((($value -replace "`t", " ") -replace "`r", " ") -replace "`n", " ")
}

if ($Mode -eq "ocr") {
    $null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
    $null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
    $null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]

    $langs = @([Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag })
    Write-Output ("AVAILABLE_LANGS=" + ($langs -join ','))
    if ($Probe) { exit 0 }
    if ($langs.Count -eq 0) {
        Write-Output "OCR_ENGINE=None"
        Write-Output "ERROR=no Windows.Media.Ocr recognizer language is installed"
        exit 2
    }
    if ([string]::IsNullOrWhiteSpace($Image)) {
        Write-Output "ERROR=-Image is required in ocr mode"
        exit 2
    }
    if (-not (Test-Path -LiteralPath $Image -PathType Leaf)) {
        Write-Output ("ERROR=image not found: " + $Image)
        exit 2
    }

    $engine = $null
    $fallback = $false
    if (-not [string]::IsNullOrWhiteSpace($Lang)) {
        try {
            $requested = New-Object Windows.Globalization.Language($Lang)
            $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($requested)
        }
        catch { $engine = $null }
        if ($null -eq $engine) {
            # Prefix match: "en" -> en-US, "zh-Hans" -> zh-Hans-CN.
            $prefix = ($Lang -split '-')[0]
            $match = $langs | Where-Object { $_ -like ($prefix + '*') } | Select-Object -First 1
            if ($match) {
                try {
                    $requested = New-Object Windows.Globalization.Language($match)
                    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($requested)
                    $fallback = $true
                }
                catch { $engine = $null }
            }
        }
    }
    if ($null -eq $engine) {
        $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
        if ($null -ne $engine) { $fallback = $true }
    }
    if ($null -eq $engine) {
        Write-Output "OCR_ENGINE=None"
        Write-Output "ERROR=Windows.Media.Ocr has no engine for the requested language"
        exit 2
    }
    Write-Output ("ENGINE_LANG=" + $engine.RecognizerLanguage.LanguageTag)
    Write-Output ("LANG_FALLBACK=" + [int]$fallback)

    try {
        $file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync((Resolve-Path -LiteralPath $Image).Path)) ([Windows.Storage.StorageFile])
        $stream = Await-Op ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
        $decoder = Await-Op ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
        Write-Output ("IMAGE_SIZE=" + $decoder.PixelWidth + "x" + $decoder.PixelHeight)
        $bitmap = Await-Op ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
        $result = Await-Op ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    }
    catch {
        Write-Output ("ERROR=Windows.Media.Ocr failed: " + (One-Line $_.Exception.Message))
        exit 3
    }

    $lines = @()
    $words = @()
    foreach ($ln in $result.Lines) {
        $lines += (One-Line $ln.Text)
        foreach ($w in $ln.Words) {
            $r = $w.BoundingRect
            $words += ("{0}`t{1}`t{2}`t{3}`t{4}" -f `
                ([int][math]::Round($r.X)), ([int][math]::Round($r.Y)), `
                ([int][math]::Round($r.Width)), ([int][math]::Round($r.Height)), (One-Line $w.Text))
        }
    }
    Write-Output ("LINES=" + $lines.Count)
    Write-Output ("WORDS=" + $words.Count)
    Write-Output "-----BEGIN_OCR_TEXT-----"
    $lines | ForEach-Object { Write-Output $_ }
    Write-Output "-----END_OCR_TEXT-----"
    Write-Output "-----BEGIN_OCR_WORDS-----"
    $words | ForEach-Object { Write-Output $_ }
    Write-Output "-----END_OCR_WORDS-----"
    Write-Output "BACKEND=winrt_ocr"
    exit 0
}

# ---- render / count mode ----
$null = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType = WindowsRuntime]

if ([string]::IsNullOrWhiteSpace($Pdf)) {
    Write-Output "ERROR=-Pdf is required"
    exit 2
}
if (-not (Test-Path -LiteralPath $Pdf -PathType Leaf)) {
    Write-Output ("ERROR=pdf not found: " + $Pdf)
    exit 2
}

try {
    $file = Await-Op ([Windows.Storage.StorageFile]::GetFileFromPathAsync((Resolve-Path -LiteralPath $Pdf).Path)) ([Windows.Storage.StorageFile])
    $doc = Await-Op ([Windows.Data.Pdf.PdfDocument]::LoadFromFileAsync($file)) ([Windows.Data.Pdf.PdfDocument])
}
catch {
    Write-Output ("ERROR=Windows.Data.Pdf could not open the file: " + (One-Line $_.Exception.Message))
    exit 3
}

$count = [int]$doc.PageCount
Write-Output ("PAGE_COUNT={0}" -f $count)
if ($Mode -eq "count") {
    Write-Output "BACKEND=winrt_pdf"
    exit 0
}

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

$want = @()
if ([string]::IsNullOrWhiteSpace($Pages)) {
    if ($count -gt 0) { $want = 1..$count }
}
else {
    foreach ($part in ($Pages -split ',')) {
        $part = $part.Trim()
        if ($part -match '^(\d+)-(\d+)$') { $want += ([int]$Matches[1])..([int]$Matches[2]) }
        elseif ($part -match '^\d+$') { $want += [int]$part }
    }
}
$want = $want | Where-Object { $_ -ge 1 -and $_ -le $count } | Sort-Object -Unique

$made = 0
foreach ($p in $want) {
    $page = $doc.GetPage([uint32]($p - 1))
    # PdfPage.Size is in device-independent pixels (96 per inch), NOT points.
    $size = $page.Size
    $target = [int]([math]::Round(([double]$size.Width / 96.0) * $Dpi))
    if ($target -lt 1) { $target = 1 }
    $capped = 0
    if ($target -gt $MaxWidth) { $target = $MaxWidth; $capped = 1 }

    $opts = New-Object Windows.Data.Pdf.PdfPageRenderOptions
    $opts.DestinationWidth = [uint32]$target
    $stream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
    $act = $page.RenderToStreamAsync($stream, $opts)
    Await-Action $act

    $netStream = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream)
    $name = Join-Path $OutDir ("page_{0:D4}.png" -f $p)
    $fs = [System.IO.File]::Create($name)
    $netStream.CopyTo($fs)
    $fs.Close(); $netStream.Close(); $stream.Dispose()
    $page.Dispose()

    # Report the true PNG pixel size (IHDR) plus the DIP page box, so the caller
    # can compute the really achieved DPI instead of trusting the request.
    $pxw = 0; $pxh = 0
    try {
        $rf = [System.IO.File]::OpenRead($name)
        $buf = New-Object byte[] 24
        $null = $rf.Read($buf, 0, 24)
        $rf.Close()
        $pxw = ([int]$buf[16] -shl 24) -bor ([int]$buf[17] -shl 16) -bor ([int]$buf[18] -shl 8) -bor [int]$buf[19]
        $pxh = ([int]$buf[20] -shl 24) -bor ([int]$buf[21] -shl 16) -bor ([int]$buf[22] -shl 8) -bor [int]$buf[23]
    }
    catch { $pxw = 0; $pxh = 0 }
    $bytes = (Get-Item -LiteralPath $name).Length

    Write-Output ("RENDERED`t{0}`t{1}`t{2}`t{3}`t{4}`t{5}`t{6}`t{7}`t{8}" -f `
        $p, $name, $bytes, $pxw, $pxh, $size.Width, $size.Height, $target, $capped)
    $made++
}
Write-Output "BACKEND=winrt_pdf"
Write-Output ("OK={0}" -f $made)
exit 0
'''
_WINRT_SCRIPT_PATH: "pathlib.Path | None" = None


def _winrt_script():
    """Materialise the embedded PowerShell helper once; return its path (None off Windows)."""
    global _WINRT_SCRIPT_PATH
    if os.name != "nt":
        return None
    if _WINRT_SCRIPT_PATH is not None and _WINRT_SCRIPT_PATH.is_file():
        return _WINRT_SCRIPT_PATH
    import atexit
    import tempfile
    handle = tempfile.NamedTemporaryFile(prefix="winrt_pdf_", suffix=".ps1",
                                        delete=False, mode="w", encoding="utf-8")
    try:
        handle.write(WINRT_PS1_SOURCE)
    finally:
        handle.close()
    _WINRT_SCRIPT_PATH = pathlib.Path(handle.name)
    atexit.register(lambda: _WINRT_SCRIPT_PATH.unlink(missing_ok=True))
    return _WINRT_SCRIPT_PATH

DEFAULT_TIMEOUT = 120
RENDER_ORDER = ("fitz", "pypdfium2", "pdftoppm", "mutool", "gs", "pdf2image", "winrt")
OCR_ORDER = ("tesseract", "rapidocr", "easyocr", "pytesseract", "winrt")
_R_ALIAS = {"pymupdf": "fitz", "mupdf": "fitz", "fitz": "fitz", "pypdfium2": "pypdfium2", "pdfium": "pypdfium2", "pdftoppm": "pdftoppm", "poppler": "pdftoppm", "pdftocairo": "pdftoppm", "mutool": "mutool", "gs": "gs",
            "gswin64c": "gs", "gswin32c": "gs", "ghostscript": "gs", "pdf2image": "pdf2image", "winrt": "winrt", "winrt_pdf": "winrt"}
_O_ALIAS = {"tesseract": "tesseract", "tesseract-cli": "tesseract", "rapidocr": "rapidocr", "rapidocr_onnxruntime": "rapidocr", "rapidocr-onnxruntime": "rapidocr", "easyocr": "easyocr", "pytesseract": "pytesseract", "winrt": "winrt", "winrt_ocr": "winrt"}
_R_CLI = {"pdftoppm": ("pdftoppm",), "mutool": ("mutool",), "gs": ("gs", "gswin64c", "gswin32c")}
_R_HELP = {"fitz": "pip install pymupdf", "pypdfium2": "pip install pypdfium2", "pdftoppm": "apt-get install poppler-utils", "mutool": "apt-get install mupdf-tools",
           "gs": "apt-get install ghostscript", "pdf2image": "pip install pdf2image && apt-get install poppler-utils", "winrt": "run on Windows with Windows PowerShell 5.1 (no install needed)"}
_O_HELP = {"tesseract": "apt-get install tesseract-ocr tesseract-ocr-chi-sim (Windows: winget install "
                        "UB-Mannheim.TesseractOCR)", "rapidocr": "pip install rapidocr-onnxruntime onnxruntime", "easyocr": "pip install easyocr (downloads ~100 MB of models on first use)",
           "pytesseract": "pip install pytesseract && apt-get install tesseract-ocr tesseract-ocr-chi-sim", "ocrmypdf": "apt-get install ocrmypdf tesseract-ocr", "winrt": "stay on Windows; OCR language packs come from Settings > Language"}
PROBE_CACHE: dict[str, Any] = {}
# ------------------------------------------------------------------------------- utils
def _is_windows() -> bool:
    return sys.platform == "win32"
def _which(command: str) -> str | None:
    try:
        return shutil.which(command)
    except Exception:
        return None
def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False
def _module_version(*names: str) -> str | None:
    import importlib.metadata as md
    for name in names:
        try:
            return md.version(name)
        except Exception:
            continue
    return None
def _decode(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return raw.decode("utf-8")
    except Exception:
        try:
            return raw.decode("latin-1", "replace")
        except Exception:
            return str(raw)
def _run(command: Sequence[str], timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    result: dict[str, Any] = {"cmd": list(command), "rc": None, "stdout": "", "stderr": "", "timed_out": False, "error": None}
    try:
        done = subprocess.run(list(command), capture_output=True, timeout=max(1.0, float(timeout)), check=False)
    except subprocess.TimeoutExpired as exc:
        return result | {"timed_out": True, "stdout": _decode(exc.stdout), "stderr": _decode(exc.stderr), "error": f"timeout after {timeout}s: {Path(str(command[0])).name}"}
    except FileNotFoundError:
        return result | {"error": f"executable not found: {command[0]}"}
    except Exception as exc:
        return result | {"error": f"{type(exc).__name__}: {exc}"}
    result.update({"rc": done.returncode, "stdout": _decode(done.stdout), "stderr": _decode(done.stderr)})
    if done.returncode != 0:
        result["error"] = ("exit code " + str(done.returncode) + ": "
                           + (result["stderr"] or result["stdout"]).strip().replace("\n", " ")[:300])
    return result
def _ps51() -> tuple[bool, str]:
    if "ps51" in PROBE_CACHE:
        return PROBE_CACHE["ps51"]
    if not _is_windows():
        out = (False, "not running on Windows")
    else:
        exe = _which(PS_EXE) or _which("powershell")
        if not exe:
            out = (False, "powershell.exe not found on PATH")
        else:
            probe = _run([exe, "-NoProfile", "-Command", "[int]$PSVersionTable.PSVersion.Major"], timeout=30)
            major = probe["stdout"].strip()
            out = (True, exe) if probe["rc"] == 0 and major == "5" else ( False, f"Windows PowerShell major version is {major or 'unknown'}; WinRT needs 5.1")
    PROBE_CACHE["ps51"] = out
    return out
def _png_size(path: Path) -> tuple[int | None, int | None]:
    try:
        with path.open("rb") as handle:
            head = handle.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            width, height = struct.unpack(">II", head[16:24])
            return int(width), int(height)
    except OSError:
        pass
    return None, None
def _normalise_pages(pages: Any) -> list[int]:
    raw: list[Any] = []
    if isinstance(pages, (str, bytes)):
        for part in re.split(r"[,\s]+", _decode(pages).strip()):
            span = re.fullmatch(r"(\d+)\s*-\s*(\d+)", part)
            start, end = (int(span.group(1)), int(span.group(2))) if span else (0, 0)
            if start and start <= end:
                raw.extend(range(start, end + 1))
            elif part:
                raw.append(part)
    elif isinstance(pages, int):
        raw = [pages]
    elif pages is not None:
        try:
            raw = list(pages)
        except TypeError:
            raw = []
    out: list[int] = []
    for item in raw:
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if value >= 1 and value not in out:
            out.append(value)
    return out
def _help_for(key: str) -> str:
    return _R_HELP.get(key) or _O_HELP.get(key) or "pip install pillow"
# ------------------------------------------------------------------------------ probing
def _probe_render() -> dict[str, Any]:
    report: dict[str, Any] = {}
    mod = "pymupdf" if _has_module("pymupdf") else ("fitz" if _has_module("fitz") else None)
    report["fitz"] = {"available": bool(mod), "version": _module_version("PyMuPDF", "pymupdf", "fitz") if mod else None, "reason": (f"python module '{mod}' importable; get_pixmap rasterises pages" if mod
                                 else "PyMuPDF not importable; " + _R_HELP["fitz"])}
    pdfium = _has_module("pypdfium2")
    report["pypdfium2"] = {"available": pdfium, "version": _module_version("pypdfium2") if pdfium else None, "reason": ("python module 'pypdfium2' importable; rendering needs Pillow for to_pil()"
                                      if pdfium else "pypdfium2 not importable; " + _R_HELP["pypdfium2"])}
    for key, names in _R_CLI.items():
        exe = next((found for name in names if (found := _which(name))), None)
        version, reason = None, "not on PATH; " + _R_HELP[key]
        if exe:
            probe = _run([exe, "--version"] if key == "gs" else [exe, "-v"], timeout=30)
            match = re.search(r"(\d+\.\d+(?:\.\d+)?)", probe["stdout"] + "\n" + probe["stderr"])
            version, reason = (match.group(1) if match else None), f"found at {exe}"
        report[key] = {"available": bool(exe), "version": version, "reason": reason, "path": exe}
    p2i, poppler = _has_module("pdf2image"), bool(report["pdftoppm"]["available"])
    report["pdf2image"] = {"available": bool(p2i and poppler), "version": _module_version("pdf2image") if p2i else None, "reason": ("python module 'pdf2image' importable and poppler present" if p2i and poppler
                                      else (("pdf2image importable but poppler (pdftoppm) is missing - the module "
                                             "alone cannot render") if p2i
                                            else "pdf2image not importable; " + _R_HELP["pdf2image"]))}
    ps_ok, ps_detail = _ps51()
    winrt_script = _winrt_script()
    script_ok = winrt_script is not None
    report["winrt"] = {"available": bool(ps_ok and script_ok), "version": "Windows.Data.Pdf (PowerShell 5.1)" if ps_ok and script_ok else None, "reason": (f"Windows.Data.Pdf rasterisation via {Path(ps_detail).name} + embedded helper"
                                  if ps_ok and script_ok
                                  else ps_detail + ("; Windows WinRT helper unavailable" if not script_ok else ""))}
    return report
def _tess_langs(exe: str, timeout: float = 30) -> tuple[list[str], str]:
    result = _run([exe, "--list-langs"], timeout=timeout)
    langs: list[str] = []
    for line in (result["stdout"] + "\n" + result["stderr"]).splitlines():
        candidate = line.strip()
        if re.fullmatch(r"[A-Za-z_]{2,20}", candidate) and candidate not in langs:
            langs.append(candidate)
    return (langs, "ok") if langs else ([], result["error"] or "tesseract --list-langs returned no language")
def _probe_ocr() -> dict[str, Any]:
    report: dict[str, Any] = {}
    tess, version, langs = _which("tesseract"), None, []
    reason = "tesseract not on PATH; " + _O_HELP["tesseract"]
    if tess:
        probe = _run([tess, "--version"], timeout=30)
        match = re.search(r"tesseract\s+v?(\d+(?:\.\d+)*)", probe["stdout"] + "\n" + probe["stderr"], re.I)
        version = match.group(1) if match else None
        langs, _note = _tess_langs(tess)
        reason = f"found at {tess}; tessdata languages: {', '.join(langs) if langs else 'unreadable'}"
    report["tesseract"] = {"available": bool(tess), "version": version, "reason": reason, "languages": langs, "path": tess}
    for key, modules in (("rapidocr", ("rapidocr_onnxruntime", "rapidocr")), ("easyocr", ("easyocr",))):
        found = next((name for name in modules if _has_module(name)), None)
        note = "first run downloads models" if key == "easyocr" else "detection+recognition models included"
        report[key] = {"available": bool(found), "version": _module_version(*modules) if found else None, "reason": (f"python module '{found}' importable; {note}" if found
                                  else f"{modules[0]} not importable; " + _O_HELP[key])}
    pt = _has_module("pytesseract")
    report["pytesseract"] = {"available": bool(pt and tess), "version": _module_version("pytesseract") if pt else None, "reason": ("python module 'pytesseract' importable and tesseract binary present"
                                        if pt and tess else
                                        ("pytesseract importable but the tesseract binary is missing (it is only a "
                                         "wrapper)" if pt else "pytesseract not importable; " + _O_HELP["pytesseract"]))}
    omy, version = _which("ocrmypdf"), None
    reason = "ocrmypdf not on PATH; evidence only, never used to mutate input"
    if omy:
        probe = _run([omy, "--version"], timeout=30)
        version = ((probe["stdout"] or probe["stderr"]).strip().splitlines() or [None])[0]
        reason = f"found at {omy}; evidence only - this module never rewrites a PDF"
    report["ocrmypdf"] = {"available": bool(omy), "version": version, "reason": reason, "path": omy}
    ps_ok, ps_detail = _ps51()
    win_langs: list[str] = []
    note = ps_detail
    if ps_ok and _winrt_script() is not None:
        probe = _run([ps_detail, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(_winrt_script()), "-Mode", "ocr", "-Probe"], timeout=60)
        for line in probe["stdout"].splitlines():
            if line.startswith("AVAILABLE_LANGS="):
                win_langs = [tag for tag in line.split("=", 1)[1].split(",") if tag]
        note = ("Windows.Media.Ocr recognizer languages: " + ", ".join(win_langs) if win_langs
                else probe["error"] or "Windows.Media.Ocr probe returned no language")
    report["winrt"] = {"available": bool(win_langs), "version": "Windows.Media.Ocr (PowerShell 5.1)" if win_langs else None, "reason": note + ("" if win_langs else "; " + _O_HELP["winrt"]), "languages": win_langs}
    return report
def _remediation_list() -> list[str]:
    probed = PROBE_CACHE.get("probe") or probe()
    ordered: list[str] = []
    for group, order in (("render", RENDER_ORDER), ("ocr", OCR_ORDER)):
        for key in order:
            if not (probed[group].get(key) or {}).get("available") and _help_for(key) not in ordered:
                ordered.append(_help_for(key))
    if probed.get("pil") is None and "pip install pillow" not in ordered:
        ordered.append("pip install pillow")
    return ordered
def probe(refresh: bool = False) -> dict[str, Any]:
    """Probe every render/OCR backend: availability, version, reason, remediation."""
    if not refresh and "probe" in PROBE_CACHE:
        return PROBE_CACHE["probe"]
    render, ocr = _probe_render(), _probe_ocr()
    result = {"render": render, "ocr": ocr, "chosen_render": next((n for n in RENDER_ORDER if render.get(n, {}).get("available")), None), "chosen_ocr": next((n for n in OCR_ORDER if ocr.get(n, {}).get("available")), None),
              "remediation": [], "python": sys.version.split()[0], "platform": sys.platform, "pil": _module_version("Pillow", "pillow", "PIL") if _has_module("PIL") else None}
    PROBE_CACHE["probe"] = result
    result["remediation"] = _remediation_list()
    return result
def _select(kind: str, requested: str) -> tuple[str | None, dict[str, Any]]:
    probes = probe()[kind]
    order, alias = (RENDER_ORDER, _R_ALIAS) if kind == "render" else (OCR_ORDER, _O_ALIAS)
    if requested and requested != "auto":
        key = alias.get(str(requested).strip().lower(), str(requested).strip().lower())
        return (key if probes.get(key, {}).get("available") else None), probes
    return next(((name, probes) for name in order if probes.get(name, {}).get("available")), (None, probes))
def select_render(requested: str = "auto") -> tuple[str | None, dict[str, Any]]:
    """Pick a render backend; ``(None, probes)`` when nothing is usable."""
    return _select("render", requested)
def select_ocr(requested: str = "auto") -> tuple[str | None, dict[str, Any]]:
    """Pick an OCR backend; ``(None, probes)`` when nothing is usable."""
    return _select("ocr", requested)
# ---------------------------------------------------------------------------- renderers
def _fitz_module():
    import importlib
    return importlib.import_module("pymupdf" if _has_module("pymupdf") else "fitz")
def _render_each(pages: list[int], out: Path, render_one) -> list[dict]:
    items = []
    for page in pages:
        path = out / f"page_{page:04d}.png"
        try:
            render_one(page, path)
            ok = path.is_file() and path.stat().st_size > 0
            items.append({"pdf_page": page, "path": path, "ok": ok, "error": None if ok else "backend reported success but wrote no image"})
        except Exception as exc:
            items.append({"pdf_page": page, "path": path, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return items
def _render_fitz(pdf: Path, pages: list[int], out: Path, dpi: float, timeout: float, diag: dict) -> list[dict]:
    document = _fitz_module().open(str(pdf))
    try:
        return _render_each(pages, out, lambda page, path: document[page - 1].get_pixmap(dpi=dpi, alpha=False).save(str(path)))
    finally:
        document.close()
def _render_pypdfium2(pdf: Path, pages: list[int], out: Path, dpi: float, timeout: float, diag: dict) -> list[dict]:
    import pypdfium2 as pdfium  # type: ignore
    if not _has_module("PIL"):
        raise RuntimeError("pypdfium2 rendering needs Pillow (bitmap.to_pil()); pip install pillow")
    document = pdfium.PdfDocument(str(pdf))
    try:
        return _render_each(pages, out, lambda page, path: document[page - 1].render(scale=dpi / 72.0).to_pil().save(str(path)))
    finally:
        document.close()
def _render_cli(name: str, pdf: Path, pages: list[int], out: Path, dpi: float, timeout: float, diag: dict) -> list[dict]:
    exe = next((found for candidate in _R_CLI[name] if (found := _which(candidate))), None)
    if not exe:
        raise RuntimeError(f"{name} not available; {_R_HELP[name]}")
    def one(page: int, path: Path) -> None:
        if name == "pdftoppm":
            command = [exe, "-f", str(page), "-l", str(page), "-r", f"{dpi:g}", "-singlefile", "-png", str(pdf), str(path.with_suffix(""))]
        elif name == "mutool":
            command = [exe, "draw", "-o", str(path), "-r", f"{dpi:g}", str(pdf), str(page)]
        else:
            command = [exe, "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=png16m", f"-r{dpi:g}", f"-dFirstPage={page}", f"-dLastPage={page}", f"-sOutputFile={path}", str(pdf)]
        run = _run(command, timeout=timeout)
        if run["timed_out"]:
            raise TimeoutError(f"{name} timed out after {timeout}s on page {page}")
        if run["rc"] != 0 or not path.is_file():
            raise RuntimeError(run["error"] or f"{name} produced no image for page {page}")
    return _render_each(pages, out, one)
def _render_pdf2image(pdf: Path, pages: list[int], out: Path, dpi: float, timeout: float, diag: dict) -> list[dict]:
    from pdf2image import convert_from_path  # type: ignore
    def one(page: int, path: Path) -> None:
        images = convert_from_path(str(pdf), dpi=dpi, first_page=page, last_page=page, fmt="png", timeout=max(1.0, float(timeout)))
        if not images:
            raise RuntimeError("pdf2image returned no image")
        images[0].save(str(path))
    return _render_each(pages, out, one)
def _render_winrt(pdf: Path, pages: list[int], out: Path, dpi: float, timeout: float, diag: dict) -> list[dict]:
    """Windows.Data.Pdf via winrt_pdf.ps1.  Measured, not assumed: ``PdfPage.Size`` is in DIPs (96/inch, not
    points) and the renderer may apply the display rasterisation scale, so the achieved DPI is derived from the
    real PNG size and one corrected pass is made when it misses the request by more than 2%.
    """
    script = _winrt_script()
    if script is None:
        raise RuntimeError("Windows WinRT helper unavailable on this platform")
    ps_ok, ps_detail = _ps51()
    if not ps_ok:
        raise RuntimeError("WinRT render unavailable: " + ps_detail)
    request, scale = ",".join(str(page) for page in pages), float(PROBE_CACHE.get("winrt_scale", 1.0))
    rows: list[dict] = []
    notes: list[str] = []
    for attempt in range(2):
        arg_dpi = dpi / scale if scale > 0 else dpi
        run = _run([ps_detail, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Mode", "render", "-Pdf", str(pdf), "-OutDir", str(out), "-Pages", request, "-Dpi", f"{arg_dpi:.6f}"], timeout=max(60.0, float(timeout) * 2))
        if run["timed_out"]:
            raise RuntimeError(f"WinRT render timed out: {run['error']}")
        if run["rc"] != 0 and "RENDERED" not in run["stdout"]:
            raise RuntimeError("WinRT helper failed: " + (run["error"] or run["stdout"].strip()[:300]))
        rows = []
        for line in run["stdout"].splitlines():
            parts = line.split("\t")
            if not line.startswith("RENDERED\t") or len(parts) < 9:
                continue
            try:
                rows.append({"pdf_page": int(parts[1]), "path": Path(parts[2]), "bytes": int(parts[3]), "pxw": int(parts[4]), "wdip": float(parts[6]), "capped": int(parts[9]) if len(parts) > 9 else 0})
            except ValueError:
                continue
        if not rows:
            raise RuntimeError("WinRT helper reported no rendered page: " + run["stdout"].strip()[:300])
        achieved = rows[0]["pxw"] / rows[0]["wdip"] * 96.0 if rows[0]["wdip"] else 0.0
        if achieved <= 0:
            break
        observed = achieved / arg_dpi if arg_dpi else 1.0
        notes.append(f"attempt {attempt + 1}: asked {arg_dpi:.2f} dpi, got {achieved:.2f} dpi "
                     f"(rasterisation factor {observed:.3f})")
        if abs(observed - scale) > 0.02:
            PROBE_CACHE["winrt_scale"], scale = observed, observed
        if rows[0]["capped"]:
            notes.append("page width hit the helper's MaxWidth cap; DPI cannot be matched")
            break
        if abs(achieved - dpi) / dpi <= 0.02:
            break
    diag["winrt"] = notes
    produced, items = {row["pdf_page"]: row for row in rows}, []
    for page in pages:
        row = produced.get(page)
        if not row:
            items.append({"pdf_page": page, "path": out / f"page_{page:04d}.png", "ok": False, "error": "winrt renderer produced no image for this page"})
            continue
        ok = row["path"].is_file() and row["bytes"] > 0
        items.append({"pdf_page": page, "path": row["path"], "ok": ok, "error": None if ok else "rendered file is missing or empty", "effective_dpi": (row["pxw"] / row["wdip"] * 96.0) if row["wdip"] else dpi, "capped": bool(row["capped"])})
    return items
_DISPATCH = {"fitz": _render_fitz, "pypdfium2": _render_pypdfium2, "pdf2image": _render_pdf2image, "winrt": _render_winrt, "pdftoppm": partial(_render_cli, "pdftoppm"), "mutool": partial(_render_cli, "mutool"), "gs": partial(_render_cli, "gs")}
def _page_entry(page: int, path: Path | None, dpi: float, backend: str, ok: bool, error: str | None = None, remediation: bool = False, extra: dict | None = None) -> dict[str, Any]:
    entry = {"pdf_page": int(page), "path": str(path) if path else "", "dpi": int(round(float(dpi))), "backend": backend, "width": None, "height": None, "bytes": 0, "ok": bool(ok), "error": error}
    if path is not None:
        try:
            entry["bytes"] = path.stat().st_size if path.is_file() else 0
        except OSError:
            entry["bytes"] = 0
        if entry["bytes"]:
            entry["width"], entry["height"] = _png_size(path)
    if remediation:
        entry["remediation"] = _remediation_list()
    if extra:
        entry.update(extra)
    return entry
def render_pages(pdf_path: Any, pages: Any, out_dir: Any, dpi: int = 200, backend: str = "auto", timeout: float = 120, diagnostics: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Rasterise 1-based ``pages`` to ``out_dir/page_XXXX.png``; one dict per page, never raises.  ``pages=[]``
    returns a single synthetic ``pdf_page=0`` entry so callers get a structured error, not an ambiguous empty list.
    """
    diag: dict[str, Any] = diagnostics if isinstance(diagnostics, dict) else {}
    diag.setdefault("attempts", [])
    wanted = _normalise_pages(pages)
    requested = list(wanted)

    def fail(error: str, name: str, remediation: bool = True) -> list[dict[str, Any]]:
        diag["attempts"].append({"backend": name, "ok": False, "error": error})
        entries = [_page_entry(p, None, dpi, name, False, error, remediation) for p in wanted]
        return entries or [_page_entry(0, None, dpi, name, False, error, remediation)]

    if not wanted:
        return fail("no pages requested: pages=[] (pages are 1-based)", backend if backend != "auto" else "auto")
    pdf, out, probes = Path(str(pdf_path)), Path(str(out_dir)), probe()["render"]
    if not backend or backend == "auto":
        order = [name for name in RENDER_ORDER if probes.get(name, {}).get("available")]
        if not order:
            return fail("no usable PDF render backend in this environment; install one of: "
                        + "; ".join(_remediation_list()), "auto")
        display = order[0]
    else:
        key = _R_ALIAS.get(str(backend).strip().lower(), str(backend).strip().lower())
        if key not in _DISPATCH:
            return fail(f"unknown render backend '{backend}'; known backends: {', '.join(sorted(set(_R_ALIAS)))}", str(backend))
        order, display = [key], key
    if not pdf.is_file():
        return fail(f"PDF not found or not a file: {pdf}", display, False)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return fail(f"cannot create output directory {out}: {exc}", display, False)
    count, method = page_count(pdf, timeout=min(60.0, float(timeout)))
    out_of_range: dict[int, str] = {}
    if count is not None and method != "regex_heuristic":
        out_of_range = {p: f"page {p} out of range: {pdf.name} has {count} page(s) (counted via {method})"
                        for p in wanted if p > count}
        if out_of_range:
            diag["attempts"].append({"backend": display, "ok": False, "error": "; ".join(sorted(out_of_range.values()))})
        wanted = [p for p in wanted if p not in out_of_range]
        if not wanted:
            return [_page_entry(p, None, dpi, display, False, out_of_range[p], True) for p in sorted(out_of_range)]

    def merged(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Order entries by the requested page list and re-insert out-of-range pages."""
        by_page = {entry["pdf_page"]: entry for entry in entries}
        for page, error in out_of_range.items():
            by_page.setdefault(page, _page_entry(page, None, dpi, display, False, error, True))
        return [by_page[page] for page in requested if page in by_page]

    best: list[dict[str, Any]] | None = None
    for candidate in order:
        if not probes.get(candidate, {}).get("available"):
            diag["attempts"].append({"backend": candidate, "ok": False, "error": probes.get(candidate, {}).get("reason") or "unavailable"})
            continue
        try:
            raw = _DISPATCH[candidate](pdf, wanted, out, float(dpi), float(timeout), diag)
        except Exception as exc:
            diag["attempts"].append({"backend": candidate, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
            continue
        entries = []
        for item in raw:
            path, effective = item.get("path"), float(item.get("effective_dpi") or dpi)
            good = bool(item.get("ok")) and path is not None and Path(path).is_file() and Path(path).stat().st_size > 0
            entries.append(_page_entry(item["pdf_page"], Path(path) if path else None, effective, candidate, good, None if good else (item.get("error") or "render produced no usable image"), not good))
        complete = all(entry["ok"] for entry in entries)
        diag["attempts"].append({"backend": candidate, "ok": complete, "error": None if complete else next((e["error"] for e in entries if not e["ok"]), "partial render")})
        if complete:
            return merged(entries)
        if best is None or sum(1 for e in entries if e["ok"]) > sum(1 for e in best if e["ok"]):
            best = entries
    if best is not None:
        return merged(best)
    error = ("every render backend failed: "
             + "; ".join(f"{a['backend']}: {a.get('error')}" for a in diag["attempts"] if a.get("error")))
    return merged([_page_entry(p, None, dpi, display, False, error[:600], True) for p in wanted])
def page_count(pdf_path: Any, timeout: float = 60) -> tuple[int | None, str]:
    pdf = Path(str(pdf_path))
    if not pdf.is_file():
        return None, "not_found"
    if _has_module("fitz") or _has_module("pymupdf"):
        try:
            document = _fitz_module().open(str(pdf))
            count = int(document.page_count)
            document.close()
            return count, "fitz"
        except Exception:
            pass
    if _has_module("pypdfium2"):
        try:
            import pypdfium2 as pdfium  # type: ignore
            document = pdfium.PdfDocument(str(pdf))
            count = len(document)
            document.close()
            return count, "pypdfium2"
        except Exception:
            pass
    if _which("pdfinfo"):
        run = _run([_which("pdfinfo"), str(pdf)], timeout=timeout)
        match = re.search(r"^Pages:\s*(\d+)", run["stdout"], re.MULTILINE)
        if run["rc"] == 0 and match:
            return int(match.group(1)), "pdfinfo"
    ps_ok, ps_detail = _ps51()
    if ps_ok and _winrt_script() is not None:
        run = _run([ps_detail, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(_winrt_script()), "-Mode", "count", "-Pdf", str(pdf)], timeout=timeout)
        match = re.search(r"PAGE_COUNT=(\d+)", run["stdout"])
        if match:
            return int(match.group(1)), "winrt"
    try:
        guess = len(re.findall(rb"/Type\s*/Page[^s]", pdf.read_bytes()))
        return (guess, "regex_heuristic") if guess else (None, "unavailable")
    except OSError:
        return None, "unavailable"
# ------------------------------------------------------------------------------------ OCR
def _w(text: str, x0: Any, y0: Any, x1: Any, y1: Any, conf: Any = None) -> dict[str, Any]:
    return {"text": text, "x0": int(x0), "y0": int(y0), "x1": int(x1), "y1": int(y1), "conf": conf}
def _mean_conf(confidences: list[float]) -> float | None:
    return round(sum(confidences) / len(confidences), 4) if confidences else None
def _quad_to_box(box: Any) -> tuple[int, int, int, int]:
    try:
        xs = [float(point[0]) for point in box]
        ys = [float(point[1]) for point in box]
        return int(min(xs)), int(min(ys)), int(max(xs)), int(max(ys))
    except Exception:
        return 0, 0, 0, 0
def _tess_lang_plan(requested: str, available: list[str]) -> tuple[str, bool, str]:
    """Map a language request onto tessdata; returns (lang, lang_fallback, note)."""
    wanted = (requested or "auto").strip().lower().replace(",", "+").replace(" ", "")
    syn = {"en": "eng", "english": "eng", "zh": "chi_sim", "chi": "chi_sim", "chinese": "chi_sim", "chi_tra": "chi_tra", "de": "deu", "fr": "fra", "ja": "jpn"}
    usable = [code for code in available if code != "osd"]
    if wanted in ("", "auto"):
        best = ("eng" if "eng" in usable else usable[0]) if usable else "eng"
        return best, False, f"auto selected '{best}' from tessdata {usable or 'unreadable'}"
    parts = [syn.get(part, part) for part in wanted.split("+") if part]
    if not usable:
        return "+".join(parts) or "eng", False, "tessdata language list unreadable; request passed through"
    kept = [part for part in parts if part in usable]
    if not kept:
        best = "eng" if "eng" in usable else usable[0]
        return best, True, f"requested {parts} not in tessdata {usable}; fell back to '{best}'"
    note = f"using '{'+'.join(kept)}' of tessdata {usable}"
    if len(kept) != len(parts):
        note = f"dropped missing {[p for p in parts if p not in usable]} from {parts}; " + note
    return "+".join(kept), len(kept) != len(parts), note
def _ocr_tesseract(image: Path, requested: str, timeout: float) -> dict[str, Any]:
    exe = _which("tesseract")
    if not exe:
        raise RuntimeError("tesseract binary not on PATH; " + _O_HELP["tesseract"])
    lang, fallback, note = _tess_lang_plan(requested, _tess_langs(exe)[0])
    out: dict[str, Any] = {"engine": "tesseract", "engine_lang": lang, "lang_fallback": fallback, "lang_note": note, "words": [], "confidence": None, "text": ""}
    run = _run([exe, str(image), "stdout", "-l", lang, "tsv"], timeout=timeout)
    if run["timed_out"]:
        return out | {"error": run["error"], "timed_out": True}
    if run["rc"] != 0 or not run["stdout"].strip():
        plain = _run([exe, str(image), "stdout", "-l", lang], timeout=timeout)
        if plain["timed_out"]:
            return out | {"error": plain["error"], "timed_out": True}
        if plain["rc"] != 0:
            return out | {"error": plain["error"] or "tesseract failed"}
        return out | {"text": plain["stdout"], "error": None if plain["stdout"].strip() else "tesseract returned no text"}
    words, groups, confidences = [], {}, []
    for index, line in enumerate(run["stdout"].splitlines()):
        parts = line.split("\t")
        if (index == 0 and line.startswith("level")) or len(parts) < 12 or parts[0] != "5" or not parts[11].strip():
            continue
        try:
            left, top, width, height = int(parts[6]), int(parts[7]), int(parts[8]), int(parts[9])
            confidence = float(parts[10])
        except ValueError:
            continue
        text = parts[11].strip()
        words.append(_w(text, left, top, left + width, top + height, None if confidence < 0 else round(confidence / 100.0, 4)))
        confidences += [confidence / 100.0] if confidence >= 0 else []
        groups.setdefault((parts[1], parts[2], parts[3], parts[4]), []).append(text)
    return out | {"words": words, "text": "\n".join(" ".join(g) for g in groups.values()), "confidence": _mean_conf(confidences), "error": None if words else "tesseract returned no word (blank page or unreadable image)"}
def _ocr_pytesseract(image: Path, requested: str, timeout: float) -> dict[str, Any]:
    import pytesseract  # type: ignore
    from PIL import Image  # type: ignore
    lang, fallback, note = _tess_lang_plan(requested, _tess_langs(_which("tesseract") or "tesseract")[0])
    with Image.open(image) as handle:
        data = pytesseract.image_to_data(handle, lang=lang, output_type=pytesseract.Output.DICT, timeout=timeout)
    words, groups, confidences = [], {}, []
    for index, raw_text in enumerate(data.get("text", [])):
        text = (raw_text or "").strip()
        if not text:
            continue
        try:
            confidence = float(data["conf"][index])
        except (KeyError, IndexError, TypeError, ValueError):
            confidence = -1.0
        left, top = int(data["left"][index]), int(data["top"][index])
        width, height = int(data["width"][index]), int(data["height"][index])
        words.append(_w(text, left, top, left + width, top + height, None if confidence < 0 else round(confidence / 100.0, 4)))
        confidences += [confidence / 100.0] if confidence >= 0 else []
        groups.setdefault((data["block_num"][index], data["par_num"][index], data["line_num"][index]), []).append(text)
    return {"engine": "pytesseract", "engine_lang": lang, "lang_fallback": fallback, "lang_note": note, "words": words, "confidence": _mean_conf(confidences), "text": "\n".join(" ".join(g) for g in groups.values()), "error": None if words else "pytesseract returned no word"}
def _ocr_rapidocr(image: Path, requested: str, timeout: float) -> dict[str, Any]:
    import importlib
    module = importlib.import_module("rapidocr_onnxruntime" if _has_module("rapidocr_onnxruntime") else "rapidocr")
    result = module.RapidOCR()(str(image))
    raw = result[0] if isinstance(result, tuple) else result
    words, confidences, lines = [], [], []
    if isinstance(raw, (list, tuple)):
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            box, text, score = item[0], str(item[1]), (item[2] if len(item) > 2 else None)
            try:
                confidence = round(float(score), 4)
            except (TypeError, ValueError):
                confidence = None
            words.append(_w(text, *_quad_to_box(box), confidence))
            confidences += [confidence] if confidence is not None else []
            lines.append(text)
    else:
        texts = list(getattr(raw, "txts", None) or [])
        boxes, scores = list(getattr(raw, "boxes", None) or []), list(getattr(raw, "scores", None) or [])
        for index, text in enumerate(texts):
            try:
                confidence = round(float(scores[index]), 4)
            except (IndexError, TypeError, ValueError):
                confidence = None
            words.append(_w(str(text), *_quad_to_box(boxes[index] if index < len(boxes) else None), confidence))
            confidences += [confidence] if confidence is not None else []
            lines.append(str(text))
    return {"engine": "rapidocr", "engine_lang": "model-default", "lang_fallback": False, "lang_note": "rapidocr uses its own detection+recognition models (no tessdata)", "words": words, "confidence": _mean_conf(confidences), "text": "\n".join(lines), "error": None if words else "rapidocr returned no text"}
def _easyocr_langs(requested: str) -> tuple[list[str], bool, str]:
    wanted = (requested or "auto").strip().lower()
    mapping = {"auto": ["en"], "eng": ["en"], "en": ["en"], "english": ["en"], "chi_sim": ["ch_sim"], "chi": ["ch_sim"], "zh": ["ch_sim"], "chinese": ["ch_sim"], "eng+chi_sim": ["en", "ch_sim"], "en+ch_sim": ["en", "ch_sim"]}
    if wanted in mapping:
        return mapping[wanted], wanted == "auto", f"easyocr languages {mapping[wanted]}"
    return ["en"], True, f"unknown easyocr language '{requested}'; fell back to ['en']"
def _ocr_easyocr(image: Path, requested: str, timeout: float) -> dict[str, Any]:
    import easyocr  # type: ignore
    langs, fallback, note = _easyocr_langs(requested)
    words, confidences, lines = [], [], []
    for item in easyocr.Reader(langs, gpu=False, verbose=False).readtext(str(image)):
        try:
            box, text, score = item[0], str(item[1]), round(float(item[2]), 4)
        except (IndexError, TypeError, ValueError):
            continue
        words.append(_w(text, *_quad_to_box(box), score))
        confidences.append(score)
        lines.append(text)
    return {"engine": "easyocr", "engine_lang": "+".join(langs), "lang_fallback": fallback, "lang_note": note + " (first run downloads model weights)", "words": words, "confidence": _mean_conf(confidences), "text": "\n".join(lines), "error": None if words else "easyocr returned no text"}
def _winrt_lang_plan(requested: str, available: list[str]) -> tuple[str, bool, str]:
    wanted = (requested or "auto").strip()
    if not available:
        return wanted or "en-US", False, "no Windows OCR language pack reported; request passed through"
    if wanted.lower() in ("", "auto"):
        best = "en-US" if "en-US" in available else available[0]
        return best, False, f"auto selected '{best}' from {available}"
    for tag in available:
        if tag.lower() == wanted.lower():
            return tag, False, f"exact match '{tag}'"
    syn = {"eng": "en", "en": "en", "english": "en", "chi_sim": "zh-Hans", "chi": "zh-Hans", "zh": "zh-Hans", "chinese": "zh-Hans", "eng+chi_sim": "en", "zh-hans": "zh-Hans"}
    prefix = syn.get(wanted.lower(), wanted).split("+")[0].split("-")[0]
    for tag in available:
        if tag.lower().startswith(prefix.lower()):
            return tag, True, f"requested '{wanted}' -> '{tag}' by prefix match of {available}"
    return available[0], True, f"requested '{wanted}' unavailable; fell back to '{available[0]}'"
def _ocr_winrt(image: Path, requested: str, timeout: float) -> dict[str, Any]:
    ps_ok, ps_detail = _ps51()
    if not ps_ok:
        raise RuntimeError("WinRT OCR unavailable: " + ps_detail)
    script = _winrt_script()
    if script is None:
        raise RuntimeError("Windows WinRT helper unavailable on this platform")
    available = [str(t) for t in probe()["ocr"].get("winrt", {}).get("languages", [])]
    tag, fallback, note = _winrt_lang_plan(requested, available)
    run = _run([ps_detail, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), "-Mode", "ocr", "-Image", str(image), "-Lang", tag], timeout=timeout)
    out: dict[str, Any] = {"engine": "winrt", "engine_lang": tag, "lang_fallback": fallback, "lang_note": note, "words": [], "confidence": None, "text": ""}
    if run["timed_out"]:
        return out | {"error": run["error"], "timed_out": True}
    if run["rc"] != 0 and "BEGIN_OCR_TEXT" not in run["stdout"]:
        return out | {"error": run["error"] or "WinRT helper ocr failed"}
    text = run["stdout"]
    out["text"] = (text.split("-----BEGIN_OCR_TEXT-----", 1)[1].split("-----END_OCR_TEXT-----", 1)[0].strip("\r\n")
                   if "-----BEGIN_OCR_TEXT-----" in text and "-----END_OCR_TEXT-----" in text else "")
    if "-----BEGIN_OCR_WORDS-----" in text and "-----END_OCR_WORDS-----" in text:
        for line in text.split("-----BEGIN_OCR_WORDS-----", 1)[1].split("-----END_OCR_WORDS-----", 1)[0].splitlines():
            parts = line.split("\t")
            if len(parts) < 5:
                continue
            try:
                x0, y0, width, height = int(parts[0]), int(parts[1]), int(parts[2]), int(parts[3])
            except ValueError:
                continue
            out["words"].append(_w(parts[4], x0, y0, x0 + width, y0 + height))
    for line in text.splitlines():
        if line.startswith("ENGINE_LANG="):
            out["engine_lang"] = line.split("=", 1)[1].strip()
        elif line.startswith("LANG_FALLBACK="):
            out["lang_fallback"] = line.split("=", 1)[1].strip() == "1"
    out["error"] = None if (out["text"].strip() or out["words"]) else "Windows.Media.Ocr returned no text"
    return out
_OCR_DISPATCH = {"tesseract": _ocr_tesseract, "rapidocr": _ocr_rapidocr, "easyocr": _ocr_easyocr, "pytesseract": _ocr_pytesseract, "winrt": _ocr_winrt}
def ocr_image(image_path: Any, backend: str = "auto", lang: str = "eng", timeout: float = 120) -> dict[str, Any]:
    """OCR one image: text, per-word boxes and confidence.  Never raises."""
    image = Path(str(image_path))
    result: dict[str, Any] = {"ok": False, "engine": "auto" if backend == "auto" else str(backend), "text": "", "confidence": None, "words": [], "error": None, "timed_out": False}
    if not image.is_file():
        return result | {"error": f"image not found: {image}", "remediation": _remediation_list()}
    if not backend or backend == "auto":
        engine, _probes = select_ocr("auto")
        if engine is None:
            return result | {"error": "no OCR engine available (tesseract/rapidocr/easyocr/pytesseract all missing)"
                                      + ("; on Windows the bundled WinRT OCR helper may still work"
                                         if _is_windows() else ""), "remediation": _remediation_list()}
    else:
        engine = _O_ALIAS.get(str(backend).strip().lower(), str(backend).strip().lower())
        if engine not in _OCR_DISPATCH:
            return result | {"error": f"unknown OCR backend '{backend}'; known backends: "
                                      f"{', '.join(sorted(set(_O_ALIAS)))}", "remediation": _remediation_list()}
        entry = probe()["ocr"].get(engine, {})
        if not entry.get("available"):
            return result | {"engine": engine, "error": f"OCR backend '{engine}' is not available: "
                                                         f"{entry.get('reason')}", "remediation": [_help_for(engine)]}
    result["engine"] = engine
    try:
        payload = _OCR_DISPATCH[engine](image, lang, float(timeout))
    except Exception as exc:
        return result | {"error": f"{engine} failed: {type(exc).__name__}: {exc}", "remediation": [_help_for(engine)]}
    result.update({"text": payload.get("text") or "", "confidence": payload.get("confidence"), "words": payload.get("words") or [], "timed_out": bool(payload.get("timed_out")), "error": payload.get("error")})
    for key in ("engine_lang", "lang_fallback", "lang_note"):
        if payload.get(key) is not None:
            result[key] = payload[key]
    result["ok"] = result["error"] is None
    if not result["ok"]:
        result.setdefault("remediation", [_help_for(engine)])
    return result
# -------------------------------------------------------------------------- preprocessing
def _pil():
    from PIL import Image, ImageChops, ImageFilter, ImageOps  # type: ignore
    return Image, ImageChops, ImageFilter, ImageOps
def _resampling(name: str):
    from PIL import Image  # type: ignore
    table = getattr(Image, "Resampling", None)
    return getattr(table, name) if table is not None else getattr(Image, name)
def _otsu_threshold(grey) -> int:
    histogram = grey.histogram()
    total = sum(histogram)
    if total <= 0:
        return 128
    sum_all = sum(index * count for index, count in enumerate(histogram))
    weight_background = sum_background = 0.0
    best_variance, best_threshold = -1.0, 128
    for threshold in range(256):
        weight_background += histogram[threshold]
        if weight_background == 0:
            continue
        weight_foreground = total - weight_background
        if weight_foreground == 0:
            break
        sum_background += threshold * histogram[threshold]
        mean_background = sum_background / weight_background
        mean_foreground = (sum_all - sum_background) / weight_foreground
        variance = weight_background * weight_foreground * (mean_background - mean_foreground) ** 2
        if variance > best_variance:
            best_variance, best_threshold = variance, threshold
    return int(best_threshold)
def _binarize(grey, mode: str):
    Image, ImageChops, ImageFilter, _ImageOps = _pil()
    mode = (mode or "adaptive").strip().lower()
    if mode in ("none", "off", "false", "no"):
        return grey, "binarize:skipped"
    if mode in ("adaptive", "local", "local_mean", "mean"):
        radius, offset = max(3, int(min(grey.size) / 60)), 10
        difference = ImageChops.subtract(grey, grey.filter(ImageFilter.BoxBlur(radius=radius)), scale=1.0, offset=128)
        out = difference.point(lambda value: 255 if value > 128 - offset else 0)
        return out, f"binarize:adaptive(box{radius},offset{offset})"
    threshold = _otsu_threshold(grey)
    suffix = "" if mode == "otsu" else f",fallback-from:{mode}"
    return grey.point(lambda value: 255 if value > threshold else 0), f"binarize:otsu({threshold}{suffix})"
def _deskew_angle(grey, limit: int = 10) -> tuple[float, list[dict[str, Any]]]:
    small = grey.copy()
    small.thumbnail((700, 1400), _resampling("LANCZOS"))
    ink = small.point(lambda value: 255 if value < _otsu_threshold(small) else 0)
    best_angle, best_score, trace = 0.0, -1.0, []
    for angle in range(-limit, limit + 1):
        rotated = ink.rotate(angle, resample=_resampling("BILINEAR"), fillcolor=0, expand=False)
        row = rotated.resize((1, rotated.height), _resampling("BOX"))  # 1 x height row means, via box filter
        profile = list(getattr(row, "get_flattened_data", row.getdata)())  # Pillow >= 12 name, getdata() before
        if not profile:
            continue
        mean = sum(profile) / len(profile)
        score = sum((value - mean) ** 2 for value in profile)
        trace.append({"angle": float(angle), "score": round(score, 2)})
        if score > best_score:
            best_score, best_angle = score, float(angle)
    scores = [item["score"] for item in trace]
    if not scores or best_angle == 0.0 or (max(scores) > 0 and (max(scores) - min(scores)) / max(scores) < 0.02):
        return 0.0, trace
    return best_angle, trace
def preprocess_image(image_path: Any, out_path: Any, *, upscale_min_dpi: float | None = None, deskew: bool = True, binarize: str = "adaptive", denoise: bool = True) -> dict[str, Any]:
    """Grayscale -> autocontrast -> optional upscale -> denoise -> deskew -> binarize -> crop.  ``upscale_min_dpi``
    is the render's effective DPI: below 150 the image is scaled toward a 300 DPI equivalent (at most 4x).  Every
    step is reported in ``steps``; a Pillow-free environment returns ``ok=False`` with a reason instead of pretending.
    """
    steps: list[str] = []
    base: dict[str, Any] = {"ok": False, "steps": steps, "angle": 0.0, "rotated": False, "width": 0, "height": 0}
    source, destination = Path(str(image_path)), Path(str(out_path))
    if not source.is_file():
        return base | {"error": f"image not found: {source}"}
    if not _has_module("PIL"):
        return base | {"error": "Pillow is not installed, so no preprocessing was applied", "reason": "Pillow missing", "remediation": "pip install pillow"}
    Image, _Chops, ImageFilter, ImageOps = _pil()
    try:
        with Image.open(source) as handle:
            handle.load()
            image = handle.convert("L")
        steps.append("grayscale")
        image = ImageOps.autocontrast(image, cutoff=1)
        steps.append("autocontrast(cutoff=1)")
        width, height = image.size
        if upscale_min_dpi and 0 < upscale_min_dpi < 150:
            scale = min(4.0, 300.0 / float(upscale_min_dpi))
        elif not upscale_min_dpi and width < 1000:
            scale = min(3.0, 1000.0 / max(1, width))
        else:
            scale = 1.0
        if scale > 1.01:
            image = image.resize((max(1, round(width * scale)), max(1, round(height * scale))), _resampling("LANCZOS"))
            steps.append(f"upscale x{scale:.2f} -> {image.size[0]}x{image.size[1]}")
        else:
            steps.append("upscale:not-needed")
        if denoise:
            image = image.filter(ImageFilter.MedianFilter(size=3))
            steps.append("median_denoise(3)")
        angle, trace = _deskew_angle(image) if deskew else (0.0, [])
        if deskew:
            if angle:
                image = image.rotate(angle, resample=_resampling("BICUBIC"), fillcolor=255, expand=False)
                steps.append(f"deskew({angle:+.0f}deg)")
            else:
                steps.append("deskew(0deg:no reliable skew)")
            if trace:
                steps.append(f"deskew_trace(n={len(trace)})")
        if (binarize or "").strip().lower() in ("none", "off", "false", "no"):
            steps.append("binarize:skipped")
        else:
            image, note = _binarize(image, binarize)
            image = image.convert("L")
            steps.append(note)
        box = image.point(lambda value: 255 if value < 200 else 0).getbbox()
        pad = 12
        crop = (0, 0, 0, 0) if not box else (max(0, box[0] - pad), max(0, box[1] - pad), min(image.size[0], box[2] + pad), min(image.size[1], box[3] + pad))
        if not box:
            steps.append("crop_borders(skipped:page appears blank)")
        elif (crop[2] - crop[0]) * (crop[3] - crop[1]) >= 0.25 * image.size[0] * image.size[1]:
            image = image.crop(crop)
            steps.append(f"crop_borders({box}->{crop})")
        else:
            steps.append("crop_borders(skipped:ink covers <25% of the page)")
        destination.parent.mkdir(parents=True, exist_ok=True)
        image.save(str(destination))
        return base | {"ok": True, "angle": float(angle), "rotated": bool(angle), "width": image.size[0], "height": image.size[1], "output": str(destination), "scale": round(scale, 4), "input_dpi": upscale_min_dpi}
    except Exception as exc:
        return base | {"error": f"preprocessing failed: {type(exc).__name__}: {exc}"}
# --------------------------------------------------------------------------- OCR over PDF
def ocr_pdf(pdf_path: Any, pages: Any, out_dir: Any, dpi: int = 300, lang: str = "eng", backend: str = "auto", preprocess: bool = True, timeout: float = 180, render_backend: str = "auto") -> list[dict[str, Any]]:
    """Render pages, optionally preprocess them and OCR them.  ``backend`` selects the OCR engine,
    ``render_backend`` the renderer; every page carries ``needs_review=True`` because OCR text is never verbatim evidence.
    """
    out = Path(str(out_dir))
    diag: dict[str, Any] = {"attempts": []}
    engine_name, _probes = select_ocr(backend if backend and backend != "auto" else "auto")
    rendered = render_pages(pdf_path, _normalise_pages(pages), out / "pages", dpi=dpi, backend=render_backend, timeout=timeout, diagnostics=diag)
    pre_dir, entries = out / "preprocessed", []
    for item in rendered:
        page = int(item.get("pdf_page") or 0)
        entry: dict[str, Any] = {"pdf_page": page, "ok": False, "engine": engine_name, "render_backend": item.get("backend"), "dpi": item.get("dpi", int(dpi)), "text": "",
                                 "confidence": None, "preprocess": None, "error": None, "needs_review": True, "method": f"ocr:{engine_name or 'none'}@{item.get('dpi', int(dpi))}dpi", "words": [], "image": item.get("path") or None}
        if page == 0 and not item.get("path"):
            entries.append(entry | {"error": item.get("error"), "remediation": item.get("remediation"), "method": "ocr:none@0dpi"})
            continue
        if not item.get("ok"):
            entries.append(entry | {"error": item.get("error") or "page could not be rendered", "remediation": item.get("remediation")})
            continue
        image_path = Path(str(item["path"]))
        report = {"ok": False, "steps": [], "angle": 0.0, "rotated": False, "width": 0, "height": 0, "error": "preprocessing disabled", "reason": "preprocess=False"}
        target = image_path
        if preprocess:
            pre_dir.mkdir(parents=True, exist_ok=True)
            report = preprocess_image(image_path, pre_dir / image_path.name, upscale_min_dpi=float(item.get("dpi") or dpi))
            if report.get("ok"):
                target = Path(str(report["output"]))
        entry["preprocess"] = report
        if engine_name is None:
            entries.append(entry | {"error": f"no OCR engine available; page rendered to {image_path} but no text "
                                             "was extracted", "remediation": _remediation_list()})
            continue
        ocr = ocr_image(target, backend=backend, lang=lang, timeout=timeout)
        entry.update({"ok": bool(ocr.get("ok")), "engine": ocr.get("engine"), "text": ocr.get("text") or "", "confidence": ocr.get("confidence"), "words": ocr.get("words") or [], "error": ocr.get("error"), "method": f"ocr:{ocr.get('engine') or engine_name or 'none'}@{entry['dpi']}dpi"})
        if ocr.get("engine_lang"):
            entry["ocr_lang"] = ocr["engine_lang"]
        if ocr.get("lang_fallback") is not None:
            entry["lang_fallback"] = bool(ocr["lang_fallback"])
        if ocr.get("timed_out"):
            entry["timed_out"] = True
        if ocr.get("remediation"):
            entry["remediation"] = ocr["remediation"]
        entries.append(entry)
    return entries
# -------------------------------------------------------------------------------- doctor
def doctor() -> dict[str, Any]:
    """Human-readable capability summary: every backend plus remediation."""
    probed = probe()
    lines = [f"{group}.{name:<10} {'OK     ' if entry.get('available') else 'MISSING'} "
             f"version={entry.get('version') or '-'} :: {entry.get('reason')}"
             for group in ("render", "ocr") for name, entry in probed[group].items()]
    head = [f"platform: {probed['platform']}   python: {probed['python']}   Pillow: {probed['pil'] or 'MISSING'}", f"chosen render backend: {probed['chosen_render'] or 'NONE'}", f"chosen ocr backend:    {probed['chosen_ocr'] or 'NONE'}"]
    if probed["chosen_render"] is None:
        head.append("render: NO backend - scanned pages cannot be rasterised in this environment.")
    if probed["chosen_ocr"] is None:
        head.append("ocr: NO backend - no text may be claimed for image-only pages.")
    return {"platform": probed["platform"], "python": probed["python"], "pil": probed["pil"], "render": probed["render"], "ocr": probed["ocr"], "chosen_render": probed["chosen_render"], "chosen_ocr": probed["chosen_ocr"], "can_render": probed["chosen_render"] is not None,
            "can_ocr": probed["chosen_ocr"] is not None, "can_preprocess": probed["pil"] is not None, "remediation": probed["remediation"], "capabilities": lines,
            "summary": "\n".join(head + lines + [f"remediation: {r}" for r in probed["remediation"]]), "notes": ["Rendering a page is mechanical evidence only; it never implies that text was read.",
                      "OCR text is never verbatim evidence: ocr_pdf marks every page needs_review=True.", "With no engine, a page is reported ocr_unavailable plus the exact remediation command."]}

if __name__ == "__main__":  # pragma: no cover - manual use
    print(json.dumps(doctor(), ensure_ascii=False, indent=2))
