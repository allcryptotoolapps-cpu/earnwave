import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MAIN = (ROOT / "main.py").read_text(encoding="utf-8")
APP = (ROOT / "app.py").read_text(encoding="utf-8")
WEB = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


class PointsLedgerContractTests(unittest.TestCase):
    def test_ledger_table_and_opening_balance_migration_exist(self):
        self.assertIn("CREATE TABLE IF NOT EXISTS points_ledger", MAIN)
        self.assertIn("opening-balance:", MAIN)
        self.assertIn("ON CONFLICT(idempotency_key) DO NOTHING", MAIN)

    def test_only_ledger_helper_updates_user_points(self):
        mutations = re.findall(r"UPDATE\\s+users\\s+SET\\s+points\\s*=", MAIN, re.I)
        self.assertEqual(len(mutations), 1)
        self.assertIn("async def apply_points_change", MAIN)
        self.assertNotRegex(APP, r"UPDATE\\s+users\\s+SET\\s+points\\s*=")

    def test_reward_and_debit_paths_use_stable_idempotency_keys(self):
        for key in (
            "referral:", "task-submission:", "withdrawal-request:",
            "withdrawal-refund:", "campaign-join:", "monetag:", "adsun:",
            "admin-adjustment:",
        ):
            self.assertIn(key, MAIN + APP)

    def test_user_can_view_points_activity(self):
        self.assertIn('app.router.add_get("/api/points/history", api_points_history)', APP)
        self.assertIn('api("/api/points/history")', WEB)
        self.assertIn('id="pointsHistoryList"', WEB)


if __name__ == "__main__":
    unittest.main()
