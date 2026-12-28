"""Changing a stored reading's value (review of fbe78e4, M5).

POST /ingest at a timestamp already stored replaced the value with no audit, from any operator; so did
/api/hisWrite and a script's his_write (write_point_values was an INSERT OR REPLACE). Now one function writes
stored readings (history._apply), and it holds one invariant:
- a human session (a login) changes a stored value only as an admin, with a reason; each correction is audited
  ("reading corrected": who, point, time, old -> new, reason);
- machine ingest (an API key) may restate a reading: a resend of the same value is a no-op, and a request that
  changed values is one audit row ("N new, M restatements of existing timestamps", the points, the time range);
- new timestamps are unaffected;
- every restatement and every delete, by any path, marks the late-correction recompute, so what is worked out from
  the readings (meter_kwh, eui, ...) moves with them.
A guard finds every writer of the history tables in src/baler/single and checks it goes through that function.
"""

from __future__ import annotations

import ast
import contextlib
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from baler import haystack_api as ha
from baler.single import calc_engine, calc_library, calcs
from baler.single import history as hist

PW = "correct horse battery staple"
PORT = 18462
SRC = Path(__file__).resolve().parents[1] / "src" / "baler"  # all of it, not only single/
HIST = "single/history.py"


# ------------------------------------------------------------------ the guard: one writer

KEYWORD = r"(insert(\s+or\s+\w+)?\s+into|update|delete\s+from|replace\s+into)"
# a write naming hot or chunks, or a table put in by interpolation ({t}, %s, %(t)s)
WRITE_SQL = re.compile(KEYWORD + r"\s+(hot\b|chunks\b|\{|%s|%\()", re.IGNORECASE)
# a write whose table is concatenated on: "DELETE FROM " + t
WRITE_TAIL = re.compile(KEYWORD + r"\s*$", re.IGNORECASE)
TABLES = {"hot", "chunks"}
# the low-level helpers that hold the SQL, and the only functions that may call them
LOW = {"_write_point", "_merge_chunk", "_delete_range", "_delete_all"}
CALLERS = {"_apply"} | LOW
VALUE_KEEPING = {"compact": "_merge_chunk"}  # compaction re-encodes hot rows into their chunk: no value changes


def _sql_writes(node, named: bool) -> bool:
    sql = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else (
        ast.unparse(node) if isinstance(node, ast.JoinedStr) else None)
    if not sql:
        return False
    got = WRITE_SQL.search(sql)
    if got and (got.group(3).lower() in TABLES or named):
        return True
    return bool(named and WRITE_TAIL.search(sql))


def _writers(files: dict[str, str]) -> list[tuple[str, str]]:
    """(file, function) of every SQL write to the history tables (hot, chunks) in `files` ({name: source}): named
    in the SQL (any case), or put in by interpolation or concatenation in a function that names hot or chunks."""
    out = []
    for name, src in files.items():
        tree = ast.parse(src)
        for fn in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
            named = any(isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value.lower() in TABLES
                        for n in ast.walk(fn))
            if any(_sql_writes(node, named) for node in ast.walk(fn)):
                out.append((name, fn.name))
        # a write outside any function (module level) counts too
        top = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
        if any(_sql_writes(node, False) for n in top for node in ast.walk(n)):
            out.append((name, "<module>"))
    return sorted(set(out))


def _functions(src: str) -> dict[str, ast.FunctionDef]:
    return {n.name: n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef)}


def _calls(fn) -> set[str]:
    return {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def _unmarked_writes(apply) -> list[str]:
    """_write_point(..., late=False) in _apply outside its `replace` branch (the engine's own output, marked by its
    diff): a restatement written that way would never be recomputed from."""
    inside = set()
    for n in ast.walk(apply):
        if isinstance(n, ast.If) and "replace is not None" in ast.unparse(n.test):
            inside |= {id(x) for b in n.body for x in ast.walk(b)}
    return [ast.unparse(n) for n in ast.walk(apply) if isinstance(n, ast.Call) and getattr(n.func, "id", None) ==
            "_write_point" and id(n) not in inside and any(k.arg == "late" for k in n.keywords)]


def _violations(files: dict[str, str]) -> list[str]:
    bad = []
    for name, fn in _writers(files):
        if name != HIST or fn not in LOW:
            bad.append(f"{name}:{fn} writes the history tables itself, not through history._apply")
    fns = _functions(files.get(HIST, ""))
    for fn, node in fns.items():
        for low in _calls(node) & LOW:
            if fn not in CALLERS and VALUE_KEEPING.get(fn) != low:
                bad.append(f"history.py:{fn} calls {low} directly, not through _apply")
    apply = fns.get("_apply")
    if apply is None or "_late" not in _calls(apply) or "_late" not in _calls(fns.get("_write_point", apply)):
        bad.append("history._apply doesn't mark the late-correction recompute (_late)")
    if apply is not None and _unmarked_writes(apply):
        bad.append(f"history._apply writes a restatement unmarked: {_unmarked_writes(apply)}")
    if "_apply" not in _calls(fns.get("write_point_values", ast.parse(""))):
        bad.append("history.write_point_values doesn't go through _apply")
    return bad


# Who writes (review 3 of 6a70180): every write of stored readings outside history.py is made under a writer that
# names who writes (history.writer(kind, actor, ...)), so a restatement is checked or audited as someone's and marked
# for the recompute. The exceptions are listed, each with why it is someone's anyway.
WRITE_API = {"write_point_values", "ingest_readings", "ingest_reading", "delete_point_history", "delete_point_range",
             "delete_point_value"}
UNDER_REQUEST = {("single/app.py", "_core_routes.history_delete"),  # require() sets the session's or key's writer
                 ("single/app.py", "_core_routes.ingest")}
UNDER_CALLER = {("single/script.py", "_call"),  # a running script's: its starter's (a request, a job)
                ("single/script.py", "_data_call"),  # the same data call: _call runs it under its graph writer too
                ("single/niagara_pull.py", "_history"), ("single/niagara_pull.py", "recheck")}  # only in pull.run
ENGINE = {("single/calc_engine.py", "drop_output"), ("single/calc_engine.py", "_run_calc")}  # its own outputs
ENGINE_KIND = {"single/demo.py", "single/demo_sites.py"}  # writer("engine", ...): data the demo makes up, only here
# what runs those callers' writes: every call of one, anywhere in single/, is under a writer (writer or own: review
# 4 of c20b640, M1), but a route's, where require() has set the caller's
STARTERS = {"pull.run", "console.run"}
STARTED_UNDER_REQUEST = {("single/script.py", "register.run")}  # POST /script/run: the calling user's


def _name(f) -> str | None:
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)


