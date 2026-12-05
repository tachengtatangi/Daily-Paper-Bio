"""Evidence-first, resumable note jobs for paper-reader."""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

try:
    from PIL import Image
except ImportError:  # Validation will conservatively reject raster evidence.
    Image = None


SCRIPT_DIR = Path(__file__).resolve().parent
SHARED_DIR = SCRIPT_DIR.parent / "_shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from user_config import concepts_dir, obsidian_vault_path, paper_notes_dir, pdf_picture_root_dir
from runtime_cleanup import cleanup_mineru_after_publication
from concept_registry import build_registry
from independent_audit import IndependentAuditError, validate_independent_audit
from audit_challenge import (
    AuditChallengeError,
    consume_audit_challenge,
    issue_audit_challenge,
    load_audit_challenge,
    validate_audit_challenge,
)
from reader_pdf_text import (
    strip_mineru_markdown_noise,
    validate_mineru_binding,
    validate_pdf_path,
)
from workflow_state import (
    WorkflowStateError,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    commit_note_publication,
    complete_note_publication,
    fail_note_publication,
    locked_manifest,
    pubmed_id,
    read_json_object,
    repair_committed_note_mirror,
    register_artifact,
    safe_component,
    sha256_bytes,
    sha256_file,
    stable_paper_id,
    stable_json_bytes,
    utc_now,
    upsert_note_obligation,
    verify_artifact,
)


NOTE_JOB_SCHEMA_VERSION = 7
PLACEHOLDERS = ("TODO", "待补", "待填写", "lorem ipsum", "????", "不足以自动生成")
CLAIM_TYPES = {
    "reported_context",
    "reported_method",
    "reported_result",
    "author_interpretation",
    "reviewer_inference",
}


def _allowed_claim_types(field: str) -> set[str]:
    if field == "overview.one_sentence_conclusion" or field.startswith("findings.items."):
        return {"reported_result", "author_interpretation"}
    if field in {"overview.research_question", "study.study_system"}:
        return {"reported_context", "author_interpretation"}
    if field == "study.data_and_design" or field.startswith("study.methods."):
        return {"reported_method"}
    return {"reviewer_inference"}


class NoteValidationError(WorkflowStateError):
    pass


def normalize_text(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_list(value: Any) -> list[str]:
    values = value if isinstance(value, (list, tuple, set)) else [value]
    output: list[str] = []
    seen: set[str] = set()
    for item in values:
        clean = normalize_text(item)
        if clean and clean.casefold() not in seen:
            seen.add(clean.casefold())
            output.append(clean)
    return output


def _json_safe(value: Any) -> Any:
    if isinstance(value, str):
        def strip_url(match: re.Match[str]) -> str:
            try:
                parsed = urlsplit(match.group(0))
                netloc = parsed.netloc.rsplit("@", 1)[-1]
                return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))
            except ValueError:
                return "<redacted-url>"

        sanitized = re.sub(r"https?://[^\s\"'<>]+", strip_url, value, flags=re.IGNORECASE)
        for pattern in (
            r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)\S+",
            r"(?i)(x-amz-(?:signature|credential|security-token|expires)\s*[:=]\s*)[^&\s,;]+",
            r"(?i)((?:api[_-]?key|signature|credential|access[_-]?token|refresh[_-]?token|token)\s*[:=]\s*)[^&\s,;]+",
        ):
            sanitized = re.sub(pattern, r"\1<redacted>", sanitized)
        return sanitized
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _valid_pdf(path_value: Any) -> tuple[Path | None, str]:
    raw = normalize_text(path_value)
    if not raw:
        return None, ""
    path = Path(raw).resolve()
    validation = validate_pdf_path(path)
    if validation.get("valid") is True:
        return path, str(validation.get("sha256") or "")
    return None, ""


def _mineru_is_bound_to_pdf(
    record: dict[str, Any], mineru_path: Path | None, pdf_sha256: str
) -> bool:
    provenance = record.get("mineru_provenance")
    if not mineru_path or not pdf_sha256 or not isinstance(provenance, dict):
        return False
    verified = validate_mineru_binding(
        pdf_path=record.get("downloaded_pdf")
        or record.get("publisher_pdf")
        or record.get("pdf_path")
        or record.get("local_pdf"),
        markdown_path=mineru_path,
        sidecar_path=record.get("mineru_sidecar") or "",
        output_dir=record.get("mineru_output_dir") or "",
    )
    if not verified or verified.get("provenance") != provenance:
        return False
    return (
        normalize_text(record.get("source_document_sha256")).lower()
        == pdf_sha256.lower()
        and normalize_text(provenance.get("pdf_sha256")).lower()
        == pdf_sha256.lower()
        and normalize_text(provenance.get("markdown_sha256")).lower()
        == sha256_file(mineru_path).lower()
        and int(provenance.get("pdf_page_count") or 0) >= 1
        and normalize_text(provenance.get("pdf_parser")).casefold() == "pypdf"
        and bool(normalize_text(provenance.get("mineru_version")))
        and bool(normalize_text(provenance.get("method")))
        and bool(normalize_text(provenance.get("backend")))
    )


def _read_text_file(path_value: Any) -> tuple[Path | None, str]:
    raw = normalize_text(path_value)
    if not raw:
        return None, ""
    path = Path(raw)
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None, ""
    return (path.resolve(), text) if normalize_text(text) else (None, "")


def _article_section_count(text: str) -> int:
    return sum(
        bool(re.search(pattern, text, re.IGNORECASE | re.MULTILINE))
        for pattern in (
            r"^(?:#{1,4}\s+)?(?:\d+[.)]?\s*)?.*(?:introduction|background|引言|背景)\s*$",
            r"^(?:#{1,4}\s+)?(?:\d+[.)]?\s*)?.*(?:methods?|materials?|方法|材料)\s*$",
            r"^(?:#{1,4}\s+)?(?:\d+[.)]?\s*)?.*(?:results?|findings?|结果)\s*$",
            r"^(?:#{1,4}\s+)?(?:\d+[.)]?\s*)?.*(?:discussion|conclusions?|讨论|结论)\s*$",
        )
    )


def evidence_tier(
    record: dict[str, Any], full_text: str, *, valid_pdf: bool, text_engine: str
) -> str:
    abstract = normalize_text(record.get("abstract"))
    extraction_failure = " ".join(
        normalize_text(record.get(key))
        for key in ("full_text_status", "access_issue", "paywall_reason", "summary_mode")
    ).casefold()
    scientific_text = strip_mineru_markdown_noise(full_text)
    full_norm = normalize_text(scientific_text)
    same_as_abstract = bool(abstract) and full_norm == abstract
    distinct_from_abstract = True
    if abstract:
        abstract_core = re.sub(r"[^\w\u3400-\u9fff]+", "", abstract.casefold())
        full_core = re.sub(r"[^\w\u3400-\u9fff]+", "", scientific_text.casefold())
        residual = full_core.replace(abstract_core, "") if abstract_core else full_core
        distinct_from_abstract = len(residual) >= max(500, int(len(full_core) * 0.15))
    if (
        valid_pdf
        and text_engine.casefold() == "mineru"
        and not same_as_abstract
        and distinct_from_abstract
        and len(scientific_text) >= 5000
        and _article_section_count(full_text) >= 2
        and not any(
            token in extraction_failure
            for token in ("only abstract", "abstract only", "仅摘要", "pdf and mineru extraction failed")
        )
    ):
        return "full_text"
    compact_abstract = re.sub(r"[^\w\u3400-\u9fff]+", "", abstract.casefold())
    chunks = [compact_abstract[index : index + 24] for index in range(0, len(compact_abstract), 24)]
    unique_ratio = len(set(chunks)) / max(1, len(chunks))
    lexical_units = re.findall(r"[a-z]{3,}", abstract.casefold())
    # Chinese has no word separators; count adjacent character pairs, not sentences.
    for chunk in re.findall(r"[\u3400-\u9fff]{2,}", abstract):
        lexical_units.extend(chunk[index : index + 2] for index in range(len(chunk) - 1))
    placeholder = any(
        token in abstract.casefold()
        for token in (
            "abstract unavailable",
            "no abstract available",
            "only abstract",
            "仅摘要",
            "摘要不可用",
            "暂无摘要",
        )
    )
    if (
        len(abstract) >= 120
        and len(set(lexical_units)) >= 8
        and unique_ratio >= 0.35
        and not placeholder
    ):
        return "abstract"
    blocked_text = " ".join(
        normalize_text(record.get(key))
        for key in ("full_text_status", "access_issue", "paywall_reason", "summary_mode")
    ).lower()
    if any(token in blocked_text for token in ("blocked", "paywall", "captcha", "robot", "受限")):
        return "blocked"
    return "metadata"


def _existing_concepts() -> list[str]:
    registry = build_registry(concepts_dir())
    return [
        item["name"]
        for item in registry.get("concepts", [])
        if item.get("evidence_usable") is True
    ]


def _image_metadata(path: Path) -> dict[str, Any]:
    if Image is None:
        return {"valid": False, "format": "", "width": 0, "height": 0}
    try:
        with Image.open(path) as image:
            image.verify()
        with Image.open(path) as image:
            width, height = image.size
            image_format = str(image.format or "").upper()
        valid = width >= 200 and height >= 150 and width * height >= 60000
        return {"valid": valid, "format": image_format, "width": width, "height": height}
    except (OSError, ValueError):
        return {"valid": False, "format": "", "width": 0, "height": 0}


def _figure_one_identity(item: dict[str, Any], path: Path | None) -> bool:
    explicit = " ".join(
        normalize_text(value)
        for value in (item.get("label"), item.get("figure_label"), item.get("caption"))
    )
    explicit_numbers = re.findall(r"\bfig(?:ure)?\s*[-_.:]?\s*0*(\d+)\b", explicit, re.IGNORECASE)
    if re.search(
        r"(?i)(?:\b(?:supplementary|supplemental|extended\s+data)\s+fig(?:ure)?\b|"
        r"\bfig(?:ure)?\s*[-_.:]?\s*s\s*\d+\b|"
        r"\bfig(?:ure)?\s*[-_.:]?\s*0*1\s*(?:[-—:]?\s*figure\s+supplement|supplement|inset)\b)",
        explicit,
    ):
        return False
    if explicit_numbers and any(number != "1" for number in explicit_numbers):
        return False
    text = " ".join(
        normalize_text(value)
        for value in (
            item.get("label"),
            item.get("figure_label"),
            item.get("caption"),
            item.get("url"),
            item.get("source_url"),
            path.name if path else "",
        )
    )
    return bool(
        re.search(
            r"(?:\bfig(?:ure)?\s*[-_.:]?\s*0*1\b|[-_/]gr0?1\b|[-_/][a-z0-9]+f0?1\b)",
            text,
            re.IGNORECASE,
        )
    )


