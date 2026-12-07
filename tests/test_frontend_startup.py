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
        self.assertIn('id="dailyCheckinPanel"', WEB)
        self.assertIn('id="achievementPanel"', WEB)
        self.assertIn('class="achievement-track"', WEB)
        self.assertIn('class="achievement-card"', WEB)
        self.assertIn('id="homeGiveawayCard"', WEB)
        self.assertIn('const active=items.find(g=>g.status==="active")||items.find(g=>g.can_join===true)', WEB)
        self.assertIn('if(homeCard)homeCard.hidden=false', WEB)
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


class EarnPageRedesignTests(unittest.TestCase):
    """The Earn page is restyled only: every id and handler must still be there."""

    def earn_section(self):
        start = WEB.index('<section id="tasks"')
        return WEB[start:WEB.index('<section id="adReports"')]

    def test_earn_keeps_every_id_and_handler(self):
        section = self.earn_section()
        for element_id in (
            "checkinButton", "checkinStreak", "checkinTitle", "checkinDetail", "checkinReward",
            "checkinWeeklyBonus", "dailyCheckinPanel", "dailyMissionList", "dailyMissionBonus",
            "officialTaskList", "achievementList", "achievementCount", "achievementPanel",
            "earnAds", "monetagCard", "adsunCard", "monetagBadge", "adsunBadge",
            "monetagDetail", "adsunDetail", "watchAdButton", "watchAdsunButton",
        ):
            self.assertIn('id="%s"' % element_id, section)
        for handler in (
            'onclick="claimDailyCheckin()"', 'onclick="watchRewardedAd()"',
            'onclick="watchAdsunRewardedAd()"',
        ):
            self.assertIn(handler, section)
        self.assertIn('data-ad="monetag"', section)
        self.assertIn('data-ad="adsun"', section)
        self.assertIn('class="achievement-track"', section)

    def test_earn_render_strings_keep_buttons_and_handlers(self):
        self.assertIn("claimAchievement(", WEB)
        self.assertIn("claimDailyMissionBonus()", WEB)
        self.assertIn("verifyOfficialTask(", WEB)
        self.assertIn("submitOfficialTask(", WEB)
        self.assertIn('id="officialProof', WEB)
        self.assertIn('class="achievement-card"', WEB)
        for path in ("/api/reward-achievements", "/api/daily-missions", "/api/official-tasks",
                     "/api/daily-checkin", "/api/ads/status"):
            self.assertIn(path, WEB)

    def test_earn_keeps_honest_disclosures_behind_info_toggle(self):
        section = self.earn_section()
        self.assertIn("function toggleEarnInfo", WEB)
        self.assertIn("Points are added after verification.", section)
        self.assertIn("VIP does not provide extra achievement rewards.", section)
        self.assertIn("Your streak resets if you miss a day.", section)
        self.assertIn("Not funded yet", WEB)
        self.assertIn("The administrator-funded provider-revenue pool", WEB)
        self.assertNotIn("Report an inappropriate ad", section)
        # The long report form stays on its own page, not inside Earn.
        self.assertNotIn('id="adSafetySubmit"', section)

    def test_ad_safety_report_is_easy_to_find_on_home(self):
        home = WEB[WEB.index('<section id="home"'):WEB.index('<section id="giveaways"')]
        earn = self.earn_section()
        self.assertIn('class="panel report-entry-card"', home)
        self.assertIn("navigate('adReports')", home)
        self.assertNotIn('class="em-report"', earn)

    def test_non_earn_page_headers_match_compact_earn_sizing(self):
        self.assertIn('.section:not(#tasks) .intro h1{margin:5px 0 0;font-size:30px;', WEB)
        self.assertIn('.section:not(#tasks) .intro .lede{margin:6px 0 0;font-size:13px;', WEB)

    def test_giveaway_home_card_shows_soon_or_live(self):
        self.assertIn('id="homeGiveawayCard" type="button" onclick="navigate(\'giveaways\')"', WEB)
        self.assertIn('textContent=active?"LIVE":"SOON"', WEB)
        self.assertIn('A new giveaway will be announced soon.', WEB)

    def test_earn_hero_uses_only_existing_frontend_data(self):
        start = WEB.index("function paintEarnHero")
        body = WEB[start:WEB.index("\n}\n", start)]
        for source in ("adCap.rewarded_today", "adCap.daily_cap", "me.task_count", "earnCheckin"):
            self.assertIn(source, body)
        self.assertNotIn("api(", body)

    def test_earn_styles_are_scoped_and_use_two_accents(self):
        css_start = WEB.index("/* ===== EARN PAGE REDESIGN")
        campaign_start = WEB.find("/* Campaigns Discover premium redesign", css_start)
        css = WEB[css_start:campaign_start if campaign_start >= 0 else WEB.index("</style>")]
        rules = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
        selectors = [
            sel.strip() for block in re.findall(r"([^{}]+)\{", rules) for sel in block.split(",")
            if sel.strip() and not sel.strip().startswith("@")
        ]
        for sel in selectors:
            if sel.startswith(("html:has", "body:has")):
                continue
            self.assertTrue(sel.startswith("#tasks"), "unscoped Earn selector: " + sel)
        for token in ("#111827", "#1A2338", "#E8B54A", "#2EC4A6", "#070B16"):
            self.assertIn(token, css)
        # Old purple and blue button recipes must be gone from the Earn page.
        self.assertNotIn("#8f76d8", WEB)
        self.assertNotIn("#315f9d", WEB)


