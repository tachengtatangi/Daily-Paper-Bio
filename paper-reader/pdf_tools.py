"""Local PDF text and Figure 1 extraction helpers."""

from __future__ import annotations

import io
from pathlib import Path
import re

from reader_pdf_text import validate_pdf_bytes

try:
    import fitz  # PyMuPDF
    _FITZ_OK = True
except ImportError:
    _FITZ_OK = False

try:
    import pypdf as _pypdf
    _PYPDF_OK = True
except ImportError:
    _PYPDF_OK = False


def _rect_values(rect) -> list[float]:
    return [round(float(value), 3) for value in (rect.x0, rect.y0, rect.x1, rect.y1)]


def extract_figure_candidate_from_pdf_bytes(
    pdf_bytes: bytes,
    out_path: Path | str,
    *,
    allow_unverified: bool = True,
) -> dict:
    """Extract caption-verified Figure 1 or an explicitly unverified candidate.

    A large image is never promoted to Figure 1 merely because it appears first.
    Every returned item carries the source PDF hash, page, bounding boxes, and
    extraction method needed by downstream provenance validation.
    """
    pdf_validation = validate_pdf_bytes(pdf_bytes)
    if not _FITZ_OK or not pdf_validation["valid"]:
        return {}
    out_path = Path(out_path)
    try:
        document = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception:
        return {}

    caption_pattern = re.compile(
        r"(?i)^fig(?:ure)?\.?\s*1(?:\s*[a-z])?[\.\s\)\,\:]"
    )
    non_main_figure_pattern = re.compile(
        r"(?i)(?:supplementary|supplemental|extended\s+data|"
        r"fig(?:ure)?\.?\s*1\s*(?:[-—:]?\s*figure\s+supplement|supplement|inset))"
    )
    legends_pattern = re.compile(
        r"(?i)^fig(?:ure)?\s*(legends?|captions?|titles?)\s*$"
    )
    provenance = {
        "source": "pdf_extraction",
        "source_document_sha256": pdf_validation["sha256"],
        "source_document_page_count": pdf_validation["page_count"],
        "source_document_parser": pdf_validation["parser"],
    }

    try:
        for page_index, page in enumerate(document):
            page_rect = page.rect
            blocks = page.get_text("dict").get("blocks", [])
            caption_rect = None
            caption_text = ""
            image_rects = []
            page_is_legends = False

            for block in blocks:
                if block.get("type") == 0:
                    text = " ".join(
                        span.get("text", "")
                        for line in block.get("lines", [])
                        for span in line.get("spans", [])
                    ).strip()
                    if legends_pattern.match(text):
                        page_is_legends = True
                    if (
                        caption_pattern.match(text)
                        and not non_main_figure_pattern.search(text)
                        and caption_rect is None
                    ):
                        caption_rect = fitz.Rect(block["bbox"])
                        caption_text = text
                elif block.get("type") == 1:
                    rect = fitz.Rect(block["bbox"])
                    if rect.width > 80 and rect.height > 80:
                        image_rects.append(rect)

            if caption_rect is None:
                continue
            figure_rects = [
                rect for rect in image_rects
                if rect.y1 <= caption_rect.y0 + 30 and rect.y0 < caption_rect.y0
            ]
            method = "pymupdf_caption_crop"
            if figure_rects:
                figure_rect = figure_rects[0]
                for rect in figure_rects[1:]:
                    figure_rect |= rect
                combined = figure_rect | caption_rect
                crop_rect = fitz.Rect(
                    max(0, combined.x0 - 8),
                    max(0, combined.y0 - 8),
                    min(page_rect.x1, combined.x1 + 8),
                    min(page_rect.y1, combined.y1 + 50),
                )
            else:
                figure_height = min(caption_rect.y0, 500)
                if page_is_legends or figure_height < 200:
                    continue
                figure_rect = fitz.Rect(
                    0,
                    max(0, caption_rect.y0 - figure_height),
                    page_rect.x1,
                    caption_rect.y0,
                )
                crop_rect = figure_rect | caption_rect
                method = "pymupdf_caption_vector_crop"

            out_path.parent.mkdir(parents=True, exist_ok=True)
            pixmap = page.get_pixmap(
                matrix=fitz.Matrix(3.0, 3.0),
                clip=crop_rect,
                alpha=False,
            )
            pixmap.save(str(out_path))
            return {
                **provenance,
                "path": str(out_path),
                "caption": caption_text,
                "label": "Figure 1",
                "figure_index": 1,
                "identity_status": "verified_figure_1",
                "usable_as_evidence": True,
                "page_number": page_index + 1,
                "caption_bbox": _rect_values(caption_rect),
                "figure_bbox": _rect_values(figure_rect),
                "crop_bbox": _rect_values(crop_rect),
                "extraction_method": method,
            }

        if not allow_unverified:
            return {}

        # A large embedded image without a Figure 1 caption remains a candidate.
        for page_index, page in enumerate(document):
            for image_info in page.get_images(full=True):
                try:
                    extracted = document.extract_image(image_info[0])
                    if (
                        extracted.get("width", 0) < 500
                        or extracted.get("height", 0) < 400
                        or len(extracted.get("image", b"")) < 50_000
                    ):
                        continue
                    rects = page.get_image_rects(image_info[0])
                    if not rects:
                        continue
                    figure_rect = rects[0]
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    pixmap = page.get_pixmap(
                        matrix=fitz.Matrix(3.0, 3.0),
                        clip=figure_rect,
                        alpha=False,
                    )
                    pixmap.save(str(out_path))
                    return {
                        **provenance,
                        "path": str(out_path),
                        "caption": "",
                        "label": "Unverified PDF image candidate",
                        "figure_index": None,
                        "identity_status": "candidate_unverified",
                        "usable_as_evidence": False,
                        "page_number": page_index + 1,
                        "caption_bbox": None,
                        "figure_bbox": _rect_values(figure_rect),
                        "crop_bbox": _rect_values(figure_rect),
                        "extraction_method": "pymupdf_embedded_image_candidate",
                    }
                except Exception:
                    continue
        return {}
    finally:
        document.close()


def extract_figure_candidate_from_pdf_path(
    pdf_path: Path | str,
    out_path: Path | str,
    *,
    allow_unverified: bool = True,
) -> dict:
    try:
        return extract_figure_candidate_from_pdf_bytes(
            Path(pdf_path).read_bytes(),
            out_path,
            allow_unverified=allow_unverified,
        )
    except OSError:
        return {}


def extract_fig1_from_pdf_bytes(pdf_bytes: bytes, out_path: Path | str) -> bool:
    """Compatibility API: save and accept only caption-verified Figure 1."""
    item = extract_figure_candidate_from_pdf_bytes(
        pdf_bytes,
        out_path,
        allow_unverified=False,
    )
    return bool(item.get("usable_as_evidence"))


def extract_fig1_from_pdf_path(pdf_path: Path | str, out_path: Path | str) -> bool:
    """Compatibility wrapper for caption-verified Figure 1 extraction."""
    item = extract_figure_candidate_from_pdf_path(
        pdf_path,
        out_path,
        allow_unverified=False,
    )
    return bool(item.get("usable_as_evidence"))


def _extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    if _FITZ_OK:
        try:
            doc = fitz.open(stream=pdf_bytes, filetype="pdf")
            text = "\n".join(page.get_text() for page in doc)
            doc.close()
            if text.strip():
                return text
        except Exception:
            pass
    if _PYPDF_OK:
        try:
            reader = _pypdf.PdfReader(io.BytesIO(pdf_bytes))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception:
            pass
    return ""
