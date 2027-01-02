"""
The Python console and saved functions for single-node Baler: type Python
in the browser against live data, get a grid (and a chart) back. The
scripting language a SkySpark user's Axon maps onto (examples:
docs-site/pages/single-node-scripting.mdx, each one a test).

    POST /script/run          {"code": "...", "format": "full|summary"}  -> result
    POST /script/axon         {"axon": "..."} -> {"python", "status": converted|partial|failed, "unmapped"}
    GET  /script/reference    every console function: what it does, an example, the Axon it replaces
    GET  /script/functions    saved functions
    POST /script/functions    {"name", "code", "doc"}  (code defines def <name>(...))
    DELETE /script/functions/<name>

Code runs in a worker process (baler.single.runner) under CPU, memory and
wall-clock limits, and reads/writes only through the data calls below,
which this process answers from the stores. Calcs, rules, jobs and dashboard
tiles run sandboxed (baler.single.sandbox: no secrets in the environment, an
empty directory of their own, no network); the console keeps the server's
environment. Running code in the console needs the code grant, as saving it does
(app.require_code): neither worker is a security boundary (see runner's docstring).
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import os
import pickle
import queue
import re
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from datetime import datetime, timezone

import numpy as np
import openhay as oh

from baler import haystack_api as ha
from baler import hisquery
from baler import hisquery as _hq  # record ids into filters: _hq.ref
from baler.single import history as hist
from baler.single import sandbox

WALL_S = float(os.environ.get("BALER_SCRIPT_WALL_S", "60"))
WARM_WORKERS = int(os.environ.get("BALER_SCRIPT_WORKERS", "2"))
MEM_MB = int(os.environ.get("BALER_SCRIPT_MEM_MB", "1024"))  # the worker's resident memory cap
# Scripts running at once (console and rules share it). Each worker may use
# MEM_MB, so this times MEM_MB bounds the console's memory: unbounded, a 100k
# soak with 48 clients had ~20 workers at once and the 4 GB container died.
CONCURRENCY = int(os.environ.get("BALER_SCRIPT_CONCURRENCY") or min(4, os.cpu_count() or 1))
QUEUE_S = float(os.environ.get("BALER_SCRIPT_QUEUE_S", "30"))  # how long a run waits for a free slot


def _rss_mb(pid: int) -> float:
    """A worker's resident memory: /proc on Linux, psutil elsewhere (macOS, Windows),
    where without it the watchdog would read 0 and never fire."""
    try:
        with open(f"/proc/{pid}/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:
        import psutil

        return psutil.Process(pid).memory_info().rss / 2**20
    except Exception:  # noqa: BLE001 - not installed, or the worker just exited
        return 0.0
_NAME = re.compile(r"^[a-z_][a-zA-Z0-9_]{0,63}$")


_RUN_MARKS = threading.local()  # the marks of the calc outputs a run has read (Console.run): {id: {notTrusted, retired}}


def _note_marks(marks: dict) -> None:
    seen = getattr(_RUN_MARKS, "seen", None)
    if seen is not None and marks:
        seen.update(marks)
        tile = getattr(_RUN_MARKS, "tile", None)
        if tile is not None:  # a dashboard program's tile (its __tile__(i) call): the marks are that tile's too
            _RUN_MARKS.tiles.setdefault(str(tile), {}).update(marks)


def _used(read: bool) -> None:
    """A dashboard tile read at least one point that was not left out (a mixed history, his_read): it has
    something to compute from. One that read only points left out shows no figure (dashboards.view)."""
    tile = getattr(_RUN_MARKS, "tile", None)
    if read and tile is not None and getattr(_RUN_MARKS, "used", None) is not None:
        _RUN_MARKS.used.add(str(tile))


def _plain(v):
    """openhay value -> JSON-able python for a DataFrame cell."""
    if v is oh.MARKER:
        return True
    if isinstance(v, oh.Ref):
        return v.id
    if isinstance(v, oh.Number):
        return v.val
    if isinstance(v, (str, bool, int, float)) or v is None:
        return v
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    return str(v)


class Worker:
    def __init__(self, sandboxed: bool = True):
        """A sandboxed worker (calcs, rules, jobs, tiles) gets the allowlisted environment and starts in an
        empty directory of its own, removed by kill(); a console worker keeps the server's environment."""
        self.sandboxed, self.sandbox, self.home = sandboxed, None, None
        args = [sys.executable, "-m", "baler.single.runner"]
        if sandboxed:
            self.home = tempfile.mkdtemp(prefix="baler-worker-")
            env, args = sandbox.worker_env(self.home), args + ["--sandbox"]
        else:
            env = dict(os.environ)
            env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        try:
            self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, env=env, cwd=self.home,
                                         start_new_session=True)  # its own process group: killed as one
        except BaseException:
            self._clean()
            raise

    def ready(self, timeout: float = 60) -> None:
        """The worker's first frame: ready, with what sandbox it got."""
        _kind, body = self.read(timeout)
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            self.sandbox = json.loads(body).get("sandbox")

    def read(self, timeout: float):
        """One frame, or TimeoutError (the caller kills the process, which
        ends the blocked read)."""
        box: list = []

        def rd():
            try:
                head = self.proc.stdout.read(5)
                if len(head) < 5:
                    box.append(None)
                    return
                n = struct.unpack(">I", head[1:])[0]
                box.append((head[:1], self.proc.stdout.read(n)))
            except Exception:  # noqa: BLE001
                box.append(None)

        t = threading.Thread(target=rd, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise TimeoutError
        if not box or box[0] is None:
            raise EOFError("worker exited")
        return box[0]

    def send(self, obj) -> None:
        body = pickle.dumps(obj, protocol=5)
        try:
            self.proc.stdin.write(b"J" + struct.pack(">I", len(body)) + body)
            self.proc.stdin.flush()
        except (BrokenPipeError, ConnectionResetError) as exc:  # the worker died (its memory cap): say so
            raise EOFError("worker exited") from exc

    def kill(self) -> None:
        with contextlib.suppress(Exception):
            os.killpg(self.proc.pid, signal.SIGKILL)  # the worker and anything it started
        with contextlib.suppress(Exception):
            self.proc.kill()
            self.proc.wait(2)
        self._clean()

    def _clean(self) -> None:
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)


