---
name: daily-papers-review
description: >-
  Step 2 of the Daily Paper Bio pipeline. Read run-scoped enriched candidates,
  write structured reading decisions, independently audit them, and publish a
  daily recommendation page. Use for "review today's papers", "continue a
  paper digest", or the review stage of daily-papers.
---

# Daily Papers Review (Grok Bot)

Consume exactly one `RUN_DIR`. Do not read legacy global temp JSON, and do
not hand-edit the final Markdown.

Run every command from `REPO_ROOT`.

## 1. Prepare the job

```bash
python3 daily-papers/run_pipeline.py review-prepare "{RUN_DIR}"
```

The command returns and writes:

- a content-addressed `review/jobs/review-job-<hash>.json`
- a sibling `INSTRUCTIONS-<hash>.md`
- `review/decisions.json` (auto-written only when there are zero candidates)

Prepare continues only when fetch/enrich are in a publishable terminal
state, `fetch-status.json` matches the run identity and candidate count,
and every enabled source has an explicit coverage outcome. A network
failure, a missing source status, or an unconfirmed empty fetch must not
be treated as a "zero result". `system_zero_result` is allowed only
when every enabled source fully succeeded and there were truly no
candidates. Even then, do not write a recommendation page or notes.

## 2. Author pass: write decisions

Read the job's `research_context` first, then each paper's title and
abstract. That context is frozen from this run's effective config and
does not change if the user later edits `_shared/user-config.json`.
`research_interests` is the research question; `retrieval_keywords` are
only for recall. A keyword hit, a journal rank, or a shared study system
is not enough to mark a paper must-read. If only keywords are present,
judge against that provisional topic scope. If there is no interest
statement, do not pretend the paper is directly related to a named
project.

Scripts gather evidence; you make the semantic judgment. Say what the
paper studied, how the result was obtained, and what it means, then name
any concrete data, method, or interpretation worth taking. For
evolutionary work, check comparative design, phylogenetic relationships,
and alternatives such as selection versus demographic history only when
those questions apply — do not apply a stock critique. An abstract that
omits something does not mean the authors never did it. The daily
judgment summarizes how to read *today's* list; do not inflate a small
candidate set into a field-wide trend.

When `paper_count > 0`, write results to the returned `decisions_path`.
Set a stable `author_id` to a new UUID generated for this authoring pass
(any RFC 4122 UUID is fine). Use the job's `run_id` and `paper_id`
exactly; one record per candidate, no extras and no omissions.

Review job, decisions, and audit job use schema version **6** (the
independent audit file remains version **2**). Version 6 removes the
author `claim_audit`. Old decisions must be regenerated against the
current job and cannot be published as-is. Leftover self-audit fields in
current input are ignored: not validated, not saved, not rendered, and
not backfilled.

Answer, with evidence:

- What is the study system, question, data/method, and main finding?
- Which exact title/abstract span supports the system, question, method,
  finding, reading reason, and evidence boundary? Put those spans in
  `evidence_basis[].supports`.
- Why is this worth time, or why can it be skipped?
- How far do the current abstract/metadata go, and what needs the full
  text?
- Which existing Library concepts, if any, have a clear link?

Write scientific fields in natural Chinese, or in English if the user's
routine or vault is English. Faithful paraphrase is fine. Only
`evidence_basis[].quote` must be a verbatim source span. A quote is not
by itself a successful conclusion; the audit pass judges semantic
support.

Stop after saving decisions. Do not run finalize yet.

## 3. Audit pass

The pipeline requires a *different* auditor identity from the author.
`auditor_id` must be an RFC 4122 UUID, and it must not equal `author_id`.

Preferred: start a fresh subagent (or equivalent isolated pass) that
receives only the frozen audit materials, not your authoring scratch
notes. If the host gives that subagent a UUID, use it as `--auditor-id`.
Otherwise generate a second UUID. Then:

```bash
python3 daily-papers/run_pipeline.py review-audit-prepare "{RUN_DIR}" --auditor-id "{AUDITOR_UUID}"
```

