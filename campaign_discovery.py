"""Discovery Marketplace campaign extensions.

Images are uploaded to Cloudinary; only their HTTPS URL is stored in PostgreSQL.
Telegram public-channel membership is auto-verified. Other task types use proof review.
"""
import hashlib
import hmac
import os
import re
import time
from decimal import Decimal, ROUND_DOWN

import aiohttp
from aiohttp import web
import content_policy

MAX_IMAGE_BYTES = 2 * 1024 * 1024
ALLOWED_IMAGES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
CATEGORIES = {"telegram", "youtube", "facebook", "instagram", "website", "apps", "other"}
AUTO_TELEGRAM = {"telegram_channel", "telegram_group"}
TASK_TYPES = {
    "telegram_channel": "Telegram Channel Join",
    "telegram_group": "Telegram Group Join",
    "youtube_subscribe": "YouTube Subscribe",
    "facebook_follow": "Facebook Follow",
    "instagram_follow": "Instagram Follow",
    "website_visit": "Website Visit",
    "app_action": "App / Website Task",
    "custom": "Custom Task",
}


def _json(data, status=200):
    from decimal import Decimal as D
    import json
    def default(value):
        if isinstance(value, D):
            return str(value)
        if hasattr(value, "isoformat"):
            return value.isoformat()
        raise TypeError(type(value).__name__)
    return web.json_response(data, status=status, dumps=lambda obj: json.dumps(obj, default=default))


