# EarnWave off-site backups

The GitHub Actions workflow `.github/workflows/daily-backup.yml` runs every day at 03:17 UTC and can also be started manually from Actions.

## Required repository Actions secrets

Add these under **GitHub → Settings → Secrets and variables → Actions → New repository secret**:

- `EARNWAVE_DATABASE_URL`: production Neon PostgreSQL connection URL for the active EarnWave database (use the pooled or direct external connection string with SSL enabled).
- `BACKUP_S3_BUCKET`: S3-compatible bucket name.
- `BACKUP_S3_ENDPOINT_URL`: provider endpoint URL (for Cloudflare R2, use `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`).
- `BACKUP_AWS_ACCESS_KEY_ID`: restricted access key for the backup bucket.
- `BACKUP_AWS_SECRET_ACCESS_KEY`: matching secret key.

For Cloudflare R2, `<ACCOUNT_ID>` is the 32-character hexadecimal account ID only. Do not append `_ID`, `_id`, the bucket name, or a trailing path to the endpoint. The bucket name belongs only in `BACKUP_S3_BUCKET`.

Optional repository variable:

- `BACKUP_AWS_REGION`: set to the provider's required region; defaults to `auto`.

Use a dedicated bucket and credentials restricted to that bucket. Do not commit credentials or put them in workflow YAML.

The script uploads a compressed logical export, reads it back to verify SHA-256, records success/failure in PostgreSQL, and applies a 30-day retention window. A successful workflow run and a matching `scheduled_backup_runs` row are required before treating backups as operational.

## Important

- No backup runs until all five required secrets are configured.
- GitHub scheduled workflows run on the default branch; manual dispatch is available after the workflow is merged.
- A backup is not a restore test. Perform a restore drill against a separate empty/test database before relying on the archive for disaster recovery.
- Keep the production database external connection available to GitHub-hosted runners. Never expose the connection URL in logs or commits.
