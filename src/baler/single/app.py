"""
Single-node Baler: one process serving everything a small site needs from
one data directory, with no compose file, broker, gateway or database
server:

    python -m baler.single serve --data ./baler-data --port 8080

  /api/{op} and /api/{project}/{op}   Project Haystack HTTP API (haystack_api's own
                                      dispatch, encoding and SCRAM, over the embedded stores)
  /auth/setup, /auth/login, /auth/me, /auth/logout   first-run admin, sessions (JWT)
  /ingest                             POST readings [{point, value, ts?}] (no MQTT needed)
  /script/*                           the Python console and saved functions (baler.single.script)
  /alarms/*, /rules/*                 rules and the alarm list (baler.single.alarms)
  /ui/                                the browser screens (baler.single.ui)
  /health                             liveness and store sizes

Layout of the data directory (copy it to move the install):
    <data>/baler.db     SQLite: history, users, sessions, rules, alarms, functions
    <data>/graph/       Oxigraph: the tagged model (sites, equips, points)
"""

from __future__ import annotations

import contextvars
import io
import json
import math
import os
import re
import secrets
import ssl
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from baler import haystack_api as ha
from baler import hisquery
from baler.http_handler_base import PAGING_HEADERS, maybe_gzip
from baler.scope import claims_from_header
from baler.single import access
from baler.single.accounts import (
    BACKGROUND,
    DEFAULT_KEY_DAYS,
    EXPIRED_KEY,
    MUST_CHANGE_ALLOWED,
    LastAdmin,
    SingleAccounts,
    client_ip,
    ensure_jwt_secret,
    expired_key,
)
from baler.single.db import Pool
from baler.single.graph import LocalStore

MAX_BODY = 64 * 1024 * 1024


class App:
    """The stores and services of one data directory."""

    def __init__(self, data: str | Path, graph_in_memory: bool = False):
        self.data = Path(data)
        self.data.mkdir(parents=True, exist_ok=True)
        self.tls = None  # {"cert", "key"} when serve() runs HTTPS: GET /tls describes it
        self.pool = Pool(self.data / "baler.db")
        ensure_jwt_secret(self.pool)
        self.store = LocalStore(None if graph_in_memory else str(self.data / "graph"))
        self.accounts = SingleAccounts(self.pool)
        from baler.single.command_keys import CommandKeys

        self.command_keys = CommandKeys(self.pool)  # Windrow command signing (baler.command_sign)
        from baler.single import access

        self.accounts.scope_of = lambda claims: access.scope(self, claims)
        from baler.single.writes import SingleBackend

        self.backend = SingleBackend(self.store, self.pool, accounts=self.accounts)
        # SkySpark/Haxall filter semantics on the Haystack API (tags only);
        # BALER_HAYSTACK_STRICT_FILTERS=0 gives the scale profile's Brick-aware matching.
        self.backend.strict_filters = os.environ.get("BALER_HAYSTACK_STRICT_FILTERS", "1") != "0"
        # A read with no `limit` returns every match, as Haxall and SkySpark do: a client that
        # doesn't know Baler's `after` paging would otherwise see the first 1,000 and stop.
        # Paging is there when asked for (`limit`), or as a server default via BALER_READ_LIMIT.
        self.backend.read_limit = int(os.environ.get("BALER_READ_LIMIT") or "0")
        if os.environ.get("BALER_RECORD_INDEX", "1") != "0":  # 0: the SPARQL read path, for A/B timing
            from baler.single.records import RecordIndex

            self.backend.records = RecordIndex(self.store, self.pool)
            from baler.single.point_status import Overlay

            self.backend.records.overlay = Overlay(self)  # a dead point never reads "ok" (acceptance A9)
        import weakref

        from baler.single import calcs as _calcs
        from baler.single import history as _history

        me = weakref.ref(self)
        # which calc outputs are retired or switched off, for the marks where history and records are read (history.output_marks)
        _history.OUTPUTS[self.pool.path] = lambda: _calcs.outputs_state(me()) if me() is not None else {}
        self.login = ha.ScramLogin(self.pool, self.accounts)
        self.mqtt = None  # baler.single.mqtt.Bridge once serve() starts it
        self.mqtt_anonymous = False
        self.routes: list[tuple] = []  # (method, path or prefix, fn(handler, app, path, query, body), patterns, their templates)
        self._stop = threading.Event()
        from baler.single import (
            alarms,
            analysis,
            api_docs,
            audit_log,
            calc_library,
            calcs,
            committee,
            compare,
            connectors,
            contacts,
            dashboards,
            edit,
            energy,
            evidence,
            exports,
            faults,
            fieldconn,
            findings,
            findings_export,
            findings_handoff,
            findings_morning,
            findings_pdf,
            history_load,
            inspections,
            jobs,
            kpis,
            measured,
            mutes,
            notify,
            occupancy,
            person_access,
            points_list,
            rule_library,
            rule_packs,
            savings,
            script,
            security_page,
            shutdown,
            site_calendar,
            site_copy,
            site_groups,
            site_settings,
            sources,
            system_page,
            tagsuggest,
            tagwork,
            ui,
            unit_page,
            weather,
            writes,
        )

        for mod in (script, site_settings, alarms, calcs, calc_library, analysis, faults, findings, findings_handoff, findings_morning, findings_export, findings_pdf, rule_library, rule_packs, edit, unit_page, site_copy, contacts, site_groups, inspections, jobs, notify, weather, sources, history_load, site_calendar,
                    energy, occupancy, savings, compare, shutdown, measured, committee, evidence, exports, kpis, mutes, dashboards,
                    writes, connectors, points_list, fieldconn, audit_log, person_access, system_page, security_page, tagwork, tagsuggest, ui, api_docs):
            mod.register(self)
        from baler.single import write_guard

        self.store.guard = write_guard.Guard(self)  # from here every record write is someone's (write_guard)
        from baler.single import fault_dates

        # #475: whether each period stored before its answer was kept began where it is stored: decided once, now
        fault_dates.fill(self)
        energy.recompute_days(self)  # #614: once, before the calc engine's first pass

    def route(self, method: str, prefix: str, *paths: str):
        """A route is one exact path, or a prefix ending "/" with the full paths it answers.

        A prefix route must name every path it serves ({n} is a number, {id} one path segment,
        anything else a regular expression); a request under the prefix that matches none of them
        is a 404 (or a 405 when another method answers it), never handed to the handler. Handlers
        read their ids by position, so a near-miss path once reached them: DELETE
        /calcs/5/versions/2 deleted calc 2."""
        if prefix.endswith("/") != bool(paths):
            raise ValueError(f"{method} {prefix}: a prefix route names its full paths, an exact one names none")
        pats = [re.compile(p.replace("{n}", "[0-9]{1,9}").replace("{id}", "[^/]+") + "/?") for p in paths]

        def deco(fn):
            self.routes.append((method, prefix, fn, pats, paths))
            return fn
        return deco

    def find(self, method: str, path: str):
        got = self.find_route(method, path)
        return got[0] if got else None

    def find_route(self, method: str, path: str):
        """(handler, the template it matched: the exact path, or the prefix route's path pattern), or None."""
        best = None
        for m, prefix, fn, pats, templates in self.routes:
            if m != method:
                continue
            if pats:
                t = next((t for p, t in zip(pats, templates) if p.fullmatch(path)), None)
            else:
                t = prefix if path == prefix else None
            if t is not None and (best is None or len(prefix) > len(best[0])):
                best = (prefix, fn, t)
        return (best[1], best[2]) if best else None

    def allowed(self, path: str) -> list[str]:
        """The methods some route answers at this path (for a 405's Allow, and OPTIONS)."""
        return [m for m in ("GET", "POST", "PATCH", "DELETE") if self.find(m, path)]

    # background work: fold hot history into chunks, evaluate rules
    def start_background(self, compact_every: float = 60.0, rules_every: float = 60.0, jobs_every: float = 5.0,
                         calcs_every: float = 60.0) -> None:
        from baler.single import (
            alarms,
            calc_engine,
            calc_library,
            dashboards,
            fieldconn,
            findings,
            jobs,
            sources,
            write_guard,
        )
        from baler.single import history as hist

        try:  # installs of an earlier library template, never edited, become the current one (audited, once)
            for r in calc_library.upgrade(self):
                print(f"calc library: {json.dumps(r, default=str)}", flush=True)
        except Exception as exc:  # noqa: BLE001 - the node starts anyway; the Calcs page says what differs
            print(f"calc library upgrade: {exc}", flush=True)

        def compact_loop():
            while not self._stop.wait(compact_every):
                try:
                    with self.pool.connection() as conn:
                        hist.compact(conn)
                except Exception as exc:  # noqa: BLE001 - keep the loop alive
                    print(f"compact: {exc}", flush=True)

        def rules_loop():
            while not self._stop.wait(rules_every):
                try:
                    alarms.evaluate_all(self)  # never waits on calcs: they have their own loops
                except Exception as exc:  # noqa: BLE001
                    print(f"rules: {exc}", flush=True)
                try:
                    from baler.single import connector_alarms

                    connector_alarms.evaluate(self)  # a connector that stopped bringing data in (acceptance A9)
                except Exception as exc:  # noqa: BLE001
                    print(f"connector alarms: {exc}", flush=True)

        def jobs_loop():
            while not self._stop.wait(jobs_every):
                try:
                    jobs.tick(self)
                    sources.tick(self)
                    fieldconn.tick(self)
                    dashboards.tick(self)
                    findings.tick(self)
                except Exception as exc:  # noqa: BLE001
                    print(f"jobs: {exc}", flush=True)

        threading.Thread(target=write_guard.machine_target("engine", compact_loop), name="compact", daemon=True).start()
        def calcs_loop(lane: str):
            # two lanes: calcs that fit their share run every pass within its budget; the expensive ones (a whole
            # history recomputed) in their own thread, so they hold up neither the cheap calcs nor rules
            while not self._stop.wait(calcs_every):
                try:
                    calc_engine.tick(self, lane=lane, budget_s=calc_engine.PASS_S if lane == "fast" else None)
                    if lane == "slow":
                        calc_engine.nightly(self)  # one target of one calc recomputed in full and compared, a night
                except Exception as exc:  # noqa: BLE001
                    print(f"calcs ({lane}): {exc}", flush=True)

        threading.Thread(target=write_guard.machine_target("engine", rules_loop), name="rules", daemon=True).start()
        threading.Thread(target=write_guard.machine_target("engine", calcs_loop), args=("fast",), name="calcs-fast", daemon=True).start()
        threading.Thread(target=write_guard.machine_target("engine", calcs_loop), args=("slow",), name="calcs-slow", daemon=True).start()
        if calc_engine.SUSPECT_WORKER:  # calcs that hit a limit: a worker of their own (calc_engine.SUSPECT_CALL_S)
            threading.Thread(target=write_guard.machine_target("engine", calcs_loop), args=("suspect",), name="calcs-suspect", daemon=True).start()

        def stage_loop():  # pending versions, apart from both lanes: a runaway version holds up only itself
            from baler.single import calc_versions

            while not self._stop.wait(calcs_every):
                try:
                    calc_versions.stage_tick(self)
                except Exception as exc:  # noqa: BLE001
                    print(f"calcs (staging): {exc}", flush=True)

        threading.Thread(target=write_guard.machine_target("engine", stage_loop), name="calcs-stage", daemon=True).start()
        threading.Thread(target=write_guard.machine_target("engine", jobs_loop), name="jobs", daemon=True).start()
        from baler.single import audit_log, notify, weather

        notify.start(self)
        audit_log.start(self)
        weather.start(self)
        from baler.single import rule_packs

        rule_packs.start(self)
        from baler.single import health_safety

        health_safety.start(self)  # health and safety decisions, off the hot path: one worker
        from baler.single import writes

        writes.start(self)
        if os.environ.get("BALER_DEMO_LIVE"):
            from baler.single import demo

            demo.start_feed(self)

    def close(self) -> None:
        self._stop.set()
        console = getattr(self, "console", None)
        if console is not None:
            console.close()
        self.store.flush()
        from baler.single import history as _history

        _history.OUTPUTS.pop(self.pool.path, None)
        self.pool.close()  # its idle SQLite connections: three open files each (the db, -wal, -shm)


