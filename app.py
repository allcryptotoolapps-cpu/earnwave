"""EarnWave Telegram Mini App API + existing aiogram bot launcher.
Keep the existing main.py in the same directory. Start with: python app.py
"""
import asyncio
import hashlib
import gzip
import hmac
import json
import os
import re
import time
import secrets
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import F
from aiogram.filters import Command
from aiogram.types import (
    KeyboardButton, ReplyKeyboardMarkup, WebAppInfo,
    MenuButtonWebApp, InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice,
)

import main as core

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
MINI_APP_URL = os.getenv("MINI_APP_URL", "").strip().rstrip("/")
TOKEN = os.getenv("BOT_TOKEN", "")


def json_response(data, status=200):
    # asyncpg returns NUMERIC columns as Decimal; JSON's default encoder
    # cannot serialize Decimal values. Convert them to strings to preserve
    # exact financial values, and serialize date/time objects as ISO-8601.
    def json_default(value):
        if isinstance(value, Decimal):
            return str(value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        raise TypeError(f"Object of type {value.__class__.__name__} is not JSON serializable")

    return web.json_response(data, status=status, dumps=lambda obj: json.dumps(obj, default=json_default))


def parse_amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise web.HTTPBadRequest(text="Invalid amount")
    # NUMERIC(20,8) supports at most 12 integer digits and 8 decimals.
    if (not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -8
            or amount > Decimal("999999999999.99999999")):
        raise web.HTTPBadRequest(text="Amount must be positive, max 12 integer digits and 8 decimals")
    return amount.quantize(Decimal("0.00000001"))


def path_integer(request, key):
    try:
        value = int(request.match_info[key])
    except (KeyError, TypeError, ValueError):
        raise web.HTTPBadRequest(text="Invalid ID")
    if value <= 0:
        raise web.HTTPBadRequest(text="Invalid ID")
    return value


def telegram_user_from_init_data(init_data):
    if not init_data or not TOKEN:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop("hash", None)
        if not received_hash:
            return None
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calculated = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calculated, received_hash):
            return None
        auth_date = int(pairs.get("auth_date", "0"))
        if auth_date <= 0 or time.time() - auth_date > 86400 or auth_date - time.time() > 60:
            return None
        user = json.loads(pairs.get("user", "{}"))
        uid = int(user["id"])
        return {"id": uid, "first_name": str(user.get("first_name", "User"))[:100],
                "last_name": str(user.get("last_name", ""))[:100],
                "username": str(user.get("username", ""))[:100],
                "language_code": str(user.get("language_code", "en"))[:10],
                "start_param": str(pairs.get("start_param", ""))[:128]}
    except Exception:
        return None


@web.middleware
async def auth_middleware(request, handler):
    if request.path.startswith("/api/"):
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        user = telegram_user_from_init_data(init_data)
        if not user:
            return json_response({"error": "Telegram session invalid or expired. Open the app from Telegram."}, 401)
        request["tg_user"] = user
        if user["id"] not in core.ADMIN_IDS:
            existing = await core.get_user(user["id"])
            if not existing:
                await core.register_user(user["id"], core.referral_id_from_start_param(user.get("start_param")))
                existing = await core.get_user(user["id"])
            if existing and existing["is_banned"]:
                return json_response({"error": "Your account is banned."}, 403)
    return await handler(request)


async def body_json(request):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError
        return data
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")


async def api_monetag_session(request):
    uid = request["tg_user"]["id"]
    ymid = secrets.token_hex(16)

    async with core.db_pool.acquire() as c:
        await c.execute(
            """INSERT INTO monetag_ad_sessions(ymid,user_id)
               VALUES($1,$2)""",
            ymid, uid
        )

    return json_response({"ok": True, "ymid": ymid})


async def monetag_postback(request):
    expected = os.getenv("MONETAG_POSTBACK_SECRET", "")
    supplied = request.query.get("secret", "")

    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise web.HTTPForbidden(text="Invalid postback secret")

    q = request.query
    ymid = q.get("ymid", "")
    zone_id = q.get("zone_id", "")
    event_type = q.get("event_type", "")
    reward_type = q.get("reward_event_type", "")

    if not re.fullmatch(r"[a-f0-9]{32}", ymid):
        return web.Response(text="Ignored")

    if zone_id != "12401546" or event_type != "impression":
        return web.Response(text="Ignored")

    async with core.db_pool.acquire() as c:
        async with c.transaction():
            session = await c.fetchrow(
                "SELECT user_id,status FROM monetag_ad_sessions WHERE ymid=$1 FOR UPDATE",
                ymid
            )

            if not session or session["status"] != "pending":
                return web.Response(text="Already processed or unknown session")

            if reward_type == "valued":
                user_exists = await c.fetchval(
                    "SELECT user_id FROM users WHERE user_id=$1", session["user_id"])
                if not user_exists:
                    return web.Response(text="Unknown user")
                grant = await core.grant_rewarded_ad(c, session["user_id"], "ad_monetag", ymid)
                status = "capped" if grant["status"] == "capped" else "rewarded"
                if grant["status"] != "duplicate":
                    await c.execute(
                        """UPDATE monetag_ad_sessions
                           SET status=$2,processed_at=NOW()
                           WHERE ymid=$1""",
                        ymid, status,
                    )
                print(f"Monetag reward: user={session['user_id']} status={grant['status']} points={grant['delta']} ymid={ymid}")

            elif reward_type == "non_valued":
                await c.execute(
                    """UPDATE monetag_ad_sessions
                       SET status='non_valued',processed_at=NOW()
                       WHERE ymid=$1""",
                    ymid
                )

    return web.Response(text="OK")
    


async def adsun_reward(request):
    expected = os.getenv("ADSUN_REWARD_SECRET", "")
    supplied = request.query.get("secret", "")

    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        raise web.HTTPForbidden(text="Invalid reward secret")

    q = request.query
    raw_uid = q.get("userid") or q.get("userId") or q.get("user", "")
    raw_block = q.get("block") or q.get("blockId", "")
    raw_timestamp = q.get("timestamp", "")

    if not raw_uid.isdigit() or not raw_timestamp.isdigit():
        raise web.HTTPBadRequest(text="Invalid callback parameters")

    uid = int(raw_uid)
    timestamp = int(raw_timestamp)

    if uid <= 0 or timestamp <= 0 or raw_block != "50410":
        raise web.HTTPBadRequest(text="Invalid user, timestamp or block")
    if not core.adsun_timestamp_fresh(timestamp):
        return web.Response(text="Stale timestamp", status=400)

    async with core.db_pool.acquire() as c:
        async with c.transaction():
            user = await c.fetchval(
                "SELECT user_id FROM users WHERE user_id=$1 FOR UPDATE",
                uid
            )
            if not user:
                raise web.HTTPNotFound(text="Unknown user")

            event_id = await c.fetchval(
                """INSERT INTO adsun_reward_events
                   (user_id, block_id, reward_timestamp)
                   VALUES($1,$2,$3)
                   ON CONFLICT(user_id,block_id,reward_timestamp)
                   DO NOTHING
                   RETURNING event_id""",
                uid, raw_block, timestamp
            )

            if event_id:
                grant = await core.grant_rewarded_ad(
                    c, uid, "ad_adsun", f"{uid}:{raw_block}:{timestamp}")
                print(f"AdSun reward: user={uid} status={grant['status']} points={grant['delta']} event={event_id}")

    return web.Response(text="OK")


async def api_ads_status(request):
    """Tell the Mini App whether ad providers can actually be used.

    Secrets are never returned. Neither provider has an in-app player in
    this repository, so both stay unplayable even when a server secret is set.
    Points are still credited only by the existing server callbacks.
    """
    def provider(secret_name, detail):
        configured = bool(os.getenv(secret_name, "").strip())
        return {
            "configured": configured,
            "playable": False,
            "status": "unavailable",
            "detail": detail,
        }

    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rewarded_today = await core.rewarded_ads_today(c, uid)
    return json_response({
        "monetag": provider(
            "MONETAG_POSTBACK_SECRET",
            "Coming soon. Ads are not available in the app yet.",
        ),
        "adsun": provider(
            "ADSUN_REWARD_SECRET",
            "Coming soon. Ads are not available in the app yet.",
        ),
        "daily_cap": core.AD_DAILY_CAP,
        "rewarded_today": rewarded_today,
        "cap_reached": rewarded_today >= core.AD_DAILY_CAP,
        "day_boundary": "UTC",
    })


async def api_me(request):
    u = request["tg_user"]
    uid = u["id"]
    await core.register_user(uid, core.referral_id_from_start_param(u.get("start_param")))
    async with core.db_pool.acquire() as c:
        row = await c.fetchrow("SELECT points,language,is_banned,referred_by FROM users WHERE user_id=$1", uid)
        referrals = await c.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1", uid)
        wallet = await c.fetchrow("SELECT available,reserved FROM advertiser_wallets WHERE user_id=$1", uid)
        task_count = await c.fetchval("SELECT COUNT(*) FROM tasks WHERE active=TRUE")
        campaign_count = await c.fetchval("SELECT COUNT(*) FROM campaigns WHERE status='active' AND is_test=FALSE AND verified_joins<target_members")
        paid_refs = await c.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1 AND referral_paid=TRUE", uid)
    username = os.getenv("BOT_USERNAME", "").strip() or "EarnWaveBot"
    try:
        bot_info = await core.bot.get_me()
        if getattr(bot_info, "username", None):
            username = bot_info.username
    except Exception as exc:
        # A transient Telegram outage should not blank the Mini App.
        print("bot.get_me failed; using fallback username:", repr(exc))
    bonus = await core.get_setting("referral_bonus", core.REFERRAL_BONUS)
    return json_response({
        "user": u, "points": int(row["points"]), "usdt_value": f"{Decimal(row['points']) / Decimal(1000):.3f}",
        "language": row["language"], "is_admin": uid in core.ADMIN_IDS,
        "min_withdraw": int(await core.get_setting("min_withdraw", core.MIN_WITHDRAWAL)),
        "referrals": int(referrals), "referral_bonus": int(bonus), "referral_link": f"https://t.me/{username}?start=ref_{uid}",
        "wallet": {"available": f"{wallet['available']:.2f}", "reserved": f"{wallet['reserved']:.2f}"} if wallet else {"available":"0.00","reserved":"0.00"},
        "task_count": int(task_count), "campaign_count": int(campaign_count), "paid_referrals": int(paid_refs)
    })




VIP_ENTITLEMENT_COLUMNS = {
    "vip_badge": "vip_badge_enabled",
    "priority_support": "priority_support_enabled",
    "early_access": "early_access_enabled",
}


