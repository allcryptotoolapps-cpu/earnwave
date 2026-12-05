"""Telegram Stars store for premium EarnWave profile themes."""
import secrets
import json
from datetime import datetime, timezone
from decimal import Decimal
from aiohttp import web
from aiogram import F, Router
from aiogram.types import LabeledPrice

FREE_THEMES = {"obsidian", "imperial", "jade"}
PREMIUM_THEMES = {"aurora", "sapphire", "crimson", "royal"}
ALL_THEMES = FREE_THEMES | PREMIUM_THEMES
router = Router(name="earnwave_stars")
_registered = False


def dumps(value):
    def default(obj):
        if isinstance(obj, Decimal):
            return str(obj)
        if hasattr(obj, "isoformat"):
            return obj.isoformat()
        raise TypeError("Not JSON serializable")
    return json.dumps(value, default=default)


async def init_db(core):
    async with core.db_pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS stars_products(
          product_id BIGSERIAL PRIMARY KEY,
          title TEXT NOT NULL,
          description TEXT NOT NULL DEFAULT '',
          theme_key TEXT NOT NULL UNIQUE,
          price_stars INTEGER NOT NULL CHECK(price_stars > 0),
          active BOOLEAN NOT NULL DEFAULT TRUE,
          sort_order INTEGER NOT NULL DEFAULT 0,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS stars_products_active_order
          ON stars_products(active,sort_order,product_id);
        CREATE TABLE IF NOT EXISTS stars_orders(
          order_id BIGSERIAL PRIMARY KEY,
          user_id BIGINT NOT NULL,
          product_id BIGINT NOT NULL REFERENCES stars_products(product_id),
          product_title TEXT NOT NULL,
          theme_key TEXT NOT NULL,
          stars_amount INTEGER NOT NULL CHECK(stars_amount > 0),
          currency TEXT NOT NULL DEFAULT 'XTR',
          invoice_payload TEXT NOT NULL UNIQUE,
          invoice_link TEXT,
          expires_at TIMESTAMPTZ,
          status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending','paid','refunded','failed')),
          telegram_payment_charge_id TEXT UNIQUE,
          provider_payment_charge_id TEXT,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          paid_at TIMESTAMPTZ,
          refunded_at TIMESTAMPTZ
        );
        ALTER TABLE stars_orders ADD COLUMN IF NOT EXISTS invoice_link TEXT;
        ALTER TABLE stars_orders ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ;
        CREATE UNIQUE INDEX IF NOT EXISTS stars_one_pending_invoice
          ON stars_orders(user_id,product_id) WHERE status='pending';
        CREATE INDEX IF NOT EXISTS stars_orders_user_created
          ON stars_orders(user_id,created_at DESC);
        CREATE TABLE IF NOT EXISTS user_owned_themes(
          user_id BIGINT NOT NULL,
          theme_key TEXT NOT NULL,
          product_id BIGINT NOT NULL REFERENCES stars_products(product_id),
          order_id BIGINT NOT NULL UNIQUE REFERENCES stars_orders(order_id),
          acquired_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          PRIMARY KEY(user_id,theme_key)
        );
        CREATE TABLE IF NOT EXISTS user_profile_settings(
          user_id BIGINT PRIMARY KEY,
          active_theme TEXT NOT NULL DEFAULT 'obsidian',
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """)


def register_handlers(dp, core):
    global _registered
    if _registered:
        return
    _registered = True

    @router.pre_checkout_query()
    async def pre_checkout(query):
        async with core.db_pool.acquire() as c:
            order = await c.fetchrow(
                "SELECT user_id,stars_amount,currency,status,expires_at FROM stars_orders WHERE invoice_payload=$1",
                query.invoice_payload,
            )
        valid = bool(order and int(order["user_id"]) == int(query.from_user.id)
                     and int(order["stars_amount"]) == int(query.total_amount)
                     and order["currency"] == query.currency == "XTR"
                     and order["status"] == "pending"
                     and order["expires_at"] is not None
                     and order["expires_at"] > datetime.now(timezone.utc))
        await query.answer(
            ok=valid,
            error_message=None if valid else "This invoice is invalid or expired. Create a new one.",
        )

    @router.message(F.successful_payment)
    async def successful_payment(message):
        payment = message.successful_payment
        async with core.db_pool.acquire() as c:
            async with c.transaction():
                order = await c.fetchrow(
                    "SELECT * FROM stars_orders WHERE invoice_payload=$1 FOR UPDATE",
                    payment.invoice_payload,
                )
                if not order:
                    print("Unknown Stars payment payload:", payment.invoice_payload[:80])
                    try:
                        await core.bot.refund_star_payment(
                            user_id=int(message.from_user.id),
                            telegram_payment_charge_id=payment.telegram_payment_charge_id,
                        )
                        await message.answer("This payment could not be matched to an order, so Telegram Stars were refunded.")
                    except Exception as exc:
                        print("Refund for unknown Stars payment failed:", repr(exc))
                        for admin_id in core.ADMIN_IDS:
                            try:
                                await core.bot.send_message(admin_id, "URGENT: unmatched Stars payment refund failed for user " + str(message.from_user.id))
                            except Exception:
                                pass
                    return
                if (int(order["user_id"]) != int(message.from_user.id)
                    or payment.currency != "XTR"
                    or int(payment.total_amount) != int(order["stars_amount"])):
                    print("Mismatched Stars payment for order", order["order_id"])
                    try:
                        await core.bot.refund_star_payment(
                            user_id=int(message.from_user.id),
                            telegram_payment_charge_id=payment.telegram_payment_charge_id,
                        )
                    except Exception as exc:
                        print("Refund for mismatched Stars payment failed:", repr(exc))
                        for admin_id in core.ADMIN_IDS:
                            try:
                                await core.bot.send_message(admin_id, "URGENT: mismatched Stars payment refund failed for order #" + str(order["order_id"]))
                            except Exception:
                                pass
                    return
                if order["status"] == "paid":
                    if payment.telegram_payment_charge_id != order["telegram_payment_charge_id"]:
                        try:
                            await core.bot.refund_star_payment(
                                user_id=int(order["user_id"]),
                                telegram_payment_charge_id=payment.telegram_payment_charge_id,
                            )
                            await message.answer("A duplicate Stars payment was automatically refunded.")
                        except Exception as exc:
                            print("Automatic duplicate Stars refund failed:", repr(exc), "order", order["order_id"])
                            for admin_id in core.ADMIN_IDS:
                                try:
                                    await core.bot.send_message(admin_id, "URGENT: duplicate Stars payment refund failed for order #" + str(order["order_id"]))
                                except Exception:
                                    pass
                    return
                if order["status"] != "pending":
                    try:
                        await core.bot.refund_star_payment(
                            user_id=int(order["user_id"]),
                            telegram_payment_charge_id=payment.telegram_payment_charge_id,
                        )
                    except Exception as exc:
                        print("Automatic refund for closed Stars invoice failed:", repr(exc))
                    return
                await c.execute(
                    """UPDATE stars_orders SET status='paid',
                       telegram_payment_charge_id=$2,provider_payment_charge_id=$3,paid_at=NOW()
                       WHERE order_id=$1""",
                    order["order_id"], payment.telegram_payment_charge_id,
                    payment.provider_payment_charge_id or "",
                )
                await c.execute(
                    """INSERT INTO user_owned_themes(user_id,theme_key,product_id,order_id)
                       VALUES($1,$2,$3,$4) ON CONFLICT(user_id,theme_key) DO NOTHING""",
                    order["user_id"], order["theme_key"], order["product_id"], order["order_id"],
                )
        try:
            await message.answer(
                "Payment received! " + order["product_title"] +
                " is unlocked. Open EarnWave → Profile → My style to use your theme."
            )
        except Exception:
            pass

    dp.include_router(router)


def require_admin(request, core):
    uid = int(request["tg_user"]["id"])
    if uid not in core.ADMIN_IDS:
        raise web.HTTPForbidden(text="Admin access required")
    return uid


async def store(request, core):
    uid = int(request["tg_user"]["id"])
    async with core.db_pool.acquire() as c:
        products = await c.fetch(
            """SELECT p.product_id,p.title,p.description,p.theme_key,p.price_stars,
               EXISTS(SELECT 1 FROM user_owned_themes o WHERE o.user_id=$1 AND o.theme_key=p.theme_key) AS owned
               FROM stars_products p WHERE p.active=TRUE ORDER BY p.sort_order,p.product_id""", uid)
        owned = await c.fetch(
            "SELECT theme_key,acquired_at FROM user_owned_themes WHERE user_id=$1 ORDER BY acquired_at DESC", uid)
        settings = await c.fetchrow(
            "SELECT active_theme FROM user_profile_settings WHERE user_id=$1", uid)
    return web.json_response({
        "products":[dict(x) for x in products],
        "owned_themes":[dict(x) for x in owned],
        "active_theme":settings["active_theme"] if settings else "obsidian",
        "currency":"XTR",
    }, dumps=dumps)


async def themes(request, core):
    uid = int(request["tg_user"]["id"])
    async with core.db_pool.acquire() as c:
        owned = await c.fetch(
            """SELECT o.theme_key FROM user_owned_themes o
               JOIN stars_orders s ON s.order_id=o.order_id
               WHERE o.user_id=$1 AND s.status='paid'""", uid)
        settings = await c.fetchrow(
            "SELECT active_theme FROM user_profile_settings WHERE user_id=$1", uid)
    return web.json_response({
        "themes":sorted(FREE_THEMES | {x["theme_key"] for x in owned}),
        "active_theme":settings["active_theme"] if settings else "obsidian",
    })


async def select_theme(request, core):
    uid = int(request["tg_user"]["id"])
    try:
        data = await request.json()
        theme = str(data.get("theme_key","")).strip().lower()
    except Exception:
        raise web.HTTPBadRequest(text="Invalid JSON")
    if theme not in ALL_THEMES:
        raise web.HTTPBadRequest(text="Unknown profile theme")
    async with core.db_pool.acquire() as c:
        if theme not in FREE_THEMES:
            owned = await c.fetchval(
                """SELECT EXISTS(SELECT 1 FROM user_owned_themes o
                   JOIN stars_orders s ON s.order_id=o.order_id
                   WHERE o.user_id=$1 AND o.theme_key=$2 AND s.status='paid')""", uid, theme)
            if not owned:
                raise web.HTTPForbidden(text="Purchase this theme before using it.")
        await c.execute(
            """INSERT INTO user_profile_settings(user_id,active_theme) VALUES($1,$2)
               ON CONFLICT(user_id) DO UPDATE SET active_theme=EXCLUDED.active_theme,updated_at=NOW()""",
            uid, theme)
    return web.json_response({"ok":True,"active_theme":theme})


async def invoice(request, core):
    uid = int(request["tg_user"]["id"])
    try:
        data = await request.json()
        product_id = int(data.get("product_id",0))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid product")
    async with core.db_pool.acquire() as c:
        product = await c.fetchrow(
            "SELECT * FROM stars_products WHERE product_id=$1 AND active=TRUE", product_id)
        if not product:
            raise web.HTTPNotFound(text="This theme is not available.")
        owned = await c.fetchval(
            "SELECT EXISTS(SELECT 1 FROM user_owned_themes WHERE user_id=$1 AND theme_key=$2)",
            uid, product["theme_key"])
        if owned:
            raise web.HTTPConflict(text="You already own this theme.")
        pending = await c.fetchrow(
            """SELECT order_id,invoice_payload,invoice_link,expires_at
               FROM stars_orders WHERE user_id=$1 AND product_id=$2 AND status='pending'
               FOR UPDATE""", uid, product_id)
        if pending and pending["expires_at"] and pending["expires_at"] > __import__("datetime").datetime.now(__import__("datetime").timezone.utc) and pending["invoice_link"]:
            return web.json_response({"ok":True,"order_id":int(pending["order_id"]),"invoice_link":pending["invoice_link"]})
        if pending:
            await c.execute("UPDATE stars_orders SET status='failed' WHERE order_id=$1",pending["order_id"])
        payload = "ewstars_" + secrets.token_hex(20)
        order_id = await c.fetchval(
            """INSERT INTO stars_orders(user_id,product_id,product_title,theme_key,stars_amount,invoice_payload)
               VALUES($1,$2,$3,$4,$5,$6) RETURNING order_id""",
            uid, product_id, product["title"], product["theme_key"], product["price_stars"], payload)
    try:
        link = await core.bot.create_invoice_link(
            title=product["title"][:32],
            description=(product["description"] or product["title"])[:255],
            payload=payload, provider_token="", currency="XTR",
            prices=[LabeledPrice(label=product["title"][:32],amount=int(product["price_stars"]))])
    except Exception as exc:
        async with core.db_pool.acquire() as c:
            await c.execute("UPDATE stars_orders SET status='failed' WHERE order_id=$1 AND status='pending'",order_id)
        print("Stars invoice creation failed:",repr(exc))
        raise web.HTTPBadGateway(text="Telegram could not create the Stars invoice. Try again.")
    async with core.db_pool.acquire() as c:
        await c.execute(
            """UPDATE stars_orders SET invoice_link=$2,expires_at=NOW()+INTERVAL '15 minutes'
               WHERE order_id=$1 AND status='pending'""", order_id, link)
    return web.json_response({"ok":True,"order_id":int(order_id),"invoice_link":link})


async def history(request, core):
    uid = int(request["tg_user"]["id"])
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT order_id,product_title,theme_key,stars_amount,currency,status,created_at,paid_at,refunded_at
               FROM stars_orders WHERE user_id=$1 ORDER BY created_at DESC LIMIT 50""", uid)
    return web.json_response({"purchases":[dict(x) for x in rows]},dumps=dumps)


async def admin_products(request, core):
    require_admin(request,core)
    async with core.db_pool.acquire() as c:
        rows = await c.fetch(
            """SELECT product_id,title,description,theme_key,price_stars,active,sort_order
               FROM stars_products ORDER BY product_id DESC""")
    return web.json_response({"products":[dict(x) for x in rows]},dumps=dumps)


async def save_product(request, core):
    require_admin(request,core)
    try:
        data=await request.json()
        product_id=int(data.get("product_id") or 0)
        title=str(data.get("title","")).strip()
        description=str(data.get("description","")).strip()
        theme=str(data.get("theme_key","")).strip().lower()
        price=int(data.get("price_stars",0))
        sort_order=int(data.get("sort_order",0))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid product details")
    if not title or len(title)>60:
        raise web.HTTPBadRequest(text="Title must be 1–60 characters.")
    if len(description)>250:
        raise web.HTTPBadRequest(text="Description must be 250 characters or fewer.")
    if theme not in PREMIUM_THEMES:
        raise web.HTTPBadRequest(text="Choose a supported premium theme.")
    if price<1 or price>100000:
        raise web.HTTPBadRequest(text="Stars price must be between 1 and 100,000.")
    async with core.db_pool.acquire() as c:
        try:
            if product_id:
                result=await c.execute(
                    """UPDATE stars_products SET title=$2,description=$3,theme_key=$4,
                       price_stars=$5,sort_order=$6,updated_at=NOW() WHERE product_id=$1""",
                    product_id,title,description,theme,price,sort_order)
                if result.endswith("0"):
                    raise web.HTTPNotFound(text="Product not found.")
            else:
                product_id=await c.fetchval(
                    """INSERT INTO stars_products(title,description,theme_key,price_stars,sort_order)
                       VALUES($1,$2,$3,$4,$5) RETURNING product_id""",
                    title,description,theme,price,sort_order)
        except web.HTTPException:
            raise
        except Exception as exc:
            if "unique" in str(exc).lower():
                raise web.HTTPConflict(text="This theme already has a store product.")
            raise
    return web.json_response({"ok":True,"product_id":int(product_id)})


async def product_status(request, core):
    require_admin(request,core)
    try:
        pid=int(request.match_info["product_id"])
        data=await request.json()
        active=bool(data.get("active"))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid product status")
    async with core.db_pool.acquire() as c:
        result=await c.execute(
            "UPDATE stars_products SET active=$2,updated_at=NOW() WHERE product_id=$1",pid,active)
    if result.endswith("0"):
        raise web.HTTPNotFound(text="Product not found.")
    return web.json_response({"ok":True,"active":active})


async def admin_orders(request, core):
    require_admin(request,core)
    status=request.query.get("status","all")
    if status not in {"all","pending","paid","refunded","failed"}:
        raise web.HTTPBadRequest(text="Invalid status")
    async with core.db_pool.acquire() as c:
        rows=await c.fetch(
            """SELECT order_id,user_id,product_title,theme_key,stars_amount,status,
               telegram_payment_charge_id,created_at,paid_at,refunded_at
               FROM stars_orders WHERE ($1='all' OR status=$1)
               ORDER BY created_at DESC LIMIT 100""",status)
    return web.json_response({"orders":[dict(x) for x in rows]},dumps=dumps)


async def refund_order(request, core):
    admin_id=require_admin(request,core)
    try:
        data=await request.json()
        order_id=int(data.get("order_id",0))
    except Exception:
        raise web.HTTPBadRequest(text="Invalid order")
    async with core.db_pool.acquire() as c:
        async with c.transaction():
            order=await c.fetchrow("SELECT * FROM stars_orders WHERE order_id=$1 FOR UPDATE",order_id)
            if not order:
                raise web.HTTPNotFound(text="Order not found.")
            if order["status"]!="paid" or not order["telegram_payment_charge_id"]:
                raise web.HTTPConflict(text="Only paid, non-refunded purchases can be refunded.")
            try:
                await core.bot.refund_star_payment(
                    user_id=int(order["user_id"]),
                    telegram_payment_charge_id=order["telegram_payment_charge_id"])
            except Exception as exc:
                print("Telegram Stars refund failed:",repr(exc))
                raise web.HTTPBadGateway(text="Telegram could not process the refund.")
            await c.execute(
                "UPDATE stars_orders SET status='refunded',refunded_at=NOW() WHERE order_id=$1",order_id)
            await c.execute(
                "DELETE FROM user_owned_themes WHERE user_id=$1 AND theme_key=$2 AND order_id=$3",
                order["user_id"],order["theme_key"],order_id)
            await c.execute(
                """UPDATE user_profile_settings SET active_theme='obsidian',updated_at=NOW()
                   WHERE user_id=$1 AND active_theme=$2""",order["user_id"],order["theme_key"])
    try:
        await core.bot.send_message(
            int(order["user_id"]),
            "Your EarnWave Stars purchase was refunded. The purchased theme has been locked again.")
    except Exception:
        pass
    print("Stars refund issued by admin",admin_id,"for order",order_id)
    return web.json_response({"ok":True,"refunded":True})


def register_routes(app,core):
    routes=[
        ("GET","/api/stars/store",store),("GET","/api/stars/themes",themes),
        ("POST","/api/stars/themes/select",select_theme),("POST","/api/stars/invoice",invoice),
        ("GET","/api/stars/purchases",history),
        ("GET","/api/admin/stars/products",admin_products),
        ("POST","/api/admin/stars/products/save",save_product),
        ("POST","/api/admin/stars/products/{product_id}/status",product_status),
        ("GET","/api/admin/stars/orders",admin_orders),
        ("POST","/api/admin/stars/refund",refund_order),
    ]
    def make_handler(handler):
        async def bound(request):
            return await handler(request,core)
        return bound
    for method,path,handler in routes:
        app.router.add_route(method,path,make_handler(handler))
