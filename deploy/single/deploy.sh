#!/usr/bin/env bash
# Rebuild and replace the single-node Baler container (baler-live) from the tree at ROOT.
#
#   deploy/single/deploy.sh <40-hex-sha> [version]      DRY_RUN=1 prints every docker command instead
#
# Order: build the image (site still up) -> stop the container -> cold snapshot of the data dir (copy of
# baler.db + -wal/-shm and graph/, then verified) -> replace the container -> wait for /health -> smoke check
# -> only then write the marker and prune old backups and images. Site downtime is the stop-to-healthy window
# (some seconds). A failure, SIGINT or SIGTERM:
#   - before the swap: the old container is started again, data untouched;
#   - after the swap: the new container is removed (only if it carries this sha), the snapshot is restored
#     through a side directory and swapped in with mv (the failed data is kept as <data>.failed-<UTC>), and
#     the previous image is started. The last line printed says what state the site is in.
# Re-running the sha that is live and healthy does nothing (FORCE=1 overrides). Runs as root through the
# wrapper (deploy/single/wrapper.sh, which gives it a clean environment) or by hand as a docker user.
set -Eeuo pipefail

# ---- settings (override from the environment; the wrapper passes none) ------------------------------------
NAME=${NAME:-baler-live}
IMAGE_REPO=${IMAGE_REPO:-baler-single}
DATA_DIR=${DATA_DIR:-/mnt/data/single-node/live/data}      # mounted at /data
BACKUP_DIR=${BACKUP_DIR:-/mnt/data/single-node/live/backups}
SECCOMP_DIR=${SECCOMP_DIR:-/mnt/data/single-node/live/seccomp}
MARKER=${MARKER:-/var/lib/baler/deployed-commit}
BIND=${BIND:-127.0.0.1}
PORT=${PORT:-8080}
MEMORY=${MEMORY:-2g}
TRUSTED_PROXIES=${TRUSTED_PROXIES:-172.17.0.1}
PUBLIC_URL=${PUBLIC_URL:-https://timberdoodle.nash.engineering}  # the links in emails start with it
CODE_CONFINEMENT=${CODE_CONFINEMENT:-refuse}
KEEP=${KEEP:-10}                  # newest backups always kept (and everything newer than KEEP_DAYS)
KEEP_DAYS=${KEEP_DAYS:-14}
KEEP_IMAGES=${KEEP_IMAGES:-5}
STOP_TIMEOUT=${STOP_TIMEOUT:-30}
HEALTH_TIMEOUT=${HEALTH_TIMEOUT:-120}
DOCKERFILE=${DOCKERFILE:-docker/single.Dockerfile}         # relative to ROOT
ROOT=${ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}
DRY_RUN=${DRY_RUN:-0}
FORCE=${FORCE:-0}
CLONE_GIT_DIR=${CLONE_GIT_DIR:-}         # root-owned bare clone of main (the wrapper passes it): ancestry checks
ALLOW_DOWNGRADE_FILE=${ALLOW_DOWNGRADE_FILE:-/var/lib/baler/allow-downgrade}

SHA=${1:?usage: deploy.sh <40-hex-sha> [version]}
[[ $SHA =~ ^[0-9a-f]{40}$ ]] || { echo "deploy: '$SHA' is not a full commit sha" >&2; exit 2; }
[[ $KEEP =~ ^[0-9]+$ ]] && [ "$KEEP" -ge 3 ] || { echo "deploy: KEEP must be a number >= 3 (got '$KEEP')" >&2; exit 2; }
SHORT=${SHA:0:12}
VERSION=${2:-${BALER_VERSION:-dev-${SHORT}}}
NEW_IMAGE=$IMAGE_REPO:$SHORT
BASE=http://127.0.0.1:$PORT

log() { printf 'deploy: %s\n' "$*"; }
run() { if [ "$DRY_RUN" = 1 ]; then printf '+'; printf ' %q' "$@"; printf '\n'; else "$@"; fi; }

# ---- preconditions ---------------------------------------------------------------------------------------
if [ -e "$ROOT/.git" ]; then   # by-hand use from a checkout; the wrapper gives an export with no .git
  HEAD=$(GIT_NO_REPLACE_OBJECTS=1 git -C "$ROOT" rev-parse HEAD)
  [ "$HEAD" = "$SHA" ] || { echo "deploy: checkout is at $HEAD, not $SHA; refusing" >&2; exit 2; }
fi
if [ "$DRY_RUN" != 1 ]; then
  [ -f "$ROOT/$DOCKERFILE" ] || { echo "deploy: $ROOT/$DOCKERFILE missing" >&2; exit 2; }
  [ -f "$ROOT/docker/seccomp/baler.json" ] || { echo "deploy: docker/seccomp/baler.json missing (code confinement needs it)" >&2; exit 2; }
  mkdir -p "$BACKUP_DIR" "$SECCOMP_DIR" "$(dirname "$MARKER")"
  exec 9>"$BACKUP_DIR/.deploy.lock"
  flock -n 9 || { echo "deploy: another deploy holds the lock" >&2; exit 3; }
fi

# ---- what is live now. Only "no such object" (any case: Docker 29 lower-cased it) means absent; any other docker error aborts untouched --------
PREV_RUNNING=""; PREV_IMAGE=""; PREV_COMMIT=""
out=""; rc=0
out=$(docker inspect -f '{{.State.Running}}|{{.Image}}|{{index .Config.Labels "baler.commit"}}' "$NAME" 2>&1) || rc=$?
if [ "$rc" -eq 0 ]; then
  IFS='|' read -r PREV_RUNNING PREV_IMAGE PREV_COMMIT <<<"$out"
elif [[ ${out,,} == *"no such object"* ]]; then
  log "no container named $NAME yet"
else
  echo "deploy: docker inspect $NAME failed (exit $rc): $out" >&2
  echo "deploy: nothing was changed" >&2
  exit 4
fi

health_ok() { curl -fsS --max-time 5 "$BASE/health" 2>/dev/null | python3 -I -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("ok") else 1)' 2>/dev/null; }

if [ "$FORCE" != 1 ] && [ "$DRY_RUN" != 1 ] && [ "$PREV_COMMIT" = "$SHA" ] && [ "$PREV_RUNNING" = true ] && health_ok; then
  log "$SHA is already live and healthy; nothing to do (FORCE=1 to redeploy)"
  exit 0
fi

# ---- no silent downgrades: the live commit must be an ancestor of the new one --------------------------------
# No container or no commit label = a first deploy. A deliberate downgrade (or a live commit that is not in
# main's history, e.g. the hand-started site) is allowed only when ALLOW_DOWNGRADE_FILE holds exactly this sha
# (a file owned by the caller, not writable by others); it is removed once used.
override_ok() {
  local f=$ALLOW_DOWNGRADE_FILE
  [ -f "$f" ] && [ ! -L "$f" ] && [ "$(stat -c %u "$f")" = "$(id -u)" ] && [ -z "$(find "$f" -maxdepth 0 -perm /022)" ] \
    && [ "$(tr -d '\n' < "$f")" = "$SHA" ]
}
check_not_downgrade() {
  if [ -z "$PREV_IMAGE" ] || [ -z "$PREV_COMMIT" ] || [ "$PREV_COMMIT" = "<no value>" ]; then
    log "first deploy (no live container or commit label)"; return 0
  fi
  [ "$PREV_COMMIT" = "$SHA" ] && return 0
  if [ -z "$CLONE_GIT_DIR" ]; then log "warning: CLONE_GIT_DIR not set; the live commit's ancestry is not checked"; return 0; fi
  if [[ $PREV_COMMIT =~ ^[0-9a-f]{7,40}$ ]] && GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_REPLACE_OBJECTS=1 \
       git --git-dir="$CLONE_GIT_DIR" merge-base --is-ancestor "$PREV_COMMIT" "$SHA" 2>/dev/null; then
    return 0
  fi
  if override_ok; then
    log "live commit $PREV_COMMIT is not an ancestor of $SHA; allowed by $ALLOW_DOWNGRADE_FILE"
    if [ "$DRY_RUN" != 1 ]; then rm -f -- "$ALLOW_DOWNGRADE_FILE"; fi
    return 0
  fi
  echo "deploy: refusing: live commit $PREV_COMMIT is not an ancestor of $SHA (a downgrade or a different history)." >&2
  echo "deploy: to allow it, write exactly $SHA into $ALLOW_DOWNGRADE_FILE (root-owned) and run again. Nothing was changed." >&2
  exit 5
}
check_not_downgrade

# ---- helpers ---------------------------------------------------------------------------------------------
start_container() {  # <image> <seccomp-file> <commit>
  run docker run -d --init --name "$NAME" --restart unless-stopped --memory "$MEMORY" --memory-swap "$MEMORY" \
    --ulimit nofile=65536:524288 --security-opt "seccomp=$2" \
    -p "$BIND:$PORT:8080" -e BALER_DEMO_LIVE=1 -e BALER_MQTT_PORT=0 -e "BALER_CODE_CONFINEMENT=$CODE_CONFINEMENT" \
    -e "BALER_TRUSTED_PROXIES=$TRUSTED_PROXIES" -e "BALER_PUBLIC_URL=$PUBLIC_URL" -v "$DATA_DIR:/data" --label "baler.commit=$3" "$1"
}

wait_healthy() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (wait up to ${HEALTH_TIMEOUT}s for $BASE/health)"; return 0; }
  local i r
  for ((i = 0; i < HEALTH_TIMEOUT; i++)); do
    r=$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null) || r=""
    [ "$r" = true ] || return 1
    health_ok && return 0
    sleep 1
  done
  return 1
}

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

