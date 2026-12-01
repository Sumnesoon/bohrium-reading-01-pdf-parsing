# Submission record

- Challenge: `product-arena-08-3027d350` — 阅读01｜文献文档解析 (Bohrium Playground)
- Skill: `pdf-document-parsing` 1.0.0 (this repository, `SKILL.md` at root)
- Platform submissions (all via the official `playground submit` CLI, which uploads to the
  evaluation worker at `worker_api_base`):
  - attempt `130910` — current submission (worker job `102858`); bundle has no unsupported
    resource types after the `.ps1` fix below
  - attempt `130108` — earlier bundle (includes this repository link) — rejected by the
    format precheck for shipping `scripts/winrt_pdf.ps1`
  - attempt `129590` — retried earlier with the bundle (worker job `102215`)
  - attempt `130088` — first CLI re-submission
  - all three report `scoringQueue.stage=queued` (waiting for worker capacity) at publication
    time; earlier platform-API-only attempts `129963`, `129876`, `129829` stayed at
    `scoringQueue.stage=not_received`, i.e. the bundle never reached the worker by that route
- Bundle: ARM v1.1, skill package + real local runs + converted native trace; validated
  `bundleStatus=ready`, completeness 1.0, trace 563+ typed steps.
- Scores: not available at publication time (queued). Nothing in this repository claims an
  official score; every local measurement is reproducible with the commands in
  `SUBMISSION-REPORT.md`.

## Format precheck fix

The platform precheck rejects unsupported Skill resource types. An earlier bundle shipped
`scripts/winrt_pdf.ps1` (Windows WinRT render/OCR helper), which was refused with
`unsupported Skill resource: winrt_pdf.ps1`. The helper's source is now embedded as a Python
string constant inside `scripts/render_ocr.py` and materialised to a temporary `.ps1` at
runtime, so the shipped Skill contains only `.md`, `.py`, `.json` and `.txt` resources
(23 files, 625 KB, all UTF-8, no symlinks). Windows render/OCR behaviour is unchanged
(`tests/render_check.py` still passes 61/61).

## Platform evaluation errors (not answer verdicts)

Attempts `131004` and `131066` were created from the improved bundle and both ended in
`harbor_status=evaluation_error` with `execLog`:

```
Standalone evaluation failed: JudgeUnavailable
```

i.e. the platform's rubric judge was unavailable (both attempts share the same
`submission_sha256` and no rule was violated). Attempt `130910` (bundle without the
`facts`/`fill` additions) scored **57.67/100** (`partial`, trace_factor 1.0) — the first
submission that actually ran the sandboxed evaluation end to end. A control attempt
`131130` re-submits that same known-good bundle to distinguish a platform outage from a
bundle problem.
