-- Down migration for 175: remove sandbox compute quota configuration.
--
-- Drops only the three tables this migration created, in reverse dependency
-- order. Every index, constraint and comment above lives on one of these
-- tables and is removed with it. No existing table or row is touched: the
-- usage ledger (`resource_usage_events`), its 174 attribution column, and the
-- token quota tables are all untouched, so this rollback loses quota
-- configuration only — never measured usage or token configuration.
--
-- No explicit BEGIN/COMMIT: the runner opens one transaction per file.

DROP TABLE IF EXISTS sandbox_quota_grants;
DROP TABLE IF EXISTS sandbox_quota_assignments;
DROP TABLE IF EXISTS sandbox_quota_policies;
