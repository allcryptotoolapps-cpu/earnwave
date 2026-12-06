import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class HelpCenterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / "help_center.py").read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_seeded_faqs_cover_core_user_workflows(self):
        seed = next(node for node in self.tree.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_SEED" for t in node.targets))
        values = ast.literal_eval(seed.value)
        categories = {item[0] for item in values}
        self.assertTrue({"points", "deposit", "withdrawal", "campaigns", "referral", "vip", "support", "ads"} <= categories)
        self.assertGreaterEqual(len(values), 10)

    def test_faq_seed_has_bilingual_questions_and_answers(self):
        seed = next(node for node in self.tree.body if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "_SEED" for t in node.targets))
        for item in ast.literal_eval(seed.value):
            with self.subTest(category=item[0], question=item[1]):
                self.assertEqual(len(item), 5)
                self.assertTrue(all(str(value).strip() for value in item))

    def test_routes_are_registered(self):
        for route in ("/api/help/faqs", "/api/admin/help/faqs", "/api/admin/help/faqs/{faq_id}"):
            with self.subTest(route=route):
                self.assertIn(route, self.source)
        self.assertIn('app.router.add_post("/api/admin/help/faqs"', self.source)
        self.assertIn('app.router.add_delete("/api/admin/help/faqs/{faq_id}"', self.source)

    def test_admin_writes_are_audited(self):
        self.assertIn("INSERT INTO admin_audit_log", self.source)
        self.assertIn("create_help_faq", self.source)
        self.assertIn("update_help_faq", self.source)
        self.assertIn("delete_help_faq", self.source)


if __name__ == "__main__":
    unittest.main()
