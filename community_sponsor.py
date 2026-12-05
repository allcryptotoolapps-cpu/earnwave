"""Advertiser-funded community sponsor challenges."""
from aiohttp import web
import json
import content_policy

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
        CREATE TABLE IF NOT EXISTS community_sponsor_challenges(
          challenge_id BIGSERIAL PRIMARY KEY, sponsor_id BIGINT NOT NULL,
          title TEXT NOT NULL, description TEXT NOT NULL, question TEXT NOT NULL,
          options JSONB NOT NULL, correct_option INTEGER NOT NULL,
          reward_points BIGINT NOT NULL, max_participants INTEGER NOT NULL,
          completed_count INTEGER NOT NULL DEFAULT 0, reserved_budget NUMERIC(20,8) NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending_review'
            CHECK(status IN ('pending_review','active','completed','rejected')),
          reviewed_by BIGINT, reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS community_sponsor_entries(
          entry_id BIGSERIAL PRIMARY KEY,
          challenge_id BIGINT NOT NULL REFERENCES community_sponsor_challenges(challenge_id),
          user_id BIGINT NOT NULL, answer_index INTEGER NOT NULL, is_correct BOOLEAN NOT NULL,
          points_awarded BIGINT NOT NULL DEFAULT 0, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(challenge_id,user_id));
        CREATE INDEX IF NOT EXISTS community_sponsor_review_queue
          ON community_sponsor_challenges(status,created_at DESC);
        """)

async def list_challenges(request):
    core=request.app["sponsor_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT ch.challenge_id,ch.sponsor_id,ch.title,ch.description,ch.question,ch.options,
          ch.reward_points,ch.max_participants,ch.completed_count,e.is_correct
          FROM community_sponsor_challenges ch LEFT JOIN community_sponsor_entries e
          ON e.challenge_id=ch.challenge_id AND e.user_id=$1
          WHERE ch.status='active' AND ch.completed_count<ch.max_participants
          ORDER BY ch.challenge_id DESC LIMIT 50""",uid)
    result=[]
    for r in rows:
        options=json.loads(r["options"]) if isinstance(r["options"],str) else r["options"]
        result.append({"id":r["challenge_id"],"title":r["title"],"description":r["description"],
          "question":r["question"],"options":options,"reward_points":int(r["reward_points"]),
          "max_participants":int(r["max_participants"]),"completed":int(r["completed_count"]),
          "attempted":r["is_correct"] is not None,"is_correct":r["is_correct"]})
    return out({"challenges":result})

