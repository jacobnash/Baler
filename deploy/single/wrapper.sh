#!/usr/bin/env bash
# The ONE thing the runner user may run as root for the single-node deploy. Installed (root-owned, 0755) at
# /usr/local/sbin/baler-deploy-single by INSTALL.md; sudoers allows exactly that path (any arguments, all
# validated here). Template: edit CHECKOUT/RUNNER_USER below only if the runner is installed elsewhere.
#
#   sudo /usr/local/sbin/baler-deploy-single <40-hex-sha> <version YYYY.MM.DD.N>
#
# It refuses unless the checkout is at <sha> and <sha> is on origin/main, then runs deploy.sh *as committed
# at <sha>* (read with git, not from the working tree), so nothing a job left in the workspace is executed
# as root. The image build does use the working tree as its context, as any docker build would.
set -euo pipefail
RUNNER_USER=github-runner
CHECKOUT=/home/github-runner/actions-runner-baler/_work/Baler/Baler
SHA=${1:?usage: baler-deploy-single <sha> <version>}
VERSION=${2:?usage: baler-deploy-single <sha> <version>}
[[ $SHA =~ ^[0-9a-f]{40}$ ]] || { echo "bad sha" >&2; exit 2; }
[[ $VERSION =~ ^[0-9]{4}\.[0-9]{2}\.[0-9]{2}\.[0-9]+$ ]] || { echo "bad version" >&2; exit 2; }
g() { runuser -u "$RUNNER_USER" -- git -C "$CHECKOUT" "$@"; }   # git never runs as root here (hooks, fsmonitor)
[ "$(g rev-parse HEAD)" = "$SHA" ] || { echo "checkout is not at $SHA" >&2; exit 2; }
g merge-base --is-ancestor "$SHA" origin/main || { echo "$SHA is not on origin/main" >&2; exit 2; }
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
g show "$SHA:deploy/single/deploy.sh" > "$tmp/deploy.sh"
ROOT="$CHECKOUT" bash "$tmp/deploy.sh" "$SHA" "$VERSION"