count_files() { find "$1" -type f 2>/dev/null | wc -l; }

# Cold snapshot: the container is stopped, so these are plain copies of a quiescent store. cp -a keeps
# owner and mode; only the snapshot directory itself is made private. Verified before anything continues.
snapshot() {  # <dest>
  local d=$1 f
  run mkdir -p "$d"
  run chmod 700 "$d"
  for f in baler.db baler.db-wal baler.db-shm; do
    if [ -e "$DATA_DIR/$f" ]; then run cp -a "$DATA_DIR/$f" "$d/$f"; fi
  done
  if [ -d "$DATA_DIR/graph" ]; then run cp -a "$DATA_DIR/graph" "$d/graph"; fi
  [ "$DRY_RUN" = 1 ] && { echo "+ (verify: PRAGMA integrity_check on the copied baler.db; graph file count matches)"; return 0; }
  if [ -f "$d/baler.db" ]; then
    python3 -I -c "import sqlite3,sys; c=sqlite3.connect('file:'+sys.argv[1]+'?mode=ro', uri=True); sys.exit(0 if c.execute('PRAGMA integrity_check').fetchall()==[('ok',)] else 1)" "$d/baler.db" \
      || { log "snapshot: integrity_check failed on the copied baler.db"; return 1; }
  elif [ -f "$DATA_DIR/baler.db" ]; then
    log "snapshot: baler.db was not copied"; return 1
  fi
  if [ -d "$DATA_DIR/graph" ] && [ "$(count_files "$DATA_DIR/graph")" != "$(count_files "$d/graph")" ]; then
    log "snapshot: graph file count differs between the data dir and the copy"; return 1
  fi
  log "snapshot verified in $d"
}

