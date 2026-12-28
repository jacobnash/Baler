"""The demo site's 1-minute fortnight (1 to 15 December) against every pack rule:
each planted oscillation and short-cycling case is found on its own point inside
its window, and nothing fires on the non-fault cases planted beside them (a
setpoint step and its settling, a disturbance passing through, a noisy sensor,
a damper held at 100%, chiller staging, a boiler trip and restart)."""

from __future__ import annotations

import collections
from datetime import datetime, timezone

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

# what a planted case also sets off, being what it is (not a false positive)
ALSO = {
    "d1.ch1.run": [("pump_cycling", "d1.pump1.run")],  # the chilled water pump follows its chiller
    # the swinging setpoint moves the damper too: reported, and said to be the setpoint's doing
    "d1.ahu2.vav03.zat": [("vav_damper_hunting", "d1.ahu2.vav03.dmp")],
}


@pytest.fixture(scope="module")
def fortnight(built):
    return built[1], built[2]


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    from baler.single import demo, rule_packs
    from baler.single.app import App

    app = App(tmp_path_factory.mktemp("demofast") / "data", graph_in_memory=True)
    end = datetime(2026, 12, 16, tzinfo=timezone.utc).timestamp()
    demo.build(app, datetime(2026, 11, 24, tzinfo=timezone.utc), datetime(2026, 12, 16, tzinfo=timezone.utc))
    keys = list(rule_packs.RULES)
    res = rule_packs.apply(app, keys, backfill_days=(datetime.now(timezone.utc)
                                                       - datetime(2026, 11, 24, tzinfo=timezone.utc)).days + 1)
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT r.pack_rule, a.point_uri, a.opened_at, a.cleared_at, a.message FROM alarms a "
                            "JOIN rules r ON r.id = a.rule_id WHERE a.backfilled = 1").fetchall()
    # while there is data: after its end every sensor is rightly not reporting (test_single_demo checks that)
    rows = [(k, u, a, min(b, end), m) for k, u, a, b, m in rows if a < end]
    yield app, res, rows
    app.close()


def _ts(x):
    from baler.single import demo

    return pd.Timestamp(x, tz=demo.IANA).timestamp()


def test_every_rule_runs(fortnight):
    res, _ = fortnight
    assert [r for r in res["rules"] if r.get("ok") is False] == []


def test_planted_fast_cases_found_and_nothing_else(fortnight):
    from baler.single import demo, rule_packs

    _, rows = fortnight
    fast = {k for k, r in rule_packs.RULES.items() if r.get("fast")}
    a0, b0 = _ts(demo.FAST_START), _ts(demo.FAST_END)
    spans = collections.defaultdict(list)
    for key, uri, a, b, _msg in rows:
        if b is None or b > a0 - 86400:  # what fires in (or into) the fortnight
            spans[(key, uri.rsplit("/", 1)[-1])].append((a, b))
    expected = {}
    for p in demo.fast_planted():
        # an episode's edges are known to within a cycle; a short-cycling one to within the hour it counts over
        slack = max(900, p["period_s"] or 3600)
        expected[(p["rule"], p["point"])] = (_ts(p["start"]) - slack, _ts(p["end"]))
        for k in ALSO.get(p["point"], []):
            expected[k] = (_ts(p["start"]) - slack, _ts(p["end"]))
    unexpected = {k: v for k, v in spans.items() if k not in expected and (k[0] in fast or v[0][0] >= a0)}
    assert unexpected == {}, f"fired with nothing planted: {unexpected}"
    for k, (a, b) in expected.items():
        assert spans.get(k), f"{k} planted {a}..{b} but not found"
        for x, y in spans[k]:
            assert a <= x and (y or b0) <= b + 3 * 3600, f"{k} fired at {x}..{y}, outside {a}..{b}"


def test_non_faults_stay_quiet(fortnight):
    from baler.single import demo

    _, rows = fortnight
    quiet = {p for _, p, _, _ in demo.FAST_NOT_FAULTS}
    fired = [(k, u) for k, u, a, b, _ in rows if u.rsplit("/", 1)[-1] in quiet and (b is None or b > _ts(demo.FAST_START))]
    assert fired == []


