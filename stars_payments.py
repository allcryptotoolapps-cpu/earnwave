"""Telegram Stars checkout for premium digital profile themes."""
import json
import secrets
from aiohttp import web
from aiogram import F
from aiogram.filters import Command
from aiogram.types import LabeledPrice

def out(data,status=200):
    return web.json_response(data,status=status)

async def body(request):
    try:
        data=await request.json()
        if isinstance(data,dict): return data
    except Exception: pass
    raise web.HTTPBadRequest(text="Invalid JSON body")

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS profile_theme_products(
          code TEXT PRIMARY KEY,title TEXT NOT NULL,description TEXT NOT NULL,
          price_stars INTEGER NOT NULL DEFAULT 100 CHECK(price_stars>0),
          active BOOLEAN NOT NULL DEFAULT FALSE,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
        CREATE TABLE IF NOT EXISTS star_purchase_orders(
          order_id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL,
          product_code TEXT NOT NULL REFERENCES profile_theme_products(code),
          amount_stars INTEGER NOT NULL,invoice_payload TEXT NOT NULL UNIQUE,
          status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','paid','cancelled','refund_pending','refunded')),
          telegram_payment_charge_id TEXT,provider_payment_charge_id TEXT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),paid_at TIMESTAMPTZ,refunded_at TIMESTAMPTZ);
        CREATE UNIQUE INDEX IF NOT EXISTS unique_star_telegram_charge
          ON star_purchase_orders(telegram_payment_charge_id) WHERE telegram_payment_charge_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS unique_pending_theme_order
          ON star_purchase_orders(user_id,product_code) WHERE status='pending';
        CREATE TABLE IF NOT EXISTS profile_theme_ownership(
          user_id BIGINT NOT NULL,theme_code TEXT NOT NULL REFERENCES profile_theme_products(code),
          order_id BIGINT NOT NULL UNIQUE REFERENCES star_purchase_orders(order_id),
          purchased_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),PRIMARY KEY(user_id,theme_code));
        INSERT INTO profile_theme_products(code,title,description,price_stars,active) VALUES
          ('aurora','Aurora','Midnight blue with luminous teal and electric blue accents.',100,FALSE),
          ('crimson','Crimson','A dramatic burgundy profile with vivid crimson highlights.',100,FALSE),
          ('celestial','Celestial','A cosmic violet and indigo profile treatment.',100,FALSE),
          ('glacier','Glacier','An icy silver-blue profile with cool luminous details.',100,FALSE)
        ON CONFLICT(code) DO NOTHING;
        ALTER TABLE profile_theme_products ADD COLUMN IF NOT EXISTS vip_included BOOLEAN NOT NULL DEFAULT FALSE;
        UPDATE profile_theme_products SET vip_included=TRUE
          WHERE code IN ('aurora','crimson','celestial','glacier');
        """)

async def profile_themes(request):
    core=request.app["stars_core"]; uid=request["tg_user"]["id"]; admin=uid in core.ADMIN_IDS
    async with core.db_pool.acquire() as c:
        owned=await c.fetch("SELECT theme_code FROM profile_theme_ownership WHERE user_id=$1",uid)
        vip_access=bool(await c.fetchval("""SELECT
          EXISTS(SELECT 1 FROM vip_memberships m
            JOIN vip_plans p ON p.code=m.plan_code
            WHERE m.user_id=$1 AND m.status='active' AND m.expires_at>NOW()
              AND p.code='vip_experience')
          OR EXISTS(SELECT 1 FROM vip_test_access t
            WHERE t.user_id=$1 AND t.expires_at>NOW())""",uid))
        products=await c.fetch("""SELECT code,title,description,price_stars,active,vip_included FROM profile_theme_products
          WHERE active=TRUE OR $1=TRUE OR ($2=TRUE AND vip_included=TRUE) ORDER BY code""",admin,vip_access)
        orders=await c.fetch("""SELECT o.order_id,o.product_code,p.title,o.amount_stars,o.status,o.created_at,o.paid_at
          FROM star_purchase_orders o JOIN profile_theme_products p ON p.code=o.product_code
          WHERE o.user_id=$1 ORDER BY o.order_id DESC LIMIT 10""",uid)
    owned_codes=[r["theme_code"] for r in owned]
    if vip_access:
        owned_codes.extend(r["code"] for r in products if r["vip_included"] and r["code"] not in owned_codes)
    return out({"free":["obsidian","imperial","jade"],"owned":owned_codes,"vip_access":vip_access,
      "products":[{"code":r["code"],"title":r["title"],"description":r["description"],
        "price_stars":int(r["price_stars"]),"active":bool(r["active"])} for r in products],
      "orders":[{"id":r["order_id"],"code":r["product_code"],"title":r["title"],
        "stars":int(r["amount_stars"]),"status":r["status"],"created_at":r["created_at"].isoformat(),
        "paid_at":r["paid_at"].isoformat() if r["paid_at"] else None} for r in orders],
      "is_admin":admin})

async def create_theme_invoice(request):
    core=request.app["stars_core"]; uid=request["tg_user"]["id"]; data=await body(request)
    code=str(data.get("product_code","")).strip().lower()
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        product=await c.fetchrow("SELECT code,title,description,price_stars,active FROM profile_theme_products WHERE code=$1 FOR UPDATE",code)
        if not product or not product["active"]: raise web.HTTPNotFound(text="This profile theme is not available.")
        if await c.fetchval("SELECT 1 FROM profile_theme_ownership WHERE user_id=$1 AND theme_code=$2",uid,code):
            raise web.HTTPConflict(text="You already own this profile theme.")
        await c.execute("SELECT pg_advisory_xact_lock(hashtext($1))",f"{uid}:{code}")
        order=await c.fetchrow("SELECT order_id,invoice_payload,amount_stars FROM star_purchase_orders WHERE user_id=$1 AND product_code=$2 AND status='pending' FOR UPDATE",uid,code)
        if not order:
            placeholder=f"creating:{uid}:{code}:{secrets.token_hex(8)}"
            order_id=await c.fetchval("""INSERT INTO star_purchase_orders(user_id,product_code,amount_stars,invoice_payload)
              VALUES($1,$2,$3,$4) RETURNING order_id""",uid,code,product["price_stars"],placeholder)
            payload=f"ewtheme:{order_id}:{uid}"
            await c.execute("UPDATE star_purchase_orders SET invoice_payload=$1 WHERE order_id=$2",payload,order_id)
            order_amount=int(product["price_stars"])
        else:
            order_id=order["order_id"]; payload=order["invoice_payload"]; order_amount=int(order["amount_stars"])
    try:
        invoice_url=await core.bot.create_invoice_link(
          title=product["title"],description=product["description"][:255],payload=payload,
          provider_token="",currency="XTR",
          prices=[LabeledPrice(label=product["title"],amount=order_amount)])
    except Exception as exc:
        async with core.db_pool.acquire() as c:
            await c.execute("UPDATE star_purchase_orders SET status='cancelled' WHERE order_id=$1 AND status='pending'",order_id)
        print("Stars invoice creation failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram could not create the Stars invoice. Please try again.")
    return out({"ok":True,"order_id":order_id,"invoice_url":invoice_url,"stars":int(product["price_stars"])})

async def admin_update_product(request):
    core=request.app["stars_core"]
    if request["tg_user"]["id"] not in core.ADMIN_IDS: raise web.HTTPForbidden(text="Admin access required")
    data=await body(request); code=str(data.get("code","")).strip().lower()
    try: price=int(data.get("price_stars"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Price must be a whole number of Stars.")
    active=data.get("active")
    if not isinstance(active,bool) or not 1<=price<=100000: raise web.HTTPBadRequest(text="Set a valid Stars price and active state.")
    async with core.db_pool.acquire() as c:
        result=await c.execute("UPDATE profile_theme_products SET price_stars=$1,active=$2 WHERE code=$3",price,active,code)
    if result.endswith("0"): raise web.HTTPNotFound(text="Theme product not found.")
    return out({"ok":True,"message":"Profile theme product updated."})

async def admin_orders(request):
    core=request.app["stars_core"]
    if request["tg_user"]["id"] not in core.ADMIN_IDS: raise web.HTTPForbidden(text="Admin access required")
    async with core.db_pool.acquire() as c:
        rows=await c.fetch("""SELECT o.order_id,o.user_id,o.product_code,p.title,o.amount_stars,o.status,
          o.telegram_payment_charge_id,o.created_at,o.paid_at
          FROM star_purchase_orders o JOIN profile_theme_products p ON p.code=o.product_code
          ORDER BY o.order_id DESC LIMIT 100""")
    return out({"items":[{"id":r["order_id"],"user_id":r["user_id"],"code":r["product_code"],
      "title":r["title"],"stars":int(r["amount_stars"]),"status":r["status"],
      "charge_id":r["telegram_payment_charge_id"],"created_at":r["created_at"].isoformat(),
      "paid_at":r["paid_at"].isoformat() if r["paid_at"] else None} for r in rows]})

async def admin_refund(request):
    core=request.app["stars_core"]
    if request["tg_user"]["id"] not in core.ADMIN_IDS: raise web.HTTPForbidden(text="Admin access required")
    data=await body(request)
    try: oid=int(data.get("order_id"))
    except (TypeError,ValueError): raise web.HTTPBadRequest(text="Invalid order ID.")
    async with core.db_pool.acquire() as c:
        row=await c.fetchrow("SELECT user_id,telegram_payment_charge_id,status FROM star_purchase_orders WHERE order_id=$1",oid)
    if not row or row["status"]!="paid" or not row["telegram_payment_charge_id"]:
        raise web.HTTPConflict(text="Only completed Stars purchases can be refunded.")
    try:
        await core.bot.refund_star_payment(user_id=row["user_id"],telegram_payment_charge_id=row["telegram_payment_charge_id"])
    except Exception as exc:
        print("Stars refund failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram refund failed. The order was not changed.")
    async with core.db_pool.acquire() as c:
      async with c.transaction():
        current=await c.fetchrow("SELECT user_id,status FROM star_purchase_orders WHERE order_id=$1 FOR UPDATE",oid)
        if not current or current["status"]!="paid": raise web.HTTPConflict(text="Order changed while refunding.")
        await c.execute("UPDATE star_purchase_orders SET status='refunded',refunded_at=NOW() WHERE order_id=$1",oid)
        await c.execute("DELETE FROM profile_theme_ownership WHERE order_id=$1",oid)
    return out({"ok":True,"message":"Stars refunded and theme ownership revoked."})

def register_routes(app,core,require_admin):
    app["stars_core"]=core
    app.router.add_get("/api/profile-themes",profile_themes)
    app.router.add_post("/api/profile-themes/purchase",create_theme_invoice)
    app.router.add_post("/api/admin/profile-themes/product",admin_update_product)
    app.router.add_get("/api/admin/stars-orders",admin_orders)
    app.router.add_post("/api/admin/stars-refund",admin_refund)

def register_bot_handlers(bot,dp,get_pool,admin_ids):
    from aiogram.dispatcher.event.bases import SkipHandler

    async def pre_checkout(query):
        # VIP invoices use ewvip and are answered by the VIP handler.
        if not str(query.invoice_payload or "").startswith("ewtheme:"):
            raise SkipHandler()
        error="This Stars order is no longer valid. Please create a new invoice."
        try:
            parts=(query.invoice_payload or "").split(":")
            if len(parts)!=3 or parts[0]!="ewtheme": raise ValueError("Invalid payload")
            order_id=int(parts[1]); uid=int(parts[2])
            if uid!=query.from_user.id or query.currency!="XTR": raise ValueError("Payment details do not match")
            async with get_pool().acquire() as c:
                async with c.transaction():
                    row=await c.fetchrow("""SELECT o.user_id,o.product_code,o.amount_stars,o.status,p.active
                      FROM star_purchase_orders o JOIN profile_theme_products p ON p.code=o.product_code
                      WHERE o.order_id=$1 FOR UPDATE OF o""",order_id)
                    owned=await c.fetchval("SELECT 1 FROM profile_theme_ownership WHERE user_id=$1 AND theme_code=$2",uid,row["product_code"]) if row else None
                    banned=await c.fetchval("SELECT is_banned FROM users WHERE user_id=$1",uid)
                    valid=bool(row and row["status"]=="pending" and row["active"] and not owned and not banned
                      and int(row["user_id"])==uid and int(row["amount_stars"])==int(query.total_amount))
            if not valid: raise ValueError("Order expired or already fulfilled")
            await query.answer(ok=True)
        except Exception:
            try: await query.answer(ok=False,error_message=error)
            except Exception: pass

    async def successful_payment(message):
        payment=message.successful_payment; uid=message.from_user.id
        parts=(payment.invoice_payload or "").split(":")
        # VIP payments are delivered by the VIP handler. Refund only an unknown invoice.
        if len(parts)==3 and parts[0]=="ewvip":
            raise SkipHandler()
        if not (len(parts)==3 and parts[0]=="ewtheme"):
            try:
                await bot.refund_star_payment(user_id=uid,telegram_payment_charge_id=payment.telegram_payment_charge_id)
            except Exception as exc:
                print("Automatic unknown Stars refund failed:",repr(exc))
            return
        try: oid=int(parts[1])
        except ValueError: oid=0
        delivered=False; duplicate=False; theme_name=""
        pool=get_pool()
        async with pool.acquire() as c:
          async with c.transaction():
            order=await c.fetchrow("""SELECT o.*,p.title FROM star_purchase_orders o
              JOIN profile_theme_products p ON p.code=o.product_code WHERE o.order_id=$1 FOR UPDATE OF o""",oid) if oid else None
            if order and order["user_id"]==uid and order["status"]=="paid" and order["telegram_payment_charge_id"]==payment.telegram_payment_charge_id:
                return
            if order and order["user_id"]==uid and order["status"]=="pending" and payment.currency=="XTR" and int(payment.total_amount)==int(order["amount_stars"]):
                owned=await c.fetchval("SELECT 1 FROM profile_theme_ownership WHERE user_id=$1 AND theme_code=$2",uid,order["product_code"])
                if not owned:
                    await c.execute("""UPDATE star_purchase_orders SET status='paid',telegram_payment_charge_id=$1,
                      provider_payment_charge_id=$2,paid_at=NOW() WHERE order_id=$3""",
                      payment.telegram_payment_charge_id,payment.provider_payment_charge_id,oid)
                    await c.execute("""INSERT INTO profile_theme_ownership(user_id,theme_code,order_id)
                      VALUES($1,$2,$3) ON CONFLICT(user_id,theme_code) DO NOTHING""",uid,order["product_code"],oid)
                    delivered=True; theme_name=order["title"]
                else:
                    await c.execute("UPDATE star_purchase_orders SET status='refund_pending' WHERE order_id=$1",oid)
                    duplicate=True
            else: duplicate=True
        if duplicate:
            try:
                await bot.refund_star_payment(user_id=uid,telegram_payment_charge_id=payment.telegram_payment_charge_id)
                if oid:
                    async with pool.acquire() as c:
                        await c.execute("UPDATE star_purchase_orders SET status='refunded',refunded_at=NOW() WHERE order_id=$1 AND status IN ('refund_pending','pending')",oid)
            except Exception as exc:
                print("Automatic duplicate Stars refund failed:",repr(exc))
                for admin_id in admin_ids:
                    try: await bot.send_message(admin_id,f"URGENT: automatic Stars refund failed for user {uid}; charge {payment.telegram_payment_charge_id}")
                    except Exception: pass
            return
        if delivered:
            await message.answer(f"⭐ Payment received! {theme_name} profile theme is now unlocked. Open EarnWave → Profile to use it.")
            for admin_id in admin_ids:
                try: await bot.send_message(admin_id,f"Stars sale: user {uid} purchased {theme_name} (order #{oid}, {payment.total_amount} XTR).")
                except Exception: pass

    async def pay_support(message):
        await message.answer("For VIP membership or premium theme Stars purchases, refunds, or delivery issues, contact EarnWave support from this bot and include your payment receipt and order details.")

    dp.pre_checkout_query.register(pre_checkout)
    dp.message.register(successful_payment,F.successful_payment)
    dp.message.register(pay_support,Command("paysupport"))
