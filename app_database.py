"""Shared app-specific PostgreSQL schema setup used by the web service and restore tooling."""

async def setup_database(core):
    async with core.db_pool.acquire() as c:
        await c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS rejection_reason TEXT NOT NULL DEFAULT ''")
        await c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS reviewed_by BIGINT")
        await c.execute("ALTER TABLE withdrawals ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ")
        await c.execute("""CREATE TABLE IF NOT EXISTS admin_audit_log(
            audit_id BIGSERIAL PRIMARY KEY,admin_id BIGINT NOT NULL,action TEXT NOT NULL,
            target_type TEXT NOT NULL,target_id TEXT NOT NULL,detail JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await c.execute("CREATE INDEX IF NOT EXISTS admin_audit_log_created ON admin_audit_log(audit_id DESC)")
        await c.execute("""CREATE TABLE IF NOT EXISTS admin_backup_log(backup_id BIGSERIAL PRIMARY KEY,admin_id BIGINT NOT NULL,sha256 CHAR(64) NOT NULL,compressed_bytes BIGINT NOT NULL,table_count INTEGER NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await c.execute("CREATE INDEX IF NOT EXISTS admin_backup_log_created ON admin_backup_log(backup_id DESC)")
        await c.execute("""CREATE TABLE IF NOT EXISTS user_support_tickets(
            ticket_id BIGSERIAL PRIMARY KEY,user_id BIGINT NOT NULL REFERENCES users(user_id),
            subject TEXT NOT NULL,message TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','answered','closed')),
            admin_reply TEXT NOT NULL DEFAULT '',replied_by BIGINT,replied_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await c.execute("CREATE INDEX IF NOT EXISTS user_support_tickets_user ON user_support_tickets(user_id,ticket_id DESC)")
        await c.execute("CREATE INDEX IF NOT EXISTS user_support_tickets_queue ON user_support_tickets(status,updated_at DESC)")
        await c.execute("""CREATE TABLE IF NOT EXISTS announcements(
            announcement_id BIGSERIAL PRIMARY KEY,title TEXT NOT NULL,message TEXT NOT NULL,
            is_published BOOLEAN NOT NULL DEFAULT TRUE,created_by BIGINT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
        await c.execute("""CREATE TABLE IF NOT EXISTS user_notifications(
            notification_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            dedupe_key TEXT NOT NULL UNIQUE,
            is_read BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE INDEX IF NOT EXISTS user_notifications_inbox
            ON user_notifications(user_id, notification_id DESC)""")
        await c.execute("""CREATE TABLE IF NOT EXISTS provider_revenue_entries(
            revenue_id BIGSERIAL PRIMARY KEY,
            provider TEXT NOT NULL CHECK(provider IN ('monetag','adsun')),
            report_date DATE NOT NULL,
            impressions BIGINT NOT NULL DEFAULT 0 CHECK(impressions>=0),
            revenue_usdt NUMERIC(20,8) NOT NULL CHECK(revenue_usdt>=0),
            note TEXT NOT NULL DEFAULT '',
            recorded_by BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(provider,report_date)
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS daily_mission_funds(
            fund_id BIGSERIAL PRIMARY KEY,
            source_revenue_id BIGINT NOT NULL UNIQUE REFERENCES provider_revenue_entries(revenue_id),
            provider TEXT NOT NULL CHECK(provider IN ('monetag','adsun')),
            report_date DATE NOT NULL,
            funded_usdt NUMERIC(20,8) NOT NULL CHECK(funded_usdt>0),
            funded_points BIGINT NOT NULL CHECK(funded_points>0),
            remaining_points BIGINT NOT NULL CHECK(remaining_points>=0 AND remaining_points<=funded_points),
            created_by BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("CREATE INDEX IF NOT EXISTS daily_mission_funds_available ON daily_mission_funds(remaining_points,fund_id)")
        await c.execute("ALTER TABLE daily_checkins ADD COLUMN IF NOT EXISTS fund_id BIGINT REFERENCES daily_mission_funds(fund_id)")
        await c.execute("""CREATE TABLE IF NOT EXISTS daily_mission_claims(
            claim_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            mission_date DATE NOT NULL,
            fund_id BIGINT NOT NULL REFERENCES daily_mission_funds(fund_id),
            points_awarded BIGINT NOT NULL CHECK(points_awarded>0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id,mission_date)
        )""")
        await c.execute("CREATE INDEX IF NOT EXISTS daily_mission_claims_user ON daily_mission_claims(user_id,mission_date DESC)")
        await c.execute("ALTER TABLE daily_checkins ADD COLUMN IF NOT EXISTS fund_id BIGINT REFERENCES daily_mission_funds(fund_id)")
        await c.execute("""CREATE TABLE IF NOT EXISTS user_daily_goals(
            user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
            goal_points INTEGER NOT NULL DEFAULT 100 CHECK(goal_points BETWEEN 10 AND 100000),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_plans(
            plan_id BIGSERIAL PRIMARY KEY,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            badge_label TEXT NOT NULL DEFAULT 'VIP',
            accent TEXT NOT NULL DEFAULT 'gold',
            duration_days INTEGER NOT NULL DEFAULT 30 CHECK(duration_days BETWEEN 1 AND 3650),
            price_usdt NUMERIC(20,8) NOT NULL DEFAULT 0 CHECK(price_usdt>=0),
            price_points BIGINT NOT NULL DEFAULT 0 CHECK(price_points>=0),
            allow_usdt BOOLEAN NOT NULL DEFAULT TRUE,
            allow_points BOOLEAN NOT NULL DEFAULT TRUE,
            price_stars INTEGER NOT NULL DEFAULT 0 CHECK(price_stars>=0),
            allow_stars BOOLEAN NOT NULL DEFAULT TRUE,
            vip_badge_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            priority_support_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            early_access_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            benefits TEXT[] NOT NULL DEFAULT '{}',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE TABLE IF NOT EXISTS vip_memberships(
            membership_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            status TEXT NOT NULL CHECK(status IN ('active','expired','revoked','superseded')),
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL,
            granted_by BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE TABLE IF NOT EXISTS vip_test_access(
            user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
            expires_at TIMESTAMPTZ NOT NULL,
            granted_by BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE TABLE IF NOT EXISTS user_vip_visual_settings(
            user_id BIGINT PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
            live_effect TEXT NOT NULL DEFAULT 'none' CHECK(live_effect IN ('none','rain','snow','galaxy','aurora')),
            profile_theme TEXT NOT NULL DEFAULT 'obsidian' CHECK(profile_theme IN ('obsidian','imperial','jade','aurora','crimson','celestial','glacier')),
            avatar_frame TEXT NOT NULL DEFAULT 'none' CHECK(avatar_frame IN ('none','halo','filigree','crown','monolith')),
            name_accent TEXT NOT NULL DEFAULT 'silver' CHECK(name_accent IN ('silver','gold','jade','aurora','crimson','violet')),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_usdt BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ALTER COLUMN allow_usdt SET DEFAULT FALSE""")
        await c.execute("""UPDATE vip_plans SET allow_usdt=FALSE WHERE allow_usdt IS DISTINCT FROM FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_points BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ALTER COLUMN allow_points SET DEFAULT FALSE""")
        await c.execute("""UPDATE vip_plans SET allow_points=FALSE WHERE allow_points IS DISTINCT FROM FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS price_stars INTEGER NOT NULL DEFAULT 0 CHECK(price_stars>=0)""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS allow_stars BOOLEAN NOT NULL DEFAULT TRUE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS vip_badge_enabled BOOLEAN NOT NULL DEFAULT TRUE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS priority_support_enabled BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""ALTER TABLE vip_plans ADD COLUMN IF NOT EXISTS early_access_enabled BOOLEAN NOT NULL DEFAULT FALSE""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_memberships_user_status_idx
            ON vip_memberships(user_id,status,expires_at DESC)""")
        await c.execute("""INSERT INTO vip_plans(
            code,name,badge_label,accent,duration_days,price_stars,allow_stars,
            vip_badge_enabled,priority_support_enabled,early_access_enabled,
            benefits,is_active,sort_order,allow_usdt,allow_points,price_usdt,price_points)
            VALUES(
              'vip_experience','VIP Experience','VIP MEMBER','gold',365,59,TRUE,
              TRUE,FALSE,FALSE,
              ARRAY['App-wide live effects','Exclusive profile themes','VIP badge',
                    'Animated profile frame','Advanced profile customization'],
              TRUE,1,FALSE,FALSE,0,0)
            ON CONFLICT(code) DO UPDATE SET
              name=EXCLUDED.name,badge_label=EXCLUDED.badge_label,accent=EXCLUDED.accent,
              duration_days=365,price_stars=59,allow_stars=TRUE,
              vip_badge_enabled=TRUE,priority_support_enabled=FALSE,early_access_enabled=FALSE,
              benefits=EXCLUDED.benefits,is_active=TRUE,sort_order=1,
              allow_usdt=FALSE,allow_points=FALSE,price_usdt=0,price_points=0,updated_at=NOW()""")
        await c.execute("""UPDATE vip_plans SET
            is_active=(code='vip_experience'),
            allow_usdt=FALSE,allow_points=FALSE,
            priority_support_enabled=FALSE,early_access_enabled=FALSE""")
        # Existing active members keep their paid expiry; only their cosmetic
        # plan identity is migrated to the single VIP Experience membership.
        await c.execute("""UPDATE vip_memberships SET plan_code='vip_experience'
            WHERE status='active' AND expires_at>NOW() AND plan_code<>'vip_experience'""")
        await c.execute("""CREATE TABLE IF NOT EXISTS vip_support_tickets(
            ticket_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            membership_id BIGINT NOT NULL REFERENCES vip_memberships(membership_id),
            subject VARCHAR(100) NOT NULL,
            message TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','in_progress','resolved','closed')),
            admin_note TEXT,
            handled_by BIGINT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_support_user_created_idx ON vip_support_tickets(user_id,created_at DESC)""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_support_status_created_idx ON vip_support_tickets(status,created_at DESC)""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_purchase_orders(
            order_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            duration_days INTEGER NOT NULL DEFAULT 30 CHECK(duration_days BETWEEN 1 AND 3650),
            payment_method TEXT NOT NULL CHECK(payment_method IN ('points','usdt')),
            amount_usdt NUMERIC(20,8),
            amount_points BIGINT,
            network TEXT,
            txid TEXT,
            status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','paid')),
            membership_id BIGINT REFERENCES vip_memberships(membership_id),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reviewed_at TIMESTAMPTZ,
            reviewed_by BIGINT
        )""")
        await c.execute("""ALTER TABLE vip_purchase_orders ADD COLUMN IF NOT EXISTS duration_days INTEGER NOT NULL DEFAULT 30""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_purchase_unique_txid
            ON vip_purchase_orders(network,LOWER(txid)) WHERE txid IS NOT NULL""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_purchase_user_created_idx
            ON vip_purchase_orders(user_id,created_at DESC)""")
        await c.execute("""UPDATE vip_purchase_orders SET status='rejected'
            WHERE status='pending'""")

        await c.execute("""CREATE TABLE IF NOT EXISTS vip_stars_orders(
            order_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(user_id),
            plan_code TEXT NOT NULL REFERENCES vip_plans(code),
            duration_days INTEGER NOT NULL CHECK(duration_days BETWEEN 1 AND 3650),
            amount_stars INTEGER NOT NULL CHECK(amount_stars>0),
            invoice_payload TEXT NOT NULL UNIQUE,
            status TEXT NOT NULL DEFAULT 'pending'
              CHECK(status IN ('pending','paid','cancelled','refund_pending','refunded')),
            membership_id BIGINT REFERENCES vip_memberships(membership_id),
            telegram_payment_charge_id TEXT,
            provider_payment_charge_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            paid_at TIMESTAMPTZ,
            refunded_at TIMESTAMPTZ
        )""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_stars_unique_telegram_charge
            ON vip_stars_orders(telegram_payment_charge_id) WHERE telegram_payment_charge_id IS NOT NULL""")
        await c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS vip_stars_one_pending_per_tier
            ON vip_stars_orders(user_id,plan_code) WHERE status='pending'""")
        await c.execute("""CREATE INDEX IF NOT EXISTS vip_stars_user_created_idx
            ON vip_stars_orders(user_id,created_at DESC)""")
        # Old pending invoices for retired VIP tiers/prices cannot pass the fixed
        # 365-day, 59-Star pre-checkout validation. Cancel them so users can create
        # a fresh invoice instead of being trapped by the one-pending-order index.
        await c.execute("""UPDATE vip_stars_orders SET status='cancelled'
            WHERE status='pending'
              AND (plan_code<>'vip_experience' OR duration_days<>365 OR amount_stars<>59)""")

        await c.execute("""CREATE TABLE IF NOT EXISTS monetag_ad_sessions(
            ymid TEXT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            processed_at TIMESTAMPTZ
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS adsun_reward_events(
            event_id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            block_id TEXT NOT NULL,
            reward_timestamp BIGINT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id,block_id,reward_timestamp)
        )""")

        await c.execute("""CREATE TABLE IF NOT EXISTS admin_point_adjustments(
            adjustment_id BIGSERIAL PRIMARY KEY,
            admin_id BIGINT NOT NULL,
            user_id BIGINT NOT NULL,
            delta BIGINT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
