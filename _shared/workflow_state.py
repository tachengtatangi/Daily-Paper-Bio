"""Run-scoped, atomic workflow state for the daily-papers skill suite."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import unquote, urlsplit, urlunsplit


SCHEMA_VERSION = 2
STAGES = ("fetch", "enrich", "review", "notes", "publish", "history", "indexes")
STAGE_STATUSES = {
    "pending",
    "running",
    "complete",
    "failed",
    "degraded",
    "human_action_required",
}
NOTE_STATUSES = {
    "pending",
    "acquiring",
    "evidence_ready",
    "drafting",
    "publishing",
    "qa_failed",
    "complete",
    "blocked_access",
    "human_action_required",
    "failed",
    "waived",
}
RUN_STATUSES = {
    "running",
    "awaiting_review",
    "awaiting_notes",
    "awaiting_closeout",
    "complete",
    "failed",
    "degraded",
    "human_action_required",
}


class WorkflowStateError(RuntimeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stable_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(path: str | Path, data: bytes) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        try:
            directory_fd = os.open(target.parent, os.O_RDONLY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            except OSError:
                pass
            finally:
                os.close(directory_fd)
        return target
    finally:
        if temp_path.exists():
            temp_path.unlink()


def atomic_write_text(path: str | Path, text: str, encoding: str = "utf-8") -> Path:
    return atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: str | Path, value: Any) -> Path:
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return atomic_write_text(path, payload)


def read_json_object(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    try:
        value = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WorkflowStateError(f"cannot read JSON object {target}: {exc}") from exc
    if not isinstance(value, dict):
        raise WorkflowStateError(f"expected JSON object in {target}")
    return value


def safe_component(value: str, fallback: str = "item") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip("-._")
    return cleaned[:96] or fallback


def pubmed_id(paper: dict[str, Any]) -> str:
    value = str(paper.get("pmid") or "").strip()
    if not value and str(paper.get("source") or paper.get("source_kind") or "").lower() in {"", "pubmed", "medline"}:
        value = str(paper.get("id") or "").strip()
    return value if re.fullmatch(r"[0-9]+", value) else ""


def stable_paper_id(paper: dict[str, Any]) -> str:
    doi = unquote(str(paper.get("doi") or "").strip()).lower()
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", doi).strip()
    if doi:
        return f"doi:{doi}"
    source_name = safe_component(str(paper.get("source") or "source").lower(), "source")
    explicit_pmid = str(paper.get("pmid") or "").strip()
    generic_id = str(paper.get("id") or "").strip()
    if explicit_pmid.isdigit():
        return f"pmid:{explicit_pmid}"
    if source_name in {"pubmed", "medline"} and generic_id.isdigit():
        return f"pmid:{generic_id}"
    source_id = generic_id
    if source_id:
        return f"{source_name}:{source_id.lower()}"
    source = str(paper.get("url") or paper.get("source_url") or "").strip()
    if source:
        parts = urlsplit(source)
        source = urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))
    title = re.sub(r"\s+", " ", str(paper.get("title") or "").strip().lower())
    if not source and not title:
        raise WorkflowStateError("paper needs DOI, PMID, URL, or title for stable identity")
    return f"hash:{sha256_bytes((source + chr(10) + title).encode('utf-8'))[:24]}"


class FileLock:
    """Exclusive lock-file ownership with OS-serialized ownership changes."""

    def __init__(self, path: str | Path, timeout: float = 10.0, stale_after: float = 3600.0):
        self.path = Path(path)
        self.timeout = max(0.0, float(timeout))
        self.stale_after = max(1.0, float(stale_after))
        self._owned = False
        self._token = ""

    @contextmanager
    def _ownership_guard(self, deadline: float) -> Iterator[None]:
        import errno

        if os.name == "nt":
            import msvcrt
        else:
            import fcntl

        # Never unlink this sidecar: all contenders must lock the same inode.
        guard_path = self.path.with_name(self.path.name + ".guard")
        fd = os.open(guard_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            while True:
                try:
                    if os.name == "nt":
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise WorkflowStateError(
                            f"timed out waiting for lock ownership guard {guard_path}"
                        ) from exc
                    time.sleep(min(0.05, remaining))
            try:
                yield
            finally:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def acquire(self) -> None:
        deadline = time.monotonic() + self.timeout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        token = uuid.uuid4().hex
        pid = os.getpid()
        payload = stable_json_bytes(
            {
                "pid": pid,
                "process_identity": self._process_identity(pid),
                "created_at": utc_now(),
                "token": token,
            }
        )
        while True:
            with self._ownership_guard(deadline):
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(payload)
                    self._owned = True
                    self._token = token
                    return
                except FileExistsError:
                    if self._remove_dead_stale_owner_locked():
                        continue
                    if not self.path.exists():
                        continue
            if time.monotonic() >= deadline:
                raise WorkflowStateError(f"timed out waiting for lock {self.path}")
            time.sleep(0.05)

    @staticmethod
    def _pid_is_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if os.name == "nt":
            from process_runner import _windows_pid_alive
            return _windows_pid_alive(pid)
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    @staticmethod
    def _process_identity(pid: int) -> str | None:
        """Return an OS-assigned process creation identity, not merely a reusable PID."""
        if pid <= 0:
            return None
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.argtypes = (
                    wintypes.DWORD,
                    wintypes.BOOL,
                    wintypes.DWORD,
                )
                kernel32.OpenProcess.restype = wintypes.HANDLE
                kernel32.GetProcessTimes.argtypes = (
                    wintypes.HANDLE,
                    ctypes.POINTER(wintypes.FILETIME),
                    ctypes.POINTER(wintypes.FILETIME),
                    ctypes.POINTER(wintypes.FILETIME),
                    ctypes.POINTER(wintypes.FILETIME),
                )
                kernel32.GetProcessTimes.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
                kernel32.CloseHandle.restype = wintypes.BOOL

                handle = kernel32.OpenProcess(0x1000, False, pid)
                if not handle:
                    return None
                try:
                    creation = wintypes.FILETIME()
                    exit_time = wintypes.FILETIME()
                    kernel = wintypes.FILETIME()
                    user = wintypes.FILETIME()
                    ok = kernel32.GetProcessTimes(
                        handle,
                        ctypes.byref(creation),
                        ctypes.byref(exit_time),
                        ctypes.byref(kernel),
                        ctypes.byref(user),
                    )
                    if not ok:
                        return None
                    ticks = (int(creation.dwHighDateTime) << 32) | int(
                        creation.dwLowDateTime
                    )
                    return f"windows-filetime:{ticks}"
                finally:
                    kernel32.CloseHandle(handle)
            except (AttributeError, OSError, ValueError):
                return None

        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            closing_paren = raw.rfind(")")
            if closing_paren < 0:
                return None
            fields_from_state = raw[closing_paren + 1 :].split()
            # /proc/<pid>/stat field 22 is starttime; this slice starts at field 3.
            return f"proc-starttime:{fields_from_state[19]}"
        except (OSError, IndexError, ValueError):
            return None

    def _remove_dead_stale_owner_locked(self) -> bool:
        """Recover proven orphans under the ownership guard; age legacy owners."""
        try:
            before = self.path.stat()
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            pid = int(payload.get("pid") or 0)
            token = str(payload.get("token") or "")
            owner_identity = payload.get("process_identity")
            owner_identity = str(owner_identity) if owner_identity else None
            if pid <= 0 or not token:
                return False
            if owner_identity is None and time.time() - before.st_mtime < self.stale_after:
                return False
            alive = self._pid_is_alive(pid)
            current_identity = self._process_identity(pid) if alive else None
            same_process = (
                alive
                and owner_identity is not None
                and current_identity is not None
                and owner_identity == current_identity
            )
            identity_unknown = alive and (
                owner_identity is None or current_identity is None
            )
            if same_process or identity_unknown:
                return False
            after = self.path.stat()
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                return False
            current = json.loads(self.path.read_text(encoding="utf-8"))
            if str(current.get("token") or "") != token:
                return False
            self.path.unlink()
            return True
        except (FileNotFoundError, OSError, ValueError, TypeError, json.JSONDecodeError):
            return False

    def release(self) -> None:
        if not self._owned:
            return
        with self._ownership_guard(time.monotonic() + self.timeout):
            try:
                current = json.loads(self.path.read_text(encoding="utf-8"))
                if current.get("token") == self._token:
                    self.path.unlink()
            except (FileNotFoundError, OSError, json.JSONDecodeError):
                pass
            self._owned = False
            self._token = ""

    def __enter__(self) -> "FileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@contextmanager
def locked_manifest(manifest_path: str | Path, timeout: float = 10.0) -> Iterator[dict[str, Any]]:
    target = Path(manifest_path)
    with FileLock(target.with_suffix(target.suffix + ".lock"), timeout=timeout):
        manifest = read_json_object(target)
        yield manifest
        manifest["updated_at"] = utc_now()
        validate_manifest(manifest)
        atomic_write_json(target, manifest)


def _window(report_date: str, days: int) -> dict[str, str]:
    try:
        end = date.fromisoformat(report_date)
    except ValueError as exc:
        raise WorkflowStateError(f"invalid report date: {report_date}") from exc
    if days < 1:
        raise WorkflowStateError("days must be at least 1")
    start = end - timedelta(days=days - 1)
    return {"start": start.isoformat(), "end": end.isoformat()}


def create_run(
    runs_root: str | Path,
    report_date: str,
    days: int,
    *,
    config_path: str | Path | None = None,
    run_id: str | None = None,
) -> Path:
    root = Path(runs_root)
    window = _window(report_date, int(days))
    generated_id = run_id or (
        f"{report_date}-d{days}-{datetime.now().strftime('%H%M%S')}-{uuid.uuid4().hex[:8]}"
    )
    generated_id = safe_component(generated_id, "run")
    run_dir = root / generated_id
    try:
        run_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise WorkflowStateError(f"run already exists: {run_dir}") from exc

    config_hash = ""
    if config_path:
        candidate = Path(config_path)
        if candidate.is_file():
            config_hash = sha256_file(candidate)

    now = utc_now()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "run_id": generated_id,
        "status": "running",
        "report_date": report_date,
        "days": int(days),
        "window": window,
        "config_sha256": config_hash,
        "created_at": now,
        "updated_at": now,
        "stages": {
            stage: {"status": "pending", "attempts": 0, "error": "", "updated_at": now}
            for stage in STAGES
        },
        "artifacts": {},
        "note_obligations": {},
        "review_generation": 0,
        "review_publication_history": [],
        "note_publication_history": {},
    }
    validate_manifest(manifest)
    atomic_write_json(run_dir / "run-manifest.json", manifest)
    return run_dir


def validate_manifest(manifest: dict[str, Any]) -> None:
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise WorkflowStateError("unsupported manifest schema version")
    if not manifest.get("run_id"):
        raise WorkflowStateError("manifest is missing run_id")
    if manifest.get("status") not in RUN_STATUSES:
        raise WorkflowStateError(f"invalid run status: {manifest.get('status')}")
    if not isinstance(manifest.get("artifacts"), dict):
        raise WorkflowStateError("manifest artifacts must be an object")
    if not isinstance(manifest.get("note_obligations"), dict):
        raise WorkflowStateError("manifest note_obligations must be an object")
    stages = manifest.get("stages")
    if not isinstance(stages, dict):
        raise WorkflowStateError("manifest stages must be an object")
    for name, stage in stages.items():
        if name not in STAGES or not isinstance(stage, dict):
            raise WorkflowStateError(f"invalid stage entry: {name}")
        if stage.get("status") not in STAGE_STATUSES:
            raise WorkflowStateError(f"invalid stage status for {name}: {stage.get('status')}")


def update_stage(
    manifest_path: str | Path,
    stage: str,
    status: str,
    *,
    error: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    if stage not in STAGES:
        raise WorkflowStateError(f"unknown stage: {stage}")
    if status not in STAGE_STATUSES:
        raise WorkflowStateError(f"unknown stage status: {status}")
    with locked_manifest(manifest_path) as manifest:
        entry = manifest["stages"][stage]
        if status == "running":
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
        entry.update({"status": status, "error": str(error or ""), "updated_at": utc_now()})
        if details is not None:
            entry["details"] = details


def update_run_status(
    manifest_path: str | Path,
    status: str,
    *,
    error: str = "",
) -> None:
    if status not in RUN_STATUSES:
        raise WorkflowStateError(f"unknown run status: {status}")
    with locked_manifest(manifest_path) as manifest:
        manifest["status"] = status
        manifest["error"] = str(error or "")


def register_artifact(
    manifest_path: str | Path,
    artifact_id: str,
    artifact_path: str | Path,
    *,
    producer: str,
    parents: list[str] | None = None,
    allow_external: bool = False,
    replace: bool = False,
    artifact_kind: str = "generic",
    paper_id: str = "",
) -> dict[str, Any]:
    target = Path(artifact_path).resolve()
    if not target.is_file():
        raise WorkflowStateError(f"artifact does not exist: {target}")
    clean_id = safe_component(artifact_id, "artifact")
    with locked_manifest(manifest_path) as manifest:
        run_root = Path(manifest_path).resolve().parent
        if not allow_external:
            try:
                target.relative_to(run_root)
            except ValueError as exc:
                raise WorkflowStateError(
                    f"artifact must stay inside run directory {run_root}: {target}"
                ) from exc
        missing = [item for item in (parents or []) if item not in manifest["artifacts"]]
        if missing:
            raise WorkflowStateError(f"unknown parent artifacts: {', '.join(missing)}")
        parent_hashes: dict[str, str] = {}
        for parent_id in parents or []:
            parent = manifest["artifacts"][parent_id]
            parent_path = Path(str(parent.get("path") or ""))
            if (
                not parent_path.is_file()
                or parent_path.stat().st_size != int(parent.get("size", -1))
                or sha256_file(parent_path) != parent.get("sha256")
            ):
                raise WorkflowStateError(f"parent artifact changed: {parent_id}")
            parent_hashes[parent_id] = str(parent["sha256"])
        digest = sha256_file(target)
        size = target.stat().st_size
        existing = manifest["artifacts"].get(clean_id)
        if existing and not replace:
            if (
                existing.get("path") == str(target)
                and existing.get("sha256") == digest
                and existing.get("parents") == list(parents or [])
                and existing.get("parent_sha256") == parent_hashes
            ):
                return dict(existing)
            raise WorkflowStateError(f"artifact id already registered: {clean_id}")
        record = {
            "artifact_id": clean_id,
            "path": str(target),
            "sha256": digest,
            "size": size,
            "producer": producer,
            "parents": list(parents or []),
            "parent_sha256": parent_hashes,
            "external": bool(allow_external),
            "artifact_kind": str(artifact_kind or "generic"),
            "paper_id": str(paper_id or ""),
            "created_at": utc_now(),
        }
        manifest["artifacts"][clean_id] = record
        return record


def begin_review_generation(manifest_path: str | Path) -> int:
    """Invalidate the current review before preparing a replacement generation."""
    with locked_manifest(manifest_path) as manifest:
        transaction = manifest.get("review_publication")
        if isinstance(transaction, dict) and transaction:
            manifest.setdefault("review_publication_history", []).append(dict(transaction))
        generation = int(manifest.get("review_generation", 0)) + 1
        for paper_id, publication in list(manifest.get("note_publications", {}).items()):
            if isinstance(publication, dict):
                archived = dict(publication)
                archived.update(
                    {
                        "status": "superseded",
                        "superseded_by_generation": generation,
                        "superseded_at": utc_now(),
                    }
                )
                manifest.setdefault("note_publication_history", {}).setdefault(
                    paper_id, []
                ).append(archived)
        manifest["note_publications"] = {}
        manifest["review_generation"] = generation
        manifest["review_publication"] = {
            "status": "superseded",
            "generation": generation,
        }
        for key in (
            "current_review_job",
            "current_review_frozen_decisions",
            "current_review_challenge",
            "current_review_decisions",
            "current_review_audit",
            "current_daily_review",
        ):
            manifest.pop(key, None)
        now = utc_now()
        manifest["stages"]["review"].update(
            {
                "status": "running",
                "error": "",
                "updated_at": now,
                "details": {"state": "preparing", "generation": generation},
            }
        )
        manifest["stages"]["notes"].update(
            {
                "status": "pending",
                "error": "",
                "updated_at": now,
                "details": {"state": "blocked_by_review", "generation": generation},
            }
        )
        for stage in ("publish", "history", "indexes"):
            manifest["stages"][stage].update(
                {
                    "status": "pending",
                    "error": "",
                    "updated_at": now,
                    "details": {"state": "blocked_by_review", "generation": generation},
                }
            )
        manifest["status"] = "awaiting_review"
        manifest["error"] = ""
        return generation


def set_current_review_artifact(
    manifest_path: str | Path, field: str, artifact_id: str, generation: int
) -> None:
    allowed = {
        "current_review_job",
        "current_review_frozen_decisions",
        "current_review_challenge",
    }
    if field not in allowed:
        raise WorkflowStateError(f"unsupported current review pointer: {field}")
    with locked_manifest(manifest_path) as manifest:
        if int(manifest.get("review_generation", 0)) != int(generation):
            raise WorkflowStateError("review generation changed")
        if artifact_id not in manifest.get("artifacts", {}):
            raise WorkflowStateError(f"unknown review artifact: {artifact_id}")
        manifest[field] = artifact_id


def _artifact_record_locked(
    manifest: dict[str, Any],
    manifest_path: str | Path,
    artifact_id: str,
    artifact_path: str | Path,
    *,
    producer: str,
    parents: list[str],
    allow_external: bool = False,
    artifact_kind: str = "generic",
) -> dict[str, Any]:
    """Build an artifact record while the caller owns the manifest lock."""
    target = Path(artifact_path).resolve()
    if not target.is_file():
        raise WorkflowStateError(f"artifact does not exist: {target}")
    run_root = Path(manifest_path).resolve().parent
    if not allow_external:
        try:
            target.relative_to(run_root)
        except ValueError as exc:
            raise WorkflowStateError(
                f"artifact must stay inside run directory {run_root}: {target}"
            ) from exc
    missing = [item for item in parents if item not in manifest["artifacts"]]
    if missing:
        raise WorkflowStateError(f"unknown parent artifacts: {', '.join(missing)}")
    parent_hashes: dict[str, str] = {}
    for parent_id in parents:
        parent = manifest["artifacts"][parent_id]
        parent_path = Path(str(parent.get("path") or ""))
        if (
            not parent_path.is_file()
            or parent_path.stat().st_size != int(parent.get("size", -1))
            or sha256_file(parent_path) != parent.get("sha256")
        ):
            raise WorkflowStateError(f"parent artifact changed: {parent_id}")
        parent_hashes[parent_id] = str(parent["sha256"])
    return {
        "artifact_id": safe_component(artifact_id, "artifact"),
        "path": str(target),
        "sha256": sha256_file(target),
        "size": target.stat().st_size,
        "producer": producer,
        "parents": parents,
        "parent_sha256": parent_hashes,
        "external": bool(allow_external),
        "artifact_kind": artifact_kind,
        "paper_id": "",
        "created_at": utc_now(),
    }


def _validate_publication_target_locked(
    manifest: dict[str, Any], manifest_path: str | Path, target: Path
) -> None:
    run_root = Path(manifest_path).resolve().parent
    try:
        target.relative_to(run_root)
    except ValueError:
        pass
    else:
        raise WorkflowStateError("publication target must be outside the run directory")
    allowed_existing_kinds = {
        "published_review_mirror",
        "published_review_final_mirror",
        "published_note_mirror",
    }
    for record in manifest.get("artifacts", {}).values():
        if not isinstance(record, dict):
            continue
        path = Path(str(record.get("path") or "")).resolve()
        if path == target and record.get("artifact_kind") not in allowed_existing_kinds:
            raise WorkflowStateError(
                "publication target overlaps an existing lineage artifact"
            )


def _verify_artifact_locked(
    manifest: dict[str, Any], artifact_id: str, active: set[str] | None = None,
    verified: set[str] | None = None,
) -> bool:
    """Verify one complete artifact lineage against an already locked snapshot."""
    current_id = safe_component(artifact_id, "artifact")
    active = set(active or set())
    if current_id in active:
        return False
    if verified is None:
        verified = set()
    if current_id in verified:
        return True
    record = manifest.get("artifacts", {}).get(current_id)
    if not isinstance(record, dict):
        return False
    path = Path(str(record.get("path") or ""))
    try:
        valid_bytes = (
            path.is_file()
            and path.stat().st_size == int(record.get("size", -1))
            and sha256_file(path) == record.get("sha256")
        )
    except OSError:
        return False
    if not valid_bytes:
        return False
    parent_hashes = record.get("parent_sha256")
    if not isinstance(parent_hashes, dict):
        return False
    next_active = set(active)
    next_active.add(current_id)
    for parent_id in record.get("parents", []):
        parent = manifest.get("artifacts", {}).get(parent_id)
        if (
            not isinstance(parent, dict)
            or parent_hashes.get(parent_id) != parent.get("sha256")
            or not _verify_artifact_locked(manifest, parent_id, next_active, verified)
        ):
            return False
    # Shared ancestors are checked once per traversal, never cached across calls.
    verified.add(current_id)
    return True


def read_verified_artifacts(
    manifest_path: str | Path, artifact_ids: list[str]
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Read immutable artifact bytes once while holding the manifest lock."""
    with locked_manifest(manifest_path) as manifest:
        snapshots: dict[str, bytes] = {}
        for artifact_id in artifact_ids:
            if not _verify_artifact_locked(manifest, artifact_id):
                raise WorkflowStateError(
                    f"artifact is missing, changed, or has invalid lineage: {artifact_id}"
                )
            record = manifest["artifacts"][artifact_id]
            data = Path(record["path"]).read_bytes()
            if sha256_bytes(data) != record["sha256"]:
                raise WorkflowStateError(f"artifact changed while reading: {artifact_id}")
            snapshots[artifact_id] = data
        return json.loads(json.dumps(manifest)), snapshots


