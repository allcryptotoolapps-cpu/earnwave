"""EarnWave Telegram Mini App API + existing aiogram bot launcher.
Keep the existing main.py in the same directory. Start with: python app.py
"""
import asyncio
import hashlib
import gzip
import hmac
import json
import os
import ipaddress
import aiohttp
import re
import time
from datetime import date
import secrets
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from aiogram import F
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import (
    KeyboardButton, ReplyKeyboardMarkup, WebAppInfo,
    MenuButtonWebApp, InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice,
)

import main as core
import community_jobs
import community_sponsor
import stars_payments
import advanced_ads
import community_earning
import campaign_discovery
import official_tasks
import content_policy
import ad_safety
import giveaways
import finance_reconciliation
import help_center
import app_database
import public_profiles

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


def reward_points_or_none(amount):
    try:
        return core.usdt_to_points_exact(amount)
    except ValueError:
        return None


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
            referral_id = core.referral_id_from_start_param(user.get("start_param"))
            if not existing or referral_id:
                await core.register_user(user["id"], referral_id)
                existing = await core.get_user(user["id"])
            if existing and existing["is_banned"]:
                return json_response({"error": "Your account is banned."}, 403)
            if existing:
                await record_user_activity(request, user["id"])
    return await handler(request)


async def _country_code_for_request(request):
    """Resolve only a coarse ISO country code; never persist the source IP."""
    hinted = str(request.headers.get("CF-IPCountry", "")).strip().upper()
    if re.fullmatch(r"[A-Z]{2}", hinted) and hinted not in {"XX", "T1"}:
        return hinted
    forwarded = str(request.headers.get("X-Forwarded-For", "")).split(",", 1)[0].strip()
    candidate = forwarded or str(request.remote or "").strip()
    try:
        address = ipaddress.ip_address(candidate)
        if not address.is_global:
            return "ZZ"
    except ValueError:
        return "ZZ"
    try:
        timeout = aiohttp.ClientTimeout(total=1.8)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                f"https://ipapi.co/{address.compressed}/country/",
                headers={"User-Agent": "EarnWave/1.0"},
            ) as response:
                if response.status == 200:
                    code = (await response.text()).strip().upper()
                    if re.fullmatch(r"[A-Z]{2}", code):
                        return code
    except Exception as exc:
        print("Country lookup unavailable:", repr(exc))
    return "ZZ"