# every console made in this process (a test's teardown closes the ones a test made: tests/conftest.py)
CONSOLES: weakref.WeakSet = weakref.WeakSet()


class Console:
    """Warm workers (one job each, then replaced) and the data calls. Two pools: sandboxed workers for the
    engine (calcs, rules, jobs, tiles), BALER_SCRIPT_WORKERS of them warm; console workers, one kept warm
    once the console is first used."""

    def __init__(self, app):
        self.app = app
        CONSOLES.add(self)
        self.pool: queue.Queue[Worker] = queue.Queue()  # sandboxed
        self.console_pool: queue.Queue[Worker] = queue.Queue()
        self._fill = threading.Lock()
        self.slots = threading.BoundedSemaphore(CONCURRENCY)
        self.closed = False
        self.sandbox: dict | None = None  # what the last sandboxed worker got (sandbox.enter)
        self._note = threading.Lock()
        self.probed = threading.Event()  # set once a sandboxed worker has reported its layers
        self._missing: list | None = None  # the layers missing at the last report (logged when it changes)
        threading.Thread(target=self._refill, daemon=True).start()

    def _refill(self, sandboxed: bool = True) -> None:
        pool, want = (self.pool, WARM_WORKERS) if sandboxed else (self.console_pool, min(1, WARM_WORKERS))
        with self._fill:
            while not self.closed and pool.qsize() < want:
                w = Worker(sandboxed)
                try:
                    w.ready(60)
                except (TimeoutError, EOFError):
                    w.kill()
                    return
                if sandboxed:
                    self._noted(w)
                pool.put(w)

    def close(self) -> None:
        """Stop the warm workers (App.close): without it each closed app left its warm worker processes running
        until garbage collection, and a test suite's closed apps piled up gigabytes of them."""
        self.closed = True
        with self._fill:  # a refill under way finishes first, then nothing is added
            for pool in (self.pool, self.console_pool):
                while True:
                    try:
                        pool.get_nowait().kill()
                    except queue.Empty:
                        break

    def _worker(self, sandboxed: bool = True) -> Worker:
        try:
            return (self.pool if sandboxed else self.console_pool).get_nowait()
        except queue.Empty:
            w = Worker(sandboxed)
            try:
                w.ready(60)
            except BaseException:
                w.kill()
                raise
            if sandboxed:
                self._noted(w)
            return w

    def _noted(self, w: Worker) -> None:
        """What sandbox a worker got (kept on the worker, which is what a run is judged against, and as the
        console's latest for the admin's report); the layers in the log whenever the set missing changes, and a
        warning, once, if the data directory is readable from it or a part of Landlock failed to set up."""
        got = dict(w.sandbox or {})
        root = sandbox.exposed_by(got, self.app.data) if getattr(self.app, "data", None) else None
        if root:
            got["data_dir_readable"] = root
        w.sandbox = got
        gone = sandbox.missing(got)
        with self._note:
            first, self.sandbox = self.sandbox is None, got
            changed, self._missing = gone != self._missing, gone
        self.probed.set()
        if changed:  # every layer, active or not and why: a missing layer is never silent
            print(sandbox.describe(got), file=sys.stderr, flush=True)
            if gone:
                try:
                    mode = policy(self.app)
                except Exception:  # noqa: BLE001 - a closed or half-made app: the line above still went out
                    mode = "refuse"
                then = ("code that non-admins start is refused" if mode == "refuse" else
                        "calc, rule, job and tile code runs anyway")
                print(f"warning: code confinement is missing {', '.join(gone)}: {then} (setting code_confinement "
                      f"= {mode})", file=sys.stderr, flush=True)
        if not first:
            return
        if root:
            print(f"warning: the data directory is under {root}, which calc, rule and job workers may read "
                  "(Landlock): move it out of the Python install and the code's path", file=sys.stderr)
        for k in ("landlock_error", "landlock_skipped"):
            if got.get(k):
                print(f"warning: script workers' Landlock: {got[k]}", file=sys.stderr)

    def confinement(self) -> dict:
        """What sandboxed workers get, for admins (GET /script/confinement): the policy, one line in plain words,
        each layer and which are missing."""
        got = self.sandbox
        out = {"policy": policy(self.app), "summary": sandbox.describe(got), "missing": sandbox.missing(got)}
        if got is not None:
            out["layers"] = sandbox.layers(got)
        return out

    def refusal(self, who: dict | None, got: dict | None = None, probed: bool | None = None) -> str | None:
        """Why code `who` started may not run, or None: the setting code_confinement is "refuse" and a layer is
        missing from `got` (the worker's report; by default the latest worker's). `who` None is the engine's own
        run (no request started it); an admin always runs. Never waits: before any worker has reported, refused
        at once."""
        if who is None or who.get("role") == "admin" or policy(self.app) != "refuse":
            return None
        if probed is None:
            probed, got = self.sandbox is not None, self.sandbox
        gone = sandbox.missing(got)
        if not gone:
            return None
        what = ", ".join(gone) if probed else "every layer (not probed yet: no worker has reported)"
        return (f"refused: code confinement is missing {what} on this node, and the setting code_confinement is "
                f"\"refuse\" (code from non-admins doesn't run until every layer is active; an admin can run it)")

    def functions(self) -> dict[str, str]:
        with self.app.pool.connection() as conn:
            return dict(conn.execute("SELECT name, code FROM functions").fetchall())

    def run(self, code: str, claims: dict | None, fmt: str = "full", wall_s: float = WALL_S,
            variables: dict | None = None, cpu_s: int | None = None, sandboxed: bool = True, offline: bool = False,
            deadline: float | None = None) -> dict:
        """Run `code` in a worker. Sandboxed unless the caller is the console (`sandboxed=False`).

        `offline` (the health and safety check's run of a candidate rule, round 7 review H-B/H-C): a sandboxed
        worker only, refused unless every confinement layer is active, whatever the policy and whoever started it
        (fails closed); no saved functions; and no data call answered (each is refused and listed in the result's
        "refused_calls"), so the code has no path to the stores. `deadline` (time.monotonic()): the run, its wait
        for a slot included, ends by then."""
        t0 = time.perf_counter()
        if offline and not sandboxed:
            return {"ok": False, "refused": True, "error": "an offline run is sandboxed only"}
        wait = QUEUE_S if deadline is None else max(0.0, min(QUEUE_S, deadline - time.monotonic()))
        slots = self.slots  # release the one acquired, even if it's swapped meanwhile
        if not slots.acquire(timeout=wait):
            return {"ok": False, "error": f"busy: {CONCURRENCY} scripts already running and none finished in "
                                          f"{wait:.0f}s (BALER_SCRIPT_CONCURRENCY)"}
        outer = (getattr(_RUN_MARKS, "seen", None), getattr(_RUN_MARKS, "tile", None), getattr(_RUN_MARKS, "tiles", None),
                 getattr(_RUN_MARKS, "names", None), getattr(_RUN_MARKS, "used", None))
        _RUN_MARKS.seen, _RUN_MARKS.tile, _RUN_MARKS.tiles, _RUN_MARKS.names, _RUN_MARKS.used = {}, None, {}, {}, set()
        try:
            if deadline is not None:
                wall_s = min(wall_s, deadline - time.monotonic())
                if wall_s <= 0:
                    return {"ok": False, "error": "TimeoutError: no time left before the run's deadline"}
            res = self._run(code, claims, fmt, wall_s, variables, cpu_s, sandboxed, offline)
        finally:
            slots.release()
            seen, tiles, used = _RUN_MARKS.seen, _RUN_MARKS.tiles, _RUN_MARKS.used
            _RUN_MARKS.seen, _RUN_MARKS.tile, _RUN_MARKS.tiles, _RUN_MARKS.names, _RUN_MARKS.used = outer
        if seen and isinstance(res, dict):  # the run read a calc output that is marked: its result says so
            res["marks"] = seen
            if tiles:
                res["tile_marks"] = tiles
                res["tile_used"] = sorted(used)  # the tiles that read at least one point not left out
        res["wall_seconds"] = round(time.perf_counter() - t0, 4)
        return res

    def _run(self, code, claims, fmt, wall_s, variables, cpu_s=None, sandboxed=True, offline=False) -> dict:
        w = self._worker(sandboxed)
        threading.Thread(target=self._refill, args=(sandboxed,), daemon=True).start()
        if offline:  # fails closed: every layer, as this worker reports them, or it doesn't start
            gone = sandbox.missing(w.sandbox)
            if gone:
                w.kill()
                return {"ok": False, "refused": True,
                        "error": f"code confinement incomplete (missing {', '.join(gone)})"}
        if sandboxed:
            # who started it: the caller given, else the request this thread is answering (STARTED_BY), else
            # the engine. Every run execs every saved function's top level, so any run counts as running code.
            # Judged against this worker's own report.
            why = self.refusal(claims if claims is not None else STARTED_BY.get(), w.sandbox, True)
            if why:
                w.kill()
                return {"ok": False, "error": why, "refused": True}
        deadline = time.monotonic() + wall_s
        over = threading.Event()
        done = threading.Event()
        refused: list[str] = []  # an offline run's data calls, each refused

        def watch():  # resident memory, the cap RLIMIT_DATA only approximates (Linux /proc)
            while not done.wait(0.05):
                if _rss_mb(w.proc.pid) > MEM_MB:
                    over.set()
                    w.kill()
                    return

        def said(res: dict) -> dict:
            if refused:
                res["refused_calls"] = refused
            return res

        threading.Thread(target=watch, daemon=True).start()
        try:
            w.send({"code": code, "format": fmt, "tz": ha._iana(ha.DEFAULT_TZ),
                    "functions": {} if offline else self.functions(), "vars": variables or {}, "cpu_s": cpu_s})
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                kind, body = w.read(left)
                if kind == b"R":
                    return said(json.loads(body))
                if kind == b"C":
                    if offline:
                        try:
                            refused.append(str(json.loads(body).get("op"))[:40])
                        except Exception:  # noqa: BLE001 - a malformed call is refused the same
                            refused.append("?")
                        reply = {"error": "PermissionError: no data calls here (the health and safety check runs "
                                          "on a synthetic site only)"}
                    elif TESTING.get() and _op(body) in WRITES:
                        reply = {"error": TEST_WRITES.format(op=_op(body))}
                    else:
                        try:
                            reply = self._call(json.loads(body), claims)
                        except Exception as exc:  # noqa: BLE001 - goes back to the script as an exception
                            reply = {"error": f"{type(exc).__name__}: {exc}"}
                    w.send(reply)
                else:
                    raise EOFError("bad frame")
        except TimeoutError:
            return said({"ok": False, "error": f"TimeoutError: stopped after {wall_s:.0f}s (BALER_SCRIPT_WALL_S)"})
        except EOFError:
            if over.is_set():
                return said({"ok": False, "error": f"MemoryError: the script went over its memory limit ({MEM_MB} MB resident)"})
            # its pipe closes a moment before the process can be reaped: poll() here often said None, and a run
            # stopped by its CPU limit was reported as a crash (#601)
            try:
                rc = w.proc.wait(2)
            except subprocess.TimeoutExpired:
                rc = None
            why = "CPU time limit" if rc in (-24, -9) else f"exit {rc}"
            return said({"ok": False, "error": f"the script's process ended ({why}); memory or CPU limit?"})
        finally:
            done.set()
            w.kill()

    def _points_tz(self, ids: list[str]) -> str:
        """The points' own timezone (IANA), as Axon's hisRead uses: the
        first point's `tz`, else the server's BALER_TZ."""
        recs = self.app.backend.read_ids([oh.Ref(i) for i in ids[:1]]) if ids else []
        tz = recs[0].get("tz") if recs and recs[0] else None
        return ha._iana(tz if isinstance(tz, str) else ha.DEFAULT_TZ)

    # ---- data calls, answered here from the stores
    def _call(self, req: dict, claims: dict | None):
        """One data call of a run, its graph writes the caller's (claims), or a job's (no caller: the engine's)."""
        from baler.single import write_guard

        with write_guard.caller(claims) if claims is not None else write_guard.machine("engine"):
            return Console._data_call(self, req, claims)

    def _data_call(self, req: dict, claims: dict | None):
        op = req.get("op")
        app = self.app
        if op == "tile":  # a dashboard program starts tile i: what it reads from here on is that tile's
            _RUN_MARKS.tile = int(req["i"])
            _RUN_MARKS.raw = bool(req.get("raw"))  # a KPI tile: its figures are the KPI views' own (dashboards)
            # a chart tile: a value its KPI refuses reads as inf, not NaN, so the tile can tell it from no data and
            # leave a gap where any member of a site is refused, as the KPI page has no figure (#412)
            _RUN_MARKS.gap = bool(req.get("gap"))
            return True
        if op == "read_all":
            rows = app.backend.read_filter(str(req["filter"]), int(req["limit"]) if req.get("limit") else None)
            if getattr(_RUN_MARKS, "tile", None) is not None and not getattr(_RUN_MARKS, "raw", False):
                # a dashboard tile reading KPI points' records (a table, a function): the KPI's own bound on their
                # current value, as on their history below (#412)
                from baler.single import kpis

                rows = [kpis.bounded_record(app, r) for r in rows]
            keys = ha.OUTPUT_MARKS
            _note_marks({str(r["id"].id): {k: r[k] for k in keys if isinstance(r.get(k), str)}
                         for r in rows if any(isinstance(r.get(k), str) for k in keys)})
            if getattr(_RUN_MARKS, "tile", None) is not None:
                # a dashboard tile: a point with a mixed history (calcs.shared, Baler#414) is in none of its rows,
                # series, sums or figures; its mark, noted above, says which point was left out and why (his_read too)
                rows = [r for r in rows if not isinstance(r.get("sharedBy"), str)]
                _used(bool(rows))
            return [{k: _plain(v) for k, v in r.items()} for r in rows]
        if op == "his_read":
            ids = [str(i) for i in req["ids"]][:5000]
            tz = req.get("tz") or self._points_tz(ids)
            start, end = req.get("start"), req.get("end")
            if end is None and not re.match(r"^\d{4}-\d{2}-\d{2}[T ]", start or ""):
                span = hisquery.resolve_span(start, datetime.now(timezone.utc), tz)
                a, b = span.start, span.end
            else:
                a = _parse_time(start, tz)
                b = _parse_time(end, tz) if end else datetime.now(timezone.utc)
            a_ms, b_ms = int(a.timestamp() * 1000), int(b.timestamp() * 1000)
            out = {}
            with app.pool.connection() as conn:
                for pid in ids:
                    ts, vals = hist.read_arrays(conn, ha.ref_to_uri(pid), a_ms, b_ms)
                    if not isinstance(vals, np.ndarray):
                        vals = np.array(vals, dtype=object)
                    out[pid] = (ts, vals)
                marks = hist.output_marks(conn, [ha.ref_to_uri(pid) for pid in ids])
            if getattr(_RUN_MARKS, "tile", None) is not None and not getattr(_RUN_MARKS, "raw", False):
                # a dashboard tile reading KPI points (a chart, a function): the KPI's own bound, here, so no tile
                # plots or prints a percentage the KPI views refuse (#412)
                from baler.single import kpis

                for pid in ids:
                    u = ha.ref_to_uri(pid)
                    vals, mark = kpis.bounded_read(app, u, out[pid][1],
                                                   refused=float("inf") if getattr(_RUN_MARKS, "gap", False) else None)
                    if mark:
                        out[pid] = (out[pid][0], vals)
                        marks.setdefault(u, {}).update({k: v for k, v in mark.items() if k not in marks.get(u, {})})
            if getattr(_RUN_MARKS, "tile", None) is not None:
                # a dashboard tile (a chart, a table, a function, and the reports and emails made from them): a mixed
                # history (calcs.shared, Baler#414) is in no series, sum or figure. Its values are left out here, the
                # one place a tile reads history, and its mark says which point and why
                for pid in ids:
                    if "sharedBy" in marks.get(ha.ref_to_uri(pid), {}):
                        out[pid] = (np.empty(0, np.int64), np.empty(0))
                _used(any("sharedBy" not in marks.get(ha.ref_to_uri(pid), {}) for pid in ids))
            _note_marks({ha.uri_to_ref(u): m for u, m in marks.items()})
            return {"series": out, "tz": tz}
        if op == "units":  # points' unit tags, for a script's convert() and the console's column headings
            ids = [str(i) for i in req["ids"]][:5000]
            try:
                recs = app.backend.read_ids([oh.Ref(i) for i in ids]) if ids else []
            except Exception:  # noqa: BLE001 - an id that isn't a record's: no units, the history as read
                return {}
            return {pid: r.get("unit") for pid, r in zip(ids, recs) if r and isinstance(r.get("unit"), str)}
        if op == "last_before":  # each point's last reading before a time: what a frame read can't see
            ms = int(float(req["t"]) * 1000)
            with app.pool.connection() as conn:
                out = {}
                for pid in [str(i) for i in req["ids"]][:5000]:
                    got = hist.value_before(conn, ha.ref_to_uri(pid), ms)
                    out[pid] = (list(got) if req.get("values") else got[0]) if got else None
                marks = hist.output_marks(conn, [ha.ref_to_uri(pid) for pid in out])
            if getattr(_RUN_MARKS, "tile", None) is not None:  # a mixed history in no tile's figure (his_read)
                out = {pid: None if "sharedBy" in marks.get(ha.ref_to_uri(pid), {}) else v for pid, v in out.items()}
                _used(any("sharedBy" not in marks.get(ha.ref_to_uri(pid), {}) for pid in out))
            _note_marks({ha.uri_to_ref(u): m for u, m in marks.items()})
            return out
        if op == "samples_before":  # each point's last n readings before a time: validity's history (round 7)
            ms, n = int(float(req["t"]) * 1000), max(0, min(int(req.get("n") or 1), 1000))
            with app.pool.connection() as conn:
                out = {pid: hist.samples_before(conn, ha.ref_to_uri(pid), ms, n)
                       for pid in [str(i) for i in req["ids"]][:5000]}
                marks = hist.output_marks(conn, [ha.ref_to_uri(pid) for pid in out])
            if getattr(_RUN_MARKS, "tile", None) is not None:  # a mixed history in no tile's figure (his_read)
                gone = {pid for pid in out if "sharedBy" in marks.get(ha.ref_to_uri(pid), {})}
                out = {pid: [] if pid in gone else v for pid, v in out.items()}
                _used(len(gone) < len(out))
                _note_marks({ha.uri_to_ref(u): m for u, m in marks.items() if "sharedBy" in m})
            return out
        if op == "his_write":
            uri = ha.ref_to_uri(str(req["id"]))
            if ha._kind_of(uri) != "point":
                raise ValueError(f"not a point: {req['id']}")
            from baler.single.calcs import written_by

            if written_by(uri):
                raise ValueError(f"{req['id']}: {written_by(uri)}")
            ts, values = req["ts"], req["values"]
            if len(ts) != len(values) or len(ts) > 5_000_000:
                raise ValueError("ts and values must be the same length (at most 5M)")
            rows = [(uri, v if isinstance(v, (int, float, bool)) or v is None else str(v),
                     datetime.fromtimestamp(t / 1000, timezone.utc), req.get("unit")) for t, v in zip(ts, values)]
            names = getattr(_RUN_MARKS, "names", None)
            got = (names or {}).get(uri)
            if got is not None and got.get("last") in got["by"]:  # an old point a suspected row is about
                got["by"][got["last"]]["rows"].extend(rows)
            with app.pool.connection() as conn:
                return hist.write_point_values(conn, rows, script=True)
        if op == "energy_inputs":  # a script's energy(): the Energy page's own program, run in the worker
            from baler.single import energy

            sites = [str(x) for x in req["sites"]] if req.get("sites") else None
            _resolved, v = energy.inputs(app, str(req.get("range") or "pastMonth"), sites)
            v.pop("_START"), v.pop("_END")
            return {"vars": v, "template": energy.TEMPLATE}
        if op == "calc_derive":  # derive()/kpi() with an expression: a tracked calc for one record, run now
            from baler.single import calc_engine, calcs

            owner = str(req["owner"])
            try:  # not a record id: the script's mistake, said so (review L13), not a server error
                owner_ref = _hq.ref(owner)
            except _hq.HisQueryError as exc:
                raise ValueError(str(exc)) from None
            rec = (app.backend.read_filter(f"id=={owner_ref}", 1) or [None])[0]
            if rec is None:
                raise ValueError(f"no record @{owner}")
            body = {**(req.get("extra") or {}), "name": str(req["name"]).strip(), "shape": req.get("shape") or "series",
                    "targets": f"id=={_hq.ref(owner)}", "expr": str(req["expr"]), "inputs": req.get("inputs") or {}}
            if req.get("unit"):
                body["unit"] = req["unit"]
            with app.pool.connection() as conn:
                same = [r[0] for r in conn.execute("SELECT id FROM calcs WHERE name = ?", (body["name"],)).fetchall()]
            same = [c for c in same if (calcs.get(app, c) or {}).get("definition", {}).get("targets") == body["targets"]]
            if same:
                body["id"] = same[0]
            try:
                from baler.single.edit import (
                    _who as who_is,  # a key by its name, never its id
                )

                saved = calcs.save(app, body, who_is(app, claims or {}) or "script")
            except calcs.CalcError as exc:
                raise ValueError(f"{body['name']}: {exc}") from None
            run = calc_engine.tick(app, only=saved["id"])
            err = next((x["error"] for x in run if x.get("error")), None)
            return {**saved, "point": ha.uri_to_ref(calcs.output_of(app, saved["id"], ha.ref_to_uri(owner))), "failed": err}
        if op == "derive_point":
            from baler.ingest import ingest_tags, link_point_to_equip

            name = str(req["name"]).strip()
            if not name:
                raise ValueError("derive needs a name")
            # the series' own zone, as a Haystack tz name (America/New_York -> New_York)
            tz = str(req.get("tz") or ha.DEFAULT_TZ)
            tags = {"dis": name, "point": True, "his": True, "derived": True, "kind": "Number",
                    "tz": "UTC" if tz in ("UTC", "Etc/UTC") else tz.split("/")[-1]}
            if req.get("unit"):
                tags["unit"] = str(req["unit"])
            from baler.single import edit

            marks = edit.command_tags(req.get("tags") or {})
            if marks:  # a derived point is no controller's: and the record editor's rule holds for code too
                raise ValueError(edit.command_refusal(", ".join(marks), f"derive {name!r}: ") + ", not from code")
            for k, v in (req.get("tags") or {}).items():
                if re.match(r"^[a-z][a-zA-Z0-9_]*$", k) and isinstance(v, (str, int, float, bool)):
                    tags[k] = v

            parent = req.get("equip") or req.get("site")  # a KPI can belong to a whole site
            owner = ha.ref_to_uri(str(parent)) if parent else None
            kpi = bool(tags.get("kpi"))
            if kpi and owner:
                from baler.single import kpis

                why = kpis.script_clash(app, name, owner)
                if why:
                    raise ValueError(why)
            topic = _legacy_topic(app, name, owner, kpi, tags) or snapshot_topic(app, name, owner, kpi)
            with edit.lock(app):  # the record lock, as every record write takes
                uri = ingest_tags(app.store, topic, tags)
                if owner:
                    from rdflib import URIRef

                    link_point_to_equip(app.store, uri, URIRef(owner))
            return ha.uri_to_ref(str(uri))
        raise ValueError(f"unknown call {op!r}")