def prepare_review_commit(
    manifest_path: str | Path,
    decisions_path: str | Path,
    audit_path: str | Path,
    staged_review_path: str | Path,
    target_path: str | Path | None,
    desired_must_read: list[dict[str, Any]],
    counts: dict[str, int],
    *,
    generation: int,
    job_artifact_id: str,
    challenge_artifact_id: str,
    consumption_artifact_id: str,
    expected_hashes: dict[str, str],
    publish_external: bool = True,
) -> None:
    """Atomically register review artifacts and reconcile all note duties."""
    desired = {stable_paper_id(paper): paper for paper in desired_must_read}
    if len(desired) != len(desired_must_read):
        raise WorkflowStateError("must-read papers are not unique")
    with locked_manifest(manifest_path) as manifest:
        if int(manifest.get("review_generation", 0)) != int(generation):
            raise WorkflowStateError("review generation changed before publication")
        if manifest.get("current_review_job") != job_artifact_id:
            raise WorkflowStateError("review job is not current")
        if manifest.get("current_review_challenge") != challenge_artifact_id:
            raise WorkflowStateError("review audit challenge is not current")
        if consumption_artifact_id not in manifest.get("artifacts", {}):
            raise WorkflowStateError("review audit consumption receipt is missing")
        current_hashes = {
            "decisions": sha256_file(decisions_path),
            "audit": sha256_file(audit_path),
            "review": sha256_file(staged_review_path),
        }
        if current_hashes != expected_hashes:
            raise WorkflowStateError("review publication inputs changed after validation")
        decisions_sha = sha256_file(decisions_path)
        decisions_id = f"review-decisions-g{generation}-{decisions_sha[:16]}"
        decisions_record = _artifact_record_locked(
            manifest,
            manifest_path,
            decisions_id,
            decisions_path,
            producer="review-agent",
            parents=[job_artifact_id],
            artifact_kind="review_decisions",
        )
        manifest["artifacts"][decisions_id] = decisions_record
        manifest["current_review_decisions"] = decisions_id
        audit_id = f"review-audit-g{generation}-{sha256_file(audit_path)[:16]}"
        audit_record = _artifact_record_locked(
            manifest,
            manifest_path,
            audit_id,
            audit_path,
            producer="independent-review-auditor",
            parents=[
                job_artifact_id,
                decisions_id,
                challenge_artifact_id,
                consumption_artifact_id,
            ],
            artifact_kind="independent_review_audit",
        )
        manifest["artifacts"][audit_id] = audit_record
        manifest["current_review_audit"] = audit_id
        review_id = f"daily-review-g{generation}-{sha256_file(staged_review_path)[:16]}"
        review_record = _artifact_record_locked(
            manifest,
            manifest_path,
            review_id,
            staged_review_path,
            producer="review-finalize",
            parents=[
                job_artifact_id,
                decisions_id,
                audit_id,
                challenge_artifact_id,
                consumption_artifact_id,
            ],
            artifact_kind="published_review",
        )
        manifest["artifacts"][review_id] = review_record
        manifest["current_daily_review"] = review_id

        now = utc_now()
        obligations = manifest["note_obligations"]
        for paper_id, current in list(obligations.items()):
            if paper_id in desired or not isinstance(current, dict):
                continue
            archived = dict(current)
            archived.update(
                {
                    "status": "superseded",
                    "superseded_by_generation": generation,
                    "superseded_at": now,
                }
            )
            manifest.setdefault("note_obligation_history", {}).setdefault(
                paper_id, []
            ).append(archived)
            obligations.pop(paper_id, None)
            previous_publication = manifest.setdefault("note_publications", {}).pop(
                paper_id, None
            )
            if isinstance(previous_publication, dict):
                manifest.setdefault("note_publication_history", {}).setdefault(
                    paper_id, []
                ).append(dict(previous_publication))
        for paper_id, paper in desired.items():
            current = obligations.get(paper_id)
            same_parent = (
                isinstance(current, dict)
                and current.get("parent_sha256") == decisions_record["sha256"]
                and int(current.get("review_generation", -1)) == generation
            )
            if isinstance(current, dict) and not same_parent:
                history = manifest.setdefault("note_obligation_history", {}).setdefault(paper_id, [])
                history.append(dict(current))
                previous_publication = manifest.setdefault("note_publications", {}).pop(
                    paper_id, None
                )
                if isinstance(previous_publication, dict):
                    manifest.setdefault("note_publication_history", {}).setdefault(
                        paper_id, []
                    ).append(dict(previous_publication))
                current = None
            if not isinstance(current, dict) or current.get("status") == "waived":
                current = {
                    "paper_id": paper_id,
                    "status": "pending",
                    "attempts": 0,
                    "error": "",
                    "job_dir": "",
                    "note_path": "",
                    "note_artifact_id": "",
                }
            current.update(
                {
                    "doi": str(paper.get("doi") or ""),
                    "pmid": str(paper.get("pmid") or paper.get("id") or ""),
                    "title": str(paper.get("title") or ""),
                    "parent_artifact_id": decisions_id,
                    "parent_sha256": decisions_record["sha256"],
                    "review_generation": generation,
                    "updated_at": now,
                }
            )
            obligations[paper_id] = current

        if publish_external:
            if target_path is None or str(target_path).strip() == "":
                raise WorkflowStateError("review publication target is required")
            resolved_target = str(Path(target_path).resolve())
        else:
            resolved_target = ""
        manifest["review_publication"] = {
            "status": "prepared",
            "target_path": resolved_target,
            "publish_external": bool(publish_external),
            "staged_path": review_record["path"],
            "artifact_id": review_id,
            "decisions_artifact_id": decisions_id,
            "audit_artifact_id": audit_id,
            "sha256": review_record["sha256"],
            "counts": dict(counts),
            "generation": int(generation),
            "job_artifact_id": job_artifact_id,
            "challenge_artifact_id": challenge_artifact_id,
            "consumption_artifact_id": consumption_artifact_id,
            "prepared_at": now,
        }
        manifest["stages"]["review"].update(
            {
                "status": "running",
                "error": "",
                "updated_at": now,
                "details": {"state": "publishing", "counts": dict(counts)},
            }
        )
        unfinished = [
            item for item in obligations.values()
            if isinstance(item, dict) and item.get("status") not in {"complete", "waived"}
        ]
        manifest["status"] = "awaiting_notes" if unfinished else "running"
        manifest["error"] = ""


