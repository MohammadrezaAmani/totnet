# TotNet backup and restore

Run as the deployment user (Docker Compose access and cron installed):

```sh
bash tools/backup_totnet.sh
bash tools/install_backup_cron.sh
crontab -l
```

Runs at midnight/noon in the host time zone. `TOTNET_BACKUP_DIR` can point to a mounted backup disk outside the checkout; set it in cron too if using a custom directory. Default: `~/.local/state/totnet-backups/<checkout hash>/`. Backups contain secrets and customer credentials: mode 0700, never upload to a public channel. Prefer an encrypted disk and an independent offline copy. Move a backup directory to a different name to pin it. Each successful backup replaces the previous automatic backup only after validation. Failed runs preserve the previous backup. The web, bot, worker and beat services are paused during the snapshot and restarted; database and Redis must stay running. Out-of-band database writers must also be paused. The backup covers local data, not remote Connectix accounts, Telegram-hosted files represented by file IDs, or infrastructure outside this checkout and Compose volumes. Redis cache is intentionally omitted because it is disposable.

A contended backup lock exits with code 75 and creates no new snapshot. Wait for the running backup and confirm its `Backup verified:` result before deployment. Failed backup stages restart the originally running application services and preserve previous snapshots. The SMS replay/audit tables are part of the database dump; never omit or clear them when restoring payment state.

## Recovery drill (isolated server, never overwrite live data)

1. Verify `sha256sum -c SHA256SUMS` in the backup directory. Extract `project.tar.gz` into a fresh private checkout. Restore its `.env` and configure a separate Compose project name, ports and provider/network isolation. Do not start the bot or worker during a restore drill.
2. Start only `db redis cache`. Restore the database dump to the **empty** configured database: `docker compose exec -T db sh -ec 'pg_restore --exit-on-error --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < /absolute/backup/database.dump`. The globals SQL is for recovery of roles if needed; inspect it before applying (the Compose database role already exists).
3. Restore media/static/logs: `docker compose run --rm --no-deps -T --user 0 web tar -C /data -xzf - < /absolute/backup/app-data.tar.gz`. Restore beat data similarly with `beat` and `beat-data.tar.gz`.
4. Restore the Redis RDB only while Redis is stopped, to a fresh Redis volume; Redis is configured to use AOF, so remove the new empty AOF directory and initially start with appendonly disabled to load the RDB, then enable AOF and wait for the rewrite to finish before restarting with normal configuration. Do not replay pending tasks on an already active installation. If replay is unsafe, retain the RDB offline and reconcile durable database outboxes instead.
5. Run Django migrations/checks and verify users, orders, payments, rewards, subscriptions, media and outbox records. Only then start the app on the intended production instance; reconcile external provider accounts first. Archive verification is not a substitute for a restore drill.
