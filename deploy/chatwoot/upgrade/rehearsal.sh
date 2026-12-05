#!/usr/bin/env bash
# Rehearsal: a throwaway Chatwoot v4.19.1 clone on an internal-only Docker network with its
# own Postgres (same image as crm-postgres) and Redis, built from a read-only pg_dump of the
# live chatwoot DB and a copy of /opt/crm/chatwoot_data. Live containers, volumes, Redis and
# databases are never changed. Everything is removed at the end, also on failure.
set -uo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPTS" && . ./lib.sh

WORK="$UP_HOME/cwclone"
P=cwclone
T_START=$(date +%s)
RC=0

clone_resources() {
  docker ps -aq --filter "label=com.docker.compose.project=$P"
  docker ps -aq --filter "name=^${P}-"
  docker network ls -q --filter "label=com.docker.compose.project=$P"
  docker volume ls -q --filter "label=com.docker.compose.project=$P"
}

teardown() {
  local rc=$?
  [ "$RC" -ne 0 ] && rc=$RC
  set +e
  step "TEARDOWN (always runs)"
  docker ps -aq --filter "label=com.docker.compose.project=$P" | xargs -r docker rm -f >/dev/null
  docker ps -aq --filter "name=^${P}-" | xargs -r docker rm -f >/dev/null
  docker network ls -q --filter "label=com.docker.compose.project=$P" | xargs -r docker network rm >/dev/null
  docker volume ls -q --filter "label=com.docker.compose.project=$P" | xargs -r docker volume rm >/dev/null
  if [ -d "$WORK" ]; then
    # storage copy is root-owned (copied by a container), so remove it the same way
    docker run --rm --network none -v "$WORK":/w --entrypoint sh "$HELPER_IMG" -c 'rm -rf /w/* /w/.[!.]* 2>/dev/null; true'
    rm -rf "$WORK"
  fi
  left=$(clone_resources | sort -u | tr '\n' ' ')
  if [ -z "${left// /}" ] && [ ! -e "$WORK" ]; then log "TEARDOWN: complete (no cwclone containers, networks, volumes; work dir and dump copy removed)"
  else log "TEARDOWN: LEFTOVERS: ${left} workdir_exists=$([ -e "$WORK" ] && echo yes || echo no)"; rc=1; fi

  step "LIVE UNCHANGED CHECK"
  live_snapshot > "$RUN_DIR/live_after.txt"
  if diff -q "$RUN_DIR/live_before.txt" "$RUN_DIR/live_after.txt" >/dev/null 2>&1; then
    log "LIVE: unchanged (same container ids, images, start times, restart counts)"
  else
    log "LIVE: DIFFERENCE DETECTED"; diff "$RUN_DIR/live_before.txt" "$RUN_DIR/live_after.txt"; rc=1
  fi
  cat "$RUN_DIR/live_after.txt"
  log "live /api: $(live_api)"
  log "TIMING total_rehearsal=$(( $(date +%s) - T_START ))s"
  log "REHEARSAL RESULT: $([ "$rc" -eq 0 ] && echo PASS || echo FAIL) (exit $rc)"
  exit "$rc"
}

# ---- 0. preflight (read-only, strict) ----
bash "$SCRIPTS/preflight.sh" strict || { RC=1; log "preflight failed; nothing was created"; live_snapshot > "$RUN_DIR/live_after.txt"; exit 1; }
. "$RUN_DIR/preflight.env"
CW_ROLE=$(cat "$RUN_DIR/cw_role" 2>/dev/null)
STORAGE_MB=$((STORAGE_KB/1024))
[ "$STORAGE_MB" -le 10240 ] || die "storage is ${STORAGE_MB} MB (> 10 GB); not copying"

if [ -n "$(clone_resources | tr -d '[:space:]')" ] || [ -e "$WORK" ]; then
  log "leftover cwclone resources from an earlier run found; they will be removed first"
fi
trap teardown EXIT
trap 'RC=130; exit 130' INT TERM HUP
docker ps -aq --filter "label=com.docker.compose.project=$P" | xargs -r docker rm -f >/dev/null
docker network ls -q --filter "label=com.docker.compose.project=$P" | xargs -r docker network rm >/dev/null
docker volume ls -q --filter "label=com.docker.compose.project=$P" | xargs -r docker volume rm >/dev/null
[ -d "$WORK" ] && { docker run --rm --network none -v "$WORK":/w --entrypoint sh "$HELPER_IMG" -c 'rm -rf /w/* /w/.[!.]* 2>/dev/null; true'; rm -rf "$WORK"; }
umask 077
mkdir -p "$WORK/storage"

