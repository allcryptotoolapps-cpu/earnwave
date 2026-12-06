# EarnWave ecosystem audit and implementation plan

Audit of `main` after pull request #29 (`c377b00`). This document does not change financial rules, the database, or API contracts. Nothing here is deployed.

The production Mini App is `web/index.html`, served by `app.py`. The bot and the schema live in `main.py`. There is no separate migrations folder. Tables are created with `CREATE TABLE IF NOT EXISTS` inside `main.setup_database` and again for ad and admin tables inside `app.main`.

## Current reward values the code actually uses

| Rule | Value in code | Where |
| --- | --- | --- |
| Points per USDT | **1,000 points = 1 USDT**, hardcoded | `main.POINTS_PER_USDT`; `app.api_me` divides by `Decimal(1000)`; `main.set_points_rate` refuses any other rate |
| Minimum points withdrawal | **5,000 points (5 USDT)** | `main.MIN_WITHDRAWAL`. Startup forces `settings.min_withdraw` to at least 5,000. `app.api_withdraw` uses `max(5000, setting)`. Bot `/withdraw` does the same floor. Admin `/setminwithdraw` rejects anything under 5,000 |
| Advertiser withdrawal minimum | **10 USDT** after a normal startup | Seeded as `adv_min_withdraw` = `10` in `main.setup_database`. Bot `/advwithdraw` uses that setting with fallback `"10"`. The Mini App fallback string is `"5"` only if the settings row is missing (`app.api_wallet`, `app.api_advwithdraw`) |
| Monetag reward | **10 points** per valued postback, not a setting | `app.monetag_postback` |
| AdSun reward | **10 points** per accepted callback, not a setting | `app.adsun_reward` |
| Referral bonus | **10 points**, paid once, immediately | `main.REFERRAL_BONUS` and seeded `referral_bonus`. Changed only by bot `/setrefbonus` (any integer ≥ 0) |
| Task reward | **Whatever the admin typed** when the task was created | `tasks.reward`. There is no global task amount |
| Campaign user reward | **`reward_per_join` USDT × 1,000**, rounded down to whole points | `app.api_verify_campaign` and `main.verify_campaign` |
| Campaign minimums | Reward at least **0.001 USDT** per join in the Mini App; total budget at least **1 USDT** | `app.api_create_campaign` |
| Platform fee on withdrawal | **None** | Debit equals the requested points. Copy in `web/index.html` matches that |
| Ad cooldown | **Not applied** | `main.COOLDOWN_SECONDS` is 30 and `users.last_ad_at` exists, but nothing reads or writes them |

`settings.points_per_usdt` is inserted as `1000` and then ignored. The live conversion does not read that row.

## 1. Features that exist and work

### Telegram identity and the Mini App shell

- `app.telegram_user_from_init_data` checks the Telegram WebApp HMAC, requires `hash`, and rejects `initData` older than 24 hours.
- `app.auth_middleware` requires that header on every `/api/` route, registers a new user, and returns 403 for a banned non-admin.
- `web/index.html` sends `X-Telegram-Init-Data`, calls `Telegram.WebApp.ready()` and `expand()`, and does not write balances itself.
- Tabs are Profile, Home, Earn, Campaigns, Wallet. Referral, Help, and Admin are secondary pages. Admin is hidden unless `api_me` says `is_admin`. Admin ids are the hardcoded set `main.ADMIN_IDS`.

### Earners: tasks

- Admins add a task with `app.admin_add_task` or bot `/addtask`. Deactivate is `app.admin_task_action` and `/deltask`.
- Users submit proof with `app.api_submit_task` or `/submit`. A partial unique index `unique_open_task_submission` blocks a second pending or approved submission of the same task.
- Points are added only when an admin approves, in `app.admin_action` (`approve-submission`) or `main.approve`. The user row is updated in the same transaction as the status change.

### Earners: rewarded ads