def _figure_records(record: dict[str, Any], pdf_hash: str = "") -> list[dict[str, Any]]:
    output: list[dict[str, Any]] = []
    raw_items = record.get("figure_items") or []
    if not isinstance(raw_items, list):
        raw_items = []
    raw_paths = record.get("figure_paths") or []
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    for index, item in enumerate(raw_items, 1):
        if not isinstance(item, dict):
            continue
        path_text = normalize_text(
            item.get("path") or item.get("local_path") or item.get("downloaded_path")
        )
        path = Path(path_text).resolve() if path_text and Path(path_text).is_file() else None
        image = _image_metadata(path) if path else {"valid": False, "format": "", "width": 0, "height": 0}
        source_url = str(_json_safe(normalize_text(item.get("url") or item.get("source_url"))))
        provenance = normalize_text(item.get("source") or item.get("provenance"))
        is_figure_one = _figure_one_identity(item, path)
        from_pdf = provenance.casefold() in {"pdf_extraction", "pdfimage", "pdf"}
        source_document_hash = normalize_text(item.get("source_document_sha256"))
        page_number = item.get("page_number")
        bbox = item.get("figure_bbox") or item.get("crop_bbox") or item.get("bbox")
        extraction_method = normalize_text(item.get("extraction_method"))
        caption_identity = bool(
            re.search(
                r"\bfig(?:ure)?\s*[-_.:]?\s*0*1\b",
                normalize_text(item.get("matched_caption") or item.get("caption")),
                re.IGNORECASE,
            )
        )
        pdf_provenance = bool(
            from_pdf
            and pdf_hash
            and source_document_hash == pdf_hash
            and isinstance(page_number, int)
            and page_number >= 1
            and isinstance(bbox, (list, tuple))
            and len(bbox) == 4
            and extraction_method
            and caption_identity
        )
        recorded_content_hash = normalize_text(item.get("content_sha256"))
        receipt_path_text = normalize_text(item.get("acquisition_receipt_path"))
        receipt_path = Path(receipt_path_text).resolve() if receipt_path_text else None
        http_provenance = False
        if source_url.startswith(("http://", "https://")) and path and recorded_content_hash:
            try:
                receipt = read_json_object(receipt_path) if receipt_path and receipt_path.is_file() else {}
                http_provenance = bool(
                    recorded_content_hash == sha256_file(path)
                    and receipt.get("schema_version") == 1
                    and str(_json_safe(receipt.get("source_url"))) == source_url
                    and receipt.get("content_sha256") == recorded_content_hash
                    and receipt.get("local_path") == str(path)
                )
            except (OSError, ValueError, TypeError):
                http_provenance = False
        provenance_complete = bool(http_provenance or pdf_provenance)
        usable = bool(path and image["valid"] and is_figure_one and provenance_complete)
        output.append(
            {
                "evidence_id": f"figure:{index}",
                "label": normalize_text(item.get("label") or item.get("figure_label")),
                "figure_number": 1 if is_figure_one else item.get("index") or "",
                "caption": normalize_text(item.get("caption")),
                "path": str(path or ""),
                "sha256": sha256_file(path) if path else "",
                "source_url": source_url,
                "content_sha256": recorded_content_hash,
                "acquisition_receipt_path": str(receipt_path or ""),
                "acquisition_receipt_sha256": (
                    sha256_file(receipt_path) if receipt_path and receipt_path.is_file() else ""
                ),
                "provenance": provenance or ("pdf_extraction" if pdf_hash else ""),
                "source_document_sha256": source_document_hash if not source_url else "",
                "page_number": page_number if from_pdf else "",
                "bbox": list(bbox) if isinstance(bbox, (list, tuple)) else [],
                "extraction_method": extraction_method,
                "image": image,
                "is_figure_one": is_figure_one,
                "provenance_complete": provenance_complete,
                "usable_as_evidence": usable,
            }
        )
    known_paths = {item["path"] for item in output if item["path"]}
    for raw in raw_paths:
        path = Path(str(raw))
        if not path.is_file() or str(path.resolve()) in known_paths:
            continue
        index = len(output) + 1
        output.append(
            {
                "evidence_id": f"figure:{index}",
                "label": f"Figure {index}",
                "caption": "",
                "path": str(path.resolve()),
                "sha256": sha256_file(path),
                "source_url": "",
                "provenance": "local figure asset",
                "source_document_sha256": "",
                "image": _image_metadata(path),
                "is_figure_one": False,
                "provenance_complete": False,
                "usable_as_evidence": False,
            }
        )
    return output


def _split_markdown_sections(text: str) -> list[dict[str, Any]]:
    matches = list(re.finditer(r"(?m)^(#{1,6})\s+(.+?)\s*$", text))
    if not matches:
        return [{"title": "Full text", "level": 1, "start": 0, "end": len(text), "text": text}]
    sections: list[dict[str, Any]] = []
    if matches[0].start() > 0 and normalize_text(text[: matches[0].start()]):
        sections.append(
            {"title": "Preamble", "level": 1, "start": 0, "end": matches[0].start(), "text": text[: matches[0].start()]}
        )
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append(
            {
                "title": normalize_text(match.group(2)),
                "level": len(match.group(1)),
                "start": match.start(),
                "end": end,
                "text": text[match.start() : end],
            }
        )
    return sections


def _target_note_path(record: dict[str, Any], created: str) -> Path:
    title = normalize_text(record.get("title")) or "untitled-paper"
    paper_id = stable_paper_id(record)
    identifier = paper_id.split(":", 1)[1].replace("/", "_")
    safe_title = re.sub(r'[\\/:*?"<>|]+', " ", title)
    safe_title = re.sub(r"\s+", " ", safe_title).strip()[:150]
    return paper_notes_dir() / "_inbox" / f"{safe_component(identifier)} - {safe_title}.md"