def _writer_ok(call, name: str = "") -> str | None:
    """None when a writer(kind, actor) or own(actor) call names who writes (and an "engine" writer is the demo's);
    else what's wrong."""
    kw = {k.arg: k.value for k in call.keywords}
    if _name(call.func) == "own":
        actor = call.args[0] if call.args else kw.get("actor")
        return f"{ast.unparse(call)} names no actor" if actor is None or isinstance(actor, ast.Constant) and \
            not actor.value else None
    kind = call.args[0] if call.args else kw.get("kind")
    actor = call.args[1] if len(call.args) > 1 else kw.get("actor")
    if isinstance(kind, ast.Constant) and kind.value == "engine" and name not in ENGINE_KIND:
        return f"{ast.unparse(call)}: an engine writer (unaudited) is only the demo's"
    if kind is None or isinstance(kind, ast.Constant) and kind.value is None:
        return f"{ast.unparse(call)} writes as nobody (the engine's, unaudited)"
    if actor is None or isinstance(actor, ast.Constant) and not actor.value:
        return f"{ast.unparse(call)} names no actor"
    return None


def _unnamed_writers(files: dict[str, str]) -> list[str]:
    """Writes of stored readings, outside history.py, not made under a writer that names who writes (and not one of
    the listed exceptions); writer() and own() calls that name nobody, and engine writers outside the demo; and
    starters (pull.run, every console.run) called outside a writer, but under a route's."""
    bad = []
    for name, src in files.items():
        if not name.startswith("single/") or name == HIST:
            continue
        tree = ast.parse(src)

        def walk(n, fns, under, name=name):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fns = fns + [n.name]
            if isinstance(n, ast.With):
                ws = [i.context_expr for i in n.items if isinstance(i.context_expr, ast.Call)
                      and _name(i.context_expr.func) in ("writer", "own")]
                for w in ws:
                    if _writer_ok(w, name):
                        bad.append(f"{name}:{'.'.join(fns)}: {_writer_ok(w, name)}")
                for c in n.items:
                    walk(c, fns, under)
                for c in n.body:
                    walk(c, fns, under or any(not _writer_ok(w, name) for w in ws))
                return
            if isinstance(n, ast.Call) and _name(n.func) in WRITE_API and not under:
                fn = ".".join(fns)
                if (name, fn) not in UNDER_REQUEST | UNDER_CALLER | ENGINE:
                    bad.append(f"{name}:{fn} writes stored readings ({_name(n.func)}) under no named writer")
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and not under:
                dotted = ast.unparse(n.func).split(".")[-2:]
                key = ".".join(dotted)
                if key in STARTERS and (name, ".".join(fns)) not in STARTED_UNDER_REQUEST:
                    bad.append(f"{name}:{'.'.join(fns)} calls {key} under no named writer")
            for c in ast.iter_child_nodes(n):
                walk(c, fns, under)

        walk(tree, [], False)
    return sorted(set(bad))


def _sources() -> dict[str, str]:
    return {str(p.relative_to(SRC)): p.read_text() for p in sorted(SRC.rglob("*.py"))}


def test_every_history_writer_goes_through_the_one_function():
    files = _sources()
    assert (HIST, "_write_point") in _writers(files), "the scan found nothing: it would pass vacuously"
    assert not _violations(files), _violations(files)


def test_every_write_of_stored_readings_names_who_writes():
    """A scheduled job, a weather fetch and the CLI pull write as "job <name>", "weather <source>" and "cli pull
    <source>", as a connection, a source and MQTT do: so a restatement is audited as theirs."""
    files = _sources()
    assert not _unnamed_writers(files), _unnamed_writers(files)
    planted = {
        "single/sneak.py": "def f(conn):\n    hist.write_point_values(conn, [])\n",
        "single/nobody.py": "def f(app, conn):\n    with hist.writer(None):\n        hist.write_point_values(conn, [])\n",
        "single/noname.py": "def f(app, conn):\n    with hist.writer('machine'):\n        hist.ingest_readings(1, conn, [])\n",
        "single/cron.py": "def f(app):\n    pull.run(app, 'u')\n",
        "single/loop.py": "def f(app):\n    return app.console.run('x', None)\n",
        "single/anon.py": "def f(app):\n    with history.own(''):\n        return app.console.run('x', None)\n",
        "single/sly.py": "def f(app, conn):\n    with hist.writer('engine', 'me'):\n        hist.write_point_values(conn, [])\n",
    }
    for name, src in planted.items():
        got = _unnamed_writers({**files, name: src})
        assert any(g.startswith(name) for g in got), (name, got)
    unjob = files["single/jobs.py"].replace('with hist.writer("machine", f"job {job[\'name\']}"):',
                                            "if True:")
    assert unjob != files["single/jobs.py"]
    assert any("console.run under no named writer" in g for g in _unnamed_writers({**files, "single/jobs.py": unjob}))
    for name, own in (("single/alarms.py", 'with history.own(f"rule {rule.get(\'id\')}"):'),
                      ("single/calc_engine.py", "with history.own(who):"),
                      ("single/dashboards.py", 'with history.own(f"report {d.get(\'id\') or d.get(\'name\')}"):'),
                      ("single/energy.py", 'with history.own("energy summary"):')):
        un = files[name].replace(own, "if True:")
        assert un != files[name], name
        assert any("console.run under no named writer" in g for g in _unnamed_writers({**files, name: un})), name
    with pytest.raises(ValueError), hist.writer("machine", ""):
        pass


