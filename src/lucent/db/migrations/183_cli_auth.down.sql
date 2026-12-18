-- Down migration for 183: remove first-party CLI authorization state.
--
-- Drops only objects introduced by 183. No API key is touched: keys already
-- minted through the CLI live in `api_keys` and remain valid until revoked or
-- expired. Only the short-lived, already-spent authorization records go away.
--
-- No CASCADE anywhere: if a later migration has grown a dependency on either
-- table, the DROP aborts instead of silently deleting that object's data.
--
-- No explicit BEGIN/COMMIT: the migration runner opens one transaction per file.

DROP INDEX IF EXISTS idx_cli_pkce_codes_expiry;
DROP TABLE IF EXISTS cli_pkce_codes;

DROP INDEX IF EXISTS idx_cli_device_codes_expiry;
DROP INDEX IF EXISTS idx_cli_device_codes_live;
DROP TABLE IF EXISTS cli_device_codes;
