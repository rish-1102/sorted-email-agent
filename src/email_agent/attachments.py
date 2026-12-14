"""Text extraction from attachments: PDF (text layer, OCR fallback for scans), DOCX, text files, images (OCR).

OCR uses Tesseract (free, open source) through pytesseract.
"""
from __future__ import annotations

import io
import logging
import mimetypes
from pathlib import Path

from .config import Settings
from .models import Attachment

log = logging.getLogger(__name__)

TEXT_EXT = {".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".html", ".htm", ".ics", ".yaml", ".yml"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}


def _setup_tesseract(settings: Settings):
    import pytesseract

    if settings.tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
    return pytesseract


def ocr_image_bytes(data: bytes, settings: Settings) -> str:
    from PIL import Image

    pytesseract = _setup_tesseract(settings)
    img = Image.open(io.BytesIO(data))
    if getattr(img, "n_frames", 1) > 1:  # multi-page TIFF / GIF
        texts = []
        for i in range(img.n_frames):
            img.seek(i)
            texts.append(pytesseract.image_to_string(img.convert("RGB"), lang=settings.ocr_languages))
        return "\n".join(texts)
    return pytesseract.image_to_string(img.convert("RGB"), lang=settings.ocr_languages)


def _pdf_text(data: bytes, settings: Settings) -> tuple[str, str]:
    import pymupdf as fitz

    doc = fitz.open(stream=data, filetype="pdf")
    pages = [page.get_text() for page in doc]
    text = "\n".join(pages).strip()
    # A scanned PDF has (almost) no text layer -> OCR the rendered pages.
    if len(text) >= 50 * max(1, min(len(doc), 3)):
        return text, "pdf-text"
    if not settings.enable_ocr:
        return text, "pdf-text (scanned pages skipped: OCR off)"
    log.info("PDF has little embedded text; running OCR on up to %d pages", settings.max_pdf_pages_ocr)
    pytesseract = _setup_tesseract(settings)
    from PIL import Image

    ocr_pages = []
    for i, page in enumerate(doc):
        if i >= settings.max_pdf_pages_ocr:
            ocr_pages.append(f"[OCR stopped after {settings.max_pdf_pages_ocr} pages]")
            break
        pix = page.get_pixmap(dpi=200)
        img = Image.open(io.BytesIO(pix.tobytes("png")))
        ocr_pages.append(pytesseract.image_to_string(img, lang=settings.ocr_languages))
    return "\n".join(ocr_pages).strip(), "pdf-ocr"


def _docx_text(data: bytes) -> str:
    import docx

    d = docx.Document(io.BytesIO(data))
    parts = [p.text for p in d.paragraphs]
    for table in d.tables:
        for row in table.rows:
            parts.append(" | ".join(c.text for c in row.cells))
    return "\n".join(parts)


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def extract_attachment(filename: str, content_type: str, data: bytes, settings: Settings) -> Attachment:
    ext = Path(filename).suffix.lower()
    if not content_type or content_type == "application/octet-stream":
        content_type = mimetypes.guess_type(filename)[0] or content_type or "application/octet-stream"
    att = Attachment(filename=filename, content_type=content_type, size_bytes=len(data))
    try:
        if ext == ".pdf" or content_type == "application/pdf":
            att.text, att.extraction_method = _pdf_text(data, settings)
        elif ext == ".docx":
            att.text, att.extraction_method = _docx_text(data), "docx"
        elif ext in IMAGE_EXT or content_type.startswith("image/"):
            if settings.enable_ocr:
                att.text, att.extraction_method = ocr_image_bytes(data, settings), "image-ocr"
            else:
                att.extraction_method, att.error = "skipped", "image not read (OCR is turned off: ENABLE_OCR=false)"
        elif ext in TEXT_EXT or content_type.startswith("text/"):
            att.text, att.extraction_method = _decode_text(data), "text"
        else:
            att.extraction_method = "unsupported"
    except Exception as e:  # never let one bad file break the run
        log.warning("Could not read attachment %s: %s", filename, e)
        att.extraction_method, att.error = "error", str(e)

    att.text = (att.text or "").strip()
    if len(att.text) > settings.max_attachment_chars:
        att.text = att.text[: settings.max_attachment_chars] + "\n[TRUNCATED]"
    return att
