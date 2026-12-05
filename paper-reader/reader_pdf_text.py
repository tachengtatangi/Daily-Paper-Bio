"""PDF text extraction helpers for paper-reader."""

from __future__ import annotations

import io
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit
import zlib
from pathlib import Path
from typing import Callable

SHARED_DIR = Path(__file__).resolve().parent.parent / "_shared"
if str(SHARED_DIR) not in sys.path:
    sys.path.insert(0, str(SHARED_DIR))

from pypdf import PdfReader

from process_runner import run_process
from reader_text import normalize_whitespace
from workflow_state import FileLock

FindTool = Callable[[str], str | None]
MINERU_PROVENANCE_FILENAME = "mineru-provenance.json"
# Accept our own trailing placeholder so repeated sanitization is idempotent.
_DIAGNOSTIC_URL_PATTERN = re.compile(
    r"(?i)\bhttps?://[^\s<>\"']+(?:<redacted>)?"
)
_DIAGNOSTIC_AUTH_PATTERN = re.compile(
    r"(?i)(\bauthorization\b[\"']?\s*[:=]\s*)[^\r\n,;]+"
)
_DIAGNOSTIC_SECRET_PATTERN = re.compile(
    r"(?i)(\b(?:x-amz-(?:credential|signature|security-token|expires)|"
    r"signature|credential|expires|token|(?:access|refresh|id)[_-]?token|"
    r"api[_-]?key)\b[\"']?\s*[:=]\s*)"
    r"(?:Bearer\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def sanitize_mineru_diagnostic(value: object) -> str:
    """Remove signed URL queries and standalone credential-like values."""
    text = str(value or "")

    def redact_url(match: re.Match) -> str:
        try:
            parsed = urlsplit(match.group(0))
            netloc = parsed.netloc.rsplit("@", 1)[-1]
            query = "<redacted>" if parsed.query else ""
            return urlunsplit((parsed.scheme, netloc, parsed.path, query, ""))
        except ValueError:
            return "<redacted-url>"

    text = _DIAGNOSTIC_URL_PATTERN.sub(redact_url, text)
    text = _DIAGNOSTIC_AUTH_PATTERN.sub(r"\1<redacted>", text)
    text = _DIAGNOSTIC_SECRET_PATTERN.sub(r"\1<redacted>", text)
    return normalize_whitespace(text)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_pdf_bytes(data: bytes) -> dict:
    """Parse a PDF and require at least one accessible page."""
    result = {
        "valid": False,
        "parser": "pypdf",
        "page_count": 0,
        "sha256": _sha256_bytes(data or b""),
        "size_bytes": len(data or b""),
        "error": "",
    }
    if not data:
        result["error"] = "empty_pdf"
        return result
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        page_count = len(reader.pages)
        if page_count < 1:
            result["error"] = "pdf_has_no_pages"
            return result
        # Accessing the first page forces pypdf to resolve the page tree instead
        # of accepting a file based only on its header.
        first_page = reader.pages[0]
        _ = first_page.mediabox
        result.update(valid=True, page_count=page_count)
        return result
    except Exception as exc:
        result["error"] = f"pdf_parse_failed:{type(exc).__name__}"
        return result


def validate_pdf_path(path: Path | str) -> dict:
    """Read and validate a PDF path using :func:`validate_pdf_bytes`."""
    pdf_path = Path(path)
    try:
        result = validate_pdf_bytes(pdf_path.read_bytes())
    except OSError as exc:
        result = {
            "valid": False,
            "parser": "pypdf",
            "page_count": 0,
            "sha256": "",
            "size_bytes": 0,
            "error": f"pdf_read_failed:{type(exc).__name__}",
        }
    result["path"] = str(pdf_path)
    return result


def extract_pdf_text_with_pdftotext(path: Path, find_tool_func: FindTool | None = None) -> str:
    finder = find_tool_func or shutil.which
    pdftotext = finder("pdftotext.exe") or finder("pdftotext")
    if not pdftotext:
        return ""
    out_txt = path.with_suffix(path.suffix + ".txt")
    try:
        result = subprocess.run(
            [pdftotext, "-layout", str(path), str(out_txt)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if result.returncode != 0 or not out_txt.exists():
            return ""
        text = out_txt.read_text(encoding="utf-8", errors="replace")
        return normalize_whitespace(text)[:45000]
    except Exception:
        return ""
    finally:
        try:
            out_txt.unlink(missing_ok=True)
        except Exception:
            pass


def paper_reader_pdf_text_engine() -> str:
    return normalize_whitespace(os.environ.get("PAPER_READER_PDF_TEXT_ENGINE", "mineru_first")).lower()


def mineru_enabled() -> bool:
    engine = paper_reader_pdf_text_engine()
    return engine not in {"legacy", "pdftotext", "pypdf", "pymupdf", "off", "disabled", "0", "false"}


def mineru_timeout_seconds() -> int:
    raw = normalize_whitespace(os.environ.get("PAPER_READER_MINERU_TIMEOUT", "900"))
    try:
        return max(30, min(1800, int(raw)))
    except Exception:
        return 900


def paper_reader_mineru_cleanup_enabled() -> bool:
    raw = normalize_whitespace(os.environ.get("PAPER_READER_KEEP_MINERU_ARTIFACTS", ""))
    return raw.lower() not in {"1", "true", "yes", "on"}


def strip_mineru_markdown_noise(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"!\[[^\]]*\]\([^\)]+\)", " ", text)
    text = re.sub(r"<img\b[^>]*>", " ", text, flags=re.I)
    text = re.sub(r"<!--.*?-->", " ", text, flags=re.S)
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    return normalize_whitespace(text)


def _load_mineru_markdown(out_root: Path, markdown_path: Path | None = None) -> dict:
    md_files = [markdown_path] if markdown_path else sorted(
        out_root.rglob("*.md"),
        key=lambda p: p.stat().st_size if p.exists() else 0,
        reverse=True,
    )
    for md_path in md_files:
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        parsed = strip_mineru_markdown_noise(raw)
        if len(parsed) >= 1500 or ("abstract" in parsed.lower() and len(parsed) >= 800):
            return {
                "text": parsed[:60000],
                "markdown_path": str(md_path),
                "output_dir": str(out_root),
                "summary_mode": "基于 MinerU PDF→Markdown 全文提取",
                "acquisition_path": "MinerU PDF→Markdown text + publisher/PDF figures",
            }
    return {}


def _path_is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _load_valid_mineru_cache(
    out_root: Path,
    *,
    pdf_sha256: str,
    method: str,
    backend: str,
) -> dict:
    sidecar_path = out_root / MINERU_PROVENANCE_FILENAME
    try:
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        if (
            sidecar.get("schema_version") != 1
            or sidecar.get("pdf_sha256") != pdf_sha256
            or sidecar.get("method") != method
            or sidecar.get("backend") != backend
            or not isinstance(sidecar.get("pdf_page_count"), int)
            or sidecar.get("pdf_page_count", 0) < 1
            or sidecar.get("pdf_parser") != "pypdf"
            or not isinstance(sidecar.get("mineru_version"), str)
            or not sidecar.get("mineru_version")
            or not isinstance(sidecar.get("mineru_command"), list)
            or not sidecar.get("mineru_command")
            or out_root.name != pdf_sha256
        ):
            return {}
        command = sidecar["mineru_command"]
        if (
            "--method" not in command
            or "--backend" not in command
            or command[command.index("--method") + 1] != method
            or command[command.index("--backend") + 1] != backend
        ):
            return {}
        relative_markdown = sidecar.get("markdown_path", "")
        markdown_path = (out_root / relative_markdown).resolve()
        if not relative_markdown or not _path_is_within(markdown_path, out_root):
            return {}
        if not markdown_path.is_file():
            return {}
        if _sha256_file(markdown_path) != sidecar.get("markdown_sha256"):
            return {}
        loaded = _load_mineru_markdown(out_root, markdown_path)
        if not loaded:
            return {}
        loaded.update(
            status="success",
            cache_hit=True,
            sidecar_path=str(sidecar_path),
            provenance=sidecar,
            source_document_sha256=pdf_sha256,
        )
        return loaded
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def validate_mineru_binding(
    *,
    pdf_path: Path | str,
    markdown_path: Path | str,
    sidecar_path: Path | str,
    output_dir: Path | str,
) -> dict:
    """Re-derive a MinerU record from its on-disk sidecar and PDF bytes."""
    pdf_validation = validate_pdf_path(pdf_path)
    if not pdf_validation.get("valid"):
        return {}
    try:
        root = Path(output_dir).resolve()
        markdown = Path(markdown_path).resolve()
        sidecar = Path(sidecar_path).resolve()
        if sidecar != root / MINERU_PROVENANCE_FILENAME:
            return {}
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
        method = normalize_whitespace(str(raw.get("method") or ""))
        backend = normalize_whitespace(str(raw.get("backend") or ""))
        if not method or not backend:
            return {}
        loaded = _load_valid_mineru_cache(
            root,
            pdf_sha256=str(pdf_validation["sha256"]),
            method=method,
            backend=backend,
        )
        if not loaded or Path(loaded["markdown_path"]).resolve() != markdown:
            return {}
        return loaded
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def _mineru_version(executable: str) -> str:
    try:
        completed = run_process([executable, "--version"], 30)
        return normalize_whitespace(completed.stdout or completed.stderr)[:500] or "unknown"
    except Exception:
        return "unknown"


def _write_mineru_sidecar(
    out_root: Path,
    markdown_path: Path,
    *,
    pdf_validation: dict,
    command: list[str],
    method: str,
    backend: str,
    version: str,
) -> tuple[Path, dict]:
    sidecar = {
        "schema_version": 1,
        "pdf_sha256": pdf_validation["sha256"],
        "pdf_page_count": pdf_validation["page_count"],
        "pdf_parser": pdf_validation["parser"],
        "mineru_version": version,
        "mineru_command": command,
        "method": method,
        "backend": backend,
        "markdown_path": str(markdown_path.resolve().relative_to(out_root.resolve())),
        "markdown_sha256": _sha256_file(markdown_path),
    }
    sidecar_path = out_root / MINERU_PROVENANCE_FILENAME
    temp_path = sidecar_path.with_suffix(".tmp")
    temp_path.write_text(
        json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(sidecar_path)
    return sidecar_path, sidecar


def extract_pdf_text_with_mineru(
    pdf_path: Path,
    identifier: str = "",
    *,
    find_tool_func: FindTool | None = None,
    pdf_save_dir: Path | None = None,
) -> dict:
    """Return MinerU output or a structured, durable failure diagnostic."""
    if not mineru_enabled():
        return {"status": "disabled", "error_code": "mineru_disabled", "diagnostic": "MinerU is disabled"}
    try:
        pdf_path = Path(pdf_path)
        if not pdf_path.exists() or pdf_path.suffix.lower() != ".pdf":
            return {"status": "failed", "error_code": "invalid_pdf_path", "diagnostic": "MinerU input PDF is missing or invalid"}
        pdf_validation = validate_pdf_path(pdf_path)
        if not pdf_validation["valid"]:
            return {
                "status": "failed",
                "error_code": "invalid_pdf",
                "diagnostic": f"MinerU input failed PDF parsing: {pdf_validation['error']}",
                "pdf_validation": pdf_validation,
            }
        pdf_sha256 = pdf_validation["sha256"]
        if pdf_save_dir:
            out_root = Path(pdf_save_dir) / "mineru" / pdf_sha256
        else:
            out_root = Path(tempfile.mkdtemp(prefix="paper_reader_mineru_")) / pdf_sha256
        out_root.parent.mkdir(parents=True, exist_ok=True)
        method = normalize_whitespace(os.environ.get("PAPER_READER_MINERU_METHOD", "auto")) or "auto"
        backend = normalize_whitespace(os.environ.get("PAPER_READER_MINERU_BACKEND", "pipeline")) or "pipeline"
        cache_lock = out_root.parent / f".{pdf_sha256}.lock"
        timeout = mineru_timeout_seconds()
        with FileLock(cache_lock, timeout=timeout + 60, stale_after=timeout + 300):
            cached = _load_valid_mineru_cache(
                out_root,
                pdf_sha256=pdf_sha256,
                method=method,
                backend=backend,
            )
            if cached:
                return cached
            # Never let an invalid/partial cache participate in a new sidecar.
            if out_root.exists():
                shutil.rmtree(out_root)
            out_root.mkdir(parents=True, exist_ok=True)
            finder = find_tool_func or shutil.which
            mineru = finder("mineru.exe") or finder("mineru") or shutil.which("mineru")
            if not mineru:
                return {
                    "status": "failed",
                    "error_code": "mineru_not_found",
                    "diagnostic": "MinerU executable was not found",
                    "output_dir": str(out_root),
                }
            cmd = [mineru, "-p", str(pdf_path), "-o", str(out_root), "--method", method, "--backend", backend]
            version = _mineru_version(mineru)
            # MinerU 3.x talks to its own loopback API; preserve external proxies.
            child_env = os.environ.copy()
            exclusions = [
                item.strip() for key in ("NO_PROXY", "no_proxy")
                for item in child_env.get(key, "").split(",") if item.strip()
            ]
            child_env["NO_PROXY"] = ",".join(dict.fromkeys([*exclusions, "localhost", "127.0.0.1", "::1"]))
            child_env["no_proxy"] = child_env["NO_PROXY"]
            result = run_process(cmd, timeout, env=child_env)
            if result.returncode != 0:
                if normalize_whitespace(os.environ.get("PAPER_READER_MINERU_DEBUG", "")):
                    print(
                        f"[paper-reader] MinerU failed for {pdf_path.name}: "
                        f"{sanitize_mineru_diagnostic(result.stderr)[-500:]}",
                        file=sys.stderr,
                    )
                return {
                    "status": "failed",
                    "error_code": "mineru_nonzero_exit",
                    "diagnostic": sanitize_mineru_diagnostic(result.stderr or result.stdout)[-1000:],
                    "output_dir": str(out_root),
                }
            loaded = _load_mineru_markdown(out_root)
            if loaded:
                markdown_path = Path(loaded["markdown_path"])
                sidecar_path, sidecar = _write_mineru_sidecar(
                    out_root,
                    markdown_path,
                    pdf_validation=pdf_validation,
                    command=cmd,
                    method=method,
                    backend=backend,
                    version=version,
                )
                loaded.update(
                    status="success",
                    cache_hit=False,
                    sidecar_path=str(sidecar_path),
                    provenance=sidecar,
                    source_document_sha256=pdf_sha256,
                )
                return loaded
            return {
                "status": "failed",
                "error_code": "mineru_no_markdown",
                "diagnostic": "MinerU completed without a usable Markdown file",
                "output_dir": str(out_root),
            }
    except subprocess.TimeoutExpired:
        if normalize_whitespace(os.environ.get("PAPER_READER_MINERU_DEBUG", "")):
            print(f"[paper-reader] MinerU timed out for {pdf_path}", file=sys.stderr)
        return {"status": "failed", "error_code": "mineru_timeout", "diagnostic": "MinerU timed out"}
    except Exception as exc:
        if normalize_whitespace(os.environ.get("PAPER_READER_MINERU_DEBUG", "")):
            print(
                f"[paper-reader] MinerU error for {pdf_path}: "
                f"{sanitize_mineru_diagnostic(exc)}",
                file=sys.stderr,
            )
        return {
            "status": "failed",
            "error_code": "mineru_exception",
            "diagnostic": sanitize_mineru_diagnostic(exc)[-1000:],
        }


def upgrade_record_with_mineru_text(
    record: dict,
    identifier: str = "",
    *,
    find_tool_func: FindTool | None = None,
    pdf_save_dir: Path | None = None,
) -> dict:
    pdf_value = normalize_whitespace(str(
        record.get("downloaded_pdf", "")
        or record.get("publisher_pdf", "")
        or record.get("local_pdf", "")
        or record.get("pdf_path", "")
        or ""
    ))
    if not pdf_value:
        return record
    pdf_path = Path(pdf_value)
    if not pdf_path.is_absolute() and pdf_save_dir:
        candidate = pdf_save_dir.parent / pdf_path
        if candidate.exists():
            pdf_path = candidate
    info = extract_pdf_text_with_mineru(
        pdf_path,
        identifier or record.get("doi", "") or record.get("title", ""),
        find_tool_func=find_tool_func,
        pdf_save_dir=pdf_save_dir,
    )
    if not info.get("text"):
        upgraded = dict(record)
        diagnostics = list(upgraded.get("acquisition_diagnostics") or [])
        diagnostics.append(
            {
                "component": "mineru",
                "status": info.get("status", "failed"),
                "error_code": info.get("error_code", "mineru_failed"),
                "message": sanitize_mineru_diagnostic(
                    info.get("diagnostic", "MinerU extraction failed")
                ),
            }
        )
        upgraded["acquisition_diagnostics"] = diagnostics
        return upgraded
    expected_pdf_sha256 = normalize_whitespace(str(record.get("pdf_sha256", "") or ""))
    actual_pdf_sha256 = normalize_whitespace(str(info.get("source_document_sha256", "") or ""))
    if expected_pdf_sha256 and actual_pdf_sha256 != expected_pdf_sha256:
        upgraded = dict(record)
        diagnostics = list(upgraded.get("acquisition_diagnostics") or [])
        diagnostics.append(
            {
                "component": "mineru",
                "status": "failed",
                "error_code": "source_pdf_hash_mismatch",
                "message": "MinerU input PDF does not match the previously acquired PDF hash",
            }
        )
        upgraded["acquisition_diagnostics"] = diagnostics
        return upgraded
    upgraded = dict(record)
    upgraded["full_text"] = info["text"]
    upgraded["summary_mode"] = info.get("summary_mode") or upgraded.get("summary_mode", "")
    upgraded["acquisition_path"] = info.get("acquisition_path") or upgraded.get("acquisition_path", "")
    upgraded["mineru_markdown"] = info.get("markdown_path", "")
    upgraded["mineru_output_dir"] = info.get("output_dir", "")
    upgraded["mineru_sidecar"] = info.get("sidecar_path", "")
    upgraded["mineru_provenance"] = info.get("provenance", {})
    upgraded["source_document_sha256"] = info.get("source_document_sha256", "")
    upgraded["pdf_sha256"] = info.get("source_document_sha256", "")
    upgraded["pdf_page_count"] = (info.get("provenance") or {}).get("pdf_page_count", 0)
    return upgraded


def extract_pdf_text_from_bytes(
    data: bytes,
    temp_pdf_path: Path | None = None,
    *,
    pdftotext_func: Callable[[Path], str] | None = None,
) -> str:
    if temp_pdf_path is not None and pdftotext_func is not None:
        parsed = pdftotext_func(temp_pdf_path)
        if parsed:
            return parsed
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page in reader.pages[:20]:
            try:
                pages.append(page.extract_text() or "")
            except Exception:
                continue
        parsed = normalize_whitespace("\n".join(pages))
        if parsed:
            return parsed[:45000]
    except Exception:
        pass

    chunks = []
    for match in re.finditer(rb"stream\r\n(.*?)endstream", data, re.DOTALL):
        chunk = match.group(1).strip(b"\r\n")
        candidates = [chunk]
        try:
            candidates.append(zlib.decompress(chunk))
        except Exception:
            pass
        for candidate in candidates:
            decoded = candidate.decode("latin-1", errors="ignore")
            paren_text = re.findall(r"\(([^()]{3,500})\)", decoded)
            if paren_text:
                chunks.extend(paren_text)
            else:
                chunks.extend(re.findall(r"[A-Za-z][A-Za-z0-9 ,.;:%()/_\-]{20,}", decoded))
    return normalize_whitespace(" ".join(chunks))[:25000]
