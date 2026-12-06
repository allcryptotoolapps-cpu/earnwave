#!/usr/bin/env python3
"""Restore an EarnWave JSON backup into a fresh/current Render Postgres database.

Usage:
  DATABASE_URL="postgresql://..." python restore_backup.py earnwave-backup.json.gz --force

The script rebuilds the schema through main.setup_database(), then replaces
public-table data. It requires an explicit --force flag and typed confirmation.
"""
import argparse
import asyncio
import gzip
import json
import os
from pathlib import Path

import asyncpg


APP_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS monetag_ad_sessions(
    ymid TEXT PRIMARY KEY, user_id BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS adsun_reward_events(
    event_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
    block_id TEXT NOT NULL, reward_timestamp BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(user_id,block_id,reward_timestamp)
);
CREATE TABLE IF NOT EXISTS admin_point_adjustments(
    adjustment_id BIGSERIAL PRIMARY KEY, admin_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL, delta BIGINT NOT NULL,
    note TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS points_ledger(
    ledger_id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    delta BIGINT NOT NULL,
    balance_after BIGINT NOT NULL,
    reason TEXT NOT NULL,
    reference_type TEXT NOT NULL DEFAULT '',
    reference_id TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS ad_safety_reports(
    report_id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    provider TEXT NOT NULL CHECK(provider IN ('monetag','adsun','other')),
    category TEXT NOT NULL CHECK(category IN ('adult','sexual','gambling','betting','casino','alcohol','nicotine','drugs','weapons','scam','other')),
    description TEXT NOT NULL DEFAULT '',
    image_mime TEXT NOT NULL,
    image_bytes BYTEA NOT NULL,
    image_sha256 CHAR(64) NOT NULL,
    duplicate_of BIGINT REFERENCES ad_safety_reports(report_id),
    risk_flags JSONB NOT NULL DEFAULT '[]'::jsonb,
    status TEXT NOT NULL DEFAULT 'pending'
      CHECK(status IN ('pending','approved','rejected','duplicate')),
    reward_points INTEGER NOT NULL DEFAULT 0,
    review_note TEXT NOT NULL DEFAULT '',
    reviewed_by BIGINT,
    reviewed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS user_support_tickets(
    ticket_id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES users(user_id),
    subject TEXT NOT NULL,message TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','answered','closed')),
    admin_reply TEXT NOT NULL DEFAULT '',replied_by BIGINT,replied_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS announcements(
    announcement_id BIGSERIAL PRIMARY KEY,title TEXT NOT NULL,message TEXT NOT NULL,
    is_published BOOLEAN NOT NULL DEFAULT TRUE,created_by BIGINT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS user_notifications(
    notification_id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,kind TEXT NOT NULL,title TEXT NOT NULL,
    message TEXT NOT NULL,dedupe_key TEXT NOT NULL UNIQUE,is_read BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS provider_revenue_entries(
    revenue_id BIGSERIAL PRIMARY KEY,provider TEXT NOT NULL CHECK(provider IN ('monetag','adsun')),
    report_date DATE NOT NULL,impressions BIGINT NOT NULL DEFAULT 0 CHECK(impressions>=0),
    revenue_usdt NUMERIC(20,8) NOT NULL CHECK(revenue_usdt>=0),note TEXT NOT NULL DEFAULT '',
    recorded_by BIGINT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),UNIQUE(provider,report_date)
);
CREATE TABLE IF NOT EXISTS admin_backup_log(
    backup_id BIGSERIAL PRIMARY KEY,admin_id BIGINT NOT NULL,sha256 CHAR(64) NOT NULL,
    compressed_bytes BIGINT NOT NULL,table_count INTEGER NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS finance_reconciliation_runs(
    run_id BIGSERIAL PRIMARY KEY,admin_id BIGINT NOT NULL,status TEXT NOT NULL CHECK(status IN ('clean','warning')),
    summary JSONB NOT NULL DEFAULT '{}'::jsonb,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS scheduled_backup_runs(
    run_id BIGSERIAL PRIMARY KEY,status TEXT NOT NULL,object_key TEXT NOT NULL DEFAULT '',
    sha256 CHAR(64) NOT NULL DEFAULT '',compressed_bytes BIGINT NOT NULL DEFAULT 0,
    table_count INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

RESTORE_ORDER = [
    "users", "settings", "tasks", "advertiser_wallets",
    "user_support_tickets", "announcements", "user_notifications", "provider_revenue_entries",
    "admin_backup_log", "finance_reconciliation_runs", "scheduled_backup_runs",
    "advertiser_transactions", "deposit_invoices", "deposit_txid_registry",
    "unmatched_deposits", "admin_audit_log", "withdrawals", "campaigns",
    "campaign_joins", "submissions", "advertiser_withdrawals",
    "monetag_ad_sessions", "adsun_reward_events",
    "admin_point_adjustments", "points_ledger", "ad_safety_reports",
]


def dependency_order(target_tables, foreign_keys):
    """Return a safe parent-before-child restore order from live FK metadata."""
    priority = {name: index for index, name in enumerate(RESTORE_ORDER)}
    children = {name: set() for name in target_tables}
    indegree = {name: 0 for name in target_tables}

    for child, parent in foreign_keys:
        if child not in target_tables or parent not in target_tables or child == parent:
            continue
        if child not in children[parent]:
            children[parent].add(child)
            indegree[child] += 1

    def sort_key(name):
        return (priority.get(name, len(priority)), name)

    ready = sorted((name for name, degree in indegree.items() if degree == 0), key=sort_key)
    ordered = []
    while ready:
        parent = ready.pop(0)
        ordered.append(parent)
        for child in sorted(children[parent], key=sort_key):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
        ready.sort(key=sort_key)

    if len(ordered) != len(target_tables):
        unresolved = sorted(name for name, degree in indegree.items() if degree > 0)
        raise ValueError(
            "Cannot safely restore because the database has a foreign-key dependency cycle: "
            + ", ".join(unresolved)
        )
    return ordered


def load_archive(path):
    with gzip.open(path, "rt", encoding="utf-8") as handle:
        backup = json.load(handle)
    if backup.get("format") != "earnwave-json-backup-v1":
        raise ValueError("Unsupported backup format")
    if not isinstance(backup.get("tables"), dict):
        raise ValueError("Backup does not contain a tables object")
    return backup


async def restore(path):
    database_url = os.getenv("DATABASE_URL", "").strip()
    if not database_url:
        raise RuntimeError("Set DATABASE_URL to the target PostgreSQL database.")
    if not Path(path).is_file():
        raise FileNotFoundError(path)

    backup = load_archive(path)
    os.environ.setdefault(
        "BOT_TOKEN", "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    )
    import main as core
    import app as web_app
    import community_contributions

    await core.setup_database()
    await web_app.community_earning.setup_database(core)
    await web_app.community_jobs.setup_database(core)
    await web_app.community_sponsor.setup_database(core)
    await web_app.stars_payments.setup_database(core)
    await web_app.campaign_discovery.setup_database(core)
    await web_app.giveaways.setup_database(core)
    await web_app.official_tasks.setup_database(core)
    await web_app.ad_safety.setup_database(core)
    await web_app.finance_reconciliation.setup_database(core)
    await web_app.help_center.setup_database(core)
    await web_app.app_database.setup_database(core)
    # This module owns a table included in full database exports, but it is not
    # currently wired into app.py's startup setup sequence.
    await community_contributions.setup_database(core)
    try:
        async with core.db_pool.acquire() as c:
            await c.execute(APP_TABLE_DDL)
            target_rows = await c.fetch(
                """SELECT table_name,column_name
                   FROM information_schema.columns
                   WHERE table_schema='public'
                     AND table_name IN (
                       SELECT table_name FROM information_schema.tables
                       WHERE table_schema='public' AND table_type='BASE TABLE'
                     )
                   ORDER BY table_name,ordinal_position"""
            )
            target_columns = {}
            for item in target_rows:
                target_columns.setdefault(item["table_name"], set()).add(item["column_name"])
            target_tables = set(target_columns)
            source_tables = set(backup["tables"])
            unknown = sorted(source_tables - target_tables)
            if unknown:
                raise ValueError("Backup contains tables absent from target schema: " + ", ".join(unknown))
            if "users" not in source_tables:
                raise ValueError("Backup is missing the users table.")

            confirmation = input(
                "This will replace all public-table data in the target database. "
                "Type RESTORE to continue: "
            )
            if confirmation != "RESTORE":
                print("Restore cancelled.")
                return

            foreign_key_rows = await c.fetch(
                """SELECT child.relname AS child_table, parent.relname AS parent_table
                   FROM pg_constraint fk
                   JOIN pg_class child ON child.oid=fk.conrelid
                   JOIN pg_namespace child_ns ON child_ns.oid=child.relnamespace
                   JOIN pg_class parent ON parent.oid=fk.confrelid
                   WHERE fk.contype='f' AND child_ns.nspname='public'"""
            )
            foreign_keys = [
                (item["child_table"], item["parent_table"])
                for item in foreign_key_rows
            ]
            ordered = dependency_order(target_tables, foreign_keys)
            quoted_tables = ", ".join(f'"public"."{name}"' for name in sorted(target_tables))
            async with c.transaction():
                await c.execute(f"TRUNCATE TABLE {quoted_tables} RESTART IDENTITY CASCADE")
                for table in ordered:
                    rows = backup["tables"].get(table, [])
                    if not isinstance(rows, list):
                        raise ValueError(f"Invalid rows for table {table}")
                    safe_table = table.replace('"', '""')
                    for row in rows:
                        if not isinstance(row, dict):
                            raise ValueError(f"Invalid row in table {table}")
                        columns = list(row)
                        if not columns:
                            continue
                        unknown_columns = set(columns) - target_columns[table]
                        if unknown_columns:
                            raise ValueError(
                                f"Unknown columns in {table}: " + ", ".join(sorted(unknown_columns))
                            )
                        quoted_columns = ", ".join(f'"{col.replace(chr(34), chr(34)*2)}"' for col in columns)
                        selected = ", ".join(
                            f'(jsonb_populate_record(NULL::"public"."{safe_table}", $1::jsonb))."{col.replace(chr(34), chr(34)*2)}"'
                            for col in columns
                        )
                        query = (
                            f'INSERT INTO "public"."{safe_table}" ({quoted_columns}) '
                            f"SELECT {selected}"
                        )
                        await c.execute(query, json.dumps(row, separators=(",", ":")))

                # Older exports predate points_ledger. Preserve the restored
                # balance as a one-time opening entry instead of inventing history.
                if "points_ledger" not in source_tables and "points_ledger" in target_tables:
                    await c.execute(
                        """INSERT INTO points_ledger(
                               user_id,delta,reason,reference_type,reference_id,
                               idempotency_key,balance_after
                           )
                           SELECT user_id,points,'Opening balance','migration','pre-ledger',
                                  'opening-balance:'||user_id::TEXT,points
                           FROM users WHERE points<>0
                           ON CONFLICT(idempotency_key) DO NOTHING"""
                    )

                serials = await c.fetch(
                    """SELECT table_name,column_name
                       FROM information_schema.columns
                       WHERE table_schema='public'
                         AND column_default LIKE 'nextval(%'"""
                )
                for item in serials:
                    table = item["table_name"]
                    column = item["column_name"]
                    sequence = await c.fetchval(
                        "SELECT pg_get_serial_sequence($1,$2)",
                        f"public.{table}", column
                    )
                    if not sequence:
                        continue
                    safe_table = table.replace('"', '""')
                    safe_column = column.replace('"', '""')
                    maximum = await c.fetchval(
                        f'SELECT MAX("{safe_column}") FROM "public"."{safe_table}"'
                    )
                    if maximum is None:
                        await c.execute("SELECT setval($1::regclass,1,false)", sequence)
                    else:
                        await c.execute("SELECT setval($1::regclass,$2,true)", sequence, maximum)

            counts = {}
            for table in sorted(target_tables):
                safe_table = table.replace('"', '""')
                counts[table] = await c.fetchval(
                    f'SELECT COUNT(*) FROM "public"."{safe_table}"'
                )
            print("Restore completed. Restored row counts:")
            for table, count in counts.items():
                print(f"  {table}: {count}")
    finally:
        await core.db_pool.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup_file", help="Path to .json.gz backup archive")
    parser.add_argument(
        "--force", action="store_true",
        help="Required acknowledgement that target table data will be replaced"
    )
    args = parser.parse_args()
    if not args.force:
        parser.error("--force is required; the script replaces target database table data.")
    asyncio.run(restore(args.backup_file))


if __name__ == "__main__":
    main()