# ---- 1. pull the pinned image ----
step "1. PULL $NEW_IMG"
t=$(date +%s)
docker pull -q "$NEW_IMG" || { RC=1; die "pull failed"; }
digests=$(docker image inspect "$NEW_IMG" --format '{{json .RepoDigests}}')
log "repo digests: $digests"
case "$digests" in *"$NEW_DIGEST"*) : ;; *) RC=1; die "pulled image digest does not match the pin";; esac
log "TIMING pull=$(( $(date +%s) - t ))s"

# ---- 2. read-only dump of the live chatwoot DB ----
step "2. READ-ONLY pg_dump OF LIVE chatwoot DB"
t=$(date +%s)
DUMP="$WORK/chatwoot.dump"
docker exec "$PG_CT" sh -c 'pg_dump -U "${POSTGRES_USER:-postgres}" -d "$1" -Fc -Z6' _ "$CW_DB" > "$DUMP" || { RC=1; die "pg_dump failed"; }
sz=$(stat -c %s "$DUMP"); log "dump bytes=$sz"
[ "$sz" -gt 500000 ] || { RC=1; die "dump too small"; }
docker exec -i "$PG_CT" pg_restore -f /dev/null < "$DUMP" || { RC=1; die "dump not fully readable"; }
LIVE_COUNTS=$(live_counts); log "live counts at dump: $LIVE_COUNTS"
log "TIMING dump=$(( $(date +%s) - t ))s"

# ---- 3. clone project (internal network, no published ports) ----
step "3. CREATE CLONE PROJECT"
CLONE_PW=$(openssl rand -hex 24)
CLONE_USER=postgres
if [ "$CW_ROLE_SUPER" = f ] && [ -n "$CW_ROLE" ]; then CLONE_USER="$CW_ROLE"; log "live chatwoot role is NOT superuser: clone uses an equivalent non-superuser role"; fi
cat > "$WORK/.env" <<EOT
PG_IMAGE=$PG_IMAGE
NEW_IMG=$NEW_IMG
CLONE_PW=$CLONE_PW
CLONE_USER=$CLONE_USER
EOT
DBURL_LINE=""
[ "$HAS_DATABASE_URL" = 1 ] && DBURL_LINE="      DATABASE_URL: \"postgres://\${CLONE_USER}:\${CLONE_PW}@cwclone-pg:5432/$CW_DB\""
cp "$SCRIPTS/graphstub.rb" "$WORK/graphstub.rb"
cat > "$WORK/docker-compose.yml" <<EOT
name: $P
networks:
  cwnet:
    internal: true
volumes:
  pgdata: {}
services:
  pg:
    image: \${PG_IMAGE}
    container_name: cwclone-pg
    environment:
      POSTGRES_PASSWORD: "\${CLONE_PW}"
    volumes: [ "pgdata:/var/lib/postgresql/data" ]
    networks: [ cwnet ]
  redis:
    image: $HELPER_IMG
    container_name: cwclone-redis
    networks: [ cwnet ]
  graph:
    image: \${NEW_IMG}
    container_name: cwclone-graph
    entrypoint: [ "ruby", "/stub.rb" ]
    volumes: [ "$WORK/graphstub.rb:/stub.rb:ro" ]
    networks: [ cwnet ]
  web: &cw
    image: \${NEW_IMG}
    container_name: cwclone-web
    env_file: [ "$CW_ENV" ]
    environment: &cwenv
      POSTGRES_HOST: cwclone-pg
      POSTGRES_PORT: "5432"
      POSTGRES_DATABASE: $CW_DB
      POSTGRES_USERNAME: "\${CLONE_USER}"
      POSTGRES_PASSWORD: "\${CLONE_PW}"
$DBURL_LINE
      REDIS_URL: redis://cwclone-redis:6379
      REDIS_PASSWORD: ""
      REDIS_SENTINELS: ""
      FRONTEND_URL: http://cwclone-web:3000
      WHATSAPP_CLOUD_BASE_URL: http://cwclone-graph:8080
      RAILS_ENV: production
    entrypoint: docker/entrypoints/rails.sh
    command: [ "bundle", "exec", "rails", "s", "-p", "3000", "-b", "0.0.0.0" ]
    volumes:
      - "$WORK/storage:/app/storage"
      - "$CW_PATCH:/app/config/initializers/disable_24_hour_window.rb:ro"
    networks: [ cwnet ]
    depends_on: [ pg, redis ]
  worker:
    <<: *cw
    container_name: cwclone-worker
    command: [ "bundle", "exec", "sidekiq", "-C", "config/sidekiq.yml" ]
