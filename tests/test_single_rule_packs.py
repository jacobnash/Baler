"""Rule packs (baler.single.rule_packs) and frame rules (alarms, form=frame):
every pack rule runs, planted faults are found with the right duration, the
live check is the frame's last row, `held` means held, and switching rules
on backfills them into fault history once."""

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

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

UTC = timezone.utc
U = "urn:point:haystack/site/"
NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
T0 = NOW - timedelta(hours=12)


def _series(rows, point, value_at, unit=None):
    t = T0
    while t <= NOW:
        rows.append((U + point, value_at(t), t, unit))
        t += timedelta(minutes=15)


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("packs"), graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    from baler.single import energy

    # a tariff, so the model prices the faults end to end through /faults (review L14; none is assumed)
    energy.save_tariff(app, {"name": "t", "currency": "USD", "energy_rate": 0.12, "gas_rate": 0.035, "default": True})
    rows: list = []
    fight = (NOW - timedelta(hours=8), NOW - timedelta(hours=6))  # 2 h of heating and cooling at once on S1 AHU-1
    _series(rows, "s1.ahu1.hcv", lambda t: 50.0 if fight[0] <= t < fight[1] else 0.0, "%")
    _series(rows, "s1.ahu1.ccv", lambda t: 50.0, "%")
    _series(rows, "s2.ahu1.hcv", lambda t: 40.0 if t >= NOW - timedelta(hours=2) else 0.0, "%")  # still fighting now
    _series(rows, "s2.ahu1.ccv", lambda t: 40.0, "%")
    for ahu in ("s1.ahu1", "s2.ahu1"):  # supply fans running: the gates fail closed (rule-engine audit)
        _series(rows, f"{ahu}.sfs", lambda t: True)
    # S1's chiller: delta T of 2°F for 3 h, otherwise 10
    low = (NOW - timedelta(hours=10), NOW - timedelta(hours=7))
    _series(rows, "s1.ch1.chwst", lambda t: 44.0, "°F")
    _series(rows, "s1.ch1.chwrt", lambda t: 46.0 if low[0] <= t < low[1] else 54.0, "°F")
    _series(rows, "s1.ch1.run", lambda t: True)
    # a sensor that stops reporting 3 h ago
    _series(rows, "s1.ahu1.rat", lambda t: 72.0 if t < NOW - timedelta(hours=3) else None, "°F")
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [r for r in rows if r[1] is not None])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    yield app, base, {"Authorization": f"Bearer {tok['token']}"}, fight, low
    srv.shutdown()
    app.close()


def _replay(app, key, hours=12):
    from baler.single import alarms, rule_packs

    rule = {"id": key, "form": "frame", **rule_packs.RULES[key]}
    res = alarms.replay(app, rule, (NOW - timedelta(hours=hours)).timestamp(), NOW.timestamp() + 1, step_s=900)
    assert res["ok"], res
    return res


def test_every_pack_rule_runs(live):
    from baler.single import rule_packs

    app, *_ = live
    assert len(rule_packs.RULES) >= 40 and len(rule_packs.PACKS) == 7
    for key in rule_packs.RULES:
        _replay(app, key)  # compiles, reads, returns a frame: no rule errors on real-shaped data


def test_planted_faults_are_found_with_their_duration(live):
    app, _, _, fight, low = live
    by = lambda res: {p.split("~2F")[-1]: (a, b) for p, a, b, _ in res["intervals"]}
    hc = by(_replay(app, "ahu_heat_cool"))
    a, b = hc["s1.ahu1.hcv"]
    # held 30 minutes: found from 30 minutes into the fight until it stops
    assert a == pytest.approx((fight[0] + timedelta(minutes=30)).timestamp(), abs=60)
    assert b == pytest.approx(fight[1].timestamp(), abs=60)
    assert "s2.ahu1.hcv" in hc and "s1.ahu1.ccv" not in hc
    dt = by(_replay(app, "chw_low_dt"))
    a, b = dt["s1.ch1.chwst"]
    assert a == pytest.approx((low[0] + timedelta(hours=1)).timestamp(), abs=60)
    assert b == pytest.approx(low[1].timestamp(), abs=60)
    stale = by(_replay(app, "sensor_stale"))
    a, _ = stale["s1.ahu1.rat"]
    # its last reading is valid for 3 x its 15-minute gap, held to validity's 2 h floor
    assert a == pytest.approx((NOW - timedelta(hours=3) + timedelta(hours=2)).timestamp(), abs=16 * 60)


def test_the_live_check_is_the_frames_last_row(live):
    from baler.single import alarms, rule_packs

    app, *_ = live
    rule = {"id": "x", "form": "frame", **rule_packs.RULES["ahu_heat_cool"]}
    res = alarms.evaluate(app, rule, now=NOW + timedelta(minutes=1))
    assert res["ok"] and [k.split("~2F")[-1] for k in res["matches"]] == ["s2.ahu1.hcv"], res


