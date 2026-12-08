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
        self.assertIn('id="topbarAdminButton"', WEB)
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
    def test_topbar_uses_telegram_native_header_row(self):
        self.assertIn('class="topbar" aria-label="EarnWave controls"', WEB)
        self.assertIn('id="topbarNotificationButton"', WEB)
        self.assertIn('id="connection" role="status"', WEB)
        self.assertIn('id="profileAdminButton"', WEB)
        self.assertIn('id="topbarAdminButton"', WEB)
        self.assertIn('position:fixed;z-index:1000;top:calc(max(var(--tg-content-safe-area-inset-top,0px),var(--tg-safe-area-inset-top,0px)) + 6px)', WEB)
        self.assertIn('background:linear-gradient(180deg,#111827,#070B16)', WEB)
        self.assertIn('EARNWAVE', WEB)
        self.assertIn('Admin', WEB)
        self.assertIn('--tg-content-safe-area-inset-top', WEB)
        self.assertIn('tg.setHeaderColor(header)', WEB)
        self.assertIn('tg.setBackgroundColor(header)', WEB)
        self.assertIn('tg.disableVerticalSwipes()', WEB)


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

    def test_campaign_rendering_uses_portrait_grid_and_existing_actions(self):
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
        self.assertIn('aspect-ratio:16/10', WEB)
        self.assertIn('aspect-ratio:4/5!important', WEB)
        self.assertIn('position:absolute;top:calc(100% + 7px)', WEB)
        self.assertIn('aspect-ratio:16/10', WEB)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))', WEB)
        self.assertIn('ordered.map(c=>campaignCardMarkup(c)).join("")+', WEB)


class TelegramShellAndCampaignScrollTests(unittest.TestCase):
    def test_overscroll_background_is_consistent(self):
        self.assertIn('html,body{margin:0;min-height:100%;background:#070B16', WEB)
        self.assertIn('overscroll-behavior-x:none;overscroll-behavior-y:auto', WEB)
        self.assertIn('-webkit-overflow-scrolling:touch', WEB)
        self.assertNotIn('html,body,*{overscroll-behavior:none}', WEB)
        self.assertIn('--ew-header-top:calc(var(--ew-safe-top) + 52px)', WEB)
        self.assertIn('padding:calc(var(--ew-safe-top) + 104px) 18px 28px', WEB)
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

    def test_campaign_cards_are_portrait_and_preview_disclosure_can_wrap(self):
        self.assertIn('aspect-ratio:4/5!important', WEB)
        self.assertIn('aspect-ratio:16/10!important', WEB)
        self.assertIn('white-space:normal;overflow-wrap:anywhere', WEB)
        self.assertIn('campaign-preview-disclosure', WEB)


    def test_unified_ios_layout_keeps_native_bounce_and_shared_page_rails(self):
        self.assertIn("Unified Telegram + iOS layout system", WEB)
        self.assertIn("overscroll-behavior-y:auto!important", WEB)
        self.assertNotIn("overscroll-behavior-y:none!important", WEB)
        self.assertNotIn("touch-action:pan-y", WEB)
        self.assertIn("width:min(460px,100%);max-width:100%", WEB)
        self.assertIn("#campaigns.section.active{", WEB)
        self.assertIn("padding:0!important", WEB)
        self.assertIn("aspect-ratio:16/9!important", WEB)
        self.assertIn("aspect-ratio:4/5!important", WEB)

    def test_balance_suffix_is_preserved_when_balance_text_updates(self):
        self.assertIn('if(id==="balance"||id==="walletPoints")', WEB)
        self.assertIn('const suffix=n.querySelector("span")', WEB)
        self.assertIn('n.insertBefore(document.createTextNode(text),suffix)', WEB)


class RegressionRecoveryTests(unittest.TestCase):
    def test_topbar_retains_logo_bell_admin_and_connected(self):
        header = re.search(r'<header class="topbar".*?</header>', WEB, re.S)
        self.assertIsNotNone(header)
        markup = header.group(0)
        for token in ('<b>E</b>', 'EARNWAVE', 'topbarNotificationButton',
                      'topbarAdminButton', 'Admin', 'id="connection"'):
            self.assertIn(token, markup)
        self.assertIn('setConnection("Connected", "ok")', WEB)

    def test_campaign_cards_are_content_sized_and_disclosure_is_visible(self):
        self.assertIn('#campaigns .discovery-card{', WEB)
        self.assertIn('aspect-ratio:4/5!important', WEB)
        self.assertIn('aspect-ratio:16/9!important', WEB)
        self.assertIn('#campaigns.section.active{', WEB)
        self.assertIn('padding:0!important', WEB)
        self.assertIn('grid-template-columns:repeat(2,minmax(0,1fr))!important', WEB)
        self.assertIn('font-size:14px;font-weight:650', WEB)
        self.assertIn('font-size:18px;font-weight:800', WEB)
        self.assertIn('font-size:11px;line-height:1.3;white-space:normal', WEB)
        self.assertIn('min-height:44px;padding:0 11px', WEB)
        self.assertIn('gap:12px', WEB)
        self.assertIn('Preview only · No real reward', WEB)




