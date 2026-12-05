#!/usr/bin/env bash
# Read-only checks. Mode "strict" (default) requires the live stack to be exactly the
# expected v4.15.1 setup; mode "info" only reports. Writes non-secret facts to $RUN_DIR/preflight.env.
set -uo pipefail
cd "$(dirname "$0")" && . ./lib.sh
MODE="${1:-strict}"
FAIL=0
bad() { log "PREFLIGHT FAIL: $*"; FAIL=1; }

step "PREFLIGHT ($MODE)"
log "arch=$(uname -m) docker=$(docker version --format '{{.Server.Version}}' 2>&1) compose=$(docker compose version --short 2>&1)"

live_snapshot | tee "$RUN_DIR/live_before.txt"
for c in "$WEB_CT" "$WORKER_CT"; do
  info=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.project.working_dir"}} {{.Config.Image}} {{.Image}} {{.State.Status}}' "$c" 2>&1)
  log "$c: $info"
  set -- $info
  [ "${1:-}" = chatwoot ] || bad "$c compose project is '${1:-}'"
  [ "${3:-}" = "$CW_DIR" ] || bad "$c working dir is '${3:-}'"
  [ "${6:-}" = running ] || bad "$c is not running"
  if [ "$MODE" = strict ]; then
    [ "${4:-}" = "$OLD_IMG" ] || bad "$c image is '${4:-}', expected $OLD_IMG"
    [ "${5:-}" = "$OLD_IMG_ID" ] || bad "$c image id differs from the recorded v4.15.1 id"
  fi
done
[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$WEB_CT")" = "$WEB_SVC" ] || bad "web service name is not $WEB_SVC"
[ "$(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}}' "$WORKER_CT")" = "$WORKER_SVC" ] || bad "worker service name is not $WORKER_SVC"

[ -r "$CW_COMPOSE" ] || bad "cannot read $CW_COMPOSE"
[ -r "$CW_ENV" ] || bad "cannot read $CW_ENV (key names are needed; values are never printed)"
if [ -r "$CW_COMPOSE" ]; then
  n_old=$(grep -cE "^[[:space:]]*image:[[:space:]]*${OLD_IMG}[[:space:]]*$" "$CW_COMPOSE")
  n_new=$(grep -cF "$NEW_IMG" "$CW_COMPOSE")
  log "live compose: image lines v4.15.1=$n_old pinned-v4.19.1=$n_new active_storage_proxy refs=$(grep -c active_storage_proxy "$CW_COMPOSE") 24h-patch refs=$(grep -c disable_24_hour_window "$CW_COMPOSE")"
  log "live compose writable: file=$([ -w "$CW_COMPOSE" ] && echo yes || echo NO) dir=$([ -w "$(dirname "$CW_COMPOSE")" ] && echo yes || echo no) owner=$(stat -c %U:%G "$CW_COMPOSE") mode=$(stat -c %a "$CW_COMPOSE")"
  [ "$MODE" != strict ] || [ "$n_old" = 2 ] || bad "expected exactly 2 'image: $OLD_IMG' lines in the live compose"
  log "compose services: $(docker compose -f "$CW_COMPOSE" config --services 2>/dev/null | tr '\n' ' ')"
fi
sha=$(sha256sum "$CW_PATCH" 2>/dev/null | cut -d' ' -f1)
log "24h patch sha256=${sha:-missing}"
[ "$sha" = "$CW_PATCH_SHA" ] || bad "24h patch hash differs or file missing"
mounts=$(docker inspect -f '{{range .Mounts}}{{.Source}} -> {{.Destination}};{{end}}' "$WEB_CT")
log "web mounts: $mounts"
case "$mounts" in *active_storage_proxy*) bad "active_storage_proxy.rb is mounted live (unexpected)";; esac
case "$mounts" in *disable_24_hour_window.rb*) : ;; *) bad "24h patch is not mounted live";; esac

if [ -r "$CW_ENV" ]; then
  keys=""
  for k in POSTGRES_HOST POSTGRES_PORT POSTGRES_DATABASE POSTGRES_USERNAME POSTGRES_PASSWORD DATABASE_URL REDIS_URL REDIS_PASSWORD REDIS_SENTINELS FRONTEND_URL SECRET_KEY_BASE ACTIVE_STORAGE_SERVICE WHATSAPP_CLOUD_BASE_URL; do
    if env_has "$k"; then keys="$keys $k(present)"; else keys="$keys $k(absent)"; fi
  done
  log ".env key names:$keys"