def test_held_means_held(live):
    app, *_ = live
    r = app.console.run(
        "from baler.single.alarms import FRAME_HELPERS\nexec(FRAME_HELPERS)\n"
        "idx = pd.date_range('2026-01-01', periods=8, freq='15min', tz='UTC')\n"
        "c = pd.DataFrame({'p': [False, True, True, False, True, True, True, True]}, index=idx)\n"
        "list(held(c, 30)['p'])", None)
    assert r["value"] == [False, False, False, False, False, False, True, True], r


def test_switching_rules_on_backfills_them_once(live):
    _app, base, h, _, _ = live
    packs = requests.get(base + "/rules/packs", headers=h).json()
    ahu = next(p for p in packs if p["key"] == "ahu")
    hc = next(r for r in ahu["rules"] if r["key"] == "ahu_heat_cool")
    assert hc["points"] == 4 and not hc["installed"] and "fighting" in hc["description"] and hc["cost_basis"]
    rtu = next(p for p in packs if p["key"] == "rtu")
    assert all(r["points"] == 0 for r in rtu["rules"])  # no rooftop units here
    r = requests.post(base + "/rules/packs/apply", headers=h, json={"rules": ["ahu_heat_cool", "chw_low_dt"],
                                                                     "backfill_days": 1}).json()
    assert [x["ok"] for x in r["rules"]] == [True, True] and r["rules"][0]["stored"] == 2, r
    again = requests.post(base + "/rules/packs/apply", headers=h, json={"rules": ["ahu_heat_cool"], "backfill_days": 1}).json()
    assert again["rules"][0]["rule_id"] == r["rules"][0]["rule_id"]  # the same rule, its backfill replaced
    rules = [x for x in requests.get(base + "/rules", headers=h).json() if x.get("pack_rule") == "ahu_heat_cool"]
    assert len(rules) == 1 and rules[0]["form"] == "frame"
    f = requests.get(base + "/faults", headers=h, params={"range": "pastWeek"}).json()
    row = next(x for x in f["rows"] if x["rule"] == "AHU heating and cooling at once" and x["equip_dis"] == "S1 AHU-1")
    assert row["hours"] == pytest.approx(1.5, abs=0.05) and row["backfilled"]
    # priced by the model: no ratings on this AHU, so the stated defaults, at the site's tariff, and it says so
    assert row["cost"] == pytest.approx(row["hours"] * row["cost_per_hour"], abs=0.02) and row["cost_per_hour"] > 1
    assert row["currency"] == "USD" and "no rating" in row["cost_basis"] and "0.12 USD/kWh" in row["cost_basis"], row
    assert requests.post(base + "/rules/packs/apply", headers=h, json={"rules": ["nope"]}).status_code == 400
    assert requests.post(base + "/rules/packs/apply", headers=h, json={"rules": []}).status_code == 400


def test_silent_knows_quiet_from_dead(live):
    """Sensor not reporting (silent(60), which asks baler.single.validity with this rule's floor of an hour): a
    15-minute point that stops is flagged once its last reading is no longer valid; a point that sends every few
    hours as it holds steady never is (before its second reading its rate is unknown: learning, not judged; after,
    3 x its measured gap); and a whole site going quiet shows at the frame's end even though no sample marks the
    time."""
    app, *_ = live
    r = app.console.run(
        "from baler.single.alarms import FRAME_HELPERS\nexec(FRAME_HELPERS)\n"
        "t0 = pd.Timestamp('2026-01-01', tz='UTC')\n"
        "poll = pd.Series(1.0, index=pd.date_range(t0, t0 + pd.Timedelta('20h'), freq='15min'))\n"
        "cov = pd.Series(2.0, index=pd.DatetimeIndex([t0 + pd.Timedelta(hours=h) for h in (0, 3, 7, 10, 14, 17, 21)]))\n"
        "raw = pd.concat({'poll': poll, 'cov': cov}, axis=1)\n"
        "his = raw.ffill(); A, B = t0, t0 + pd.Timedelta('23h')\n"
        "s = silent(60)\n"
        "dead = s['poll']; dead = dead[dead]\n"
        "{'poll_from': str(dead.index[0]) if len(dead) else None,"
        " 'cov_ever': bool(s['cov'].any()),"
        " 'last_row': str(s.index[-1])}", None)
    v = r["value"]
    assert v == {"poll_from": "2026-01-01 23:00:00+00:00", "cov_ever": False, "last_row": "2026-01-01 23:00:00+00:00"}, r
    # live: a point with nothing in the frame is not reporting; replayed, it may not exist yet
    r = app.console.run(
        "from baler.single.alarms import FRAME_HELPERS\nexec(FRAME_HELPERS)\n"
        "t0 = pd.Timestamp('2026-01-01', tz='UTC')\n"
        "raw = pd.DataFrame({'a': [1.0, 1.0], 'b': [np.nan, np.nan]}, index=[t0, t0 + pd.Timedelta('15min')])\n"
        "his = raw.ffill(); A, B = t0, t0 + pd.Timedelta('30min')\n"
        "MODE = 'replay'; rp = bool(silent(60)['b'].any())\n"
        "MODE = 'live'; lv = bool(silent(60)['b'].iloc[-1])\n"
        "[rp, lv]", None)
    assert r["value"] == [False, True], r


