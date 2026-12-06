import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class VipPlanContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = (ROOT / "app_database.py").read_text(encoding="utf-8")
        cls.app = (ROOT / "app.py").read_text(encoding="utf-8")
        cls.frontend = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

    def test_database_seeds_only_the_fixed_365_day_59_star_plan(self):
        self.assertIn("'vip_experience','VIP Experience','VIP MEMBER','gold',365,59,TRUE", self.schema)
        self.assertIn("allow_usdt=FALSE,allow_points=FALSE", self.schema)
        self.assertIn("is_active=(code='vip_experience')", self.schema)
        self.assertIn("priority_support_enabled=FALSE,early_access_enabled=FALSE", self.schema)

    def test_admin_plan_save_cannot_change_price_duration_or_add_tiers(self):
        start = self.app.index("async def admin_vip_plan_save")
        end = self.app.index("\n\nasync def admin_vip_test_access_get", start)
        handler = self.app[start:end]
        self.assertIn("if code != \"vip_experience\"", handler)
        self.assertIn("duration_days=365,price_stars=59,allow_stars=TRUE", handler)
        self.assertIn("allow_usdt=FALSE,allow_points=FALSE", handler)
        self.assertIn("UPDATE vip_plans SET is_active=FALSE WHERE code<>'vip_experience'", handler)

    def test_checkout_creates_telegram_stars_invoice_only_for_the_single_plan(self):
        start = self.app.index("async def api_membership_purchase")
        end = self.app.index("\n\nasync def vip_stars_pre_checkout", start)
        handler = self.app[start:end]
        self.assertIn('if code != "vip_experience"', handler)
        self.assertIn('currency="XTR"', handler)
        self.assertIn("LabeledPrice", handler)
        self.assertIn("vip_stars_orders", handler)

    def test_pre_checkout_checks_user_payload_currency_amount_and_fixed_term(self):
        start = self.app.index("async def vip_stars_pre_checkout")
        end = self.app.index("\n\nasync def vip_stars_successful_payment", start)
        handler = self.app[start:end]
        for required in (
            'uid!=query.from_user.id',
            'query.currency!="XTR"',
            'row["invoice_payload"]==query.invoice_payload',
            'row["plan_code"]=="vip_experience"',
            'int(row["amount_stars"])==59',
            'int(row["duration_days"])==365',
            'int(query.total_amount)==59',
        ):
            with self.subTest(required=required):
                self.assertIn(required, handler)

    def test_membership_activates_only_from_successful_payment_and_prevents_charge_reuse(self):
        start = self.app.index("async def vip_stars_successful_payment")
        end = self.app.index("\n\nasync def vip_stars_pay_support", start)
        handler = self.app[start:end]
        self.assertIn('payment.currency=="XTR"', handler)
        self.assertIn("SELECT is_banned FROM users WHERE user_id=$1", handler)
        self.assertIn("not user_is_banned", handler)
        self.assertIn('int(payment.total_amount)==59', handler)
        self.assertIn("activate_vip_membership(", handler)
        self.assertIn("telegram_payment_charge_id=$1", handler)
        self.assertIn("WHERE order_id=$4 AND status='pending'", handler)
        self.assertIn("refund_star_payment(", handler)
        self.assertIn("F.successful_payment", self.app)

    def test_admin_can_retry_failed_vip_stars_refunds(self):
        start = self.app.index("async def admin_vip_stars_refund")
        end = self.app.index("\n\nasync def admin_vip_payments", start)
        handler = self.app[start:end]
        self.assertIn('row["status"] not in ("paid","refund_pending")', handler)
        self.assertIn('WHERE order_id=$1 AND status=\'refund_pending\'', handler)
        self.assertIn("refund_pending; you can retry the refund", handler)
        self.assertNotIn("SET status='paid' WHERE order_id=$1 AND status='refund_pending'", handler)
        self.assertIn('o.status==="refund_pending"', self.frontend)
        self.assertIn('"Retry Refund"', self.frontend)

    def test_vip_visual_controls_cover_app_wide_effects_themes_and_profile_frames(self):
        for option in ('data-effect="rain"', 'data-effect="snow"', 'data-effect="galaxy"', 'data-effect="aurora"'):
            with self.subTest(option=option):
                self.assertIn(option, self.frontend)
        for option in ('data-frame="halo"', 'data-frame="filigree"', 'data-frame="crown"', 'data-frame="monolith"'):
            with self.subTest(option=option):
                self.assertIn(option, self.frontend)
        for option in ('data-theme-choice="aurora"', 'data-theme-choice="crimson"',
                       'data-theme-choice="celestial"', 'data-theme-choice="glacier"'):
            with self.subTest(option=option):
                self.assertIn(option, self.frontend)
        self.assertIn('id="vipLiveEffect"', self.frontend)
        self.assertIn('id="vipHeroBadge"', self.frontend)

    def test_vip_is_cosmetic_only_and_has_no_earning_or_ad_limit_perks(self):
        self.assertIn("It does not increase earning limits or Points rewards.", self.frontend)
        self.assertIn("VIP Membership is a digital service inside Telegram and is payable exclusively with Telegram Stars.", self.frontend)
        self.assertIn("benefits=ARRAY['App-wide live effects'", self.app)


if __name__ == "__main__":
    unittest.main()
