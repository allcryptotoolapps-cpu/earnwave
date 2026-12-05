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
from aiogram.types import (
    KeyboardButton, ReplyKeyboardMarkup, WebAppInfo,
    MenuButtonWebApp, InlineKeyboardMarkup, InlineKeyboardButton,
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


async def api_daily_checkin(request):
    uid = request["tg_user"]["id"]
    today = core.utc_day_start().date()
    base_reward = max(1, int(await core.get_setting("daily_checkin_reward", 10)))
    weekly_bonus = max(0, int(await core.get_setting("daily_checkin_weekly_bonus", 40)))

    async with core.db_pool.acquire() as c:
        async with c.transaction():
            await c.fetchrow("SELECT user_id FROM users WHERE user_id=$1 FOR UPDATE", uid)
            today_row = await c.fetchrow(
                """SELECT streak_day,reward_points FROM daily_checkins
                   WHERE user_id=$1 AND checkin_date=$2""", uid, today)
            if today_row:
                last = await c.fetchrow(
                    """SELECT checkin_date,streak_day FROM daily_checkins
                       WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1""", uid)
                return json_response({
                    "claimed": True, "already_claimed": True,
                    "streak_day": int(today_row["streak_day"]),
                    "reward_points": int(today_row["reward_points"]),
                    "base_reward": base_reward, "weekly_bonus": weekly_bonus,
                    "next_reset": "00:00 UTC",
                })

            previous = await c.fetchrow(
                """SELECT checkin_date,streak_day FROM daily_checkins
                   WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1""", uid)
            if previous and (today - previous["checkin_date"]).days == 1:
                streak_day = (int(previous["streak_day"]) % 7) + 1
            else:
                streak_day = 1
            reward = base_reward + (weekly_bonus if streak_day == 7 else 0)
            row = await c.fetchrow(
                """INSERT INTO daily_checkins(user_id,checkin_date,streak_day,reward_points)
                   VALUES($1,$2,$3,$4)
                   ON CONFLICT(user_id,checkin_date) DO NOTHING
                   RETURNING checkin_id""", uid, today, streak_day, reward)
            if not row:
                raise web.HTTPConflict(text="Today's check-in has already been claimed.")
            await core.apply_points(
                c, uid, reward, "daily_checkin", "daily_checkin",
                str(row["checkin_id"]), f"daily_checkin:{uid}:{today.isoformat()}")
            balance = await c.fetchval("SELECT points FROM users WHERE user_id=$1", uid)

    return json_response({
        "claimed": True, "already_claimed": False,
        "streak_day": streak_day, "reward_points": reward,
        "base_reward": base_reward, "weekly_bonus": weekly_bonus,
        "balance": int(balance), "next_reset": "00:00 UTC",
    })


async def api_daily_checkin_status(request):
    uid = request["tg_user"]["id"]
    today = core.utc_day_start().date()
    base_reward = max(1, int(await core.get_setting("daily_checkin_reward", 10)))
    weekly_bonus = max(0, int(await core.get_setting("daily_checkin_weekly_bonus", 40)))
    async with core.db_pool.acquire() as c:
        today_row = await c.fetchrow(
            "SELECT streak_day,reward_points FROM daily_checkins WHERE user_id=$1 AND checkin_date=$2",
            uid, today)
        last = await c.fetchrow(
            """SELECT checkin_date,streak_day FROM daily_checkins
               WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1""", uid)
    if today_row:
        streak = int(today_row["streak_day"])
        claimed = True
        reward = int(today_row["reward_points"])
    else:
        claimed = False
        reward = base_reward
        streak = ((int(last["streak_day"]) % 7) + 1
                  if last and (today - last["checkin_date"]).days == 1 else 1)
    return json_response({
        "claimed": claimed, "streak_day": streak,
        "reward_points": reward, "base_reward": base_reward,
        "weekly_bonus": weekly_bonus, "next_reset": "00:00 UTC",
    })


async def api_achievements(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        completed_tasks = int(await c.fetchval(
            "SELECT COUNT(*) FROM submissions WHERE user_id=$1 AND status='approved'", uid) or 0)
        referrals = int(await c.fetchval(
            "SELECT COUNT(*) FROM users WHERE referred_by=$1", uid) or 0)
        campaign_joins = int(await c.fetchval(
            "SELECT COUNT(*) FROM campaign_joins WHERE user_id=$1 AND status='approved'", uid) or 0)
        earned_points = int(await c.fetchval(
            "SELECT COALESCE(SUM(delta),0) FROM points_ledger WHERE user_id=$1 AND delta>0", uid) or 0)

    definitions = [
        ("first_task", "First Steps", "Complete your first approved task", completed_tasks, 1, "task"),
        ("task_ten", "Task Regular", "Complete 10 approved tasks", completed_tasks, 10, "task"),
        ("first_invite", "Connector", "Invite your first friend", referrals, 1, "referral"),
        ("invite_ten", "Community Builder", "Invite 10 friends", referrals, 10, "referral"),
        ("first_campaign", "Campaign Explorer", "Complete your first verified campaign", campaign_joins, 1, "campaign"),
        ("campaign_ten", "Campaign Regular", "Complete 10 verified campaigns", campaign_joins, 10, "campaign"),
        ("earned_1000", "First Thousand", "Earn 1,000 points in total", earned_points, 1000, "points"),
        ("earned_10000", "Five Figures", "Earn 10,000 points in total", earned_points, 10000, "points"),
    ]
    items = [{
        "id": key, "title": title, "description": description,
        "progress": min(int(current), target), "target": target,
        "unlocked": int(current) >= target, "category": category,
    } for key, title, description, current, target, category in definitions]
    return json_response({
        "items": items,
        "unlocked": sum(1 for item in items if item["unlocked"]),
        "total": len(items),
    })


async def add_notification(c, user_id, kind, title, message, dedupe_key):
    await c.execute(
        """INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
           VALUES($1,$2,$3,$4,$5) ON CONFLICT(dedupe_key) DO NOTHING""",
        int(user_id), str(kind)[:40], str(title)[:120], str(message)[:500], str(dedupe_key)[:180],
    )


async def api_notifications(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT notification_id,kind,title,message,is_read,created_at
               FROM user_notifications WHERE user_id=$1
               ORDER BY notification_id DESC LIMIT 50""", uid)
        unread = await c.fetchval(
            "SELECT COUNT(*) FROM user_notifications WHERE user_id=$1 AND is_read=FALSE", uid)
    return json_response({
        "items": [{
            "id": int(r["notification_id"]), "kind": r["kind"],
            "title": r["title"], "message": r["message"],
            "is_read": bool(r["is_read"]),
            "created_at": r["created_at"].isoformat() if r["created_at"] else "",
        } for r in rows],
        "unread": int(unread or 0),
    })


async def api_notifications_read(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        result = await c.execute(
            "UPDATE user_notifications SET is_read=TRUE WHERE user_id=$1 AND is_read=FALSE", uid)
    return json_response({"ok": True, "message": "Notifications marked as read."})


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


async def api_leaderboard(request):
    uid = request["tg_user"]["id"]
    period = request.query.get("period", "weekly").strip().lower()
    if period not in ("weekly", "all_time"):
        raise web.HTTPBadRequest(text="Unknown leaderboard period")

    # Only points earned through platform activities count. Admin adjustments,
    # refunds, withdrawals and other balance corrections are intentionally excluded.
    earning_reasons = [
        "task", "campaign", "referral", "ad_monetag", "ad_adsun",
        "daily_checkin",
    ]
    excluded_admins = list(core.ADMIN_IDS)
    since = None
    if period == "weekly":
        since = await core.db_pool.fetchval(
            "SELECT date_trunc('week', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
        )

    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """WITH earned AS (
                 SELECT pl.user_id, SUM(pl.delta)::BIGINT AS points
                 FROM points_ledger pl
                 JOIN users u ON u.user_id=pl.user_id
                 WHERE pl.delta > 0
                   AND pl.reason = ANY($1::text[])
                   AND ($2::timestamptz IS NULL OR pl.created_at >= $2)
                   AND u.is_banned=FALSE
                   AND NOT (pl.user_id = ANY($3::bigint[]))
                 GROUP BY pl.user_id
               ), ranked AS (
                 SELECT user_id, points,
                        RANK() OVER (ORDER BY points DESC) AS rank
                 FROM earned
               )
               SELECT user_id, points, rank
               FROM ranked
               ORDER BY points DESC, user_id ASC
               LIMIT 50""",
            earning_reasons, since, excluded_admins,
        )
        my_row = await c.fetchrow(
            """WITH earned AS (
                 SELECT pl.user_id, SUM(pl.delta)::BIGINT AS points
                 FROM points_ledger pl
                 JOIN users u ON u.user_id=pl.user_id
                 WHERE pl.delta > 0
                   AND pl.reason = ANY($1::text[])
                   AND ($2::timestamptz IS NULL OR pl.created_at >= $2)
                   AND u.is_banned=FALSE
                   AND NOT (pl.user_id = ANY($3::bigint[]))
                 GROUP BY pl.user_id
               ), ranked AS (
                 SELECT user_id, points,
                        RANK() OVER (ORDER BY points DESC) AS rank
                 FROM earned
               )
               SELECT points, rank FROM ranked WHERE user_id=$4""",
            earning_reasons, since, excluded_admins, uid,
        )

    def member_label(user_id):
        return "Member •" + str(user_id)[-4:]

    return json_response({
        "period": period,
        "week_start": since.isoformat() if since else None,
        "my_rank": int(my_row["rank"]) if my_row else None,
        "my_points": int(my_row["points"]) if my_row else 0,
        "leaderboard": [
            {"rank": int(row["rank"]), "label": member_label(row["user_id"]),
             "points": int(row["points"]), "is_me": int(row["user_id"]) == uid}
            for row in rows
        ],
    })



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
    async with core.db_pool.acquire() as c:
        await add_notification(c, uid, "task", "Task submitted", "Your proof was submitted and is waiting for review.", f"task-submitted:{sid}")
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
            if not campaign["is_test"]:
                await add_notification(c, uid, "reward", "Campaign completed", f"Your channel membership was verified. {points:,} points were added.", f"campaign-join:{j['join_id']}")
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
        "daily_checkin": "Daily check-in reward",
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
            await add_notification(c, uid, "withdrawal", "Withdrawal requested", f"Your {amount:,}-point withdrawal request is pending review.", f"user-withdrawal:{wid}:requested")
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
            await add_notification(c, uid, "withdrawal", "Advertiser withdrawal requested", f"Your {amount:.2f} USDT withdrawal request is pending review.", f"adv-withdrawal:{wid}:requested")
    return json_response({"ok":True,"id":wid,"message":"Advertiser withdrawal request submitted."})


async def api_deposit_invoice(request):
    """Reserve one exact amount. The amount attributes the payment; it is not proof of the sender."""
    data = await body_json(request)
    try:
        row = await core.create_deposit_invoice(request["tg_user"]["id"], data.get("network"), data.get("amount"))
    except ValueError as exc:
        raise web.HTTPBadRequest(text=str(exc))
    except RuntimeError as exc:
        raise web.HTTPConflict(text=str(exc))
    return json_response({
        "ok": True,
        "invoice_id": row["invoice_id"],
        "exact_amount": f"{row['exact_amount']:.6f}",
        "deposit_address": row["deposit_address"],
        "network": row["network"],
        "expires_at": row["expires_at"].isoformat(),
        "note": core.DEPOSIT_ATTRIBUTION_NOTE,
    })


async def api_deposit_proof(request):
    uid = request["tg_user"]["id"]
    data = await body_json(request)
    network = str(data.get("network", "")).upper()
    txid = str(data.get("txid", "")).strip()
    if network not in {"TRC20", "BEP20"} or not core.valid_txid(txid):
        raise web.HTTPBadRequest(text="Invalid network or transaction hash")
    try:
        result = await core.classify_and_record_deposit(network, txid, uid)
    except RuntimeError:
        raise web.HTTPConflict(text="This TXID has already been submitted")
    except Exception as exc:
        print("Deposit proof error:", repr(exc))
        raise web.HTTPBadGateway(text="Blockchain verification unavailable; nothing was recorded")
    if not result.get("ok"):
        raise web.HTTPBadRequest(text=result.get("reason") or "That transaction was not accepted")
    if result.get("status") == "duplicate":
        raise web.HTTPConflict(text="This TXID has already been submitted")
    notice = {
        "submitted": ("Deposit submitted", "Your deposit proof is awaiting verification."),
        "late_review": ("Deposit needs review", "Your payment arrived in the grace window and is waiting for review."),
        "unmatched": ("Deposit needs review", "Your payment was recorded for manual review."),
    }.get(result.get("status"))
    if notice:
        async with core.db_pool.acquire() as c:
            await add_notification(
                c, uid, "deposit", notice[0], notice[1],
                f"deposit:{core.normalize_txid(txid)}:{result['status']}",
            )
    for aid in core.ADMIN_IDS:
        try:
            await core.bot.send_message(
                aid,
                f"Mini App deposit {result['status']}: user {result.get('user_id') or uid}, {network}, TXID {core.normalize_txid(txid)}. /depositreview",
            )
        except Exception:
            pass
    return json_response(result)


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
                    await add_notification(c, r["user_id"], "reward", "Task approved", f"Your task was approved. {int(r['reward']):,} points were added.", f"task:{item_id}:approved")
                else:
                    await add_notification(c, r["user_id"], "task", "Task not approved", "Your task submission was not approved. You can review the task requirements before trying another task.", f"task:{item_id}:rejected")
            elif action in ("approve-withdrawal","reject-withdrawal"):
                status="approved" if action.startswith("approve") else "rejected"
                r=await c.fetchrow("UPDATE withdrawals SET status=$1 WHERE withdrawal_id=$2 AND status='pending' RETURNING user_id,amount",status,item_id)
                if not r: raise web.HTTPNotFound(text="Pending withdrawal not found")
                if status=="rejected":
                    await core.apply_points(c, r["user_id"], r["amount"], "withdraw_refund", "withdrawal", str(item_id), f"withdraw_refund:{item_id}")
                    await add_notification(c, r["user_id"], "withdrawal", "Withdrawal rejected", f"Your {int(r['amount']):,}-point withdrawal was rejected and the points were returned.", f"user-withdrawal:{item_id}:rejected")
                else:
                    await add_notification(c, r["user_id"], "withdrawal", "Withdrawal approved", f"Your {int(r['amount']):,}-point withdrawal was approved and is awaiting payment.", f"user-withdrawal:{item_id}:approved")
            elif action=="mark-withdrawal-paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,item_id)
                if not r: raise web.HTTPNotFound(text="Approved withdrawal not found or TXID already used")
                await add_notification(c, r["user_id"], "withdrawal", "Withdrawal paid", "Your withdrawal has been marked as paid. Check your wallet for the transfer.", f"user-withdrawal:{item_id}:paid")
            elif action in ("approve-campaign","reject-campaign"):
                if action=="approve-campaign":
                    r=await c.fetchrow("UPDATE campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1 AND status='pending_payment' AND is_test=FALSE RETURNING campaign_id,advertiser_id",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                    await add_notification(c, r["advertiser_id"], "campaign", "Campaign approved", "Your campaign is approved and is now active.", f"campaign:{item_id}:approved")
                else:
                    r=await c.fetchrow("SELECT advertiser_id,total_budget,budget_reserved FROM campaigns WHERE campaign_id=$1 AND status IN ('pending_payment','pending_review') FOR UPDATE",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                    await c.execute("UPDATE campaigns SET status='rejected',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",item_id)
                    await add_notification(c, r["advertiser_id"], "campaign", "Campaign rejected", "Your campaign was rejected. Any reserved campaign budget has been returned to your available balance.", f"campaign:{item_id}:rejected")
                    if r["budget_reserved"]:
                        w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not w or w["reserved"]<r["total_budget"]: raise web.HTTPConflict(text="Reserved balance mismatch")
                        await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",r["total_budget"],r["advertiser_id"])
            else: raise web.HTTPNotFound(text="Unknown action")
    return json_response({"ok":True,"message":"Action completed."})


async def admin_deposit_review(request):
    await require_admin(request)
    rows = await core.list_deposit_reviews()
    items = []
    for row in rows:
        items.append({
            key: (str(value) if isinstance(value, Decimal) else value.isoformat() if hasattr(value, "isoformat") else value)
            for key, value in dict(row).items()
        })
    return json_response({"items": items, "note": core.DEPOSIT_ATTRIBUTION_NOTE})


async def admin_deposit_credit_late(request):
    await require_admin(request)
    data = await body_json(request)
    try:
        record_id = int(data.get("id"))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid review id")
    try:
        result = await core.credit_late_deposit(request["tg_user"]["id"], record_id)
    except Exception as exc:
        print("Late deposit credit error:", repr(exc))
        raise web.HTTPBadGateway(text="Blockchain verification unavailable; no funds credited")
    if not result.get("ok"):
        raise web.HTTPBadRequest(text=result.get("error") or "No funds credited")
    async with core.db_pool.acquire() as c:
        await add_notification(
            c, result["user_id"], "deposit", "Deposit credited",
            f"Your {result['amount']} USDT deposit was verified and added to your advertiser balance.",
            f"deposit-late:{record_id}:credited",
        )
    return json_response({"ok": True, "message": f"Credited {result['amount']} USDT.", **result})


async def admin_deposit_action(request):
    await require_admin(request); data=await body_json(request)
    try: tid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid deposit ID")
    if data.get("action")=="reject":
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                current = await c.fetchrow("SELECT tx_id, user_id, invoice_id FROM advertiser_transactions WHERE tx_id=$1 AND tx_type='deposit' AND status='pending' FOR UPDATE", tid)
                if not current:
                    raise web.HTTPConflict(text="Deposit already processed")
                await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE tx_id=$1", tid)
                if current["invoice_id"]:
                    await c.execute(
                        """UPDATE deposit_invoices SET status='grace'
                           WHERE invoice_id=$1 AND status='submitted' AND grace_until > NOW()""",
                        current["invoice_id"],
                    )
                await core.write_audit(c, request["tg_user"]["id"], "deposit_reject", "advertiser_transaction", tid, {
                    "note": core.DEPOSIT_ATTRIBUTION_NOTE,
                })
                await add_notification(c, current["user_id"], "deposit", "Deposit rejected", "Your deposit proof was rejected and no funds were credited.", f"deposit:{tid}:rejected")
        return json_response({"ok":True,"message":"Deposit rejected."})
    try:
        result = await core.approve_pending_deposit(request["tg_user"]["id"], tid)
    except Exception as exc:
        print("Mini App deposit verification error:", repr(exc))
        raise web.HTTPBadGateway(text="Blockchain verification unavailable; no funds credited")
    if not result.get("ok"):
        message = result.get("error") or "Blockchain verification failed; no funds credited"
        if message == "Pending deposit not found":
            raise web.HTTPNotFound(text=message)
        if message == "Already processed":
            raise web.HTTPConflict(text=message)
        raise web.HTTPBadRequest(text=message)
    async with core.db_pool.acquire() as c:
        await add_notification(
            c, result["user_id"], "deposit", "Deposit credited",
            f"Your {result['amount']} USDT deposit was verified and added to your advertiser balance.",
            f"deposit:{tid}:approved",
        )
    return json_response({"ok":True,"message":f"Verified and credited {result['amount']} USDT. {core.DEPOSIT_ATTRIBUTION_NOTE}"})


async def admin_advwithdraw_action(request):
    await require_admin(request); data=await body_json(request)
    try: wid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid ID")
    action=data.get("action")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action=="approve":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='approved' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id",wid)
                if r:
                    await c.execute("UPDATE advertiser_transactions SET status='approved' WHERE note=$1 AND status='pending'",f"Withdrawal request #{wid}")
                    await add_notification(c, r["user_id"], "withdrawal", "Advertiser withdrawal approved", "Your advertiser withdrawal was approved and is awaiting payment.", f"adv-withdrawal:{wid}:approved")
            elif action=="reject":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='rejected' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid)
                if r:
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,updated_at=NOW() WHERE user_id=$2",r["amount"],r["user_id"])
                    await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE note=$1",f"Withdrawal request #{wid}")
                    await add_notification(c, r["user_id"], "withdrawal", "Advertiser withdrawal rejected", f"Your {r['amount']:.2f} USDT was returned to your available balance.", f"adv-withdrawal:{wid}:rejected")
            elif action=="paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,wid)
                if r:
                    await c.execute("UPDATE advertiser_transactions SET status='paid' WHERE note=$1",f"Withdrawal request #{wid}")
                    await add_notification(c, r["user_id"], "withdrawal", "Advertiser withdrawal paid", "Your advertiser withdrawal has been marked as paid.", f"adv-withdrawal:{wid}:paid")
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
    app.router.add_get("/api/daily-checkin", api_daily_checkin_status)
    app.router.add_post("/api/daily-checkin/claim", api_daily_checkin)
    app.router.add_get("/api/achievements", api_achievements)
    app.router.add_get("/api/notifications", api_notifications)
    app.router.add_post("/api/notifications/read", api_notifications_read)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/tasks", api_tasks)
    app.router.add_get("/api/leaderboard", api_leaderboard)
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
    app.router.add_post("/api/deposits/invoice", api_deposit_invoice)
    app.router.add_post("/api/deposit-proof", api_deposit_proof)
    app.router.add_get("/api/admin/backup", admin_database_backup)
    app.router.add_get("/api/admin/deposits/review", admin_deposit_review)
    app.router.add_post("/api/admin/deposits/credit", admin_deposit_credit_late)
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
        await c.execute("""CREATE TABLE IF NOT EXISTS user_notifications(
            notification_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            is_read BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE INDEX IF NOT EXISTS user_notifications_inbox
            ON user_notifications(user_id, notification_id DESC)""")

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
