import json
"""Official EarnWave-owned social/community tasks with fixed, server-side rewards."""
from aiohttp import web
import re
from urllib.parse import urlparse


def out(data, status=200):
    return web.json_response(data, status=status)


async def body(request):
    try:
        value = await request.json()
        if isinstance(value, dict):
            return value
    except Exception:
        pass
    raise web.HTTPBadRequest(text="Invalid JSON body")


async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS official_tasks(
          task_id BIGSERIAL PRIMARY KEY,
          title TEXT NOT NULL,
          description TEXT NOT NULL DEFAULT '',
          platform TEXT NOT NULL CHECK(platform IN ('telegram','x','other')),
          task_type TEXT NOT NULL CHECK(task_type IN ('telegram_channel','telegram_group','social_follow')),
          destination_url TEXT NOT NULL,
          destination_chat_id TEXT NOT NULL DEFAULT '',
          reward_points INTEGER NOT NULL DEFAULT 10 CHECK(reward_points=10),
          active BOOLEAN NOT NULL DEFAULT TRUE,
          created_by BIGINT NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS official_task_completions(
          completion_id BIGSERIAL PRIMARY KEY,
          task_id BIGINT NOT NULL REFERENCES official_tasks(task_id),
          user_id BIGINT NOT NULL REFERENCES users(user_id),
          status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
          proof TEXT NOT NULL DEFAULT '',
          reviewed_by BIGINT,
          reviewed_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(task_id,user_id));
        CREATE INDEX IF NOT EXISTS official_task_review_queue
          ON official_task_completions(status,created_at DESC);
        """)


async def list_tasks(request):
    uid = request["tg_user"]["id"]
    core = request.app["official_tasks_core"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""
          SELECT t.task_id,t.title,t.description,t.platform,t.task_type,t.destination_url,
                 t.reward_points,t.active,x.status AS my_status
          FROM official_tasks t
          LEFT JOIN official_task_completions x
            ON x.task_id=t.task_id AND x.user_id=$1
          WHERE t.active=TRUE
          ORDER BY t.task_id
        """, uid)
    return out({"tasks":[
        {"id":int(r["task_id"]),"title":r["title"],"description":r["description"],
         "platform":r["platform"],"task_type":r["task_type"],"url":r["destination_url"],
         "reward_points":10,"status":r["my_status"]}
        for r in rows
    ]})


