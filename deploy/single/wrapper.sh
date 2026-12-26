#!/usr/bin/env bash
# The ONE thing the runner user may run as root for the single-node deploy. Installed (root-owned, 0755) at
# /usr/local/sbin/baler-deploy-single by INSTALL.md; sudoers allows exactly that path.
#
#   sudo /usr/local/sbin/baler-deploy-single <40-hex-sha> <version YYYY.MM.DD.N>
#
# It never reads the runner's checkout, its .git, or anything else the runner user can write. It fetches
# main from GitHub into a root-owned bare clone, requires <sha> to be an ancestor of what it fetched,
# exports that commit into a fresh root-owned directory, and runs the export's deploy.sh from there (the
# image build context, Dockerfile and seccomp profile come from the same export), with an empty environment.
set -euo pipefail

REMOTE=https://github.com/jacobnash/Baler.git
BRANCH=main
CLONE=/var/lib/baler/src.git        # root-owned, mode 700, created by INSTALL.md

# whatever environment sudo (or a misconfigured sudoers) let through, start over with an empty one
if [ -z "${BALER_WRAPPER_CLEAN:-}" ]; then
  exec env -i BALER_WRAPPER_CLEAN=1 PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LC_ALL=C bash "$0" "$@"
fi

[ "$#" -eq 2 ] || { echo "usage: baler-deploy-single <sha> <version>" >&2; exit 2; }
SHA=$1; VERSION=$2
[[ $SHA =~ ^[0-9a-f]{40}$ ]] || { echo "bad sha" >&2; exit 2; }
[[ $VERSION =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]+$ ]] || { echo "bad version" >&2; exit 2; }

# our own git environment: no system or global config, no replace refs, no prompts
export PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LC_ALL=C
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_REPLACE_OBJECTS=1 GIT_TERMINAL_PROMPT=0
umask 077

[ -d "$CLONE" ] && [ "$(stat -c %u "$CLONE")" = "$(id -u)" ] && [ "$(stat -c %a "$CLONE")" = 700 ] \
  || { echo "$CLONE must exist, owned by $(id -un), mode 700 (INSTALL.md step 1)" >&2; exit 2; }
g() { git --git-dir="$CLONE" "$@"; }

g fetch --quiet --no-tags --no-write-fetch-head "$REMOTE" "+refs/heads/$BRANCH:refs/baler/main" \
  || { echo "could not fetch $BRANCH from $REMOTE" >&2; exit 2; }
tip=$(g rev-parse --verify --quiet refs/baler/main)
g merge-base --is-ancestor "$SHA" "$tip" || { echo "$SHA is not an ancestor of $BRANCH ($tip)" >&2; exit 2; }

tmp=$(mktemp -d "$(dirname "$CLONE")/export.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
g archive "$SHA" | tar -x -C "$tmp"
[ -f "$tmp/deploy/single/deploy.sh" ] || { echo "$SHA has no deploy/single/deploy.sh" >&2; exit 2; }

# empty environment: nothing from the caller (BIND, DATA_DIR, ...) reaches deploy.sh. Signals are passed on
# so a cancelled job makes deploy.sh roll back.
env -i PATH=/usr/sbin:/usr/bin:/sbin:/bin HOME=/root LC_ALL=C ROOT="$tmp" CLONE_GIT_DIR="$CLONE" \
  bash "$tmp/deploy/single/deploy.sh" "$SHA" "$VERSION" &
pid=$!
trap 'kill -TERM "$pid" 2>/dev/null || true' TERM INT HUP
rc=0
while kill -0 "$pid" 2>/dev/null; do wait "$pid" || rc=$?; done
exit "$rc"
