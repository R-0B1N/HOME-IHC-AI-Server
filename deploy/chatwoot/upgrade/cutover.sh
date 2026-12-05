#!/usr/bin/env bash
# Cutover to v4.19.1: preflight, hot backup, Sidekiq drain check, stop worker+web, final
# consistent backup, pin the digest in the LIVE compose (2 lines only), migrate, recreate only
# web+worker (24h patch stays mounted, no active_storage_proxy.rb), smoke checks.
# Any failure after the stop triggers rollback.sh automatically.
# Gated by its own confirm phrase. NOT run by the rehearsal.
set -uo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPTS" && . ./lib.sh
STOPPED=0; MIGRATING=0; DONE=0
on_exit() {
  local rc=$?
  [ "$DONE" = 1 ] && exit 0
  set +e
  if [ "$MIGRATING" = 1 ]; then
    log "CUTOVER FAILED after the migration started: running automatic rollback"
    bash "$SCRIPTS/rollback.sh"; log "automatic rollback exit=$?"
  elif [ "$STOPPED" = 1 ]; then
    log "CUTOVER FAILED before the migration: restoring the v4.15.1 compose and starting the old containers"
    c=$(ls -1t "$BK"/docker-compose.v4.15.1.*.yml 2>/dev/null | head -1); [ -n "$c" ] && cat "$c" > "$CW_COMPOSE"
    docker start "$WEB_CT" "$WORKER_CT"; wait_api "$WEB_CT" 4.15.1 240
  fi
  log "CUTOVER RESULT: FAIL"
  exit "${rc:-1}"
}
trap on_exit EXIT
trap 'exit 130' INT TERM HUP

bash "$SCRIPTS/preflight.sh" strict || die "preflight failed"
docker image inspect "$NEW_IMG" >/dev/null 2>&1 || docker pull -q "$NEW_IMG" || die "pull failed"
case "$(docker image inspect "$NEW_IMG" --format '{{json .RepoDigests}}')" in *"$NEW_DIGEST"*) : ;; *) die "digest mismatch";; esac
bash "$SCRIPTS/backup.sh" || die "hot backup failed"
pick_backup_dir

step "BASELINES"
for c in whatsapp_ai_worker_production whatsapp_ai_api_production; do
  log "$c chatwoot_errors_30m=$(docker logs --since 30m "$c" 2>&1 | grep -Ec 'Chatwoot.*(401|404|5[0-9][0-9])|ConnectionError')"
done
for i in $(seq 1 24); do
  busy=0; for k in $(redis_cli --scan --pattern 'queue:*' 2>/dev/null); do busy=$((busy + $(redis_cli llen "$k"))); done
  [ "$busy" -eq 0 ] && break; log "sidekiq queued jobs=$busy, waiting"; sleep 5
done
log "sidekiq queued=$busy retry=$(redis_cli zcard retry) schedule=$(redis_cli zcard schedule)"

step "STOP (downtime starts)"
T_DOWN=$(date +%s); STOPPED=1
docker stop -t 60 "$WORKER_CT" >/dev/null; docker stop -t 30 "$WEB_CT" >/dev/null
log "worker and web stopped"

step "FINAL BACKUP"
backup_db "v4.15.1_final"
redis_cli save >/dev/null && docker cp "$REDIS_CT":/data/dump.rdb "$BK/chatwoot_redis_${RUN_TS}.rdb" && log "redis rdb saved"
cp -p "$CW_COMPOSE" "$BK/docker-compose.v4.15.1.${RUN_TS}.final.yml"

step "PIN IMAGE IN LIVE COMPOSE"
[ -w "$CW_COMPOSE" ] || die "live compose file not writable by deploy user"
sed -E "s#^([[:space:]]*image:[[:space:]]*)${OLD_IMG}[[:space:]]*\$#\1${NEW_IMG}#" "$CW_COMPOSE" > "$BK/compose.pinned.${RUN_TS}.yml"
# write in place (cat >) so no temp file is needed in the root-owned /opt/crm/chatwoot dir
cat "$BK/compose.pinned.${RUN_TS}.yml" > "$CW_COMPOSE"
diff "$BK/docker-compose.v4.15.1.${RUN_TS}.final.yml" "$CW_COMPOSE"
[ "$(grep -cF "$NEW_IMG" "$CW_COMPOSE")" = 2 ] || die "expected 2 pinned image lines"
cfg=$(docker compose -f "$CW_COMPOSE" config 2>/dev/null) || die "compose config invalid"
[ "$(printf '%s\n' "$cfg" | grep -c active_storage_proxy)" = 0 ] || die "active_storage_proxy.rb would be mounted"
[ "$(printf '%s\n' "$cfg" | grep -c 'disable_24_hour_window.rb')" -ge 2 ] || die "24h patch mount missing"

step "MIGRATE"
MIGRATING=1; t=$(date +%s)
docker compose -f "$CW_COMPOSE" run --rm --no-deps -T "$WEB_SVC" bundle exec rails db:chatwoot_prepare > "$BK/migrate_${RUN_TS}.log" 2>&1 || die "migration failed"
log "TIMING migrate=$(( $(date +%s) - t ))s"
[ "$(psql_live "$CW_DB" "select max(version) from schema_migrations")" = "$NEW_SCHEMA" ] || die "schema not $NEW_SCHEMA"

step "START v4.19.1"
docker compose -f "$CW_COMPOSE" up -d --no-deps "$WEB_SVC" "$WORKER_SVC" || die "start failed"
wait_api "$WEB_CT" 4.19.1 240 || die "v4.19.1 not healthy"
log "TIMING downtime=$(( $(date +%s) - T_DOWN ))s"

step "SMOKE"
sleep 45
loc=$(docker exec "$WEB_CT" bundle exec rails runner 'print Conversations::MessageWindowService.instance_method(:can_reply?).source_location.first' 2>/dev/null)
log "24h patch source: $loc"; case "$loc" in */disable_24_hour_window.rb) : ;; *) die "24h patch not loaded";; esac
for c in "$WEB_CT" "$WORKER_CT"; do
  r=$(docker inspect -f '{{.RestartCount}} {{.State.Status}} {{.Config.Image}}' "$c"); log "$c $r"
  case "$r" in "0 running $NEW_IMG") : ;; *) die "$c not healthy on the new image";; esac
  n=$(docker logs --since 10m "$c" 2>&1 | grep -cE 'NameError|NoMethodError|LoadError|uninitialized constant|FATAL')
  [ "$n" -eq 0 ] || die "$c has boot errors"
done
log "counts now: $(live_counts)"
for c in whatsapp_ai_worker_production whatsapp_ai_api_production; do
  log "$c chatwoot_errors_5m=$(docker logs --since 5m "$c" 2>&1 | grep -Ec 'Chatwoot.*(401|404|5[0-9][0-9])|ConnectionError')"
done
live_snapshot
DONE=1
log "CUTOVER RESULT: OK (human checks on Inbox 4 next)"
