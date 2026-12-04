"""Which attachments of an e-mail are kept (package 10). A file is stored only when its
name, its size and its first bytes agree that it is a PDF or a photo. Everything else is
recorded by name and size and NOT stored: no archives, no Office files (macros), no HTML,
no executables. Stored files are only ever read as data (pypdf text extraction) or handed
back to a signed-in person as a download with nosniff."""
from __future__ import annotations

from pathlib import Path

from app.core import files

MAX_ATTACHMENTS = 10
ALLOWED_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic"}
_MAGIC = {
    ".pdf": (b"%PDF-",), ".jpg": (b"\xff\xd8\xff",), ".jpeg": (b"\xff\xd8\xff",), ".png": (b"\x89PNG\r\n\x1a\n",),
    ".webp": (b"RIFF",), ".heic": (),            # HEIC: "ftyp" at offset 4, checked below
}


def refusal(filename: str, data: bytes) -> str | None:
    """None when the file may be stored; otherwise the reason in Hebrew."""
    suffix = Path(filename or "").suffix.lower()
    if len(data) > files.MAX_UPLOAD_BYTES:
        return f"הקובץ גדול מדי ({len(data) // (1024 * 1024)} מ\"ב; המותר: {files.MAX_UPLOAD_BYTES // (1024 * 1024)} מ\"ב)."
    if not data:
        return "הקובץ ריק."
    if suffix not in ALLOWED_SUFFIXES:
        return f"סוג הקובץ ({suffix or 'בלי סיומת'}) אינו מתקבל בדוא\"ל: רק PDF ותמונות."
    if suffix == ".heic":
        ok = data[4:8] == b"ftyp"
    elif suffix == ".webp":
        ok = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    else:
        ok = any(data.startswith(magic) for magic in _MAGIC[suffix])
    if not ok:
        return "תוכן הקובץ אינו תואם את הסיומת שלו."
    return None
