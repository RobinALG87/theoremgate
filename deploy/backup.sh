#!/usr/bin/env sh
# Consistent SQLite backup of the running theoremgate using the online backup API.
# Run from the repository root on the host, e.g. daily from cron:
#   0 2 * * * /opt/theoremgate/deploy/backup.sh /var/backups/theoremgate
# Keeps 14 daily copies. Copying theoremgate.db while the service writes is NOT a
# consistent backup; this script asks SQLite itself to make one.
set -eu
umask 077
DEST="${1:?destination directory}"
KEEP="${KEEP:-14}"
mkdir -p "$DEST"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
cleanup() {
    docker compose exec -T theoremgate rm -f "/data/backup-$STAMP.db" >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM
docker compose exec -T theoremgate python - "$STAMP" <<'PY'
import sqlite3, sys
stamp = sys.argv[1]
src = sqlite3.connect("/data/theoremgate.db", timeout=10)
dst = sqlite3.connect(f"/data/backup-{stamp}.db", timeout=10)
try:
    src.backup(dst)
    check = dst.execute("PRAGMA integrity_check").fetchone()
    if not check or check[0] != "ok":
        raise SystemExit("SQLite backup integrity check failed")
finally:
    dst.close()
    src.close()
print(f"/data/backup-{stamp}.db")
PY
docker compose cp "theoremgate:/data/backup-$STAMP.db" "$DEST/theoremgate-$STAMP.db"
chmod 600 "$DEST/theoremgate-$STAMP.db"
# Keep the configuration (hashes only) next to the data; token files are NOT included.
cp .state/config.json "$DEST/config-$STAMP.json"
chmod 600 "$DEST/config-$STAMP.json"
ls -1t "$DEST"/theoremgate-*.db | tail -n +"$((KEEP + 1))" | xargs -r rm -f
ls -1t "$DEST"/config-*.json | tail -n +"$((KEEP + 1))" | xargs -r rm -f
echo "backup written: $DEST/theoremgate-$STAMP.db"