async def record_user_activity(request, user_id):
    """Update last-seen and save a country code once; raw IPs are never stored."""
    async with core.db_pool.acquire() as c:
        country = await c.fetchval("SELECT country_code FROM users WHERE user_id=$1", user_id)
        if country:
            await c.execute("UPDATE users SET last_seen_at=NOW() WHERE user_id=$1", user_id)
            return
    country_code = await _country_code_for_request(request)
    async with core.db_pool.acquire() as c:
        await c.execute(
            "UPDATE users SET country_code=COALESCE(country_code,$1),last_seen_at=NOW() WHERE user_id=$2",
            country_code, user_id,
        )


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
    if not os.getenv("MONETAG_POSTBACK_SECRET", "").strip():
        raise web.HTTPServiceUnavailable(text="Monetag is not configured.")
    async with core.db_pool.acquire() as c:
        enabled = (bool(await advanced_ads.get_int_setting(c, "ads_monetag_enabled", 0))
                   and bool(await advanced_ads.get_int_setting(c, "ads_monetag_policy_confirmed", 0)))
        cap = await advanced_ads.get_int_setting(c, "ads_daily_cap", core.AD_DAILY_CAP)
        used = await core.rewarded_ads_today(c, uid)
        if not enabled:
            raise web.HTTPServiceUnavailable(text="Monetag is paused by the administrator.")
        if used >= cap:
            raise web.HTTPTooManyRequests(text="Daily rewarded-ad limit reached.")
        ymid = secrets.token_hex(16)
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
        enabled = (bool(await advanced_ads.get_int_setting(c,"ads_monetag_enabled",0))
                   and bool(await advanced_ads.get_int_setting(c,"ads_monetag_policy_confirmed",0)))
        if not enabled:
            return web.Response(text="Ignored")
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
        enabled = (bool(await advanced_ads.get_int_setting(c,"ads_adsun_enabled",0))
                   and bool(await advanced_ads.get_int_setting(c,"ads_adsun_policy_confirmed",0)))
        if not enabled:
            return web.Response(text="Ignored")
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
    """Expose provider readiness and the user's UTC daily rewarded-ad allowance."""
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rewarded_today = await core.rewarded_ads_today(c, uid)
        cap = await advanced_ads.get_int_setting(c, "ads_daily_cap", core.AD_DAILY_CAP)
        monetag_reward = await advanced_ads.get_int_setting(c, "ads_monetag_reward_points", core.REWARD_POINTS)
        adsun_reward = await advanced_ads.get_int_setting(c, "ads_adsun_reward_points", core.REWARD_POINTS)
        monetag_enabled = (bool(await advanced_ads.get_int_setting(c, "ads_monetag_enabled", 0))
                           and bool(await advanced_ads.get_int_setting(c, "ads_monetag_policy_confirmed", 0)))
        adsun_enabled = (bool(await advanced_ads.get_int_setting(c, "ads_adsun_enabled", 0))
                         and bool(await advanced_ads.get_int_setting(c, "ads_adsun_policy_confirmed", 0)))
    def provider(secret_name, enabled, reward, name):
        configured = bool(os.getenv(secret_name, "").strip())
        playable = configured and enabled
        detail = (f"Earn {reward} points after a confirmed {name} rewarded ad."
                  if playable else ("Provider is paused by the administrator." if configured and not enabled
                  else "Provider callback secret is not configured."))
        return {"configured": configured, "enabled": enabled, "playable": playable,
                "status": "ready" if playable else "unavailable",
                "reward_points": reward, "detail": detail}
    return json_response({
        "monetag": provider("MONETAG_POSTBACK_SECRET", monetag_enabled, monetag_reward, "Monetag"),
        "adsun": provider("ADSUN_REWARD_SECRET", adsun_enabled, adsun_reward, "AdSun"),
        "daily_cap": cap, "rewarded_today": rewarded_today,
        "cap_reached": rewarded_today >= cap, "day_boundary": "UTC",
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
                existing_reward = int(today_row["reward_points"])
                return json_response({
                    "claimed": True, "already_claimed": True,
                    "streak_day": int(today_row["streak_day"]),
                    "reward_points": existing_reward,
                    "base_reward": min(base_reward,existing_reward),
                    "weekly_bonus": max(0,existing_reward-base_reward),
                    "funded": existing_reward>0,
                    "message": ("Funded points were already credited." if existing_reward else "Your streak is saved; no funded points were available for this check-in."),
                    "next_reset": "00:00 UTC",
                })

            previous = await c.fetchrow(
                """SELECT checkin_date,streak_day FROM daily_checkins
                   WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1""", uid)
            if previous and (today - previous["checkin_date"]).days == 1:
                streak_day = (int(previous["streak_day"]) % 7) + 1
            else:
                streak_day = 1
            desired_reward = base_reward + (weekly_bonus if streak_day == 7 else 0)
            fund = await c.fetchrow(
                """SELECT fund_id,remaining_points FROM daily_mission_funds
                   WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1 FOR UPDATE""", desired_reward)
            reward = desired_reward if fund else 0
            if not fund and streak_day == 7 and weekly_bonus:
                fund = await c.fetchrow(
                    """SELECT fund_id,remaining_points FROM daily_mission_funds
                       WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1 FOR UPDATE""", base_reward)
                if fund:
                    reward = base_reward
            row = await c.fetchrow(
                """INSERT INTO daily_checkins(user_id,checkin_date,streak_day,reward_points,fund_id)
                   VALUES($1,$2,$3,$4,$5)
                   ON CONFLICT(user_id,checkin_date) DO NOTHING
                   RETURNING checkin_id""", uid, today, streak_day, reward, fund["fund_id"] if fund and reward else None)
            if not row:
                raise web.HTTPConflict(text="Today's check-in has already been claimed.")
            if reward:
                await c.execute("UPDATE daily_mission_funds SET remaining_points=remaining_points-$1 WHERE fund_id=$2",
                                reward, fund["fund_id"])
                await core.apply_points(
                    c, uid, reward, "daily_checkin", "daily_checkin",
                    str(row["checkin_id"]), f"daily_checkin:{uid}:{today.isoformat()}")
            balance = await c.fetchval("SELECT points FROM users WHERE user_id=$1", uid)

    return json_response({
        "claimed": True, "already_claimed": False,
        "streak_day": streak_day, "reward_points": reward,
        "base_reward": base_reward if reward else 0, "weekly_bonus": (weekly_bonus if reward > base_reward else 0),
        "funded": bool(reward), "message": ("Funded points reward added." if reward else "Your streak is saved. Points rewards are available when the provider-revenue pool is funded."),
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
        paid_weekly = max(0,reward-base_reward)
    else:
        claimed = False
        streak = ((int(last["streak_day"]) % 7) + 1
                  if last and (today - last["checkin_date"]).days == 1 else 1)
        desired = base_reward + (weekly_bonus if streak == 7 else 0)
        async with core.db_pool.acquire() as c:
            fund = await c.fetchrow(
                "SELECT fund_id FROM daily_mission_funds WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1",
                desired)
            if not fund and streak == 7 and weekly_bonus:
                fund = await c.fetchrow(
                    "SELECT fund_id FROM daily_mission_funds WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1",
                    base_reward)
                reward = base_reward if fund else 0
            else:
                reward = desired if fund else 0
        paid_weekly = max(0,reward-base_reward)
    return json_response({
        "claimed": claimed, "streak_day": streak,
        "reward_points": reward, "base_reward": min(base_reward,reward),
        "weekly_bonus": paid_weekly, "funded": reward>0,
        "next_reset": "00:00 UTC",
    })


async def api_achievements(request):
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        completed_tasks = int(await c.fetchval(
            "SELECT COUNT(*) FROM submissions WHERE user_id=$1 AND status='approved'", uid) or 0)
        completed_tasks += int(await c.fetchval(
            "SELECT COUNT(*) FROM official_task_completions WHERE user_id=$1 AND status='approved'", uid) or 0)
        referrals = int(await c.fetchval(
            "SELECT COUNT(*) FROM users WHERE referred_by=$1", uid) or 0)
        campaign_joins = int(await c.fetchval(
            "SELECT COUNT(*) FROM campaign_joins WHERE user_id=$1 AND status='approved'", uid) or 0)
        earned_points = int(await c.fetchval(
            """SELECT COALESCE(SUM(delta),0) FROM points_ledger
               WHERE user_id=$1 AND delta>0 AND reason=ANY($2::text[])""",
            uid, ["task","campaign","referral","ad_monetag","ad_adsun","daily_checkin","daily_mission_bonus","daily_knowledge","skill_challenge","community_job","sponsor_challenge","community_contribution","official_task"]) or 0)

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


async def api_earning_journey(request):
    """A read-only overview of lifetime earnings, level, daily goal and milestones."""
    uid = request["tg_user"]["id"]
    today_start = core.utc_day_start()
    async with core.db_pool.acquire() as c:
        eligible_reasons = ["task","campaign","referral","ad_monetag","ad_adsun","daily_checkin","daily_mission_bonus","daily_knowledge","skill_challenge","community_job","sponsor_challenge","community_contribution","official_task"]
        total = int(await c.fetchval(
            """SELECT COALESCE(SUM(delta),0) FROM points_ledger
               WHERE user_id=$1 AND delta>0 AND reason=ANY($2::text[])""", uid, eligible_reasons) or 0)
        today = int(await c.fetchval(
            """SELECT COALESCE(SUM(delta),0) FROM points_ledger
               WHERE user_id=$1 AND delta>0 AND created_at >= $2 AND reason=ANY($3::text[])""",
            uid, today_start, eligible_reasons) or 0)
        goal = await c.fetchval("SELECT goal_points FROM user_daily_goals WHERE user_id=$1", uid)
        tasks = int(await c.fetchval(
            "SELECT COUNT(*) FROM submissions WHERE user_id=$1 AND status='approved'", uid) or 0)
        tasks += int(await c.fetchval(
            "SELECT COUNT(*) FROM official_task_completions WHERE user_id=$1 AND status='approved'", uid) or 0)
        referrals = int(await c.fetchval(
            "SELECT COUNT(*) FROM users WHERE referred_by=$1", uid) or 0)
        joins = int(await c.fetchval(
            "SELECT COUNT(*) FROM campaign_joins WHERE user_id=$1 AND status='approved'", uid) or 0)
        checkin = await c.fetchrow(
            "SELECT checkin_date,streak_day FROM daily_checkins WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1", uid)
    goal = int(goal or 100)
    levels = [
        (0, "Starter"), (1000, "Bronze"), (5000, "Silver"),
        (10000, "Gold"), (25000, "Platinum"), (50000, "Diamond"),
        (100000, "Legend"),
    ]
    level_index = max(i for i, item in enumerate(levels) if total >= item[0])
    threshold, level_name = levels[level_index]
    next_level = levels[level_index + 1] if level_index + 1 < len(levels) else None
    if next_level:
        next_target, next_name = next_level
        level_progress = total - threshold
        level_target = next_target - threshold
        next_milestone = {"name": next_name, "points_remaining": max(0, next_target-total), "total_points": next_target}
    else:
        level_progress = level_target = 0
        next_milestone = None
    streak = int(checkin["streak_day"]) if checkin and (today_start.date()-checkin["checkin_date"]).days <= 1 else 0
    achievement_count = sum((tasks >= 1, tasks >= 10, referrals >= 1, referrals >= 10,
                             joins >= 1, joins >= 10, total >= 1000, total >= 10000))
    return json_response({
        "total_earned": total, "total_earned_usdt": f"{Decimal(total)/core.POINTS_PER_USDT:.3f}",
        "today_earned": today, "daily_goal": goal, "daily_goal_progress": min(today, goal),
        "daily_goal_percent": min(100, int(today*100/goal)),
        "level": level_index+1, "level_name": level_name,
        "level_progress": level_progress, "level_target": level_target,
        "next_milestone": next_milestone, "streak_day": streak,
        "achievements": {"unlocked": achievement_count, "total": 8},
        "stats": {"approved_tasks": tasks, "referrals": referrals, "campaigns": joins},
    })


async def api_daily_goal_save(request):
    uid = request["tg_user"]["id"]
    data = await body_json(request)
    try:
        goal = int(data.get("goal_points"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Daily goal must be a whole number.")
    if isinstance(data.get("goal_points"), bool) or goal < 10 or goal > 100000:
        raise web.HTTPBadRequest(text="Choose a daily goal between 10 and 100,000 points.")
    async with core.db_pool.acquire() as c:
        await c.execute(
            """INSERT INTO user_daily_goals(user_id,goal_points,updated_at)
               VALUES($1,$2,NOW())
               ON CONFLICT(user_id) DO UPDATE SET goal_points=EXCLUDED.goal_points,updated_at=NOW()""",
            uid, goal,
        )
    return json_response({"ok": True, "goal_points": goal})


async def api_daily_missions(request):
    """Daily activity challenges; mission cards never mint a separate unbudgeted bonus."""
    uid = request["tg_user"]["id"]
    today_start = core.utc_day_start()
    today = today_start.date()
    base_reward = max(1, int(await core.get_setting("daily_checkin_reward", 10)))
    weekly_bonus = max(0, int(await core.get_setting("daily_checkin_weekly_bonus", 40)))
    cap = int(await core.get_setting("ads_daily_cap", core.AD_DAILY_CAP))
    mission_bonus_points = max(1, int(await core.get_setting("daily_mission_bonus_points", 10)))
    async with core.db_pool.acquire() as c:
        checkin = await c.fetchrow(
            "SELECT streak_day,reward_points FROM daily_checkins WHERE user_id=$1 AND checkin_date=$2", uid, today)
        last = await c.fetchrow(
            "SELECT checkin_date,streak_day FROM daily_checkins WHERE user_id=$1 ORDER BY checkin_date DESC LIMIT 1", uid)
        ad = await c.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE delta>0) AS count,
                      COALESCE(SUM(delta) FILTER (WHERE delta>0),0) AS points
               FROM points_ledger WHERE user_id=$1 AND reason IN ('ad_monetag','ad_adsun')
                 AND created_at >= $2""", uid, today_start)
        official = await c.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE status='pending') AS pending
               FROM official_task_completions WHERE user_id=$1""", uid)
        official_open = int(await c.fetchval(
            """SELECT COUNT(*) FROM official_tasks t
               WHERE t.active=TRUE AND NOT EXISTS(
                 SELECT 1 FROM official_task_completions x
                 WHERE x.task_id=t.task_id AND x.user_id=$1 AND x.status IN ('pending','approved'))""", uid) or 0)
        official_approved_today = int(await c.fetchval(
            """SELECT COUNT(*) FROM points_ledger WHERE user_id=$1 AND reason='official_task'
               AND delta>0 AND created_at >= $2""", uid, today_start) or 0)
        campaign = await c.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE status='pending') AS pending
               FROM campaign_joins WHERE user_id=$1""", uid)
        campaigns_open = int(await c.fetchval(
            """SELECT COUNT(*) FROM campaigns c
               WHERE c.status='active' AND c.is_test=FALSE AND c.verified_joins<c.target_members
                 AND NOT EXISTS(SELECT 1 FROM campaign_joins j
                   WHERE j.campaign_id=c.campaign_id AND j.user_id=$1 AND j.status IN ('pending','approved'))""", uid) or 0)
        campaign_approved_today = int(await c.fetchval(
            """SELECT COUNT(*) FROM points_ledger WHERE user_id=$1 AND reason='campaign'
               AND delta>0 AND created_at >= $2""", uid, today_start) or 0)
        goal = await c.fetchval("SELECT goal_points FROM user_daily_goals WHERE user_id=$1", uid)
        mission_claim = await c.fetchrow(
            "SELECT points_awarded,created_at FROM daily_mission_claims WHERE user_id=$1 AND mission_date=$2",
            uid, today)
        bonus_fund = await c.fetchrow(
            """SELECT fund_id,remaining_points FROM daily_mission_funds
               WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1""",
            mission_bonus_points)
        today_points = int(await c.fetchval(
            """SELECT COALESCE(SUM(delta),0) FROM points_ledger
               WHERE user_id=$1 AND delta>0 AND created_at >= $2
                 AND reason=ANY($3::text[])""", uid, today_start,
            ["task","campaign","referral","ad_monetag","ad_adsun","daily_checkin","daily_mission_bonus","daily_knowledge","skill_challenge","community_job","sponsor_challenge","community_contribution","official_task"]) or 0)
    goal = int(goal or 100)
    if checkin:
        streak_day = int(checkin["streak_day"])
        checkin_reward = int(checkin["reward_points"])
        checkin_status = "completed"
    else:
        streak_day = ((int(last["streak_day"]) % 7) + 1
                      if last and (today-last["checkin_date"]).days == 1 else 1)
        checkin_reward = base_reward + (weekly_bonus if streak_day == 7 else 0)
        checkin_status = "available"
        async with core.db_pool.acquire() as c:
            checkin_fund = await c.fetchrow(
                "SELECT fund_id FROM daily_mission_funds WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1",
                checkin_reward)
            if not checkin_fund and streak_day == 7 and weekly_bonus:
                checkin_fund = await c.fetchrow(
                    "SELECT fund_id FROM daily_mission_funds WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1",
                    base_reward)
                checkin_reward = base_reward if checkin_fund else 0
            elif not checkin_fund:
                checkin_reward = 0
    ad_count = int(ad["count"] or 0)
    ad_points = int(ad["points"] or 0)
    async with core.db_pool.acquire() as c:
        rewarded_today = await core.rewarded_ads_today(c, uid)
    ads_enabled = False
    for provider, secret in (("monetag","MONETAG_POSTBACK_SECRET"),("adsun","ADSUN_REWARD_SECRET")):
        flag = int(await core.get_setting(f"ads_{provider}_enabled", 0))
        policy = int(await core.get_setting(f"ads_{provider}_policy_confirmed", 0))
        if flag and policy and os.getenv(secret, "").strip():
            ads_enabled = True
    official_approved = official_approved_today
    official_pending = int(official["pending"] or 0)
    campaign_approved = campaign_approved_today
    campaign_pending = int(campaign["pending"] or 0)
    missions = [
        {"id":"daily_checkin","title":"Claim your daily reward","description":"Check in once today and keep your 7-day streak moving.",
         "progress":1 if checkin else 0,"target":1,"reward_points":checkin_reward,"estimated_time":"10 seconds",
         "requirement":"Open the Earn tab and claim today's check-in.","status":checkin_status,
         "reward_timing":"Instant after claim","reward_note":"Points are paid only from the provider-revenue-funded pool; check-in streak tracking remains available without a funded reward."},
        {"id":"rewarded_ad","title":"Watch a rewarded ad","description":"Watch one available approved rewarded ad.",
         "progress":min(ad_count,1),"target":1,"reward_points":ad_points if ad_count else 0,"estimated_time":"15–60 seconds",
         "requirement":"A provider callback must confirm the completed ad.","status":"completed" if ad_count else ("available" if ads_enabled and rewarded_today < cap else "unavailable"),
         "reward_timing":"After provider confirmation","reward_note":"Points are credited only after the provider confirms a valued event."},
        {"id":"official_task","title":"Complete an official task","description":"Finish one EarnWave channel, group or social task.",
         "progress":min(official_approved,1),"target":1,"reward_points":10,"estimated_time":"1–3 minutes",
         "requirement":"Join/follow the official destination; verification is required.","status":"completed" if official_approved else ("pending" if official_pending else ("available" if official_open else "unavailable")),
         "reward_timing":"After verification","reward_note":"Pending means the task is awaiting verification; no points are added yet."},
        {"id":"campaign","title":"Complete a sponsored campaign","description":"Finish one available advertiser-funded campaign.",
         "progress":min(campaign_approved,1),"target":1,"reward_points":0,"estimated_time":"Varies by campaign",
         "requirement":"Complete the listed action and pass its verification.","status":"completed" if campaign_approved else ("pending" if campaign_pending else ("available" if campaigns_open else "unavailable")),
         "reward_timing":"After verification","reward_note":"The campaign card shows its exact USDT and Points reward; advertiser funds cover it."},
        {"id":"daily_goal","title":"Reach your daily goal","description":"Build consistent progress with a goal you choose.",
         "progress":min(today_points,goal),"target":goal,"reward_points":0,"estimated_time":"Your choice",
         "requirement":"Earn points from eligible, verified activities.","status":"completed" if today_points>=goal else "in_progress",
         "reward_timing":"Progress only","reward_note":"A personal goal tracks progress and does not create extra points."},
    ]
    required_action_done = bool(checkin) and (ad_count > 0 or official_approved > 0)
    bonus_claimed = bool(mission_claim)
    return json_response({"date":today.isoformat(),"timezone":"UTC","goal_points":goal,
                          "today_earned":today_points,"missions":missions,
                          "completion_bonus":{"points":mission_bonus_points,
                              "usdt":f"{Decimal(mission_bonus_points)/core.POINTS_PER_USDT:.3f}",
                              "claimed":bonus_claimed,
                              "claimable":bool(required_action_done and not bonus_claimed and bonus_fund),
                              "funded":bool(bonus_fund),
                              "requirement":"Claim today's check-in and complete at least one verified official task or one provider-confirmed rewarded ad.",
                              "funding_note":"Bonus points are paid only from the administrator-funded pool backed by recorded provider revenue."}})


async def api_daily_missions_claim(request):
    uid = request["tg_user"]["id"]
    today_start = core.utc_day_start()
    today = today_start.date()
    bonus_points = max(1, int(await core.get_setting("daily_mission_bonus_points", 10)))
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            await c.fetchrow("SELECT user_id FROM users WHERE user_id=$1 FOR UPDATE", uid)
            existing = await c.fetchrow(
                "SELECT points_awarded FROM daily_mission_claims WHERE user_id=$1 AND mission_date=$2",
                uid, today)
            if existing:
                return json_response({"ok":True,"already_claimed":True,"points_awarded":int(existing["points_awarded"])})
            checkin = await c.fetchval(
                "SELECT 1 FROM daily_checkins WHERE user_id=$1 AND checkin_date=$2", uid, today)
            ad = await c.fetchval(
                """SELECT 1 FROM points_ledger WHERE user_id=$1
                   AND reason IN ('ad_monetag','ad_adsun') AND delta>0 AND created_at >= $2 LIMIT 1""",
                uid, today_start)
            official = await c.fetchval(
                """SELECT 1 FROM points_ledger
                   WHERE user_id=$1 AND reason='official_task' AND delta>0 AND created_at >= $2 LIMIT 1""",
                uid, today_start)
            if not checkin or not (ad or official):
                raise web.HTTPConflict(text="Complete today's check-in and one verified official task or rewarded ad first.")
            fund = await c.fetchrow(
                """SELECT fund_id,remaining_points FROM daily_mission_funds
                   WHERE remaining_points >= $1 ORDER BY fund_id LIMIT 1 FOR UPDATE""",
                bonus_points)
            if not fund:
                raise web.HTTPConflict(text="The daily mission bonus pool is currently empty. Your completed activities remain credited normally.")
            claim = await c.fetchrow(
                """INSERT INTO daily_mission_claims(user_id,mission_date,fund_id,points_awarded)
                   VALUES($1,$2,$3,$4) ON CONFLICT(user_id,mission_date) DO NOTHING
                   RETURNING claim_id""", uid, today, fund["fund_id"], bonus_points)
            if not claim:
                existing = await c.fetchrow(
                    "SELECT points_awarded FROM daily_mission_claims WHERE user_id=$1 AND mission_date=$2",
                    uid, today)
                return json_response({"ok":True,"already_claimed":True,"points_awarded":int(existing["points_awarded"])})
            await c.execute(
                "UPDATE daily_mission_funds SET remaining_points=remaining_points-$1 WHERE fund_id=$2",
                bonus_points, fund["fund_id"])
            await core.apply_points(c, uid, bonus_points, "daily_mission_bonus",
                                    "daily_mission", str(claim["claim_id"]),
                                    f"daily_mission_bonus:{uid}:{today.isoformat()}")
            balance = await c.fetchval("SELECT points FROM users WHERE user_id=$1", uid)
            await add_notification(c, uid, "reward", "Daily mission completed",
                                   f"You received {bonus_points:,} bonus points from the funded mission pool.",
                                   f"daily-mission:{uid}:{today.isoformat()}")
    return json_response({"ok":True,"already_claimed":False,"points_awarded":bonus_points,
                          "balance":int(balance),"usdt":f"{Decimal(bonus_points)/core.POINTS_PER_USDT:.3f}"})


async def api_reward_transparency(request):
    uid = request["tg_user"]["id"]
    minimum = max(5000, int(await core.get_setting("min_withdraw", core.MIN_WITHDRAWAL)))
    async with core.db_pool.acquire() as c:
        user = await c.fetchrow("SELECT points FROM users WHERE user_id=$1", uid)
        wallet = await c.fetchrow("SELECT available,reserved FROM advertiser_wallets WHERE user_id=$1", uid)
        withdrawals = await c.fetch(
            """SELECT withdrawal_id,amount,status,created_at FROM withdrawals
               WHERE user_id=$1 AND status IN ('pending','approved') ORDER BY withdrawal_id DESC LIMIT 10""", uid)
        ledger = await c.fetch(
            """SELECT ledger_id,delta,reason,reference_type,reference_id,balance_after,created_at
               FROM points_ledger WHERE user_id=$1 ORDER BY ledger_id DESC LIMIT 50""", uid)
        pending_official = int(await c.fetchval(
            "SELECT COUNT(*) FROM official_task_completions WHERE user_id=$1 AND status='pending'", uid) or 0)
        pending_campaigns = int(await c.fetchval(
            "SELECT COUNT(*) FROM campaign_joins WHERE user_id=$1 AND status='pending'", uid) or 0)
        pending_tasks = await c.fetch(
            """SELECT s.submission_id,t.title,t.reward,s.created_at
               FROM submissions s JOIN tasks t USING(task_id)
               WHERE s.user_id=$1 AND s.status='pending'
               ORDER BY s.created_at DESC LIMIT 10""", uid)
        pending_official = await c.fetch(
            """SELECT x.completion_id,t.title,t.reward_points,x.created_at
               FROM official_task_completions x JOIN official_tasks t USING(task_id)
               WHERE x.user_id=$1 AND x.status='pending'
               ORDER BY x.created_at DESC LIMIT 10""", uid)
        pending_campaigns = await c.fetch(
            """SELECT j.join_id,c.title,c.reward_per_join,j.created_at
               FROM campaign_joins j JOIN campaigns c USING(campaign_id)
               WHERE j.user_id=$1 AND j.status='pending'
               ORDER BY j.created_at DESC LIMIT 10""", uid)
    points = int(user["points"] if user else 0)
    open_withdrawal = bool(withdrawals)
    labels = {
        "ad_monetag":"Monetag rewarded ad","ad_adsun":"AdSun rewarded ad",
        "task":"Task reward","campaign":"Sponsored campaign reward",
        "referral":"Referral reward","daily_checkin":"Daily check-in",
        "daily_mission_bonus":"Daily mission completion bonus",
        "official_task":"Official EarnWave task","daily_knowledge":"Daily knowledge challenge",
        "skill_challenge":"Skill challenge","community_job":"Community job",
        "sponsor_challenge":"Sponsor challenge","community_contribution":"Community contribution",
        "withdraw_hold":"Withdrawal reserved","withdraw_refund":"Withdrawal refund",
        "admin":"Admin adjustment",
    }
    entries = []
    for row in ledger:
        delta = int(row["delta"])
        entries.append({
            "id":int(row["ledger_id"]), "source":labels.get(row["reason"],str(row["reason"]).replace("_"," ").title()),
            "reason":str(row["reason"]), "points":delta,
            "usdt":f"{Decimal(abs(delta))/core.POINTS_PER_USDT:.3f}",
            "direction":"credit" if delta>0 else ("debit" if delta<0 else "info"),
            "status":"reserved" if row["reason"]=="withdraw_hold" else "posted",
            "balance_after":int(row["balance_after"]),
            "reference_type":row["reference_type"], "reference_id":row["reference_id"],
            "created_at":row["created_at"].isoformat() if row["created_at"] else "",
        })
    return json_response({
        "conversion":{"points_per_usdt":1000,"usdt_per_point":"0.001"},
        "points":{"current":points,"current_usdt":f"{Decimal(points)/core.POINTS_PER_USDT:.3f}",
                  "withdrawal_minimum":minimum,"withdrawal_minimum_usdt":f"{Decimal(minimum)/core.POINTS_PER_USDT:.3f}",
                  "withdrawable":points>=minimum and not open_withdrawal,
                  "open_withdrawal":open_withdrawal},
        "advertiser_wallet":{"available_usdt":str(wallet["available"]) if wallet else "0",
                             "reserved_usdt":str(wallet["reserved"]) if wallet else "0"},
        "pending":{"official_tasks":len(pending_official),"campaigns":len(pending_campaigns),
                   "manual_tasks":len(pending_tasks),
                   "items":[
                       {"id":int(x["submission_id"]),"type":"manual_task","title":x["title"],
                        "reward_points":int(x["reward"]),"reward_usdt":f"{Decimal(int(x['reward']))/core.POINTS_PER_USDT:.3f}",
                        "status":"pending_verification","created_at":x["created_at"].isoformat()} for x in pending_tasks
                   ]+[
                       {"id":int(x["completion_id"]),"type":"official_task","title":x["title"],
                        "reward_points":int(x["reward_points"]),"reward_usdt":f"{Decimal(int(x['reward_points']))/core.POINTS_PER_USDT:.3f}",
                        "status":"pending_verification","created_at":x["created_at"].isoformat()} for x in pending_official
                   ]+[
                       {"id":int(x["join_id"]),"type":"campaign","title":x["title"],
                        "reward_usdt":f"{Decimal(x['reward_per_join']):.3f}",
                        "reward_points":core.usdt_to_points_exact(x["reward_per_join"]),
                        "status":"pending_verification","created_at":x["created_at"].isoformat()} for x in pending_campaigns
                   ],
                   "note":"Pending activities are not included in your credited points until verified."},
        "withdrawals":[{"id":int(x["withdrawal_id"]),"points":int(x["amount"]),
                        "usdt":f"{Decimal(int(x['amount']))/core.POINTS_PER_USDT:.3f}",
                        "status":x["status"],"created_at":x["created_at"].isoformat()} for x in withdrawals],
        "entries":entries,
        "note":"Only posted ledger credits count toward your current points. Advertiser wallet deposits are separate from earning points. Withdrawals are processed manually; network fees are paid by the user."
    })


async def admin_daily_mission_funds(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT f.fund_id,f.source_revenue_id,f.provider,f.report_date,f.funded_usdt,f.funded_points,
                      f.remaining_points,f.created_at,r.revenue_usdt
               FROM daily_mission_funds f JOIN provider_revenue_entries r
                 ON r.revenue_id=f.source_revenue_id
               ORDER BY f.fund_id DESC LIMIT 100""")
    return json_response({"bonus_points":int(await core.get_setting("daily_mission_bonus_points",10)),
        "items":[{"id":int(x["fund_id"]),"source_revenue_id":int(x["source_revenue_id"]),"provider":x["provider"],"date":x["report_date"].isoformat(),
                  "funded_usdt":str(x["funded_usdt"]),"funded_points":int(x["funded_points"]),
                  "remaining_points":int(x["remaining_points"]),"source_report_usdt":str(x["revenue_usdt"]),
                  "created_at":x["created_at"].isoformat()} for x in rows]})


async def admin_daily_mission_fund(request):
    admin_id = await require_admin(request)
    data = await body_json(request)
    try:
        revenue_id = int(data.get("revenue_id"))
        amount = parse_amount(data.get("amount_usdt"))
        bonus_points = int(data.get("bonus_points", await core.get_setting("daily_mission_bonus_points",10)))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Enter a valid revenue report, funding amount and bonus.")
    if bonus_points < 1 or bonus_points > 10000:
        raise web.HTTPBadRequest(text="Mission completion bonus must be between 1 and 10,000 points.")
    try:
        points = core.usdt_to_points_exact(amount)
    except ValueError:
        raise web.HTTPBadRequest(text="Funding amount must use 0.001 USDT increments so every funded point is accounted for.")
    if points < bonus_points:
        raise web.HTTPBadRequest(text="Fund at least one full mission bonus.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            report = await c.fetchrow(
                "SELECT revenue_id,provider,report_date,revenue_usdt FROM provider_revenue_entries WHERE revenue_id=$1 FOR UPDATE",
                revenue_id)
            if not report:
                raise web.HTTPNotFound(text="Provider revenue report not found.")
            allocated = await c.fetchval(
                "SELECT COALESCE(SUM(funded_usdt),0) FROM daily_mission_funds WHERE source_revenue_id=$1",
                revenue_id)
            if amount > report["revenue_usdt"] - Decimal(allocated or 0):
                raise web.HTTPConflict(text="Funding exceeds the unallocated confirmed provider revenue.")
            existing_fund = await c.fetchrow(
                "SELECT fund_id FROM daily_mission_funds WHERE source_revenue_id=$1 FOR UPDATE",
                revenue_id)
            if existing_fund:
                row = await c.fetchrow(
                    """UPDATE daily_mission_funds
                       SET funded_usdt=funded_usdt+$1,funded_points=funded_points+$2,
                           remaining_points=remaining_points+$2
                       WHERE fund_id=$3 RETURNING fund_id""",
                    amount,points,existing_fund["fund_id"])
            else:
                row = await c.fetchrow(
                    """INSERT INTO daily_mission_funds(source_revenue_id,provider,report_date,funded_usdt,
                       funded_points,remaining_points,created_by)
                       VALUES($1,$2,$3,$4,$5,$5,$6) RETURNING fund_id""",
                    revenue_id,report["provider"],report["report_date"],amount,points,admin_id)
            await c.execute(
                """INSERT INTO settings(key,value) VALUES('daily_mission_bonus_points',$1)
                   ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value""",str(bonus_points))
            await core.write_audit(c,admin_id,"fund_daily_missions","daily_mission_fund",row["fund_id"],
                {"revenue_id":revenue_id,"provider":report["provider"],"report_date":report["report_date"].isoformat(),
                 "funded_usdt":str(amount),"funded_points":points,"bonus_points":bonus_points})
    return json_response({"ok":True,"fund_id":int(row["fund_id"]),"funded_usdt":str(amount),
                          "funded_points":points,"bonus_points":bonus_points})


async def add_notification(c, user_id, kind, title, message, dedupe_key):
    await c.execute(
        """INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
           VALUES($1,$2,$3,$4,$5) ON CONFLICT(dedupe_key) DO NOTHING""",
        int(user_id), str(kind)[:40], str(title)[:120], str(message)[:500], str(dedupe_key)[:180],
    )



async def api_announcements(request):
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("SELECT announcement_id,title,message,created_at FROM announcements WHERE is_published=TRUE ORDER BY announcement_id DESC LIMIT 10")
    return json_response({"items":[{"id":int(r["announcement_id"]),"title":r["title"],"message":r["message"],"created_at":r["created_at"].isoformat()} for r in rows]})


async def api_support_tickets(request):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("SELECT ticket_id,subject,message,status,admin_reply,created_at,updated_at FROM user_support_tickets WHERE user_id=$1 ORDER BY ticket_id DESC LIMIT 20",uid)
    return json_response({"items":[{"id":int(r["ticket_id"]),"subject":r["subject"],"message":r["message"],"status":r["status"],"reply":r["admin_reply"],"created_at":r["created_at"].isoformat(),"updated_at":r["updated_at"].isoformat()} for r in rows]})


async def api_support_ticket_create(request):
    uid=request["tg_user"]["id"]; data=await body_json(request)
    subject=" ".join(str(data.get("subject","")).split())[:120]
    message=" ".join(str(data.get("message","")).split())[:3000]
    if len(subject)<4 or len(message)<10: raise web.HTTPBadRequest(text="Enter a subject and a message of at least 10 characters.")
    async with core.db_pool.acquire() as c:
        recent=await c.fetchval("SELECT COUNT(*) FROM user_support_tickets WHERE user_id=$1 AND created_at>NOW()-INTERVAL '24 hours'",uid)
        if int(recent or 0)>=5: raise web.HTTPTooManyRequests(text="You can open up to 5 support tickets per day.")
        row=await c.fetchrow("INSERT INTO user_support_tickets(user_id,subject,message) VALUES($1,$2,$3) RETURNING ticket_id",uid,subject,message)
    return json_response({"ok":True,"id":int(row["ticket_id"]),"message":"Support request submitted."},201)


async def admin_support_tickets(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("SELECT ticket_id,user_id,subject,message,status,admin_reply,created_at FROM user_support_tickets WHERE status<>'closed' ORDER BY created_at ASC LIMIT 100")
    return json_response({"items":[{"id":int(r["ticket_id"]),"user_id":int(r["user_id"]),"subject":r["subject"],"message":r["message"],"status":r["status"],"reply":r["admin_reply"],"created_at":r["created_at"].isoformat()} for r in rows]})


async def admin_support_reply(request):
    await require_admin(request); data=await body_json(request)
    try: tid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid ticket ID.")
    reply=" ".join(str(data.get("reply","")).split())[:3000]
    status=str(data.get("status","answered")).lower()
    if not reply or status not in {"answered","closed"}: raise web.HTTPBadRequest(text="Enter a reply and valid status.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("UPDATE user_support_tickets SET admin_reply=$2,status=$3,replied_by=$4,replied_at=NOW(),updated_at=NOW() WHERE ticket_id=$1 AND status<>'closed' RETURNING user_id",tid,reply,status,request["tg_user"]["id"])
            if not row: raise web.HTTPNotFound(text="Open support ticket not found.")
            await add_notification(c,row["user_id"],"support","Support replied","EarnWave support replied to your ticket #"+str(tid),"support:"+str(tid)+":"+status+":"+str(int(time.time())))
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'support_reply','support_ticket',$2,$3::jsonb)",request["tg_user"]["id"],str(tid),json.dumps({"status":status}))
    return json_response({"ok":True,"message":"Support reply saved."})


async def admin_create_announcement(request):
    await require_admin(request); data=await body_json(request)
    title=" ".join(str(data.get("title","")).split())[:120]
    message=" ".join(str(data.get("message","")).split())[:3000]
    if len(title)<4 or len(message)<10: raise web.HTTPBadRequest(text="Enter a title and message.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("INSERT INTO announcements(title,message,created_by) VALUES($1,$2,$3) RETURNING announcement_id",title,message,request["tg_user"]["id"])
            users=await c.fetch("SELECT user_id FROM users WHERE is_banned=FALSE")
            for u in users:
                await add_notification(c,u["user_id"],"announcement",title,message,"announcement:"+str(row["announcement_id"])+":"+str(u["user_id"]))
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'publish_announcement','announcement',$2,$3::jsonb)",request["tg_user"]["id"],str(row["announcement_id"]),json.dumps({"title":title}))
    return json_response({"ok":True,"id":int(row["announcement_id"]),"message":"Announcement published and users notified."})


async def admin_activity_log(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("SELECT audit_id,admin_id,action,target_type,target_id,detail,created_at FROM admin_audit_log ORDER BY audit_id DESC LIMIT 100")
    return json_response({"items":[{"id":int(r["audit_id"]),"admin_id":int(r["admin_id"]),"action":r["action"],"target_type":r["target_type"],"target_id":r["target_id"],"detail":r["detail"] if isinstance(r["detail"],dict) else (json.loads(r["detail"]) if r["detail"] else {}),"created_at":r["created_at"].isoformat()} for r in rows]})


async def api_referral_quality(request):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        total=int(await c.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1",uid) or 0)
        paid=int(await c.fetchval("SELECT COUNT(*) FROM users WHERE referred_by=$1 AND referral_paid=TRUE",uid) or 0)
        pending=int(await c.fetchval("SELECT COUNT(*) FROM referral_review_queue WHERE referrer_id=$1 AND status='pending'",uid) or 0)
        rejected=int(await c.fetchval("SELECT COUNT(*) FROM referral_review_queue WHERE referrer_id=$1 AND status='rejected'",uid) or 0)
    return json_response({"total":total,"rewarded":paid,"pending_review":pending,"not_qualified":rejected})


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
    if await _feature_lock_enabled("leaderboard"):
        message = await core.get_setting("feature_lock_leaderboard_message", "Leaderboard is temporarily locked.")
        return json_response({"locked": True, "error": str(message)}, 423)
    uid = request["tg_user"]["id"]
    period = request.query.get("period", "weekly").strip().lower()
    category = request.query.get("category", "earnings").strip().lower()
    if period not in ("weekly", "monthly", "all_time"):
        raise web.HTTPBadRequest(text="Unknown leaderboard period")
    if category not in ("referrals", "earnings", "campaigns"):
        raise web.HTTPBadRequest(text="Unknown leaderboard category")

    since = None
    if period == "weekly":
        since = await core.db_pool.fetchval(
            "SELECT date_trunc('week', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'")
    elif period == "monthly":
        since = await core.db_pool.fetchval(
            "SELECT date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'")

    excluded_admins = list(core.ADMIN_IDS)
    async with core.db_pool.acquire() as c:
        if category == "referrals":
            query = """
              WITH scores AS (
                SELECT pl.user_id, COUNT(DISTINCT referred.user_id)::BIGINT AS score
                FROM points_ledger pl
                JOIN users referrer ON referrer.user_id=pl.user_id
                JOIN users referred ON referred.referred_by=pl.user_id
                WHERE pl.reason='referral' AND pl.delta>0
                  AND ($1::timestamptz IS NULL OR pl.created_at >= $1)
                  AND referrer.is_banned=FALSE AND referred.is_banned=FALSE
                  AND NOT (pl.user_id=ANY($2::bigint[]))
                  AND EXISTS (
                    SELECT 1 FROM points_ledger activity
                    WHERE activity.user_id=referred.user_id AND activity.delta>0
                      AND activity.reason=ANY(ARRAY[
                        'task','campaign','ad_monetag','ad_adsun',
                        'daily_checkin','official_task'
                      ]::text[])
                  )
                GROUP BY pl.user_id
              ), ranked AS (
                SELECT user_id,score,RANK() OVER(ORDER BY score DESC) AS rank FROM scores
              )
              SELECT user_id,score,rank FROM ranked ORDER BY score DESC,user_id ASC LIMIT 50
            """
        elif category == "campaigns":
            query = """
              WITH scores AS (
                SELECT cj.user_id, COUNT(*)::BIGINT AS score
                FROM campaign_joins cj JOIN users u ON u.user_id=cj.user_id
                WHERE cj.status='approved' AND ($1::timestamptz IS NULL OR cj.created_at >= $1)
                  AND u.is_banned=FALSE AND NOT (cj.user_id=ANY($2::bigint[]))
                GROUP BY cj.user_id
              ), ranked AS (
                SELECT user_id,score,RANK() OVER(ORDER BY score DESC) AS rank FROM scores
              )
              SELECT user_id,score,rank FROM ranked ORDER BY score DESC,user_id ASC LIMIT 50
            """
        else:
            query = """
              WITH scores AS (
                SELECT pl.user_id,SUM(pl.delta)::BIGINT AS score
                FROM points_ledger pl JOIN users u ON u.user_id=pl.user_id
                WHERE pl.delta>0 AND pl.reason=ANY($3::text[])
                  AND ($1::timestamptz IS NULL OR pl.created_at >= $1)
                  AND u.is_banned=FALSE AND NOT (pl.user_id=ANY($2::bigint[]))
                GROUP BY pl.user_id
              ), ranked AS (
                SELECT user_id,score,RANK() OVER(ORDER BY score DESC) AS rank FROM scores
              )
              SELECT user_id,score,rank FROM ranked ORDER BY score DESC,user_id ASC LIMIT 50
            """
        reasons = ["task","campaign","referral","ad_monetag","ad_adsun","daily_checkin","official_task"]
        args = (since, excluded_admins, reasons) if category == "earnings" else (since, excluded_admins)
        rows = await c.fetch(query, *args)
        my_query = query.replace("LIMIT 50", "")
        my_sql = my_query.rsplit("SELECT user_id,score,rank FROM ranked",1)[0] + \
                 "SELECT user_id,score,rank FROM ranked WHERE user_id=$" + str(4 if category == "earnings" else 3)
        my_row = await c.fetchrow(my_sql, *args, uid)

        user_ids = [int(row["user_id"]) for row in rows]
        if user_ids:
            await c.execute("""INSERT INTO user_public_profiles(user_id)
                SELECT user_id FROM users WHERE user_id=ANY($1::bigint[])
                ON CONFLICT(user_id) DO NOTHING""", user_ids)
            profile_rows = await c.fetch("""SELECT p.user_id,p.public_key,p.display_name,p.avatar_style,
                p.profile_theme,p.avatar_frame,p.is_public,
                (EXISTS(SELECT 1 FROM vip_memberships m WHERE m.user_id=p.user_id
                    AND m.status='active' AND m.expires_at>NOW())
                 OR EXISTS(SELECT 1 FROM vip_test_access t WHERE t.user_id=p.user_id
                    AND t.expires_at>NOW())) AS vip
                FROM user_public_profiles p WHERE p.user_id=ANY($1::bigint[])""", user_ids)
            profiles = {int(p["user_id"]):p for p in profile_rows}
        else:
            profiles = {}

    unit = "referrals" if category == "referrals" else ("campaigns" if category == "campaigns" else "points")
    leaderboard=[]
    for row in rows:
        p=profiles.get(int(row["user_id"]))
        visible=bool(p and p["is_public"])
        leaderboard.append({
            "rank":int(row["rank"]),
            "label":p["display_name"] if visible else "Private Member",
            "profile_key":str(p["public_key"]) if visible else None,
            "avatar_style":p["avatar_style"] if visible else "obsidian",
            "profile_theme":p["profile_theme"] if visible else "obsidian",
            "avatar_frame":p["avatar_frame"] if visible and p["vip"] else "none",
            "vip":bool(p["vip"]) if visible else False,
            "score":int(row["score"]),
            "points":int(row["score"]),
            "is_me":int(row["user_id"])==uid,
        })
    return json_response({
        "period":period,"category":category,"unit":unit,
        "my_rank":int(my_row["rank"]) if my_row else None,
        "my_score":int(my_row["score"]) if my_row else 0,
        "my_points":int(my_row["score"]) if my_row else 0,
        "leaderboard":leaderboard,
    })


async def _feature_lock_enabled(feature):
    value = await core.get_setting(f"feature_lock_{feature}", "true")
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


async def api_feature_status(request):
    locked = await _feature_lock_enabled("leaderboard")
    message = await core.get_setting(
        "feature_lock_leaderboard_message",
        "Leaderboard will unlock when the EarnWave community grows.",
    )
    return json_response({"leaderboard_locked": locked, "leaderboard_message": str(message)})


async def admin_feature_locks_get(request):
    await require_admin(request)
    locked = await _feature_lock_enabled("leaderboard")
    message = await core.get_setting(
        "feature_lock_leaderboard_message",
        "Leaderboard will unlock when the EarnWave community grows.",
    )
    return json_response({"leaderboard_locked": locked, "leaderboard_message": str(message)})


async def admin_feature_locks_save(request):
    await require_admin(request)
    data = await body_json(request)
    if data.get("feature") != "leaderboard" or not isinstance(data.get("locked"), bool):
        raise web.HTTPBadRequest(text="Choose a feature and a valid lock state.")
    message = " ".join(str(data.get("message", "")).split())[:240]
    if not message:
        message = "This feature is temporarily locked. Please check back later."
    locked = data["locked"]
    await core.set_setting("feature_lock_leaderboard", "true" if locked else "false")
    await core.set_setting("feature_lock_leaderboard_message", message)
    async with core.db_pool.acquire() as c:
        await c.execute(
            """INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail)
               VALUES($1,'update_feature_lock','feature','leaderboard',$2::jsonb)""",
            request["tg_user"]["id"], json.dumps({"locked": locked, "message": message}),
        )
    return json_response({"ok": True, "leaderboard_locked": locked, "leaderboard_message": message})


VIP_ENTITLEMENT_COLUMNS = {
    "vip_badge": "vip_badge_enabled",
    "priority_support": "priority_support_enabled",
    "early_access": "early_access_enabled",
}


async def get_active_vip_membership(conn, user_id):
    """Return paid VIP first, otherwise temporary admin-only test access."""
    current = await conn.fetchrow(
        """SELECT m.membership_id,m.plan_code,m.status,m.started_at,m.expires_at,
                  GREATEST(0,CEIL(EXTRACT(EPOCH FROM (m.expires_at-NOW()))/86400))::int AS days_remaining,
                  p.code AS code,p.name,p.badge_label,p.accent,p.vip_badge_enabled,
                  p.priority_support_enabled,p.early_access_enabled,p.benefits,
                  FALSE AS is_test_access
           FROM vip_memberships m JOIN vip_plans p ON p.code=m.plan_code
           WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
           ORDER BY m.expires_at DESC LIMIT 1""", user_id)
    if current:
        return current
    return await conn.fetchrow(
        """SELECT 0::bigint AS membership_id,'vip_experience'::text AS plan_code,
                  'active'::text AS status,
                  t.created_at AS started_at,t.expires_at,
                  GREATEST(0,CEIL(EXTRACT(EPOCH FROM (t.expires_at-NOW()))/86400))::int AS days_remaining,
                  p.code AS code,p.name,p.badge_label,p.accent,p.vip_badge_enabled,
                  p.priority_support_enabled,p.early_access_enabled,p.benefits,
                  TRUE AS is_test_access
           FROM vip_test_access t JOIN vip_plans p ON p.code='vip_experience'
           WHERE t.user_id=$1 AND t.expires_at>NOW()""", user_id)


async def user_has_vip_entitlement(conn, user_id, entitlement):
    """Check paid membership or active admin test access."""
    column = VIP_ENTITLEMENT_COLUMNS.get(str(entitlement))
    if not column:
        raise ValueError("Unknown VIP entitlement.")
    return bool(await conn.fetchval(
        f"""SELECT
              EXISTS(SELECT 1 FROM vip_memberships m JOIN vip_plans p ON p.code=m.plan_code
                     WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW() AND p.{column})
              OR EXISTS(SELECT 1 FROM vip_test_access t JOIN vip_plans p ON p.code='vip_experience'
                        WHERE t.user_id=$1 AND t.expires_at>NOW() AND p.{column})""", user_id))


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


async def api_vip_visual_settings_get(request):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        row=await c.fetchrow("""SELECT live_effect,profile_theme,avatar_frame,name_accent
            FROM user_vip_visual_settings WHERE user_id=$1""",uid)
        vip_active=bool(await c.fetchval("""SELECT
            EXISTS(SELECT 1 FROM vip_memberships m JOIN vip_plans p ON p.code=m.plan_code
                   WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
                     AND p.code='vip_experience')
            OR EXISTS(SELECT 1 FROM vip_test_access t
                      WHERE t.user_id=$1 AND t.expires_at>NOW())""",uid))
        owned=await c.fetch("SELECT theme_code FROM profile_theme_ownership WHERE user_id=$1",uid)
    saved={
        "live_effect":row["live_effect"] if row else "none",
        "profile_theme":row["profile_theme"] if row else "obsidian",
        "avatar_frame":row["avatar_frame"] if row else "none",
        "name_accent":row["name_accent"] if row else "silver",
    }
    premium_themes={"aurora","crimson","celestial","glacier"}
    owned_codes={r["theme_code"] for r in owned}
    theme=saved["profile_theme"]
    if theme in premium_themes and not vip_active and theme not in owned_codes:
        theme="obsidian"
    return json_response({
        "vip_active":vip_active,
        "live_effect":saved["live_effect"] if vip_active else "none",
        "saved_live_effect":saved["live_effect"],
        "profile_theme":theme,
        "saved_profile_theme":saved["profile_theme"],
        "avatar_frame":saved["avatar_frame"] if vip_active else "none",
        "saved_avatar_frame":saved["avatar_frame"],
        "name_accent":saved["name_accent"] if vip_active else "silver",
        "saved_name_accent":saved["name_accent"],
    })


async def api_vip_visual_settings_save(request):
    uid=request["tg_user"]["id"]
    data=await body_json(request)
    allowed_effects={"none","rain","snow","galaxy","aurora"}
    allowed_themes={"obsidian","imperial","jade","aurora","crimson","celestial","glacier"}
    allowed_frames={"none","halo","filigree","crown","monolith"}
    allowed_accents={"silver","gold","jade","aurora","crimson","violet"}
    async with core.db_pool.acquire() as c:
        current=await c.fetchrow("""SELECT live_effect,profile_theme,avatar_frame,name_accent
            FROM user_vip_visual_settings WHERE user_id=$1""",uid)
        vip_active=bool(await c.fetchval("""SELECT
            EXISTS(SELECT 1 FROM vip_memberships m JOIN vip_plans p ON p.code=m.plan_code
                   WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
                     AND p.code='vip_experience')
            OR EXISTS(SELECT 1 FROM vip_test_access t
                      WHERE t.user_id=$1 AND t.expires_at>NOW())""",uid))
        effect=str(data.get("live_effect",current["live_effect"] if current else "none")).lower()
        theme=str(data.get("profile_theme",current["profile_theme"] if current else "obsidian")).lower()
        frame=str(data.get("avatar_frame",current["avatar_frame"] if current else "none")).lower()
        accent=str(data.get("name_accent",current["name_accent"] if current else "silver")).lower()
        if effect not in allowed_effects or theme not in allowed_themes or frame not in allowed_frames or accent not in allowed_accents:
            raise web.HTTPBadRequest(text="Choose a supported visual setting.")
        if not vip_active:
            if (data.get("live_effect") not in (None,"none")
                or data.get("avatar_frame") not in (None,"none")
                or data.get("name_accent") not in (None,"silver")):
                raise web.HTTPForbidden(text="Live effects and advanced profile customization require active VIP.")
            if theme in {"aurora","crimson","celestial","glacier"}:
                owned=await c.fetchval("SELECT 1 FROM profile_theme_ownership WHERE user_id=$1 AND theme_code=$2",uid,theme)
                if not owned:
                    raise web.HTTPForbidden(text="This premium theme requires active VIP or a permanent theme unlock.")
            effect=current["live_effect"] if current else "none"
            frame=current["avatar_frame"] if current else "none"
            accent=current["name_accent"] if current else "silver"
        await c.execute("""INSERT INTO user_vip_visual_settings(user_id,live_effect,profile_theme,avatar_frame,name_accent)
            VALUES($1,$2,$3,$4,$5)
            ON CONFLICT(user_id) DO UPDATE SET live_effect=EXCLUDED.live_effect,
              profile_theme=EXCLUDED.profile_theme,avatar_frame=EXCLUDED.avatar_frame,
              name_accent=EXCLUDED.name_accent,updated_at=NOW()""",
            uid,effect,theme,frame,accent)
    return await api_vip_visual_settings_get(request)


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
                     "is_test_access":bool(current.get("is_test_access",False)),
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
    if code != "vip_experience":
        raise web.HTTPBadRequest(text="EarnWave has one VIP Experience plan.")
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
    # Theme invoices use ewtheme and are answered by stars_payments.
    if not str(query.invoice_payload or "").startswith("ewvip:"):
        raise SkipHandler()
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
                    """SELECT o.user_id,o.plan_code,o.amount_stars,o.duration_days,o.invoice_payload,o.status,p.is_active,p.allow_stars
                       FROM vip_stars_orders o JOIN vip_plans p ON p.code=o.plan_code
                       WHERE o.order_id=$1 FOR UPDATE OF o""",
                    order_id
                )
                banned=await c.fetchval("SELECT is_banned FROM users WHERE user_id=$1",uid)
                valid=bool(row and row["status"]=="pending" and row["is_active"] and row["allow_stars"] and not banned
                    and int(row["user_id"])==uid and row["invoice_payload"]==query.invoice_payload
                    and row["plan_code"]=="vip_experience"
                    and int(row["amount_stars"])==59 and int(row["duration_days"])==365
                    and int(query.total_amount)==59)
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
    # A theme purchase must not be refunded by the VIP handler.
    if not (len(parts)==3 and parts[0]=="ewvip"):
        raise SkipHandler()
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
                # Re-check account eligibility at delivery time. A user may be
                # banned after pre-checkout but before Telegram confirms payment.
                user_is_banned = await c.fetchval(
                    "SELECT is_banned FROM users WHERE user_id=$1",
                    uid,
                )
                if order and int(order["user_id"])==uid and order["status"]=="paid" and order["telegram_payment_charge_id"]==payment.telegram_payment_charge_id:
                    return
                if (order and int(order["user_id"])==uid and not user_is_banned and order["status"]=="pending"
                    and order["invoice_payload"]==payment.invoice_payload
                    and order["plan_code"]=="vip_experience"
                    and int(order["duration_days"])==365 and int(order["amount_stars"])==59
                    and payment.currency=="XTR" and int(payment.total_amount)==59):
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
            if not row or row["status"] not in ("paid","refund_pending") or not row["telegram_payment_charge_id"]:
                raise web.HTTPConflict(text="Only paid or previously failed VIP Stars refunds can be retried.")
            await c.execute(
                "UPDATE vip_stars_orders SET status='refund_pending' WHERE order_id=$1",
                order_id
            )
    try:
        await core.bot.refund_star_payment(
            user_id=row["user_id"],telegram_payment_charge_id=row["telegram_payment_charge_id"]
        )
    except Exception as exc:
        # Keep refund_pending so an admin can retry from the VIP Stars orders panel.
        # Never mark the order paid again after a refund attempt has failed.
        print("VIP Stars admin refund failed; retry remains available:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram refund failed. This order remains marked refund_pending; you can retry the refund from Admin → VIP Stars orders.")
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
            normalized_txid=core.normalize_txid(order["txid"])
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",normalized_txid)
            reused=await c.fetchval("""SELECT 1 FROM advertiser_transactions
                WHERE tx_type='deposit' AND LOWER(REPLACE(LOWER(reference),'0x',''))=$1 LIMIT 1""",
                normalized_txid)
            registry_reused=await c.fetchval(
                "SELECT 1 FROM deposit_txid_registry WHERE txid=$1 LIMIT 1",normalized_txid)
            if reused or registry_reused:
                raise web.HTTPConflict(text="This transaction hash has already been used or reserved for an EarnWave deposit.")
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
               WHERE p.is_active=TRUE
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
               FROM vip_plans WHERE is_active=TRUE ORDER BY sort_order,plan_id"""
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
    if code != "vip_experience":
        raise web.HTTPBadRequest(text="EarnWave has one fixed VIP Experience plan.")
    async with core.db_pool.acquire() as c:
        row = await c.fetchrow(
            """UPDATE vip_plans SET
                 name='VIP Experience',badge_label='VIP MEMBER',accent='gold',
                 duration_days=365,price_stars=59,allow_stars=TRUE,
                 allow_usdt=FALSE,allow_points=FALSE,price_usdt=0,price_points=0,
                 vip_badge_enabled=TRUE,priority_support_enabled=FALSE,
                 early_access_enabled=FALSE,
                 benefits=ARRAY['App-wide live effects','Exclusive profile themes','VIP badge',
                               'Animated profile frame','Advanced profile customization'],
                 is_active=TRUE,sort_order=1,updated_at=NOW()
               WHERE code='vip_experience' RETURNING plan_id"""
        )
        await c.execute("UPDATE vip_plans SET is_active=FALSE WHERE code<>'vip_experience'")
    if not row:
        raise web.HTTPNotFound(text="VIP Experience plan is not initialized.")
    return json_response({"ok":True,"id":int(row["plan_id"]),"message":"The single VIP Experience plan is fixed at 365 days and 59 Stars."})


async def admin_vip_test_access_get(request):
    admin_id = await require_admin(request)
    async with core.db_pool.acquire() as c:
        row = await c.fetchrow(
            "SELECT expires_at FROM vip_test_access WHERE user_id=$1 AND expires_at>NOW()",
            admin_id)
    return json_response({"enabled": bool(row), "expires_at": row["expires_at"] if row else None})


async def admin_vip_test_access_set(request):
    admin_id = await require_admin(request)
    data = await body_json(request)
    action = str(data.get("action", "")).strip().lower()
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action == "enable":
                try:
                    days = int(data.get("days", 1))
                except (TypeError, ValueError):
                    raise web.HTTPBadRequest(text="Choose 1 or 7 days.")
                if days not in (1, 7):
                    raise web.HTTPBadRequest(text="Test access can be enabled for 1 or 7 days.")
                exists = await c.fetchval("SELECT 1 FROM users WHERE user_id=$1", admin_id)
                plan = await c.fetchval("SELECT 1 FROM vip_plans WHERE code='vip_experience' AND is_active=TRUE")
                if not exists or not plan:
                    raise web.HTTPConflict(text="Admin account or active VIP Experience plan is missing.")
                row = await c.fetchrow(
                    """INSERT INTO vip_test_access(user_id,expires_at,granted_by)
                       VALUES($1,NOW()+($2::int*INTERVAL '1 day'),$1)
                       ON CONFLICT(user_id) DO UPDATE
                         SET expires_at=EXCLUDED.expires_at,granted_by=EXCLUDED.granted_by,created_at=NOW()
                       RETURNING expires_at""", admin_id, days)
                result = {"ok": True, "enabled": True, "expires_at": row["expires_at"],
                          "message": f"VIP test access enabled for {days} day(s). No Stars charged and no sale recorded."}
            elif action == "disable":
                await c.execute("DELETE FROM vip_test_access WHERE user_id=$1", admin_id)
                result = {"ok": True, "enabled": False, "expires_at": None,
                          "message": "VIP test access disabled. Paid membership, if any, is unchanged."}
            else:
                raise web.HTTPBadRequest(text="Choose enable or disable.")
    return json_response(result)


async def admin_vip_membership_action(request):
    admin_id = await require_admin(request)
    data = await body_json(request)
    action = str(data.get("action", "")).strip().lower()
    try:
        uid = int(data.get("user_id"))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Enter a valid Telegram user ID.")
    if uid <= 0 or uid > 9223372036854775807:
        raise web.HTTPBadRequest(text="Enter a valid Telegram user ID.")

    if action == "grant":
        try:
            days = int(data.get("days", 365))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Enter a valid VIP duration in days.")
        if days < 1 or days > 3650:
            raise web.HTTPBadRequest(text="VIP duration must be between 1 and 3,650 days.")
        # Create a minimal EarnWave account if this Telegram ID has never opened the app.
        # This lets an administrator grant VIP before the recipient registers.
        await core.register_user(uid)
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                plan = await c.fetchval(
                    "SELECT 1 FROM vip_plans WHERE code='vip_experience' AND is_active=TRUE")
                if not plan:
                    raise web.HTTPNotFound(text="Active VIP Experience plan not found.")
                sub = await activate_vip_membership(
                    c, uid, "vip_experience", days, admin_id)
                result = {
                    "ok": True,
                    "membership_id": int(sub["membership_id"]),
                    "expires_at": sub["expires_at"],
                    "days": days,
                }
        try:
            await core.bot.send_message(
                uid, f"EarnWave VIP has been gifted to you for {days} day(s), until {result['expires_at']}."
            )
        except Exception:
            pass
        return json_response(result)

    if action == "revoke":
        try:
            mid = int(data.get("membership_id"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Enter a valid membership ID.")
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                row = await c.fetchrow(
                    """UPDATE vip_memberships SET status='revoked'
                       WHERE membership_id=$1 AND user_id=$2 AND status='active'
                       RETURNING membership_id""", mid, uid)
                if not row:
                    raise web.HTTPNotFound(text="Active membership not found.")
        try:
            await core.bot.send_message(
                uid, "Your EarnWave VIP membership has been revoked by an administrator.")
        except Exception:
            pass
        return json_response({"ok": True, "membership_id": int(row["membership_id"])})

    raise web.HTTPBadRequest(text="Unknown membership action.")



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
    campaigns = []
    for r, is_channel in zip(rows, allowed):
        if not is_channel:
            continue
        points = reward_points_or_none(r["reward_per_join"])
        campaigns.append({"id":r["campaign_id"],"title":r["title"],"link":r["channel_link"],
            "target":r["target_members"],"joined":r["verified_joins"],"reward":str(r["reward_per_join"]),
            "reward_points":points,"reward_points_exact":points is not None,
            "is_test":r["is_test"],"status":r["my_status"]})
    return json_response({"campaigns":campaigns})


async def api_campaign_audience_insights(request):
    """Read-only, privacy-thresholded country aggregates for advertisers."""
    excluded_admins = list(core.ADMIN_IDS)
    rows = await core.db_pool.fetch("""
      WITH base_users AS (
        SELECT user_id,COALESCE(NULLIF(BTRIM(country_code),''),'ZZ') AS country_code,created_at,last_seen_at
        FROM users WHERE is_banned=FALSE AND NOT (user_id=ANY($1::bigint[]))
      ), user_rollup AS (
        SELECT country_code,COUNT(*)::bigint AS total_users,
          (COUNT(*) FILTER (WHERE last_seen_at>=NOW()-INTERVAL '30 days'))::bigint AS active_users_30d,
          (COUNT(*) FILTER (WHERE created_at>=NOW()-INTERVAL '30 days'))::bigint AS new_users_30d
        FROM base_users GROUP BY country_code
      ), completed AS (
        SELECT b.country_code,COUNT(*)::bigint AS campaign_completions
        FROM (
          SELECT user_id FROM discovery_campaign_submissions WHERE status='approved'
          UNION ALL
          SELECT user_id FROM campaign_joins WHERE status='approved'
        ) s JOIN base_users b USING(user_id)
        GROUP BY b.country_code
      ), paid AS (
        SELECT b.country_code,COUNT(*)::bigint AS paid_withdrawals
        FROM withdrawals w JOIN base_users b USING(user_id)
        WHERE w.status='paid' GROUP BY b.country_code
      )
      SELECT u.country_code,u.total_users,u.active_users_30d,u.new_users_30d,
        COALESCE(c.campaign_completions,0)::bigint AS campaign_completions,
        COALESCE(p.paid_withdrawals,0)::bigint AS paid_withdrawals
      FROM user_rollup u LEFT JOIN completed c USING(country_code)
      LEFT JOIN paid p USING(country_code)
      ORDER BY u.total_users DESC,u.country_code ASC
    """, excluded_admins)
    fields = ("total_users", "active_users_30d", "new_users_30d", "campaign_completions", "paid_withdrawals")
    total_users = sum(int(row["total_users"] or 0) for row in rows)
    countries = []
    hidden = {key: 0 for key in fields}
    for row in rows:
        item = {key: int(row[key] or 0) for key in fields}
        if item["total_users"] < 5:
            for key in fields:
                hidden[key] += item[key]
            continue
        countries.append({"country_code": str(row["country_code"] or "ZZ").strip(), **item})
    if hidden["total_users"]:
        countries.append({"country_code": "OTHER", **hidden})
    countries.sort(key=lambda item: (-item["total_users"], item["country_code"]))
    for item in countries:
        item["percentage"] = round(item["total_users"] * 100 / total_users, 1) if total_users else 0
    totals = {key: sum(item[key] for item in countries) for key in fields}
    return json_response({"totals": totals, "countries": countries, "privacy_threshold": 5,
        "active_window_days": 30, "targeting_enabled": False})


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

    prohibited=content_policy.disallowed_reason(title,link)
    if prohibited:
        raise web.HTTPForbidden(text="This campaign appears to involve prohibited "+prohibited+" content.")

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
    if reward < Decimal("0.01"):
        raise web.HTTPBadRequest(text="Reward per join must be at least 0.01 USDT (10 points).")
    try:
        core.usdt_to_points_exact(reward)
    except ValueError:
        raise web.HTTPBadRequest(text="Reward per join must use 0.001 USDT increments so the points amount is exact.")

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

    commission_rate = Decimal(str(await core.get_setting("campaign_commission_percent", "20")))
    gross_budget, reward_pool, commission = core.campaign_budget_breakdown(reward, target, commission_rate)
    if gross_budget < Decimal("1"):
        raise web.HTTPBadRequest(text="Minimum total campaign budget is 1 USDT.")

    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            wallet = await c.fetchrow(
                "SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",
                uid,
            )
            available = wallet["available"] if wallet else Decimal("0")
            if not wallet or available < gross_budget:
                raise web.HTTPBadRequest(
                    text=f"Insufficient advertiser balance. Required: {gross_budget:.8f} USDT; available: {available:.8f} USDT."
                )

            await c.execute(
                """UPDATE advertiser_wallets
                   SET available=available-$1, reserved=reserved+$1, updated_at=NOW()
                   WHERE user_id=$2""",
                gross_budget,
                uid,
            )
            cid = await c.fetchval(
                """INSERT INTO campaigns(
                       advertiser_id,title,channel_link,target_members,reward_per_join,total_budget,
                       gross_budget,commission_amount,commission_rate,chat_id,status,is_test,budget_reserved
                   ) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'pending_payment',FALSE,TRUE)
                   RETURNING campaign_id""",
                uid,title,link,target,reward,reward_pool,gross_budget,commission,commission_rate,str(chat.id),
            )
            await core.record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_available",-gross_budget,"created")
            await core.record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_reserved",gross_budget,"created")

    for aid in core.ADMIN_IDS:
        try:
            await core.bot.send_message(
                aid,
                f"Campaign #{cid}: {title}\nAdvertiser: {uid}\n{link}\nTotal charge: {gross_budget} USDT\nCommission: {commission} USDT\nUser reward pool: {reward_pool} USDT\nUse /campaigns to review.",
            )
        except Exception:
            pass

    return json_response({
        "ok": True,
        "id": cid,
        "total_budget": format(reward_pool, "f"),
        "gross_budget": format(gross_budget, "f"),
        "commission": format(commission, "f"),
        "commission_percent": format(commission_rate, "f"),
        "reward_pool": format(reward_pool, "f"),
        "message": f"Campaign #{cid} created. Total {gross_budget:.8f} USDT (commission {commission_rate}%: {commission:.8f}; user reward pool {reward_pool:.8f}) reserved pending admin approval.",
    })


async def api_my_campaigns(request):
    """Return campaigns owned by the signed-in advertiser, including terminal states."""
    uid = request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""SELECT campaign_id,title,channel_link,target_members,verified_joins,
          reward_per_join,total_budget,gross_budget,commission_amount,commission_rate,spent,status,budget_reserved,created_at,updated_at
          FROM campaigns WHERE advertiser_id=$1 ORDER BY campaign_id DESC LIMIT 100""", uid)
    items=[]
    for r in rows:
        remaining = max(Decimal("0"), r["total_budget"] - r["spent"])
        points = reward_points_or_none(r["reward_per_join"])
        items.append({"id":r["campaign_id"],"title":r["title"],"link":r["channel_link"],
          "target":r["target_members"],"joined":r["verified_joins"],
          "reward":str(r["reward_per_join"]),"reward_points":points,"reward_points_exact":points is not None,
          "budget":str(r["total_budget"]),"gross_budget":str(r["gross_budget"] or r["total_budget"]),
          "commission":str(r["commission_amount"] or 0),"commission_percent":str(r["commission_rate"] or 0),
          "spent":str(r["spent"]),"remaining":str(remaining),"status":r["status"],
          "budget_reserved":bool(r["budget_reserved"]),
          "created_at":r["created_at"].isoformat() if r["created_at"] else ""})
    return json_response({"campaigns":items})


async def api_cancel_campaign(request):
    uid=request["tg_user"]["id"]; cid=path_integer(request,"cid")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            campaign=await c.fetchrow(
                """SELECT campaign_id,title,advertiser_id,total_budget,gross_budget,spent,status,budget_reserved
                   FROM campaigns WHERE campaign_id=$1 AND advertiser_id=$2 FOR UPDATE""",
                cid,uid
            )
            if not campaign:
                raise web.HTTPNotFound(text="Campaign not found.")
            if campaign["status"] not in ("pending_payment","pending_review","active"):
                raise web.HTTPConflict(text="Only pending or active campaigns can be cancelled.")
            if campaign["status"] in ("pending_payment","pending_review"):
                remaining=Decimal(campaign["gross_budget"] or campaign["total_budget"])
            else:
                remaining=max(Decimal("0"),campaign["total_budget"]-campaign["spent"])
            refunded=Decimal("0")
            if campaign["budget_reserved"] and remaining>0:
                wallet=await c.fetchrow(
                    "SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid
                )
                if not wallet or wallet["reserved"]<remaining:
                    raise web.HTTPConflict(text="Reserved campaign balance does not cover the remaining refund.")
                await c.execute(
                    """UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,
                       updated_at=NOW() WHERE user_id=$2""",remaining,uid
                )
                refunded=remaining
                await core.record_campaign_finance(c,cid,uid,"campaign_refund","advertiser_reserved",-remaining,"cancelled")
                await core.record_campaign_finance(c,cid,uid,"campaign_refund","advertiser_available",remaining,"cancelled")
            await c.execute(
                """UPDATE campaigns SET status='cancelled',budget_reserved=FALSE,updated_at=NOW()
                   WHERE campaign_id=$1""",cid
            )
            await add_notification(
                c,uid,"campaign","Campaign cancelled",
                f"Campaign #{cid} was cancelled. {refunded:.8f} USDT of unused budget was returned. Rewards already earned by users were not changed.",
                f"campaign:{cid}:cancelled"
            )
    return json_response({
        "ok":True,"message":f"Campaign cancelled. {refunded:.3f} USDT unused budget returned; user rewards already earned are unchanged."
    })


async def api_join_campaign(request):
    uid=request["tg_user"]["id"]; cid=path_integer(request, "cid")
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("""SELECT campaign_id,title,channel_link,chat_id,advertiser_id,
          target_members,verified_joins FROM campaigns
          WHERE campaign_id=$1 AND status='active' AND is_test=FALSE""",cid)
        user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1",uid)
    if not camp: raise web.HTTPNotFound(text="Campaign not found")
    if camp["verified_joins"]>=camp["target_members"]: raise web.HTTPConflict(text="Campaign target reached")
    if int(camp["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
        raise web.HTTPForbidden(text="The advertiser and their referrals cannot earn from this campaign.")
    if not await _campaign_is_public_channel(camp["chat_id"]):
        raise web.HTTPForbidden(text="Only public Telegram channel campaigns are supported.")
    try:
        member=await core.bot.get_chat_member(camp["chat_id"],uid)
        already_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
    except Exception as exc:
        print("Campaign pre-join membership check failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram could not verify your previous membership. Try again later.")
    if already_member:
        raise web.HTTPForbidden(text="This channel membership existed before your campaign request and is not eligible for a reward.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            current=await c.fetchrow("SELECT status FROM campaigns WHERE campaign_id=$1 AND status='active' FOR UPDATE",cid)
            if not current: raise web.HTTPConflict(text="Campaign is no longer active.")
            await c.execute("""INSERT INTO campaign_joins(campaign_id,user_id,preexisting_member)
              VALUES($1,$2,FALSE) ON CONFLICT DO NOTHING""",cid,uid)
            status=await c.fetchval("SELECT status FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
    return json_response({"ok":True,"status":status,"link":camp["channel_link"],"message":"Join the channel, then return and tap Verify."})


async def api_verify_campaign(request):
    uid=request["tg_user"]["id"]; cid=path_integer(request, "cid")
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT * FROM campaigns WHERE campaign_id=$1 AND status='active' AND is_test=FALSE",cid)
        join=await c.fetchrow("SELECT * FROM campaign_joins WHERE campaign_id=$1 AND user_id=$2",cid,uid)
        user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1",uid)
    if not camp or not join: raise web.HTTPNotFound(text="Campaign/join request not found")
    if int(camp["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
        raise web.HTTPForbidden(text="The advertiser and their referrals cannot earn from this campaign.")
    if join["preexisting_member"]:
        raise web.HTTPForbidden(text="This channel membership predates the campaign request and is not eligible.")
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
            user=await c.fetchrow("SELECT referred_by FROM users WHERE user_id=$1 FOR UPDATE",uid)
            if not campaign or not j or j["status"]!="pending": raise web.HTTPConflict(text="Request already processed")
            if j["preexisting_member"] or int(campaign["advertiser_id"])==uid or int(user["referred_by"] or 0)==int(campaign["advertiser_id"]):
                raise web.HTTPForbidden(text="This account is not eligible for this campaign reward.")
            if campaign["verified_joins"]>=campaign["target_members"]: raise web.HTTPConflict(text="Campaign target reached")
            reward=campaign["reward_per_join"]; spent=campaign["spent"]+reward
            if spent>campaign["total_budget"]: raise web.HTTPConflict(text="Campaign budget exhausted")
            try:
                points=core.usdt_to_points_exact(reward)
            except ValueError:
                raise web.HTTPConflict(text="Campaign reward precision needs admin review; no points were credited.")
            if points<1: raise web.HTTPBadRequest(text="Reward is too small")
            w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
            if not w or w["reserved"]<reward: raise web.HTTPConflict(text="Campaign accounting needs admin review")
            await c.execute("UPDATE campaign_joins SET status='approved' WHERE join_id=$1",j["join_id"])
            await c.execute("UPDATE campaigns SET verified_joins=verified_joins+1,spent=spent+$1,updated_at=NOW() WHERE campaign_id=$2",reward,cid)
            await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward,campaign["advertiser_id"])
            await core.record_campaign_finance(c,cid,campaign["advertiser_id"],"reward_paid","advertiser_reserved",-reward,str(j["join_id"]),uid)
            await core.record_campaign_finance(c,cid,campaign["advertiser_id"],"reward_paid","user_reward_liability",reward,str(j["join_id"]),uid)
            await core.apply_points(c,uid,points,"campaign","campaign_join",str(j["join_id"]),f"campaign_join:{j['join_id']}")
            reward_usdt=Decimal(reward)
            await add_notification(c,uid,"reward","Campaign completed",f"Your channel membership was verified. {points:,} points (" + "$" + f"{reward_usdt:.2f} USDT) were added.",f"campaign-join:{j['join_id']}")
            if campaign["verified_joins"]+1>=campaign["target_members"]:
                remaining=campaign["total_budget"]-spent
                await c.execute("UPDATE campaigns SET status='completed',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",cid)
                if campaign["budget_reserved"] and remaining>0:
                    w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
                    if not w or w["reserved"]<remaining: raise web.HTTPConflict(text="Campaign refund accounting mismatch")
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",remaining,campaign["advertiser_id"])
                    await core.record_campaign_finance(c,cid,campaign["advertiser_id"],"campaign_refund","advertiser_reserved",-remaining,"completed")
                    await core.record_campaign_finance(c,cid,campaign["advertiser_id"],"campaign_refund","advertiser_available",remaining,"completed")
    return json_response({"ok":True,"points_awarded":points,"reward_usdt":str(reward),"message":f"Membership verified! +{points} points (" + "$" + f"{Decimal(reward):.2f} USDT)."})


async def api_wallet(request):
    uid=request["tg_user"]["id"]; w=await core.ensure_wallet(uid)
    return json_response({"available":f"{w['available']:.2f}","reserved":f"{w['reserved']:.2f}",
      "min_withdraw":str(await core.get_setting("adv_min_withdraw","5")),
      "trc20":str(await core.get_setting("deposit_address_TRC20",core.USDT_TRC20_ADDRESS) or ""),
      "bep20":str(await core.get_setting("deposit_address_BEP20",core.USDT_BEP20_ADDRESS) or "")})


async def _fetch_if_table(conn, table_name, query, *args):
    """Fetch optional feature rows without breaking lean test or migration schemas."""
    exists = await conn.fetchval("SELECT to_regclass($1) IS NOT NULL", "public." + table_name)
    return await conn.fetch(query, *args) if exists else []


async def api_history(request):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        w=await c.fetch("SELECT withdrawal_id,amount,wallet,status,txid,rejection_reason,created_at FROM withdrawals WHERE user_id=$1 ORDER BY withdrawal_id DESC LIMIT 15",uid)
        a=await c.fetch("SELECT tx_id,tx_type,amount,network,status,created_at FROM advertiser_transactions WHERE user_id=$1 ORDER BY tx_id DESC LIMIT 15",uid)
        ledger = await c.fetch(
        """SELECT ledger_id, delta, reason, created_at FROM points_ledger
           WHERE user_id=$1 AND reason <> 'withdraw_hold'
           ORDER BY ledger_id DESC LIMIT 25""", uid)
        pending_tasks = await c.fetch(
            """SELECT s.submission_id,s.created_at,t.title,t.reward
               FROM submissions s JOIN tasks t USING(task_id)
               WHERE s.user_id=$1 AND s.status='pending'
               ORDER BY s.created_at DESC LIMIT 10""", uid)
        try:
            pending_official = await c.fetch(
                """SELECT x.completion_id,x.created_at,t.title,t.reward_points
                   FROM official_task_completions x JOIN official_tasks t USING(task_id)
                   WHERE x.user_id=$1 AND x.status='pending'
                   ORDER BY x.created_at DESC LIMIT 10""", uid)
        except Exception as exc:
            if "official_task_completions" not in str(exc) or "does not exist" not in str(exc):
                raise
            pending_official = []
        pending_campaigns = await c.fetch(
            """SELECT j.join_id,j.created_at,c.title,c.reward_per_join
               FROM campaign_joins j JOIN campaigns c USING(campaign_id)
               WHERE j.user_id=$1 AND j.status='pending'
               ORDER BY j.created_at DESC LIMIT 10""", uid)
        pending_discovery = await _fetch_if_table(c,"discovery_campaign_submissions",
            """SELECT s.submission_id,s.created_at,d.title,d.reward_usdt
               FROM discovery_campaign_submissions s JOIN discovery_campaigns d USING(campaign_id)
               WHERE s.user_id=$1 AND s.status='pending' ORDER BY s.created_at DESC LIMIT 10""",uid)
        pending_jobs = await _fetch_if_table(c,"community_job_submissions",
            """SELECT s.submission_id,s.created_at,j.title,j.reward_points
               FROM community_job_submissions s JOIN community_jobs j USING(job_id)
               WHERE s.user_id=$1 AND s.status='pending' ORDER BY s.created_at DESC LIMIT 10""",uid)
        pending_skills = await _fetch_if_table(c,"community_skill_submissions",
            """SELECT s.submission_id,s.created_at,ch.title,ch.reward_points
               FROM community_skill_submissions s JOIN community_skill_challenges ch USING(challenge_id)
               WHERE s.user_id=$1 AND s.status='pending' ORDER BY s.created_at DESC LIMIT 10""",uid)
    def signed_points(value):
        number = int(value)
        if number == 0:
            return "No points"
        return f"{number:+,} points"
    items=[]
    for r in w: items.append({"id":r["withdrawal_id"],"type":"Withdrawal","amount":f"{int(r['amount']):,} points","network":r["wallet"].split("|",1)[0],"status":r["status"],"txid":r["txid"] or "","rejection_reason":r["rejection_reason"] or "","created_at":r["created_at"].isoformat()})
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
        "daily_mission_bonus": "Funded daily mission bonus",
        "daily_knowledge": "Daily knowledge reward",
        "skill_challenge": "Skill challenge reward",
        "community_job": "Community job reward",
        "sponsor_challenge": "Sponsor challenge reward",
        "community_contribution": "Community contribution reward",
        "official_task": "Official EarnWave task",
        "admin": "Adjustment",
        "withdraw_refund": "Refund",
    }
    explanations = {
        "ad_monetag": "Reward credited after Monetag confirmed a valued ad event.",
        "ad_adsun": "Reward credited after AdSun confirmed a completed rewarded ad.",
        "task": "The task was approved and its points were added to your balance.",
        "campaign": "The campaign action was verified and paid from the advertiser's reserved budget.",
        "referral": "The referral qualified and the referral points were credited.",
        "daily_checkin": "Daily check-in reward posted to your points balance.",
        "daily_mission_bonus": "Bonus paid from the administrator-funded provider revenue pool.",
        "official_task": "The official EarnWave task was verified and its points were credited.",
        "withdraw_refund": "The withdrawal was rejected and the held points were returned.",
        "admin": "An administrator recorded a balance adjustment.",
    }
    for r in ledger:
        capped = str(r["reason"]).endswith("_capped")
        items.append({
            "id": r["ledger_id"],
            "type": labels.get(r["reason"], "Activity"),
            "amount": signed_points(r["delta"]),
            "network": "",
            "status": "daily limit" if capped else "posted",
            "explanation": "This ad did not earn points because the daily limit was reached." if capped else explanations.get(r["reason"], "Points ledger entry recorded."),
            "reason": r["reason"],
            "txid": "",
            "created_at": r["created_at"].isoformat() if r["created_at"] else "",
        })
    for r in pending_tasks:
        items.append({"id":r["submission_id"],"type":"Task reward","amount":f"+{int(r['reward']):,} points if approved",
            "network":"","status":"pending","explanation":f"{r['title']}: proof is waiting for admin review. Points are added only after approval.",
            "pending_reason":"Waiting for task proof review.","txid":"","created_at":r["created_at"].isoformat()})
    for r in pending_official:
        items.append({"id":r["completion_id"],"type":"Official task","amount":f"+{int(r['reward_points']):,} points if approved",
            "network":"","status":"pending","explanation":f"{r['title']}: completion is awaiting verification. No points have been credited yet.",
            "pending_reason":"Waiting for official task verification.","txid":"","created_at":r["created_at"].isoformat()})
    for r in pending_campaigns:
        pending_points = reward_points_or_none(r["reward_per_join"])
        amount_label = f"+{pending_points:,} points if verified" if pending_points is not None else "USDT reward needs admin precision review"
        items.append({"id":r["join_id"],"type":"Campaign reward","amount":amount_label,
            "network":"","status":"pending","explanation":f"{r['title']}: Telegram membership verification is still pending. The advertiser-funded reward is credited after verification.",
            "pending_reason":"Waiting for campaign verification.","txid":"","created_at":r["created_at"].isoformat()})
    for r in pending_discovery:
        points = reward_points_or_none(r["reward_usdt"])
        amount_label = f"+{points:,} points if approved" if points is not None else f"USDT {Decimal(r['reward_usdt']):.3f} if approved"
        items.append({"id":r["submission_id"],"type":"Discovery campaign","amount":amount_label,
            "network":"","status":"pending","explanation":f"{r['title']}: proof is awaiting advertiser/admin review. No points have been credited yet.",
            "pending_reason":"Waiting for discovery campaign proof review.","txid":"","created_at":r["created_at"].isoformat()})
    for r in pending_jobs:
        items.append({"id":r["submission_id"],"type":"Community job","amount":f"+{int(r['reward_points']):,} points if approved",
            "network":"","status":"pending","explanation":f"{r['title']}: submitted proof is waiting for review. Points are credited only after approval.",
            "pending_reason":"Waiting for community job verification.","txid":"","created_at":r["created_at"].isoformat()})
    for r in pending_skills:
        items.append({"id":r["submission_id"],"type":"Skill challenge","amount":f"+{int(r['reward_points']):,} points if approved",
            "network":"","status":"pending","explanation":f"{r['title']}: your proof is waiting for review. No points have been credited yet.",
            "pending_reason":"Waiting for skill challenge review.","txid":"","created_at":r["created_at"].isoformat()})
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



async def admin_referral_review_queue(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch(
            """SELECT review_id,referrer_id,referred_user_id,reason,created_at
               FROM referral_review_queue WHERE status='pending'
               ORDER BY created_at ASC LIMIT 100"""
        )
    return json_response({"items":[
        {"id":int(r["review_id"]),"referrer_id":int(r["referrer_id"]),
         "referred_user_id":int(r["referred_user_id"]),"reason":r["reason"],
         "created_at":r["created_at"].isoformat()} for r in rows
    ]})


async def admin_referral_review(request):
    await require_admin(request)
    data=await body_json(request)
    try:
        review_id=int(data.get("id"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Invalid referral review ID.")
    action=str(data.get("action","")).lower()
    if action not in ("approve","reject"):
        raise web.HTTPBadRequest(text="Choose approve or reject.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow(
                """SELECT review_id,referrer_id,referred_user_id,status
                   FROM referral_review_queue WHERE review_id=$1 FOR UPDATE""",
                review_id
            )
            if not row or row["status"]!="pending":
                raise web.HTTPConflict(text="Referral review not found or already handled.")
            if action=="approve":
                referred=await c.fetchrow(
                    "SELECT referred_by,referral_paid FROM users WHERE user_id=$1 FOR UPDATE",
                    row["referred_user_id"]
                )
                if not referred or int(referred["referred_by"] or 0)!=int(row["referrer_id"]):
                    raise web.HTTPConflict(text="Referral attribution no longer matches this review.")
                if referred["referral_paid"]:
                    raise web.HTTPConflict(text="This referral bonus has already been paid.")
                bonus=int(await core.get_setting("referral_bonus",core.REFERRAL_BONUS))
                if bonus<=0:
                    raise web.HTTPConflict(text="Referral bonus is currently disabled.")
                await core.apply_points(
                    c,row["referrer_id"],bonus,"referral","user",str(row["referred_user_id"]),
                    f"referral:{row['referred_user_id']}"
                )
                await c.execute(
                    "UPDATE users SET referral_paid=TRUE WHERE user_id=$1",
                    row["referred_user_id"]
                )
                status="approved"
                awarded=bonus
            else:
                status="rejected"
                awarded=0
            await c.execute(
                """UPDATE referral_review_queue SET status=$1,points_awarded=$2,
                   reviewed_by=$3,reviewed_at=NOW() WHERE review_id=$4""",
                status,awarded,request["tg_user"]["id"],review_id
            )
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'referral_review',$3,$4::jsonb)",
                request["tg_user"]["id"],"referral_"+status,str(review_id),json.dumps({"referrer_id":int(row["referrer_id"]),"referred_user_id":int(row["referred_user_id"]),"points_awarded":awarded}))
    return json_response({"ok":True,"message":"Referral "+status+(" and bonus awarded." if awarded else ".")})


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
    digest = hashlib.sha256(compressed).hexdigest()
    filename = time.strftime("earnwave-backup-%Y%m%d-%H%M%S.json.gz", time.gmtime())
    return web.Response(body=compressed,content_type="application/gzip",headers={"Content-Disposition": f'attachment; filename="{filename}"',"X-Backup-SHA256":digest,"X-Backup-Table-Count":str(len(export["tables"]))})


async def admin_finance(request):
    """Read-only finance view using recorded provider revenue and the points ledger."""
    await require_admin(request)
    start = core.utc_day_start()
    sources = ("ad_monetag", "ad_adsun", "task", "campaign", "referral", "admin",
               "daily_checkin", "daily_knowledge", "skill_challenge", "community_job",
               "sponsor_challenge", "community_contribution", "official_task", "ad_safety_report")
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
        held_user_withdrawals = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS points
               FROM withdrawals WHERE status IN ('pending','approved')""")
        pending_adv = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_withdrawals WHERE status='pending'""")
        approved_adv = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_withdrawals WHERE status='approved'""")
        held_adv_withdrawals = await c.fetchrow(
            """SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount
               FROM advertiser_withdrawals WHERE status IN ('pending','approved')""")
        issued_rows = await c.fetch(
            """SELECT reason,
                      COALESCE(SUM(delta) FILTER (WHERE delta > 0), 0) AS total_points,
                      COALESCE(SUM(delta) FILTER (WHERE delta > 0 AND created_at >= $1), 0) AS today_points
               FROM points_ledger
               WHERE reason = ANY($2::text[])
               GROUP BY reason""",
            start, list(sources),
        )
        provider_rows = await c.fetch(
            """SELECT provider,COALESCE(SUM(revenue_usdt),0) AS revenue,
                      COALESCE(SUM(impressions),0) AS impressions
               FROM provider_revenue_entries GROUP BY provider""")
        ad_points = await c.fetchval(
            """SELECT COALESCE(SUM(delta),0) FROM points_ledger
               WHERE reason = ANY($1::text[]) AND delta > 0""",
            ["ad_monetag", "ad_adsun"],
        )
        campaign_commission = await c.fetchval("SELECT COALESCE(SUM(amount),0) FROM campaign_finance_ledger WHERE account='platform_commission_revenue' AND amount>0")
    issued = {name: {"today": 0, "total": 0} for name in sources}
    for row in issued_rows:
        issued[row["reason"]] = {"today": int(row["today_points"]), "total": int(row["total_points"])}
    provider_revenue = {"monetag": {"usdt": "0.00", "impressions": 0, "cpm_usdt": "0.000000"},
                        "adsun": {"usdt": "0.00", "impressions": 0, "cpm_usdt": "0.000000"}}
    for row in provider_rows:
        revenue_value = Decimal(row["revenue"] or 0)
        impression_value = int(row["impressions"] or 0)
        cpm_value = (revenue_value * Decimal(1000) / Decimal(impression_value)) if impression_value else Decimal(0)
        provider_revenue[row["provider"]] = {
            "usdt": f"{revenue_value:.8f}",
            "impressions": impression_value,
            "cpm_usdt": f"{cpm_value:.6f}",
        }
    def usdt_points(value):
        return f"{(Decimal(int(value)) / Decimal(1000)):.2f}"
    def usdt_amount(value):
        return f"{Decimal(value or 0):.2f}"
    ad_provider_revenue = sum((Decimal(v["usdt"]) for v in provider_revenue.values()), Decimal("0"))
    campaign_commission_revenue = Decimal(campaign_commission or 0)
    total_revenue = ad_provider_revenue + campaign_commission_revenue
    ad_reward_cost = Decimal(int(ad_points or 0)) / Decimal(1000)
    return json_response({
        "day_boundary": "UTC",
        "user_points": points,
        "user_liability_usdt": usdt_points(points),
        "user_withdrawal_liability_usdt": usdt_points(held_user_withdrawals["points"]),
        "total_user_liability_usdt": usdt_points(points + int(held_user_withdrawals["points"] or 0)),
        "held_user_withdrawal_points": int(held_user_withdrawals["points"]),
        "held_user_withdrawals": {"count": int(held_user_withdrawals["count"]), "points": int(held_user_withdrawals["points"])},
        "advertiser_available_usdt": usdt_amount(available),
        "advertiser_reserved_usdt": usdt_amount(reserved),
        "advertiser_withdrawal_liability_usdt": usdt_amount(held_adv_withdrawals["amount"]),
        "advertiser_wallet_liability_usdt": usdt_amount(Decimal(available or 0) + Decimal(reserved or 0) + Decimal(held_adv_withdrawals["amount"] or 0)),
        "total_platform_liabilities_usdt": usdt_amount((Decimal(points + int(held_user_withdrawals["points"] or 0)) / Decimal(1000)) + Decimal(available or 0) + Decimal(reserved or 0) + Decimal(held_adv_withdrawals["amount"] or 0)),
        "platform_revenue_usdt": usdt_amount(total_revenue),
        "ad_provider_revenue_usdt": usdt_amount(ad_provider_revenue),
        "campaign_commission_revenue_usdt": usdt_amount(campaign_commission_revenue),
        "ad_reward_cost_usdt": usdt_amount(ad_reward_cost),
        "ad_net_usdt": usdt_amount(ad_provider_revenue - ad_reward_cost),
        "provider_revenue": provider_revenue,
        "pending_deposits": {"count": int(pending_deposits["count"]), "usdt": usdt_amount(pending_deposits["amount"])},
        "pending_withdrawals": {"count": int(pending_withdrawals["count"]), "points": int(pending_withdrawals["points"]), "usdt": usdt_points(pending_withdrawals["points"])},
        "approved_withdrawals": {"count": int(approved_withdrawals["count"]), "points": int(approved_withdrawals["points"]), "usdt": usdt_points(approved_withdrawals["points"])},
        "pending_advertiser_withdrawals": {"count": int(pending_adv["count"]), "usdt": usdt_amount(pending_adv["amount"])},
        "approved_advertiser_withdrawals": {"count": int(approved_adv["count"]), "usdt": usdt_amount(approved_adv["amount"])},
        "issued": issued,
    })


async def api_campaign_pricing(request):
    rate=Decimal(str(await core.get_setting("campaign_commission_percent","20")))
    return json_response({"commission_percent":str(rate),"minimum_reward_usdt":"0.01",
                          "minimum_campaign_budget_usdt":"1","points_per_usdt":int(core.POINTS_PER_USDT)})


async def admin_campaign_settings(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rate=await core.get_setting("campaign_commission_percent","20")
        totals=await c.fetchrow(
            """SELECT
                 COALESCE(-SUM(amount) FILTER (WHERE event_type='campaign_fund' AND account='advertiser_available'),0) AS gross_funded,
                 COALESCE(SUM(amount) FILTER (WHERE account='platform_commission_revenue'),0) AS commission,
                 COALESCE(SUM(amount) FILTER (WHERE account='user_reward_liability'),0) AS rewards,
                 COALESCE(SUM(amount) FILTER (WHERE event_type='campaign_refund' AND account='advertiser_available'),0) AS refunds
               FROM campaign_finance_ledger"""
        )
        rows=await c.fetch(
            """SELECT l.ledger_id,l.campaign_id,l.campaign_type,l.advertiser_id,l.user_id,l.event_type,l.account,l.amount,l.reference,l.created_at,
                      COALESCE(c.title,d.title,'Campaign #'||l.campaign_id::text) AS title
               FROM campaign_finance_ledger l
               LEFT JOIN campaigns c ON l.campaign_type='channel' AND c.campaign_id=l.campaign_id
               LEFT JOIN discovery_campaigns d ON l.campaign_type='discovery' AND d.campaign_id=l.campaign_id
               ORDER BY l.ledger_id DESC LIMIT 100"""
        )
    return json_response({
        "commission_percent":str(rate),
        "totals":{k:format(Decimal(totals[k] or 0),".8f") for k in ("gross_funded","commission","rewards","refunds")},
        "entries":[{k:(format(Decimal(v),".8f") if isinstance(v,Decimal) else v.isoformat() if hasattr(v,"isoformat") else v)
                    for k,v in dict(r).items()} for r in rows],
    })


async def admin_campaign_settings_save(request):
    await require_admin(request)
    data=await body_json(request)
    try:
        rate=Decimal(str(data.get("commission_percent")))
    except Exception:
        raise web.HTTPBadRequest(text="Enter a valid commission percentage.")
    if not rate.is_finite() or rate<0 or rate>50 or rate.as_tuple().exponent < -4:
        raise web.HTTPBadRequest(text="Commission must be between 0 and 50%, with at most 4 decimals.")
    await core.set_setting("campaign_commission_percent",str(rate))
    return json_response({"ok":True,"commission_percent":str(rate),
                          "message":f"Campaign commission set to {rate}% for new campaigns. Existing campaigns are unchanged."})


async def admin_summary(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        data={"users":await c.fetchval("SELECT COUNT(*) FROM users"),"points":await c.fetchval("SELECT COALESCE(SUM(points),0) FROM users"),
          "pending_withdrawals":await c.fetchval("SELECT COUNT(*) FROM withdrawals WHERE status='pending'"),
          "pending_deposits":await c.fetchval("SELECT COUNT(*) FROM advertiser_transactions WHERE tx_type='deposit' AND status='pending'"),
          "pending_submissions":(int(await c.fetchval("SELECT COUNT(*) FROM submissions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM official_task_completions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM discovery_campaign_submissions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM community_job_submissions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM community_skill_submissions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM community_contributions WHERE status='pending'") or 0)
                                + int(await c.fetchval("SELECT COUNT(*) FROM referral_review_queue WHERE status='pending'") or 0)),
          "pending_campaigns":(int(await c.fetchval("SELECT COUNT(*) FROM campaigns WHERE status IN ('pending_payment','pending_review')") or 0)
                              + int(await c.fetchval("SELECT COUNT(*) FROM discovery_campaigns WHERE status='pending'") or 0)
                              + int(await c.fetchval("SELECT COUNT(*) FROM community_jobs WHERE status='pending_review'") or 0)
                              + int(await c.fetchval("SELECT COUNT(*) FROM community_sponsor_challenges WHERE status='pending_review'") or 0))}
    return json_response(data)

async def admin_ad_revenue_list(request):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT r.revenue_id,r.provider,r.report_date,r.impressions,r.revenue_usdt,r.note,r.updated_at,
                      COALESCE((SELECT SUM(f.funded_usdt) FROM daily_mission_funds f
                                WHERE f.source_revenue_id=r.revenue_id),0) AS allocated_usdt
               FROM provider_revenue_entries r ORDER BY r.report_date DESC,r.provider LIMIT 90""")
    return json_response({"items":[
        {"id":int(r["revenue_id"]),"provider":r["provider"],"date":r["report_date"].isoformat(),
         "impressions":int(r["impressions"]),"revenue_usdt":str(r["revenue_usdt"]),
         "cpm_usdt":f"{(Decimal(r['revenue_usdt'] or 0)*Decimal(1000)/Decimal(r['impressions'])):.6f}" if int(r["impressions"] or 0) else "0.000000",
         "note":r["note"],"updated_at":r["updated_at"].isoformat() if r["updated_at"] else None}
        for r in rows
    ]})


async def admin_ad_revenue_save(request):
    await require_admin(request)
    data = await body_json(request)
    provider = str(data.get("provider","")).strip().lower()
    if provider not in ("monetag","adsun"):
        raise web.HTTPBadRequest(text="Choose Monetag or AdSun.")
    try:
        report_date = date.fromisoformat(str(data.get("date","")))
        impressions = int(data.get("impressions",0))
        revenue = Decimal(str(data.get("revenue_usdt","")))
    except (TypeError,ValueError,InvalidOperation):
        raise web.HTTPBadRequest(text="Enter a valid report date, impression count and revenue.")
    if impressions < 0 or impressions > 10**12 or not revenue.is_finite() or revenue < 0 or revenue > Decimal("1000000000"):
        raise web.HTTPBadRequest(text="Revenue and impressions must be non-negative and within range.")
    if revenue.as_tuple().exponent < -8:
        raise web.HTTPBadRequest(text="Revenue supports up to 8 decimal places.")
    note = " ".join(str(data.get("note","")).split())[:300]
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            existing = await c.fetchrow(
                "SELECT revenue_id FROM provider_revenue_entries WHERE provider=$1 AND report_date=$2 FOR UPDATE",
                provider, report_date)
            if existing:
                allocated = await c.fetchval(
                    "SELECT COALESCE(SUM(funded_usdt),0) FROM daily_mission_funds WHERE source_revenue_id=$1",
                    existing["revenue_id"])
                if revenue < Decimal(allocated or 0):
                    raise web.HTTPConflict(text="Revenue cannot be reduced below the amount already allocated to daily mission rewards.")
            row = await c.fetchrow(
                """INSERT INTO provider_revenue_entries(provider,report_date,impressions,revenue_usdt,note,recorded_by)
                   VALUES($1,$2,$3,$4,$5,$6)
                   ON CONFLICT(provider,report_date) DO UPDATE SET
                     impressions=EXCLUDED.impressions,revenue_usdt=EXCLUDED.revenue_usdt,
                     note=EXCLUDED.note,recorded_by=EXCLUDED.recorded_by,updated_at=NOW()
                   RETURNING revenue_id""",
                provider,report_date,impressions,revenue,note,request["tg_user"]["id"],
            )
    return json_response({"ok":True,"id":int(row["revenue_id"]),"message":"Provider revenue saved from the dashboard report."})


async def admin_list(request):
    await require_admin(request); kind=request.match_info["kind"]
    async with core.db_pool.acquire() as c:
        if kind=="users": rows=await c.fetch("SELECT user_id,points,is_banned FROM users ORDER BY user_id DESC LIMIT 100")
        elif kind=="submissions": rows=await c.fetch("SELECT submission_id,user_id,task_id,proof,status FROM submissions WHERE status='pending' ORDER BY submission_id DESC LIMIT 100")
        elif kind=="withdrawals": rows=await c.fetch("SELECT withdrawal_id,user_id,amount,wallet,status,txid,rejection_reason,reviewed_by,reviewed_at FROM withdrawals WHERE status IN ('pending','approved') ORDER BY withdrawal_id DESC LIMIT 100")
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
                previous = await c.fetchrow("SELECT is_banned FROM users WHERE user_id=$1 FOR UPDATE", item_id)
                if not previous: raise web.HTTPNotFound(text="User not found")
                reason = " ".join(str(data.get("reason", "")).split())[:500]
                r = await c.fetchrow("UPDATE users SET is_banned=$1 WHERE user_id=$2 RETURNING user_id,is_banned",action == "ban-user", item_id)
                await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'user',$3,$4::jsonb)",request["tg_user"]["id"],action.replace("-","_"),str(item_id),json.dumps({"before":bool(previous["is_banned"]),"after":bool(r["is_banned"]),"reason":reason or "No reason supplied"}))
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
                await c.execute("""INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail)
                    VALUES($1,'adjust_user_points','user',$2,$3::jsonb)""",request["tg_user"]["id"],str(item_id),json.dumps({"delta":delta,"before":int(user["points"]),"after":int(new_balance),"reason":note,"adjustment_id":int(adjustment_id)}))
            elif action in ("approve-submission","reject-submission"):
                r=await c.fetchrow("SELECT s.user_id,t.reward FROM submissions s JOIN tasks t USING(task_id) WHERE s.submission_id=$1 AND s.status='pending' FOR UPDATE OF s",item_id)
                if not r: raise web.HTTPNotFound(text="Pending submission not found")
                status="approved" if action.startswith("approve") else "rejected"
                await c.execute("UPDATE submissions SET status=$1 WHERE submission_id=$2",status,item_id)
                if status=="approved":
                    await core.apply_points(c, r["user_id"], r["reward"], "task", "submission", str(item_id), f"task_approve:{item_id}")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_task_reward','user',$2,$3::jsonb)",request["tg_user"]["id"],str(r["user_id"]),json.dumps({"submission_id":item_id,"reward_points":int(r["reward"])}))
                    await add_notification(c, r["user_id"], "reward", "Task approved", f"Your task was approved. {int(r['reward']):,} points were added.", f"task:{item_id}:approved")
                else:
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_task_submission','submission',$2,$3::jsonb)",request["tg_user"]["id"],str(item_id),json.dumps({"user_id":int(r["user_id"])}))
                    await add_notification(c, r["user_id"], "task", "Task not approved", "Your task submission was not approved. You can review the task requirements before trying another task.", f"task:{item_id}:rejected")
            elif action in ("approve-withdrawal","reject-withdrawal"):
                status="approved" if action.startswith("approve") else "rejected"
                reason=" ".join(str(data.get("reason","")).split())[:500]
                if status=="rejected" and len(reason)<5:
                    raise web.HTTPBadRequest(text="A clear rejection reason (at least 5 characters) is required.")
                r=await c.fetchrow("""UPDATE withdrawals SET status=$1,rejection_reason=$2,reviewed_by=$3,reviewed_at=NOW()
                    WHERE withdrawal_id=$4 AND status='pending' RETURNING user_id,amount,wallet""",status,reason if status=="rejected" else "",request["tg_user"]["id"],item_id)
                if not r: raise web.HTTPNotFound(text="Pending withdrawal not found")
                if status=="rejected":
                    await core.apply_points(c, r["user_id"], r["amount"], "withdraw_refund", "withdrawal", str(item_id), f"withdraw_refund:{item_id}")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_withdrawal_refund','user',$2,$3::jsonb)",request["tg_user"]["id"],str(r["user_id"]),json.dumps({"withdrawal_id":item_id,"refund_points":int(r["amount"]),"wallet":r["wallet"],"before_status":"pending","after_status":"rejected","reason":reason}))
                    await add_notification(c, r["user_id"], "withdrawal", "Withdrawal rejected", f"Your {int(r['amount']):,}-point withdrawal was rejected. Reason: {reason}. The points were returned.", f"user-withdrawal:{item_id}:rejected")
                else:
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_withdrawal','user',$2,$3::jsonb)",request["tg_user"]["id"],str(r["user_id"]),json.dumps({"withdrawal_id":item_id,"points":int(r["amount"]),"wallet":r["wallet"],"before_status":"pending","after_status":"approved","reason":reason or "Approved"}))
                    await add_notification(c, r["user_id"], "withdrawal", "Withdrawal approved", f"Your {int(r['amount']):,}-point withdrawal was approved and is awaiting payment.", f"user-withdrawal:{item_id}:approved")
            elif action=="mark-withdrawal-paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,item_id)
                if not r: raise web.HTTPNotFound(text="Approved withdrawal not found or TXID already used")
                await add_notification(c, r["user_id"], "withdrawal", "Withdrawal paid", "Your withdrawal has been marked as paid. Check your wallet for the transfer.", f"user-withdrawal:{item_id}:paid")
                await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'mark_withdrawal_paid','user',$2,$3::jsonb)",request["tg_user"]["id"],str(r["user_id"]),json.dumps({"withdrawal_id":item_id,"txid":txid,"before_status":"approved","after_status":"paid"}))
            elif action in ("approve-campaign","reject-campaign"):
                if action=="approve-campaign":
                    r=await c.fetchrow(
                        """SELECT campaign_id,advertiser_id,title,total_budget,commission_amount,budget_reserved
                           FROM campaigns WHERE campaign_id=$1 AND status='pending_payment' AND is_test=FALSE FOR UPDATE""",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                    fee=Decimal(r["commission_amount"] or 0)
                    if r["budget_reserved"] and fee>0:
                        wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not wallet or wallet["reserved"] < r["total_budget"] + fee:
                            raise web.HTTPConflict(text="Reserved balance does not cover commission and reward pool.")
                        await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",fee,r["advertiser_id"])
                        await core.record_campaign_finance(c,item_id,r["advertiser_id"],"commission_recognized","advertiser_reserved",-fee,"approved")
                        await core.record_campaign_finance(c,item_id,r["advertiser_id"],"commission_recognized","platform_commission_revenue",fee,"approved")
                    await c.execute("UPDATE campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1",item_id)
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_campaign','campaign',$2,$3::jsonb)",request["tg_user"]["id"],str(item_id),json.dumps({"advertiser_id":int(r["advertiser_id"]),"commission_usdt":str(fee)}))
                    await add_notification(c, r["advertiser_id"], "campaign", "Campaign approved", "Your campaign is approved and is now active.", f"campaign:{item_id}:approved")
                else:
                    r=await c.fetchrow("SELECT advertiser_id,total_budget,gross_budget,budget_reserved FROM campaigns WHERE campaign_id=$1 AND status IN ('pending_payment','pending_review') FOR UPDATE",item_id)
                    if not r: raise web.HTTPNotFound(text="Pending campaign not found")
                    refund=Decimal(r["gross_budget"] or r["total_budget"])
                    await c.execute("UPDATE campaigns SET status='rejected',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",item_id)
                    await add_notification(c, r["advertiser_id"], "campaign", "Campaign rejected", "Your campaign was rejected. The full reserved amount, including pending commission, was returned.", f"campaign:{item_id}:rejected")
                    if r["budget_reserved"]:
                        w=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",r["advertiser_id"])
                        if not w or w["reserved"]<refund: raise web.HTTPConflict(text="Reserved balance mismatch")
                        await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",refund,r["advertiser_id"])
                        await core.record_campaign_finance(c,item_id,r["advertiser_id"],"campaign_refund","advertiser_reserved",-refund,"rejected")
                        await core.record_campaign_finance(c,item_id,r["advertiser_id"],"campaign_refund","advertiser_available",refund,"rejected")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_campaign','campaign',$2,$3::jsonb)",request["tg_user"]["id"],str(item_id),json.dumps({"advertiser_id":int(r["advertiser_id"]),"refund_usdt":str(refund),"was_reserved":bool(r["budget_reserved"])}))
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
        async with c.transaction():
            await add_notification(c,result["user_id"],"deposit","Deposit credited",f"Your {result['amount']} USDT deposit was verified and added to your advertiser balance.",f"deposit-late:{record_id}:credited")
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'credit_late_deposit','deposit_review',$2,$3::jsonb)",request["tg_user"]["id"],str(record_id),json.dumps({"user_id":int(result["user_id"]),"amount_usdt":str(result["amount"])}))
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
                await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_advertiser_deposit','advertiser_transaction',$2,$3::jsonb)",request["tg_user"]["id"],str(tid),json.dumps({"user_id":int(current["user_id"]),"invoice_id":int(current["invoice_id"]) if current["invoice_id"] else None}))
        return json_response({"ok":True,"message":"Deposit rejected."})
    async with core.db_pool.acquire() as c:
        proof = await c.fetchrow(
            "SELECT network, reference FROM advertiser_transactions WHERE tx_id=$1 AND tx_type='deposit'",
            tid,
        )
        if proof and proof["reference"]:
            vip_reused = await c.fetchval(
                """SELECT 1 FROM vip_purchase_orders
                   WHERE network=$1 AND LOWER(txid)=$2 AND status IN ('pending','approved') LIMIT 1""",
                proof["network"], str(proof["reference"]).lower(),
            )
            if vip_reused:
                raise web.HTTPConflict(text="This transaction hash is already reserved for a VIP membership payment.")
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
        async with c.transaction():
            await add_notification(c,result["user_id"],"deposit","Deposit credited",f"Your {result['amount']} USDT deposit was verified and added to your advertiser balance.",f"deposit:{tid}:approved")
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_advertiser_deposit','advertiser_transaction',$2,$3::jsonb)",request["tg_user"]["id"],str(tid),json.dumps({"user_id":int(result["user_id"]),"amount_usdt":str(result["amount"])}))
    return json_response({"ok":True,"message":f"Verified and credited {result['amount']} USDT. {core.DEPOSIT_ATTRIBUTION_NOTE}"})


async def admin_advwithdraw_action(request):
    await require_admin(request); data=await body_json(request)
    try: wid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid ID")
    action=data.get("action")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            if action=="approve":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='approved' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid)
                if r:
                    await c.execute("UPDATE advertiser_transactions SET status='approved' WHERE note=$1 AND status='pending'",f"Withdrawal request #{wid}")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_advertiser_withdrawal','advertiser_withdrawal',$2,$3::jsonb)",request["tg_user"]["id"],str(wid),json.dumps({"user_id":int(r["user_id"]),"amount_usdt":str(r["amount"])}))
                    await add_notification(c, r["user_id"], "withdrawal", "Advertiser withdrawal approved", "Your advertiser withdrawal was approved and is awaiting payment.", f"adv-withdrawal:{wid}:approved")
            elif action=="reject":
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='rejected' WHERE withdrawal_id=$1 AND status='pending' RETURNING user_id,amount",wid)
                if r:
                    await c.execute("UPDATE advertiser_wallets SET available=available+$1,updated_at=NOW() WHERE user_id=$2",r["amount"],r["user_id"])
                    await c.execute("UPDATE advertiser_transactions SET status='rejected' WHERE note=$1",f"Withdrawal request #{wid}")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_advertiser_withdrawal','advertiser_withdrawal',$2,$3::jsonb)",request["tg_user"]["id"],str(wid),json.dumps({"user_id":int(r["user_id"]),"refund_usdt":str(r["amount"])}))
                    await add_notification(c, r["user_id"], "withdrawal", "Advertiser withdrawal rejected", f"Your {r['amount']:.2f} USDT was returned to your available balance.", f"adv-withdrawal:{wid}:rejected")
            elif action=="paid":
                txid=str(data.get("txid","")).strip()
                if not core.valid_txid(txid): raise web.HTTPBadRequest(text="Invalid 64-character TXID")
                txid=txid.lower().removeprefix("0x")
                r=await c.fetchrow("UPDATE advertiser_withdrawals SET status='paid',txid=$1 WHERE withdrawal_id=$2 AND status='approved' RETURNING user_id",txid,wid)
                if r:
                    await c.execute("UPDATE advertiser_transactions SET status='paid' WHERE note=$1",f"Withdrawal request #{wid}")
                    await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'pay_advertiser_withdrawal','advertiser_withdrawal',$2,$3::jsonb)",request["tg_user"]["id"],str(wid),json.dumps({"user_id":int(r["user_id"]),"txid":txid}))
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
    app=web.Application(middlewares=[auth_middleware], client_max_size=3*1024*1024)
    app.router.add_get("/", index)
    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    app.router.add_get("/privacy.html", privacy_page)
    app.router.add_get("/terms.html", terms_page)
    app.router.add_static("/assets/", WEB_DIR, show_index=False)
    app.router.add_get("/health", lambda r: web.Response(text="EarnWave Mini App is running"))
    app.router.add_get("/api/daily-checkin", api_daily_checkin_status)
    app.router.add_get("/api/daily-missions", api_daily_missions)
    app.router.add_post("/api/daily-missions/claim", api_daily_missions_claim)
    app.router.add_get("/api/earning-journey", api_earning_journey)
    app.router.add_post("/api/daily-goal", api_daily_goal_save)
    app.router.add_get("/api/reward-transparency", api_reward_transparency)
    app.router.add_post("/api/daily-checkin/claim", api_daily_checkin)
    public_profiles.register_routes(app, core, require_admin)
    app.router.add_get("/api/announcements", api_announcements)
    app.router.add_get("/api/support/tickets", api_support_tickets)
    app.router.add_post("/api/support/tickets", api_support_ticket_create)
    app.router.add_get("/api/referral/quality", api_referral_quality)
    app.router.add_get("/api/notifications", api_notifications)
    app.router.add_post("/api/notifications/read", api_notifications_read)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/features/status", api_feature_status)
    app.router.add_get("/api/admin/feature-locks", admin_feature_locks_get)
    app.router.add_post("/api/admin/feature-locks", admin_feature_locks_save)
    app.router.add_get("/api/membership", api_membership)
    app.router.add_get("/api/vip/visual-settings", api_vip_visual_settings_get)
    app.router.add_post("/api/vip/visual-settings", api_vip_visual_settings_save)
    app.router.add_post("/api/membership/purchase", api_membership_purchase)
    app.router.add_post("/api/vip-support", api_vip_support_create)
    app.router.add_get("/api/admin/vip-support", admin_vip_support_list)
    app.router.add_post("/api/admin/vip-support-action", admin_vip_support_action)
    app.router.add_get("/api/admin/vip-stars-orders", admin_vip_stars_orders)
    app.router.add_post("/api/admin/vip-stars-refund", admin_vip_stars_refund)
    app.router.add_get("/api/admin/vip-overview", admin_vip_overview)
    app.router.add_get("/api/admin/vip-test-access", admin_vip_test_access_get)
    app.router.add_post("/api/admin/vip-test-access", admin_vip_test_access_set)
    app.router.add_get("/api/admin/vip-plans", admin_vip_plans)
    app.router.add_post("/api/admin/vip-plans", admin_vip_plan_save)
    app.router.add_post("/api/admin/vip-membership", admin_vip_membership_action)
    community_earning.register_routes(app, core, require_admin)
    community_jobs.register_routes(app, core, require_admin)
    community_sponsor.register_routes(app, core, require_admin)
    stars_payments.register_routes(app, core, require_admin)
    campaign_discovery.register_routes(app, core, require_admin)
    official_tasks.register_routes(app, core, require_admin)
    ad_safety.register_routes(app, core, require_admin)
    giveaways.register_routes(app, core, require_admin, activate_vip_membership)
    finance_reconciliation.register_routes(app, core, require_admin)
    help_center.register_routes(app, core, require_admin)
    app.router.add_get("/api/tasks", api_tasks)
    app.router.add_get("/api/leaderboard", api_leaderboard)
    app.router.add_post("/api/tasks/submit", api_submit_task)
    app.router.add_get("/api/campaigns", api_campaigns)
    app.router.add_get("/api/campaigns/audience-insights", api_campaign_audience_insights)
    app.router.add_get("/api/campaigns/pricing", api_campaign_pricing)
    app.router.add_get("/api/my-campaigns", api_my_campaigns)
    app.router.add_post("/api/campaigns/create", api_create_campaign)
    app.router.add_post("/api/campaigns/{cid}/cancel", api_cancel_campaign)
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
    app.router.add_get("/api/admin/activity-log", admin_activity_log)
    app.router.add_get("/api/admin/support/tickets", admin_support_tickets)
    app.router.add_post("/api/admin/support/reply", admin_support_reply)
    app.router.add_post("/api/admin/announcements", admin_create_announcement)
    app.router.add_get("/api/admin/referrals/review-queue", admin_referral_review_queue)
    app.router.add_post("/api/admin/referrals/review", admin_referral_review)
    app.router.add_get("/api/admin/finance", admin_finance)
    app.router.add_get("/api/admin/campaign-settings", admin_campaign_settings)
    app.router.add_post("/api/admin/campaign-settings", admin_campaign_settings_save)
    app.router.add_get("/api/admin/ad-revenue", admin_ad_revenue_list)
    app.router.add_post("/api/admin/ad-revenue", admin_ad_revenue_save)
    app.router.add_get("/api/admin/daily-missions/funds", admin_daily_mission_funds)
    app.router.add_post("/api/admin/daily-missions/fund", admin_daily_mission_fund)
    advanced_ads.register_routes(app, core, require_admin)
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
    await community_earning.setup_database(core)
    await community_jobs.setup_database(core)
    await community_sponsor.setup_database(core)
    await stars_payments.setup_database(core)
    await campaign_discovery.setup_database(core)
    await giveaways.setup_database(core)
    await official_tasks.setup_database(core)
    await ad_safety.setup_database(core)
    await finance_reconciliation.setup_database(core)
    await help_center.setup_database(core)

    await app_database.setup_database(core)
    await public_profiles.setup_database(core)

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
    # A PostgreSQL session-level advisory lock prevents overlapping Render
    # instances from polling the same Telegram bot during deploy/restart.
    lock_key = 726593021
    core.dp.pre_checkout_query.register(vip_stars_pre_checkout)
    core.dp.message.register(vip_stars_successful_payment, F.successful_payment)

    async with core.db_pool.acquire() as lock_conn:
        while not await lock_conn.fetchval("SELECT pg_try_advisory_lock($1)", lock_key):
            print("Another EarnWave instance owns the Telegram polling lock; waiting.")
            await asyncio.sleep(5)

        try:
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

            print("Telegram polling lock acquired; starting bot polling")
            await core.dp.start_polling(
                core.bot, handle_signals=False, close_bot_session=False
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print("Telegram bot polling stopped:", repr(exc))
        finally:
            try:
                await lock_conn.fetchval("SELECT pg_advisory_unlock($1)", lock_key)
                print("Telegram polling lock released")
            except Exception as exc:
                print("Could not explicitly release Telegram polling lock:", repr(exc))


if __name__ == "__main__":
    asyncio.run(main())
