"""Runtime cleanup helpers for daily paper and paper-reader workflows."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class CleanupSummary:
    root: str
    applied: bool
    keep_markdown: bool
    removed_files: int = 0
    removed_bytes: int = 0
    pruned_dirs: int = 0
    kept_markdown_files: int = 0
    kept_provenance_files: int = 0
    errors: list[str] = field(default_factory=list)
    removed_paths: list[str] = field(default_factory=list)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except Exception:
        return False


def _normalise_roots(roots: list[Path | str | None] | None) -> list[Path]:
    out: list[Path] = []
    for root in roots or []:
        if not root:
            continue
        try:
            out.append(Path(root).expanduser().resolve())
        except Exception:
            continue
    return out


def cleanup_mineru_non_markdown(
    target_root: Path | str | None,
    *,
    keep_markdown: bool = True,
    apply: bool = False,
    allowed_roots: list[Path | str | None] | None = None,
    max_listed_paths: int = 40,
) -> CleanupSummary:
    """Delete MinerU cache artifacts while optionally preserving Markdown.

    The caller must pass an explicit target directory. Deletion is refused unless
    the target is under one of the allowed roots. This prevents a bad config or a
    malformed record from turning cleanup into a broad filesystem operation.
    """
    root_text = str(target_root or "").strip()
    summary = CleanupSummary(root=root_text, applied=apply, keep_markdown=keep_markdown)
    if not root_text:
        return summary

    root = Path(root_text).expanduser()
    try:
        root_resolved = root.resolve()
    except Exception as exc:
        summary.errors.append(f"resolve failed: {exc}")
        return summary
    summary.root = str(root_resolved)

    if not root_resolved.exists():
        return summary
    if not root_resolved.is_dir():
        summary.errors.append("target is not a directory")
        return summary

    safe_roots = _normalise_roots(allowed_roots) or [root_resolved]
    if not any(_is_relative_to(root_resolved, safe_root) for safe_root in safe_roots):
        summary.errors.append("target is outside allowed cleanup roots")
        return summary

    files = sorted((p for p in root_resolved.rglob("*") if p.is_file()), key=lambda p: str(p).lower())
    for path in files:
        if keep_markdown and path.suffix.lower() == ".md":
            summary.kept_markdown_files += 1
            continue
        if path.name == "mineru-provenance.json":
            summary.kept_provenance_files += 1
            continue
        try:
            size = path.stat().st_size
        except Exception:
            size = 0
        summary.removed_files += 1
        summary.removed_bytes += size
        if len(summary.removed_paths) < max_listed_paths:
            summary.removed_paths.append(str(path))
        if apply:
            try:
                path.unlink()
            except Exception as exc:
                summary.errors.append(f"failed to delete {path}: {exc}")

    if apply:
        dirs = sorted((p for p in root_resolved.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True)
        for directory in dirs:
            try:
                directory.rmdir()
                summary.pruned_dirs += 1
            except OSError:
                pass
            except Exception as exc:
                summary.errors.append(f"failed to prune {directory}: {exc}")

    return summary


def cleanup_mineru_after_publication(
    job_dir: Path | str,
    *,
    publication_committed: bool,
    expected_evidence_seal_sha256: str,
    allowed_roots: list[Path | str | None],
    apply: bool = True,
    max_listed_paths: int = 0,
) -> CleanupSummary:
    """Clean regenerable MinerU files from hash-bound acquisition provenance."""
    job_root = Path(job_dir).expanduser().resolve()
    summary = CleanupSummary(root="", applied=apply, keep_markdown=True)
    if not publication_committed:
        summary.errors.append("cleanup requires a committed publication")
        return summary

    safe_roots = _normalise_roots(allowed_roots)
    if not safe_roots:
        summary.errors.append("cleanup requires at least one allowed root")
        return summary

    seal_path = job_root / "evidence-seal.json"
    expected_seal = str(expected_evidence_seal_sha256 or "").strip().lower()
    if not seal_path.is_file() or not expected_seal:
        summary.errors.append("cleanup requires a hash-bound evidence seal")
        return summary
    try:
        seal_bytes = seal_path.read_bytes()
        if hashlib.sha256(seal_bytes).hexdigest() != expected_seal:
            summary.errors.append("evidence seal changed before cleanup")
            return summary
        seal = json.loads(seal_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        summary.errors.append(f"cannot read evidence seal: {exc}")
        return summary
    if not isinstance(seal, dict) or not isinstance(seal.get("assets"), list):
        summary.errors.append("evidence seal is invalid")
        return summary

    source_path = (job_root / "source-manifest.json").resolve()
    source_asset = next(
        (
            item
            for item in seal["assets"]
            if isinstance(item, dict)
            and Path(str(item.get("path") or "")).resolve() == source_path
        ),
        None,
    )
    if not isinstance(source_asset, dict) or not source_path.is_file():
        summary.errors.append("sealed source manifest is missing")
        return summary
    try:
        source_bytes = source_path.read_bytes()
        if hashlib.sha256(source_bytes).hexdigest() != source_asset.get("sha256"):
            summary.errors.append("sealed source manifest changed")
            return summary
        source = json.loads(source_bytes.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        summary.errors.append(f"cannot read sealed source manifest: {exc}")
        return summary
    if not isinstance(source, dict):
        summary.errors.append("source manifest must be a JSON object")
        return summary

    mineru = source.get("mineru") if isinstance(source.get("mineru"), dict) else {}
    pdf = source.get("pdf") if isinstance(source.get("pdf"), dict) else {}
    output_text = str(mineru.get("output_dir") or "").strip()
    markdown_text = str(mineru.get("original_path") or "").strip()
    markdown_sha256 = str(mineru.get("sha256") or "").strip().lower()
    pdf_sha256 = str(pdf.get("sha256") or "").strip().lower()
    summary.root = output_text
    if not output_text or not markdown_text:
        summary.errors.append("sealed source manifest lacks MinerU cleanup provenance")
        return summary
    try:
        output_root = Path(output_text).expanduser().resolve()
        markdown_path = Path(markdown_text).expanduser().resolve()
    except Exception as exc:
        summary.errors.append(f"cannot resolve MinerU paths: {exc}")
        return summary
    summary.root = str(output_root)

    containing_roots = [root for root in safe_roots if _is_relative_to(output_root, root)]
    if not containing_roots:
        summary.errors.append("target is outside allowed cleanup roots")
        return summary
    if any(output_root == root for root in containing_roots):
        summary.errors.append("refusing to clean an entire allowed root")
        return summary
    if (
        not pdf_sha256
        or output_root.name.lower() != pdf_sha256
        or output_root.parent.name.casefold() != "mineru"
        or markdown_path.suffix.lower() != ".md"
        or not markdown_path.is_file()
        or not _is_relative_to(markdown_path, output_root)
        or hashlib.sha256(markdown_path.read_bytes()).hexdigest() != markdown_sha256
    ):
        summary.errors.append("MinerU cleanup provenance is incomplete or inconsistent")
        return summary

    return cleanup_mineru_non_markdown(
        output_root,
        keep_markdown=True,
        apply=apply,
        allowed_roots=safe_roots,
        max_listed_paths=max_listed_paths,
    )


def format_bytes(size: int) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.2f} {unit}"
        value /= 1024
    return f"{size} B"


def format_cleanup_summary(summary: CleanupSummary) -> str:
    action = "removed" if summary.applied else "would remove"
    kept = f", kept {summary.kept_markdown_files} Markdown file(s)" if summary.keep_markdown else ""
    pruned = f", pruned {summary.pruned_dirs} empty dir(s)" if summary.applied and summary.pruned_dirs else ""
    errors = f", errors={len(summary.errors)}" if summary.errors else ""
    return (
        f"MinerU cleanup {action} {summary.removed_files} non-kept file(s) "
        f"({format_bytes(summary.removed_bytes)}) under {summary.root}{kept}{pruned}{errors}"
    )
