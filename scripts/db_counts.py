"""Row count of every table of a database, as JSON. Used by backup.sh and restore_check.sh.

    python scripts/db_counts.py                       # the application's database (DATABASE_URL)
    python scripts/db_counts.py sqlite:////tmp/x.db   # any other database URL
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from sqlalchemy import create_engine, inspect, text


def normalise(url: str) -> str:
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def counts(url: str) -> dict[str, int]:
    engine = create_engine(normalise(url))
    try:
        with engine.connect() as conn:
            return {table: conn.execute(text(f'SELECT COUNT(*) FROM "{table}"')).scalar() or 0
                    for table in sorted(inspect(conn).get_table_names())}
    finally:
        engine.dispose()


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        url = argv[1]
    else:
        from app.core.config import get_settings

        url = get_settings().database_url
    print(json.dumps(counts(url), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
