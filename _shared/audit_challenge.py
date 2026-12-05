"""One-time capability binding an independent audit to frozen inputs."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from pathlib import Path
from typing import Any

from workflow_state import FileLock, atomic_write_json, read_json_object, sha256_file, utc_now


CHALLENGE_SCHEMA_VERSION = 1
_AGENT_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


class AuditChallengeError(ValueError):
    pass


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def issue_audit_challenge(
    *,
    subject_id: str,
    author_id: str,
    auditor_id: str,
    frozen_artifact_path: str | Path,
    evidence_sha256: str,
    challenge_path: str | Path,
) -> dict[str, str]:
    """Issue a token once; only its digest is persisted.

    The controller must use the system-returned subagent UUID as ``auditor_id``
    and pass the returned token only to that fresh auditor. A local workflow
    cannot prove that the controller itself is honest; this capability makes
    that explicit trust boundary durable and prevents accidental self-audit or
    post-audit author edits.
    """
    author = _text(author_id)
    auditor = _text(auditor_id)
    if len(author) < 8:
        raise AuditChallengeError("audit challenge requires a stable author_id")
    if not _AGENT_ID.fullmatch(auditor):
        raise AuditChallengeError("auditor_id must be the UUID returned by the subagent tool")
    if author.casefold() == auditor.casefold():
        raise AuditChallengeError("author and auditor identities must differ")
    artifact = Path(frozen_artifact_path).resolve()
    if not artifact.is_file():
        raise AuditChallengeError("frozen author artifact is missing")
    evidence_hash = _text(evidence_sha256).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", evidence_hash):
        raise AuditChallengeError("evidence_sha256 is invalid")
    target = Path(challenge_path).resolve()
    issue_lock = target.with_suffix(target.suffix + ".issue.lock")
    with FileLock(issue_lock, stale_after=60.0):
        if target.exists():
            raise AuditChallengeError(
                "an audit challenge was already issued; change/refreeze the author artifact before reissuing"
            )
        token = secrets.token_urlsafe(32)
        payload = {
            "schema_version": CHALLENGE_SCHEMA_VERSION,
            "subject_id": _text(subject_id),
            "author_id": author,
            "auditor_id": auditor,
            "frozen_artifact_path": str(artifact),
            "frozen_artifact_sha256": sha256_file(artifact),
            "evidence_sha256": evidence_hash,
            "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
            "issued_at": utc_now(),
        }
        atomic_write_json(target, payload)
    return {"auditor_id": auditor, "audit_token": token, **payload}


def validate_audit_challenge(
    *,
    challenge: Any,
    subject_id: str,
    author_id: str,
    auditor_id: str,
    audit_token: str,
    frozen_artifact_path: str | Path,
    evidence_sha256: str,
) -> dict[str, Any]:
    if not isinstance(challenge, dict) or challenge.get("schema_version") != CHALLENGE_SCHEMA_VERSION:
        raise AuditChallengeError("missing or unsupported audit challenge")
    expected = {
        "subject_id": _text(subject_id),
        "author_id": _text(author_id),
        "auditor_id": _text(auditor_id),
        "evidence_sha256": _text(evidence_sha256).lower(),
    }
    for key, value in expected.items():
        if _text(challenge.get(key)) != value:
            raise AuditChallengeError(f"audit challenge {key} mismatch")
    artifact = Path(frozen_artifact_path).resolve()
    if str(artifact) != challenge.get("frozen_artifact_path"):
        raise AuditChallengeError("audit challenge frozen artifact path mismatch")
    if not artifact.is_file() or sha256_file(artifact) != challenge.get("frozen_artifact_sha256"):
        raise AuditChallengeError("frozen author artifact changed after challenge issuance")
    token_hash = hashlib.sha256(str(audit_token or "").encode("utf-8")).hexdigest()
    if not secrets.compare_digest(token_hash, str(challenge.get("token_sha256") or "")):
        raise AuditChallengeError("independent audit token is missing or invalid")
    return dict(challenge)


def load_audit_challenge(path: str | Path) -> dict[str, Any]:
    return read_json_object(path)


def consume_audit_challenge(
    challenge_path: str | Path,
    audit_path: str | Path,
    receipt_path: str | Path,
) -> dict[str, Any]:
    """Consume a challenge once, allowing retries only for the exact audit bytes."""
    challenge = Path(challenge_path).resolve()
    audit = Path(audit_path).resolve()
    receipt = Path(receipt_path).resolve()
    if not challenge.is_file() or not audit.is_file():
        raise AuditChallengeError("audit challenge or accepted audit is missing")
    payload = {
        "schema_version": CHALLENGE_SCHEMA_VERSION,
        "challenge_sha256": sha256_file(challenge),
        "audit_sha256": sha256_file(audit),
        "consumed_at": utc_now(),
    }
    receipt.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(receipt.with_suffix(receipt.suffix + ".lock"), stale_after=60.0):
        if receipt.exists():
            existing = read_json_object(receipt)
            if (
                existing.get("challenge_sha256") != payload["challenge_sha256"]
                or existing.get("audit_sha256") != payload["audit_sha256"]
            ):
                raise AuditChallengeError(
                    "audit challenge was already consumed by a different audit"
                )
            return existing
        atomic_write_json(receipt, payload)
        existing = read_json_object(receipt)
        if (
            existing.get("challenge_sha256") != payload["challenge_sha256"]
            or existing.get("audit_sha256") != payload["audit_sha256"]
        ):
            raise AuditChallengeError("audit consumption receipt changed while committing")
        return existing
