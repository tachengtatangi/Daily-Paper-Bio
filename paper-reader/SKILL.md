---
name: paper-reader
description: >-
  Read a single biomedical or life-science paper from a PubMed URL, DOI,
  local PDF, or publisher page. Acquire PDF/figures, build a MinerU-first
  evidence job, then write a recoverable note. Use when the user asks to
  read, skim, or critically review one paper (Chinese triggers include
  读一下这篇论文, 快速看一下这篇论文, 批判性分析这篇论文).
---

# Paper Reader (Grok Bot)

This is an evidence-job workflow. Do not start a nested `codex exec` or
any other coding-agent CLI. If acquisition fails, do not overwrite an
existing note with generic filler text.

Run commands from `REPO_ROOT`, or from `paper-reader/` with the same
scripts. Preferred invocation is from `REPO_ROOT`.

If an older frozen draft with Figure 1 reports
`Legacy Figure 1 author audit requires migration`, keep the existing
body and evidence, rerun `note-audit-prepare` on that job, and give the
new materials to a distinct audit pass. Do not rewrite old frozen files
or reuse old audit results.

## Principles

1. Acquire metadata, abstract, PDF, and publisher Figure 1.
2. Only MinerU Markdown qualifies a PDF note as `full_text`. Other
   parsers are diagnostics or a lower-tier fallback.
3. The authoring pass reads the full text and figures and incrementally
   writes `note-draft.json`.
4. After an independent audit of verbatim anchors and evidence, publish
   atomically.

## 1. Prepare evidence

```bash
python3 paper-reader/run_reader.py "<PubMed URL | DOI | PDF path | article URL>" --mode standard
```

By default the job is created under the configured
`pdf_figure_folder/note-jobs/`. Daily-papers passes an explicit
run-scoped `--prepare-note-job` and `--run-manifest`.

Modes:

- `standard`: a full reading.
- `quick`: shorter, but still requires evidence anchors.
- `critical`: tighter focus on methods, assumptions, extrapolation, and causal bounds.

`--local-only` is allowed for a local PDF when the user does not want
network metadata. Use `--prefer-visible-browser` only when a logged-in
browser session is truly required.

Grok Bot may have its own browser tools. Prefer this pipeline's
Patchright/PDF path first so provenance stays in the job. If a publisher
blocks access, record `blocked_access` or `human_action_required`. Do
not click through an explicit CAPTCHA, and do not claim you obtained
full text that you do not have.

## 2. Author pass

Read the returned `job_path`, sibling `INSTRUCTIONS.md`,
`source-manifest.json`, and `evidence/`. Write `note-draft.json` against
the schema, keeping any sections already completed. Set `author_id` to
a new UUID for this authoring pass, then stop.

Hard constraints:

- `claim_evidence` covers the conclusion, reading reason, question,
  study system, design, each method, each finding, strengths,
  limitations, follow-up questions, reusable notes, and evidence
  boundaries. Each item only needs `field` / `claim_type` / `anchors`.
- Paraphrase accurately. Do not invent or upgrade causal, clinical,
  efficacy, safety, or universality claims. Mark `reviewer_inference`
  explicitly; it must not look like an author-reported result.
- Each finding has a `claim_type` and `evidence_anchors`.
- A text anchor quote must be a verbatim substring of the abstract or
  of `section:NNN`.
- Library concepts come only from the job allowlist.

## 3. Audit pass

Start a distinct auditor UUID (preferred: a fresh subagent that only
receives frozen audit materials). Then:

```bash
python3 paper-reader/prepare_note_audit.py "<JOB_DIR>" --auditor-id "<AUDITOR_UUID>"
```

Hand only the returned one-time token, frozen draft, audit job,
challenge, and evidence bundle to the audit pass. It writes
`independent-audit.json` from `AUDIT-INSTRUCTIONS.md` and must not edit
the draft or frozen copy. Each field needs `field` / `verdict` /
`evidence_refs` / `reason`. Copy whole-draft hash, evidence hash, and
token from the command output.

## 4. Figure 1

Prefer a real publisher image file. An HTML screenshot does not count.
Figure 1 enters evidence only when all of the following hold:

- Pillow can decode it, and the size meets the validation threshold.
- A label, number, or publisher filename clearly points to Figure 1.
- There is a publisher URL with signing parameters stripped, or a
  verified PDF SHA-256 lineage.
- The file SHA-256 is still the same at finalize time.

When Figure 1 is available, the draft must include a structured
`figure_one` (visible content, interpretation, evidence ref, supported
finding index) without an author `claim_audit`. At least one finding
must cite the same `figure:N`. Do not rename Figure 2 to Figure 1.

Publisher rules live in `publisher_rules.py`. Manual F12 notes are in
`references/publisher-assets.md`.

## 5. Publish

```bash
python3 paper-reader/finalize_note_job.py "<JOB_DIR>"
```

Finalize checks the hash lineage of evidence, job, and review, commits
the note as an in-run content-addressed artifact, then mirrors it to
`PaperNotes/_inbox`. Changed older notes are backed up as
`.bak-YYYYMMDD-HHMMSS.md`. If the artifact landed but the Obsidian
mirror failed, rerun the same command; it only copies the already
registered bytes.

`metadata` / `blocked` cannot publish a must-read note. An `abstract`
tier may produce an abstract-level note that is clearly labeled as such.
Only a valid PDF plus MinerU Markdown can be `full_text`, and that note
must cite at least one section or figure.

## MinerU

MinerU is a strongly recommended optional dependency. The internal
equivalent is:

```bash
mineru -p "<paper.pdf>" -o "<output-dir>" --method auto --backend pipeline
```

`PAPER_READER_MINERU_TIMEOUT` changes the default 900 second timeout.
`PAPER_READER_PDF_TEXT_ENGINE=legacy` temporarily disables the MinerU
path. After a successful publish, MinerU Markdown and the provenance
sidecar are kept. `PAPER_READER_KEEP_MINERU_ARTIFACTS=1` is useful for
debugging.

## Browser and access

Default Patchright profiles persist per publisher in a temporary
directory. The workflow does not copy a personal Chrome profile or
cookies. Only an explicit `PAPER_READER_CDP_URL` pointing at a browser
that already has CDP enabled reuses that context. Do not auto-click an
explicit CAPTCHA or Turnstile. On an unattended run, record
`blocked_access` rather than waiting or claiming full text. Institutional
login or a human check may need the user in a visible browser, and may
appear again later.
