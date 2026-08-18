#!/usr/bin/env bash
# Needs a freebase.cloud account (free, no card): https://freebase.cloud
# preflight.sh — everything you should run before the first real write.
#
#   export SOURCE_REDIS_URL='rediss://default:PASSWORD@redis-12345.example.com:12345'
#   export TARGET_REDIS_URL='redis://HOST:6379/0'
#   ./examples/preflight.sh 'session:*'
#
# Nothing here writes to the target. The single write to the *source* is a
# 60-second probe key used to read its RDB payload version; it is deleted
# immediately afterwards.

set -euo pipefail

PATTERN="${1:-*}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

: "${SOURCE_REDIS_URL:?set SOURCE_REDIS_URL}"
: "${TARGET_REDIS_URL:?set TARGET_REDIS_URL}"

echo "== step 1: can this keyspace move at all?"
if ! python3 "$ROOT/tools/module_scan.py"; then
  echo
  echo "Scan says no. Read the blocker list above before doing anything else."
  echo "A partial migration that drops your JSON documents is worse than no"
  echo "migration, because it looks like it worked."
  exit 1
fi

echo
echo "== step 2: how many keys match ${PATTERN}, and what would be skipped?"
python3 "$ROOT/tools/keymove.py" --dry-run --match "$PATTERN"

echo
echo "== step 3: is the target already holding keys under that pattern?"
if command -v redis-cli >/dev/null 2>&1; then
  EXISTING=$(redis-cli -u "$TARGET_REDIS_URL" --scan --pattern "$PATTERN" | wc -l)
  echo "target currently has ${EXISTING} matching keys"
  if [ "$EXISTING" -gt 0 ]; then
    echo "RESTORE will refuse those keys unless you pass --replace."
    echo "Decide which side is authoritative before you pass it."
  fi
else
  echo "redis-cli not installed; skipping (the migration itself does not need it)"
fi

echo
cat <<'PLAN'
== step 4: the plan, written down before you run it

  apply     python3 tools/keymove.py --apply  --match "$PATTERN"
  verify    python3 tools/keymove.py --verify --match "$PATTERN"
  rollback  python3 tools/keymove.py --undo keymove-manifest.jsonl

The manifest records every key the tool actually wrote, so the rollback
deletes those and only those. It does not FLUSHDB. If you are sharing the
target database with anything else, that distinction is the whole point.
PLAN