# Restore through a side directory, then swap with mv. The failed data is kept, never deleted.
FAILED_DATA=""
restore_data() {  # <snapshot dir>
  local d=$1 r="$DATA_DIR.restore" failed item n=1
  failed="$DATA_DIR.failed-$(date -u +%Y%m%dT%H%M%SZ)"
  while [ -e "$failed" ]; do n=$((n + 1)); failed="$DATA_DIR.failed-$(date -u +%Y%m%dT%H%M%SZ)-$n"; done
  rm -rf "$r"
  mkdir "$r" && chown --reference="$DATA_DIR" "$r" && chmod --reference="$DATA_DIR" "$r" || { rm -rf "$r"; return 1; }
  # everything in the data dir that the snapshot does not replace (tls, ...), then the snapshot's own files
  find "$DATA_DIR" -mindepth 1 -maxdepth 1 ! -name 'baler.db*' ! -name graph -exec cp -a {} "$r"/ \; || { rm -rf "$r"; return 1; }
  for item in baler.db baler.db-wal baler.db-shm graph; do
    if [ -e "$d/$item" ]; then cp -a "$d/$item" "$r/$item" || { rm -rf "$r"; return 1; }; fi
  done
  mv "$DATA_DIR" "$failed" || { rm -rf "$r"; return 1; }
  mv "$r" "$DATA_DIR" || { mv "$failed" "$DATA_DIR"; rm -rf "$r"; return 1; }
  FAILED_DATA=$failed
}

PHASE=build      # build -> stopped (old container stopped by us) -> swapped (old container removed)
SNAP=""

rollback() {
  local sec cur crc=0 data_state final
  log "rolling back"
  umask 077
  if docker logs --tail 200 "$NAME" >"$SNAP.log" 2>&1; then log "container log saved (root only): $SNAP.log"; else rm -f "$SNAP.log"; fi
  cur=$(docker inspect -f '{{index .Config.Labels "baler.commit"}}' "$NAME" 2>&1) || crc=$?
  if [ "$crc" -eq 0 ] && [ "$cur" = "$SHA" ]; then
    run docker rm -f "$NAME" || log "could not remove the new container"
  elif [ "$crc" -eq 0 ]; then
    log "container $NAME carries commit '$cur', not $SHA: not removing it"
  fi
  if [ -z "$PREV_IMAGE" ]; then
    log "FINAL: no previous version existed; $NAME is not running. Data left in $DATA_DIR (snapshot: $SNAP)"
    return
  fi
  if restore_data "$SNAP"; then
    data_state="data restored from $SNAP, failed data kept at $FAILED_DATA"
  else
    # never run the previous image on what the failed deploy wrote
    log "FINAL: SITE IS DOWN, restore failed; data kept in $DATA_DIR (as the failed deploy left it) and the snapshot in $SNAP"
    return
  fi
  sec="$SECCOMP_DIR/baler-$PREV_COMMIT.json"
  [ -f "$sec" ] || sec="$SECCOMP_DIR/baler-$SHA.json"   # hand-started predecessor: no copy of its profile
  start_container "$PREV_IMAGE" "$sec" "${PREV_COMMIT:-unknown}" || log "starting the previous image failed"
  if wait_healthy; then final="FINAL: site is UP on the previous version ($PREV_COMMIT); $data_state"
  else final="FINAL: SITE IS DOWN, the previous image did not become healthy; $data_state"; fi
  log "$final"
}