async def create_challenge(request):
    core=request.app["sponsor_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    title=" ".join(str(data.get("title","")).split()); desc=str(data.get("description","")).strip()
    question=" ".join(str(data.get("question","")).split()); options=data.get("options")
    try: reward=int(data.get("reward_points")); slots=int(data.get("max_participants"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Enter valid reward points and participant limit.")
    answer=data.get("answer")
    if not title or len(title)>160 or not desc or len(desc)>2000 or not question or len(question)>500:
        raise web.HTTPBadRequest(text="Enter a title, description, and question.")
    if not isinstance(options,list) or not 2<=len(options)<=6 or isinstance(answer,bool) or not isinstance(answer,int) or not 0<=answer<len(options):
        raise web.HTTPBadRequest(text="Provide 2–6 options and a valid answer index.")
    prohibited=content_policy.disallowed_reason(title,desc,question," ".join(str(x) for x in options))
    if prohibited:
        raise web.HTTPForbidden(text="This sponsor challenge appears to involve prohibited "+prohibited+" content.")
    options=[" ".join(str(x).split())[:200] for x in options]
    if any(not x for x in options) or not 10<=reward<=100000 or not 1<=slots<=500:
        raise web.HTTPBadRequest(text="Reward must be 10–100,000 points and participants 1–500.")
    reward_usdt=core.Decimal(reward)/core.Decimal("1000")
    budget=(reward_usdt*slots).quantize(core.Decimal("0.00000001"))
    if budget>core.Decimal("10000"): raise web.HTTPBadRequest(text="Challenge budget cannot exceed 10,000 USDT.")
    await core.ensure_wallet(uid)
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        wallet=await c.fetchrow("SELECT available FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",uid)
        available=wallet["available"] if wallet else core.Decimal("0")
        if not wallet or available<budget:
          raise web.HTTPBadRequest(text=f"Insufficient advertiser balance. Required: {budget:.3f} USDT.")
        await c.execute("UPDATE advertiser_wallets SET available=available-$1,reserved=reserved+$1,updated_at=NOW() WHERE user_id=$2",budget,uid)
        cid=await c.fetchval("""INSERT INTO community_sponsor_challenges
          (sponsor_id,title,description,question,options,correct_option,reward_points,max_participants,reserved_budget)
          VALUES($1,$2,$3,$4,$5::jsonb,$6,$7,$8,$9) RETURNING challenge_id""",
          uid,title,desc,question,json.dumps(options),answer,reward,slots,budget)
    return out({"ok":True,"id":cid,"message":f"Submitted for admin review. {budget:.3f} USDT reserved."})

async def submit_answer(request):
    core=request.app["sponsor_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    try: cid=int(request.match_info["challenge_id"]); answer=int(data.get("answer"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid challenge answer.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        ch=await c.fetchrow("""SELECT challenge_id,sponsor_id,correct_option,reward_points,max_participants,
          completed_count,reserved_budget,status FROM community_sponsor_challenges
          WHERE challenge_id=$1 FOR UPDATE""",cid)
        if not ch or ch["status"]!="active" or ch["completed_count"]>=ch["max_participants"]:
          raise web.HTTPNotFound(text="This sponsor challenge is no longer available.")
        if int(ch["sponsor_id"])==uid:
          raise web.HTTPForbidden(text="You cannot earn from your own sponsored challenge.")
        options=await c.fetchval("SELECT options FROM community_sponsor_challenges WHERE challenge_id=$1",cid)
        options=json.loads(options) if isinstance(options,str) else options
        if answer<0 or answer>=len(options): raise web.HTTPBadRequest(text="Invalid answer option.")
        correct=answer==int(ch["correct_option"]); points=int(ch["reward_points"]) if correct else 0
        entry=await c.fetchval("""INSERT INTO community_sponsor_entries
          (challenge_id,user_id,answer_index,is_correct,points_awarded) VALUES($1,$2,$3,$4,$5)
          ON CONFLICT(challenge_id,user_id) DO NOTHING RETURNING entry_id""",cid,uid,answer,correct,points)
        if not entry: raise web.HTTPConflict(text="You have already attempted this challenge.")
        reward_usdt=core.Decimal(points)/core.Decimal("1000")
        if correct:
          wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",ch["sponsor_id"])
          if not wallet or wallet["reserved"]<reward_usdt: raise web.HTTPConflict(text="Sponsor reserve does not cover the reward.")
          await core.apply_points(c,uid,points,"sponsor_challenge","community_sponsor_entry",str(entry),f"sponsor_challenge:{entry}")
          await c.execute("UPDATE advertiser_wallets SET reserved=reserved-$1,updated_at=NOW() WHERE user_id=$2",reward_usdt,ch["sponsor_id"])
        completed=int(ch["completed_count"])+1
        remaining=core.Decimal(ch["reserved_budget"])-(reward_usdt if correct else core.Decimal("0"))
        status="completed" if completed>=int(ch["max_participants"]) else "active"
        release=remaining if status=="completed" else core.Decimal("0")
        await c.execute("""UPDATE community_sponsor_challenges SET completed_count=$1,reserved_budget=$2,status=$3
          WHERE challenge_id=$4""",completed,remaining-release,status,cid)
        if release>0:
          await c.execute("""UPDATE advertiser_wallets SET reserved=reserved-$1,available=available+$1,updated_at=NOW()
            WHERE user_id=$2""",release,ch["sponsor_id"])
    return out({"ok":True,"correct":correct,"points":points,
      "message":("Correct! "+str(points)+" points earned." if correct else "Not quite. No points were awarded.")})

async def admin_queue(request):
    await request.app["sponsor_require_admin"](request); core=request.app["sponsor_core"]
    async with core.db_pool.acquire() as c:
      rows=await c.fetch("""SELECT challenge_id,sponsor_id,title,description,question,options,reward_points,max_participants,reserved_budget,status
        FROM community_sponsor_challenges WHERE status IN ('pending_review','active') ORDER BY created_at LIMIT 100""")
    return out({"items":[{"id":r["challenge_id"],"sponsor_id":r["sponsor_id"],"title":r["title"],
      "description":r["description"],"question":r["question"],"options":json.loads(r["options"]) if isinstance(r["options"],str) else r["options"],
      "reward_points":int(r["reward_points"]),"max_participants":int(r["max_participants"]),
      "budget":str(r["reserved_budget"]),"status":r["status"]} for r in rows]})

async def admin_review(request):
    await request.app["sponsor_require_admin"](request); core=request.app["sponsor_core"]; data=await body(request)
    try: cid=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid challenge ID.")
    action=str(data.get("action","")).lower()
    if action not in ("reject","cancel"):
      raise web.HTTPBadRequest(text="Choose reject or cancel.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        ch=await c.fetchrow("""SELECT sponsor_id,reserved_budget,status FROM community_sponsor_challenges
          WHERE challenge_id=$1 FOR UPDATE""",cid)
        if not ch or ch["status"] not in ("pending_review","active"):
          raise web.HTTPConflict(text="Challenge not found or already closed.")
        if (ch["status"]=="pending_review" and action!="reject") or (ch["status"]=="active" and action!="cancel"):
          raise web.HTTPConflict(text="The action does not match this challenge's current status.")
        wallet=await c.fetchrow("SELECT reserved FROM advertiser_wallets WHERE user_id=$1 FOR UPDATE",ch["sponsor_id"])
        if ch["reserved_budget"]>0 and (not wallet or wallet["reserved"]<ch["reserved_budget"]):
          raise web.HTTPConflict(text="Reserved advertiser balance does not cover this challenge refund.")
        if ch["reserved_budget"]>0:
          await c.execute("""UPDATE advertiser_wallets SET reserved=reserved-$1,available=available+$1,updated_at=NOW()
            WHERE user_id=$2""",ch["reserved_budget"],ch["sponsor_id"])
        await c.execute("""UPDATE community_sponsor_challenges SET status='rejected',reserved_budget=0,
          reviewed_by=$1,reviewed_at=NOW() WHERE challenge_id=$2""",request["tg_user"]["id"],cid)
        await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,'close_legacy_sponsor_challenge','sponsor_challenge',$2,$3::jsonb)",request["tg_user"]["id"],str(cid),json.dumps({"sponsor_id":int(ch["sponsor_id"]),"action":action,"refund_usdt":str(ch["reserved_budget"])}))
    return out({"ok":True,"message":"Sponsor challenge retired and remaining budget refunded."})


def register_routes(app,core,require_admin):
    # Sponsor Challenges were retired; retain admin-only closure for legacy
    # pending/active records so reserved advertiser funds can be returned.
    app["sponsor_core"]=core; app["sponsor_require_admin"]=require_admin
    app.router.add_get("/api/admin/community/sponsor-queue",admin_queue)
    app.router.add_post("/api/admin/community/sponsor-review",admin_review)
