#!/usr/bin/env bash
# Hot backup (zero downtime): chatwoot DB dump with size/integrity check, row counts,
# live compose + .env + 24h patch copies (mode 600, never printed), image record and a
# protective tag on the v4.15.1 image, storage tarball. Gated by its own confirm phrase.
set -uo pipefail
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPTS" && . ./lib.sh
bash "$SCRIPTS/preflight.sh" strict || die "preflight failed"
pick_backup_dir
step "BACKUP (hot)"
backup_db "v4.15.1_hot"
umask 077
cp -p "$CW_COMPOSE" "$BK/docker-compose.v4.15.1.${RUN_TS}.yml"
cp -p "$CW_ENV" "$BK/chatwoot.env.${RUN_TS}"; chmod 600 "$BK/chatwoot.env.${RUN_TS}"
cp -p "$CW_PATCH" "$BK/disable_24_hour_window.${RUN_TS}.rb"
docker image inspect "$OLD_IMG" --format 'id={{.Id}} digests={{json .RepoDigests}}' | tee "$BK/image_record_${RUN_TS}.txt"
docker inspect -f '{{.Name}} {{.Config.Image}} {{.Image}} {{.State.StartedAt}}' "$WEB_CT" "$WORKER_CT" | tee -a "$BK/image_record_${RUN_TS}.txt"
docker tag "$OLD_IMG" "chatwoot/chatwoot:rollback-4.15.1" && log "tagged chatwoot/chatwoot:rollback-4.15.1 (protects the image from prune)"
t=$(date +%s)
docker run --rm --network none -v /opt/crm:/src:ro -v "$BK":/bk --entrypoint sh "$HELPER_IMG" \
  -c "umask 077 && tar czf /bk/chatwoot_storage_${RUN_TS}.tgz -C /src chatwoot_data && tar tzf /bk/chatwoot_storage_${RUN_TS}.tgz >/dev/null" \
  || die "storage tarball failed"
log "storage tarball OK ($(( $(date +%s) - t ))s)"
ls -l "$BK" | tail -n 12
log "BACKUP RESULT: OK"
