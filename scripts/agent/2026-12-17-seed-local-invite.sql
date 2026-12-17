-- Local wrangler dev only. Never apply with --remote.
-- Creates a reusable admin invite for empty local D1 after migrations.
-- Register: POST /api/auth/register with invite_code LOCAL-DEV-BOOT
INSERT OR IGNORE INTO invite_codes (code, role, note)
VALUES (
  'LOCAL-DEV-BOOT',
  'admin',
  'local wrangler dev bootstrap; do not use on remote'
);