def complete_review_commit(manifest_path: str | Path, target_path: str | Path | None = None) -> None:
    """Confirm the external mirror and terminal state of a prepared review."""
    with locked_manifest(manifest_path) as manifest:
        transaction = manifest.get("review_publication")
        if not isinstance(transaction, dict) or transaction.get("status") != "prepared":
            raise WorkflowStateError("review publication has no prepared transaction")
        if int(transaction.get("generation", -1)) != int(manifest.get("review_generation", 0)):
            raise WorkflowStateError("review publication generation is stale")
        publish_external = bool(transaction.get("publish_external", True))
        if publish_external:
            if target_path is None or str(target_path).strip() == "":
                raise WorkflowStateError("review publication target is required")
            target = Path(target_path).resolve()
            _validate_publication_target_locked(manifest, manifest_path, target)
            if str(target) != transaction.get("target_path"):
                raise WorkflowStateError("review publication target changed")
        else:
            target = None
        if not _verify_artifact_locked(manifest, str(transaction["artifact_id"])):
            raise WorkflowStateError("review publication lineage is missing or changed")
        staged = Path(str(transaction.get("staged_path") or ""))
        if not staged.is_file():
            raise WorkflowStateError("staged review publication is missing")
        staged_bytes = staged.read_bytes()
        if sha256_bytes(staged_bytes) != transaction.get("sha256"):
            raise WorkflowStateError("staged review publication changed")
        if not publish_external:
            now = utc_now()
            transaction.update({"status": "committed", "committed_at": now, "mirror_artifact_id": ""})
            counts = transaction.get("counts", {})
            manifest["stages"]["review"].update(
                {
                    "status": "complete",
                    "error": "",
                    "updated_at": now,
                    "details": {
                        "state": "committed_unpublished",
                        "counts": counts,
                        "publish_external": False,
                    },
                }
            )
            unfinished = [
                item for item in manifest.get("note_obligations", {}).values()
                if isinstance(item, dict) and item.get("status") not in {"complete", "waived"}
            ]
            if unfinished:
                manifest["status"] = "awaiting_notes"
            else:
                manifest["stages"]["notes"].update(
                    {
                        "status": "complete",
                        "error": "",
                        "updated_at": now,
                        "details": {"paper_count": 0},
                    }
                )
                manifest["status"] = "awaiting_closeout"
            manifest["error"] = ""
            return
        atomic_write_bytes(target, staged_bytes)
        output_record = _artifact_record_locked(
            manifest,
            manifest_path,
            f"{transaction['artifact_id']}-output",
            target,
            producer="review-publish",
            parents=[str(transaction["artifact_id"])],
            allow_external=True,
            artifact_kind="published_review_mirror",
        )
        if output_record["sha256"] != transaction.get("sha256"):
            raise WorkflowStateError("review mirror changed while committing")
        if sha256_file(target) != transaction.get("sha256"):
            raise WorkflowStateError("review mirror changed after registration")
        manifest["artifacts"][output_record["artifact_id"]] = output_record
        transaction["mirror_artifact_id"] = output_record["artifact_id"]
        now = utc_now()
        transaction.update({"status": "committed", "committed_at": now})
        counts = transaction.get("counts", {})
        manifest["stages"]["review"].update(
            {
                "status": "complete",
                "error": "",
                "updated_at": now,
                "details": {"state": "committed", "counts": counts},
            }
        )
        unfinished = [
            item for item in manifest.get("note_obligations", {}).values()
            if isinstance(item, dict) and item.get("status") not in {"complete", "waived"}
        ]
        if unfinished:
            manifest["status"] = "awaiting_notes"
        else:
            manifest["stages"]["notes"].update(
                {
                    "status": "complete",
                    "error": "",
                    "updated_at": now,
                    "details": {"paper_count": 0},
                }
            )
            manifest["status"] = "awaiting_closeout"
        manifest["error"] = ""


