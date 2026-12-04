"""Small JSON-file state store used by the mock providers (under VAR_DIR)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from app.core.config import get_settings

_lock = threading.RLock()


def var_file(name: str) -> Path:
    path = get_settings().var_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def load(name: str, default):
    path = var_file(name)
    with _lock:
        if not path.exists():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default


def save(name: str, data) -> None:
    path = var_file(name)
    with _lock:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)


def append_jsonl(name: str, record: dict) -> None:
    path = var_file(name)
    with _lock, path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")


def lock() -> threading.RLock:
    return _lock
