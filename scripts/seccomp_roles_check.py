"""Does the single-node image let viewers and operators run code under code_confinement=refuse with
docker/seccomp/baler.json, and refuse them without it? Prints PASS/FAIL per check; exit 1 on any FAIL.

    python -m baler.single demo --data <base>            # once, on the host (an energy meter, a year of history)
    python scripts/seccomp_roles_check.py --image baler-single:seccomp-test --base <base> --work <dir>

For each profile (baler.json, then Docker's default) it copies <base> into a fresh directory under <work>, starts
the image on 127.0.0.1 (ports 18310/18311) with BALER_CODE_CONFINEMENT=refuse, --memory 2g and that profile, sets
up an admin through /auth/setup, makes a viewer and an operator through /auth/users (random passwords, never
printed), and checks, as each:

    GET /energy, GET /kpis/peak               200 with baler.json, 403 with the default profile
    GET /script/confinement (admin)           all five layers active with baler.json; namespace missing without

The containers are named sn-seccomp-roles-*, removed afterwards, and each start and stop is logged to --log.
Needs Docker; touches no other container.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PROFILE = REPO / "docker" / "seccomp" / "baler.json"
LAYERS = ("namespace", "landlock", "env", "tempdir", "hook")
ROUTES = ("/energy", "/kpis/peak")


def log(path: Path | None, line: str) -> None:
    if path is None:  # no --log and no BALER_SECCOMP_LOG: nothing to keep
        return
    with open(path, "a") as f:
        f.write(f"{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%dT%H:%M:%SZ} {line}\n")


def call(port: int, method: str, path: str, token: str | None = None, body: dict | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"null")
        except ValueError:
            return e.code, None


def wait_ready(port: int, timeout: float = 180) -> dict:
    """/health once a sandboxed worker has reported (before that every non-admin run is refused)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            status, h = call(port, "GET", "/health")
            if status == 200 and h.get("codeConfinement") not in (None, "not probed yet"):
                return h
        except (OSError, ValueError):
            pass
        time.sleep(1)
    raise RuntimeError(f"port {port}: not ready with a probed worker in {timeout:.0f} s")


def one_profile(args, label: str, port: int, seccomp: str | None) -> list[tuple[bool, str]]:
    data = Path(args.work) / f"data-{label}-{int(time.time())}"
    shutil.copytree(args.base, data)
    name = f"sn-seccomp-roles-{label}"
    cmd = ["docker", "run", "-d", "--rm", "--name", name, "--memory", "2g", "-p", f"127.0.0.1:{port}:8080",
           "-e", "BALER_CODE_CONFINEMENT=refuse", "-e", "BALER_MQTT_PORT=0", "-v", f"{data}:/data"]
    if seccomp:
        cmd += ["--security-opt", f"seccomp={seccomp}"]
    log(args.log, f"start {name} (seccomp work: roles check, {label} profile, 127.0.0.1:{port})")
    subprocess.run(cmd + [args.image], check=True, stdout=subprocess.DEVNULL)
    out: list[tuple[bool, str]] = []
    try:
        health = wait_ready(port)
        print(f"[{label}] /health codeConfinement: {health.get('codeConfinement')}")
        admin, pw = "admin@seccomp.check", secrets.token_urlsafe(18)
        status, got = call(port, "POST", "/auth/setup", body={"email": admin, "password": pw})
        assert status == 201, f"setup: {status} {got}"
        atok = got["token"]
        status, conf = call(port, "GET", "/script/confinement", atok)
        print(f"[{label}] admin GET /script/confinement: {status} policy={conf.get('policy')} "
              f"missing={conf.get('missing')}")
        print(f"[{label}]   {conf.get('summary')}")
        active = {k: (conf.get("layers") or {}).get(k, {}).get("active") for k in LAYERS}
        want_all = seccomp is not None
        ok = status == 200 and conf.get("policy") == "refuse" and (
            all(active.values()) if want_all else (active["namespace"] is False and conf.get("missing") == ["namespace"]))
        out.append((ok, f"[{label}] admin /script/confinement: "
                        + ("all five layers active" if want_all else "namespace missing, the other four active")
                        + f" (got {active})"))
        want = 200 if want_all else 403
        for role in ("viewer", "operator"):
            email, upw = f"{role}@seccomp.check", secrets.token_urlsafe(18)
            status, got = call(port, "POST", "/auth/users", atok, {"email": email, "role": role, "password": upw})
            assert status == 201, f"create {role}: {status} {got}"
            status, got = call(port, "POST", "/auth/login", body={"email": email, "password": upw})
            assert status == 200, f"login {role}: {status}"
            status, got = call(port, "POST", "/auth/password", got["token"],  # one an admin set must be replaced first
                               {"current": upw, "new": secrets.token_urlsafe(18)})
            assert status == 200, f"{role}'s own password: {status}"
            tok = got["token"]
            for route in ROUTES:
                status, got = call(port, "GET", route, tok)
                why = "" if status == 200 else f": {str((got or {}).get('error'))[:160]}"
                out.append((status == want, f"[{label}] {role} GET {route}: {status} (want {want}){why}"))
    finally:
        subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        log(args.log, f"stop {name} (seccomp work: roles check, removed)")
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--image", default="baler-single:seccomp-test")
    p.add_argument("--base", required=True, help="a demo data directory, copied for each run, never used itself")
    p.add_argument("--work", required=True, help="where the fresh data directories go")
    p.add_argument("--log", type=Path, default=Path(os.environ["BALER_SECCOMP_LOG"]) if os.environ.get("BALER_SECCOMP_LOG")
                   else None, help="append each container start and stop here (default: BALER_SECCOMP_LOG, else none)")
    args = p.parse_args()
    results = one_profile(args, "baler", 18310, str(PROFILE)) + one_profile(args, "default", 18311, None)
    for ok, what in results:
        print(("PASS " if ok else "FAIL ") + what)
    failed = sum(not ok for ok, _ in results)
    print(f"{'PASS' if not failed else 'FAIL'}: {len(results) - failed}/{len(results)} checks")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
