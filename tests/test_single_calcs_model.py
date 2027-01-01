"""Calculations step 1 (todo/calculations-design.md, revision 2): units, the definition, binding with
units checked and converted, the cycle check, versions, and the routes with their roles."""

from __future__ import annotations

import json
import re
import threading

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset

from baler.single import calcs, units

DT = {"filter": "discharge and air and temp and sensor", "unit": "°F"}
SP = {"filter": "discharge and air and temp and sp", "unit": "°F"}
SPREAD = {"name": "Discharge spread", "shape": "series", "targets": "ahu and equip",
          "inputs": {"dat": DT, "sp": SP}, "expr": "dat - sp", "unit": "Δ°F"}


# ------------------------------------------------------------------ units: the Haystack/Fantom database, worked by hand

@pytest.mark.parametrize(("v", "frm", "to", "want"), [
    (20, "°C", "°F", 68.0), (-40, "°F", "°C", -40.0), (0, "°C", "K", 273.15), (10, "Δ°C", "Δ°F", 18.0),
    (1, "tonref", "kW", 3.516853), (1, "kWh", "BTU", 3412.1416), (1, "therm", "kWh", 29.3071),
    (1000, "ft²", "m²", 92.903), (100, "cfm", "L/s", 47.194744), (1, "inH₂O", "Pa", 248.84), (1, "in/wc", "Pa", 248.84),
    (1, "psi", "kPa", 6.89473), (50, "%", "%", 50), (65, "degF", "°C", 18.3333333), (1, "kBTU/h", "kW", 0.29307107),
    (100, "gal/min", "L/s", 6.30901964), (3.412, "Btu/Wh", "COP", 1.0), (10, "°daysC", "°daysF", 18.0),
    (50, "%", "ppm", 500000), (1, "kWh/ft²", "kWh/m²", 10.763910),
])
def test_units_convert_as_worked_by_hand(v, frm, to, want):
    assert units.convert(v, frm, to) == pytest.approx(want, rel=2e-6)


def test_no_alias_hides_a_unit_the_database_has():
    by, _ = units._db()
    assert not [a for a in units.ALIASES if a in by]
    assert units.unit("ton").section == "mass" and units.unit("tons").symbol == "tonref"


def test_every_unit_in_the_haystack_database_resolves_by_each_of_its_names_with_its_own_factors():
    import re

    n_units, n_names = units.count()
    assert (n_units, n_names) == (458, 979)
    section = None
    for raw in units.FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        m = re.match(r"^--\s*(.+?)\s*\(", line)
        if m:
            section = m.group(1)
            continue
        parts = [p.strip() for p in line.split(";")]
        names = [x.strip() for x in parts[0].split(",") if x.strip()]
        for nm in names:
            u = units.unit(nm)
            assert u is not None and u.section == section, (nm, section)
            if u.names == names:  # a name two units share resolves to the first; that one's factors are checked
                assert u.scale == (float(parts[2]) if len(parts) > 2 and parts[2] else 1.0)
                assert u.offset == (float(parts[3]) if len(parts) > 3 and parts[3] else 0.0)


@pytest.mark.parametrize(("frm", "to", "says"), [
    ("°F", "%", "temperature against dimensionless"),
    ("°F", "Δ°C", "temperature against temperature differential"),  # same dimension in the file: kept apart
    ("kW", "kVA", "power against apparent power"),
    ("kWh", "kVARh", "energy against reactive energy"),
    ("USD", "EUR", "currency"),                       # the file has no factors: never 1:1
    ("kW/ton", "COP", "cooling efficiency"),          # the file's placeholder scale of 1
    ("%", "°daysC", "dimensionless against degree days"),
    ("pf", "%", "against dimensionless"),             # no scale in the file: only itself
    ("MBH", "kBTU/h", "MBH doesn't convert"),         # not in the database (thousand BTU/h in the US; the file's MBTU/h is a million)
    (None, "°F", "no unit doesn't convert to °F"),
])
def test_units_of_different_kinds_are_refused_with_both_named(frm, to, says):
    with pytest.raises(units.UnitError, match=re.escape(says)):
        units.factor(frm, to)


def test_a_difference_of_temperatures_is_a_delta_and_converts_by_the_scale_only():
    a, b = 70.0, 60.0  # °F
    assert units.difference("°F") == "Δ°F" and units.difference("°C") == "Δ°C" and units.difference("kW") == "kW"
    d = units.convert(a - b, units.difference("°F"), "Δ°C")
    assert d == pytest.approx(50 / 9)  # 10 Δ°F is 5.56 Δ°C ...
    assert units.convert(a, "°F", "°C") - units.convert(b, "°F", "°C") == pytest.approx(d)  # ... as converting each first gives
    assert units.convert(a - b, "°F", "°C") == pytest.approx(-12.22, abs=0.01)  # not this: what the offset would do


# ------------------------------------------------------------------ the definition

