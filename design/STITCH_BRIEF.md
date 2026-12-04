# Stitch Brief — EarnWave Premium Telegram Mini App

Create a complete, high-fidelity mobile app design and clickable prototype for EarnWave using the attached/referenced EarnWave Design System. Treat the design system as binding. The target is a premium, polished Telegram Mini App that feels like a best-in-class consumer fintech product with a collectible VIP identity layer.

## First, understand the existing product
Repository: https://github.com/allcryptotoolapps-cpu/earnwave
Current live Mini App: https://earnwave-miniapp.onrender.com/app
Canonical frontend source: `web/index.html` (served by `app.py`). Backend source: `app.py`, `main.py`.
Do not assume the root `index.html` is canonical. Existing API contracts and financial rules must remain intact.

## Design ambition
Create a distinctive, beautiful, premium interface—not a generic dark dashboard and not a template. Use sophisticated obsidian surfaces, subtle glass layers, fine borders, selective blur, champagne-gold and royal-violet accents, strong editorial typography, beautiful iconography, nuanced depth, and purposeful whitespace. The app should feel expensive, calm, tactile and alive. Avoid neon cyberpunk, excessive gradients, random glows, generic crypto styling, visual clutter and tiny text.

## Screens
Design all five screens in the exact navigation order:
1. Profile
2. Home
3. Earn
4. Campaigns
5. Wallet

### Profile (identity flagship)
Make this the most visually distinctive screen. It is a premium, game-like identity studio, not a settings page. Create a beautiful identity card with avatar, expressive VIP frame, name, member status, theme signature, and room for future verified achievements. Build a visually compelling Personal Style theme selector (Obsidian / Imperial / Jade) and a cosmetic collection area (avatar frames, profile emblems, badges, backgrounds, name effects). Cosmetics need visually distinct Preview / Owned / Equipped / Locked states. A frame preview must visibly alter the avatar/frame. Include VIP Store and referral entry. Theme selection changes the entire Profile canvas and Profile nav icon only; other tabs stay on the base theme. Do not invent user name, ownership, achievement counts, referral totals, rank, or purchase data. Use clearly marked placeholders only in the design canvas if sample data is necessary.

### Home
Create a welcoming, elegant overview with real balance hierarchy, concise earning progress, quick actions, and recent activity. Do not overload it with cards. Distinguish points from USDT clearly.

### Earn
A dedicated EarnWave-controlled earning hub. Design real task cards and verified reward states. Rewarded ads must be visually neutral/unavailable until a provider is actually active. No invented reward amounts, watch counts or provider status. Daily check-in/bonuses can be represented as future concepts only if clearly disabled and not presented as available.

### Campaigns
An advertiser-funded Telegram campaign discovery experience. Include Discover / My Activity, search, filters, featured placement, campaign cards, clear reward and eligibility details, and advertiser create/manage entry. Only public Telegram channel/group campaigns are currently supported by the backend. Do not design unsupported social-follow or website-visit actions as live features.

### Wallet
Design a trustworthy financial interface with separate user rewards and advertiser wallet. Include points-to-USDT conversion, withdraw, deposit proof, history, statuses and network selection. Do not show fake addresses, fake transactions, made-up fees or incorrect minimums. Use clear TRC20/BEP20 labels. State that EarnWave charges no withdrawal fee and blockchain network fees are paid by the user.

## Navigation and Telegram behavior
Fixed five-item bottom nav: Profile, Home, Earn, Campaigns, Wallet. Profile icon adapts to the selected Profile theme. Use native-feeling Telegram back behavior, safe areas, viewport handling and subtle haptics. No sixth user nav item for Admin; admin tools are role-gated.

## Prototype requirements
- Build all five screens, not just one hero screen.
- Make bottom navigation, theme selection, cosmetic previews, search/filter, tabs, sheets and key CTAs clickable.
- Include realistic interaction states: loading, empty, error, disabled, success, selected, equipped and locked.
- Show screen transitions and micro-interactions with a clear motion language.
- Make the Profile theme apply across the full Profile section only.
- Test visual layouts at 360px, 390px and 430px mobile widths.
- Respect reduced-motion preferences and accessibility contrast.
- Keep the design performant on a Telegram Mini App running on mobile.
- Do not write or modify production source code. This is a design prototype for approval.

## Deliverables
1. Five-screen high-fidelity design.
2. Clickable prototype connecting all five screens.
3. Reusable component library and design tokens.
4. Exportable `DESIGN.md` plus screen assets/code.
5. Motion/interaction specification.
6. A concise list of any backend capabilities the design assumes but current API does not expose.

Start by proposing two clearly different visual directions for the same Profile screen. Then select the strongest direction and apply it consistently across all five screens. Do not stop at wireframes.