async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS discovery_campaigns(
          campaign_id BIGSERIAL PRIMARY KEY,
          advertiser_id BIGINT NOT NULL,
          title TEXT NOT NULL,
          description TEXT NOT NULL,
          platform TEXT NOT NULL,
          category TEXT NOT NULL,
          task_type TEXT NOT NULL,
          target_url TEXT NOT NULL,
          image_url TEXT NOT NULL DEFAULT '',
          target_count INTEGER NOT NULL,
          completed_count INTEGER NOT NULL DEFAULT 0,
          reward_usdt NUMERIC(20,8) NOT NULL,
          total_budget NUMERIC(20,8) NOT NULL,
          spent_usdt NUMERIC(20,8) NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'pending',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS discovery_campaigns_feed
          ON discovery_campaigns(status, created_at DESC);
        CREATE TABLE IF NOT EXISTS discovery_campaign_submissions(
          submission_id BIGSERIAL PRIMARY KEY,
          campaign_id BIGINT NOT NULL REFERENCES discovery_campaigns(campaign_id),
          user_id BIGINT NOT NULL,
          proof TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'pending',
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          reviewed_at TIMESTAMPTZ,
          UNIQUE(campaign_id,user_id)
        );
        CREATE INDEX IF NOT EXISTS discovery_submissions_review
          ON discovery_campaign_submissions(status, created_at DESC);
        ALTER TABLE discovery_campaign_submissions
          ADD COLUMN IF NOT EXISTS preexisting_member BOOLEAN NOT NULL DEFAULT FALSE;
        """)


def _cloudinary_config():
    cloud = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    key = os.getenv("CLOUDINARY_API_KEY", "").strip()
    secret = os.getenv("CLOUDINARY_API_SECRET", "").strip()
    if not (cloud and key and secret):
        raise web.HTTPServiceUnavailable(text="Campaign image storage is not configured.")
    return cloud, key, secret


async def upload_image(request):
    _uid = request["tg_user"]["id"]
    cloud, key, secret = _cloudinary_config()
    reader = await request.multipart()
    part = await reader.next()
    if part is None or part.name != "image":
        raise web.HTTPBadRequest(text="Choose an image to upload.")
    mime = (part.headers.get("Content-Type") or "").lower()
    if mime not in ALLOWED_IMAGES:
        raise web.HTTPUnsupportedMediaType(text="Only JPG, PNG and WebP images are supported.")
    data = await part.read(decode=False)
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_IMAGE_BYTES, actual_size=len(data))
    # Verify file signatures instead of trusting the browser-supplied MIME type.
    valid = (
        (mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff")) or
        (mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n")) or
        (mime == "image/webp" and len(data) > 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )
    if not valid:
        raise web.HTTPBadRequest(text="The uploaded file is not a valid image.")
    timestamp = str(int(time.time()))
    folder = "earnwave/campaigns"
    sign_text = f"folder={folder}&timestamp={timestamp}"
    signature = hashlib.sha1((sign_text + secret).encode()).hexdigest()
    form = aiohttp.FormData()
    form.add_field("file", data, filename="campaign" + ALLOWED_IMAGES[mime], content_type=mime)
    form.add_field("api_key", key)
    form.add_field("timestamp", timestamp)
    form.add_field("folder", folder)
    form.add_field("signature", signature)
    url = f"https://api.cloudinary.com/v1_1/{cloud}/image/upload"
    timeout = aiohttp.ClientTimeout(total=25)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, data=form) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    print("Cloudinary upload rejected:", response.status, payload.get("error", {}))
                    raise web.HTTPBadGateway(text="Image upload failed. Please try again.")
    except web.HTTPException:
        raise
    except Exception as exc:
        print("Cloudinary upload error:", repr(exc))
        raise web.HTTPBadGateway(text="Image storage is temporarily unavailable.")
    image_url = str(payload.get("secure_url") or "")
    if not image_url.startswith("https://res.cloudinary.com/"):
        raise web.HTTPBadGateway(text="Image storage returned an invalid URL.")
    return _json({"ok": True, "image_url": image_url})


async def create_campaign(request, core):
    uid = request["tg_user"]["id"]
    data = await request.json()
    title = " ".join(str(data.get("title", "")).split())
    description = str(data.get("description", "")).strip()
    task_type = str(data.get("task_type", "custom")).strip()
    category = str(data.get("category", "other")).strip().lower()
    platform = str(data.get("platform", "Other")).strip()[:40]
    target_url = str(data.get("target_url", "")).strip()
    image_url = str(data.get("image_url", "")).strip()
    if not title or len(title) > 120 or not description or len(description) > 2500:
        raise web.HTTPBadRequest(text="Enter a title and campaign instructions.")
    prohibited = content_policy.disallowed_reason(title,description,platform,category,task_type,target_url)
    if prohibited:
        raise web.HTTPForbidden(text="This campaign appears to involve prohibited "+prohibited+" content.")
    if task_type not in TASK_TYPES or category not in CATEGORIES:
        raise web.HTTPBadRequest(text="Choose a supported campaign category and task type.")
    if not re.match(r"^https://", target_url, re.I) or len(target_url) > 500:
        raise web.HTTPBadRequest(text="Enter a valid HTTPS destination link.")
    if task_type in AUTO_TELEGRAM:
        from urllib.parse import urlparse
        parsed_target = urlparse(target_url)
        if parsed_target.netloc.lower() not in {"t.me", "www.t.me"}:
            raise web.HTTPBadRequest(text="Telegram tasks must use a public t.me link.")
    if image_url and not image_url.startswith("https://res.cloudinary.com/"):
        raise web.HTTPBadRequest(text="Campaign image must be uploaded through EarnWave.")
    try:
        raw_target = data.get("target_count")
        target = int(raw_target)
        reward = Decimal(str(data.get("reward_usdt")))
    except Exception:
        raise web.HTTPBadRequest(text="Enter a valid target and reward.")
    if isinstance(raw_target, bool) or str(raw_target).strip() not in (str(target), f"{target}.0"):
        raise web.HTTPBadRequest(text="Target must be a whole number.")
    if target < 1 or target > 100000 or not reward.is_finite() or reward < Decimal("0.001") or reward.as_tuple().exponent < -8:
        raise web.HTTPBadRequest(text="Reward must be at least 0.001 USDT and target must be within the allowed range.")
    reward = reward.quantize(Decimal("0.00000001"))
    budget = (reward * target).quantize(Decimal("0.00000001"))
    if budget < Decimal("1") or budget > Decimal("999999999999.99999999"):
        raise web.HTTPBadRequest(text="Minimum campaign budget is 1 USDT; maximum budget exceeded.")
    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            wallet = await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE", uid)
            available = wallet["available"] if wallet else Decimal("0")
            if not wallet or available < budget:
                raise web.HTTPBadRequest(text=f"Insufficient advertiser balance. Required: {budget:.4f} USDT.")
            await c.execute("""UPDATE advertiser_wallets SET available=available-$1,
                reserved=reserved+$1,updated_at=NOW() WHERE user_id=$2""", budget, uid)
            cid = await c.fetchval("""INSERT INTO discovery_campaigns
                (advertiser_id,title,description,platform,category,task_type,target_url,image_url,
                 target_count,reward_usdt,total_budget,status)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'pending')
                RETURNING campaign_id""",
                uid,title,description,platform,category,task_type,target_url,image_url,target,reward,budget)
    for admin_id in core.ADMIN_IDS:
        try:
            await core.bot.send_message(admin_id,
                f"New Discovery Campaign #{cid}\n{title}\nAdvertiser: {uid}\n{platform} · {task_type}\nBudget: {budget} USDT")
        except Exception:
            pass
    return _json({"ok":True,"id":cid,"budget":str(budget),"message":"Campaign submitted for review. Budget reserved."})


async def list_campaigns(request, core):
    uid = request["tg_user"]["id"]
    category = str(request.query.get("category", "")).strip().lower()
    search = str(request.query.get("q", "")).strip()[:80]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""SELECT d.campaign_id,d.title,d.description,d.platform,d.category,
            d.task_type,d.target_url,d.image_url,d.target_count,d.completed_count,d.reward_usdt,
            s.status AS my_status,d.created_at
            FROM discovery_campaigns d
            LEFT JOIN discovery_campaign_submissions s
              ON s.campaign_id=d.campaign_id AND s.user_id=$1
            WHERE d.status='active' AND d.completed_count<d.target_count
              AND d.advertiser_id<>$1
              AND NOT EXISTS (SELECT 1 FROM users u WHERE u.user_id=$1 AND u.referred_by=d.advertiser_id)
              AND ($2='' OR d.category=$2)
              AND ($3='' OR d.title ILIKE '%'||$3||'%' OR d.description ILIKE '%'||$3||'%')
            ORDER BY d.created_at DESC LIMIT 50""",uid,category,search)
    items=[]
    for r in rows:
        items.append({"id":r["campaign_id"],"title":r["title"],"description":r["description"],
            "platform":r["platform"],"category":r["category"],"task_type":r["task_type"],
            "task_label":TASK_TYPES.get(r["task_type"],"Campaign Task"),"url":r["target_url"],
            "image_url":r["image_url"],"target":r["target_count"],"completed":r["completed_count"],
            "reward_points":int((r["reward_usdt"]*core.POINTS_PER_USDT).to_integral_value(rounding=ROUND_DOWN)),
            "reward_usdt":str(r["reward_usdt"]),"status":r["my_status"] or "",
            "created_at":r["created_at"].isoformat()})
    return _json({"campaigns":items})


