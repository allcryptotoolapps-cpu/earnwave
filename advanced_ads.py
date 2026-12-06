"""Admin-configurable rewarded-ad limits and provider controls."""
from aiohttp import web
import os
import json

ALLOWED_EXCLUSIONS = {"adult","sexual","gambling","betting","casino","alcohol","nicotine","drugs","weapons","scam","extremism","self_harm","counterfeit","unsafe_supplements","predatory_loans","illegal_services"}
DEFAULT_EXCLUSIONS = sorted(ALLOWED_EXCLUSIONS)

DEFAULTS = {
    "ads_daily_cap": 20,
    "ads_monetag_reward_points": 10,
    "ads_adsun_reward_points": 10,
    "ads_monetag_enabled": 0,
    "ads_adsun_enabled": 0,
}

async def get_setting(conn, key, default=None):
    value = await conn.fetchval("SELECT value FROM settings WHERE key=$1", key)
    return default if value is None else value

async def get_int_setting(conn, key, default):
    try:
        return int(await get_setting(conn, key, default))
    except (TypeError, ValueError):
        return int(default)

async def admin_get(request):
    await request.app["ads_require_admin"](request)
    core=request.app["ads_core"]
    async with core.db_pool.acquire() as c:
        cap=await get_int_setting(c,"ads_daily_cap",20)
        monetag_reward=await get_int_setting(c,"ads_monetag_reward_points",10)
        adsun_reward=await get_int_setting(c,"ads_adsun_reward_points",10)
        monetag_enabled=bool(await get_int_setting(c,"ads_monetag_enabled",0))
        adsun_enabled=bool(await get_int_setting(c,"ads_adsun_enabled",0))
        monetag_policy=bool(await get_int_setting(c,"ads_monetag_policy_confirmed",0))
        adsun_policy=bool(await get_int_setting(c,"ads_adsun_policy_confirmed",0))
        raw_exclusions=await get_setting(c,"ads_provider_exclusions",json.dumps(DEFAULT_EXCLUSIONS))
        try:
            exclusions=json.loads(raw_exclusions)
            if not isinstance(exclusions,list): exclusions=DEFAULT_EXCLUSIONS
            exclusions=sorted(set(str(x) for x in exclusions if str(x) in ALLOWED_EXCLUSIONS))
        except Exception:
            exclusions=DEFAULT_EXCLUSIONS
        monetag_today=await c.fetchval("SELECT COUNT(*) FROM points_ledger WHERE reason='ad_monetag' AND created_at >= date_trunc('day',NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'")
        adsun_today=await c.fetchval("SELECT COUNT(*) FROM points_ledger WHERE reason='ad_adsun' AND created_at >= date_trunc('day',NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'")
    return web.json_response({
      "daily_cap":cap,
      "provider_exclusions":exclusions,
      "monetag":{"enabled":monetag_enabled and monetag_policy,"policy_confirmed":monetag_policy,"configured":bool(os.getenv("MONETAG_POSTBACK_SECRET","").strip()),"reward_points":monetag_reward,"rewarded_today":int(monetag_today or 0)},
      "adsun":{"enabled":adsun_enabled and adsun_policy,"policy_confirmed":adsun_policy,"configured":bool(os.getenv("ADSUN_REWARD_SECRET","").strip()),"reward_points":adsun_reward,"rewarded_today":int(adsun_today or 0)}
    })

async def admin_save(request):
    await request.app["ads_require_admin"](request)
    try:
        data=await request.json()
        if not isinstance(data,dict): raise ValueError
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON body")
    try:
        cap=int(data.get("daily_cap"))
        monetag_reward=int(data.get("monetag_reward_points"))
        adsun_reward=int(data.get("adsun_reward_points"))
    except (TypeError,ValueError):
        raise web.HTTPBadRequest(text="Daily cap and rewards must be whole numbers.")
    monetag_enabled=data.get("monetag_enabled")
    adsun_enabled=data.get("adsun_enabled")
    monetag_policy=data.get("monetag_policy_confirmed")
    adsun_policy=data.get("adsun_policy_confirmed")
    exclusions=data.get("provider_exclusions")
    if exclusions is None:
        exclusions=DEFAULT_EXCLUSIONS
    if not isinstance(exclusions,list) or any(not isinstance(x,str) or x not in ALLOWED_EXCLUSIONS for x in exclusions):
        raise web.HTTPBadRequest(text="Provider exclusions contain an unsupported category.")
    exclusions=sorted(set(exclusions))
    if not 1<=cap<=1000 or not 1<=monetag_reward<=10000 or not 1<=adsun_reward<=10000:
        raise web.HTTPBadRequest(text="Daily cap must be 1–1,000 and each reward 1–10,000 points.")
    if not all(isinstance(x,bool) for x in (monetag_enabled,adsun_enabled,monetag_policy,adsun_policy)):
        raise web.HTTPBadRequest(text="Provider and policy confirmation states must be true or false.")
    if monetag_enabled and not monetag_policy:
        raise web.HTTPBadRequest(text="Monetag can only be enabled after confirming its prohibited-category filters.")
    if adsun_enabled and not adsun_policy:
        raise web.HTTPBadRequest(text="AdSun can only be enabled after confirming its prohibited-category filters.")
    if monetag_enabled and not os.getenv("MONETAG_POSTBACK_SECRET","").strip():
        raise web.HTTPBadRequest(text="Set MONETAG_POSTBACK_SECRET in Render before enabling Monetag.")
    if adsun_enabled and not os.getenv("ADSUN_REWARD_SECRET","").strip():
        raise web.HTTPBadRequest(text="Set ADSUN_REWARD_SECRET in Render before enabling AdSun.")
    core=request.app["ads_core"]
    values={
      "ads_daily_cap":str(cap),
      "ads_monetag_reward_points":str(monetag_reward),
      "ads_adsun_reward_points":str(adsun_reward),
      "ads_monetag_enabled":"1" if monetag_enabled else "0",
      "ads_adsun_enabled":"1" if adsun_enabled else "0",
      "ads_monetag_policy_confirmed":"1" if monetag_policy else "0",
      "ads_adsun_policy_confirmed":"1" if adsun_policy else "0",
      "ads_provider_exclusions":json.dumps(exclusions),
    }
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        for key,value in values.items():
            await c.execute("""INSERT INTO settings(key,value) VALUES($1,$2)
              ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value""",key,value)
        await c.execute("""INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail)
            VALUES($1,'update_ad_provider_policy','ad_provider','all',$2::jsonb)""",
            request["tg_user"]["id"],json.dumps({"provider_exclusions":exclusions,
                "monetag_enabled":monetag_enabled,"adsun_enabled":adsun_enabled,
                "monetag_policy_confirmed":monetag_policy,"adsun_policy_confirmed":adsun_policy}))
    return web.json_response({"ok":True,"message":"Ad settings saved."})

def register_routes(app,core,require_admin):
    app["ads_core"]=core
    app["ads_require_admin"]=require_admin
    app.router.add_get("/api/admin/ads-settings",admin_get)
    app.router.add_post("/api/admin/ads-settings",admin_save)
