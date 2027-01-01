"""#618: the five fault-cost models that cost only a share of the cooling (ahu_dat_sp, ahu_econ_missed, ahu_excess_oa,
ahu_cool_saturated, rtu_dat_sp) count it only in the cooling season as the fan models define it: while the unit's own
cooling command reads on. Before, a fault in December was charged its share of the cooling for every hour.

Each unit below has no rating (the stated sizes: a 350 kW air handler, a 70 kW rooftop unit), a flat 0.10 USD/kWh,
and a 6-hour fault whose cooling command reads 100% for its first 2 hours and 0% after."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

U = "urn:point:haystack/site/"
T = datetime(2026, 12, 7, 14, tzinfo=timezone.utc).timestamp()  # a Monday in December
H = 3600
# rule -> (unit kind, cost an hour with the cooling on, the 6 hours before #618, the 2 hours with it on now)
CASES = {"ahu_dat_sp": ("ahu", 1.00, 6.00, 2.00), "ahu_econ_missed": ("ahu", 2.50, 15.00, 5.00),
         "ahu_excess_oa": ("ahu", 1.50, 9.00, 3.00), "ahu_cool_saturated": ("ahu", 2.00, 12.00, 4.00),
         "rtu_dat_sp": ("rtu", 0.70 / 3, 1.40, 0.47)}


def _ref(v):
    return {"_kind": "ref", "val": v}


def _pt(bid, equip, tags, unit=None):
    return {"id": _ref(bid), "dis": bid, "point": dataset.M, "his": dataset.M, "kind": "Number", "tz": "New_York",
            "equipRef": _ref(equip), "siteRef": _ref("g"), **({"unit": unit} if unit else {}), **dataset._markers(tags)}


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """A unit per rule (each on its own, so no two share a stream), plus: "dec", its cooling command off all along;
    "gap", its command read only for the fault's first 3 hours (on for 2); "none", no cooling command point."""
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("season"), graph_in_memory=True)
    recs = [{"id": _ref("g"), "dis": "G", "site": dataset.M, "tz": "New_York", "geoCountry": "US"}]
    rows = []
    cmd = {k: (lambda t: 100.0 if t < T + 2 * H else 0.0) for k in CASES}
    cmd |= {"dec": lambda t: 0.0, "gap": lambda t: (100.0 if t < T + 2 * H else 0.0) if t < T + 3 * H else None}
    for e, kind in [*((k, v[0]) for k, v in CASES.items()), ("dec", "ahu"), ("gap", "ahu"), ("none", "ahu")]:
        recs.append({"id": _ref(e), "dis": e, "equip": dataset.M, kind: dataset.M, "siteRef": _ref("g")})
        recs.append(_pt(f"{e}.dat", e, "discharge air temp sensor", "°F"))
        if e != "none":
            recs.append(_pt(f"{e}.ccmd", e, "cool valve cmd", "%"))
            for t in range(int(T - H), int(T + 7 * H), 900):
                v = cmd[e](t)
                if v is not None:
                    rows.append((U + f"{e}.ccmd", v, datetime.fromtimestamp(t, timezone.utc), "%"))
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    yield a
    a.close()


def _row(app, equip, pack_rule, tariff=None):
    from baler.single import fault_cost, faults

    p = fault_cost.Pricer(app)
    site = app.backend.read_filter('dis=="G"', 1)[0]["id"].id
    p._tariff[site] = tariff or {"currency": "USD", "energy_rate": 0.10}
    rows = [("x", U + f"{equip}.dat", T, T + 6 * H, 1)]
    out = faults.summarize(app, rows, T - H, T + 8 * H, {"x": {"name": "x", "pack_rule": pack_rule}}, pricer=p)
    return out["rows"][0]


@pytest.mark.parametrize("key", sorted(CASES))
def test_cooling_is_costed_only_while_the_cooling_command_reads_on(app, key):
    _kind, per_hour, before, after = CASES[key]
    r = _row(app, key, key)
    assert r["hours"] == pytest.approx(6.0)
    assert r["cost"] == pytest.approx(after, abs=0.005) and r["cost"] != pytest.approx(before), r
    assert r["cost_per_hour"] == pytest.approx(per_hour, abs=0.005), r
    assert r["cost_parts"] == [{"what": "cooling (while its command reads on)", "hours": 2.0, "cost": pytest.approx(after, abs=0.005)}]
    assert "while its cooling command reads on" in r["cost_basis"] and r["season_measured"] is True
    assert "season_left" not in r


