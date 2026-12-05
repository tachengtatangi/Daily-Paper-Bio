"""Serialize publications to one target and reject stale same-date runs."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from workflow_state import FileLock, WorkflowStateError, atomic_write_json, read_json_object, utc_now


class PublicationFreshnessError(WorkflowStateError):
    pass


def _identity(report_date: str, created_at: str, run_id: str) -> tuple[datetime, str]:
    if not str(created_at or "").strip() or not str(run_id or "").strip():
        raise PublicationFreshnessError("publication identity requires created_at and run_id")
    try:
        parsed = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
    except ValueError as exc:
        raise PublicationFreshnessError(
            f"publication identity has invalid created_at: {created_at!r}"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc), str(run_id)


def publication_state_path(target: str | Path) -> Path:
    path = Path(target).resolve()
    return path.parent / f".{path.name}.publication-state.json"


class PublicationLease(AbstractContextManager["PublicationLease"]):
    def __init__(
        self,
        target: str | Path,
        *,
        report_date: str,
        created_at: str,
        run_id: str,
        phase: str,
    ) -> None:
        self.target = Path(target).resolve()
        self.report_date = str(report_date)
        self.created_at = str(created_at)
        self.run_id = str(run_id)
        self.phase = str(phase)
        self.state_path = publication_state_path(self.target)
        self._lock = FileLock(
            self.state_path.with_suffix(self.state_path.suffix + ".lock"),
            timeout=300.0,
            stale_after=900.0,
        )
        self._committed = False

    def __enter__(self) -> "PublicationLease":
        self._lock.acquire()
        try:
            incoming = _identity(self.report_date, self.created_at, self.run_id)
            current: dict[str, Any] = {}
            if self.state_path.is_file():
                current = read_json_object(self.state_path)
            if current.get("report_date") == self.report_date:
                existing = _identity(
                    self.report_date,
                    str(current.get("created_at") or ""),
                    str(current.get("run_id") or ""),
                )
                if existing > incoming:
                    raise PublicationFreshnessError(
                        "stale publication rejected for "
                        f"{self.report_date}: run {self.run_id} ({self.created_at}) is older than "
                        f"run {current['run_id']} ({current['created_at']})"
                    )
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_json(
                self.state_path,
                {
                    "schema_version": 1,
                    "target_path": str(self.target),
                    "report_date": self.report_date,
                    "created_at": self.created_at,
                    "run_id": self.run_id,
                    "phase": self.phase,
                    "status": "publishing",
                    "updated_at": utc_now(),
                },
            )
            return self
        except Exception:
            self._lock.release()
            raise

    def commit(self, content_sha256: str) -> None:
        atomic_write_json(
            self.state_path,
            {
                "schema_version": 1,
                "target_path": str(self.target),
                "report_date": self.report_date,
                "created_at": self.created_at,
                "run_id": self.run_id,
                "phase": self.phase,
                "status": "committed",
                "content_sha256": str(content_sha256),
                "updated_at": utc_now(),
            },
        )
        self._committed = True

    def __exit__(self, exc_type, exc, tb) -> None:
        self._lock.release()


def publication_lease(
    target: str | Path,
    *,
    report_date: str,
    created_at: str,
    run_id: str,
    phase: str,
) -> PublicationLease:
    return PublicationLease(
        target,
        report_date=report_date,
        created_at=created_at,
        run_id=run_id,
        phase=phase,
    )
