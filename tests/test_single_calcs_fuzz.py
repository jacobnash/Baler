"""QA A5, A11: every calc route, sent what it cannot take (an object or a list where a value goes, NaN, infinities,
huge numbers, the wrong type, null, a field left out, a body that isn't JSON, 100 KB of text, the wrong method),
answers 4xx (never a 500, never a dropped connection), and a 4xx leaves the database as it was."""

from __future__ import annotations

import json
import math
import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calc_engine, calcs

app = P.app

BIG = "x" * 100_000
BAD = {"object": {"a": {"b": 1}}, "list": [1, [2]], "NaN": math.nan, "Infinity": math.inf, "-Infinity": -math.inf,
       "1e308": 1e308, "-1e308": -1e308, "2**64": 2**64, "text": "abc", "number": 5, "true": True, "false": False,
       "null": None, "100KB": BIG, "empty": ""}
LIMIT = 1e15  # a number past this is never a sensible id, count, time or setting


def _num(v, lo=-LIMIT, hi=LIMIT, whole=False):
    return (isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi
            and (not whole or isinstance(v, int)))


def _spec(fn, req):
    fn.req = req  # required: left out, it is refused too
    return fn


def text(req=False):
    """Text, short of 100 KB; left out (null, or "" when optional) when not required."""
    return _spec(lambda v: (isinstance(v, str) and len(v) < 2000 and (bool(v.strip()) or not req))
                 or (v is None and not req), req)


def number(lo=-LIMIT, hi=LIMIT, req=False, whole=False, null=True):
    """A number in range; null is "left out" only where `null` (QA B2: a rule's step sent as null is refused)."""
    return _spec(lambda v: _num(v, lo, hi, whole) or (v is None and not req and null), req)


def one_of(*xs, req=False):
    return _spec(lambda v: (isinstance(v, str) and v in xs) or (v in (None, "") and not req), req)


def boolean(req=False):
    return _spec(lambda v: isinstance(v, bool) or (v is None and not req), req)


def obj(req=False):
    return _spec(lambda v: isinstance(v, dict) or (v is None and not req), req)


def never(v):  # nothing but the base's own value is right here (an existing id, a parameter's name)
    return False


never.req = True

SERIES = {**P.OFFSET, "name": "Fuzzed"}
COMMON = {"name": text(True), "description": text(), "shape": one_of(*calcs.SHAPES), "targets": text(True),
          "expr": text(True), "params": obj(), "interval": one_of(*calcs.INTERVALS), "fold": one_of(*calcs.FOLDS),
          "unit": text(), "precision": number(0, 6, whole=True), "refresh": _spec(lambda v: v == "" or number(60, 86400 * 366)(v), False),
          "reach": _spec(lambda v: v in (None, "", "day", "week", "month", "quarter", "year", "unbounded") or _num(v, 0),
                         False),
          "quality": obj(), "quality.min_coverage": number(0, 1), "quality.partial": one_of(*calcs.PARTIAL),
          "quality.mask_faulted": boolean(), "quality.min_members": number(0, 1), "note": text(),
          "replace": boolean(), "override": boolean(), "reason": text(), "id": _spec(lambda v: v in (None, ""), False)}
SERIES_F = {**COMMON, "inputs": obj(True), "inputs.dat": _spec(lambda v: isinstance(v, dict) or text(True)(v), True),
            "inputs.dat.filter": text(True), "inputs.dat.unit": text(),
            "params.gain": obj(), "params.gain.type": one_of("number"), "params.gain.default": number(0, 10, True),
            "params.gain.min": number(hi=1), "params.gain.max": number(lo=1), "params.gain.doc": text(),
            "params.gain.unit": text()}
PERIODS = {**P.WARM, "name": "Fuzzed rule"}
PERIODS_F = {**COMMON, "severity": one_of("info", "warning", "critical"), "form": one_of("frame", "window"),
             "lookback_min": number(1, 86400, whole=True, null=False),
             "step": _spec(lambda v: _num(v, 60, 3600, True) and 86400 % v == 0, False),
             "history_days": number(0, 3660, whole=True, null=False),
             "cost_per_hour": _spec(lambda v: v == "" or number(0)(v), False),
             "lag_s": number(0, 900, whole=True, null=False), "pack_rule": text(),
             "rule_id": _spec(lambda v: text()(v) or _num(v, 0, whole=True), False),
             # left out, the expression names a parameter there is none of: not checked at save (not A5's)
             "params.limit": obj(), "params.limit.default": number(50, 95, True)}
KPI = {"name": "Fuzzed kpi", "shape": "kpi", "targets": "site", "unit": "°F",
       "inputs": {"dat": {"all": "discharge and air and temp and sensor"}},
       "expr": "result = dat.mean(axis=1).resample('1D').mean().dropna()", "kpi": {"rollup": "mean", "better": "lower"}}