abort() {
  local rc=${1:-1}
  [ "$rc" -ne 0 ] || rc=1
  trap - ERR
  trap '' INT TERM HUP      # a second signal must not interrupt the rollback
  set +e
  log "FAILED (exit $rc) in phase $PHASE"
  case $PHASE in
    stopped)
      if [ "$PREV_RUNNING" = true ]; then
        run docker start "$NAME"
        if wait_healthy; then log "FINAL: site is UP on the previous version ($PREV_COMMIT); data untouched"
        else log "FINAL: SITE IS DOWN: $NAME did not restart; data untouched in $DATA_DIR"; fi
      else
        log "FINAL: $NAME was not running before and is left stopped; data untouched in $DATA_DIR"
      fi ;;
    swapped) rollback ;;
  esac
  exit "$rc"
}

# ---- deploy ----------------------------------------------------------------------------------------------
log "deploying $SHA as version $VERSION (previous: ${PREV_COMMIT:-none})"
run docker build -f "$ROOT/$DOCKERFILE" --build-arg "BALER_VERSION=$VERSION" --label "baler.commit=$SHA" \
  --label "baler.version=$VERSION" -t "$NEW_IMAGE" "$ROOT"
run cp "$ROOT/docker/seccomp/baler.json" "$SECCOMP_DIR/baler-$SHA.json"
run mkdir -p "$DATA_DIR"
SNAP="$BACKUP_DIR/$(date -u +%Y%m%dT%H%M%SZ)-${PREV_COMMIT:0:12}"

trap 'abort $?' ERR
trap 'abort 130' INT
trap 'abort 143' TERM
trap 'abort 129' HUP
if [ -n "$PREV_IMAGE" ]; then     # whenever a previous container exists, running or not: the copy must be cold
  PHASE=stopped
  run docker stop -t "$STOP_TIMEOUT" "$NAME"
fi
snapshot "$SNAP"            # a failure here restarts the old container, data untouched
PHASE=swapped
if [ -n "$PREV_IMAGE" ]; then run docker rm -f "$NAME"; fi
start_container "$NEW_IMAGE" "$SECCOMP_DIR/baler-$SHA.json" "$SHA"
wait_healthy || { log "/health did not come up in ${HEALTH_TIMEOUT}s"; false; }
smoke || { log "smoke check failed"; false; }
trap - ERR INT TERM HUP
PHASE=done

run bash -c 'printf "%s\n" "$1" > "$2"' _ "$SHA" "$MARKER"
run chmod 644 "$MARKER"

# ---- housekeeping, only after a good smoke check; never fails the deploy -----------------------------------
prune_backups() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (prune backups: keep the newest $KEEP and everything newer than $KEEP_DAYS days)"; return 0; }
  local d i=0
  while IFS= read -r d; do
    i=$((i + 1)); [ "$i" -le "$KEEP" ] && continue
    [ -n "$(find "$d" -maxdepth 0 -mtime "-$KEEP_DAYS")" ] && continue
    rm -rf -- "$d" "$d.log"
  done < <(find "$BACKUP_DIR" -mindepth 1 -maxdepth 1 -type d -name '20*' | sort -r)
}
prune_images() {
  [ "$DRY_RUN" = 1 ] && { echo "+ (prune images: keep the newest $KEEP_IMAGES built by this script, the new one and the previous one)"; return 0; }
  local tag id n=0
  while IFS='|' read -r tag id; do
    [[ $tag == "$IMAGE_REPO":* ]] || continue
    n=$((n + 1)); [ "$n" -le "$KEEP_IMAGES" ] && continue
    [ "$tag" = "$NEW_IMAGE" ] && continue
    [ -n "$PREV_IMAGE" ] && [[ ${PREV_IMAGE#sha256:} == "$id"* ]] && continue
    docker rmi "$tag" >/dev/null 2>&1 || true
  done < <(docker image ls --filter label=baler.version --format '{{.Repository}}:{{.Tag}}|{{.ID}}' 2>/dev/null)
}
prune_backups || true
prune_images || true

[ "$DRY_RUN" = 1 ] && log "dry run: nothing was changed" || log "FINAL: $SHA ($VERSION) is live on $BASE"
