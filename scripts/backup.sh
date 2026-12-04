#!/bin/sh
# Backup of the database AND of the files (invoices, receipts, reports, letters).
#
#   sh scripts/backup.sh                 # writes var/backups/backup-<UTC time>.tar.gz[.enc]
#
# What it takes:   - the database: SQLite -> a consistent copy (sqlite3 backup API);
#                    PostgreSQL -> pg_dump --format=custom
#                  - the files directory (FILES_DIR)
#                  - manifest.json: the row count of every table at the moment of the backup
# Encryption:      with BACKUP_PASSPHRASE set, the archive is encrypted (AES-256, PBKDF2) and only
#                  the .enc file is left. In production the passphrase is REQUIRED: a backup holds
#                  every resident's details (plan 2.6: encryption at rest).
# Settings (environment, or .env through the application): DATABASE_URL, FILES_DIR,
#   BACKUP_DIR (default var/backups), BACKUP_KEEP (how many backups to keep, default 14).
# Prints the path of the backup as its last line. Check it with scripts/restore_check.sh.
set -eu
cd "$(dirname "$0")/.."
PY="${PYTHON:-python3}"
[ -x .venv/bin/python ] && PY=.venv/bin/python

eval "$("$PY" - <<'PYEOF'
import shlex
from app.core.config import get_settings
s = get_settings()
print("DB_URL=" + shlex.quote(s.database_url))
print("FILES=" + shlex.quote(str(s.files_path)))
print("VAR=" + shlex.quote(str(s.var_path)))
print("ENVNAME=" + shlex.quote(s.APP_ENV))
PYEOF
)"
BACKUP_DIR="${BACKUP_DIR:-$VAR/backups}"
KEEP="${BACKUP_KEEP:-14}"
if [ "$ENVNAME" = "production" ] && [ -z "${BACKUP_PASSPHRASE:-}" ]; then
    echo "backup.sh: BACKUP_PASSPHRASE is required in production (the backup holds personal data)" >&2
    exit 2
fi

STAMP="$(date -u +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$BACKUP_DIR" "$WORK/backup"

case "$DB_URL" in
    sqlite*)
        "$PY" - "$DB_URL" "$WORK/backup/database.sqlite" <<'PYEOF'
import sqlite3, sys
source = sys.argv[1].split("sqlite:///", 1)[1]
with sqlite3.connect(source) as src, sqlite3.connect(sys.argv[2]) as dst:
    src.backup(dst)           # a consistent snapshot, also while the server is running
PYEOF
        echo sqlite > "$WORK/backup/database.kind" ;;
    postgresql*)
        PG_URL="$(printf '%s' "$DB_URL" | sed 's#^postgresql+psycopg://#postgresql://#')"
        pg_dump --format=custom --no-owner --no-privileges --file "$WORK/backup/database.pgdump" "$PG_URL"
        echo postgresql > "$WORK/backup/database.kind" ;;
    *)
        echo "backup.sh: unsupported database URL" >&2; exit 2 ;;
esac

"$PY" scripts/db_counts.py > "$WORK/backup/manifest.json"
if [ -d "$FILES" ]; then
    tar -C "$FILES" -cf "$WORK/backup/files.tar" .
else
    tar -cf "$WORK/backup/files.tar" -T /dev/null
fi
echo "$STAMP" > "$WORK/backup/created_at_utc"

OUT="$BACKUP_DIR/backup-$STAMP.tar.gz"
tar -C "$WORK" -czf "$OUT" backup
if [ -n "${BACKUP_PASSPHRASE:-}" ]; then
    openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -in "$OUT" -out "$OUT.enc" -pass env:BACKUP_PASSPHRASE
    rm -f "$OUT"
    OUT="$OUT.enc"
fi
chmod 600 "$OUT"

# keep the newest $KEEP backups
ls -1t "$BACKUP_DIR"/backup-*.tar.gz* 2>/dev/null | tail -n +"$((KEEP + 1))" | while read -r old; do rm -f "$old"; done

echo "backup written ($(du -h "$OUT" | cut -f1)), tables: $("$PY" -c "import json,sys; print(len(json.load(open(sys.argv[1]))))" "$WORK/backup/manifest.json")"
echo "$OUT"
