#!/usr/bin/env bash
# The docs-site install and build (#350). The docs job in ci.yml and the
# "Build and publish docs" step in deploy.yml both run this, so a dependency
# bump that breaks the install (a peer conflict fails `npm ci` with ERESOLVE)
# or the build turns the PR red instead of failing the deploy on main.
# Never add --force or --legacy-peer-deps here: fix the versions instead.
#
# Usage: build-docs.sh    (from anywhere; output lands in docs-site/dist)
set -euo pipefail
cd "$(dirname "$0")/../../docs-site"
npm ci
npm run build