def test_a_fault_with_the_cooling_off_all_along_costs_nothing(app):
    r = _row(app, "dec", "ahu_dat_sp")
    assert r["cost"] == 0.0 and r["not_costed"] is None, r  # costed, and nothing: measured, not assumed
    assert r["cost_parts"][0]["hours"] == 0.0


def test_time_with_no_cooling_command_reading_is_left_out_and_said(app):
    r = _row(app, "gap", "ahu_dat_sp")
    assert r["cost"] == pytest.approx(2.00, abs=0.005) and r["season_measured"] is False, r
    # validity holds the last reading (at +2:45) a while past +3 h; whatever it holds, the rest is left out and said
    assert r["season_left"] and r["season_left"][0].startswith("cooling left out for "), r


def test_no_cooling_command_point_is_not_costed_and_says_why(app):
    r = _row(app, "none", "ahu_dat_sp")
    assert r["cost"] is None and "no cooling command reading over this fault" in r["not_costed"], r


def test_the_finding_formula_shows_the_priced_hours(app):
    from baler.single import findings

    r = _row(app, "ahu_dat_sp", "ahu_dat_sp")
    c = findings._cost_of({}, r, T, T + 6 * H, T + 6 * H, "America/New_York", {})
    assert c["costed"] and "cooling (while its command reads on) 2.000 h x 1.0000 USD/h = 2.00 USD" in c["formula"], c


def test_the_hours_beside_the_cost_are_the_hours_it_prices(app):
    """#618 review: every place that shows hours beside the cost shows the 2 h it prices, not the 6 h in fault."""
    from baler.single import dashboards, findings

    r = _row(app, "ahu_dat_sp", "ahu_dat_sp")
    assert r["cost"] == pytest.approx(2.00, abs=0.005) and r["hours"] == pytest.approx(6.0)
    assert r["hours_priced"] == pytest.approx(2.0), r  # fault history's row (static/app.js) and the export's source
    c = findings._cost_of({}, r, T, T + 6 * H, T + 6 * H, "America/New_York", {})
    assert c["hours_priced"] == pytest.approx(2.0), c  # the finding page's "hours priced" and its cost line
    assert c["formula"].startswith("2.000 h priced, of 6.000 h in fault "), c["formula"]
    assert "(priced only while the unit's cooling command reads on): cooling" in c["formula"], c["formula"]
    assert c["formula_no_rate"].startswith("2.000 h priced, of 6.000 h in fault "), c
    assert dashboards._fault_hours(r, " h") == "2.00 h priced of 6.00 h in fault"  # the dashboard's report


def test_with_the_cooling_off_all_along_nothing_an_hour_is_priced(app):
    from baler.single import findings

    r = _row(app, "dec", "ahu_dat_sp")
    assert r["cost"] == 0.0 and r["hours_priced"] == 0.0 and r["cost_per_hour"] == 0.0, r  # as the fan models say
    c = findings._cost_of({}, r, T, T + 6 * H, T + 6 * H, "America/New_York", {})
    assert c["hours_priced"] == 0.0 and c["cost_per_hour"] == 0.0, c


def test_on_a_time_of_use_tariff_the_basis_quotes_the_rate_of_the_hours_priced(app):
    """The cooling is on 09:00-11:00 local, off-peak at 0.10; the rest of the fault, 11:00-15:00, is at the 0.30 peak.
    The cost is 2 h at 0.10: the basis quotes 0.10, the mean over the hours priced, not 0.2333 over the fault's."""
    tou = {"currency": "USD", "energy_rate": 0.10, "tou": [{"from": "11:00", "to": "17:00", "days": "all", "rate": 0.30}]}
    r = _row(app, "ahu_dat_sp", "ahu_dat_sp", tou)
    assert r["cost"] == pytest.approx(2.00, abs=0.005) and r["cost_per_hour"] == pytest.approx(1.00), r
    assert "0.1 USD/kWh (time-of-use, the mean over the hours priced (while its cooling command reads on)" \
        in r["cost_basis"], r["cost_basis"]
    assert "0.2333" not in r["cost_basis"] and "the fault's hours" not in r["cost_basis"], r["cost_basis"]