# ------------------------------------------------------------------ HTTP

class BadRequest(ValueError):
    """The request itself is wrong (its body, a header): 400, or `status`, with the message as said."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


_LINK_TOKEN = re.compile(r"/f/[^/\s?\"]+")


def _redact(text: str) -> str:
    """A hand-off link's token never reaches a log: only its hash is kept anywhere (findings_handoff)."""
    return _LINK_TOKEN.sub("/f/<token>", text)


# QA regression 8: a body's limit by route, checked on Content-Length before a byte is read. Sign-in and the
# command routes take a few kilobytes; a 64 MB sign-in was read in full before it was refused.
ROUTE_LIMITS = (("/auth/", 16 * 1024), ("/writes", 256 * 1024), ("/schedules", 256 * 1024), ("/findings/logo", 512 * 1024), ("/findings", 64 * 1024),
                ("/f/", 16 * 1024), ("/morning", 64 * 1024),
                ("/alarms/", 64 * 1024), ("/notify/", 64 * 1024), ("/calendar", 1024 * 1024),
                ("/tagging/csv", 5_000_000), ("/tagging/refs-table", 5_000_000))


def body_limit(path: str) -> int:
    for prefix, n in ROUTE_LIMITS:
        if path.startswith(prefix) or path == prefix.rstrip("/"):
            return n
    from baler import haystack_api as _ha

    return _ha.MAX_REQUEST_BODY if path.startswith("/api/") else MAX_BODY


def _size(n: int) -> str:
    return f"{n // 1_000_000} MB" if n >= 1_000_000 else f"{n // 1024} KB"


def chunked(handler) -> bool:
    return "chunked" in (handler.headers.get("Transfer-Encoding") or "").lower()


def body_length(handler) -> int:
    """Content-Length, checked: a number, not negative (read(-1) would wait for the client to close),
    at most the route's limit (body_limit). A chunked body isn't read: 411, say so (it read as no body)."""
    if chunked(handler):
        raise BadRequest("send the body with a Content-Length: chunked request bodies aren't accepted", 411)
    text = (handler.headers.get("Content-Length") or "0").strip()
    if not text.isdigit():
        raise BadRequest("Content-Length isn't a whole number of bytes")
    length = int(text)
    path = urlsplit(handler.path).path
    limit = body_limit(path)
    if length > limit:
        raise BadRequest(f"the request body is too large for {path} (at most {_size(limit)})", 413)
    return length


def json_body(handler, allow_list: bool = False):
    """The request's JSON body: an object (or, with allow_list, a list); no body is {}. Anything else is
    a BadRequest in plain words, so no route sees a body shape it didn't ask for."""
    length = body_length(handler)
    raw = handler.rfile.read(length) if length else b""
    if not raw.strip():
        return {}
    try:
        body = json.loads(raw)
    except ValueError:  # not JSON, or not UTF-8
        raise BadRequest("the request body isn't valid JSON") from None
    if isinstance(body, dict) or (allow_list and isinstance(body, list)):
        return body
    raise BadRequest("the request body must be a JSON object ({...})" + (" or a list of them" if allow_list else ""))


def text(req: dict, key: str, default: str = "") -> str:
    """A body field that must be text, stripped; missing or null is `default`. Anything else (a list,
    a number) is a BadRequest naming the field, not an AttributeError deep in a route."""
    v = req.get(key)
    if v is None:
        return default
    if not isinstance(v, str):
        raise BadRequest(f"{key} must be text")
    return v.strip()


