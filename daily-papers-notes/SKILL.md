---
name: daily-papers-notes
description: >-
  Step 3 of the Daily Paper Bio pipeline. Consume unfinished must-read
  obligations in a run manifest, fetch PDF/figures, build a MinerU sectioned
  evidence pack, and write recoverable deep notes. Use for "write must-read
  notes", "resume failed notes", or the notes stage of daily-papers.
---

# Daily Papers Notes (Grok Bot)

Consume only the note obligations in `RUN_DIR/run-manifest.json`. Never
parse "must-read" out of the recommendation Markdown. If review-finalize
returned `no_recommendations` or there are no must-read obligations, skip
this skill; do not write notes or invent a page.

Run every command from `REPO_ROOT`.

## 1. Prepare evidence jobs

```bash
python3 daily-papers/run_pipeline.py notes-prepare "{RUN_DIR}"
```

For each obligation, actually try the publisher, PMC, and preprint paths
already on the record. Do not assume "no access" from a DOI prefix.
Default per-paper evidence timeout is 2400 seconds, which is enough for
a full MinerU run.

On success, each paper lives at:

```text
RUN_DIR/notes/<paper-id>/
  job.json
  evidence-seal.json
  source-manifest.json
  INSTRUCTIONS.md
  record.json
  evidence/
    abstract.txt
    full-text.md
    original-mineru.md
    metadata-source.json
    library-concepts.json
    section-index.json
    figures.json
    sections/*.md
  published/             # validated, content-addressed note artifact
  note-draft.json        # written incrementally by the authoring pass
```

Keep MinerU Markdown intact in `full-text.md` — no flattening and no
silent truncation. `section-index.json` assigns `section:NNN` IDs;
figures use `figure:N`.

`abstract.txt` is the frozen abstract from the submitted review. Abstract
tier judgments use that same text. Re-fetched abstracts stay in
`record.json` and `metadata-source.json` under `abstract_acquisition`.
A legal difference between sources must not replace the frozen evidence
or block a note that already has real full text.

Evidence tiers:

- `full_text`: a valid PDF *and* MinerU Markdown, with enough body text
  that is distinct from the abstract and has recognizable sections.
- `abstract`: a usable abstract but no verified full text.
- `metadata`: title/identifiers only.
- `blocked`: access or extraction failed, and there is no usable abstract.

A PDF file on disk is not by itself a full-text success. Text from
pypdf, PyMuPDF, or pdftotext cannot qualify as `full_text`. If MinerU
fails, drop to abstract/metadata and keep the diagnostics.
`metadata` / `blocked` jobs must not publish a fake note; keep a
resumable job and the reason.

## 2. Author pass: write the draft in sections

Read `INSTRUCTIONS.md`, the source manifest, sectioned full text, and
figure evidence. Set `author_id` to the UUID of this authoring pass.
Write incrementally to `note-draft.json` in the order `overview`,
`study`, `findings`, `judgment`, `connections`. A later failure must not
delete sections that already landed.

Hard requirements:

- `claim_evidence` must cover every reader-facing scientific field,
  including the reading reason, each finding, follow-up questions, and
  reusable notes. Each item only needs `field` / `claim_type` /
  `anchors`, with exact source spans. Do not invent author self-audit
  fields such as hash, verdict, grounding_terms, or
  `unsupported_factual_additions`.
- Paraphrase accurately in natural Chinese (or English if the vault or
  routine is English). Do not add unsupported facts, or upgrade claims
  into causal, clinical, efficacy, safety, or universality judgments.
- Each main finding needs a `claim_type` and a citation to `abstract`,
  `section:NNN`, or a verified `figure:N`.
- Text evidence needs a verbatim quote, not just a section number.
- A full-text note needs at least one finding that cites a section or
  figure, not only the abstract.
- Methods, samples, species, genes, statistics, and causal language must
  come from the evidence.
- Only a decodable, clearly identified, provenance-traced Figure 1
  counts as evidence. When it exists, record what is visible, the
  interpretation, and which finding it supports; that finding must cite
  the same figure evidence.
- Scientific limitations discuss the paper itself; access problems go
  under evidence boundaries.
- Library concepts come only from the job allowlist; write `[]` when it
  is empty.

## 3. Audit pass

After the draft is complete, start a distinct audit identity (preferred:
a fresh subagent that only receives frozen audit materials). Generate or
reuse that auditor's UUID — it must differ from `author_id` — then:

```bash
python3 daily-papers/run_pipeline.py note-audit-prepare "{RUN_DIR}" "{paper_id}" --auditor-id "{AUDITOR_UUID}"
```

The command freezes the normalized draft and returns a one-time
`audit_token`, plus the content-addressed frozen draft, audit job,
challenge, and `audit_path`. The audit pass must not edit the draft or
the frozen copy. It only writes `independent-audit.json`, checking the
full claim rather than a shared word, including bibliography, Library
concepts, Figure 1 observations, and figure-to-finding links.

Each audit field needs only `field` / `verdict` / `evidence_refs` /
`reason`, using refs allowed for that field. Copy whole-draft hash,
evidence hash, and token from the command output; do not hand-compute
per-field hashes or recopy long quotes. An unsupported claim must mark
that field `unsupported` and the overall `verdict` `fail`.

Missing challenge, missing audit, a failed audit, new facts, missing
fields, or stale hashes cannot be published.

## 4. Validate and publish

```bash
python3 daily-papers/run_pipeline.py note-finalize "{RUN_DIR}" "{paper_id}"
```

A validation failure marks the job `qa_failed` and keeps the draft. Fix
the failed fields and rerun. On success:

- the run first commits validation, a content-addressed note artifact, and the obligation;
- then it mirrors the note into Obsidian, backing up changed older files as `.bak-YYYYMMDD-HHMMSS.md`;
- the manifest records the mirror artifact separately;
- a cited Figure 1 is copied as a content-hashed Obsidian asset and becomes a parent of the note artifact;
- if the in-run artifact landed but the Obsidian mirror failed, the obligation stays `publishing`; rerunning the same finalize only copies the already registered bytes;
- a stale review parent hash on the job cannot be published.

Reading order of the published note: one-sentence conclusion → why it is
worth reading → question/design → findings and evidence → Figure 1 →
scientific judgment → Library connections → sources and acquisition
metadata.

## 5. Closeout

After the must-read notes that can be finished in this run are
published, run closeout so completed notes are backfilled and history
and MOCs update. Unfinished jobs remain, and the run stays
`awaiting_notes`. `blocked_access`, `human_action_required`, and
`failed` must appear in the final summary, are not successes, and must
not be swallowed by history dedup.

```bash
python3 daily-papers/run_pipeline.py closeout "{RUN_DIR}"
```

Raw MinerU Markdown and `mineru-provenance.json` are kept so later runs
can reuse work by PDF/Markdown SHA-256. After a successful note, only
regenerable images/JSON/PDF copies bound by the evidence seal are
cleaned up.