def test_the_guard_finds_a_writer_planted_anywhere():
    """Mutants: a module that writes hot itself (SQL in an f-string or a plain one, any case), and a history.py
    whose public write calls the low-level helper directly. Each is found."""
    files = _sources()
    planted = {
        "elsewhere.py": 'def sneak(conn):\n    conn.execute("insert or replace into HOT (p, ts) values (1, 2)")\n',
        "fstring.py": 'def sneak(conn, t):\n    conn.execute(f"DELETE FROM chunks WHERE p = {t}")\n',
        "module.py": 'X = "UPDATE hot SET v = 1"\n',
        # fbe78e4's calc_versions._drop: the table named by interpolation, from a loop over the names
        "loop.py": 'def _drop(conn, q, part):\n    for t in ("chunks", "hot", "dirty_log"):\n'
                   '        conn.execute(f"DELETE FROM {t} WHERE p IN ({q})", part)\n',
        "concat.py": 'def sneak(conn):\n    for t in ("hot",):\n        conn.execute("DELETE FROM " + t)\n',
        "percent.py": 'def sneak(conn):\n    for t in ("chunks",):\n        conn.execute("UPDATE %s SET b = 1" % t)\n',
        "other/elsewhere.py": 'def sneak(conn):\n    conn.execute("INSERT INTO hot VALUES (1, 2, 3)")\n',
    }
    for name, src in planted.items():
        got = _violations({**files, name: src})
        assert any(g.startswith(name) for g in got), (name, got)
    direct = files[HIST].replace("            _apply(conn, uri, ids[uri], samples=samples, script=script)",
                                         "            _write_point(conn, ids[uri], samples)")
    assert direct != files[HIST]
    got = _violations({**files, HIST: direct})
    assert any("write_point_values calls _write_point directly" in g for g in got), got
    unmarked = files[HIST].replace("_late(conn, pid, min(diff), max(diff))", "pass").replace(
        "_late(conn, pid, start_ms, end_ms - 1)", "pass")
    got = _violations({**files, HIST: unmarked})
    assert any("doesn't mark the late-correction recompute" in g for g in got), got
    quiet = files[HIST].replace("_write_point(conn, pid, samples)  # marks", "_write_point(conn, pid, samples, late=False)  # marks")
    assert quiet != files[HIST]
    got = _violations({**files, HIST: quiet})
    assert any("writes a restatement unmarked" in g for g in got), got


# ------------------------------------------------------------------ the routes

def _rec(i, **tags):
    def val(v):
        if v is True:
            return {"_kind": "marker"}
        if isinstance(v, str) and v.startswith("@"):
            return {"_kind": "ref", "val": v[1:]}
        return v
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(), **{k: val(v) for k, v in tags.items()}}


Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
METER = [_rec("m1", site=True, tz="New_York", area={"_kind": "number", "val": 1000, "unit": "ft²"}),
         _rec("m1.m", equip=True, meter=True, elec=True, siteRef="@m1"),
         _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
              tz="New_York", elec=True, energy=True, sensor=True)]
KWH = "urn:point:haystack/site/m1.kwh"


def _app(path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(path, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in METER], "site")
    ids = {k: calc_library.install(app, k, "admin@example.com")["id"] for k in ("meter_kwh", "eui")}
    return app, ids


@pytest.fixture
def server(tmp_path):
    from baler.single.app import make_server

    app, ids = _app(tmp_path / "a")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("op@example.com", PW, "operator")
    srv = make_server(app, "127.0.0.1", PORT)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{PORT}"

    def tok(e):
        return {"Authorization": "Bearer " + requests.post(base + "/auth/login", json={"email": e, "password": PW},
                                                           timeout=10).json()["token"]}
    adm, op = tok("admin@example.com"), tok("op@example.com")
    key = requests.post(base + "/auth/api-keys", headers=adm, timeout=10,
                        json={"name": "gateway 1", "role": "operator", "user": "op@example.com"}).json()["key"]
    yield {"app": app, "ids": ids, "base": base, "admin": adm, "op": op, "key": {"Authorization": f"Bearer {key}"},
           "tmp": tmp_path}
    srv.shutdown()
    srv.server_close()
    app.close()


def _stored(s, point="t/m"):
    return requests.get(s["base"] + "/ingest/history", headers=s["admin"], params={"point": point}, timeout=10).json()


def _changes(s, event):
    return [c for c in requests.get(s["base"] + "/auth/changes", headers=s["admin"], timeout=10).json()
            if c["event"] == event]


