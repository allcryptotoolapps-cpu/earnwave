import unittest

import help_center


class HelpCenterTests(unittest.TestCase):
    def test_seeded_faqs_cover_core_user_workflows(self):
        categories = {item[0] for item in help_center._SEED}
        self.assertTrue({"points", "deposit", "withdrawal", "campaigns", "referral", "vip", "support", "ads"} <= categories)
        self.assertGreaterEqual(len(help_center._SEED), 10)

    def test_faq_seed_has_bilingual_questions_and_answers(self):
        for category, question_en, answer_en, question_bn, answer_bn in help_center._SEED:
            with self.subTest(category=category, question=question_en):
                self.assertTrue(question_en.strip())
                self.assertTrue(answer_en.strip())
                self.assertTrue(question_bn.strip())
                self.assertTrue(answer_bn.strip())

    def test_routes_are_registered(self):
        class App(dict):
            def __init__(self):
                super().__init__()
                self.routes = []
                self.router = self
            def add_get(self, path, handler):
                self.routes.append(("GET", path))
            def add_post(self, path, handler):
                self.routes.append(("POST", path))
            def add_delete(self, path, handler):
                self.routes.append(("DELETE", path))

        app = App()
        async def require_admin(request):
            return 123
        help_center.register_routes(app, object(), require_admin)
        self.assertIn(("GET", "/api/help/faqs"), app.routes)
        self.assertIn(("GET", "/api/admin/help/faqs"), app.routes)
        self.assertIn(("POST", "/api/admin/help/faqs"), app.routes)
        self.assertIn(("DELETE", "/api/admin/help/faqs/{faq_id}"), app.routes)


if __name__ == "__main__":
    unittest.main()
