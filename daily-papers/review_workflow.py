#!/usr/bin/env python3
"""Prepare, validate, and render structured daily-paper reviews."""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse


SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_DIR = SCRIPT_DIR.parent / "_shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from user_config import concepts_dir, daily_papers_dir
from concept_registry import build_registry
from independent_audit import IndependentAuditError, validate_independent_audit
from audit_challenge import (
    AuditChallengeError,
    consume_audit_challenge,
    issue_audit_challenge,
    load_audit_challenge,
    validate_audit_challenge,
)
from workflow_state import (
    WorkflowStateError,
    atomic_write_json,
    atomic_write_text,
    begin_review_generation,
    complete_review_commit,
    locked_manifest,
    prepare_review_commit,
    pubmed_id,
    read_json_object,
    register_artifact,
    set_current_review_artifact,
    sha256_file,
    stable_json_bytes,
    stable_paper_id,
    update_stage,
    update_run_status,
    utc_now,
    verify_artifact,
)
from publication_freshness import publication_lease


REVIEW_SCHEMA_VERSION = 6
DECISIONS = ("must_read", "worth_read", "skip")
DECISION_LABELS = {
    "must_read": "必读",
    "worth_read": "值得看",
    "skip": "可跳过",
}
CONFIDENCE_LEVELS = {"high", "medium", "low"}
CONFIDENCE_LABELS = {"high": "高", "medium": "中", "low": "低"}
SCIENTIFIC_FIELDS = {"study_system", "research_question", "method", "principal_finding"}
EVIDENCE_BOUND_FIELDS = SCIENTIFIC_FIELDS | {"why_read", "evidence_boundary"}
PLACEHOLDER_MARKERS = ("TODO", "待补", "待填写", "lorem ipsum", "????")
UNKNOWN_EVIDENCE_TEXT = "摘要不可用，无法确认"
METADATA_WHY = "现有元数据不足以支持推荐，等待摘要或全文后再判断。"
METADATA_BOUNDARY = "当前只有题名和书目信息，不能确认研究问题、方法与结果。"


class ReviewValidationError(WorkflowStateError):
    pass


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        values = re.split(r"[,;，；\n]+", value)
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = []
    result: list[str] = []
    seen: set[str] = set()
    for item in values:
        text = normalize_text(item)
        if not text or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        result.append(text)
    return result


def existing_library_concepts() -> list[str]:
    return build_registry(concepts_dir())["allowed_names"]


def load_library_registry() -> dict[str, Any]:
    return build_registry(concepts_dir())


def _evidence_level(abstract: str) -> str:
    """Reject placeholders and boilerplate that merely happen to be long."""
    lowered = abstract.casefold()
    if len(abstract) < 120 or any(marker.casefold() in lowered for marker in PLACEHOLDER_MARKERS):
        return "metadata"
    han = re.findall(r"[\u3400-\u9fff]", abstract)
    latin_tokens = re.findall(r"[A-Za-z][A-Za-z'-]{2,}", abstract)
    if len(han) >= 60:
        han_bigrams = {"".join(han[index : index + 2]) for index in range(len(han) - 1)}
        if len(set(han)) < 25 or len(han_bigrams) < 45:
            return "metadata"
    elif len(latin_tokens) < 18 or len({token.casefold() for token in latin_tokens}) < 12:
        return "metadata"
    if max((abstract.count(char) for char in set(abstract)), default=0) / len(abstract) > 0.35:
        return "metadata"
    return "abstract"