async def start_campaign(request, core):
    uid=request["tg_user"]["id"]
    try: cid=int(request.match_info["cid"])
    except Exception: raise web.HTTPBadRequest(text="Invalid campaign.")
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active'",cid)
        user=await c.fetchrow("SELECT referred_by,is_banned FROM users WHERE user_id=$1",uid)
    if not camp: raise web.HTTPNotFound(text="Campaign not found.")
    if camp["advertiser_id"]==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
        raise web.HTTPForbidden(text="The advertiser and their referrals cannot earn from this campaign.")
    if user["is_banned"]: raise web.HTTPForbidden(text="This account cannot submit campaign tasks.")
    if camp["task_type"] not in AUTO_TELEGRAM:
        raise web.HTTPBadRequest(text="This campaign does not use Telegram membership verification.")
    if camp["completed_count"]>=camp["target_count"]:
        raise web.HTTPConflict(text="Campaign is complete.")
    try:
        from urllib.parse import urlparse
        parsed=urlparse(camp["target_url"])
        username=parsed.path.strip("/").split("/")[0]
        if not username or not re.fullmatch(r"[A-Za-z0-9_]{5,}",username):
            raise ValueError("Invalid public Telegram destination")
        chat=await core.bot.get_chat("@"+username)
        if camp["task_type"]=="telegram_channel" and chat.type!="channel":
            raise ValueError("Destination is not a Telegram channel")
        if camp["task_type"]=="telegram_group" and chat.type not in ("group","supergroup"):
            raise ValueError("Destination is not a Telegram group")
        member=await core.bot.get_chat_member(chat.id,uid)
        already_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
    except Exception as exc:
        raise web.HTTPBadGateway(text="Telegram could not verify previous membership. Try again later.")
    if already_member:
        raise web.HTTPForbidden(text="You were already a member before starting this campaign, so this task is not eligible.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            locked=await c.fetchrow("SELECT status,completed_count,target_count FROM discovery_campaigns WHERE campaign_id=$1 FOR UPDATE",cid)
            if not locked or locked["status"]!="active" or locked["completed_count"]>=locked["target_count"]:
                raise web.HTTPConflict(text="Campaign is no longer available.")
            existing=await c.fetchrow(
                "SELECT submission_id,status,preexisting_member FROM discovery_campaign_submissions WHERE campaign_id=$1 AND user_id=$2 FOR UPDATE",
                cid,uid
            )
            if existing:
                if existing["status"]=="started" and not existing["preexisting_member"]:
                    return _json({"ok":True,"status":"started","url":camp["target_url"],"message":"Task already started. Join the destination, then verify."})
                if existing["status"]=="approved":
                    raise web.HTTPConflict(text="You have already completed this campaign.")
                raise web.HTTPConflict(text="You have already submitted this campaign.")
            await c.execute(
                """INSERT INTO discovery_campaign_submissions(campaign_id,user_id,proof,status,preexisting_member)
                   VALUES($1,$2,'telegram_membership_started','started',FALSE)""",cid,uid
            )
    return _json({"ok":True,"status":"started","url":camp["target_url"],"message":"Task started. Join the destination, return here and verify membership."})


async def submit_campaign(request, core):
    uid=request["tg_user"]["id"]
    try: cid=int(request.match_info["cid"])
    except Exception: raise web.HTTPBadRequest(text="Invalid campaign.")
    data=await request.json()
    proof=str(data.get("proof","")).strip()[:2000]
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active'",cid)
        user=await c.fetchrow("SELECT referred_by,is_banned FROM users WHERE user_id=$1",uid)
    if not camp: raise web.HTTPNotFound(text="Campaign not found.")
    if camp["advertiser_id"]==uid or int(user["referred_by"] or 0)==int(camp["advertiser_id"]):
        raise web.HTTPForbidden(text="The advertiser and their referrals cannot earn from this campaign.")
    if user["is_banned"]: raise web.HTTPForbidden(text="This account cannot submit campaign tasks.")
    if camp["completed_count"]>=camp["target_count"]: raise web.HTTPConflict(text="Campaign is complete.")
    task_type=camp["task_type"]
    if task_type in AUTO_TELEGRAM:
        async with core.db_pool.acquire() as c:
            started=await c.fetchrow(
                "SELECT submission_id,status,preexisting_member FROM discovery_campaign_submissions WHERE campaign_id=$1 AND user_id=$2",
                cid,uid
            )
        if not started or started["status"]!="started" or started["preexisting_member"]:
            raise web.HTTPForbidden(text="Tap Start & open link before joining, then verify membership.")
        try:
            from urllib.parse import urlparse
            parsed=urlparse(camp["target_url"])
            username=parsed.path.strip("/").split("/")[0]
            if not username or not re.fullmatch(r"[A-Za-z0-9_]{5,}",username):
                raise ValueError("Invalid public Telegram destination")
            chat=await core.bot.get_chat("@"+username)
            if task_type=="telegram_channel" and chat.type!="channel":
                raise ValueError("Destination is not a Telegram channel")
            if task_type=="telegram_group" and chat.type not in ("group","supergroup"):
                raise ValueError("Destination is not a Telegram group")
            member=await core.bot.get_chat_member(chat.id,uid)
            is_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
        except Exception:
            raise web.HTTPBadGateway(text="Telegram could not verify membership. Try again later.")
        if not is_member: raise web.HTTPForbidden(text="Join the Telegram destination first, then try again.")
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                locked=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active' FOR UPDATE",cid)
                sub=await c.fetchrow(
                    "SELECT * FROM discovery_campaign_submissions WHERE campaign_id=$1 AND user_id=$2 FOR UPDATE",
                    cid,uid
                )
                current_user=await c.fetchrow("SELECT referred_by,is_banned FROM users WHERE user_id=$1 FOR UPDATE",uid)
                if not locked or locked["completed_count"]>=locked["target_count"]:
                    raise web.HTTPConflict(text="Campaign is no longer available.")
                if not sub or sub["status"]!="started" or sub["preexisting_member"]:
                    raise web.HTTPConflict(text="Campaign start record is missing or no longer eligible.")
                if locked["advertiser_id"]==uid or int(current_user["referred_by"] or 0)==int(locked["advertiser_id"]) or current_user["is_banned"]:
                    raise web.HTTPForbidden(text="This account is not eligible for this campaign reward.")
                await _approve_locked(c,core,locked,sub["submission_id"],uid)
        points=int((camp["reward_usdt"]*core.POINTS_PER_USDT).to_integral_value(rounding=ROUND_DOWN))
        return _json({"ok":True,"status":"approved","points_awarded":points,"message":f"Verified! +{points:,} points."})
    if not proof:
        raise web.HTTPBadRequest(text="Submit a short proof or completion link.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            locked=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active' FOR UPDATE",cid)
            current_user=await c.fetchrow("SELECT referred_by,is_banned FROM users WHERE user_id=$1 FOR UPDATE",uid)
            if not locked or locked["completed_count"]>=locked["target_count"]:
                raise web.HTTPConflict(text="Campaign is no longer available.")
            if locked["advertiser_id"]==uid or int(current_user["referred_by"] or 0)==int(locked["advertiser_id"]) or current_user["is_banned"]:
                raise web.HTTPForbidden(text="This account is not eligible for this campaign reward.")
            sid=await c.fetchval("""INSERT INTO discovery_campaign_submissions
                (campaign_id,user_id,proof,status) VALUES($1,$2,$3,'pending')
                ON CONFLICT(campaign_id,user_id) DO NOTHING RETURNING submission_id""",
                cid,uid,proof)
            if not sid: raise web.HTTPConflict(text="You have already submitted this campaign.")
    return _json({"ok":True,"status":"pending","message":"Proof submitted. Reward will be added after review."})


async def cancel_campaign(request, core):
    uid=request["tg_user"]["id"]
    try: cid=int(request.match_info["cid"])
    except Exception: raise web.HTTPBadRequest(text="Invalid campaign.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            campaign=await c.fetchrow(
                """SELECT campaign_id,title,advertiser_id,total_budget,spent_usdt,status
                   FROM discovery_campaigns WHERE campaign_id=$1 AND advertiser_id=$2 FOR UPDATE""",
                cid,uid
            )
            if not campaign: raise web.HTTPNotFound(text="Campaign not found.")
            if campaign["status"] not in ("pending","active"):
                raise web.HTTPConflict(text="Only pending or active campaigns can be cancelled.")
            remaining=max(Decimal("0"),campaign["total_budget"]-campaign["spent_usdt"])
            if remaining>0:
                wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
                if not wallet or wallet["reserved"]<remaining:
                    raise web.HTTPConflict(text="Reserved campaign balance does not cover the unused budget.")
                await c.execute(
                    """UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,
                       updated_at=NOW() WHERE user_id=$2""",remaining,uid
                )
            await c.execute(
                """UPDATE discovery_campaigns SET status='cancelled',updated_at=NOW()
                   WHERE campaign_id=$1""",cid
            )
            await c.execute(
                """UPDATE discovery_campaign_submissions SET status='rejected',reviewed_at=NOW()
                   WHERE campaign_id=$1 AND status IN ('pending','started')""",cid
            )
            await c.execute(
                """INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
                   VALUES($1,'campaign','Campaign cancelled',$2,$3)
                   ON CONFLICT(dedupe_key) DO NOTHING""",
                uid,
                f"Campaign #{cid} was cancelled. {remaining:.8f} USDT of unused budget was returned. Rewards already earned by users were not changed.",
                f"discovery-campaign:{cid}:cancelled"
            )
    return _json({"ok":True,"message":f"Campaign cancelled. {remaining:.3f} USDT unused budget returned; user rewards already earned are unchanged."})




async def _approve_locked(c,core,campaign,submission_id,user_id):
    reward=campaign["reward_usdt"]
    wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
    if not wallet or wallet["reserved"]<reward:
        raise web.HTTPConflict(text="Campaign budget accounting needs admin review.")
    points=int((reward*core.POINTS_PER_USDT).to_integral_value(rounding=ROUND_DOWN))
    if points<1: raise web.HTTPConflict(text="Reward is below one point.")
    await c.execute("UPDATE discovery_campaign_submissions SET status='approved',reviewed_at=NOW() WHERE submission_id=$1",submission_id)
    await c.execute("""UPDATE discovery_campaigns SET completed_count=completed_count+1,
        spent_usdt=spent_usdt+$1,updated_at=NOW() WHERE campaign_id=$2""",reward,campaign["campaign_id"])
    await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward,campaign["advertiser_id"])
    await core.apply_points(c,user_id,points,"campaign","discovery_campaign",str(submission_id),f"discovery_campaign:{submission_id}")
    if campaign["completed_count"]+1>=campaign["target_count"]:
        remaining=campaign["total_budget"]-(campaign["spent_usdt"]+reward)
        await c.execute("UPDATE discovery_campaigns SET status='completed' WHERE campaign_id=$1",campaign["campaign_id"])
        if remaining>0:
            await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",remaining,campaign["advertiser_id"])


