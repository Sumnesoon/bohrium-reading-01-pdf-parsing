# Submission record

- Challenge: `product-arena-08-3027d350` — 阅读01｜文献文档解析 (Bohrium Playground)
- Skill: `pdf-document-parsing` 1.0.0 (this repository, `SKILL.md` at root)
- Platform submissions (all via the official `playground submit` CLI, which uploads to the
  evaluation worker at `worker_api_base`):
  - attempt `129590` — retried with the final bundle (worker job `102215`)
  - attempt `130108` — final bundle (includes this repository link, `GITHUB_URL.txt`)
  - attempt `130088` — first CLI re-submission
  - all three report `scoringQueue.stage=queued` (waiting for worker capacity) at publication
    time; earlier platform-API-only attempts `129963`, `129876`, `129829` stayed at
    `scoringQueue.stage=not_received`, i.e. the bundle never reached the worker by that route
- Bundle: ARM v1.1, skill package + real local runs + converted native trace; validated
  `bundleStatus=ready`, completeness 1.0, trace 563+ typed steps.
- Scores: not available at publication time (queued). Nothing in this repository claims an
  official score; every local measurement is reproducible with the commands in
  `SUBMISSION-REPORT.md`.