@pytest.mark.parametrize(("change", "says"), [
    ({"shape": "table"}, "Shape is one of series, periods, kpi"),
    ({"expr": "dat -"}, "Expression: SyntaxError"),
    ({"expr": "x = dat - sp\ny = x * 2"}, "ends by setting result"),
    ({"inputs": {}}, "Inputs: at least one, a line each as name = filter"),
    ({"inputs": {"result": DT}}, "input 'result'"),
    ({"inputs": {"dat": {"filter": "a", "ref": "b"}}}, "give one of filter, @ref, calc"),
    ({"shape": "kpi", "interval": "1h"}, "Interval 1day"),
    ({"params": {"band": {"type": "number", "default": 12, "min": 0, "max": 10}}}, "12 is outside 0–10"),
    ({"params": {"band": {"type": "number"}}}, "needs a default"),
    ({"params": {"dat": {"type": "number", "default": 1}}}, "both an input and a parameter"),
    ({"precision": 9}, "Decimals is 0 to 6"),
    ({"fold": "median"}, "Fold is one of"),
])
def test_a_definition_that_is_wrong_says_what(change, says):
    with pytest.raises(calcs.CalcError, match=says.replace("(", r"\(").replace(")", r"\)")):
        calcs.parse({**SPREAD, **change})


@pytest.mark.parametrize(("change", "says"), [
    ({"pick": "all"}, "Which points it takes (pick) is one of"),
    ({"refresh": 5}, "How often the calc runs (refresh) is seconds"),
    ({"quality": {"min_coverage": 2}}, "The share of an interval its readings must cover (quality min_coverage)"),
    ({"quality": {"mask_faulted": 1}}, "Whether readings in a fault are left out (quality mask_faulted)"),
    ({"quality": {"min_members": 2}}, "The share of its points that must report (quality min_members)"),
    ({"shape": "periods", "form": "hourly"}, "The rule's form (form) is one of frame, window"),
    ({"shape": "periods", "lookback_min": 0}, "how far back it looks (lookback_min)"),
    ({"shape": "periods", "step": 7}, "How often the rule is judged (step)"),
    ({"shape": "periods", "history_days": -1}, "How far back a new rule looks the first time (history_days)"),
    ({"shape": "periods", "cost_per_hour": -1}, "What an hour in fault costs (cost_per_hour)"),
    ({"shape": "periods", "lag_s": -1}, "so readings stamped before it have arrived (lag_s)"),
])
def test_a_save_error_says_in_words_what_the_field_is(change, says):
    """#622: a save error names what a field is in words, the field's own name after it in brackets, never the
    bare request field ("form is one of frame, window", "quality: min_coverage ...")."""
    base = {**SPREAD, "inputs": {}, "expr": "dat > 1"} if change.get("shape") == "periods" else SPREAD
    with pytest.raises(calcs.CalcError) as got:
        calcs.parse({**base, **change})
    assert says in str(got.value), str(got.value)
    assert str(got.value)[0].isupper(), str(got.value)


def test_a_definition_takes_keyword_arguments_and_named_steps():
    assert calcs.parse({**SPREAD, "expr": "(dat - sp).rolling(window=3).mean()"})["expr"].startswith("(dat")
    d = calcs.parse({**SPREAD, "expr": "gap = dat - sp\nresult = gap.where(gap > band)",
                     "params": {"band": {"type": "number", "unit": "Δ°F", "default": 2, "min": 0}}})
    assert d["params"]["band"] == {"type": "number", "doc": "", "unit": "Δ°F", "min": 0, "default": 2}
    assert d["quality"] == {"min_coverage": 0.9, "partial": "exclude", "mask_faulted": True}


# ------------------------------------------------------------------ binding, against the bench dataset

@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = json.loads(json.dumps(dataset.records(dataset.SMALL)))
    for r in recs:
        if r["id"]["val"] == "s2.ahu1.dat":
            r["unit"] = "°C"  # converts
        if r["id"]["val"] == "s2.ahu2.dat":
            r["unit"] = "%"   # doesn't
    recs = [r for r in recs if r["id"]["val"] != "s1.ahu2.datsp"]  # missing
    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    yield a
    a.close()


def test_binding_finds_each_targets_points_converts_units_and_says_why_one_is_left_out(app):
    got = calcs.bind(app, calcs.parse(SPREAD), calc_id=7)
    rows = {b["target"].rsplit(":", 1)[-1]: b for b in got["bound"]}
    assert got["targets"] == 4 and got["fits"] == 2, rows
    ok = rows["s1.ahu1"]
    assert ok["problems"] == [] and ok["inputs"]["dat"]["point"].endswith("s1.ahu1.dat")
    assert "convert" not in ok["inputs"]["dat"] and ok["output"] == "urn:point:calc/7/haystack:site:s1.ahu1"
    conv = rows["s2.ahu1"]["inputs"]["dat"]["convert"]
    assert conv["from"] == "°C" and conv["to"] == "°F"
    assert conv["scale"] * 20 + conv["offset"] == pytest.approx(68.0)
    assert rows["s1.ahu2"]["problems"] == ["no point for sp (discharge and air and temp and sp)"]
    assert rows["s2.ahu2"]["problems"] == ["dat: S2.AHU2 Discharge Air Temp is in %, not convertible to °F"]