- Monetag player: `web/index.html` loads `//libtl.com/sdk.js` for zone `12401546` and calls `watchRewardedAd`, which posts to `app.api_monetag_session` and then `show_12401546`. The button stays disabled unless the SDK function exists and `MONETAG_POSTBACK_SECRET` is set (`app.api_ads_status` plus `refreshAdUi`).
- Credit happens only in `app.monetag_postback`. The secret is compared with `hmac.compare_digest`. The session row is locked with `FOR UPDATE`. A session that is not `pending` is ignored. Only `reward_event_type=valued` for zone `12401546` and `event_type=impression` adds 10 points.
- AdSun player: `https://api.adsun.io/sdk.js`, `watchAdsunRewardedAd`, `Adsun.init({ blockId: "50410" }).show()`. Credit only in `app.adsun_reward`, with the same style of secret check, block id `50410`, and `UNIQUE(user_id, block_id, reward_timestamp)`.

### Earners: public channel campaigns

- Create from the Mini App (`app.api_create_campaign`) or the bot (`main.create_campaign`). Both require a public `https://t.me/` channel, the bot as admin (`main.get_public_chat`), a budget of at least 1 USDT, and enough advertiser balance.
- The budget is reserved in the same transaction: `available` decreases, `reserved` increases, and the campaign is inserted with `budget_reserved=TRUE` and status `pending_payment`.
- Admin approval (`app.admin_action` `approve-campaign`, or `/approvecampaign`) sets status `active`. Reject refunds the reserved budget if `budget_reserved` is true.
- Join does not pay. `app.api_join_campaign` records a row in `campaign_joins`. `app.api_verify_campaign` asks Telegram `getChatMember`, locks the campaign and the join, checks remaining budget and reserved balance, then moves `reserved` down and adds points. On the last join, leftover reserved budget returns to `available`.
- The public list drops anything that is not a channel (`app._campaign_is_public_channel`).

### Referrals, as they work today

- Bot `/start ref_<id>` calls `main.register_user`. A brand-new user with a different, existing referrer immediately gives that referrer `referral_bonus` points (default 10) and sets `referral_paid=TRUE` on the new user. Self-referral is ignored.
- The Mini App shows the link from `app.api_me` and the counts of all referrals and of rows with `referral_paid=TRUE`.

### Wallet

- Points withdrawal (`app.api_withdraw`, bot `/withdraw`) checks TRC20 or BEP20 address shape, enforces the 5,000-point floor, allows only one `pending` or `approved` request, and debits points in the same transaction as the insert.
- Reject (`reject-withdrawal`, `/rejectwithdraw`) returns those points. Mark paid stores a txid. Unique indexes `unique_user_payout_txid` and `unique_adv_payout_txid` block reuse of a payout hash.
- Advertiser deposit: user submits amount, network, and txid (`app.api_deposit_proof`). Admin verify (`app.admin_deposit_action`) calls `main.verify_deposit_on_blockchain` (TronGrid for TRC20, BSC RPC for BEP20, 12 confirmations on BSC) and credits `advertiser_wallets.available` only after a match. The same deposit txid cannot be inserted twice (`unique_advertiser_deposit_txid`).
- Advertiser withdrawal debits `available` immediately and is approved, rejected, or marked paid by an admin. Reject puts the amount back.

### Admin that exists

- Mini App: user list (latest 100), ban and unban, point adjust with a note in `admin_point_adjustments`, submission approve and reject, points-withdrawal approve, reject, and mark paid, deposit verify and reject, advertiser-withdrawal actions, campaign approve and reject, add task, deactivate task, summary counts, gzip backup (`app.admin_database_backup`).
- Bot: the same money actions as commands, plus `/setminwithdraw`, `/setrefbonus`, `/setadvminwithdraw`, `/broadcast`, and `/admin` counts.
- `restore_backup.py` can reload a backup only with `--force` and the typed word `RESTORE`.

### Safeguards that already hold

- The browser does not choose the point amount. Ad buttons do not call `/monetag/postback` or `/adsun/reward`.
- Campaign create, campaign verify, points withdrawal, advertiser withdrawal, deposit credit, and submission approval run inside a transaction and lock the row they change.
- Empty postback secrets are rejected. A missing secret cannot be matched.
- Banned users cannot call the Mini App API. Admin accounts cannot be banned or point-adjusted from the Mini App.

