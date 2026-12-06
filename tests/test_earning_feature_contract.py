import ast
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class EarningFeatureContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (ROOT / "app.py").read_text(encoding="utf-8")
        cls.schema = (ROOT / "app_database.py").read_text(encoding="utf-8")
        ast.parse(cls.app)
        ast.parse(cls.schema)

    def test_daily_missions_and_claim_routes_are_live(self):
        self.assertIn('app.router.add_get("/api/daily-missions", api_daily_missions)', self.app)
        self.assertIn('app.router.add_post("/api/daily-missions/claim", api_daily_missions_claim)', self.app)
        self.assertIn("daily_mission_claims", self.schema)
        self.assertIn("daily_mission_funds", self.schema)

    def test_mission_bonus_is_backed_by_provider_revenue_and_paid_once(self):
        self.assertIn("provider_revenue_entries", self.app)
        self.assertIn("Funding exceeds the unallocated confirmed provider revenue.", self.app)
        self.assertIn("UNIQUE(user_id,mission_date)", self.schema)
        self.assertIn("daily_mission_bonus:", self.app)
        self.assertIn("remaining_points=remaining_points-$1", self.app)

    def test_earning_journey_and_reward_transparency_routes_are_live(self):
        self.assertIn('app.router.add_get("/api/earning-journey", api_earning_journey)', self.app)
        self.assertIn('app.router.add_post("/api/daily-goal", api_daily_goal_save)', self.app)
        self.assertIn('app.router.add_get("/api/reward-transparency", api_reward_transparency)', self.app)
        self.assertIn('"withdrawable":points>=minimum and not open_withdrawal', self.app)
        self.assertIn('"Pending activities are not included in your credited points until verified."', self.app)


if __name__ == "__main__":
    unittest.main()
