"""Release-gate validation for a separately authored semantic audit file."""

from __future__ import annotations

import re
from typing import Any

AUDIT_SCHEMA_VERSION = 2


class IndependentAuditError(ValueError):
    pass


def _text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def validate_independent_audit(
    *,
    subject_id: str,
    author_id: str,
    claims: dict[str, str],
    frozen_artifact_sha256: str,
    evidence_sha256: str,
    allowed_evidence: dict[str, dict[str, str]],
    expected_auditor_id: str,
    expected_token_sha256: str,
    audit: Any,
) -> dict[str, Any]:
    if not isinstance(audit, dict) or audit.get("schema_version") != AUDIT_SCHEMA_VERSION:
        raise IndependentAuditError("missing or unsupported independent audit")
    if _text(audit.get("subject_id")) != subject_id:
        raise IndependentAuditError("independent audit subject mismatch")
    auditor_id = _text(audit.get("auditor_id"))
    author_id = _text(author_id)
    if len(author_id) < 8 or len(auditor_id) < 8 or auditor_id.casefold() == author_id.casefold():
        raise IndependentAuditError("audit requires distinct author and auditor identities")
    if auditor_id != _text(expected_auditor_id):
        raise IndependentAuditError("independent audit does not match the issued auditor identity")
    if _text(audit.get("frozen_artifact_sha256")) != _text(frozen_artifact_sha256):
        raise IndependentAuditError("independent audit is not bound to the frozen author artifact")
    if _text(audit.get("evidence_sha256")) != _text(evidence_sha256):
        raise IndependentAuditError("independent audit is not bound to the evidence bundle")
    import hashlib
    import secrets

    token_hash = hashlib.sha256(str(audit.get("audit_token") or "").encode("utf-8")).hexdigest()
    if not secrets.compare_digest(token_hash, _text(expected_token_sha256)):
        raise IndependentAuditError("independent audit token is missing or invalid")
    if audit.get("audit_mode") != "independent_evidence_review":
        raise IndependentAuditError("audit was not declared as an independent evidence review")
    if audit.get("verdict") != "pass":
        raise IndependentAuditError("independent audit did not pass")
    entries = audit.get("fields")
    if not isinstance(entries, list):
        raise IndependentAuditError("independent audit fields must be an array")
    by_field = {
        _text(item.get("field")): item for item in entries if isinstance(item, dict)
    }
    if set(by_field) != set(claims) or len(entries) != len(claims):
        raise IndependentAuditError("independent audit must cover every release claim exactly once")
    normalized = []
    for field, claim in claims.items():
        entry = by_field[field]
        # The whole frozen draft is already hash-bound. Legacy field hashes are
        # checked when supplied, but reviewers do not have to calculate them.
        if "claim_sha256" in entry and _text(entry["claim_sha256"]) != hashlib.sha256(
            _text(claim).encode("utf-8")
        ).hexdigest():
            raise IndependentAuditError(f"independent audit is stale for {field}")
        if entry.get("verdict") != "supported":
            raise IndependentAuditError(f"independent audit rejected {field}")
        if entry.get("unsupported_factual_additions", []) != []:
            raise IndependentAuditError(f"independent audit found unsupported additions in {field}")
        reason = _text(entry.get("reason"))
        if len(reason) < 18:
            raise IndependentAuditError(f"independent audit reason is too short for {field}")
        refs = entry.get("evidence_refs")
        if not isinstance(refs, list) or not refs:
            raise IndependentAuditError(f"independent audit lacks cited evidence for {field}")
        evidence_pool = allowed_evidence.get(field, {})
        normalized_refs = [_text(item) for item in refs]
        if len(normalized_refs) != len(set(normalized_refs)):
            raise IndependentAuditError(f"independent audit repeats evidence refs for {field}")
        for ref in normalized_refs:
            if ref not in evidence_pool:
                raise IndependentAuditError(f"independent audit cites unknown evidence {ref} for {field}")
        allowed_quotes = {_text(evidence_pool[ref]) for ref in normalized_refs}
        # Evidence refs point to the frozen source excerpts; copying those long
        # excerpts again into every audit entry adds no information.
        if "evidence_quotes" in entry:
            quotes = entry["evidence_quotes"]
            if not isinstance(quotes, list) or not quotes or any(
                _text(quote) not in allowed_quotes for quote in quotes
            ):
                raise IndependentAuditError(f"independent audit quote is not exact evidence for {field}")
        normalized_quotes = list(dict.fromkeys(_text(evidence_pool[ref]) for ref in normalized_refs))
        normalized.append(
            {
                "field": field,
                "verdict": "supported",
                "reason": reason,
                "evidence_refs": normalized_refs,
                "evidence_quotes": normalized_quotes,
            }
        )
    return {
        "schema_version": AUDIT_SCHEMA_VERSION,
        "subject_id": subject_id,
        "author_id": author_id,
        "auditor_id": auditor_id,
        "audit_mode": "independent_evidence_review",
        "verdict": "pass",
        "frozen_artifact_sha256": _text(frozen_artifact_sha256),
        "evidence_sha256": _text(evidence_sha256),
        "token_sha256": _text(expected_token_sha256),
        "fields": normalized,
    }