## 2. Partially implemented, and what is missing

### Rewarded ads

The players and the two callbacks exist. What is missing is a business limit and a record of cost. There is no daily cap, no use of `last_ad_at`, and no stored ad-network revenue. Each valued Monetag session and each new AdSun timestamp creates 10 points with no matching income row. The bot button `main.watch_ads` still tells the user that ads are not connected, which is no longer true for the Mini App.

### Referrals

The link, the counter, and a single immediate bonus exist. The spec’s two-step bonus does not. There is no hold for review, no check that the referrer is not banned, no cap per referrer, and no second bonus after the new user actually earns. `referral_paid` is set at signup, so it cannot mean “qualifying activity completed.”

Opening the Mini App first calls `app.auth_middleware` → `register_user(user_id)` with no referrer. A later `/start ref_...` does nothing, because the user row already exists. Referral credit is easy to miss.

### Campaigns and the platform margin

Reservation, review, public-channel checks, and payout from reserved funds exist. The price the advertiser pays and the reward the user receives are the same number (`reward_per_join`). There is no column for a platform fee, so internal margin is always zero. There is no report of reserved funds versus point liabilities.

`/testcampaign` inserts an active test campaign, but `app.api_join_campaign`, `app.api_verify_campaign`, and `main.join_campaign` all require `is_test=FALSE`, so that test campaign cannot be joined.

### Wallet history

`app.api_history` returns points withdrawals and advertiser-wallet rows only. Task approvals, ad credits, referral credits, and campaign points never appear. The user cannot see a full reward history.

### Admin

Ban, a coarse user list, point adjust, task create and deactivate, campaign approve and reject, and both withdrawal queues exist. There is no user search, no edit of a task’s reward, no Mini App control for the referral bonus or the minimum withdrawal, no switch to turn an ad provider off without unsetting an environment variable, no announcement tool other than `/broadcast`, and no fraud or revenue screen. `/broadcast` sends one text to every non-banned user with no opt-out and no per-type preference.

### VIP

Profile themes and locked cosmetic tiles are local presentation in `web/index.html`. Nothing is stored as owned, and the store button is disabled. That matches the rule against real VIP payments. It is not a VIP product.

### Deposits

On-chain checks exist for TRC20 and BEP20 USDT. TRC20 still needs `TRONGRID_API_KEY` and a deposit address or verification raises. The Mini App cannot set those addresses; the bot command `/setdepositaddress` can.

## 3. Missing entirely

- Daily check-in and streaks. The Earn screen only renders a disabled “Coming soon” row. No table, no route.
- A second referral bonus, referral limits, and referral fraud checks.
- Platform revenue as its own balance. Advertiser deposits, reserved campaign funds, and user points are not three reported buckets, and there is no profit figure.
- Per-method revenue versus reward cost (ads by provider, campaigns, tasks, referral, check-in).
- A points ledger written on every balance change. `restore_backup.py` knows how to fill a `points_ledger` table if one exists, but `setup_database` never creates it.
- Achievements, seasonal events, and notification preferences.
- Admin audit log of bans, approvals, and setting changes. Only point adjusts are stored (`admin_point_adjustments`).
- Rate limiting on API routes, session creation, and postbacks.
- Suspicious-activity monitoring.
- Editable check-in settings, because check-in does not exist.
- Announcements other than an all-user bot broadcast.

## 4. Additive database changes

Do not rename or retype existing columns. Add tables and nullable columns.

