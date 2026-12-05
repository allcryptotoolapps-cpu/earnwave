# EarnWave backup and recovery

## Manual export
The Admin panel downloads a gzip-compressed logical JSON archive. The response includes a SHA-256 checksum and the Admin panel records export metadata. Keep a copy outside the Render service.

## Restore
Use `restore_backup.py` only against a fresh or intentionally replaceable PostgreSQL database. It requires both `--force` and typing `RESTORE`. It rebuilds application/module tables, truncates target public tables, imports the archive, and resets sequences. Never point it at production unless replacing all production data is explicitly intended.

## Scheduled off-site backups
`scheduled_backup.py` uploads a daily archive to S3-compatible object storage (Cloudflare R2 or another S3-compatible provider), records its SHA-256 checksum, and removes objects older than the configured retention window (default 30 days; minimum 7 days).

Create a Render Cron Job after setting these secrets on the Cron service:
- `DATABASE_URL`: the EarnWave PostgreSQL connection string
- `S3_ENDPOINT_URL`: object-storage S3 endpoint
- `S3_BUCKET`: private bucket name
- `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`: restricted bucket credentials
- Optional `AWS_REGION` (R2 uses `auto`), `BACKUP_PREFIX`, `BACKUP_RETENTION_DAYS`

Use command `python scheduled_backup.py` and schedule `30 2 * * *` (02:30 UTC / 08:30 Bangladesh time). Render Cron Jobs have no persistent disk, so object storage is required. Keep the bucket private and grant the credentials access only to the backup bucket/prefix.
