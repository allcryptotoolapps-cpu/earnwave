import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "app.py").read_text(encoding="utf-8")
WEB = (ROOT / "web" / "index.html").read_text(encoding="utf-8")


class FrontendStartupTests(unittest.TestCase):
    def test_startup_does_not_touch_missing_nodes(self):
        """A missing element must not abort the script before the app paints.

        The Dec 2026 merge kept getElementById(...).addEventListener for nodes
        the HTML no longer contained, so the Mini App froze on Connecting.
        """
        unguarded = re.findall(
            r'getElementById\((["\'])([^"\']+)\1\)\s*(?!\?)\.',
            WEB,
        )
        self.assertEqual(unguarded, [])
        ids = set(re.findall(r'id="([^"]+)"', WEB))
        for element_id in (
            "connection", "balance", "usdtValue", "campaignTarget",
            "campaignReward", "taskList", "homeHistory", "historyList",
        ):
            self.assertIn(element_id, ids)

    def test_sections_stay_visible_without_animation(self):
        compact = re.sub(r"\s+", "", WEB)
        self.assertIn(".section{display:none", compact)
        self.assertIn(".section.active{display:block", compact)
        self.assertNotIn(".section{opacity:0", compact)
        self.assertIn("prefers-reduced-motion:reduce", compact)

    def test_telegram_webview_hooks_are_present(self):
        self.assertIn("telegram-web-app.js", WEB)
        self.assertIn("tg.ready()", WEB)
        self.assertIn("tg.expand()", WEB)
        self.assertIn("HapticFeedback", WEB)
        self.assertIn("themeParams", WEB)
        self.assertIn("viewportStableHeight", WEB)
        self.assertIn("safeAreaInset", WEB)
        self.assertIn("X-Telegram-Init-Data", WEB)
        self.assertIn("downloadDatabaseBackup()", WEB)

    def test_launcher_listens_before_telegram_and_polls_the_bot(self):
        main = APP[APP.index("async def main"):]
        self.assertLess(main.index("site.start()"), main.index("set_chat_menu_button"))
        self.assertIn("start_polling", APP)
        self.assertIn("handle_signals=False", APP)
        self.assertIn("close_bot_session=False", APP)
