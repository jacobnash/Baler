"""
The worker process that runs console code, calcs, rules and jobs for single-node Baler
(baler.single.script starts it: `python -m baler.single.runner [--sandbox]`).

Every worker is a separate OS process in its own process group, with a data-size cap (RLIMIT_DATA) and
the server's resident-memory watchdog, a CPU-seconds cap (RLIMIT_CPU, no SIGXCPU handler: the kernel ends
it), no core dumps, a wall-clock kill of the whole group from the server, no starting processes (an audit
hook refuses fork, exec, spawn and subprocess once the job starts), and no handle on any store: every read
and write goes back to the server over a pipe and is checked there.

Calcs, rules, jobs and dashboard tiles run in a sandboxed worker (--sandbox, baler.single.sandbox): an
allowlisted environment, its own empty temporary directory, a network namespace and Landlock where the
kernel allows them, and a hook that also refuses sockets and ctypes. The console's workers keep the
server's environment and the network, for an admin exploring data. Neither is a security boundary: the
worker runs as the server's user (todo/codedoors-item8.md says what each attempt does), which is why the
console and saving rules and calcs need the code grant, and running a saved one an admin.

Protocol on stdin/stdout, frames of 1 type byte + 4-byte length + body:
  server -> worker  b"J" pickle  (a job, or a reply to a data call; the
                                  server is the trusted side, so pickle)
  worker -> server  b"C" JSON    a data call {"op": ..., ...}
                    b"R" JSON    the result (the first, before any job: ready, and the sandbox it got)
The server never unpickles anything this process sends.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import math
import os
import pickle
import re
import struct
import sys
import sysconfig
import time
import traceback
from contextlib import redirect_stdout

from baler.single import console_ref, sandbox

try:
    import resource  # POSIX: the job's CPU and data limits
except ImportError:  # Windows: the parent's wall clock and RSS watchdog are the limits
    resource = None

_IN = sys.stdin.buffer
_OUT = sys.stdout.buffer


def _read_frame():
    head = _IN.read(5)
    if len(head) < 5:
        raise SystemExit(0)
    kind, n = head[:1], struct.unpack(">I", head[1:])[0]
    return kind, _IN.read(n)


def _write(kind: bytes, payload: bytes) -> None:
    _OUT.write(kind + struct.pack(">I", len(payload)) + payload)
    _OUT.flush()


def _call(op: str, **kw):
    _write(b"C", json.dumps({"op": op, **kw}, default=str).encode())
    _kind, body = _read_frame()
    reply = pickle.loads(body)
    if isinstance(reply, dict) and "error" in reply:
        raise RuntimeError(reply["error"])
    return reply


# ------------------------------------------------------------------ the API user code sees

def _id(x):
    return x["id"] if isinstance(x, dict) else (x.get("id") if hasattr(x, "get") else x)


# what a run should tell the person beside its result (a filter that can't match, the last line an assignment, ...)
_NOTES: list[str] = []


def _note(text: str) -> None:
    if text not in _NOTES:
        _NOTES.append(text)


_STRINGS = re.compile(r'"(?:[^"\\]|\\.)*"' + r"|'(?:[^'\\]|\\.)*'")  # double- or single-quoted
_BOOL_EQ = re.compile(r"(?<![\w.>-])((?:[A-Za-z_]\w*->)*[A-Za-z_]\w*)\s*==\s*(true|false)\b")


def _marker_check(filter: str, matched: int) -> None:
    """`ahu == false` matches no record: a marker has no true/false value. Said when such a filter matched nothing
    and the tag is never a Bool (true or false) on any record (then the comparison is right as written)."""
    if matched:
        return
    text = _STRINGS.sub('""', str(filter))
    for tag, val in dict.fromkeys(_BOOL_EQ.findall(text)):
        try:
            if _call("read_all", filter=f"{tag} == true or {tag} == false", limit=1):
                continue  # a Bool tag somewhere: the comparison can match, it just didn't
        except Exception:  # noqa: BLE001, S112 - no telling: say nothing rather than something wrong
            continue
        fix = tag if val == "true" else f"not {tag}"
        _note(f"`{tag} == {val}` matched nothing: {tag} is never true or false on any record (a marker tag has "
              f"no true/false value), so comparing it never matches. Write `{fix}` instead.")


class _Api:
    """Everything here is also in the docs (docs-site single-node-scripting)."""

    def __init__(self, tz: str):
        import numpy as np
        import pandas as pd

        self.np, self.pd, self.tz = np, pd, tz

    def held(self, cond, minutes):
        """True where `cond` (a Series or DataFrame of true/false on a time index) has been true without a break
        for at least `minutes`; unknown counts as false. The frame rules' held (alarms.FRAME_HELPERS), here for
        every place code runs (#504: code_places)."""
        pd, np = self.pd, self.np
        one = isinstance(cond, pd.Series)
        c = (cond.to_frame() if one else cond).fillna(False).astype(bool)
        if len(c.index) and len(c.columns):
            v = c.values
            tt = np.array([x.timestamp() for x in c.index])
            prev = np.vstack([np.zeros((1, v.shape[1]), bool), v[:-1]])
            began = pd.DataFrame(np.where(v & ~prev, tt[:, None], np.nan), index=c.index,
                                 columns=c.columns).ffill().values
            c = pd.DataFrame(v & ((tt[:, None] - began) >= minutes * 60), index=c.index, columns=c.columns)
        return c.iloc[:, 0] if one else c

    def read_all(self, filter: str):
        """Records matching a Haystack filter, as a DataFrame (one row each,
        `id` and `dis` first, markers as True, refs as their id)."""
        recs = _call("read_all", filter=filter)
        _marker_check(filter, len(recs))
        # no match is an empty frame that still has id and dis, so `his_read(read_all(...))` and
        # `df["id"]` work for a site that has none of a kind of point
        df = self.pd.DataFrame(recs) if recs else self.pd.DataFrame(columns=["id", "dis"])
        if len(df):
            first = [c for c in ("id", "dis") if c in df.columns]
            df = df[first + sorted(c for c in df.columns if c not in first)]
        return df

    def read(self, filter: str):
        """The first record matching the filter, as a dict (None if none)."""
        recs = _call("read_all", filter=filter, limit=1)
        _marker_check(filter, len(recs))
        return recs[0] if recs else None

    def _ids(self, points):
        pd = self.pd
        if isinstance(points, pd.DataFrame):
            return list(points["id"]), list(points["dis"]) if "dis" in points else None
        if isinstance(points, dict):
            return [points["id"]], [points.get("dis")]
        if isinstance(points, str):
            return [points], None
        return [p["id"] if isinstance(p, dict) else p for p in points], None

    def last_before(self, points, t) -> dict:
        """Each point's last reading before `t` (a Timestamp or epoch seconds), as a UTC Timestamp, or None."""
        pd = self.pd
        ids = [str(_id(p)) for p in (points if isinstance(points, (list, tuple)) else [points])]
        sec = pd.Timestamp(t).timestamp() if not isinstance(t, (int, float)) else float(t)
        got = _call("last_before", ids=ids, t=sec)
        return {k: (pd.Timestamp(v, unit="ms", tz="UTC") if v is not None else None) for k, v in got.items()}

    def value_before(self, points, t) -> dict:
        """Each point's last reading before `t`, as (UTC Timestamp, value), or None."""
        pd = self.pd
        ids = [str(_id(p)) for p in (points if isinstance(points, (list, tuple)) else [points])]
        sec = pd.Timestamp(t).timestamp() if not isinstance(t, (int, float)) else float(t)
        got = _call("last_before", ids=ids, t=sec, values=True)
        return {k: ((pd.Timestamp(v[0], unit="ms", tz="UTC"), v[1]) if v is not None else None) for k, v in got.items()}

    def samples_before(self, points, t, n: int) -> dict:
        """Each point's last `n` readings (not null) before `t`, oldest first: {id: [(epoch ms, value)]}, however
        long ago (an index seek): what a rule's validity measures a point's usual gap from."""
        pd = self.pd
        ids = [str(_id(p)) for p in (points if isinstance(points, (list, tuple)) else [points])]
        sec = pd.Timestamp(t).timestamp() if not isinstance(t, (int, float)) else float(t)
        return _call("samples_before", ids=ids, t=sec, n=int(n))

    def his_read(self, points, start, end=None, tz: str | None = None):
        """History of one or many points as a wide DataFrame: a row per
        timestamp (tz-aware index), a column per point (named by `dis` when
        that's unique, else by id). `start` is a date ("2026-06-01"), a span
        word ("today", "lastWeek", "2026-06", "2026-06-01..2026-06-07") or a
        datetime; `end` (exclusive) only with a date or datetime start."""
        pd, np = self.pd, self.np
        ids, names = self._ids(points)
        if not ids:
            return pd.DataFrame()
        got = _call("his_read", ids=ids, start=str(start), end=None if end is None else str(end), tz=tz)
        zone = got["tz"]
        cols = {}
        labels = names if names and len(set(names)) == len(names) and all(names) else ids
        for label, pid in zip(labels, ids):
            ts, vals = got["series"].get(pid, (np.empty(0, np.int64), np.empty(0)))
            idx = pd.to_datetime(ts, unit="ms", utc=True).tz_convert(zone)
            cols[label] = pd.Series(vals, index=idx)
        if not cols:
            return pd.DataFrame()
        df = pd.DataFrame(cols)
        self._known_frame(df, {label: pid for label, pid in zip(labels, ids)})
        return df

    # ---- units of history as read: which points a frame's columns are, and so their unit tags. A column is known
    # only while its values are still the ones read (or converted): a frame changed by arithmetic, a diff, a count
    # or a sum no longer matches, and convert() then needs to be told its unit.
    _KEEP = 200
    _ROWS = 4_000_000

    def _rows_hash(self, col):
        """One hash per row of a column (its index and value together), sorted: what the column held when read."""
        return self.np.sort(self.pd.util.hash_pandas_object(col, index=True).to_numpy())

    def _known_frame(self, obj, pids: dict | None = None, units: dict | None = None) -> None:
        """Remember what each column of `obj` holds now (a snapshot by hash, not the live frame: changing the frame
        in place, a column assigned, or the labels renamed, then no longer matches) and its point or unit."""
        if not getattr(self, "units_known", True):  # a rule's frame: it converts its reads itself (alarms._FRAME)
            return
        pd = self.pd
        frame = obj.to_frame(obj.name) if isinstance(obj, pd.Series) else obj
        pids, units = pids or {}, units or {}
        snap = {}
        for c in frame.columns:
            if (c in pids or c in units) and isinstance(frame[c], pd.Series):
                with contextlib.suppress(Exception):  # a column that won't hash: not known
                    snap[c] = (self._rows_hash(frame[c]), pids.get(c), units.get(c))
        if not hasattr(self, "_known"):
            self._known = []
        self._known = (self._known + [snap])[-self._KEEP:]
        # at most _ROWS row hashes kept (8 bytes each): the oldest snapshots go first
        while len(self._known) > 1 and sum(len(h) for k in self._known for h, _p, _u in k.values()) > self._ROWS:
            self._known.pop(0)

    def _units_of(self, obj) -> dict:
        """{column (or the Series' name): unit} for the columns of `obj` whose label and values (every row, index and
        value) are still ones read or converted under that label."""
        pd, np = self.pd, self.np
        frame = obj.to_frame(obj.name) if isinstance(obj, pd.Series) else obj
        if not isinstance(frame, pd.DataFrame) or not getattr(self, "_known", None):
            return {}
        out, ask = {}, {}
        for c in frame.columns:
            if not isinstance(frame[c], pd.Series):  # a duplicated label: not known
                continue
            try:
                rows = self._rows_hash(frame[c])
            except Exception:  # noqa: BLE001, S112 - a column that cannot be hashed is not known
                continue
            for snap in reversed(self._known):
                got = snap.get(c)
                if got is None or not len(rows) or not np.isin(rows, got[0], assume_unique=False).all():
                    continue
                if got[2]:
                    out[c] = got[2]
                elif got[1]:
                    ask[c] = got[1]
                break
        if ask:
            got = _call("units", ids=list(dict.fromkeys(ask.values())))
            out.update({c: got.get(pid) for c, pid in ask.items()})
        return {c: u for c, u in out.items() if u}

    def convert(self, x, to: str, frm: str | None = None):
        """Values in another unit, read-time only (nothing stored changes): a DataFrame or Series from his_read
        (it knows each column's unit), or a number, list or array with `frm` its unit. Units by any name or
        symbol of the unit database (baler.single.units): degF, °C, kW, BTU/h, ...
            convert(his_read(read_all('zone and air and temp and sensor'), 'today'), 'degC')
            convert(72, 'degC', 'degF')"""
        from baler.single import units as U

        pd, np = self.pd, self.np
        if U.unit(to) is None:
            raise ValueError(f"convert: unknown unit {to!r} (units are named as in the unit database: degF, "
                             "°C, kW, kWh, BTU/h, ...)")
        tgt = U.name(to)

        def factor(src, what):
            if not src:
                raise ValueError(f"convert: {what} has no unit, so it can't be converted: give its unit, "
                                 f"convert(x, {to!r}, frm='degF')")
            try:
                return U.factor(src, to)
            except U.UnitError as exc:
                raise ValueError(f"convert: {what} is in {src}, which doesn't convert to {tgt}: {exc}") from None

        def source(known, what):
            """The unit to convert from: the one read with the history, else frm; both and different: refused."""
            if known and frm and U.name(frm) != U.name(known):
                raise ValueError(f"convert: {what} is in {known} (its point's unit), not {frm}")
            return known or frm

        if isinstance(x, (pd.DataFrame, pd.Series)):
            known = self._units_of(x)
        if isinstance(x, pd.DataFrame):
            out = x.copy()
            for c in x.columns:
                s, o = factor(source(known.get(c), f"column {c!r}"), f"column {c!r}")
                out[c] = pd.to_numeric(x[c], errors="raise").astype(float) * s + o
            self._known_frame(out, units={c: tgt for c in out.columns})
            return out
        if isinstance(x, pd.Series):
            what = f"series {x.name!r}" if x.name is not None else "the series"
            s, o = factor(source(known.get(x.name), what), what)
            out = pd.to_numeric(x, errors="raise").astype(float) * s + o
            self._known_frame(out, units={x.name: tgt})
            return out
        if isinstance(x, (int, float, np.integer, np.floating)) and not isinstance(x, (bool, np.bool_)):
            s, o = factor(frm, "the number")
            return float(x) * s + o
        if isinstance(x, (list, tuple, np.ndarray)):
            s, o = factor(frm, "the values")
            return np.asarray(x, dtype=float) * s + o
        raise TypeError(f"convert: a DataFrame, Series, number or list, not {type(x).__name__}")

    def help(self, x=None) -> str:
        """The console's functions, or one of them (help(his_read), help('hisRead')), as text. Anything else gets
        Python's own documentation, as text (never the interactive help, which would wait for input)."""
        import inspect
        import pydoc

        R = console_ref
        if x is None:
            return R.overview()
        if isinstance(x, str):
            e = R.find(x)
            return R.entry_text(e) if e else f"{x!r} isn't a console function or its Axon name. help() lists them."
        e = None
        rule_fn = getattr(x, "__name__", None) in {r["name"] for r in R.RULE_REFERENCE} and callable(x) \
            and not hasattr(x, "__self__")  # a rule's own function (help(sib) inside a rule's code)
        if rule_fn or (getattr(x, "__self__", None) is self and getattr(x, "__name__", None) in R.BY_NAME):
            e = R.BY_NAME[x.__name__]
        elif x is self.pd or x is self.np or x is getattr(self, "fn", None):
            e = R.BY_NAME["pd" if x is self.pd else "np" if x is self.np else "fn"]
        if e is not None:
            doc = inspect.getdoc(x) if e["name"] not in ("pd", "np", "fn") else None
            return R.entry_text(e) + (f"\n\n{doc}" if doc else "")
        try:
            return pydoc.render_doc(x, renderer=pydoc.plaintext)[:20000]
        except Exception as exc:  # noqa: BLE001 - help on something pydoc can't document
            return f"no help for {x!r}: {exc}"

    def rollup(self, df, interval: str = "1h", fold: str = "mean"):
        """Axon's hisRollup: `rollup(df, "1h", "mean")` (fold: mean, min,
        max, sum, count, first, last)."""
        out = df.resample(interval.replace("min", "min").replace("day", "D")).agg(fold)
        if fold in ("mean", "min", "max", "first", "last"):  # still in the unit read: a count or sum isn't
            known = self._units_of(df)
            if known:
                self._known_frame(out, units=known)
        return out

    def his_write(self, point, series, unit: str | None = None):
        """Write a Series (or a 1-column DataFrame) into an existing point's
        history. Returns rows written."""
        pd = self.pd
        if isinstance(series, pd.DataFrame):
            series = series.iloc[:, 0]
        pid = point["id"] if isinstance(point, dict) else point
        series = series.dropna()
        ts = (series.index.tz_convert("UTC") if series.index.tz is not None else series.index.tz_localize("UTC"))
        values = [None if (isinstance(v, float) and math.isnan(v)) else (bool(v) if isinstance(v, (bool, self.np.bool_))
                  else float(v)) for v in series.tolist()]
        return _call("his_write", id=pid, ts=[int(t.value // 1_000_000) for t in ts], values=values, unit=unit)

    def degree_days(self, temps, base: float | None = None, kind: str = "heating", unit: str | None = None,
                    country: str | None = None):
        """Daily heating or cooling degree days from a temperature Series: `degree_days(oat, base=65,
        kind="cooling")`, or `degree_days(oat, country="GB", unit="°C")` for that jurisdiction's base
        (weather.DD_BASES; no default: it was 18 °C, a guess) (baler.single.weather)."""
        from baler.single.weather import degree_days

        if isinstance(temps, self.pd.DataFrame):
            temps = temps.iloc[:, 0]
        return degree_days(temps, base, kind, unit, country)

    def derive(self, name: str, series, unit: str | None = None, equip=None, tags: dict | None = None, site=None,
               inputs: dict | None = None, **calc):
        """A point called `name` computed for `equip` (or `site`).
        With an expression and its inputs it is a calc: it follows its inputs (a late reading recomputes what
        it reaches), and saving it again with the same definition changes nothing, so a job can say it each run:
            derive('Spread', 'dat - sp', equip=e, inputs={'dat': 'discharge and air and temp and sensor',
                                                           'sp': 'discharge and air and temp and sp'})
        With a Series it is a snapshot, as derive_once: written now, and it doesn't follow its inputs.
        Returns the point's id."""
        if isinstance(series, str):
            owner = equip if equip is not None else site
            if owner is None:
                raise ValueError("a derive with an expression is a calc for one record: give equip= or site=")
            kpi = bool((tags or {}).get("kpi"))
            got = _call("calc_derive", name=name, expr=series, inputs=inputs or {}, unit=unit, owner=_id(owner),
                        shape="kpi" if kpi else calc.pop("shape", "series"), extra=calc)
            if got.get("state") == "pending":
                print(f"{name}: changed. Calc {got['id']} keeps computing version {got['version'] - 1} until the "
                      f"new version {got['version']} is accepted (Calculations)")
            if got.get("failed"):
                raise RuntimeError(f"{name}: {got['failed']}")
            return got["point"]
        print(f"{name}: written as a snapshot. It won't follow its inputs; give an expression and inputs for a calc "
              "that does (or derive_once to say a snapshot is meant)")
        return self.derive_once(name, series, unit=unit, equip=equip, tags=tags, site=site)

    def derive_once(self, name: str, series, unit: str | None = None, equip=None, tags: dict | None = None, site=None):
        """A snapshot: `series` written as the history of a point called `name` (tagged snapshot, with
        snapshotAt), once. With `equip` or `site` it belongs to that record (one point per owner for the same
        name). Returns the point's id."""
        from datetime import datetime, timezone

        tz = str(getattr(getattr(series, "index", None), "tz", "") or "") or None
        tags = {**(tags or {}), "snapshot": True, "snapshotAt": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            pid = _call("derive_point", name=name, unit=unit, equip=_id(equip) if equip is not None else None,
                        site=_id(site) if site is not None else None, tags=tags, tz=tz)
        except RuntimeError as exc:  # refused (two points of one name): say which line of the job asked
            import sys

            f = sys._getframe(1)
            while f is not None and f.f_code.co_filename == __file__:
                f = f.f_back
            raise RuntimeError(f"line {f.f_lineno}: {exc}" if f is not None else str(exc)) from None
        self.his_write(pid, series, unit=unit)
        return pid

    def _one(self, point, start, end):
        """A Series from a Series, or one point's history (an id, a record or a one-row frame) and its unit."""
        pd = self.pd
        if isinstance(point, pd.Series):
            return point, None
        if isinstance(point, pd.DataFrame) and len(point.columns) == 1 and isinstance(point.index, pd.DatetimeIndex):
            return point.iloc[:, 0], None
        rec = point.iloc[0] if isinstance(point, pd.DataFrame) else point
        if isinstance(rec, pd.Series):
            rec = rec.to_dict()
        unit = rec.get("unit") if isinstance(rec, dict) else None
        df = self.his_read([rec], start, end)
        return (df.iloc[:, 0] if len(df.columns) else pd.Series(dtype=float)), unit

    def hunting(self, point, start="pastWeek", end=None, deadband: float | None = None):
        """Is this loop hunting? One point (id, record or Series): episodes with period, amplitude,
        start, end, cycles and travel; or why the trend can't tell (too coarse). Spectral:
        see baler.single.cycling."""
        from baler.single import cycling

        s, unit = self._one(point, start, end)
        r = cycling.hunting_series(s, deadband, unit)
        return self._episodes(r, lambda e: cycling.words_hunting(e, unit or ""))

    def short_cycling(self, point, start="pastWeek", end=None, min_on: float = 600, min_off: float = 300):
        """Is this equipment short cycling? A run status, or kW/speed: episodes with starts per hour and
        typical on/off times, or why the trend can't tell."""
        from baler.single import cycling

        s, _ = self._one(point, start, end)
        return self._episodes(cycling.cycling_series(s, min_on, min_off), cycling.words_cycling)

    def _episodes(self, r, words):
        pd = self.pd
        print(r["verdict"] + (f": {r['reason']}" if r.get("reason") else ""))
        rows = [{**e, "start": pd.Timestamp(e["start"], unit="s", tz="UTC"),
                 "end": pd.Timestamp(e["end"], unit="s", tz="UTC"), "words": words(e)} for e in r["episodes"]]
        return pd.DataFrame(rows).drop(columns=["best_window"], errors="ignore")

    def energy(self, range: str = "pastMonth", sites=None) -> list:
        """The Energy page's figures, by the same program: a dict per site (kwh, daily, partial_days,
        daily_mean, peak_kw, cost, ...), each site over its own local days."""
        def _id(x):
            return x["id"] if isinstance(x, dict) else (x.get("id") if hasattr(x, "get") else x)
        if sites is not None and not isinstance(sites, (list, tuple)):
            sites = [sites]
        got = _call("energy_inputs", range=range, sites=[_id(x) for x in sites] if sites is not None else None)
        ns = {"pd": self.pd, "np": self.np, "read_all": self.read_all, "his_read": self.his_read,
              "degree_days": self.degree_days, **got["vars"]}
        exec(compile(got["template"], "<energy>", "exec"), ns)  # noqa: S102 - the server's own program
        return ns["out"]

    def energy_daily(self, site, range: str = "pastYear"):
        """A site's kWh per whole local day, as the Energy page has it. Days with readings for only part
        of the day are left out (QA B6), so a daily mean or KPI isn't dragged by a five-hour day."""
        pd = self.pd
        rows = self.energy(range, [site])
        if not rows or not rows[0]["daily"]:
            return pd.Series(dtype=float, name="kWh")
        r = rows[0]
        days = sorted(d for d, v in r["daily"].items() if v is not None and d not in r["partial_days"])
        idx = pd.DatetimeIndex([pd.Timestamp(d) for d in days]).tz_localize(  # a clock changed at 00:00: calc_engine's rule
            r.get("tz") or "UTC", ambiguous=self.np.ones(len(days), dtype=bool), nonexistent="shift_forward")
        return pd.Series([r["daily"][d] for d in days], index=idx, name="kWh", dtype=float)

    def kpi(self, name: str, series, site=None, equip=None, unit: str | None = None, inputs: dict | None = None,
            **calc):
        """A KPI: one value per site-local day, a point tagged `kpi` per site (or equip) called `name`, so a
        dashboard's KPI tile rolls it up across the portfolio. With an expression and inputs it is a calc (see
        derive), which the engine keeps up to date:
            for _, s in read_all('site').iterrows():
                kpi('Daily energy', 'kwh', site=s, unit='kWh', inputs={'kwh': {'energy': 'daily'}})
        With a Series it is a snapshot."""
        return self.derive(name, series, unit=unit, equip=equip, site=site, tags={"kpi": True}, inputs=inputs, **calc)


def _result(value, out: str, elapsed: float, fmt: str = "full", max_rows: int = 5000, units: dict | None = None) -> dict:
    import numpy as np
    import pandas as pd

    res: dict = {"ok": True, "stdout": out[-20000:], "seconds": round(elapsed, 4)}
    if isinstance(value, pd.Series):
        unit = (units or {}).get(value.name)
        value = value.to_frame(value.name or "val")
        units = {value.columns[0]: unit} if unit else {}
    if isinstance(value, pd.DataFrame):
        df = value
        units = units or {}
        if any(units.get(c) for c in df.columns):  # each column's unit, for its heading
            res["units"] = [units.get(c) for c in df.columns]
        is_time = isinstance(df.index, pd.DatetimeIndex)
        numeric = df.select_dtypes(include=[np.number, bool])
        res["summary"] = {"rows": len(df), "columns": len(df.columns),
                          "cells": int(numeric.count().sum()),
                          "sum": round(float(np.nansum(numeric.to_numpy(dtype=float))), 1) if len(numeric.columns) else None}
        if fmt == "summary":
            res["kind"] = "summary"
            return res
        shown = df.head(max_rows)
        index = [i.isoformat() if hasattr(i, "isoformat") else str(i) for i in shown.index]
        res.update(kind="table", truncated=len(df) > max_rows, index_name=df.index.name or ("ts" if is_time else ""),
                   columns=[str(c) for c in df.columns], index=index,
                   # the zone the index is in, by name: its chart is drawn on that clock (#607)
                   tz=str(df.index.tz) if is_time and df.index.tz is not None else None,
                   rows=json.loads(shown.to_json(orient="values", date_format="iso", default_handler=str)),
                   chartable=bool(is_time and len(numeric.columns)))
        return res
    if value is None:
        res["kind"] = "none"
    else:
        try:
            json.dumps(value)
            res.update(kind="value", value=value)
        except TypeError:
            res.update(kind="value", value=repr(value)[:20000])
    return res


def _quote(text: str) -> str:
    return f"'{text}'" if "'" not in text else f'"{text}"' if '"' not in text else repr(text)


def _filter_hint(code: str, exc: BaseException) -> str | None:
    """A Haystack filter written outside its quotes: `read_all(ahu and equip)` (NameError: ahu),
    `read_all('ahu') and equip` (NameError, or a DataFrame's ambiguous truth value), `read_all(siteRef==@s1)`
    (SyntaxError). The fix, written out, or None when the failure is something else."""
    reads = ("read_all", "read")

    def is_read(n):
        return isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in reads and n.args

    def names(n):
        return {x.id for x in ast.walk(n) if isinstance(x, ast.Name)}

    def tagish(n):  # what a filter written bare looks like: ahu, not ahu, ahu and equip, siteRef == x
        if isinstance(n, ast.Name):
            return True
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            return tagish(n.operand)
        if isinstance(n, ast.BoolOp):
            return all(tagish(v) for v in n.values)
        return isinstance(n, ast.Compare) and isinstance(n.left, ast.Name)

    fix = None
    try:
        tree = ast.parse(code)
    except SyntaxError:
        m = re.search(r"\b(read_all|read)\(\s*([^'\"\s)][^()]*?)\s*\)", code)
        if m and isinstance(exc, SyntaxError):
            fix = f"{m.group(1)}({_quote(m.group(2))})"
    else:
        missing = getattr(exc, "name", None) if isinstance(exc, NameError) else None
        ambiguous = isinstance(exc, ValueError) and "truth value" in str(exc)
        for node in ast.walk(tree):
            if fix:
                break
            if is_read(node) and missing and missing in names(node.args[0]) and tagish(node.args[0]):
                fix = f"{node.func.id}({_quote(ast.get_source_segment(code, node.args[0]))})"
                if isinstance(node.args[0], ast.Name):  # read(site): a tag, or a misspelt variable
                    fix += f" (if {missing} is a tag, not a variable)"
            elif isinstance(node, ast.BoolOp) and (missing or ambiguous) and is_read(node.values[0]) \
                    and isinstance(node.values[0].args[0], ast.Constant) and isinstance(node.values[0].args[0].value, str):
                rest = node.values[1:]
                if all(tagish(v) for v in rest) and (ambiguous or any(missing in names(v) for v in rest)):
                    op = " and " if isinstance(node.op, ast.And) else " or "
                    text = op.join([node.values[0].args[0].value] + [ast.get_source_segment(code, v) for v in rest])
                    fix = f"{node.values[0].func.id}({_quote(text)})"
    return f"Haystack filters go inside quotes: {fix}" if fix else None


def _assignment_note(stmt) -> str | None:
    """The last line assigns, so nothing is shown: say what to add."""
    target = None
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target = stmt.targets[0]
    elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)):
        target = stmt.target
    elif not isinstance(stmt, ast.Assign):
        return None
    name = target.id if isinstance(target, ast.Name) else None
    return ("The last line is an assignment, so nothing is shown: add " +
            (f"`{name}` on its own line" if name else "the name on its own line") + " to see it.")


def _run(job: dict) -> dict:
    api = _Api(job.get("tz") or "UTC")
    # the console's names are exactly the function reference's (baler.single.console_ref)
    ns: dict = {name: getattr(api, name) for name in console_ref.NAMES if name != "fn"}
    ns["__name__"] = "__console__"
    ns["__tile__"] = lambda i, raw=False, gap=False: _call("tile", i=int(i), raw=bool(raw), gap=bool(gap))  # a dashboard program's tile boundary (marks per tile); a dunder, so not one of the console's names (console_ref.NAMES)
    # saved functions: `fn.<name>(...)`, defined from their source each run
    fns = type("Functions", (), {})()
    api.fn = fns
    for name, code in (job.get("functions") or {}).items():
        fns_ns = dict(ns)
        exec(compile(code, f"<function {name}>", "exec"), fns_ns)  # noqa: S102 - admin-authored, see module doc
        if callable(fns_ns.get(name)):
            setattr(fns, name, fns_ns[name])
    ns["fn"] = fns
    # their sources, for a computed point's expression, which defines them again with its own names as their
    # globals (calc_engine._CALC, #504)
    ns["__fn_sources__"] = dict(job.get("functions") or {})
    ns.update(job.get("vars") or {})
    code = job["code"]
    buf = io.StringIO()
    # nothing to read: input() (and Python's interactive help) end at once instead of waiting on the job pipe
    sys.stdin = io.StringIO()
    _NOTES.clear()
    t = time.perf_counter()
    try:
        tree = ast.parse(code, "<console>", "exec")
        last = None
        if tree.body and isinstance(tree.body[-1], ast.Expr):  # a trailing expression is the result
            last = ast.Expression(tree.body.pop().value)
        with redirect_stdout(buf):
            exec(compile(tree, "<console>", "exec"), ns)  # noqa: S102 - admin-only, see module doc
            value = eval(compile(last, "<console>", "eval"), ns) if last is not None else ns.get("result")
        if value is None and last is None and tree.body:
            note = _assignment_note(tree.body[-1])
            if note:
                _note(note)
        units = None
        if isinstance(value, (api.pd.DataFrame, api.pd.Series)) and job.get("format", "full") != "summary":
            with contextlib.suppress(Exception):  # headings only: never what fails a run
                units = api._units_of(value)
        res = _result(value, buf.getvalue(), time.perf_counter() - t, job.get("format", "full"), units=units)
    except BaseException as exc:  # noqa: BLE001 - every failure goes back as a result
        tb = traceback.format_exception(type(exc), exc, exc.__traceback__)
        tb = [line for line in tb if "baler/single/runner.py" not in line]
        with contextlib.suppress(Exception):
            hint = _filter_hint(code, exc)
            if hint:
                _note(hint)
        res = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "traceback": "".join(tb)[-8000:],
               "stdout": buf.getvalue()[-20000:], "seconds": round(time.perf_counter() - t, 4)}
    if _NOTES:
        res["notes"] = list(_NOTES)
    return res


def main() -> None:
    sandboxed = "--sandbox" in sys.argv[1:]
    mem = int(os.environ.get("BALER_SCRIPT_MEM_MB", "1024")) * 1024 * 1024
    cpu = int(os.environ.get("BALER_SCRIPT_CPU_S", "30"))
    if resource is not None:
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # If the box (or the container's memory limit) runs out anyway, the kernel kills the
    # process with the highest score: make that a script, never the server. Raising your
    # own score needs no privilege. Linux only; elsewhere the RSS watchdog is all there is.
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as f:
        f.write("1000")
    # then the sandbox, while this is still the only thread (a user namespace needs that, and Landlock binds
    # only the threads started after it; numpy's import starts threads)
    got = sandbox.enter() if sandboxed else None
    import numpy  # noqa: F401 - import before the cap: warm and outside the job's budget
    import pandas  # noqa: F401

    _write(b"R", json.dumps({"ready": True, "sandbox": got}).encode())
    _kind, body = _read_frame()
    job = pickle.loads(body)
    # RLIMIT_DATA (heap and private mappings), not RLIMIT_AS: numpy/pandas
    # threads reserve far more address space than they use, so an address
    # cap of 1 GB failed a 44 MB rollup (log, "console memory limit").
    # A free-threaded CPython allocates through mimalloc, which reserves arenas that count here
    # without being used: a rollup with 170 MB RSS needed ~1.8 GB of RLIMIT_DATA there (vs <1 GB
    # with the GIL). There this cap is a backstop with that allowance; the real cap is the
    # parent's RSS watchdog (script.Console), which holds on either build.
    if sysconfig.get_config_var("Py_GIL_DISABLED"):
        mem += int(os.environ.get("BALER_SCRIPT_FT_RESERVE_MB", "1024")) * 1024 * 1024
    if resource is not None:
        with contextlib.suppress(ValueError, OSError):  # macOS may refuse RLIMIT_DATA: the watchdog still holds
            resource.setrlimit(resource.RLIMIT_DATA, (mem, mem))
        used = resource.getrusage(resource.RUSAGE_SELF)
        spent = int(used.ru_utime + used.ru_stime)
        cpu = int(job.get("cpu_s") or cpu)  # the server's choice for a long job (a rule replay), never the code's
        resource.setrlimit(resource.RLIMIT_CPU, (spent + cpu, spent + cpu + 1))
        if sandboxed:  # its directory may be tmpfs (memory no cap counts): a file at most a quarter of the cap
            with contextlib.suppress(ValueError, OSError):
                resource.setrlimit(resource.RLIMIT_FSIZE, (mem // 4, mem // 4))
    sys.addaudithook(sandbox.guard(sandboxed))
    try:
        res = _run(job)
    except MemoryError:
        res = {"ok": False, "error": "MemoryError: the script went over its memory limit"}
    _write(b"R", json.dumps(res, default=str, allow_nan=True).encode())


if __name__ == "__main__":
    main()