def _candidate_record(paper: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(paper, dict):
        raise ReviewValidationError("every enriched candidate must be a JSON object")
    abstract = normalize_text(paper.get("abstract"))
    return {
        "paper_id": stable_paper_id(paper),
        "title": normalize_text(paper.get("title")),
        "authors": paper.get("authors") or [],
        "abstract": abstract,
        "available_evidence": _evidence_level(abstract),
        "source": normalize_text(paper.get("source")),
        "date": normalize_text(paper.get("date")),
        "journal": normalize_text(paper.get("journal") or paper.get("category")),
        "pmid": pubmed_id(paper),
        "doi": normalize_text(paper.get("doi")),
        "primary_url": normalize_text(paper.get("url")),
        "score": paper.get("score", 0),
        "cas_quartile": paper.get("cas_quartile", ""),
        "paper_keywords": normalize_string_list(paper.get("keywords")),
        "search_matches": normalize_string_list(paper.get("matched_keywords"))
        + normalize_string_list(paper.get("matched_boost_keywords")),
    }


def _instructions(job_path: Path, decisions_path: Path) -> str:
    return f"""# Daily review task

Read `{job_path.name}` and write `{decisions_path.name}` in the same directory.

Start with `research_context`: it is the user's research intent frozen for this
run. Read every candidate's abstract against that intent, rather than treating
keyword counts, journal prestige, or a familiar organism as reading priority.
The keyword score is a retrieval aid, not a scientific-quality score. When
`status=keywords_only`, the words describe a provisional scope; do not invent
the user's projects. When `status=unspecified`, state that personal relevance
is not established and judge only the explicitly available scientific content.

Explain each paper in this order: biological question, study design and decisive
evidence, principal finding, then its specific use for the research interests.
Distinguish an evolutionary comparison from a single-species mechanism study.
Assess appropriate alternatives (for example phylogenetic non-independence,
demography versus selection, or correlation versus functional evidence) only
when applicable to that paper. An abstract not mentioning a control does not
prove the control was absent. A useful daily judgment prioritizes actual papers;
it does not announce a field-wide trend from one small batch.

The output must be one JSON object with:

- `schema_version`: {REVIEW_SCHEMA_VERSION}
- `run_id`: copied from the job
- `author_id`: a stable identifier for the Agent that writes decisions
- `daily_judgment`: 2-4 concrete Chinese sentences about the strongest scientific
  signal, overall evidence quality, and whether this batch is worth time
- `papers`: exactly one object for every candidate, with no additions or omissions

Each paper object must contain:

- `paper_id`: copied exactly
- `decision`: `must_read`, `worth_read`, or `skip`
- `study_system`: the biological system, population, taxon, material, or dataset
- `research_question`: the concrete question or hypothesis
- `method`: the decisive data and method used to answer that question
- `principal_finding`: the main result, without extending beyond the supplied evidence
- `why_read`: one specific reason for the decision
- `evidence_boundary`: what the available abstract/metadata supports and what
  still requires full-text confirmation
- `evidence_basis`: one or more objects containing `source` (`title` or
  `abstract`), an exact `quote` copied from that source, and `supports`, a
  nonempty list chosen from `study_system`, `research_question`, `method`, and
  `principal_finding`, `why_read`, and `evidence_boundary`. Every one of these
  fields must have a matching evidence anchor. The exact source quote is also
  published in a collapsed evidence block so the interpretation is auditable.
- `library_concepts`: only names from `allowed_library_concepts`; use `[]` when
  the Library is empty or unrelated
- `confidence`: `high`, `medium`, or `low`

There is no quota. Zero or multiple must-read decisions are valid. A must-read
paper needs direct relevance, a substantive result/resource/method, enough
evidence to explain the result, and a concrete reason to spend full-reading time.
Do not use search matches as paper keywords or Library concepts. Do not write
review-process narration, score explanations, generic praise, or placeholders.

For a metadata-only candidate, choose `skip` with `confidence: low`; the
validator will publish controlled unknown-evidence text instead of free-form
scientific claims. Do not infer an experiment or result from a title.
For an abstract-only candidate, `confidence` cannot be `high` because full-text
methods, statistics, and limitations have not been checked.

Write natural Chinese explanations, including faithful translations and
reasonable synonyms. Exact wording is required only for source quotes, not
for the interpretation. The script checks anchors and structure; semantic
support is judged by the independent reviewer, not by shared Latin terms.

After saving decisions, stop. A different Agent must independently read the
job, exact evidence, and decisions, then write the separate audit file. The
decision author must not write or edit that audit.
"""


def _audit_instructions(job_path: Path, decisions_path: Path, audit_path: Path) -> str:
    return f"""# Independent daily-review audit

You are the second reviewer, not the decision author. Read `{job_path.name}`
and `{decisions_path.name}`. Do not edit decisions. Write `{audit_path.name}`.

Use the returned `audit_job_path` as the complete field/evidence contract.
Use schema_version 2, its `subject_id`, and the exact `auditor_id` and one-time
`audit_token` issued by `review-audit-prepare`. Copy `frozen_artifact_sha256` and
`evidence_sha256` from the challenge. Never read or audit mutable
`decisions.json`; audit only the returned frozen decisions path. Use
`audit_mode: independent_evidence_review` and a top-level verdict. `fields`
must cover `daily_judgment`, decision, confidence, every selected Library
concept, and every free-form paper field. Each entry contains only `field`,
`verdict`, `evidence_refs`, and a specific `reason` after comparing the complete
claim with the cited source evidence. Select refs from `allowed_evidence` in
the returned audit job. Do not calculate per-field hashes or recopy quotes;
the program resolves refs to frozen quotes.
Use verdict `supported` only if every entity,
number, causal statement, clinical implication, safety claim and
generalization is supported. Otherwise use top-level verdict `fail`.

For every `library_concepts` field, cite at least one `paper:` evidence ref and
the corresponding `concept:` evidence ref. A concept name alone is not evidence
that the paper belongs to that concept.
"""


def _validate_upstream_inputs(
    manifest_path: Path, manifest: dict[str, Any]
) -> tuple[Path, list[Any], dict[str, Any]]:
    """Require a publishable, coverage-reporting fetch/enrich lineage."""
    stages = manifest.get("stages", {})
    fetch_stage = stages.get("fetch", {})
    enrich_stage = stages.get("enrich", {})
    if fetch_stage.get("status") not in {"complete", "degraded"}:
        raise ReviewValidationError("review requires a completed fetch stage")
    if enrich_stage.get("status") not in {"complete", "degraded"}:
        raise ReviewValidationError("review requires a completed enrich stage")
    for artifact_id in (
        "effective-inputs",
        "fetch-candidates",
        "fetch-status",
        "enriched-candidates",
    ):
        if not verify_artifact(manifest_path, artifact_id):
            raise ReviewValidationError(f"{artifact_id} artifact is missing or changed")

    artifacts = manifest["artifacts"]
    fetch_candidates_path = Path(artifacts["fetch-candidates"]["path"])
    enriched_path = Path(artifacts["enriched-candidates"]["path"])
    status_path = Path(artifacts["fetch-status"]["path"])
    effective_path = Path(artifacts["effective-inputs"]["path"])
    fetch_candidates = json.loads(fetch_candidates_path.read_text(encoding="utf-8-sig"))
    enriched = json.loads(enriched_path.read_text(encoding="utf-8-sig"))
    status = read_json_object(status_path)
    effective = read_json_object(effective_path)
    if not isinstance(fetch_candidates, list) or not isinstance(enriched, list):
        raise ReviewValidationError("fetch and enriched candidates must be JSON arrays")

    expected_identity = {
        "run_id": manifest["run_id"],
        "target_date": manifest["report_date"],
        "window_start": manifest["window"]["start"],
        "window_end": manifest["window"]["end"],
        "days": manifest["days"],
    }
    for key, expected in expected_identity.items():
        if status.get(key) != expected:
            raise ReviewValidationError(
                f"fetch status {key} mismatch: expected {expected!r}, got {status.get(key)!r}"
            )
    fetch_status = status.get("status")
    if fetch_status not in {"success", "degraded"}:
        raise ReviewValidationError(f"fetch status is not publishable: {fetch_status}")
    expected_fetch_stage = "complete" if fetch_status == "success" else "degraded"
    if fetch_stage.get("status") != expected_fetch_stage:
        raise ReviewValidationError("fetch stage and fetch-status outcome disagree")
    if int(status.get("top_count", -1)) != len(fetch_candidates):
        raise ReviewValidationError("fetch candidate count does not match fetch status")
    if len(fetch_candidates) != len(enriched):
        raise ReviewValidationError("enrichment changed candidate cardinality")

    outcomes = status.get("source_outcomes")
    if not isinstance(outcomes, dict) or not outcomes:
        raise ReviewValidationError("fetch status lacks source coverage outcomes")
    allowed_source_states = {"complete", "degraded", "failed"}
    normalized_outcomes: dict[str, dict[str, Any]] = {}
    for source, raw in outcomes.items():
        if not isinstance(raw, dict) or raw.get("status") not in allowed_source_states:
            raise ReviewValidationError(f"unknown source coverage status for {source}")
        if bool(raw.get("truncated")) and raw.get("status") == "complete":
            raise ReviewValidationError(f"truncated source cannot be complete: {source}")
        normalized_outcomes[str(source)] = {
            "status": raw["status"],
            "paper_count": int(raw.get("paper_count") or 0),
            "error_count": int(raw.get("error_count") or 0),
            "truncated": bool(raw.get("truncated")),
            "truncation_reasons": list(raw.get("truncation_reasons") or []),
        }
    source_config = effective.get("sources")
    source_config = source_config if isinstance(source_config, dict) else {}
    expected_sources = set()
    if bool(source_config.get("pubmed_enabled", True)):
        expected_sources.add("pubmed")
    if bool(source_config.get("biorxiv_enabled", True)):
        expected_sources.add("biorxiv")
    if set(normalized_outcomes) != expected_sources:
        raise ReviewValidationError(
            "source coverage does not match enabled sources: "
            f"expected {sorted(expected_sources)}, got {sorted(normalized_outcomes)}"
        )
    if not any(item["status"] in {"complete", "degraded"} for item in normalized_outcomes.values()):
        raise ReviewValidationError("no configured source completed fetch")

    if not enriched:
        zero_is_confirmed = (
            fetch_status == "success"
            and fetch_stage.get("status") == "complete"
            and enrich_stage.get("status") == "complete"
            and int(status.get("source_fetch_error_count") or 0) == 0
            and all(
                item["status"] == "complete" and not item["truncated"]
                for item in normalized_outcomes.values()
            )
        )
        if not zero_is_confirmed:
            raise ReviewValidationError(
                "zero candidates require complete coverage from every configured source"
            )
    return enriched_path, enriched, {
        "fetch_status": fetch_status,
        "source_outcomes": normalized_outcomes,
        "source_fetch_error_count": int(status.get("source_fetch_error_count") or 0),
    }


def _prepare_review(run_dir: str | Path) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    source_path, candidates_raw, source_coverage = _validate_upstream_inputs(
        manifest_path, manifest
    )
    generation = begin_review_generation(manifest_path)
    manifest = read_json_object(manifest_path)
    candidates = [_candidate_record(item) for item in candidates_raw]
    paper_ids = [item["paper_id"] for item in candidates]
    if len(paper_ids) != len(set(paper_ids)):
        raise ReviewValidationError("candidate paper identities are not unique")

    concept_registry = load_library_registry()
    allowed_concepts = concept_registry["allowed_names"]
    review_dir = run_root / "review"
    decisions_path = review_dir / "decisions.json"
    audit_path = review_dir / "independent-audit.json"
    effective = read_json_object(manifest["artifacts"]["effective-inputs"]["path"])
    preferences = effective.get("daily_papers") or {}
    interests = normalize_string_list(preferences.get("research_interests"))
    search_terms = normalize_string_list(
        effective.get("keywords_override") or preferences.get("keywords")
    )
    research_context = {
        "status": "explicit" if interests else ("keywords_only" if search_terms else "unspecified"),
        "research_interests": interests,
        "retrieval_keywords": search_terms,
        "source": "effective-inputs",
        "source_sha256": manifest["artifacts"]["effective-inputs"]["sha256"],
    }
    job = {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "run_id": manifest["run_id"],
        "review_generation": generation,
        "report_date": manifest["report_date"],
        "days": manifest["days"],
        "window": manifest["window"],
        "library_status": concept_registry["status"],
        "allowed_library_concepts": allowed_concepts,
        "library_concept_records": concept_registry["concepts"],
        "library_aliases": concept_registry["aliases"],
        "ambiguous_library_aliases": concept_registry["ambiguous_aliases"],
        "source_coverage": source_coverage,
        "research_context": research_context,
        "candidates": candidates,
    }
    job_hash = hashlib.sha256(
        json.dumps(job, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    job_path = review_dir / "jobs" / f"review-job-{job_hash[:16]}.json"
    instructions_path = review_dir / "jobs" / f"INSTRUCTIONS-{job_hash[:16]}.md"
    audit_instructions_path = review_dir / "jobs" / f"AUDIT-{job_hash[:16]}.md"
    atomic_write_json(job_path, job)
    atomic_write_text(instructions_path, _instructions(job_path, decisions_path))
    atomic_write_text(
        audit_instructions_path,
        _audit_instructions(job_path, decisions_path, audit_path),
    )
    job_artifact_id = f"review-job-{job_hash[:16]}"
    register_artifact(
        manifest_path,
        job_artifact_id,
        job_path,
        producer="review-prepare",
        parents=["enriched-candidates", "effective-inputs"],
        artifact_kind="review_job",
    )
    register_artifact(
        manifest_path,
        f"review-audit-instructions-{job_hash[:16]}",
        audit_instructions_path,
        producer="review-prepare",
        parents=[job_artifact_id],
    )
    register_artifact(
        manifest_path,
        f"review-instructions-{job_hash[:16]}",
        instructions_path,
        producer="review-prepare",
        parents=[job_artifact_id],
    )
    set_current_review_artifact(
        manifest_path, "current_review_job", job_artifact_id, generation
    )
    update_stage(
        manifest_path,
        "review",
        "running",
        details={"state": "awaiting_author", "generation": generation},
    )

    if not candidates:
        zero_decisions = validate_decisions(
            job,
            {
                "schema_version": REVIEW_SCHEMA_VERSION,
                "run_id": manifest["run_id"],
                "result_type": "system_zero_result",
                "author_id": "system-zero-result",
                "daily_judgment": "本时间窗口没有论文达到当前的相关性与证据门槛。",
                "papers": [],
            },
        )
        atomic_write_json(decisions_path, zero_decisions)
        frozen_hash = hashlib.sha256(stable_json_bytes(zero_decisions)).hexdigest()
        frozen_path = review_dir / "frozen" / f"decisions-{frozen_hash[:16]}.json"
        atomic_write_json(frozen_path, zero_decisions)
        frozen_id = f"review-frozen-decisions-g{generation}-{frozen_hash[:16]}"
        register_artifact(
            manifest_path,
            frozen_id,
            frozen_path,
            producer="system-zero-result",
            parents=[job_artifact_id],
            artifact_kind="system_zero_result",
        )
        set_current_review_artifact(
            manifest_path, "current_review_frozen_decisions", frozen_id, generation
        )
        attestation_path = review_dir / f"system-zero-result-g{generation}.json"
        atomic_write_json(
            attestation_path,
            {
                "schema_version": 1,
                "result_type": "system_zero_result",
                "run_id": manifest["run_id"],
                "review_generation": generation,
                "frozen_decisions_sha256": sha256_file(frozen_path),
                "source_coverage": source_coverage,
            },
        )
        attestation_id = f"system-zero-result-{sha256_file(attestation_path)[:16]}"
        register_artifact(
            manifest_path,
            attestation_id,
            attestation_path,
            producer="review-zero-result-gate",
            parents=[job_artifact_id, frozen_id],
            artifact_kind="system_zero_result_attestation",
        )
        # workflow_state uses this generic gate pointer for every review publication.
        set_current_review_artifact(
            manifest_path, "current_review_challenge", attestation_id, generation
        )
    return {
        "status": "ready_to_finalize" if not candidates else "awaiting_agent",
        "job_path": str(job_path),
        "instructions_path": str(instructions_path),
        "decisions_path": str(decisions_path),
        "audit_path": str(audit_path),
        "audit_instructions_path": str(audit_instructions_path),
        "paper_count": len(candidates),
        "review_generation": generation,
        "job_artifact_id": job_artifact_id,
        "next_command": "review-finalize" if not candidates else "author_must_write_decisions",
    }


def prepare_review(run_dir: str | Path) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    try:
        return _prepare_review(run_root)
    except (WorkflowStateError, OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        failure = exc if isinstance(exc, WorkflowStateError) else ReviewValidationError(str(exc))
        update_stage(
            manifest_path,
            "review",
            "failed",
            error=str(failure),
            details={"state": "preparation_failed"},
        )
        update_run_status(manifest_path, "failed", error=f"review prepare: {failure}")
        raise failure


def prepare_review_audit(run_dir: str | Path, auditor_id: str) -> dict[str, Any]:
    """Freeze normalized decisions and issue a one-time token to a fresh auditor."""
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    generation = int(manifest.get("review_generation", 0))
    job_artifact_id = str(manifest.get("current_review_job") or "")
    if not job_artifact_id or not verify_artifact(manifest_path, job_artifact_id):
        raise ReviewValidationError("current review job is missing or changed")
    job_path = Path(manifest["artifacts"][job_artifact_id]["path"])
    job = read_json_object(job_path)
    if int(job.get("review_generation", -1)) != generation:
        raise ReviewValidationError("review job generation is stale")
    decisions_path = run_root / "review" / "decisions.json"
    decisions = validate_decisions(job, read_json_object(decisions_path))
    if decisions["result_type"] == "system_zero_result":
        raise ReviewValidationError("system zero-result does not use an independent Agent audit")
    frozen_hash = hashlib.sha256(stable_json_bytes(decisions)).hexdigest()
    frozen_path = (
        run_root
        / "review"
        / "frozen"
        / f"decisions-g{generation}-{frozen_hash[:16]}.json"
    )
    atomic_write_json(frozen_path, decisions)
    frozen_id = f"review-frozen-decisions-g{generation}-{frozen_hash[:16]}"
    register_artifact(
        manifest_path,
        frozen_id,
        frozen_path,
        producer="review-author-freeze",
        parents=[job_artifact_id],
        artifact_kind="frozen_review_decisions",
    )
    set_current_review_artifact(
        manifest_path, "current_review_frozen_decisions", frozen_id, generation
    )
    audit_job = {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "subject_id": job["run_id"],
        "frozen_decisions_path": str(frozen_path),
        "frozen_artifact_sha256": sha256_file(frozen_path),
        "evidence_sha256": sha256_file(job_path),
        "claims": review_release_claims(decisions),
        "allowed_evidence": review_audit_evidence(job, decisions),
    }
    audit_job_path = (
        run_root
        / "review"
        / "audit"
        / f"audit-job-g{generation}-{frozen_hash[:16]}.json"
    )
    atomic_write_json(audit_job_path, audit_job)
    audit_job_id = (
        f"review-audit-job-g{generation}-{sha256_file(audit_job_path)[:16]}"
    )
    register_artifact(
        manifest_path,
        audit_job_id,
        audit_job_path,
        producer="review-audit-controller",
        parents=[job_artifact_id, frozen_id],
        artifact_kind="review_audit_job",
    )
    challenge_path = run_root / "review" / f"audit-challenge-g{generation}-{frozen_hash[:16]}.json"
    issued = issue_audit_challenge(
        subject_id=str(job["run_id"]),
        author_id=str(decisions["author_id"]),
        auditor_id=auditor_id,
        frozen_artifact_path=frozen_path,
        evidence_sha256=sha256_file(job_path),
        challenge_path=challenge_path,
    )
    challenge_id = f"review-audit-challenge-{sha256_file(challenge_path)[:16]}"
    register_artifact(
        manifest_path,
        challenge_id,
        challenge_path,
        producer="review-audit-controller",
        parents=[job_artifact_id, frozen_id, audit_job_id],
        artifact_kind="audit_challenge",
    )
    set_current_review_artifact(
        manifest_path, "current_review_challenge", challenge_id, generation
    )
    update_stage(
        manifest_path,
        "review",
        "running",
        details={
            "state": "awaiting_independent_auditor",
            "generation": generation,
            "auditor_id": issued["auditor_id"],
        },
    )
    return {
        "status": "awaiting_independent_auditor",
        "review_generation": generation,
        "auditor_id": issued["auditor_id"],
        "audit_token": issued["audit_token"],
        "job_path": str(job_path),
        "frozen_decisions_path": str(frozen_path),
        "audit_job_path": str(audit_job_path),
        "challenge_path": str(challenge_path),
        "audit_path": str(run_root / "review" / "independent-audit.json"),
        "audit_instructions_path": str(
            run_root
            / "review"
            / "jobs"
            / f"AUDIT-{hashlib.sha256(stable_json_bytes(job)).hexdigest()[:16]}.md"
        ),
    }


def _validate_prose(
    field: str,
    value: Any,
    minimum: int,
    maximum: int = 260,
    *,
    sentence_range: tuple[int, int] | None = None,
) -> str:
    text = normalize_text(value)
    if len(text) < minimum:
        raise ReviewValidationError(f"{field} is too short")
    if len(text) > maximum:
        raise ReviewValidationError(f"{field} is too long")
    lowered = text.casefold()
    if any(marker.casefold() in lowered for marker in PLACEHOLDER_MARKERS):
        raise ReviewValidationError(f"{field} contains a placeholder")
    if len(re.findall(r"[\u3400-\u9fff]", text)) < min(8, minimum // 2):
        raise ReviewValidationError(f"{field} must be written as substantive Chinese prose")
    if sentence_range is not None:
        if re.search(r"[。！？!?]{2,}", text):
            raise ReviewValidationError(f"{field} contains repeated sentence punctuation")
        parts = re.split(r"([。！？!?])", text)
        complete_segments = [parts[index].strip() for index in range(0, len(parts) - 1, 2)]
        has_unterminated_tail = bool(parts[-1].strip())
        sentence_count = len(complete_segments)
        minimum_sentences, maximum_sentences = sentence_range
        if (
            has_unterminated_tail
            or any(not segment for segment in complete_segments)
            or not minimum_sentences <= sentence_count <= maximum_sentences
        ):
            raise ReviewValidationError(
                f"{field} must contain {minimum_sentences}-{maximum_sentences} complete sentences"
            )
    return text


def _validate_evidence_basis(
    paper_id: str, candidate: dict[str, Any], value: Any
) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise ReviewValidationError(f"evidence_basis[{paper_id}] must be a nonempty array")
    normalized: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            raise ReviewValidationError(f"evidence_basis[{paper_id}] entries must be objects")
        source = str(raw.get("source") or "")
        if source not in {"title", "abstract"}:
            raise ReviewValidationError(f"invalid evidence source for {paper_id}: {source}")
        quote = normalize_text(raw.get("quote"))
        source_text = normalize_text(candidate.get(source))
        minimum = 1 if source == "title" else 18
        start = source_text.find(quote)
        if len(quote) < minimum or start < 0:
            raise ReviewValidationError(
                f"evidence quote for {paper_id} is not an exact {source} substring"
            )
        end = start + len(quote)
        source_sha256 = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
        supports = normalize_string_list(raw.get("supports"))
        if not supports or any(field not in EVIDENCE_BOUND_FIELDS for field in supports):
            raise ReviewValidationError(
                f"evidence supports for {paper_id} must name scientific output fields"
            )
        if source == "title" and any(
            field in {"method", "principal_finding", "why_read", "evidence_boundary"}
            for field in supports
        ):
            raise ReviewValidationError(
                f"title evidence cannot support method or principal_finding for {paper_id}"
            )
        normalized.append(
            {
                "source": source,
                "quote": quote,
                "supports": supports,
                "source_start": start,
                "source_end": end,
                "source_sha256": source_sha256,
                "quote_sha256": hashlib.sha256(quote.encode("utf-8")).hexdigest(),
            }
        )
    if candidate["available_evidence"] == "abstract" and not any(
        item["source"] == "abstract" for item in normalized
    ):
        raise ReviewValidationError(f"abstract evidence is required for {paper_id}")
    asserted_fields = (
        EVIDENCE_BOUND_FIELDS
        if candidate["available_evidence"] == "abstract"
        else {"study_system"}
    )
    covered = {
        field
        for item in normalized
        for field in item["supports"]
        if item["source"] == "abstract" or field not in {"method", "principal_finding"}
    }
    missing = sorted(asserted_fields - covered)
    if missing:
        raise ReviewValidationError(
            f"scientific fields lack evidence anchors for {paper_id}: {', '.join(missing)}"
        )
    return normalized


def validate_decisions(job: dict[str, Any], decisions: dict[str, Any]) -> dict[str, Any]:
    if decisions.get("schema_version") != REVIEW_SCHEMA_VERSION:
        raise ReviewValidationError("unsupported decisions schema version")
    if decisions.get("run_id") != job.get("run_id"):
        raise ReviewValidationError("decisions run_id does not match review job")
    papers = decisions.get("papers")
    if not isinstance(papers, list):
        raise ReviewValidationError("decisions papers must be an array")
    expected = {item["paper_id"]: item for item in job.get("candidates", [])}
    actual_ids = [str(item.get("paper_id") or "") for item in papers if isinstance(item, dict)]
    if len(actual_ids) != len(papers) or set(actual_ids) != set(expected) or len(actual_ids) != len(set(actual_ids)):
        raise ReviewValidationError("decisions must contain exactly one record per candidate")

    result_type = normalize_text(decisions.get("result_type") or "review")
    if expected and result_type != "review":
        raise ReviewValidationError("nonempty decisions must use result_type review")
    if not expected and result_type != "system_zero_result":
        raise ReviewValidationError("empty decisions must use result_type system_zero_result")
    daily_minimum = 20 if expected else 10
    normalized = {
        "schema_version": REVIEW_SCHEMA_VERSION,
        "run_id": job["run_id"],
        "result_type": result_type,
        "author_id": normalize_text(decisions.get("author_id")),
        "daily_judgment": _validate_prose(
            "daily_judgment",
            decisions.get("daily_judgment"),
            daily_minimum,
            360,
            sentence_range=(2, 4) if expected else (1, 1),
        ),
        "papers": [],
    }
    if len(normalized["author_id"]) < 8:
        raise ReviewValidationError("decisions require a stable author_id")
    if not expected and normalized["author_id"] != "system-zero-result":
        raise ReviewValidationError("zero result must be authored by the system zero-result gate")
    allowed = {item.casefold(): item for item in job.get("allowed_library_concepts", [])}
    concept_records = {
        normalize_text(item.get("name")).casefold(): item
        for item in job.get("library_concept_records", [])
        if isinstance(item, dict) and normalize_text(item.get("name"))
    }
    for raw in papers:
        paper_id = str(raw["paper_id"])
        candidate = expected[paper_id]
        decision = str(raw.get("decision") or "")
        confidence = str(raw.get("confidence") or "")
        if decision not in DECISIONS:
            raise ReviewValidationError(f"invalid decision for {paper_id}: {decision}")
        if confidence not in CONFIDENCE_LEVELS:
            raise ReviewValidationError(f"invalid confidence for {paper_id}: {confidence}")
        if candidate["available_evidence"] == "metadata":
            if decision != "skip" or confidence != "low":
                raise ReviewValidationError(
                    f"metadata-only candidate {paper_id} must be skip with low confidence"
                )
            study_system = f"题名所示对象：{candidate['title'] or '未提供题名'}"
            research_question = method = principal_finding = UNKNOWN_EVIDENCE_TEXT
            why_read = METADATA_WHY
            evidence_boundary = METADATA_BOUNDARY
        elif confidence == "high":
            raise ReviewValidationError(
                f"abstract-only candidate {paper_id} cannot use high confidence"
            )
        else:
            study_system = _validate_prose(
                f"study_system[{paper_id}]", raw.get("study_system"), 8
            )
            research_question = _validate_prose(
                f"research_question[{paper_id}]", raw.get("research_question"), 12
            )
            method = _validate_prose(f"method[{paper_id}]", raw.get("method"), 12)
            principal_finding = _validate_prose(
                f"principal_finding[{paper_id}]", raw.get("principal_finding"), 16
            )
            why_read = _validate_prose(f"why_read[{paper_id}]", raw.get("why_read"), 18)
            evidence_boundary = _validate_prose(
                f"evidence_boundary[{paper_id}]", raw.get("evidence_boundary"), 16
            )
            if len(study_system) + len(principal_finding) > 180:
                raise ReviewValidationError(
                    f"one-glance summary is too long for {paper_id}"
                )
        evidence_basis = _validate_evidence_basis(
            paper_id, candidate, raw.get("evidence_basis")
        )
        selected_concepts = (
            [] if candidate["available_evidence"] == "metadata"
            else normalize_string_list(raw.get("library_concepts"))
        )
        invalid = [item for item in selected_concepts if item.casefold() not in allowed]
        if invalid:
            raise ReviewValidationError(
                f"unknown Library concepts for {paper_id}: {', '.join(invalid)}"
            )
        unusable = [
            item
            for item in selected_concepts
            if not concept_records.get(item.casefold(), {}).get("evidence_usable")
            or not normalize_text(
                concept_records.get(item.casefold(), {}).get("evidence_excerpt")
            )
        ]
        if unusable:
            raise ReviewValidationError(
                f"Library concepts lack usable frozen evidence for {paper_id}: "
                + ", ".join(unusable)
            )
        normalized["papers"].append(
            {
                "paper_id": paper_id,
                "decision": decision,
                "study_system": study_system,
                "research_question": research_question,
                "method": method,
                "principal_finding": principal_finding,
                "why_read": why_read,
                "evidence_boundary": evidence_boundary,
                "library_concepts": [allowed[item.casefold()] for item in selected_concepts],
                "confidence": confidence,
                "evidence_basis": evidence_basis,
            }
        )
    return normalized


def review_release_claims(decisions: dict[str, Any]) -> dict[str, str]:
    if not decisions.get("papers"):
        return {}
    claims = {"daily_judgment": decisions["daily_judgment"]}
    for paper in decisions.get("papers", []):
        prefix = paper["paper_id"]
        claims[f"{prefix}.decision"] = paper["decision"]
        claims[f"{prefix}.confidence"] = paper["confidence"]
        for index, concept in enumerate(paper.get("library_concepts", [])):
            claims[f"{prefix}.library_concepts.{index}"] = concept
        if paper.get("principal_finding") == UNKNOWN_EVIDENCE_TEXT:
            continue
        for field in EVIDENCE_BOUND_FIELDS:
            claims[f"{prefix}.{field}"] = paper[field]
    return claims


def review_audit_evidence(
    job: dict[str, Any], decisions: dict[str, Any]
) -> dict[str, dict[str, str]]:
    candidates = {item["paper_id"]: item for item in job.get("candidates", [])}
    all_evidence: dict[str, str] = {}
    paper_anchors: dict[str, dict[str, dict[str, str]]] = {}
    decision_by_id = {item["paper_id"]: item for item in decisions.get("papers", [])}
    for paper_id, candidate in candidates.items():
        by_field: dict[str, dict[str, str]] = {field: {} for field in EVIDENCE_BOUND_FIELDS}
        for anchor in decision_by_id.get(paper_id, {}).get("evidence_basis", []):
            ref = (
                f"paper:{paper_id}:{anchor['source']}:"
                f"{anchor['source_start']}:{anchor['source_end']}:"
                f"{anchor['quote_sha256'][:12]}"
            )
            for supported_field in anchor["supports"]:
                by_field.setdefault(supported_field, {})[ref] = anchor["quote"]
            all_evidence[ref] = anchor["quote"]
        title = normalize_text(candidate.get("title"))
        if title:
            all_evidence[f"paper:{paper_id}:metadata:title"] = title
        paper_anchors[paper_id] = by_field

    concept_records = {
        normalize_text(item.get("name")): item
        for item in job.get("library_concept_records", [])
        if isinstance(item, dict)
    }
    result: dict[str, dict[str, str]] = {}
    for field in review_release_claims(decisions):
        if field == "daily_judgment":
            result[field] = dict(all_evidence)
            continue
        matching = next((paper_id for paper_id in candidates if field.startswith(paper_id + ".")), "")
        suffix = field[len(matching) + 1 :] if matching else ""
        if suffix in EVIDENCE_BOUND_FIELDS:
            result[field] = dict(paper_anchors.get(matching, {}).get(suffix, {}))
        elif suffix in {"decision", "confidence"}:
            result[field] = {
                ref: quote
                for anchors in paper_anchors.get(matching, {}).values()
                for ref, quote in anchors.items()
            }
        elif suffix.startswith("library_concepts."):
            index = int(suffix.rsplit(".", 1)[1])
            concept_name = decision_by_id[matching]["library_concepts"][index]
            concept = concept_records.get(concept_name, {})
            pool = {
                ref: quote
                for anchors in paper_anchors.get(matching, {}).values()
                for ref, quote in anchors.items()
            }
            concept_ref = f"{concept.get('concept_id', '')}:excerpt"
            pool[concept_ref] = normalize_text(concept.get("evidence_excerpt"))
            result[field] = pool
        else:
            title_ref = f"paper:{matching}:metadata:title"
            title = normalize_text(candidates.get(matching, {}).get("title"))
            result[field] = {title_ref: title} if title else {}
    return result


def validate_review_audit(
    job: dict[str, Any],
    decisions: dict[str, Any],
    audit: dict[str, Any],
    *,
    frozen_path: Path,
    challenge: dict[str, Any],
) -> dict[str, Any]:
    try:
        validate_audit_challenge(
            challenge=challenge,
            subject_id=str(job["run_id"]),
            author_id=str(decisions["author_id"]),
            auditor_id=str(audit.get("auditor_id") or ""),
            audit_token=str(audit.get("audit_token") or ""),
            frozen_artifact_path=frozen_path,
            evidence_sha256=sha256_file(Path(job["_job_path"])),
        )
        validated = validate_independent_audit(
            subject_id=str(job["run_id"]),
            author_id=str(decisions["author_id"]),
            claims=review_release_claims(decisions),
            frozen_artifact_sha256=sha256_file(frozen_path),
            evidence_sha256=sha256_file(Path(job["_job_path"])),
            allowed_evidence=review_audit_evidence(job, decisions),
            expected_auditor_id=str(challenge["auditor_id"]),
            expected_token_sha256=str(challenge["token_sha256"]),
            audit=audit,
        )
        fields = {item["field"]: item for item in validated["fields"]}
        for field in review_release_claims(decisions):
            if ".library_concepts." not in field:
                continue
            entry = fields[field]
            refs = entry["evidence_refs"]
            quotes = set(entry["evidence_quotes"])
            allowed = review_audit_evidence(job, decisions)[field]
            has_paper = any(
                ref.startswith("paper:") and allowed.get(ref) in quotes for ref in refs
            )
            has_concept = any(
                ref.startswith("concept:") and allowed.get(ref) in quotes for ref in refs
            )
            if not has_paper or not has_concept:
                raise IndependentAuditError(
                    f"Library concept audit requires paper and concept evidence for {field}"
                )
        return validated
    except (IndependentAuditError, AuditChallengeError) as exc:
        raise ReviewValidationError(str(exc)) from exc


def _markdown_text(value: Any) -> str:
    return html.escape(normalize_text(value), quote=False).replace("[", "\\[").replace("]", "\\]")


def _safe_url(value: Any) -> str:
    url = normalize_text(value)
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return quote(url, safe=":/?&=%#@+;,~.-_")


def _concept_link(name: str) -> str:
    label = _markdown_text(name)
    if not re.search(r"[\[\]|#^\r\n]", name):
        return f"[[{name}]]"
    return label


def _links(paper: dict[str, Any]) -> str:
    links = []
    primary_url = _safe_url(paper.get("primary_url"))
    if primary_url:
        links.append(f"[原始页面]({primary_url})")
    if paper.get("doi"):
        links.append(f"[DOI](https://doi.org/{quote(str(paper['doi']), safe='/.-_')})")
    if str(paper.get("pmid") or "").isdigit():
        links.append(f"[PubMed](https://pubmed.ncbi.nlm.nih.gov/{paper['pmid']}/)")
    return " · ".join(links) or "-"


def _table_cell(value: Any) -> str:
    return _markdown_text(value).replace("|", "\\|")


def _plain_summary(item: dict[str, Any]) -> str:
    study_system = item["study_system"].rstrip("。；;")
    return f"对象：{study_system}；发现：{item['principal_finding']}"


def _evidence_lines(item: dict[str, Any]) -> list[str]:
    labels = {
        "study_system": "研究对象",
        "research_question": "研究问题",
        "method": "方法",
        "principal_finding": "主要发现",
        "why_read": "阅读判断",
        "evidence_boundary": "证据边界",
    }
    lines: list[str] = []
    for anchor in item.get("evidence_basis", []):
        supported = "、".join(labels.get(name, name) for name in anchor["supports"])
        lines.append(f"- {_markdown_text(supported)}：{_markdown_text(anchor['quote'])}")
    return lines


def render_review(
    job: dict[str, Any],
    decisions: dict[str, Any],
    note_paths: dict[str, str] | None = None,
    independent_audit: dict[str, Any] | None = None,
) -> str:
    note_paths = note_paths or {}
    audit_label = ""
    if decisions.get("result_type") == "system_zero_result":
        audit_label = "> 本期候选数为 0；抓取与富化覆盖已确认完整。"
    coverage = job.get("source_coverage")
    coverage_warning = ""
    if isinstance(coverage, dict):
        outcomes = coverage.get("source_outcomes")
        incomplete = [
            name
            for name, result in (outcomes.items() if isinstance(outcomes, dict) else [])
            if not isinstance(result, dict) or result.get("status") != "complete"
        ]
        if coverage.get("fetch_status") == "degraded" or incomplete:
            coverage_warning = (
                "> **来源覆盖不完整**：以下来源未完整抓取："
                + "、".join(sorted(incomplete or ["未知来源"]))
                + "。本页仅代表已成功获取的候选，不能视为完整文献面。"
            )
    candidates = {item["paper_id"]: item for item in job.get("candidates", [])}
    ordered = {name: [] for name in DECISIONS}
    for item in decisions["papers"]:
        ordered[item["decision"]].append(item)
    lines = [
        "---",
        f"date: {job['report_date']}",
        f"run_id: {job['run_id']}",
        "tags: [daily-papers]",
        f"paper_count: {len(decisions['papers'])}",
        "---",
        "",
        f"# {job['report_date']} 论文推荐",
        "",
        "## 今日判断",
        "",
        _markdown_text(decisions["daily_judgment"]),
        *(["", audit_label] if audit_label else []),
        *(["", coverage_warning] if coverage_warning else []),
        "",
        "## 一眼分流",
        "",
        "| 判断 | 论文 | 一句话讲清 |",
        "| --- | --- | --- |",
    ]
    for decision_name in ("must_read", "worth_read"):
        for item in ordered[decision_name]:
            paper = candidates[item["paper_id"]]
            lines.append(
                f"| {DECISION_LABELS[decision_name]} | {_table_cell(paper['title'])} | "
                f"{_table_cell(_plain_summary(item))} |"
            )
    if not decisions["papers"]:
        lines.append("| - | 本期无合格论文 | - |")
    elif not ordered["must_read"] and not ordered["worth_read"]:
        lines.append("| - | 本期没有优先阅读项 | 跳过原因见下方 |")

    for decision_name in DECISIONS:
        items = ordered[decision_name]
        if not items:
            continue
        lines.extend(["", f"## {DECISION_LABELS[decision_name]}", ""])
        if decision_name == "skip":
            lines.extend(["<details>", f"<summary>查看 {len(items)} 篇及跳过原因</summary>", ""])
            for item in items:
                paper = candidates[item["paper_id"]]
                lines.extend([
                    f"- **{_markdown_text(paper['title'])}**：{_markdown_text(item['why_read'])}  ",
                    f"  证据边界：{_markdown_text(item['evidence_boundary'])}（置信度：{CONFIDENCE_LABELS[item['confidence']]}）  ",
                    f"  {_markdown_text(paper['journal'])} · {_markdown_text(paper['date'])} · "
                    f"PMID `{pubmed_id(paper) or '-'}` · DOI `{_markdown_text(paper['doi'] or '-')}` · {_links(paper)}",
                ])
            lines.extend(["", "</details>"])
            continue
        for index, item in enumerate(items, 1):
            paper = candidates[item["paper_id"]]
            paper_keywords = "、".join(_markdown_text(value) for value in paper["paper_keywords"]) or "未提供"
            concepts = "、".join(_concept_link(name) for name in item["library_concepts"])
            if not concepts:
                concepts = "Library 暂无可确认的对应概念"
            note_path = note_paths.get(item["paper_id"], "")
            note_line = (
                f"**必读笔记**：[[{_markdown_text(Path(note_path).stem)}]]"
                if note_path and decision_name == "must_read"
                else ""
            )
            lines.extend(
                [
                    f"### {index}. {_markdown_text(paper['title'])}",
                    "",
                    f"**研究对象**：{_markdown_text(item['study_system'])}",
                    "",
                    f"**研究问题**：{_markdown_text(item['research_question'])}",
                    "",
                    f"**关键方法**：{_markdown_text(item['method'])}",
                    "",
                    f"**主要发现**：{_markdown_text(item['principal_finding'])}",
                    "",
                    f"**为什么读 / 为什么跳过**：{_markdown_text(item['why_read'])}",
                    "",
                    f"**证据边界**：{_markdown_text(item['evidence_boundary'])}（判断置信度：{CONFIDENCE_LABELS[item['confidence']]}）",
                    "",
                    f"**Library 连接**：{concepts}",
                    *( ["", note_line] if note_line else [] ),
                    "",
                    "<details>",
                    "<summary>原文证据与论文来源</summary>",
                    "",
                    *_evidence_lines(item),
                    "",
                    f"- 论文关键词：{paper_keywords}",
                    f"- 来源：{_markdown_text(paper['source'])} · {_markdown_text(paper['journal'])} · {_markdown_text(paper['date'])}",
                    f"- 标识：PMID `{pubmed_id(paper) or '-'}` · DOI `{_markdown_text(paper['doi'] or '-')}`",
                    f"- 链接：{_links(paper)}",
                    f"- CAS 分区：{_markdown_text(paper['cas_quartile'] or '-')}",
                    "",
                    "</details>",
                    "",
                ]
            )
    return "\n".join(lines).rstrip() + "\n"



def has_recommendations(decisions: dict[str, Any]) -> bool:
    """True when the review kept at least one must-read or worth-read paper."""
    for item in decisions.get("papers") or []:
        if isinstance(item, dict) and item.get("decision") in {"must_read", "worth_read"}:
            return True
    return False


def fetch_window_report(
    manifest: dict[str, Any],
    job: dict[str, Any],
    counts: dict[str, int],
) -> dict[str, Any]:
    """Chat-facing counts: fetched per source, triage hits, and the date window."""
    fetched = {"pubmed": 0, "biorxiv": 0}
    status: dict[str, Any] | None = None
    try:
        record = (manifest.get("artifacts") or {}).get("fetch-status")
        path = Path(str((record or {}).get("path") or ""))
        if path.is_file():
            status = read_json_object(path)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        status = None
    if isinstance(status, dict):
        pubmed = status.get("pubmed_stats") or {}
        biorxiv = status.get("biorxiv_stats") or {}
        if isinstance(pubmed, dict):
            fetched["pubmed"] = int(pubmed.get("fetched_id_count") or 0)
        if isinstance(biorxiv, dict):
            fetched["biorxiv"] = int(biorxiv.get("raw_total") or 0)
    else:
        outcomes = ((job.get("source_coverage") or {}).get("source_outcomes") or {})
        if isinstance(outcomes, dict):
            for name in fetched:
                item = outcomes.get(name)
                if isinstance(item, dict):
                    fetched[name] = int(item.get("paper_count") or 0)
    recommended = int(counts.get("must_read") or 0) + int(counts.get("worth_read") or 0)
    return {
        "fetched": fetched,
        "relevant": len(job.get("candidates") or []),
        "recommended": recommended,
        "window": job.get("window"),
        "days": job.get("days"),
        "report_date": job.get("report_date"),
    }


def finalize_review(run_dir: str | Path, output_path: str | Path | None = None) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    generation = int(manifest.get("review_generation", 0))
    job_artifact_id = str(manifest.get("current_review_job") or "")
    frozen_id = str(manifest.get("current_review_frozen_decisions") or "")
    challenge_id = str(manifest.get("current_review_challenge") or "")

    def record_failure(exc: Exception, state_name: str, **details: Any) -> bool:
        with locked_manifest(manifest_path) as current:
            if (
                int(current.get("review_generation", 0)) != generation
                or str(current.get("current_review_job") or "") != job_artifact_id
            ):
                return False
            clean_error = str(exc)[-6000:]
            current["stages"]["review"].update(
                {
                    "status": "failed",
                    "error": clean_error,
                    "updated_at": utc_now(),
                    "details": {"state": state_name, **details},
                }
            )
            current["status"] = "failed"
            current["error"] = f"review finalize: {clean_error}"
            return True

    try:
        for artifact_id, label in (
            (job_artifact_id, "review job"),
            (frozen_id, "frozen review decisions"),
            (challenge_id, "review publication gate"),
        ):
            if not artifact_id or not verify_artifact(manifest_path, artifact_id):
                raise ReviewValidationError(f"{label} is missing or changed")
        job_path = Path(manifest["artifacts"][job_artifact_id]["path"])
        decisions_path = Path(manifest["artifacts"][frozen_id]["path"])
        gate_path = Path(manifest["artifacts"][challenge_id]["path"])
    except Exception as exc:
        record_failure(exc, "finalization_failed")
        raise
    audit_path = run_root / "review" / "independent-audit.json"
    job = read_json_object(job_path)
    job["_job_path"] = str(job_path)
    try:
        decisions = validate_decisions(job, read_json_object(decisions_path))
        mutable_decisions_path = run_root / "review" / "decisions.json"
        if mutable_decisions_path.is_file():
            mutable_decisions = validate_decisions(
                job, read_json_object(mutable_decisions_path)
            )
            if stable_json_bytes(mutable_decisions) != stable_json_bytes(decisions):
                raise ReviewValidationError(
                    "decisions changed after the author artifact was frozen"
                )
        if decisions["result_type"] == "system_zero_result":
            gate = read_json_object(gate_path)
            expected_gate = {
                "result_type": "system_zero_result",
                "run_id": job["run_id"],
                "review_generation": generation,
                "frozen_decisions_sha256": sha256_file(decisions_path),
                "source_coverage": job["source_coverage"],
            }
            if any(gate.get(key) != value for key, value in expected_gate.items()):
                raise ReviewValidationError("system zero-result attestation is invalid or stale")
            independent_audit = None
            accepted_audit = gate
        else:
            independent_audit = validate_review_audit(
                job,
                decisions,
                read_json_object(audit_path),
                frozen_path=decisions_path,
                challenge=load_audit_challenge(gate_path),
            )
            accepted_audit = independent_audit
        accepted_hash = hashlib.sha256(
            json.dumps(decisions, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        accepted_path = run_root / "review" / "accepted" / f"decisions-{accepted_hash[:16]}.json"
        atomic_write_json(accepted_path, decisions)
        audit_hash = hashlib.sha256(
            json.dumps(accepted_audit, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        accepted_audit_path = (
            run_root / "review" / "accepted" / f"audit-{audit_hash[:16]}.json"
        )
        atomic_write_json(accepted_audit_path, accepted_audit)
        consumption_path = (
            run_root / "review" / "accepted" / f"audit-consumption-g{generation}.json"
        )
        if decisions["result_type"] == "system_zero_result":
            atomic_write_json(
                consumption_path,
                {
                    "schema_version": 1,
                    "result_type": "system_zero_result",
                    "attestation_sha256": sha256_file(gate_path),
                    "accepted_attestation_sha256": sha256_file(accepted_audit_path),
                },
            )
        else:
            consume_audit_challenge(gate_path, accepted_audit_path, consumption_path)
        consumption_id = (
            f"review-audit-consumption-g{generation}-"
            f"{sha256_file(consumption_path)[:16]}"
        )
        register_artifact(
            manifest_path,
            consumption_id,
            consumption_path,
            producer="review-audit-controller",
            parents=[challenge_id],
            artifact_kind="audit_consumption",
        )
        candidates = {item["paper_id"]: item for item in job.get("candidates", [])}
        counts = {name: 0 for name in DECISIONS}
        must_read_papers = []
        for decision in decisions["papers"]:
            counts[decision["decision"]] += 1
            if decision["decision"] == "must_read":
                must_read_papers.append(candidates[decision["paper_id"]])

        rendered = render_review(job, decisions, independent_audit=independent_audit)
        rendered_hash = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
        published_path = run_root / "review" / "published" / f"review-{rendered_hash[:16]}.md"
        atomic_write_text(published_path, rendered, encoding="utf-8")
        publish_page = has_recommendations(decisions)
        target = (
            (
                Path(output_path)
                if output_path
                else daily_papers_dir() / f"{job['report_date']}-论文推荐.md"
            )
            if publish_page
            else None
        )
        prepare_review_commit(
            manifest_path,
            accepted_path,
            accepted_audit_path,
            published_path,
            target,
            must_read_papers,
            counts,
            generation=generation,
            job_artifact_id=job_artifact_id,
            challenge_artifact_id=challenge_id,
            consumption_artifact_id=consumption_id,
            expected_hashes={
                "decisions": sha256_file(accepted_path),
                "audit": sha256_file(accepted_audit_path),
                "review": sha256_file(published_path),
            },
            publish_external=publish_page,
        )
        if publish_page:
            with publication_lease(
                target,
                report_date=str(manifest["report_date"]),
                created_at=str(manifest["created_at"]),
                run_id=str(manifest["run_id"]),
                phase="review",
            ) as lease:
                complete_review_commit(manifest_path, target)
                lease.commit(sha256_file(target))
        else:
            complete_review_commit(manifest_path, None)
        report = fetch_window_report(read_json_object(manifest_path), job, counts)
        return {
            "status": "complete" if publish_page else "no_recommendations",
            "published": publish_page,
            "output_path": str(target) if publish_page else None,
            "counts": counts,
            "must_read_pending": counts["must_read"] if publish_page else 0,
            **report,
        }
    except (WorkflowStateError, OSError, json.JSONDecodeError) as exc:
        record_failure(
            exc,
            "recoverable_failure",
            decisions_path=str(decisions_path),
        )
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    prepare = subparsers.add_parser("prepare")
    prepare.add_argument("run_dir")
    prepare.set_defaults(handler=lambda args: prepare_review(args.run_dir))
    audit_prepare = subparsers.add_parser("audit-prepare")
    audit_prepare.add_argument("run_dir")
    audit_prepare.add_argument("--auditor-id", required=True)
    audit_prepare.set_defaults(
        handler=lambda args: prepare_review_audit(args.run_dir, args.auditor_id)
    )
    finalize = subparsers.add_parser("finalize")
    finalize.add_argument("run_dir")
    finalize.add_argument("--output", default="")
    finalize.set_defaults(handler=lambda args: finalize_review(args.run_dir, args.output or None))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        result = args.handler(args)
    except (WorkflowStateError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