fi

PG_IMAGE=$(docker inspect -f '{{.Config.Image}}' "$PG_CT")
log "crm-postgres image=$PG_IMAGE"
case "$PG_IMAGE" in pgvector/pgvector:pg16*) : ;; *) bad "crm-postgres image is not pgvector/pgvector:pg16";; esac
schema=$(psql_live "$CW_DB" "select max(version) from schema_migrations" 2>&1)
log "live chatwoot schema=$schema"
[ "$MODE" != strict ] || [ "$schema" = "$OLD_SCHEMA" ] || bad "live schema is not $OLD_SCHEMA"
log "live counts: $(live_counts 2>&1)"
log "live chatwoot extensions: $(psql_live "$CW_DB" "select string_agg(extname||' '||extversion, ', ' order by extname) from pg_extension" 2>&1)"
# The role Chatwoot actually connects with (name not printed), and whether it is a superuser.
CW_ROLE=$(psql_live postgres "select usename from pg_stat_activity where datname='$CW_DB' and backend_type='client backend' and usename is not null group by usename order by count(*) desc limit 1" 2>/dev/null)
CW_ROLE_SUPER=$( [ -n "$CW_ROLE" ] && psql_live postgres "select rolsuper from pg_roles where rolname='${CW_ROLE//\'/}'" 2>/dev/null )
DB_OWNER_IS_ROLE=$( [ -n "$CW_ROLE" ] && psql_live postgres "select (pg_get_userbyid(datdba)='${CW_ROLE//\'/}') from pg_database where datname='$CW_DB'" 2>/dev/null )
log "chatwoot role found=$([ -n "$CW_ROLE" ] && echo yes || echo no) superuser=${CW_ROLE_SUPER:-unknown} owns_db=${DB_OWNER_IS_ROLE:-unknown}"
log "database sizes: $(psql_live postgres "select string_agg(datname||'='||pg_size_pretty(pg_database_size(datname)), ', ') from pg_database where not datistemplate" 2>&1)"

df -h / "$HOME" "$(docker info --format '{{.DockerRootDir}}' 2>/dev/null)" 2>/dev/null | sed 's/^/  /'
free_kb=$(df -Pk "$HOME" | awk 'NR==2{print $4}')
[ "${free_kb:-0}" -gt 20000000 ] || bad "less than 20 GB free under $HOME"
STORAGE_KB=$(docker run --rm --network none -v "$CW_DATA":/s:ro --entrypoint du "$HELPER_IMG" -sk /s 2>/dev/null | awk '{print $1}')
log "chatwoot storage size: $((${STORAGE_KB:-0}/1024)) MB (helper image $HELPER_IMG)"
[ -n "$STORAGE_KB" ] || bad "could not measure $CW_DATA"
if [ -d /opt/crm/backups ] && [ -w /opt/crm/backups ]; then log "/opt/crm/backups: exists, writable"; else log "/opt/crm/backups: missing or not writable (backup phase would use \$HOME/chatwoot-backups)"; fi
log "chatwoot redis ping: $(redis_cli ping 2>&1 | head -1)"
q=""; for k in $(redis_cli --scan --pattern 'queue:*' 2>/dev/null); do q="$q $k=$(redis_cli llen "$k" 2>/dev/null)"; done
log "sidekiq queues:${q:- none} retry=$(redis_cli zcard retry 2>/dev/null) schedule=$(redis_cli zcard schedule 2>/dev/null) dead=$(redis_cli zcard dead 2>/dev/null)"
log "live /api: $(live_api)"

cat > "$RUN_DIR/preflight.env" <<EOT
PG_IMAGE='$PG_IMAGE'
CW_ROLE_SUPER='${CW_ROLE_SUPER:-unknown}'
STORAGE_KB='${STORAGE_KB:-0}'
HAS_DATABASE_URL='$(env_has DATABASE_URL && echo 1 || echo 0)'
EOT
# Role name kept in a separate 600 file (not printed).
umask 077; printf '%s' "$CW_ROLE" > "$RUN_DIR/cw_role"

if [ "$FAIL" = 0 ]; then log "PREFLIGHT RESULT: OK"; exit 0; else log "PREFLIGHT RESULT: FAIL"; exit 1; fi
