#!/usr/bin/env bash
# Rebuild and replace the single-node Baler container (baler-live) from the checked-out tree.
#
#   deploy/single/deploy.sh <40-hex-sha> [version]      DRY_RUN=1 prints every docker command instead
#
# Steps: build the image -> snapshot /data (sqlite backup + graph/, newest 10 kept) -> replace the container
# -> wait for /health -> smoke check. Any failure after the old container was removed restores the previous
# image and the snapshot, restarts, and exits non-zero. Re-running the same sha is a no-op while that commit
# is already live and healthy (FORCE=1 redeploys anyway). Meant to run as root via the sudo wrapper in
# INSTALL.md; also fine by hand as any user who can run docker.
set -Eeuo pipefail

# ---- settings (override from the environment) ------------------------------------------------------------
NAME=${NAME:-baler-live}                                   # container name
IMAGE_REPO=${IMAGE_REPO:-baler-single}
DATA_DIR=${DATA_DIR:-/mnt/data/single-node/live/data}      # mounted at /data
BACKUP_DIR=${BACKUP_DIR:-/mnt/data/single-node/live/backups}
SECCOMP_DIR=${SECCOMP_DIR:-/mnt/data/single-node/live/seccomp}  # per-commit copies; the container never depends on the checkout
MARKER=${MARKER:-/var/lib/baler/deployed-commit}           # read by verify; written only after a good smoke check
BIND=${BIND:-127.0.0.1}
PORT=${PORT:-8080}
MEMORY=${MEMORY:-2g}
TRUSTED_PROXIES=${TRUSTED_PROXIES:-172.17.0.1}             # Caddy's address as the container sees it
CODE_CONFINEMENT=${CODE_CONFINEMENT:-refuse}
KEEP=${KEEP:-10}
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-120}
DOCKERFILE=${DOCKERFILE:-docker/single.Dockerfile}         # relative to the repo root
ROOT=${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
DRY_RUN=${DRY_RUN:-0}
FORCE=${FORCE:-0}

SHA=${1:?usage: deploy.sh <40-hex-sha> [version]}
[[ $SHA =~ ^[0-9a-f]{40}$ ]] || { echo "deploy: '$SHA' is not a full commit sha" >&2; exit 2; }
SHORT=${SHA:0:12}
VERSION=${2:-${BALER_VERSION:-dev-${SHORT}}}
NEW_IMAGE=$IMAGE_REPO:$SHORT
BASE=http://127.0.0.1:$PORT

log() { printf 'deploy: %s\n' "$*"; }
# run: a command that changes something. DRY_RUN prints it instead.
run() { if [ "$DRY_RUN" = 1 ]; then printf '+'; printf ' %q' "$@"; printf '\n'; else "$@"; fi; }
# q: read-only query, always executed.
q() { "$@" 2>/dev/null || true; }

# ---- preconditions ---------------------------------------------------------------------------------------
if [ -e "$ROOT/.git" ]; then
  HEAD=$(git -c safe.directory="$ROOT" -C "$ROOT" rev-parse HEAD)
  [ "$HEAD" = "$SHA" ] || { echo "deploy: checkout is at $HEAD, not $SHA; refusing" >&2; exit 2; }
elif [ "$DRY_RUN" != 1 ]; then
  echo "deploy: $ROOT is not a git checkout" >&2; exit 2
fi
if [ "$DRY_RUN" != 1 ]; then
  [ -f "$ROOT/$DOCKERFILE" ] || { echo "deploy: $ROOT/$DOCKERFILE missing" >&2; exit 2; }
  [ -f "$ROOT/docker/seccomp/baler.json" ] || { echo "deploy: docker/seccomp/baler.json missing (code confinement needs it)" >&2; exit 2; }
  mkdir -p "$BACKUP_DIR" "$SECCOMP_DIR" "$(dirname "$MARKER")"
  exec 9>"$BACKUP_DIR/.deploy.lock"
  flock -n 9 || { echo "deploy: another deploy holds the lock" >&2; exit 3; }
fi

# ---- what is live now ------------------------------------------------------------------------------------
PREV_RUNNING=$(q docker inspect -f '{{.State.Running}}' "$NAME")
PREV_IMAGE=$(q docker inspect -f '{{.Image}}' "$NAME")
PREV_COMMIT=$(q docker inspect -f '{{index .Config.Labels "baler.commit"}}' "$NAME")

health_ok() { curl -fsS --max-time 5 "$BASE/health" 2>/dev/null | python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("ok") else 1)' 2>/dev/null; }

if [ "$FORCE" != 1 ] && [ "$DRY_RUN" != 1 ] && [ "$PREV_COMMIT" = "$SHA" ] && [ "$PREV_RUNNING" = true ] && health_ok; then
  log "$SHA is already live and healthy; nothing to do (FORCE=1 to redeploy)"
  exit 0
fi

# ---- helpers ---------------------------------------------------------------------------------------------
start_container() {  # <image> <seccomp-file> <commit>
  run docker run -d --init --name "$NAME" --restart unless-stopped --memory "$MEMORY" --memory-swap "$MEMORY" \
    --ulimit nofile=65536:524288 --security-opt "seccomp=$2" \
    -p "$BIND:$PORT:8080" -e BALER_DEMO_LIVE=1 -e BALER_MQTT_PORT=0 -e "BALER_CODE_CONFINEMENT=$CODE_CONFINEMENT" \
    -e "BALER_TRUSTED_PROXIES=$TRUSTED_PROXIES" -v "$DATA_DIR:/data" --label "baler.commit=$3" "$1"
}

wait_healthy() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (wait up to ${HEALTH_TIMEOUT}s for $BASE/health)"; return 0; }
  local i
  for ((i = 0; i < HEALTH_TIMEOUT; i++)); do
    [ "$(q docker inspect -f '{{.State.Running}}' "$NAME")" = true ] || return 1
    health_ok && return 0
    sleep 1
  done
  return 1
}

