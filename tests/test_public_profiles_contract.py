import unittest
from pathlib import Path


class PublicProfilesContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = Path("public_profiles.py").read_text(encoding="utf-8")
        cls.app = Path("app.py").read_text(encoding="utf-8")
        cls.html = Path("web/index.html").read_text(encoding="utf-8")

    def test_public_profile_uses_opaque_uuid_and_private_visibility(self):
        self.assertIn("public_key UUID NOT NULL UNIQUE", self.module)
        self.assertIn("p.public_key=$1 AND p.is_public=TRUE", self.module)
        self.assertIn('app.router.add_get("/api/public-profile/{public_key}"', self.module)
        self.assertNotIn('"telegram_id":', self.module)
        self.assertNotIn('"wallet_address":', self.module)

    def test_profile_customization_is_allowlisted_and_vip_gated(self):
        self.assertIn("AVATAR_STYLES =", self.module)
        self.assertIn("PROFILE_THEMES =", self.module)
        self.assertIn("VIP_FRAMES =", self.module)
        self.assertIn("Premium profile themes and frames require active VIP.", self.module)
        self.assertIn("is_public", self.module)

    def test_achievement_reward_is_one_time_and_ledger_backed(self):
        self.assertIn("UNIQUE(user_id,achievement_code)", self.module)
        self.assertIn("ON CONFLICT(user_id,achievement_code) DO NOTHING", self.module)
        self.assertIn('"achievement:"+str(uid)+":"+code', self.module)
        self.assertIn('core.apply_points(c,uid,int(definition["reward_points"])', self.module)

    def test_achievement_admin_controls_and_routes_exist(self):
        self.assertIn("async def admin_save_achievement", self.module)
        self.assertIn('app.router.add_get("/api/admin/achievements"', self.module)
        self.assertIn('app.router.add_post("/api/admin/achievements"', self.module)

    def test_leaderboard_uses_public_profile_key_not_telegram_id(self):
        self.assertIn('"profile_key":str(p["public_key"]) if visible else None', self.app)
        self.assertIn('onclick="openPublicProfile', self.html)
        self.assertIn("async function openPublicProfile", self.html)

    def test_safe_assets_and_back_navigation_are_present(self):
        self.assertIn("Only abstract, geometric and gradient avatar designs", self.html)
        self.assertIn("syncTelegramBackButton", self.html)
        self.assertIn("handleTelegramBack", self.html)
        self.assertIn('event.key === "Escape"', self.html)
        self.assertIn('id="vipLiveEffect"', self.html)


if __name__ == "__main__":
    unittest.main()
