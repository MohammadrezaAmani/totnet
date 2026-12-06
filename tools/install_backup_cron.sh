#!/usr/bin/env bash
set -Eeuo pipefail
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
# Cron parses percent even inside shell quoting. Reject ambiguous paths.
case "$root" in *%*|*$'\n'*|*"'"*) echo 'Unsupported project path for cron' >&2; exit 1;; esac
command -v crontab >/dev/null
command -v docker >/dev/null
mkdir -p "$HOME/.local/state/totnet-backups"
key=$(printf '%s' "$root" | sha256sum | cut -c1-16)
marker="# totnet-backup-$key"
cron_line="0 */12 * * * /bin/bash '$root/tools/backup_totnet.sh' >> \"\$HOME/.local/state/totnet-backups/$key.log\" 2>&1 $marker"
{ crontab -l 2>/dev/null || true; } | { grep -Fv "$marker" || true; printf '%s\n' "$cron_line"; } | crontab -
printf '%s\n' "$cron_line"