def test_an_input_by_ref_and_one_from_another_calc(app):
    d = calcs.parse({**SPREAD, "inputs": {"dat": DT, "oat": "@urn:point:haystack~2Fsite~2Fs1.ahu1.oat", "spread": "calc:3"}, "expr": "dat - oat"})
    got = calcs.bind(app, d, calc_id=8)
    s21 = next(b for b in got["bound"] if b["target"].endswith("s2.ahu1"))
    assert s21["inputs"]["oat"]["point"].endswith("s1.ahu1.oat")
    assert s21["inputs"]["spread"] == {"calc": 3, "point": "urn:point:calc/3/haystack:site:s2.ahu1"}


# ------------------------------------------------------------------ store, versions, cycles

def test_a_cycle_is_refused_with_its_path(app):
    a = calcs.save(app, {**SPREAD, "name": "A"}, "admin@example.com")
    b = calcs.save(app, {**SPREAD, "name": "B", "inputs": {"x": f"calc:{a['id']}"}, "expr": "x * 2"}, "admin@example.com")
    with pytest.raises(calcs.CalcError, match=rf"cycle: A \(calc {a['id']}\) → B \(calc {b['id']}\) → A \(calc {a['id']}\)"):
        calcs.save(app, {**SPREAD, "id": a["id"], "name": "A", "inputs": {"y": f"calc:{b['id']}"}, "expr": "y"}, "admin@example.com")
    with pytest.raises(calcs.CalcError, match="input calc:99: no such calc"):
        calcs.save(app, {**SPREAD, "inputs": {"z": "calc:99"}, "expr": "z"}, "admin@example.com")
    with pytest.raises(calcs.CalcError, match=f"calc {b['id']} .* reads it"):
        calcs.delete(app, a["id"])


def test_every_save_is_a_version_and_one_with_stored_outputs_waits_as_pending(app):
    a = calcs.save(app, SPREAD, "admin@example.com")
    assert (a["version"], a["state"]) == (1, "current")
    b = calcs.save(app, {**SPREAD, "id": a["id"], "expr": "sp - dat", "note": "sign"}, "op@example.com")
    assert (b["version"], b["state"]) == (2, "current")
    with app.pool.connection() as conn:  # outputs stored by version 2
        conn.execute("INSERT INTO calc_spans VALUES (?, 't', 0, 86400, 2, 'h')", (a["id"],))
    c = calcs.save(app, {**SPREAD, "id": a["id"], "expr": "(sp - dat) * 1"}, "admin@example.com")
    assert (c["version"], c["state"]) == (3, "pending")
    got = calcs.get(app, a["id"])
    assert got["version"] == 2 and got["definition"]["expr"] == "sp - dat"
    assert [(v["version"], v["state"], v["saved_by"]) for v in got["versions"]] == [
        (1, "superseded", "admin@example.com"), (2, "current", "op@example.com"), (3, "pending", "admin@example.com")]


def test_the_routes_keep_to_roles_and_a_viewer_sees_no_expression(app):
    import requests

    from baler.single.app import make_server

    for role in ("admin", "viewer"):
        app.accounts.create_user(f"{role}@example.com", "correct-horse-9", role)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        def hdr(who):
            t = requests.post(base + "/auth/login", json={"email": who, "password": "correct-horse-9"}).json()["token"]
            return {"Authorization": "Bearer " + t}
        a, v = hdr("admin@example.com"), hdr("viewer@example.com")
        assert requests.post(base + "/calcs", headers=v, json=SPREAD).status_code == 403
        bound = requests.post(base + "/calcs/bind", headers=a, json=SPREAD).json()
        assert (bound["targets"], bound["fits"]) == (4, 2)
        r = requests.post(base + "/calcs", headers=a, json={**SPREAD, "shape": "table"})
        assert r.status_code == 400 and "Shape is one of" in r.json()["error"]
        cid = requests.post(base + "/calcs", headers=a, json=SPREAD).json()["id"]
        assert requests.get(f"{base}/calcs/{cid}", headers=a).json()["definition"]["expr"] == "dat - sp"
        seen = requests.get(f"{base}/calcs/{cid}", headers=v).json()
        assert "expr" not in seen["definition"] and seen["name"] == "Discharge spread"
        assert all("expr" not in c["definition"] for c in requests.get(base + "/calcs", headers=v).json())
        assert requests.delete(f"{base}/calcs/{cid}", headers=v).status_code == 403
        assert requests.delete(f"{base}/calcs/{cid}", headers=a).status_code == 400  # this site requires a reason
        assert requests.delete(f"{base}/calcs/{cid}", headers=a, params={"reason": "a test"}).status_code == 200
        assert requests.get(f"{base}/calcs/{cid}", headers=a).status_code == 404
    finally:
        srv.shutdown()
