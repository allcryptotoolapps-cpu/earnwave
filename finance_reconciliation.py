"""Read-only financial reconciliation and admin finance insights for EarnWave."""
import json
from aiohttp import web


async def setup_database(core):
    async with core.db_pool.acquire() as conn:
        await conn.execute("""CREATE TABLE IF NOT EXISTS finance_reconciliation_runs(
            run_id BIGSERIAL PRIMARY KEY, admin_id BIGINT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('clean','warning')),
            summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await conn.execute("CREATE INDEX IF NOT EXISTS finance_reconciliation_runs_created ON finance_reconciliation_runs(run_id DESC)")
        await conn.execute("""CREATE TABLE IF NOT EXISTS scheduled_backup_runs(
            run_id BIGSERIAL PRIMARY KEY,status TEXT NOT NULL,object_key TEXT NOT NULL DEFAULT '',
            sha256 CHAR(64) NOT NULL DEFAULT '',compressed_bytes BIGINT NOT NULL DEFAULT 0,
            table_count INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await conn.execute("CREATE INDEX IF NOT EXISTS scheduled_backup_runs_created ON scheduled_backup_runs(run_id DESC)")


async def _run_checks(core, admin_id):
    checks = []
    async with core.db_pool.acquire() as conn:
        checks.append({"key":"negative_user_balances","label":"Negative user point balances","description":"User balances must never be below zero.","count":int(await conn.fetchval("SELECT COUNT(*) FROM users WHERE points < 0") or 0)})
        checks.append({"key":"point_ledger_balance_mismatch","label":"Points ledger vs current balance","description":"Compares each user's current points with their latest ledger balance. Users with no ledger history are excluded.","count":int(await conn.fetchval("""WITH latest AS (SELECT DISTINCT ON(user_id) user_id,balance_after FROM points_ledger ORDER BY user_id,ledger_id DESC) SELECT COUNT(*) FROM latest l JOIN users u USING(user_id) WHERE l.balance_after<>u.points""") or 0)})
        checks.append({"key":"point_ledger_total_mismatch","label":"Points ledger total vs current balance","description":"Checks the sum of all ledger entries, including legacy opening balances, against each user's current points.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM users u LEFT JOIN (SELECT user_id,SUM(delta) AS total FROM points_ledger GROUP BY user_id) l USING(user_id) WHERE COALESCE(l.total,0)<>u.points""") or 0)})
        checks.append({"key":"point_ledger_sequence_mismatch","label":"Points ledger sequence integrity","description":"Every ledger balance must equal the prior balance plus the current delta.","count":int(await conn.fetchval("""WITH ordered AS (
            SELECT user_id,delta,balance_after,
                   LAG(balance_after) OVER(PARTITION BY user_id ORDER BY ledger_id) AS prior_balance
            FROM points_ledger
          )
          SELECT COUNT(*) FROM ordered
          WHERE prior_balance IS NOT NULL AND balance_after<>prior_balance+delta""") or 0)})
        checks.append({"key":"negative_advertiser_wallets","label":"Negative advertiser wallet amounts","description":"Available and reserved USDT balances must not be negative.","count":int(await conn.fetchval("SELECT COUNT(*) FROM advertiser_wallets WHERE available < 0 OR reserved < 0") or 0)})
        checks.append({"key":"paid_user_withdrawals_missing_txid","label":"Paid user withdrawals missing TXID","description":"Every withdrawal marked paid should retain its transaction hash.","count":int(await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='paid' AND COALESCE(BTRIM(txid),'')=''") or 0)})
        checks.append({"key":"paid_advertiser_withdrawals_missing_txid","label":"Paid advertiser withdrawals missing TXID","description":"Every advertiser withdrawal marked paid should retain its transaction hash.","count":int(await conn.fetchval("SELECT COUNT(*) FROM advertiser_withdrawals WHERE status='paid' AND COALESCE(BTRIM(txid),'')=''") or 0)})
        checks.append({"key":"campaign_finance_unbalanced","label":"Campaign finance ledger imbalance","description":"Checks each campaign event/reference for equal debit and credit totals across ledger accounts.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM (SELECT campaign_type,campaign_id,event_type,reference,ROUND(SUM(amount),8) AS net FROM campaign_finance_ledger GROUP BY campaign_type,campaign_id,event_type,reference HAVING ABS(ROUND(SUM(amount),8))>0.00000001) q""") or 0)})
        checks.append({"key":"advertiser_reserved_vs_campaign_ledger","label":"Advertiser reserved wallet vs campaign ledger","description":"Compares each advertiser's reserved wallet amount with the net advertiser-reserved balance recorded in the campaign finance ledger.","count":int(await conn.fetchval("""WITH ledger AS (
            SELECT advertiser_id,COALESCE(SUM(amount),0) AS reserved
            FROM campaign_finance_ledger WHERE account='advertiser_reserved'
            GROUP BY advertiser_id
          )
          SELECT COUNT(*) FROM advertiser_wallets w
          LEFT JOIN ledger l ON l.advertiser_id=w.user_id
          WHERE ABS(w.reserved-COALESCE(l.reserved,0))>0.00000001""") or 0)})
        checks.append({"key":"approved_deposit_invoice_mismatch","label":"Blockchain deposit invoice vs credited wallet transaction","description":"An approved invoice must have a matching approved advertiser deposit transaction with the same TXID.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM deposit_invoices i
          LEFT JOIN advertiser_transactions t
            ON t.invoice_id=i.invoice_id AND t.tx_type='deposit'
          WHERE i.status='approved'
            AND (t.tx_id IS NULL OR t.status<>'approved'
              OR LOWER(COALESCE(t.reference,''))<>LOWER(COALESCE(i.txid,'')))""") or 0)})
        checks.append({"key":"vip_deposit_txid_collision","label":"VIP and advertiser deposit TXID collision","description":"A blockchain transaction hash must not be reserved or approved in both VIP membership and advertiser deposit flows.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM vip_purchase_orders v
          WHERE v.payment_method='usdt' AND v.status IN ('pending','approved')
            AND (EXISTS(SELECT 1 FROM deposit_txid_registry d
                        WHERE d.txid=LOWER(REPLACE(LOWER(v.txid),'0x','')))
              OR EXISTS(SELECT 1 FROM advertiser_transactions t
                        WHERE t.tx_type='deposit'
                          AND LOWER(REPLACE(LOWER(t.reference),'0x',''))=LOWER(REPLACE(LOWER(v.txid),'0x',''))))""") or 0)})
        checks.append({"key":"scheduled_backup_stale","label":"No successful off-site backup in the last 36 hours","description":"A scheduled S3-compatible backup should complete at least once every 36 hours.","count":int(await conn.fetchval("""SELECT CASE WHEN MAX(created_at) IS NULL OR MAX(created_at)<NOW()-INTERVAL '36 hours' THEN 1 ELSE 0 END
          FROM scheduled_backup_runs WHERE status='success'""") or 0)})
        checks.append({"key":"campaign_reserved_wallet_mismatch","label":"Advertiser reserved wallets vs campaign finance ledger","description":"The net advertiser-reserved entries in the campaign ledger must equal reserved balances across advertiser wallets.","count":int(await conn.fetchval("""WITH wallet AS (
            SELECT user_id,COALESCE(reserved,0) AS reserved FROM advertiser_wallets
          ), ledger AS (
            SELECT advertiser_id,COALESCE(SUM(amount),0) AS reserved
            FROM campaign_finance_ledger WHERE account='advertiser_reserved'
            GROUP BY advertiser_id
          )
          SELECT COUNT(*) FROM (
            SELECT COALESCE(w.user_id,l.advertiser_id) AS advertiser_id,
                   COALESCE(w.reserved,0) AS wallet_reserved,
                   COALESCE(l.reserved,0) AS ledger_reserved
            FROM wallet w FULL OUTER JOIN ledger l ON l.advertiser_id=w.user_id
          ) balances
          WHERE ABS(wallet_reserved-ledger_reserved)>0.00000001""") or 0)})
        checks.append({"key":"withdrawal_hold_ledger_mismatch","label":"Withdrawal request vs points hold ledger","description":"Post-ledger-era pending, approved and paid withdrawals must each have exactly one matching points hold entry. Older requests are treated as legacy records.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM withdrawals w
          CROSS JOIN LATERAL (
            SELECT COUNT(*) AS hold_count
            FROM points_ledger p
            WHERE p.reference_type='withdrawal'
              AND p.reference_id=w.withdrawal_id::text
              AND p.reason='withdraw_hold'
          ) holds
          WHERE w.status IN ('pending','approved','paid')
            AND w.created_at >= COALESCE((SELECT MIN(created_at) FROM points_ledger),NOW())
            AND holds.hold_count<>1""") or 0)})
        checks.append({"key":"withdrawal_hold_amount_mismatch","label":"Withdrawal amount vs points hold amount","description":"The points deducted when a withdrawal was requested must exactly match the withdrawal request amount.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM withdrawals w
          JOIN points_ledger p ON p.reference_type='withdrawal'
            AND p.reference_id=w.withdrawal_id::text AND p.reason='withdraw_hold'
          WHERE p.delta<>-w.amount""") or 0)})
        checks.append({"key":"daily_mission_pool_accounting","label":"Daily reward funded pool accounting","description":"Funded points minus mission bonuses and funded daily check-ins must equal the remaining pool balance.","count":int(await conn.fetchval("""WITH usage AS (
            SELECT fund_id,SUM(points) AS used FROM (
              SELECT fund_id,points_awarded AS points FROM daily_mission_claims
              UNION ALL
              SELECT fund_id,reward_points AS points FROM daily_checkins
                WHERE fund_id IS NOT NULL AND reward_points>0
            ) entries GROUP BY fund_id
          )
          SELECT COUNT(*) FROM daily_mission_funds f
          LEFT JOIN usage u USING(fund_id)
          WHERE f.funded_points-COALESCE(u.used,0)<>f.remaining_points""") or 0)})
        checks.append({"key":"campaign_reward_point_precision","label":"Channel campaign reward precision","description":"Active or pending campaign rewards must convert exactly to whole points at 1,000 points per USDT.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM campaigns
          WHERE status IN ('pending_payment','pending_review','active') AND is_test=FALSE
            AND reward_per_join*1000<>TRUNC(reward_per_join*1000)""") or 0)})
        checks.append({"key":"discovery_reward_point_precision","label":"Discovery campaign reward precision","description":"Active or pending discovery campaign rewards must convert exactly to whole points at 1,000 points per USDT.","count":int(await conn.fetchval("""SELECT COUNT(*) FROM discovery_campaigns
          WHERE status IN ('pending','active','pending_review')
            AND reward_usdt*1000<>TRUNC(reward_usdt*1000)""") or 0)})
        checks.append({"key":"pending_user_withdrawals","label":"User withdrawals awaiting review","description":"Informational queue count; pending requests are not accounting errors.","count":int(await conn.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='pending'") or 0),"informational":True})
        checks.append({"key":"pending_advertiser_deposits","label":"Advertiser deposits awaiting review","description":"Informational queue count; pending deposits are not accounting errors.","count":int(await conn.fetchval("SELECT COUNT(*) FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending'") or 0),"informational":True})
        checks.append({"key":"pending_late_deposits","label":"Late deposits awaiting manual review","description":"Informational queue count; late or unmatched chain transfers require admin review.","count":int(await conn.fetchval("SELECT COUNT(*) FROM unmatched_deposits WHERE status='pending'") or 0),"informational":True})
        findings=sum(1 for item in checks if item["count"]>0 and not item.get("informational"))
        status="warning" if findings else "clean"
        summary={"check_count":len(checks),"finding_count":findings,"checks":checks}
        row=await conn.fetchrow("INSERT INTO finance_reconciliation_runs(admin_id,status,summary) VALUES($1,$2,$3::jsonb) RETURNING run_id,admin_id,status,summary,created_at",int(admin_id),status,json.dumps(summary))
    return {"run":{"id":int(row["run_id"]),"admin_id":int(row["admin_id"]),"status":row["status"],"summary":row["summary"] if isinstance(row["summary"],dict) else json.loads(row["summary"]),"created_at":row["created_at"].isoformat()},"message":"Reconciliation completed. No balances were changed."}


async def reconciliation_get(request):
    await request.app["finance_require_admin"](request)
    core=request.app["finance_core"]
    async with core.db_pool.acquire() as conn:
        row=await conn.fetchrow("SELECT run_id,admin_id,status,summary,created_at FROM finance_reconciliation_runs ORDER BY run_id DESC LIMIT 1")
    if not row:return web.json_response({"run":None})
    summary=row["summary"] if isinstance(row["summary"],dict) else json.loads(row["summary"])
    return web.json_response({"run":{"id":int(row["run_id"]),"admin_id":int(row["admin_id"]),"status":row["status"],"summary":summary,"created_at":row["created_at"].isoformat()}})


async def reconciliation_run(request):
    await request.app["finance_require_admin"](request)
    return web.json_response(await _run_checks(request.app["finance_core"],request["tg_user"]["id"]))


async def referral_quality(request):
    await request.app["finance_require_admin"](request)
    core=request.app["finance_core"]
    async with core.db_pool.acquire() as conn:
        total=int(await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL") or 0)
        rewarded=int(await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL AND referral_paid=TRUE") or 0)
        pending=int(await conn.fetchval("SELECT COUNT(*) FROM referral_review_queue WHERE status='pending'") or 0)
        rejected=int(await conn.fetchval("SELECT COUNT(*) FROM referral_review_queue WHERE status='rejected'") or 0)
        new_30d=int(await conn.fetchval("SELECT COUNT(*) FROM users WHERE referred_by IS NOT NULL AND created_at >= NOW()-INTERVAL '30 days'") or 0)
    return web.json_response({"total":total,"rewarded":rewarded,"pending_review":pending,"not_qualified":rejected,"new_30d":new_30d,"reward_conversion_percent":round(rewarded*100/total,1) if total else 0})


async def backup_record(request):
    await request.app["finance_require_admin"](request)
    core=request.app["finance_core"]
    try:
        data=await request.json()
        digest=str(data.get("sha256","")).strip().lower()
        compressed_bytes=int(data.get("compressed_bytes",0))
        table_count=int(data.get("table_count",0))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid backup metadata.")
    import re
    if not re.fullmatch(r"[0-9a-f]{64}",digest) or not 1<=compressed_bytes<=2_000_000_000 or not 1<=table_count<=1000:
        raise web.HTTPBadRequest(text="Backup checksum or metadata is invalid.")
    admin_id=int(request["tg_user"]["id"])
    async with core.db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("INSERT INTO admin_backup_log(admin_id,sha256,compressed_bytes,table_count) VALUES($1,$2,$3,$4)",admin_id,digest,compressed_bytes,table_count)
            await conn.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'database_backup_export','database','manual',$2::jsonb)",admin_id,json.dumps({"sha256":digest,"compressed_bytes":compressed_bytes,"table_count":table_count}))
    return web.json_response({"ok":True,"message":"Backup export recorded."})


async def backup_history(request):
    await request.app["finance_require_admin"](request)
    core=request.app["finance_core"]
    async with core.db_pool.acquire() as conn:
        rows=await conn.fetch("""SELECT source,sha256,compressed_bytes,table_count,created_at FROM (
            SELECT 'manual' AS source,sha256,compressed_bytes,table_count,created_at FROM admin_backup_log
            UNION ALL
            SELECT 'scheduled' AS source,sha256,compressed_bytes,table_count,created_at FROM scheduled_backup_runs WHERE status='success'
        ) backups ORDER BY created_at DESC LIMIT 10""")
    return web.json_response({"items":[{"source":r["source"],"sha256":r["sha256"].strip(),"compressed_bytes":int(r["compressed_bytes"]),"table_count":int(r["table_count"]),"created_at":r["created_at"].isoformat()} for r in rows]})


def register_routes(app,core,require_admin):
    app["finance_core"]=core
    app["finance_require_admin"]=require_admin
    app.router.add_get("/api/admin/finance/reconciliation",reconciliation_get)
    app.router.add_post("/api/admin/finance/reconciliation",reconciliation_run)
    app.router.add_get("/api/admin/referral-quality",referral_quality)
    app.router.add_get("/api/admin/backup/history",backup_history)
    app.router.add_post("/api/admin/backup/record",backup_record)
