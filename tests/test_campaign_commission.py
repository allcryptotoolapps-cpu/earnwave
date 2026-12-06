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
