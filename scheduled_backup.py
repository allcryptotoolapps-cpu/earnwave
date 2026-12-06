#!/usr/bin/env python3
"""Create a daily off-site EarnWave PostgreSQL logical backup in S3-compatible storage.

Required environment: DATABASE_URL, S3_BUCKET, S3_ENDPOINT_URL,
AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY. Optional: AWS_REGION (default auto),
BACKUP_PREFIX (default earnwave/backups), BACKUP_RETENTION_DAYS (default 30).
Run from Render Cron Job: python scheduled_backup.py
"""
import asyncio
import gzip
import hashlib
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3
from botocore.config import Config

os.environ.setdefault("BOT_TOKEN", "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi")
import main as core


async def export_database():
    export = {
        "format": "earnwave-json-backup-v1",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tables": {},
    }
    async with core.db_pool.acquire() as conn:
        export["database"] = await conn.fetchval("SELECT current_database()")
        tables = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY tablename")
        for item in tables:
            name = item["tablename"]
            safe = name.replace('"', '""')
            primary_key = await conn.fetch(
                """SELECT kcu.column_name
                   FROM information_schema.table_constraints tc
                   JOIN information_schema.key_column_usage kcu
                     ON tc.constraint_name=kcu.constraint_name
                    AND tc.table_schema=kcu.table_schema
                    AND tc.table_name=kcu.table_name
                   WHERE tc.constraint_type='PRIMARY KEY'
                     AND tc.table_schema='public' AND tc.table_name=$1
                   ORDER BY kcu.ordinal_position""",
                name,
            )
            order_by = ", ".join(
                f't."{row["column_name"].replace(chr(34), chr(34) * 2)}"'
                for row in primary_key
            )
            aggregate = (
                f"jsonb_agg(to_jsonb(t) ORDER BY {order_by})"
                if order_by else "jsonb_agg(to_jsonb(t))"
            )
            rows = await conn.fetchval(
                f'''SELECT COALESCE({aggregate}, '[]'::jsonb)
                    FROM "public"."{safe}" AS t'''
            )
            export["tables"][name] = json.loads(rows, parse_float=Decimal) if isinstance(rows, str) else (rows or [])
    raw = json.dumps(export, default=str, separators=(",", ":")).encode("utf-8")
    compressed = gzip.compress(raw, compresslevel=6)
    return compressed, len(export["tables"])


async def run():
    required = ("S3_BUCKET", "S3_ENDPOINT_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")
    missing = [key for key in required if not os.getenv(key, "").strip()]
    if missing:
        raise RuntimeError("Missing off-site backup configuration: " + ", ".join(missing))
    await core.setup_database()
    try:
        async with core.db_pool.acquire() as conn:
            await conn.execute("""CREATE TABLE IF NOT EXISTS scheduled_backup_runs(
                run_id BIGSERIAL PRIMARY KEY,status TEXT NOT NULL,object_key TEXT NOT NULL DEFAULT '',
                sha256 CHAR(64) NOT NULL DEFAULT '',compressed_bytes BIGINT NOT NULL DEFAULT 0,
                table_count INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        compressed, table_count = await export_database()
        digest = hashlib.sha256(compressed).hexdigest()
        now = datetime.now(timezone.utc)
        prefix = os.getenv("BACKUP_PREFIX", "earnwave/backups").strip().strip("/")
        key = f"{prefix}/{now:%Y/%m/%d}/earnwave-{now:%Y%m%dT%H%M%SZ}.json.gz"
        client = boto3.client(
            "s3", endpoint_url=os.environ["S3_ENDPOINT_URL"],
            aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
            region_name=os.getenv("AWS_REGION", "auto"),
            config=Config(signature_version="s3v4"),
        )
        client.put_object(
            Bucket=os.environ["S3_BUCKET"], Key=key, Body=compressed,
            ContentType="application/gzip",
            Metadata={"sha256": digest, "table-count": str(table_count)},
        )
        # Read the uploaded object back and verify its checksum before recording success.
        uploaded = client.get_object(Bucket=os.environ["S3_BUCKET"], Key=key)
        stored_digest = hashlib.sha256(uploaded["Body"].read()).hexdigest()
        if stored_digest != digest:
            raise RuntimeError("Off-site backup checksum verification failed after upload.")
        retention_days = max(7, min(365, int(os.getenv("BACKUP_RETENTION_DAYS", "30"))))
        cutoff = now.timestamp() - retention_days * 86400
        paginator = client.get_paginator("list_objects_v2")
        expired = []
        for page in paginator.paginate(Bucket=os.environ["S3_BUCKET"], Prefix=prefix + "/"):
            for item in page.get("Contents", []):
                if item["Key"] != key and item["LastModified"].timestamp() < cutoff:
                    expired.append({"Key": item["Key"]})
                if len(expired) >= 900:
                    client.delete_objects(Bucket=os.environ["S3_BUCKET"], Delete={"Objects": expired})
                    expired = []
        if expired:
            client.delete_objects(Bucket=os.environ["S3_BUCKET"], Delete={"Objects": expired})
        async with core.db_pool.acquire() as conn:
            await conn.execute(
                "INSERT INTO scheduled_backup_runs(status,object_key,sha256,compressed_bytes,table_count) VALUES('success',$1,$2,$3,$4)",
                key, digest, len(compressed), table_count,
            )
        print(json.dumps({"status": "success", "key": key, "sha256": digest, "bytes": len(compressed), "tables": table_count}))
    except Exception as exc:
        async with core.db_pool.acquire() as conn:
            await conn.execute("INSERT INTO scheduled_backup_runs(status,error) VALUES('failed',$1)", str(exc)[:2000])
        raise
    finally:
        await core.db_pool.close()


if __name__ == "__main__":
    asyncio.run(run())
