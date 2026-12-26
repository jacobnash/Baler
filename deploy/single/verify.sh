#!/usr/bin/env bash
# Post-deploy check of the live single-node site. Read-only except the sign-in.
#
#   VERIFY_ENV=/path/to/single-verify.env  EXPECT_SHA=<sha>  EXPECT_VERSION=<version>  deploy/single/verify.sh
#
# VERIFY_ENV is a file (mode 600, outside the repo) with lines BALER_TEST_URL, BALER_TEST_EMAIL and
# BALER_TEST_PASSWORD. Its values are never printed. Checks: /health answers and reports the expected
# version; sign-in works; the Today (/morning) and Findings (/findings) endpoints answer for that account.
# Needs no docker access, only HTTPS to BALER_TEST_URL.
set -Eeuo pipefail

VERIFY_ENV=${VERIFY_ENV:?set VERIFY_ENV to the credentials file}
EXPECT_SHA=${EXPECT_SHA:-}
EXPECT_VERSION=${EXPECT_VERSION:-}
MARKER=${MARKER:-/var/lib/baler/deployed-commit}
RETRY_SECONDS=${RETRY_SECONDS:-60}

[ -r "$VERIFY_ENV" ] || { echo "verify: $VERIFY_ENV missing or unreadable for $(id -un)" >&2; exit 2; }
[ -z "$(find "$VERIFY_ENV" -perm /077 2>/dev/null)" ] || echo "verify: warning: $VERIFY_ENV should be mode 600" >&2

# python does all of it, so the password never appears in an argv or the log
exec python3 -I - "$VERIFY_ENV" "$EXPECT_SHA" "$EXPECT_VERSION" "$MARKER" "$RETRY_SECONDS" <<'PY'
import json, ssl, sys, time, urllib.error, urllib.request

env_file, expect_sha, expect_version, marker, retry = sys.argv[1:6]
cfg = {}
for line in open(env_file):
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        cfg[k.strip()] = v.strip().strip("'\"")
for k in ("BALER_TEST_URL", "BALER_TEST_EMAIL", "BALER_TEST_PASSWORD"):
    if not cfg.get(k):
        sys.exit(f"verify: {env_file} has no {k}")
base = cfg["BALER_TEST_URL"].rstrip("/")
bad = []

def call(path, token=None, body=None):
    h = {"Accept": "application/json"}
    if token: h["Authorization"] = "Bearer " + token
    if body is not None: h["Content-Type"] = "application/json"
    r = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None, h)
    try:
        with urllib.request.urlopen(r, timeout=30) as x:
            raw = x.read()
            try: return x.status, json.loads(raw)
            except ValueError: return x.status, None
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError):
        return 0, None

def check(name, ok, detail=""):
    print(f"{'ok  ' if ok else 'FAIL'} {name}{(' - ' + detail) if detail else ''}")
    if not ok: bad.append(name)

# 1. /health, retrying while the site settles after a deploy
deadline = time.time() + float(retry)
while True:
    s, h = call("/health")
    if s == 200 and h and h.get("ok"): break
    if time.time() > deadline: break
    time.sleep(3)
check("/health ok", s == 200 and bool(h and h.get("ok")), f"status {s}")

# 2. the expected build is what answers. /health's "version" when the build reports one; otherwise the
#    deployed-commit marker the deploy script writes (a file, readable on the box).
reported = (h or {}).get("version")
if expect_version and reported is not None:
    check("version", reported == expect_version, f"live {reported!r}, expected {expect_version!r}")
elif expect_version:
    print("note /health reports no version (the build predates BALER_VERSION in /health); falling back to the marker")
if expect_sha and (reported is None or not expect_version):
    try: live_sha = open(marker).read().strip()
    except OSError: live_sha = ""
    check("deployed commit", live_sha == expect_sha, f"marker {live_sha[:12] or 'unreadable'}, expected {expect_sha[:12]}")

# 3. sign in
s, b = call("/auth/login", body={"email": cfg["BALER_TEST_EMAIL"], "password": cfg["BALER_TEST_PASSWORD"]})
token = (b or {}).get("token")
check("sign-in", s == 200 and bool(token), f"status {s}")

# 4. Today and Findings answer for that account
if token:
    s, _ = call("/morning", token)
    check("Today (/morning)", s == 200, f"status {s}")
    s, _ = call("/findings", token)
    check("Findings (/findings)", s == 200, f"status {s}")

print("VERIFY OK" if not bad else "VERIFY FAILED: " + ", ".join(bad))
sys.exit(1 if bad else 0)
PY