def _legacy_topic(app, name: str, owner: str | None, kpi: bool, tags: dict) -> str | None:
    """Where a snapshot called `name` goes when the server before Baler#414 wrote it to a point whose record holds
    two names that both spell its id (calcs: suspected, or decided one series by an admin): that point, as before,
    while only one of its names is written into it since the upgrade (a rename keeps its history and figure, with
    the caution). A run that writes a second of them is certain: two series into one history (Gas A/B, Gas A-B),
    noted mixed at once (calcs.note_written), whichever runs wrote them. Each name then has its own point, and this
    run's values written under the others into the old point are written again into theirs: none of them is left
    only in the mixed one (values written there by earlier runs are in no total, and the mixed note says so)."""
    from baler.single import calcs

    old = "urn:point:" + _old_topic(name, owner, kpi)
    st = calcs.state(app)
    row = st["suspected"].get(old) or st["decided"].get(old)
    if row is None or name not in calcs.names_of(app, old):
        return None  # no such point: snapshot_topic's own rule
    if not calcs.note_written(app, old, name):
        names = getattr(_RUN_MARKS, "names", None)
        if names is not None:
            got = names.setdefault(old, {"last": None, "by": {}})
            got["last"] = name
            got["by"].setdefault(name, {"tags": dict(tags), "owner": owner, "kpi": kpi, "rows": []})
        return old[len("urn:point:"):]
    names = getattr(_RUN_MARKS, "names", None) or {}
    got = names.pop(old, None) or {"by": {}}
    for other, w in got["by"].items():
        if other == name or not w["rows"]:
            continue
        _rehome(app, other, w)
    return snapshot_topic(app, name, owner, kpi)