def prepare_note_job(
    record: dict[str, Any],
    source: str,
    mode: str,
    created: str,
    job_dir: str | Path,
    *,
    run_manifest: str | Path | None = None,
) -> dict[str, Any]:
    job_root = Path(job_dir).resolve()
    manifest_path = Path(run_manifest).resolve() if run_manifest else None
    review_parent = ""
    review_parent_sha = ""
    review_generation = 0
    metadata_upstream_candidate: dict[str, Any] | None = None
    metadata_upstream_artifact_id = ""
    if manifest_path:
        current_manifest = read_json_object(manifest_path)
        review_publication = current_manifest.get("review_publication")
        if (
            not isinstance(review_publication, dict)
            or review_publication.get("status") != "committed"
            or current_manifest.get("stages", {}).get("review", {}).get("status") != "complete"
            or int(review_publication.get("generation", -1))
            != int(current_manifest.get("review_generation", 0))
        ):
            raise NoteValidationError("note preparation requires the current committed review")
        paper_id_probe = stable_paper_id(_json_safe(record))
        obligation = current_manifest.get("note_obligations", {}).get(paper_id_probe)
        if not isinstance(obligation, dict):
            raise NoteValidationError("note preparation requires a current must-read obligation")
        review_parent = str(obligation.get("parent_artifact_id") or "")
        review_parent_sha = str(obligation.get("parent_sha256") or "")
        review_generation = int(current_manifest.get("review_generation", 0))
        metadata_upstream_artifact_id = str(review_publication.get("job_artifact_id") or "")
        upstream_record = current_manifest.get("artifacts", {}).get(
            metadata_upstream_artifact_id
        )
        if (
            not isinstance(upstream_record, dict)
            or not verify_artifact(manifest_path, metadata_upstream_artifact_id)
        ):
            raise NoteValidationError("note metadata lacks a verified review-job source")
        upstream_job = read_json_object(upstream_record["path"])
        metadata_upstream_candidate = next(
            (
                item
                for item in upstream_job.get("candidates", [])
                if isinstance(item, dict) and item.get("paper_id") == paper_id_probe
            ),
            None,
        )
        if not isinstance(metadata_upstream_candidate, dict):
            raise NoteValidationError("note metadata paper is absent from the review job")
        review_record = current_manifest.get("artifacts", {}).get(review_parent)
        if (
            review_parent != review_publication.get("decisions_artifact_id")
            or not isinstance(review_record, dict)
            or review_record.get("sha256") != review_parent_sha
            or not verify_artifact(manifest_path, review_parent)
        ):
            raise NoteValidationError("note obligation is not bound to the current review")
    job_root.mkdir(parents=True, exist_ok=True)
    evidence_dir = job_root / "evidence"
    sections_dir = evidence_dir / "sections"
    sections_dir.mkdir(parents=True, exist_ok=True)
    safe_record = _json_safe(record)
    paper_id = stable_paper_id(safe_record)
    record_path = job_root / "record.json"
    atomic_write_json(record_path, safe_record)
    metadata_evidence_path = job_root / "evidence" / "metadata-source.json"
    metadata_source_record = metadata_upstream_candidate or safe_record
    metadata_evidence = {
        "source_kind": (
            "review_job_candidate_snapshot"
            if metadata_upstream_candidate is not None
            else "caller_supplied_unverified"
        ),
        "source_url": _json_safe(normalize_text(safe_record.get("url") or source)),
        "title": normalize_text(metadata_source_record.get("title")),
        "authors": metadata_source_record.get("authors") or [],
        "journal": normalize_text(metadata_source_record.get("journal")),
        "doi": normalize_text(metadata_source_record.get("doi")),
        "pmid": pubmed_id(metadata_source_record),
        "acquisition_path": normalize_text(safe_record.get("acquisition_path")),
        "upstream_artifact_id": metadata_upstream_artifact_id,
        "upstream_artifact_sha256": (
            current_manifest["artifacts"][metadata_upstream_artifact_id]["sha256"]
            if metadata_upstream_artifact_id
            else ""
        ),
        "upstream_candidate_sha256": sha256_bytes(
            stable_json_bytes(metadata_source_record)
        ),
        "abstract": normalize_text(metadata_source_record.get("abstract")),
        "abstract_sha256": sha256_bytes(
            normalize_text(metadata_source_record.get("abstract")).encode("utf-8")
        ),
    }
    upstream_abstract = normalize_text(metadata_source_record.get("abstract"))
    acquired_abstract = normalize_text(safe_record.get("abstract"))
    abstract = upstream_abstract if metadata_upstream_candidate is not None else acquired_abstract
    metadata_evidence["abstract_acquisition"] = {
        "abstract": acquired_abstract,
        "sha256": sha256_bytes(acquired_abstract.encode("utf-8")),
        "source_url": metadata_evidence["source_url"],
        "acquisition_path": metadata_evidence["acquisition_path"],
        "differs_from_review": (
            acquired_abstract != upstream_abstract
            if metadata_upstream_candidate is not None
            else None
        ),
    }
    atomic_write_json(metadata_evidence_path, metadata_evidence)
    concept_registry = build_registry(concepts_dir())
    concept_records = [
        {
            key: item.get(key)
            for key in (
                "concept_id",
                "name",
                "aliases",
                "evidence_excerpt",
                "evidence_source_path",
                "evidence_source_sha256",
                "evidence_excerpt_sha256",
                "evidence_usable",
            )
        }
        for item in concept_registry.get("concepts", [])
        if item.get("evidence_usable") is True
    ]
    concept_snapshot_path = evidence_dir / "library-concepts.json"
    atomic_write_json(
        concept_snapshot_path,
        {
            "schema_version": concept_registry.get("schema_version", 1),
            "concepts": concept_records,
        },
    )

    original_pdf_path, original_pdf_hash = _valid_pdf(
        safe_record.get("downloaded_pdf")
        or safe_record.get("publisher_pdf")
        or safe_record.get("pdf_path")
        or safe_record.get("local_pdf")
    )
    mineru_path, mineru_text = _read_text_file(safe_record.get("mineru_markdown"))
    mineru_bound = _mineru_is_bound_to_pdf(
        safe_record, mineru_path, original_pdf_hash
    )
    full_text = mineru_text if mineru_bound else ""
    engine = "mineru" if mineru_bound else "unverified_or_unavailable"
    tier = evidence_tier(
        {**safe_record, "abstract": abstract},
        full_text,
        valid_pdf=bool(original_pdf_path),
        text_engine=engine,
    )
    if tier != "full_text":
        full_text = ""
        mineru_path = None
        mineru_text = ""

    pdf_path: Path | None = None
    pdf_hash = ""
    if original_pdf_path:
        pdf_path = evidence_dir / "source.pdf"
        atomic_write_bytes(pdf_path, original_pdf_path.read_bytes())
        pdf_hash = sha256_file(pdf_path)

    mineru_snapshot: Path | None = None
    if mineru_path:
        mineru_snapshot = evidence_dir / "original-mineru.md"
        atomic_write_bytes(mineru_snapshot, mineru_path.read_bytes())
        mineru_text = mineru_snapshot.read_text(encoding="utf-8-sig", errors="replace")
        full_text = mineru_text

    abstract_path = evidence_dir / "abstract.txt"
    atomic_write_text(abstract_path, abstract)
    full_text_path = evidence_dir / "full-text.md"
    if full_text:
        if mineru_snapshot:
            atomic_write_bytes(full_text_path, mineru_snapshot.read_bytes())
        else:
            atomic_write_text(full_text_path, full_text)

    section_index: list[dict[str, Any]] = []
    if full_text:
        for index, section in enumerate(_split_markdown_sections(full_text), 1):
            evidence_id = f"section:{index:03d}"
            section_path = sections_dir / f"{index:03d}-{safe_component(section['title'])}.md"
            atomic_write_text(section_path, section["text"])
            section_index.append(
                {
                    "evidence_id": evidence_id,
                    "title": section["title"],
                    "level": section["level"],
                    "start": section["start"],
                    "end": section["end"],
                    "path": str(section_path),
                    "sha256": sha256_file(section_path),
                }
            )
    section_index_path = evidence_dir / "section-index.json"
    atomic_write_json(section_index_path, section_index)
    figures = _figure_records(safe_record, pdf_hash)
    figure_snapshot_dir = evidence_dir / "figures"
    figure_receipt_dir = evidence_dir / "figure-receipts"
    for item in figures:
        raw_path = Path(str(item.get("path") or ""))
        if not raw_path.is_file() or not item.get("sha256"):
            continue
        suffix = raw_path.suffix.lower() or ".img"
        snapshot = figure_snapshot_dir / (
            f"{safe_component(str(item['evidence_id']))}-{item['sha256'][:16]}{suffix}"
        )
        atomic_write_bytes(snapshot, raw_path.read_bytes())
        item["path"] = str(snapshot.resolve())
        item["sha256"] = sha256_file(snapshot)
        receipt = Path(str(item.get("acquisition_receipt_path") or ""))
        if receipt.is_file() and item.get("acquisition_receipt_sha256") == sha256_file(receipt):
            receipt_snapshot = figure_receipt_dir / f"{safe_component(str(item['evidence_id']))}.json"
            atomic_write_bytes(receipt_snapshot, receipt.read_bytes())
            item["acquisition_receipt_path"] = str(receipt_snapshot.resolve())
            item["acquisition_receipt_sha256"] = sha256_file(receipt_snapshot)
    figures_path = evidence_dir / "figures.json"
    atomic_write_json(figures_path, figures)

    source_manifest = {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "paper_id": paper_id,
        "record": {"path": str(record_path), "sha256": sha256_file(record_path)},
        "metadata_evidence": {
            "path": str(metadata_evidence_path),
            "sha256": sha256_file(metadata_evidence_path),
        },
        "library_concept_evidence": {
            "path": str(concept_snapshot_path),
            "sha256": sha256_file(concept_snapshot_path),
        },
        "title": normalize_text(safe_record.get("title")),
        "doi": normalize_text(safe_record.get("doi")),
        "pmid": pubmed_id(safe_record),
        "source": _json_safe(source),
        "summary_mode": normalize_text(safe_record.get("summary_mode")),
        "evidence_tier": tier,
        "abstract_chars": len(normalize_text(abstract)),
        "abstract": {"path": str(abstract_path), "sha256": sha256_file(abstract_path)},
        "full_text_chars": len(full_text),
        "full_text": {
            "path": str(full_text_path) if full_text else "",
            "sha256": sha256_file(full_text_path) if full_text else "",
        },
        "section_count": len(section_index),
        "section_index": {
            "path": str(section_index_path),
            "sha256": sha256_file(section_index_path),
        },
        "sections": section_index,
        "text_engine": engine,
        "pdf": {"path": str(pdf_path or ""), "sha256": pdf_hash, "valid_pdf": bool(pdf_path)},
        "mineru": {
            "markdown_path": str(mineru_snapshot or ""),
            "original_path": str(mineru_path or ""),
            "output_dir": (
                normalize_text(safe_record.get("mineru_output_dir")) if mineru_bound else ""
            ),
            "sidecar_path": (
                normalize_text(safe_record.get("mineru_sidecar")) if mineru_bound else ""
            ),
            "sha256": sha256_file(mineru_snapshot) if mineru_snapshot else "",
            "chars": len(mineru_text),
        },
        "figures": figures,
        "figures_manifest": {
            "path": str(figures_path),
            "sha256": sha256_file(figures_path),
        },
        "acquisition_path": normalize_text(safe_record.get("acquisition_path")),
        "access_issue": normalize_text(
            safe_record.get("access_issue") or safe_record.get("paywall_reason") or safe_record.get("full_text_status")
        ),
        "acquisition_diagnostics": _json_safe(safe_record.get("acquisition_diagnostics") or []),
    }
    source_manifest_path = job_root / "source-manifest.json"
    atomic_write_json(source_manifest_path, source_manifest)

    evidence_artifact_id = ""
    job_artifact_id = ""
    if manifest_path:
        upsert_note_obligation(manifest_path, safe_record, status="acquiring")
        asset_paths: list[tuple[str, Path]] = [
            ("record", record_path),
            ("metadata", metadata_evidence_path),
            ("library-concepts", concept_snapshot_path),
            ("abstract", abstract_path),
            ("section-index", section_index_path),
            ("figures-manifest", figures_path),
        ]
        if full_text:
            asset_paths.append(("full-text", full_text_path))
        if pdf_path:
            asset_paths.append(("pdf", pdf_path))
        if mineru_snapshot:
            asset_paths.append(("mineru", mineru_snapshot))
        asset_paths.extend(
            (f"section-{index}", Path(item["path"]))
            for index, item in enumerate(section_index, 1)
        )
        asset_paths.extend(
            (f"figure-{index}", Path(item["path"]))
            for index, item in enumerate(figures, 1)
            if item.get("path") and Path(str(item["path"])).is_file()
        )
        asset_ids: list[str] = []
        evidence_revision = sha256_file(source_manifest_path)[:12]
        for label, path in asset_paths:
            asset_id = (
                f"note-source-g{review_generation}-{safe_component(paper_id)}-{safe_component(label)}-"
                f"{evidence_revision}"
            )
            register_artifact(
                manifest_path,
                asset_id,
                path,
                producer="note-evidence-snapshot",
                parents=[review_parent],
                artifact_kind="note_source_asset",
                paper_id=paper_id,
            )
            asset_ids.append(asset_id)
        evidence_artifact_id = (
            f"note-evidence-g{review_generation}-{safe_component(paper_id)}-{sha256_file(source_manifest_path)[:12]}"
        )
        register_artifact(
            manifest_path,
            evidence_artifact_id,
            source_manifest_path,
            producer="note-evidence-prepare",
            parents=[review_parent, *asset_ids],
            artifact_kind="note_evidence",
            paper_id=paper_id,
        )
        job_artifact_id = (
            f"note-job-g{review_generation}-{safe_component(paper_id)}-{sha256_file(source_manifest_path)[:12]}"
        )

    concepts = [item["name"] for item in concept_records]
    target_note = _target_note_path(safe_record, created)
    evidence_seal_path = job_root / "evidence-seal.json"
    job = {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "job_id": safe_component(paper_id),
        "paper_id": paper_id,
        "source": _json_safe(source),
        "mode": mode,
        "created": created,
        "status": "blocked_access" if tier in {"blocked", "metadata"} else "awaiting_agent",
        "evidence_tier": tier,
        "record_path": str(record_path),
        "source_manifest_path": str(source_manifest_path),
        "abstract_path": str(abstract_path),
        "full_text_path": str(full_text_path) if full_text else "",
        "section_index_path": str(section_index_path),
        "figures_path": str(figures_path),
        "target_note_path": str(target_note),
        "allowed_library_concepts": concepts,
        "library_concept_evidence_path": str(concept_snapshot_path),
        "run_manifest": str(Path(run_manifest).resolve()) if run_manifest else "",
        "review_parent_artifact_id": review_parent,
        "review_parent_sha256": review_parent_sha,
        "review_generation": review_generation,
        "audit_subject_id": f"{safe_component(paper_id)}:g{review_generation}",
        "evidence_artifact_id": evidence_artifact_id,
        "job_artifact_id": job_artifact_id,
        "draft_path": str(job_root / "note-draft.json"),
        "audit_path": str(job_root / "independent-audit.json"),
        "evidence_seal_path": str(evidence_seal_path),
    }
    job_path = job_root / "job.json"
    atomic_write_json(job_path, job)
    atomic_write_text(job_root / "INSTRUCTIONS.md", build_note_instructions(job))
    atomic_write_text(job_root / "AUDIT-INSTRUCTIONS.md", build_note_audit_instructions(job))

    sealed_paths: list[Path] = [
        record_path,
        metadata_evidence_path,
        concept_snapshot_path,
        source_manifest_path,
        abstract_path,
        section_index_path,
        figures_path,
    ]
    sealed_paths.extend(Path(item["path"]) for item in section_index)
    sealed_paths.extend(
        Path(item["path"])
        for item in figures
        if item.get("path") and Path(str(item["path"])).is_file()
    )
    for optional_path in (pdf_path, mineru_snapshot, full_text_path if full_text else None):
        if optional_path and Path(optional_path).is_file():
            sealed_paths.append(Path(optional_path))
    unique_sealed = {str(path.resolve()): path.resolve() for path in sealed_paths}
    evidence_seal = {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "paper_id": paper_id,
        "review_generation": review_generation,
        "assets": [
            {
                "path": path_text,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
            for path_text, path in sorted(unique_sealed.items())
        ],
    }
    atomic_write_json(evidence_seal_path, evidence_seal)

    if manifest_path:
        try:
            evidence_seal_id = (
                f"note-evidence-seal-g{review_generation}-{safe_component(paper_id)}-"
                f"{sha256_file(evidence_seal_path)[:12]}"
            )
            register_artifact(
                manifest_path,
                evidence_seal_id,
                evidence_seal_path,
                producer="note-evidence-seal",
                parents=[review_parent, evidence_artifact_id],
                artifact_kind="note_evidence_seal",
                paper_id=paper_id,
            )
            register_artifact(
                manifest_path,
                job_artifact_id,
                job_path,
                producer="note-job-prepare",
                parents=[review_parent, evidence_artifact_id, evidence_seal_id],
                artifact_kind="note_job",
                paper_id=paper_id,
            )
            final_status = "blocked_access" if tier in {"blocked", "metadata"} else "evidence_ready"
            upsert_note_obligation(
                manifest_path,
                safe_record,
                status=final_status,
                job_dir=str(job_root),
                error=source_manifest["access_issue"] if final_status == "blocked_access" else "",
            )
        except WorkflowStateError:
            raise
    return {
        "status": job["status"],
        "job_path": str(job_path),
        "draft_path": job["draft_path"],
        "evidence_tier": tier,
        "target_note_path": str(target_note),
    }


def build_note_instructions(job: dict[str, Any]) -> str:
    return f"""# Must-read note job

Read `job.json`, `source-manifest.json`, and the files below `evidence/`.
Write `note-draft.json` incrementally. Preserve every completed section when a
later section needs repair.

Required JSON shape:

```json
{{
  "schema_version": {NOTE_JOB_SCHEMA_VERSION},
  "job_id": "{job['job_id']}",
  "author_id": "stable identifier for the note author Agent",
  "evidence_tier": "{job['evidence_tier']}",
  "claim_evidence": [
    {{
      "field": "overview.one_sentence_conclusion",
      "claim_type": "reported_result",
      "anchors": [{{"ref": "section:NNN", "quote": "exact source text"}}]
    }}
  ],
  "sections": {{
    "overview": {{
      "status": "complete",
      "one_sentence_conclusion": "",
      "why_read": "",
      "research_question": ""
    }},
    "study": {{
      "status": "complete",
      "study_system": "",
      "data_and_design": "",
      "methods": []
    }},
    "findings": {{
      "status": "complete",
      "items": [{{
        "claim": "",
        "claim_type": "reported_result",
        "evidence_anchors": [{{"ref": "abstract or section:NNN", "quote": "exact source text"}}]
      }}],
      "figure_one": {{
        "evidence_ref": "figure:N",
        "observations": [],
        "supports_findings": [],
        "interpretation": ""
      }}
    }},
    "judgment": {{
      "status": "complete",
      "strengths": [],
      "limitations": [],
      "evidence_boundary": "",
      "open_questions": []
    }},
    "connections": {{
      "status": "complete",
      "library_concepts": [],
      "reusable_notes": []
    }}
  }}
}}
```

Rules:

- Use natural, paper-specific Chinese. Keep gene names, species names, and method
  names in their correct scientific form.
- Every main finding needs one or more `evidence_anchors`. For `abstract` and
  `section:NNN`, `quote` must be an exact source substring. For a downloaded
  `figure:N`, `quote` is a concrete Chinese visual observation. A label or
  caption without a downloaded, hash-verified image is not figure evidence.
- `claim_evidence` must cover the conclusion, research question, study system,
  why-read judgment, data/design, every method, finding, strength, limitation,
  open question, reusable note, and the evidence boundary. Each entry contains
  only `field`, the permitted `claim_type`, and source `anchors`. Write natural
  Chinese paraphrases; word overlap is not proof of support. Do not add author
  self-audits or fabricate compatibility audit records. Semantic support is
  checked by the independent final reviewer.
- For run notes, `evidence/abstract.txt` is the frozen review abstract. Reacquired
  abstract differences are diagnostics in `evidence/metadata-source.json`, not
  replacement evidence. Read the retained full text when available.
- Do not infer full-text evidence from the PDF path. Respect evidence tier
  `{job['evidence_tier']}` and state uncertainty concretely.
- Scientific limitations discuss the paper, not crawler/network limitations.
  Put acquisition limits only in `evidence_boundary` when they affect certainty.
- `library_concepts` may contain only values from `allowed_library_concepts`.
- If a usable Figure 1 exists, fill the structured `figure_one` object with its
  exact evidence ref, concrete visual observations, and zero-based finding
  indexes it supports. Ground the interpretation in concrete observations;
  no author `claim_audit` is required. Do not copy its English caption.
  Otherwise use {{}}.
- Do not fabricate sample sizes, genes, species, statistics, or causal claims.
- Stop after writing the draft. A different Agent must write the independent
  audit file; the note author must not write or edit it.
"""


def build_note_audit_instructions(job: dict[str, Any]) -> str:
    return f"""# Independent must-read note audit

You are the second reviewer, not the note author. Use the frozen draft and
`audit-job.json` returned by `note-audit-prepare`; never audit mutable
`note-draft.json`. Inspect the complete evidence bundle and every cited image.
Write `independent-audit.json` with schema_version 2, subject_id
`{job['job_id']}`, the exact issued auditor_id and one-time audit_token,
frozen_artifact_sha256 and evidence_sha256 copied from the issued challenge,
audit_mode
`independent_evidence_review`, and a top-level verdict.

Fields must exactly match `audit-job.json`, including bibliographic metadata,
Library concepts, Figure observations, and Figure-to-finding relations. For
each entry provide only `field`, `verdict`, nonempty `evidence_refs` selected
from that field's allowed evidence, and a substantive `reason`. Do not compute
per-field hashes or recopy long quotes: the validator resolves the selected
frozen evidence refs and retains whole-draft and evidence hash binding, without
computing per-field hashes. State `supported` only if
the complete claim, not merely one overlapping term, is supported by the cited
evidence. Record every unsupported entity, number, causal statement, clinical
implication, safety statement or generalization in the field's `reason` and
set the field verdict to `unsupported` and the top-level verdict to `fail`.
"""


def _prose(field: str, value: Any, minimum: int = 16) -> str:
    text = normalize_text(value)
    if len(text) < minimum:
        raise NoteValidationError(f"{field} is too short")
    if any(marker.casefold() in text.casefold() for marker in PLACEHOLDERS):
        raise NoteValidationError(f"{field} contains placeholder text")
    if len(re.findall(r"[\u3400-\u9fff]", text)) < 6:
        raise NoteValidationError(f"{field} must be substantive Chinese prose")
    return text


def _prose_list(field: str, value: Any, minimum_items: int = 1) -> list[str]:
    items = normalize_list(value)
    if len(items) < minimum_items:
        raise NoteValidationError(f"{field} needs at least {minimum_items} item(s)")
    return [_prose(f"{field}[{index}]", item, 12) for index, item in enumerate(items)]


def _validate_anchors(
    field: str,
    value: Any,
    evidence_text: dict[str, str],
    valid_figures: set[str],
) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value:
        raise NoteValidationError(f"{field} has no evidence anchors")
    normalized: list[dict[str, str]] = []
    for anchor in value:
        if not isinstance(anchor, dict):
            raise NoteValidationError(f"{field} evidence anchor must be an object")
        ref = normalize_text(anchor.get("ref"))
        quote = normalize_text(anchor.get("quote"))
        if ref in evidence_text:
            if len(quote) < 18 or quote.casefold() not in normalize_text(evidence_text[ref]).casefold():
                raise NoteValidationError(
                    f"{field} evidence quote is not an exact substring of {ref}"
                )
        elif ref in valid_figures:
            quote = _prose(f"{field}.figure_observation", quote, 18)
        else:
            raise NoteValidationError(f"{field} has an unknown or unverified evidence ref")
        normalized.append({"ref": ref, "quote": quote})
    return normalized


def _validate_evidence_seal(job: dict[str, Any]) -> dict[str, Any]:
    seal_path = Path(str(job.get("evidence_seal_path") or ""))
    if not seal_path.is_file():
        raise NoteValidationError("prepare-time evidence seal is missing")
    seal = read_json_object(seal_path)
    if (
        seal.get("schema_version") != NOTE_JOB_SCHEMA_VERSION
        or seal.get("paper_id") != job.get("paper_id")
        or int(seal.get("review_generation", -1))
        != int(job.get("review_generation", 0))
    ):
        raise NoteValidationError("prepare-time evidence seal identity mismatch")
    assets = seal.get("assets")
    if not isinstance(assets, list) or not assets:
        raise NoteValidationError("prepare-time evidence seal has no assets")
    sealed_paths: set[str] = set()
    for item in assets:
        if not isinstance(item, dict):
            raise NoteValidationError("prepare-time evidence seal is malformed")
        path = Path(str(item.get("path") or "")).resolve()
        sealed_paths.add(str(path))
        try:
            valid = (
                path.is_file()
                and path.stat().st_size == int(item.get("size", -1))
                and sha256_file(path) == item.get("sha256")
            )
        except OSError:
            valid = False
        if not valid:
            raise NoteValidationError(f"sealed evidence asset changed: {path}")
    required = {
        str(Path(job[key]).resolve())
        for key in ("record_path", "source_manifest_path", "abstract_path", "section_index_path", "figures_path")
    }
    source_manifest = read_json_object(job["source_manifest_path"])
    metadata_path = str(source_manifest.get("metadata_evidence", {}).get("path") or "")
    if metadata_path:
        required.add(str(Path(metadata_path).resolve()))
    concept_path = str(
        source_manifest.get("library_concept_evidence", {}).get("path") or ""
    )
    if concept_path:
        required.add(str(Path(concept_path).resolve()))
    if not required.issubset(sealed_paths):
        raise NoteValidationError("prepare-time evidence seal is incomplete")
    return seal


def validate_note_draft(job: dict[str, Any], draft: dict[str, Any]) -> dict[str, Any]:
    if job.get("evidence_tier") in {"blocked", "metadata"}:
        raise NoteValidationError("metadata/blocked evidence cannot publish a must-read note")
    if draft.get("schema_version") != NOTE_JOB_SCHEMA_VERSION:
        raise NoteValidationError("unsupported note draft schema version")
    if draft.get("job_id") != job.get("job_id"):
        raise NoteValidationError("note draft job_id mismatch")
    author_id = normalize_text(draft.get("author_id"))
    if len(author_id) < 8:
        raise NoteValidationError("note draft requires a stable author_id")
    if draft.get("evidence_tier") != job.get("evidence_tier"):
        raise NoteValidationError("note draft evidence tier mismatch")
    sections = draft.get("sections")
    if not isinstance(sections, dict):
        raise NoteValidationError("note draft sections must be an object")
    required = ("overview", "study", "findings", "judgment", "connections")
    for name in required:
        if not isinstance(sections.get(name), dict) or sections[name].get("status") != "complete":
            raise NoteValidationError(f"section {name} is not complete")

    _validate_evidence_seal(job)
    source_manifest = read_json_object(job["source_manifest_path"])
    run_manifest = normalize_text(job.get("run_manifest"))
    if run_manifest:
        manifest_path = Path(run_manifest)
        run_state = read_json_object(manifest_path)
        publication = run_state.get("review_publication")
        if (
            not isinstance(publication, dict)
            or publication.get("status") != "committed"
            or run_state.get("stages", {}).get("review", {}).get("status") != "complete"
            or int(publication.get("generation", -1))
            != int(run_state.get("review_generation", 0))
            or int(job.get("review_generation", -1))
            != int(run_state.get("review_generation", 0))
            or job.get("review_parent_artifact_id") != publication.get("decisions_artifact_id")
        ):
            raise NoteValidationError("note job is not from the current committed review")
        if not verify_artifact(manifest_path, str(job.get("evidence_artifact_id") or "")):
            raise NoteValidationError("registered note evidence is missing or changed")
        if not verify_artifact(manifest_path, str(job.get("job_artifact_id") or "")):
            raise NoteValidationError("registered note job is missing or changed")
    record_meta = source_manifest.get("record", {})
    record_path = Path(str(record_meta.get("path") or ""))
    if (
        record_path.resolve() != Path(job["record_path"]).resolve()
        or not record_path.is_file()
        or sha256_file(record_path) != record_meta.get("sha256")
    ):
        raise NoteValidationError("record metadata is missing or changed")
    metadata_meta = source_manifest.get("metadata_evidence", {})
    metadata_path = Path(str(metadata_meta.get("path") or ""))
    if (
        not metadata_path.is_file()
        or sha256_file(metadata_path) != metadata_meta.get("sha256")
    ):
        raise NoteValidationError("metadata source evidence is missing or changed")
    metadata_evidence = read_json_object(metadata_path)
    if run_manifest:
        upstream_id = normalize_text(metadata_evidence.get("upstream_artifact_id"))
        run_state = read_json_object(run_manifest)
        upstream_record = run_state.get("artifacts", {}).get(upstream_id)
        if (
            metadata_evidence.get("source_kind") != "review_job_candidate_snapshot"
            or upstream_id != run_state.get("current_review_job")
            or not isinstance(upstream_record, dict)
            or upstream_record.get("sha256")
            != metadata_evidence.get("upstream_artifact_sha256")
            or not verify_artifact(run_manifest, upstream_id)
        ):
            raise NoteValidationError("metadata evidence is not bound to the current review job")
        upstream_job = read_json_object(upstream_record["path"])
        upstream_candidate = next(
            (
                item
                for item in upstream_job.get("candidates", [])
                if isinstance(item, dict) and item.get("paper_id") == job["paper_id"]
            ),
            None,
        )
        if (
            not isinstance(upstream_candidate, dict)
            or sha256_bytes(stable_json_bytes(upstream_candidate))
            != metadata_evidence.get("upstream_candidate_sha256")
        ):
            raise NoteValidationError("metadata evidence candidate changed")
    record_for_metadata = read_json_object(record_path)
    authors = record_for_metadata.get("authors") or []
    if isinstance(authors, str):
        authors = normalize_list(re.split(r"[,;]", authors))
    expected_metadata = {
        "title": normalize_text(record_for_metadata.get("title")),
        "authors": authors,
        "journal": normalize_text(record_for_metadata.get("journal")),
        "doi": normalize_text(record_for_metadata.get("doi")),
        "pmid": pubmed_id(record_for_metadata),
    }
    for key, expected in expected_metadata.items():
        actual = metadata_evidence.get(key)
        if key == "authors":
            # Publisher typography may use a Unicode hyphen within the same name.
            hyphens = str.maketrans({"\u2010": "-", "\u2011": "-"})
            actual = (actual.translate(hyphens) if isinstance(actual, str)
                      else [name.translate(hyphens) for name in normalize_list(actual)])
            expected = (expected.translate(hyphens) if isinstance(expected, str)
                        else [name.translate(hyphens) for name in normalize_list(expected)])
            if isinstance(actual, str) or isinstance(expected, str):
                # Compare the source's serialized sequence without guessing name boundaries.
                actual = actual if isinstance(actual, str) else ", ".join(normalize_list(actual))
                expected = expected if isinstance(expected, str) else ", ".join(normalize_list(expected))
                actual = re.sub(r"\s*[,;]\s*", ", ", normalize_text(actual))
                expected = re.sub(r"\s*[,;]\s*", ", ", normalize_text(expected))
            else:
                actual = normalize_list(actual)
                expected = normalize_list(expected)
        elif key == "pmid":
            actual = pubmed_id(metadata_evidence)
        else:
            actual = normalize_text(actual)
        if key == "title":
            # PubMed adds a terminal period absent from some publisher titles.
            actual = actual.removesuffix(".").rstrip()
            expected = expected.removesuffix(".").rstrip()
        if actual != expected:
            raise NoteValidationError(f"record metadata disagrees with source evidence: {key}")
    concept_meta = source_manifest.get("library_concept_evidence", {})
    concept_path = Path(str(concept_meta.get("path") or ""))
    if (
        concept_path.resolve()
        != Path(str(job.get("library_concept_evidence_path") or "")).resolve()
        or not concept_path.is_file()
        or sha256_file(concept_path) != concept_meta.get("sha256")
    ):
        raise NoteValidationError("Library concept evidence is missing or changed")
    section_index = json.loads(Path(job["section_index_path"]).read_text(encoding="utf-8-sig"))
    figures = json.loads(Path(job["figures_path"]).read_text(encoding="utf-8-sig"))
    section_meta = source_manifest.get("section_index", {})
    figures_meta = source_manifest.get("figures_manifest", {})
    section_index_path = Path(str(section_meta.get("path") or ""))
    figures_path = Path(str(figures_meta.get("path") or ""))
    if (
        section_index_path.resolve() != Path(job["section_index_path"]).resolve()
        or not section_index_path.is_file()
        or sha256_file(section_index_path) != section_meta.get("sha256")
        or section_index != source_manifest.get("sections")
    ):
        raise NoteValidationError("section index is not bound to the source manifest")
    if (
        figures_path.resolve() != Path(job["figures_path"]).resolve()
        or not figures_path.is_file()
        or sha256_file(figures_path) != figures_meta.get("sha256")
        or figures != source_manifest.get("figures")
    ):
        raise NoteValidationError("figure manifest is not bound to the source manifest")
    full_text_meta = source_manifest.get("full_text", {})
    if full_text_meta.get("path"):
        full_path = Path(str(full_text_meta["path"]))
        if not full_path.is_file() or sha256_file(full_path) != full_text_meta.get("sha256"):
            raise NoteValidationError("full-text evidence is missing or changed")
    mineru_meta = source_manifest.get("mineru", {})
    if source_manifest.get("text_engine") == "mineru":
        mineru_path = Path(str(mineru_meta.get("markdown_path") or ""))
        if not mineru_path.is_file() or sha256_file(mineru_path) != mineru_meta.get("sha256"):
            raise NoteValidationError("original MinerU Markdown is missing or changed")
        if (
            not full_text_meta.get("path")
            or mineru_path.read_bytes() != Path(full_text_meta["path"]).read_bytes()
        ):
            raise NoteValidationError("retained full text no longer matches MinerU Markdown")
    pdf_meta = source_manifest.get("pdf", {})
    if pdf_meta.get("valid_pdf"):
        pdf_path = Path(str(pdf_meta.get("path") or ""))
        if not pdf_path.is_file() or sha256_file(pdf_path) != pdf_meta.get("sha256"):
            raise NoteValidationError("PDF evidence is missing or changed")
    evidence_text: dict[str, str] = {}
    abstract_meta = source_manifest.get("abstract", {})
    abstract_path = Path(str(abstract_meta.get("path") or ""))
    if not abstract_path.is_file() or sha256_file(abstract_path) != abstract_meta.get("sha256"):
        raise NoteValidationError("abstract evidence is missing or changed")
    evidence_text["abstract"] = abstract_path.read_text(encoding="utf-8-sig", errors="replace")
    reconstructed_sections: list[str] = []
    for item in section_index:
        path = Path(str(item.get("path") or ""))
        if not path.is_file() or sha256_file(path) != item.get("sha256"):
            raise NoteValidationError(f"section evidence is missing or changed: {item.get('evidence_id')}")
        section_text = path.read_text(encoding="utf-8-sig", errors="replace")
        evidence_text[item["evidence_id"]] = section_text
        reconstructed_sections.append(section_text)
    if full_text_meta.get("path"):
        retained_full_text = Path(full_text_meta["path"]).read_text(
            encoding="utf-8-sig", errors="replace"
        )
        if "".join(reconstructed_sections) != retained_full_text:
            raise NoteValidationError("section evidence does not exactly reconstruct retained full text")
    valid_figures: set[str] = set()
    for item in figures:
        path = Path(str(item.get("path") or ""))
        # raw_paths fallback labels are inventory positions, not figure identity claims.
        diagnostic_only = (
            item.get("provenance") == "local figure asset"
            and item.get("is_figure_one") is False
            and item.get("provenance_complete") is False
            and item.get("usable_as_evidence") is False
            and not item.get("source_url")
            and not item.get("source_document_sha256")
        )
        if not diagnostic_only and bool(item.get("is_figure_one")) != _figure_one_identity(item, path if path.is_file() else None):
            raise NoteValidationError("Figure identity metadata is contradictory")
        source_document_hash = normalize_text(item.get("source_document_sha256"))
        if source_document_hash and source_document_hash != normalize_text(pdf_meta.get("sha256")):
            raise NoteValidationError("Figure provenance does not match the retained PDF")
        if (
            item.get("usable_as_evidence") is True
            and item.get("is_figure_one") is True
            and item.get("provenance_complete") is True
            and path.is_file()
            and item.get("sha256")
            and sha256_file(path) == item.get("sha256")
            and _image_metadata(path).get("valid") is True
        ):
            receipt_path = Path(str(item.get("acquisition_receipt_path") or ""))
            if item.get("source_url"):
                if (
                    not receipt_path.is_file()
                    or sha256_file(receipt_path) != item.get("acquisition_receipt_sha256")
                ):
                    raise NoteValidationError("Figure acquisition receipt is missing or changed")
                receipt = read_json_object(receipt_path)
                if (
                    str(_json_safe(receipt.get("source_url"))) != item.get("source_url")
                    or receipt.get("content_sha256") != item.get("sha256")
                ):
                    raise NoteValidationError("Figure acquisition receipt no longer matches the image")
            valid_figures.add(item["evidence_id"])
    allowed_concepts = {item.casefold(): item for item in job.get("allowed_library_concepts", [])}

    overview = sections["overview"]
    study = sections["study"]
    findings = sections["findings"]
    judgment = sections["judgment"]
    connections = sections["connections"]
    finding_items = findings.get("items")
    if not isinstance(finding_items, list) or not finding_items:
        raise NoteValidationError("findings.items must contain at least one finding")
    normalized_findings = []
    for index, item in enumerate(finding_items):
        if not isinstance(item, dict):
            raise NoteValidationError(f"finding {index} must be an object")
        claim_type = normalize_text(item.get("claim_type"))
        if claim_type not in CLAIM_TYPES:
            raise NoteValidationError(f"finding {index} has an invalid claim_type")
        normalized_anchors = _validate_anchors(
            f"finding[{index}]", item.get("evidence_anchors"), evidence_text, valid_figures
        )
        normalized_findings.append(
            {
                "claim": _prose(f"finding[{index}].claim", item.get("claim"), 22),
                "claim_type": claim_type,
                "evidence_anchors": normalized_anchors,
            }
        )
    if job["evidence_tier"] == "full_text" and not any(
        any(anchor["ref"].startswith(("section:", "figure:")) for anchor in item["evidence_anchors"])
        for item in normalized_findings
    ):
        raise NoteValidationError("full-text note findings must cite section or figure evidence")

    one_sentence_conclusion = _prose(
        "one_sentence_conclusion", overview.get("one_sentence_conclusion"), 20
    )
    why_read = _prose("why_read", overview.get("why_read"), 24)
    research_question = _prose("research_question", overview.get("research_question"), 18)
    study_system = _prose("study_system", study.get("study_system"), 14)
    data_and_design = _prose("data_and_design", study.get("data_and_design"), 24)
    methods = _prose_list("methods", study.get("methods"))
    strengths = _prose_list("strengths", judgment.get("strengths"))
    limitations = _prose_list("limitations", judgment.get("limitations"))
    evidence_boundary = _prose("evidence_boundary", judgment.get("evidence_boundary"), 20)
    open_questions = _prose_list("open_questions", judgment.get("open_questions"))
    reusable_notes = _prose_list("reusable_notes", connections.get("reusable_notes"))

    claim_values = {
        "overview.one_sentence_conclusion": one_sentence_conclusion,
        "overview.why_read": why_read,
        "overview.research_question": research_question,
        "study.study_system": study_system,
        "study.data_and_design": data_and_design,
        "judgment.evidence_boundary": evidence_boundary,
    }
    claim_values.update({f"study.methods.{index}": value for index, value in enumerate(methods)})
    claim_values.update(
        {f"findings.items.{index}": value["claim"] for index, value in enumerate(normalized_findings)}
    )
    claim_values.update(
        {f"judgment.strengths.{index}": value for index, value in enumerate(strengths)}
    )
    claim_values.update(
        {f"judgment.limitations.{index}": value for index, value in enumerate(limitations)}
    )
    claim_values.update(
        {f"judgment.open_questions.{index}": value for index, value in enumerate(open_questions)}
    )
    claim_values.update(
        {f"connections.reusable_notes.{index}": value for index, value in enumerate(reusable_notes)}
    )
    required_claim_fields = set(claim_values)
    raw_claim_evidence = draft.get("claim_evidence")
    if not isinstance(raw_claim_evidence, list):
        raise NoteValidationError("claim_evidence must be an array")
    normalized_claim_evidence: list[dict[str, Any]] = []
    seen_claim_fields: set[str] = set()
    legacy_figure_entry_seen = False
    for entry in raw_claim_evidence:
        if not isinstance(entry, dict):
            raise NoteValidationError("claim_evidence entries must be objects")
        field = normalize_text(entry.get("field"))
        claim_type = normalize_text(entry.get("claim_type"))
        # Older normalized drafts duplicated the structured Figure interpretation.
        # Drop that retired author audit when preparing a fresh review.
        if field == "findings.figure_one.interpretation" and valid_figures:
            if legacy_figure_entry_seen:
                raise NoteValidationError(f"invalid or duplicate claim_evidence field: {field}")
            legacy_figure_entry_seen = True
            continue
        if field not in required_claim_fields or field in seen_claim_fields:
            raise NoteValidationError(f"invalid or duplicate claim_evidence field: {field}")
        if claim_type not in _allowed_claim_types(field):
            raise NoteValidationError(f"invalid claim_type for {field}")
        anchors = _validate_anchors(
            f"claim_evidence[{field}]", entry.get("anchors"), evidence_text, valid_figures
        )
        seen_claim_fields.add(field)
        normalized_claim_evidence.append(
            {"field": field, "claim_type": claim_type, "anchors": anchors}
        )
    missing_claim_fields = sorted(required_claim_fields - seen_claim_fields)
    if missing_claim_fields:
        raise NoteValidationError(
            f"scientific fields lack claim evidence: {', '.join(missing_claim_fields)}"
        )
    evidence_by_field = {item["field"]: item for item in normalized_claim_evidence}
    for index, finding in enumerate(normalized_findings):
        if evidence_by_field[f"findings.items.{index}"]["claim_type"] != finding["claim_type"]:
            raise NoteValidationError(f"finding {index} claim_type disagrees with its claim evidence")

    selected = normalize_list(connections.get("library_concepts"))
    invalid = [item for item in selected if item.casefold() not in allowed_concepts]
    if invalid:
        raise NoteValidationError(f"unknown Library concepts: {', '.join(invalid)}")
    figure_one: dict[str, Any] = {}
    raw_figure_one = findings.get("figure_one")
    if valid_figures:
        if not isinstance(raw_figure_one, dict):
            raise NoteValidationError("Figure 1 exists but has no structured interpretation")
        figure_ref = normalize_text(raw_figure_one.get("evidence_ref"))
        if figure_ref not in valid_figures:
            raise NoteValidationError("Figure 1 interpretation has an invalid evidence ref")
        observations = _prose_list("figure_one.observations", raw_figure_one.get("observations"))
        supports = raw_figure_one.get("supports_findings")
        if not isinstance(supports, list) or not supports or any(
            not isinstance(index, int) or index < 0 or index >= len(normalized_findings)
            for index in supports
        ):
            raise NoteValidationError("Figure 1 supports_findings contains an invalid index")
        if any(
            figure_ref
            not in {anchor["ref"] for anchor in normalized_findings[index]["evidence_anchors"]}
            for index in supports
        ):
            raise NoteValidationError(
                "Figure 1 support requires the linked finding to cite the same figure"
            )
        citing = {
            index
            for index, finding in enumerate(normalized_findings)
            if figure_ref in {anchor["ref"] for anchor in finding["evidence_anchors"]}
        }
        if set(supports) != citing:
            raise NoteValidationError(
                "Figure 1 supports_findings must exactly match findings citing that figure"
            )
        figure_one = {
            "evidence_ref": figure_ref,
            "observations": observations,
            "supports_findings": list(dict.fromkeys(supports)),
            "interpretation": _prose(
                "figure_one.interpretation", raw_figure_one.get("interpretation"), 18
            ),
        }
    elif raw_figure_one not in ({}, None, ""):
        raise NoteValidationError("note draft claims Figure 1 without usable Figure 1 evidence")

    return {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "job_id": job["job_id"],
        "author_id": author_id,
        "evidence_tier": job["evidence_tier"],
        "claim_evidence": normalized_claim_evidence,
        "sections": {
            "overview": {
                "status": "complete",
                "one_sentence_conclusion": one_sentence_conclusion,
                "why_read": why_read,
                "research_question": research_question,
            },
            "study": {
                "status": "complete",
                "study_system": study_system,
                "data_and_design": data_and_design,
                "methods": methods,
            },
            "findings": {
                "status": "complete",
                "items": normalized_findings,
                "figure_one": figure_one,
            },
            "judgment": {
                "status": "complete",
                "strengths": strengths,
                "limitations": limitations,
                "evidence_boundary": evidence_boundary,
                "open_questions": open_questions,
            },
            "connections": {
                "status": "complete",
                "library_concepts": [allowed_concepts[item.casefold()] for item in selected],
                "reusable_notes": reusable_notes,
            },
        },
    }


def note_release_claims(job: dict[str, Any], draft: dict[str, Any]) -> dict[str, str]:
    sections = draft["sections"]
    record = read_json_object(job["record_path"])
    authors = record.get("authors") or []
    if isinstance(authors, str):
        authors = normalize_list(re.split(r"[,;]", authors))
    values: dict[str, str] = {
        "metadata.title": normalize_text(record.get("title")),
        "metadata.authors": " | ".join(normalize_list(authors)),
        "metadata.journal": normalize_text(record.get("journal")),
        "metadata.doi": normalize_text(record.get("doi")),
        "metadata.pmid": pubmed_id(record),
        "overview.one_sentence_conclusion": sections["overview"]["one_sentence_conclusion"],
        "overview.why_read": sections["overview"]["why_read"],
        "overview.research_question": sections["overview"]["research_question"],
        "study.study_system": sections["study"]["study_system"],
        "study.data_and_design": sections["study"]["data_and_design"],
        "judgment.evidence_boundary": sections["judgment"]["evidence_boundary"],
    }
    for index, value in enumerate(sections["study"]["methods"]):
        values[f"study.methods.{index}"] = value
    for index, value in enumerate(sections["findings"]["items"]):
        values[f"findings.items.{index}"] = value["claim"]
    for name in ("strengths", "limitations", "open_questions"):
        for index, value in enumerate(sections["judgment"][name]):
            values[f"judgment.{name}.{index}"] = value
    for index, value in enumerate(sections["connections"]["reusable_notes"]):
        values[f"connections.reusable_notes.{index}"] = value
    for index, value in enumerate(sections["connections"]["library_concepts"]):
        values[f"connections.library_concepts.{index}"] = value
    figure = sections["findings"].get("figure_one") or {}
    if figure:
        values["findings.figure_one.interpretation"] = figure["interpretation"]
        for index, value in enumerate(figure.get("observations", [])):
            values[f"findings.figure_one.observations.{index}"] = value
        for index in figure.get("supports_findings", []):
            values[f"findings.figure_one.supports_findings.{index}"] = (
                f"Figure 1 supports finding {index + 1}: "
                f"{sections['findings']['items'][index]['claim']}"
            )
    return {key: value for key, value in values.items() if normalize_text(value)}


def note_audit_evidence(
    job: dict[str, Any], draft: dict[str, Any]
) -> dict[str, dict[str, str]]:
    source_manifest = read_json_object(job["source_manifest_path"])
    metadata_source = read_json_object(source_manifest["metadata_evidence"]["path"])
    concept_source = read_json_object(job["library_concept_evidence_path"])
    concept_by_name = {
        normalize_text(item.get("name")): item
        for item in concept_source.get("concepts", [])
        if isinstance(item, dict)
    }
    claims = note_release_claims(job, draft)
    claim_entries = {
        item["field"]: item
        for item in draft.get("claim_evidence", [])
        if isinstance(item, dict)
    }
    all_text: dict[str, str] = {}
    by_field: dict[str, dict[str, str]] = {}
    for field, entry in claim_entries.items():
        quotes_by_ref: dict[str, list[str]] = {}
        for anchor in entry.get("anchors", []):
            ref = normalize_text(anchor.get("ref"))
            quote = normalize_text(anchor.get("quote"))
            if ref and quote:
                quotes = quotes_by_ref.setdefault(ref, [])
                if quote not in quotes:
                    quotes.append(quote)
        # A section can supply several independent premises for one claim.
        pool = {ref: "\n\n".join(quotes) for ref, quotes in quotes_by_ref.items()}
        all_text.update({f"{field}:{ref}": quote for ref, quote in pool.items()})
        by_field[field] = pool
    figure_by_ref = {
        item.get("evidence_id"): item for item in source_manifest.get("figures", [])
    }
    figure = draft["sections"]["findings"].get("figure_one") or {}
    figure_ref = normalize_text(figure.get("evidence_ref"))
    figure_item = figure_by_ref.get(figure_ref) or {}
    figure_hash_text = (
        f"image_path:{normalize_text(figure_item.get('path'))};"
        f"image_sha256:{normalize_text(figure_item.get('sha256'))};"
        f"format:{normalize_text(figure_item.get('image', {}).get('format'))};"
        f"size:{figure_item.get('image', {}).get('width', 0)}x"
        f"{figure_item.get('image', {}).get('height', 0)};"
        f"provenance:{normalize_text(figure_item.get('provenance'))};"
        f"source_url:{normalize_text(figure_item.get('source_url'))}"
    )
    metadata_values = {
        "metadata.title": normalize_text(metadata_source.get("title")),
        "metadata.authors": " | ".join(
            normalize_list(
                re.split(r"[,;]", metadata_source.get("authors"))
                if isinstance(metadata_source.get("authors"), str)
                else metadata_source.get("authors") or []
            )
        ),
        "metadata.journal": normalize_text(metadata_source.get("journal")),
        "metadata.doi": normalize_text(metadata_source.get("doi")),
        "metadata.pmid": pubmed_id(metadata_source),
    }
    result: dict[str, dict[str, str]] = {}

    def concept_terms(concept: dict[str, Any]) -> set[str]:
        text = " ".join(
            [normalize_text(concept.get("name")), *normalize_list(concept.get("aliases") or [])]
        ).casefold()
        generic = {
            "cellular", "molecular", "biological", "biology", "study", "analysis",
            "system", "process", "function", "mechanism", "regulation", "evolutionary",
        }
        terms = {
            term for term in re.findall(r"[a-z][a-z0-9-]{3,}", text)
            if term not in generic
        }
        for chunk in re.findall(r"[\u3400-\u9fff]{2,}", text):
            terms.update(chunk[index : index + 2] for index in range(len(chunk) - 1))
        return terms

    def concept_paper_pool(concept: dict[str, Any]) -> dict[str, str]:
        terms = concept_terms(concept)
        phrases = {
            normalize_text(value).casefold()
            for value in [concept.get("name"), *normalize_list(concept.get("aliases") or [])]
            if normalize_text(value)
        }
        candidates = {
            "paper:metadata:title": normalize_text(metadata_source.get("title")),
            **{f"paper:{ref}": quote for ref, quote in all_text.items()},
        }
        return {
            ref: quote
            for ref, quote in candidates.items()
            if quote and (
                any(phrase in quote.casefold() for phrase in phrases)
                or len({term for term in terms if term in quote.casefold()}) >= 2
                or any(len(term) >= 10 and term in quote.casefold() for term in terms)
            )
        }

    for field in claims:
        if field in metadata_values:
            result[field] = {f"record:{field.split('.', 1)[1]}": metadata_values[field]}
        elif field.startswith("findings.figure_one.observations."):
            result[field] = {figure_ref: figure_hash_text}
        elif field.startswith("findings.figure_one.supports_findings."):
            result[field] = {figure_ref: figure_hash_text, **all_text}
        elif field == "findings.figure_one.interpretation":
            result[field] = {figure_ref: figure_hash_text}
        elif field.startswith("connections.library_concepts."):
            index = int(field.rsplit(".", 1)[1])
            concept_name = draft["sections"]["connections"]["library_concepts"][index]
            concept = concept_by_name.get(concept_name, {})
            concept_ref = f"{normalize_text(concept.get('concept_id'))}:excerpt"
            pool = concept_paper_pool(concept)
            pool[concept_ref] = normalize_text(concept.get("evidence_excerpt"))
            result[field] = pool
        else:
            result[field] = dict(by_field.get(field, {}))
    return result


def validate_note_independent_audit(
    job: dict[str, Any],
    draft: dict[str, Any],
    audit: dict[str, Any],
    *,
    frozen_path: Path,
    challenge: dict[str, Any],
) -> dict[str, Any]:
    try:
        validate_audit_challenge(
            challenge=challenge,
            subject_id=str(job.get("audit_subject_id") or job["job_id"]),
            author_id=str(draft["author_id"]),
            auditor_id=str(audit.get("auditor_id") or ""),
            audit_token=str(audit.get("audit_token") or ""),
            frozen_artifact_path=frozen_path,
            evidence_sha256=sha256_file(job["evidence_seal_path"]),
        )
        validated = validate_independent_audit(
            subject_id=str(job.get("audit_subject_id") or job["job_id"]),
            author_id=str(draft["author_id"]),
            claims=note_release_claims(job, draft),
            frozen_artifact_sha256=sha256_file(frozen_path),
            evidence_sha256=sha256_file(job["evidence_seal_path"]),
            allowed_evidence=note_audit_evidence(job, draft),
            expected_auditor_id=str(challenge["auditor_id"]),
            expected_token_sha256=str(challenge["token_sha256"]),
            audit=audit,
        )
        fields = {item["field"]: item for item in validated["fields"]}
        allowed = note_audit_evidence(job, draft)
        for field, entry in fields.items():
            if not field.startswith("connections.library_concepts."):
                continue
            refs = entry["evidence_refs"]
            quotes = set(entry["evidence_quotes"])
            has_paper = any(
                not ref.startswith("concept:") and normalize_text(allowed[field].get(ref)) in quotes
                for ref in refs
            )
            has_concept = any(
                ref.startswith("concept:") and normalize_text(allowed[field].get(ref)) in quotes
                for ref in refs
            )
            if not has_paper or not has_concept:
                raise IndependentAuditError(
                    f"Library concept audit requires paper and concept evidence for {field}"
                )
        return validated
    except (IndependentAuditError, AuditChallengeError) as exc:
        raise NoteValidationError(str(exc)) from exc


def prepare_note_audit(job_dir: str | Path, auditor_id: str) -> dict[str, Any]:
    """Freeze a validated draft and issue a one-time token to a fresh auditor."""
    job_root = Path(job_dir).resolve()
    job = read_json_object(job_root / "job.json")
    draft = validate_note_draft(job, read_json_object(job["draft_path"]))
    frozen_hash = sha256_bytes(stable_json_bytes(draft))
    frozen_path = job_root / "frozen" / f"note-draft-{frozen_hash[:16]}.json"
    atomic_write_json(frozen_path, draft)
    audit_job = {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "subject_id": job.get("audit_subject_id") or job["job_id"],
        "review_generation": int(job.get("review_generation", 0)),
        "frozen_draft_path": str(frozen_path),
        "frozen_artifact_sha256": sha256_file(frozen_path),
        "evidence_sha256": sha256_file(job["evidence_seal_path"]),
        "claims": note_release_claims(job, draft),
        "allowed_evidence": note_audit_evidence(job, draft),
    }
    audit_hash = sha256_bytes(stable_json_bytes(audit_job))
    audit_job_path = job_root / "audit" / f"audit-job-{audit_hash[:16]}.json"
    atomic_write_json(audit_job_path, audit_job)
    challenge_path = job_root / "audit" / f"challenge-{audit_hash[:16]}.json"
    issued = issue_audit_challenge(
        subject_id=str(job.get("audit_subject_id") or job["job_id"]),
        author_id=str(draft["author_id"]),
        auditor_id=auditor_id,
        frozen_artifact_path=frozen_path,
        evidence_sha256=sha256_file(job["evidence_seal_path"]),
        challenge_path=challenge_path,
    )
    context = {
        "schema_version": NOTE_JOB_SCHEMA_VERSION,
        "paper_id": job["paper_id"],
        "frozen_draft_path": str(frozen_path),
        "frozen_draft_sha256": sha256_file(frozen_path),
        "audit_job_path": str(audit_job_path),
        "audit_job_sha256": sha256_file(audit_job_path),
        "challenge_path": str(challenge_path),
        "challenge_sha256": sha256_file(challenge_path),
        "auditor_id": issued["auditor_id"],
    }
    context_path = job_root / "audit-context.json"
    atomic_write_json(context_path, context)
    run_manifest = normalize_text(job.get("run_manifest"))
    if run_manifest:
        manifest_path = Path(run_manifest)
        current = read_json_object(manifest_path)
        if (
            int(current.get("review_generation", -1))
            != int(job.get("review_generation", -2))
            or current.get("review_publication", {}).get("status") != "committed"
        ):
            raise NoteValidationError("note audit job is from a stale review generation")
        generation = int(job["review_generation"])
        parent_ids = [str(job["job_artifact_id"]), str(job["evidence_artifact_id"])]
        frozen_id = f"note-frozen-draft-g{generation}-{safe_component(job['paper_id'])}-{frozen_hash[:16]}"
        register_artifact(
            manifest_path,
            frozen_id,
            frozen_path,
            producer="note-author-freeze",
            parents=parent_ids,
            artifact_kind="frozen_note_draft",
            paper_id=job["paper_id"],
        )
        audit_job_id = f"note-audit-job-g{generation}-{safe_component(job['paper_id'])}-{audit_hash[:16]}"
        register_artifact(
            manifest_path,
            audit_job_id,
            audit_job_path,
            producer="note-audit-controller",
            parents=[*parent_ids, frozen_id],
            artifact_kind="note_audit_job",
            paper_id=job["paper_id"],
        )
        challenge_id = f"note-audit-challenge-g{generation}-{safe_component(job['paper_id'])}-{sha256_file(challenge_path)[:16]}"
        register_artifact(
            manifest_path,
            challenge_id,
            challenge_path,
            producer="note-audit-controller",
            parents=[*parent_ids, frozen_id, audit_job_id],
            artifact_kind="audit_challenge",
            paper_id=job["paper_id"],
        )
        context_id = f"note-audit-context-g{generation}-{safe_component(job['paper_id'])}-{sha256_file(context_path)[:16]}"
        register_artifact(
            manifest_path,
            context_id,
            context_path,
            producer="note-audit-controller",
            parents=[frozen_id, audit_job_id, challenge_id],
            artifact_kind="note_audit_context",
            paper_id=job["paper_id"],
        )
        with locked_manifest(manifest_path) as manifest:
            obligation = manifest.get("note_obligations", {}).get(job["paper_id"])
            if not isinstance(obligation, dict):
                raise NoteValidationError("note obligation disappeared before audit")
            obligation.update(
                {
                    "status": "drafting",
                    "frozen_draft_artifact_id": frozen_id,
                    "audit_job_artifact_id": audit_job_id,
                    "audit_challenge_artifact_id": challenge_id,
                    "audit_context_artifact_id": context_id,
                    "updated_at": utc_now(),
                }
            )
    return {
        "status": "awaiting_independent_auditor",
        "paper_id": job["paper_id"],
        "auditor_id": issued["auditor_id"],
        "audit_token": issued["audit_token"],
        "frozen_draft_path": str(frozen_path),
        "audit_job_path": str(audit_job_path),
        "challenge_path": str(challenge_path),
        "audit_path": str(job["audit_path"]),
        "audit_instructions_path": str(job_root / "AUDIT-INSTRUCTIONS.md"),
    }


def _yaml_path(path_value: Any) -> str:
    raw = normalize_text(path_value)
    if not raw:
        return ""
    path = Path(raw)
    try:
        return path.resolve().relative_to(obsidian_vault_path().resolve()).as_posix()
    except (OSError, ValueError):
        return str(path).replace("\\", "/")


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items)