The command normalizes and freezes decisions, issues a one-time
`audit_token` (shown once), and returns `frozen_decisions_path`,
`audit_job_path`, `challenge_path`, and `audit_path`. Hand only those
paths plus the original review job to the audit pass.

The audit pass must not edit the mutable decisions or the frozen copy.
It only checks each field against evidence and writes `audit_path`.

The independent audit file's top level needs `schema_version: 2`,
`subject_id`, `auditor_id`, `audit_token`, `frozen_artifact_sha256`,
`evidence_sha256`, `audit_mode: independent_evidence_review`, `verdict`,
and `fields`. Copy identity, token, and hashes from the command output
and challenge; do not recompute them. Each `fields` entry needs only
`field`, `verdict`, `evidence_refs`, and `reason`. Pick refs from the
audit job's `allowed_evidence`, compare the full claim with the
evidence, and explain the verdict. Use `supported` when the evidence
backs the claim; if a claim is unsupported, reject that field and set
the top-level `verdict` to `fail`.

You do not need per-field `claim_sha256`, recopied `evidence_quotes`, or
empty `unsupported_factual_additions`. The program backfills quotes from
frozen refs.

This is weaker than a controller that can prove it spawned a second
runtime, but it is the honest Grok Bot equivalent: a separate identity,
a one-time token, and an audit pass that only sees frozen inputs.
Do not reuse `author_id`. Do not invent a token. Finalize rejects a
missing challenge, a failed audit, missing fields, stale hashes, or new
unsupported facts.

A confirmed system zero-result is a one-sentence exception and does not
create a fake independent reviewer.

## Grades

- `must_read`: directly relevant, with a substantive result, resource, or
  method, and enough evidence to explain the contribution. Worth a
  full-text note.
- `worth_read`: useful or adjacent, but not the highest priority today.
- `skip`: topic drift, a mere literal keyword hit, thin evidence, or a
  poor time tradeoff.

There is no quota. Zero or several must-reads are both fine. A single
candidate may be only worth reading.

## Concepts and keywords

- `paper_keywords` are author/index keywords kept by the job; do not rewrite them.
- `search_matches` only explain why the paper was retrieved, and are not paper keywords.
- `library_concepts` may be chosen only from `allowed_library_concepts`. Write `[]` when the Library is empty or there is no reliable match.
- Each selectable concept in the job has a stable concept ID, a source path, page/vocabulary hashes, and a definitional excerpt. Concepts without a usable excerpt cannot be selected. A concept audit must cite both a paper anchor and the concept excerpt.
- Do not promote search terms, negative keywords, or operational tags into Library concepts.

## 4. Validate and publish

```bash
python3 daily-papers/run_pipeline.py review-finalize "{RUN_DIR}"
```

Finalize checks schema, run identity, candidate completeness, verbatim
anchors, the independent audit and its coverage, evidence level, and
Library concepts. It first commits the in-run recommendation artifact.
Only if at least one paper is must-read or worth-read does it atomically
mirror that artifact to `YYYY-MM-DD-论文推荐.md`. If nothing was
recommended (including a confirmed `system_zero_result`), it returns
`status: no_recommendations` with fetched counts, writes no vault page,
and creates no note obligations. On a failed publish, the previous
official file and the current decisions are kept.

For a normal review, `daily_judgment` must be 2–4 non-empty complete
sentences (consecutive terminal punctuation does not count as extra
sentences).

On success, the manifest stores hash lineage for the review job,
decisions, and final Markdown, and creates a persistent note obligation
for every `must_read`. Notes may run only after the review mirror has
been committed and the stage is complete.

## Do not

- Publish `TODO` or draft fields on the official page.
- Machine-translate the English abstract and call it a comment.
- Infer methods or main results from the title alone; if the abstract is missing, say that they cannot be confirmed.
- Write process narration such as "this round hit the keyword" or "recommended because the score is high".
- Update history during review; history must not swallow unfinished must-read jobs.
- Parse or rewrite the official Markdown as the notes input database.