class WalletSheetIOSInteractionTests(unittest.TestCase):
    def test_deposit_and_withdraw_keep_scoped_ios_bottom_sheet_motion(self):
        for sheet_id in ("depositSheet", "withdrawSheet"):
            self.assertIn('id="%s" class="sheet-overlay ios-wallet-sheet hidden"' % sheet_id, WEB)
        self.assertIn(".ios-wallet-sheet:not(.hidden) .sheet{animation:walletSheetSpringIn", WEB)
        self.assertIn("@keyframes walletSheetSpringIn", WEB)
        self.assertIn("@keyframes walletSheetBackdropOut", WEB)
        self.assertIn("prefers-reduced-motion:reduce", WEB)
        self.assertIn("overscroll-behavior-y:contain", WEB)
        self.assertIn("-webkit-overflow-scrolling:touch", WEB)

    def test_wallet_sheet_drag_is_limited_to_the_handle(self):
        start = WEB.index("function initWalletSheetGestures()")
        end = WEB.index("function updateDepositAddress()", start)
        gesture = WEB[start:end]
        self.assertIn('["depositSheet","withdrawSheet"]', gesture)
        self.assertIn('handle.addEventListener("pointerdown"', gesture)
        self.assertIn('handle.addEventListener("pointermove"', gesture)
        self.assertIn("distance>=105", gesture)
        self.assertIn("closeSheet(id)", gesture)
        self.assertIn("handle.setPointerCapture", gesture)
        self.assertIn("touch-action:none", WEB)

    def test_wallet_sheet_close_animation_does_not_change_other_sheets(self):
        start = WEB.index("function closeSheet(id)")
        end = WEB.index("function initWalletSheetGestures()", start)
        close = WEB[start:end]
        self.assertIn('node.classList.contains("ios-wallet-sheet")', close)
        self.assertIn('node.classList.add("is-closing")', close)
        self.assertIn('node.classList.add("hidden")', close)
        self.assertIn('node.classList.add("hidden")', close[close.index("  node.classList.add(\"hidden\")"):])


class CampaignContentRailTests(unittest.TestCase):
    def test_campaign_controls_stay_inside_shared_content_rails(self):
        self.assertIn("Campaigns content-rail correction", WEB)
        self.assertIn("#campaigns .campaign-sticky-controls{", WEB)
        self.assertIn("margin-left:0!important", WEB)
        self.assertIn("margin-right:0!important", WEB)
        self.assertIn("#campaigns .campaign-search-row{", WEB)
        self.assertIn("flex:1 1 0!important", WEB)
        self.assertIn("#campaigns .campaign-filter-toggle{", WEB)
        self.assertIn("padding-bottom:calc(36px + var(--sab))!important", WEB)
        # The correction must not replace native page scrolling or card geometry.
        self.assertIn("overscroll-behavior-y:auto!important", WEB)
        self.assertIn("-webkit-overflow-scrolling:touch", WEB)
        self.assertIn("grid-template-columns:repeat(2,minmax(0,1fr))!important", WEB)
        self.assertIn("aspect-ratio:16/9!important", WEB)
        self.assertIn("aspect-ratio:4/5!important", WEB)


class SharedPageBottomSpacingTests(unittest.TestCase):
    def test_fixed_tab_bar_clearance_is_reserved_once_across_pages(self):
        self.assertIn("Shared page-bottom clearance: reserve the fixed tab bar once", WEB)
        self.assertIn("padding-bottom:calc(112px + var(--sab))!important", WEB)
        self.assertIn(".app{padding-bottom:0!important}", WEB)
        self.assertIn(".section{padding-bottom:0!important}", WEB)
        self.assertIn("#campaigns #campaignList.discovery-feed{padding-bottom:12px!important}", WEB)
        for page_id in ("home", "tasks", "campaigns", "leaderboard", "wallet", "profile"):
            self.assertIn('id="%s"' % page_id, WEB)

    def test_ios_vertical_rubber_scroll_remains_enabled(self):
        self.assertIn("overscroll-behavior-y:auto!important", WEB)
        self.assertIn("-webkit-overflow-scrolling:touch", WEB)
        self.assertNotIn("overscroll-behavior-y:none!important", WEB)