def test_loop_causes_named(fortnight):
    """The setpoint-driven zone says so; hunting loops say the output swings with them."""
    _, rows = fortnight
    msg = {(k, u.rsplit("/", 1)[-1]): m for k, u, _, _, m in rows}
    assert "setpoint logic" in msg[("vav_zone_oscillation", "d1.ahu2.vav03.zat")]
    assert "loop is hunting" in msg[("vav_zone_oscillation", "d1.ahu1.vav02.zat")]
    assert "setpoint logic" in msg[("vav_damper_hunting", "d1.ahu2.vav03.dmp")]
    assert "every 5 min" in msg[("ahu_valve_hunting", "d1.ahu1.oad")] or "5 min" in msg[("ahu_valve_hunting", "d1.ahu1.oad")]


def test_period_and_amplitude_as_planted(fortnight):
    """What the fault says (period, amplitude) against what was planted: period within 10%, amplitude within 25%."""
    import re

    from baler.single import demo

    _, rows = fortnight
    said = collections.defaultdict(list)
    for k, u, _, _, m in rows:
        said[(k, u.rsplit("/", 1)[-1])].append(m or "")
    for p in demo.fast_planted():
        if not p["period_s"]:
            continue
        for m in said[(p["rule"], p["point"])]:
            per = re.search(r"every ([\d.]+) (s|min|h)\b", m)
            amp = re.search(r"±([\d.]+)", m)
            assert per and amp, m
            secs = float(per.group(1)) * {"s": 1, "min": 60, "h": 3600}[per.group(2)]
            assert abs(secs / p["period_s"] - 1) <= 0.10, (p, m)
            assert abs(float(amp.group(1)) / p["amplitude"] - 1) <= 0.25, (p, m)


@pytest.fixture(scope="module")
def srv(built):
    import threading

    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    app = built[0]
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "viewer@example.com", "password": "correct-horse-9"}).json()
    yield base, {"Authorization": f"Bearer {tok['token']}"}
    s.shutdown()


def _point(bid):
    return f"@urn:point:haystack~2Fdemo~2F{bid}"