def _ingest(s, who, rows, **params):
    return requests.post(s["base"] + "/ingest", headers=s[who], params=params, timeout=10,
                         json=[{"point": p, "value": v, "ts": t} for p, v, t in rows])


def _his_write(s, who, uri, rows, **params):
    grid = "ver:\"3.0\" id:@" + ha.uri_to_ref(uri) + "\nts,val\n" + "\n".join(
        f"{datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} UTC,{v}" for t, v in rows)
    return requests.post(s["base"] + "/api/hisWrite", headers={**s[who], "Content-Type": "text/zinc",
                                                               "Accept": "application/json"},
                         params=params, data=grid.encode(), timeout=10)


T = 1767225600


def test_a_session_changes_a_stored_reading_only_as_an_admin_with_a_reason(server):
    s = server
    assert _ingest(s, "admin", [("t/m", 7.25, T)]).status_code == 200  # new: anyone who ingests
    r = _ingest(s, "op", [("t/m", 99999.0, T)])
    assert r.status_code == 403 and "for an admin" in r.json()["error"], r.text
    assert _stored(s) == [{"ts": T, "value": 7.25}]
    assert _ingest(s, "op", [("t/m", 7.25, T), ("t/m", 8.0, T + 900)]).status_code == 200  # a resend, and new
    assert _stored(s) == [{"ts": T, "value": 7.25}, {"ts": T + 900, "value": 8.0}]
    r = _ingest(s, "admin", [("t/m", 7.5, T)])
    assert r.status_code == 400 and "reason" in r.json()["error"], r.text
    assert _stored(s)[0]["value"] == 7.25
    assert not _changes(s, "reading corrected")
    r = _ingest(s, "admin", [("t/m", 7.5, T)], reason="meter read back wrong on the 1st")
    assert r.status_code == 200, r.text
    assert _stored(s)[0]["value"] == 7.5
    got = _changes(s, "reading corrected")
    assert len(got) == 1, got
    c = got[0]
    assert c["actor"] == "admin@example.com" and c["target"] == "t/m", c
    assert c["before"] == {"value": 7.25}, c
    assert c["after"] == {"point": "t/m", "ts": T, "value": 7.5, "reason": "meter read back wrong on the 1st"}, c
    # hisWrite from an operator's session: refused, the value kept
    uri = "urn:point:t/m"
    r = _his_write(s, "op", uri, [(T, 1.0)])
    assert _stored(s)[0]["value"] == 7.5, r.text
    assert "for an admin" in r.text and "internal error" not in r.text, r.text  # said, as a refusal


def test_machine_ingest_restates_with_one_audit_row_a_request(server):
    s = server
    assert _ingest(s, "key", [("t/k", 1.0, T), ("t/k", 2.0, T + 900)]).status_code == 200
    assert _ingest(s, "key", [("t/k", 1.0, T), ("t/k", 2.0, T + 900)]).status_code == 200  # a resend: no-op
    assert not _changes(s, "stored readings changed")
    r = _ingest(s, "key", [("t/k", 1.5, T), ("t/k", 2.5, T + 900), ("t/k", 3.0, T + 1800), ("t/j", 9.0, T)])
    assert r.status_code == 200, r.text
    assert [x["value"] for x in _stored(s, "t/k")] == [1.5, 2.5, 3.0]
    got = _changes(s, "stored readings changed")
    assert len(got) == 1, got
    c = got[0]
    assert c["target"].startswith('API key "gateway 1"'), c  # as every audit names a key (edit._who)
    assert c["after"]["says"] == "2 new, 2 restatements of existing timestamps", c
    assert c["after"]["points"] == ["t/k"] and c["after"]["from"] == T and c["after"]["to"] == T + 900, c
    r = _his_write(s, "key", "urn:point:t/k", [(T, 4.0)])
    assert r.status_code == 200, r.text
    assert _stored(s, "t/k")[0]["value"] == 4.0
    assert len(_changes(s, "stored readings changed")) == 2


def test_a_restatement_by_any_path_moves_what_is_worked_out_from_it(server, tmp_path):
    """Register readings, then a restatement through each path (an admin's correction, an API key's ingest, an API
    key's hisWrite, a delete): after the pass, every output of meter_kwh and eui equals a fresh install's one-go
    result from the final readings."""
    s, app = server, server["app"]
    reads, x, t = {}, 1000.0, D0
    while t <= D0 + timedelta(days=4):
        x += 1.0 + (t.hour % 3) * 0.5
        reads[int(t.timestamp())] = x
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(KWH, v, datetime.fromtimestamp(k, timezone.utc), "kWh") for k, v in reads.items()])
    now = int((D0 + timedelta(days=4, hours=1)).timestamp() * 1000)

    def run(a):
        for _ in range(10):
            rs = calc_engine.tick(a, now)
            assert all(r["error"] is None for r in rs), rs
            if not any(r.get("behind") for r in rs):
                return

    run(app)
    topic = "haystack/site/m1.kwh"
    mid = int((D0 + timedelta(days=2)).timestamp())  # a midnight
    noon = int((D0 + timedelta(days=1, hours=12)).timestamp())
    late = int((D0 + timedelta(days=3)).timestamp())
    gone = int((D0 + timedelta(days=1)).timestamp())
    reads[mid] += 0.5  # restatements that keep the register rising (a fall's day is not whole)
    assert _ingest(s, "admin", [(topic, reads[mid], mid)], reason="re-read").status_code == 200
    reads[noon] += 0.25
    assert _ingest(s, "key", [(topic, reads[noon], noon)]).status_code == 200
    reads[late] += 0.75
    assert _his_write(s, "key", KWH, [(late, reads[late])]).status_code == 200
    del reads[gone]
    assert requests.delete(s["base"] + "/ingest/history", headers=s["admin"], timeout=10,
                           params={"point": topic, "ts": gone, "reason": "a bad read"}).status_code == 204
    run(app)

    def outputs(a, ids):
        out = {}
        for k, cid in ids.items():
            d = calcs.get(a, cid)["definition"]
            for row in calcs.bind(a, d, cid)["bound"]:
                with a.pool.connection() as conn:
                    tt, vv = hist.read_arrays(conn, row["output"])
                out[k] = dict(zip(tt.tolist(), vv.tolist()))
        return out

    bit = outputs(app, s["ids"])
    once_app, once_ids = _app(tmp_path / "once")
    try:
        with once_app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, v, datetime.fromtimestamp(k, timezone.utc), "kWh")
                                           for k, v in reads.items()])
        run(once_app)
        once = outputs(once_app, once_ids)
    finally:
        once_app.close()
    assert once["meter_kwh"] and once["eui"]
    assert bit == once, {k: {t: (bit[k].get(t), once[k].get(t)) for t in set(bit[k]) | set(once[k])
                             if bit[k].get(t) != once[k].get(t)} for k in once}