KPI_F = {**COMMON, "interval": one_of("1day"), "fold": one_of("expr"), "kpi": obj(), "kpi.rollup": one_of(*calcs.ROLLUPS),
         "kpi.better": one_of("lower", "higher"), "inputs.dat.all": text(True)}
PARAMS = {"param": "gain", "scope": "equip", "ref": "s1.ahu2", "value": 2, "reason": "fuzz"}
PARAMS_F = {"param": never, "scope": never, "ref": never, "value": number(0, 10, True), "reason": text(),
            "clear": _spec(lambda v: v is None or v is False, False)}
TABLES = ("calcs", "calc_versions", "calc_stage", "calc_audit", "calc_params", "calc_params_audit", "calc_trash",
          "calc_failed", "calc_checks")


def _get(d, path):
    for k in path.split("."):
        if not isinstance(d, dict) or k not in d:
            return None, False
        d = d[k]
    return d, True


def _put(d, path, v, drop=False):
    d = json.loads(json.dumps(d))
    keys, cur = path.split("."), None
    cur = d
    for k in keys[:-1]:
        cur = cur.setdefault(k, {})
    if drop:
        cur.pop(keys[-1], None)
    else:
        cur[keys[-1]] = v
    return d


def mutations(base, fields):
    """(label, body) for every field: each value it can't take in its place, and the field left out if needed."""
    for f, ok in fields.items():
        for name, v in BAD.items():
            if not ok(v):
                yield f"{f}={name}", _put(base, f, v)
        _, there = _get(base, f)
        if there and ok.req:
            yield f"{f} missing", _put(base, f, None, drop=True)


def snapshot(a):
    with a.pool.connection() as conn:
        return {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}").fetchall())) for t in TABLES}


@pytest.fixture
def served(app):
    import requests

    from baler.single.app import make_server

    cid = P.offset(app)
    assert calcs.save(app, {**P.OFFSET, "id": cid, "expr": "dat * gain + 1"}, P.WHO)["state"] == "pending"  # version 2
    rule = calcs.save(app, P.WARM, P.WHO)["id"]
    calc_engine.tick(app, P.ms(30))
    gone = calcs.save(app, {**P.OFFSET, "name": "Gone"}, P.WHO)["id"]
    calcs.delete(app, gone, P.WHO)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    t = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"})
    s = requests.Session()
    s.headers.update({"Authorization": "Bearer " + t.json()["token"], "Content-Type": "application/json"})
    try:
        yield app, s, base, {"cid": cid, "rule": rule, "gone": gone}
    finally:
        srv.shutdown()