async def admin_queue(request, core, require_admin):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT s.submission_id,s.campaign_id,s.user_id,s.proof,s.created_at,
            d.title,d.reward_usdt,d.advertiser_id
            FROM discovery_campaign_submissions s JOIN discovery_campaigns d USING(campaign_id)
            WHERE s.status='pending' ORDER BY s.created_at ASC LIMIT 100""")
    return _json({"items":[{"id":r["submission_id"],"campaign_id":r["campaign_id"],"user_id":r["user_id"],
        "proof":r["proof"],"title":r["title"],"reward_usdt":str(r["reward_usdt"]),
        "reward_points":int((r["reward_usdt"]*core.POINTS_PER_USDT).to_integral_value(rounding=ROUND_DOWN)),
        "advertiser_id":r["advertiser_id"]} for r in rows]})


async def admin_review(request, core, require_admin):
    await require_admin(request)
    data=await request.json()
    try: sid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid submission.")
    action=str(data.get("action",""))
    if action not in {"approve","reject"}: raise web.HTTPBadRequest(text="Choose approve or reject.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("""SELECT s.*,d.*,u.referred_by,u.is_banned FROM discovery_campaign_submissions s
                JOIN discovery_campaigns d USING(campaign_id)
                JOIN users u ON u.user_id=s.user_id
                WHERE s.submission_id=$1 FOR UPDATE OF s,d,u""",sid)
            if not row or row["status"]!="pending": raise web.HTTPConflict(text="Submission already reviewed.")
            if action=="approve":
                if row["completed_count"]>=row["target_count"]: raise web.HTTPConflict(text="Campaign target already reached.")
                if row["is_banned"] or row["advertiser_id"]==row["user_id"] or int(row["referred_by"] or 0)==int(row["advertiser_id"]):
                    raise web.HTTPForbidden(text="This account is not eligible for this campaign reward.")
                await _approve_locked(c,core,row,sid,row["user_id"])
            else:
                await c.execute("UPDATE discovery_campaign_submissions SET status='rejected',reviewed_at=NOW() WHERE submission_id=$1",sid)
    return _json({"ok":True,"message":"Submission approved and points credited." if action=="approve" else "Submission rejected."})



async def my_campaigns(request, core):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT campaign_id,title,platform,task_type,target_count,completed_count,
            reward_usdt,total_budget,spent_usdt,status,created_at
            FROM discovery_campaigns WHERE advertiser_id=$1 ORDER BY campaign_id DESC LIMIT 100""",uid)
    return _json({"campaigns":[{"id":r["campaign_id"],"title":r["title"],"platform":r["platform"],
        "task_type":r["task_type"],"target":r["target_count"],"completed":r["completed_count"],
        "reward_usdt":str(r["reward_usdt"]),"budget":str(r["total_budget"]),
        "spent":str(r["spent_usdt"]),"remaining":str(max(Decimal("0"),r["total_budget"]-r["spent_usdt"])),
        "status":r["status"],"created_at":r["created_at"].isoformat()} for r in rows]})


