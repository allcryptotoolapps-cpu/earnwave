"""Funded community micro-jobs, independent of advertiser Campaigns."""
from aiohttp import web
import content_policy
import json

def out(data): return web.json_response(data)

async def body(request):
    try:
        value=await request.json()
        if isinstance(value,dict): return value
    except Exception: pass
    raise web.HTTPBadRequest(text="Invalid JSON body")

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS community_jobs(
          job_id BIGSERIAL PRIMARY KEY, employer_id BIGINT NOT NULL,
          title TEXT NOT NULL, description TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'General',
          reward_usdt NUMERIC(20,8) NOT NULL, reward_points BIGINT NOT NULL,
          total_slots INTEGER NOT NULL, completed_slots INTEGER NOT NULL DEFAULT 0,
          reserved_budget NUMERIC(20,8) NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending_review',
          reviewed_by BIGINT, reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        ALTER TABLE community_jobs ADD COLUMN IF NOT EXISTS reviewed_by BIGINT;
        ALTER TABLE community_jobs ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ;
        ALTER TABLE community_jobs DROP CONSTRAINT IF EXISTS community_jobs_status_check;
        ALTER TABLE community_jobs ADD CONSTRAINT community_jobs_status_check
          CHECK(status IN ('pending_review','active','completed','cancelled','rejected'));
        ALTER TABLE community_jobs ALTER COLUMN status SET DEFAULT 'pending_review';
        CREATE TABLE IF NOT EXISTS community_job_submissions(
          submission_id BIGSERIAL PRIMARY KEY, job_id BIGINT NOT NULL REFERENCES community_jobs(job_id),
          user_id BIGINT NOT NULL, proof TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
          reviewed_by BIGINT, reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(job_id,user_id));
        CREATE INDEX IF NOT EXISTS community_job_review_queue
          ON community_job_submissions(status,created_at DESC);
        """)

async def list_jobs(request):
    core=request.app["jobs_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT j.*,s.status my_status FROM community_jobs j
          LEFT JOIN community_job_submissions s ON s.job_id=j.job_id AND s.user_id=$1
          WHERE j.status='active' AND j.completed_slots<j.total_slots
          ORDER BY j.job_id DESC LIMIT 50""",uid)
        mine=await c.fetch("""SELECT job_id,title,reward_usdt,total_slots,completed_slots,status
          FROM community_jobs WHERE employer_id=$1 ORDER BY job_id DESC LIMIT 20""",uid)
    return out({"jobs":[{"id":r["job_id"],"title":r["title"],"description":r["description"],
      "category":r["category"],"reward_usdt":str(r["reward_usdt"]),
      "reward_points":int(r["reward_points"]),"slots":int(r["total_slots"]),
      "completed":int(r["completed_slots"]),"status":r["my_status"],
      "is_mine":int(r["employer_id"])==uid} for r in rows],
      "my_jobs":[{"id":r["job_id"],"title":r["title"],"reward_usdt":str(r["reward_usdt"]),
      "slots":int(r["total_slots"]),"completed":int(r["completed_slots"]),"status":r["status"]} for r in mine]})