def _rehome(app, name: str, w: dict) -> None:
    """This run's values for `name`, written into an old point found mixed later in the run: into `name`'s own."""
    from baler.ingest import ingest_tags, link_point_to_equip
    from baler.single import edit

    topic = snapshot_topic(app, name, w["owner"], w["kpi"])
    with edit.lock(app):
        uri = ingest_tags(app.store, topic, w["tags"])
        if w["owner"]:
            from rdflib import URIRef

            link_point_to_equip(app.store, uri, URIRef(w["owner"]))
    # the run's own values, moved: written as the run's (its starter's writer), else as this script snapshot's
    with app.pool.connection() as conn, hist.own(f"script snapshot {name}"):
        hist.write_point_values(conn, [(str(uri), *r[1:]) for r in w["rows"]], script=True)


def _old_topic(name: str, owner: str | None, kpi: bool) -> str:
    """The point (topic) the server before Baler#414 wrote a snapshot called `name` to: one per name, or for a KPI
    of a record, per name and the last part of the record's id."""
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-").lower()[:80]
    if kpi and owner:
        slug = f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', owner.split(':')[-1]).strip('-').lower()[:60]}/{slug}"
    return f"derived/{slug}"


def snapshot_topic(app, name: str, owner: str | None, kpi: bool = False) -> str:
    """The point (its topic, past urn:point:) a snapshot called `name` is written to for `owner` (a record's URI,
    or None): one per owner, name and kind (a KPI's, or not: an equip's snapshot Load in kW and its KPI Load in kWh
    are two points). Baler#322: it was one per name, or per name and the last part of the owner's id, so two
    equips, or two sites of one id from two sources, wrote one history.

    The point that already is it stays it, whatever id it was first given: a derived point of that name and kind
    whose only owner this is (none, for no owner). So an install's snapshots keep their points and history. One
    known to hold a mixed history (calcs.mixed: two owners wrote it; still so if one of them is gone since) is
    nobody's: nothing more is written into it, and each owner gets its own from here on. Two of that name and
    kind with this one owner (a point renamed to another's name) are refused, never the first taken: the error
    names both. A new one is named by the owner's whole id and the name; another name that spells the same (Fan
    A/B, Fan A-B), the other kind, or an old point of that id, sets it apart by a hash."""
    import hashlib

    from baler import record_edit
    from baler.single import calcs

    mine = [owner] if owner else []
    held = calcs.shared(app)
    found = [ha.ref_to_uri(p["id"].id) for p in app.backend.read_filter(
        "derived and point and dis==" + json.dumps(name), None) if (p.get("kpi") is not None) == kpi]
    found = sorted(u for u in found if u.startswith("urn:point:") and u not in held and calcs.point_owners(app, u) == mine)
    if len(found) > 1:  # after a rename: which one is meant can't be told, and the first is never taken
        who = "@" + ha.uri_to_ref(owner) if owner else "no record"
        raise ValueError(f"{len(found)} {'KPI ' if kpi else ''}points named {name!r} belong to {who}: "
                         f"{' and '.join('@' + ha.uri_to_ref(u) for u in found)}. Which one this snapshot is can't "
                         "be told: rename all but one of them, or write this one under another name")
    if found:
        return found[0][len("urn:point:"):]
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-").lower()[:80]
    topic = f"derived/{owner.split(':', 1)[-1]}/{slug}" if owner else f"derived/{slug}"
    if record_edit.exists(app.store, "urn:point:" + topic):
        topic += "-" + hashlib.sha1(f"{name}\0{'kpi' if kpi else ''}".encode()).hexdigest()[:10]
        if record_edit.exists(app.store, "urn:point:" + topic):  # and that one too (it was mixed, or renamed)
            n = 2
            while record_edit.exists(app.store, f"urn:point:{topic}-{n}"):
                n += 1
            topic = f"{topic}-{n}"
    return topic


