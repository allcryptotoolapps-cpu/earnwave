import asyncio
import hashlib
import hmac
import json
import os
import socket
import time
import unittest
import urllib.parse
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("BOT_TOKEN", "123456789:AAFakeTokenForLocalEarnWaveTesting000")
os.environ.setdefault(
    "DATABASE_URL", "postgresql://earnwave:earnwave@127.0.0.1:5432/earnwave"
)
os.environ.setdefault("MONETAG_POSTBACK_SECRET", "ledger-test-secret")
os.environ.setdefault("ADSUN_REWARD_SECRET", "ledger-test-secret")


def postgres_port_open():
    try:
        sock = socket.create_connection(("127.0.0.1", 5432), 1)
    except OSError:
        return False
    sock.close()
    return True


class LedgerContractTests(unittest.TestCase):
    def test_schema_cap_and_finance_route_are_declared(self):
        main_text = (ROOT / "main.py").read_text(encoding="utf-8")
        app_text = (ROOT / "app.py").read_text(encoding="utf-8")
        restore_text = (ROOT / "restore_backup.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS points_ledger", main_text)
        self.assertIn("backfill_legacy_opening_balances", main_text)
        self.assertIn("opening-balance:", main_text)
        self.assertIn("point_ledger_total_mismatch", (ROOT / "finance_reconciliation.py").read_text(encoding="utf-8"))
        self.assertIn("AD_DAILY_CAP = 20", main_text)
        self.assertIn("ADSUN_MAX_AGE_SECONDS = 15 * 60", main_text)
        self.assertIn('"/api/admin/finance"', app_text)
        self.assertLess(app_text.index('"/api/admin/finance"'), app_text.index('"/api/admin/{kind}"'))
        finance = app_text[app_text.index("async def admin_finance"):app_text.index("async def admin_summary")]
        self.assertIn("await require_admin(request)", finance)
        self.assertIn("Watched an ad", app_text)
        self.assertIn("Friend joined", app_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS points_ledger", restore_text)
        self.assertIn("idempotency_key", restore_text)
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Only admins can see this.", html)
        self.assertIn("OWED TO USERS", html)
        lowered = html.lower()
        self.assertNotIn("point liability", lowered)
        self.assertNotIn("platform revenue", lowered)
        self.assertNotIn("advertiser available", lowered)
        self.assertNotIn("advertiser reserved", lowered)
        self.assertNotIn("points issued", lowered)
        self.assertNotIn("pending point withdrawals", lowered)


class Query(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class Request:
    def __init__(self, **query):
        self.query = Query(query)


@unittest.skipUnless(postgres_port_open(), "PostgreSQL is not running on localhost")
class PointsLedgerBehaviorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import main as core
        import app as api
        cls.core = core
        cls.api = api
        cls.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(cls.loop)
        cls.loop.run_until_complete(core.setup_database())
        # Match the production app startup schema, not only main.py's core tables.
        cls.loop.run_until_complete(api.app_database.setup_database(core))
        cls.loop.run_until_complete(api.finance_reconciliation.setup_database(core))
        cls.loop.run_until_complete(core.set_setting("ads_adsun_enabled", "1"))
        cls.loop.run_until_complete(core.set_setting("ads_adsun_policy_confirmed", "1"))
        cls.loop.run_until_complete(core.set_setting("ads_monetag_enabled", "1"))
        cls.loop.run_until_complete(core.set_setting("ads_monetag_policy_confirmed", "1"))

    @classmethod
    def tearDownClass(cls):
        cls.loop.run_until_complete(cls.core.db_pool.close())
        cls.loop.close()

    def setUp(self):
        self.loop_users = []

    def tearDown(self):
        if self.loop_users:
            self.loop.run_until_complete(self._cleanup(self.loop_users))

    def run_async(self, coro):
        return self.loop.run_until_complete(coro)

    async def _cleanup(self, ids):
        async with self.core.db_pool.acquire() as conn:
            await conn.execute("DELETE FROM points_ledger WHERE user_id = ANY($1::bigint[])", ids)
            await conn.execute("DELETE FROM monetag_ad_sessions WHERE user_id = ANY($1::bigint[])", ids)
            await conn.execute("DELETE FROM adsun_reward_events WHERE user_id = ANY($1::bigint[])", ids)
            await conn.execute("DELETE FROM withdrawals WHERE user_id = ANY($1::bigint[])", ids)
            await conn.execute("DELETE FROM advertiser_wallets WHERE user_id = ANY($1::bigint[])", ids)
            await conn.execute("DELETE FROM users WHERE user_id = ANY($1::bigint[])", ids)

    def track(self, *ids):
        self.loop_users.extend(ids)
        return ids

    def test_legacy_points_receive_one_idempotent_opening_balance_entry(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 705_000_000_000
        self.track(uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                await conn.execute("INSERT INTO users(user_id,points) VALUES($1,161)",uid)
                await conn.execute(
                    """INSERT INTO points_ledger(user_id,delta,balance_after,reason,reference_type,reference_id,idempotency_key)
                       VALUES($1,10,161,'ad_adsun','ad_adsun','legacy-event',$2)""",
                    uid,f"legacy-event:{uid}")
                await self.core.backfill_legacy_opening_balances(conn)
                await self.core.backfill_legacy_opening_balances(conn)
                rows=await conn.fetch("SELECT ledger_id,delta,balance_after,reason FROM points_ledger WHERE user_id=$1 ORDER BY ledger_id",uid)
                total=await conn.fetchval("SELECT SUM(delta) FROM points_ledger WHERE user_id=$1",uid)
            return rows,int(total)
        rows,total=self.run_async(run())
        self.assertEqual(len(rows),2)
        self.assertEqual(int(rows[0]["delta"]),151)
        self.assertEqual(int(rows[0]["balance_after"]),151)
        self.assertEqual(rows[0]["reason"],"Opening balance")
        self.assertEqual(int(rows[1]["delta"]),10)
        self.assertEqual(total,161)

    def test_ledger_matches_points_for_new_activity(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 700_000_000_000
        self.track(uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0)", uid)
                    await self.core.apply_points(conn, uid, 10, "task", "submission", "1", f"task_approve:test:{uid}")
                    await self.core.apply_points(conn, uid, -4, "withdraw_hold", "withdrawal", "1", f"withdraw_hold:test:{uid}")
            async with self.core.db_pool.acquire() as conn:
                points = await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)
                rows = await conn.fetch("SELECT delta FROM points_ledger WHERE user_id=$1 ORDER BY ledger_id", uid)
                total = await conn.fetchval("SELECT COALESCE(SUM(delta),0) FROM points_ledger WHERE user_id=$1", uid)
            return points, [int(row["delta"]) for row in rows], int(total)

        points, deltas, total = self.run_async(run())
        self.assertEqual(deltas, [10, -4])
        self.assertEqual(points, 6)
        self.assertEqual(total, points)

    def test_idempotency_key_reuse_for_different_event_is_rejected(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 760_000_000_000
        self.track(uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                async with conn.transaction():
                    await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0)", uid)
                    first = await self.core.apply_points(
                        conn, uid, 10, "task", "submission", "one", f"same-key:{uid}"
                    )
                    try:
                        await self.core.apply_points(
                            conn, uid, 20, "task", "submission", "two", f"same-key:{uid}"
                        )
                    except RuntimeError as exc:
                        conflict = "idempotency-key conflict" in str(exc)
                    else:
                        conflict = False
            async with self.core.db_pool.acquire() as conn:
                points = await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)
                rows = await conn.fetchval("SELECT COUNT(*) FROM points_ledger WHERE user_id=$1", uid)
            return first, conflict, points, rows

        first, conflict, points, rows = self.run_async(run())
        self.assertTrue(first["applied"])
        self.assertTrue(conflict)
        self.assertEqual(points, 10)
        self.assertEqual(rows, 1)

    def test_replayed_monetag_ymid_pays_once(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 710_000_000_000
        ymid = f"{uid:032x}"[-32:]
        self.track(uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0)", uid)
                await conn.execute(
                    "INSERT INTO monetag_ad_sessions(ymid, user_id) VALUES($1,$2)", ymid, uid)
            secret = os.environ["MONETAG_POSTBACK_SECRET"]
            request = Request(secret=secret, ymid=ymid, zone_id="12401546", event_type="impression", reward_event_type="valued")
            first = await self.api.monetag_postback(request)
            second = await self.api.monetag_postback(request)
            async with self.core.db_pool.acquire() as conn:
                points = await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)
                count = await conn.fetchval("SELECT COUNT(*) FROM points_ledger WHERE user_id=$1", uid)
            return first.text, second.text, points, count

        first, second, points, count = self.run_async(run())
        self.assertEqual(first, "OK")
        self.assertIn("Already processed", second)
        self.assertEqual(points, 10)
        self.assertEqual(count, 1)

    def test_replayed_and_stale_adsun_timestamps_do_not_pay(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 720_000_000_000
        self.track(uid)
        fresh = int(time.time())
        stale = fresh - (20 * 60)

        async def call(stamp):
            secret = os.environ["ADSUN_REWARD_SECRET"]
            request = Request(secret=secret, userid=str(uid), block="50410", timestamp=str(stamp))
            response = await self.api.adsun_reward(request)
            return response.status, response.text

        async def points():
            async with self.core.db_pool.acquire() as conn:
                return await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0)", uid)
            stale_status, stale_text = await call(stale)
            after_stale = await points()
            fresh_status, _fresh_text = await call(fresh)
            after_fresh = await points()
            replay_status, _replay_text = await call(fresh)
            after_replay = await points()
            return stale_status, stale_text, after_stale, fresh_status, after_fresh, replay_status, after_replay

        stale_status, stale_text, after_stale, fresh_status, after_fresh, replay_status, after_replay = self.run_async(run())
        self.assertEqual(stale_status, 400)
        self.assertEqual(stale_text, "Stale timestamp")
        self.assertEqual(after_stale, 0)
        self.assertEqual(fresh_status, 200)
        self.assertEqual(after_fresh, 10)
        self.assertEqual(replay_status, 200)
        self.assertEqual(after_replay, 10)

    def test_twenty_first_ad_pays_zero(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 730_000_000_000
        self.track(uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                await conn.execute("INSERT INTO users(user_id, points) VALUES($1,0)", uid)
            results = []
            for index in range(21):
                async with self.core.db_pool.acquire() as conn:
                    async with conn.transaction():
                        results.append(await self.core.grant_rewarded_ad(conn, uid, "ad_monetag", f"{uid}-{index}"))
            async with self.core.db_pool.acquire() as conn:
                points = await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)
                rows = await conn.fetchval("SELECT COUNT(*) FROM points_ledger WHERE user_id=$1", uid)
            return results, points, rows

        results, points, rows = self.run_async(run())
        self.assertEqual([item["status"] for item in results[:20]], ["paid"] * 20)
        self.assertEqual(results[20]["status"], "capped")
        self.assertEqual(results[20]["delta"], 0)
        self.assertEqual(points, 200)
        self.assertEqual(rows, 21)

    def test_referral_pays_once_including_mini_app_start_param_and_skips_banned_referrer(self):
        base = int(time.time() * 1000) % 1_000_000_000_000 + 740_000_000_000
        referrer, child, mini_child, banned, banned_child = [base + offset for offset in range(5)]
        self.track(referrer, child, mini_child, banned, banned_child)
        token = os.environ["BOT_TOKEN"]

        def init_data(user_id, start_param):
            pairs = {
                "auth_date": str(int(time.time())),
                "query_id": "ledger",
                "start_param": start_param,
                "user": json.dumps({"id": user_id, "first_name": "Ada"}),
            }
            check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
            secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
            pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
            return urllib.parse.urlencode(pairs)

        async def points(uid):
            async with self.core.db_pool.acquire() as conn:
                return await conn.fetchval("SELECT points FROM users WHERE user_id=$1", uid)

        async def run():
            async with self.core.db_pool.acquire() as conn:
                await conn.execute("INSERT INTO users(user_id, points, is_banned) VALUES($1,0,FALSE)", referrer)
                await conn.execute("INSERT INTO users(user_id, points, is_banned) VALUES($1,0,TRUE)", banned)
            await self.core.register_user(child, referrer)
            await self.core.register_user(child, referrer)
            after_repeat = await points(referrer)
            parsed = self.api.telegram_user_from_init_data(init_data(mini_child, f"ref_{referrer}"))
            await self.core.register_user(mini_child, self.core.referral_id_from_start_param(parsed["start_param"]))
            await self.core.register_user(mini_child, self.core.referral_id_from_start_param(parsed["start_param"]))
            after_mini = await points(referrer)
            referrals = None
            async with self.core.db_pool.acquire() as conn:
                referrals = await conn.fetchval(
                    "SELECT COUNT(*) FROM points_ledger WHERE user_id=$1 AND reason='referral'", referrer)
            await self.core.register_user(banned_child, banned)
            banned_points = await points(banned)
            async with self.core.db_pool.acquire() as conn:
                paid = await conn.fetchval("SELECT referral_paid FROM users WHERE user_id=$1", banned_child)
            return after_repeat, after_mini, referrals, banned_points, paid

        after_repeat, after_mini, referrals, banned_points, paid = self.run_async(run())
        self.assertEqual(after_repeat, 10)
        self.assertEqual(after_mini, 20)
        self.assertEqual(referrals, 2)
        self.assertEqual(banned_points, 0)
        self.assertFalse(paid)

    def test_finance_returns_403_for_non_admin_and_stays_off_user_pages(self):
        uid = int(time.time() * 1000) % 1_000_000_000_000 + 750_000_000_000
        self.track(uid)
        token = os.environ["BOT_TOKEN"]

        def init_data(user_id):
            pairs = {
                "auth_date": str(int(time.time())),
                "query_id": "finance",
                "user": json.dumps({"id": user_id, "first_name": "Ada"}),
            }
            check = "\n".join(f"{key}={value}" for key, value in sorted(pairs.items()))
            secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
            pairs["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
            return urllib.parse.urlencode(pairs)

        async def run():
            from aiohttp.test_utils import TestClient, TestServer
            application = await self.api.create_web_app()
            client = TestClient(TestServer(application))
            await client.start_server()
            try:
                headers = {"X-Telegram-Init-Data": init_data(uid)}
                finance = await client.get("/api/admin/finance", headers=headers)
                finance_text = await finance.text()
                history = await client.get("/api/history", headers=headers)
                history_text = await history.text()
                me = await client.get("/api/me", headers=headers)
                me_text = await me.text()
                page = await client.get("/")
                page_text = await page.text()
                admin_headers = {"X-Telegram-Init-Data": init_data(next(iter(self.core.ADMIN_IDS)))}
                allowed = await client.get("/api/admin/finance", headers=admin_headers)
                allowed_text = await allowed.text()
                return (
                    finance.status, finance_text, history.status, history_text,
                    me.status, me_text, page.status, page_text, allowed.status, allowed_text,
                )
            finally:
                await client.close()

        status, body, history_status, history_body, me_status, me_body, page_status, page, allowed_status, allowed_body = self.run_async(run())
        self.assertEqual(status, 403)
        self.assertIn("Admin access required", body)
        for secret in ("user_liability_usdt", "platform_revenue_usdt", "advertiser_available_usdt", "advertiser_reserved_usdt"):
            self.assertNotIn(secret, body)
            self.assertNotIn(secret, history_body)
            self.assertNotIn(secret, me_body)
        self.assertEqual(history_status, 200)
        self.assertEqual(me_status, 200)
        self.assertEqual(page_status, 200)
        self.assertIn("Only admins can see this.", page)
        self.assertNotIn("platform revenue", page.lower())
        self.assertNotIn("point liability", page.lower())
        self.assertIn('<div id="financeBody"></div>', page)
        self.assertEqual(allowed_status, 200)
        self.assertIn("user_liability_usdt", allowed_body)
        self.assertIn("platform_revenue_usdt", allowed_body)
