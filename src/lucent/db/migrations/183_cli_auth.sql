-- Migration 183: server-side state for first-party CLI authorization.
--
-- The CLI cannot hold a browser session, and asking a user to paste a raw API
-- key is how keys end up in shell history. This migration adds the two
-- short-lived authorization records the CLI flows need: RFC 8628 device codes
-- and RFC 7636 PKCE authorization codes. Neither table ever stores a bearer
-- credential — only hashes of short-lived, single-use codes. The API key that
-- is ultimately minted lives in `api_keys` and is created through the normal
-- repository path.
--
-- Why two tables rather than one
-- ------------------------------
-- The flows differ in who proves what. A device code is redeemed by a client
-- polling an unauthenticated endpoint (`POST /api/auth/cli/token`) and is only
-- marked usable after a logged-in human explicitly approves it. A PKCE code is
-- redeemed against a `code_verifier` the client kept locally, after the
-- browser (which already holds a session) redirected to a loopback URI. Merging
-- them would make the state machine branch more and the audit trail worse.
--
-- Security shape
-- --------------
--   * device_code / authorization code are random and stored as SHA-256 hashes;
--     the plaintext exists only in the response, never in a column or a log.
--   * `consumed_at` is the single-use latch. Redemption is an atomic
--     `UPDATE ... WHERE consumed_at IS NULL ... RETURNING`, so two concurrent
--     polls cannot both mint a key.
--   * Device approval is a separate, session-authenticated, CSRF-checked
--     action. A raw device/user code alone can only ever reach
--     `authorization_pending`; it can never redeem.
--   * `expires_at` is per row. Device codes live 10 minutes; PKCE codes 10
--     minutes.
--
-- Cleanup
-- -------
-- Expired rows are dead weight and, for the device table, a slow-growth hazard
-- when a client is abandoned mid-flow. The sweep is deliberately NOT run from
-- this file (migrations must be idempotent and fast):
--
--     DELETE FROM cli_device_codes WHERE expires_at < NOW() - INTERVAL '1 day';
--     DELETE FROM cli_pkce_codes   WHERE expires_at < NOW() - INTERVAL '1 day';
--
-- A natural home for that sweep is the daemon's periodic maintenance pass
-- (`src/lucent/services/stale_reaper.py`, wired into the daemon loop alongside
-- the other stale-work reapers — it already runs cross-tenant housekeeping on
-- a timer). Until that exists, the `expires_at` indexes below keep the sweep
-- cheap and bounded when it is added.
--
-- No explicit BEGIN/COMMIT: the migration runner opens one transaction per file.

CREATE TABLE IF NOT EXISTS cli_device_codes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    -- SHA-256 of the RFC 8628 device_code. The plaintext is returned once.
    device_code_hash TEXT NOT NULL UNIQUE,
    -- SHA-256 of the normalized (dash/space-stripped, upper-cased) user code.
    user_code_hash TEXT NOT NULL UNIQUE,
    -- What the human is being asked to approve, shown verbatim on the page.
    application_name VARCHAR(200) NOT NULL,
    device_name VARCHAR(200) NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'consumed')),
    -- Set only when a logged-in human approves or denies the request.
    user_id UUID REFERENCES users(id) ON DELETE CASCADE,
    organization_id UUID REFERENCES organizations(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    -- RFC 8628 slow_down bookkeeping. The client must not poll faster than
    -- poll_interval_seconds; a faster poll is answered with slow_down.
    poll_interval_seconds INTEGER NOT NULL DEFAULT 5
        CHECK (poll_interval_seconds > 0),
    last_polled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    approved_at TIMESTAMPTZ,
    denied_at TIMESTAMPTZ,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE cli_device_codes IS
    'RFC 8628 device authorization requests. Hashes only; single-use via consumed_at.';

-- Poll lookup is by hash and only ever touches an unexpired, unconsumed row.
CREATE INDEX IF NOT EXISTS idx_cli_device_codes_live
    ON cli_device_codes (device_code_hash)
    WHERE consumed_at IS NULL;

-- Cleanup sweep (see header).
CREATE INDEX IF NOT EXISTS idx_cli_device_codes_expiry
    ON cli_device_codes (expires_at);

CREATE TABLE IF NOT EXISTS cli_pkce_codes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    -- SHA-256 of the authorization code returned to the loopback client.
    code_hash TEXT NOT NULL UNIQUE,
    -- RFC 7636 S256 challenge. `plain` is rejected by the API, and the CHECK
    -- keeps a future writer from storing a downgraded method.
    code_challenge TEXT NOT NULL,
    code_challenge_method VARCHAR(8) NOT NULL DEFAULT 'S256'
        CHECK (code_challenge_method = 'S256'),
    redirect_uri TEXT NOT NULL,
    application_name VARCHAR(200) NOT NULL,
    device_name VARCHAR(200) NOT NULL,
    -- Authorization happens in the browser, so both are always known here.
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    organization_id UUID REFERENCES organizations(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMENT ON TABLE cli_pkce_codes IS
    'RFC 7636 PKCE authorization codes for loopback CLI clients. Hashes only; single-use via consumed_at.';

CREATE INDEX IF NOT EXISTS idx_cli_pkce_codes_expiry
    ON cli_pkce_codes (expires_at);