# Who started the run this thread is about to make: set by baler.single.app for each request (ANONYMOUS until
# `require` verifies a caller), unset (None) on the engine's own threads (scheduler, calc engine, jobs).
# A new thread starts with an empty context here (so a request's caller doesn't follow work it hands to a thread);
# on free-threaded 3.14 with -X thread_inherit_context=1 threads copy the starter's context, and would carry it.
STARTED_BY: contextvars.ContextVar = contextvars.ContextVar("baler_started_by", default=None)
ANONYMOUS = {"role": None, "anonymous": True}


# A test of code (a rule over history, Test now, the Calculations form's Test) writes nothing (#611): inside
# `testing()`, every data call that writes (WRITES) is refused, whatever names the code (or a saved function) has
TESTING: contextvars.ContextVar = contextvars.ContextVar("baler_testing", default=False)
WRITES = frozenset({"his_write", "calc_derive", "derive_point"})
TEST_WRITES = "PermissionError: a test writes nothing ({op} refused); save it, and its runs write"


def _op(body: bytes) -> str:
    """A data call's op, "?" for one that can't be read (refused or failed the same as any)."""
    try:
        return str(json.loads(body).get("op"))
    except Exception:  # noqa: BLE001
        return "?"


@contextlib.contextmanager
def testing():
    token = TESTING.set(True)
    try:
        yield
    finally:
        TESTING.reset(token)


