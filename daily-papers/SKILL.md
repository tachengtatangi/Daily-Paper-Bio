---
name: daily-papers
description: >-
  Entry point for a daily life-science paper digest. Use when the user asks
  for today's papers, papers from the last N days, or a Daily Paper Bio run
  (Chinese triggers include 今日论文推荐, 过去N天论文推荐, 最近7天论文).
  Orchestrates fetch, structured review, must-read notes, and closeout into
  an Obsidian vault.
---

# Daily Papers (Grok Bot)

This is the user-facing entry point. Run the Python pipeline in this repository,
then you (the assistant) write the review decisions and must-read notes. Do not
call Codex CLI, and do not assume a PowerShell-only environment.

All commands below start from `REPO_ROOT`, the checkout that contains
`daily-papers/`, `paper-reader/`, and `_shared/` as siblings. Use `python3`.

Configured topics, the Obsidian vault path, and date windows belong in
`_shared/user-config.json` and in the routine that invokes this skill — not
hard-coded here.

## Date window

- The owner chooses a run interval of N days (suggest 1, 3, or 7; default
  3, because a narrow topic rarely has new papers every day). Each run
  must use `--days N` so the window is `[date-(N-1), date]` and nothing is
  missed between runs.
- An on-demand single day: `--days 1`.
- If the user gives an explicit closed range such as `2026-03-21` to
  `2026-03-24`, normalize the dates and pass `--date 2026-03-24 --days 4`.

## 1. Start a run

First look for unfinished must-read note jobs from earlier runs, and resume
those drafts before a new fetch can hide them from history dedup:

```bash
python3 daily-papers/run_pipeline.py pending-notes
```

If the command returns a `run_dir`, continue that run with the notes flow.
Report `blocked_access` / `human_action_required` separately. Only retry with
`notes-prepare "{RUN_DIR}" --retry-blocked` after access conditions actually
improve. Do not keep triggering CAPTCHAs.

If you use a custom runs root, pass the same `--runs-root` to both
`pending-notes` and `start`.

```bash
python3 daily-papers/run_pipeline.py start --date YYYY-MM-DD --days N
```

Save the returned `run_dir`. Later stages use only that directory, never
legacy global temp files such as `daily_papers_enriched.json`. Optional flags:
`--keywords "..."` for a one-off keyword override, `--refresh-profile` if the
user asked to rebuild the library profile.

A network or data-source failure is not a zero-result success. The start
command returns non-zero and records the error in the manifest.

## 2. Review

Follow [daily-papers-review](sand-workflow:daily-papers-review):

```bash
python3 daily-papers/run_pipeline.py review-prepare "{RUN_DIR}"
# Author pass writes decisions.json, then a distinct audit pass reviews it.
python3 daily-papers/run_pipeline.py review-audit-prepare "{RUN_DIR}" --auditor-id "{AUDITOR_UUID}"
python3 daily-papers/run_pipeline.py review-finalize "{RUN_DIR}"
```

When there are zero candidates, do not write decisions or invent a second
reviewer. A confirmed `system_zero_result` is allowed only if every enabled
source completed successfully and truly returned nothing; stop if fetch or
source coverage failed. After `review-finalize`, if there is no must-read
and no worth-read paper (including a confirmed zero-candidate result), do
not write `DailyPapers/YYYY-MM-DD-论文推荐.md` or any notes. Report in
chat the fetched count per source, that 0 papers were relevant or
recommended, and the date window.

## 3. Must-read notes

Follow [daily-papers-notes](sand-workflow:daily-papers-notes). Consume note
obligations from the run manifest only. Never parse "must-read" back out of
the published Markdown. A failed note must keep its job and diagnostics so
the next run can resume it.

Each note uses an authoring pass that writes `note-draft.json`, then a
distinct audit pass. After the notes you can finish in this run are
published, close out without waiting on blocked papers:

```bash
python3 daily-papers/run_pipeline.py closeout "{RUN_DIR}"
```

Closeout backfills completed note links from accepted decisions, updates
history, and refreshes MOCs when configured. Unfinished jobs stay in the
manifest and in `pending-notes`. The run returns `awaiting_notes`; do not
report total success. Re-run the same closeout command after later notes
land. It is idempotent and does not regex-rewrite old Markdown.

## Done when

- If at least one paper is must-read or worth-read, the recommendation
  page passed structured validation and was published atomically.
- If nothing was recommended, no vault page or notes were written, and
  the chat report lists fetch counts, 0 relevant/recommended, and the window.
- Every must-read job is `complete` or the user explicitly `waived` it.
  `blocked_access`, `human_action_required`, and `failed` stay unfinished
  and are reported paper by paper.
- Closeout may still update history; it must not write a page when
  nothing was recommended. Unfinished jobs must not be swallowed by
  history dedup.
- The final summary reports fetch, review, PDF, MinerU, figures, note QA,
  and index status item by item.

A network failure is not a zero result. If sources or review fail, stop
before publishing a recommendation. One blocked note must not block other
validated notes from being published and closed out. Do not reuse stale
artifacts.

## Optional WeChat digest

If the user has the companion WeChat Grok bridge installed and the routine
asks for it, send a short plain-text digest (title, must-read / worth-read
counts, and the top few recommendations) after closeout. Skip this when the
bridge is not configured. Do not put API keys or webhook URLs in this skill.
