---
name: daily-papers-fetch
description: >-
  Step 1 of the Daily Paper Bio pipeline. Fetch PubMed and bioRxiv for a date
  window, score, deduplicate, enrich, and create an isolated run manifest.
  Use for "run the paper fetch" or the fetch stage of daily-papers.
---

# Daily Papers Fetch (Grok Bot)

Run from `REPO_ROOT` (the checkout that contains `daily-papers/` and `_shared/`):

```bash
python3 daily-papers/run_pipeline.py start --date YYYY-MM-DD --days N
```

Add `--keywords "..."` or `--refresh-profile` only when the user asked for
them. Do not reuse a global `daily_papers_enriched.json`.

On success the command returns `status=awaiting_review`, `run_dir`,
`manifest_path`, and the candidate count. Zero candidates can still be a
success. A network or data-source failure returns non-zero and records the
error in the manifest fetch stage — never disguise that as a quiet zero
result.

Artifacts live in an isolated `RUN_DIR`:

- `fetch/candidates.json`
- `fetch/filter-audit.json`
- `fetch/fetch-status.json`
- `enrich/candidates.json`
- `run-manifest.json`

Each artifact has a SHA-256, a producer, and parent lineage. Later stages
receive only `RUN_DIR`.
