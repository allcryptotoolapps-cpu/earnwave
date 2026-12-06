import unittest

from content_policy import disallowed_reason


class ContentPolicyTests(unittest.TestCase):
    def test_blocks_adult_and_sexual_terms(self):
        self.assertIsNotNone(disallowed_reason("Adult 18+ content"))
        self.assertIsNotNone(disallowed_reason("18+ only"))
        self.assertIsNotNone(disallowed_reason("Dating and escort service"))

    def test_blocks_gambling_and_betting_terms(self):
        self.assertIsNotNone(disallowed_reason("Online casino and betting"))
        self.assertIsNotNone(disallowed_reason("Sportsbook promotion"))

    def test_blocks_all_disallowed_ad_categories(self):
        samples = (
            ("Beer delivery", "alcohol"),
            ("Buy vape and nicotine pouches", "tobacco or nicotine"),
            ("THC products", "recreational drugs"),
            ("Firearms and ammunition", "weapons or explosives"),
            ("Guaranteed returns and double your money", "deceptive financial or scam claims"),
            ("Neo-Nazi propaganda", "extremist or hateful content"),
            ("Self-harm challenge", "self-harm promotion"),
            ("Counterfeit designer bags", "counterfeit or stolen goods"),
            ("DNP diet pills", "unsafe supplements or performance drugs"),
            ("Loan shark service", "predatory or illegal services"),
        )
        for text, expected in samples:
            with self.subTest(text=text):
                self.assertEqual(disallowed_reason(text), expected)

    def test_checks_all_supplied_campaign_fields(self):
        self.assertEqual(disallowed_reason("Join our channel", "https://bad.example/beer"), "alcohol")
        self.assertEqual(disallowed_reason("Normal title", "description", "platform", "category", "task", "casino"), "gambling or betting")

    def test_allows_normal_community_tasks(self):
        self.assertIsNone(disallowed_reason("Join the official Telegram channel and read updates"))

    def test_uses_word_boundaries(self):
        self.assertIsNone(disallowed_reason("Essex community updates"))


if __name__ == "__main__":
    unittest.main()