class CampaignDiscoverRedesignTests(unittest.TestCase):
    def test_campaign_redesign_markup_and_controls_exist(self):
        start = WEB.index('<section id="campaigns"')
        section = WEB[start:WEB.index('<div id="campaignAdvertisePane"', start)]
        for marker in ('campaign-sticky-controls', 'campaignDiscoverControls', 'campaignSearch',
                       'campaignFilterToggle', 'toggleCampaignFilters()', 'campaignDiscoverTab',
                       'campaignAdvertiseTab', 'campaignFeatured', 'campaignFeaturedTrack',
                       'campaign-sort-row', 'campaignSortPanel', 'Show sort options',
                       'Highest reward', 'Almost full', 'campaignList', 'Featured Ads'):
            self.assertIn(marker, section)

    def test_campaign_styles_are_scoped_and_use_requested_palette(self):
        css = WEB[WEB.index('/* Campaigns Discover premium redesign'):WEB.index('</style>')]
        selectors = [line.split('{', 1)[0].strip() for line in css.splitlines()
                     if '{' in line and not line.lstrip().startswith(('@', 'to'))]
        for selector in selectors:
            self.assertTrue(selector.startswith('#campaigns'), 'unscoped Campaigns selector: ' + selector)
        for color in ('#070B16', '#111827', '#E8B54A', '#2EC4A6'):
            self.assertIn(color, css)
        self.assertIn('#campaigns.section.active{animation:none!important', css)
        self.assertIn('#campaigns .campaign-mode-tabs .chip-action{display:flex', css)
        self.assertIn('#campaigns .campaign-sort-panel[hidden]{display:none!important}', css)
        self.assertIn('Keep Campaigns in a stable document flow', WEB)
        self.assertNotIn('campaign-scrolled .campaign-intro{display:none}', css)

    def test_campaign_rendering_uses_existing_actions_and_optional_featured_flags(self):
        self.assertIn('No real reward · Preview only', WEB)
        for handler in ('openDiscoveryTelegram(', 'openDiscoveryProof(', 'openLegacyCampaign(', 'verifyLegacyCampaign('):
            self.assertIn(handler, WEB)
        self.assertIn('c.featured===true||c.boosted===true', WEB)
        self.assertIn('campaignIsCompleted', WEB)
        self.assertIn('campaign-promote-card', WEB)
        self.assertIn('function campaignPlatformMark(c)', WEB)
        self.assertIn('data-category="telegram"', WEB)
        self.assertIn('data-category="youtube"', WEB)
        self.assertIn('data-category="facebook"', WEB)
        self.assertIn('background:#229ED9', WEB)
        self.assertIn('background:#FF0033', WEB)
        self.assertIn('min-height:34px', WEB)
        self.assertIn('gap:5px', WEB)
        self.assertNotIn('#382c59', WEB)
        self.assertIn('function startFeaturedAutoScroll', WEB)
        self.assertIn('},4500);', WEB)
        self.assertIn('campaign-featured-fallback', WEB)
        self.assertIn('campaign-media-fallback', WEB)
        self.assertIn('ordered.map(c=>campaignCardMarkup(c,false)).join("")+', WEB)
