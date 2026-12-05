"""EarnWave VIP giveaway system: Telegram-authenticated entries and auditable random draws."""
from datetime import datetime, timezone
from aiohttp import web


def _json(data, status=200):
    return web.json_response(data, status=status, dumps=lambda obj: __import__("json").dumps(
        obj, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else str(value)))


async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS giveaways(
          giveaway_id BIGSERIAL PRIMARY KEY,
          title TEXT NOT NULL,
          description TEXT NOT NULL DEFAULT '',
          prize_days INTEGER NOT NULL CHECK(prize_days BETWEEN 1 AND 3650),
          winner_count INTEGER NOT NULL CHECK(winner_count BETWEEN 1 AND 100),
          status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','ended','cancelled')),
          starts_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          ends_at TIMESTAMPTZ NOT NULL,
          created_by BIGINT NOT NULL,
          drawn_at TIMESTAMPTZ,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS giveaways_status_end_idx ON giveaways(status,ends_at);
        CREATE TABLE IF NOT EXISTS giveaway_entries(
          entry_id BIGSERIAL PRIMARY KEY,
          giveaway_id BIGINT NOT NULL REFERENCES giveaways(giveaway_id),
          user_id BIGINT NOT NULL REFERENCES users(user_id),
          joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          UNIQUE(giveaway_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS giveaway_winners(
          giveaway_id BIGINT NOT NULL REFERENCES giveaways(giveaway_id),
          user_id BIGINT NOT NULL REFERENCES users(user_id),
          position INTEGER NOT NULL,
          vip_days INTEGER NOT NULL,
          selected_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          PRIMARY KEY(giveaway_id,user_id),
          UNIQUE(giveaway_id,position)
        );
        """)


async def public_list(request, core):
    uid = int(request["tg_user"]["id"])
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""
          SELECT g.giveaway_id,g.title,g.description,g.prize_days,g.winner_count,
                 g.status,g.starts_at,g.ends_at,
                 COUNT(DISTINCT e.user_id)::int AS entries,
                 BOOL_OR(e.user_id=$1) AS joined
          FROM giveaways g LEFT JOIN giveaway_entries e ON e.giveaway_id=g.giveaway_id
          WHERE g.status IN ('active','ended')
          GROUP BY g.giveaway_id
          ORDER BY CASE WHEN g.status='active' AND g.starts_at<=NOW() AND g.ends_at>NOW() THEN 0 ELSE 1 END,
                   g.created_at DESC LIMIT 20
        """, uid)
        winners = await c.fetch("""
          SELECT w.giveaway_id,w.user_id,w.position,w.vip_days
          FROM giveaway_winners w JOIN giveaways g USING(giveaway_id)
          WHERE g.status='ended' ORDER BY w.position
        """)
    winner_map = {}
    for w in winners:
        winner_map.setdefault(int(w["giveaway_id"]), []).append({
            "user_id": int(w["user_id"]), "position": int(w["position"]),
            "vip_days": int(w["vip_days"])
        })
    now = datetime.now(timezone.utc)
    return _json({"giveaways": [{
        "id": int(r["giveaway_id"]), "title": r["title"], "description": r["description"],
        "prize_days": int(r["prize_days"]), "winner_count": int(r["winner_count"]),
        "status": r["status"], "starts_at": r["starts_at"], "ends_at": r["ends_at"],
        "entries": int(r["entries"]), "joined": bool(r["joined"]),
        "can_join": r["status"] == "active" and r["starts_at"] <= now < r["ends_at"],
        "winners": winner_map.get(int(r["giveaway_id"]), [])
    } for r in rows]})


async def join(request, core):
    uid = int(request["tg_user"]["id"])
    try:
        gid = int(request.match_info["giveaway_id"])
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid giveaway.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            g = await c.fetchrow(
                "SELECT giveaway_id,status,starts_at,ends_at FROM giveaways WHERE giveaway_id=$1 FOR UPDATE", gid)
            if not g or g["status"] != "active":
                raise web.HTTPConflict(text="This giveaway is not active.")
            now = datetime.now(timezone.utc)
            if not (g["starts_at"] <= now < g["ends_at"]):
                raise web.HTTPConflict(text="This giveaway is not accepting entries now.")
            inserted = await c.fetchval("""
              INSERT INTO giveaway_entries(giveaway_id,user_id) VALUES($1,$2)
              ON CONFLICT(giveaway_id,user_id) DO NOTHING RETURNING entry_id
            """, gid, uid)
            count = int(await c.fetchval(
                "SELECT COUNT(*) FROM giveaway_entries WHERE giveaway_id=$1", gid))
    return _json({"ok": True, "joined": True, "already_joined": not bool(inserted),
                  "entries": count, "message": "Your entry is confirmed." if inserted else "You already joined."})


async def admin_list(request, core, require_admin):
    await require_admin(request)
    async with core.db_pool.acquire() as c:
        rows = await c.fetch("""
          SELECT g.giveaway_id,g.title,g.description,g.prize_days,g.winner_count,g.status,
                 g.starts_at,g.ends_at,g.created_at,COUNT(e.entry_id)::int AS entries
          FROM giveaways g LEFT JOIN giveaway_entries e ON e.giveaway_id=g.giveaway_id
          GROUP BY g.giveaway_id ORDER BY g.created_at DESC LIMIT 100
        """)
        winners = await c.fetch("""
          SELECT giveaway_id,user_id,position,vip_days FROM giveaway_winners ORDER BY giveaway_id DESC,position
        """)
    win_map = {}
    for w in winners:
        win_map.setdefault(int(w["giveaway_id"]), []).append({
            "user_id": int(w["user_id"]), "position": int(w["position"]), "vip_days": int(w["vip_days"])})
    return _json({"items": [{
        "id": int(r["giveaway_id"]), "title": r["title"], "description": r["description"],
        "prize_days": int(r["prize_days"]), "winner_count": int(r["winner_count"]),
        "status": r["status"], "starts_at": r["starts_at"], "ends_at": r["ends_at"],
        "entries": int(r["entries"]), "winners": win_map.get(int(r["giveaway_id"]), [])
    } for r in rows]})


async def admin_create(request, core, require_admin):
    admin_id = await require_admin(request)
    try:
        data = await request.json()
        title = str(data.get("title", "")).strip()[:120]
        description = str(data.get("description", "")).strip()[:1000]
        days = int(data.get("prize_days", 365))
        winners = int(data.get("winner_count", 1))
        end_text = str(data.get("ends_at", "")).strip()
        ends_at = datetime.fromisoformat(end_text.replace("Z", "+00:00"))
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=timezone.utc)
        if not title or not (1 <= days <= 3650) or not (1 <= winners <= 100):
            raise ValueError
        if ends_at <= datetime.now(timezone.utc):
            raise ValueError
    except Exception:
        raise web.HTTPBadRequest(text="Enter a title, future end date, 1–3650 VIP days and 1–100 winners.")
    async with core.db_pool.acquire() as c:
        gid = await c.fetchval("""
          INSERT INTO giveaways(title,description,prize_days,winner_count,ends_at,created_by)
          VALUES($1,$2,$3,$4,$5,$6) RETURNING giveaway_id
        """, title, description, days, winners, ends_at, admin_id)
    return _json({"ok": True, "id": int(gid)})


async def admin_close(request, core, require_admin):
    await require_admin(request)
    try:
        gid = int(request.match_info["giveaway_id"])
        data = await request.json()
        action = str(data.get("action", "")).strip().lower()
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid giveaway action.")
    if action not in ("end", "cancel"):
        raise web.HTTPBadRequest(text="Choose end or cancel.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            g = await c.fetchrow(
                "SELECT giveaway_id,status FROM giveaways WHERE giveaway_id=$1 FOR UPDATE", gid)
            if not g or g["status"] != "active":
                raise web.HTTPConflict(text="Only an active giveaway can be closed.")
            if action == "end":
                await c.execute(
                    "UPDATE giveaways SET ends_at=NOW() WHERE giveaway_id=$1 AND status='active'", gid)
                message = "Giveaway ended. Entries are closed; you can now draw winners."
            else:
                await c.execute(
                    "UPDATE giveaways SET status='cancelled',ends_at=NOW() WHERE giveaway_id=$1 AND status='active'", gid)
                message = "Giveaway cancelled. No winners were selected and no VIP was granted."
    return _json({"ok": True, "status": "ended" if action == "end" else "cancelled", "message": message})


async def admin_draw(request, core, require_admin, grant_vip):
    admin_id = await require_admin(request)
    try:
        gid = int(request.match_info["giveaway_id"])
    except (ValueError, TypeError):
        raise web.HTTPBadRequest(text="Invalid giveaway.")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            g = await c.fetchrow("SELECT * FROM giveaways WHERE giveaway_id=$1 FOR UPDATE", gid)
            if not g or g["status"] != "active":
                raise web.HTTPConflict(text="Giveaway is not active or was already drawn.")
            # Admin-triggered draws may happen before the scheduled end time.
            # The locked row prevents concurrent draws and the status transition is one-way.
            entries = await c.fetch("""
              SELECT e.user_id FROM giveaway_entries e
              JOIN users u ON u.user_id=e.user_id
              WHERE e.giveaway_id=$1 AND u.is_banned=FALSE
              ORDER BY RANDOM() LIMIT $2
            """, gid, int(g["winner_count"]))
            if not entries:
                raise web.HTTPConflict(text="No eligible participants are available to win.")
            selected = []
            for index, entry in enumerate(entries, start=1):
                user_id = int(entry["user_id"])
                await grant_vip(c, user_id, "vip_experience", int(g["prize_days"]), admin_id)
                await c.execute("""
                  INSERT INTO giveaway_winners(giveaway_id,user_id,position,vip_days)
                  VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING
                """, gid, user_id, index, int(g["prize_days"]))
                selected.append({"user_id": user_id, "position": index, "vip_days": int(g["prize_days"])})
            await c.execute("UPDATE giveaways SET status='ended',ends_at=NOW(),drawn_at=NOW() WHERE giveaway_id=$1", gid)
    for winner in selected:
        try:
            await core.bot.send_message(winner["user_id"],
                f"🎉 Congratulations! You won the EarnWave Giveaway and received {winner['vip_days']} days of VIP.")
        except Exception:
            pass
    return _json({"ok": True, "winners": selected, "message": "Draw completed and VIP granted."})


def register_routes(app, core, require_admin, grant_vip):
    app.router.add_get("/api/giveaways", lambda r: public_list(r, core))
    app.router.add_post("/api/giveaways/{giveaway_id}/join", lambda r: join(r, core))
    app.router.add_get("/api/admin/giveaways", lambda r: admin_list(r, core, require_admin))
    app.router.add_post("/api/admin/giveaways", lambda r: admin_create(r, core, require_admin))
    app.router.add_post("/api/admin/giveaways/{giveaway_id}/close", lambda r: admin_close(r, core, require_admin))
    app.router.add_post("/api/admin/giveaways/{giveaway_id}/draw", lambda r: admin_draw(r, core, require_admin, grant_vip))