async def admin_campaign_queue(request, core, require_admin):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT campaign_id,advertiser_id,title,description,platform,category,
            task_type,target_url,image_url,target_count,reward_usdt,total_budget,created_at
            FROM discovery_campaigns WHERE status='pending' ORDER BY created_at ASC LIMIT 100""")
    return _json({"items":[{"id":r["campaign_id"],"advertiser_id":r["advertiser_id"],
        "title":r["title"],"description":r["description"],"platform":r["platform"],
        "category":r["category"],"task_type":r["task_type"],"target_url":r["target_url"],
        "image_url":r["image_url"],"target":r["target_count"],"reward_usdt":str(r["reward_usdt"]),
        "budget":str(r["total_budget"])} for r in rows]})


async def admin_campaign_review(request, core, require_admin):
    await require_admin(request)
    data=await request.json()
    try: cid=int(data.get("id"))
    except Exception: raise web.HTTPBadRequest(text="Invalid campaign.")
    action=str(data.get("action",""))
    if action not in {"approve","reject"}: raise web.HTTPBadRequest(text="Choose approve or reject.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 FOR UPDATE",cid)
            if not row or row["status"]!="pending": raise web.HTTPConflict(text="Campaign already reviewed.")
            if action=="approve":
                await c.execute("UPDATE discovery_campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1",cid)
            else:
                await c.execute("UPDATE discovery_campaigns SET status='rejected',updated_at=NOW() WHERE campaign_id=$1",cid)
                remaining=row["total_budget"]-row["spent_usdt"]
                if remaining>0:
                    changed=await c.execute("""UPDATE advertiser_wallets SET available=available+$1,
                        reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2 AND reserved >= $1""",
                        remaining,row["advertiser_id"])
                    if changed!="UPDATE 1":
                        raise web.HTTPConflict(text="Reserved budget mismatch; campaign rejection was not applied.")
    return _json({"ok":True,"message":"Campaign published." if action=="approve" else "Campaign rejected and reserved budget released."})


def register_routes(app,core,require_admin):
    app.router.add_post("/api/discovery/image",upload_image)
    app.router.add_post("/api/discovery/campaigns",lambda r:create_campaign(r,core))
    app.router.add_get("/api/discovery/campaigns",lambda r:list_campaigns(r,core))
    app.router.add_get("/api/discovery/my-campaigns",lambda r:my_campaigns(r,core))
    app.router.add_post("/api/discovery/campaigns/{cid}/start",lambda r:start_campaign(r,core))
    app.router.add_post("/api/discovery/campaigns/{cid}/submit",lambda r:submit_campaign(r,core))
    app.router.add_post("/api/discovery/campaigns/{cid}/cancel",lambda r:cancel_campaign(r,core))
    app.router.add_get("/api/admin/discovery/campaigns",lambda r:admin_campaign_queue(r,core,require_admin))
    app.router.add_post("/api/admin/discovery/campaign-review",lambda r:admin_campaign_review(r,core,require_admin))
    app.router.add_get("/api/admin/discovery/queue",lambda r:admin_queue(r,core,require_admin))
    app.router.add_post("/api/admin/discovery/review",lambda r:admin_review(r,core,require_admin))
