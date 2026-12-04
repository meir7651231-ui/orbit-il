"""File storage. Local disk in development; an S3-compatible backend is added in
package 8 behind the same FileStorage interface.

Paths stored in the database are always relative keys such as
"buildings/3/documents/20270112-ab12cd34-nesach.pdf", never absolute paths.
"""
from __future__ import annotations

import re
import secrets
from pathlib import Path
from typing import Protocol

from app.core.config import get_settings
from app.core.timeutil import utcnow

_SAFE = re.compile(r"[^A-Za-z0-9֐-׿._-]+")
MAX_UPLOAD_BYTES = 15 * 1024 * 1024
ALLOWED_UPLOAD_SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic", ".doc", ".docx", ".xlsx", ".csv", ".txt"}


class FileStorage(Protocol):
    def save(self, key: str, data: bytes) -> str: ...
    def read(self, key: str) -> bytes: ...
    def exists(self, key: str) -> bool: ...
    def delete(self, key: str) -> None: ...
    def local_path(self, key: str) -> Path: ...


def safe_filename(name: str) -> str:
    name = Path(name or "file").name
    cleaned = _SAFE.sub("_", name).strip("._") or "file"
    return cleaned[-120:]


def make_key(*parts: str | int, filename: str) -> str:
    """Build a unique storage key: <parts>/<yyyymmdd>-<random>-<safe filename>."""
    stamp = utcnow().strftime("%Y%m%d")
    prefix = "/".join(safe_filename(str(p)) for p in parts)
    return f"{prefix}/{stamp}-{secrets.token_hex(4)}-{safe_filename(filename)}"


def building_key(building_id: int, category: str, filename: str) -> str:
    return make_key("buildings", building_id, category, filename=filename)


class LocalFileStorage:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or get_settings().files_path).resolve()

    def _resolve(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if path != self.root and self.root not in path.parents:
            raise ValueError("path escapes the storage root")
        return path

    def save(self, key: str, data: bytes) -> str:
        path = self._resolve(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return key

    def read(self, key: str) -> bytes:
        return self._resolve(key).read_bytes()

    def exists(self, key: str) -> bool:
        return self._resolve(key).is_file()

    def delete(self, key: str) -> None:
        self._resolve(key).unlink(missing_ok=True)

    def local_path(self, key: str) -> Path:
        return self._resolve(key)


_storage: FileStorage | None = None


def get_storage() -> FileStorage:
    global _storage
    if _storage is None:
        _storage = LocalFileStorage()
    return _storage


def set_storage(storage: FileStorage | None) -> None:
    global _storage
    _storage = storage
