import ast
import unittest
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MAIN_SOURCE = (ROOT / "main.py").read_text(encoding="utf-8")


def load_budget_helper():
    tree = ast.parse(MAIN_SOURCE)
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "campaign_budget_breakdown"
    )
    namespace = {"Decimal": Decimal, "ROUND_DOWN": ROUND_DOWN, "ROUND_UP": ROUND_UP}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), namespace)
    return namespace["campaign_budget_breakdown"]


class CampaignCommissionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.calculate = staticmethod(load_budget_helper())

    def test_admin_vip_test_access_is_included_in_entitlements(self):
        app_source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertEqual(app_source.count("async def user_has_vip_entitlement"), 1)
        helper_start = app_source.index("async def user_has_vip_entitlement")
        helper_end = app_source.index("\nasync def ", helper_start + 10)
        helper = app_source[helper_start:helper_end]
        self.assertIn("vip_test_access", helper)
        self.assertIn("vip_memberships", helper)
        schema_source = (ROOT / "app_database.py").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS vip_test_access", schema_source)
        self.assertIn('/api/admin/vip-test-access', app_source)

    def test_campaign_modules_parse(self):
        for filename in ("main.py", "app.py", "campaign_discovery.py"):
            ast.parse((ROOT / filename).read_text(encoding="utf-8"), filename=filename)

    def test_one_dollar_reward_pool_requires_one_twenty_five_gross(self):
        gross, reward_pool, commission = self.calculate(Decimal("0.01"), 100, Decimal("20"))
        self.assertEqual(gross, Decimal("1.25000000"))
        self.assertEqual(reward_pool, Decimal("1.00000000"))
        self.assertEqual(commission, Decimal("0.25000000"))

    def test_three_cent_reward_is_split_without_precision_loss(self):
        gross, reward_pool, commission = self.calculate(Decimal("0.03"), 10, Decimal("20"))
        self.assertEqual(gross, Decimal("0.37500000"))
        self.assertEqual(reward_pool, Decimal("0.30000000"))
        self.assertEqual(commission, Decimal("0.07500000"))

    def test_zero_commission_leaves_full_reward_pool(self):
        gross, reward_pool, commission = self.calculate(Decimal("0.03"), 10, Decimal("0"))
        self.assertEqual(gross, Decimal("0.30000000"))
        self.assertEqual(reward_pool, Decimal("0.30000000"))
        self.assertEqual(commission, Decimal("0E-8"))

    def test_commission_cannot_reach_one_hundred_percent(self):
        with self.assertRaises(ValueError):
            self.calculate(Decimal("0.01"), 10, Decimal("100"))


if __name__ == "__main__":
    unittest.main()


class ExactRewardPointConversionTests(unittest.TestCase):
    def test_campaign_rewards_must_convert_to_whole_points(self):
        from decimal import Decimal
        import ast
        source = (ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "usdt_to_points_exact")
        namespace = {"Decimal": Decimal, "POINTS_PER_USDT": Decimal("1000")}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "main.py", "exec"), namespace)
        convert = namespace["usdt_to_points_exact"]
        self.assertEqual(convert(Decimal("0.01")), 10)
        self.assertEqual(convert(Decimal("1.234")), 1234)
        with self.assertRaises(ValueError):
            convert(Decimal("0.0101"))

class FakeCampaignFinanceConnection:
    def __init__(self):
        self.rows = {}

    async def fetchrow(self, query, *args):
        normalized = " ".join(query.split())
        if normalized.startswith("INSERT INTO campaign_finance_ledger"):
            (campaign_id, campaign_type, advertiser_id, user_id, event_type,
             account, amount, reference, key) = args
            if key in self.rows:
                return None
            self.rows[key] = {
                "campaign_id": campaign_id,
                "campaign_type": campaign_type,
                "advertiser_id": advertiser_id,
                "user_id": user_id,
                "event_type": event_type,
                "account": account,
                "amount": amount,
                "reference": reference,
            }
            return {"ledger_id": len(self.rows)}
        if normalized.startswith("SELECT campaign_id,campaign_type"):
            return self.rows.get(args[0])
        raise AssertionError(f"Unexpected SQL in fake connection: {normalized}")


class CampaignFinanceLedgerIdempotencyTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse(MAIN_SOURCE)
        node = next(
            item for item in tree.body
            if isinstance(item, ast.AsyncFunctionDef) and item.name == "record_campaign_finance"
        )
        namespace = {"Decimal": Decimal}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), namespace)
        cls.record = staticmethod(namespace["record_campaign_finance"])

    async def test_exact_retry_is_idempotent_but_amount_collision_is_rejected(self):
        conn = FakeCampaignFinanceConnection()
        first = await self.record(
            conn, 17, 101, "campaign_fund", "advertiser_available",
            Decimal("-1.25000000"), "created", campaign_type="discovery"
        )
        retry = await self.record(
            conn, 17, 101, "campaign_fund", "advertiser_available",
            Decimal("-1.25000000"), "created", campaign_type="discovery"
        )
        self.assertEqual(first, {"applied": True})
        self.assertEqual(retry, {"applied": False})
        self.assertEqual(len(conn.rows), 1)

        with self.assertRaisesRegex(RuntimeError, "idempotency-key conflict"):
            await self.record(
                conn, 17, 101, "campaign_fund", "advertiser_available",
                Decimal("-9.99000000"), "created", campaign_type="discovery"
            )
        self.assertEqual(len(conn.rows), 1)