async def get_active_vip_membership(conn, user_id):
    """Return the user's current active VIP tier and server-side entitlements."""
    return await conn.fetchrow(
        """SELECT m.membership_id,m.plan_code,m.started_at,m.expires_at,
                  GREATEST(0,CEIL(EXTRACT(EPOCH FROM (m.expires_at-NOW()))/86400))::int AS days_remaining,
                  p.code AS code,p.name,p.badge_label,p.accent,p.vip_badge_enabled,
                  p.priority_support_enabled,p.early_access_enabled,p.benefits
           FROM vip_memberships m JOIN vip_plans p ON p.code=m.plan_code
           WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
           ORDER BY m.expires_at DESC LIMIT 1""",
        user_id,
    )


async def user_has_vip_entitlement(conn, user_id, entitlement):
    """Safe reusable entitlement check for future VIP-gated API features."""
    column = VIP_ENTITLEMENT_COLUMNS.get(str(entitlement))
    if not column:
        raise ValueError("Unknown VIP entitlement.")
    return bool(await conn.fetchval(
        f"""SELECT p.{column} FROM vip_memberships m
            JOIN vip_plans p ON p.code=m.plan_code
            WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
            ORDER BY m.expires_at DESC LIMIT 1""",
        user_id,
    ))


async def activate_vip_membership(conn, user_id, plan_code, duration_days, granted_by=None):
    """Activate a tier; buying the same active tier extends its remaining time."""
    # Serialize simultaneous purchases/grants even when the user has no current row.
    await conn.execute("SELECT pg_advisory_xact_lock($1)", int(user_id))
    current = await conn.fetchrow(
        """SELECT plan_code,expires_at FROM vip_memberships
           WHERE user_id=$1 AND status='active' AND expires_at>NOW()
           ORDER BY expires_at DESC LIMIT 1 FOR UPDATE""",
        user_id,
    )
    renewal_base = current["expires_at"] if current and current["plan_code"] == plan_code else None
    await conn.execute(
        "UPDATE vip_memberships SET status='superseded' WHERE user_id=$1 AND status='active'",
        user_id,
    )
    return await conn.fetchrow(
        """INSERT INTO vip_memberships(user_id,plan_code,status,started_at,expires_at,granted_by)
           VALUES($1,$2,'active',NOW(),GREATEST(NOW(),COALESCE($3,NOW()))+($4::int*INTERVAL '1 day'),$5)
           RETURNING membership_id,expires_at""",
        user_id, plan_code, renewal_base, int(duration_days), granted_by,
    )


