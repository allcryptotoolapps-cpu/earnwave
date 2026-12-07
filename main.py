import asyncio
import json
import os
import math
import re
import secrets
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_UP

import aiohttp
import asyncpg
import content_policy
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.filters import CommandStart, Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton
import stars_payments
import advanced_ads

TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = int(os.getenv("PORT", "10000"))

COOLDOWN_SECONDS = 30
REWARD_POINTS = 10
MIN_WITHDRAWAL = 5000                 # 1,000 points = 1 USDT; minimum = 5 USDT
REFERRAL_BONUS = 10
POINTS_PER_USDT = Decimal("1000")
# Monetag and AdSun together. The day starts at 00:00 UTC.
AD_DAILY_CAP = 20
# AdSun sends a timestamp, not a stable event id. Accept it only if it is
# not more than 2 minutes in the future and not older than 15 minutes.
# A repeat of an accepted timestamp is stored once and does not pay again.
ADSUN_MAX_AGE_SECONDS = 15 * 60
ADSUN_FUTURE_SKEW_SECONDS = 120
AD_LEDGER_REASONS = (
    "ad_monetag", "ad_adsun", "ad_monetag_capped", "ad_adsun_capped",
)
ADMIN_IDS = {8435970103}

USDT_TRC20_ADDRESS = os.getenv("USDT_TRC20_ADDRESS", "")
USDT_BEP20_ADDRESS = os.getenv("USDT_BEP20_ADDRESS", "")
TRON_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
BSC_USDT_CONTRACT = "0x55d398326f99059fF775485246999027B3197955"
# Exact-amount invoices attribute a payment to the user the amount was reserved
# for. They do not prove who controls the sending wallet.
DEPOSIT_INVOICE_TTL_SECONDS = int(os.getenv("DEPOSIT_INVOICE_TTL_SECONDS", "3600"))
DEPOSIT_INVOICE_GRACE_SECONDS = int(os.getenv("DEPOSIT_INVOICE_GRACE_SECONDS", "604800"))
DEPOSIT_INVOICE_SUFFIX_ATTEMPTS = 20
DEPOSIT_ATTRIBUTION_NOTE = (
    "An exact amount attributes the payment to the person it was reserved for. "
    "It does not prove who controls the sending wallet."
)
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is missing")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

bot = Bot(token=TOKEN)
dp = Dispatcher()
db_pool = None
stars_payments.register_bot_handlers(bot, dp, lambda: db_pool, ADMIN_IDS)

keyboard = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="🎬 Watch Ads")],
        [KeyboardButton(text="📋 Tasks"), KeyboardButton(text="💰 Balance")],
        [KeyboardButton(text="💳 Withdraw")],
        [KeyboardButton(text="📢 Advertise"), KeyboardButton(text="👛 Wallet")],
        [KeyboardButton(text="🌐 Language")]
    ],
    resize_keyboard=True
)


def parse_usdt(value):
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError("Invalid USDT amount")
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -8:
        raise ValueError("USDT amount must be positive with at most 8 decimals")
    return amount.quantize(Decimal("0.00000001"))


def usdt_to_points_exact(amount):
    """Convert a USDT reward to points without silently discarding fractions."""
    scaled = Decimal(amount) * POINTS_PER_USDT
    if not scaled.is_finite() or scaled != scaled.to_integral_value():
        raise ValueError("USDT reward must be an exact multiple of 0.001 USDT.")
    return int(scaled)


def campaign_budget_breakdown(reward, target, commission_percent):
    rate = Decimal(str(commission_percent)) / Decimal("100")
    if not rate.is_finite() or rate < 0 or rate >= 1:
        raise ValueError("Invalid campaign commission rate.")
    required_pool = (Decimal(reward) * Decimal(int(target))).quantize(Decimal("0.00000001"))
    gross = (required_pool / (Decimal("1") - rate)).quantize(Decimal("0.00000001"), rounding=ROUND_UP)
    commission = (gross * rate).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
    reward_pool = gross - commission
    if reward_pool < required_pool:
        raise ValueError("Campaign reward pool underfunded by rounding.")
    return gross, reward_pool, commission


async def record_campaign_finance(conn, campaign_id, advertiser_id, event_type, account, amount,
                                  reference, user_id=None, campaign_type="channel"):
    value = Decimal(amount).quantize(Decimal("0.00000001"))
    campaign_id = int(campaign_id)
    advertiser_id = int(advertiser_id)
    user_id = int(user_id) if user_id is not None else None
    campaign_type = str(campaign_type)
    event_type = str(event_type)
    account = str(account)
    reference = str(reference)
    key = f"{campaign_type}:{event_type}:{campaign_id}:{reference}:{account}"

    inserted = await conn.fetchrow(
        """INSERT INTO campaign_finance_ledger(
             campaign_id,campaign_type,advertiser_id,user_id,event_type,account,amount,reference,idempotency_key
           ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)
           ON CONFLICT(idempotency_key) DO NOTHING
           RETURNING ledger_id""",
        campaign_id, campaign_type, advertiser_id, user_id,
        event_type, account, value, reference, key,
    )
    if inserted:
        return {"applied": True}

    existing = await conn.fetchrow(
        """SELECT campaign_id,campaign_type,advertiser_id,user_id,event_type,account,amount,reference
           FROM campaign_finance_ledger WHERE idempotency_key=$1""",
        key,
    )
    if not existing:
        raise RuntimeError("Campaign finance ledger idempotency conflict could not be resolved.")

    same_event = (
        int(existing["campaign_id"]) == campaign_id
        and str(existing["campaign_type"]) == campaign_type
        and int(existing["advertiser_id"]) == advertiser_id
        and (int(existing["user_id"]) if existing["user_id"] is not None else None) == user_id
        and str(existing["event_type"]) == event_type
        and str(existing["account"]) == account
        and Decimal(existing["amount"]).quantize(Decimal("0.00000001")) == value
        and str(existing["reference"]) == reference
    )
    if not same_event:
        raise RuntimeError("Campaign finance ledger idempotency-key conflict.")
    return {"applied": False}


def valid_txid(txid):
    value = txid.strip()
    if value.lower().startswith("0x"):
        value = value[2:]
    return bool(re.fullmatch(r"[0-9a-fA-F]{64}", value))


def valid_wallet(network, wallet):
    wallet = wallet.strip()
    if network == "BEP20":
        return bool(re.fullmatch(r"0x[a-fA-F0-9]{40}", wallet))
    if network == "TRC20":
        # TRON mainnet Base58Check addresses start with T and are 34 chars.
        return bool(re.fullmatch(r"T[1-9A-HJ-NP-Za-km-z]{33}", wallet))
    return False


async def backfill_legacy_opening_balances(conn):
    """Record pre-ledger points as an idempotent opening entry for each user."""
    await conn.execute("""
        WITH first_entries AS (
            SELECT DISTINCT ON (user_id) user_id,ledger_id,delta,balance_after,created_at
            FROM points_ledger
            ORDER BY user_id,ledger_id
        ), opening AS (
            SELECT u.user_id,
                   CASE WHEN f.user_id IS NULL THEN u.points
                        ELSE f.balance_after-f.delta END AS opening_points,
                   f.created_at AS first_ledger_at
            FROM users u LEFT JOIN first_entries f USING(user_id)
            WHERE (f.user_id IS NULL AND u.points>0)
               OR (f.user_id IS NOT NULL AND f.balance_after-f.delta>0)
        ), numbered AS (
            SELECT *,ROW_NUMBER() OVER(ORDER BY user_id) AS rn FROM opening
        )
        INSERT INTO points_ledger(
            ledger_id,user_id,delta,balance_after,reason,reference_type,
            reference_id,idempotency_key,created_at
        )
        SELECT COALESCE((SELECT MIN(ledger_id) FROM points_ledger),0)-rn,
               user_id,opening_points,opening_points,'Opening balance',
               'migration','pre-ledger','opening-balance:'||user_id::TEXT,
               COALESCE(first_ledger_at-INTERVAL '1 microsecond',NOW()-INTERVAL '1 microsecond')
        FROM numbered
        WHERE opening_points>0
        ON CONFLICT(idempotency_key) DO NOTHING
    """)


