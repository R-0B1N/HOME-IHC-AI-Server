#!/usr/bin/env bash
# Entry point called by .github/workflows/chatwoot-upgrade.yml over SSH.
# preflight and rehearsal never change live Chatwoot. backup, cutover and rollback each
# require their own exact confirm phrase (checked here again, after the workflow's check).
set -uo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
export CW_TS="${CW_TS:-$(date -u +%Y%m%dT%H%M%SZ)}"
PHASE="${1:-}"
mkdir -p "$HOME/chatwoot-upgrade" && chmod 700 "$HOME/chatwoot-upgrade"
exec 9>"$HOME/chatwoot-upgrade/.lock"
flock -n 9 || { echo "another chatwoot-upgrade phase is running"; echo 1 > "${CW_RC_FILE:-/dev/null}"; exit 1; }
need() { [ "${CW_CONFIRM:-}" = "$1" ] || { echo "phase '$PHASE' needs confirm phrase: $1"; echo 1 > "${CW_RC_FILE:-/dev/null}"; exit 1; }; }
case "$PHASE" in
  preflight) bash "$SCRIPTS/preflight.sh" strict ;;
  rehearsal) bash "$SCRIPTS/rehearsal.sh" ;;
  backup)    need "BACKUP chatwoot v4.15.1"; bash "$SCRIPTS/backup.sh" ;;
  cutover)   need "CUTOVER v4.19.1 a0d571a3"; bash "$SCRIPTS/cutover.sh" ;;
  rollback)  need "ROLLBACK chatwoot to v4.15.1"; bash "$SCRIPTS/rollback.sh" ;;
  *) echo "unknown phase '$PHASE'"; false ;;
esac
rc=$?
echo "$rc" > "${CW_RC_FILE:-/dev/null}"
exit "$rc"
