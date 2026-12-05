#!/usr/bin/env bash
# Shared helpers for the Chatwoot upgrade phases (.github/workflows/chatwoot-upgrade.yml).
# Rules: never print values from /opt/crm/chatwoot/.env, never print tokens, never print
# customer data (this repository is public, so Actions logs are public).

CW_DIR=/opt/crm/chatwoot
CW_COMPOSE="$CW_DIR/docker-compose.yml"
CW_ENV="$CW_DIR/.env"
CW_PATCH="$CW_DIR/disable_24_hour_window.rb"
CW_PATCH_SHA=485fc775232e92204125c60651562a4a5af5952ffec61ed4e0a9f8fac39369b5
CW_DATA=/opt/crm/chatwoot_data
CW_DB=chatwoot
PG_CT=crm-postgres
WEB_CT=crm-chatwoot-web
WORKER_CT=crm-chatwoot-worker
REDIS_CT=crm-chatwoot-redis
WEB_SVC=chatwoot-web
WORKER_SVC=chatwoot-worker

OLD_IMG=chatwoot/chatwoot:v4.15.1
OLD_IMG_ID=sha256:67ebc751c1715657e99f386b0939c4e77aee0653da59f9d4445600d6ca2aa6cd
NEW_DIGEST=sha256:a0d571a3a2f78f4fa4b1d7c21a53309c0184068d6021b3664ab37788faef04c1
NEW_IMG="chatwoot/chatwoot:v4.19.1@${NEW_DIGEST}"
OLD_SCHEMA=20260611184600
NEW_SCHEMA=20261019143116

UP_HOME="$HOME/chatwoot-upgrade"
RUN_TS="${CW_TS:-$(date -u +%Y%m%dT%H%M%SZ)}"
RUN_DIR="$UP_HOME/runs/$RUN_TS"
mkdir -p "$RUN_DIR" && chmod 700 "$UP_HOME" "$UP_HOME/runs" "$RUN_DIR" 2>/dev/null

log()  { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*"; }
step() { printf '\n[%s] ==================== %s ====================\n' "$(date -u +%H:%M:%SZ)" "$*"; }
die()  { log "FATAL: $*"; exit 1; }

# Helper image already on the server (the live chatwoot redis image), used for root-level
# file copies/removals with --network none.
HELPER_IMG="$(docker inspect -f '{{.Config.Image}}' "$REDIS_CT" 2>/dev/null || echo redis:7-alpine)"

env_has() { grep -qE "^[[:space:]]*(export[[:space:]]+)?$1=" "$CW_ENV"; }

# psql against the LIVE crm-postgres as its container superuser over the local socket.
# Callers must only pass read-only SQL unless the phase is backup/cutover/rollback.
psql_live() { docker exec "$PG_CT" sh -c 'psql -X -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d "$1" -Atc "$2"' _ "$1" "$2"; }

live_api() { docker exec "$WEB_CT" ruby -rnet/http -e 'begin; print Net::HTTP.get(URI("http://localhost:3000/api")); rescue => e; print "ERR #{e.class}"; end' 2>/dev/null; }

live_snapshot() {
  for c in "$WEB_CT" "$WORKER_CT" "$REDIS_CT" "$PG_CT"; do
    docker inspect -f '{{.Name}} id={{.Id}} image={{.Config.Image}} imageid={{.Image}} status={{.State.Status}} started={{.State.StartedAt}} restarts={{.RestartCount}}' "$c" 2>&1
  done
}

live_counts() {
  psql_live "$CW_DB" "select 'conversations='||(select count(*) from conversations)||' messages='||(select count(*) from messages)||' contacts='||(select count(*) from contacts)||' contact_inboxes='||(select count(*) from contact_inboxes)||' attachments='||(select count(*) from attachments)||' schema='||(select max(version) from schema_migrations)"
}

# Backup directory: /opt/crm/backups if it exists and is writable, else $HOME/chatwoot-backups.
pick_backup_dir() {
  if [ -d /opt/crm/backups ] && [ -w /opt/crm/backups ]; then BK=/opt/crm/backups
  else BK="$HOME/chatwoot-backups"; mkdir -p "$BK"; fi
  chmod 700 "$BK" 2>/dev/null || true
  log "backup dir: $BK"
}

# Dump ONLY the chatwoot DB (owners kept, so a restore reproduces live ownership).
# Sets DUMP. Verifies size, full readability and records sha256 + counts.
backup_db() {
  local label="$1"
  umask 077
  DUMP="$BK/chatwoot_${label}_${RUN_TS}.dump"
  docker exec "$PG_CT" sh -c 'pg_dump -U "${POSTGRES_USER:-postgres}" -d "$1" -Fc -Z6' _ "$CW_DB" > "$DUMP" || die "pg_dump failed"
  local sz; sz=$(stat -c %s "$DUMP")
  log "dump $DUMP bytes=$sz"
  [ "$sz" -gt 500000 ] || die "dump too small ($sz bytes)"
  docker exec -i "$PG_CT" pg_restore -f /dev/null < "$DUMP" || die "dump is not fully readable"
  log "dump integrity: full read OK; TABLE DATA entries=$(docker exec -i "$PG_CT" pg_restore --list < "$DUMP" | grep -c 'TABLE DATA')"
  ( cd "$BK" && sha256sum "$(basename "$DUMP")" > "$(basename "$DUMP").sha256" )
  live_counts > "$BK/chatwoot_counts_${label}_${RUN_TS}.txt"
  log "counts at dump: $(cat "$BK/chatwoot_counts_${label}_${RUN_TS}.txt")"
}

redis_cli() {
  if env_has REDIS_PASSWORD; then
    local pw; pw=$(sed -nE 's/^[[:space:]]*(export[[:space:]]+)?REDIS_PASSWORD=//p' "$CW_ENV" | tail -n1 | sed -E "s/^['\"]//; s/['\"]\$//" | tr -d '\r')
    if [ -n "$pw" ]; then docker exec -e REDISCLI_AUTH="$pw" "$REDIS_CT" redis-cli "$@"; return; fi
  fi
  docker exec "$REDIS_CT" redis-cli "$@"
}

wait_api() { # container, expected version, timeout seconds
  local ct="$1" want="$2" t="$3" i=0 out=""
  while [ "$i" -lt "$t" ]; do
    out=$(docker exec "$ct" ruby -rnet/http -e 'begin; r=Net::HTTP.get_response(URI("http://localhost:3000/api")); print r.code, " ", r.body; rescue => e; print "ERR #{e.class}"; end' 2>/dev/null)
    case "$out" in "200 "*"\"version\":\"$want\""*) log "api ready: ${out#200 }"; return 0;; esac
    sleep 5; i=$((i+5))
  done
  log "api not ready after ${t}s: ${out:0:200}"
  return 1
}
