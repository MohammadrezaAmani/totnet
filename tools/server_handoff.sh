#!/usr/bin/env bash
# Run from this release to inspect/back up the CURRENT deployment before copying code.
set -Eeuo pipefail
umask 077
release=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
[[ $# -ge 1 && $# -le 2 ]] || { echo 'Usage: bash tools/server_handoff.sh /absolute/current-project [--check|--backup]' >&2; exit 2; }
current=$(cd -- "$1" && pwd -P)
mode=${2:---check}
[[ "$mode" == --check || "$mode" == --backup ]] || exit 2
[[ -f "$current/compose.yaml" && -f "$current/manage.py" && -f "$current/.env" ]] || { echo 'Current project or .env missing' >&2; exit 1; }
for tool in docker tar sha256sum flock; do command -v "$tool" >/dev/null; done
cd "$current"
docker compose version
docker compose config --quiet
docker compose exec -T db sh -ec 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
docker compose exec -T redis redis-cli ping
docker compose ps
df -h "$current" "${TOTNET_BACKUP_DIR:-$HOME}"
echo 'Check the free space above against database, media and project size.'
if [[ "$mode" == --backup ]]; then
    TOTNET_PROJECT_DIR="$current" bash "$release/tools/backup_totnet.sh"
else
    echo 'Read-only checks complete. Use --backup to take a verified snapshot; application writers pause briefly.'
fi