# Pages that must answer without signing in. Prints one line each; fails if any is wrong.
smoke() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (smoke: $BASE/health, /auth/setup, /ui/, /docs/api)"; return 0; }
  local bad=0 code p
  health_ok || { log "smoke: /health not ok"; bad=1; }
  for p in /auth/setup /ui/ /docs/api; do
    code=$(curl -sL -o /dev/null -w '%{http_code}' --max-time 10 "$BASE$p" || true)
    log "smoke: GET $p -> $code"
    [ "$code" = 200 ] || bad=1
  done
  return $bad
}

snapshot() {  # <dest>
  local d=$1
  run mkdir -p "$d"
  if [ "$PREV_RUNNING" = true ]; then
    # consistent sqlite backup made inside the running container, then copied out
    run docker exec "$NAME" python -c "import sqlite3; s=sqlite3.connect('file:/data/baler.db?mode=ro', uri=True); d=sqlite3.connect('/tmp/snap.db'); s.backup(d); d.close(); s.close()"
    run docker cp -q "$NAME:/tmp/snap.db" "$d/baler.db"
    run docker exec "$NAME" rm -f /tmp/snap.db
  elif [ -f "$DATA_DIR/baler.db" ] || [ "$DRY_RUN" = 1 ]; then
    run python3 -c "import sqlite3,sys; s=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" "$DATA_DIR/baler.db" "$d/baler.db"
  fi
  if [ -d "$DATA_DIR/graph" ] || [ "$DRY_RUN" = 1 ]; then run cp -a "$DATA_DIR/graph" "$d/graph"; fi
  run chmod -R go-rwx "$d"
  log "snapshot in $d"
}

prune_backups() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (keep the newest $KEEP dirs in $BACKUP_DIR, delete the rest)"; return 0; }
  local old
  mapfile -t old < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' | sort -r | tail -n +"$((KEEP + 1))")
  [ "${#old[@]}" -gt 0 ] && rm -rf -- "${old[@]}"
  return 0
}

restore_data() {  # <snapshot dir>
  local d=$1
  [ -d "$d" ] || [ "$DRY_RUN" = 1 ] || return 0
  if [ -f "$d/baler.db" ] || [ "$DRY_RUN" = 1 ]; then
    run rm -f "$DATA_DIR/baler.db" "$DATA_DIR/baler.db-wal" "$DATA_DIR/baler.db-shm"
    run cp -a "$d/baler.db" "$DATA_DIR/baler.db"
  fi
  if [ -d "$d/graph" ] || [ "$DRY_RUN" = 1 ]; then
    run rm -rf "$DATA_DIR/graph"
    run cp -a "$d/graph" "$DATA_DIR/graph"
  fi
}

REPLACED=0
SNAP=""
rollback() {
  local rc=$?
  trap - ERR
  log "FAILED (exit $rc); rolling back"
  run docker logs --tail 40 "$NAME" || true
  run docker rm -f "$NAME" || true
  if [ -n "$PREV_IMAGE" ] && [ "$REPLACED" = 1 ]; then
    restore_data "$SNAP"
    local sec="$SECCOMP_DIR/baler-$PREV_COMMIT.json"
    [ -f "$sec" ] || sec="$SECCOMP_DIR/baler-$SHA.json"   # previous copy missing (hand-started): use this commit's profile
    start_container "$PREV_IMAGE" "$sec" "${PREV_COMMIT:-unknown}" || true
    if wait_healthy; then log "previous version ($PREV_COMMIT) restored"; else log "ROLLBACK ALSO FAILED: $NAME is down; snapshot is $SNAP"; fi
  else
    log "no previous container to restore; $NAME is left removed"
  fi
  exit "${rc/#0/1}"
}

# ---- deploy ----------------------------------------------------------------------------------------------
log "deploying $SHA as version $VERSION (previous: ${PREV_COMMIT:-none})"
run docker build -f "$ROOT/$DOCKERFILE" --build-arg "BALER_VERSION=$VERSION" --label "baler.commit=$SHA" \
  --label "baler.version=$VERSION" -t "$NEW_IMAGE" "$ROOT"

run cp "$ROOT/docker/seccomp/baler.json" "$SECCOMP_DIR/baler-$SHA.json"
SNAP="$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ)-${PREV_COMMIT:0:12}"
run mkdir -p "$DATA_DIR"
snapshot "$SNAP"            # a failure here aborts before anything is replaced
prune_backups

trap rollback ERR
REPLACED=1
[ -n "$PREV_IMAGE" ] && run docker rm -f "$NAME"
start_container "$NEW_IMAGE" "$SECCOMP_DIR/baler-$SHA.json" "$SHA"
wait_healthy || { log "/health did not come up in ${HEALTH_TIMEOUT}s"; false; }
smoke || { log "smoke check failed"; false; }
trap - ERR

run bash -c 'printf "%s\n" "$1" > "$2"' _ "$SHA" "$MARKER"
[ "$DRY_RUN" = 1 ] && log "dry run: nothing was changed" || log "$SHA ($VERSION) is live on $BASE"
