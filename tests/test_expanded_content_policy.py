import unittest

import content_policy


class ExpandedContentPolicyTests(unittest.TestCase):
    def test_blocks_prohibited_advertiser_categories(self):
        cases = {
            "adult 18+ dating offer": "adult or sexual content",
            "casino betting bonus": "gambling or betting",
            "vodka and beer promotion": "alcohol",
            "vape nicotine store": "tobacco or nicotine",
            "cannabis products": "recreational drugs",
            "firearms ammunition": "weapons or explosives",
            "guaranteed profit ponzi": "deceptive financial or scam claims",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(content_policy.disallowed_reason(value), expected)

    def test_allows_neutral_campaign_copy(self):
        self.assertIsNone(content_policy.disallowed_reason("Learn English with daily lessons", "Education", "https://example.com"))

    def test_filter_is_not_mistaken_for_full_creative_review(self):
        source = open("content_policy.py", encoding="utf-8").read()
        self.assertIn("cannot inspect linked", source)
        self.assertIn("manual admin approval", source)


if __name__ == "__main__":
    unittest.main()