def render_note(
    job: dict[str, Any],
    draft: dict[str, Any],
    independent_audit: dict[str, Any] | None = None,
    published_figure_paths: dict[str, str] | None = None,
) -> str:
    record = read_json_object(job["record_path"])
    manifest = read_json_object(job["source_manifest_path"])
    sections = draft["sections"]
    target = Path(job["target_note_path"])
    published_figure_paths = published_figure_paths or {}
    claim_evidence = {
        item["field"]: item for item in draft.get("claim_evidence", []) if isinstance(item, dict)
    }

    def claim_refs(field: str) -> str:
        anchors = claim_evidence.get(field, {}).get("anchors", [])
        refs = ", ".join(f"`{anchor['ref']}`" for anchor in anchors)
        return f"  \n  <sub>证据：{refs}</sub>"

    figures = manifest.get("figures") or []
    figure_lines: list[str] = []
    figure_one = sections["findings"].get("figure_one") or {}
    figure = next(
        (
            item
            for item in figures
            if item.get("evidence_id") == figure_one.get("evidence_ref")
            and item.get("usable_as_evidence") is True
        ),
        None,
    )
    if figure:
        path_text = normalize_text(
            published_figure_paths.get(str(figure.get("evidence_id") or ""))
            or figure.get("path")
        )
        if path_text and Path(path_text).is_file():
            relative = Path(os.path.relpath(Path(path_text).resolve(), target.parent.resolve())).as_posix()
            figure_lines.append(f"![[{relative}]]")
        if figure.get("caption"):
            figure_lines.append(f"> 原图注：{figure['caption']}")
        figure_lines.extend(
            [
                "**可见信息**",
                _bullets(figure_one["observations"]),
                "",
                f"**解释**：{figure_one['interpretation']}"
                + f"  \n  <sub>证据：`{figure_one['evidence_ref']}`</sub>",
                "",
                "**支持的发现**："
                + "、".join(str(index + 1) for index in figure_one["supports_findings"]),
            ]
        )

    concepts = sections["connections"]["library_concepts"]
    tags = ["paper-note"]
    title = normalize_text(record.get("title")) or "Untitled paper"
    authors = record.get("authors") or []
    if isinstance(authors, str):
        authors = normalize_list(re.split(r"[,;]", authors))
    frontmatter = [
        "---",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"authors: {json.dumps(authors, ensure_ascii=False)}",
        f"year: {json.dumps(str(record.get('year') or job['created'][:4]), ensure_ascii=False)}",
        f"journal: {json.dumps(normalize_text(record.get('journal')), ensure_ascii=False)}",
        f"doi: {json.dumps(normalize_text(record.get('doi')), ensure_ascii=False)}",
        f"pmid: {json.dumps(pubmed_id(record), ensure_ascii=False)}",
        f"evidence_tier: {job['evidence_tier']}",
        f"text_engine: {json.dumps(manifest.get('text_engine', ''), ensure_ascii=False)}",
        f"local_pdf: {json.dumps(_yaml_path(manifest.get('pdf', {}).get('path')), ensure_ascii=False)}",
        f"source_manifest: {json.dumps(_yaml_path(job['source_manifest_path']), ensure_ascii=False)}",
        f"tags: {json.dumps(tags, ensure_ascii=False)}",
        f"date: {json.dumps(job['created'])}",
        "---",
    ]
    findings = []
    for index, item in enumerate(sections["findings"]["items"]):
        findings.append(f"- {item['claim']}{claim_refs(f'findings.items.{index}')}")
    source_links = []
    if record.get("url"):
        source_links.append(f"[原始页面]({record['url']})")
    if record.get("doi"):
        source_links.append(f"[DOI](https://doi.org/{record['doi']})")
    if pubmed_id(record):
        pmid = pubmed_id(record)
        source_links.append(f"[PubMed](https://pubmed.ncbi.nlm.nih.gov/{pmid}/)")

    body = [
        *frontmatter,
        "",
        f"# {title}",
        "",
        f"> {sections['overview']['one_sentence_conclusion']}{claim_refs('overview.one_sentence_conclusion')}",
        "",
        "## 为什么值得读",
        "",
        sections["overview"]["why_read"] + claim_refs("overview.why_read"),
        "",
        "## 研究问题",
        "",
        sections["overview"]["research_question"] + claim_refs("overview.research_question"),
        "",
        "## 研究对象与设计",
        "",
        f"**研究系统**：{sections['study']['study_system']}{claim_refs('study.study_system')}",
        "",
        sections["study"]["data_and_design"] + claim_refs("study.data_and_design"),
        "",
        "### 核心方法",
        "",
        _bullets(
            [
                value + claim_refs(f"study.methods.{index}")
                for index, value in enumerate(sections["study"]["methods"])
            ]
        ),
        "",
        "## 关键发现",
        "",
        *findings,
    ]
    if figure_lines:
        body.extend(["", "## Figure 1", "", *figure_lines])
    body.extend(
        [
            "",
            "## 我的判断",
            "",
            "### 优点",
            "",
            _bullets(
                [
                    value + claim_refs(f"judgment.strengths.{index}")
                    for index, value in enumerate(sections["judgment"]["strengths"])
                ]
            ),
            "",
            "### 科学局限",
            "",
            _bullets(
                [
                    value + claim_refs(f"judgment.limitations.{index}")
                    for index, value in enumerate(sections["judgment"]["limitations"])
                ]
            ),
            "",
            "### 证据边界",
            "",
            sections["judgment"]["evidence_boundary"] + claim_refs("judgment.evidence_boundary"),
            "",
            "### 后续问题",
            "",
            _bullets(
                [
                    value + claim_refs(f"judgment.open_questions.{index}")
                    for index, value in enumerate(sections["judgment"]["open_questions"])
                ]
            ),
            "",
            "## 与 Library 的连接",
            "",
            _bullets([f"[[{item}]]" for item in concepts]) if concepts else "Library 暂无可确认的对应概念。",
            "",
            "### 可复用笔记",
            "",
            _bullets(
                [
                    value + claim_refs(f"connections.reusable_notes.{index}")
                    for index, value in enumerate(sections["connections"]["reusable_notes"])
                ]
            ),
            "",
            "## 来源与证据说明",
            "",
            f"- 证据层级：`{job['evidence_tier']}`",
            f"- 文本引擎：`{manifest.get('text_engine', '')}`",
            f"- 正文字符数：{manifest.get('full_text_chars', 0)}",
            f"- PDF：{_yaml_path(manifest.get('pdf', {}).get('path')) or '未获得'}",
            f"- MinerU Markdown：{_yaml_path(manifest.get('mineru', {}).get('markdown_path')) or '未获得'}",
            f"- 链接：{' · '.join(source_links) if source_links else '-'}",
        ]
    )
    return "\n".join(body).rstrip() + "\n"