def commit_note_publication(
    manifest_path: str | Path,
    paper: dict[str, Any],
    audit_path: str | Path,
    validation_path: str | Path,
    staged_note_path: str | Path,
    target_path: str | Path,
    *,
    job_artifact_id: str,
    lineage_parent_ids: list[str] | None = None,
    expected_hashes: dict[str, str] | None = None,
) -> str:
    """Atomically register validated note bytes and discharge one obligation."""
    paper_id = stable_paper_id(paper)
    component = safe_component(paper_id)
    generation_hint = int(read_json_object(manifest_path).get("review_generation", 0))
    validation_id = f"note-validation-g{generation_hint}-{component}-{sha256_file(validation_path)[:16]}"
    audit_id = f"note-audit-g{generation_hint}-{component}-{sha256_file(audit_path)[:16]}"
    note_id = f"note-g{generation_hint}-{component}-{sha256_file(staged_note_path)[:16]}"
    with locked_manifest(manifest_path) as manifest:
        expected = expected_hashes or {}
        current_hashes = {
            "audit": sha256_file(audit_path),
            "validation": sha256_file(validation_path),
            "note": sha256_file(staged_note_path),
        }
        if any(current_hashes.get(key) != value for key, value in expected.items()):
            raise WorkflowStateError("note publication inputs changed after validation")
        review_publication = manifest.get("review_publication")
        if (
            not isinstance(review_publication, dict)
            or review_publication.get("status") != "committed"
            or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
            or int(review_publication.get("generation", -1))
            != int(manifest.get("review_generation", 0))
        ):
            raise WorkflowStateError("note publication requires the current committed review")
        generation = int(manifest.get("review_generation", 0))
        if generation != generation_hint:
            raise WorkflowStateError("review generation changed before note publication")
        obligation = manifest.get("note_obligations", {}).get(paper_id)
        if not isinstance(obligation, dict) or obligation.get("status") not in {
            "evidence_ready",
            "drafting",
            "qa_failed",
            "failed",
        }:
            raise WorkflowStateError(f"note obligation is not publishable: {paper_id}")
        review_id = str(obligation.get("parent_artifact_id") or "review-decisions")
        if review_id != review_publication.get("decisions_artifact_id"):
            raise WorkflowStateError("note obligation is not from the current review")
        if int(obligation.get("review_generation", -1)) != generation:
            raise WorkflowStateError("note obligation is from a stale review generation")
        review = manifest["artifacts"].get(review_id)
        job = manifest["artifacts"].get(job_artifact_id)
        if not isinstance(review, dict) or not isinstance(job, dict):
            raise WorkflowStateError("note publication lacks review/job lineage")
        if job.get("parent_sha256", {}).get(review_id) != review.get("sha256"):
            raise WorkflowStateError("note job belongs to a stale review decision")
        if obligation.get("parent_sha256") and obligation.get("parent_sha256") != review.get("sha256"):
            raise WorkflowStateError("note obligation belongs to a stale review decision")
        extra_parents = list(lineage_parent_ids or [])
        if any(parent_id not in manifest.get("artifacts", {}) for parent_id in extra_parents):
            raise WorkflowStateError("note publication audit lineage is incomplete")

        audit_record = _artifact_record_locked(
            manifest,
            manifest_path,
            audit_id,
            audit_path,
            producer="independent-note-auditor",
            parents=[review_id, job_artifact_id, *extra_parents],
            artifact_kind="independent_note_audit",
        )
        audit_record["paper_id"] = paper_id
        manifest["artifacts"][audit_id] = audit_record
        validation_record = _artifact_record_locked(
            manifest,
            manifest_path,
            validation_id,
            validation_path,
            producer="note-validator",
            parents=[review_id, job_artifact_id, *extra_parents, audit_id],
            artifact_kind="note_validation",
        )
        validation_record["paper_id"] = paper_id
        manifest["artifacts"][validation_id] = validation_record
        note_record = _artifact_record_locked(
            manifest,
            manifest_path,
            note_id,
            staged_note_path,
            producer="note-finalize",
            parents=[review_id, job_artifact_id, *extra_parents, audit_id, validation_id],
            artifact_kind="published_note",
        )
        note_record["paper_id"] = paper_id
        manifest["artifacts"][note_id] = note_record

        now = utc_now()
        obligation.update(
            {
                "status": "publishing",
                "error": "",
                "note_path": note_record["path"],
                "note_artifact_id": note_id,
                "updated_at": now,
            }
        )
        publications = manifest.setdefault("note_publications", {})
        previous = publications.get(paper_id)
        if isinstance(previous, dict) and previous.get("artifact_id") != note_id:
            manifest.setdefault("note_publication_history", {}).setdefault(paper_id, []).append(
                dict(previous)
            )
        publications[paper_id] = {
            "status": "prepared",
            "artifact_id": note_id,
            "sha256": note_record["sha256"],
            "staged_path": note_record["path"],
            "target_path": str(Path(target_path).resolve()),
            "review_generation": generation,
            "decisions_artifact_id": review_id,
            "prepared_at": now,
        }
        manifest["stages"]["notes"].update(
            {
                "status": "running",
                "error": "",
                "updated_at": now,
                "details": {"state": "publishing", "paper_id": paper_id},
            }
        )
        manifest["status"] = "awaiting_notes"
        manifest["error"] = ""
    return note_id