def test_oscillation_evidence(srv):
    """The evidence view's answer: verdict, the episode in words, the trend, and the spectrum peaked at the period."""
    import requests

    base, h = srv
    r = requests.get(base + "/analysis/oscillation", headers=h,
                     params={"id": _point("d1.ahu1.vav01.dmp"), "range": "2026-12-09"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["verdict"] == "hunting" and j["unit"] == "%" and j["tz"] == "America/New_York"  # what its charts are drawn in (#473)
    e = j["episodes"][j["episode"]]
    assert abs(e["period_s"] / 720 - 1) <= 0.1 and e["words"].startswith("Oscillating every 12 min")
    sp = j["spectrum"]
    top = sp["period_min"][int(max(range(len(sp["power"])), key=sp["power"].__getitem__))]
    assert abs(top / 12 - 1) <= 0.1 and sp["peak_min"] == pytest.approx(12, rel=0.1)
    assert len(j["trend"]["t"]) == len(j["trend"]["v"]) > 100
    assert j["window"]["start"] >= e["start"] - 3600 and len(j["window"]["t"]) >= 20
    # a 15-minute stretch of the same point is too coarse to judge, and says what it needs
    r = requests.get(base + "/analysis/oscillation", headers=h,
                     params={"id": _point("d1.ahu1.vav01.dmp"), "range": "2026-11-25..2026-11-27"})
    j = r.json()
    assert j["verdict"] == "too_coarse" and "too coarse to judge" in j["reason"]
    # a quiet loop
    j = requests.get(base + "/analysis/oscillation", headers=h,
                     params={"id": _point("d1.ahu4.oad"), "range": "2026-12-03"}).json()
    assert j["verdict"] == "steady" and "spectrum" not in j


def test_cycling_evidence(srv):
    import requests

    base, h = srv
    j = requests.get(base + "/analysis/cycling", headers=h, params={
        "id": _point("d1.ch1.run"), "range": "2026-12-03", "min_on": 900, "min_off": 600}).json()
    assert j["verdict"] == "cycling" and j["from"] == "run status" and j["tz"] == "America/New_York"
    assert "starts in" in j["episodes"][0]["words"]
    assert set(j["trend"]["on"]) == {0, 1}
    j = requests.get(base + "/analysis/cycling", headers=h, params={
        "id": _point("d1.ch1.kw"), "range": "2026-12-03", "min_on": 900, "min_off": 600}).json()
    assert j["verdict"] == "cycling" and j["from"] == "power or speed"
    j = requests.get(base + "/analysis/cycling", headers=h, params={
        "id": _point("d1.ch2.run"), "range": "2026-12-04", "min_on": 900, "min_off": 600}).json()
    assert j["verdict"] == "steady"
    assert requests.get(base + "/analysis/cycling", params={"id": _point("d1.ch1.run")}).status_code == 401


def test_console_functions(built):
    """The same analysis from the console: hunting() and short_cycling() on a point id."""
    app = built[0]
    r = app.console.run("h = hunting('@urn:point:haystack~2Fdemo~2Fd1.ahu1.vav01.dmp', '2026-12-09')\n"
                        "c = short_cycling('@urn:point:haystack~2Fdemo~2Fd1.blr1.run', '2026-12-10', min_on=600, min_off=300)\n"
                        "q = hunting('@urn:point:haystack~2Fdemo~2Fd1.ahu1.vav01.dmp', '2026-11-25')\n"
                        "[len(h), h['words'][0], len(c), len(q)]", None, fmt="full")
    assert r["ok"], r
    n, words, nc, nq = r["value"]
    assert n == 1 and words.startswith("Oscillating every 12 min") and nc >= 1 and nq == 0
    assert "hunting" in r["stdout"] and "too_coarse: trend too coarse to judge" in r["stdout"]


def test_fast_fortnight_into_an_existing_demo(tmp_path):
    """`demo --fast-only`: an older demo (15-minute throughout) gets the fortnight in place."""
    from baler.single import demo, history
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    demo.build(app, datetime(2026, 11, 28, tzinfo=timezone.utc), datetime(2026, 12, 17, tzinfo=timezone.utc), fast=False)
    a, b = int(_ts(demo.FAST_START) * 1000), int(_ts(demo.FAST_END) * 1000)

    def count(bid, lo=a, hi=b):
        with app.pool.connection() as conn:
            ts, _ = history.read_arrays(conn, f"urn:point:haystack/demo/{bid}", lo, hi)
        return len(ts)
    assert count("d1.ahu1.oad") == 14 * 96
    kwh_before = count("d1.mtr1.kwh", 0, 2**62)
    res = demo.add_fast(app)
    assert res["removed"] > 0 and res["samples"] > 0
    assert count("d1.ahu1.oad") == 14 * 24 * 60  # every minute
    # change of value: its own times only, none of the old 15-minute samples left between them
    t_cov, _ = demo.plant_fast(*demo.simulate(datetime.fromtimestamp(a / 1000, timezone.utc),
                                              datetime.fromtimestamp(b / 1000, timezone.utc),
                                              seed=demo.SEED + 2, step_min=1))["d1.ahu2.dap"]
    assert count("d1.ahu2.dap") == len(t_cov)
    assert count("d1.ahu1.oad", b, 2**62) > 0 and count("d1.mtr1.kwh", 0, 2**62) == kwh_before
    app.close()


def test_every_pack_rule_tests_over_30_days(built, srv):
    """The rule editor's "Test over last 30 days", for every rule in every pack, as the editor sends it:
    none raises, and a frame rule runs as a frame (whole period), not hour by hour."""
    import requests

    from baler.single import alarms, rule_packs

    app = built[0]
    base, _ = srv
    app.accounts.create_user("tester@example.com", "correct-horse-9", "admin")
    tok = requests.post(base + "/auth/login", json={"email": "tester@example.com", "password": "correct-horse-9"}).json()
    h = {"Authorization": f"Bearer {tok['token']}"}
    saved = {r["name"]: r for r in alarms.rules(app)}
    bad = []
    for key, pr in rule_packs.RULES.items():
        r = saved[pr["name"]]
        # what the editor sends after Edit: the saved rule's fields, form and lookback included
        j = requests.post(base + "/rules/history-test", headers=h, timeout=900, json={
            "id": r["id"], "name": r["name"], "filter": r["filter"], "code": r["code"], "severity": r["severity"],
            "form": r["form"], "lookback_min": r["lookback_min"], "cost_per_hour": r["cost_per_hour"], "days": 30}).json()
        if not j.get("ok") or j.get("errors") or "faults" not in j:
            bad.append((key, j.get("error") or j.get("first_error")))
        # and as an older editor sent it, without the form: the saved rule's form still holds
        if r["form"] == "frame" and key in ("ahu_dat_hunting", "chiller_cycling"):
            j2 = requests.post(base + "/rules/history-test", headers=h, timeout=900, json={
                "id": r["id"], "name": r["name"], "filter": r["filter"], "code": r["code"], "days": 30}).json()
            if not j2.get("ok") or j2.get("errors"):
                bad.append((key + " (no form sent)", j2.get("error") or j2.get("first_error")))
    assert not bad, bad
