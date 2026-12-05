"""Publish available note links while retaining unfinished note obligations."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_DIR = SCRIPT_DIR.parent / "_shared"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from review_workflow import fetch_window_report, has_recommendations, render_review
from update_history import update_history
from user_config import auto_refresh_indexes_enabled
from workflow_state import (
    WorkflowStateError,
    NOTE_STATUSES,
    _artifact_record_locked,
    _validate_publication_target_locked,
    _verify_artifact_locked,
    atomic_write_bytes,
    atomic_write_text,
    locked_manifest,
    read_json_object,
    read_verified_artifacts,
    sha256_bytes,
    sha256_file,
    utc_now,
)
from publication_freshness import publication_lease


MOC_SCRIPTS = (
    SHARED_DIR / "generate_paper_mocs.py",
    SHARED_DIR / "generate_concept_mocs.py",
)


def _complete_note_paths(manifest: dict[str, Any]) -> tuple[dict[str, str], list[str], dict[str, str]]:
    paths: dict[str, str] = {}
    parents: list[str] = []
    pending: dict[str, str] = {}
    for paper_id, obligation in manifest.get("note_obligations", {}).items():
        if not isinstance(obligation, dict) or obligation.get("status") not in NOTE_STATUSES:
            raise WorkflowStateError(f"closeout found invalid note obligation: {paper_id}")
        if obligation["status"] == "waived":
            continue
        if obligation["status"] != "complete":
            pending[paper_id] = obligation["status"]
            continue
        if not obligation.get("note_path"):
            raise WorkflowStateError(f"closeout found completed note without path: {paper_id}")
        mirror_id = str(obligation.get("mirror_artifact_id") or "")
        if not mirror_id:
            raise WorkflowStateError(f"closeout found note without committed mirror: {paper_id}")
        paths[paper_id] = str(obligation["note_path"])
        parents.append(mirror_id)
    return paths, parents, pending


def closeout_run(run_dir: str | Path, *, refresh_indexes: bool | None = None) -> dict[str, Any]:
    run_root = Path(run_dir).resolve()
    manifest_path = run_root / "run-manifest.json"
    manifest = read_json_object(manifest_path)
    if manifest.get("stages", {}).get("notes", {}).get("status") not in {"running", "degraded", "complete"}:
        raise WorkflowStateError("closeout requires prepared note obligations")
    review_tx = manifest.get("review_publication")
    if (
        not isinstance(review_tx, dict)
        or review_tx.get("status") != "committed"
        or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
        or int(review_tx.get("generation", -1))
        != int(manifest.get("review_generation", 0))
    ):
        raise WorkflowStateError("closeout requires a committed review publication")
    decisions_id = str(review_tx.get("decisions_artifact_id") or "")
    review_id = str(review_tx.get("artifact_id") or "")
    audit_id = str(review_tx.get("audit_artifact_id") or "")
    if not decisions_id or not review_id or not audit_id:
        raise WorkflowStateError("closeout requires content-addressed review artifacts")
    job_id = str(review_tx.get("job_artifact_id") or "")
    if job_id != str(manifest.get("current_review_job") or ""):
        raise WorkflowStateError("closeout review job is not current")
    note_paths, note_parents, pending = _complete_note_paths(manifest)
    parent_ids = [job_id, decisions_id, audit_id, review_id, *note_parents]
    frozen_manifest, snapshots = read_verified_artifacts(manifest_path, parent_ids)
    frozen_note_paths, frozen_note_parents, frozen_pending = _complete_note_paths(frozen_manifest)
    if frozen_note_parents != note_parents or frozen_note_paths != note_paths or frozen_pending != pending:
        raise WorkflowStateError("note publications changed while taking the closeout snapshot")
    note_paths = frozen_note_paths
    frozen_tx = frozen_manifest.get("review_publication", {})
    if (
        frozen_tx.get("status") != "committed"
        or int(frozen_tx.get("generation", -1))
        != int(frozen_manifest.get("review_generation", 0))
        or frozen_tx.get("job_artifact_id") != job_id
        or frozen_tx.get("decisions_artifact_id") != decisions_id
        or frozen_tx.get("audit_artifact_id") != audit_id
    ):
        raise WorkflowStateError("closeout review changed while taking its snapshot")
    job = json.loads(snapshots[job_id].decode("utf-8-sig"))
    decisions = json.loads(snapshots[decisions_id].decode("utf-8-sig"))
    audit = json.loads(snapshots[audit_id].decode("utf-8-sig"))
    publish_external = bool(frozen_tx.get("publish_external", True)) and has_recommendations(decisions)
    rendered = render_review(job, decisions, note_paths, audit)
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    staged = run_root / "publish" / f"review-final-{digest[:16]}.md"
    atomic_write_text(staged, rendered)
    generation = int(frozen_manifest.get("review_generation", 0))
    final_id = f"daily-review-final-g{generation}-{digest[:16]}"
    target = Path(frozen_tx["target_path"]).resolve() if publish_external and frozen_tx.get("target_path") else None
    refresh = (auto_refresh_indexes_enabled() if refresh_indexes is None else refresh_indexes) and publish_external
    moc_results: list[dict[str, Any]] = []
    failure: Exception | None = None
    failure_stage = "publish"
    attempt_id = uuid.uuid4().hex
    with locked_manifest(manifest_path, timeout=300.0) as current:
        try:
            current_tx = current.get("review_publication")
            current_note_paths, current_note_parents, current_pending = _complete_note_paths(current)
            if (
                not isinstance(current_tx, dict)
                or current_tx.get("status") != "committed"
                or int(current.get("review_generation", 0)) != generation
                or int(current_tx.get("generation", -1)) != generation
                or current_tx.get("artifact_id") != review_id
                or current_tx.get("decisions_artifact_id") != decisions_id
                or current_tx.get("audit_artifact_id") != audit_id
                or current_tx.get("job_artifact_id") != job_id
                or current.get("current_review_job") != job_id
                or current.get("stages", {}).get("review", {}).get("status") != "complete"
                or current_note_parents != note_parents
                or current_note_paths != note_paths
                or current_pending != pending
            ):
                raise WorkflowStateError("closeout generation changed before commit")
            if not all(_verify_artifact_locked(current, parent_id) for parent_id in parent_ids):
                raise WorkflowStateError("closeout parent lineage changed before commit")
            final_record = _artifact_record_locked(
                current,
                manifest_path,
                final_id,
                staged,
                producer="closeout",
                parents=parent_ids,
                artifact_kind="published_review_final",
            )
            current["artifacts"][final_id] = final_record
            staged_bytes = staged.read_bytes()
            if sha256_bytes(staged_bytes) != digest:
                raise WorkflowStateError("closeout staged review changed before commit")
            output_id = ""
            if publish_external:
                if target is None:
                    raise WorkflowStateError("closeout requires a vault target when publishing")
                _validate_publication_target_locked(current, manifest_path, target)
                with publication_lease(
                    target,
                    report_date=str(frozen_manifest["report_date"]),
                    created_at=str(frozen_manifest["created_at"]),
                    run_id=str(frozen_manifest["run_id"]),
                    phase="closeout",
                ) as lease:
                    atomic_write_bytes(target, staged_bytes)
                    output_id = f"{final_id}-output"
                    output_record = _artifact_record_locked(
                        current,
                        manifest_path,
                        output_id,
                        target,
                        producer="closeout",
                        parents=[final_id],
                        allow_external=True,
                        artifact_kind="published_review_final_mirror",
                    )
                    if output_record["sha256"] != digest or sha256_file(target) != digest:
                        raise WorkflowStateError("closeout mirror changed while committing")
                    lease.commit(digest)
                current["artifacts"][output_id] = output_record
            now = utc_now()
            current["stages"]["publish"].update(
                {
                    "status": "complete",
                    "error": "",
                    "updated_at": now,
                    "details": {
                        "artifact_id": final_id,
                        "output_artifact_id": output_id,
                        "closeout_attempt_id": attempt_id,
                        "publish_external": publish_external,
                    },
                }
            )

            for stage, status in (("history", "running"), ("indexes", "pending")):
                current["stages"][stage].update(
                    {"status": status, "error": "", "updated_at": now, "details": {}}
                )
            current["status"] = "awaiting_notes" if pending else "awaiting_closeout"
            current["error"] = ""
        except Exception as exc:
            if int(current.get("review_generation", 0)) == generation:
                clean_error = str(exc)[-6000:]
                current["stages"][failure_stage].update(
                    {"status": "failed", "error": clean_error, "updated_at": utc_now()}
                )
                current["status"] = "failed"
                current["error"] = f"closeout {failure_stage}: {clean_error}"
            failure = exc
    if failure is not None:
        raise failure

    # Note writers must remain free to acquire the manifest during external work.
    history_complete = False
    failure_stage = "history"
    try:
        update_history(job.get("candidates", []), str(job["report_date"]))
        history_complete = True
        failure_stage = "indexes"
        if refresh:
            for script in MOC_SCRIPTS:
                result = subprocess.run(
                    [sys.executable, str(script)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=120,
                )
                if result.returncode != 0:
                    raise WorkflowStateError(f"MOC refresh failed: {script.name}")
                moc_results.append({"script": script.name, "status": "complete"})
        index_details = {"results": moc_results} if refresh else {"state": "disabled"}
    except Exception as exc:
        failure = exc

    with locked_manifest(manifest_path, timeout=300.0) as current:
        # A stale closer must not persist success or failure over a newer review/closeout.
        if (
            int(current.get("review_generation", 0)) != generation
            or current.get("review_publication") != frozen_tx
            or current.get("current_review_job") != job_id
            or current.get("stages", {}).get("review", {}).get("status") != "complete"
        ):
            raise WorkflowStateError("closeout generation changed during external work; retry") from failure
        if (
            current.get("artifacts", {}).get(final_id) != final_record
            or current.get("artifacts", {}).get(output_id) != output_record
            or current["stages"]["publish"].get("details")
            != {"artifact_id": final_id, "output_artifact_id": output_id,
                "closeout_attempt_id": attempt_id}
        ):
            raise WorkflowStateError("closeout publication changed during external work; retry") from failure
        try:
            if history_complete:
                current["stages"]["history"].update(
                    {
                        "status": "complete",
                        "error": "",
                        "updated_at": utc_now(),
                        "details": {"paper_count": len(job.get("candidates", []))},
                    }
                )
            if failure is not None:
                raise failure
            failure_stage = "publish"
            current_note_paths, current_note_parents, current_pending = _complete_note_paths(current)
            if not _verify_artifact_locked(current, output_id) or not all(
                _verify_artifact_locked(current, parent_id) for parent_id in current_note_parents
            ):
                raise WorkflowStateError("closeout publication lineage changed during external work")
            stale_snapshot = (
                current_note_paths != note_paths
                or current_note_parents != note_parents
                or current_pending != pending
            )
            if stale_snapshot:
                current["stages"]["publish"].update(
                    {"status": "pending", "updated_at": utc_now()}
                )
                index_details["state"] = "stale_note_snapshot"
            current["stages"]["indexes"].update(
                {
                    "status": "pending" if stale_snapshot else "complete",
                    "error": "",
                    "updated_at": utc_now(),
                    "details": index_details,
                }
            )
            current["stages"]["notes"].update(
                {
                    "status": "running" if current_pending else "complete",
                    "error": "",
                    "updated_at": utc_now(),
                    "details": {
                        "state": "stale_closeout" if stale_snapshot else ("partial_closeout" if current_pending else "closed_out"),
                        "paper_count": len(current_note_paths),
                        "pending_notes": current_pending,
                    },
                }
            )
            status = "awaiting_notes" if current_pending else ("awaiting_closeout" if stale_snapshot else "complete")
            current["status"] = status
            current["error"] = ""
        except Exception as exc:
            if int(current.get("review_generation", 0)) == generation:
                clean_error = str(exc)[-6000:]
                current["stages"][failure_stage].update(
                    {"status": "failed", "error": clean_error, "updated_at": utc_now()}
                )
                if failure_stage == "indexes":
                    current["stages"]["indexes"]["details"] = {"results": moc_results}
                current["status"] = "failed"
                current["error"] = f"closeout {failure_stage}: {clean_error}"
            failure = exc
    if failure is not None:
        raise failure
    report = fetch_window_report(frozen_manifest, job, frozen_tx.get("counts") or {})
    return {
        "status": status,
        "published": publish_external,
        "output_path": str(target) if publish_external and target is not None else None,
        "note_links": len(note_paths),
        "pending_notes": current_pending,
        "history_count": len(job.get("candidates", [])),
        "indexes": moc_results,
        **report,
    }
