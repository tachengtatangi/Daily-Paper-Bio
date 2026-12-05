"""Controlled Library concept names and conservative alias resolution."""

from __future__ import annotations

import json
import hashlib
import re
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1
MIN_EVIDENCE_LENGTH = 24
MAX_EVIDENCE_LENGTH = 1200
DEFAULT_OPERATIONAL = {
    "paper-note",
    "paper-reader",
    "standard",
    "quick",
    "critical",
    "pubmed",
    "biorxiv",
    "auto-generated",
    "daily-papers",
}
BROAD_INDEX_TERMS = {
    "animals",
    "humans",
    "methods",
    "cells",
    "biology",
    "genetics",
    "genomics",
}


class ConceptRegistryError(RuntimeError):
    pass


def empty_registry() -> dict[str, Any]:
    """Return the explicit registry shape used when no concepts are available."""
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "empty",
        "concepts": [],
        "allowed_names": [],
        "aliases": {},
        "ambiguous_aliases": {},
        "operational_terms": sorted(DEFAULT_OPERATIONAL),
    }


def normalize_name(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_key(value: Any) -> str:
    return normalize_name(value).casefold().replace("_", "-")


def _frontmatter_aliases(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    if not text.startswith("---"):
        return []
    parts = text.split("---", 2)
    if len(parts) < 3:
        return []
    aliases: list[str] = []
    lines = parts[1].splitlines()
    for index, line in enumerate(lines):
        if not re.match(r"^aliases\s*:", line, re.IGNORECASE):
            continue
        raw = line.split(":", 1)[1].strip()
        if raw.startswith("[") and raw.endswith("]"):
            try:
                parsed = json.loads(raw.replace("'", '"'))
            except json.JSONDecodeError:
                parsed = [item.strip().strip("'\"") for item in raw[1:-1].split(",")]
            aliases.extend(parsed if isinstance(parsed, list) else [])
        elif raw:
            aliases.extend(re.split(r"[,，;；]", raw))
        else:
            for following in lines[index + 1 :]:
                match = re.match(r"^\s+-\s+(.+?)\s*$", following)
                if match:
                    aliases.append(match.group(1).strip("'\""))
                    continue
                if following.strip():
                    break
    return [normalize_name(item) for item in aliases if normalize_name(item)]


def _file_snapshot(path: Path) -> tuple[str, str]:
    try:
        data = path.read_bytes()
    except OSError:
        return "", ""
    return data.decode("utf-8-sig", errors="replace"), hashlib.sha256(data).hexdigest()


def _usable_excerpt(text: Any) -> str:
    """Extract a compact definition-like excerpt without frontmatter or headings."""
    raw = str(text or "")
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        raw = parts[2] if len(parts) == 3 else ""
    raw = re.sub(r"```.*?```", " ", raw, flags=re.DOTALL)
    lines = []
    excluded_section = False
    excluded_heading = re.compile(
        r"(?:references?|bibliography|sources?|links?|reading\s+(?:notes?|log)|"
        r"todo|tasks?|参考文献|来源|链接|阅读(?:记录|笔记)|待办)",
        re.IGNORECASE,
    )
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            excluded_section = bool(excluded_heading.search(stripped.lstrip("# ")))
            continue
        if excluded_section or not stripped or stripped.startswith(("![[", "```", ">")):
            continue
        if re.match(r"^[-*+]\s+", stripped):
            continue
        if re.match(r"(?i)^(?:todo|tbd|fixme|待办|未完成)\b", stripped):
            continue
        if re.fullmatch(r"(?:https?://\S+|\[[^]]+\]\([^)]+\)|\[\[.*?\]\])", stripped):
            continue
        lines.append(stripped)
    excerpt = normalize_name(" ".join(lines))[:MAX_EVIDENCE_LENGTH].strip()
    return excerpt if len(excerpt) >= MIN_EVIDENCE_LENGTH else ""


def _concept_id(name: str) -> str:
    digest = hashlib.sha256(normalize_key(name).encode("utf-8")).hexdigest()[:16]
    return f"concept:{digest}"


def _set_evidence(
    record: dict[str, Any], *, excerpt: str, source_path: Path, source_sha256: str
) -> None:
    record.update(
        {
            "concept_id": _concept_id(record["name"]),
            "evidence_excerpt": excerpt,
            "evidence_source_path": str(source_path.resolve()),
            "evidence_source_sha256": source_sha256,
            "evidence_excerpt_sha256": (
                hashlib.sha256(excerpt.encode("utf-8")).hexdigest() if excerpt else ""
            ),
            "evidence_usable": bool(excerpt and source_sha256),
        }
    )


def load_vocabulary(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else Path(__file__).resolve().parent / "concept-vocabulary.json"
    if not target.is_file():
        return {"schema_version": SCHEMA_VERSION, "concepts": [], "operational_terms": []}
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConceptRegistryError(f"invalid concept vocabulary {target}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ConceptRegistryError("unsupported concept vocabulary schema")
    if not isinstance(data.get("concepts", []), list):
        raise ConceptRegistryError("concepts must be an array")
    return data


def build_registry(
    concepts_root: str | Path,
    vocabulary_path: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(concepts_root)
    vocabulary_file = (
        Path(vocabulary_path)
        if vocabulary_path
        else Path(__file__).resolve().parent / "concept-vocabulary.json"
    )
    vocabulary = load_vocabulary(vocabulary_file)
    _, vocabulary_sha256 = _file_snapshot(vocabulary_file)
    operational = {
        normalize_key(item)
        for item in list(DEFAULT_OPERATIONAL) + list(vocabulary.get("operational_terms", []))
    }
    canonical: dict[str, dict[str, Any]] = {}

    if root.is_dir():
        for path in sorted(root.rglob("*.md")):
            lowered_name = path.name.casefold()
            if (
                re.search(r"(?:^|[._-])bak(?:[._-]|$)", lowered_name)
                or lowered_name.endswith((".backup.md", ".old.md"))
                or path.stem == path.parent.name
            ):
                continue
            name = normalize_name(path.stem)
            key = normalize_key(name)
            if not name or key in operational or key in BROAD_INDEX_TERMS:
                continue
            page_text, page_sha256 = _file_snapshot(path)
            record = {
                "name": name,
                "aliases": _frontmatter_aliases(path),
                "path": str(path.resolve()),
                "source": "library_page",
            }
            _set_evidence(
                record,
                excerpt=_usable_excerpt(page_text),
                source_path=path,
                source_sha256=page_sha256,
            )
            canonical[key] = record

    for raw in vocabulary.get("concepts", []):
        if not isinstance(raw, dict):
            continue
        name = normalize_name(raw.get("name"))
        key = normalize_key(name)
        if not name or key in operational or key in BROAD_INDEX_TERMS:
            continue
        aliases = [normalize_name(item) for item in raw.get("aliases", []) if normalize_name(item)]
        vocabulary_excerpt = _usable_excerpt(raw.get("definition") or raw.get("description"))
        if key in canonical:
            canonical[key]["aliases"] = list(
                dict.fromkeys(canonical[key]["aliases"] + aliases)
            )
            if not canonical[key].get("evidence_usable") and vocabulary_excerpt:
                _set_evidence(
                    canonical[key],
                    excerpt=vocabulary_excerpt,
                    source_path=vocabulary_file,
                    source_sha256=vocabulary_sha256,
                )
        else:
            record = {
                "name": name,
                "aliases": aliases,
                "path": "",
                "source": "vocabulary",
            }
            _set_evidence(
                record,
                excerpt=vocabulary_excerpt,
                source_path=vocabulary_file,
                source_sha256=vocabulary_sha256,
            )
            canonical[key] = record

    alias_targets: dict[str, set[str]] = {}
    for key, record in canonical.items():
        for alias in [record["name"], *record["aliases"]]:
            alias_key = normalize_key(alias)
            if alias_key and alias_key not in operational and alias_key not in BROAD_INDEX_TERMS:
                alias_targets.setdefault(alias_key, set()).add(key)
    aliases = {
        alias: canonical[next(iter(targets))]["name"]
        for alias, targets in alias_targets.items()
        if len(targets) == 1
    }
    ambiguous = {
        alias: sorted(canonical[key]["name"] for key in targets)
        for alias, targets in alias_targets.items()
        if len(targets) > 1
    }
    # An exact canonical name always wins over another concept's alias.
    for key, record in canonical.items():
        aliases[key] = record["name"]
        ambiguous.pop(key, None)
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "available" if canonical else "empty",
        "concepts": sorted((record for record in canonical.values()), key=lambda item: item["name"].casefold()),
        "allowed_names": sorted((record["name"] for record in canonical.values()), key=str.casefold),
        "aliases": aliases,
        "ambiguous_aliases": ambiguous,
        "operational_terms": sorted(operational),
    }


def resolve_concept(value: Any, registry: dict[str, Any]) -> str | None:
    key = normalize_key(value)
    if not key or key in set(registry.get("operational_terms", [])) or key in BROAD_INDEX_TERMS:
        return None
    return registry.get("aliases", {}).get(key)


def resolve_many(values: Any, registry: dict[str, Any]) -> dict[str, list[str]]:
    raw_values = values if isinstance(values, (list, tuple, set)) else [values]
    resolved: list[str] = []
    unresolved: list[str] = []
    ambiguous: list[str] = []
    for raw in raw_values:
        text = normalize_name(raw)
        if not text:
            continue
        key = normalize_key(text)
        if key in registry.get("ambiguous_aliases", {}):
            ambiguous.append(text)
            continue
        concept = resolve_concept(text, registry)
        if concept:
            if concept not in resolved:
                resolved.append(concept)
        elif key not in set(registry.get("operational_terms", [])) and key not in BROAD_INDEX_TERMS:
            unresolved.append(text)
    return {"resolved": resolved, "unresolved": unresolved, "ambiguous": ambiguous}
