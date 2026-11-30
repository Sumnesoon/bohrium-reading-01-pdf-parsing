# Windows-native PDF helper for render_ocr.py.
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