async def verify_telegram_task(request):
    uid = request["tg_user"]["id"]
    core = request.app["official_tasks_core"]
    try:
        task_id = int(request.match_info["task_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Invalid official task.")
    async with core.db_pool.acquire() as c:
        task = await c.fetchrow("""
          SELECT task_id,task_type,destination_chat_id,active
          FROM official_tasks WHERE task_id=$1
        """, task_id)
    if not task or not task["active"]:
        raise web.HTTPNotFound(text="Official task is unavailable.")
    if task["task_type"] not in ("telegram_channel","telegram_group") or not task["destination_chat_id"]:
        raise web.HTTPBadRequest(text="This task uses proof submission, not Telegram membership verification.")
    try:
        chat = await core.bot.get_chat(task["destination_chat_id"])
        expected = "channel" if task["task_type"] == "telegram_channel" else "supergroup"
        if str(getattr(chat.type, "value", chat.type)) not in (expected, "group" if expected == "supergroup" else expected):
            raise web.HTTPBadRequest(text="The configured Telegram destination has the wrong chat type.")
        member = await core.bot.get_chat_member(chat_id=task["destination_chat_id"], user_id=uid)
        status = str(getattr(member.status, "value", member.status))
        is_member = status in ("member","administrator","creator") or (
            status == "restricted" and bool(getattr(member,"is_member",False))
        )
    except web.HTTPException:
        raise
    except Exception:
        raise web.HTTPBadRequest(text="Membership could not be verified. Check that the EarnWave bot can access this channel or group.")
    if not is_member:
        raise web.HTTPForbidden(text="Join the official destination first, then verify again.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            current = await c.fetchrow(
                "SELECT active FROM official_tasks WHERE task_id=$1 FOR UPDATE", task_id)
            if not current or not current["active"]:
                raise web.HTTPNotFound(text="Official task is no longer available.")
            inserted = await c.fetchrow("""
              INSERT INTO official_task_completions(task_id,user_id,status,proof,reviewed_at)
              VALUES($1,$2,'approved','telegram_membership_verified',NOW())
              ON CONFLICT(task_id,user_id) DO NOTHING
              RETURNING completion_id
            """, task_id, uid)
            if not inserted:
                existing = await c.fetchrow(
                    "SELECT status FROM official_task_completions WHERE task_id=$1 AND user_id=$2",
                    task_id, uid)
                return out({"ok":True,"already_completed":True,"status":existing["status"] if existing else "pending"})
            await core.apply_points(
                c, uid, 10, "official_task", "official_task",
                str(task_id), f"official_task:{task_id}:{uid}")
            await c.execute("""INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
                VALUES($1,'reward','Official task completed','10 Points were added for completing an official EarnWave task.',$2)
                ON CONFLICT(dedupe_key) DO NOTHING""",uid,f"official-task:{task_id}:{uid}:approved")
    return out({"ok":True,"already_completed":False,"reward_points":10,"message":"Official task verified. 10 Points added."})


async def submit_social_proof(request):
    uid = request["tg_user"]["id"]
    core = request.app["official_tasks_core"]
    data = await body(request)
    try:
        task_id = int(request.match_info["task_id"])
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="Invalid official task.")
    proof = " ".join(str(data.get("proof","")).split())
    if not proof or len(proof) > 2000:
        raise web.HTTPBadRequest(text="Add a short proof or public profile link (max 2,000 characters).")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            task = await c.fetchrow(
                "SELECT active,task_type FROM official_tasks WHERE task_id=$1 FOR UPDATE", task_id)
            if not task or not task["active"]:
                raise web.HTTPNotFound(text="Official task is unavailable.")
            if task["task_type"] != "social_follow":
                raise web.HTTPBadRequest(text="This task is verified automatically through Telegram.")
            row = await c.fetchrow("""
              INSERT INTO official_task_completions(task_id,user_id,status,proof)
              VALUES($1,$2,'pending',$3)
              ON CONFLICT(task_id,user_id) DO UPDATE SET
                status='pending',proof=EXCLUDED.proof,reviewed_by=NULL,reviewed_at=NULL,created_at=NOW()
              WHERE official_task_completions.status='rejected'
              RETURNING completion_id
            """, task_id, uid, proof)
            if not row:
                raise web.HTTPConflict(text="You have already submitted this official task.")
    return out({"ok":True,"message":"Proof submitted for review."})


async def admin_list(request):
    await request.app["official_tasks_require_admin"](request)
    core = request.app["official_tasks_core"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""
          SELECT task_id,title,description,platform,task_type,destination_url,
                 destination_chat_id,active
          FROM official_tasks ORDER BY task_id DESC
        """)
    return out({"items":[
        {"id":int(r["task_id"]),"title":r["title"],"description":r["description"],
         "platform":r["platform"],"task_type":r["task_type"],"url":r["destination_url"],
         "chat_id":r["destination_chat_id"],"active":bool(r["active"])}
        for r in rows
    ]})


async def admin_create(request):
    await request.app["official_tasks_require_admin"](request)
    core = request.app["official_tasks_core"]
    data = await body(request)
    title = " ".join(str(data.get("title","")).split())
    description = " ".join(str(data.get("description","")).split())[:500]
    platform = str(data.get("platform","")).strip().lower()
    task_type = str(data.get("task_type","")).strip().lower()
    url = str(data.get("destination_url","")).strip()
    chat_id = " ".join(str(data.get("destination_chat_id","")).split())[:120]
    if not title or len(title)>120 or not url.startswith("https://") or len(url)>500:
        raise web.HTTPBadRequest(text="Enter a title and a valid HTTPS destination link.")
    if platform not in ("telegram","x","other"):
        raise web.HTTPBadRequest(text="Choose Telegram, X, or another social platform.")
    if task_type not in ("telegram_channel","telegram_group","social_follow"):
        raise web.HTTPBadRequest(text="Choose a supported official task type.")
    if task_type in ("telegram_channel","telegram_group"):
        if platform != "telegram" or not chat_id:
            raise web.HTTPBadRequest(text="Telegram channel/group tasks need a Telegram chat username or ID.")
        if not re.fullmatch(r"(?:@[A-Za-z0-9_]{5,}|-?\d{5,})", chat_id):
            raise web.HTTPBadRequest(text="Use a public @channel username or numeric Telegram chat ID.")
        parsed=urlparse(url)
        if parsed.scheme!="https" or parsed.netloc.lower() not in ("t.me","www.t.me") or not parsed.path.startswith("/"):
            raise web.HTTPBadRequest(text="Telegram task links must use https://t.me/...")
    elif platform == "telegram":
        raise web.HTTPBadRequest(text="Use Telegram channel/group verification for Telegram tasks.")
    async with core.db_pool.acquire() as c:
        task_id = await c.fetchval("""
          INSERT INTO official_tasks(title,description,platform,task_type,destination_url,destination_chat_id,created_by)
          VALUES($1,$2,$3,$4,$5,$6,$7) RETURNING task_id
        """, title, description, platform, task_type, url, chat_id, request["tg_user"]["id"])
    return out({"ok":True,"id":int(task_id),"message":"Official task published with a fixed 10-point reward."})


async def admin_disable(request):
    await request.app["official_tasks_require_admin"](request)
    core = request.app["official_tasks_core"]
    try:
        task_id = int(request.match_info["task_id"])
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Invalid official task.")
    async with core.db_pool.acquire() as c:
        row = await c.fetchrow(
            "UPDATE official_tasks SET active=FALSE WHERE task_id=$1 RETURNING task_id", task_id)
    if not row:
        raise web.HTTPNotFound(text="Official task not found.")
    return out({"ok":True})


async def admin_queue(request):
    await request.app["official_tasks_require_admin"](request)
    core = request.app["official_tasks_core"]
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""
          SELECT x.completion_id,x.task_id,x.user_id,x.proof,t.title
          FROM official_task_completions x JOIN official_tasks t USING(task_id)
          WHERE x.status='pending' ORDER BY x.created_at LIMIT 100
        """)
    return out({"items":[
        {"id":int(r["completion_id"]),"task_id":int(r["task_id"]),
         "user_id":int(r["user_id"]),"proof":r["proof"],"title":r["title"]}
        for r in rows
    ]})