def cases(ids):
    cid, rule, gone = ids["cid"], ids["rule"], ids["gone"]
    t_uri = "urn:equip:haystack:site:s1.ahu2"
    posts = {"/calcs": [(SERIES, SERIES_F), (PERIODS, PERIODS_F), (KPI, KPI_F)],
             "/calcs/bind": [(SERIES, SERIES_F)],
             f"/calcs/{cid}/params": [(PARAMS, PARAMS_F), ({"param": "gain", "scope": "portfolio", "value": 2},
                                                           {"value": number(0, 10, True), "ref": _spec(lambda v: v in (None, "", "*"), False)}),
                                      ({"param": "gain", "scope": "equipType", "ref": "ahu", "value": 2},
                                       {"ref": never})],
             f"/calcs/{cid}/check": [({"target": t_uri}, {"target": _spec(lambda v: v in (None, ""), False)})],
             f"/calcs/{cid}/judge-again": [({"span": 1}, {"span": _spec(lambda v: v is None, False)})],
             f"/calcs/{cid}/switch": [({"on": False, "reason": "fuzz"}, {"on": boolean(True), "reason": text()})],
             f"/calcs/{cid}/versions/1/accept": [({"override": False, "reason": "fuzz"},
                                                  {"override": boolean(), "reason": text()})],
             f"/calcs/{cid}/versions/1/rollback": [({"replace": False, "reason": "fuzz"},
                                                    {"replace": boolean(), "reason": text()})],
             f"/calcs/{cid}/versions/2/reject": [({"reason": "fuzz"}, {"reason": text()})],
             f"/calcs/deleted/{gone}/restore": [({"reason": "fuzz"}, {"reason": text()})]}
    for path, specs in posts.items():
        for base, fields in specs:
            for label, body in mutations(base, fields):
                yield "POST", path, label, json.dumps(body), None
        for label, raw in (("not JSON", "{nope"), ("a list", "[1]"), ("a string", '"x"'), ("null", "null"),
                           ("100KB", json.dumps({"x": BIG})[:-2]), ("NaN body", "NaN")):
            yield "POST", path, label, raw, None
        for m in ("PUT", "PATCH", "GET") if path != "/calcs" and not path.endswith("/params") else ("PUT", "PATCH"):
            yield m, path, f"method {m}", "{}", None
    # what isn't there: 404
    for path in ("/calcs/999/params", "/calcs/999/check", "/calcs/999/judge-again", "/calcs/999/switch",
                 "/calcs/999/versions/1/accept", f"/calcs/{cid}/versions/99/accept", f"/calcs/{cid}/versions/99/reject",
                 f"/calcs/{cid}/versions/99/rollback", "/calcs/deleted/999/restore", f"/calcs/deleted/{cid}/restore"):
        yield "POST", path, "no such", json.dumps({"reason": "fuzz", "on": True, **PARAMS}), None
    yield "POST", "/calcs", "id no such", json.dumps({**SERIES, "id": 999}), None
    yield "POST", f"/calcs/{cid}/params", "no such equip", json.dumps({**PARAMS, "ref": "nowhere"}), None
    yield "POST", f"/calcs/{cid}/check", "no such target", json.dumps({"target": "urn:equip:nowhere"}), None
    yield "POST", f"/calcs/{cid}/judge-again", "no such span", json.dumps({"span": 999}), None
    # DELETE: the body's reason, the query's reason and force
    for name, v in BAD.items():
        if not text()(v):
            yield "DELETE", f"/calcs/{cid}", f"reason={name}", json.dumps({"reason": v}), None
    for q in ("force=maybe", "force=2", "force=" + "1" * 30, "reason=" + "r" * 1000, "id=5"):
        yield "DELETE", f"/calcs/{cid}", q, "", q
    yield "DELETE", "/calcs/999", "no such", "", None
    yield "DELETE", f"/calcs/{cid}", "not JSON", "{nope", None
    yield "DELETE", f"/calcs/{cid}/params", "method DELETE", "", None
    # GET, its query
    qv = {"text": "abc", "neg": "-1", "1e308": "1e308", "NaN": "NaN", "Infinity": "Infinity", "2**64": str(2**64),
          "list": "[1]", "object": '{"a":1}', "true": "true", "100KB": "9" * 50_000, "zero-led": "01"}
    gets = {f"/calcs/{cid}/diff": {"version": {}}, f"/calcs/{cid}/explain": {"period": {}, "at": {},
                                                                              "target": {"at": "2026-06-01"}},
            f"/calcs/{cid}/quality": {"start": {}, "end": {}, "target": {}},
            "/calcs/deleted": {"calc": {}}, "/calcs/audit": {"calc": {}}}
    for path, params in gets.items():
        for p, extra in params.items():
            for name, v in qv.items():
                if name == "zero-led" and p in ("start", "end", "at"):  # 01: epoch ms 1, a time
                    continue
                yield "GET", path, f"{p}={name}", "", "&".join(f"{k}={x}" for k, x in {**extra, p: v}.items())
    for path in (f"/calcs/{cid}/versions/99", "/calcs/999", "/calcs/999/versions", f"/calcs/{rule}/versions/99999999999"):
        yield "GET", path, "no such", "", None
    for path in (f"/calcs/{cid}/diff", f"/calcs/{cid}/explain", f"/calcs/{cid}/audit"):
        yield "POST", path, "method POST", "{}", None


def test_every_calc_route_answers_what_it_cannot_take_with_a_4xx_and_changes_nothing(served, capsys):
    import requests

    app, s, base, ids = served
    bad, sent = [], 0
    before = snapshot(app)
    for method, path, label, raw, query in cases(ids):
        sent += 1
        url = base + path + (f"?{query}" if query else "")
        try:
            r = s.request(method, url, data=raw.encode() if raw else None, timeout=60)
        except requests.RequestException as exc:
            bad.append((method, path, label, f"dropped: {type(exc).__name__}"))
            continue
        if not 400 <= r.status_code < 500:
            bad.append((method, path, label, r.status_code, r.text[:200]))
            before = snapshot(app)  # what it changed is reported once, not again on every request after it
            continue
        after = snapshot(app)
        if after != before:
            bad.append((method, path, label, r.status_code, "changed " + ", ".join(t for t in TABLES if after[t] != before[t])))
            before = after
    with capsys.disabled():
        print(f"\nfuzz: {sent} requests, {sum(1 for b in bad if b[3] == 500 or str(b[3]).startswith('dropped'))} 5xx "
              f"or dropped, {len(bad)} not a clean 4xx")
    assert not bad, "\n".join(map(repr, bad))