1. `points_ledger` — one row per points change: `user_id`, `delta`, `balance_after`, `reason` (`ad_monetag`, `ad_adsun`, `task`, `campaign`, `referral_signup`, `referral_qualified`, `checkin`, `withdraw_hold`, `withdraw_refund`, `admin`), `reference_type`, `reference_id`, `idempotency_key` UNIQUE, `created_at`. This is the table `restore_backup.py` already expects.
2. `reward_events` — provider-neutral id for ads and other automatic rewards: `source`, `external_id` UNIQUE, `user_id`, `points`, `status`. Monetag can keep using `ymid`. AdSun should gain a real event id instead of trusting a client-supplied timestamp alone.
3. Campaign money split, additive columns on `campaigns`: `user_reward_usdt` and `platform_fee_usdt`, both defaulting so existing rows keep today’s behavior (`user_reward_usdt = reward_per_join`, fee `0`). Do not change `reward_per_join` until the owner accepts a split.
4. `platform_ledger` — `kind` (`ad_revenue`, `campaign_fee`, `user_liability`, `payout`), `amount_usdt` or `amount_points`, `reference`, `created_at`. Income is inserted only when an ad network or campaign fee is actually known.
5. `referral_events` — `referrer_id`, `referred_id` UNIQUE, `signup_points`, `qualified_points`, `signup_status`, `qualified_status`, `created_at`. Stops using `users.referral_paid` as the only flag.
6. `checkins` — `user_id`, `day` DATE, UNIQUE `(user_id, day)`, `streak`, `points`.
7. `user_notifications` — `user_id`, `kind`, `enabled`. Default off for anything promotional.
8. `admin_audit` — `admin_id`, `action`, `target`, `payload` JSON, `created_at`.
9. Settings keys only, no new table: `monetag_points`, `adsun_points`, `ad_daily_cap`, `referral_signup_points`, `referral_qualified_points`, `referral_daily_cap`, `checkin_points`, `checkin_streak_cap`. Seed them to today’s numbers so behavior does not change until the owner edits them.

## 5. Backend API changes

Additive routes only. Existing request and response fields stay.

- `GET /api/rewards` — the user’s point credits (ads, tasks, campaigns, referrals, check-in), from `points_ledger`. Today’s `/api/history` stays the withdrawal and advertiser list.
- `GET /api/referral` — signup bonus state and qualified-bonus state for each invite. `/api/me` can keep `referral_bonus` and the counts it already returns.
- `POST /api/checkin` — only after the owner sets a point amount. Idempotent per user per UTC day.
- `GET /api/admin/finance` — platform revenue, advertiser available, advertiser reserved, user point liability in USDT (`sum(points)/1000`), pending deposits, pending and approved withdrawals, and reward cost by reason. Read only.
- `POST /api/admin/settings` — allow-list of keys (`min_withdraw`, `referral_bonus`, ad point amounts, caps). Refuse `points_per_usdt` changes. The bot commands can call the same helper.
- `PATCH /api/admin/tasks/{id}` — title and reward for tasks that have no approved submission, or a new reward that applies only to future submissions.
- `POST /api/admin/ads/{provider}` — body `{ "enabled": false }` stored in settings, so an admin can stop a provider without deleting the secret. `api_ads_status` should AND this flag with “secret is set”.
- Postback change, same URLs: persist a ledger row in the same transaction as the points update. For AdSun, require a provider event id if AdSun can send one; until the owner confirms the field name, keep accepting `timestamp` but also cap rewards per user per day.

No new route should credit points from a browser-supplied amount except the existing admin adjust, which is already bounded and logged.

## 6. Frontend components

All in `web/index.html` unless a later split is worth it. No fake balances.

- Reward history list fed by `GET /api/rewards`, linked from Home “History” as a second section under withdrawals. Empty state stays empty.
- Referral progress on the existing Invite page: “signup bonus” versus “waiting for activity”, using real `referral_events` once they exist. Until then, do not invent a second bonus on screen.
- Check-in card only when `POST /api/checkin` exists. Until then the current Coming soon row is the right UI.
- Admin finance screen for the numbers in `GET /api/admin/finance`.
- Admin forms for minimum withdrawal, referral amounts, and ad on/off. They must show the saved value, not a hardcoded 10 or 5,000.
- Notification toggles, off by default, only after `user_notifications` exists.
- Achievement and seasonal blocks stay absent, not “coming soon” placeholders full of fake badges.

## 7. Financial and anti-fraud gaps

These are behaviors in the current code, not theoretical ones.

