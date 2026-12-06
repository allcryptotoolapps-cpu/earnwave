"""Public profiles and reward-backed achievements for EarnWave."""
import json
import re
from aiohttp import web

AVATAR_STYLES = {"obsidian", "aurora", "jade", "crimson", "gold", "violet", "ocean", "graphite"}
PROFILE_THEMES = {"obsidian", "imperial", "jade", "aurora", "crimson", "celestial", "glacier"}
VIP_FRAMES = {"none", "halo", "filigree", "crown", "monolith"}
ACHIEVEMENT_CATEGORIES = {"tasks", "referrals", "campaigns", "points"}

def out(data, status=200):
    return web.json_response(data, status=status)

async def read_json(request):
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Invalid JSON body")
    return data

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS user_public_profiles(
          user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
          public_key UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
          display_name TEXT NOT NULL DEFAULT 'EarnWave Member',
          avatar_style TEXT NOT NULL DEFAULT 'obsidian',
          profile_theme TEXT NOT NULL DEFAULT 'obsidian',
          avatar_frame TEXT NOT NULL DEFAULT 'none',
          is_public BOOLEAN NOT NULL DEFAULT FALSE,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        ALTER TABLE user_public_profiles ALTER COLUMN is_public SET DEFAULT FALSE;
        CREATE INDEX IF NOT EXISTS user_public_profiles_key_idx ON user_public_profiles(public_key);
        INSERT INTO user_public_profiles(user_id)
          SELECT user_id FROM users ON CONFLICT(user_id) DO NOTHING;
        CREATE TABLE IF NOT EXISTS public_profile_migrations(
          migration_key TEXT PRIMARY KEY,
          applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """)
        async with c.transaction():
            privacy_migration = await c.fetchval("""
              INSERT INTO public_profile_migrations(migration_key)
              VALUES('public_profiles_default_private_v1')
              ON CONFLICT(migration_key) DO NOTHING
              RETURNING migration_key
            """)
            if privacy_migration:
                await c.execute("UPDATE user_public_profiles SET is_public=FALSE")
        await c.execute("""
        CREATE TABLE IF NOT EXISTS achievement_definitions(
          achievement_code TEXT PRIMARY KEY,
          title TEXT NOT NULL,
          description TEXT NOT NULL,
          category TEXT NOT NULL CHECK(category IN ('tasks','referrals','campaigns','points')),
          target BIGINT NOT NULL CHECK(target>0),
          reward_points BIGINT NOT NULL CHECK(reward_points>0 AND reward_points<=100000),
          is_active BOOLEAN NOT NULL DEFAULT TRUE,
          sort_order INTEGER NOT NULL DEFAULT 100,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE TABLE IF NOT EXISTS achievement_claims(
          claim_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
          achievement_code TEXT NOT NULL REFERENCES achievement_definitions(achievement_code),
          reward_points BIGINT NOT NULL CHECK(reward_points>0),
          claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(user_id,achievement_code)
        );
        CREATE INDEX IF NOT EXISTS achievement_claims_user_idx
          ON achievement_claims(user_id,claimed_at DESC);
        """)
        seeds = [
          ("first_task","First Steps","Complete your first approved task","tasks",1,10,10),
          ("task_ten","Task Regular","Complete 10 approved tasks","tasks",10,25,20),
          ("task_hundred","Task Master","Complete 100 approved tasks","tasks",100,150,30),
          ("first_referral","Connector","Invite a friend who completes a qualifying activity","referrals",1,10,40),
          ("referral_ten","Community Builder","Invite 10 friends who complete qualifying activity","referrals",10,100,50),
          ("first_campaign","Campaign Explorer","Complete your first verified campaign","campaigns",1,10,60),
          ("campaign_ten","Campaign Regular","Complete 10 verified campaigns","campaigns",10,50,70),
          ("earned_10000","Ten Thousand","Earn 10,000 eligible points","points",10000,100,80),
        ]
        for row in seeds:
            await c.execute("""INSERT INTO achievement_definitions
              (achievement_code,title,description,category,target,reward_points,sort_order)
              VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(achievement_code) DO NOTHING""", *row)

async def _stats(conn, uid):
    tasks = int(await conn.fetchval(
      "SELECT COUNT(*) FROM submissions WHERE user_id=$1 AND status='approved'",uid) or 0)
    tasks += int(await conn.fetchval(
      "SELECT COUNT(*) FROM official_task_completions WHERE user_id=$1 AND status='approved'",uid) or 0)
    referrals = int(await conn.fetchval("""SELECT COUNT(*) FROM users referred
      WHERE referred.referred_by=$1 AND EXISTS(
        SELECT 1 FROM points_ledger pl WHERE pl.user_id=referred.user_id AND pl.delta>0
        AND pl.reason=ANY(ARRAY['task','campaign','ad_monetag','ad_adsun','daily_checkin','official_task']::text[])
      )""",uid) or 0)
    campaigns = int(await conn.fetchval("""
      SELECT
        (SELECT COUNT(*) FROM campaign_joins WHERE user_id=$1 AND status='approved')
        +
        (SELECT COUNT(*) FROM discovery_campaign_submissions WHERE user_id=$1 AND status='approved')
      """,uid) or 0)
    points = int(await conn.fetchval("""SELECT COALESCE(SUM(delta),0) FROM points_ledger
      WHERE user_id=$1 AND delta>0 AND reason=ANY($2::text[])""",uid,
      ["task","campaign","referral","ad_monetag","ad_adsun","daily_checkin","daily_mission_bonus",
       "daily_knowledge","skill_challenge","community_job","sponsor_challenge","community_contribution","official_task"]) or 0)
    return {"tasks":tasks,"referrals":referrals,"campaigns":campaigns,"points":points}

async def achievements(request):
    core=request.app["public_profile_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
      stats=await _stats(c,uid)
      rows=await c.fetch("""SELECT d.achievement_code,d.title,d.description,d.category,d.target,
        d.reward_points,d.is_active,cl.claim_id,cl.claimed_at
        FROM achievement_definitions d LEFT JOIN achievement_claims cl
        ON cl.achievement_code=d.achievement_code AND cl.user_id=$1
        WHERE d.is_active=TRUE ORDER BY d.sort_order,d.achievement_code""",uid)
    items=[]
    for r in rows:
      progress=min(int(stats[r["category"]]),int(r["target"]))
      unlocked=int(stats[r["category"]])>=int(r["target"])
      claimed=bool(r["claim_id"])
      items.append({"code":r["achievement_code"],"title":r["title"],"description":r["description"],
        "progress":progress,"target":int(r["target"]),"reward_points":int(r["reward_points"]),
        "unlocked":unlocked,"claimed":claimed,"claimable":unlocked and not claimed})
    return out({"items":items,"unlocked":sum(x["unlocked"] for x in items),
      "claimed":sum(x["claimed"] for x in items),"total":len(items)})

async def claim_achievement(request):
    core=request.app["public_profile_core"]; uid=request["tg_user"]["id"]; data=await read_json(request)
    code=str(data.get("code","")).strip()
    if not re.fullmatch(r"[a-z0-9_]{2,64}",code):
      raise web.HTTPBadRequest(text="Invalid achievement.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        definition=await c.fetchrow("""SELECT achievement_code,category,target,reward_points
          FROM achievement_definitions WHERE achievement_code=$1 AND is_active=TRUE FOR UPDATE""",code)
        if not definition: raise web.HTTPNotFound(text="Achievement not found.")
        stats=await _stats(c,uid)
        if int(stats[definition["category"]])<int(definition["target"]):
          raise web.HTTPForbidden(text="Achievement requirements are not complete yet.")
        claim=await c.fetchrow("""INSERT INTO achievement_claims(user_id,achievement_code,reward_points)
          VALUES($1,$2,$3) ON CONFLICT(user_id,achievement_code) DO NOTHING RETURNING claim_id""",
          uid,code,int(definition["reward_points"]))
        if not claim: raise web.HTTPConflict(text="This achievement reward has already been claimed.")
        await core.apply_points(c,uid,int(definition["reward_points"]),"achievement",
          "achievement",code,"achievement:"+str(uid)+":"+code)
    return out({"ok":True,"reward_points":int(definition["reward_points"]),
      "message":"Achievement reward added to your Points balance."})

async def profile_me(request):
    core=request.app["public_profile_core"]; uid=request["tg_user"]["id"]
    async with core.db_pool.acquire() as c:
      row=await c.fetchrow("""SELECT public_key,display_name,avatar_style,profile_theme,avatar_frame,is_public
        FROM user_public_profiles WHERE user_id=$1""",uid)
      if not row:
        row=await c.fetchrow("""INSERT INTO user_public_profiles(user_id) VALUES($1)
          RETURNING public_key,display_name,avatar_style,profile_theme,avatar_frame,is_public""",uid)
      vip=bool(await c.fetchval("""SELECT EXISTS(SELECT 1 FROM vip_memberships
        WHERE user_id=$1 AND status='active' AND expires_at>NOW())
        OR EXISTS(SELECT 1 FROM vip_test_access WHERE user_id=$1 AND expires_at>NOW())""",uid))
    return out({"public_key":str(row["public_key"]),"display_name":row["display_name"],
      "avatar_style":row["avatar_style"],"profile_theme":row["profile_theme"],
      "avatar_frame":row["avatar_frame"] if vip else "none","is_public":bool(row["is_public"]),
      "vip_active":vip})

async def save_profile(request):
    core=request.app["public_profile_core"]; uid=request["tg_user"]["id"]; data=await read_json(request)
    name=" ".join(str(data.get("display_name","")).split())
    if not 2<=len(name)<=24: raise web.HTTPBadRequest(text="Display name must be 2–24 characters.")
    avatar=str(data.get("avatar_style","obsidian")).lower()
    theme=str(data.get("profile_theme","obsidian")).lower()
    frame=str(data.get("avatar_frame","none")).lower()
    public=data.get("is_public",False)
    if avatar not in AVATAR_STYLES or theme not in PROFILE_THEMES or frame not in VIP_FRAMES or not isinstance(public,bool):
      raise web.HTTPBadRequest(text="Choose a supported profile design.")
    async with core.db_pool.acquire() as c:
      vip=bool(await c.fetchval("""SELECT EXISTS(SELECT 1 FROM vip_memberships
        WHERE user_id=$1 AND status='active' AND expires_at>NOW())
        OR EXISTS(SELECT 1 FROM vip_test_access WHERE user_id=$1 AND expires_at>NOW())""",uid))
      premium_theme=theme in {"aurora","crimson","celestial","glacier"}
      if not vip and (premium_theme or frame!="none"):
        raise web.HTTPForbidden(text="Premium profile themes and frames require active VIP.")
      await c.execute("""INSERT INTO user_public_profiles(user_id,display_name,avatar_style,profile_theme,avatar_frame,is_public)
        VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(user_id) DO UPDATE SET
        display_name=EXCLUDED.display_name,avatar_style=EXCLUDED.avatar_style,
        profile_theme=EXCLUDED.profile_theme,avatar_frame=EXCLUDED.avatar_frame,
        is_public=EXCLUDED.is_public,updated_at=NOW()""",
        uid,name,avatar,theme,frame if vip else "none",public)
    return await profile_me(request)

async def public_profile(request):
    core=request.app["public_profile_core"]
    key=request.match_info.get("public_key","")
    try:
      import uuid
      key=str(uuid.UUID(key))
    except Exception: raise web.HTTPNotFound(text="Profile not found.")
    async with core.db_pool.acquire() as c:
      row=await c.fetchrow("""SELECT p.user_id,p.display_name,p.avatar_style,p.profile_theme,p.avatar_frame,
        p.public_key,u.created_at,
        EXISTS(SELECT 1 FROM vip_memberships m WHERE m.user_id=p.user_id
          AND m.status='active' AND m.expires_at>NOW())
        OR EXISTS(SELECT 1 FROM vip_test_access t WHERE t.user_id=p.user_id AND t.expires_at>NOW()) AS vip
        FROM user_public_profiles p JOIN users u ON u.user_id=p.user_id
        WHERE p.public_key=$1 AND p.is_public=TRUE AND u.is_banned=FALSE""",key)
      if not row: raise web.HTTPNotFound(text="This profile is private or unavailable.")
      stats=await _stats(c,int(row["user_id"]))
      rank=await c.fetchval("""SELECT ranked.rank FROM (
        SELECT user_id,RANK() OVER(ORDER BY points DESC) rank FROM users WHERE is_banned=FALSE
      ) ranked WHERE ranked.user_id=$1""",int(row["user_id"]))
    return out({"display_name":row["display_name"],"avatar_style":row["avatar_style"],
      "profile_theme":row["profile_theme"],"avatar_frame":row["avatar_frame"] if row["vip"] else "none",
      "vip":bool(row["vip"]),"joined_at":row["created_at"].date().isoformat() if row["created_at"] else None,
      "rank":int(rank) if rank else None,"stats":{"tasks":stats["tasks"],"campaigns":stats["campaigns"],
      "referrals":stats["referrals"],"earned_points":stats["points"]}})

async def admin_achievements(request):
    await request.app["public_profile_require_admin"](request)
    core=request.app["public_profile_core"]
    async with core.db_pool.acquire() as c:
      rows=await c.fetch("""SELECT achievement_code,title,description,category,target,reward_points,is_active
        FROM achievement_definitions ORDER BY sort_order,achievement_code""")
    return out({"items":[dict(r) for r in rows]})

async def admin_save_achievement(request):
    await request.app["public_profile_require_admin"](request)
    core=request.app["public_profile_core"]; data=await read_json(request)
    code=str(data.get("code","")).strip()
    title=" ".join(str(data.get("title","")).split())[:80]
    description=" ".join(str(data.get("description","")).split())[:240]
    category=str(data.get("category",""))
    try: target=int(data.get("target")); reward=int(data.get("reward_points"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Target and reward must be whole numbers.")
    active=data.get("is_active",True)
    if not re.fullmatch(r"[a-z0-9_]{2,64}",code) or not title or not description or category not in ACHIEVEMENT_CATEGORIES or not 1<=target<=1000000000 or not 1<=reward<=100000 or not isinstance(active,bool):
      raise web.HTTPBadRequest(text="Invalid achievement settings.")
    async with core.db_pool.acquire() as c:
      await c.execute("""INSERT INTO achievement_definitions
        (achievement_code,title,description,category,target,reward_points,is_active)
        VALUES($1,$2,$3,$4,$5,$6,$7) ON CONFLICT(achievement_code) DO UPDATE SET
        title=EXCLUDED.title,description=EXCLUDED.description,category=EXCLUDED.category,
        target=EXCLUDED.target,reward_points=EXCLUDED.reward_points,is_active=EXCLUDED.is_active,
        updated_at=NOW()""",code,title,description,category,target,reward,active)
    return out({"ok":True})

def register_routes(app,core,require_admin):
    app["public_profile_core"]=core
    app["public_profile_require_admin"]=require_admin
    app.router.add_get("/api/reward-achievements",achievements)
    app.router.add_post("/api/reward-achievements/claim",claim_achievement)
    app.router.add_get("/api/profile/me",profile_me)
    app.router.add_post("/api/profile/me",save_profile)
    app.router.add_get("/api/public-profile/{public_key}",public_profile)
    app.router.add_get("/api/admin/achievements",admin_achievements)
    app.router.add_post("/api/admin/achievements",admin_save_achievement)