EOT
DC() { docker compose -p "$P" --project-directory "$WORK" -f "$WORK/docker-compose.yml" "$@"; }
# Safety: the generated project must have no published ports and an internal network.
cfg=$(DC config 2>/dev/null) || { RC=1; die "clone compose config invalid"; }
printf '%s\n' "$cfg" | grep -qE '^[[:space:]]+internal: true' || { RC=1; die "clone network is not internal"; }
printf '%s\n' "$cfg" | grep -qE '^[[:space:]]+(ports|published):' && { RC=1; die "clone compose publishes ports"; }
printf '%s\n' "$cfg" | grep -q 'crm_network' && { RC=1; die "clone compose references crm_network"; }
log "clone compose validated: internal network, no published ports, no crm_network"

t=$(date +%s)
DC up -d pg redis >/dev/null 2>&1 || { RC=1; die "clone pg/redis failed to start"; }
for i in $(seq 1 60); do docker exec cwclone-pg pg_isready -q -h 127.0.0.1 -U postgres && break; sleep 2; done
docker exec cwclone-pg pg_isready -q -h 127.0.0.1 -U postgres || { RC=1; die "clone pg not ready"; }
CPSQL() { docker exec -i cwclone-pg psql -X -q -v ON_ERROR_STOP=1 -U postgres "$@"; }
CPSQL -d postgres -c "create database $CW_DB" || { RC=1; die "create clone db failed"; }
if [ "$CLONE_USER" != postgres ]; then
  CPSQL -d postgres -c "create role \"$CLONE_USER\" login nosuperuser password '$CLONE_PW'" >/dev/null || { RC=1; die "create clone role failed"; }
fi
docker exec -i cwclone-pg pg_restore -U postgres -d "$CW_DB" --no-owner --no-privileges < "$DUMP" 2> "$WORK/restore.err"
rrc=$?
errs=$(grep -c 'ERROR' "$WORK/restore.err"); benign=$(grep -E 'ERROR' "$WORK/restore.err" | grep -cE 'COMMENT ON EXTENSION|must be owner of extension|schema "public" already exists')
log "pg_restore exit=$rrc errors=$errs benign=$benign"
[ "$errs" -eq "$benign" ] || { grep -E 'ERROR' "$WORK/restore.err" | head -20 | sed -E 's/[0-9]{5,}/<n>/g'; RC=1; die "pg_restore errors"; }
if [ "$CLONE_USER" != postgres ]; then
  CPSQL -d "$CW_DB" >/dev/null <<SQL || { RC=1; die "ownership transfer failed"; }
ALTER DATABASE $CW_DB OWNER TO "$CLONE_USER";
ALTER SCHEMA public OWNER TO "$CLONE_USER";
DO \$\$ DECLARE r record; BEGIN
  FOR r IN SELECT format('ALTER TABLE public.%I OWNER TO %I', c.relname, '$CLONE_USER') q
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f')
             AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid AND d.deptype='e') LOOP EXECUTE r.q; END LOOP;
  FOR r IN SELECT format('ALTER SEQUENCE public.%I OWNER TO %I', c.relname, '$CLONE_USER') q
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='public' AND c.relkind='S'
             AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=c.oid AND d.deptype IN ('e','a','i')) LOOP EXECUTE r.q; END LOOP;
  FOR r IN SELECT format('ALTER ROUTINE public.%I(%s) OWNER TO %I', p.proname, pg_get_function_identity_arguments(p.oid), '$CLONE_USER') q
           FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
           WHERE n.nspname='public' AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid=p.oid AND d.deptype='e') LOOP EXECUTE r.q; END LOOP;
END \$\$;
SQL
  log "clone objects re-owned by the non-superuser role (privilege fidelity with live)"
fi
CLONE_COUNTS=$(docker exec cwclone-pg psql -X -At -U postgres -d "$CW_DB" -c "select 'conversations='||(select count(*) from conversations)||' messages='||(select count(*) from messages)||' contacts='||(select count(*) from contacts)||' contact_inboxes='||(select count(*) from contact_inboxes)||' attachments='||(select count(*) from attachments)||' schema='||(select max(version) from schema_migrations)")
log "clone counts after restore: $CLONE_COUNTS"
case "$CLONE_COUNTS" in *"schema=$OLD_SCHEMA") : ;; *) RC=1; die "clone schema after restore is not $OLD_SCHEMA";; esac
log "TIMING clone_create_restore=$(( $(date +%s) - t ))s"

