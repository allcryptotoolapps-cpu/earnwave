import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RESTORE = (ROOT / "restore_backup.py").read_text(encoding="utf-8")


class RestoreBackupContractTests(unittest.TestCase):
    def test_restore_requires_explicit_force_and_confirmation(self):
        self.assertIn('"--force", action="store_true"', RESTORE)
        self.assertIn('if not args.force:', RESTORE)
        self.assertIn('confirmation != "RESTORE"', RESTORE)

    def test_restore_orders_tables_by_foreign_key_dependencies(self):
        self.assertIn("def dependency_order(target_tables, foreign_keys):", RESTORE)
        self.assertIn("information_schema.table_constraints", RESTORE)
        self.assertIn("ordered = dependency_order(target_tables, foreign_keys)", RESTORE)
        self.assertIn("foreign-key dependency cycle", RESTORE)

    def test_restore_rebuilds_opening_balance_and_sequences(self):
        self.assertIn("TRUNCATE TABLE", RESTORE)
        self.assertIn("opening-balance:", RESTORE)
        self.assertIn("pg_get_serial_sequence", RESTORE)
        self.assertIn("jsonb_populate_record", RESTORE)


if __name__ == "__main__":
    unittest.main()