async def admin_review(request):
    await request.app["official_tasks_require_admin"](request)
    core = request.app["official_tasks_core"]
    data = await body(request)
    try:
        completion_id = int(data.get("id"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Invalid submission.")
    action = str(data.get("action","")).lower()
    if action not in ("approve","reject"):
        raise web.HTTPBadRequest(text="Choose approve or reject.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("""
              SELECT x.task_id,x.user_id,x.status
              FROM official_task_completions x
              WHERE x.completion_id=$1 FOR UPDATE
            """, completion_id)
            if not row or row["status"] != "pending":
                raise web.HTTPConflict(text="Submission not found or already reviewed.")
            status = "approved" if action == "approve" else "rejected"
            await c.execute("""
              UPDATE official_task_completions SET status=$1,reviewed_by=$2,reviewed_at=NOW()
              WHERE completion_id=$3
            """, status, request["tg_user"]["id"], completion_id)
            if action == "approve":
                await core.apply_points(
                    c, row["user_id"], 10, "official_task", "official_task",
                    str(row["task_id"]), f"official_task:{row['task_id']}:{row['user_id']}")
                await c.execute("""INSERT INTO user_notifications(user_id,kind,title,message,dedupe_key)
                    VALUES($1,'reward','Official task approved','Your official EarnWave task was approved. 10 Points were added.',$2)
                    ON CONFLICT(dedupe_key) DO NOTHING""",row["user_id"],
                    f"official-task:{row['task_id']}:{row['user_id']}:approved")
            await c.execute("INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail) VALUES($1,$2,'official_task_completion',$3,$4::jsonb)",request["tg_user"]["id"],"official_task_"+status,str(completion_id),json.dumps({"user_id":int(row["user_id"]),"task_id":int(row["task_id"]),"points_awarded":10 if action=="approve" else 0}))
    return out({"ok":True,"message":"Official task "+status+"."})


def register_routes(app, core, require_admin):
    app["official_tasks_core"] = core
    app["official_tasks_require_admin"] = require_admin
    app.router.add_get("/api/official-tasks", list_tasks)
    app.router.add_post("/api/official-tasks/{task_id}/verify", verify_telegram_task)
    app.router.add_post("/api/official-tasks/{task_id}/submit", submit_social_proof)
    app.router.add_get("/api/admin/official-tasks", admin_list)
    app.router.add_post("/api/admin/official-tasks", admin_create)
    app.router.add_post("/api/admin/official-tasks/{task_id}/disable", admin_disable)
    app.router.add_get("/api/admin/official-tasks/queue", admin_queue)
    app.router.add_post("/api/admin/official-tasks/review", admin_review)