def complete_note_publication(
    manifest_path: str | Path, paper_id: str, target_path: str | Path
) -> None:
    """Confirm the Obsidian mirror, then close the run when all notes are done."""
    target = Path(target_path).resolve()
    with locked_manifest(manifest_path) as manifest:
        _validate_publication_target_locked(manifest, manifest_path, target)
        review_publication = manifest.get("review_publication")
        if (
            not isinstance(review_publication, dict)
            or review_publication.get("status") != "committed"
            or manifest.get("stages", {}).get("review", {}).get("status") != "complete"
            or int(review_publication.get("generation", -1))
            != int(manifest.get("review_generation", 0))
        ):
            raise WorkflowStateError("note completion requires the current committed review")
        publication = manifest.get("note_publications", {}).get(paper_id)
        if not isinstance(publication, dict) or publication.get("status") not in {"prepared", "failed"}:
            raise WorkflowStateError(f"note publication is not prepared: {paper_id}")
        generation = int(manifest.get("review_generation", 0))
        if (
            int(publication.get("review_generation", -1)) != generation
            or publication.get("decisions_artifact_id")
            != review_publication.get("decisions_artifact_id")
        ):
            raise WorkflowStateError("note publication belongs to a stale review")
        if str(target) != publication.get("target_path"):
            raise WorkflowStateError("note publication target changed")
        note_id = str(publication["artifact_id"])
        if not _verify_artifact_locked(manifest, note_id):
            raise WorkflowStateError("note publication lineage is missing or changed")
        staged = Path(str(publication.get("staged_path") or ""))
        if not staged.is_file():
            raise WorkflowStateError("staged note publication is missing")
        staged_bytes = staged.read_bytes()
        if sha256_bytes(staged_bytes) != publication.get("sha256"):
            raise WorkflowStateError("staged note publication changed")
        if target.exists() and sha256_file(target) != publication.get("sha256"):
            timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = target.with_name(f"{target.stem}.bak-{timestamp}{target.suffix}")
            atomic_write_bytes(backup, target.read_bytes())
        atomic_write_bytes(target, staged_bytes)
        mirror_id = f"{note_id}-output"
        mirror = _artifact_record_locked(
            manifest,
            manifest_path,
            mirror_id,
            target,
            producer="note-publish",
            parents=[note_id],
            allow_external=True,
            artifact_kind="published_note_mirror",
        )
        if mirror["sha256"] != publication.get("sha256"):
            raise WorkflowStateError("note mirror changed while committing")
        if sha256_file(target) != publication.get("sha256"):
            raise WorkflowStateError("note mirror changed after registration")
        mirror["paper_id"] = paper_id
        manifest["artifacts"][mirror_id] = mirror
        now = utc_now()
        publication.update({"status": "committed", "committed_at": now})
        obligation = manifest["note_obligations"][paper_id]
        obligation["status"] = "complete"
        obligation["error"] = ""
        obligation["note_path"] = str(target)
        obligation["mirror_artifact_id"] = mirror_id
        obligation["updated_at"] = now
        unfinished = [
            item
            for item in manifest["note_obligations"].values()
            if isinstance(item, dict) and item.get("status") not in {"complete", "waived"}
        ]
        uncommitted = [
            item
            for item in manifest.get("note_publications", {}).values()
            if isinstance(item, dict) and item.get("status") != "committed"
        ]
        if not unfinished and not uncommitted:
            manifest["stages"]["notes"].update(
                {
                    "status": "complete",
                    "error": "",
                    "updated_at": now,
                    "details": {"state": "committed"},
                }
            )
            manifest["status"] = "awaiting_closeout"
            manifest["error"] = ""