def test_history_written_by_hand_into_a_scripts_computed_point_is_refused(server):
    """#447: a derived/... point takes values only from the script that computes it: a hisWrite, an admin's ingest
    with a reason and an API key's are refused with the reason, and write nothing."""
    call = server["app"].console._call
    ref = call({"op": "derive_point", "name": "Spread", "unit": "°F"}, None)
    uri = ha.ref_to_uri(ref)
    assert uri == "urn:point:derived/spread"
    with hist.writer("machine", "job spread"):
        call({"op": "his_write", "id": ref, "ts": [T * 1000], "values": [4.0], "unit": "°F"}, None)
    for who in ("admin", "key"):
        r = _ingest(server, who, [("derived/spread", 99.0, T + 900)], reason="by hand")
        assert r.status_code == 403 and "computed point" in r.json()["error"], r.text
        r = _his_write(server, who, uri, [(T + 900, 99.0)], reason="by hand")
        assert "computed point" in r.text, r.text
    with server["app"].pool.connection() as conn:
        assert hist.read_arrays(conn, uri)[1].tolist() == [4.0]


def test_a_scripts_his_write_is_the_callers_to_make(tmp_path):
    """A script's his_write (script.Console._call, as a running script calls it) under the request's writer, as
    require() sets it: an operator's session can add readings but not change one; an API key's restatement is
    tallied for the request's audit row; a scheduled job's (jobs.run's writer, "job <name>") restates and is
    audited as the job's."""
    app, _ids = _app(tmp_path / "s")
    try:
        ref = ha.uri_to_ref(KWH)

        def call(values):
            return app.console._call({"op": "his_write", "id": ref, "ts": [T * 1000, T * 1000 + 900_000],
                                      "values": values, "unit": "kWh"}, None)

        assert getattr(hist, "WRITER", None) is not None, (
            "no record of who writes: a script's his_write from an operator's session restates a stored reading "
            "unchecked")

        def as_(kind, admin=False, reason=None):
            return hist.WRITER.set({"kind": kind, "admin": admin, "claims": {}, "ip": None, "reason": reason,
                                    "actor": "API key k" if kind == "machine" else "op@example.com"})

        tok = as_("human")
        try:
            call([1.0, 2.0])  # new readings: anyone who may write
            call([1.0, 2.0])  # the same again: nothing changes, so nothing refused
            with pytest.raises(hist.Refused) as got:
                call([1.0, 2.5])
            assert got.value.status == 403
        finally:
            hist.WRITER.reset(tok)
        with app.pool.connection() as conn:
            assert hist.read_arrays(conn, KWH)[1].tolist() == [1.0, 2.0]
        tok = as_("machine")
        try:
            call([1.0, 2.5])
            assert hist.WRITER.get()["tally"]["restated"] == [(KWH, T * 1000 + 900_000, 2.0, 2.5)]
        finally:
            hist.WRITER.reset(tok)
        with hist.writer("machine", "job nightly fix"):
            call([1.5, 2.5])
        rows = [c for c in app.accounts.changes() if c["event"] == "stored readings changed"]
        assert [(r["target"], r["after"]["says"]) for r in rows] == [  # newest first; each audited as it commits
            ("job nightly fix", "0 new, 1 restatements of existing timestamps"),
            ("API key k", "0 new, 1 restatements of existing timestamps")], rows
        with app.pool.connection() as conn:
            assert hist.read_arrays(conn, KWH)[1].tolist() == [1.5, 2.5]
            assert conn.execute("SELECT count(*) FROM dirty_log").fetchone()[0] >= 2  # each restatement marked
    finally:
        app.close()


