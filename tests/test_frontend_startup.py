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
        self.assertIn('id="profileAdminButton"', WEB)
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
    def test_full_branded_topbar_contains_logo_bell_admin_and_connected(self):
        self.assertIn('class="topbar" aria-label="EarnWave controls"', WEB)
        self.assertIn('<b>E</b><span class="brand-name">EARNWAVE</span>', WEB)
        self.assertIn('id="topbarNotificationButton"', WEB)
        self.assertIn('id="topbarAdminButton"', WEB)
        self.assertIn('>Admin</button>', WEB)
        self.assertIn('id="connection" role="status"', WEB)
        self.assertIn('>Connected</span>', WEB)
        self.assertIn('topbarAdminButton.classList.toggle("hidden", !isAdmin)', WEB)
        self.assertIn('id="profileAdminButton"', WEB)

    def test_topbar_sits_below_telegram_native_header_with_solid_shell(self):
        self.assertIn('--ew-native-header-bottom:max(var(--tg-content-safe-area-inset-top,0px),calc(max(env(safe-area-inset-top,0px),var(--tg-safe-area-inset-top,0px)) + 42px))', WEB)
        self.assertIn('--ew-topbar-top:calc(var(--ew-native-header-bottom) + 7px)', WEB)
        self.assertIn('top:var(--ew-topbar-top)!important', WEB)
        self.assertIn('background:#070B16!important', WEB)
        self.assertIn('height:var(--ew-topbar-height)!important', WEB)
        self.assertIn('tg.setHeaderColor(header)', WEB)
        self.assertIn('tg.setBackgroundColor(header)', WEB)
        self.assertIn('tg.disableVerticalSwipes()', WEB)
        self.assertIn('--ew-topbar-height:42px', WEB)
        self.assertIn('body::before{content:"";position:fixed;z-index:900', WEB)

    def test_profile_vip_sections_use_home_spacing(self):
        self.assertIn('#profile .intro{margin:10px 0 16px!important}', WEB)
        self.assertIn('#profile .vip,#profile .segment,#profile .profile-pane{margin-top:16px!important}', WEB)
        self.assertIn('#profile .profile-pane>*+*{margin-top:16px!important}', WEB)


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
                       'campaignAdvertiseTab', 'campaign-sort-row', 'campaignSortPanel',
                       'Highest reward', 'Almost full', 'campaignList'):
            self.assertIn(marker, section)
        self.assertNotIn('campaignFeatured', section)
        self.assertNotIn('Featured Ads', section)

    def test_campaign_styles_are_scoped_and_use_requested_palette(self):
        css_start = WEB.index('/* Campaigns Discover premium redesign')
        css_end = WEB.index('/* Campaign feed refinement */', css_start)
        css = WEB[css_start:css_end]
        selectors = [line.split('{', 1)[0].strip() for line in css.splitlines()
                     if '{' in line and not line.lstrip().startswith(('@', 'to'))]
        for selector in selectors:
            self.assertTrue(selector.startswith('#campaigns'), 'unscoped Campaigns selector: ' + selector)
        for color in ('#070B16', '#111827', '#E8B54A', '#2EC4A6'):
            self.assertIn(color, css)
        self.assertIn('#campaigns.section.active{animation:none!important', WEB)
        self.assertIn('#campaigns .campaign-mode-tabs .chip-action{display:flex', css)
        self.assertIn('#campaigns .campaign-sort-panel[hidden]{display:none!important}', css)
        self.assertIn('Keep Campaigns in a stable document flow', WEB)
        self.assertNotIn('campaign-scrolled .campaign-intro{display:none}', css)

    def test_campaign_rendering_uses_content_sized_grid_and_existing_actions(self):
        self.assertIn('Preview only · No real reward', WEB)
        for handler in ('openDiscoveryTelegram(', 'openDiscoveryProof(', 'openLegacyCampaign(', 'verifyLegacyCampaign('):
            self.assertIn(handler, WEB)
        self.assertNotIn('c.featured===true||c.boosted===true', WEB)
        self.assertNotIn('function startFeaturedAutoScroll', WEB)
        self.assertNotIn('campaignFeaturedTrack', WEB)
        self.assertIn('campaignIsCompleted', WEB)
        self.assertIn('campaign-promote-card', WEB)
        self.assertIn('function campaignPlatformMark(c)', WEB)
        self.assertIn('campaign-card-cover', WEB)
        self.assertIn('campaign-default-cover', WEB)
        self.assertIn('#campaigns .discovery-card{aspect-ratio:auto!important', WEB)
        self.assertIn('aspect-ratio:16/10!important', WEB)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))', WEB)
        self.assertIn('ordered.map(c=>campaignCardMarkup(c)).join("")+', WEB)


class TelegramShellAndCampaignScrollTests(unittest.TestCase):
    def test_overscroll_background_is_consistent(self):
        self.assertIn('html,body{margin:0;min-height:100%;background:#070B16', WEB)
        self.assertIn('overscroll-behavior-x:none;overscroll-behavior-y:auto', WEB)
        self.assertIn('-webkit-overflow-scrolling:touch', WEB)
        self.assertNotIn('html,body,*{overscroll-behavior:none}', WEB)
        self.assertIn('--ew-topbar-top:calc(var(--ew-native-header-bottom) + 7px)', WEB)
        self.assertIn('tg.setBackgroundColor(header)', WEB)
        self.assertIn('tg.setHeaderColor(header)', WEB)
        self.assertIn('typeof tg.disableVerticalSwipes === "function"', WEB)

    def test_campaign_has_one_page_scroll_and_directional_sticky_bar(self):
        self.assertIn('id="campaignStickyControls"', WEB)
        self.assertIn('position:sticky!important', WEB)
        self.assertIn('campaignControlsLastY', WEB)
        self.assertIn('delta<-2', WEB)
        self.assertIn('delta>2', WEB)
        self.assertIn('transition:transform .2s ease', WEB)
        self.assertIn('prefers-reduced-motion:reduce', WEB)
        self.assertNotIn('position:fixed!important;left:50%', WEB)
        self.assertNotIn('overflow-y:auto;overflow-x:hidden;padding:0 2px 12px', WEB)

    def test_campaign_featured_is_removed_from_markup_styles_and_scripts(self):
        self.assertNotIn('campaignFeatured', WEB)
        self.assertNotIn('campaign-featured', WEB)
        self.assertNotIn('Featured Ads', WEB)

    def test_campaign_cards_grow_to_content_and_banner_alone_has_fixed_ratio(self):
        self.assertIn('#campaigns .discovery-card{aspect-ratio:auto!important', WEB)
        self.assertNotIn('aspect-ratio:4/5', WEB)
        self.assertIn('height:auto!important', WEB)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))!important;grid-auto-rows:auto!important', WEB)
        self.assertIn('gap:12px!important', WEB)
        self.assertIn('width:calc(100% + 40px)!important;margin-left:-20px!important;margin-right:-20px!important;padding-left:16px!important;padding-right:16px!important', WEB)
        self.assertIn('aspect-ratio:16/10!important', WEB)
        self.assertIn('font-size:14.5px!important', WEB)
        self.assertIn('font-size:18px!important', WEB)
        self.assertIn('min-height:44px!important;height:44px!important', WEB)
        self.assertIn('font-size:11px!important;line-height:1.3!important;font-weight:600!important', WEB)
        self.assertIn('white-space:normal!important;overflow:visible!important;overflow-wrap:anywhere!important', WEB)
        self.assertIn('campaign-preview-disclosure', WEB)
