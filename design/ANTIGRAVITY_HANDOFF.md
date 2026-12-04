# Antigravity Handoff — EarnWave (after Stitch approval only)

You are the engineering agent for the existing EarnWave Telegram Mini App.

Repository: https://github.com/allcryptotoolapps-cpu/earnwave
Production service: https://earnwave-miniapp.onrender.com
Canonical served frontend: `web/index.html` (confirmed by `app.py` routes).
Backend: `app.py` (aiohttp API + launcher), `main.py` (aiogram bot/database logic).
Production UI must not be replaced until the Stitch design is reviewed and explicitly approved.

## Before coding
1. Inspect the entire repository and current main branch; do not trust stale notes.
2. Read `design/DESIGN.md`, the approved Stitch export and motion specification.
3. Map every existing API endpoint and its request/response schema from `app.py`.
4. Preserve Telegram initData authentication and all existing API contracts.
5. Create an isolated implementation branch from current `main`; never edit `main` directly.
6. Do not change database schema, points, balances, withdrawals, advertiser funds, campaign logic, provider callbacks, secrets or environment variables for a UI task.

## Product constraints
- Five tabs in order: Profile, Home, Earn, Campaigns, Wallet.
- Campaigns is the advertiser-funded Telegram campaign marketplace.
- Earn is EarnWave-controlled earning center.
- 1,000 points = 1 USDT.
- User minimum withdrawal is 5,000 points / 5 USDT unless the backend's live setting differs.
- USDT only for user withdrawals; VIP cosmetics use Telegram Stars only when real checkout exists.
- User pays blockchain network fee; EarnWave charges no withdrawal fee.
- Never invent data, rewards, provider status, referral counts, cosmetic ownership, wallet addresses or transaction history.
- No prohibited ad inventory, gambling or deceptive reward claims.
- Admin remains role-gated and is not a sixth user tab.

## Implementation
1. Convert the approved Stitch screens into maintainable frontend components/styles, keeping `web/index.html` as the canonical served entry unless a carefully reviewed build setup is proposed.
2. Use reusable design tokens and components; avoid a pile of conflicting CSS overrides.
3. Implement the approved motion spec using performant transforms/opacity, with reduced-motion support.
4. Implement Telegram safe areas, viewport, BackButton and HapticFeedback gracefully.
5. Wire every screen to the existing backend endpoints only after confirming schemas.
6. Add robust loading/empty/error/disabled/success states.
7. Preserve existing business logic and avoid breaking the bot launcher.
8. Add frontend checks/tests and run Python syntax/unit tests.
9. Use browser testing at 360px, 390px and 430px, including Telegram-like viewport constraints.
10. Report actual test results, changed files, risks and screenshots.

## Stop conditions
- If the Stitch design assumes a missing API, do not mock it or fabricate content. Report the missing capability.
- If any change requires database migration or affects user money/reward data, stop and request a separate approval.
- Do not merge or deploy without the owner's explicit approval.
