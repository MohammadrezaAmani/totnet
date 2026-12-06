#!/usr/bin/env bash
# Host-side backup; no Docker socket or host credentials inside the application.
set -Eeuo pipefail
umask 077
root=$(cd -- "${TOTNET_PROJECT_DIR:-$(dirname -- "${BASH_SOURCE[0]}")/..}" && pwd -P)
[[ -f "$root/compose.yaml" && -f "$root/manage.py" ]] || { echo "Invalid project directory" >&2; exit 1; }
cd "$root"
instance=$(printf '%s' "$root" | sha256sum | cut -c1-16)
backup_dir=${TOTNET_BACKUP_DIR:-"$HOME/.local/state/totnet-backups/$instance"}
mkdir -p -- "$backup_dir"
chmod 700 -- "$backup_dir"
backup_dir=$(cd -- "$backup_dir" && pwd -P)
case "$backup_dir/" in "$root/"*) echo 'Backup directory must be outside project' >&2; exit 1;; esac
exec 9>"$backup_dir/.lock"
flock -n 9 || { echo 'Backup already running; no new snapshot was created' >&2; exit 75; }
stamp=$(date -u +%Y%m%dT%H%M%SZ)
stage=$(mktemp -d "$backup_dir/.stage.XXXXXXXX")
running=()
cleanup() {
    status=$?
    trap - EXIT
    if ((${#running[@]})); then
        docker compose start "${running[@]}" >&2 || status=1
    fi
    rm -rf -- "$stage"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# Quiesce all application writers for a consistent DB/media/queue snapshot.
active_services=$(docker compose ps --status running --services)
mapfile -t active <<< "$active_services"
for service in beat bot web worker; do
    if printf '%s\n' "${active[@]}" | grep -Fxq "$service"; then running+=("$service"); fi
done
if ((${#running[@]})); then docker compose stop -t 120 "${running[@]}" >&2; fi
# The database container supplies compatible PostgreSQL client tools.
docker compose exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$stage/database.dump"
docker compose exec -T db sh -ec 'pg_dumpall -U "$POSTGRES_USER" --globals-only' > "$stage/postgres-globals.sql"
docker compose exec -T db pg_restore --list < "$stage/database.dump" > "$stage/database.toc"
# Redis broker/result store: consistent RDB snapshot, not a live AOF file copy.
docker compose exec -T redis sh -ec 'f=$(mktemp); trap '\''rm -f "$f"'\'' EXIT; redis-cli --rdb "$f" >&2; redis-check-rdb "$f" >&2; cat "$f"' > "$stage/redis.rdb"
# One-off containers mount the same named volumes, without starting Django.
docker compose run --rm --no-deps -T --user 0 web tar -C /data -czf - media static logs > "$stage/app-data.tar.gz"
docker compose run --rm --no-deps -T --user 0 beat tar -C /data -czf - celerybeat > "$stage/beat-data.tar.gz"
# Preserve the deployed code, git state, environment files and external configuration in the repository.
tar --exclude='./.venv' --exclude='./venv' --exclude='./.docker-build-cache' --exclude='*/__pycache__' -C "$root" -czf "$stage/project.tar.gz" .
docker compose config --no-interpolate > "$stage/compose-config.yaml"
docker compose images > "$stage/images.txt"
for f in "$stage"/*.tar.gz; do tar -tzf "$f" >/dev/null; done
(
    cd "$stage"
    sha256sum database.dump postgres-globals.sql database.toc redis.rdb app-data.tar.gz beat-data.tar.gz project.tar.gz compose-config.yaml images.txt > SHA256SUMS
    sha256sum -c SHA256SUMS >&2
)
# Restart before rotating. Do not discard the previous backup on any failure.
if ((${#running[@]})); then docker compose start "${running[@]}" >&2; running=(); fi
final="$backup_dir/backup-$stamp"
[[ ! -e "$final" ]]
mv -- "$stage" "$final"
# Rename is atomic on the same filesystem. Keep manually pinned directories intact.
retention=${TOTNET_BACKUP_RETENTION_DAYS:-7}
[[ "$retention" =~ ^[0-9]+$ && "$retention" -ge 1 ]] || { echo 'Invalid retention days' >&2; exit 1; }
if [[ -n "${TOTNET_BACKUP_REMOTE:-}" ]]; then
    command -v rclone >/dev/null
    rclone copy "$final" "${TOTNET_BACKUP_REMOTE%/}/$(basename "$final")"
fi
find "$backup_dir" -mindepth 1 -maxdepth 1 -type d -name 'backup-????????T??????Z' -mtime +"$retention" ! -path "$final" -exec rm -rf -- {} +
printf 'Backup verified: %s\n' "$final"
