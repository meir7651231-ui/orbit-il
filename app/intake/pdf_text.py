"""The text layer of a PDF (package 10). pypdf only READS the file: no script in it runs,
no link is followed, no embedded file is opened. A PDF with no text layer is a scan: this
module says so and the bill goes to a person. There is no OCR here, on purpose (the research
found no measured accuracy for Hebrew invoices; a wrong amount is worse than a question)."""
from __future__ import annotations

import io
import logging

log = logging.getLogger(__name__)
MAX_PAGES = 12
MAX_CHARS = 60_000
MIN_TEXT_CHARS = 40


class Unreadable(ValueError):
    """The file cannot be read as a PDF (damaged, encrypted). Message in Hebrew."""


def extract(data: bytes) -> str:
    """The text of the first MAX_PAGES pages. '' when there is no text layer (a scan)."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise Unreadable("קובץ ה-PDF מוצפן בסיסמה.")
        parts, total = [], 0
        for index, page in enumerate(reader.pages):
            if index >= MAX_PAGES or total >= MAX_CHARS:
                break
            text = page.extract_text() or ""
            parts.append(text)
            total += len(text)
    except Unreadable:
        raise
    except (PyPdfError, ValueError, KeyError, TypeError, IndexError, RecursionError, OSError) as exc:
        log.info("pdf could not be read: %s", type(exc).__name__)
        raise Unreadable("קובץ ה-PDF פגום ולא ניתן לקריאה.") from exc
    text = "\n".join(parts)[:MAX_CHARS].replace("\x00", "")
    return text if has_text(text) else ""


def has_text(text: str) -> bool:
    return sum(1 for ch in text if ch.isalnum()) >= MIN_TEXT_CHARS
