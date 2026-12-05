#!/usr/bin/env python3
"""Prepare and inspect must-read note jobs from durable run obligations."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_DIR = SCRIPT_DIR.parent / "_shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from user_config import load_user_config, pdf_picture_root_dir
from process_runner import (
    _assign_windows_job,
    _close_windows_job,
    _terminate_process_tree,
    _windows_descendant_pids,
    _windows_pid_alive,
    run_process as _run_process,
)
from workflow_state import (
    WorkflowStateError,
    read_json_object,
    safe_component,
    stable_paper_id,
    unfinished_note_obligations,
    update_run_status,
    update_stage,
    upsert_note_obligation,
)


PAPER_READER = SCRIPT_DIR.parent / "paper-reader" / "run_reader.py"
FINALIZE_NOTE = SCRIPT_DIR.parent / "paper-reader" / "finalize_note_job.py"
PREPARE_NOTE_AUDIT = SCRIPT_DIR.parent / "paper-reader" / "prepare_note_audit.py"
def _sanitize_diagnostic(value: Any) -> str:
    text = str(value or "")
    try:
        config = load_user_config()
        for section in (config.get("sources", {}), config.get("llm", {})):
            if isinstance(section, dict):
                for key, secret in section.items():
                    if any(token in key.casefold() for token in ("key", "secret", "token", "password")):
                        if str(secret or ""):
                            text = text.replace(str(secret), "<redacted>")
    except Exception:
        pass
    for pattern in (
        r"(?i)(api[_-]?key\s*[=:]\s*)[^&\s,;]+",
        r"(?i)(x-els-apikey\s*[=:]\s*)[^&\s,;]+",
        r"(?i)(authorization\s*[=:]\s*(?:bearer\s+)?)\S+",
    ):
        text = re.sub(pattern, r"\1<redacted>", text)
    def strip_url_secret(match: re.Match[str]) -> str:
        from urllib.parse import urlsplit, urlunsplit
        try:
            parsed = urlsplit(match.group(0))
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
        except ValueError:
            return "<redacted-url>"
    text = re.sub(r"https?://[^\s\"'<>]+", strip_url_secret, text)
    return text


def _last_json_object(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    found: dict[str, Any] | None = None
    index = 0
    while index < len(text or ""):
        index = text.find("{", index)
        if index < 0:
            break
        try:
            value, end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            index += 1
            continue
        if isinstance(value, dict):
            found = value
        # A decoded object's children belong to that result, not later results.
        index = end
    if found is None:
        raise WorkflowStateError("subprocess returned no result JSON object")
    return found


def _review_candidates(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    artifact_id = str(manifest.get("current_review_job") or "")
    artifact = manifest.get("artifacts", {}).get(artifact_id)
    if not isinstance(artifact, dict):
        raise WorkflowStateError("current review-job artifact is missing")
    job = read_json_object(artifact["path"])
    return {item["paper_id"]: item for item in job.get("candidates", [])}


def _source_for_paper(paper: dict[str, Any]) -> str:
    if paper.get("primary_url"):
        return str(paper["primary_url"])
    if paper.get("doi"):
        return f"https://doi.org/{paper['doi']}"
    if str(paper.get("pmid") or "").isdigit():
        return f"https://pubmed.ncbi.nlm.nih.gov/{paper['pmid']}/"
    raise WorkflowStateError(f"paper {paper.get('paper_id')} has no readable source")


def prepare_notes(
    run_dir: str | Path, timeout: int = 2400, *, retry_blocked: bool = False
) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    review_publication = manifest.get("review_publication")
    if (
        not isinstance(review_publication, dict)
        or review_publication.get("status") != "committed"
        or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
        or int(review_publication.get("generation", -1))
        != int(manifest.get("review_generation", 0))
    ):
        raise WorkflowStateError("notes require a committed review publication")
    candidates = _review_candidates(manifest)
    obligations = unfinished_note_obligations(manifest_path)
    update_stage(
        manifest_path,
        "notes",
        "running",
        details={"state": "preparing_evidence", "paper_count": len(obligations)},
    )
    results = []
    already_ready = [
        item for item in obligations if item.get("status") in {"evidence_ready", "drafting", "qa_failed"}
    ]
    publishing = [item for item in obligations if item.get("status") == "publishing"]
    blocked = [
        item for item in obligations if item.get("status") in {"blocked_access", "human_action_required"}
    ]
    acquire = [
        item
        for item in obligations
        if item.get("status") in {"pending", "acquiring", "failed"}
        or (retry_blocked and item.get("status") in {"blocked_access", "human_action_required"})
    ]
    for obligation in acquire:
        paper_id = obligation["paper_id"]
        paper = candidates.get(paper_id)
        if not paper:
            error = "note obligation paper is absent from review job"
            upsert_note_obligation(manifest_path, obligation, status="failed", error=error)
            results.append({"paper_id": paper_id, "status": "failed", "error": error})
            continue
        source = _source_for_paper(paper)
        job_dir = run_root / "notes" / safe_component(paper_id)
        command = [
            sys.executable,
            str(PAPER_READER),
            source,
            "--mode",
            "standard",
            "--date",
            str(manifest["report_date"]),
            "--prepare-note-job",
            str(job_dir),
            "--run-manifest",
            str(manifest_path),
            "--pdf-dir",
            str(pdf_picture_root_dir()),
        ]
        try:
            result = _run_process(command, timeout)
        except subprocess.TimeoutExpired:
            error = f"paper-reader evidence preparation timed out after {timeout}s"
            upsert_note_obligation(manifest_path, paper, status="failed", error=error, job_dir=str(job_dir))
            results.append({"paper_id": paper_id, "status": "failed", "error": error})
            continue
        if result.returncode != 0:
            error = _sanitize_diagnostic(
                result.stderr or result.stdout or f"paper-reader exited {result.returncode}"
            ).strip()[-6000:]
            current = read_json_object(manifest_path).get("note_obligations", {}).get(paper_id, {})
            current_status = current.get("status")
            if current_status in {"pending", "acquiring", "evidence_ready", "drafting", "qa_failed", "failed"}:
                try:
                    upsert_note_obligation(
                        manifest_path, paper, status="failed", error=error, job_dir=str(job_dir)
                    )
                except WorkflowStateError:
                    pass
            results.append({"paper_id": paper_id, "status": "failed", "error": error})
            continue
        try:
            payload = _last_json_object(result.stdout)
        except WorkflowStateError:
            payload = {"status": "failed", "error": "paper-reader returned no result JSON"}
        payload["paper_id"] = paper_id
        results.append(payload)

    pending = unfinished_note_obligations(manifest_path)
    agent_jobs = [
        item for item in pending if item.get("status") in {"evidence_ready", "drafting", "qa_failed"}
    ]
    terminal_problems = [
        item
        for item in pending
        if item.get("status") in {"failed", "blocked_access", "human_action_required"}
    ]
    if publishing:
        update_stage(
            manifest_path,
            "notes",
            "degraded",
            details={"state": "mirror_retry_required", "papers": publishing},
        )
        update_run_status(manifest_path, "awaiting_notes")
        status = "mirror_retry_required"
    elif agent_jobs:
        update_stage(
            manifest_path,
            "notes",
            "running",
            details={"state": "awaiting_agent", "jobs": [item.get("job_dir") for item in agent_jobs]},
        )
        update_run_status(manifest_path, "awaiting_notes")
        status = "awaiting_agent"
    elif terminal_problems:
        update_stage(
            manifest_path,
            "notes",
            "degraded",
            details={"state": "attention_required", "problems": terminal_problems},
        )
        update_run_status(manifest_path, "human_action_required")
        status = "attention_required"
    else:
        update_stage(
            manifest_path,
            "notes",
            "running",
            details={"paper_count": 0, "state": "awaiting_closeout"},
        )
        update_run_status(manifest_path, "awaiting_closeout")
        status = "awaiting_closeout"
    return {"status": status, "results": results, "agent_jobs": agent_jobs}


def finalize_one(run_dir: str | Path, paper_id: str) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    obligation = read_json_object(manifest_path).get("note_obligations", {}).get(paper_id)
    if not isinstance(obligation, dict) or not obligation.get("job_dir"):
        raise WorkflowStateError(f"unknown note job: {paper_id}")
    manifest = read_json_object(manifest_path)
    publication = manifest.get("review_publication")
    current_generation = int(manifest.get("review_generation", 0))
    if (
        not isinstance(publication, dict)
        or publication.get("status") != "committed"
        or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
        or int(publication.get("generation", -1)) != current_generation
    ):
        raise WorkflowStateError("note finalization requires the current committed review")
    decision_id = str(publication.get("decisions_artifact_id") or "")
    decision = manifest.get("artifacts", {}).get(decision_id)
    if (
        not decision_id
        or not isinstance(decision, dict)
        or obligation.get("parent_artifact_id") != decision_id
        or (
            obligation.get("parent_sha256")
            and obligation.get("parent_sha256") != decision.get("sha256")
        )
        or obligation.get("status") == "waived"
    ):
        raise WorkflowStateError("note finalization job is not bound to the current review")
    def mark_failure(error: str) -> None:
        manifest = read_json_object(manifest_path)
        current = manifest.get("note_obligations", {}).get(paper_id, {})
        if current.get("status") == "complete":
            return
        paper = _review_candidates(manifest).get(paper_id, obligation)
        status = current.get("status")
        if status in {"evidence_ready", "failed"}:
            upsert_note_obligation(
                manifest_path, paper, status="drafting", job_dir=obligation["job_dir"]
            )
            status = "drafting"
        if status in {"drafting", "qa_failed"}:
            upsert_note_obligation(
                manifest_path,
                paper,
                status="qa_failed",
                error=_sanitize_diagnostic(error)[-6000:],
                job_dir=obligation["job_dir"],
            )

    try:
        result = _run_process(
            [sys.executable, str(FINALIZE_NOTE), obligation["job_dir"]],
            120,
        )
    except subprocess.TimeoutExpired as exc:
        error = "note finalization timed out after 120s"
        mark_failure(error)
        raise WorkflowStateError(error) from exc
    if result.returncode != 0:
        error = _sanitize_diagnostic(
            result.stderr or result.stdout or "note finalize failed"
        ).strip()[-6000:]
        mark_failure(error)
        raise WorkflowStateError(error)
    try:
        payload = _last_json_object(result.stdout)
    except WorkflowStateError as exc:
        current = read_json_object(manifest_path).get("note_obligations", {}).get(paper_id, {})
        if current.get("status") == "complete" and current.get("note_path"):
            payload = {
                "status": "complete",
                "note_path": current["note_path"],
                "recovered_from_manifest": True,
            }
        else:
            mark_failure(str(exc))
            raise
    if payload.get("already_committed") is True:
        return payload
    pending = unfinished_note_obligations(manifest_path)
    if not pending:
        update_stage(
            manifest_path,
            "notes",
            "running",
            details={"state": "awaiting_closeout"},
        )
        update_run_status(manifest_path, "awaiting_closeout")
    return payload


def prepare_note_audit_for_obligation(
    run_dir: str | Path, paper_id: str, auditor_id: str
) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    review_publication = manifest.get("review_publication")
    if (
        not isinstance(review_publication, dict)
        or review_publication.get("status") != "committed"
        or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
        or int(review_publication.get("generation", -1))
        != int(manifest.get("review_generation", 0))
    ):
        raise WorkflowStateError("note audit requires the current committed review")
    obligation = manifest.get("note_obligations", {}).get(paper_id)
    if not isinstance(obligation, dict) or not obligation.get("job_dir"):
        raise WorkflowStateError(f"unknown note job: {paper_id}")
    result = _run_process(
        [
            sys.executable,
            str(PREPARE_NOTE_AUDIT),
            str(obligation["job_dir"]),
            "--auditor-id",
            auditor_id,
        ],
        120,
    )
    if result.returncode != 0:
        raise WorkflowStateError(
            _sanitize_diagnostic(result.stderr or result.stdout or "note audit prepare failed")
        )
    return _last_json_object(result.stdout)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("run_dir")
    prepare.add_argument("--timeout", type=int, default=2400)
    prepare.add_argument("--retry-blocked", action="store_true")
    prepare.set_defaults(
        handler=lambda args: prepare_notes(
            args.run_dir, args.timeout, retry_blocked=args.retry_blocked
        )
    )
    finalize = sub.add_parser("finalize")
    finalize.add_argument("run_dir")
    finalize.add_argument("paper_id")
    finalize.set_defaults(handler=lambda args: finalize_one(args.run_dir, args.paper_id))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        payload = args.handler(args)
    except (WorkflowStateError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
