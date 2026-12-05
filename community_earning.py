"""Daily Knowledge and Skill Challenges."""
import json
from aiohttp import web

def out(data, status=200):
    return web.json_response(data, status=status)

async def payload(request):
    try:
        value = await request.json()
        if isinstance(value, dict): return value
    except Exception: pass
    raise web.HTTPBadRequest(text="Invalid JSON body")

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS community_daily_quizzes(
          quiz_id BIGSERIAL PRIMARY KEY, quiz_date DATE NOT NULL UNIQUE,
          title TEXT NOT NULL, questions JSONB NOT NULL,
          reward_per_correct BIGINT NOT NULL CHECK(reward_per_correct>0),
          active BOOLEAN NOT NULL DEFAULT TRUE, created_by BIGINT NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS community_quiz_attempts(
          attempt_id BIGSERIAL PRIMARY KEY,
          quiz_id BIGINT NOT NULL REFERENCES community_daily_quizzes(quiz_id),
          user_id BIGINT NOT NULL, score INTEGER NOT NULL, total INTEGER NOT NULL,
          points_awarded BIGINT NOT NULL DEFAULT 0, answers JSONB NOT NULL,
          completed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(quiz_id,user_id));
        CREATE TABLE IF NOT EXISTS community_skill_challenges(
          challenge_id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL,
          description TEXT NOT NULL, category TEXT NOT NULL DEFAULT 'General',
          reward_points BIGINT NOT NULL CHECK(reward_points>0),
          active BOOLEAN NOT NULL DEFAULT TRUE, created_by BIGINT NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS community_skill_submissions(
          submission_id BIGSERIAL PRIMARY KEY,
          challenge_id BIGINT NOT NULL REFERENCES community_skill_challenges(challenge_id),
          user_id BIGINT NOT NULL, proof TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
          reviewed_by BIGINT, reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), UNIQUE(challenge_id,user_id));
        CREATE INDEX IF NOT EXISTS community_skill_queue ON community_skill_submissions(status,created_at DESC);
        """)

async def daily(request):
    core=request.app["community_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
        q=await c.fetchrow("""SELECT quiz_id,quiz_date,title,questions,reward_per_correct
          FROM community_daily_quizzes WHERE quiz_date=(NOW() AT TIME ZONE 'UTC')::date AND active=TRUE""")
        if not q: return out({"quiz":None,"attempt":None})
        attempt=await c.fetchrow("""SELECT score,total,points_awarded,completed_at
          FROM community_quiz_attempts WHERE quiz_id=$1 AND user_id=$2""",q["quiz_id"],uid)
    questions=json.loads(q["questions"]) if isinstance(q["questions"],str) else q["questions"]
    safe=[{"question":x["question"],"options":x["options"]} for x in questions]
    done=None
    if attempt:
        done=dict(attempt)
        if done.get("completed_at"): done["completed_at"]=done["completed_at"].isoformat()
    return out({"quiz":{"id":q["quiz_id"],"date":str(q["quiz_date"]),"title":q["title"],
      "questions":safe,"reward_per_correct":int(q["reward_per_correct"])},"attempt":done})

async def submit_daily(request):
    core=request.app["community_core"]; uid=request["tg_user"]["id"]; data=await payload(request)
    answers=data.get("answers")
    if not isinstance(answers,list) or len(answers)>10: raise web.HTTPBadRequest(text="Invalid answers.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        q=await c.fetchrow("""SELECT quiz_id,questions,reward_per_correct FROM community_daily_quizzes
          WHERE quiz_date=(NOW() AT TIME ZONE 'UTC')::date AND active=TRUE FOR UPDATE""")
        if not q: raise web.HTTPNotFound(text="No daily quiz is available today.")
        if await c.fetchval("SELECT 1 FROM community_quiz_attempts WHERE quiz_id=$1 AND user_id=$2",q["quiz_id"],uid):
          raise web.HTTPConflict(text="You have already completed today's quiz.")
        questions=json.loads(q["questions"]) if isinstance(q["questions"],str) else q["questions"]
        if len(answers)!=len(questions): raise web.HTTPBadRequest(text="Answer every question.")
        clean=[]; score=0
        for question,answer in zip(questions,answers):
          if isinstance(answer,bool) or not isinstance(answer,int) or answer<0 or answer>=len(question["options"]):
            raise web.HTTPBadRequest(text="Invalid answer selection.")
          clean.append(answer)
          if answer==int(question["answer"]): score+=1
        points=score*int(q["reward_per_correct"])
        aid=await c.fetchval("""INSERT INTO community_quiz_attempts
          (quiz_id,user_id,score,total,points_awarded,answers) VALUES($1,$2,$3,$4,$5,$6::jsonb) RETURNING attempt_id""",
          q["quiz_id"],uid,score,len(questions),points,json.dumps(clean))
        if points: await core.apply_points(c,uid,points,"daily_knowledge","community_quiz",str(aid),f"community_quiz:{q['quiz_id']}:{uid}")
    return out({"ok":True,"score":score,"total":len(questions),"points":points,
      "message":f"Quiz complete. {points} points earned."})

async def skills(request):
    core=request.app["community_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
      rows=await c.fetch("""SELECT ch.challenge_id,ch.title,ch.description,ch.category,ch.reward_points,s.status my_status
        FROM community_skill_challenges ch LEFT JOIN community_skill_submissions s
        ON s.challenge_id=ch.challenge_id AND s.user_id=$1
        WHERE ch.active=TRUE ORDER BY ch.challenge_id DESC LIMIT 50""",uid)
    return out({"challenges":[{"id":r["challenge_id"],"title":r["title"],"description":r["description"],
      "category":r["category"],"reward_points":int(r["reward_points"]),"status":r["my_status"]} for r in rows]})

async def submit_skill(request):
    core=request.app["community_core"]; uid=request["tg_user"]["id"]; data=await payload(request)
    try: cid=int(data.get("challenge_id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid challenge.")
    proof=str(data.get("proof","")).strip()
    if not proof or len(proof)>4000: raise web.HTTPBadRequest(text="Add your work or proof (max 4,000 characters).")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        if not await c.fetchval("SELECT 1 FROM community_skill_challenges WHERE challenge_id=$1 AND active=TRUE",cid):
          raise web.HTTPNotFound(text="Challenge is no longer available.")
        sid=await c.fetchval("""INSERT INTO community_skill_submissions(challenge_id,user_id,proof)
          VALUES($1,$2,$3) ON CONFLICT(challenge_id,user_id) DO NOTHING RETURNING submission_id""",cid,uid,proof)
    if not sid: raise web.HTTPConflict(text="You have already submitted this challenge.")
    return out({"ok":True,"message":"Submission sent for review."})

async def admin_create_daily(request):
    await request.app["community_require_admin"](request); data=await payload(request)
    title=" ".join(str(data.get("title","")).split())[:160]
    try: reward=int(data.get("reward_per_correct"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Reward must be a whole number.")
    qs=data.get("questions")
    if not title or not 1<=reward<=100000 or not isinstance(qs,list) or not 1<=len(qs)<=10:
      raise web.HTTPBadRequest(text="Enter a title, reward, and 1–10 questions.")
    clean=[]
    for q in qs:
      if not isinstance(q,dict): raise web.HTTPBadRequest(text="Invalid question.")
      prompt=" ".join(str(q.get("question","")).split()); opts=q.get("options"); ans=q.get("answer")
      if not prompt or len(prompt)>500 or not isinstance(opts,list) or not 2<=len(opts)<=6 or isinstance(ans,bool) or not isinstance(ans,int) or not 0<=ans<len(opts):
        raise web.HTTPBadRequest(text="Each question needs 2–6 options and a zero-based answer index.")
      opts=[" ".join(str(x).split())[:200] for x in opts]
      if any(not x for x in opts): raise web.HTTPBadRequest(text="Options cannot be empty.")
      clean.append({"question":prompt,"options":opts,"answer":ans,"explanation":str(q.get("explanation",""))[:500]})
    core=request.app["community_core"]
    async with core.db_pool.acquire() as c:
      qid=await c.fetchval("""INSERT INTO community_daily_quizzes(quiz_date,title,questions,reward_per_correct,created_by)
        VALUES((NOW() AT TIME ZONE 'UTC')::date,$1,$2::jsonb,$3,$4)
        ON CONFLICT(quiz_date) DO NOTHING RETURNING quiz_id""",title,json.dumps(clean),reward,request["tg_user"]["id"])
    if not qid: raise web.HTTPConflict(text="A daily quiz already exists for today (UTC).")
    return out({"ok":True,"id":qid})

async def admin_create_skill(request):
    await request.app["community_require_admin"](request); data=await payload(request)
    title=" ".join(str(data.get("title","")).split()); desc=str(data.get("description","")).strip()
    category=" ".join(str(data.get("category","General")).split())[:60] or "General"
    try: reward=int(data.get("reward_points"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Reward must be a whole number.")
    if not title or len(title)>160 or not desc or len(desc)>3000 or not 1<=reward<=100000:
      raise web.HTTPBadRequest(text="Enter a title, instructions, and reward from 1 to 100,000 points.")
    core=request.app["community_core"]
    async with core.db_pool.acquire() as c:
      cid=await c.fetchval("""INSERT INTO community_skill_challenges(title,description,category,reward_points,created_by)
        VALUES($1,$2,$3,$4,$5) RETURNING challenge_id""",title,desc,category,reward,request["tg_user"]["id"])
    return out({"ok":True,"id":cid})

async def admin_queue(request):
    await request.app["community_require_admin"](request); core=request.app["community_core"]
    async with core.db_pool.acquire() as c:
      subs=await c.fetch("""SELECT s.submission_id,s.user_id,s.proof,ch.title,ch.reward_points
        FROM community_skill_submissions s JOIN community_skill_challenges ch USING(challenge_id)
        WHERE s.status='pending' ORDER BY s.created_at LIMIT 100""")
      quizzes=await c.fetch("""SELECT quiz_id,quiz_date,title,reward_per_correct,jsonb_array_length(questions) question_count
        FROM community_daily_quizzes ORDER BY quiz_date DESC LIMIT 14""")
    return out({"submissions":[{"id":r["submission_id"],"user_id":r["user_id"],"proof":r["proof"],
      "title":r["title"],"reward_points":int(r["reward_points"])} for r in subs],
      "quizzes":[{"id":r["quiz_id"],"date":str(r["quiz_date"]),"title":r["title"],
      "reward_per_correct":int(r["reward_per_correct"]),"question_count":int(r["question_count"])} for r in quizzes]})

async def admin_review(request):
    await request.app["community_require_admin"](request); data=await payload(request)
    try: sid=int(data.get("id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid submission ID.")
    action=data.get("action")
    if action not in ("approve","reject"): raise web.HTTPBadRequest(text="Invalid action.")
    core=request.app["community_core"]
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        row=await c.fetchrow("""SELECT s.user_id,s.status,ch.reward_points FROM community_skill_submissions s
          JOIN community_skill_challenges ch USING(challenge_id) WHERE s.submission_id=$1 FOR UPDATE OF s""",sid)
        if not row or row["status"]!="pending": raise web.HTTPConflict(text="Submission not found or already reviewed.")
        status="approved" if action=="approve" else "rejected"
        await c.execute("UPDATE community_skill_submissions SET status=$1,reviewed_by=$2,reviewed_at=NOW() WHERE submission_id=$3",
          status,request["tg_user"]["id"],sid)
        if status=="approved":
          await core.apply_points(c,row["user_id"],int(row["reward_points"]),"skill_challenge","community_skill_submission",str(sid),f"skill_challenge:{sid}")
        await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'community_skill_submission',$3,$4::jsonb)",request["tg_user"]["id"],"community_skill_"+status,str(sid),json.dumps({"user_id":int(row["user_id"]),"points_awarded":int(row["reward_points"]) if status=="approved" else 0}))
    return out({"ok":True,"message":"Submission "+status+"."})

def register_routes(app,core,require_admin):
    # Daily Quiz and Skill Challenges were retired because they do not have a
    # dependable advertiser-funded revenue source. Keep only admin review
    # endpoints so already-submitted legacy work can be closed out.
    app["community_core"]=core; app["community_require_admin"]=require_admin
    app.router.add_get("/api/admin/community/queue",admin_queue)
    app.router.add_post("/api/admin/community/review",admin_review)
