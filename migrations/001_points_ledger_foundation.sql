-- EarnWave points ledger foundation.
-- Additive migration only: does not change existing balances or withdrawals.
-- Apply manually only after a verified database backup.

BEGIN;

CREATE TABLE IF NOT EXISTS points_ledger (
    ledger_id BIGSERIAL PRIMARY KEY,
    user_id BIGINT NOT NULL,
    delta BIGINT NOT NULL CHECK (delta <> 0),
    balance_after BIGINT NOT NULL CHECK (balance_after >= 0),
    source VARCHAR(40) NOT NULL,
    reference_id VARCHAR(160),
    idempotency_key VARCHAR(200) NOT NULL UNIQUE,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_points_ledger_user_created
    ON points_ledger (user_id, created_at DESC, ledger_id DESC);

CREATE OR REPLACE FUNCTION apply_points_delta(
    p_user_id BIGINT,
    p_delta BIGINT,
    p_source VARCHAR,
    p_idempotency_key VARCHAR,
    p_reference_id VARCHAR DEFAULT NULL,
    p_note TEXT DEFAULT NULL
)
RETURNS TABLE (
    applied BOOLEAN,
    resulting_balance BIGINT,
    resulting_ledger_id BIGINT
)
LANGUAGE plpgsql
AS $$
DECLARE
    v_balance BIGINT;
    v_ledger_id BIGINT;
    v_existing_user BIGINT;
BEGIN
    IF p_delta = 0 THEN
        RAISE EXCEPTION 'Points delta must not be zero';
    END IF;
    IF p_source IS NULL OR length(trim(p_source)) = 0 THEN
        RAISE EXCEPTION 'Points source is required';
    END IF;
    IF p_idempotency_key IS NULL OR length(trim(p_idempotency_key)) = 0 THEN
        RAISE EXCEPTION 'Idempotency key is required';
    END IF;

    -- Lock the user row so concurrent credits/debits cannot overwrite balances.
    SELECT points INTO v_balance
      FROM users
     WHERE user_id = p_user_id
     FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'User not found';
    END IF;

    -- Idempotency: a repeated event never applies its delta twice.
    SELECT l.user_id, l.balance_after, l.ledger_id
      INTO v_existing_user, v_balance, v_ledger_id
      FROM points_ledger l
     WHERE l.idempotency_key = p_idempotency_key;

    IF FOUND THEN
        IF v_existing_user <> p_user_id THEN
            RAISE EXCEPTION 'Idempotency key already belongs to another user';
        END IF;
        RETURN QUERY SELECT FALSE, v_balance, v_ledger_id;
        RETURN;
    END IF;

    SELECT points INTO v_balance
      FROM users
     WHERE user_id = p_user_id
     FOR UPDATE;

    IF p_delta < 0 AND v_balance < -p_delta THEN
        RAISE EXCEPTION 'Insufficient points';
    END IF;

    IF (p_delta > 0 AND v_balance > 9223372036854775807 - p_delta) THEN
        RAISE EXCEPTION 'Points balance overflow';
    END IF;

    UPDATE users
       SET points = points + p_delta
     WHERE user_id = p_user_id
     RETURNING points INTO v_balance;

    INSERT INTO points_ledger (
        user_id, delta, balance_after, source,
        reference_id, idempotency_key, note
    ) VALUES (
        p_user_id, p_delta, v_balance, p_source,
        p_reference_id, p_idempotency_key, p_note
    )
    RETURNING ledger_id INTO v_ledger_id;

    RETURN QUERY SELECT TRUE, v_balance, v_ledger_id;
END;
$$;

COMMIT;