async def setup_database():
    global db_pool
    ssl_mode = os.getenv("DATABASE_SSL_MODE", "require").strip().lower()
    db_ssl = False if ssl_mode in {"disable", "false", "off", "0"} else "require"
    db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5, ssl=db_ssl)
    async with db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS users(
          user_id BIGINT PRIMARY KEY, points BIGINT NOT NULL DEFAULT 0,
          last_ad_at TIMESTAMPTZ, is_banned BOOLEAN NOT NULL DEFAULT FALSE,
          referred_by BIGINT, referral_paid BOOLEAN NOT NULL DEFAULT FALSE,
          language TEXT NOT NULL DEFAULT 'en');
        ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS referred_by BIGINT;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS referral_paid BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE users ADD COLUMN IF NOT EXISTS language TEXT NOT NULL DEFAULT 'en';
        ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
        ALTER TABLE users ADD COLUMN IF NOT EXISTS country_code CHAR(2);
        ALTER TABLE users ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ;

        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS tasks(
          task_id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL,
          reward BIGINT NOT NULL, active BOOLEAN NOT NULL DEFAULT TRUE);
        CREATE TABLE IF NOT EXISTS submissions(
          submission_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
          task_id BIGINT NOT NULL, proof TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS withdrawals(
          withdrawal_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
          amount BIGINT NOT NULL, wallet TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending', created_at TIMESTAMPTZ DEFAULT NOW());
        ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS txid TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS unique_user_payout_txid
          ON withdrawals(LOWER(txid)) WHERE txid IS NOT NULL;

        CREATE TABLE IF NOT EXISTS advertiser_wallets(
          user_id BIGINT PRIMARY KEY, available NUMERIC(20,8) NOT NULL DEFAULT 0,
          reserved NUMERIC(20,8) NOT NULL DEFAULT 0,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS advertiser_transactions(
          tx_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
          tx_type TEXT NOT NULL, amount NUMERIC(20,8) NOT NULL,
          network TEXT, reference TEXT, status TEXT NOT NULL DEFAULT 'pending',
          note TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE UNIQUE INDEX IF NOT EXISTS unique_advertiser_deposit_txid
          ON advertiser_transactions(LOWER(reference))
          WHERE tx_type='deposit' AND reference IS NOT NULL;

        CREATE TABLE IF NOT EXISTS campaigns(
          campaign_id BIGSERIAL PRIMARY KEY, advertiser_id BIGINT NOT NULL,
          title TEXT NOT NULL, channel_link TEXT NOT NULL,
          target_members INTEGER NOT NULL, reward_per_join NUMERIC(20,8) NOT NULL,
          total_budget NUMERIC(20,8) NOT NULL, spent NUMERIC(20,8) NOT NULL DEFAULT 0,
          verified_joins INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'pending_payment',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), chat_id TEXT);
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS chat_id TEXT;
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS is_test BOOLEAN NOT NULL DEFAULT FALSE;
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS budget_reserved BOOLEAN NOT NULL DEFAULT TRUE;
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS gross_budget NUMERIC(20,8) NOT NULL DEFAULT 0;
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS commission_amount NUMERIC(20,8) NOT NULL DEFAULT 0;
        ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS commission_rate NUMERIC(9,6) NOT NULL DEFAULT 0;
        UPDATE campaigns SET gross_budget=total_budget WHERE gross_budget=0 AND total_budget>0;

        CREATE TABLE IF NOT EXISTS campaign_joins(
          join_id BIGSERIAL PRIMARY KEY,
          campaign_id BIGINT NOT NULL REFERENCES campaigns(campaign_id),
          user_id BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(campaign_id,user_id));
        ALTER TABLE campaign_joins ADD COLUMN IF NOT EXISTS preexisting_member BOOLEAN NOT NULL DEFAULT FALSE;
        CREATE TABLE IF NOT EXISTS campaign_finance_ledger(
          ledger_id BIGSERIAL PRIMARY KEY,
          campaign_id BIGINT NOT NULL,
          campaign_type TEXT NOT NULL DEFAULT 'channel',
          advertiser_id BIGINT NOT NULL,
          user_id BIGINT,
          event_type TEXT NOT NULL,
          account TEXT NOT NULL,
          amount NUMERIC(20,8) NOT NULL,
          reference TEXT NOT NULL,
          idempotency_key TEXT NOT NULL UNIQUE,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS campaign_finance_ledger_campaign ON campaign_finance_ledger(campaign_type,campaign_id,ledger_id);
        CREATE INDEX IF NOT EXISTS campaign_finance_ledger_account ON campaign_finance_ledger(account,event_type,created_at);
        CREATE TABLE IF NOT EXISTS advertiser_withdrawals(
          withdrawal_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
          amount NUMERIC(20,8) NOT NULL, network TEXT NOT NULL,
          wallet TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        ALTER TABLE advertiser_withdrawals ADD COLUMN IF NOT EXISTS txid TEXT;
        CREATE UNIQUE INDEX IF NOT EXISTS unique_adv_payout_txid
          ON advertiser_withdrawals(LOWER(txid)) WHERE txid IS NOT NULL;

        CREATE UNIQUE INDEX IF NOT EXISTS unique_open_task_submission
          ON submissions(user_id,task_id) WHERE status IN ('pending','approved');

        CREATE TABLE IF NOT EXISTS points_ledger(
          ledger_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL,
          delta BIGINT NOT NULL,
          balance_after BIGINT NOT NULL,
          reason TEXT NOT NULL,
          reference_type TEXT NOT NULL DEFAULT '',
          reference_id TEXT NOT NULL DEFAULT '',
          idempotency_key TEXT NOT NULL UNIQUE,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE INDEX IF NOT EXISTS points_ledger_user_created
          ON points_ledger(user_id, created_at DESC);
        CREATE INDEX IF NOT EXISTS points_ledger_reason_created
          ON points_ledger(reason, created_at DESC);

        CREATE TABLE IF NOT EXISTS referral_review_queue(
          review_id BIGSERIAL PRIMARY KEY,
          referrer_id BIGINT NOT NULL REFERENCES users(user_id),
          referred_user_id BIGINT NOT NULL REFERENCES users(user_id),
          reason TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
          points_awarded BIGINT NOT NULL DEFAULT 0,
          reviewed_by BIGINT,
          reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(referred_user_id)
        );
        CREATE INDEX IF NOT EXISTS referral_review_pending_idx
          ON referral_review_queue(status,created_at DESC);

        CREATE TABLE IF NOT EXISTS daily_checkins(
          checkin_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL REFERENCES users(user_id),
          checkin_date DATE NOT NULL,
          streak_day SMALLINT NOT NULL CHECK(streak_day BETWEEN 1 AND 7),
          reward_points BIGINT NOT NULL CHECK(reward_points > 0),
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(user_id, checkin_date)
        );
        CREATE INDEX IF NOT EXISTS daily_checkins_user_date
          ON daily_checkins(user_id, checkin_date DESC);
        """)
        await backfill_legacy_opening_balances(c)
        await c.execute("ALTER TABLE daily_checkins DROP CONSTRAINT IF EXISTS daily_checkins_reward_points_check")
        await c.execute("ALTER TABLE daily_checkins DROP CONSTRAINT IF EXISTS daily_checkins_reward_points_nonnegative")
        await c.execute("ALTER TABLE daily_checkins ADD CONSTRAINT daily_checkins_reward_points_nonnegative CHECK(reward_points>=0)")
        await c.execute("""
          INSERT INTO settings(key,value) VALUES
          ('min_withdraw','5000'),('points_per_usdt','1000'),
          ('referral_bonus','10'),('adv_min_withdraw','5'),
          ('campaign_commission_percent','20'),
          ('feature_lock_leaderboard','true'),
          ('feature_lock_leaderboard_message','Leaderboard will unlock when the EarnWave community grows.')
          ON CONFLICT(key) DO NOTHING
        """)
        # Keep the minimum at 5 USDT (1,000 points = 1 USDT).
        await c.execute("""
          INSERT INTO settings(key,value) VALUES('min_withdraw','5000')
          ON CONFLICT(key) DO UPDATE SET value =
            GREATEST(COALESCE(NULLIF(settings.value,'')::BIGINT,5000),5000)::TEXT
        """)
        # Remove legacy test campaigns from all live feeds and safely return
        # only budget that is still actually reserved in the advertiser wallet.
        async with c.transaction():
            await c.execute("UPDATE campaigns SET is_test=TRUE WHERE title ILIKE 'TEST:%'")
            test_rows = await c.fetch("""
              SELECT campaign_id,advertiser_id,total_budget,spent,budget_reserved
              FROM campaigns
              WHERE is_test=TRUE AND status IN ('active','pending_payment','pending_review')
              FOR UPDATE
            """)
            for test_campaign in test_rows:
                if test_campaign["budget_reserved"]:
                    remaining = max(test_campaign["total_budget"] - test_campaign["spent"], Decimal("0"))
                    wallet = await c.fetchrow(
                        "SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",
                        test_campaign["advertiser_id"],
                    )
                    refund = min(remaining, wallet["reserved"]) if wallet else Decimal("0")
                    if refund > 0:
                        await c.execute("""UPDATE advertiser_wallets
                          SET available=available+$1,reserved=reserved-$1,updated_at=NOW()
                          WHERE user_id=$2""",refund,test_campaign["advertiser_id"])
                await c.execute("""UPDATE campaigns
                  SET status='rejected',budget_reserved=FALSE,updated_at=NOW()
                  WHERE campaign_id=$1""",test_campaign["campaign_id"])
        await c.execute("UPDATE tasks SET active=FALSE WHERE title ILIKE '%test%'")
        await c.execute("""
        CREATE TABLE IF NOT EXISTS admin_audit_log(
          audit_id BIGSERIAL PRIMARY KEY,
          admin_id BIGINT NOT NULL,
          action TEXT NOT NULL,
          target_type TEXT NOT NULL,
          target_id TEXT NOT NULL,
          detail JSONB,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS deposit_invoices(
          invoice_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL,
          network TEXT NOT NULL,
          base_amount NUMERIC(20,8) NOT NULL,
          exact_amount NUMERIC(20,8) NOT NULL,
          deposit_address TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open',
          txid TEXT,
          sender_address TEXT,
          chain_timestamp TIMESTAMPTZ,
          expires_at TIMESTAMPTZ NOT NULL,
          grace_until TIMESTAMPTZ NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE UNIQUE INDEX IF NOT EXISTS deposit_invoice_active_amount
          ON deposit_invoices(network, exact_amount)
          WHERE status IN ('open','submitted','grace','late_review');
        CREATE TABLE IF NOT EXISTS deposit_txid_registry(
          txid TEXT PRIMARY KEY,
          kind TEXT NOT NULL,
          record_id BIGINT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS unmatched_deposits(
          record_id BIGSERIAL PRIMARY KEY,
          kind TEXT NOT NULL,
          user_id BIGINT,
          invoice_id BIGINT,
          network TEXT NOT NULL,
          exact_amount NUMERIC(20,8) NOT NULL,
          txid TEXT NOT NULL,
          sender_address TEXT,
          chain_timestamp TIMESTAMPTZ,
          status TEXT NOT NULL DEFAULT 'pending',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE UNIQUE INDEX IF NOT EXISTS unmatched_deposit_txid
          ON unmatched_deposits(LOWER(txid));
        ALTER TABLE unmatched_deposits ADD COLUMN IF NOT EXISTS reason TEXT;
        -- One stored txid per invoice. A second hash cannot overwrite it.
        CREATE UNIQUE INDEX IF NOT EXISTS deposit_invoice_one_txid
          ON deposit_invoices(txid)
          WHERE txid IS NOT NULL;
        ALTER TABLE advertiser_transactions ADD COLUMN IF NOT EXISTS invoice_id BIGINT;
        """)
        # Copy existing deposit hashes. Does not change amounts, statuses, or balances.
        await backfill_deposit_txid_registry(c)
    print("PostgreSQL connected")


async def get_setting(key, default):
    async with db_pool.acquire() as c:
        value = await c.fetchval("SELECT value FROM settings WHERE key=$1", key)
    if value is None:
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return value


async def set_setting(key, value):
    async with db_pool.acquire() as c:
        await c.execute("""
          INSERT INTO settings(key,value) VALUES($1,$2)
          ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value
        """, key, str(value))


def utc_day_start(now=None):
    """Start of the current UTC day, as a timezone-aware datetime."""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    moment = moment.astimezone(timezone.utc)
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def adsun_timestamp_fresh(timestamp, now=None):
    """True when an AdSun callback timestamp is inside the acceptance window."""
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return False
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    current = int(moment.timestamp())
    if stamp > current + ADSUN_FUTURE_SKEW_SECONDS:
        return False
    if current - stamp > ADSUN_MAX_AGE_SECONDS:
        return False
    return True


def referral_id_from_start_param(start_param):
    """Parse ref_<id> or a bare id from a Telegram start parameter."""
    if start_param is None:
        return None
    value = str(start_param).strip()
    if value.startswith("ref_"):
        value = value[4:]
    if not value.isdigit():
        return None
    referral = int(value)
    return referral if referral > 0 else None


async def apply_points(conn, user_id, delta, reason, reference_type, reference_id, idempotency_key):
    """Atomically change points and write one ledger row. The caller owns the transaction.

    A transaction-scoped advisory lock serializes a given idempotency key before
    checking it, so concurrent retries return the original result rather than
    racing into a unique-constraint error or attempting a second credit.
    """
    delta = int(delta)
    idempotency_key = str(idempotency_key)
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        idempotency_key,
    )
    reference_type = str(reference_type or "")
    reference_id = str(reference_id or "")
    reason = str(reason or "")
    if not idempotency_key or len(idempotency_key) > 200:
        raise ValueError("Invalid points ledger idempotency key")

    existing = await conn.fetchrow(
        """SELECT user_id,delta,balance_after,reason,reference_type,reference_id
           FROM points_ledger WHERE idempotency_key=$1""",
        idempotency_key,
    )
    if existing:
        # A retry must describe the exact same financial event. Reusing a key
        # for another user, amount or source is an accounting/programming error.
        if (
            int(existing["user_id"]) != int(user_id)
            or int(existing["delta"]) != delta
            or existing["reason"] != reason
            or existing["reference_type"] != reference_type
            or existing["reference_id"] != reference_id
        ):
            raise RuntimeError("Points ledger idempotency-key conflict")
        return {
            "applied": False,
            "delta": int(existing["delta"]),
            "balance_after": int(existing["balance_after"]),
        }

    user = await conn.fetchrow(
        "SELECT points FROM users WHERE user_id=$1 FOR UPDATE", user_id
    )
    if not user:
        raise LookupError("User not found")
    new_balance = int(user["points"]) + delta
    if new_balance < 0 or new_balance > 9223372036854775807:
        raise ValueError("Points balance would be outside the supported range")

    await conn.execute(
        "UPDATE users SET points=$1 WHERE user_id=$2", new_balance, user_id
    )
    await conn.execute(
        """INSERT INTO points_ledger(
             user_id, delta, balance_after, reason, reference_type, reference_id, idempotency_key
           ) VALUES($1,$2,$3,$4,$5,$6,$7)""",
        user_id, delta, new_balance, reason, reference_type,
        reference_id, idempotency_key,
    )
    return {"applied": True, "delta": delta, "balance_after": new_balance}

async def rewarded_ads_today(conn, user_id, now=None):
    """How many Monetag and AdSun rewards, including capped ones, this UTC day."""
    start = utc_day_start(now)
    count = await conn.fetchval(
        """SELECT COUNT(*) FROM points_ledger
           WHERE user_id=$1 AND reason = ANY($2::text[]) AND created_at >= $3""",
        user_id, list(AD_LEDGER_REASONS), start,
    )
    return int(count or 0)


async def grant_rewarded_ad(conn, user_id, provider, reference_id):
    """Credit the configured provider reward, or zero after the UTC daily cap."""
    if provider not in ("ad_monetag", "ad_adsun"):
        raise ValueError("Unknown ad provider")
    key = f"{provider}:{reference_id}"
    await conn.fetchrow("SELECT points FROM users WHERE user_id=$1 FOR UPDATE", user_id)
    existing = await conn.fetchrow(
        "SELECT delta FROM points_ledger WHERE idempotency_key=$1", key
    )
    if existing:
        return {"status": "duplicate", "delta": int(existing["delta"])}
    used = await rewarded_ads_today(conn, user_id)
    cap = await advanced_ads.get_int_setting(conn, "ads_daily_cap", AD_DAILY_CAP)
    reward_key = "ads_monetag_reward_points" if provider == "ad_monetag" else "ads_adsun_reward_points"
    reward = await advanced_ads.get_int_setting(conn, reward_key, REWARD_POINTS)
    capped = used >= cap
    delta = 0 if capped else reward
    reason = f"{provider}_capped" if capped else provider
    await apply_points(conn, user_id, delta, reason, provider, str(reference_id), key)
    return {"status": "capped" if capped else "paid", "delta": delta}


async def register_user(uid, ref=None):
    """Create a user and attach a valid referral exactly once.

    The Mini App middleware can create the user before /api/me runs. Therefore
    referral attribution must also work for an existing account whose
    referred_by field is still empty.
    """
    try:
        uid = int(uid)
        ref = int(ref) if ref is not None else None
    except (TypeError, ValueError):
        return

    async with db_pool.acquire() as c:
        async with c.transaction():
            inserted = await c.fetchval("""
              INSERT INTO users(user_id) VALUES($1)
              ON CONFLICT(user_id) DO NOTHING RETURNING user_id
            """, uid)
            if inserted:
                await c.execute(
                    "INSERT INTO advertiser_wallets(user_id) VALUES($1) ON CONFLICT DO NOTHING", uid)

            if not ref or ref == uid:
                return

            # Lock both rows in a stable order to avoid reciprocal-referral
            # deadlocks and only attach a referrer to an unassigned account.
            locked = await c.fetch(
                """SELECT user_id,is_banned,referred_by FROM users
                   WHERE user_id = ANY($1::bigint[])
                   ORDER BY user_id FOR UPDATE""",
                [uid, ref],
            )
            users = {int(row["user_id"]): row for row in locked}
            current = users.get(uid)
            referrer = users.get(ref)
            if not current or current["referred_by"] is not None:
                return
            if not referrer or referrer["is_banned"]:
                return

            attached = await c.fetchval(
                """UPDATE users SET referred_by=$2
                   WHERE user_id=$1 AND referred_by IS NULL
                   RETURNING user_id""",
                uid, ref,
            )
            if not attached:
                return

            bonus_value = await c.fetchval(
                "SELECT value FROM settings WHERE key='referral_bonus'")
            bonus = int(bonus_value or REFERRAL_BONUS)
            if bonus > 0:
                limits = await c.fetchrow(
                    """SELECT
                         COUNT(*) FILTER (WHERE created_at >=
                           (date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS today,
                         COUNT(*) FILTER (WHERE created_at >=
                           (date_trunc('week', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')) AS week
                       FROM points_ledger
                       WHERE user_id=$1 AND reason='referral' AND delta>0""",
                    ref,
                )
                today_count = int(limits["today"] or 0)
                week_count = int(limits["week"] or 0)
                if today_count >= 10 or week_count >= 50:
                    reason = "daily referral cap reached" if today_count >= 10 else "weekly referral cap reached"
                    await c.execute(
                        """INSERT INTO referral_review_queue(referrer_id,referred_user_id,reason)
                           VALUES($1,$2,$3) ON CONFLICT(referred_user_id) DO NOTHING""",
                        ref, uid, reason,
                    )
                else:
                    await apply_points(
                        c, ref, bonus, "referral", "user", str(uid), f"referral:{uid}")
                    await c.execute(
                        "UPDATE users SET referral_paid=TRUE WHERE user_id=$1", uid)
            else:
                await c.execute(
                    "UPDATE users SET referral_paid=TRUE WHERE user_id=$1", uid)


async def get_user(uid):
    async with db_pool.acquire() as c:
        return await c.fetchrow(
            "SELECT points,last_ad_at,is_banned,language FROM users WHERE user_id=$1", uid)


async def is_admin(uid):
    return uid in ADMIN_IDS


async def allowed(message):
    if await is_admin(message.from_user.id):
        return True
    user = await get_user(message.from_user.id)
    if not user:
        await register_user(message.from_user.id)
        user = await get_user(message.from_user.id)
    if user and user["is_banned"]:
        await message.answer("⛔ Your account is banned.")
        return False
    return True


async def ensure_wallet(uid):
    async with db_pool.acquire() as c:
        await c.execute("INSERT INTO advertiser_wallets(user_id) VALUES($1) ON CONFLICT DO NOTHING", uid)
        return await c.fetchrow(
            "SELECT available,reserved FROM advertiser_wallets WHERE user_id=$1", uid)


def normalize_txid(txid):
    value = str(txid or "").strip()
    if value.lower().startswith("0x"):
        value = value[2:]
    return value.lower()


def raw_value_for_amount(network, amount):
    """Compare a stored amount the way deposits always have.

    TRC20 still truncates with int(amount * 10**6). Invoice amounts are already
    quantized to 6 decimals, so that truncation does not change them.
    """
    amount = Decimal(amount)
    if network == "TRC20":
        return int(amount * Decimal(10 ** 6))
    if network == "BEP20":
        return int(amount * Decimal(10 ** 18))
    raise ValueError("Unknown network")


def amount_from_raw_value(network, value_raw):
    """USDT amount of a transfer. None when BEP20 wei is not a 6-decimal amount."""
    value = Decimal(int(value_raw))
    if network == "TRC20":
        return (value / Decimal(10 ** 6)).quantize(Decimal("0.000001"))
    if network == "BEP20":
        if value % Decimal(10 ** 12) != 0:
            return None
        return (value / Decimal(10 ** 18)).quantize(Decimal("0.000001"))
    raise ValueError("Unknown network")


def _chain_time(moment):
    if moment is None:
        return None
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def invoice_window_contains(invoice, chain_time):
    """True when the chain time is inside the reserved window, including grace."""
    chain_time = _chain_time(chain_time)
    if chain_time is None:
        return False
    return _chain_time(invoice["created_at"]) <= chain_time <= _chain_time(invoice["grace_until"])


def _recipient_matches(network, actual, expected):
    if not actual or not expected:
        return False
    if network == "BEP20":
        return str(actual).lower() == str(expected).lower()
    return actual == expected


def parse_trc20_lookup(events_payload, info_payload, deposit_address=None):
    """Read one TRC20 transaction. Confirmed success and official USDT.

    Lookup is by transaction id. This does not scan the account history.
    When deposit_address is set, the recipient must be that exact address.
    When it is omitted, the first official transfer is returned so the caller
    can compare it with an invoice's stored address.
    """
    info = info_payload or {}
    receipt = info.get("receipt") or {}
    result = receipt.get("result")
    if not info.get("blockNumber") or result != "SUCCESS":
        return {"ok": False, "reason": "not a confirmed successful transaction"}
    stamp = None
    raw_stamp = None
    for event in (events_payload or {}).get("data") or []:
        raw_stamp = raw_stamp or event.get("block_timestamp")
        if (event.get("event_name") or "Transfer") != "Transfer":
            continue
        contract = event.get("contract_address") or ""
        if contract != TRON_USDT_CONTRACT:
            continue
        fields = event.get("result") or {}
        recipient = fields.get("to") or ""
        if deposit_address is not None and recipient != deposit_address:
            continue
        try:
            value_raw = int(fields.get("value") or "0")
        except (TypeError, ValueError):
            continue
        raw_stamp = event.get("block_timestamp") or info.get("blockTimeStamp")
        if raw_stamp is not None:
            stamp = datetime.fromtimestamp(int(raw_stamp) / 1000, tz=timezone.utc)
        return {
            "ok": True,
            "sender": fields.get("from") or "",
            "recipient": recipient,
            "value_raw": value_raw,
            "chain_timestamp": stamp,
            "contract": contract,
            "success": True,
        }
    return {"ok": False, "reason": "no confirmed USDT transfer to the deposit address"}


def parse_bep20_lookup(receipt, latest_block_hex, deposit_address=None, block_timestamp_hex=None):
    """BEP20 rules are unchanged: chain success, 12 confirmations, official USDT.

    A provided deposit_address must be the recipient. Omit it to return the
    transfer's actual recipient for the caller to compare.
    """
    if not receipt or receipt.get("status") != "0x1":
        return {"ok": False, "reason": "transaction was not successful"}
    try:
        confirmations = int(latest_block_hex, 16) - int(receipt["blockNumber"], 16) + 1
    except (TypeError, ValueError, KeyError):
        return {"ok": False, "reason": "confirmation count is unavailable"}
    if confirmations < 12:
        return {"ok": False, "reason": "fewer than 12 confirmations", "confirmations": confirmations}
    if deposit_address is not None and (not str(deposit_address).startswith("0x") or len(str(deposit_address)) != 42):
        return {"ok": False, "reason": "deposit address is not configured"}
    for log in receipt.get("logs") or []:
        topics = log.get("topics") or []
        if len(topics) < 3 or str(topics[0]).lower() != TRANSFER_TOPIC:
            continue
        if str(log.get("address", "")).lower() != BSC_USDT_CONTRACT.lower():
            continue
        recipient = "0x" + str(topics[2])[-40:]
        if deposit_address is not None and recipient.lower() != str(deposit_address).lower():
            continue
        try:
            value_raw = int(log.get("data") or "0x0", 16)
        except (TypeError, ValueError):
            continue
        stamp = None
        if block_timestamp_hex:
            stamp = datetime.fromtimestamp(int(block_timestamp_hex, 16), tz=timezone.utc)
        return {
            "ok": True,
            "sender": "0x" + str(topics[1])[-40:],
            "recipient": recipient,
            "value_raw": value_raw,
            "chain_timestamp": stamp,
            "contract": BSC_USDT_CONTRACT,
            "success": True,
            "confirmations": confirmations,
        }
    return {"ok": False, "reason": "no confirmed USDT transfer to the deposit address"}


async def fetch_usdt_transfer(network, txid):
    """Load one confirmed official-USDT transfer by transaction id.

    The recipient is not filtered here. Invoice checks compare it with the
    address stored on that invoice. Callers that have no invoice, including
    old proofs, use lookup_usdt_transfer, which requires the address configured
    at check time.
    """
    raw = normalize_txid(txid)
    if not valid_txid(raw):
        return {"ok": False, "reason": "invalid txid"}
    timeout = aiohttp.ClientTimeout(total=25)
    if network == "TRC20":
        api_key = os.getenv("TRONGRID_API_KEY", "")
        if not api_key:
            raise RuntimeError("TRON deposit address or TRONGRID_API_KEY is not configured")
        headers = {"TRON-PRO-API-KEY": api_key}
        events_url = f"https://api.trongrid.io/v1/transactions/{raw}/events"
        async with aiohttp.ClientSession() as session:
            async with session.get(events_url, params={"only_confirmed": "true"}, headers=headers, timeout=timeout) as response:
                response.raise_for_status()
                events = await response.json()
            async with session.post(
                "https://api.trongrid.io/wallet/gettransactioninfobyid",
                json={"value": raw}, headers=headers, timeout=timeout,
            ) as response:
                response.raise_for_status()
                info = await response.json()
        found = parse_trc20_lookup(events, info, None)
        found["network"] = "TRC20"
        return found
    if network == "BEP20":
        async with aiohttp.ClientSession() as session:
            async def rpc(method, params):
                async with session.post(
                    "https://bsc-dataseed.binance.org/",
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    timeout=timeout,
                ) as response:
                    response.raise_for_status()
                    data = await response.json()
                if data.get("error") or "result" not in data:
                    raise RuntimeError("BSC RPC verification failed")
                return data["result"]
            if await rpc("eth_chainId", []) != "0x38":
                return {"ok": False, "reason": "wrong chain", "network": "BEP20"}
            receipt = await rpc("eth_getTransactionReceipt", ["0x" + raw])
            if not receipt:
                return {"ok": False, "reason": "transaction was not found", "network": "BEP20"}
            latest = await rpc("eth_blockNumber", [])
            block = None
            if receipt.get("blockNumber"):
                block = await rpc("eth_getBlockByNumber", [receipt["blockNumber"], False])
            stamp = (block or {}).get("timestamp")
        found = parse_bep20_lookup(receipt, latest, None, stamp)
        found["network"] = "BEP20"
        return found
    return {"ok": False, "reason": "unknown network"}


async def lookup_usdt_transfer(network, txid, deposit_address=None):
    """Same chain rules, then require the recipient.

    deposit_address=None means the address configured now. That is what old
    proofs and unmatched payments with no invoice use. An invoice passes the
    address saved on that invoice, so a later change of the configured address
    does not move an old invoice onto the new wallet.
    """
    if deposit_address is None:
        deposit_address = await _deposit_address_for(network)
    found = await fetch_usdt_transfer(network, txid)
    if not found.get("ok"):
        return found
    if not _recipient_matches(network, found.get("recipient"), deposit_address):
        return {
            "ok": False,
            "reason": "recipient is not the deposit address",
            "network": network,
            "recipient": found.get("recipient") or "",
        }
    return found


async def verify_deposit_on_blockchain(network, txid, amount, deposit_address=None):
    """True when this tx id pays `amount` of official USDT to the deposit address.

    The contract, recipient, decimals, success, and confirmation rules are unchanged.
    TRC20 is loaded by transaction id instead of an account scan. The recipient
    is deposit_address when given, otherwise the address configured now.
    """
    found = await lookup_usdt_transfer(network, txid, deposit_address)
    if not found.get("ok"):
        return False
    return int(found["value_raw"]) == raw_value_for_amount(network, amount)


async def backfill_deposit_txid_registry(conn):
    """Copy deposit hashes that already exist. Does not change balances or history."""
    await conn.execute("""
      INSERT INTO deposit_txid_registry(txid, kind, record_id)
      SELECT LOWER(reference), 'proof', tx_id
      FROM advertiser_transactions
      WHERE tx_type='deposit' AND reference IS NOT NULL AND reference <> ''
      ON CONFLICT (txid) DO NOTHING
    """)


async def write_audit(conn, admin_id, action, target_type, target_id, detail=None):
    await conn.execute(
        """INSERT INTO admin_audit_log(admin_id, action, target_type, target_id, detail)
           VALUES($1,$2,$3,$4,$5::jsonb)""",
        int(admin_id), action, target_type, str(target_id),
        json.dumps(detail or {}, default=str),
    )


async def refresh_deposit_invoice_windows(conn):
    """Move expired open invoices into grace, and finished grace rows to closed.

    A late_review row keeps its amount reserved until an admin decides it.
    """
    await conn.execute(
        """UPDATE deposit_invoices SET status='grace'
           WHERE status='open' AND expires_at <= NOW()"""
    )
    await conn.execute(
        """UPDATE deposit_invoices SET status='closed'
           WHERE status='grace' AND grace_until <= NOW()"""
    )


async def _deposit_address_for(network):
    if network == "TRC20":
        address = await get_setting("deposit_address_TRC20", USDT_TRC20_ADDRESS)
    elif network == "BEP20":
        address = await get_setting("deposit_address_BEP20", USDT_BEP20_ADDRESS)
    else:
        raise ValueError("Use TRC20 or BEP20")
    if not valid_wallet(network, str(address or "")):
        raise ValueError("That deposit address is not set up yet")
    return str(address)


async def create_deposit_invoice(user_id, network, base_amount):
    """Reserve one exact amount for this user. Active amounts are unique per network.

    A conflict retries inside the same transaction. Twenty collisions raise.
    """
    network = str(network or "").upper()
    if network not in {"TRC20", "BEP20"}:
        raise ValueError("Use TRC20 or BEP20")
    base = Decimal(str(base_amount)).quantize(Decimal("0.000001"))
    if base <= 0:
        raise ValueError("Amount must be greater than zero")
    address = await _deposit_address_for(network)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(seconds=DEPOSIT_INVOICE_TTL_SECONDS)
    grace_until = expires + timedelta(seconds=DEPOSIT_INVOICE_GRACE_SECONDS)
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await refresh_deposit_invoice_windows(conn)
            for _attempt in range(DEPOSIT_INVOICE_SUFFIX_ATTEMPTS):
                suffix = secrets.randbelow(999999) + 1
                exact = (base + (Decimal(suffix) / Decimal(1000000))).quantize(Decimal("0.000001"))
                try:
                    async with conn.transaction():
                        row = await conn.fetchrow(
                            """INSERT INTO deposit_invoices(
                                 user_id, network, base_amount, exact_amount, deposit_address,
                                 status, expires_at, grace_until
                               ) VALUES($1,$2,$3,$4,$5,'open',$6,$7)
                               RETURNING invoice_id, exact_amount, deposit_address, expires_at, grace_until, network""",
                            int(user_id), network, base, exact, address, expires, grace_until,
                        )
                        return row
                except asyncpg.UniqueViolationError:
                    continue
    raise RuntimeError("Could not reserve a unique amount. Try again in a moment.")


def _observation_amount(found):
    if not found.get("ok"):
        return None
    return amount_from_raw_value(found["network"], found["value_raw"])


async def _register_txid(conn, txid, kind, record_id):
    inserted = await conn.fetchval(
        """INSERT INTO deposit_txid_registry(txid, kind, record_id)
           VALUES($1,$2,$3)
           ON CONFLICT (txid) DO NOTHING
           RETURNING txid""",
        normalize_txid(txid), kind, record_id,
    )
    return inserted is not None


async def _record_unmatched(conn, network, amount, txid, sender, chain_time, reason, invoice_id=None, user_id=None):
    record_id = await conn.fetchval(
        """INSERT INTO unmatched_deposits(
             kind, user_id, invoice_id, network, exact_amount, txid,
             sender_address, chain_timestamp, reason
           ) VALUES('unmatched',$1,$2,$3,$4,$5,$6,$7,$8)
           RETURNING record_id""",
        user_id, invoice_id, network, amount, normalize_txid(txid), sender or "", chain_time, reason,
    )
    if not await _register_txid(conn, txid, "unmatched", record_id):
        raise RuntimeError("txid already registered")
    return {
        "ok": True, "status": "unmatched", "record_id": record_id, "reason": reason,
        "invoice_id": invoice_id, "user_id": user_id, "exact_amount": str(amount),
        "sender": sender or "", "note": DEPOSIT_ATTRIBUTION_NOTE,
    }


async def vip_txid_reserved(conn, network, txid):
    """Return whether a TXID is already reserved by a VIP USDT order.

    The helper is tolerant of isolated deposit tests/maintenance contexts where
    the optional VIP schema has not been initialized yet.
    """
    exists = await conn.fetchval("SELECT to_regclass('public.vip_purchase_orders') IS NOT NULL")
    if not exists:
        return False
    return bool(await conn.fetchval(
        """SELECT 1 FROM vip_purchase_orders
           WHERE network=$1 AND LOWER(REPLACE(LOWER(txid),'0x',''))=$2
             AND status IN ('pending','approved') LIMIT 1""",
        str(network).upper(), normalize_txid(txid),
    ))


async def classify_and_record_deposit(network, txid, submitter_id=None):
    """Record a hash against the invoice it pays, or as unmatched. Never credits.

    Matching uses the chain timestamp and the invoice window, including invoices
    that are already closed. The recipient must be the address stored on that
    invoice. A second, different hash for an invoice that already has a payment
    is unmatched with reason invoice_already_has_payment.
    """
    network = str(network or "").upper()
    found = await fetch_usdt_transfer(network, txid)
    raw = normalize_txid(txid)
    if not found.get("ok"):
        return {"ok": False, "status": "not_accepted", "reason": found.get("reason") or "not a confirmed USDT transfer"}
    amount = _observation_amount(found)
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            # Shared lock with VIP payment approval prevents one TXID being used in both systems.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", raw)
            await refresh_deposit_invoice_windows(conn)
            vip_reused = await vip_txid_reserved(conn, network, raw)
            if vip_reused:
                return {"ok": False, "status": "not_accepted", "reason": "This transaction hash is already reserved for a VIP membership payment."}
            existing = await conn.fetchrow("SELECT kind, record_id FROM deposit_txid_registry WHERE txid=$1", raw)
            if existing:
                return {
                    "ok": True, "status": "duplicate", "kind": existing["kind"],
                    "record_id": existing["record_id"], "note": DEPOSIT_ATTRIBUTION_NOTE,
                }
            shown = amount if amount is not None else (
                Decimal(found["value_raw"]) / Decimal(10 ** (6 if network == "TRC20" else 18))
            )
            matches = []
            if amount is not None and found.get("chain_timestamp") is not None:
                # Lock every invoice of this amount so two hashes cannot both claim one.
                rows = await conn.fetch(
                    """SELECT * FROM deposit_invoices
                       WHERE network=$1 AND exact_amount=$2
                       ORDER BY invoice_id
                       FOR UPDATE""",
                    network, amount,
                )
                matches = [row for row in rows if invoice_window_contains(row, found["chain_timestamp"])]
            if len(matches) > 1:
                return await _record_unmatched(
                    conn, network, shown, raw, found.get("sender"), found.get("chain_timestamp"),
                    "ambiguous_invoice",
                )
            invoice = matches[0] if len(matches) == 1 else None
            if invoice and _recipient_matches(network, found.get("recipient"), invoice["deposit_address"]):
                stored = normalize_txid(invoice["txid"] or "")
                if stored and stored == raw:
                    return {
                        "ok": True, "status": invoice["status"], "invoice_id": invoice["invoice_id"],
                        "user_id": invoice["user_id"], "note": DEPOSIT_ATTRIBUTION_NOTE,
                    }
                if stored:
                    return await _record_unmatched(
                        conn, network, shown, raw, found.get("sender"), found.get("chain_timestamp"),
                        "invoice_already_has_payment", invoice["invoice_id"], invoice["user_id"],
                    )
                sender = found.get("sender") or ""
                chain_time = found["chain_timestamp"]
                if invoice["status"] == "open" and _chain_time(chain_time) <= _chain_time(invoice["expires_at"]):
                    claimed = await conn.fetchrow(
                        """UPDATE deposit_invoices
                           SET status='submitted', txid=$2, sender_address=$3, chain_timestamp=$4
                           WHERE invoice_id=$1 AND txid IS NULL
                           RETURNING invoice_id""",
                        invoice["invoice_id"], raw, sender, chain_time,
                    )
                    if not claimed:
                        return await _record_unmatched(
                            conn, network, shown, raw, sender, chain_time,
                            "invoice_already_has_payment", invoice["invoice_id"], invoice["user_id"],
                        )
                    proof_id = await conn.fetchval(
                        """INSERT INTO advertiser_transactions(
                             user_id, tx_type, amount, network, reference, note, invoice_id
                           ) VALUES($1,'deposit',$2,$3,$4,'Invoice deposit proof',$5)
                           RETURNING tx_id""",
                        invoice["user_id"], amount, network, raw, invoice["invoice_id"],
                    )
                    if not await _register_txid(conn, raw, "proof", proof_id):
                        raise RuntimeError("txid already registered")
                    return {
                        "ok": True, "status": "submitted", "invoice_id": invoice["invoice_id"],
                        "proof_id": proof_id, "user_id": invoice["user_id"],
                        "exact_amount": str(amount), "note": DEPOSIT_ATTRIBUTION_NOTE,
                    }
                claimed = await conn.fetchrow(
                    """UPDATE deposit_invoices
                       SET status='late_review', txid=$2, sender_address=$3, chain_timestamp=$4
                       WHERE invoice_id=$1 AND txid IS NULL
                       RETURNING invoice_id""",
                    invoice["invoice_id"], raw, sender, chain_time,
                )
                if not claimed:
                    return await _record_unmatched(
                        conn, network, shown, raw, sender, chain_time,
                        "invoice_already_has_payment", invoice["invoice_id"], invoice["user_id"],
                    )
                record_id = await conn.fetchval(
                    """INSERT INTO unmatched_deposits(
                         kind, user_id, invoice_id, network, exact_amount, txid,
                         sender_address, chain_timestamp, reason
                       ) VALUES('late_review',$1,$2,$3,$4,$5,$6,$7,'grace_window')
                       RETURNING record_id""",
                    invoice["user_id"], invoice["invoice_id"], network, amount, raw, sender, chain_time,
                )
                if not await _register_txid(conn, raw, "late_review", record_id):
                    raise RuntimeError("txid already registered")
                return {
                    "ok": True, "status": "late_review", "record_id": record_id,
                    "invoice_id": invoice["invoice_id"], "user_id": invoice["user_id"],
                    "exact_amount": str(amount), "sender": sender, "reason": "grace_window",
                    "note": DEPOSIT_ATTRIBUTION_NOTE,
                }
            try:
                current_address = await _deposit_address_for(network)
            except ValueError:
                current_address = ""
            # No invoice owns this chain time. Only a transfer to the address
            # configured now is recorded, which is the same rule old proofs use.
            if not _recipient_matches(network, found.get("recipient"), current_address):
                return {"ok": False, "status": "not_accepted", "reason": "recipient is not the deposit address"}
            return await _record_unmatched(
                conn, network, shown, raw, found.get("sender"), found.get("chain_timestamp"), "no_invoice",
            )


async def _credit_wallet(conn, user_id, amount, network, txid, invoice_id, note):
    proof = await conn.fetchrow(
        """SELECT tx_id, status FROM advertiser_transactions
           WHERE tx_type='deposit' AND LOWER(reference)=$1
           FOR UPDATE""",
        normalize_txid(txid),
    )
    if proof and proof["status"] == "approved":
        return proof["tx_id"]
    if proof:
        await conn.execute(
            """UPDATE advertiser_transactions
               SET status='approved', invoice_id=COALESCE(invoice_id,$2)
               WHERE tx_id=$1""",
            proof["tx_id"], invoice_id,
        )
        proof_id = proof["tx_id"]
    else:
        proof_id = await conn.fetchval(
            """INSERT INTO advertiser_transactions(
                 user_id, tx_type, amount, network, reference, status, note, invoice_id
               ) VALUES($1,'deposit',$2,$3,$4,'approved',$5,$6)
               RETURNING tx_id""",
            user_id, amount, network, normalize_txid(txid), note, invoice_id,
        )
    await conn.execute(
        """INSERT INTO advertiser_wallets(user_id, available) VALUES($1,$2)
           ON CONFLICT(user_id) DO UPDATE
           SET available=advertiser_wallets.available+EXCLUDED.available, updated_at=NOW()""",
        user_id, amount,
    )
    return proof_id


async def approve_pending_deposit(admin_id, proof_id):
    """Recheck the chain, then credit. Invoice proofs must match that user's window."""
    async with db_pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT * FROM advertiser_transactions
               WHERE tx_id=$1 AND tx_type='deposit' AND status='pending'""",
            int(proof_id),
        )
    if not row:
        return {"ok": False, "error": "Pending deposit not found"}
    invoice_address = None
    if row["invoice_id"]:
        async with db_pool.acquire() as conn:
            invoice_address = await conn.fetchval(
                "SELECT deposit_address FROM deposit_invoices WHERE invoice_id=$1", row["invoice_id"])
    # Invoice proofs are checked against the address saved on the invoice.
    # Proofs with no invoice still use the address configured now.
    found = await lookup_usdt_transfer(row["network"], row["reference"], invoice_address)
    if not found.get("ok"):
        return {"ok": False, "error": "Blockchain verification failed. No funds credited."}
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", normalize_txid(row["reference"]))
            vip_reused = await vip_txid_reserved(conn, row["network"], row["reference"])
            if vip_reused:
                return {"ok": False, "error": "This transaction hash is already reserved for a VIP membership payment."}
            current = await conn.fetchrow(
                """SELECT * FROM advertiser_transactions
                   WHERE tx_id=$1 AND tx_type='deposit' AND status='pending'
                   FOR UPDATE""",
                int(proof_id),
            )
            if not current:
                return {"ok": False, "error": "Already processed"}
            invoice = None
            if current["invoice_id"]:
                invoice = await conn.fetchrow(
                    "SELECT * FROM deposit_invoices WHERE invoice_id=$1 FOR UPDATE",
                    current["invoice_id"],
                )
                if not invoice or int(invoice["user_id"]) != int(current["user_id"]):
                    return {"ok": False, "error": "This invoice does not belong to that user"}
                if int(found["value_raw"]) != raw_value_for_amount(current["network"], invoice["exact_amount"]):
                    return {"ok": False, "error": "Blockchain verification failed. No funds credited."}
                if not invoice_window_contains(invoice, found.get("chain_timestamp")):
                    return {"ok": False, "error": "The payment is outside the invoice window"}
                amount = invoice["exact_amount"]
            else:
                if int(found["value_raw"]) != raw_value_for_amount(current["network"], current["amount"]):
                    return {"ok": False, "error": "Blockchain verification failed. No funds credited."}
                amount = current["amount"]
            proof = await _credit_wallet(
                conn, current["user_id"], amount, current["network"], current["reference"],
                current["invoice_id"], "Verified deposit",
            )
            if invoice:
                await conn.execute(
                    "UPDATE deposit_invoices SET status='approved' WHERE invoice_id=$1",
                    invoice["invoice_id"],
                )
            await conn.execute(
                """UPDATE unmatched_deposits SET status='credited'
                   WHERE LOWER(txid)=$1 AND status='pending'""",
                normalize_txid(current["reference"]),
            )
            await write_audit(conn, admin_id, "deposit_credit", "advertiser_transaction", proof, {
                "user_id": int(current["user_id"]),
                "amount": str(amount),
                "network": current["network"],
                "txid": normalize_txid(current["reference"]),
                "sender": found.get("sender") or "",
                "invoice_id": current["invoice_id"],
                "note": DEPOSIT_ATTRIBUTION_NOTE,
            })
    return {"ok": True, "amount": str(amount), "user_id": int(row["user_id"])}


async def credit_late_deposit(admin_id, record_id):
    """Credit a late payment only to the user who held that exact amount."""
    async with db_pool.acquire() as conn:
        record = await conn.fetchrow("SELECT * FROM unmatched_deposits WHERE record_id=$1", int(record_id))
    if not record or record["status"] != "pending":
        return {"ok": False, "error": "That review item is not waiting"}
    if record["kind"] != "late_review" or not record["invoice_id"] or not record["user_id"]:
        return {"ok": False, "error": "No invoice was issued to a user for this amount"}
    async with db_pool.acquire() as conn:
        invoice_address = await conn.fetchval(
            "SELECT deposit_address FROM deposit_invoices WHERE invoice_id=$1", record["invoice_id"])
    found = await lookup_usdt_transfer(record["network"], record["txid"], invoice_address)
    if not found.get("ok"):
        return {"ok": False, "error": "Blockchain verification failed. No funds credited."}
    async with db_pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", normalize_txid(record["txid"]))
            vip_reused = await vip_txid_reserved(conn, record["network"], record["txid"])
            if vip_reused:
                return {"ok": False, "error": "This transaction hash is already reserved for a VIP membership payment."}
            current = await conn.fetchrow(
                "SELECT * FROM unmatched_deposits WHERE record_id=$1 AND status='pending' FOR UPDATE",
                int(record_id),
            )
            if not current:
                return {"ok": False, "error": "Already processed"}
            invoice = await conn.fetchrow(
                "SELECT * FROM deposit_invoices WHERE invoice_id=$1 FOR UPDATE",
                current["invoice_id"],
            )
            if not invoice or int(invoice["user_id"]) != int(current["user_id"]):
                return {"ok": False, "error": "This invoice does not belong to that user"}
            if int(found["value_raw"]) != raw_value_for_amount(current["network"], invoice["exact_amount"]):
                return {"ok": False, "error": "Blockchain verification failed. No funds credited."}
            if not invoice_window_contains(invoice, found.get("chain_timestamp")):
                return {"ok": False, "error": "The payment is outside the invoice window"}
            proof = await _credit_wallet(
                conn, invoice["user_id"], invoice["exact_amount"], current["network"],
                current["txid"], invoice["invoice_id"], "Late deposit credited after review",
            )
            await conn.execute(
                "UPDATE deposit_invoices SET status='approved' WHERE invoice_id=$1",
                invoice["invoice_id"],
            )
            await conn.execute(
                "UPDATE unmatched_deposits SET status='credited' WHERE record_id=$1",
                current["record_id"],
            )
            await write_audit(conn, admin_id, "late_deposit_credit", "unmatched_deposit", current["record_id"], {
                "user_id": int(invoice["user_id"]),
                "amount": str(invoice["exact_amount"]),
                "network": current["network"],
                "txid": normalize_txid(current["txid"]),
                "sender": found.get("sender") or "",
                "invoice_id": invoice["invoice_id"],
                "note": DEPOSIT_ATTRIBUTION_NOTE,
            })
    return {"ok": True, "amount": str(invoice["exact_amount"]), "user_id": int(invoice["user_id"])}


async def list_deposit_reviews(limit=50):
    async with db_pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT record_id, kind, reason, user_id, invoice_id, network, exact_amount,
                      txid, sender_address, chain_timestamp, status, created_at
               FROM unmatched_deposits
               WHERE status='pending'
               ORDER BY record_id DESC
               LIMIT $1""",
            int(limit),
        )
    return rows


# START / LANGUAGE
@dp.message(CommandStart())
async def start(message: Message):
    args=(message.text or "").split()
    ref=None
    if len(args)>1 and args[1].startswith("ref_"):
        try: ref=int(args[1][4:])
        except ValueError: pass
    await register_user(message.from_user.id,ref)
    if await allowed(message):
        await message.answer(
            "Welcome to EarnWave! 🌍\nEarn points through available tasks and verified campaigns.\n"
            "Use 🌐 Language to choose your language.", reply_markup=keyboard)


@dp.message(lambda m:m.text=="🌐 Language")
async def language_menu(message: Message):
    if await allowed(message):
        await message.answer("Choose: /lang en | /lang bn | /lang hi | /lang ur | /lang ar | /lang es | /lang fr")


@dp.message(Command("lang"))
async def set_language(message: Message):
    if not await allowed(message): return
    p=(message.text or "").split()
    if len(p)!=2 or p[1] not in {"en","bn","hi","ur","ar","es","fr"}:
        await message.answer("Use: /lang en|bn|hi|ur|ar|es|fr"); return
    async with db_pool.acquire() as c:
        await c.execute("UPDATE users SET language=$1 WHERE user_id=$2",p[1],message.from_user.id)
    await message.answer("✅ Language preference saved. Some messages remain in English.")


# ADMIN
@dp.message(Command("admin"))
async def admin_panel(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        users=await c.fetchval("SELECT COUNT(*) FROM users")
        points=await c.fetchval("SELECT COALESCE(SUM(points),0) FROM users")
        camps=await c.fetchval("SELECT COUNT(*) FROM campaigns WHERE status='pending_payment'")
        deposits=await c.fetchval("SELECT COUNT(*) FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending'")
        funds=await c.fetchval("SELECT COALESCE(SUM(available),0) FROM advertiser_wallets")
    await message.answer(f"🛠 EARNWAVE ADMIN\nUsers: {users}\nUser points: {points}\nMinimum withdrawal: {await get_setting('min_withdraw',MIN_WITHDRAWAL)}\nPending campaigns: {camps}\nPending deposits: {deposits}\nAdvertiser available: {funds} USDT\n/helpadmin")


@dp.message(Command("helpadmin"))
async def helpadmin(message: Message):
    if not await is_admin(message.from_user.id): return
    await message.answer(
      "ADMIN:\n/users /addpoints ID AMOUNT /removepoints ID AMOUNT /ban ID /unban ID\n"
      "/addtask REWARD | TITLE /tasklist /deltask ID /submissions /approve ID /reject ID\n"
      "/withdrawals [pending|approved|paid|rejected] /approvewithdraw ID /rejectwithdraw ID /markpaid ID TXID\n"
      "/broadcast TEXT /setminwithdraw POINTS /setrefbonus POINTS\n"
      "ADVERTISER:\n/deposits /approvedeposit TX_ID /rejectdeposit TX_ID\n"
      "/depositreview /creditdeposit RECORD_ID\n"
      "/campaigns /approvecampaign ID /rejectcampaign ID\n"
      "/advertiserwithdrawals /approveadvwithdraw ID /markadvpaid ID TXID /rejectadvwithdraw ID\n"
      "/setdepositaddress NETWORK ADDRESS /setadvminwithdraw AMOUNT /setpointsrate RATE /setcampaigncommission PERCENT")


@dp.message(Command("users"))
async def admin_users(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT user_id,points,is_banned FROM users ORDER BY points DESC LIMIT 20")
    await message.answer("👥 USERS\n"+"\n".join(
        f"{r['user_id']} | {r['points']} | {'BANNED' if r['is_banned'] else 'ACTIVE'}" for r in rows) if rows else "No users.")


@dp.message(Command("addpoints"))
async def add_points(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        _,u,a=message.text.split(); u=int(u); a=int(a)
        if a<=0: raise ValueError
        async with db_pool.acquire() as c:
            async with c.transaction():
                try:
                    await apply_points(c, u, a, "admin", "admin_command", "addpoints", f"admin_bot:{message.chat.id}:{message.message_id}")
                except LookupError:
                    await message.answer("User not found."); return
        await message.answer(f"Added {a} points.")
    except (ValueError,AttributeError): await message.answer("Use: /addpoints ID AMOUNT")


@dp.message(Command("removepoints"))
async def remove_points(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        _,u,a=message.text.split(); u=int(u); a=int(a)
        if a<=0: raise ValueError
        async with db_pool.acquire() as c:
            async with c.transaction():
                user=await c.fetchrow("SELECT points FROM users WHERE user_id=$1 FOR UPDATE",u)
                if not user:
                    await message.answer("User not found."); return
                delta=min(a, int(user["points"]))
                if delta:
                    await apply_points(c, u, -delta, "admin", "admin_command", "removepoints", f"admin_bot:{message.chat.id}:{message.message_id}")
        await message.answer(f"Removed up to {a} points.")
    except (ValueError,AttributeError): await message.answer("Use: /removepoints ID AMOUNT")


@dp.message(Command("ban"))
async def ban_user(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        uid=int(message.text.split()[1])
        async with db_pool.acquire() as c: res=await c.execute("UPDATE users SET is_banned=TRUE WHERE user_id=$1",uid)
        await message.answer("User not found." if res=="UPDATE 0" else f"User {uid} banned.")
    except (ValueError,IndexError): await message.answer("Use: /ban ID")


@dp.message(Command("unban"))
async def unban_user(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        uid=int(message.text.split()[1])
        async with db_pool.acquire() as c: res=await c.execute("UPDATE users SET is_banned=FALSE WHERE user_id=$1",uid)
        await message.answer("User not found." if res=="UPDATE 0" else f"User {uid} unbanned.")
    except (ValueError,IndexError): await message.answer("Use: /unban ID")


# TASKS
@dp.message(Command("addtask"))
async def add_task(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        raw=message.text.split(maxsplit=1)[1]; reward,title=raw.split("|",1)
        reward=int(reward.strip()); title=title.strip()
        if reward<=0 or not title: raise ValueError
        async with db_pool.acquire() as c: tid=await c.fetchval("INSERT INTO tasks(title,reward) VALUES($1,$2) RETURNING task_id",title,reward)
        await message.answer(f"Task #{tid} added.")
    except (ValueError,IndexError): await message.answer("Use: /addtask 50 | Task title")


@dp.message(Command("tasklist"))
async def task_list(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c: rows=await c.fetch("SELECT task_id,title,reward,active FROM tasks WHERE title NOT ILIKE '%test%' ORDER BY task_id DESC")
    await message.answer("\n\n".join(f"#{r['task_id']} {r['title']} | {r['reward']} points | {'Active' if r['active'] else 'Deleted'}" for r in rows) or "No tasks.")


@dp.message(Command("deltask"))
async def delete_task(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        tid=int(message.text.split()[1])
        async with db_pool.acquire() as c: res=await c.execute("UPDATE tasks SET active=FALSE WHERE task_id=$1",tid)
        await message.answer("Task not found." if res=="UPDATE 0" else "Task deactivated.")
    except (ValueError,IndexError): await message.answer("Use: /deltask ID")


@dp.message(Command("submit"))
async def submit_task(message: Message):
    if not await allowed(message): return
    try:
        _,tid,proof=message.text.split(maxsplit=2); tid=int(tid)
        async with db_pool.acquire() as c:
            exists=await c.fetchval("SELECT 1 FROM tasks WHERE task_id=$1 AND active=TRUE",tid)
            if not exists: await message.answer("Task not found."); return
            sid=await c.fetchval("""INSERT INTO submissions(user_id,task_id,proof) VALUES($1,$2,$3)
              ON CONFLICT(user_id,task_id) WHERE status IN ('pending','approved') DO NOTHING RETURNING submission_id""",
              message.from_user.id,tid,proof)
        await message.answer(f"Submission received: #{sid}" if sid else "You already submitted this task.")
    except (ValueError,IndexError): await message.answer("Use: /submit TASK_ID PROOF")


@dp.message(Command("submissions"))
async def submissions(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT submission_id,user_id,task_id,proof FROM submissions WHERE status='pending' ORDER BY submission_id DESC LIMIT 20")
    await message.answer("\n\n".join(f"#{r['submission_id']} user {r['user_id']} task {r['task_id']}\n{r['proof'][:200]}" for r in rows) or "No pending submissions.")


@dp.message(Command("approve"))
async def approve_submission(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        sid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("""SELECT s.user_id,t.reward FROM submissions s JOIN tasks t USING(task_id)
                  WHERE s.submission_id=$1 AND s.status='pending' FOR UPDATE OF s""",sid)
                if r:
                    await c.execute("UPDATE submissions SET status='approved' WHERE submission_id=$1",sid)
                    await apply_points(c, r["user_id"], r["reward"], "task", "submission", str(sid), f"task_approve:{sid}")
        if not r: await message.answer("Pending submission not found."); return
        await message.answer("Approved and points credited.")
        try: await bot.send_message(r["user_id"],f"Task approved: +{r['reward']} points.")
        except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /approve ID")


@dp.message(Command("reject"))
async def reject_submission(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        sid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            r=await c.fetchrow("UPDATE submissions SET status='rejected' WHERE submission_id=$1 AND status='pending' RETURNING user_id",sid)
        await message.answer("Rejected." if r else "Pending submission not found.")
        if r:
            try: await bot.send_message(r["user_id"],"Your task submission was rejected.")
            except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /reject ID")


# USER WITHDRAWALS
@dp.message(Command("withdraw"))
async def create_withdrawal(message: Message):
    if not await allowed(message): return
    try:
        _,amount_text,network,wallet=message.text.split(maxsplit=3)
        amount=int(amount_text); network=network.upper()
        if amount<=0 or network not in {"TRC20","BEP20"} or not valid_wallet(network,wallet):
            raise ValueError
        minimum=int(await get_setting("min_withdraw",MIN_WITHDRAWAL))
        if minimum < 5000:
            minimum=5000
        if amount<minimum:
            await message.answer(f"Minimum withdrawal is {minimum} points (${minimum/1000:.2f} USDT)."); return
        uid=message.from_user.id
        async with db_pool.acquire() as c:
            async with c.transaction():
                user=await c.fetchrow("SELECT points FROM users WHERE user_id=$1 FOR UPDATE",uid)
                pending=await c.fetchval("SELECT withdrawal_id FROM withdrawals WHERE user_id=$1 AND status IN ('pending','approved') LIMIT 1",uid)
                if pending:
                    await message.answer("You already have a withdrawal request being processed."); return
                if not user or user["points"]<amount:
                    await message.answer("Insufficient points."); return
                wid=await c.fetchval("INSERT INTO withdrawals(user_id,amount,wallet) VALUES($1,$2,$3) RETURNING withdrawal_id",uid,amount,f"{network}|{wallet}")
                await apply_points(c, uid, -amount, "withdraw_hold", "withdrawal", str(wid), f"withdraw_hold:{wid}")
        await message.answer(f"Withdrawal request #{wid} submitted.\n{amount} points = ${amount/1000:.2f} USDT.\nAdmin processes payment manually.")
    except (ValueError,IndexError): await message.answer("Use: /withdraw AMOUNT TRC20|BEP20 WALLET_ADDRESS")


@dp.message(Command("withdrawals"))
async def pending_withdrawals(message: Message):
    if not await is_admin(message.from_user.id): return
    parts=message.text.split(maxsplit=1); status=parts[1].lower() if len(parts)>1 else "all"
    if status not in {"all","pending","approved","paid","rejected"}:
        await message.answer("Use: /withdrawals [pending|approved|paid|rejected]"); return
    async with db_pool.acquire() as c:
        if status=="all":
            rows=await c.fetch("SELECT * FROM withdrawals ORDER BY withdrawal_id DESC LIMIT 30")
        else: rows=await c.fetch("SELECT * FROM withdrawals WHERE status=$1 ORDER BY withdrawal_id DESC LIMIT 30",status)
    out=[]
    for r in rows:
        net,_,*rest=r["wallet"].partition("|")
        wallet=rest[0] if rest else net
        network=net if rest else "legacy"
        out.append(f"#{r['withdrawal_id']} user {r['user_id']} | {r['amount']} pts (${r['amount']/1000:.2f})\n{network} {wallet}\n{r['status']} | TXID: {r['txid'] or '-'}")
    await message.answer("\n\n".join(out) or "No withdrawals.")


@dp.message(Command("approvewithdraw"))
async def approve_withdrawal(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        wid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("UPDATE withdrawals SET status='approved' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount,wallet",wid)
                if r:
                    await write_audit(c,message.from_user.id,"approve_withdrawal","withdrawal",wid,{"user_id":int(r["user_id"]),"points":int(r["amount"]),"wallet":r["wallet"]})
        if not r: await message.answer("Pending request not found."); return
        await message.answer(f"Approved. Send ${r['amount']/1000:.2f} manually, then /markpaid {wid} TXID")
        try: await bot.send_message(r["user_id"],f"Withdrawal #{wid} approved; payment is being processed.")
        except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /approvewithdraw ID")


@dp.message(Command("markpaid"))
async def mark_paid(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        _,wid,txid=message.text.split(maxsplit=2); wid=int(wid)
        if not valid_txid(txid): raise ValueError
        txid=txid.lower().removeprefix("0x")
        try:
            async with db_pool.acquire() as c:
                async with c.transaction():
                    used = await c.fetchval(
                        """SELECT 1 FROM withdrawals WHERE LOWER(txid)=LOWER($1)
                           UNION ALL
                           SELECT 1 FROM advertiser_withdrawals WHERE LOWER(txid)=LOWER($1)
                           LIMIT 1""", txid)
                    if used:
                        await message.answer("This payout TXID has already been used.")
                        return
                    r=await c.fetchrow(
                        "UPDATE withdrawals SET status='paid',txid=$2 WHERE withdrawal_id=$1 AND status='approved' RETURNING user_id,amount",
                        wid,txid)
                    if r:
                        await write_audit(c,message.from_user.id,"mark_withdrawal_paid","withdrawal",wid,
                            {"user_id":int(r["user_id"]),"points":int(r["amount"]),"txid":txid})
        except asyncpg.UniqueViolationError:
            await message.answer("This payout TXID has already been used.")
            return
        if not r: await message.answer("Approved withdrawal not found or already processed."); return
        await message.answer(f"Withdrawal #{wid} marked paid. TXID: {txid}")
        try: await bot.send_message(r["user_id"],f"Withdrawal paid: ${r['amount']/1000:.2f} USDT\nTXID: {txid}")
        except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /markpaid ID 64_CHARACTER_TXID")


@dp.message(Command("mywithdrawals"))
async def my_withdrawals(message: Message):
    if not await allowed(message): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT withdrawal_id,amount,wallet,status,txid FROM withdrawals WHERE user_id=$1 ORDER BY withdrawal_id DESC LIMIT 10",message.from_user.id)
    await message.answer("\n\n".join(f"#{r['withdrawal_id']} ${r['amount']/1000:.2f} | {r['status']}\nTXID: {r['txid'] or '-'}" for r in rows) or "No withdrawal history.")


@dp.message(Command("rejectwithdraw"))
async def reject_withdrawal(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        wid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("UPDATE withdrawals SET status='rejected',reviewed_by=$2,reviewed_at=NOW(),rejection_reason='Rejected by admin' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid,message.from_user.id)
                if r:
                    await apply_points(c, r["user_id"], r["amount"], "withdraw_refund", "withdrawal", str(wid), f"withdraw_refund:{wid}")
                    await write_audit(c,message.from_user.id,"reject_withdrawal_refund","withdrawal",wid,{"user_id":int(r["user_id"]),"refund_points":int(r["amount"]),"reason":"Rejected by admin"})
        await message.answer("Rejected and points refunded." if r else "Pending request not found.")
    except (ValueError,IndexError): await message.answer("Use: /rejectwithdraw ID")


# REFERRALS / SETTINGS / BROADCAST
@dp.message(Command("referral"))
async def referral(message: Message):
    if not await allowed(message): return
    me=await bot.get_me()
    async with db_pool.acquire() as c: count=await c.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1",message.from_user.id)
    bonus=await get_setting("referral_bonus",REFERRAL_BONUS)
    await message.answer(f"Referrals: {count}\nBonus: {bonus} points\nhttps://t.me/{me.username}?start=ref_{message.from_user.id}")


@dp.message(Command("setminwithdraw"))
async def set_min_withdraw(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        amount=int(message.text.split()[1])
        if amount<5000: raise ValueError
        await set_setting("min_withdraw",amount)
        await message.answer(f"Minimum withdrawal set to {amount} points.")
    except (ValueError,IndexError): await message.answer("Use: /setminwithdraw AMOUNT (minimum 5000)")


@dp.message(Command("setrefbonus"))
async def set_ref_bonus(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        n=int(message.text.split()[1])
        if n<0: raise ValueError
        await set_setting("referral_bonus",n); await message.answer("Referral bonus updated.")
    except (ValueError,IndexError): await message.answer("Use: /setrefbonus AMOUNT")


@dp.message(Command("broadcast"))
async def broadcast(message: Message):
    if not await is_admin(message.from_user.id): return
    body=message.text.partition(" ")[2].strip()
    if not body: await message.answer("Use: /broadcast MESSAGE"); return
    async with db_pool.acquire() as c: users=await c.fetch("SELECT user_id FROM users WHERE is_banned=FALSE")
    sent=failed=0
    for u in users:
        try: await bot.send_message(u["user_id"],body); sent+=1
        except Exception: failed+=1
        await asyncio.sleep(0.04)
    await message.answer(f"Broadcast done. Sent: {sent}; failed: {failed}")


# ADVERTISER WALLET / DEPOSITS
@dp.message(lambda m:m.text in ("👛 Wallet","/wallet"))
async def wallet_menu(message: Message):
    if not await allowed(message): return
    w=await ensure_wallet(message.from_user.id)
    await message.answer(f"👛 ADVERTISER WALLET\nAvailable: {w['available']} USDT\nReserved: {w['reserved']} USDT\n/deposit\n/advwithdraw AMOUNT NETWORK WALLET\n/transactions")


@dp.message(Command("deposit"))
async def deposit(message: Message):
    if not await allowed(message): return
    await ensure_wallet(message.from_user.id)
    a=await get_setting("deposit_address_TRC20",USDT_TRC20_ADDRESS)
    b=await get_setting("deposit_address_BEP20",USDT_BEP20_ADDRESS)
    await message.answer(
        f"USDT DEPOSIT\nTRC20: {a or 'Not configured'}\nBEP20: {b or 'Not configured'}\n"
        "Reserve an exact amount first:\n/depositinvoice AMOUNT TRC20|BEP20\n"
        "Then send that exact amount and submit:\n/depositproof TRC20|BEP20 TXID\n"
        + DEPOSIT_ATTRIBUTION_NOTE
    )


@dp.message(Command("depositinvoice"))
async def deposit_invoice_command(message: Message):
    if not await allowed(message): return
    try:
        _, amount_text, network = message.text.split(maxsplit=2)
        row = await create_deposit_invoice(message.from_user.id, network, parse_usdt(amount_text))
        await message.answer(
            f"Send exactly {row['exact_amount']} USDT on {row['network']} to:\n{row['deposit_address']}\n"
            f"This amount is yours until {row['expires_at'].strftime('%Y-%m-%d %H:%M UTC')}.\n"
            f"{DEPOSIT_ATTRIBUTION_NOTE}\n"
            f"Then send /depositproof {row['network']} TXID"
        )
    except (ValueError, IndexError):
        await message.answer("Use: /depositinvoice AMOUNT TRC20|BEP20")
    except Exception as exc:
        print("Deposit invoice error:", repr(exc))
        await message.answer("Could not reserve an amount. Check the deposit address and try again.")


@dp.message(Command("depositproof"))
async def deposit_proof(message: Message):
    if not await allowed(message): return
    try:
        parts = message.text.split()
        if len(parts) == 3:
            _, network, txid = parts
        elif len(parts) == 4:
            _, _amount, network, txid = parts
        else:
            raise ValueError
        network = network.upper()
        if network not in {"TRC20", "BEP20"} or not valid_txid(txid):
            raise ValueError
        result = await classify_and_record_deposit(network, txid, message.from_user.id)
        if not result.get("ok"):
            await message.answer(result.get("reason") or "That transaction was not accepted.")
            return
        status = result["status"]
        if status == "duplicate":
            await message.answer("This TXID has already been submitted.")
            return
        if status == "submitted":
            await message.answer(f"Deposit proof #{result['proof_id']} submitted for {result['exact_amount']} USDT. An admin will check it on chain.\n{DEPOSIT_ATTRIBUTION_NOTE}")
        elif status == "late_review":
            await message.answer(f"This payment matches an expired amount and is waiting for review. It was not lost.\n{DEPOSIT_ATTRIBUTION_NOTE}")
        else:
            await message.answer(f"This payment does not match an open amount. It is saved for an admin to review. It was not lost.\n{DEPOSIT_ATTRIBUTION_NOTE}")
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, f"Deposit {status}: user {result.get('user_id') or message.from_user.id}, {network}, TXID {normalize_txid(txid)}. /depositreview")
            except Exception:
                pass
    except (ValueError, IndexError):
        await message.answer("Use: /depositproof TRC20|BEP20 TXID")


@dp.message(Command("transactions"))
async def transactions(message: Message):
    if not await allowed(message): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT tx_id,tx_type,amount,network,status FROM advertiser_transactions WHERE user_id=$1 ORDER BY tx_id DESC LIMIT 15",message.from_user.id)
    await message.answer("\n".join(f"#{r['tx_id']} {r['tx_type']} {r['amount']} {r['network'] or ''} {r['status']}" for r in rows) or "No transactions.")


@dp.message(Command("deposits"))
async def deposits(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT tx_id,user_id,amount,network,reference FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending' ORDER BY tx_id DESC LIMIT 20")
    await message.answer("\n\n".join(f"#{r['tx_id']} user {r['user_id']} {r['amount']} {r['network']}\n{r['reference']}" for r in rows) or "No pending deposits.")


@dp.message(Command("approvedeposit"))
async def approve_deposit(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        tid=int(message.text.split()[1])
        result = await approve_pending_deposit(message.from_user.id, tid)
        if not result.get("ok"):
            await message.answer(result.get("error") or "No funds credited.")
            return
        await message.answer(f"Deposit #{tid} verified; {result['amount']} USDT credited.\n{DEPOSIT_ATTRIBUTION_NOTE}")
        try: await bot.send_message(result["user_id"], f"Deposit verified: {result['amount']} USDT credited.")
        except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /approvedeposit TX_ID")
    except Exception as e:
        print("Deposit approval error:",repr(e)); await message.answer("Verification error; no credit made.")


@dp.message(Command("depositreview"))
async def deposit_review(message: Message):
    if not await is_admin(message.from_user.id): return
    rows = await list_deposit_reviews()
    if not rows:
        await message.answer("No late or unmatched deposits.\n" + DEPOSIT_ATTRIBUTION_NOTE)
        return
    lines = [DEPOSIT_ATTRIBUTION_NOTE]
    for row in rows:
        lines.append(
            f"#{row['record_id']} {row['kind']} {row['exact_amount']} {row['network']}\n"
            f"user {row['user_id'] or '-'} invoice {row['invoice_id'] or '-'}\n"
            f"from {row['sender_address'] or '-'}\n{row['txid']}"
        )
    lines.append("Credit a late match with /creditdeposit RECORD_ID")
    await message.answer("\n\n".join(lines))


@dp.message(Command("creditdeposit"))
async def credit_deposit_command(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        record_id = int(message.text.split()[1])
        result = await credit_late_deposit(message.from_user.id, record_id)
        if not result.get("ok"):
            await message.answer(result.get("error") or "No funds credited.")
            return
        await message.answer(f"Credited {result['amount']} USDT to user {result['user_id']}.\n{DEPOSIT_ATTRIBUTION_NOTE}")
        try: await bot.send_message(result["user_id"], f"Deposit verified: {result['amount']} USDT credited.")
        except Exception: pass
    except (ValueError, IndexError):
        await message.answer("Use: /creditdeposit RECORD_ID")
    except Exception as exc:
        print("Late deposit credit error:", repr(exc))
        await message.answer("Verification error; no credit made.")


@dp.message(Command("rejectdeposit"))
async def reject_deposit(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        tid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            r=await c.fetchrow("UPDATE advertiser_transactions SET status='rejected' WHERE tx_id=$1 AND tx_type='deposit' AND status='pending' RETURNING user_id",tid)
        await message.answer("Deposit rejected." if r else "Pending deposit not found.")
    except (ValueError,IndexError): await message.answer("Use: /rejectdeposit ID")


@dp.message(Command("setdepositaddress"))
async def set_deposit_address(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        _,network,address=message.text.split(maxsplit=2); network=network.upper()
        if not valid_wallet(network,address): raise ValueError
        await set_setting("deposit_address_"+network,address)
        await message.answer(f"{network} deposit address saved.")
    except (ValueError,IndexError): await message.answer("Use: /setdepositaddress TRC20|BEP20 ADDRESS")


# ADVERTISER WITHDRAWALS
@dp.message(Command("advwithdraw"))
async def adv_withdraw(message: Message):
    if not await allowed(message): return
    try:
        _,amt,network,wallet=message.text.split(maxsplit=3)
        amount=parse_usdt(amt); network=network.upper()
        if network not in {"TRC20","BEP20"} or not valid_wallet(network,wallet): raise ValueError
        minimum=Decimal(str(await get_setting("adv_min_withdraw","5")))
        if amount<minimum: await message.answer(f"Minimum advertiser withdrawal: {minimum} USDT."); return
        uid=message.from_user.id
        async with db_pool.acquire() as c:
            async with c.transaction():
                w=await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
                if not w or w["available"]<amount: await message.answer("Insufficient available balance."); return
                await c.execute("UPDATE advertiser_wallets SET available=available-$1,updated_at=NOW() WHERE user_id=$2",amount,uid)
                wid=await c.fetchval("INSERT INTO advertiser_withdrawals(user_id,amount,network,wallet) VALUES($1,$2,$3,$4) RETURNING withdrawal_id",uid,amount,network,wallet)
                await c.execute("INSERT INTO advertiser_transactions(user_id,tx_type,amount,network,reference,status,note) VALUES($1,'withdrawal',$2,$3,$4,'pending',$5)",uid,amount,network,wallet,f"Withdrawal request #{wid}")
        await message.answer(f"Advertiser withdrawal #{wid} submitted. Admin pays manually after review.")
    except (ValueError,IndexError): await message.answer("Use: /advwithdraw AMOUNT TRC20|BEP20 WALLET")


@dp.message(Command("advertiserwithdrawals"))
async def adv_withdrawals(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT * FROM advertiser_withdrawals WHERE status IN ('pending','approved') ORDER BY withdrawal_id DESC LIMIT 30")
    await message.answer("\n\n".join(f"#{r['withdrawal_id']} user {r['user_id']} {r['amount']} {r['network']}\n{r['wallet']} | {r['status']} | TXID {r['txid'] or '-'}" for r in rows) or "No advertiser withdrawals.")


@dp.message(Command("approveadvwithdraw"))
async def approve_advwithdraw(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        wid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='approved' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id",wid)
                if r: await c.execute("UPDATE advertiser_transactions SET status='approved' WHERE note=$1 AND status='pending'",f"Withdrawal request #{wid}")
        await message.answer(f"Approved. Send payment manually, then /markadvpaid {wid} TXID." if r else "Pending request not found.")
    except (ValueError,IndexError): await message.answer("Use: /approveadvwithdraw ID")


@dp.message(Command("markadvpaid"))
async def mark_advpaid(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        _,wid,txid=message.text.split(maxsplit=2); wid=int(wid)
        if not valid_txid(txid): raise ValueError
        txid=txid.lower().removeprefix("0x")
        try:
            async with db_pool.acquire() as c:
                async with c.transaction():
                    used = await c.fetchval(
                        """SELECT 1 FROM withdrawals WHERE LOWER(txid)=LOWER($1)
                           UNION ALL
                           SELECT 1 FROM advertiser_withdrawals WHERE LOWER(txid)=LOWER($1)
                           LIMIT 1""", txid)
                    if used:
                        await message.answer("This payout TXID has already been used.")
                        return
                    r=await c.fetchrow(
                        "UPDATE advertiser_withdrawals SET status='paid',txid=$2 WHERE withdrawal_id=$1 AND status='approved' RETURNING user_id,amount",
                        wid,txid)
                    if r:
                        await c.execute("UPDATE advertiser_transactions SET status='paid' WHERE note=$1 AND status='approved'",f"Withdrawal request #{wid}")
                        await write_audit(c,message.from_user.id,"mark_advertiser_withdrawal_paid","advertiser_withdrawal",wid,
                            {"user_id":int(r["user_id"]),"amount_usdt":str(r["amount"]),"txid":txid})
        except asyncpg.UniqueViolationError:
            await message.answer("This payout TXID has already been used.")
            return
        if not r: await message.answer("Approved advertiser withdrawal not found or already processed."); return
        await message.answer(f"Advertiser withdrawal #{wid} marked paid.")
        try: await bot.send_message(r["user_id"],f"Advertiser withdrawal paid: {r['amount']} USDT. TXID: {txid}")
        except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /markadvpaid ID TXID")


@dp.message(Command("rejectadvwithdraw"))
async def reject_advwithdraw(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        wid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='rejected' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid)
                if r:
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,updated_at=NOW() WHERE user_id=$2",r["amount"],r["user_id"])
                    await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE note=$1",f"Withdrawal request #{wid}")
        await message.answer("Rejected; funds returned." if r else "Pending withdrawal not found.")
    except (ValueError,IndexError): await message.answer("Use: /rejectadvwithdraw ID")


@dp.message(Command("setcampaigncommission"))
async def set_campaign_commission(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        value=Decimal(message.text.split()[1])
        if not value.is_finite() or value<0 or value>50 or value.as_tuple().exponent < -4: raise ValueError
        await set_setting("campaign_commission_percent",str(value))
        await message.answer(f"Campaign commission set to {value}% for new campaigns. Existing campaigns keep their saved rate.")
    except (ValueError,IndexError):
        await message.answer("Use: /setcampaigncommission 20 (0–50%)")


@dp.message(Command("setadvminwithdraw"))
async def set_adv_min(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        amount=parse_usdt(message.text.split()[1]); await set_setting("adv_min_withdraw",str(amount))
        await message.answer(f"Minimum advertiser withdrawal: {amount} USDT.")
    except (ValueError,IndexError): await message.answer("Use: /setadvminwithdraw AMOUNT")


# CAMPAIGNS
@dp.message(lambda m:m.text in ("📢 Advertise","/advertise"))
async def advertise_menu(message: Message):
    if await allowed(message):
        await message.answer("Create: /createcampaign TITLE | https://t.me/channel | TARGET | REWARD_PER_JOIN_USDT\n"
                             "Campaign budget is reserved until spent or refunded.")


async def get_public_chat(link):
    if not link.startswith("https://t.me/") or link.startswith("https://t.me/+"):
        raise ValueError("Use a public Telegram channel link")
    username=link.rstrip("/").split("/")[-1].split("?")[0]
    if not username or username.startswith("+"): raise ValueError("Invalid link")
    chat=await bot.get_chat("@"+username)
    if chat.type != "channel": raise ValueError("Not a public channel")
    me=await bot.get_me()
    member=await bot.get_chat_member(chat.id,me.id)
    if member.status not in ("administrator","creator"): raise ValueError("Bot must be admin")
    return chat


@dp.message(Command("createcampaign"))
async def create_campaign(message: Message):
    if not await allowed(message): return
    try:
        parts=[x.strip() for x in message.text.split(maxsplit=1)[1].split("|")]
        if len(parts)!=4: raise ValueError
        title,link,target_s,reward_s=parts
        target=int(target_s); reward=parse_usdt(reward_s)
        if not title or target<1 or target>100000: raise ValueError
        if reward < Decimal("0.01"):
            await message.answer("Reward per join must be at least 0.01 USDT (10 points)."); return
        try:
            usdt_to_points_exact(reward)
        except ValueError:
            await message.answer("Reward per join must use 0.001 USDT increments so the points amount is exact."); return
        prohibited=content_policy.disallowed_reason(title,link)
        if prohibited:
            await message.answer("This campaign appears to involve prohibited "+prohibited+" content.")
            return
        chat=await get_public_chat(link)
        commission_rate=Decimal(str(await get_setting("campaign_commission_percent","20")))
        gross_budget,reward_pool,commission=campaign_budget_breakdown(reward,target,commission_rate)
        if gross_budget<1: await message.answer("Minimum total campaign budget is 1 USDT."); return
        uid=message.from_user.id
        async with db_pool.acquire() as c:
            async with c.transaction():
                w=await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
                if not w or w["available"]<gross_budget: await message.answer(f"Insufficient funds. Required: {gross_budget} USDT."); return
                await c.execute("UPDATE advertiser_wallets SET available=available-$1,reserved=reserved+$1,updated_at=NOW() WHERE user_id=$2",gross_budget,uid)
                cid=await c.fetchval("""INSERT INTO campaigns(
                    advertiser_id,title,channel_link,target_members,reward_per_join,total_budget,
                    gross_budget,commission_amount,commission_rate,chat_id,status,is_test,budget_reserved
                  ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'pending_payment',FALSE,TRUE) RETURNING campaign_id""",
                  uid,title,link,target,reward,reward_pool,gross_budget,commission,commission_rate,str(chat.id))
                await record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_available",-gross_budget,"created")
                await record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_reserved",gross_budget,"created")
        await message.answer(
            f"Campaign #{cid} created. Total charge: {gross_budget:.8f} USDT "
            f"(commission {commission_rate}%: {commission:.8f}; user reward pool: {reward_pool:.8f}). "
            "The full amount is reserved pending admin approval."
        )
        for aid in ADMIN_IDS:
            try: await bot.send_message(aid,f"Campaign #{cid}: {title}\nAdvertiser {uid}\nTotal charge {gross_budget}\nCommission {commission}\nReward pool {reward_pool}\n{link}\n/campaigns")
            except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /createcampaign TITLE | https://t.me/channel | TARGET | REWARD")
    except Exception as e:
        print("Create campaign error:",repr(e)); await message.answer("Could not validate channel. Check public link and bot admin rights.")


@dp.message(Command("testcampaign"))
async def test_campaign(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        link=message.text.split(maxsplit=1)[1].strip()
        chat=await get_public_chat(link)
        async with db_pool.acquire() as c:
            cid=await c.fetchval("""INSERT INTO campaigns(advertiser_id,title,channel_link,target_members,reward_per_join,total_budget,chat_id,status,is_test,budget_reserved)
              VALUES($1,$2,$3,5,0,0,$4,'active',TRUE,FALSE) RETURNING campaign_id""",
              message.from_user.id,"TEST: "+chat.title,link,str(chat.id))
        await message.answer(f"Test campaign #{cid} created. Membership verification only; no redeemable points are awarded.\n/joincampaign {cid}")
    except (ValueError,IndexError): await message.answer("Use: /testcampaign https://t.me/ChannelName")
    except Exception as e:
        print("Test campaign error:",repr(e)); await message.answer("Could not create test campaign; check bot admin rights.")


@dp.message(Command("mycampaigns"))
async def my_campaigns(message: Message):
    if not await allowed(message): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT campaign_id,title,target_members,verified_joins,total_budget,spent,status FROM campaigns WHERE advertiser_id=$1 ORDER BY campaign_id DESC LIMIT 20",message.from_user.id)
    await message.answer("\n\n".join(f"#{r['campaign_id']} {r['title']}\n{r['status']} {r['verified_joins']}/{r['target_members']}\nSpent {r['spent']}/{r['total_budget']} USDT" for r in rows) or "No campaigns.")


@dp.message(Command("campaigns"))
async def campaigns(message: Message):
    if not await is_admin(message.from_user.id): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT campaign_id,advertiser_id,title,channel_link,target_members,verified_joins,reward_per_join,total_budget,status FROM campaigns WHERE status IN ('pending_payment','pending_review','active') ORDER BY campaign_id DESC LIMIT 25")
    await message.answer("\n\n".join(f"#{r['campaign_id']} user {r['advertiser_id']} {r['title']}\n{r['channel_link']}\n{r['verified_joins']}/{r['target_members']} reward {r['reward_per_join']} budget {r['total_budget']} status {r['status']}\n/approvecampaign {r['campaign_id']} | /rejectcampaign {r['campaign_id']}" for r in rows) or "No campaigns.")


@dp.message(Command("approvecampaign"))
async def approve_campaign(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        cid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow(
                    """SELECT campaign_id,advertiser_id,title,total_budget,commission_amount,budget_reserved
                       FROM campaigns WHERE campaign_id=$1 AND status='pending_payment' AND is_test=FALSE FOR UPDATE""",cid)
                if r:
                    fee=Decimal(r["commission_amount"] or 0)
                    if r["budget_reserved"] and fee>0:
                        wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not wallet or wallet["reserved"] < r["total_budget"] + fee:
                            raise RuntimeError("Reserved balance does not cover commission and reward pool.")
                        await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",fee,r["advertiser_id"])
                        await record_campaign_finance(c,cid,r["advertiser_id"],"commission_recognized","advertiser_reserved",-fee,"approved")
                        await record_campaign_finance(c,cid,r["advertiser_id"],"commission_recognized","platform_commission_revenue",fee,"approved")
                    await c.execute("UPDATE campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1",cid)
        await message.answer("Campaign approved and active." if r else "Pending campaign not found.")
        if r:
            try: await bot.send_message(r["advertiser_id"],f"Campaign #{cid} ({r['title']}) approved.")
            except Exception: pass
    except (ValueError,IndexError): await message.answer("Use: /approvecampaign ID")


@dp.message(Command("rejectcampaign"))
async def reject_campaign(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        cid=int(message.text.split()[1])
        async with db_pool.acquire() as c:
            async with c.transaction():
                r=await c.fetchrow("SELECT advertiser_id,total_budget,gross_budget,budget_reserved FROM campaigns WHERE campaign_id=$1 AND status IN ('pending_payment','pending_review') FOR UPDATE",cid)
                if r:
                    refund=Decimal(r["gross_budget"] or r["total_budget"])
                    await c.execute("UPDATE campaigns SET status='rejected',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",cid)
                    if r["budget_reserved"]:
                        w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not w or w["reserved"]<refund:
                            raise RuntimeError("Reserved wallet balance mismatch; manual reconciliation required")
                        await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",refund,r["advertiser_id"])
                        await record_campaign_finance(c,cid,r["advertiser_id"],"campaign_refund","advertiser_reserved",-refund,"rejected")
                        await record_campaign_finance(c,cid,r["advertiser_id"],"campaign_refund","advertiser_available",refund,"rejected")
        await message.answer("Campaign rejected and budget refunded." if r else "Campaign not found.")
    except (ValueError,IndexError): await message.answer("Use: /rejectcampaign ID")
    except Exception as e: print("Reject campaign error:",repr(e)); await message.answer("Refund stopped due to a wallet accounting mismatch. Contact support.")


@dp.message(Command("joincampaign"))
async def join_campaign(message: Message):
    if not await allowed(message): return
    try:
        cid=int(message.text.split()[1]); uid=message.from_user.id
        async with db_pool.acquire() as c:
            camp=await c.fetchrow("""SELECT campaign_id,title,channel_link,chat_id,advertiser_id,
              target_members,verified_joins FROM campaigns
              WHERE campaign_id=$1 AND status='active' AND is_test=FALSE""",cid)
            user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1",uid)
        if not camp: await message.answer("Campaign not found or inactive."); return
        if camp["verified_joins"]>=camp["target_members"]: await message.answer("Campaign target reached."); return
        if int(camp["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
            await message.answer("The advertiser and their referrals cannot earn from this campaign."); return
        try:
            member=await bot.get_chat_member(camp["chat_id"],uid)
            already_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
        except Exception as e:
            print("Campaign pre-join membership check failed:",repr(e))
            await message.answer("Could not check your previous membership. Try again later."); return
        if already_member:
            await message.answer("This channel membership existed before your campaign request, so it is not eligible for a reward."); return
        async with db_pool.acquire() as c:
            async with c.transaction():
                current=await c.fetchrow("SELECT status FROM campaigns WHERE campaign_id=$1 AND status='active' FOR UPDATE",cid)
                if not current: await message.answer("Campaign is no longer active."); return
                await c.execute("""INSERT INTO campaign_joins(campaign_id,user_id,preexisting_member)
                  VALUES($1,$2,FALSE) ON CONFLICT DO NOTHING""",cid,uid)
                status=await c.fetchval("SELECT status FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
        if status=="approved": await message.answer("Already verified."); return
        if status=="rejected": await message.answer("Previous request rejected."); return
        await message.answer(f"{camp['title']}\nJoin: {camp['channel_link']}\nThen use /verifycampaign {cid}")
    except (ValueError,IndexError): await message.answer("Use: /joincampaign ID")


@dp.message(Command("verifycampaign"))
async def verify_campaign(message: Message):
    if not await allowed(message): return
    try:
        cid=int(message.text.split()[1]); uid=message.from_user.id
        async with db_pool.acquire() as c:
            camp=await c.fetchrow("SELECT chat_id,advertiser_id FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE",cid)
            join=await c.fetchrow("SELECT status,preexisting_member FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
            user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1",uid)
        if not camp or not join: await message.answer("Campaign/join request not found."); return
        if int(camp["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
            await message.answer("The advertiser and their referrals cannot earn from this campaign."); return
        if join["preexisting_member"]:
            await message.answer("This membership predates the campaign request and is not eligible."); return
        if join["status"]=="approved": await message.answer("Already rewarded."); return
        if join["status"]!="pending": await message.answer("Join request is not pending."); return
        try:
            member=await bot.get_chat_member(camp["chat_id"],uid)
            is_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
        except Exception as e:
            print("Membership API error:",repr(e)); await message.answer("Could not check membership; try again later."); return
        if not is_member: await message.answer("Join the channel first, then retry."); return

        async with db_pool.acquire() as c:
            async with c.transaction():
                campaign=await c.fetchrow("SELECT * FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE FOR UPDATE",cid)
                j=await c.fetchrow("SELECT * FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2 FOR UPDATE",cid,uid)
                user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1 FOR UPDATE",uid)
                if not campaign or not j or j["status"]!="pending": await message.answer("Request already processed."); return
                if j["preexisting_member"] or int(campaign["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(campaign["advertiser_id"]):
                    await message.answer("This account is not eligible for this campaign reward."); return
                if campaign["verified_joins"]>=campaign["target_members"]: await message.answer("Campaign target reached."); return
                reward=campaign["reward_per_join"]
                spent=campaign["spent"]+reward
                if spent>campaign["total_budget"]: await message.answer("Campaign budget exhausted."); return
                try:
                    points=0 if campaign["is_test"] else usdt_to_points_exact(reward)
                except ValueError:
                    await message.answer("This campaign reward needs admin accounting review; no points were credited."); return
                if not campaign["is_test"] and points<1: await message.answer("Campaign reward is too small to convert to points."); return
                if not campaign["is_test"]:
                    w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
                    if not w or w["reserved"]<reward: raise RuntimeError("Reserved wallet balance mismatch")
                await c.execute("UPDATE campaign_joins SET status='approved' WHERE join_id=$1",j["join_id"])
                await c.execute("UPDATE campaigns SET verified_joins=verified_joins+1,spent=spent+$1,updated_at=NOW() WHERE campaign_id=$2",reward,cid)
                if not campaign["is_test"]:
                    await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward,campaign["advertiser_id"])
                    await record_campaign_finance(c,cid,campaign["advertiser_id"],"reward_paid","advertiser_reserved",-reward,str(j["join_id"]),uid)
                    await record_campaign_finance(c,cid,campaign["advertiser_id"],"reward_paid","user_reward_liability",reward,str(j["join_id"]),uid)
                    if points:
                        await apply_points(c, uid, points, "campaign", "campaign_join", str(j["join_id"]), f"campaign_join:{j['join_id']}")
                if campaign["verified_joins"]+1>=campaign["target_members"]:
                    remaining=campaign["total_budget"]-spent
                    await c.execute("UPDATE campaigns SET status='completed',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",cid)
                    if not campaign["is_test"] and campaign["budget_reserved"] and remaining>0:
                        w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
                        if not w or w["reserved"]<remaining: raise RuntimeError("Reserved balance mismatch on campaign completion")
                        await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",remaining,campaign["advertiser_id"])
                        await record_campaign_finance(c,cid,campaign["advertiser_id"],"campaign_refund","advertiser_reserved",-remaining,"completed")
                        await record_campaign_finance(c,cid,campaign["advertiser_id"],"campaign_refund","advertiser_available",remaining,"completed")
        reward_usdt=Decimal(campaign["reward_per_join"])
        await message.answer(f"Membership verified! +{points} points (" + "$" + f"{reward_usdt:.2f} USDT). Campaign #{cid}")
    except (ValueError,IndexError): await message.answer("Use: /verifycampaign ID")
    except Exception as e: print("Campaign verify error:",repr(e)); await message.answer("Verification failed safely. Please contact admin.")


@dp.message(Command("setpointsrate"))
async def set_points_rate(message: Message):
    if not await is_admin(message.from_user.id): return
    try:
        rate=Decimal(message.text.split()[1])
        if rate!=POINTS_PER_USDT: raise ValueError
        await set_setting("points_per_usdt","1000")
        await message.answer("Rate fixed at 1,000 points = 1 USDT.")
    except (ValueError,IndexError,InvalidOperation): await message.answer("This version fixes the conversion at 1,000 points = 1 USDT.")


# MENU
@dp.message(lambda m:m.text=="🎬 Watch Ads")
async def watch_ads(message: Message):
    if not await allowed(message): return
    await message.answer(
        "Rewarded ads are in the EarnWave Mini App. Open it from the menu button.\n"
        "Points are added only after Monetag or AdSun confirms the view.\n"
        f"You can receive points for up to {AD_DAILY_CAP} confirmed ads per UTC day."
    )


@dp.message(lambda m:m.text=="💰 Balance")
async def balance(message: Message):
    if not await allowed(message): return
    u=await get_user(message.from_user.id)
    await message.answer(f"Your balance: {u['points']} points (${u['points']/1000:.3f} equivalent; minimum withdrawal 5,000 points).")


@dp.message(lambda m:m.text=="📋 Tasks")
async def tasks(message: Message):
    if not await allowed(message): return
    async with db_pool.acquire() as c:
        rows=await c.fetch("SELECT task_id,title,reward FROM tasks WHERE active=TRUE ORDER BY task_id DESC")
        camps=await c.fetch("SELECT campaign_id,title,target_members,verified_joins,reward_per_join,is_test FROM campaigns WHERE status='active' AND is_test=FALSE AND verified_joins<target_members ORDER BY campaign_id DESC LIMIT 15")
    out="📋 AVAILABLE TASKS\n\n"+"\n\n".join(f"#{r['task_id']} {r['title']}\nReward: {r['reward']} points\n/submit {r['task_id']} YOUR_PROOF" for r in rows)
    if camps:
        out+="\n\n📢 CAMPAIGNS\n"+"\n\n".join(f"#{r['campaign_id']} {r['title']} {r['verified_joins']}/{r['target_members']}\nReward: {'TEST - no points' if r['is_test'] else str(r['reward_per_join'])+' USDT equivalent'}\n/joincampaign {r['campaign_id']}" for r in camps)
    await message.answer(out if rows or camps else "No tasks available.")


@dp.message(lambda m:m.text=="💳 Withdraw")
async def withdraw_menu(message: Message):
    if await allowed(message):
        await message.answer(f"Minimum: {await get_setting('min_withdraw',MIN_WITHDRAWAL)} points ($5).\nUse /withdraw AMOUNT TRC20|BEP20 WALLET_ADDRESS\nHistory: /mywithdrawals")


@dp.message()
async def fallback(message: Message):
    await message.answer("Please use the menu buttons below. 👇",reply_markup=keyboard)


async def health_handler(request):
    return web.Response(text="EarnWave bot is running")


async def start_web_server():
    app=web.Application()
    app.router.add_get("/",health_handler)
    app.router.add_get("/health",health_handler)
    runner=web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner,"0.0.0.0",PORT).start()
    return runner


async def main():
    await setup_database()
    runner=await start_web_server()
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await db_pool.close()
        await runner.cleanup()


if __name__=="__main__":
    asyncio.run(main())