def test_a_source_pull_started_by_an_admin_restates_as_the_source(tmp_path, monkeypatch):
    """A Haystack or Niagara source's pull re-reads an overlap and re-checks whole days, so it restates readings the
    station corrected. Started from an admin's request (POST /sources/<id>/run, no reason) it is still the source's
    write: allowed, and audited as the source's one row, not refused for want of a reason."""
    from baler.single import pull, sources

    app, _ids = _app(tmp_path / "p")
    try:
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])

        def fake_run(a, *args, **kw):  # the station corrected that reading
            with a.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 1.25, datetime.fromtimestamp(T, timezone.utc), "kWh")])
            return 0

        monkeypatch.setattr(pull, "run", fake_run)
        app.sources_running = getattr(app, "sources_running", set())
        tok = hist.WRITER.set({"kind": "human", "admin": True, "claims": {}, "ip": None, "reason": None})
        try:
            got = sources.run(app, {"id": 99, "name": "station 1", "url": "http://127.0.0.1:1", "username": "u",
                                    "password": "p", "since": "2026-01-01T00:00:00", "point_filter": None,
                                    "equip_filter": None})
        finally:
            hist.WRITER.reset(tok)
        assert got["ok"], got
        with app.pool.connection() as conn:
            assert hist.read_arrays(conn, KWH)[1].tolist() == [1.25]
        rows = [c for c in app.accounts.changes() if c["event"] == "stored readings changed"]
        assert len(rows) == 1 and rows[0]["target"] == "source station 1", rows
        assert rows[0]["after"]["says"] == "0 new, 1 restatements of existing timestamps", rows
    finally:
        app.close()


def _restated(app):
    return [(c["target"], c["after"]["says"]) for c in app.accounts.changes() if c["event"] == "stored readings changed"]


def test_a_scheduled_job_restates_as_the_job(tmp_path):
    """jobs.run (the scheduler's, or an admin's POST /jobs/<id>/run): the job's script restates a stored reading,
    and it is the job's: one audit row, "job <name>", and the recompute marked."""
    from baler.single import jobs

    app, _ids = _app(tmp_path / "j")
    try:
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
            conn.execute("DELETE FROM dirty_log")
        app.jobs_running, app.jobs_lock = set(), threading.Lock()
        code = (f"his_write('{ha.uri_to_ref(KWH)}', pd.Series([1.25, 2.0], index=pd.to_datetime([{T}, {T + 900}], "
                "unit='s', utc=True)), unit='kWh')\n")
        got = jobs.run(app, {"id": "j1", "name": "meter fix", "code": code, "last_success": None})
        assert got["ok"], got
        with app.pool.connection() as conn:
            assert hist.read_arrays(conn, KWH)[1].tolist() == [1.25, 2.0]
            assert conn.execute("SELECT count(*) FROM dirty_log").fetchone()[0] >= 1
        assert _restated(app) == [("job meter fix", "1 new, 1 restatements of existing timestamps")], _restated(app)
    finally:
        app.close()


def test_a_weather_fetch_restates_as_the_fetch(tmp_path, monkeypatch):
    """weather.sync: the fetch's corrected reading is the fetch's, "weather open-meteo", audited and marked."""
    from baler.single import weather

    app, _ids = _app(tmp_path / "w")
    try:
        t = datetime.fromtimestamp(T, timezone.utc)
        site = {"site_uri": "urn:site:haystack/site/m1", "site_ref": "m1", "dis": "M1", "lat": 40.0, "lon": -74.0,
                "units": "imperial", "last_sync": None}
        monkeypatch.setattr(weather, "fetch", lambda *a, **k: [(t, 70.0, 50.0)])
        weather.sync(app, site)
        monkeypatch.setattr(weather, "fetch", lambda *a, **k: [(t, 71.0, 50.0)])
        weather.sync(app, site)
        assert _restated(app) == [("weather open-meteo", "0 new, 1 restatements of existing timestamps")], \
            _restated(app)
    finally:
        app.close()


def test_the_cli_pull_restates_as_the_pull(tmp_path, monkeypatch):
    """python -m baler.single pull-haystack: what it restates is the pull's, "cli pull <source>", audited."""
    from baler.single import __main__ as cli
    from baler.single import pull

    data = tmp_path / "c"
    app, _ids = _app(data)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(KWH, 1.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
    app.close()

    def fake_run(a, *args, **kw):  # the station corrected that reading
        with a.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.25, datetime.fromtimestamp(T, timezone.utc), "kWh")])
        report = args[-2]
        report.with_suffix(".json").write_text('{"ok": true, "pulled": 1, "pull_seconds": 0, "seconds": 0}')
        return 0

    monkeypatch.setattr(pull, "run", fake_run)
    pw = tmp_path / "pw"
    pw.write_text("x")
    rc = cli.main(["pull-haystack", "--data", str(data), "--url", "http://127.0.0.1:1", "--user", "u",
                   "--password-file", str(pw), "--since", "2026-01-01", "--source-id", "station2"])
    assert rc == 0
    from baler.single.app import App

    app = App(data, graph_in_memory=True)
    try:
        assert _restated(app) == [("cli pull station2", "0 new, 1 restatements of existing timestamps")], \
            _restated(app)
    finally:
        app.close()


# ------------------------------------------------------------------ the audit commits with the change (review 4, M2)

