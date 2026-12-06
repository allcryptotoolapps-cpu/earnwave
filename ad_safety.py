"""EarnWave ad-safety reports with duplicate/rate-limit checks and admin verification."""
import base64
import hashlib
import json

from aiohttp import web

MAX_IMAGE_BYTES = 1024 * 1024
ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp"}
DEFAULT_REWARD_POINTS = 100
VALID_PROVIDERS = {"monetag", "adsun", "other"}
VALID_CATEGORIES = {"adult", "sexual", "gambling", "betting", "casino", "alcohol", "nicotine", "drugs", "weapons", "scam", "extremism", "self_harm", "counterfeit", "unsafe_supplements", "predatory_loans", "illegal_services", "other"}


def _json(data, status=200):
    return web.json_response(data, status=status)


def _valid_image(raw, mime):
    if mime not in ALLOWED_MIME or not raw or len(raw) > MAX_IMAGE_BYTES:
        return False
    if mime == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if mime == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"


async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS ad_safety_reports (
          report_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL,
          provider TEXT NOT NULL CHECK(provider IN ('monetag','adsun','other')),
          category TEXT NOT NULL CHECK(category IN ('adult','sexual','gambling','betting','casino','alcohol','nicotine','drugs','weapons','scam','extremism','self_harm','counterfeit','unsafe_supplements','predatory_loans','illegal_services','other')),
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
        )
        """)
        # Upgrade existing databases to accept reports about third-party advertisers.
        await c.execute("""
        ALTER TABLE ad_safety_reports
          DROP CONSTRAINT IF EXISTS ad_safety_reports_provider_check
        """)
        await c.execute("""
        ALTER TABLE ad_safety_reports
          ADD CONSTRAINT ad_safety_reports_provider_check
          CHECK(provider IN ('monetag','adsun','other'))
        """)
        await c.execute("ALTER TABLE ad_safety_reports DROP CONSTRAINT IF EXISTS ad_safety_reports_category_check")
        await c.execute("""ALTER TABLE ad_safety_reports ADD CONSTRAINT ad_safety_reports_category_check
          CHECK(category IN ('adult','sexual','gambling','betting','casino','alcohol','nicotine','drugs','weapons','scam','extremism','self_harm','counterfeit','unsafe_supplements','illegal_services','other'))""")
        await c.execute("""CREATE INDEX IF NOT EXISTS ad_safety_reports_queue
            ON ad_safety_reports(status, created_at DESC)""")
        await c.execute("""CREATE INDEX IF NOT EXISTS ad_safety_reports_user_time
            ON ad_safety_reports(user_id, created_at DESC)""")
        await c.execute("""CREATE INDEX IF NOT EXISTS ad_safety_reports_hash
            ON ad_safety_reports(image_sha256)""")


async def submit_report(request):
    uid = int(request["tg_user"]["id"])
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError
    except Exception:
        raise web.HTTPBadRequest(text="Invalid report data.")

    provider = str(data.get("provider", "")).lower().strip()
    category = str(data.get("category", "")).lower().strip()
    description = " ".join(str(data.get("description", "")).split())[:1000]
    mime = str(data.get("image_mime", "")).lower().strip()
    encoded = str(data.get("image_base64", "")).strip()
    if provider not in VALID_PROVIDERS or category not in VALID_CATEGORIES:
        raise web.HTTPBadRequest(text="Choose a valid provider and report category.")
    if len(description) < 10:
        raise web.HTTPBadRequest(text="Please describe what appeared in the ad (at least 10 characters).")
    if not encoded or len(encoded) > (MAX_IMAGE_BYTES * 4 // 3 + 16):
        raise web.HTTPBadRequest(text="Attach a screenshot up to 1 MB.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception:
        raise web.HTTPBadRequest(text="The screenshot file is invalid.")
    if not _valid_image(raw, mime):
        raise web.HTTPBadRequest(text="Use a valid JPG, PNG or WebP screenshot up to 1 MB.")

    digest = hashlib.sha256(raw).hexdigest()
    core = request.app["ad_safety_core"]
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            user = await c.fetchrow("SELECT user_id FROM users WHERE user_id=$1 FOR UPDATE", uid)
            if not user:
                raise web.HTTPUnauthorized(text="User account not found.")
            await c.execute("SELECT pg_advisory_xact_lock(hashtext($1)::bigint)", digest)
            daily_count = await c.fetchval(
                "SELECT COUNT(*) FROM ad_safety_reports WHERE user_id=$1 AND created_at >= NOW()-INTERVAL '24 hours'",
                uid,
            )
            if int(daily_count or 0) >= 3:
                raise web.HTTPTooManyRequests(text="You can submit up to 3 ad-safety reports in 24 hours.")
            own_duplicate = await c.fetchrow(
                """SELECT report_id FROM ad_safety_reports
                   WHERE user_id=$1 AND image_sha256=$2
                   ORDER BY report_id DESC LIMIT 1""", uid, digest)
            if own_duplicate:
                raise web.HTTPConflict(text="You already submitted this exact screenshot.")
            global_duplicate = await c.fetchrow(
                """SELECT report_id FROM ad_safety_reports
                   WHERE image_sha256=$1 ORDER BY report_id ASC LIMIT 1""", digest)
            flags = []
            if global_duplicate:
                flags.append("same_screenshot_previously_submitted")
            rejected_count = await c.fetchval(
                """SELECT COUNT(*) FROM ad_safety_reports
                   WHERE user_id=$1 AND status IN ('rejected','duplicate')
                     AND created_at >= NOW()-INTERVAL '30 days'""", uid)
            if int(rejected_count or 0) >= 2:
                flags.append("multiple_recent_rejections")
            row = await c.fetchrow(
                """INSERT INTO ad_safety_reports
                   (user_id,provider,category,description,image_mime,image_bytes,image_sha256,duplicate_of,risk_flags)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb)
                   RETURNING report_id,status,created_at""",
                uid, provider, category, description, mime, raw, digest,
                int(global_duplicate["report_id"]) if global_duplicate else None,
                json.dumps(flags),
            )
    return _json({
        "ok": True, "report_id": int(row["report_id"]), "status": row["status"],
        "risk_flags": flags,
        "message": "Report received. Duplicate and abuse checks are complete; reward is issued only after verification.",
    }, 201)


async def my_reports(request):
    uid = int(request["tg_user"]["id"])
    core = request.app["ad_safety_core"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT report_id,provider,category,status,reward_points,review_note,created_at
               FROM ad_safety_reports WHERE user_id=$1 ORDER BY report_id DESC LIMIT 20""", uid)
    return _json({"items": [{
        "id": int(r["report_id"]), "provider": r["provider"], "category": r["category"],
        "status": r["status"], "reward_points": int(r["reward_points"]),
        "review_note": r["review_note"], "created_at": r["created_at"].isoformat(),
    } for r in rows]})