def test_a_site_added_after_the_packs_are_on_is_checked_too(tmp_path):
    """Portfolio audit 1: the office and school arrived after the packs were switched on and had no
    faults. A site that arrives later is replayed by every switched-on pack rule, once, over its own
    history only; again when it gains points with history. Hand-worked: S2 AHU-1 fought (heating and
    cooling valves both at 40%) for 2 h ending 3 h before it arrived, which the live check never sees;
    at 15-minute steps with the rule's persistence that is 1.5 h, as S1's 2 h is in the test above."""
    from baler.haystack_import import import_records
    from baler.single import alarms, rule_packs
    from baler.single import history as hist
    from baler.single.app import App

    recs = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    of = lambda s: [r for r in recs if r["id"].id == s or getattr(r.get("siteRef"), "id", None) == s]
    app = App(tmp_path, graph_in_memory=True)
    try:
        def fight(site, a, b):
            rows: list = []
            _series(rows, f"{site}.ahu1.hcv", lambda t: 40.0 if a <= t < b else 0.0, "%")
            _series(rows, f"{site}.ahu1.ccv", lambda t: 40.0, "%")
            _series(rows, f"{site}.ahu1.sfs", lambda t: True)
            with app.pool.connection() as conn:
                hist.write_point_values(conn, rows)

        import_records(app.store, of("s1"), "site")
        fight("s1", NOW - timedelta(hours=8), NOW - timedelta(hours=6))
        r = rule_packs.apply(app, ["ahu_heat_cool"], backfill_days=1)
        assert r["rules"][0]["stored"] == 1
        assert rule_packs.catch_up(app)["sites"] == {}  # S1 was checked by the apply

        def faults():
            with app.pool.connection() as conn:
                return {(u.split("/")[-1].split(".")[0], round((b - a) / 3600, 2), i) for i, u, a, b in conn.execute(
                    "SELECT id, point_uri, opened_at, cleared_at FROM alarms WHERE backfilled = 1")}
        before = faults()
        import_records(app.store, of("s2"), "site")  # the second site arrives with its history
        fight("s2", NOW - timedelta(hours=5), NOW - timedelta(hours=3))
        got = rule_packs.catch_up(app, backfill_days=1)["sites"]
        assert [k.split(":")[-1] for k in got] == ["s2"], got
        assert next(iter(got.values()))["stored"] == 1 and not next(iter(got.values()))["errors"]
        after = faults()
        assert before <= after  # S1's fault untouched: the same row, not replaced
        s2 = [x for x in after - before]
        assert len(s2) == 1 and s2[0][0] == "s2" and s2[0][1] == pytest.approx(1.5, abs=0.05), after
        assert rule_packs.catch_up(app, backfill_days=1)["sites"] == {}  # once
        rows: list = []
        _series(rows, "s2.ahu1.dat", lambda t: 55.0, "°F")  # a new point with history on S2: checked again
        with app.pool.connection() as conn:
            hist.write_point_values(conn, rows)
        again = rule_packs.catch_up(app, backfill_days=1)["sites"]
        assert len(again) == 1 and next(iter(again.values()))["stored"] == 1
        now_s2 = faults() - before  # replaced, not doubled: one S2 fault of the same length
        assert len(now_s2) == 1 and next(iter(now_s2))[:2] == s2[0][:2], now_s2
        assert alarms.rules(app)[0]["pack_rule"] == "ahu_heat_cool"
    finally:
        app.close()


def test_silent_judges_each_point_as_it_would_alone(live):
    """silent() works on all points at once, in blocks: 150 points of different rhythms, some going quiet,
    give each the answer it gets alone (one point's readings never count in another's usual gap)."""
    app, *_ = live
    r = app.console.run(
        "from baler.single.alarms import FRAME_HELPERS\nexec(FRAME_HELPERS)\n"
        "t0 = pd.Timestamp('2026-01-01', tz='UTC'); rng = np.random.default_rng(3)\n"
        "cols = {}\n"
        "for i in range(150):\n"
        "    ix = pd.date_range(t0, t0 + pd.Timedelta('30h'), freq=f'{int(rng.choice([60, 300, 900, 3600]))}s')\n"
        "    keep = (rng.random(len(ix)) < rng.choice([1.0, 0.5, 0.2])) & (ix < t0 + pd.Timedelta(hours=float(rng.uniform(2, 31))))\n"
        "    cols[f'p{i}'] = pd.Series(1.0, index=ix[keep])\n"
        "full = pd.DataFrame(cols); A, B, LOOKBACK, MODE = t0 + pd.Timedelta('25h'), t0 + pd.Timedelta('31h'), 1440, 'live'\n"
        "raw = full; together = silent(60)\n"
        "differ = compared = 0\n"
        "for c in full.columns:  # alone, it is judged at its own readings and the frame's end: compared there\n"
        "    raw = full[[c]].dropna()\n"
        "    one = silent(60)[c]\n"
        "    differ += int((together[c].reindex(one.index) != one).sum()); compared += len(one)\n"
        "[int(together.values.sum()), differ, compared]", None)
    fired, differ, compared = r["value"]
    assert fired > 0 and compared > 5000 and differ == 0, r