class CampaignsHeaderMatchesEarnTests(unittest.TestCase):
    def test_campaigns_intro_matches_earn_typography_and_spacing(self):
        self.assertIn("#tasks .intro{margin:6px 2px 14px}", WEB)
        self.assertIn("#tasks .intro .eyebrow{font-size:10px;letter-spacing:.16em;color:var(--em-gold)}", WEB)
        self.assertIn("#tasks .intro h1{margin:5px 0 0;font-size:30px;font-weight:750;letter-spacing:-.035em;line-height:1.1}", WEB)
        self.assertIn("#tasks .intro .lede{margin:6px 0 0;font-size:13px;line-height:1.4;color:var(--em-sec)}", WEB)
        self.assertIn("#campaigns .campaign-intro{\n  margin:6px 2px 14px!important;", WEB)
        self.assertIn("font-size:10px!important;\n  font-weight:700!important;\n  letter-spacing:.16em!important;", WEB)
        self.assertIn("font-size:30px!important;\n  font-weight:750!important;\n  letter-spacing:-.035em!important;\n  line-height:1.1!important;", WEB)
        self.assertIn("font-size:13px!important;\n  font-weight:400!important;\n  line-height:1.4!important;\n  color:#A9B3C7!important;", WEB)

    def test_campaign_header_fix_is_scoped_to_campaigns_intro(self):
        start = WEB.index("/* Campaigns header: match the Earn page intro exactly.")
        end = WEB.index("/* Country insights and feature lock UI", start)
        scoped = WEB[start:end]
        self.assertNotIn("#tasks", scoped)
        self.assertNotIn(".nav", scoped)
        self.assertNotIn(".topbar", scoped)
        self.assertNotIn("overscroll", scoped)
        self.assertNotIn("campaign-sticky-controls", scoped)


class UnifiedPageHeaderTests(unittest.TestCase):
    def test_campaigns_eyebrow_uses_earn_inherited_line_height(self):
        # The Earn eyebrow sets no line-height, so it inherits body's 1.48.
        self.assertIn("body{\n  font-size:var(--type-body);\n  line-height:1.48;", WEB)
        start = WEB.index("/* Campaigns header: match the Earn page intro exactly.")
        end = WEB.index("/* Country insights and feature lock UI", start)
        scoped = WEB[start:end]
        eyebrow = scoped[scoped.index("#campaigns .campaign-intro .eyebrow{"):]
        eyebrow = eyebrow[:eyebrow.index("}")]
        self.assertIn("line-height:1.48!important;", eyebrow)
        self.assertNotIn("line-height:1.35", eyebrow)

    def test_all_page_header_subtitles_use_earn_subtitle_color(self):
        self.assertIn("#tasks .intro .lede{margin:6px 0 0;font-size:13px;line-height:1.4;color:var(--em-sec)}", WEB)
        self.assertIn("--em-sec:#A9B3C7", WEB)
        rule = ".section .intro .lede{color:#A9B3C7}"
        self.assertIn(rule, WEB)
        # Placed after the generic muted .lede color so it wins on source order.
        self.assertGreater(WEB.index(rule), WEB.index(".lede,.note,.panel p,.stat em,.wallet-action small{color:var(--muted)}"))


class AudienceInsightsFeatureLocksAndCampaignDemosTests(unittest.TestCase):
    def test_country_insights_are_aggregate_read_only_and_privacy_thresholded(self):
        self.assertIn('api_campaign_audience_insights', APP)
        self.assertIn('"/api/campaigns/audience-insights"', APP)
        self.assertIn('privacy_threshold": 5', APP)
        self.assertIn('targeting_enabled": False', APP)
        self.assertIn('country_code CHAR(2)', (ROOT / "main.py").read_text(encoding="utf-8"))
        self.assertIn('country code, not the IP address', (ROOT / "web" / "privacy.html").read_text(encoding="utf-8"))

    def test_leaderboard_lock_is_enforced_by_api_and_admin_controlled(self):
        self.assertIn('feature_lock_leaderboard', APP)
        self.assertIn('admin_feature_locks_save', APP)
        self.assertIn('return json_response({"locked": True, "error": str(message)}, 423)', APP)
        self.assertIn('id="adminLeaderboardLocked"', WEB)
        self.assertIn('function saveFeatureLockAdmin()', WEB)
        self.assertIn('if(page==="leaderboard"&&leaderboardLocked)', WEB)
        self.assertIn('nav-lock-mark', WEB)

    def test_campaign_demo_examples_are_non_rewarding_previews_for_empty_feeds(self):
        for title in ("Aether Pay Official", "Kova Labs on X", "Explore Pulse Cloud"):
            self.assertIn(title, WEB)
        self.assertIn('const previewCampaigns=realCampaigns.length?[]:demoExamples.filter', WEB)
        self.assertIn('disabled>Demo</button>', WEB)
        self.assertIn('Preview only · No real reward', WEB)
        self.assertIn('function loadCampaignAudienceInsights()', WEB)
        self.assertIn('id="campaignAudienceInsights"', WEB)
