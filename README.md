# earnwave

## Discovery Campaign Marketplace

The Campaigns section is the sponsored discovery marketplace. Advertisers reserve their USDT budget before review; approved campaign completions credit users in Points (1,000 Points = 1 USDT).

- Campaign cover images are uploaded to Cloudinary; PostgreSQL stores only the secure image URL.
- Telegram public channel/group membership can be verified through the Bot API when the bot has the required admin access.
- Other platforms use proof submission and admin review until a reliable official verification integration is available.
- Campaign and proof moderation endpoints are registered by `campaign_discovery.py`.