**Unfunded points.** Monetag (`app.monetag_postback`), AdSun (`app.adsun_reward`), task approval (`app.admin_action`), and referral signup (`main.register_user`) all run `UPDATE users SET points=points+...` with no source of funds and no revenue row. Campaign joins are the exception: they spend reserved advertiser USDT. A launch that pays ads, tasks, and referrals before campaign fees are recorded can owe more USDT than it holds.

**No ledger on ordinary balance changes.** Search the repo: the only points audit table written at runtime is `admin_point_adjustments`. Ad credits, task credits, campaign credits, referral credits, withdrawal debits, and withdrawal refunds do not insert a ledger row. `users.points` can drift from any reconstructed history. `points_ledger` is named in `restore_backup.py` and is not created.

**AdSun can pay twice for one viewing.** Idempotency is `(user_id, block_id, reward_timestamp)`. A second callback with a new timestamp inserts a new row and adds another 10 points (`app.adsun_reward`). There is no check that the timestamp is recent, and no daily cap. Monetag is safer for a single session (`FOR UPDATE` plus status `pending`), but nothing stops a user, or a leaked secret, from creating many sessions via `app.api_monetag_session` and getting 10 points for each valued postback.

**Referral bonus is an unfunded, unchecked signup payment.** `main.register_user` pays the referrer inside the insert transaction as soon as the referred id is new. There is no device or velocity check, no ban check on the referrer, and no later qualification. The Mini App path drops the referral code (`app.auth_middleware` calls `register_user` with no `ref`), so the same person can also miss the bonus entirely depending on which surface they open first.

**Campaign margin is not a missing reservation.** Reservation is implemented in `app.api_create_campaign` and `main.create_campaign`, and verify refuses to pay if `reserved` is below the reward. The gap is different: `reward_per_join` is both the advertiser’s price and the user’s reward. The platform keeps nothing, and no report shows that. Completing a campaign also does not write a platform-income row when a fee is zero, which is correct only while the fee is zero.

**History hides liabilities.** An admin looking at `/api/history` or the wallet screen cannot see points that were created by ads or tasks. `app.admin_summary` sums `users.points` but does not convert that sum to a USDT liability or compare it to advertiser reserves.

**Secrets travel in the query string.** Both callbacks require the secret as `?secret=`. That is checked correctly, and an empty secret fails closed. The value can still land in access logs and Referer headers. A header or body HMAC would be safer later; do not weaken the current compare.

**Admin actions are thinly logged.** Ban, campaign approval, withdrawal approval, and task creation do not write `admin_audit`. A mistaken point adjust is the only one with a note.

**`/broadcast` has no limit.** `main.broadcast` messages every non-banned user. That is the opposite of “configurable, no spam.”

**Two different advertiser minimums if the seed is skipped.** After `setup_database`, the minimum is 10 USDT. `app.api_advwithdraw` falls back to 5 USDT only when the row is absent. Operators should treat 10 as the live default and not rely on the fallback.

**What is not a double-pay bug today.** Two admins approving the same submission is blocked by `status='pending'` under `FOR UPDATE`. Two verifies of the same join are blocked the same way. Two pending point withdrawals are blocked by the `pending`/`approved` lookup under the user row lock. Reusing a payout txid hits the unique index.

## 8. Safe stages

Each stage is shippable on its own. Do not start check-in, VIP sales, or extra earning products in the early stages. The first money goal is funded campaigns, real users, and a visible margin.

### Stage A — See the liability

Add `points_ledger` and write one row in the same transaction as every existing points update (ads, tasks, campaigns, referral, withdraw, refund, admin). Backfill is not required; new rows start at deploy. Add `GET /api/rewards` and show it under Wallet. Add `GET /api/admin/finance` with the six buckets: known platform revenue (0 until stage C), advertiser available, advertiser reserved, user points as USDT, pending deposits, pending and approved withdrawals.

Test: one approval, one ad postback, one referral signup, one withdraw, and one reject each create exactly one ledger row; repeating the postback does not add a second row; finance totals match `SUM(users.points)` and the wallet columns.

### Stage B — Stop uncapped ad and referral leakage