def finite(v):
    """`v` with every NaN and infinity as null: JSON has no token for them (json.dumps would write NaN)."""
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, dict):
        return {k: finite(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [finite(x) for x in v]
    return v


class _Counted:
    """The connection's stream, counting what's written (headers, then body: `head` marks where)."""

    def __init__(self, real):
        self._real, self.n, self.head = real, 0, 0

    def write(self, b) -> int:
        self.n += len(b)
        return self._real.write(b)

    def __getattr__(self, name):
        return getattr(self._real, name)


class _NoBody:
    """A HEAD response's body: written by the GET handler, sent nowhere. The
    socket's own stream otherwise (the server flushes and closes it)."""

    def __init__(self, real):
        self._real = real

    def write(self, b) -> int:
        return len(b)

    def __getattr__(self, name):
        return getattr(self._real, name)


def send_json(handler, status: int, payload, headers: dict | None = None) -> None:
    from baler.single import energy

    if energy.hide_rates(getattr(handler, "_baler_claims", None)):  # every answer, whichever route made it
        payload = energy.redact(payload)
    try:
        body = json.dumps(payload, default=str, allow_nan=False).encode()
    except ValueError:  # a NaN or infinity somewhere in it
        body = json.dumps(finite(payload), default=str, allow_nan=False).encode()
    body, enc = maybe_gzip(handler, body, "application/json")  # QA C6
    handler.send_response(status)
    handler._baler_sent = True  # a response is under way: an error after this can't send another
    handler.send_header("Content-Type", "application/json")
    for k, v in enc.items():
        handler.send_header(k, v)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    for k, v in (headers or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    handler.wfile.write(body)


def caller(handler, app: App) -> dict | None:
    """The verified, unrevoked JWT claims of the request, or None. The
    browser UI sends the token as a Bearer header too (no cookies: no CSRF)."""
    claims = app.accounts.claims(handler.headers.get("Authorization"))
    if claims is not None:
        app.accounts.touch(claims, handler)
        from baler.single import write_guard

        write_guard.named(claims)  # who this request's writes are for (the graph's write rules)
    return claims


def too_many(handler, wait: float) -> None:
    secs = max(1, math.ceil(wait))
    why = getattr(handler, "held_because", "") or "too many failed attempts"
    send_json(handler, 429, {"error": f"{why}: try again in {secs} s", "retry_after": secs},
              {"Retry-After": str(secs)})


def require(handler, app: App, role: str | None = None) -> dict | None:
    claims = caller(handler, app)
    if claims is None:
        wait = app.accounts.hold(handler)  # held: refused unchecked and uncounted, so waiting is the way out
        if wait > 0:
            too_many(handler, wait)
            return None
        app.accounts.note_bad_token(handler)
        header = handler.headers.get("Authorization")
        idle = app.accounts.idle_lapse(claims_from_header(header))
        send_json(handler, 401, {"error": f"signed out after {idle} minutes without use: log in again", "idle_minutes": idle}
                  if idle else {"error": EXPIRED_KEY if expired_key(header) else "log in first"})
        return None
    if claims.get("must_change") and urlsplit(handler.path).path not in MUST_CHANGE_ALLOWED:
        send_json(handler, 403, {"error": "choose a new password first (POST /auth/password): "
                                          "this one was set by an admin for one use, or has expired",
                                 "must_change": True})
        return None
    from baler.single import script

    script.STARTED_BY.set(claims)  # who starts any code run this request makes (script.Console.refusal)
    handler._baler_claims = claims  # who the answer is for (send_json: rates hidden from non-admins)
    if role == "admin" and claims.get("role") != "admin":
        send_json(handler, 403, {"error": "admins only"})
        return None
    if role == "operator" and claims.get("role") not in ("admin", "operator"):
        send_json(handler, 403, {"error": "operators and admins only"})
        return None
    from baler.single import history

    reason = (parse_qs(urlsplit(handler.path).query).get("reason") or [""])[0].strip()
    history.WRITER.set({"kind": "machine" if claims.get("kind") == "api_key" else "human",
                        "admin": claims.get("role") == "admin", "claims": claims, "ip": client_ip(handler),
                        "actor_fn": lambda: _actor(app, claims),  # worked out once, if a change is audited
                        "reason": reason[:500] or None})  # who changes stored readings this request (history._apply)
    return claims


# the reads whose refusal is audited: accounts, keys, settings, code, jobs and connectors. Every refused change is
AUDITED_READS = ("/auth/", "/settings", "/script/", "/jobs", "/connectors")


UNLISTED = "/connectors/bacnet/api/"  # the connector's own API: only the paths connectors._ALLOWED names are passed on


def _note_refusal(handler, app: App) -> None:
    """A 403 to a signed-in caller, for a role or a site they lack, in the audit (#599): who, from where, and the
    route with its ids left out, so a loop over ids is one row (throttle.audit_repeats)."""
    claims = getattr(handler, "_baler_claims", None)
    path = urlsplit(handler.path).path
    read = handler.command in ("GET", "HEAD")
    if not claims or claims.get("must_change") or path == "/auth/password" or (read and not path.startswith(AUDITED_READS)):
        return  # nobody signed in, or a wrong current password: that is in the sign-ins already
    if path.startswith("/api/"):
        said = "/api/" + path.rsplit("/", 1)[-1]  # the op: no project name
    else:
        got = app.find_route("GET" if read else handler.command, path)
        said = got[1].removesuffix("(/.*)?") if got else UNLISTED + "(a path Baler doesn't pass on)"
        parts, kinds = path.rstrip("/").split("/"), said.split("/")
        if got and len(parts) == len(kinds):  # what was asked, but for its ids
            said = "/".join(k if k in ("{n}", "{id}") else p for p, k in zip(parts, kinds))
    try:
        app.accounts.throttle.audit_repeats("view refused" if read else "change refused", _actor(app, claims),
                                            client_ip(handler), f"{handler.command} {said}, as {claims.get('role')}", quick=True)
    except Exception as exc:  # noqa: BLE001 - the refusal stands, and is answered, without its row
        print(f"audit of a refusal: {exc}", file=sys.stderr, flush=True)


def _code_givers(app: App) -> str:
    """Who can let an admin save code, to end a refusal with. Said to admins only: they can list the users."""
    got = app.accounts.code_givers()
    if not got:
        return "no enabled account here may save code now"
    more = f" or {len(got) - 3} more" if len(got) > 3 else ""
    return f"ask {', '.join(got[:3]) if more else ' or '.join(got)}{more}"


def code_refused(app: App) -> str:
    return ("this account may not save code (calc expressions, rule code, saved functions, jobs) or run it in the Console. "
            f"An admin who may save code can allow it on the Users page: {_code_givers(app)}")


def require_code(handler, app: App, testing: bool = False) -> dict | None:
    """Saving code, running it in the Console, or running code not saved (`testing`, #611): an admin with the code
    grant (accounts.may_save_code), or None after a 401/403. A non-admin is told which confinement layers are missing
    when the setting code_confinement is "refuse" (script.Console.refusal)."""
    claims = require(handler, app)
    if claims and claims.get("role") != "admin":  # as require(.., "admin") answers, or why code is refused here
        console = getattr(app, "console", None)
        send_json(handler, 403, {"error": (console and console.refusal(claims)) or "admins only"})
        return None
    if claims and not app.accounts.may_save_code(claims):
        refused = code_refused(app)
        send_json(handler, 403, {"error": f"Testing code needs the permission to save code: {refused}" if testing
                                 else refused})
        return None
    return claims


def _confinement_word(app: App) -> str:
    """complete, incomplete, or not probed yet (no sandboxed worker has reported); unknown if that can't be read."""
    try:
        from baler.single import sandbox

        got = app.console.sandbox
        return "not probed yet" if got is None else ("incomplete" if sandbox.missing(got) else "complete")
    except Exception:  # noqa: BLE001 - liveness never fails on this
        return "unknown"


def _core_routes(app: App) -> None:
    @app.route("GET", "/health")
    def health(h, app, path, query, body):
        from baler.single import history as hist

        with app.pool.connection() as conn:
            stats = hist.stats(conn)
        mq = {"mqtt": {"port": app.mqtt.port, **app.mqtt.stats}} if app.mqtt is not None else {}
        idx = getattr(app.backend, "records", None)
        ix = {"index": {k: round(v, 3) for k, v in idx.lock_stats.items()}} if idx is not None else {}
        from baler.single import calc_due

        calc = {"calcEngine": {"errors": calc_due.errors(app, 5)["count"],
                               "passes": getattr(app, "_calc_due", {}).get("stats", {})}}
        # whether every layer that confines calc, rule, job and tile code is active here; which, why not and the
        # setting are for admins (GET /script/confinement)
        cc = {"codeConfinement": _confinement_word(app)}
        from baler.single.version import build_version

        send_json(h, 200, {"ok": True, "version": build_version(), "users": app.accounts.user_count(),
                           "graphTriples": len(app.store), **stats, **mq, **ix, **calc, **cc})

    @app.route("GET", "/auth/setup")
    def setup_state(h, app, path, query, body):
        from baler.single import site_settings

        banner = site_settings.get(app, "login_banner")  # an admin's words, for anyone who opens the sign-in form (#552)
        send_json(h, 200, {"needsSetup": app.accounts.user_count() == 0, **({"banner": banner} if banner else {})})

    @app.route("POST", "/auth/setup")
    def setup(h, app, path, query, body):
        """First run only: create the admin. Refused once any user exists."""
        req = json_body(h)
        with _setup_lock:
            if app.accounts.user_count() > 0:
                send_json(h, 409, {"error": "already set up; log in instead"})
                return
            try:
                app.accounts.create_user(req.get("email", ""), req.get("password", ""), "admin",
                                         req.get("display_name"))
            except (ValueError, TypeError) as exc:
                send_json(h, 400, {"error": str(exc)})
                return
        token, user = app.accounts.login(req["email"], req["password"])
        app.accounts.record("first-run setup", client_ip(h), "user created", user["email"], None, _public(user))
        send_json(h, 201, {"token": token, "user": _public(user)})

    @app.route("POST", "/auth/login")
    def login(h, app, path, query, body):
        req = json_body(h)
        email = text(req, "email")
        wait = app.accounts.hold(h, email)
        if wait > 0:  # before the password is checked, so a guess while held learns nothing
            too_many(h, wait)
            return
        got = app.accounts.login(email, req["password"] if isinstance(req.get("password"), str) else "")
        if got is None:
            app.accounts.login_failed(email, client_ip(h))
            time.sleep(0.2)
            send_json(h, 401, {"error": "wrong email or password"})
            return
        app.accounts.login_ok(email, client_ip(h))
        send_json(h, 200, {"token": got[0], "user": _public(got[1])})

    @app.route("GET", "/tls")
    def tls_info(h, app, path, query, body):
        """The HTTPS certificate (admins, QA C6 F2): subject, names, fingerprint, expiry, a warning from 30 days
        before it. {"https": false} when the server is plain HTTP."""
        if not require(h, app, "admin"):
            return
        if not app.tls:
            send_json(h, 200, {"https": False})
            return
        from baler.single import tls as tls_mod

        send_json(h, 200, {"https": True, **tls_mod.info(app.tls["cert"])})

    @app.route("GET", "/auth/audit")
    def auth_audit(h, app, path, query, body):
        """Sign-ins, sign-outs, failures, throttled attempts, refused requests, refused API keys and Console runs,
        newest first (admins). ?limit= up to 1000, default 200; ?event= only those of that name; ?before= only those
        earlier than that time (epoch seconds)."""
        if require(h, app, "admin"):
            before = (query.get("before") or [None])[0]
            send_json(h, 200, app.accounts.throttle.recent(_limit(query), (query.get("event") or [None])[0],
                                                           None if before is None else float(before)))

    @app.route("GET", "/auth/changes")
    def auth_changes(h, app, path, query, body):
        """Who changed which user, API key, site scope or code grant, from where, before and after; newest first
        (admins). ?limit= up to 1000, default 200."""
        if require(h, app, "admin"):
            send_json(h, 200, app.accounts.changes(_limit(query)))

    def _reach(app, claims) -> dict:
        """The caller's sites, and the one zone the pages show every time in (#407): those sites' when they
        share one, else the install's (as for an account with no site: never the zone of sites it can't see)."""
        from baler import haystack_api as ha
        from baler.single import ranges

        sites = access.caller_sites(app, claims)
        try:
            none = sites is not None and not sites
            tz = ha._iana(ha.DEFAULT_TZ) if none else ranges.zone_of(app, list(sites or []))
        except Exception:  # noqa: BLE001 - no graph, a site since deleted: the times still show, in UTC
            tz = "UTC"
        return {"sites": sites, "tz": tz}

    @app.route("GET", "/auth/me")
    def me(h, app, path, query, body):
        claims = require(h, app)
        if claims and claims.get("kind") == "api_key":
            key = next((k for k in app.accounts.list_api_keys() if k["id"] == claims["sub"]), {})
            send_json(h, 200, {"apiKey": key.get("name"), "role": claims.get("role"), **_reach(app, claims)})
        elif claims:
            me = _public(app.accounts.get_user(claims["sub"]) or {})
            # an editor says before anything is typed that this admin can't save it, and who can allow it (#494)
            code = {"may_save_code": app.accounts.may_save_code(claims), "code_refused": code_refused(app)} \
                if claims.get("role") == "admin" and not claims.get("must_change") else {}  # their names: not yet
            send_json(h, 200, {**me, **code, "must_change": bool(claims.get("must_change")), **_reach(app, claims)})

    @app.route("POST", "/auth/logout")
    def logout(h, app, path, query, body):
        claims = require(h, app)
        if claims and claims.get("kind") == "api_key":
            send_json(h, 400, {"error": "an API key is revoked by an admin (DELETE /auth/api-keys/<id>), not logged out"})
        elif claims:
            app.accounts.revoke(claims)
            app.accounts.throttle.audit("signed out", _actor(app, claims), client_ip(h))
            send_json(h, 200, {"ok": True})

    @app.route("GET", "/auth/users")
    def users(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, app.accounts.list_users())

    @app.route("POST", "/auth/users")
    def add_user(h, app, path, query, body):
        """{email, role, password?, display_name?, sites?, instance?}; any other key is refused. `sites` as in
        PATCH; left out: every site. Without a password the server makes a one-time one, shown in this answer
        only. With either, the user signs in with it and must choose their own before anything else."""
        claims = require(h, app, "admin")
        if claims:
            req = json_body(h)
            unknown = set(req) - {"email", "role", "password", "display_name", "sites", "instance"}
            if unknown:  # a misspelt `sites` would otherwise give every site
                send_json(h, 400, {"error": f"can't set {', '.join(sorted(unknown))}; can set email, role, password, "
                                            "display_name, sites, instance"})
                return
            given = req.get("password")
            one_time = given is None or given == ""
            password = _one_time_password() if one_time else given
            instance = req.get("instance")
            try:
                if instance is not None:  # checked before the account is made, so a bad one makes neither
                    if req.get("role") != "device" or "@" not in str(req.get("email", "")):
                        raise ValueError("instance: only for a device account named <name>@<site>")
                    app.command_keys._check(str(req["email"]).rpartition("@")[2], instance)
                user = app.accounts.create_user(req.get("email", ""), password, req.get("role", "viewer"),
                                                req.get("display_name"), must_change=True,
                                                sites=access.check_sites(app, req.get("sites", access.EVERY_SITE)))
            except (ValueError, TypeError) as exc:
                send_json(h, 400, {"error": str(exc)})
                return
            # a Windrow device enrolled with its instance id also gets the key Baler signs its commands with
            # (baler.command_sign), shown here once with its password
            key = app.command_keys.issue(user["email"].rpartition("@")[2], instance, _actor(app, claims),
                                         account=user["email"]) if instance is not None else None
            _audit(h, app, claims, "user created", user["email"], None,
                   {**_public(user), "one_time_password": one_time,
                    **({"command_kid": key.partition(".")[0]} if key else {})})
            send_json(h, 201, {**_public(user), **({"one_time_password": password} if one_time else {}),
                               **({"instance": str(instance).strip(), "command_key": key} if key else {})})

    @app.route("PATCH", "/auth/users/", "/auth/users/{id}")
    def change_user(h, app, path, query, body):
        """{role?, disabled?, display_name?, sites?, code?}: all or nothing. `sites`: the site ids a viewer or
        operator is limited to, or "all" for every site (null and [] are refused). An admin or device made
        a viewer or operator needs `sites` in the same request, unless a limit from before is still stored: that
        one applies again. `code`: an admin may also save code (calc expressions, rule code, saved functions, jobs) and
        run it in the Console. Ends the user's earlier sessions. Never leaves the install without an enabled admin, nor
        takes saving code from the last admin who may (409)."""
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        if isinstance(req, dict) and req.get("code") is True and not app.accounts.may_save_code(claims):
            send_json(h, 403, {"error": f"only an admin who may save code can allow it: {_code_givers(app)}"})
            return
        try:
            if "sites" in req:
                req = {**req, "sites": access.check_sites(app, req["sites"])}
            got = app.accounts.update_user(path.rstrip("/").rsplit("/", 1)[-1], req)
        except LastAdmin as exc:
            send_json(h, 409, {"error": str(exc)})
            return
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        if got is None:
            send_json(h, 404, {"error": "no such user"})
            return
        before, after = got
        changed = sorted(k for k in after if before.get(k) != after.get(k) and k != "tokens_after")
        event = {"sites": "sites changed", "code": "code granted" if after.get("code") else "code taken away"}.get(
            changed[0], "user changed") if len(changed) == 1 else "user changed"
        _audit(h, app, claims, event, after["email"], {k: before.get(k) for k in changed},
               {k: after.get(k) for k in changed})
        send_json(h, 200, after)

    @app.route("POST", "/auth/users/", "/auth/users/{id}/password")
    def reset_password(h, app, path, query, body):
        """{password?}: set the user's password to the one given, or (none given) to a one-time one shown in
        this answer only. Its user must replace either at their next sign-in, unless it is the admin's own
        account. Ends the user's sessions."""
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        given = req.get("password")
        one_time = given is None or given == ""
        password = _one_time_password() if one_time else given
        uid = path.rstrip("/").split("/")[-2]
        if (app.accounts.get_user(uid) or {}).get("code") and not app.accounts.may_save_code(claims):
            send_json(h, 403, {"error": "this person may save code, so only an admin who may save code can reset "
                                        f"their password: {_code_givers(app)}"})
            return
        try:
            found = app.accounts.set_password(uid, password, must_change=one_time or uid != claims["sub"])
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        if not found:
            send_json(h, 404, {"error": "no such user"})
            return
        user = app.accounts.get_user(uid) or {}
        _audit(h, app, claims, "password reset", user.get("email", uid), None,
               {"one_time_password": one_time, "must_change": user.get("must_change")})
        send_json(h, 200, {"ok": True, **({"one_time_password": password} if one_time else {})})

    @app.route("DELETE", "/auth/users/", "/auth/users/{id}")
    def remove_user(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        try:
            gone = app.accounts.delete_user(path.rstrip("/").rsplit("/", 1)[-1])
        except LastAdmin as exc:
            send_json(h, 409, {"error": str(exc)})
            return
        if gone is None:
            send_json(h, 404, {"error": "no such user"})
            return
        app.command_keys.revoke_account(gone["email"], _actor(app, claims))  # its command keys stop with it
        _audit(h, app, claims, "user deleted", gone["email"], gone, None)
        send_json(h, 200, {"ok": True})

    @app.route("POST", "/auth/password")
    def own_password(h, app, path, query, body):
        """{current, new}: a signed-in user changes their own password (and so replaces a one-time one). Ends
        their other sessions; the answer carries a new token for this one."""
        claims = require(h, app)
        if not claims:
            return
        if claims.get("kind") == "api_key":
            send_json(h, 400, {"error": "an API key has no password"})
            return
        req = json_body(h)
        if not isinstance(req.get("new"), str) or not isinstance(req.get("current"), str):
            send_json(h, 400, {"error": "send {current, new}: your password now, and the new one"})
            return
        wait = app.accounts.hold(h, "")  # a wrong current password is a guess, held like a sign-in's
        if wait > 0:
            too_many(h, wait)
            return
        try:
            ok = app.accounts.change_own_password(claims["sub"], req["current"], req["new"])
        except (ValueError, TypeError) as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        if not ok:
            user = app.accounts.get_user(claims["sub"]) or {}
            app.accounts.login_failed(user.get("email", ""), client_ip(h), "password change")
            send_json(h, 403, {"error": "the current password is wrong"})
            return
        token, user = app.accounts.issue_session(app.accounts.get_user(claims["sub"]))
        app.accounts.throttle.audit("password changed", user["email"], client_ip(h), "own password")
        send_json(h, 200, {"token": token, "user": _public(user)})

    @app.route("GET", "/auth/sessions")
    def sessions(h, app, path, query, body):
        """The open sessions (admins): whose, since when, last used, from where. `current`: the one asking."""
        claims = require(h, app, "admin")
        if claims:
            send_json(h, 200, [{**s, "current": s["id"] == claims.get("jti")} for s in app.accounts.sessions()])

    @app.route("DELETE", "/auth/sessions/", "/auth/sessions/{id}")
    def end_session(h, app, path, query, body):
        """End one session now (admins). Its user can sign in again."""
        claims = require(h, app, "admin")
        if not claims:
            return
        was = app.accounts.end_session(path.rsplit("/", 1)[-1])
        if was is None:
            send_json(h, 404, {"error": "no such open session"})
            return
        _audit(h, app, claims, "session ended", was["email"], {"signed_in_from": was["ip"]}, None)
        send_json(h, 200, {"ok": True})

    # API keys for unattended clients: the scale profile's auth_api routes, under /auth
    @app.route("GET", "/auth/api-keys")
    def api_keys(h, app, path, query, body):
        if require(h, app, "admin"):
            send_json(h, 200, app.accounts.list_api_keys())

    @app.route("POST", "/auth/api-keys")
    def add_api_key(h, app, path, query, body):
        """{name, role?, sites?, expires_in_days?, user?} -> 201 {key, ...}: the key is shown this once. `role`: viewer
        unless said. `sites`: a list of site ids, or "all" for every site (null and [] are refused); left out, those
        its creator reaches. `expires_in_days`: 90 unless said, or "never". `user` (an id or email): the user it is
        for; it never reaches more than their sites, and stops when they can no longer sign in."""
        claims = require(h, app, "admin")
        if claims:
            req = json_body(h)
            owner, role = None, text(req, "role", "viewer")  # read once: what is checked is what the key is made with
            if req.get("user") not in (None, ""):
                who = req["user"]
                found = (app.accounts.get_user(who) or app.accounts.get_user_by_email(who)) if isinstance(who, str) else None
                if found is None:
                    send_json(h, 400, {"error": "user: no such user"})
                    return
                owner = found["id"]
                # an admin key does what its person may, saving code included: now, or once they are given the grant
                if (role == "admin" and found["role"] == "admin" and owner != app.accounts.person_of(claims)
                        and not app.accounts.may_save_code(claims)):
                    send_json(h, 403, {"error": "only an admin who may save code can make an admin key for another admin: "
                                                f"make it for yourself or for nobody, or {_code_givers(app)}"})
                    return
            try:
                from baler.single.edit import (
                    _who as who_is,  # a key by its name, never its id
                )

                token, meta = app.accounts.create_api_key(text(req, "name"), role,
                                                          who_is(app, claims) or claims.get("sub"),
                                                          req.get("expires_in_days", DEFAULT_KEY_DAYS), owner,
                                                          access.sites_to_give(app, claims, req))
            except (ValueError, TypeError) as exc:
                send_json(h, 400, {"error": str(exc)})
                return
            _audit(h, app, claims, "API key created", meta["name"], None, meta)
            send_json(h, 201, {"key": token, **meta})

    @app.route("DELETE", "/auth/api-keys/", "/auth/api-keys/{id}")
    def revoke_api_key(h, app, path, query, body):
        claims = require(h, app, "admin")
        if claims:
            kid = path.rsplit("/", 1)[-1]
            before = next((k for k in app.accounts.list_api_keys() if k["id"] == kid), None)
            if app.accounts.revoke_api_key(kid):
                after = next((k for k in app.accounts.list_api_keys() if k["id"] == kid), None)
                if before and before.get("revoked_at") is None:
                    _audit(h, app, claims, "API key revoked", before["name"], before, after)
                send_json(h, 200, {"ok": True})
            else:
                send_json(h, 404, {"error": "no such key"})

    # A plain history API by topic: write with POST /ingest (or /ingest/ingest, the compose stack's
    # URL for the same thing behind its gateway, so its clients work here unchanged), read with GET
    # /ingest/history?point=&start=&end=, delete one sample with DELETE /ingest/history?point=&ts=&reason=
    # (admins, audited).
    @app.route("POST", "/ingest/ingest")
    def ingest_alias(h, app, path, query, body):
        return ingest(h, app, path, query, body)

    @app.route("GET", "/ingest/history")
    def history_get(h, app, path, query, body):
        """[{ts: epoch seconds, value}] for `point` (a topic) over [start, end) in epoch seconds. A calc's output
        whose figures aren't trusted (calcs.untrusted) says why in the X-Baler-Not-Trusted header."""
        claims = require(h, app)
        if not claims:
            return
        from baler.single import history as hist

        point = (query.get("point") or [""])[0]
        if not point:
            send_json(h, 400, {"error": "missing required query param: point"})
            return
        if not access.scope(app, claims).allows(f"urn:point:{point}"):
            send_json(h, 404, {"error": "no such point"})
            return
        try:
            start = round(float(query["start"][0]) * 1000) if "start" in query else None
            end = round(float(query["end"][0]) * 1000) if "end" in query else round(time.time() * 1000)
        except ValueError as exc:
            send_json(h, 400, {"error": f"start/end must be unix epoch seconds: {exc}"})
            return
        with app.pool.connection() as conn:
            ts, vals = hist.read_arrays(conn, f"urn:point:{point}", start, end)
            marks = hist.output_marks(conn, [f"urn:point:{point}"]).get(f"urn:point:{point}", {})
        vals = vals.tolist() if hasattr(vals, "tolist") else list(vals)
        heads = {{"notTrusted": "X-Baler-Not-Trusted", "retired": "X-Baler-Retired", "switchedOff": "X-Baler-Switched-Off",
                  "sharedBy": "X-Baler-Shared"}[k]:
                 v.encode("ascii", "backslashreplace").decode() for k, v in marks.items()}
        send_json(h, 200, [{"ts": t / 1000, "value": None if isinstance(v, float) and math.isnan(v) else v}
                           for t, v in zip(ts.tolist(), vals)], headers=heads or None)

    @app.route("DELETE", "/ingest/history")
    def history_delete(h, app, path, query, body):
        """Delete one stored reading: ?point=&ts=&reason= (admins; review of 65a6f5f: removing data is an admin's,
        as deleting a record is). Each delete goes in the administration audit (GET /auth/changes): who, from
        where, the point, the time range removed, the value, and the reason given."""
        claims = require(h, app, "admin")
        if not claims:
            return
        from baler.single import history as hist

        point, ts = (query.get("point") or [""])[0], (query.get("ts") or [None])[0]
        reason = ((query.get("reason") or [""])[0] or "").strip()
        if not point or ts is None:
            send_json(h, 400, {"error": "missing required query params: point, ts"})
            return
        if not reason:
            send_json(h, 400, {"error": "say why the reading is deleted: ?reason= (it goes in the audit)"})
            return
        if not access.scope(app, claims).allows(f"urn:point:{point}"):
            send_json(h, 404, {"error": "no reading for that point at that time"})
            return
        try:  # epoch seconds, or an ISO 8601 time with its offset (Z for UTC)
            at = float(ts)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            if parsed is None or parsed.tzinfo is None:
                send_json(h, 400, {"error": "ts is epoch seconds or an ISO 8601 time with its offset, "
                                            "e.g. 2026-01-01T00:00:00Z"})
                return
            at = parsed.timestamp()
        if not math.isfinite(at):
            send_json(h, 400, {"error": "ts must be a finite number of seconds"})
            return
        ms, uri = round(at * 1000), f"urn:point:{point}"
        with app.pool.connection() as conn:
            found = hist.delete_point_value(conn, uri, ms)
        if not found:
            send_json(h, 404, {"error": "no reading for that point at that time"})
            return
        # audited ("reading deleted") in the delete's own transaction (history._apply)
        h.send_response(204)
        h.send_header("Content-Length", "0")
        h.end_headers()

    @app.route("POST", "/ingest")
    def ingest(h, app, path, query, body):
        """[{point: "<topic or urn:point:...>", value, ts?: epoch seconds}],
        or one such object. Same identities as MQTT ingest (topic -> point)."""
        claims = require(h, app, "operator")
        if not claims:
            return
        from baler.ingest import ingest_readings

        req = json_body(h, allow_list=True)
        items = req if isinstance(req, list) else [req]
        if not all(isinstance(it, dict) for it in items):
            raise BadRequest("each reading is a JSON object: {point, value, ts?}")
        if not all(it.get("value") is None or isinstance(it.get("value"), (int, float, str, bool)) for it in items):
            raise BadRequest("a reading's value is a number, true/false or text")
        readings = []
        for it in items:
            point = str(it.get("point", ""))
            if not point:
                send_json(h, 400, {"error": "each reading needs `point`"})
                return
            # a point id as the API shows it (`urn:point:a~2Fb`, or `@...`) is
            # escaped: decode it back to the topic it was made from
            if point.startswith(("urn:point:", "@urn:point:")):
                topic = ha.ref_to_uri(point.lstrip("@"))[len("urn:point:"):]
            else:
                topic = point
            readings.append((topic, it.get("value"), it.get("ts")))
        sc = access.scope(app, claims)
        if access.limited(sc):  # a site-limited caller writes only to points its sites already hold
            out = next((t for t, _v, _ts in readings if not sc.allows(f"urn:point:{t}")), None)
            if out is not None:
                send_json(h, 404, {"error": f"no such point: {out}"})
                return
        with app.pool.connection() as conn:
            n = ingest_readings(app.store, conn, readings)
        send_json(h, 200, {"written": n})


_setup_lock = threading.Lock()


def _public(user: dict) -> dict:
    return {k: v for k, v in user.items() if k != "password_hash"}


def _limit(query: dict, default: int = 200, most: int = 1000) -> int:
    try:
        return max(1, min(most, int((query.get("limit") or [default])[0])))
    except ValueError:
        return default


def _actor(app: App, claims: dict) -> str:
    """Who made a change, for the audit: as every audit names a caller (edit._who): a user's email, an API key
    as 'API key "<name>"'."""
    from baler.single.edit import _who as who_is  # a key by its name, never its id

    return str(who_is(app, claims) or "unknown")


def _audit(h, app: App, claims: dict, event: str, target: str | None, before=None, after=None) -> None:
    app.accounts.record(_actor(app, claims), client_ip(h), event, target, before, after)


def _one_time_password() -> str:
    return secrets.token_urlsafe(15) + "-aA1"  # 120 bits, and every kind of character a setting may ask for


_HEAVY = threading.BoundedSemaphore(int(os.environ["BALER_HEAVY_READS"])) \
    if os.environ.get("BALER_HEAVY_READS") else None


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    from baler.single import script

    _core_routes(app)
    if os.environ.get("BALER_SWITCH_INTERVAL"):  # seconds; CPython's default is 0.005
        sys.setswitchinterval(float(os.environ["BALER_SWITCH_INTERVAL"]))
    base = ha.make_handler(app.backend, app.login)

    # CORS (A3): off unless BALER_CORS_ORIGINS lists the origins (scheme://host[:port], comma-separated,
    # or *) whose pages may call this server from a browser. Same-origin (the UI itself) needs none.
    cors = {o.strip().rstrip("/") for o in os.environ.get("BALER_CORS_ORIGINS", "").split(",") if o.strip()}

    class Handler(base):
        server_version = "Baler-single"
        # QA C6: HTTP/1.1, so a client's connection (and its TLS session) is kept for the next request.
        # Every response says its length (or closes the connection), and every request body is read in
        # full before its route runs (parse_request), so an unread body can't be taken for the next request.
        protocol_version = "HTTP/1.1"
        # The head and the body go out as separate writes: with Nagle on, the body waits for the client's
        # delayed ACK of the head (40 ms a response) once a connection is kept (measured, C6)
        disable_nagle_algorithm = True
        timeout = float(os.environ.get("BALER_CLIENT_TIMEOUT_S") or 60)  # a stalled client frees its thread

        def handle(self):
            # each connection's requests start with no writer (write_guard): a pooled or inherited thread's
            # context never becomes a request's, whichever way in (the dispatcher's routes or /api)
            contextvars.Context().run(base.handle, self)
        # Between requests on a kept connection. Longer than client pools keep one (reqwest/hyper: 90 s;
        # openhay's client doesn't retry a POST on a connection the server closed, so a shorter idle limit
        # broke a Haystack pull mid-way). An idle connection costs a parked thread; with a fixed worker
        # pool (BALER_WORKERS) it holds a worker, so that default is short.
        idle_timeout = float(os.environ.get("BALER_KEEPALIVE_S")
                             or (15 if int(os.environ.get("BALER_WORKERS") or 0) > 0 else 120))

        def setup(self):
            super().setup()
            if isinstance(self.connection, ssl.SSLSocket):  # HTTPS: the handshake here, on this thread
                self.connection.do_handshake()

        def handle_one_request(self):
            real = getattr(self, "_socket_rfile", None)
            if real is None:  # the first request: the connection's own streams
                self._socket_rfile, self._socket_wfile = self.rfile, self.wfile
            else:  # a later request on a kept connection: back to the streams (a HEAD swapped wfile for a
                # sink), waiting at most idle_timeout for it
                self.rfile, self.wfile = real, self._socket_wfile
                self.connection.settimeout(self.idle_timeout)
            self._said_connection = False
            self._declared = None
            self._baler_claims = None  # nobody, until this request's caller is checked (a kept connection's last isn't)
            counted = _Counted(self.wfile)
            self.wfile = counted
            # who starts any code run this request makes: anonymous until `require` names the caller, and put
            # back after, whatever the method or path (a pooled thread serves other users next)
            started = script.STARTED_BY.set(script.ANONYMOUS)
            try:
                super().handle_one_request()
            finally:
                script.STARTED_BY.reset(started)
            if self.wfile is counted or isinstance(self.wfile, _NoBody):
                sent = counted.n - counted.head
                if self._declared is not None and sent != self._declared and self.command != "HEAD":
                    # a response whose body isn't the length it said: the client would wait for the rest, or
                    # read the excess as the next response. End the connection, and say which route it was.
                    print(f"http: {self.command} {_redact(self.path.split('?')[0])} said Content-Length {self._declared}, "
                          f"sent {sent}: connection closed", file=sys.stderr, flush=True)
                    self.close_connection = True

        def parse_request(self):
            if not super().parse_request():
                return False
            self.connection.settimeout(self.timeout)  # a request has started: the full allowance again
            if chunked(self):
                self.close_connection = True  # no chunked request bodies: a 411, then close
                return True
            text = (self.headers.get("Content-Length") or "0").strip()
            if not text.isdigit() or int(text) > body_limit(urlsplit(self.path).path):
                self.close_connection = True  # refused by the route as it is; the body is never read
                return True
            n = int(text)
            self.rfile = io.BytesIO(self._socket_rfile.read(n) if n else b"")  # this request's body, in full
            return True

        def _cors_origin(self) -> str | None:
            origin = (self.headers.get("Origin") or "").rstrip("/") if getattr(self, "headers", None) else ""
            if origin and ("*" in cors or origin in cors):
                return "*" if "*" in cors else origin
            return None

        def end_headers(self):
            # in place of the scale profile's blanket "*" (http_handler_base)
            origin = self._cors_origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Expose-Headers", f"{PAGING_HEADERS}, X-Request-Id, Retry-After")
                self.send_header("Vary", "Origin")
            if getattr(self, "close_connection", False) and not getattr(self, "_said_connection", False):
                self.send_header("Connection", "close")  # HTTP/1.1: a client must be told before we close
            BaseHTTPRequestHandler.end_headers(self)
            if isinstance(self.wfile, _Counted):
                self.wfile.head = self.wfile.n  # what follows is the body
            if self.command == "HEAD":  # the headers a GET would send, and no body (QA C9: HEAD was a 501)
                self.wfile = _NoBody(self.wfile)

        def send_response(self, code, message=None):
            if code == 403:  # before the answer, so it is in the audit by the time the caller has it
                _note_refusal(self, app)
            super().send_response(code, message)

        def send_header(self, keyword, value):
            if any(c in str(value) for c in "\r\n"):  # never a second header, or a body, out of one value
                raise ValueError(f"line break in the {keyword} header")
            if keyword.lower() == "connection":
                self._said_connection = True
            elif keyword.lower() == "content-length":
                self._declared = int(value)
            super().send_header(keyword, value)

        def do_HEAD(self):
            self.do_GET()  # its body goes nowhere (end_headers); the length it states is the GET's

        def do_OPTIONS(self):
            path = urlsplit(self.path).path
            if path.startswith("/api/") or path == "/":
                allowed = ["GET", "POST"] if path != "/" else ["GET"]
            else:
                allowed = app.allowed(path)
                if not allowed and path.startswith("/ui"):
                    allowed = ["GET"]
            if not allowed:
                send_json(self, 404, {"error": "not found"})
                return
            allowed += (["HEAD"] if "GET" in allowed else []) + ["OPTIONS"]
            self.send_response(204)
            self.send_header("Allow", ", ".join(allowed))  # QA regression 9: a 204 that said nothing
            if self._cors_origin():
                self.send_header("Access-Control-Allow-Methods", ", ".join(allowed))
                self.send_header("Access-Control-Allow-Headers", f"Content-Type, Authorization, Accept, {BACKGROUND}")
                self.send_header("Access-Control-Max-Age", "600")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, fmt, *args):  # quiet: one line per error only
            if os.environ.get("BALER_ACCESS_LOG"):
                super().log_message(fmt, *(_redact(a) if isinstance(a, str) else a for a in args))

        def _route(self, method: str) -> bool:
            parts = urlsplit(self.path)
            got = app.find_route(method, parts.path)
            if got is None:
                return False
            fn, template = got
            self._baler_sent = False
            self._baler_claims = None  # this request's caller, once require() has checked it (send_json)
            from baler.single import history

            history.WRITER.set(None)  # set by require(): no writer carries over on a kept-alive connection
            try:
                body_length(self)  # a malformed Content-Length is refused before any route, read a body or not
                asker = app.accounts.claims(self.headers.get("Authorization")) if (method, template) in access.REFUSED else None
                if asker and access.limited(access.scope(app, asker)):
                    # the install's plumbing, or code output no site filter reaches: not for a site-limited caller
                    self._baler_claims = asker
                    send_json(self, 403, {"error": access.REFUSED_MESSAGE})
                    return True
                from baler.single import write_guard

                with write_guard.caller(None):  # named by require/caller: every graph write is someone's
                    fn(self, app, parts.path, parse_qs(parts.query), None)
            except history.Refused as exc:
                self._fail(exc.status, {"error": str(exc)})
            except BadRequest as exc:
                self._fail(exc.status, {"error": str(exc)})
            except (ValueError, KeyError) as exc:
                self._fail(400, {"error": str(exc)})
            except Exception:  # noqa: BLE001 - a bug: a JSON 500 the caller can quote, never a dropped connection
                rid = secrets.token_hex(6)
                print(f"error {rid}: {method} {_redact(parts.path)}\n{traceback.format_exc()}", file=sys.stderr, flush=True)
                self._fail(500, {"error": f"something went wrong on the server (request {rid}); "
                                          "the server's log has the details", "request_id": rid}, {"X-Request-Id": rid})
            return True

        def _fail(self, status, payload, headers=None):
            if self._baler_sent:  # the route had started its answer: end the connection rather than garble it
                self.close_connection = True
                return
            send_json(self, status, payload, headers)  # the body was read in full (parse_request): the connection stays

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":
                self.send_response(302)
                self.send_header("Location", "/ui/")
                self.send_header("Content-Length", "0")  # HTTP/1.1: the client knows the body is empty
                self.end_headers()
                return
            if path in ("/api/docs", "/api/doc"):  # not a Haystack op: where people look for the API reference
                self.send_response(302)
                self.send_header("Location", "/docs/api")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path.startswith("/api/") or path == "/api":
                from baler.single import history

                history.WRITER.set(None)  # set by require(): no writer carries over on a kept-alive connection
                if self._api_write_refused(path):
                    return None
                # BALER_HEAVY_READS=N: at most N filter reads and navs at once, so they can't take
                # every thread (and, under the GIL, the whole core) from the small requests
                if _HEAVY is not None and (path.endswith(("/read", "/nav"))
                                           and (path.endswith("/nav") or "filter=" in self.path)):
                    with _HEAVY:
                        return super().do_GET()
                return super().do_GET()
            if not self._route("GET"):
                self._not_routed()

        def _api_write_refused(self, path: str) -> bool:
            """Haystack's writes (hisWrite, pointWrite, invokeAction) are an operator's or an admin's,
            as the same writes are through the UI's own routes; a viewer's token reads."""
            op = path.rsplit("/", 1)[-1]
            if op not in ha.WRITE_OPS or require(self, app, "operator") is not None:
                return False
            if op == "pointWrite" and getattr(app, "writes", None) is not None:  # in the write audit, with who and where
                from baler.single.writes import refused_at_the_door

                refused_at_the_door(app, self, "haystack:pointWrite", "operator")
            return True

        def do_POST(self):
            path = urlsplit(self.path).path
            if path.startswith("/api/"):
                if chunked(self):  # Haystack's handler would read it as no body at all
                    self._send_err(411, "send the body with a Content-Length: chunked request bodies aren't accepted")
                    return None
                from baler.single import history

                history.WRITER.set(None)
                if self._api_write_refused(path):
                    return None
                return super().do_POST()
            if not self._route("POST"):
                self._not_routed()

        def do_PATCH(self):
            if not self._route("PATCH"):
                self._not_routed()

        def do_DELETE(self):
            if not self._route("DELETE"):
                self._not_routed()

        def do_PUT(self):
            self._not_routed()

        def _not_routed(self):
            """A path no route of this method answers: 405 with Allow when another method does, else 404."""
            path = urlsplit(self.path).path
            if path.startswith(UNLISTED):  # asked for past Baler's list: answered as any unknown path, and audited
                self._baler_claims = app.accounts.claims(self.headers.get("Authorization"))
                _note_refusal(self, app)
            allowed = app.allowed(path)
            if not allowed:
                send_json(self, 404, {"error": "not found"})
                return
            body = json.dumps({"error": f"{self.command} isn't allowed here",
                               "allowed": allowed}).encode()
            self.send_response(405)
            self.send_header("Allow", ", ".join(allowed))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Closing(ThreadingHTTPServer):
        """shutdown() also closes the listening socket, once serve_forever has returned: an embedder
        (or a test) that stops the server with shutdown() alone otherwise keeps the socket open."""

        def shutdown(self):
            super().shutdown()
            self.server_close()

        def server_activate(self):
            super().server_activate()
            app.http_address = self.server_address  # what the Security and network page says is served

    workers = int(os.environ.get("BALER_WORKERS") or 0)
    if workers > 0:

        class PoolServer(Closing):
            """Connections served by a fixed pool of threads, not a thread each."""
            daemon_threads = True
            request_queue_size = 128

            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self.pool = ThreadPoolExecutor(workers, thread_name_prefix="http")

            def process_request(self, request, client_address):
                self.pool.submit(self.process_request_thread, request, client_address)

            def server_close(self):
                super().server_close()
                self.pool.shutdown(wait=False, cancel_futures=True)

        return PoolServer((host, port), Handler)

    class Server(Closing):
        daemon_threads = True
        request_queue_size = 128

    return Server((host, port), Handler)


def serve(data: str, host: str = "127.0.0.1", port: int = 8080, warm: bool = True, tls: str | None = None,
          tls_cert: str | None = None, tls_key: str | None = None, http_redirect: int | None = None) -> None:
    t0 = time.monotonic()
    app = App(data)
    from baler.single import calc_periods

    fixed = calc_periods.strays(app, apply=True)  # rules' periods stored beside their calcs' (before Dec 23)
    if fixed["applied"]:
        print(f"Calc periods: {fixed['rows']} stored by moved rules taken over by their calcs "
              f"({', '.join(r['rule'] + ' -> calc ' + str(r['calc']) for r in fixed['rules']) or 'none'}); "
              f"switched back on: {[c['calc'] for c in fixed['switched_off']]}", flush=True)
    if warm:
        hisquery.warm_caches()
    server = make_server(app, host, port)
    scheme, note = "http", ""
    if tls or tls_cert:
        from baler.single import tls as tls_mod

        if tls == "self-signed":
            tls_cert, tls_key = tls_mod.self_signed(app.data, tls_mod.default_names(host))
            note = f"\n  self-signed certificate {tls_cert}\n  SHA-256 fingerprint {tls_mod.fingerprint(tls_cert)}"
        tls_mod.wrap(server, tls_mod.Context(tls_cert, tls_key))
        scheme = "https"
        app.tls = {"cert": tls_cert, "key": tls_key}
        tls_mod.check(tls_cert, tls_key)  # at start, then every CHECK_EVERY_S (F2)

        def _tls_loop():
            while True:
                time.sleep(tls_mod.CHECK_EVERY_S)
                try:
                    tls_mod.check(tls_cert, tls_key)
                except Exception as exc:  # noqa: BLE001 - a bad file: said, and the server keeps serving
                    print(f"TLS: couldn't check the certificate ({exc})", flush=True)
        threading.Thread(target=_tls_loop, daemon=True, name="tls-check").start()
        if http_redirect:
            red = tls_mod.redirect_server(host, http_redirect, port)
            threading.Thread(target=red.serve_forever, daemon=True, name="http-redirect").start()
            note += f"\n  http://{host}:{http_redirect}/ redirects here"
    app.start_background()
    from baler.single import mqtt

    app.mqtt = mqtt.start(app)
    app.windrow.start()  # BACnet/Modbus through Windrow, when it's installed and an admin turned it on
    print(f"Baler single-node: {scheme}://{host}:{port}/ui/  (data {app.data}, ready in "
          f"{time.monotonic() - t0:.2f}s){note}", flush=True)
    from baler.single import write_guard

    write_guard.CTX.set(None)  # the start-up is done: a thread started from here on is no machine path of its own
    try:
        server.serve_forever()
    finally:
        app.windrow.stop()
        if app.mqtt is not None:
            app.mqtt.stop()
        app.close()
