"""Filter comparisons across every scalar kind (QA C1, C2), through /api/read:

- C1: `id==@ref` finds the record (it found nothing: a record's own id isn't in the ref index).
- C2: every scalar kind on the record's side (Number with and without a unit, Str, Bool, Ref, Date,
  Time, DateTime in two zones, Uri) against every kind of literal with every operator, checked
  against the rules written out here (Haxall's Filter): == same kind and value (a Number the same
  unit, a DateTime the same instant and zone); != the tag is there and isn't ==; an ordering only
  within a kind (Numbers of one unit, DateTimes by instant). An ordering of Bools or Refs is an
  error grid, not an empty answer. `mod > 2026-12-20T00:00:00Z UTC` matches every record with a mod.
- QA regression 7: a Date and a DateTime compare by the DateTime's own date in its zone (`mod > 2026-12-19`
  matches; Haxall answers false across kinds), and a Number comparison whose tag holds numbers but none in
  the literal's unit (`area > 100` against ft², `area > 100kg`) is an error grid saying so, not nothing.
"""

from __future__ import annotations

import operator
import threading
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

PW = "correct-horse-9"
NY = ZoneInfo("America/New_York")
SITE = "@s:site"
# (point name, its `v`, (kind, comparable, unit/tz)) - the record side
VALUES = {
    "num_f": ("72°F", ("number", 72.0, "°F")),
    "num": ("72", ("number", 72.0, None)),
    "str": ('"72"', ("str", "72", None)),
    "bool": ("T", ("bool", True, None)),
    "ref": (SITE, ("ref", "s:site", None)),
    "date": ("2026-12-20", ("date", date(2026, 12, 20), None)),
    "time": ("10:30:00", ("time", time(10, 30), None)),
    "dt_utc": ("2026-12-20T05:00:00Z UTC", ("datetime", datetime(2026, 12, 20, 5, tzinfo=timezone.utc), "UTC")),
    "dt_ny": ("2026-12-20T00:00:00-05:00 New_York", ("datetime", datetime(2026, 12, 20, tzinfo=NY), "New_York")),
    "uri": ("`http://example.com/a`", ("uri", "http://example.com/a", None)),
}
# literal text -> (kind, comparable, unit/tz)
LITERALS = {
    "72°F": ("number", 72.0, "°F"), "72": ("number", 72.0, None), "73": ("number", 73.0, None),
    '"72"': ("str", "72", None), '"8"': ("str", "8", None),
    "true": ("bool", True, None), "false": ("bool", False, None),
    SITE: ("ref", "s:site", None),
    "2026-12-20": ("date", date(2026, 12, 20), None), "2026-12-21": ("date", date(2026, 12, 21), None),
    "10:30:00": ("time", time(10, 30), None), "09:00:00": ("time", time(9), None),
    "2026-12-20T05:00:00Z UTC": ("datetime", datetime(2026, 12, 20, 5, tzinfo=timezone.utc), "UTC"),
    "2026-12-20T00:00:00-05:00 New_York": ("datetime", datetime(2026, 12, 20, tzinfo=NY), "New_York"),
    "2026-12-19T00:00:00Z UTC": ("datetime", datetime(2026, 12, 19, tzinfo=timezone.utc), "UTC"),
    "`http://example.com/a`": ("uri", "http://example.com/a", None), "`http://example.com/b`": ("uri", "http://example.com/b", None),
}
OPS = {"==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}


def expected(have, op, lit) -> bool:
    """The rules, written independently of the code under test."""
    hk, hv, hx = have
    lk, lv, lx = lit
    # QA regression 7 (Baler, not Haxall): a Date and a DateTime compare by the DateTime's date in its own zone
    if hk == "datetime" and lk == "date":
        hk, hv, hx = "date", hv.date(), None
    elif hk == "date" and lk == "datetime":
        lk, lv, lx = "date", lv.date(), None
    equal = hk == lk and hv == lv and (hk not in ("number", "datetime") or hx == lx)
    if op == "==":
        return equal
    if op == "!=":
        return not equal
    if hk != lk or (hk == "number" and hx != lx):
        return False
    return OPS[op](hv, lv)


def _zinc_records() -> str:
    lines = ['ver:"3.0"', "id,dis,site,equip,point,siteRef,equipRef,v,mod,area"]
    mod = "2026-12-20T05:00:00Z UTC"
    lines.append(f"{SITE},\"Site\",M,,,,,,{mod},")
    lines.append(f"@s:eq,\"Equip\",,M,,{SITE},,,{mod},")
    for name, (zinc, _) in VALUES.items():  # area: numbers all in °F (QA regression 7)
        lines.append(f"@s:{name},\"{name}\",,,M,{SITE},@s:eq,{zinc},{mod},{'72°F' if name == 'num_f' else ''}")
    return "\n".join(lines) + "\n"


@pytest.fixture(scope="module")
def api(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("kinds"), graph_in_memory=True)
    import_records(app.store, list(oh.decode_grid(_zinc_records(), "zinc").rows), "kinds")
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    app.accounts.create_user("op@example.com", PW, "operator")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {who: requests.post(base + "/auth/login", json={"email": f"{who}@example.com", "password": PW}).json()["token"]
           for who in ("viewer", "op")}

    def read(flt):
        r = requests.get(base + "/api/read", params={"filter": flt},
                         headers={"Authorization": f"Bearer {tok['viewer']}", "Accept": "application/json"})
        assert r.status_code == 200, r.text
        return r.json()
    # a reading each for two points: `mod` is when a point last had one
    for p in read("point")["rows"]:
        if p["dis"] in ("num", "str"):
            body = f'ver:"3.0" id:@{p["id"]["val"]}\nts,val\n2026-12-20T05:00:00Z UTC,1\n'
            r = requests.post(base + "/api/hisWrite", data=body.encode(),
                              headers={"Authorization": f"Bearer {tok['op']}", "Content-Type": "text/zinc"})
            assert r.status_code == 200 and "err" not in r.text.split("\n")[0], r.text
    yield read
    srv.shutdown()
    app.close()


def _dis(grid) -> set[str]:
    return {r["dis"] for r in grid.get("rows", [])}


def test_the_records_hold_every_kind(api):
    rows = {r["dis"]: r for r in api("point")["rows"]}
    assert set(rows) == set(VALUES), rows.keys()
    kinds = {n: (r["v"]["_kind"] if isinstance(r["v"], dict) else "number" if type(r["v"]) in (int, float) else type(r["v"]).__name__)
             for n, r in rows.items()}
    assert kinds == {"num_f": "number", "num": "number", "str": "str", "bool": "bool", "ref": "ref", "date": "date",
                     "time": "time", "dt_utc": "dateTime", "dt_ny": "dateTime", "uri": "uri"}, kinds


def test_id_equals_a_ref_finds_the_record(api):
    """C1."""
    point = api("point")["rows"][0]
    ref = point["id"]["val"]
    assert _dis(api(f"id==@{ref}")) == {point["dis"]}
    assert point["dis"] not in _dis(api(f"point and id!=@{ref}"))
    assert _dis(api(f"point and equipRef->id==@{api('equip')['rows'][0]['id']['val']}")) == set(VALUES)


def test_mod_after_a_datetime_matches_every_record_with_a_mod(api):
    """QA's own example: it answered nothing."""
    every = _dis(api("mod"))
    assert every == {"num", "str"}
    assert _dis(api("mod > 2026-12-20T00:00:00Z UTC")) == every
    assert _dis(api("mod == 2026-12-20T05:00:00Z UTC")) == every
    assert _dis(api("mod < 2026-12-20T00:00:00Z UTC")) == set()


@pytest.mark.parametrize("lit", list(LITERALS))
def test_every_kind_against_every_operator(api, lit):
    site = "@" + api("site")["rows"][0]["id"]["val"]  # the import namespaces ids: the site's own
    wrong = []
    for op in OPS:
        flt = f"point and v {op} {site if lit == SITE else lit}"
        grid = api(flt)
        if LITERALS[lit][0] in ("bool", "ref") and op not in ("==", "!="):
            if "err" not in grid.get("meta", {}) or "can't order" not in grid["meta"].get("dis", ""):
                wrong.append(f"{flt}: expected an error grid, got {grid.get('meta')} {_dis(grid)}")
            continue
        want = {name for name, (_, have) in VALUES.items() if expected(have, op, LITERALS[lit])}
        got = _dis(grid)
        if "err" in grid.get("meta", {}) or got != want:
            wrong.append(f"{flt}: got {sorted(got)} {grid.get('meta', {}).get('dis', '')}, want {sorted(want)}")
    assert not wrong, "\n".join(wrong)


def test_a_date_compares_with_a_datetimes_own_date_in_its_zone(api):
    """QA regression 7: `mod > 2026-12-20` answered nothing. mod is 2026-12-20T05:00Z UTC on both."""
    every = _dis(api("mod"))
    assert _dis(api("mod > 2026-12-19")) == every
    assert _dis(api("mod == 2026-12-20")) == every
    assert _dis(api("mod > 2026-12-20")) == set()
    # 2026-12-20T00:00 New_York is 05:00 UTC: its own date, the 20th, not UTC's
    assert _dis(api("point and v == 2026-12-20")) == {"date", "dt_utc", "dt_ny"}
    assert _dis(api("point and v < 2026-12-21")) == {"date", "dt_utc", "dt_ny"}


def test_a_number_in_no_unit_the_tag_holds_is_an_error_not_nothing(api):
    """`mod` aside, `v` holds 72°F and 72: either unit answers. A tag whose numbers are all °F answered
    nothing, silently, for `x > 70` or `x > 70kg`."""
    assert _dis(api("point and v > 71")) == {"num"} and _dis(api("point and v > 71°F")) == {"num_f"}
    for flt, unit in (("area > 70", "without a unit"), ("area > 70kg", "in kg")):
        g = api(flt)
        assert "err" in g["meta"], (flt, g)
        assert g["meta"]["dis"].startswith(f"bad request: area holds numbers in °F (1), none {unit}"), g["meta"]["dis"]
        assert "write area > 70°F" in g["meta"]["dis"]
    assert _dis(api("area > 70°F")) == {"num_f"}
