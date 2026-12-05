#!/usr/bin/env python3
"""Canonical run-scoped orchestrator for deterministic daily-papers stages."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_DIR = SCRIPT_DIR.parent / "_shared"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from user_config import load_user_config, temp_dir
from workflow_state import (
    NOTE_STATUSES,
    WorkflowStateError,
    atomic_write_json,
    create_run,
    read_json_object,
    register_artifact,
    sha256_bytes,
    stable_paper_id,
    stable_json_bytes,
    update_run_status,
    update_stage,
    verify_artifact,
)
from review_workflow import finalize_review, prepare_review, prepare_review_audit
from closeout_workflow import closeout_run
from notes_workflow import (
    _run_process,
    finalize_one,
    prepare_note_audit_for_obligation,
    prepare_notes,
)


FETCH_SCRIPT = SCRIPT_DIR / "fetch_and_score.py"
ENRICH_SCRIPT = SCRIPT_DIR / "enrich_papers.py"


def _run(command: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    return _run_process(command, timeout)


def _sanitize_diagnostic(value: object) -> str:
    text = str(value or "")
    try:
        config = load_user_config()
        for section in (config.get("sources", {}), config.get("llm", {})):
            if not isinstance(section, dict):
                continue
            for key, secret in section.items():
                if any(token in key.lower() for token in ("key", "secret", "token", "password")):
                    secret_text = str(secret or "")
                    if secret_text:
                        text = text.replace(secret_text, "<redacted>")
    except Exception:
        pass
    patterns = (
        r"(?i)(api[_-]?key\s*[=:]\s*)[^&\s,;]+",
        r"(?i)(x-els-apikey\s*[=:]\s*)[^&\s,;]+",
        r"(?i)(authorization\s*[=:]\s*(?:bearer\s+)?)\S+",
    )
    for pattern in patterns:
        text = re.sub(pattern, r"\1<redacted>", text)
    return text


def _stderr_tail(result: subprocess.CompletedProcess[str], limit: int = 6000) -> str:
    return _sanitize_diagnostic(result.stderr).strip()[-limit:]


_SENSITIVE_CONFIG_PARTS = {
    "apikey",
    "auth",
    "authentication",
    "authorization",
    "credential",
    "credentials",
    "key",
    "password",
    "secret",
    "token",
}


def _config_key_parts(key: object) -> list[str]:
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key or ""))
    return [part for part in re.split(r"[^a-z0-9]+", value.lower()) if part]


def _is_sensitive_config_key(key: object) -> bool:
    if str(key or "").startswith("_"):
        return True
    parts = _config_key_parts(key)
    compact = "".join(parts)
    return bool(
        set(parts) & _SENSITIVE_CONFIG_PARTS
        or compact in {"apikey", "accesstoken", "clientsecret", "bearertoken"}
    )


def _redact_config_value(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): _redact_config_value(nested)
            for key, nested in value.items()
            if not _is_sensitive_config_key(key)
            or (
                isinstance(nested, bool)
                and _config_key_parts(key)[:1] == ["has"]
            )
        }
    if isinstance(value, (list, tuple)):
        return [_redact_config_value(item) for item in value]
    return value


def _effective_inputs(args: argparse.Namespace) -> dict:
    config = load_user_config()
    sources = dict(config.get("sources") or {})
    safe_sources = _redact_config_value(sources)
    safe_daily_papers = _redact_config_value(config.get("daily_papers") or {})
    assert isinstance(safe_sources, dict)
    safe_sources["has_ncbi_credentials"] = bool(sources.get("ncbi_api_key"))
    safe_sources["has_elsevier_credentials"] = bool(sources.get("elsevier_api_key"))
    return {
        "schema_version": 2,
        "date": args.date,
        "days": args.days,
        "keywords_override": args.keywords,
        "refresh_profile": bool(args.refresh_profile),
        "daily_papers": safe_daily_papers,
        "sources": safe_sources,
    }


def _write_effective_inputs(run_dir: Path, manifest_path: Path, args: argparse.Namespace) -> None:
    from workflow_state import locked_manifest

    effective = _effective_inputs(args)
    path = run_dir / "effective-inputs.json"
    atomic_write_json(path, effective)
    with locked_manifest(manifest_path) as manifest:
        manifest["config_sha256"] = sha256_bytes(stable_json_bytes(effective))
    register_artifact(manifest_path, "effective-inputs", path, producer="orchestrator")


def _enabled_source_names(effective: dict) -> set[str]:
    sources = effective.get("sources") if isinstance(effective, dict) else {}
    sources = sources if isinstance(sources, dict) else {}
    enabled = set()
    if bool(sources.get("pubmed_enabled", True)):
        enabled.add("pubmed")
    if bool(sources.get("biorxiv_enabled", True)):
        enabled.add("biorxiv")
    return enabled


def _fail_stage(manifest_path: Path, stage: str, exc: Exception) -> None:
    message = _sanitize_diagnostic(exc).strip()[-6000:] or exc.__class__.__name__
    try:
        update_stage(manifest_path, stage, "failed", error=message)
        update_run_status(manifest_path, "failed", error=f"{stage}: {message}")
    except Exception:
        pass


def _fetch_stage(run_dir: Path, manifest_path: Path, args: argparse.Namespace) -> tuple[Path, dict]:
    update_stage(manifest_path, "fetch", "running")
    try:
        fetch_command = [
            sys.executable,
            str(FETCH_SCRIPT),
            "--date",
            args.date,
            "--days",
            str(args.days),
            "--run-dir",
            str(run_dir),
        ]
        if args.keywords:
            fetch_command.extend(["--keywords", args.keywords])
        if args.refresh_profile:
            fetch_command.append("--refresh-profile")
        fetched = _run(fetch_command, args.fetch_timeout)
        if fetched.returncode != 0:
            raise WorkflowStateError(_stderr_tail(fetched) or f"fetch exited {fetched.returncode}")

        candidates = run_dir / "fetch" / "candidates.json"
        audit = run_dir / "fetch" / "filter-audit.json"
        status = run_dir / "fetch" / "fetch-status.json"
        status_data = read_json_object(status)
        manifest = read_json_object(manifest_path)
        expected = {
            "run_id": manifest["run_id"],
            "target_date": manifest["report_date"],
            "window_start": manifest["window"]["start"],
            "window_end": manifest["window"]["end"],
            "days": manifest["days"],
        }
        for key, value in expected.items():
            if status_data.get(key) != value:
                raise WorkflowStateError(
                    f"fetch status {key} mismatch: expected {value!r}, got {status_data.get(key)!r}"
                )
        fetch_status = status_data.get("status")
        if fetch_status not in {"success", "degraded"}:
            raise WorkflowStateError(f"fetch status is not publishable: {fetch_status}")
        candidate_data = json.loads(candidates.read_text(encoding="utf-8-sig"))
        if not isinstance(candidate_data, list):
            raise WorkflowStateError("fetch candidates must be an array")
        if len(candidate_data) != int(status_data.get("top_count") or 0):
            raise WorkflowStateError("fetch candidate count does not match status")
        effective = read_json_object(run_dir / "effective-inputs.json")
        expected_sources = _enabled_source_names(effective)
        source_outcomes = status_data.get("source_outcomes")
        actual_sources = set(source_outcomes) if isinstance(source_outcomes, dict) else set()
        if actual_sources != expected_sources:
            raise WorkflowStateError(
                "fetch source coverage does not match enabled sources: "
                f"expected {sorted(expected_sources)}, got {sorted(actual_sources)}"
            )

        register_artifact(
            manifest_path,
            "fetch-candidates",
            candidates,
            producer="fetch",
            parents=["effective-inputs"],
        )
        register_artifact(
            manifest_path,
            "fetch-audit",
            audit,
            producer="fetch",
            parents=["effective-inputs"],
        )
        register_artifact(
            manifest_path,
            "fetch-status",
            status,
            producer="fetch",
            parents=["fetch-candidates", "fetch-audit"],
        )
        update_stage(
            manifest_path,
            "fetch",
            "degraded" if fetch_status == "degraded" else "complete",
            details={
                "paper_count": len(candidate_data),
                "source_outcomes": status_data.get("source_outcomes", {}),
            },
        )
        return candidates, status_data
    except subprocess.TimeoutExpired as exc:
        failure = WorkflowStateError(f"fetch timeout after {args.fetch_timeout}s")
        _fail_stage(manifest_path, "fetch", failure)
        raise failure from exc
    except Exception as exc:
        _fail_stage(manifest_path, "fetch", exc)
        raise


def _enrich_stage(
    run_dir: Path, manifest_path: Path, candidates: Path, args: argparse.Namespace
) -> tuple[Path, list[dict]]:
    update_stage(manifest_path, "enrich", "running")
    try:
        if not verify_artifact(manifest_path, "fetch-candidates"):
            raise WorkflowStateError("fetch candidates changed before enrichment")
        enriched_path = run_dir / "enrich" / "candidates.json"
        enriched = _run(
            [sys.executable, str(ENRICH_SCRIPT), str(candidates), str(enriched_path)],
            args.enrich_timeout,
        )
        if enriched.returncode != 0:
            raise WorkflowStateError(_stderr_tail(enriched) or f"enrich exited {enriched.returncode}")
        source_data = json.loads(candidates.read_text(encoding="utf-8-sig"))
        enriched_data = json.loads(enriched_path.read_text(encoding="utf-8-sig"))
        if not isinstance(enriched_data, list):
            raise WorkflowStateError("enriched output is not an array")
        source_ids = [stable_paper_id(item) for item in source_data]
        enriched_ids = [stable_paper_id(item) for item in enriched_data]
        if enriched_ids != source_ids or len(enriched_ids) != len(set(enriched_ids)):
            raise WorkflowStateError("enrichment changed candidate identity, order, or cardinality")
        degraded = [
            item for item in enriched_data if item.get("enrichment_status") == "degraded"
        ]
        register_artifact(
            manifest_path,
            "enriched-candidates",
            enriched_path,
            producer="enrich",
            parents=["fetch-candidates", "fetch-status"],
        )
        update_stage(
            manifest_path,
            "enrich",
            "degraded" if degraded else "complete",
            details={"paper_count": len(enriched_data), "degraded_count": len(degraded)},
        )
        return enriched_path, enriched_data
    except subprocess.TimeoutExpired as exc:
        failure = WorkflowStateError(f"enrichment timeout after {args.enrich_timeout}s")
        _fail_stage(manifest_path, "enrich", failure)
        raise failure from exc
    except Exception as exc:
        _fail_stage(manifest_path, "enrich", exc)
        raise


def pending_note_runs(runs_root: str | Path | None = None) -> dict:
    root = Path(runs_root).resolve() if runs_root else temp_dir() / "daily-papers-runs"
    pending = []
    unreadable = []
    for path in sorted(root.glob("*/run-manifest.json")):
        try:
            manifest = read_json_object(path)
            obligations = manifest.get("note_obligations")
            if manifest.get("schema_version") != 2 or not isinstance(obligations, dict):
                raise ValueError("unsupported manifest or invalid note obligations")
            if any(not isinstance(item, dict) for item in obligations.values()):
                raise ValueError("invalid note obligation record")
            for paper_id, item in obligations.items():
                if not isinstance(item.get("status"), str) or item["status"] not in NOTE_STATUSES:
                    raise ValueError(f"invalid note obligation status: {paper_id}")
            report_date = manifest.get("report_date")
            if not isinstance(report_date, str):
                raise ValueError("invalid report_date")
            date.fromisoformat(report_date)
            notes = [
                {"paper_id": paper_id, "status": item.get("status"), "job_dir": item.get("job_dir", "")}
                for paper_id, item in obligations.items()
                if item.get("status") not in {"complete", "waived"}
            ]
            if notes:
                pending.append({
                    "run_dir": str(path.parent.resolve()),
                    "report_date": report_date,
                    "status": manifest.get("status", ""),
                    "notes": notes,
                })
        except (OSError, ValueError, WorkflowStateError) as exc:
            unreadable.append({"manifest_path": str(path), "error": str(exc)})
    pending.sort(key=lambda item: (item["report_date"], item["run_dir"]))
    return {"runs_root": str(root), "pending_runs": pending, "unreadable_manifests": unreadable}


def start_run(args: argparse.Namespace) -> dict:
    runs_root = Path(args.runs_root) if args.runs_root else temp_dir() / "daily-papers-runs"
    run_dir = create_run(runs_root, args.date, args.days, run_id=args.run_id or None)
    manifest_path = run_dir / "run-manifest.json"
    try:
        _write_effective_inputs(run_dir, manifest_path, args)
    except Exception as exc:
        _fail_stage(manifest_path, "fetch", exc)
        raise
    candidates, status_data = _fetch_stage(run_dir, manifest_path, args)
    enriched_path, enriched_data = _enrich_stage(run_dir, manifest_path, candidates, args)
    update_stage(
        manifest_path,
        "review",
        "pending",
        details={"next_action": "prepare structured review job"},
    )
    update_run_status(manifest_path, "awaiting_review")
    return {
        "status": "awaiting_review",
        "run_id": run_dir.name,
        "run_dir": str(run_dir),
        "manifest_path": str(manifest_path),
        "enriched_path": str(enriched_path),
        "paper_count": len(enriched_data),
        "recovery": pending_note_runs(runs_root),
    }


def show_run(args: argparse.Namespace) -> dict:
    return read_json_object(Path(args.run_dir) / "run-manifest.json")


def prepare_review_stage(args: argparse.Namespace) -> dict:
    return prepare_review(args.run_dir)


def finalize_review_stage(args: argparse.Namespace) -> dict:
    return finalize_review(args.run_dir, args.output or None)


def prepare_review_audit_stage(args: argparse.Namespace) -> dict:
    return prepare_review_audit(args.run_dir, args.auditor_id)


def prepare_notes_stage(args: argparse.Namespace) -> dict:
    return prepare_notes(args.run_dir, args.timeout, retry_blocked=args.retry_blocked)


def finalize_note_stage(args: argparse.Namespace) -> dict:
    return finalize_one(args.run_dir, args.paper_id)


def prepare_note_audit_stage(args: argparse.Namespace) -> dict:
    return prepare_note_audit_for_obligation(
        args.run_dir, args.paper_id, args.auditor_id
    )


def closeout_stage(args: argparse.Namespace) -> dict:
    return closeout_run(args.run_dir, refresh_indexes=not args.no_refresh_indexes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    start = subparsers.add_parser("start", help="Create a run and execute fetch + enrich.")
    start.add_argument("--date", default=date.today().isoformat())
    start.add_argument("--days", type=int, default=1)
    start.add_argument("--keywords", default="")
    start.add_argument("--refresh-profile", action="store_true")
    start.add_argument("--runs-root", default="")
    start.add_argument("--run-id", default="")
    start.add_argument("--fetch-timeout", type=int, default=1200)
    start.add_argument("--enrich-timeout", type=int, default=1200)
    start.set_defaults(handler=start_run)

    show = subparsers.add_parser("show", help="Print one run manifest.")
    show.add_argument("run_dir")
    show.set_defaults(handler=show_run)

    pending = subparsers.add_parser("pending-notes", help="List unfinished note work across runs without modifying it.")
    pending.add_argument("--runs-root", default="")
    pending.set_defaults(handler=lambda args: pending_note_runs(args.runs_root or None))

    review_prepare = subparsers.add_parser(
        "review-prepare", help="Create the structured Agent review job."
    )
    review_prepare.add_argument("run_dir")
    review_prepare.set_defaults(handler=prepare_review_stage)

    review_finalize = subparsers.add_parser(
        "review-finalize", help="Validate decisions and atomically publish the review."
    )
    review_finalize.add_argument("run_dir")
    review_finalize.add_argument("--output", default="")
    review_finalize.set_defaults(handler=finalize_review_stage)

    review_audit_prepare = subparsers.add_parser(
        "review-audit-prepare",
        help="Freeze review decisions and issue a one-time token to a fresh auditor.",
    )
    review_audit_prepare.add_argument("run_dir")
    review_audit_prepare.add_argument("--auditor-id", required=True)
    review_audit_prepare.set_defaults(handler=prepare_review_audit_stage)

    notes_prepare = subparsers.add_parser(
        "notes-prepare", help="Acquire and extract evidence for pending must-read tasks."
    )
    notes_prepare.add_argument("run_dir")
    notes_prepare.add_argument("--timeout", type=int, default=2400)
    notes_prepare.add_argument("--retry-blocked", action="store_true")
    notes_prepare.set_defaults(handler=prepare_notes_stage)

    note_finalize = subparsers.add_parser(
        "note-finalize", help="Validate and publish one completed note draft."
    )
    note_finalize.add_argument("run_dir")
    note_finalize.add_argument("paper_id")
    note_finalize.set_defaults(handler=finalize_note_stage)
    note_audit_prepare = subparsers.add_parser(
        "note-audit-prepare",
        help="Freeze one note draft and issue a one-time token to a fresh auditor.",
    )
    note_audit_prepare.add_argument("run_dir")
    note_audit_prepare.add_argument("paper_id")
    note_audit_prepare.add_argument("--auditor-id", required=True)
    note_audit_prepare.set_defaults(handler=prepare_note_audit_stage)
    closeout = subparsers.add_parser(
        "closeout", help="Backfill structured note links, history, and optional MOCs."
    )
    closeout.add_argument("run_dir")
    closeout.add_argument("--no-refresh-indexes", action="store_true")
    closeout.set_defaults(handler=closeout_stage)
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