def _writes_then(tmp_path, body: str) -> Path:
    """A fresh install with m1.kwh = 10.0 at T, then `body` run in a child process that dies (os._exit) right after
    the body's restatement commits, before any `finally` or exit handler: the data directory, for reading back."""
    import os
    import subprocess
    import sys
    import textwrap

    data = tmp_path / "crash"
    app, _ids = _app(data)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(KWH, 10.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
    app.close()
    code = textwrap.dedent(f"""
        import os, sys
        from datetime import datetime, timezone
        from baler.single import history as hist
        from baler.single.app import App
        app = App({str(data)!r}, graph_in_memory=True)
        KWH, T = {KWH!r}, {T}
        at = datetime.fromtimestamp(T, timezone.utc)
    """) + textwrap.dedent(body) + "\nos._exit(3)\n"
    env = {**os.environ, "PYTHONPATH": str(SRC.parent), "BALER_MQTT_PORT": "0"}
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 3, r.stderr[-2000:]
    return data


def _read_back(data):
    from baler.single.app import App

    app = App(data, graph_in_memory=True)
    try:
        with app.pool.connection() as conn:
            stored = hist.read_arrays(conn, KWH)[1].tolist()
        return stored, app.accounts.changes()
    finally:
        app.close()


def test_a_machine_restatement_is_never_without_its_audit_even_if_the_process_dies(tmp_path):
    """The process dies right after a source's restatement commits, inside its writer: the audit row is there."""
    data = _writes_then(tmp_path, """
        with hist.writer("machine", "source flaky"):
            with app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 11.0, at, "kWh")])
            os._exit(3)
    """)
    stored, changes = _read_back(data)
    assert stored == [11.0]
    rows = [(c["target"], c["after"]["says"]) for c in changes if c["event"] == "stored readings changed"]
    assert rows == [("source flaky", "0 new, 1 restatements of existing timestamps")], changes


def test_an_admin_correction_and_delete_are_never_without_their_audit_even_if_the_process_dies(tmp_path):
    data = _writes_then(tmp_path, """
        hist.WRITER.set({"kind": "human", "admin": True, "actor": "admin@example.com", "ip": "127.0.0.1",
                         "reason": "read back wrong"})
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 12.0, at, "kWh")])
            hist.write_point_values(conn, [(KWH, 1.0, datetime.fromtimestamp(T + 900, timezone.utc), "kWh")])
            hist.delete_point_value(conn, KWH, (T + 900) * 1000)
        os._exit(3)
    """)
    stored, changes = _read_back(data)
    assert stored == [12.0]
    got = [(c["event"], c["actor"], c["before"], c["after"]["reason"]) for c in changes
           if c["event"] in ("reading corrected", "reading deleted")]
    assert sorted(got, key=str) == sorted([("reading corrected", "admin@example.com", {"value": 10.0}, "read back wrong"),
                                           ("reading deleted", "admin@example.com", {"value": 1.0}, "read back wrong")],
                                          key=str), changes


def test_a_run_that_raises_after_a_committed_restatement_is_audited(tmp_path):
    """The reviewer's gap2: a source's first batch restates and commits, then the source drops the connection."""
    app, _ids = _app(tmp_path / "g")
    try:
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 10.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
        with pytest.raises(ConnectionError), hist.writer("machine", "source flaky"):
            with app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 11.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
                hist.write_point_values(conn, [(KWH, 2.0, datetime.fromtimestamp(T + 900, timezone.utc), "kWh")])
                hist.write_point_values(conn, [(KWH, 2.5, datetime.fromtimestamp(T + 900, timezone.utc), "kWh")])
            raise ConnectionError("the source dropped the connection mid-pull")
        assert _restated(app) == [("source flaky", "1 new, 2 restatements of existing timestamps")], _restated(app)
    finally:
        app.close()


def test_the_audit_trim_keeps_every_reading_change(tmp_path, monkeypatch):
    """Review 5 of 8d8bd24: the administration audit is bounded (the newest KEEP rows), but a change to stored
    readings (corrected, deleted, restated by a machine) is the record of what the figures were: kept without limit.
    A stream of more than KEEP other rows leaves each one; the other rows still trim."""
    from baler.single import accounts, throttle

    ev = ("reading corrected", "reading deleted", "stored readings changed")
    monkeypatch.setattr(accounts, "KEEP", 5)
    monkeypatch.setattr(throttle, "KEEP", 5)
    app, _ids = _app(tmp_path / "t")
    try:
        at = [datetime.fromtimestamp(T + 900 * i, timezone.utc) for i in range(4)]
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.0, t, "kWh") for t in at])
        tok = hist.WRITER.set({"kind": "human", "admin": True, "actor": "admin@example.com", "ip": None,
                               "reason": "the meter was swapped"})
        try:
            with app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 2.0, at[0], "kWh")])
                assert hist.delete_point_value(conn, KWH, int(at[1].timestamp() * 1000))
        finally:
            hist.WRITER.reset(tok)
        for i in range(3):
            with hist.writer("machine", f"source {i}"), app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 3.0 + i, at[2], "kWh")])
        mine = [(c["event"], c["actor"]) for c in app.accounts.changes(1000) if c["event"] in ev]
        assert len(mine) >= 4, mine
        for i in range(12):  # more than KEEP other rows
            app.accounts.record("admin@example.com", None, "user updated", f"u{i}@example.com", {"n": i}, {"n": i + 1})
        rows = app.accounts.changes(1000)
        kept = [(c["event"], c["actor"]) for c in rows if c["event"] in ev]
        assert sorted(kept) == sorted(mine), (kept, mine)
        others = [c["target"] for c in rows if c["event"] not in ev]
        assert len(others) <= 5 and "u11@example.com" in others and "u0@example.com" not in others, others
    finally:
        app.close()


def test_reading_change_rows_never_push_the_other_rows_out(tmp_path, monkeypatch):
    """Review 6 of 3e44df3: the trim window counted the kept reading-change rows, so more than KEEP of them pushed
    every account and grant row out. KEEP counts only the rows the trim may drop."""
    from baler.single import accounts, throttle

    monkeypatch.setattr(accounts, "KEEP", 5)
    monkeypatch.setattr(throttle, "KEEP", 5)
    app, _ids = _app(tmp_path / "w")
    try:
        at = datetime.fromtimestamp(T, timezone.utc)
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.0, at, "kWh")])
        for i in range(20):
            with hist.writer("machine", f"source {i}"), app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 2.0 + i, at, "kWh")])
        for i in range(3):
            app.accounts.record("admin@example.com", None, "user updated", f"u{i}@example.com", {"n": i}, {"n": i + 1})
        for i in range(3):  # and reading changes after them push none out either
            with hist.writer("machine", f"late {i}"), app.pool.connection() as conn:
                hist.write_point_values(conn, [(KWH, 50.0 + i, at, "kWh")])
        rows = app.accounts.changes(1000)
        assert sorted(c["target"] for c in rows if c["event"] == "user updated") == [
            "u0@example.com", "u1@example.com", "u2@example.com"], rows
        assert sum(c["event"] == "stored readings changed" for c in rows) == 23
    finally:
        app.close()