async def admin_queue(request):
    await request.app["ad_safety_require_admin"](request)
    core = request.app["ad_safety_core"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT report_id,user_id,provider,category,description,image_mime,image_bytes,
                      duplicate_of,risk_flags,status,created_at
               FROM ad_safety_reports
               WHERE status='pending' ORDER BY created_at ASC LIMIT 10""")
    items = []
    for r in rows:
        raw_flags = r["risk_flags"] or []
        if isinstance(raw_flags, str):
            try:
                raw_flags = json.loads(raw_flags)
            except Exception:
                raw_flags = []
        items.append({
            "id": int(r["report_id"]), "user_id": int(r["user_id"]),
            "provider": r["provider"], "category": r["category"],
            "description": r["description"], "image_mime": r["image_mime"],
            "image_base64": base64.b64encode(bytes(r["image_bytes"])).decode("ascii"),
            "duplicate_of": int(r["duplicate_of"]) if r["duplicate_of"] else None,
            "risk_flags": raw_flags if isinstance(raw_flags, list) else [],
            "created_at": r["created_at"].isoformat(),
        })
    return _json({"items": items, "pending": len(items), "reward_points": DEFAULT_REWARD_POINTS})


async def admin_review(request):
    await request.app["ad_safety_require_admin"](request)
    admin_id = int(request["tg_user"]["id"])
    core = request.app["ad_safety_core"]
    try:
        data = await request.json()
        report_id = int(data.get("id"))
        action = str(data.get("action", "")).lower()
        note = " ".join(str(data.get("note", "")).split())[:500]
    except Exception:
        raise web.HTTPBadRequest(text="Invalid review request.")
    if report_id <= 0 or action not in {"approve", "reject"}:
        raise web.HTTPBadRequest(text="Choose approve or reject.")

    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow(
                """SELECT report_id,user_id,provider,image_sha256,status
                   FROM ad_safety_reports WHERE report_id=$1 FOR UPDATE""", report_id)
            if not row:
                raise web.HTTPNotFound(text="Report not found.")
            if row["status"] != "pending":
                raise web.HTTPConflict(text="This report has already been reviewed.")
            if action == "reject":
                await c.execute(
                    """UPDATE ad_safety_reports SET status='rejected',review_note=$2,
                       reviewed_by=$3,reviewed_at=NOW() WHERE report_id=$1""",
                    report_id, note or "Not verified.", admin_id)
                await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'reject_ad_safety_report','ad_safety_report',$2,$3::jsonb)",admin_id,str(report_id),json.dumps({"user_id":int(row["user_id"]),"provider":row["provider"],"note":note or "Not verified."}))
                await c.execute("INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key) VALUES($1,'ad_safety','Ad report reviewed',$2,$3) ON CONFLICT(dedupe_key) DO NOTHING",int(row["user_id"]),"Your inappropriate-ad report #"+str(report_id)+" was reviewed. It was not verified."+(" Note: "+note if note else ""),"ad-safety:"+str(report_id)+":rejected")
                return _json({"ok": True, "status": "rejected", "reward_points": 0})

            await c.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1)::bigint)", row["image_sha256"])
            prior_reward = await c.fetchrow(
                """SELECT report_id FROM ad_safety_reports
                   WHERE image_sha256=$1 AND status='approved' AND report_id<>$2 LIMIT 1""",
                row["image_sha256"], report_id)
            if prior_reward:
                await c.execute(
                    """UPDATE ad_safety_reports SET status='duplicate',
                       review_note='The same screenshot has already received a report reward.',
                       reviewed_by=$2,reviewed_at=NOW() WHERE report_id=$1""",
                    report_id, admin_id)
                await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'duplicate_ad_safety_report','ad_safety_report',$2,$3::jsonb)",admin_id,str(report_id),json.dumps({"user_id":int(row["user_id"]),"duplicate_of_approved":int(prior_reward["report_id"])}))
                await c.execute("INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key) VALUES($1,'ad_safety','Duplicate ad report',$2,$3) ON CONFLICT(dedupe_key) DO NOTHING",int(row["user_id"]),"Your report #"+str(report_id)+" matched a screenshot that has already received a report reward. No additional points were issued.","ad-safety:"+str(report_id)+":duplicate")
                return _json({"ok": True, "status": "duplicate", "reward_points": 0})

            points = DEFAULT_REWARD_POINTS
            await core.apply_points(
                c, int(row["user_id"]), points, "ad_safety_report",
                "ad_safety_report", str(report_id), f"ad_safety_report:{report_id}")
            await c.execute(
                """UPDATE ad_safety_reports SET status='approved',reward_points=$2,
                   review_note=$3,reviewed_by=$4,reviewed_at=NOW() WHERE report_id=$1""",
                report_id, points, note or "Verified by EarnWave moderation.", admin_id)

            # A verified policy violation pauses that source until an admin
            # checks the publisher-side category filters and deliberately re-enables it.
            provider_paused = row["provider"] in {"monetag", "adsun"}
            if provider_paused:
                enabled_key = f"ads_{row['provider']}_enabled"
                policy_key = f"ads_{row['provider']}_policy_confirmed"
                await c.execute(
                    """INSERT INTO settings(key,value) VALUES($1,'0')
                       ON CONFLICT(key) DO UPDATE SET value='0'""", enabled_key)
                await c.execute(
                    """INSERT INTO settings(key,value) VALUES($1,'0')
                       ON CONFLICT(key) DO UPDATE SET value='0'""", policy_key)
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'approve_ad_safety_report','ad_safety_report',$2,$3::jsonb)",admin_id,str(report_id),json.dumps({"user_id":int(row["user_id"]),"provider":row["provider"],"reward_points":points,"provider_paused":provider_paused,"note":note or "Verified by EarnWave moderation."}))
            await c.execute("INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key) VALUES($1,'ad_safety','Ad report verified',$2,$3) ON CONFLICT(dedupe_key) DO NOTHING",int(row["user_id"]),f"Your inappropriate-ad report #{report_id} was verified. {points} points were credited."+(f" {row['provider']} rewarded ads are paused while provider settings are reviewed." if provider_paused else ""),"ad-safety:"+str(report_id)+":approved")

    return _json({
        "ok": True, "status": "approved", "reward_points": points,
        "provider_paused": row["provider"],
        "message": f"Verified report approved. {points} points credited and {row['provider']} paused.",
    })


def register_routes(app, core, require_admin):
    app["ad_safety_core"] = core
    app["ad_safety_require_admin"] = require_admin
    app.router.add_post("/api/ad-safety/reports", submit_report)
    app.router.add_get("/api/ad-safety/my-reports", my_reports)
    app.router.add_get("/api/admin/ad-safety/reports", admin_queue)
    app.router.add_post("/api/admin/ad-safety/review", admin_review)
