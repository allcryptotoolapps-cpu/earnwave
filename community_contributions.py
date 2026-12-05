import json
"""Community contribution submissions and moderated Points rewards."""
from aiohttp import web

def out(data): return web.json_response(data)
async def body(request):
    try:
        data=await request.json()
        if isinstance(data,dict): return data
    except Exception: pass
    raise web.HTTPBadRequest(text="Invalid JSON body")

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS community_contributions(
          contribution_id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL,
          title TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'General',
          content TEXT NOT NULL, resource_url TEXT NOT NULL DEFAULT '',
          status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','approved','rejected')),
          reward_points BIGINT NOT NULL DEFAULT 0, reviewed_by BIGINT,
          reviewed_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE INDEX IF NOT EXISTS community_contribution_queue
          ON community_contributions(status,created_at);
        """)

async def my_contributions(request):
    core=request.app["contrib_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT contribution_id,title,category,status,reward_points,created_at
          FROM community_contributions WHERE user_id=$1 ORDER BY contribution_id DESC LIMIT 15""",uid)
    return out({"items":[{"id":r["contribution_id"],"title":r["title"],"category":r["category"],
      "status":r["status"],"reward_points":int(r["reward_points"]),"created_at":r["created_at"].isoformat()} for r in rows]})

async def submit_contribution(request):
    core=request.app["contrib_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    title=" ".join(str(data.get("title","")).split())
    category=" ".join(str(data.get("category","General")).split())[:60] or "General"
    content=str(data.get("content","")).strip()
    url=str(data.get("resource_url","")).strip()
    if not title or len(title)>140 or not content or len(content)>5000:
        raise web.HTTPBadRequest(text="Enter a title and contribution (max 5,000 characters).")
    if url and (len(url)>500 or not url.startswith(("https://","http://"))):
        raise web.HTTPBadRequest(text="Resource link must start with http:// or https://.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",str(uid))
        count=await c.fetchval("""SELECT COUNT(*) FROM community_contributions
          WHERE user_id=$1 AND created_at >= date_trunc('day',NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'""",uid)
        if int(count)>=3: raise web.HTTPTooManyRequests(text="Daily contribution limit reached (3 per UTC day).")
        cid=await c.fetchval("""INSERT INTO community_contributions(user_id,title,category,content,resource_url)
          VALUES($1,$2,$3,$4,$5) RETURNING contribution_id""",uid,title,category,content,url)
    return out({"ok":True,"id":cid,"message":"Contribution submitted for moderation."})

async def admin_queue(request):
    await request.app["contrib_require_admin"](request); core=request.app["contrib_core"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT contribution_id,user_id,title,category,content,resource_url,created_at
          FROM community_contributions WHERE status='pending' ORDER BY created_at ASC LIMIT 100""")
    return out({"items":[{"id":r["contribution_id"],"user_id":r["user_id"],"title":r["title"],
      "category":r["category"],"content":r["content"],"resource_url":r["resource_url"],
      "created_at":r["created_at"].isoformat()} for r in rows]})

async def admin_review(request):
    await request.app["contrib_require_admin"](request); core=request.app["contrib_core"]; data=await body(request)
    try: cid=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid contribution ID.")
    action=data.get("action")
    if action not in ("approve","reject"): raise web.HTTPBadRequest(text="Invalid action.")
    try: reward=int(data.get("reward_points",0))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Reward must be a whole number.")
    if action=="approve" and not 1<=reward<=10000:
        raise web.HTTPBadRequest(text="Approved contribution reward must be 1–10,000 points.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        row=await c.fetchrow("SELECT user_id,status FROM community_contributions WHERE contribution_id=$1 FOR UPDATE",cid)
        if not row or row["status"]!="pending": raise web.HTTPConflict(text="Contribution not found or already reviewed.")
        status="approved" if action=="approve" else "rejected"
        await c.execute("""UPDATE community_contributions SET status=$1,reward_points=$2,reviewed_by=$3,reviewed_at=NOW()
          WHERE contribution_id=$4""",status,reward if status=="approved" else 0,request["tg_user"]["id"],cid)
        if status=="approved":
          await core.apply_points(c,row["user_id"],reward,"community_contribution","contribution",str(cid),f"community_contribution:{cid}")
        await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'community_contribution',$3,$4::jsonb)",request["tg_user"]["id"],"community_contribution_"+status,str(cid),json.dumps({"user_id":int(row["user_id"]),"points_awarded":reward if status=="approved" else 0}))
    return out({"ok":True,"message":"Contribution "+("approved; points awarded." if action=="approve" else "rejected.")})

def register_routes(app,core,require_admin):
    app["contrib_core"]=core; app["contrib_require_admin"]=require_admin
    app.router.add_get("/api/community/contributions",my_contributions)
    app.router.add_post("/api/community/contributions",submit_contribution)
    app.router.add_get("/api/admin/community/contributions",admin_queue)
    app.router.add_post("/api/admin/community/contributions/review",admin_review)