def repair_committed_note_mirror(
    manifest_path: str | Path,
    paper_id: str,
    *,
    expected_generation: int,
    expected_decisions_artifact_id: str,
    expected_note_artifact_id: str,
) -> bool:
    """Verify a current committed note and repair its mirror under one lock."""
    with locked_manifest(manifest_path) as manifest:
        generation = int(manifest.get("review_generation", 0))
        review = manifest.get("review_publication")
        publication = manifest.get("note_publications", {}).get(paper_id)
        obligation = manifest.get("note_obligations", {}).get(paper_id)
        if (
            generation != int(expected_generation)
            or not isinstance(review, dict)
            or review.get("status") != "committed"
            or int(review.get("generation", -1)) != generation
            or review.get("decisions_artifact_id") != expected_decisions_artifact_id
            or not isinstance(publication, dict)
            or publication.get("status") != "committed"
            or int(publication.get("review_generation", -1)) != generation
            or publication.get("decisions_artifact_id") != expected_decisions_artifact_id
            or publication.get("artifact_id") != expected_note_artifact_id
            or not isinstance(obligation, dict)
            or int(obligation.get("review_generation", -1)) != generation
            or obligation.get("parent_artifact_id") != expected_decisions_artifact_id
        ):
            raise WorkflowStateError("committed note is from a stale review generation")
        note_id = str(publication["artifact_id"])
        if not _verify_artifact_locked(manifest, note_id):
            raise WorkflowStateError("committed note publication lineage changed")
        staged = Path(str(publication.get("staged_path") or ""))
        target = Path(str(publication.get("target_path") or "")).resolve()
        _validate_publication_target_locked(manifest, manifest_path, target)
        if not staged.is_file() or sha256_file(staged) != publication.get("sha256"):
            raise WorkflowStateError("committed staged note changed")
        repaired = not target.is_file() or sha256_file(target) != publication.get("sha256")
        if repaired:
            atomic_write_bytes(target, staged.read_bytes())
        mirror_id = str(obligation.get("mirror_artifact_id") or "")
        if not mirror_id or not _verify_artifact_locked(manifest, mirror_id):
            raise WorkflowStateError("committed note mirror lineage changed")
        if sha256_file(target) != publication.get("sha256"):
            raise WorkflowStateError("committed note mirror changed after repair")
        return repaired