Use settings for the 10-point ad amounts and a daily cap (default: propose 5 rewarded ads per user per day, owner confirms). Enforce the cap inside the postback transaction, not in the browser. Ignore AdSun timestamps outside a short window, and document the event-id field once the owner confirms AdSun’s parameter. Stop paying the referral bonus until a later qualifying event, or keep the current 10 points but move the write behind an explicit `referral_events` row so it cannot be paid twice if registration is retried. Fix attribution so `ref_<id>` is stored if the Mini App is opened with Telegram `start_param` before the user row exists, without paying twice.

Test: 6th ad postback in a day adds 0 points; replayed AdSun timestamp adds 0; two concurrent registrations with the same pair add the signup bonus once; a user created from the Mini App with a start parameter still has `referred_by` set.

### Stage C — Campaign margin, still one product

Add `user_reward_usdt` and `platform_fee_usdt` with defaults that preserve today’s payout. New campaigns can store a fee only after the owner picks the rule (stage decisions below). On each verified join, move the fee into `platform_ledger` and the user reward into points, both inside the existing verify transaction. Finance report groups cost by `points_ledger.reason`.

Test: a campaign with fee 0 pays the same points as today; a campaign with a fee reserves `reward + fee`, pays only the reward in points, and the fee shows as platform revenue; reject still refunds the full reserve.

### Stage D — Admin controls the owner asked for

Settings screen for minimum withdrawal (still ≥ 5,000), referral amounts, ad amounts, and ad enable flags. Task reward edit for future submissions only. `admin_audit` on ban, approve, reject, and setting changes. User search by id or username if username is stored; today only the numeric id is stored, so search by id ships first and username can be added from `initData` without changing old rows.

Test: a non-admin receives 403; changing `min_withdraw` to 4999 is rejected; an audit row exists for a ban.

### Stage E — Retention, only after A–C are honest

Check-in with a small point amount and a streak cap, notification preferences defaulting off, and campaign alerts only to users who opted in. Achievements and seasons wait until there is a ledger to attach them to. VIP payments stay disabled.

Test: second check-in the same day returns the original row and does not add points; a user with alerts off receives no campaign message.

## 9. Decisions the owner must approve

Do not invent these in code.

1. Keep the conversion at 1,000 points = 1 USDT. The code already refuses other rates. Confirm that stays.
2. Keep the points withdrawal minimum at 5,000 unless you explicitly want a higher floor. The code will not go below 5,000.
3. Confirm the advertiser withdrawal minimum is 10 USDT (the seeded value), and whether the Mini App fallback of 5 should be changed to 10 so a missing row cannot lower it.
4. Ad reward: keep 10 points per confirmed view, or set another number. Set the daily cap per user (suggestion to discuss: 5). Confirm whether AdSun can send a stable event id; if yes, send its name. Until then the timestamp key remains the duplicate check and should be treated as weak.
5. Referral: keep a signup bonus, and of what size (today 10, paid immediately). Add a second bonus only after which event (first verified campaign join, first approved task, or a points threshold). Set a per-referrer daily cap. Decide whether the current immediate payment should stop at deploy of stage B.
6. Campaign margin: either keep fee at 0 (advertiser price equals user reward) or name the fee (fixed USDT per join, or a percent). Rewards must not be paid from that fee.
7. Task points are admin-entered and unfunded. Decide a maximum reward per task so a typo cannot create a large liability.
8. Check-in amount and maximum streak bonus, before any check-in route is added.
9. Which alerts may be sent at all. `/broadcast` should not stay the only tool if the product promise is “no spam.”
10. Whether platform revenue from ad networks will ever be entered by an admin (actual invoice) or ignored until a network reports revenue. Do not book ad revenue the code cannot see.

## Business order

Ship stage A and stage B before adding earning methods. Funded campaigns are the only flow that already refuses to pay more than the advertiser reserved. Ads, tasks, and referrals currently mint points. The first report the owner should be able to open is the stage A finance screen: point liability versus advertiser funds held. A positive margin is not visible until stage C, and only if the owner sets a non-zero fee.
