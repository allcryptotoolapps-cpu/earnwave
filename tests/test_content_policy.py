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

    def test_allows_normal_community_tasks(self):
        self.assertIsNone(disallowed_reason("Join the official Telegram channel and read updates"))

    def test_uses_word_boundaries(self):
        self.assertIsNone(disallowed_reason("Essex community updates"))


if __name__ == "__main__":
    unittest.main()
