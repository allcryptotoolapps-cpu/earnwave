import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LaunchReadinessContractTests(unittest.TestCase):
    def test_help_center_is_initialized_registered_and_restorable(self):
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        restore = (ROOT / "restore_backup.py").read_text(encoding="utf-8")
        self.assertIn("import help_center", app)
        self.assertIn("await help_center.setup_database(core)", app)
        self.assertIn("help_center.register_routes(app, core, require_admin)", app)
        self.assertIn("await web_app.help_center.setup_database(core)", restore)

    def test_restore_and_app_startup_share_the_complete_inline_schema(self):
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        restore = (ROOT / "restore_backup.py").read_text(encoding="utf-8")
        schema = (ROOT / "app_database.py").read_text(encoding="utf-8")
        self.assertIn("import app_database", app)
        self.assertIn("await app_database.setup_database(core)", app)
        self.assertIn("await web_app.app_database.setup_database(core)", restore)
        self.assertIn("CREATE TABLE IF NOT EXISTS vip_stars_orders", schema)
        self.assertIn("CREATE TABLE IF NOT EXISTS admin_audit_log", schema)

    def test_finance_reconciliation_covers_critical_ledger_cross_checks(self):
        finance = (ROOT / "finance_reconciliation.py").read_text(encoding="utf-8")
        for key in (
            "point_ledger_balance_mismatch",
            "campaign_finance_unbalanced",
            "campaign_reserved_wallet_mismatch",
            "approved_deposit_invoice_mismatch",
            "withdrawal_hold_ledger_mismatch",
            "scheduled_backup_stale",
        ):
            with self.subTest(key=key):
                self.assertIn(key, finance)

    def test_withdrawal_reconciliation_excludes_pre_ledger_legacy_requests(self):
        finance = (ROOT / "finance_reconciliation.py").read_text(encoding="utf-8")
        self.assertIn("w.created_at >= COALESCE((SELECT MIN(created_at) FROM points_ledger),NOW())", finance)
        self.assertIn("holds.hold_count<>1", finance)

    def test_finance_api_exposes_withdrawal_and_platform_liabilities(self):
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn("user_withdrawal_liability_usdt", app)
        self.assertIn("total_user_liability_usdt", app)
        self.assertIn("advertiser_withdrawal_liability_usdt", app)
        self.assertIn("total_platform_liabilities_usdt", app)

    def test_admin_audit_records_transition_details(self):
        app = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn('"reason":reason or "No reason supplied"', app)
        self.assertIn('"before_status":"pending","after_status":"approved"', app)
        self.assertIn('"before_status":"approved","after_status":"paid"', app)

    def test_scheduled_backup_verifies_uploaded_object_and_applies_retention(self):
        backup = (ROOT / "scheduled_backup.py").read_text(encoding="utf-8")
        self.assertIn('client.get_object(Bucket=os.environ["S3_BUCKET"], Key=key)', backup)
        self.assertIn("stored_digest != digest", backup)
        self.assertIn("BACKUP_RETENTION_DAYS", backup)
        self.assertIn("ORDER BY kcu.ordinal_position", backup)
        self.assertIn("jsonb_agg(to_jsonb(t) ORDER BY", backup)

    def test_scheduled_backup_preserves_exact_numeric_values(self):
        backup = (ROOT / "scheduled_backup.py").read_text(encoding="utf-8")
        self.assertIn("from decimal import Decimal", backup)
        self.assertIn("json.loads(rows, parse_float=Decimal)", backup)

    def test_campaign_destination_and_creative_are_held_for_manual_review(self):
        campaigns = (ROOT / "campaign_discovery.py").read_text(encoding="utf-8")
        self.assertIn("VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,'pending',TRUE)", campaigns)
        self.assertIn("SELECT campaign_id,advertiser_id,title,description,platform,category,", campaigns)
        self.assertIn("target_url,image_url", campaigns)

    def test_ad_report_categories_cover_expanded_prohibited_content(self):
        safety = (ROOT / "ad_safety.py").read_text(encoding="utf-8")
        for category in ("extremism", "self_harm", "counterfeit", "unsafe_supplements", "illegal_services"):
            with self.subTest(category=category):
                self.assertIn(category, safety)

    def test_provider_exclusion_policy_is_configurable_and_audited(self):
        ads = (ROOT / "advanced_ads.py").read_text(encoding="utf-8")
        self.assertIn("provider_exclusions", ads)
        self.assertIn("predatory_loans", ads)
        self.assertIn("update_ad_provider_policy", ads)

    def test_daily_backup_uses_the_database_secret_documented_for_operators(self):
        workflow = (ROOT / ".github" / "workflows" / "daily-backup.yml").read_text(encoding="utf-8")
        docs = (ROOT / "docs" / "operations-backup.md").read_text(encoding="utf-8")
        self.assertIn("secrets.EARNWAVE_DATABASE_URL", workflow)
        self.assertIn("`EARNWAVE_DATABASE_URL`", docs)
        for secret in (
            "BACKUP_S3_BUCKET",
            "BACKUP_S3_ENDPOINT_URL",
            "BACKUP_AWS_ACCESS_KEY_ID",
            "BACKUP_AWS_SECRET_ACCESS_KEY",
        ):
            with self.subTest(secret=secret):
                self.assertIn(f"secrets.{secret}", workflow)
                self.assertIn(f"`{secret}`", docs)


if __name__ == "__main__":
    unittest.main()