def _validated_note_release_inputs(
    job_root: Path, job: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    context_path = job_root / "audit-context.json"
    context = read_json_object(context_path)
    frozen_path = Path(str(context.get("frozen_draft_path") or ""))
    audit_job_path = Path(str(context.get("audit_job_path") or ""))
    challenge_path = Path(str(context.get("challenge_path") or ""))
    checks = (
        (frozen_path, context.get("frozen_draft_sha256"), "frozen note draft"),
        (audit_job_path, context.get("audit_job_sha256"), "note audit job"),
        (challenge_path, context.get("challenge_sha256"), "note audit challenge"),
    )
    for path, expected, label in checks:
        if not path.is_file() or sha256_file(path) != expected:
            raise NoteValidationError(f"{label} is missing or changed")
    frozen_draft = read_json_object(frozen_path)
    if any(
        isinstance(entry, dict) and entry.get("field") == "findings.figure_one.interpretation"
        for entry in frozen_draft.get("claim_evidence", [])
    ):
        raise NoteValidationError(
            "Legacy Figure 1 author audit requires migration: run note-audit-prepare "
            "on the existing job and obtain a new independent review before finalize. "
            "Keep the existing draft and evidence; the old frozen files are not modified."
        )
    draft = validate_note_draft(job, frozen_draft)
    challenge = load_audit_challenge(challenge_path)
    raw_audit = read_json_object(job["audit_path"])
    independent_audit = validate_note_independent_audit(
        job,
        draft,
        raw_audit,
        frozen_path=frozen_path,
        challenge=challenge,
    )
    audit_job = read_json_object(audit_job_path)
    if (
        audit_job.get("claims") != note_release_claims(job, draft)
        or audit_job.get("allowed_evidence") != note_audit_evidence(job, draft)
        or audit_job.get("frozen_artifact_sha256") != sha256_file(frozen_path)
        or audit_job.get("evidence_sha256") != sha256_file(job["evidence_seal_path"])
    ):
        raise NoteValidationError("note audit job is stale or incomplete")
    return context, draft, independent_audit, raw_audit


def _assert_current_note_transaction(
    manifest_path: Path, job: dict[str, Any], publication: dict[str, Any]
) -> dict[str, Any]:
    current = read_json_object(manifest_path)
    review = current.get("review_publication")
    generation = int(current.get("review_generation", 0))
    obligation = current.get("note_obligations", {}).get(job["paper_id"])
    if (
        not isinstance(review, dict)
        or review.get("status") != "committed"
        or current.get("stages", {}).get("review", {}).get("status") != "complete"
        or int(review.get("generation", -1)) != generation
        or int(job.get("review_generation", -1)) != generation
        or int(publication.get("review_generation", -1)) != generation
        or publication.get("decisions_artifact_id") != review.get("decisions_artifact_id")
        or job.get("review_parent_artifact_id") != review.get("decisions_artifact_id")
        or not isinstance(obligation, dict)
        or int(obligation.get("review_generation", -1)) != generation
        or obligation.get("parent_artifact_id") != review.get("decisions_artifact_id")
    ):
        raise NoteValidationError("note publication is from a stale review generation")
    return current


def _cleanup_committed_mineru(job_root: Path, evidence_seal_sha256: str) -> None:
    cleanup_mineru_after_publication(
        job_root,
        publication_committed=True,
        expected_evidence_seal_sha256=evidence_seal_sha256,
        allowed_roots=[pdf_picture_root_dir(), Path(tempfile.gettempdir())],
        apply=True,
        max_listed_paths=0,
    )


def finalize_note_job(job_dir: str | Path) -> dict[str, Any]:
    job_root = Path(job_dir).resolve()
    job_path = job_root / "job.json"
    job = read_json_object(job_path)
    run_manifest = normalize_text(job.get("run_manifest"))
    standalone_publication_path = job_root / "standalone-publication.json"
    if not run_manifest and standalone_publication_path.is_file():
        publication = read_json_object(standalone_publication_path)
        target = Path(str(publication.get("target_path") or ""))
        lineage_files = publication.get("lineage_files")
        if (
            publication.get("status") != "committed"
            or publication.get("job_sha256") != sha256_file(job_path)
            or publication.get("evidence_seal_sha256")
            != sha256_file(job["evidence_seal_path"])
            or not isinstance(lineage_files, list)
            or not target.is_file()
            or sha256_file(target) != publication.get("sha256")
        ):
            raise NoteValidationError("standalone publication or evidence lineage changed")
        for item in lineage_files:
            path = Path(str(item.get("path") or "")) if isinstance(item, dict) else Path()
            if not path.is_file() or sha256_file(path) != item.get("sha256"):
                raise NoteValidationError("standalone audit lineage changed")
        _validate_evidence_seal(job)
        for item in publication.get("figure_assets", []):
            path = Path(str(item.get("path") or ""))
            if not path.is_file() or sha256_file(path) != item.get("sha256"):
                raise NoteValidationError("standalone published Figure lineage changed")
        _cleanup_committed_mineru(job_root, publication["evidence_seal_sha256"])
        return {
            "status": "complete",
            "note_path": str(target),
            "artifact_id": publication.get("artifact_id", ""),
            "already_committed": True,
        }
    if run_manifest:
        manifest_path = Path(run_manifest)
        publication = read_json_object(manifest_path).get("note_publications", {}).get(
            job["paper_id"]
        )
        if isinstance(publication, dict) and publication.get("status") == "committed":
            _assert_current_note_transaction(manifest_path, job, publication)
            try:
                repaired = repair_committed_note_mirror(
                    manifest_path,
                    job["paper_id"],
                    expected_generation=int(job.get("review_generation", -1)),
                    expected_decisions_artifact_id=str(job["review_parent_artifact_id"]),
                    expected_note_artifact_id=str(publication.get("artifact_id") or ""),
                )
            except WorkflowStateError as exc:
                raise NoteValidationError(str(exc)) from exc
            _cleanup_committed_mineru(
                job_root, sha256_file(job["evidence_seal_path"])
            )
            return {
                "status": "complete",
                "note_path": publication["target_path"],
                "artifact_id": publication["artifact_id"],
                "already_committed": True,
                "mirror_repaired": repaired,
            }
        if isinstance(publication, dict) and publication.get("status") in {"prepared", "failed"}:
            _assert_current_note_transaction(manifest_path, job, publication)
            staged = Path(publication["staged_path"])
            target = Path(publication["target_path"])
            try:
                if (
                    not staged.is_file()
                    or sha256_file(staged) != publication.get("sha256")
                    or not verify_artifact(manifest_path, str(publication["artifact_id"]))
                ):
                    raise WorkflowStateError(
                        "prepared note publication or its validation lineage is missing or changed"
                    )
                complete_note_publication(manifest_path, job["paper_id"], target)
            except (OSError, WorkflowStateError) as exc:
                fail_note_publication(manifest_path, job["paper_id"], str(exc))
                raise
            _cleanup_committed_mineru(
                job_root, sha256_file(job["evidence_seal_path"])
            )
            return {
                "status": "complete",
                "note_path": str(target),
                "artifact_id": publication["artifact_id"],
                "resumed_publication": True,
            }
    context, draft, independent_audit, _raw_audit = _validated_note_release_inputs(
        job_root, job
    )
    frozen_path = Path(context["frozen_draft_path"])
    accepted_audit_path = (
        job_root
        / "accepted"
        / f"audit-{sha256_bytes(stable_json_bytes(independent_audit))[:16]}.json"
    )
    atomic_write_json(accepted_audit_path, independent_audit)
    challenge_name = Path(context["challenge_path"]).stem
    consumption_path = job_root / "accepted" / f"audit-consumption-{challenge_name}.json"
    consume_audit_challenge(
        Path(context["challenge_path"]), accepted_audit_path, consumption_path
    )
    validation_path = job_root / "accepted" / "validation.json"
    atomic_write_json(
        validation_path,
        {
            "schema_version": NOTE_JOB_SCHEMA_VERSION,
            "paper_id": job["paper_id"],
            "status": "passed",
            "evidence_tier": job["evidence_tier"],
            "draft_sha256": sha256_file(frozen_path),
            "source_manifest_sha256": sha256_file(job["source_manifest_path"]),
            "evidence_seal_sha256": sha256_file(job["evidence_seal_path"]),
            "independent_audit_sha256": sha256_file(accepted_audit_path),
            "auditor_id": independent_audit["auditor_id"],
        },
    )
    artifact_id = f"note-{safe_component(job['paper_id'])}"
    target = Path(job["target_note_path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    lineage_parent_ids: list[str] = []
    if run_manifest:
        manifest_path = Path(run_manifest)
        record = read_json_object(job["record_path"])
        obligation_state = read_json_object(manifest_path)["note_obligations"][job["paper_id"]]
        lineage_parent_ids = [
            str(obligation_state[key])
            for key in (
                "frozen_draft_artifact_id",
                "audit_job_artifact_id",
                "audit_challenge_artifact_id",
                "audit_context_artifact_id",
            )
        ]
        consumption_id = (
            f"note-audit-consumption-g{job['review_generation']}-"
            f"{safe_component(job['paper_id'])}-{sha256_file(consumption_path)[:16]}"
        )
        register_artifact(
            manifest_path,
            consumption_id,
            consumption_path,
            producer="note-audit-controller",
            parents=[str(obligation_state["audit_challenge_artifact_id"])],
            artifact_kind="audit_consumption",
            paper_id=job["paper_id"],
        )
        lineage_parent_ids.append(consumption_id)
    published_figure_paths: dict[str, str] = {}
    figure = draft["sections"]["findings"].get("figure_one") or {}
    figure_ref = normalize_text(figure.get("evidence_ref"))
    if figure_ref:
        source_manifest = read_json_object(job["source_manifest_path"])
        source_figure = next(
            (
                item
                for item in source_manifest.get("figures", [])
                if item.get("evidence_id") == figure_ref and item.get("usable_as_evidence") is True
            ),
            None,
        )
        if not isinstance(source_figure, dict):
            raise NoteValidationError("selected Figure 1 evidence disappeared")
        source_image = Path(str(source_figure["path"]))
        suffix = source_image.suffix.lower() or ".img"
        figure_target = (
            target.parent
            / "assets"
            / f"{safe_component(job['paper_id'])}-figure-1-{source_figure['sha256'][:16]}{suffix}"
        )
        atomic_write_bytes(figure_target, source_image.read_bytes())
        if sha256_file(figure_target) != source_figure["sha256"]:
            raise NoteValidationError("published Figure 1 bytes differ from evidence")
        published_figure_paths[figure_ref] = str(figure_target)
        if run_manifest:
            figure_mirror_id = (
                f"note-figure-mirror-g{job['review_generation']}-{safe_component(job['paper_id'])}-"
                f"{source_figure['sha256'][:16]}"
            )
            register_artifact(
                manifest_path,
                figure_mirror_id,
                figure_target,
                producer="note-figure-publish",
                parents=[str(job["evidence_artifact_id"])],
                allow_external=True,
                artifact_kind="published_figure_mirror",
                paper_id=job["paper_id"],
            )
            lineage_parent_ids.append(figure_mirror_id)
    rendered = render_note(
        job,
        draft,
        independent_audit,
        published_figure_paths=published_figure_paths,
    )
    rendered_hash = sha256_bytes(rendered.encode("utf-8"))
    staged_note = job_root / "published" / f"note-{rendered_hash[:16]}.md"
    atomic_write_text(staged_note, rendered)
    if run_manifest:
        artifact_id = commit_note_publication(
            manifest_path,
            record,
            accepted_audit_path,
            validation_path,
            staged_note,
            target,
            job_artifact_id=str(job["job_artifact_id"]),
            lineage_parent_ids=lineage_parent_ids,
            expected_hashes={
                "audit": sha256_file(accepted_audit_path),
                "validation": sha256_file(validation_path),
                "note": sha256_file(staged_note),
            },
        )
    try:
        if run_manifest:
            complete_note_publication(manifest_path, job["paper_id"], target)
        else:
            if target.exists() and sha256_file(target) != rendered_hash:
                timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                backup = target.with_name(f"{target.stem}.bak-{timestamp}{target.suffix}")
                shutil.copy2(target, backup)
            atomic_write_text(target, rendered)
    except (OSError, WorkflowStateError) as exc:
        if run_manifest:
            fail_note_publication(manifest_path, job["paper_id"], str(exc))
        raise
    if not run_manifest:
        atomic_write_json(
            standalone_publication_path,
            {
                "schema_version": NOTE_JOB_SCHEMA_VERSION,
                "status": "committed",
                "paper_id": job["paper_id"],
                "artifact_id": artifact_id,
                "target_path": str(target.resolve()),
                "sha256": sha256_file(target),
                "evidence_seal_sha256": sha256_file(job["evidence_seal_path"]),
                "audit_consumption_sha256": sha256_file(consumption_path),
                "job_sha256": sha256_file(job_path),
                "lineage_files": [
                    {"path": str(path.resolve()), "sha256": sha256_file(path)}
                    for path in (
                        Path(context["frozen_draft_path"]),
                        Path(context["audit_job_path"]),
                        Path(context["challenge_path"]),
                        job_root / "audit-context.json",
                        accepted_audit_path,
                        validation_path,
                        consumption_path,
                    )
                ],
                "figure_assets": [
                    {"path": str(Path(path).resolve()), "sha256": sha256_file(path)}
                    for path in published_figure_paths.values()
                ],
            },
        )
    _cleanup_committed_mineru(job_root, sha256_file(job["evidence_seal_path"]))
    return {"status": "complete", "note_path": str(target), "artifact_id": artifact_id}
