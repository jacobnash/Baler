"""The console's help for a person who knows SkySpark/Axon (baler.single.console_ref, runner, script):
the function reference (every console name, an example that runs, the Axon it replaces), help() that answers at
once, hints when a Haystack filter is written outside its quotes or compares a marker with false, a note when the
last line is an assignment, convert() between units at read time, and an Axon line run as its Python
translation. Through the real console (worker process and all) on the benchmark dataset's small shape, with a
week of history up to now so the examples' spans (yesterday, pastWeek) have data."""

from __future__ import annotations

import json
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "bench"))
import dataset

PW = "console-help-pass-9"


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("console-help"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts = dataset.timestamps(now - timedelta(days=8), now)
    stamps = [datetime.fromtimestamp(int(t), timezone.utc) for t in ts]
    with a.pool.connection() as conn:
        for rec in dataset.point_records(dataset.SMALL):
            vals = dataset.series(rec, ts).tolist()
            hist.write_point_values(conn, [(f"urn:point:haystack/site/{rec['bid']}", v, t)
                                           for t, v in zip(stamps, vals)])
    a.accounts.create_user("console-help@example.com", PW, "admin")
    yield a
    a.close()


def run(app, code, wall_s=60):
    return app.console.run(code, None, wall_s=wall_s, sandboxed=False)


# ------------------------------------------------------------------ 1. the function reference

def test_every_name_the_console_exposes_has_a_reference_entry_with_an_example(app):
    from baler.single.console_ref import NAMES, REFERENCE

    got = run(app, "sorted(k for k in globals() if not k.startswith('__'))")
    assert got["ok"], got
    assert set(got["value"]) == set(NAMES), "the console's names and the reference differ"
    for e in REFERENCE:
        assert e["summary"].strip() and "\n" not in e["summary"], e["name"]
        assert e["example"].strip(), e["name"]
        assert "axon" in e and "call" in e, e["name"]
    axon = {e["name"]: e["axon"] for e in REFERENCE}
    assert axon["read_all"] == "readAll" and axon["his_read"] == "hisRead" and axon["rollup"] == "hisRollup"


def _ref_names():
    try:
        from baler.single.console_ref import NAMES
    except ImportError:  # before the reference existed: one case that fails
        return ["(no reference)"]
    return NAMES


@pytest.mark.parametrize("name", _ref_names())
def test_each_reference_example_runs_on_test_data(app, name):
    from baler.single.console_ref import BY_NAME

    got = run(app, BY_NAME[name]["example"])
    assert got["ok"], (name, got.get("error"), got.get("traceback"))


def test_the_reference_is_served_to_admins(app):
    with _served(app) as (base, s):
        r = s.get(base + "/script/reference")
        assert r.status_code == 200
        assert {e["name"] for e in r.json()} >= {"read_all", "his_read", "convert", "help"}


# ------------------------------------------------------------------ 4. help() answers at once

def test_bare_help_returns_the_list_at_once_instead_of_waiting_for_input(app):
    got = run(app, "help()", wall_s=15)
    assert got["ok"], got.get("error")
    assert got["seconds"] < 5
    assert "read_all" in got["value"] and "readAll" in got["value"] and "Function reference" in got["value"]


def test_help_on_a_function_says_what_it_does_its_axon_name_and_an_example(app):
    for code in ("help(his_read)", "help('hisRead')"):
        got = run(app, code, wall_s=15)
        assert got["ok"], got.get("error")
        assert "hisRead" in got["value"] and "Example" in got["value"] and "his_read(" in got["value"], code
    got = run(app, "help(pd.Timestamp.now)", wall_s=15)
    assert got["ok"] and "Timestamp" in got["value"]


def test_input_ends_at_once_instead_of_reading_the_job_pipe(app):
    got = run(app, "input()", wall_s=15)
    assert not got["ok"] and got["error"].startswith("EOFError") and got["seconds"] < 5


# ------------------------------------------------------------------ 2. a filter outside its quotes

@pytest.mark.parametrize("code,fix", [
    ("read_all(ahu and equip)", "read_all('ahu and equip')"),
    ("read_all('ahu') and equip", "read_all('ahu and equip')"),
    ("read_all('ahu') and not airHandlingEquip", "read_all('ahu and not airHandlingEquip')"),
    ("read(site)", "read('site')"),
    ("read_all(siteRef==@s1)", "read_all('siteRef==@s1')"),
])
def test_a_filter_outside_its_quotes_gets_a_plain_hint(app, code, fix):
    got = run(app, code)
    assert not got["ok"]
    assert any(n.startswith(f"Haystack filters go inside quotes: {fix}") for n in got.get("notes", [])), got


def test_an_unrelated_name_error_gets_no_filter_hint(app):
    for code in ("x = read_all('ahu')\nlen(y)", "read_all('ahu') and read_all('site')", "read_all('ahu') or len(y)"):
        got = run(app, code)
        assert not got["ok"], code
        assert not any("quotes" in n for n in got.get("notes", [])), (code, got.get("notes"))
    got = run(app, "flt = 'ahu'\nread_all(filt)")
    assert any("(if filt is a tag, not a variable)" in n for n in got.get("notes", [])), got


# ------------------------------------------------------------------ 3. marker == false

def test_a_marker_compared_with_false_says_write_not_marker(app):
    got = run(app, "len(read_all('ahu and airHandlingEquip == false'))")
    assert got["ok"] and got["value"] == 0
    assert any("`not airHandlingEquip`" in n for n in got.get("notes", [])), got
    got = run(app, "read('equip and equipRef->ahu == true')")
    assert any("`equipRef->ahu`" in n for n in got.get("notes", [])), got


def test_a_filter_that_matches_gets_no_marker_warning(app):
    got = run(app, "len(read_all('ahu and not airHandlingEquip == false or ahu'))")
    assert got["ok"] and got["value"] > 0 and not got.get("notes")


# ------------------------------------------------------------------ 5. the last line an assignment

def test_a_last_line_assignment_says_how_to_see_it(app):
    got = run(app, "out = read_all('site')")
    assert got["ok"] and got["kind"] == "none"
    assert got.get("notes") == ["The last line is an assignment, so nothing is shown: add `out` on its own line "
                                "to see it."]
    for code in ("out = read_all('site')\nout", "result = read_all('site')"):
        got = run(app, code)
        assert got["ok"] and got["kind"] == "table" and not got.get("notes"), code


# ------------------------------------------------------------------ 7. convert, read-time only

DAT = "read_all('discharge and air and temp and sensor and equipRef->ahu')"


def test_convert_gives_the_values_in_the_target_unit_and_labels_them(app):
    got = run(app, f"df = his_read({DAT}, 'yesterday')\n"
                   "c = convert(df, 'degC')\n"
                   "float(((df.iloc[:, 0] - 32) * 5 / 9 - c.iloc[:, 0]).abs().max())")
    assert got["ok"], got.get("traceback")
    assert got["value"] < 1e-9
    got = run(app, f"convert(his_read({DAT}, 'yesterday'), 'degC')")
    assert got["ok"] and set(got["units"]) == {"°C"} and got["rows"]
    got = run(app, "convert(72, 'degC', 'degF')")
    assert got["ok"] and abs(got["value"] - 22.2222222) < 1e-6


def test_convert_knows_a_unit_only_while_the_values_are_as_read(app):
    """Arithmetic, a diff or a count makes values the unit read no longer describes: convert then needs frm, and the
    console's headings drop the unit; a selection, a slice or a rollup mean keeps it."""
    df = f"df = his_read({DAT}, 'yesterday')\n"
    for code in ("convert(df - 32, 'degC')", "convert(df.diff(), 'degC')", "convert(rollup(df, '1h', 'count'), 'degC')",
                 "convert(df.iloc[:, 0] * 2, 'degC')"):
        got = run(app, df + code)
        assert not got["ok"] and "has no unit" in got["error"], (code, got.get("error"))
    got = run(app, df + "df - 32")
    assert got["ok"] and "units" not in got
    for code in ("convert(df.head(3)[[df.columns[0]]], 'degC')", "convert(df.iloc[:, 0], 'degC')",
                 "convert(rollup(df, '1h', 'mean'), 'degC')", "convert(df - 32, 'degC', frm='degF')",
                 "convert(convert(df, 'degC'), 'K')"):
        got = run(app, df + code)
        assert got["ok"] and set(got["units"]) == {"K" if "'K'" in code else "°C"}, (code, got.get("error"))
    got = run(app, df + "rollup(df, '1h', 'max')")
    assert got["ok"] and set(got["units"]) == {"°F"}


def test_convert_refuses_a_frm_that_contradicts_the_point_s_unit(app):
    got = run(app, f"convert(his_read({DAT}, 'yesterday'), 'K', frm='degC')")
    assert not got["ok"] and "not degC" in got["error"], got["error"]


def test_convert_refuses_units_that_measure_different_things(app):
    got = run(app, "convert(his_read(read_all('discharge and air and pressure and sensor and equipRef->ahu'), "
                   "'yesterday'), 'degC')")
    assert not got["ok"] and "doesn't convert to °C" in got["error"], got["error"]
    got = run(app, "convert(72, 'degC')")
    assert not got["ok"] and "has no unit" in got["error"]
    got = run(app, "convert(72, 'furlongs', 'degF')")
    assert not got["ok"] and "unknown unit" in got["error"]


def test_convert_leaves_stored_history_and_the_point_s_unit_as_they_are(app):
    from baler import haystack_api as ha
    from baler.single import history as hist

    rec = app.backend.read_filter("discharge and air and temp and sensor and equipRef->ahu", 1)[0]
    uri = ha.ref_to_uri(rec["id"].id)
    with app.pool.connection() as conn:
        before = hist.read_arrays(conn, uri, 0, 2**62)
    got = run(app, f"convert(his_read(read('id==@{rec['id'].id}'), 'pastWeek'), 'K')")
    assert got["ok"] and got["units"] == ["K"]
    after_rec = app.backend.read_filter(f"id==@{rec['id'].id}", 1)[0]
    with app.pool.connection() as conn:
        after = hist.read_arrays(conn, uri, 0, 2**62)
    assert after_rec.get("unit") == rec.get("unit") == "°F" and "srcUnit" not in after_rec
    assert list(before[0]) == list(after[0]) and list(before[1]) == list(after[1])


# ------------------------------------------------------------------ 8. an Axon line, run as its Python

class _served:
    def __init__(self, app):
        self.app = app

    def __enter__(self):
        from baler.single.app import make_server

        self.srv = make_server(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        t = requests.post(base + "/auth/login", json={"email": "console-help@example.com", "password": PW})
        s = requests.Session()
        s.headers.update({"Authorization": "Bearer " + t.json()["token"], "Content-Type": "application/json"})
        return base, s

    def __exit__(self, *exc):
        self.srv.shutdown()


def test_an_axon_line_runs_as_its_python_and_shows_the_python(app):
    with _served(app) as (base, s):
        got = s.post(base + "/script/run", json={"code": "readAll(ahu and equip).size"}, timeout=120).json()
        assert got["ok"], got
        assert got["value"] == 4 and got["axon"]["ran"] and got["axon"]["python"] == 'len(read_all("ahu and equip"))'
        got = s.post(base + "/script/run", json={"code": "read(site)->dis"}, timeout=120).json()
        assert got["ok"] and got["value"] and got["axon"]["python"] == 'read("site")["dis"]', got
        # Python is never translated
        got = s.post(base + "/script/run", json={"code": "len(read_all('ahu and equip'))"}, timeout=120).json()
        assert got["ok"] and got["value"] == 4 and "axon" not in got


def test_axon_that_converts_only_partly_is_offered_not_run(app):
    with _served(app) as (base, s):
        got = s.post(base + "/script/run", json={"code": "readAll(ahu).hisFooBar()"}, timeout=120).json()
        assert not got["ok"] and got["axon"]["ran"] is False and "hisFooBar" in got["axon"]["python"]
        assert any("looks like Axon" in n for n in got["notes"])


def test_axon_that_writes_is_offered_not_run(app):
    with _served(app) as (base, s):
        got = s.post(base + "/script/run", json={"code": "hisWrite(hisRead(read(dat), yesterday), read(dat))"},
                     timeout=120).json()
    assert not got["ok"] and got["axon"]["ran"] is False and "his_write(" in got["axon"]["python"]
    assert any("may do more than read" in n for n in got["notes"])


def test_a_translator_failure_runs_the_code_as_typed(app, monkeypatch):
    from baler.single import axon_help

    def boom(_src):
        raise TypeError("translator bug")

    monkeypatch.setattr(axon_help, "to_python", boom)
    with _served(app) as (base, s):
        r = s.post(base + "/script/run", json={"code": "readAll(ahu)"}, timeout=120)
    assert r.status_code == 200 and "NameError" in r.json()["error"]


def test_translated_axon_goes_through_the_same_run_as_typed_code(app, monkeypatch):
    """The route hands the translation to Console.run, as typed code: the same limits, checks and worker."""
    from baler.single import script

    seen = []
    real = script.Console.run

    def spy(self, code, claims, *a, **kw):
        seen.append((code, kw.get("sandboxed")))
        return real(self, code, claims, *a, **kw)

    monkeypatch.setattr(script.Console, "run", spy)
    with _served(app) as (base, s):
        got = s.post(base + "/script/run", json={"code": "readAll(site).size"}, timeout=120).json()
    assert got["ok"] and seen == [('len(read_all("site"))', False)]


# ------------------------------------------------------------------ 6. the Points page's filter box

def test_the_points_filter_box_is_labelled_a_haystack_filter_with_an_example():
    import baler.single

    STATIC = Path(baler.single.__file__).parent / "static"  # the package's own (tests/e2e: a browser run)
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    form = html.split('<form id="search-form"', 1)[1].split("</form>", 1)[0]
    assert '<label for="search"' in form and "Haystack filter" in form
    assert 'placeholder="e.g. point and temp and equipRef-&gt;ahu"' in form or "e.g. point and temp" in form
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "isn't a Haystack filter the server can read" in js and "filterError(e.message)" in js
    assert "markerTip(filter)" in js


def test_a_name_typed_into_the_points_box_is_looked_up_by_name():
    """'VAV-1-01' isn't a filter (the server says: unexpected '-1'): the box looks it up by name instead, and says
    so; nothing named so says the box takes a filter, with an example. In a browser: the hand-back's Playwright
    check (points-name-search.png)."""
    import baler.single

    static = Path(baler.single.__file__).parent / "static"
    js = (static / "app.js").read_text(encoding="utf-8")
    assert "looksLikeName(filter)" in js and "nameSearch(filter)" in js and "by name (not a Haystack filter)" in js
    assert "This box takes a Haystack filter, e.g. dis == " in js
    assert "or a name, e.g. VAV-1-01" in (static / "index.html").read_text(encoding="utf-8")