# ---- 4. storage copy (read-only mount of live storage) ----
step "4. COPY STORAGE (${STORAGE_MB} MB)"
t=$(date +%s)
docker run --rm --network none -v "$CW_DATA":/s:ro -v "$WORK/storage":/d --entrypoint sh "$HELPER_IMG" -c 'cp -a /s/. /d/' || { RC=1; die "storage copy failed"; }
log "TIMING storage_copy=$(( $(date +%s) - t ))s"

# ---- 5. migrations on the clone ----
step "5. MIGRATE CLONE (rails db:chatwoot_prepare)"
t=$(date +%s)
DC run --rm --no-deps -T web bundle exec rails db:chatwoot_prepare > "$WORK/migrate.log" 2>&1
mrc=$?
MIG_S=$(( $(date +%s) - t ))
grep -vE '^\+ |bundle|Bundle|gems|Using ' "$WORK/migrate.log" | sed -E 's/[0-9]{8,}/<n>/g' | tail -n 60
nmig=$(grep -c '== [0-9]*.*migrated' "$WORK/migrate.log")
log "TIMING migrate=${MIG_S}s exit=$mrc migrations_applied=$nmig"
[ "$mrc" -eq 0 ] || { RC=1; die "migration failed on the clone"; }
cschema=$(docker exec cwclone-pg psql -X -At -U postgres -d "$CW_DB" -c "select max(version) from schema_migrations")
log "clone schema after migrate: $cschema (expected $NEW_SCHEMA)"
[ "$cschema" = "$NEW_SCHEMA" ] || { RC=1; die "unexpected schema after migrate"; }

# ---- 6. boot web + stub, sanitise, then boot worker ----
step "6. BOOT WEB, SANITISE, BOOT WORKER"
t=$(date +%s)
DC up -d --no-deps graph web >/dev/null 2>&1 || { RC=1; die "clone web failed to start"; }
wait_api cwclone-web 4.19.1 300 || { docker logs --tail 60 cwclone-web 2>&1 | sed -E 's/[0-9]{8,}/<n>/g'; RC=1; die "clone web did not become healthy"; }
log "TIMING web_boot=$(( $(date +%s) - t ))s"
docker exec -i cwclone-web bundle exec rails runner 'eval(STDIN.read)' < "$SCRIPTS/clone_sanitize.rb" 2>&1 | grep -E '^sanitize|NOT THE CLONE|Error' || { RC=1; die "sanitise failed"; }
docker exec -i cwclone-web bundle exec rails runner 'abort "webhooks remain" unless Webhook.count.zero? && AgentBotInbox.count.zero?' >/dev/null 2>&1 || { RC=1; die "sanitise did not take effect"; }
DC up -d --no-deps worker >/dev/null 2>&1 || { RC=1; die "clone worker failed to start"; }
for i in $(seq 1 40); do docker logs cwclone-worker 2>&1 | grep -qiE 'Starting processing|Booted Rails' && break; sleep 3; done
docker logs cwclone-worker 2>&1 | grep -iE 'Starting processing|Booted Rails|concurrency' | head -3 | sed -E 's/pid=?[0-9]+/pid/'

# ---- 7. checks ----
step "7. CHECKS"
docker exec -i cwclone-web bundle exec rails runner 'eval(STDIN.read)' < "$SCRIPTS/clone_checks.rb" > "$WORK/checks.out" 2>&1
crc=$?
grep -E '^(CHECK|info|CHECKS_FAILED)' "$WORK/checks.out"
[ "$crc" -eq 0 ] || { grep -vE '^(CHECK|info|CHECKS_FAILED)' "$WORK/checks.out" | grep -iE 'error|exception' | head -10 | sed -E 's/[0-9]{8,}/<n>/g'; }
boot_err=0
for c in cwclone-web cwclone-worker; do
  n=$(docker logs "$c" 2>&1 | grep -cE 'NameError|NoMethodError|LoadError|uninitialized constant|disable_24_hour_window.*(rror|xception)')
  r=$(docker inspect -f '{{.RestartCount}} {{.State.Status}}' "$c")
  log "$c boot-error-lines=$n restarts/status=$r"
  [ "$n" -eq 0 ] || boot_err=1
done
[ "$boot_err" -eq 0 ] && log "CHECK PASS no_boot_errors" || log "CHECK FAIL no_boot_errors"
log "stub saw: $(docker logs cwclone-graph 2>&1 | grep -c 'stub got') requests"
docker logs cwclone-graph 2>&1 | grep 'stub got' | head -10
log "TIMING migrate=${MIG_S}s (cutover estimate: stop+final dump ~2 min + migrate + boot ~2 min + smoke)"
if [ "$crc" -ne 0 ] || [ "$boot_err" -ne 0 ]; then RC=1; fi
exit "$RC"