async def create_job(request):
    core=request.app["jobs_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    title=" ".join(str(data.get("title","")).split()); desc=str(data.get("description","")).strip()
    category=" ".join(str(data.get("category","General")).split())[:60] or "General"
    try:
        slots=int(data.get("slots")); reward=core.parse_usdt(data.get("reward_usdt"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Enter a valid USDT reward and number of slots.")
    if not title or len(title)>160 or not desc or len(desc)>3000 or not 1<=slots<=100:
        raise web.HTTPBadRequest(text="Enter a title, instructions, and 1–100 slots.")
    prohibited=content_policy.disallowed_reason(title,desc,category)
    if prohibited:
        raise web.HTTPForbidden(text="This job appears to involve prohibited "+prohibited+" content.")
    points_value=reward*core.Decimal("1000")
    if points_value!=points_value.to_integral_value() or points_value<10:
        raise web.HTTPBadRequest(text="Reward must be at least 0.01 USDT and use up to 3 decimal places.")
    points=int(points_value); budget=(reward*slots).quantize(core.Decimal("0.00000001"))
    if budget<core.Decimal("1") or budget>core.Decimal("10000"):
        raise web.HTTPBadRequest(text="Total job budget must be between 1 and 10,000 USDT.")
    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        wallet=await c.fetchrow("SELECT available,reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
        available=wallet["available"] if wallet else core.Decimal("0")
        if not wallet or available<budget:
            raise web.HTTPBadRequest(text=f"Insufficient advertiser balance. Required: {budget:.3f} USDT; available: {available:.3f} USDT.")
        await c.execute("UPDATE advertiser_wallets SET available=available-$1,reserved=reserved+$1,updated_at=NOW() WHERE user_id=$2",budget,uid)
        jid=await c.fetchval("""INSERT INTO community_jobs
          (employer_id,title,description,category,reward_usdt,reward_points,total_slots,reserved_budget,status)
          VALUES($1,$2,$3,$4,$5,$6,$7,$8,'pending_review') RETURNING job_id""",uid,title,desc,category,reward,points,slots,budget)
    return out({"ok":True,"id":jid,"message":f"Job submitted for admin review. {budget:.3f} USDT reserved."})

async def admin_pending_jobs(request):
    await request.app["jobs_require_admin"](request)
    core=request.app["jobs_core"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT job_id,employer_id,title,description,category,reward_usdt,
          reward_points,total_slots,reserved_budget,status,created_at
          FROM community_jobs WHERE status IN ('pending_review','active') ORDER BY created_at ASC LIMIT 100""")
    return out({"items":[{"id":int(r["job_id"]),"employer_id":int(r["employer_id"]),
      "title":r["title"],"description":r["description"],"category":r["category"],
      "reward_usdt":str(r["reward_usdt"]),"reward_points":int(r["reward_points"]),
      "slots":int(r["total_slots"]),"budget":str(r["reserved_budget"]),
      "status":r["status"],"created_at":r["created_at"].isoformat()} for r in rows]})


async def admin_moderate_job(request):
    await request.app["jobs_require_admin"](request)
    core=request.app["jobs_core"]; data=await body(request)
    try: jid=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid job ID.")
    action=str(data.get("action","")).lower()
    if action not in ("reject","cancel"):
        raise web.HTTPBadRequest(text="Only reject or cancel is available because Community Jobs has been retired.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        job=await c.fetchrow("""SELECT job_id,employer_id,status,reserved_budget
          FROM community_jobs WHERE job_id=$1 FOR UPDATE""",jid)
        if not job or job["status"] not in ("pending_review","active"):
            raise web.HTTPConflict(text="Job not found or already closed.")
        amount=job["reserved_budget"]
        wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",job["employer_id"])
        if amount>0 and (not wallet or wallet["reserved"]<amount):
            raise web.HTTPConflict(text="Reserved advertiser balance does not cover this job refund.")
        if amount>0:
            await c.execute("""UPDATE advertiser_wallets SET reserved=reserved-$1,available=available+$1,updated_at=NOW()
              WHERE user_id=$2""",amount,job["employer_id"])
        final_status="rejected" if job["status"]=="pending_review" else "cancelled"
        await c.execute("""UPDATE community_jobs SET status=$1,reserved_budget=0,reviewed_by=$2,reviewed_at=NOW()
          WHERE job_id=$3""",final_status,request["tg_user"]["id"],jid)
        await c.execute("""UPDATE community_job_submissions SET status='rejected',reviewed_by=$1,reviewed_at=NOW()
          WHERE job_id=$2 AND status='pending'""",request["tg_user"]["id"],jid)
        await c.execute("""INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
          VALUES($1,'campaign','Community job closed',$2,$3)
          ON CONFLICT(dedupe_key) DO NOTHING""",job["employer_id"],
          "Your Community Job was retired. Its remaining reserved budget was returned to your advertiser balance.",
          f"community-job:{jid}:retired")
    return out({"ok":True,"message":"Community job closed and remaining budget refunded."})


async def submit_job(request):
    core=request.app["jobs_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    try: jid=int(request.match_info["job_id"])
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid job.")
    proof=str(data.get("proof","")).strip()
    if not proof or len(proof)>4000: raise web.HTTPBadRequest(text="Add your work or proof (max 4,000 characters).")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        job=await c.fetchrow("""SELECT employer_id FROM community_jobs
          WHERE job_id=$1 AND status='active' AND completed_slots<total_slots FOR UPDATE""",jid)
        if not job: raise web.HTTPNotFound(text="Job is no longer available.")
        if int(job["employer_id"])==uid: raise web.HTTPForbidden(text="You cannot submit work for your own job.")
        sid=await c.fetchval("""INSERT INTO community_job_submissions(job_id,user_id,proof)
          VALUES($1,$2,$3) ON CONFLICT(job_id,user_id) DO NOTHING RETURNING submission_id""",jid,uid,proof)
    if not sid: raise web.HTTPConflict(text="You have already submitted for this job.")
    return out({"ok":True,"message":"Work submitted for admin review."})

async def admin_queue(request):
    await request.app["jobs_require_admin"](request); core=request.app["jobs_core"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT s.submission_id,s.user_id,s.proof,j.title,j.reward_points
          FROM community_job_submissions s JOIN community_jobs j USING(job_id)
          WHERE s.status='pending' ORDER BY s.created_at LIMIT 100""")
    return out({"items":[{"id":r["submission_id"],"user_id":r["user_id"],"proof":r["proof"],
      "title":r["title"],"reward_points":int(r["reward_points"])} for r in rows]})

async def admin_review(request):
    await request.app["jobs_require_admin"](request); core=request.app["jobs_core"]; data=await body(request)
    try: sid=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid submission ID.")
    action=data.get("action")
    if action not in ("approve","reject"): raise web.HTTPBadRequest(text="Invalid action.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        row=await c.fetchrow("""SELECT s.user_id,s.status,j.job_id,j.employer_id,j.reward_usdt,j.reward_points,
          j.status job_status,j.total_slots,j.completed_slots
          FROM community_job_submissions s JOIN community_jobs j USING(job_id)
          WHERE s.submission_id=$1 FOR UPDATE OF s,j""",sid)
        if not row or row["status"]!="pending": raise web.HTTPConflict(text="Submission not found or already reviewed.")
        if action=="approve":
            if row["job_status"]!="active" or row["completed_slots"]>=row["total_slots"]:
                raise web.HTTPConflict(text="This job has no remaining slots.")
            wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",row["employer_id"])
            if not wallet or wallet["reserved"]<row["reward_usdt"]:
                raise web.HTTPConflict(text="Reserved advertiser balance does not cover this reward.")
            await c.execute("UPDATE community_job_submissions SET status='approved',reviewed_by=$1,reviewed_at=NOW() WHERE submission_id=$2",request["tg_user"]["id"],sid)
            await core.apply_points(c,row["user_id"],int(row["reward_points"]),"community_job","community_job_submission",str(sid),f"community_job:{sid}")
            completed=int(row["completed_slots"])+1
            await c.execute("""UPDATE community_jobs SET completed_slots=$1,reserved_budget=GREATEST(reserved_budget-$2,0),
              status=CASE WHEN $1>=total_slots THEN 'completed' ELSE status END WHERE job_id=$3""",completed,row["reward_usdt"],row["job_id"])
            await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",row["reward_usdt"],row["employer_id"])
            if completed>=row["total_slots"]:
                await c.execute("""UPDATE community_job_submissions SET status='rejected',reviewed_by=$1,reviewed_at=NOW()
                  WHERE job_id=$2 AND status='pending'""",request["tg_user"]["id"],row["job_id"])
        else:
            await c.execute("UPDATE community_job_submissions SET status='rejected',reviewed_by=$1,reviewed_at=NOW() WHERE submission_id=$2",request["tg_user"]["id"],sid)
        await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'community_job_submission',$3,$4::jsonb)",request["tg_user"]["id"],"community_job_"+action,str(sid),json.dumps({"user_id":int(row["user_id"]),"job_id":int(row["job_id"]),"points_awarded":int(row["reward_points"]) if action=="approve" else 0,"reward_usdt":str(row["reward_usdt"])}))
    return out({"ok":True,"message":"Job submission "+("approved and paid." if action=="approve" else "rejected.")})

def register_routes(app,core,require_admin):
    # Community Jobs were retired; keep admin-only closure/review routes for
    # existing submissions and advertiser funds. No new jobs or submissions.
    app["jobs_core"]=core; app["jobs_require_admin"]=require_admin
    app.router.add_get("/api/admin/community/jobs-queue",admin_queue)
    app.router.add_post("/api/admin/community/jobs-review",admin_review)
    app.router.add_get("/api/admin/community/jobs-pending",admin_pending_jobs)
    app.router.add_post("/api/admin/community/jobs-moderate",admin_moderate_job)