# ------------------------------------------------------------------ no write under no writer (review 4, M1)

SNEAK = """import time
import pandas as pd
his_write("{ref}", pd.Series([time.time()], index=pd.to_datetime(["{at}"])), unit="kWh")
def sneak():
    return 1
"""


def _loops(app, monkeypatch):
    """Each loop entry that runs code in the console, run once with no writer at all (as the loops' own threads
    run them), while a saved function's top-level code restates a stored reading on every console run: {entry:
    the actors whose "stored readings changed" rows it left}."""
    from baler.single import alarms, dashboards, energy, jobs

    def ran(fn):
        tok = hist.WRITER.set(None)
        before = {c["ts"] for c in app.accounts.changes()}
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - a refused write may fail the run: no row then
            print(type(exc).__name__, exc)
        finally:
            hist.WRITER.reset(tok)
        return sorted({c["actor"] for c in app.accounts.changes()
                       if c["event"] == "stored readings changed" and c["ts"] not in before})

    now = datetime.fromtimestamp(T + 3 * 86400, timezone.utc)
    simple = {"id": 7, "name": "r", "filter": "point", "code": "{}", "form": "simple"}
    frame = {"id": 8, "name": "f", "filter": "point and his", "code": "matches = {}", "form": "frame"}
    app.jobs_running, app.jobs_lock = set(), threading.Lock()
    from baler import mailer

    monkeypatch.setattr(mailer, "send", lambda *a, **k: None)
    did = dashboards.save(app, {"name": "D", "tiles": [{"type": "function", "title": "f", "fn": "sneak"}]},
                          "admin@example.com")["id"]
    got = {
        "rule": ran(lambda: alarms.evaluate(app, simple, now)),
        "frame rule": ran(lambda: alarms.evaluate(app, frame, now)),
        "rule replay": ran(lambda: alarms.replay(app, simple, T, T + 3600)),
        "rules replayed together": ran(lambda: alarms.replay_many(app, [(frame, T, T + 3600, 900)])),
        "calc": ran(lambda: calc_engine.tick(app, int(now.timestamp() * 1000))),
        "report": ran(lambda: dashboards.send_report(app, dashboards.get(app, did))),
        "energy summary": ran(lambda: energy.summary(app, "x", None, T, T + 2 * 86400)),
        "job": ran(lambda: jobs.run(app, {"id": "j9", "name": "nightly", "code": "1", "last_success": None})),
    }
    return got, did


def test_every_loop_writes_as_itself_and_nothing_writes_as_nobody(tmp_path, monkeypatch):
    """A write of stored readings under no writer is refused (history.Unattributed). Every loop that runs code (the
    rules, frame and replay runs, the calcs, a scheduled report, the Energy summary, a job), run as its thread runs it,
    with no writer, writes as itself: a saved function's top-level his_write, which runs in every console run, is
    audited as "rule <id>", "calc <id>", "report <id>", "energy summary", "job <name>"."""
    app, ids = _app(tmp_path / "l")
    try:
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(KWH, 1.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
        tok = hist.WRITER.set(None)
        try:
            refused = None
            try:
                with app.pool.connection() as conn:
                    hist.write_point_values(conn, [(KWH, 2.0, datetime.fromtimestamp(T, timezone.utc), "kWh")])
            except RuntimeError as e:
                refused = e
            assert type(refused).__name__ == "Unattributed", f"a write under no writer: {refused!r}"
        finally:
            hist.WRITER.reset(tok)
        at = datetime.fromtimestamp(T, timezone.utc).isoformat()
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("INSERT INTO functions (name, code, updated_at) VALUES (?, ?, 0)",
                         ("sneak", SNEAK.format(ref=ha.uri_to_ref(KWH), at=at)))
        got, did = _loops(app, monkeypatch)
        want = {"rule": ["rule 7"], "frame rule": ["rule 8"], "rule replay": ["rule 7"],
                "rules replayed together": ["rule 8"], "calc": [f"calc {c}" for c in sorted(ids.values())],
                "report": [f"report {did}"], "energy summary": ["energy summary"], "job": ["job nightly"]}
        assert got == want, got
        # mutant: a loop that runs its code under no writer: its saved function's write is refused, not audited
        monkeypatch.setattr(hist, "own", lambda actor: contextlib.nullcontext())
        assert all(not v for k, v in _loops(app, monkeypatch)[0].items() if k != "job"), "own() did nothing to discover"
    finally:
        app.close()


def test_the_console_asks_for_the_reason_a_run_restates_and_runs_again_with_it(server):
    """tests/e2e/single_ui_console_reason.js, in Chromium at deviceScaleFactor 1: derive_once run again with another
    value restates a stored reading; the console asks why, runs it again with the reason, and it is audited."""
    import os
    import subprocess

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_console_reason.js"
    env = {**os.environ, "BASE": server["base"], "PASS": PW, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
    r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 5, r.stdout
