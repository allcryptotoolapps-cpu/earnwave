EARNWAVE BOT + TELEGRAM MINI APP

Files:
- app.py: new launcher + Telegram Mini App API. Keep beside existing main.py.
- web/index.html, web/styles.css, web/app.js: Mini App frontend.
- main.py: your existing bot/backend source; keep it unchanged for this integration.

RENDER SETUP
1. Upload app.py and the complete web/ folder to the same GitHub repository/directory as main.py.
2. Keep your existing environment variables BOT_TOKEN and DATABASE_URL.
3. Add MINI_APP_URL = https://YOUR-RENDER-SERVICE.onrender.com/app
   (use your actual Render public HTTPS URL; do not include a trailing slash if possible.)
4. Keep PORT as Render provides it. Keep TRON/BEP20 environment variables and TRONGRID_API_KEY if using those features.
5. Change Render Start Command from `python main.py` to `python app.py`.
   Run only `python app.py`. It serves the Mini App and polls the bot.
   Do not also run `python main.py`: both would use the same bot token and port.
6. Deploy. The app sets the Telegram menu button to MINI_APP_URL.
   The existing reply keyboard and commands stay available in the bot.
7. Open the bot in Telegram and send /start. Open the Mini App from the menu button.

Optional: BOT_USERNAME is used only if Telegram getMe is briefly unavailable, so the Mini App can still load. Leave it unset when the bot token is valid.

IMPORTANT
- Do not delete or replace your existing main.py.
- Mini App API calls reject requests without valid Telegram initData. Opening the URL in a normal browser will show the Telegram-only notice; that is expected.
- Use a real HTTPS Render URL for MINI_APP_URL.
- This is an initial integration build. Before accepting real deposits/withdrawals at scale, complete the final security and end-to-end review.
- Rewarded ads play in the Mini App and are credited only by the server callbacks. Set MONETAG_POSTBACK_SECRET and ADSUN_REWARD_SECRET. Monetag must post to https://YOUR-HOST/monetag/postback with secret, ymid, zone_id=12401546, event_type=impression, and reward_event_type=valued. AdSun must call https://YOUR-HOST/adsun/reward?secret=ADSUN_REWARD_SECRET&userid=TELEGRAM_ID&block=50410&timestamp=UNIX_SECONDS. The same user, block, and timestamp is credited once.
- Admin identity is inherited from ADMIN_IDS in main.py.

DEPOSITS
An exact amount attributes the payment to the person it was reserved for. It does not prove who controls the sending wallet.
The Mini App reserves an exact USDT amount for 60 minutes (DEPOSIT_INVOICE_TTL_SECONDS, default 3600). That amount stays reserved for 7 more days (DEPOSIT_INVOICE_GRACE_SECONDS, default 604800) so a late payment is not given to someone else and is not silently dropped. Late and unmatched payments are listed for an admin at /depositreview and GET /api/admin/deposits/review. An admin can credit a late payment only when the chain check passes and the exact amount matches an invoice that belonged to that user. TRC20 payments are looked up by transaction id. An invoice is checked against the deposit address stored on that invoice when it was created, so a later change of the configured address does not retarget it. A payment with no invoice, including an old proof, is checked against the deposit address configured at the time of the check. Old deposit proofs that have no invoice still use the previous amount check. A second different transaction hash for an invoice that already has a payment is saved as unmatched with reason invoice_already_has_payment and is not credited automatically.
