-- Migration 175: Sandbox compute quota policies, assignments and grants.
--
-- Background
-- ----------
-- `resource_usage_events` (154) records one row per sandbox with `cpu_limit`
-- and `duration_seconds`, and 174 gave those rows a durable `user_id`
-- attribution. That ledger is the meter. This migration adds the
-- *configuration* half of a monthly CPU-hour cap: who a cap applies to, how
-- much it allows, and when an administrator has granted an extra allowance.
--
-- Enforcement lives in application code (`lucent.services.sandbox_quota`).
-- Nothing in this migration blocks, warns or destroys anything. With no policy
-- rows the resolver short-circuits (`has_policies` false) and the create path
-- issues no query against these tables at all.
--
-- Three tables
-- ------------
-- `sandbox_quota_policies` is one budget definition: an organization, a scope
-- mode, a monthly CPU-hour limit, and the overage behaviour. It carries no
-- usage of its own; consumption is always aggregated live from the ledger, so
-- a quota can never disagree with the Usage report.
--
--   * `scope_mode` reuses the token vocabulary exactly:
--       - `global`     one shared pool across the principal the policy is
--                      assigned to (normally the whole organization),
--       - `individual` one pool *per person*, so each member independently
--                      gets the full allowance (a per-user sub-cap).
--   * `enforcement_mode` is the overage behaviour, only consulted when the
--     policy is enabled and the runtime master switch is on:
--       - `off`       the row is staged but inert,
--       - `warn`      allow everything; emit a warning at `warn_percent`,
--       - `block_new` running sandboxes finish, new creates are refused,
--       - `hard`      `block_new` plus the sweeper may destroy running
--                      sandboxes that push the organization over.
--     `block_new` is the safe default once a policy exists.
--   * `monthly_cpu_hours_limit` is NUMERIC(12,3) — millihour precision, which
--     keeps summed intervals from drifting the way a float would, and a range
--     far beyond any real allowance. Zero is legal and means "no new
--     sandboxes"; a negative limit is meaningless and rejected.
--   * `warn_percent` is optional (NULL defers to the runtime
--     `sandbox_limits.warn_percent`), but when present must be 1..100.
--   * `month_timezone` names the calendar boundary. The database only
--     guarantees it is non-empty; the service resolves it with `zoneinfo` and
--     rejects an unknown name at the API boundary. A CHECK against
--     `pg_timezone_names` is deliberately not used: it would make this file's
--     validity depend on the server's tzdata version and on a set that changes
--     with it.
--   * `enabled` is a per-policy switch, separate from the runtime master
--     switch. Disabling a policy leaves its history intact.
--
-- `sandbox_quota_assignments` binds a policy to a principal. `principal_type`
-- is `org` (the whole organization, `principal_id IS NULL`) or `user` (one
-- person, `principal_id` is users.id). `group` is deliberately absent: compute
-- is attributable to exactly one organization and (usually) one requesting
-- user, and a group dimension would add resolution cost without a product
-- decision behind it. Every assignment is resolved, so the effective ceiling is
-- the tightest applicable policy — an organization-wide cap and per-user
-- sub-caps can coexist and all hold.
--
-- `principal_id` is deliberately not a foreign key, matching 152: it is
-- polymorphic (NULL for an org assignment, users.id for a user assignment), so
-- a single FK cannot express it. An assignment naming a later-deleted user is
-- left as an inert row — no acting user matches it — and it is removed with
-- its policy by the `policy_id` cascade.
--
-- `sandbox_quota_grants` records an auditable extra allowance with its own
-- expiry. Admission sums the grants that have not expired into the effective
-- limit. This is deliberately a table rather than a mutable
-- `bonus_cpu_hours` column on the policy: a grant expires on its own, and each
-- one preserves who granted it, why, and when. `created_by` is a plain UUID
-- with no foreign key, so deleting the administrator's account neither erases
-- nor rewrites the audit trail.
--
-- Deliberate divergences from `token_quota_policies` (152)
-- --------------------------------------------------------
-- The shape is intentionally token-like so the resolver, the
-- global/individual vocabulary and "tightest applicable policy wins" can be
-- reasoned about the same way. Three things are not carried over:
--
--   * **No `model_ids`.** A sandbox is created from an image and runs a
--     container; the model choice happens inside it and can change per turn.
--     Compute is charged as CPU-seconds, which does not depend on which model
--     the agent later calls. A model dimension would add a filter with no
--     enforcement meaning and a join that cannot be evaluated at admission.
--   * **No `window_seconds`.** Token limits use a rolling window because an
--     API budget has no natural reset. A compute cap is a monthly budget:
--     users expect a month boundary and a reset date, so the window is the
--     calendar month in the policy's `month_timezone` (default UTC). The
--     service performs the `date_trunc('month', ...)` arithmetic; the schema
--     records only the boundary. An interval that straddles the boundary is
--     charged wholly to the month it started in — the ledger is one row per
--     sandbox (first-close-wins), and splitting it would break that invariant.
--   * **Policies + assignments, rather than one unique row per organization.**
--     The research plan's first draft proposed
--     `sandbox_quota_policies(organization_id UNIQUE, ...)`. The locked
--     decision was per-org *or* per-user caps, mirroring tokens ("we can
--     either do per org or per user"). A single org row cannot express a
--     per-user cap without growing a second table anyway; keeping the token
--     two-table shape means one resolution query covers both cases (`org`
--     assignment for the org pool, `user` assignment for an individual pool),
--     and an organization may legitimately hold an org-wide cap and per-user
--     sub-caps at the same time. `scope_mode` defaults to `global` (152
--     defaults to `individual`) because the common first policy is one
--     organization-wide cap; a per-person cap opts into `individual`.
--
-- No policy rows are seeded
-- -------------------------
-- This is an empty configuration surface. `enabled` defaults TRUE on a policy
-- row, but there are no rows, and the runtime master switch
-- (`sandbox_limits.enabled`) separately defaults false. Creating these tables
-- enables nothing: an administrator must create a policy (and turn the feature
-- on) before any admission check is made.
--
-- Rollout safety
-- --------------
-- Additive only: three new tables, every one empty. No existing table, row or
-- index is touched, so this migration changes no current behavior.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

CREATE TABLE IF NOT EXISTS sandbox_quota_policies (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    scope_mode VARCHAR(16) NOT NULL DEFAULT 'global',
    monthly_cpu_hours_limit NUMERIC(12,3) NOT NULL,
    enforcement_mode VARCHAR(16) NOT NULL DEFAULT 'block_new',
    -- NULL means "use the runtime warn threshold"; 1..100 when present.
    warn_percent INTEGER DEFAULT 80,
    month_timezone VARCHAR(64) NOT NULL DEFAULT 'UTC',
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE sandbox_quota_policies
    DROP CONSTRAINT IF EXISTS sandbox_quota_policies_scope_mode_check;
ALTER TABLE sandbox_quota_policies
    ADD CONSTRAINT sandbox_quota_policies_scope_mode_check
    CHECK (scope_mode IN ('global', 'individual'));

ALTER TABLE sandbox_quota_policies
    DROP CONSTRAINT IF EXISTS sandbox_quota_policies_enforcement_mode_check;
ALTER TABLE sandbox_quota_policies
    ADD CONSTRAINT sandbox_quota_policies_enforcement_mode_check
    CHECK (enforcement_mode IN ('off', 'warn', 'block_new', 'hard'));

-- Zero is legal ("no new sandboxes"); negative is not. A numeric column rather
-- than a float so summed intervals do not accumulate rounding drift.
ALTER TABLE sandbox_quota_policies
    DROP CONSTRAINT IF EXISTS sandbox_quota_policies_limit_non_negative;
ALTER TABLE sandbox_quota_policies
    ADD CONSTRAINT sandbox_quota_policies_limit_non_negative
    CHECK (monthly_cpu_hours_limit >= 0);

-- A NULL passes a CHECK, so this constrains only an explicit value; NULL is
-- reserved for "defer to the runtime threshold".
ALTER TABLE sandbox_quota_policies
    DROP CONSTRAINT IF EXISTS sandbox_quota_policies_warn_percent_check;
ALTER TABLE sandbox_quota_policies
    ADD CONSTRAINT sandbox_quota_policies_warn_percent_check
    CHECK (warn_percent BETWEEN 1 AND 100);

-- Empty or whitespace-only is not a timezone. The service validates the name
-- itself; the database only refuses the obviously unusable value.
ALTER TABLE sandbox_quota_policies
    DROP CONSTRAINT IF EXISTS sandbox_quota_policies_month_timezone_check;
ALTER TABLE sandbox_quota_policies
    ADD CONSTRAINT sandbox_quota_policies_month_timezone_check
    CHECK (length(btrim(month_timezone)) > 0);

-- Resolution starts from the organization, so that is the index column. Not
-- unique: one organization may hold an org-wide cap plus per-user sub-caps.
CREATE INDEX IF NOT EXISTS idx_sandbox_quota_policies_org
    ON sandbox_quota_policies (organization_id);

CREATE TABLE IF NOT EXISTS sandbox_quota_assignments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    policy_id UUID NOT NULL
        REFERENCES sandbox_quota_policies(id) ON DELETE CASCADE,
    principal_type VARCHAR(16) NOT NULL,
    -- NULL for an org assignment; users.id for a user assignment.
    principal_id UUID
);

ALTER TABLE sandbox_quota_assignments
    DROP CONSTRAINT IF EXISTS sandbox_quota_assignments_principal_type_check;
ALTER TABLE sandbox_quota_assignments
    ADD CONSTRAINT sandbox_quota_assignments_principal_type_check
    CHECK (principal_type IN ('org', 'user'));

-- The org assignment carries no id (the org is already on the policy); the
-- user assignment must name one. A half-specified principal would otherwise
-- read as org-wide and apply far more broadly than the admin intended.
ALTER TABLE sandbox_quota_assignments
    DROP CONSTRAINT IF EXISTS sandbox_quota_assignments_principal_pairing;
ALTER TABLE sandbox_quota_assignments
    ADD CONSTRAINT sandbox_quota_assignments_principal_pairing
    CHECK (
        (principal_type = 'org' AND principal_id IS NULL)
        OR (principal_type = 'user' AND principal_id IS NOT NULL)
    );

-- One assignment per (policy, principal). A plain UNIQUE treats NULLs as
-- distinct, so duplicate org assignments would slip through; COALESCE folds
-- the NULL org id into a sentinel and makes the uniqueness claim total. This
-- mirrors `uniq_token_quota_assignments_principal` (152).
CREATE UNIQUE INDEX IF NOT EXISTS uniq_sandbox_quota_assignments_principal
    ON sandbox_quota_assignments (
        policy_id,
        principal_type,
        COALESCE(principal_id, '00000000-0000-0000-0000-000000000000'::uuid)
    );

-- Cascade lookups ("everything assigned to this policy") and the reverse
-- lookup ("which policies name this user"), respectively.
CREATE INDEX IF NOT EXISTS idx_sandbox_quota_assignments_policy
    ON sandbox_quota_assignments (policy_id);
CREATE INDEX IF NOT EXISTS idx_sandbox_quota_assignments_principal_type_id
    ON sandbox_quota_assignments (principal_type, principal_id);

CREATE TABLE IF NOT EXISTS sandbox_quota_grants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    organization_id UUID NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    -- Extra CPU-hours on top of the applicable policy limit. Strictly positive:
    -- a zero grant would read as a grant and change nothing.
    cpu_hours NUMERIC(12,3) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    reason TEXT,
    -- Granting administrator. Plain UUID with no FK so the grant audit
    -- outlives the account that created it.
    created_by UUID,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE sandbox_quota_grants
    DROP CONSTRAINT IF EXISTS sandbox_quota_grants_cpu_hours_positive;
ALTER TABLE sandbox_quota_grants
    ADD CONSTRAINT sandbox_quota_grants_cpu_hours_positive
    CHECK (cpu_hours > 0);

-- Admission sums active grants for one organization, expiring them by time, so
-- the pair is exactly the predicate it runs.
CREATE INDEX IF NOT EXISTS idx_sandbox_quota_grants_org_expires
    ON sandbox_quota_grants (organization_id, expires_at);

COMMENT ON TABLE sandbox_quota_policies IS
    'Monthly CPU-hour budget for an organization or its members. Empty by default: no policy means the feature is inert.';

COMMENT ON COLUMN sandbox_quota_policies.scope_mode IS
    '''global'' is one shared pool for the assigned principal; ''individual'' is one pool per person (a per-user sub-cap).';

COMMENT ON COLUMN sandbox_quota_policies.month_timezone IS
    'Calendar-month boundary for the allowance. Non-empty is the only database guarantee; the service validates the zone name.';

COMMENT ON COLUMN sandbox_quota_policies.warn_percent IS
    'Warn threshold percentage (1-100). Only consulted by warn mode; NULL defers to the sandbox_limits.warn_percent runtime setting.';

COMMENT ON TABLE sandbox_quota_assignments IS
    'Binds a quota policy to an org (principal_id NULL) or a user (principal_id = users.id). Uniqueness is total via COALESCE of the NULL org id.';

COMMENT ON TABLE sandbox_quota_grants IS
    'Auditable, self-expiring extra CPU-hour allowance. Admission sums unexpired grants into the effective limit.';

COMMENT ON COLUMN sandbox_quota_grants.created_by IS
    'Administrator who granted the allowance. No FK: the audit trail must outlive the account.';
