#!/usr/bin/env bash
# Rollback: restore ONLY the chatwoot DB from the newest final (or given) dump, repin the live
# compose to the saved v4.15.1 copy, flush chatwoot Redis, start web + worker on v4.15.1.
# Gated by its own confirm phrase (or called by cutover.sh on failure).
set -uo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPTS" && . ./lib.sh
pick_backup_dir
step "ROLLBACK"
FINAL="${ROLLBACK_DUMP:-$(ls -1t "$BK"/chatwoot_v4.15.1_final_*.dump 2>/dev/null | head -1)}"
[ -n "$FINAL" ] && [ -f "$FINAL" ] || die "no final v4.15.1 dump found in $BK"
( cd "$(dirname "$FINAL")" && sha256sum -c "$(basename "$FINAL").sha256" ) || die "dump checksum mismatch"
COMPOSE_BAK="${ROLLBACK_COMPOSE:-$(ls -1t "$BK"/docker-compose.v4.15.1.*.yml 2>/dev/null | head -1)}"
[ -n "$COMPOSE_BAK" ] && [ -f "$COMPOSE_BAK" ] || die "no saved v4.15.1 compose file in $BK"
grep -qE "^[[:space:]]*image:[[:space:]]*${OLD_IMG}[[:space:]]*$" "$COMPOSE_BAK" || die "saved compose is not v4.15.1"
log "using dump $(basename "$FINAL") and compose $(basename "$COMPOSE_BAK")"
OWNER=$(psql_live postgres "select pg_get_userbyid(datdba) from pg_database where datname='$CW_DB'")
docker stop -t 60 "$WORKER_CT" >/dev/null 2>&1; docker stop -t 30 "$WEB_CT" >/dev/null 2>&1
log "web and worker stopped"
if [ "${SKIP_PRE_ROLLBACK_DUMP:-0}" != 1 ]; then
  docker exec "$PG_CT" sh -c 'pg_dump -U "${POSTGRES_USER:-postgres}" -d "$1" -Fc -Z6' _ "$CW_DB" > "$BK/chatwoot_pre_rollback_${RUN_TS}.dump" \
    && log "kept post-upgrade copy chatwoot_pre_rollback_${RUN_TS}.dump" || log "WARN: pre-rollback dump failed (continuing)"
fi
psql_live postgres "select count(pg_terminate_backend(pid)) from pg_stat_activity where datname='$CW_DB' and pid <> pg_backend_pid()" >/dev/null
docker exec "$PG_CT" sh -c 'dropdb -U "${POSTGRES_USER:-postgres}" --if-exists "$1" && createdb -U "${POSTGRES_USER:-postgres}" -O "$2" "$1"' _ "$CW_DB" "${OWNER:-postgres}" || die "drop/create chatwoot DB failed"
docker exec -i "$PG_CT" sh -c 'pg_restore -U "${POSTGRES_USER:-postgres}" -d "$1" --exit-on-error' _ "$CW_DB" < "$FINAL" || die "pg_restore failed: chatwoot DB needs manual attention"
schema=$(psql_live "$CW_DB" "select max(version) from schema_migrations")
log "restored schema=$schema counts: $(live_counts)"
log "counts in backup: $(cat "$(ls -1t "$BK"/chatwoot_counts_v4.15.1_final_*.txt 2>/dev/null | head -1)" 2>/dev/null)"
[ "$schema" = "$OLD_SCHEMA" ] || die "restored schema is not $OLD_SCHEMA"
cat "$COMPOSE_BAK" > "$CW_COMPOSE"
log "compose images now: $(docker compose -f "$CW_COMPOSE" config --images 2>/dev/null | sort -u | tr '\n' ' ')"
redis_cli flushdb >/dev/null && log "crm-chatwoot-redis flushed"
docker compose -f "$CW_COMPOSE" up -d --no-deps "$WEB_SVC" "$WORKER_SVC" || die "start failed"
wait_api "$WEB_CT" 4.15.1 240 || die "v4.15.1 did not become healthy"
live_snapshot
log "ROLLBACK RESULT: OK"
