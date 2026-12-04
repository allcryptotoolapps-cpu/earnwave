# EarnWave Design System

Status: foundation for Stitch exploration; not yet an approved production design.
Product: EarnWave Telegram Mini App.
Canonical frontend currently served by `app.py`: `web/index.html`. The root `index.html` is not the served frontend.
Reference viewport: 390px wide mobile; support 360–430px fluid layouts.

## Product identity
EarnWave is a trustworthy Telegram rewards and advertiser-campaign Mini App. The interface should feel like a premium consumer fintech + collectible identity product, not a generic admin dashboard, crypto exchange, casino, or neon hacker UI.

Visual direction: refined dark glass, tactile layered surfaces, restrained luminous accents, precise typography, generous rhythm, confident hierarchy, elegant motion. Glass effects must be subtle and readable: use translucency, fine borders, selective backdrop blur and controlled highlights; never sacrifice contrast or performance.

## Core design tokens
- Base background: `#13131A` (deep obsidian)
- Primary text: `#F4F1FA`
- Secondary text: `#AAA5B7`
- Tertiary text: `#777181`
- Surface 1: `#191820`
- Surface 2: `#211F2A`
- Surface 3: `#292634`
- Border: low-contrast warm-violet/white hairline
- Royal violet: `#CBBEFF`
- Violet container: `#6E56CF`
- Champagne gold: `#E9C349`
- Success: muted emerald, used only for verified/success states
- Error: restrained red, only for errors/destructive states

## Typography
- Display/headings: Jost
- UI/body: Instrument Sans
- Balances, points, IDs and numeric metrics: Spline Sans Mono
- Strong hierarchy, short labels, highly legible small text. Avoid overusing all-caps and tiny captions.

## Layout and shape
- Mobile-first, 360–430px responsive width.
- Main horizontal gutters: 16px.
- Respect Telegram safe-area insets, viewport height and bottom navigation clearance (minimum 84px plus safe area).
- Cards: 18–24px radius; buttons: 12–16px; compact controls: 10–12px.
- Use consistent 4px spacing increments.
- Avoid horizontal overflow, clipped labels, excessive nested cards and oversized empty hero sections.
- Bottom navigation has exactly five destinations, in this order: Profile, Home, Earn, Campaigns, Wallet.

## Five-screen information architecture
1. Profile: first tab and primary identity destination. VIP identity showcase, avatar/frame, name/title, selected theme, owned cosmetics, previewable locked cosmetics, VIP Store entry, referral entry/link. Theme changes the entire Profile screen and Profile navigation icon only. Other tabs retain their fixed shared visual system. Never fabricate ownership, rank, badges, earnings, referral counts or purchase history. Free profile must remain polished.
2. Home: clear welcome, verified points balance and USDT equivalent, concise progress/earning snapshot, quick actions, real recent activity. No fabricated stats or sample transactions.
3. Earn: EarnWave-controlled earning center. Show only real, currently available EarnWave tasks and verified/active rewarded-ad inventory. If a provider is not active, show a neutral unavailable/coming-later state without a fake reward or active badge. Keep advertiser campaigns out of this screen.
4. Campaigns: advertiser-funded public Telegram channel/group campaigns supported by the current backend. Real active campaign data only; search/filter, clear reward/budget/eligibility details, join and verification states, My Campaign Activity, advertiser create/manage flow. Do not invent social/web task categories unless backend support is implemented.
5. Wallet: separate user reward balance from advertiser funds. Real points and USDT conversion, withdrawal requests, deposit proof flow, transaction history and statuses. USDT TRC20/BEP20. User withdrawal minimum is 5,000 points / 5 USDT unless the live backend setting says otherwise. EarnWave charges no withdrawal fee; blockchain network fee is paid by the user. Advertiser wallet and advertiser withdrawal minimum are distinct.

Admin: role-gated area only; not a sixth user navigation destination.

## Business rules that UI must preserve
- 1,000 points = 1 USDT.
- User minimum withdrawal: 5,000 points = 5 USDT (show the backend's live configured value if different).
- USDT only for user withdrawals; do not substitute Telegram Stars.
- VIP cosmetics, if enabled for sale, use Telegram Stars and must show real catalogue, ownership, price and payment state.
- Advertiser campaign funds are separate from user reward balances.
- Campaign rewards are advertiser-funded; Earn Center rewards are EarnWave/provider-funded.
- No adult/haram ads, gambling, betting, lottery, mystery boxes or deceptive reward claims.
- No test/demo campaigns or fake inventory visible to ordinary users.
- Do not imply cosmetics change rank, points rate or earning eligibility.
- Preserve Telegram initData authentication and existing backend API contracts.

## Motion and interaction principles
Motion is part of the design, not decoration:
- Screen transitions: short, smooth, restrained 180–260ms; use transform + opacity and avoid layout jank.
- Cards: subtle entrance/stagger only when it improves hierarchy; no repeated distracting looping animation.
- Buttons: tactile pressed state (scale around 0.98), clear loading/disabled/success states.
- Theme changes: cohesive 220–300ms transition across the whole Profile screen and Profile nav icon.
- VIP frame/cosmetic preview: visibly changes the avatar/profile showcase, with clear Preview / Owned / Equipped / Locked states.
- Sheets/dialogs: smooth slide/fade with clear dismissal and focus behavior.
- Add tasteful haptic feedback only for meaningful actions when Telegram WebApp HapticFeedback is available.
- Respect `prefers-reduced-motion`; no motion may hide information or block task completion.
- Do not animate balances in a way that could misrepresent financial values.

## Telegram Mini App requirements
- Integrate with the Telegram WebApp SDK already loaded by the current frontend.
- Preserve `initData` authentication; never bypass it for production.
- Respect safe-area and viewport APIs where available.
- Use Telegram BackButton and HapticFeedback appropriately.
- Keep a graceful browser preview mode clearly marked as preview; never fabricate live account data.
- Test in actual Telegram iOS/Android clients, not just desktop browser.

## Design quality gates
- Deliver all five coherent screens and key states, not isolated cards.
- Show 360px, 390px and 430px layouts.
- Show loading, empty, error, disabled and populated states where relevant.
- Make every primary control's interaction clear.
- Provide a motion/interaction inventory with timing and trigger.
- No invented data, fake transactions, false provider-active status or unsupported features.
- Use accessible contrast and touch targets.
- Export a reusable component system and a `DESIGN.md`-compatible token source.

## Implementation boundary
Stitch is for visual design and interactive prototype first. Do not replace production code or change backend/database/payment/reward logic during design exploration. After the user approves the visual design, Antigravity may implement in a separate Git branch, preserving all existing API contracts and adding tests. Production deployment requires a separate explicit approval.
