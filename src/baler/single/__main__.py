"""
Single-node Baler's command line.

    python -m baler.single serve --data DIR [--host 127.0.0.1] [--port 8080]
        [--tls self-signed | --tls-cert cert.pem --tls-key key.pem]   (HTTPS)
    python -m baler.single create-admin --data DIR --email E --password P [--role device]
    python -m baler.single import-records --data DIR [--source-id site] FILE...
    python -m baler.single pull-haystack --data DIR --url URL --user U --password-file F --since DATE
    python -m baler.single backup --data DIR --out FILE.tar.gz   (beside a running server too)
    python -m baler.single restore --from FILE.tar.gz --data NEW_DIR
    python -m baler.single compact --data DIR
    python -m baler.single stats --data DIR
    python -m baler.single niagara-check --url URL --user U [--out FILE] [--keep-names]   (read-only;
        the password is asked for; needs no data directory: baler.single.niagara_check)

`import-records` takes Haystack records (Zinc, Haystack JSON, Hayson or
Trio, or a JSON list of Hayson dicts)
and loads them through Baler's own importer (baler.haystack_import), the
same path the scale profile uses. The graph is opened by one process at a
time: run it while the server is stopped.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def _rows(path: str) -> list[dict]:
    import openhay as oh

    text = Path(path).read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("["):
        return [oh.from_hayson(r) for r in json.loads(text)]
    return oh.decode_grid(text).rows


def _key_sites(text: str) -> list[str] | None:
    """--sites as create_api_key takes it: None for every site, else site URIs."""
    from baler import sparql_terms as sq
    from baler.single.access import EVERY_SITE, to_uri

    if text.strip() == EVERY_SITE:
        return None
    uris = sorted({to_uri(s) for s in text.split(",") if s.strip()})
    bad = next((u for u in uris if not u.startswith("urn:") or not sq.is_iri(u)), None)
    if bad is not None or not uris:
        raise ValueError(f'--sites: not a site id: {bad or "(none given)"}; send ids as the API shows them, or "all"')
    return uris


def main(argv=None) -> int:
    from baler.single import write_guard

    with write_guard.machine("startup"):  # the command line is the install's own (requests are each their caller's)
        return _main(argv)


def _main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["niagara-check"]:  # standard library only, no data directory, nothing else imported
        from baler.single import niagara_check

        return niagara_check.main(argv[1:])
    ap = argparse.ArgumentParser(prog="python -m baler.single", description="Single-node Baler")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    s.add_argument("--host", default=os.environ.get("BALER_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("BALER_PORT", "8080")))
    s.add_argument("--tls", default=os.environ.get("BALER_TLS") or None, choices=["self-signed"],
                   help="HTTPS with a certificate made once in DATA/tls (names: --host, the hostname, "
                        "localhost, and BALER_TLS_NAMES)")
    s.add_argument("--tls-cert", default=os.environ.get("BALER_TLS_CERT") or None, help="HTTPS with this certificate (PEM)")
    s.add_argument("--tls-key", default=os.environ.get("BALER_TLS_KEY") or None, help="and this key (PEM)")
    s.add_argument("--http-redirect", type=int, default=int(os.environ.get("BALER_HTTP_REDIRECT") or 0) or None,
                   metavar="PORT", help="with HTTPS: plain HTTP on PORT redirects (308) to the HTTPS port")
    c = sub.add_parser("create-admin")
    c.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    c.add_argument("--email", required=True)
    c.add_argument("--password", required=True)
    c.add_argument("--role", default="admin")
    k = sub.add_parser("api-key", help="keys for unattended clients: create, list, revoke")
    k.add_argument("action", choices=("create", "list", "revoke"))
    k.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    k.add_argument("--name", help="create: what the key is for")
    k.add_argument("--role", default="viewer", help="create: admin, operator or viewer")
    k.add_argument("--expires-days", default=90, help='create: how long it works, default 90; "never" for no expiry')
    k.add_argument("--sites", default="all", help='create: "all" (the default: every site), or site ids separated by '
                   "commas. They are not checked against the model: an id that is no site reaches nothing")
    k.add_argument("--user", help="create: the person it is for (email or id): never more than they reach, and it stops "
                   "when they can't sign in")
    k.add_argument("--id", help="revoke: the key's id (from list)")
    i = sub.add_parser("import-records")
    i.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    i.add_argument("--source-id", default="site")
    i.add_argument("files", nargs="+")
    h = sub.add_parser("pull-haystack", help="copy records and history from a running Haystack server")
    h.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    h.add_argument("--url", required=True, help="the server's API root, e.g. http://host:8080/api/sys")
    h.add_argument("--user", required=True)
    h.add_argument("--password-file", required=True)
    h.add_argument("--source-id", default="haxall")
    h.add_argument("--since", required=True, help="history from this date (YYYY-MM-DD); again later: only what's new")
    h.add_argument("--point-filter", default="point")
    h.add_argument("--equip-filter", default="equip or site")
    h.add_argument("--report", help="where the migration check goes (default DATA/migration-report.md)")
    h.add_argument("--sample-points", type=int, default=100,
                   help="points whose history is re-read through a second client and compared value for value")
    b = sub.add_parser("backup", help="one archive of a data directory; works beside a running server")
    b.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    b.add_argument("--out", required=True, help="the archive to write, e.g. baler-backup.tar.gz")
    r = sub.add_parser("restore", help="unpack a backup into a new data directory and check it")
    r.add_argument("--from", dest="archive", required=True)
    r.add_argument("--data", required=True, help="a new or empty directory")
    r.add_argument("--live", default=os.environ.get("BALER_DATA"),
                   help="the running server's data directory (default BALER_DATA): its System page then shows this tested restore")
    dm = sub.add_parser("demo", help="a demo site with a year of coherent history and planted faults")
    dm.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    dm.add_argument("--fast-only", action="store_true",
                    help="into an existing demo: only the 1-minute fortnight (1-15 Dec) with its planted cases")
    dm.add_argument("--sites-only", action="store_true",
                    help="into an existing demo: only the office (Chicago) and the school (Toronto, CAD)")
    rp = sub.add_parser("repair-periods", help="count (or --apply) rules' periods stored beside their calcs'")
    rp.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    rp.add_argument("--apply", action="store_true")
    for name in ("compact", "stats"):
        x = sub.add_parser(name)
        x.add_argument("--data", default=os.environ.get("BALER_DATA", "baler-data"))
    args = ap.parse_args(argv)

    if args.cmd == "serve":
        from baler.single.app import serve

        if bool(args.tls_cert) != bool(args.tls_key) or (args.tls and args.tls_cert):
            ap.error("HTTPS takes --tls-cert and --tls-key together, or --tls self-signed")
        if args.http_redirect and not (args.tls or args.tls_cert):
            ap.error("--http-redirect sends plain HTTP to HTTPS: it needs --tls or --tls-cert")
        serve(args.data, args.host, args.port, tls=args.tls, tls_cert=args.tls_cert, tls_key=args.tls_key,
              http_redirect=args.http_redirect)
        return 0

    if args.cmd in ("backup", "restore"):  # no App: the graph may be open in a running server
        from baler.single import backup as bk

        res = bk.backup(args.data, args.out) if args.cmd == "backup" else bk.restore(args.archive, args.data, args.live)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok", True) else 1

    if args.cmd == "demo":  # writes the graph: not beside a running server on the same data
        from baler.single import demo
        from baler.single.app import App

        if getattr(args, "sites_only", False):  # the office and the school beside an existing demo hospital
            from baler.single import demo_sites

            res = demo_sites.build(App(args.data))
        else:
            res = demo.add_fast(App(args.data)) if args.fast_only else demo.build(App(args.data))
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "create-admin":  # accounts only: no graph, so it runs beside a live server
        from baler.single.accounts import SingleAccounts
        from baler.single.db import Pool

        Path(args.data).mkdir(parents=True, exist_ok=True)
        pool = Pool(Path(args.data) / "baler.db")
        try:
            accounts = SingleAccounts(pool)
            user = accounts.create_user(args.email, args.password, args.role)
            accounts.record("command line", None, "user created", user["email"], None,
                            {k: v for k, v in user.items() if k != "password_hash"})
        finally:
            pool.close()
        print(f"created {user['role']} {user['email']}")
        return 0

    if args.cmd == "api-key":  # accounts only, like create-admin
        from baler.single.accounts import SingleAccounts, ensure_jwt_secret
        from baler.single.db import Pool

        pool = Pool(Path(args.data) / "baler.db")
        try:
            accounts = SingleAccounts(pool)
            if args.action == "create":
                ensure_jwt_secret(pool)
                try:
                    owner = args.user and (accounts.get_user(args.user) or accounts.get_user_by_email(args.user))
                    if args.user and not owner:
                        raise ValueError(f"no such user: {args.user}")
                    token, meta = accounts.create_api_key(args.name or "", args.role, "cli", args.expires_days,
                                                          owner["id"] if owner else None, _key_sites(args.sites))
                except ValueError as exc:
                    print(exc, file=sys.stderr)
                    return 2
                accounts.record("command line", None, "API key created", meta["name"], None, meta)
                print(json.dumps(meta, indent=2))
                print(f"\nkey (shown once; send it as `Authorization: Bearer <key>`):\n{token}")
            elif args.action == "list":
                print(json.dumps(accounts.list_api_keys(), indent=2))
            else:
                before = next((k for k in accounts.list_api_keys() if k["id"] == args.id), None)
                if not accounts.revoke_api_key(args.id or ""):
                    print(f"no key {args.id}", file=sys.stderr)
                    return 1
                if before and before.get("revoked_at") is None:
                    accounts.record("command line", None, "API key revoked", before["name"], before, None)
                print(f"revoked {args.id}")
        finally:
            pool.close()
        return 0

    from baler.single.app import App

    app = App(args.data)
    try:
        if args.cmd == "import-records":
            from baler.haystack_import import import_records

            for f in args.files:
                t = time.monotonic()
                counts = import_records(app.store, _rows(f), args.source_id)
                print(f"{f}: {counts} in {time.monotonic() - t:.1f}s", flush=True)
        elif args.cmd == "pull-haystack":
            from datetime import datetime, timezone

            from baler.single import pull

            since = datetime.fromisoformat(args.since).replace(tzinfo=timezone.utc)
            report = Path(args.report or Path(args.data) / "migration-report.md")
            from baler.single import history as hist

            with hist.writer("machine", f"cli pull {args.source_id}"):  # audited as the pull's
                rc = pull.run(app, args.url, args.user, Path(args.password_file).read_text().strip(), args.source_id,
                              since, args.point_filter, args.equip_filter, report, args.sample_points)
            out = json.loads(report.with_suffix(".json").read_text())
            print(json.dumps({k: out[k] for k in ("ok", "pulled", "pull_seconds", "seconds")}, indent=2))
            print(f"{'PASS' if rc == 0 else 'FAIL'}: the check is in {report} (and {report.with_suffix('.json').name})")
            return rc
        elif args.cmd == "repair-periods":
            from baler.single import calc_periods

            print(json.dumps(calc_periods.strays(app, apply=args.apply), indent=2))
        elif args.cmd == "compact":
            from baler.single import history

            with app.pool.connection() as conn:
                print(f"folded {history.compact(conn)} hot samples into chunks")
        elif args.cmd == "stats":
            from baler.single import history

            with app.pool.connection() as conn:
                print(json.dumps({**history.stats(conn), "graphTriples": len(app.store)}, indent=2))
    finally:
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
