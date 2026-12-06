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
            "campaignReward", "homeUnread", "notificationList", "historyList", "notifications", "activity", "leaderboard",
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

    def test_redesign_keeps_six_tabs_and_honest_ads(self):
        nav = re.search(r'<nav class="nav".*?</nav>', WEB, re.S)
        self.assertIsNotNone(nav)
        pages = re.findall(r'data-page="([^"]+)"', nav.group(0))
        self.assertEqual(pages, ["home", "tasks", "campaigns", "leaderboard", "wallet", "profile"])
        self.assertIn('<span>VIP</span>', nav.group(0))
        self.assertIn('<span>Campaigns</span>', nav.group(0))
        self.assertIn('id="vipNavIcon"', WEB)
        self.assertIn('onclick="navigate(\'leaderboard\')"', WEB)
        self.assertIn("if(profileIcon)profileIcon.innerHTML=vipActive", WEB)
        self.assertIn('page === "activity" ? "wallet"', WEB)
        self.assertIn('["giveaways","notifications"].includes(page) ? "home"', WEB)
        self.assertIn('id="monetagCard" hidden', WEB)
        self.assertIn('id="adsunCard" hidden', WEB)
        self.assertIn('if (card) card.hidden = false;', WEB)
        self.assertIn('document.querySelectorAll(\'[data-ad="\' + key + \'"]\').forEach(button => { button.disabled = !playable || adBusy; });', WEB)
        self.assertIn('if (page === "notifications") loadNotifications();', WEB)
        self.assertIn('if (page === "activity") loadHistory();', WEB)
        self.assertIn('if (page === "leaderboard") { loadLeaderboard("weekly","referrals"); }', WEB)
        self.assertIn('id="lbReferralsTab"', WEB)
        self.assertIn('id="lbEarningsTab"', WEB)
        self.assertIn('id="lbCampaignsTab"', WEB)
        self.assertNotIn("Community Contributions", WEB)
        self.assertNotIn("More platform bonuses", WEB)
        self.assertNotIn("Watch Ads &amp; Earn", WEB)
        self.assertIn("<span>VIP</span>", WEB)
        self.assertIn('id="topbarNotificationButton"', WEB)
        self.assertIn('id="topbarNotificationDot"', WEB)
        self.assertIn('id="earningJourneyPanel"', WEB)
        self.assertIn('id="achievementPanel"', WEB)
        self.assertIn('class="achievement-track"', WEB)
        self.assertIn('class="achievement-card"', WEB)
        self.assertIn('id="homeGiveawayCard" type="button" hidden', WEB)
        self.assertIn('const active=items.find(g=>g.can_join===true)', WEB)
        self.assertIn('if(homeCard)homeCard.hidden=!active', WEB)
        self.assertIn('data-theme="obsidian"', WEB)
        self.assertIn('data-theme="imperial"', WEB)
        self.assertIn('data-theme="jade"', WEB)
        self.assertIn("/api/monetag/session", WEB)
        self.assertIn("show_12401546", WEB)
        self.assertIn("libtl.com/sdk.js", WEB)
        self.assertIn("api.adsun.io/sdk.js", WEB)
        self.assertIn('blockId:"50410"', WEB)
        self.assertNotIn("/adsun/reward", WEB)
        self.assertNotIn("/monetag/postback", WEB)
        self.assertIn("/api/ads/status", WEB)
        self.assertIn("function watchRewardedAd", WEB)
        self.assertIn("function watchAdsunRewardedAd", WEB)
        self.assertNotIn("/api/leaderboard/reward-status", WEB)
        self.assertNotIn("/api/admin/leaderboard/rewards", APP)
        self.assertNotIn("leaderboardRewardAdmin", WEB)
        self.assertIn('id="topbarAdminButton"', WEB)
        self.assertNotIn('id="profileAdminButton"', WEB)
        self.assertIn("playable", APP)
        self.assertIn('app.router.add_get("/api/ads/status", api_ads_status)', APP)
        for name in (
            "loadMe", "loadTasks", "submitTask", "createCampaign", "loadCampaigns",
            "joinCampaign", "verifyCampaign", "refreshWallet", "submitPointsWithdrawal",
            "submitDeposit", "submitAdvWithdrawal", "downloadDatabaseBackup",
        ):
            self.assertIn("function " + name, WEB)

    def test_launcher_listens_before_telegram_and_polls_the_bot(self):
        main = APP[APP.index("async def main"):]
        self.assertLess(main.index("site.start()"), main.index("set_chat_menu_button"))
        self.assertIn("start_polling", APP)
        self.assertIn("handle_signals=False", APP)
        self.assertIn("close_bot_session=False", APP)


class TopbarStyleTests(unittest.TestCase):
    def test_topbar_is_rounded_card(self):
        html = (Path(__file__).resolve().parents[1] / "web" / "index.html").read_text()
        self.assertIn("border:1px solid rgba(255,255,255,.08);border-radius:18px;", html)
        self.assertIn("header.topbar{top:6px}", html)
