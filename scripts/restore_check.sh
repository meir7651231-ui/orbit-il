#!/bin/sh
# Proves that a backup can really be restored (plan obstacle 19: a monthly restore test).
#
#   sh scripts/restore_check.sh                    # checks the newest backup in BACKUP_DIR
#   sh scripts/restore_check.sh path/to/backup-....tar.gz.enc
#
# It restores the backup into a SCRATCH database (never the live one), counts the rows of every
# table in the restored copy and compares them with the counts written at backup time
# (manifest.json). It also checks that the files archive opens. Exit code 0 and the line
# "RESTORE CHECK PASSED" only when every table has exactly the same number of rows.
#
# SQLite: the scratch database is a temporary file. PostgreSQL: a temporary database
# "<name>_restore_check" is created on the same server and dropped afterwards (the database
# user needs CREATEDB), or set RESTORE_DATABASE_URL to an empty database to restore into.
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
[ -x .venv/bin/python ] && PY=.venv/bin/python

eval "$("$PY" - <<'PYEOF'
import shlex
from app.core.config import get_settings
s = get_settings()
print("DB_URL=" + shlex.quote(s.database_url))
print("VAR=" + shlex.quote(str(s.var_path)))
PYEOF
)"
BACKUP_DIR="${BACKUP_DIR:-$VAR/backups}"
FILE="${1:-$(ls -1t "$BACKUP_DIR"/backup-*.tar.gz* 2>/dev/null | head -n 1)}"
if [ -z "$FILE" ] || [ ! -f "$FILE" ]; then
    echo "restore_check.sh: no backup found (run scripts/backup.sh first)" >&2
    exit 2
fi
echo "checking $FILE"

WORK="$(mktemp -d)"
SCRATCH_DB=""
cleanup() {
    rm -rf "$WORK"
    if [ -n "$SCRATCH_DB" ]; then psql "$ADMIN_URL" -q -c "DROP DATABASE IF EXISTS \"$SCRATCH_DB\"" >/dev/null 2>&1 || true; fi
}
trap cleanup EXIT

case "$FILE" in
    *.enc)
        if [ -z "${BACKUP_PASSPHRASE:-}" ]; then echo "restore_check.sh: this backup is encrypted; set BACKUP_PASSPHRASE" >&2; exit 2; fi
        openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 -in "$FILE" -out "$WORK/backup.tar.gz" -pass env:BACKUP_PASSPHRASE ;;
    *)  cp "$FILE" "$WORK/backup.tar.gz" ;;
esac
tar -C "$WORK" -xzf "$WORK/backup.tar.gz"
B="$WORK/backup"
KIND="$(cat "$B/database.kind")"

if [ "$KIND" = "sqlite" ]; then
    RESTORED_URL="sqlite:///$B/database.sqlite"
    "$PY" -c "import sqlite3,sys; r=sqlite3.connect(sys.argv[1]).execute('PRAGMA integrity_check').fetchone()[0]; sys.exit(0 if r=='ok' else 'integrity_check: '+r)" "$B/database.sqlite"
else
    PG_URL="$(printf '%s' "$DB_URL" | sed 's#^postgresql+psycopg://#postgresql://#')"
    if [ -n "${RESTORE_DATABASE_URL:-}" ]; then
        RESTORED_URL="$RESTORE_DATABASE_URL"
    else
        NAME="$(printf '%s' "$PG_URL" | sed 's#.*/\([^/?]*\).*#\1#')"
        SCRATCH_DB="${NAME}_restore_check"
        ADMIN_URL="$(printf '%s' "$PG_URL" | sed "s#/$NAME\(?.*\)\{0,1\}\$#/postgres#")"
        psql "$ADMIN_URL" -q -c "DROP DATABASE IF EXISTS \"$SCRATCH_DB\"" -c "CREATE DATABASE \"$SCRATCH_DB\""
        RESTORED_URL="$(printf '%s' "$PG_URL" | sed "s#/$NAME\(?.*\)\{0,1\}\$#/$SCRATCH_DB#")"
    fi
    pg_restore --no-owner --no-privileges --exit-on-error --dbname "$RESTORED_URL" "$B/database.pgdump"
fi

"$PY" scripts/db_counts.py "$RESTORED_URL" > "$WORK/restored.json"
FILES_COUNT="$(tar -tf "$B/files.tar" | grep -vc '/$' || true)"

"$PY" - "$B/manifest.json" "$WORK/restored.json" "$FILES_COUNT" "$(cat "$B/created_at_utc")" <<'PYEOF'
import json, sys
expected, restored = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
problems = [f"  {t}: backup {expected.get(t)} rows, restored {restored.get(t)} rows"
            for t in sorted(set(expected) | set(restored)) if expected.get(t) != restored.get(t)]
total = sum(restored.values())
print(f"backup of {sys.argv[4]} UTC: {len(restored)} tables, {total} rows restored, {sys.argv[3]} files in the archive")
if problems or not restored:
    print("RESTORE CHECK FAILED: the restored database differs from the backup manifest")
    print("\n".join(problems))
    sys.exit(1)
print("RESTORE CHECK PASSED: every table has exactly the row count recorded at backup time")
PYEOF