@contextlib.contextmanager
def as_engine():
    """Runs made inside are the engine's (STARTED_BY None), whatever request this thread is answering: work the
    engine would do anyway (a calc recomputed after a tag change), not code the requester chose to run."""
    token = STARTED_BY.set(None)
    try:
        yield
    finally:
        STARTED_BY.reset(token)


def policy(app) -> str:
    """The setting code_confinement (baler.single.site_settings): what to do when a confinement layer is missing.
    "warn" (the default) runs code and logs it; anything else, "refuse" included, refuses code non-admins start
    (fails closed)."""
    from baler.single import site_settings

    return "warn" if site_settings.get(app, "code_confinement") == "warn" else "refuse"


def _parse_time(text: str, tz: str) -> datetime:
    from zoneinfo import ZoneInfo

    dt = datetime.fromisoformat(str(text).replace(" ", "T"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    return dt


def register(app) -> None:
    from baler.single.accounts import client_ip
    from baler.single.app import _actor, json_body, require, require_code, send_json

    app.console = Console(app)

    @app.route("POST", "/script/run")
    def run(h, app, path, query, body):
        claims = require_code(h, app)  # it runs any code, so it needs what saving code needs (#611)
        if not claims:
            return
        req = json_body(h)
        code = req.get("code")
        if not isinstance(code, str) or not code.strip():
            send_json(h, 400, {"error": "send {\"code\": \"...\"}"})
            return
        # in the audit before it runs, so a run that hangs or ends the server is there too. Its length and hash, not its
        # text: code can hold a password or a token (#599)
        app.accounts.throttle.audit_repeats("Console run", _actor(app, claims), client_ip(h),
                                            f"{len(code)} characters, SHA-256 {hashlib.sha256(code.encode()).hexdigest()[:16]}")
        from baler.single.axon_help import console_code

        # a line of Axon runs as its Python translation, through the same run as typed code (and says so)
        try:
            code, axon = console_code(code)
        except Exception:  # noqa: BLE001 - the translator's own failure: run the code as typed
            axon = None
        res = app.console.run(code, claims, req.get("format", "full"), sandboxed=False)
        if axon and (axon["ran"] or not res.get("ok")):
            res["axon"] = axon
            if not axon["ran"]:
                res.setdefault("notes", []).append(
                    ("This looks like Axon. Its Python may do more than read (a write, or something that can't be told "
                     "apart from one), so it wasn't run: check it, then run it:\n" if axon.get("writes") else
                     "This looks like Axon. A draft in console Python (finish what's marked # AXON):\n")
                    + axon["python"])
        send_json(h, 200, res)

    @app.route("GET", "/script/reference")
    def reference(h, app, path, query, body):
        """Every name console code sees, with what it does, an example and the Axon it replaces
        (baler.single.console_ref)."""
        if require(h, app, "admin"):
            from baler.single import code_places
            from baler.single.console_ref import REFERENCE, RULE_REFERENCE

            # #504: where each name works, from the table the runtime is checked against (code_places); the
            # functions only a rule's code has come after the console's (#571)
            send_json(h, 200, [{**e, "where": code_places.where(e["name"]),
                                **({"not_there": code_places.NOT_THERE[e["name"]]} if e["name"] in code_places.NOT_THERE
                                   else {})} for e in [*REFERENCE, *RULE_REFERENCE]])

    @app.route("GET", "/script/confinement")
    def confinement(h, app, path, query, body):
        """Which layers confine calc, rule, job and tile code here, each with why not, and the setting (admins;
        /health says only complete or incomplete)."""
        if require(h, app, "admin"):
            send_json(h, 200, app.console.confinement())

    @app.route("POST", "/script/axon")
    def axon(h, app, path, query, body):
        """Axon -> console Python (baler.single.axon_help): converts, never runs."""
        if not require(h, app, "admin"):
            return
        src = json_body(h).get("axon")
        if not isinstance(src, str) or not src.strip():
            send_json(h, 400, {"error": "send {\"axon\": \"...\"}"})
            return
        from baler.single.axon_help import to_python

        send_json(h, 200, to_python(src))

    @app.route("GET", "/script/functions")
    def list_fns(h, app, path, query, body):
        if require(h, app):
            with app.pool.connection() as conn:
                rows = conn.execute("SELECT name, code, doc, updated_at, updated_by FROM functions ORDER BY name")
                send_json(h, 200, [dict(zip(("name", "code", "doc", "updated_at", "updated_by"), r)) for r in rows])

    @app.route("POST", "/script/functions")
    def save_fn(h, app, path, query, body):
        claims = require_code(h, app)  # a saved function is code: admin and the code grant
        if not claims:
            return
        req = json_body(h)
        name, code = str(req.get("name", "")), str(req.get("code", ""))
        if not _NAME.match(name):
            send_json(h, 400, {"error": "name: a Python identifier starting lower-case"})
            return
        try:
            compile(code, f"<function {name}>", "exec")
        except SyntaxError as exc:
            send_json(h, 400, {"error": f"SyntaxError: {exc}"})
            return
        if not re.search(rf"^def {re.escape(name)}\s*\(", code, re.MULTILINE):
            send_json(h, 400, {"error": f"the code must define `def {name}(...)`"})
            return
        with app.pool.connection() as conn:
            from baler.single.edit import (
                _who as who_is,  # a key by its name, never its id
            )
            conn.execute("INSERT OR REPLACE INTO functions (name, code, doc, updated_at, updated_by) VALUES (?,?,?,?,?)",
                         (name, code, req.get("doc"), time.time(), who_is(app, claims) or claims.get("sub")))
        send_json(h, 200, {"ok": True, "name": name})

    @app.route("DELETE", "/script/functions/", "/script/functions/{id}")
    def del_fn(h, app, path, query, body):
        if require(h, app, "admin"):
            name = path.rsplit("/", 1)[1]
            with app.pool.connection() as conn:
                conn.execute("DELETE FROM functions WHERE name = ?", (name,))
            send_json(h, 200, {"ok": True})
