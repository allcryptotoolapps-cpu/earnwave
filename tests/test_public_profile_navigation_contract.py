import unittest
from pathlib import Path


class PublicProfileNavigationContractTests(unittest.TestCase):
    def test_profile_and_back_handlers_are_wired(self):
        html = Path("web/index.html").read_text(encoding="utf-8")
        self.assertIn("function handleTelegramBack", html)
        self.assertIn("function syncTelegramBackButton", html)
        self.assertIn('event.key === "Escape"', html)
        self.assertIn('tg.BackButton.onClick(handleTelegramBack)', html)
        self.assertIn('if(focused&&/INPUT|TEXTAREA|SELECT/.test(focused.tagName))', html)


if __name__ == "__main__":
    unittest.main()
