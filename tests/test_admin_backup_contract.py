import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.py").read_text(encoding="utf-8")
WEB = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


class AdminBackupContractTests(unittest.TestCase):
    def test_backup_is_admin_only_and_read_only(self):
        self.assertIn("async def admin_database_backup(request):", APP)
        start = APP.index("async def admin_database_backup(request):")
        end = APP.index("async def admin_summary(request):", start)
        handler = APP[start:end]
        self.assertIn("await require_admin(request)", handler)
        self.assertIn("jsonb_agg(to_jsonb(t))", handler)
        self.assertIn("gzip.compress(raw", handler)
        self.assertNotIn("INSERT INTO", handler)
        self.assertNotIn("UPDATE ", handler)
        self.assertNotIn("DELETE ", handler)

    def test_admin_can_download_backup(self):
        self.assertIn('app.router.add_get("/api/admin/backup", admin_database_backup)', APP)
        self.assertIn("downloadDatabaseBackup()", WEB)
        self.assertIn("X-Telegram-Init-Data", WEB)


if __name__ == "__main__":
    unittest.main()