def fail_note_publication(
    manifest_path: str | Path, paper_id: str, error: str
) -> None:
    """Persist a retryable external-mirror failure without losing staged bytes."""
    with locked_manifest(manifest_path) as manifest:
        publication = manifest.get("note_publications", {}).get(paper_id)
        if not isinstance(publication, dict) or publication.get("status") not in {
            "prepared",
            "failed",
        }:
            raise WorkflowStateError(f"note publication is not retryable: {paper_id}")
        now = utc_now()
        clean_error = str(error or "external note mirror failed")[-6000:]
        publication.update({"status": "failed", "error": clean_error, "updated_at": now})
        obligation = manifest["note_obligations"][paper_id]
        obligation.update({"status": "publishing", "error": clean_error, "updated_at": now})
        manifest["stages"]["notes"].update(
            {
                "status": "degraded",
                "error": clean_error,
                "updated_at": now,
                "details": {"state": "mirror_retry_required", "paper_id": paper_id},
            }
        )
        manifest["status"] = "awaiting_notes"
        manifest["error"] = clean_error


def verify_artifact(manifest_path: str | Path, artifact_id: str) -> bool:
    manifest = read_json_object(manifest_path)
    return _verify_artifact_locked(manifest, artifact_id)


def upsert_note_obligation(
    manifest_path: str | Path,
    paper: dict[str, Any],
    *,
    status: str = "pending",
    error: str = "",
    job_dir: str = "",
    note_path: str = "",
    parent_artifact_id: str = "",
    note_artifact_id: str = "",
) -> str:
    if status not in NOTE_STATUSES:
        raise WorkflowStateError(f"unknown note status: {status}")
    paper_id = stable_paper_id(paper)
    with locked_manifest(manifest_path) as manifest:
        current = manifest["note_obligations"].get(paper_id, {})
        previous = str(current.get("status") or "")
        allowed_transitions = {
            "": {"pending"},
            "pending": {"pending", "acquiring", "blocked_access", "human_action_required", "failed"},
            "acquiring": {"acquiring", "evidence_ready", "blocked_access", "human_action_required", "failed"},
            "evidence_ready": {"evidence_ready", "drafting", "failed"},
            "drafting": {"drafting", "qa_failed", "publishing", "complete", "failed"},
            "publishing": {"publishing", "complete", "failed"},
            "qa_failed": {"qa_failed", "drafting", "failed"},
            "blocked_access": {"blocked_access", "acquiring", "waived"},
            "human_action_required": {"human_action_required", "acquiring", "waived"},
            "failed": {"failed", "acquiring", "drafting", "waived"},
            "complete": {"complete"},
            "waived": {"waived"},
        }
        if status not in allowed_transitions.get(previous, set()):
            raise WorkflowStateError(
                f"invalid note transition for {paper_id}: {previous or '<new>'} -> {status}"
            )
        if parent_artifact_id:
            if parent_artifact_id not in manifest["artifacts"]:
                raise WorkflowStateError(f"unknown obligation parent artifact: {parent_artifact_id}")
        elif not current and status == "pending":
            raise WorkflowStateError("new note obligation requires a review decision artifact")
        if status == "complete":
            artifact = manifest["artifacts"].get(note_artifact_id)
            if not note_artifact_id or not isinstance(artifact, dict):
                raise WorkflowStateError("complete note obligation requires a registered note artifact")
            artifact_path = Path(str(artifact.get("path") or ""))
            if not artifact_path.is_file() or sha256_file(artifact_path) != artifact.get("sha256"):
                raise WorkflowStateError("registered note artifact is missing or changed")
            if artifact.get("artifact_kind") != "published_note":
                raise WorkflowStateError("note artifact is not a validated published note")
            if artifact.get("paper_id") != paper_id:
                raise WorkflowStateError("note artifact belongs to a different paper")
            if artifact.get("producer") != "note-finalize" or artifact_path.suffix.lower() != ".md":
                raise WorkflowStateError("note artifact has invalid producer or file type")
            expected_parent = str(
                parent_artifact_id or current.get("parent_artifact_id") or ""
            )
            if not expected_parent or expected_parent not in artifact.get("parents", []):
                raise WorkflowStateError("note artifact lacks review-decision lineage")
            validation_parents = [
                manifest["artifacts"].get(parent_id, {})
                for parent_id in artifact.get("parents", [])
            ]
            if not any(
                parent.get("artifact_kind") == "note_validation"
                and parent.get("paper_id") == paper_id
                for parent in validation_parents
            ):
                raise WorkflowStateError("note artifact lacks note-validation lineage")
            note_path = str(artifact_path)
        attempts = int(current.get("attempts", 0))
        if status in {"acquiring", "drafting"}:
            attempts += 1
        current.update(
            {
                "paper_id": paper_id,
                "doi": str(paper.get("doi") or ""),
                "pmid": str(paper.get("pmid") or paper.get("id") or ""),
                "title": str(paper.get("title") or ""),
                "status": status,
                "attempts": attempts,
                "error": str(error or ""),
                "job_dir": str(job_dir or current.get("job_dir") or ""),
                "note_path": str(note_path or current.get("note_path") or ""),
                "parent_artifact_id": str(
                    parent_artifact_id or current.get("parent_artifact_id") or ""
                ),
                "note_artifact_id": str(note_artifact_id or current.get("note_artifact_id") or ""),
                "updated_at": utc_now(),
            }
        )
        manifest["note_obligations"][paper_id] = current
    return paper_id


def unfinished_note_obligations(manifest_path: str | Path) -> list[dict[str, Any]]:
    manifest = read_json_object(manifest_path)
    complete = {"complete", "waived"}
    return [
        dict(value)
        for _, value in sorted(manifest.get("note_obligations", {}).items())
        if isinstance(value, dict) and value.get("status") not in complete
    ]
