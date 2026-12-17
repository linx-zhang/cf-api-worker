#!/usr/bin/env bash
# Seed a local-only admin invite into wrangler D1 (--local only).
# Usage (from repo root):
#   bash scripts/agent/seed-local.sh
# Then register: invite_code=LOCAL-DEV-BOOT
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
SQL="$ROOT/scripts/agent/2026-12-17-seed-local-invite.sql"
if [[ "${1:-}" == "--remote" ]]; then
  echo "refusing --remote: this seed is for local D1 only" >&2
  exit 1
fi
CI=1 npx wrangler d1 execute api-worker-db --local --file="$SQL"
echo "OK  invite_code=LOCAL-DEV-BOOT (role=admin). Register via POST /api/auth/register"
