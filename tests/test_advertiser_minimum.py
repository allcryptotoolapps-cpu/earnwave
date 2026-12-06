import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AdvertiserMinimumContractTests(unittest.TestCase):
    def test_advertiser_minimum_is_five_usdt_across_entry_points(self):
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        main = (ROOT / "main.py").read_text(encoding="utf-8")
        self.assertIn('core.get_setting("adv_min_withdraw","5")', app)
        self.assertIn("('referral_bonus','10'),('adv_min_withdraw','5'),", main)
        self.assertIn('get_setting("adv_min_withdraw","5")', main)
        self.assertNotIn('adv_min_withdraw","10"', app)
        self.assertNotIn('adv_min_withdraw","10"', main)


if __name__ == "__main__":
    unittest.main()