async def api_membership(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        await c.execute(
            """UPDATE vip_memberships SET status='expired'
               WHERE user_id=$1 AND status='active' AND expires_at <= NOW()""", uid
        )
        current = await get_active_vip_membership(c, uid)
        plans = await c.fetch(
            """SELECT code,name,badge_label,accent,duration_days,price_stars,allow_stars,
                      vip_badge_enabled,priority_support_enabled,early_access_enabled,benefits,sort_order
               FROM vip_plans WHERE is_active=TRUE ORDER BY sort_order, plan_id"""
        )
        support_tickets = await c.fetch(
            """SELECT ticket_id,subject,message,status,admin_note,created_at,updated_at
               FROM vip_support_tickets WHERE user_id=$1 ORDER BY ticket_id DESC LIMIT 10""", uid
        )
        history = await c.fetch(
            """SELECT m.membership_id,m.plan_code,p.name,m.status,m.started_at,m.expires_at
               FROM vip_memberships m LEFT JOIN vip_plans p ON p.code=m.plan_code
               WHERE m.user_id=$1 ORDER BY m.membership_id DESC LIMIT 10""", uid
        )
        legacy_payment_history = await c.fetch(
            """SELECT order_id,plan_code,payment_method,amount_usdt,amount_points,network,status,created_at
               FROM vip_purchase_orders WHERE user_id=$1 ORDER BY order_id DESC LIMIT 10""", uid
        )
        stars_payment_history = await c.fetch(
            """SELECT order_id,plan_code,amount_stars,status,created_at
               FROM vip_stars_orders WHERE user_id=$1 ORDER BY order_id DESC LIMIT 10""", uid
        )
    def plan_json(p):
        return {"code":p["code"],"name":p["name"],"badge_label":p["badge_label"],
                "accent":p["accent"],"duration_days":int(p["duration_days"]),
                "price_stars":int(p["price_stars"]),"allow_stars":bool(p["allow_stars"]),
                "vip_badge_enabled":bool(p["vip_badge_enabled"]),
                "priority_support_enabled":bool(p["priority_support_enabled"]),
                "early_access_enabled":bool(p["early_access_enabled"]),
                "benefits":list(p["benefits"] or [])}
    return json_response({
        "current": ({"id":int(current["membership_id"]),"status":current["status"],
                     "started_at":current["started_at"],"expires_at":current["expires_at"],"days_remaining":int(current["days_remaining"]),
                     "code":current["code"],"name":current["name"],
                     "badge_label":current["badge_label"],"accent":current["accent"],
                     "vip_badge_enabled":bool(current["vip_badge_enabled"]),
                     "priority_support_enabled":bool(current["priority_support_enabled"]),
                     "early_access_enabled":bool(current["early_access_enabled"]),
                     "entitlements":{"vip_badge":bool(current["vip_badge_enabled"]),"priority_support":bool(current["priority_support_enabled"]),"early_access":bool(current["early_access_enabled"])},
                     "benefits":list(current["benefits"] or [])} if current else None),
        "plans":[plan_json(p) for p in plans],
        "support_tickets":[{"id":int(x["ticket_id"]),"subject":x["subject"],"message":x["message"],"status":x["status"],"admin_note":x["admin_note"],"created_at":x["created_at"],"updated_at":x["updated_at"]} for x in support_tickets],
        "history":[{"id":int(x["membership_id"]),"plan_code":x["plan_code"],
                    "name":x["name"] or x["plan_code"],"status":x["status"],
                    "started_at":x["started_at"],"expires_at":x["expires_at"]} for x in history],
        "payment_history":sorted(
            [{"id":int(x["order_id"]),"plan_code":x["plan_code"],
              "method":"legacy_usdt" if x["payment_method"]=="usdt" else "legacy_points",
              "amount":str(x["amount_usdt"]) if x["amount_usdt"] is not None else int(x["amount_points"] or 0),
              "network":x["network"] or "","status":x["status"],"created_at":x["created_at"]}
             for x in legacy_payment_history] +
            [{"id":int(x["order_id"]),"plan_code":x["plan_code"],"method":"stars",
              "amount":int(x["amount_stars"]),"network":"","status":x["status"],"created_at":x["created_at"]}
             for x in stars_payment_history],
            key=lambda item:item["created_at"],reverse=True
        )[:10]
    })



async def api_membership_purchase(request):
    """Create a Telegram Stars invoice for a VIP digital membership."""
    uid=request["tg_user"]["id"]
    data=await body_json(request)
    code=str(data.get("plan_code","")).strip().lower()
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",f"vip:{uid}:{code}")
            plan=await c.fetchrow(
                "SELECT code,name,duration_days,price_stars,allow_stars FROM vip_plans WHERE code=$1 AND is_active=TRUE FOR UPDATE",
                code
            )
            if not plan:
                raise web.HTTPNotFound(text="Membership plan is unavailable.")
            amount=int(plan["price_stars"] or 0)
            if not plan["allow_stars"] or amount<1:
                raise web.HTTPBadRequest(text="Stars purchase is not configured for this membership tier.")
            user=await c.fetchrow("SELECT is_banned FROM users WHERE user_id=$1",uid)
            if not user or user["is_banned"]:
                raise web.HTTPForbidden(text="This account cannot purchase a membership.")
            order=await c.fetchrow(
                """SELECT order_id,invoice_payload,amount_stars,duration_days
                   FROM vip_stars_orders WHERE user_id=$1 AND plan_code=$2 AND status='pending'
                   FOR UPDATE""",
                uid,code
            )
            if not order:
                placeholder=f"vipcreating:{uid}:{code}:{secrets.token_hex(8)}"
                order_id=await c.fetchval(
                    """INSERT INTO vip_stars_orders(user_id,plan_code,duration_days,amount_stars,invoice_payload)
                       VALUES($1,$2,$3,$4,$5) RETURNING order_id""",
                    uid,code,int(plan["duration_days"]),amount,placeholder
                )
                payload=f"ewvip:{order_id}:{uid}"
                await c.execute("UPDATE vip_stars_orders SET invoice_payload=$1 WHERE order_id=$2",payload,order_id)
                order_amount=amount
                order_duration=int(plan["duration_days"])
            else:
                order_id=int(order["order_id"])
                payload=order["invoice_payload"]
                order_amount=int(order["amount_stars"])
                order_duration=int(order["duration_days"])
    try:
        invoice_url=await core.bot.create_invoice_link(
            title=f"{plan['name']} VIP"[:32],
            description=f"{order_duration} days of EarnWave {plan['name']} VIP membership.",
            payload=payload,
            provider_token="",
            currency="XTR",
            prices=[LabeledPrice(label=f"{plan['name']} Membership",amount=order_amount)],
        )
    except Exception as exc:
        async with core.db_pool.acquire() as c:
            await c.execute(
                "UPDATE vip_stars_orders SET status='cancelled' WHERE order_id=$1 AND status='pending'",
                order_id
            )
        print("VIP Stars invoice creation failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram could not create the Stars invoice. Please try again.")
    return json_response({"ok":True,"order_id":int(order_id),"invoice_url":invoice_url,"stars":order_amount})


async def vip_stars_pre_checkout(query):
    error="This VIP Stars order is no longer valid. Please create a new invoice."
    try:
        parts=(query.invoice_payload or "").split(":")
        if len(parts)!=3 or parts[0]!="ewvip":
            raise ValueError("Invalid VIP payload")
        order_id=int(parts[1]); uid=int(parts[2])
        if uid!=query.from_user.id or query.currency!="XTR":
            raise ValueError("Payment details do not match")
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                row=await c.fetchrow(
                    """SELECT o.user_id,o.plan_code,o.amount_stars,o.invoice_payload,o.status,p.is_active,p.allow_stars
                       FROM vip_stars_orders o JOIN vip_plans p ON p.code=o.plan_code
                       WHERE o.order_id=$1 FOR UPDATE OF o""",
                    order_id
                )
                banned=await c.fetchval("SELECT is_banned FROM users WHERE user_id=$1",uid)
                valid=bool(row and row["status"]=="pending" and row["is_active"] and row["allow_stars"] and not banned
                    and int(row["user_id"])==uid and row["invoice_payload"]==query.invoice_payload
                    and int(row["amount_stars"])==int(query.total_amount))
        if not valid:
            raise ValueError("VIP order expired or is already processed")
        await query.answer(ok=True)
    except Exception:
        try:
            await query.answer(ok=False,error_message=error)
        except Exception:
            pass


async def vip_stars_successful_payment(message):
    payment=message.successful_payment
    uid=message.from_user.id
    parts=(payment.invoice_payload or "").split(":")
    try:
        order_id=int(parts[1]) if len(parts)==3 and parts[0]=="ewvip" else 0
    except ValueError:
        order_id=0
    delivered=False
    duplicate=True
    plan_name=""
    pool=core.db_pool
    try:
        async with pool.acquire() as c:
            async with c.transaction():
                order=await c.fetchrow(
                    """SELECT o.*,p.name FROM vip_stars_orders o
                       JOIN vip_plans p ON p.code=o.plan_code
                       WHERE o.order_id=$1 FOR UPDATE OF o""",
                    order_id
                ) if order_id else None
                if order and int(order["user_id"])==uid and order["status"]=="paid" and order["telegram_payment_charge_id"]==payment.telegram_payment_charge_id:
                    return
                if (order and int(order["user_id"])==uid and order["status"]=="pending"
                    and order["invoice_payload"]==payment.invoice_payload
                    and payment.currency=="XTR" and int(payment.total_amount)==int(order["amount_stars"])):
                    charge_used=await c.fetchval(
                        "SELECT 1 FROM vip_stars_orders WHERE telegram_payment_charge_id=$1",
                        payment.telegram_payment_charge_id
                    )
                    if not charge_used:
                        sub=await activate_vip_membership(
                            c,uid,order["plan_code"],int(order["duration_days"])
                        )
                        await c.execute(
                            """UPDATE vip_stars_orders SET status='paid',membership_id=$1,
                               telegram_payment_charge_id=$2,provider_payment_charge_id=$3,paid_at=NOW()
                               WHERE order_id=$4 AND status='pending'""",
                            sub["membership_id"],payment.telegram_payment_charge_id,
                            payment.provider_payment_charge_id,order_id
                        )
                        delivered=True
                        duplicate=False
                        plan_name=order["name"]
                if duplicate and order and order["status"]=="pending":
                    await c.execute(
                        "UPDATE vip_stars_orders SET status='refund_pending' WHERE order_id=$1 AND status='pending'",
                        order_id
                    )
    except Exception as exc:
        print("VIP Stars delivery failed:",repr(exc))
        for admin_id in core.ADMIN_IDS:
            try:
                await core.bot.send_message(admin_id,f"URGENT: VIP Stars payment delivery needs review. User {uid}, order #{order_id}, charge {payment.telegram_payment_charge_id}.")
            except Exception:
                pass
        return
    if duplicate:
        try:
            await core.bot.refund_star_payment(
                user_id=uid,telegram_payment_charge_id=payment.telegram_payment_charge_id
            )
            if order_id:
                async with pool.acquire() as c:
                    await c.execute(
                        """UPDATE vip_stars_orders SET status='refunded',refunded_at=NOW()
                           WHERE order_id=$1 AND status='refund_pending'""",
                        order_id
                    )
        except Exception as exc:
            print("Automatic VIP Stars refund failed:",repr(exc))
            for admin_id in core.ADMIN_IDS:
                try:
                    await core.bot.send_message(admin_id,f"URGENT: automatic VIP Stars refund failed. User {uid}, order #{order_id}, charge {payment.telegram_payment_charge_id}.")
                except Exception:
                    pass
        return
    if delivered:
        await message.answer(
            f"⭐ Payment received! Your {plan_name} VIP membership is now active. Open EarnWave → Profile → Membership."
        )
        for admin_id in core.ADMIN_IDS:
            try:
                await core.bot.send_message(admin_id,f"VIP Stars sale: user {uid}, {plan_name}, order #{order_id}, {payment.total_amount} XTR.")
            except Exception:
                pass


async def vip_stars_pay_support(message):
    await message.answer(
        "For VIP Membership or other Telegram Stars payment issues, contact EarnWave support and include your Telegram payment receipt. EarnWave is responsible for handling purchase support and refunds."
    )


async def admin_vip_stars_orders(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch(
            """SELECT o.order_id,o.user_id,o.plan_code,p.name,o.amount_stars,o.status,
                      o.telegram_payment_charge_id,o.created_at,o.paid_at
               FROM vip_stars_orders o JOIN vip_plans p ON p.code=o.plan_code
               ORDER BY o.order_id DESC LIMIT 100"""
        )
    return json_response({"orders":[
        {"id":int(x["order_id"]),"user_id":int(x["user_id"]),"plan_code":x["plan_code"],
         "name":x["name"],"amount_stars":int(x["amount_stars"]),"status":x["status"],
         "charge_id":x["telegram_payment_charge_id"],"created_at":x["created_at"],
         "paid_at":x["paid_at"]}
        for x in rows
    ]})


async def admin_vip_stars_refund(request):
    await require_admin(request)
    data=await body_json(request)
    try:
        order_id=int(data.get("id"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Invalid VIP Stars order ID.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow(
                """SELECT user_id,telegram_payment_charge_id,membership_id,status
                   FROM vip_stars_orders WHERE order_id=$1 FOR UPDATE""",
                order_id
            )
            if not row or row["status"]!="paid" or not row["telegram_payment_charge_id"]:
                raise web.HTTPConflict(text="Only completed VIP Stars purchases can be refunded.")
            await c.execute(
                "UPDATE vip_stars_orders SET status='refund_pending' WHERE order_id=$1",
                order_id
            )
    try:
        await core.bot.refund_star_payment(
            user_id=row["user_id"],telegram_payment_charge_id=row["telegram_payment_charge_id"]
        )
    except Exception as exc:
        async with core.db_pool.acquire() as c:
            await c.execute(
                "UPDATE vip_stars_orders SET status='paid' WHERE order_id=$1 AND status='refund_pending'",
                order_id
            )
        print("VIP Stars admin refund failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram refund failed. The order remains unchanged.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            current=await c.fetchrow(
                "SELECT membership_id FROM vip_stars_orders WHERE order_id=$1 AND status='refund_pending' FOR UPDATE",
                order_id
            )
            if not current:
                raise web.HTTPConflict(text="Refund state changed unexpectedly; contact support.")
            await c.execute(
                "UPDATE vip_stars_orders SET status='refunded',refunded_at=NOW() WHERE order_id=$1",
                order_id
            )
            if current["membership_id"]:
                await c.execute(
                    "UPDATE vip_memberships SET status='revoked' WHERE membership_id=$1 AND status='active'",
                    current["membership_id"]
                )
    try:
        await core.bot.send_message(row["user_id"],f"VIP Membership Stars order #{order_id} was refunded and its membership access was revoked.")
    except Exception:
        pass
    return json_response({"ok":True,"message":"VIP Stars payment refunded."})




async def admin_vip_payments(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT o.order_id,o.user_id,o.plan_code,p.name,o.amount_usdt,o.network,o.txid,o.status,o.created_at
            FROM vip_purchase_orders o JOIN vip_plans p ON p.code=o.plan_code
            WHERE o.payment_method='usdt' ORDER BY o.order_id DESC LIMIT 50""")
    return json_response({"orders":[{"id":int(x["order_id"]),"user_id":int(x["user_id"]),"plan_code":x["plan_code"],
        "name":x["name"],"amount_usdt":str(x["amount_usdt"]),"network":x["network"],"txid":x["txid"],
        "status":x["status"],"created_at":x["created_at"]} for x in rows]})


async def admin_vip_payment_action(request):
    await require_admin(request)
    data=await body_json(request)
    try: order_id=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid VIP order ID.")
    action=str(data.get("action","")).lower()
    if action not in ("approve","reject"): raise web.HTTPBadRequest(text="Unknown payment action.")
    async with core.db_pool.acquire() as c:
        order=await c.fetchrow("""SELECT o.* FROM vip_purchase_orders o
            WHERE o.order_id=$1 AND o.payment_method='usdt' AND o.status='pending'""",order_id)
    if not order: raise web.HTTPNotFound(text="Pending VIP payment not found.")
    if action=="reject":
        async with core.db_pool.acquire() as c:
            changed=await c.fetchrow("""UPDATE vip_purchase_orders SET status='rejected',reviewed_at=NOW(),reviewed_by=$1
                WHERE order_id=$2 AND status='pending' RETURNING user_id""",request["tg_user"]["id"],order_id)
        if not changed: raise web.HTTPConflict(text="VIP payment was already processed.")
        try: await core.bot.send_message(changed["user_id"],f"Your VIP membership payment #{order_id} was rejected. Contact support if you believe this is an error.")
        except Exception: pass
        return json_response({"ok":True,"message":"VIP payment rejected."})
    try:
        verified=await core.verify_deposit_on_blockchain(order["network"],order["txid"],order["amount_usdt"])
    except Exception as exc:
        print("VIP payment verification error:",repr(exc))
        raise web.HTTPBadGateway(text="Blockchain verification unavailable; no membership activated.")
    if not verified: raise web.HTTPBadRequest(text="Blockchain verification failed; no membership activated.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",order["txid"].lower())
            reused=await c.fetchval("""SELECT 1 FROM advertiser_transactions
                WHERE tx_type='deposit' AND LOWER(REPLACE(reference,'0x',''))=$1 LIMIT 1""",
                order["txid"].lower())
            if reused: raise web.HTTPConflict(text="This transaction hash has already been used for another EarnWave deposit.")
            current=await c.fetchrow("""SELECT * FROM vip_purchase_orders WHERE order_id=$1 AND status='pending' FOR UPDATE""",order_id)
            if not current: raise web.HTTPConflict(text="VIP payment was already processed.")
            sub=await activate_vip_membership(c,current["user_id"],current["plan_code"],int(order["duration_days"]),request["tg_user"]["id"])
            await c.execute("""UPDATE vip_purchase_orders SET status='approved',membership_id=$1,reviewed_at=NOW(),reviewed_by=$2
                WHERE order_id=$3""",sub["membership_id"],request["tg_user"]["id"],order_id)
    try: await core.bot.send_message(current["user_id"],f"Your VIP membership is now active until {sub['expires_at']}.")
    except Exception: pass
    return json_response({"ok":True,"message":"Blockchain verified. VIP membership activated."})


async def admin_vip_overview(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        totals=await c.fetchrow(
            """SELECT
                 COUNT(*) FILTER (WHERE status='active' AND expires_at>NOW()) AS active_members,
                 COUNT(*) FILTER (WHERE status='active' AND expires_at>NOW()
                                  AND expires_at<=NOW()+INTERVAL '7 days') AS expiring_7d,
                 COUNT(*) FILTER (WHERE status='expired') AS expired_records,
                 COUNT(*) FILTER (WHERE status='revoked') AS revoked_records
               FROM vip_memberships""")
        tiers=await c.fetch(
            """SELECT p.code,p.name,
                      COUNT(m.membership_id) FILTER (WHERE m.status='active' AND m.expires_at>NOW()) AS active_count
               FROM vip_plans p LEFT JOIN vip_memberships m ON m.plan_code=p.code
               GROUP BY p.plan_id,p.code,p.name,p.sort_order
               ORDER BY p.sort_order,p.plan_id""")
        revenue=await c.fetchrow(
            """SELECT
                 COALESCE(SUM(amount_stars) FILTER (WHERE status='paid'),0) AS stars_30d,
                 COUNT(*) FILTER (WHERE status IN ('pending','refund_pending')) AS pending_stars
               FROM vip_stars_orders WHERE created_at>=NOW()-INTERVAL '30 days'""")
    return json_response({
        "active_members":int(totals["active_members"] or 0),
        "expiring_7d":int(totals["expiring_7d"] or 0),
        "expired_records":int(totals["expired_records"] or 0),
        "revoked_records":int(totals["revoked_records"] or 0),
        "tiers":[{"code":x["code"],"name":x["name"],"active_count":int(x["active_count"] or 0)} for x in tiers],
        "revenue_30d":{"stars":int(revenue["stars_30d"] or 0),
                       "pending_stars":int(revenue["pending_stars"] or 0)}
    })


async def admin_vip_plans(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT plan_id,code,name,badge_label,accent,duration_days,
                      price_stars,allow_stars,vip_badge_enabled,
                      priority_support_enabled,early_access_enabled,benefits,is_active,sort_order
               FROM vip_plans ORDER BY sort_order,plan_id"""
        )
    return json_response({"plans":[{"id":int(x["plan_id"]),"code":x["code"],"name":x["name"],
        "badge_label":x["badge_label"],"accent":x["accent"],"duration_days":int(x["duration_days"]),
        "price_stars":int(x["price_stars"]),"allow_stars":bool(x["allow_stars"]),
        "vip_badge_enabled":bool(x["vip_badge_enabled"]),
        "priority_support_enabled":bool(x["priority_support_enabled"]),
        "early_access_enabled":bool(x["early_access_enabled"]),
        "benefits":list(x["benefits"] or []),"is_active":x["is_active"],
        "sort_order":int(x["sort_order"])} for x in rows]})


async def admin_vip_plan_save(request):
    await require_admin(request)
    data = await body_json(request)
    code = str(data.get("code","")).strip().lower()
    name = " ".join(str(data.get("name","")).split())
    badge = " ".join(str(data.get("badge_label","VIP")).split())[:40] or "VIP"
    accent = str(data.get("accent","gold")).strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{2,24}", code):
        raise web.HTTPBadRequest(text="Plan code must be 2-24 lowercase letters, numbers or underscores.")
    if not name or len(name)>50:
        raise web.HTTPBadRequest(text="Enter a plan name (max 50 characters).")
    if accent not in ("bronze","silver","gold","diamond","violet","jade"):
        raise web.HTTPBadRequest(text="Choose a supported accent.")
    try:
        days=int(data.get("duration_days",30))
        stars=int(data.get("price_stars",0))
        sort_order=int(data.get("sort_order",0))
    except (ValueError,TypeError):
        raise web.HTTPBadRequest(text="Invalid duration or Stars price.")
    if days<1 or days>3650 or stars<0 or stars>100000 or sort_order<0:
        raise web.HTTPBadRequest(text="Duration, Stars price or display order is out of range.")
    benefits=data.get("benefits",[])
    if not isinstance(benefits,list) or len(benefits)>10:
        raise web.HTTPBadRequest(text="Benefits must be a list of up to 10 items.")
    benefits=[" ".join(str(x).split())[:100] for x in benefits if str(x).strip()]
    active=bool(data.get("is_active",True))
    async with core.db_pool.acquire() as c:
        row=await c.fetchrow(
            """INSERT INTO vip_plans(code,name,badge_label,accent,duration_days,price_stars,allow_stars,
                       vip_badge_enabled,priority_support_enabled,early_access_enabled,benefits,is_active,sort_order,updated_at)
               VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,NOW())
               ON CONFLICT(code) DO UPDATE SET name=EXCLUDED.name,badge_label=EXCLUDED.badge_label,
                 accent=EXCLUDED.accent,duration_days=EXCLUDED.duration_days,
                 price_stars=EXCLUDED.price_stars,allow_stars=EXCLUDED.allow_stars,
                 vip_badge_enabled=EXCLUDED.vip_badge_enabled,
                 priority_support_enabled=EXCLUDED.priority_support_enabled,
                 early_access_enabled=EXCLUDED.early_access_enabled,benefits=EXCLUDED.benefits,
                 is_active=EXCLUDED.is_active,sort_order=EXCLUDED.sort_order,updated_at=NOW()
               RETURNING plan_id""",
            code,name,badge,accent,days,stars,bool(data.get("allow_stars",True)),
            bool(data.get("vip_badge_enabled",True)),bool(data.get("priority_support_enabled",False)),
            bool(data.get("early_access_enabled",False)),benefits,active,sort_order
        )
    return json_response({"ok":True,"id":int(row["plan_id"])})


async def admin_vip_membership_action(request):
    await require_admin(request)
    data=await body_json(request)
    action=str(data.get("action","")).strip().lower()
    try: uid=int(data.get("user_id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Enter a valid Telegram user ID.")
    if uid<=0 or uid in core.ADMIN_IDS:
        raise web.HTTPBadRequest(text="This user cannot receive a VIP membership.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action=="grant":
                code=str(data.get("plan_code","")).strip().lower()
                plan=await c.fetchrow("SELECT code,duration_days FROM vip_plans WHERE code=$1 AND is_active=TRUE",code)
                if not plan: raise web.HTTPNotFound(text="Active VIP plan not found.")
                exists=await c.fetchval("SELECT 1 FROM users WHERE user_id=$1",uid)
                if not exists: raise web.HTTPNotFound(text="EarnWave user not found.")
                sub=await activate_vip_membership(c,uid,code,int(plan["duration_days"]),request["tg_user"]["id"])
                result={"ok":True,"membership_id":int(sub["membership_id"]),"expires_at":sub["expires_at"]}
            elif action=="revoke":
                try: mid=int(data.get("membership_id"))
                except (TypeError,ValueError): raise web.HTTPBadRequest(text="Enter a valid membership ID.")
                row=await c.fetchrow(
                    """UPDATE vip_memberships SET status='revoked'
                       WHERE membership_id=$1 AND user_id=$2 AND status='active'
                       RETURNING membership_id""",mid,uid)
                if not row: raise web.HTTPNotFound(text="Active membership not found.")
                result={"ok":True,"membership_id":int(row["membership_id"])}
            else:
                raise web.HTTPBadRequest(text="Unknown membership action.")
    if action=="grant":
        try:
            await core.bot.send_message(uid,f"EarnWave VIP membership activated: {code.upper()} until {result['expires_at']}.")
        except Exception:
            pass
    elif action=="revoke":
        try:
            await core.bot.send_message(uid,"Your EarnWave VIP membership has been revoked by an administrator.")
        except Exception:
            pass
    return json_response(result)



async def api_vip_support_create(request):
    uid=request["tg_user"]["id"]
    data=await body_json(request)
    subject=" ".join(str(data.get("subject","")).split())[:100]
    message=" ".join(str(data.get("message","")).split())[:1500]
    if len(subject)<4 or len(message)<10:
        raise web.HTTPBadRequest(text="Enter a subject (4+ characters) and message (10+ characters).")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            # Serialize ticket creation per user so parallel requests cannot bypass the 3-ticket cap.
            await c.execute("SELECT pg_advisory_xact_lock($1)", int(uid))
            membership=await get_active_vip_membership(c, uid)
            if membership and not membership["priority_support_enabled"]:
                membership=None
            if not membership:
                raise web.HTTPForbidden(text="Priority Support is available only with an eligible active VIP plan.")
            open_count=await c.fetchval(
                "SELECT COUNT(*) FROM vip_support_tickets WHERE user_id=$1 AND status IN ('open','in_progress')",uid)
            if int(open_count or 0)>=3:
                raise web.HTTPTooManyRequests(text="You already have 3 open priority support requests. Please wait for a response.")
            row=await c.fetchrow(
                """INSERT INTO vip_support_tickets(user_id,membership_id,subject,message)
                   VALUES($1,$2,$3,$4) RETURNING ticket_id,created_at""",
                uid,membership["membership_id"],subject,message)
    for admin_id in core.ADMIN_IDS:
        try:
            await core.bot.send_message(admin_id,
                "New VIP Priority Support ticket #" + str(row["ticket_id"]) +
                "\nUser: " + str(uid) + "\nTier: " + membership["name"] +
                "\nSubject: " + subject + "\nOpen Admin > VIP Support to review.")
        except Exception:
            pass
    return json_response({"ok":True,"ticket_id":int(row["ticket_id"]),"status":"open",
                          "message":"Your priority support request has been submitted."})


async def admin_vip_support_list(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch(
            """SELECT t.ticket_id,t.user_id,t.subject,t.message,t.status,t.admin_note,
                      t.created_at,t.updated_at,p.name AS plan_name
               FROM vip_support_tickets t
               JOIN vip_memberships m ON m.membership_id=t.membership_id
               JOIN vip_plans p ON p.code=m.plan_code
               ORDER BY CASE t.status WHEN 'open' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END,
                        t.ticket_id DESC LIMIT 100""")
    return json_response({"tickets":[{"id":int(x["ticket_id"]),"user_id":int(x["user_id"]),
        "subject":x["subject"],"message":x["message"],"status":x["status"],
        "admin_note":x["admin_note"],"plan_name":x["plan_name"],
        "created_at":x["created_at"],"updated_at":x["updated_at"]} for x in rows]})


async def admin_vip_support_action(request):
    await require_admin(request)
    data=await body_json(request)
    try:
        ticket_id=int(data.get("id"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Invalid support ticket ID.")
    status=str(data.get("status","")).strip().lower()
    note=" ".join(str(data.get("admin_note","")).split())[:500]
    if status not in ("in_progress","resolved","closed"):
        raise web.HTTPBadRequest(text="Choose a valid support ticket status.")
    async with core.db_pool.acquire() as c:
        row=await c.fetchrow(
            """UPDATE vip_support_tickets SET status=$1,admin_note=$2,handled_by=$3,updated_at=NOW()
               WHERE ticket_id=$4 AND status IN ('open','in_progress')
               RETURNING user_id,subject""",
            status,note,request["tg_user"]["id"],ticket_id)
    if not row:
        raise web.HTTPNotFound(text="Open VIP support ticket not found.")
    try:
        await core.bot.send_message(row["user_id"],
            "Update on your VIP support ticket #" + str(ticket_id) + ": " +
            status.replace("_"," ").title() +
            (". Admin note: " + note if note else "."))
    except Exception:
        pass
    return json_response({"ok":True,"status":status,"message":"VIP support ticket updated."})


async def api_tasks(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""SELECT t.task_id,t.title,t.reward,
          (SELECT s.status FROM submissions s WHERE s.task_id=t.task_id AND s.user_id=$1 ORDER BY s.submission_id DESC LIMIT 1) AS my_status
          FROM tasks t WHERE t.active=TRUE ORDER BY t.task_id DESC""", uid)
    return json_response({"tasks": [{"id":r["task_id"],"title":r["title"],"reward":r["reward"],"status":r["my_status"]} for r in rows]})


_campaign_channel_type_cache = {}

async def _campaign_is_public_channel(chat_id):
    if chat_id in _campaign_channel_type_cache:
        return _campaign_channel_type_cache[chat_id] == "channel"
    try:
        chat = await core.bot.get_chat(chat_id)
        chat_type = chat.type
        _campaign_channel_type_cache[chat_id] = chat_type
        return chat_type == "channel"
    except Exception:
        return False


async def api_campaigns(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""SELECT c.campaign_id,c.title,c.channel_link,c.chat_id,c.target_members,c.verified_joins,
          c.reward_per_join,c.is_test,j.status AS my_status FROM campaigns c
          LEFT JOIN campaign_joins j ON j.campaign_id=c.campaign_id AND j.user_id=$1
          WHERE c.status='active' AND c.is_test=FALSE AND c.verified_joins<c.target_members ORDER BY c.campaign_id DESC LIMIT 50""", uid)
    semaphore = asyncio.Semaphore(8)
    async def check_channel(row):
        async with semaphore:
            return await _campaign_is_public_channel(row["chat_id"])
    allowed = await asyncio.gather(*(check_channel(row) for row in rows))
    campaigns = [{"id":r["campaign_id"],"title":r["title"],"link":r["channel_link"],"target":r["target_members"],"joined":r["verified_joins"],"reward":str(r["reward_per_join"]),"is_test":r["is_test"],"status":r["my_status"]} for r, is_channel in zip(rows, allowed) if is_channel]
    return json_response({"campaigns":campaigns})


async def api_submit_task(request):
    uid=request["tg_user"]["id"]; data=await body_json(request)
    try: tid=int(data.get("task_id")); proof=str(data.get("proof","")).strip()
    except Exception: raise web.HTTPBadRequest(text="Invalid task")
    if not proof or len(proof)>2000: raise web.HTTPBadRequest(text="Proof is required (max 2000 characters)")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            exists=await c.fetchval("SELECT 1 FROM tasks WHERE task_id=$1 AND active=TRUE",tid)
            if not exists: raise web.HTTPNotFound(text="Task not found")
            sid=await c.fetchval("""INSERT INTO submissions(user_id,task_id,proof) VALUES($1,$2,$3)
              ON CONFLICT(user_id,task_id) WHERE status IN ('pending','approved') DO NOTHING RETURNING submission_id""",uid,tid,proof)
    if not sid: return json_response({"ok":False,"message":"You already submitted this task."},409)
    return json_response({"ok":True,"submission_id":sid,"message":"Task proof submitted."})


async def api_create_campaign(request):
    """Create a funded campaign using the same rules as main.py."""
    uid = request["tg_user"]["id"]
    data = await body_json(request)

    title = " ".join(str(data.get("title", "")).split())
    link = str(data.get("channel_link") or data.get("link") or "").strip()
    if not title or len(title) > 200:
        raise web.HTTPBadRequest(text="Enter a campaign title (max 200 characters).")

    raw_target = data.get("target_members")
    if isinstance(raw_target, bool):
        raise web.HTTPBadRequest(text="Target members must be a whole number.")
    try:
        target = int(raw_target)
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Target members must be a whole number.")
    if str(raw_target).strip() not in (str(target), f"{target}.0"):
        raise web.HTTPBadRequest(text="Target members must be a whole number.")
    if target < 1 or target > 100000:
        raise web.HTTPBadRequest(text="Target members must be between 1 and 100,000.")

    if not link.startswith("https://t.me/") or link.startswith("https://t.me/+"):
        raise web.HTTPBadRequest(text="Use a public Telegram link like https://t.me/yourchannel.")

    raw_reward = data.get("reward_per_join")
    if isinstance(raw_reward, float):
        raise web.HTTPBadRequest(text="Send reward per join as a decimal string.")
    try:
        reward = parse_amount(raw_reward)
    except web.HTTPException as exc:
        raise web.HTTPBadRequest(text=getattr(exc, "text", None) or "Invalid reward per join.")
    if reward < Decimal("0.001"):
        raise web.HTTPBadRequest(text="Reward per join must be at least 0.001 USDT.")

    try:
        chat = await core.get_public_chat(link)
    except ValueError as exc:
        messages = {
            "Use a public Telegram channel link": "Use a public link like https://t.me/yourchannel. Invite links are not supported.",
            "Invalid link": "That Telegram link is not valid.",
            "Not a public channel": "Campaigns can only promote public Telegram channels, not groups.",
            "Bot must be admin": "The EarnWave bot must be an administrator of that public channel.",
        }
        raise web.HTTPBadRequest(text=messages.get(str(exc), str(exc)))
    except Exception as exc:
        print("Mini App campaign channel validation error:", repr(exc))
        raise web.HTTPBadRequest(text="Could not validate the channel. Check the public t.me link and bot admin rights.")

    budget = (reward * Decimal(target)).quantize(Decimal("0.00000001"))
    if budget < Decimal("1"):
        raise web.HTTPBadRequest(text="Campaign budget must be at least 1 USDT.")

    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            wallet = await c.fetchrow(
                "SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",
                uid,
            )
            available = wallet["available"] if wallet else Decimal("0")
            if not wallet or available < budget:
                raise web.HTTPBadRequest(
                    text=f"Insufficient advertiser balance. Required: {budget:.8f} USDT; available: {available:.8f} USDT."
                )

            await c.execute(
                """UPDATE advertiser_wallets
                   SET available=available-$1, reserved=reserved+$1, updated_at=NOW()
                   WHERE user_id=$2""",
                budget,
                uid,
            )
            cid = await c.fetchval(
                """INSERT INTO campaigns(
                       advertiser_id,title,channel_link,target_members,
                       reward_per_join,total_budget,chat_id,status,is_test,budget_reserved
                   ) VALUES($1,$2,$3,$4,$5,$6,$7,'pending_payment',FALSE,TRUE)
                   RETURNING campaign_id""",
                uid,
                title,
                link,
                target,
                reward,
                budget,
                str(chat.id),
            )

    for aid in core.ADMIN_IDS:
        try:
            await core.bot.send_message(
                aid,
                f"Campaign #{cid}: {title}\nAdvertiser: {uid}\n{link}\nBudget: {budget} USDT\nUse /campaigns to review.",
            )
        except Exception:
            pass

    return json_response({
        "ok": True,
        "id": cid,
        "total_budget": format(budget, "f"),
        "message": f"Campaign #{cid} created. {budget} USDT reserved. Awaiting admin approval.",
    })


async def api_my_campaigns(request):
    """Return campaigns owned by the signed-in advertiser, including terminal states."""
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""SELECT campaign_id,title,channel_link,target_members,verified_joins,
          reward_per_join,total_budget,spent,status,budget_reserved,created_at,updated_at
          FROM campaigns WHERE advertiser_id=$1 ORDER BY campaign_id DESC LIMIT 100""", uid)
    items=[]
    for r in rows:
        remaining = max(Decimal("0"), r["total_budget"] - r["spent"])
        items.append({"id":r["campaign_id"],"title":r["title"],"link":r["channel_link"],
          "target":r["target_members"],"joined":r["verified_joins"],
          "reward":str(r["reward_per_join"]),"budget":str(r["total_budget"]),
          "spent":str(r["spent"]),"remaining":str(remaining),"status":r["status"],
          "budget_reserved":bool(r["budget_reserved"]),
          "created_at":r["created_at"].isoformat() if r["created_at"] else ""})
    return json_response({"campaigns":items})


async def api_join_campaign(request):
    uid=request["tg_user"]["id"]; cid=path_integer(request, "cid")
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT campaign_id,title,channel_link,chat_id,target_members,verified_joins FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE",cid)
        if not camp: raise web.HTTPNotFound(text="Campaign not found")
        if camp["verified_joins"]>=camp["target_members"]: raise web.HTTPConflict(text="Campaign target reached")
        if not await _campaign_is_public_channel(camp["chat_id"]):
            raise web.HTTPForbidden(text="Only public Telegram channel campaigns are supported.")
        await c.execute("INSERT INTO campaign_joins(campaign_id,user_id) VALUES($1,$2) ON CONFLICT DO NOTHING",cid,uid)
        status=await c.fetchval("SELECT status FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
    return json_response({"ok":True,"status":status,"link":camp["channel_link"],"message":"Join the channel, then return and tap Verify."})


async def api_verify_campaign(request):
    uid=request["tg_user"]["id"]; cid=path_integer(request, "cid")
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT * FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE",cid)
        join=await c.fetchrow("SELECT * FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
    if not camp or not join: raise web.HTTPNotFound(text="Campaign/join request not found")
    if not await _campaign_is_public_channel(camp["chat_id"]):
        raise web.HTTPForbidden(text="Only public Telegram channel campaigns are supported.")
    if join["status"]=="approved": return json_response({"ok":True,"message":"Already verified."})
    if join["status"]!="pending": raise web.HTTPConflict(text="Join request is not pending")
    try:
        member=await core.bot.get_chat_member(camp["chat_id"],uid)
        is_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
    except Exception:
        raise web.HTTPBadGateway(text="Telegram could not verify membership. Try again later.")
    if not is_member: raise web.HTTPForbidden(text="Join the channel first, then retry.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            campaign=await c.fetchrow("SELECT * FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE FOR UPDATE",cid)
            j=await c.fetchrow("SELECT * FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2 FOR UPDATE",cid,uid)
            if not campaign or not j or j["status"]!="pending": raise web.HTTPConflict(text="Request already processed")
            if campaign["verified_joins"]>=campaign["target_members"]: raise web.HTTPConflict(text="Campaign target reached")
            reward=campaign["reward_per_join"]; spent=campaign["spent"]+reward
            if spent>campaign["total_budget"]: raise web.HTTPConflict(text="Campaign budget exhausted")
            points=0 if campaign["is_test"] else int((reward*core.POINTS_PER_USDT).to_integral_value(rounding=core.ROUND_DOWN))
            if not campaign["is_test"] and points<1: raise web.HTTPBadRequest(text="Reward is too small")
            if not campaign["is_test"]:
                w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
                if not w or w["reserved"]<reward: raise web.HTTPConflict(text="Campaign accounting needs admin review")
            await c.execute("UPDATE campaign_joins SET status='approved' WHERE join_id=$1",j["join_id"])
            await c.execute("UPDATE campaigns SET verified_joins=verified_joins+1,spent=spent+$1,updated_at=NOW() WHERE campaign_id=$2",reward,cid)
            if not campaign["is_test"]:
                await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward,campaign["advertiser_id"])
                if points:
                    await core.apply_points(c, uid, points, "campaign", "campaign_join", str(j["join_id"]), f"campaign_join:{j['join_id']}")
            if campaign["verified_joins"]+1>=campaign["target_members"]:
                remaining=campaign["total_budget"]-spent
                await c.execute("UPDATE campaigns SET status='completed',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",cid)
                if not campaign["is_test"] and campaign["budget_reserved"] and remaining>0:
                    w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
                    if not w or w["reserved"]<remaining: raise web.HTTPConflict(text="Campaign refund accounting mismatch")
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",remaining,campaign["advertiser_id"])
    return json_response({"ok":True,"points_awarded":points,"message":"Test membership verified; no points awarded." if campaign["is_test"] else f"Membership verified! +{points} points."})


async def api_wallet(request):
    uid=request["tg_user"]["id"]; w=await core.ensure_wallet(uid)
    return json_response({"available":f"{w['available']:.2f}","reserved":f"{w['reserved']:.2f}",
      "min_withdraw":str(await core.get_setting("adv_min_withdraw","5")),
      "trc20":str(await core.get_setting("deposit_address_TRC20",core.USDT_TRC20_ADDRESS) or ""),
      "bep20":str(await core.get_setting("deposit_address_BEP20",core.USDT_BEP20_ADDRESS) or "")})


async def api_history(request):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        w=await c.fetch("SELECT withdrawal_id,amount,wallet,status,txid,created_at FROM withdrawals WHERE user_id=$1 ORDER BY withdrawal_id DESC LIMIT 15",uid)
        a=await c.fetch("SELECT tx_id,tx_type,amount,network,status,created_at FROM advertiser_transactions WHERE user_id=$1 ORDER BY tx_id DESC LIMIT 15",uid)
        ledger = await c.fetch(
        """SELECT ledger_id, delta, reason, created_at FROM points_ledger
           WHERE user_id=$1 AND reason <> 'withdraw_hold'
           ORDER BY ledger_id DESC LIMIT 25""", uid)
    def signed_points(value):
        number = int(value)
        if number == 0:
            return "No points"
        return f"{number:+,} points"
    items=[]
    for r in w: items.append({"id":r["withdrawal_id"],"type":"Withdrawal","amount":f"{int(r['amount']):,} points","network":r["wallet"].split("|",1)[0],"status":r["status"],"txid":r["txid"] or "","created_at":r["created_at"].isoformat()})
    for r in a:
        kind = str(r["tx_type"] or "")
        title = "Deposit" if kind == "deposit" else "Withdrawal" if kind == "withdrawal" else kind.replace("_", " ").title()
        items.append({"id":r["tx_id"],"type":title,"amount":f"{Decimal(r['amount']):,.2f} USDT","network":r["network"] or "","status":r["status"],"txid":"","created_at":r["created_at"].isoformat()})
    labels = {
        "ad_monetag": "Watched an ad",
        "ad_adsun": "Watched an ad",
        "ad_monetag_capped": "Watched an ad",
        "ad_adsun_capped": "Watched an ad",
        "task": "Task reward",
        "campaign": "Campaign reward",
        "referral": "Friend joined",
        "admin": "Adjustment",
        "withdraw_refund": "Refund",
    }
    for r in ledger:
        capped = str(r["reason"]).endswith("_capped")
        items.append({
            "id": r["ledger_id"],
            "type": labels.get(r["reason"], "Activity"),
            "amount": signed_points(r["delta"]),
            "network": "",
            "status": "daily limit" if capped else "posted",
            "txid": "",
            "created_at": r["created_at"].isoformat() if r["created_at"] else "",
        })
    items.sort(key=lambda x:x["created_at"],reverse=True)
    return json_response({"items":items[:25]})


async def api_withdraw(request):
    uid=request["tg_user"]["id"]; data=await body_json(request)
    try: amount=int(data.get("points")); network=str(data.get("network","")).upper(); wallet=str(data.get("wallet","")).strip()
    except Exception: raise web.HTTPBadRequest(text="Invalid withdrawal details")
    if amount<=0 or amount>9223372036854775807 or network not in {"TRC20","BEP20"} or not core.valid_wallet(network,wallet): raise web.HTTPBadRequest(text="Invalid withdrawal amount, network or wallet address")
    minimum=max(5000,int(await core.get_setting("min_withdraw",core.MIN_WITHDRAWAL)))
    if amount<minimum: raise web.HTTPBadRequest(text=f"Minimum withdrawal is {minimum} points")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            user=await c.fetchrow("SELECT points FROM users WHERE user_id=$1 FOR UPDATE",uid)
            pending=await c.fetchval("SELECT withdrawal_id FROM withdrawals WHERE user_id=$1 AND status IN ('pending','approved') LIMIT 1",uid)
            if pending: raise web.HTTPConflict(text="You already have a withdrawal request being processed.")
            if not user or user["points"]<amount: raise web.HTTPBadRequest(text="Insufficient points")
            wid=await c.fetchval("INSERT INTO withdrawals(user_id,amount,wallet) VALUES($1,$2,$3) RETURNING withdrawal_id",uid,amount,f"{network}|{wallet}")
            await core.apply_points(c, uid, -amount, "withdraw_hold", "withdrawal", str(wid), f"withdraw_hold:{wid}")
    return json_response({"ok":True,"id":wid,"message":"Withdrawal request submitted. Admin processes payment manually."})


async def api_advwithdraw(request):
    uid=request["tg_user"]["id"]; data=await body_json(request)
    amount=parse_amount(data.get("amount")); network=str(data.get("network","")).upper(); wallet=str(data.get("wallet","")).strip()
    if network not in {"TRC20","BEP20"} or not core.valid_wallet(network,wallet): raise web.HTTPBadRequest(text="Invalid network or wallet address")
    minimum=Decimal(str(await core.get_setting("adv_min_withdraw","5")))
    if amount<minimum: raise web.HTTPBadRequest(text=f"Minimum advertiser withdrawal is {minimum} USDT")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            w=await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
            if not w or w["available"]<amount: raise web.HTTPBadRequest(text="Insufficient advertiser balance")
            await c.execute("UPDATE advertiser_wallets SET available=available-$1,updated_at=NOW() WHERE user_id=$2",amount,uid)
            wid=await c.fetchval("INSERT INTO advertiser_withdrawals(user_id,amount,network,wallet) VALUES($1,$2,$3,$4) RETURNING withdrawal_id",uid,amount,network,wallet)
            await c.execute("INSERT INTO advertiser_transactions(user_id,tx_type,amount,network,reference,status,note) VALUES($1,'withdrawal',$2,$3,$4,'pending',$5)",uid,amount,network,wallet,f"Withdrawal request #{wid}")
    return json_response({"ok":True,"id":wid,"message":"Advertiser withdrawal request submitted."})


async def api_deposit_proof(request):
    uid=request["tg_user"]["id"]; data=await body_json(request)
    amount=parse_amount(data.get("amount")); network=str(data.get("network","")).upper(); txid=str(data.get("txid","")).strip()
    if network not in {"TRC20","BEP20"} or not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid network or transaction hash")
    txid=txid.lower().removeprefix("0x")
    async with core.db_pool.acquire() as c:
        tx=await c.fetchval("""INSERT INTO advertiser_transactions(user_id,tx_type,amount,network,reference,note)
          VALUES($1,'deposit',$2,$3,$4,'Mini App deposit proof') ON CONFLICT DO NOTHING RETURNING tx_id""",uid,amount,network,txid)
    if not tx: raise web.HTTPConflict(text="This TXID has already been submitted")
    for aid in core.ADMIN_IDS:
        try: await core.bot.send_message(aid,f"Mini App deposit #{tx}: user {uid}, {amount} USDT {network}, TXID {txid}. /deposits")
        except Exception: pass
    return json_response({"ok":True,"id":tx,"message":"Deposit proof submitted for on-chain verification."})


# Admin API endpoints
async def require_admin(request):
    if request["tg_user"]["id"] not in core.ADMIN_IDS: raise web.HTTPForbidden(text="Admin access required")
    return request["tg_user"]["id"]



async def admin_database_backup(request):
    """Admin-only, read-only full logical JSON export for the Free Postgres instance."""
    await require_admin(request)
    export = {
        "format": "earnwave-json-backup-v1",
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "tables": {},
    }
    async with core.db_pool.acquire() as c:
        export["database"] = await c.fetchval("SELECT current_database()")
        tables = await c.fetch(
            """SELECT tablename FROM pg_tables
               WHERE schemaname='public' ORDER BY tablename"""
        )
        for item in tables:
            table = item["tablename"]
            safe_table = table.replace('"', '""')
            rows = await c.fetchval(
                f'''SELECT COALESCE(jsonb_agg(to_jsonb(t)), '[]'::jsonb)
                    FROM "public"."{safe_table}" AS t'''
            )
            export["tables"][table] = json.loads(rows) if isinstance(rows, str) else (rows or [])
    raw = json.dumps(export, default=str, separators=(",", ":")).encode("utf-8")
    if len(raw) > 50 * 1024 * 1024:
        raise web.HTTPRequestEntityTooLarge(
            max_size=50 * 1024 * 1024, actual_size=len(raw),
            text="Backup is larger than the in-app export limit. Use pg_dump from a computer."
        )
    compressed = gzip.compress(raw, compresslevel=6)
    filename = time.strftime("earnwave-backup-%Y%m%d-%H%M%S.json.gz", time.gmtime())
    return web.Response(
        body=compressed,
        content_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


async def admin_finance(request):
    """Read-only picture of liabilities and points issued. Platform revenue is 0 until a fee exists."""
    await require_admin(request)
    start = core.utc_day_start()
    sources = ("ad_monetag", "ad_adsun", "task", "campaign", "referral", "admin")
    async with core.db_pool.acquire() as c:
        points = int(await c.fetchval("SELECT COALESCE(SUM(points),0) FROM users") or 0)
        available = await c.fetchval("SELECT COALESCE(SUM(available),0) FROM advertiser_wallets")
        reserved = await c.fetchval("SELECT COALESCE(SUM(reserved),0) FROM advertiser_wallets")
        pending_deposits = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending'""")
        pending_withdrawals = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS points
               FROM withdrawals WHERE status='pending'""")
        approved_withdrawals = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS points
               FROM withdrawals WHERE status='approved'""")
        pending_adv = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_withdrawals WHERE status='pending'""")
        approved_adv = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_withdrawals WHERE status='approved'""")
        issued_rows = await c.fetch(
            """SELECT reason,
                      COALESCE(SUM(delta) FILTER (WHERE delta > 0), 0) AS total_points,
                      COALESCE(SUM(delta) FILTER (WHERE delta > 0 AND created_at >= $1), 0) AS today_points
               FROM points_ledger
               WHERE reason = ANY($2::text[])
               GROUP BY reason""",
            start, list(sources),
        )
    issued = {name: {"today": 0, "total": 0} for name in sources}
    for row in issued_rows:
        issued[row["reason"]] = {"today": int(row["today_points"]), "total": int(row["total_points"])}
    def usdt_points(value):
        return f"{(Decimal(int(value)) / Decimal(1000)):.2f}"
    def usdt_amount(value):
        return f"{Decimal(value or 0):.2f}"
    return json_response({
        "day_boundary": "UTC",
        "user_points": points,
        "user_liability_usdt": usdt_points(points),
        "advertiser_available_usdt": usdt_amount(available),
        "advertiser_reserved_usdt": usdt_amount(reserved),
        "platform_revenue_usdt": "0.00",
        "pending_deposits": {"count": int(pending_deposits["count"]), "usdt": usdt_amount(pending_deposits["amount"])},
        "pending_withdrawals": {"count": int(pending_withdrawals["count"]), "points": int(pending_withdrawals["points"]), "usdt": usdt_points(pending_withdrawals["points"])},
        "approved_withdrawals": {"count": int(approved_withdrawals["count"]), "points": int(approved_withdrawals["points"]), "usdt": usdt_points(approved_withdrawals["points"])},
        "pending_advertiser_withdrawals": {"count": int(pending_adv["count"]), "usdt": usdt_amount(pending_adv["amount"])},
        "approved_advertiser_withdrawals": {"count": int(approved_adv["count"]), "usdt": usdt_amount(approved_adv["amount"])},
        "issued": issued,
    })


async def admin_summary(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        data={"users":await c.fetchval("SELECT COUNT(*) FROM users"),"points":await c.fetchval("SELECT COALESCE(SUM(points),0) FROM users"),
          "pending_withdrawals":await c.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='pending'"),
          "pending_deposits":await c.fetchval("SELECT COUNT(*) FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending'"),
          "pending_submissions":await c.fetchval("SELECT COUNT(*) FROM submissions WHERE status='pending'"),
          "pending_campaigns":await c.fetchval("SELECT COUNT(*) FROM campaigns WHERE status IN ('pending_payment','pending_review')")}
    return json_response(data)

async def admin_list(request):
    await require_admin(request); kind=request.match_info["kind"]
    async with core.db_pool.acquire() as c:
        if kind=="users": rows=await c.fetch("SELECT user_id,points,is_banned FROM users ORDER BY user_id DESC LIMIT 100")
        elif kind=="submissions": rows=await c.fetch("SELECT submission_id,user_id,task_id,proof,status FROM submissions WHERE status='pending' ORDER BY submission_id DESC LIMIT 100")
        elif kind=="withdrawals": rows=await c.fetch("SELECT withdrawal_id,user_id,amount,wallet,status,txid FROM withdrawals WHERE status IN ('pending','approved') ORDER BY withdrawal_id DESC LIMIT 100")
        elif kind=="deposits": rows=await c.fetch("SELECT tx_id,user_id,amount,network,reference,status FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending' ORDER BY tx_id DESC LIMIT 100")
        elif kind=="campaigns": rows=await c.fetch("SELECT campaign_id,advertiser_id,title,channel_link,total_budget,status FROM campaigns WHERE status IN ('pending_payment','pending_review','active') ORDER BY campaign_id DESC LIMIT 100")
        elif kind=="advwithdrawals": rows=await c.fetch("SELECT withdrawal_id,user_id,amount,network,wallet,status,txid FROM advertiser_withdrawals WHERE status IN ('pending','approved') ORDER BY withdrawal_id DESC LIMIT 100")
        else: raise web.HTTPNotFound(text="Unknown list")
    result=[]
    for r in rows: result.append({k:(str(v) if isinstance(v,Decimal) else v.isoformat() if hasattr(v,"isoformat") else v) for k,v in dict(r).items()})
    return json_response({"items":result})

async def admin_action(request):
    await require_admin(request); data=await body_json(request); action=request.match_info["action"]
    try: item_id=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid ID")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action in ("ban-user", "unban-user"):
                if item_id in core.ADMIN_IDS:
                    raise web.HTTPForbidden(text="Administrator accounts cannot be changed here")
                r = await c.fetchrow("UPDATE users SET is_banned=$1 WHERE user_id=$2 RETURNING user_id,is_banned",
                                     action == "ban-user", item_id)
                if not r: raise web.HTTPNotFound(text="User not found")
            elif action == "adjust-user-points":
                if item_id in core.ADMIN_IDS:
                    raise web.HTTPForbidden(text="Administrator balances cannot be changed here")
                try: delta = int(data.get("points"))
                except Exception: raise web.HTTPBadRequest(text="Points adjustment must be an integer")
                if delta == 0 or abs(delta) > 1000000000:
                    raise web.HTTPBadRequest(text="Enter a non-zero adjustment up to 1 billion points")
                note = str(data.get("note", "Admin adjustment")).strip()[:250] or "Admin adjustment"
                user = await c.fetchrow("SELECT points FROM users WHERE user_id=$1 FOR UPDATE", item_id)
                if not user: raise web.HTTPNotFound(text="User not found")
                new_balance = user["points"] + delta
                if new_balance < 0: raise web.HTTPBadRequest(text="Adjustment would make the balance negative")
                if new_balance > 9223372036854775807: raise web.HTTPBadRequest(text="Adjustment exceeds the maximum points balance")
                adjustment_id = await c.fetchval("""INSERT INTO admin_point_adjustments(admin_id,user_id,delta,note)
                  VALUES($1,$2,$3,$4) RETURNING adjustment_id""", request["tg_user"]["id"], item_id, delta, note)
                await core.apply_points(c, item_id, delta, "admin", "admin_adjustment", str(adjustment_id), f"admin_adjust:{adjustment_id}")
            elif action in ("approve-submission","reject-submission"):
                r=await c.fetchrow("SELECT s.user_id,t.reward FROM submissions s JOIN tasks t USING(task_id) WHERE s.submission_id=$1 AND s.status='pending' FOR UPDATE OF s",item_id)
                if not r: raise web.HTTPNotFound(text="Pending submission not found")
                status="approved" if action.startswith("approve") else "rejected"
                await c.execute("UPDATE submissions SET status=$1 WHERE submission_id=$2",status,item_id)
                if status=="approved":
                    await core.apply_points(c, r["user_id"], r["reward"], "task", "submission", str(item_id), f"task_approve:{item_id}")
            elif action in ("approve-withdrawal","reject-withdrawal"):
                status="approved" if action.startswith("approve") else "rejected"
                r=await c.fetchrow("UPDATE withdrawals SET status=$1 WHERE withdrawal_id=$2 AND status='pending' RETURNING user_id,amount",status,item_id)
                if not r: raise web.HTTPNotFound(text="Pending withdrawal not found")
                if status=="rejected":
                    await core.apply_points(c, r["user_id"], r["amount"], "withdraw_refund", "withdrawal", str(item_id), f"withdraw_refund:{item_id}")
            elif action=="mark-withdrawal-paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,item_id)
                if not r: raise web.HTTPNotFound(text="Approved withdrawal not found or TXID already used")
            elif action in ("approve-campaign","reject-campaign"):
                if action=="approve-campaign":
                    r=await c.fetchrow("UPDATE campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1 AND status='pending_payment' AND is_test=FALSE RETURNING campaign_id",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                else:
                    r=await c.fetchrow("SELECT advertiser_id,total_budget,budget_reserved FROM campaigns WHERE campaign_id=$1 AND status IN ('pending_payment','pending_review') FOR UPDATE",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                    await c.execute("UPDATE campaigns SET status='rejected',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",item_id)
                    if r["budget_reserved"]:
                        w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not w or w["reserved"]<r["total_budget"]: raise web.HTTPConflict(text="Reserved balance mismatch")
                        await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",r["total_budget"],r["advertiser_id"])
            else: raise web.HTTPNotFound(text="Unknown action")
    return json_response({"ok":True,"message":"Action completed."})


async def admin_deposit_action(request):
    await require_admin(request); data=await body_json(request)
    try: tid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid deposit ID")
    async with core.db_pool.acquire() as c:
        row=await c.fetchrow("SELECT * FROM advertiser_transactions WHERE tx_id=$1 AND tx_type='deposit' AND status='pending'",tid)
    if not row: raise web.HTTPNotFound(text="Pending deposit not found")
    if data.get("action")=="reject":
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                current = await c.fetchrow("SELECT tx_id FROM advertiser_transactions WHERE tx_id=$1 AND tx_type='deposit' AND status='pending' FOR UPDATE", tid)
                if not current:
                    raise web.HTTPConflict(text="Deposit already processed")
                await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE tx_id=$1", tid)
        return json_response({"ok":True,"message":"Deposit rejected."})
    try:
        verified=await core.verify_deposit_on_blockchain(row["network"],row["reference"],row["amount"])
    except Exception as e:
        print("Mini App deposit verification error:",repr(e)); raise web.HTTPBadGateway(text="Blockchain verification unavailable; no funds credited")
    if not verified: raise web.HTTPBadRequest(text="Blockchain verification failed; no funds credited")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",row["reference"].lower())
            vip_reused=await c.fetchval("""SELECT 1 FROM vip_purchase_orders
                WHERE network=$1 AND LOWER(txid)=$2 AND status IN ('pending','approved') LIMIT 1""",
                row["network"],row["reference"].lower())
            if vip_reused: raise web.HTTPConflict(text="This transaction hash is already reserved for a VIP membership payment.")
            current=await c.fetchrow("SELECT * FROM advertiser_transactions WHERE tx_id=$1 AND status='pending' FOR UPDATE",tid)
            if not current: raise web.HTTPConflict(text="Deposit already processed")
            await c.execute("UPDATE advertiser_transactions SET status='approved' WHERE tx_id=$1",tid)
            await c.execute("INSERT INTO advertiser_wallets(user_id,available) VALUES($1,$2) ON CONFLICT(user_id) DO UPDATE SET available=advertiser_wallets.available+EXCLUDED.available,updated_at=NOW()",row["user_id"],row["amount"])
    return json_response({"ok":True,"message":f"Verified and credited {row['amount']} USDT."})


async def admin_advwithdraw_action(request):
    await require_admin(request); data=await body_json(request)
    try: wid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid ID")
    action=data.get("action")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action=="approve":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='approved' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id",wid)
                if r: await c.execute("UPDATE advertiser_transactions SET status='approved' WHERE note=$1 AND status='pending'",f"Withdrawal request #{wid}")
            elif action=="reject":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='rejected' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid)
                if r:
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,updated_at=NOW() WHERE user_id=$2",r["amount"],r["user_id"])
                    await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE note=$1",f"Withdrawal request #{wid}")
            elif action=="paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,wid)
                if r: await c.execute("UPDATE advertiser_transactions SET status='paid' WHERE note=$1",f"Withdrawal request #{wid}")
            else: raise web.HTTPBadRequest(text="Unknown action")
            if not r: raise web.HTTPNotFound(text="Request not found or already processed")
    return json_response({"ok":True,"message":"Advertiser withdrawal updated."})


async def admin_add_task(request):
    await require_admin(request); data=await body_json(request)
    try: reward=int(data.get("reward")); title=str(data.get("title","")).strip()
    except Exception: raise web.HTTPBadRequest(text="Invalid task")
    if reward<=0 or reward>9223372036854775807 or not title or len(title)>250: raise web.HTTPBadRequest(text="Enter a valid title and reward")
    async with core.db_pool.acquire() as c: tid=await c.fetchval("INSERT INTO tasks(title,reward) VALUES($1,$2) RETURNING task_id",title,reward)
    return json_response({"ok":True,"id":tid})


async def admin_task_action(request):
    await require_admin(request); data=await body_json(request)
    try: tid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid task ID")
    async with core.db_pool.acquire() as c: r=await c.fetchrow("UPDATE tasks SET active=FALSE WHERE task_id=$1 RETURNING task_id",tid)
    if not r: raise web.HTTPNotFound(text="Task not found")
    return json_response({"ok":True})


async def index(request):
    return web.FileResponse(WEB_DIR / "index.html")



async def privacy_page(request):
    file_path = WEB_DIR / "privacy.html"

    if not file_path.is_file():
        raise web.HTTPNotFound(text="Privacy Policy file not found")

    return web.Response(
        body=file_path.read_bytes(),
        content_type="text/html",
        charset="utf-8"
    )


async def terms_page(request):
    file_path = WEB_DIR / "terms.html"

    if not file_path.is_file():
        raise web.HTTPNotFound(text="Terms & Conditions file not found")

    return web.Response(
        body=file_path.read_bytes(),
        content_type="text/html",
        charset="utf-8"
    )


async def create_web_app():
    app=web.Application(middlewares=[auth_middleware], client_max_size=1024*1024)
    app.router.add_get("/", index)
    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    app.router.add_get("/privacy.html", privacy_page)
    app.router.add_get("/terms.html", terms_page)
    app.router.add_static("/assets/", WEB_DIR, show_index=False)
    app.router.add_get("/health", lambda r: web.Response(text="EarnWave Mini App is running"))
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/membership", api_membership)
    app.router.add_post("/api/membership/purchase", api_membership_purchase)
    app.router.add_post("/api/vip-support", api_vip_support_create)
    app.router.add_get("/api/admin/vip-support", admin_vip_support_list)
    app.router.add_post("/api/admin/vip-support-action", admin_vip_support_action)
    app.router.add_get("/api/admin/vip-stars-orders", admin_vip_stars_orders)
    app.router.add_post("/api/admin/vip-stars-refund", admin_vip_stars_refund)
    app.router.add_get("/api/admin/vip-overview", admin_vip_overview)
    app.router.add_get("/api/admin/vip-plans", admin_vip_plans)
    app.router.add_post("/api/admin/vip-plans", admin_vip_plan_save)
    app.router.add_post("/api/admin/vip-membership", admin_vip_membership_action)
    app.router.add_get("/api/tasks", api_tasks)
    app.router.add_post("/api/tasks/submit", api_submit_task)
    app.router.add_get("/api/campaigns", api_campaigns)
    app.router.add_get("/api/my-campaigns", api_my_campaigns)
    app.router.add_post("/api/campaigns/create", api_create_campaign)
    app.router.add_post("/api/campaigns/{cid}/join", api_join_campaign)
    app.router.add_post("/api/campaigns/{cid}/verify", api_verify_campaign)
    app.router.add_get("/api/wallet", api_wallet)
    app.router.add_get("/api/history", api_history)
    app.router.add_post("/api/withdraw", api_withdraw)
    app.router.add_post("/api/advwithdraw", api_advwithdraw)
    app.router.add_post("/api/deposit-proof", api_deposit_proof)
    app.router.add_get("/api/admin/backup", admin_database_backup)
    app.router.add_get("/api/admin/summary", admin_summary)
    app.router.add_get("/api/admin/finance", admin_finance)
    app.router.add_get("/api/admin/{kind}", admin_list)
    app.router.add_post("/api/admin/action/{action}", admin_action)
    app.router.add_post("/api/admin/deposit-action", admin_deposit_action)
    app.router.add_post("/api/admin/advwithdraw-action", admin_advwithdraw_action)
    app.router.add_post("/api/admin/tasks", admin_add_task)
    app.router.add_post("/api/admin/tasks/deactivate", admin_task_action)
    app.router.add_get("/api/ads/status", api_ads_status)
    app.router.add_post("/api/monetag/session", api_monetag_session)
    app.router.add_get("/monetag/postback", monetag_postback)
    app.router.add_get("/adsun/reward", adsun_reward)
    return app


async def main():
    if not MINI_APP_URL:
        raise RuntimeError("Set MINI_APP_URL to the public HTTPS URL of this Render service")

    await core.setup_database()

    async with core.db_pool.acquire() as c:

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_plans(
            plan_id BIGSERIAL PRIMARY KEY,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            badge_label TEXT NOT NULL DEFAULT 'VIP',
            accent TEXT NOT NULL DEFAULT 'gold',
            duration_days INTEGER NOT NULL DEFAULT 30 CHECK(duration_days BETWEEN 1 AND 3650),
            price_usdt NUMERIC(20,8) NOT NULL DEFAULT 0 CHECK(price_usdt>=0),
            price_points BIGINT NOT NULL DEFAULT 0 CHECK(price_points>=0),
            allow_usdt BOOLEAN NOT NULL DEFAULT TRUE,
            allow_points BOOLEAN NOT NULL DEFAULT TRUE,
            price_stars INTEGER NOT NULL DEFAULT 0 CHECK(price_stars>=0),
            allow_stars BOOLEAN NOT NULL DEFAULT TRUE,
            vip_badge_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            priority_support_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            early_access_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            benefits TEXT[] NOT NULL DEFAULT '{}',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE TABLE IF NOT EXISTS vip_memberships(
            membership_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            status TEXT NOT NULL CHECK(status IN ('active','expired','revoked','superseded')),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL,
            granted_by BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_usdt BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ALTER COLUMN allow_usdt SET DEFAULT FALSE""")
        await c.execute("""UPDATE vip_plans SET allow_usdt=FALSE WHERE allow_usdt IS DISTINCT FROM FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_points BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ALTER COLUMN allow_points SET DEFAULT FALSE""")
        await c.execute("""UPDATE vip_plans SET allow_points=FALSE WHERE allow_points IS DISTINCT FROM FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS price_stars INTEGER NOT NULL DEFAULT 0 CHECK(price_stars>=0)""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_stars BOOLEAN NOT NULL DEFAULT TRUE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS vip_badge_enabled BOOLEAN NOT NULL DEFAULT TRUE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS priority_support_enabled BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS early_access_enabled BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_memberships_user_status_idx
            ON vip_memberships(user_id,status,expires_at DESC)""")
        await c.execute("""INSERT INTO vip_plans(code,name,badge_label,accent,sort_order)
            VALUES('bronze','Bronze','VIP BRONZE','bronze',10),
                  ('silver','Silver','VIP SILVER','silver',20),
                  ('gold','Gold','VIP GOLD','gold',30),
                  ('diamond','Diamond','VIP DIAMOND','diamond',40),
                  ('elite','Elite','VIP ELITE','violet',50)
            ON CONFLICT(code) DO NOTHING""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_support_tickets(
            ticket_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            membership_id BIGINT NOT NULL REFERENCES vip_memberships(membership_id),
            subject VARCHAR(100) NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','in_progress','resolved','closed')),
            admin_note TEXT,
            handled_by BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_support_user_created_idx ON vip_support_tickets(user_id,created_at DESC)""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_support_status_created_idx ON vip_support_tickets(status,created_at DESC)""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_purchase_orders(
            order_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            duration_days INTEGER NOT NULL DEFAULT 30 CHECK(duration_days BETWEEN 1 AND 3650),
            payment_method TEXT NOT NULL CHECK(payment_method IN ('points','usdt')),
            amount_usdt NUMERIC(20,8),
            amount_points BIGINT,
            network TEXT,
            txid TEXT,
            status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','paid')),
            membership_id BIGINT REFERENCES vip_memberships(membership_id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reviewed_at TIMESTAMPTZ,
            reviewed_by BIGINT
        )""")
        await c.execute("""ALTER TABLE vip_purchase_orders ADD COLUMN IF NOT EXISTS duration_days INTEGER NOT NULL DEFAULT 30""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_purchase_unique_txid
            ON vip_purchase_orders(network,LOWER(txid)) WHERE txid IS NOT NULL""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_purchase_user_created_idx
            ON vip_purchase_orders(user_id,created_at DESC)""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_stars_orders(
            order_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            duration_days INTEGER NOT NULL CHECK(duration_days BETWEEN 1 AND 3650),
            amount_stars INTEGER NOT NULL CHECK(amount_stars>0),
            invoice_payload TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending'
              CHECK(status IN ('pending','paid','cancelled','refund_pending','refunded')),
            membership_id BIGINT REFERENCES vip_memberships(membership_id),
            telegram_payment_charge_id TEXT,
            provider_payment_charge_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            paid_at TIMESTAMPTZ,
            refunded_at TIMESTAMPTZ
        )""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_stars_unique_telegram_charge
            ON vip_stars_orders(telegram_payment_charge_id) WHERE telegram_payment_charge_id IS NOT NULL""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_stars_one_pending_per_tier
            ON vip_stars_orders(user_id,plan_code) WHERE status='pending'""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_stars_user_created_idx
            ON vip_stars_orders(user_id,created_at DESC)""")

        await c.execute("""CREATE TABLE IF NOT EXISTS monetag_ad_sessions(
            ymid TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            processed_at TIMESTAMPTZ
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS adsun_reward_events(
            event_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            block_id TEXT NOT NULL,
            reward_timestamp BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id,block_id,reward_timestamp)
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS admin_point_adjustments(
            adjustment_id BIGSERIAL PRIMARY KEY,
            admin_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            delta BIGINT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")

    runner = web.AppRunner(await create_web_app())
    await runner.setup()

    port = int(os.getenv("PORT", "10000"))
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()

    print(f"EarnWave Mini App listening on port {port}")

    # The Mini App must stay up even if Telegram is briefly unreachable.
    # Polling is what makes the bot answer /start and the menu commands;
    # do not also run `python main.py` or the two processes will conflict.
    bot_task = asyncio.create_task(_run_bot())
    try:
        await asyncio.Event().wait()
    finally:
        bot_task.cancel()
        try:
            await bot_task
        except asyncio.CancelledError:
            pass
        await runner.cleanup()
        await core.bot.session.close()
        await core.db_pool.close()


async def _run_bot():
    core.dp.pre_checkout_query.register(vip_stars_pre_checkout)
    core.dp.message.register(vip_stars_successful_payment,F.successful_payment)
    core.dp.message.register(vip_stars_pay_support,Command("paysupport"))
    try:
        await core.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Open EarnWave",
                web_app=WebAppInfo(url=MINI_APP_URL),
            )
        )
        print("Telegram menu button points at the Mini App")
    except Exception as exc:
        print("Telegram menu button was not updated:", repr(exc))
    try:
        print("Starting Telegram bot polling")
        await core.dp.start_polling(core.bot, handle_signals=False, close_bot_session=False)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print("Telegram bot polling stopped:", repr(exc))


if __name__ == "__main__":
    asyncio.run(main())
