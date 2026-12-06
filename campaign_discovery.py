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
        ALTER TABLE discovery_campaigns ADD COLUMN IF NOT EXISTS gross_budget NUMERIC(20,8) NOT NULL DEFAULT 0;
        ALTER TABLE discovery_campaigns ADD COLUMN IF NOT EXISTS commission_amount NUMERIC(20,8) NOT NULL DEFAULT 0;
        ALTER TABLE discovery_campaigns ADD COLUMN IF NOT EXISTS commission_rate NUMERIC(9,6) NOT NULL DEFAULT 0;
        ALTER TABLE discovery_campaigns ADD COLUMN IF NOT EXISTS budget_reserved BOOLEAN NOT NULL DEFAULT TRUE;
        UPDATE discovery_campaigns SET gross_budget=total_budget
          WHERE gross_budget=0 AND total_budget>0;
        UPDATE discovery_campaigns SET budget_reserved=FALSE WHERE status IN ('completed','rejected');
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
    if target < 1 or target > 100000 or not reward.is_finite() or reward < Decimal("0.01") or reward.as_tuple().exponent < -8:
        raise web.HTTPBadRequest(text="Reward must be at least 0.01 USDT (10 points) and target must be within the allowed range.")
    reward = reward.quantize(Decimal("0.00000001"))
    try:
        core.usdt_to_points_exact(reward)
    except ValueError:
        raise web.HTTPBadRequest(text="Reward must use 0.001 USDT increments so the points amount is exact.")
    commission_rate = Decimal(str(await core.get_setting("campaign_commission_percent", "20")))
    gross_budget, reward_pool, commission = core.campaign_budget_breakdown(reward, target, commission_rate)
    if gross_budget < Decimal("1") or gross_budget > Decimal("999999999999.99999999"):
        raise web.HTTPBadRequest(text="Minimum total campaign budget is 1 USDT; maximum budget exceeded.")
    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            wallet = await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE", uid)
            available = wallet["available"] if wallet else Decimal("0")
            if not wallet or available < gross_budget:
                raise web.HTTPBadRequest(text=f"Insufficient advertiser balance. Required: {gross_budget:.8f} USDT.")
            await c.execute("""UPDATE advertiser_wallets SET available=available-$1,
                reserved=reserved+$1,updated_at=NOW() WHERE user_id=$2""", gross_budget, uid)
            cid = await c.fetchval("""INSERT INTO discovery_campaigns
                (advertiser_id,title,description,platform,category,task_type,target_url,image_url,
                 target_count,reward_usdt,total_budget,gross_budget,commission_amount,commission_rate,status,budget_reserved)
                VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,'pending',TRUE)
                RETURNING campaign_id""",
                uid,title,description,platform,category,task_type,target_url,image_url,target,reward,reward_pool,gross_budget,commission,commission_rate)
            await core.record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_available",-gross_budget,"created",campaign_type="discovery")
            await core.record_campaign_finance(c,cid,uid,"campaign_fund","advertiser_reserved",gross_budget,"created",campaign_type="discovery")
    for admin_id in core.ADMIN_IDS:
        try:
            await core.bot.send_message(admin_id,
                f"New Discovery Campaign #{cid}\n{title}\nAdvertiser: {uid}\n{platform} · {task_type}\nTotal: {gross_budget} USDT · Commission: {commission} · Reward pool: {reward_pool}")
        except Exception:
            pass
    return _json({"ok":True,"id":cid,"budget":str(reward_pool),"gross_budget":str(gross_budget),
                   "commission":str(commission),"commission_percent":str(commission_rate),
                   "reward_pool":str(reward_pool),
                   "message":f"Campaign submitted. Total {gross_budget:.8f} USDT (commission {commission_rate}%: {commission:.8f}; user reward pool {reward_pool:.8f}) reserved for review."})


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
              AND ($2='' OR d.category=$2)
              AND ($3='' OR d.title ILIKE '%'||$3||'%' OR d.description ILIKE '%'||$3||'%')
            ORDER BY d.created_at DESC LIMIT 50""",uid,category,search)
    items=[]
    for r in rows:
        items.append({"id":r["campaign_id"],"title":r["title"],"description":r["description"],
            "platform":r["platform"],"category":r["category"],"task_type":r["task_type"],
            "task_label":TASK_TYPES.get(r["task_type"],"Campaign Task"),"url":r["target_url"],
            "image_url":r["image_url"],"target":r["target_count"],"completed":r["completed_count"],
            "reward_points":_reward_points_or_none(core,r["reward_usdt"]),
            "reward_points_exact":_reward_points_or_none(core,r["reward_usdt"]) is not None,
            "reward_usdt":str(r["reward_usdt"]),"status":r["my_status"] or "",
            "created_at":r["created_at"].isoformat()})
    return _json({"campaigns":items})


def _reward_points_or_none(core, amount):
    try:
        return core.usdt_to_points_exact(amount)
    except ValueError:
        return None


async def submit_campaign(request, core):
    uid=request["tg_user"]["id"]
    try: cid=int(request.match_info["cid"])
    except Exception: raise web.HTTPBadRequest(text="Invalid campaign.")
    data=await request.json()
    proof=str(data.get("proof","")).strip()[:2000]
    async with core.db_pool.acquire() as c:
        camp=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active'",cid)
        if not camp: raise web.HTTPNotFound(text="Campaign not found.")
        if camp["advertiser_id"]==uid: raise web.HTTPForbidden(text="Advertisers cannot earn from their own campaigns.")
        if await c.fetchval("SELECT is_banned FROM users WHERE user_id=$1",uid):
            raise web.HTTPForbidden(text="This account cannot submit campaign tasks.")
        if camp["completed_count"]>=camp["target_count"]: raise web.HTTPConflict(text="Campaign is complete.")
        task_type=camp["task_type"]
        if task_type in AUTO_TELEGRAM:
            try:
                from urllib.parse import urlparse
                parsed=urlparse(camp["target_url"])
                username=parsed.path.strip("/").split("/")[0]
                if not username or not re.fullmatch(r"[A-Za-z0-9_]{5,}", username):
                    raise ValueError("Invalid public Telegram channel URL")
                chat=await core.bot.get_chat("@" + username)
                if task_type=="telegram_channel" and chat.type!="channel":
                    raise ValueError("This link is not a Telegram channel.")
                if task_type=="telegram_group" and chat.type not in ("group","supergroup"):
                    raise ValueError("This link is not a Telegram group.")
                member=await core.bot.get_chat_member(chat.id,uid)
                is_member=member.status in ("member","administrator","creator") or (member.status=="restricted" and getattr(member,"is_member",False))
            except Exception:
                raise web.HTTPBadGateway(text="Telegram could not verify membership. Try again later.")
            if not is_member:
                raise web.HTTPForbidden(text="Join the Telegram channel first, then try again.")
            proof_value="telegram_membership_verified"
            initial_status="approved"
        else:
            if not proof:
                raise web.HTTPBadRequest(text="Submit a short proof or completion link.")
            proof_value=proof
            initial_status="pending"
        async with c.transaction():
            locked=await c.fetchrow("SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND status='active' FOR UPDATE",cid)
            if not locked or locked["completed_count"]>=locked["target_count"]:
                raise web.HTTPConflict(text="Campaign is no longer available.")
            sid=await c.fetchval("""INSERT INTO discovery_campaign_submissions
                (campaign_id,user_id,proof,status) VALUES($1,$2,$3,$4)
                ON CONFLICT(campaign_id,user_id) DO NOTHING RETURNING submission_id""",
                cid,uid,proof_value,initial_status)
            if not sid:
                raise web.HTTPConflict(text="You have already submitted this campaign.")
            if initial_status=="approved":
                await _approve_locked(c,core,locked,sid,uid)
    if initial_status=="approved":
        points=core.usdt_to_points_exact(camp["reward_usdt"])
        reward_usdt=Decimal(camp["reward_usdt"])
        return _json({"ok":True,"status":"approved","points_awarded":points,"reward_usdt":str(reward_usdt),
                      "message":f"Verified! +{points:,} points (" + "$" + f"{reward_usdt:.2f} USDT)."})
    return _json({"ok":True,"status":"pending","message":"Proof submitted. Reward will be added after review."})


async def _approve_locked(c,core,campaign,submission_id,user_id):
    reward=campaign["reward_usdt"]
    wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",campaign["advertiser_id"])
    if not wallet or wallet["reserved"]<reward:
        raise web.HTTPConflict(text="Campaign budget accounting needs admin review.")
    try:
        points=core.usdt_to_points_exact(reward)
    except ValueError:
        raise web.HTTPConflict(text="Campaign reward precision needs admin review; no points were credited.")
    if points<1: raise web.HTTPConflict(text="Reward is below one point.")
    await c.execute("UPDATE discovery_campaign_submissions SET status='approved',reviewed_at=NOW() WHERE submission_id=$1",submission_id)
    await c.execute("""UPDATE discovery_campaigns SET completed_count=completed_count+1,
        spent_usdt=spent_usdt+$1,updated_at=NOW() WHERE campaign_id=$2""",reward,campaign["campaign_id"])
    await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward,campaign["advertiser_id"])
    await core.record_campaign_finance(c,campaign["campaign_id"],campaign["advertiser_id"],"reward_paid","advertiser_reserved",-reward,str(submission_id),user_id,campaign_type="discovery")
    await core.record_campaign_finance(c,campaign["campaign_id"],campaign["advertiser_id"],"reward_paid","user_reward_liability",reward,str(submission_id),user_id,campaign_type="discovery")
    await core.apply_points(c,user_id,points,"campaign","discovery_campaign",str(submission_id),f"discovery_campaign:{submission_id}")
    if campaign["completed_count"]+1>=campaign["target_count"]:
        remaining=campaign["total_budget"]-(campaign["spent_usdt"]+reward)
        await c.execute("UPDATE discovery_campaigns SET status='completed',budget_reserved=FALSE WHERE campaign_id=$1",campaign["campaign_id"])
        if remaining>0:
            await c.execute("UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",remaining,campaign["advertiser_id"])
            await core.record_campaign_finance(c,campaign["campaign_id"],campaign["advertiser_id"],"campaign_refund","advertiser_reserved",-remaining,"completed",campaign_type="discovery")
            await core.record_campaign_finance(c,campaign["campaign_id"],campaign["advertiser_id"],"campaign_refund","advertiser_available",remaining,"completed",campaign_type="discovery")


async def admin_queue(request, core, require_admin):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT s.submission_id,s.campaign_id,s.user_id,s.proof,s.created_at,
            d.title,d.reward_usdt,d.advertiser_id
            FROM discovery_campaign_submissions s JOIN discovery_campaigns d USING(campaign_id)
            WHERE s.status='pending' ORDER BY s.created_at ASC LIMIT 100""")
    return _json({"items":[{"id":r["submission_id"],"campaign_id":r["campaign_id"],"user_id":r["user_id"],
        "proof":r["proof"],"title":r["title"],"reward_usdt":str(r["reward_usdt"]),
        "reward_points":_reward_points_or_none(core,r["reward_usdt"]),
        "reward_points_exact":_reward_points_or_none(core,r["reward_usdt"]) is not None,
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
            row=await c.fetchrow("""SELECT s.*,d.* FROM discovery_campaign_submissions s
                JOIN discovery_campaigns d USING(campaign_id)
                WHERE s.submission_id=$1 FOR UPDATE OF s,d""",sid)
            if not row or row["status"]!="pending": raise web.HTTPConflict(text="Submission already reviewed.")
            if action=="approve":
                if row["completed_count"]>=row["target_count"]: raise web.HTTPConflict(text="Campaign target already reached.")
                await _approve_locked(c,core,row,sid,row["user_id"])
            else:
                await c.execute("UPDATE discovery_campaign_submissions SET status='rejected',reviewed_at=NOW() WHERE submission_id=$1",sid)
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'discovery_submission',$3,$4::jsonb)",request["tg_user"]["id"],"discovery_submission_"+action,str(sid),json.dumps({"user_id":int(row["user_id"]),"campaign_id":int(row["campaign_id"])}))
    return _json({"ok":True,"message":"Submission approved and points credited." if action=="approve" else "Submission rejected."})



async def my_campaigns(request, core):
    uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT campaign_id,title,platform,task_type,target_count,completed_count,
            reward_usdt,total_budget,gross_budget,commission_amount,commission_rate,spent_usdt,status,created_at
            FROM discovery_campaigns WHERE advertiser_id=$1 ORDER BY campaign_id DESC LIMIT 100""",uid)
    return _json({"campaigns":[{"id":r["campaign_id"],"title":r["title"],"platform":r["platform"],
        "task_type":r["task_type"],"target":r["target_count"],"completed":r["completed_count"],
        "reward_usdt":str(r["reward_usdt"]),"budget":str(r["total_budget"]),
        "gross_budget":str(r["gross_budget"] or r["total_budget"]),"commission":str(r["commission_amount"] or 0),
        "commission_percent":str(r["commission_rate"] or 0),
        "spent":str(r["spent_usdt"]),"remaining":str(max(Decimal("0"),r["total_budget"]-r["spent_usdt"])),
        "status":r["status"],"created_at":r["created_at"].isoformat()} for r in rows]})


async def cancel_campaign(request, core):
    uid=request["tg_user"]["id"]
    try:
        cid=int(request.match_info["cid"])
    except Exception:
        raise web.HTTPBadRequest(text="Invalid campaign.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            campaign=await c.fetchrow(
                "SELECT * FROM discovery_campaigns WHERE campaign_id=$1 AND advertiser_id=$2 FOR UPDATE",
                cid,uid,
            )
            if not campaign:
                raise web.HTTPNotFound(text="Campaign not found.")
            if campaign["status"] not in ("pending","active"):
                raise web.HTTPConflict(text="Only pending or active campaigns can be cancelled.")
            refund=Decimal("0")
            if campaign["budget_reserved"]:
                if campaign["status"]=="pending":
                    refund=Decimal(campaign["gross_budget"] or campaign["total_budget"])
                else:
                    refund=max(Decimal("0"),campaign["total_budget"]-campaign["spent_usdt"])
                if refund>0:
                    wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
                    if not wallet or wallet["reserved"]<refund:
                        raise web.HTTPConflict(text="Reserved campaign balance mismatch; cancellation was not applied.")
                    await c.execute(
                        "UPDATE advertiser_wallets SET available=available+$1,reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",
                        refund,uid,
                    )
                    await core.record_campaign_finance(c,cid,uid,"campaign_refund","advertiser_reserved",-refund,"cancelled",campaign_type="discovery")
                    await core.record_campaign_finance(c,cid,uid,"campaign_refund","advertiser_available",refund,"cancelled",campaign_type="discovery")
            await c.execute(
                "UPDATE discovery_campaigns SET status='cancelled',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",
                cid,
            )
    return _json({"ok":True,"refunded_usdt":str(refund),
                  "message":f"Campaign cancelled. {refund:.8f} USDT unused budget returned. Earned user rewards and approved commission remain unchanged."})


async def admin_campaign_queue(request, core, require_admin):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT campaign_id,advertiser_id,title,description,platform,category,
            task_type,target_url,image_url,target_count,reward_usdt,total_budget,gross_budget,commission_amount,commission_rate,created_at
            FROM discovery_campaigns WHERE status='pending' ORDER BY created_at ASC LIMIT 100""")
    return _json({"items":[{"id":r["campaign_id"],"advertiser_id":r["advertiser_id"],
        "title":r["title"],"description":r["description"],"platform":r["platform"],
        "category":r["category"],"task_type":r["task_type"],"target_url":r["target_url"],
        "image_url":r["image_url"],"target":r["target_count"],"reward_usdt":str(r["reward_usdt"]),
        "budget":str(r["total_budget"]),"gross_budget":str(r["gross_budget"] or r["total_budget"]),
        "commission":str(r["commission_amount"] or 0),"commission_percent":str(r["commission_rate"] or 0)} for r in rows]})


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
                fee=Decimal(row["commission_amount"] or 0)
                if row["budget_reserved"] and fee>0:
                    wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",row["advertiser_id"])
                    if not wallet or wallet["reserved"] < row["total_budget"] + fee:
                        raise web.HTTPConflict(text="Reserved balance does not cover campaign commission and reward pool.")
                    await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",fee,row["advertiser_id"])
                    await core.record_campaign_finance(c,cid,row["advertiser_id"],"commission_recognized","advertiser_reserved",-fee,"approved",campaign_type="discovery")
                    await core.record_campaign_finance(c,cid,row["advertiser_id"],"commission_recognized","platform_commission_revenue",fee,"approved",campaign_type="discovery")
                await c.execute("UPDATE discovery_campaigns SET status='active',updated_at=NOW() WHERE campaign_id=$1",cid)
            else:
                refund=Decimal(row["gross_budget"] or row["total_budget"])
                await c.execute("UPDATE discovery_campaigns SET status='rejected',budget_reserved=FALSE,updated_at=NOW() WHERE campaign_id=$1",cid)
                if row["budget_reserved"] and refund>0:
                    changed=await c.execute("""UPDATE advertiser_wallets SET available=available+$1,
                        reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2 AND reserved >= $1""",
                        refund,row["advertiser_id"])
                    if changed!="UPDATE 1":
                        raise web.HTTPConflict(text="Reserved budget mismatch; campaign rejection was not applied.")
                    await core.record_campaign_finance(c,cid,row["advertiser_id"],"campaign_refund","advertiser_reserved",-refund,"rejected",campaign_type="discovery")
                    await core.record_campaign_finance(c,cid,row["advertiser_id"],"campaign_refund","advertiser_available",refund,"rejected",campaign_type="discovery")
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'discovery_campaign',$3,$4::jsonb)",request["tg_user"]["id"],"discovery_campaign_"+action,str(cid),json.dumps({"advertiser_id":int(row["advertiser_id"]),"gross_budget":str(row["gross_budget"] or row["total_budget"]),"reserved":bool(row["budget_reserved"])}))
    return _json({"ok":True,"message":"Campaign published." if action=="approve" else "Campaign rejected and reserved budget released."})


def register_routes(app,core,require_admin):
    app.router.add_post("/api/discovery/image",upload_image)
    app.router.add_post("/api/discovery/campaigns",lambda r:create_campaign(r,core))
    app.router.add_get("/api/discovery/campaigns",lambda r:list_campaigns(r,core))
    app.router.add_get("/api/discovery/my-campaigns",lambda r:my_campaigns(r,core))
    app.router.add_post("/api/discovery/campaigns/{cid}/cancel",lambda r:cancel_campaign(r,core))
    app.router.add_post("/api/discovery/campaigns/{cid}/submit",lambda r:submit_campaign(r,core))
    app.router.add_get("/api/admin/discovery/campaigns",lambda r:admin_campaign_queue(r,core,require_admin))
    app.router.add_post("/api/admin/discovery/campaign-review",lambda r:admin_campaign_review(r,core,require_admin))
    app.router.add_get("/api/admin/discovery/queue",lambda r:admin_queue(r,core,require_admin))
    app.router.add_post("/api/admin/discovery/review",lambda r:admin_review(r,core,require_admin))
