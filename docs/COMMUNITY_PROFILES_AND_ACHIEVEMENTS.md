# Community Profiles and Reward-Backed Achievements

## Public profiles
- Every account receives a random UUID public key; Telegram numeric IDs and usernames are not used as public identifiers.
- Leaderboard rows display the member's chosen display name and link to the public card only when the member has enabled public visibility.
- Public cards expose only the selected display name, curated abstract avatar style, theme, eligible VIP frame, current all-time rank, earned-point total, completed task/campaign counts, qualified referrals, and join date.
- Wallet addresses, balances, transaction history, withdrawals, Telegram IDs, phone numbers, and email addresses are not part of public profile responses.
- Members can make their profile private at any time.
- Avatar artwork is curated abstract/geometric/gradient only. No user-uploaded image path is provided, preventing human, animal, adult, or inappropriate imagery from being displayed.
- Basic customization is available to all members; premium themes and frames are cosmetic VIP benefits only.

## Achievement rewards
- Achievement criteria use verified approved tasks, qualified referrals, approved campaign completions, or eligible earned points.
- Every achievement has a configurable target and Points reward; administrators can update title, description, category, target, reward, and active status.
- Rewards are claimed once per member and achievement.
- The unique (user_id, achievement_code) claim constraint and core.apply_points idempotency key prevent duplicate credits.
- Each successful claim is recorded in achievement_claims and the Points Ledger.
- Achievement rewards are equal for VIP and non-VIP members and do not change VIP earning limits or ad limits.

## Navigation and visual experience
- Leaderboard has a persistent header shortcut and its own ranking page.
- Public profile sheets and profile editor have close controls and Telegram BackButton support.
- Escape and Telegram Back dismiss focused fields before closing the active sheet or returning to the previous page.
- VIP atmosphere is low-density and non-interactive; reduced-motion preferences disable animation.
- The rain effect uses several light layers with staggered motion rather than a dense repeated screen overlay.

## Validation
- tests/test_public_profiles_contract.py covers public identifier privacy, VIP customization gating, one-time ledger-backed claims, admin routes, leaderboard profile links, safe assets, and back navigation.
