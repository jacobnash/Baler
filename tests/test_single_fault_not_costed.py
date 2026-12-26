"""QA B8: a fault with no cost basis is "not costed", with why; never 0.00.

"Sensor flatlined 330 h" showed 0.00 USD, which reads as "costs nothing". The
cost of a fault is null when there is no energy model for it (a comfort or
risk fault, or a rule with no cost set) or no size for the equipment. Null
stays null in the API and in totals, and every total says how many fault
hours it leaves out.

Here, over one day: "Coil valve leaking" has a cost of 10.00 an hour set on
the rule and is open 6 h (60.00); "Sensor flatlined" (the pack's sensor_flat,
no energy model) is open 10 h; a hand-written rule with no cost set is open 4 h."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

P = "urn:point:haystack/site/"
DAY0 = (datetime.now(ZoneInfo("America/New_York")) - timedelta(days=3)).replace(hour=0, minute=0, second=0, microsecond=0)
RULES = [("costed", "Coil valve leaking", 10.0, None, "s1.ahu1.dat", 6),
         ("flat", "Sensor flatlined", None, "sensor_flat", "s1.ahu1.rat", 10),
         ("plain", "Hand-written check", None, None, "s2.ahu1.dat", 4)]


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App

    from baler.single import energy

    a = App(tmp_path_factory.mktemp("notcosted"), graph_in_memory=True)
    # a tariff, for the currency of the cost set on the rule (none is assumed: rule-engine audit)
    energy.save_tariff(a, {"name": "t", "currency": "USD", "energy_rate": 0.12, "default": True})
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    t0 = DAY0.timestamp() + 3600
    with a.pool.connection() as conn:
        for rid, name, cph, pack, point, hours in RULES:
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, cost_per_hour, form, "
                         "lookback_min, pack_rule) VALUES (?, ?, 'point', 'False', 'warning', 1, ?, ?, 'window', 60, ?)",
                         (rid, name, time.time(), cph, pack))
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                         "VALUES (?, ?, ?, 'warning', ?, ?)", (rid, P + point, name, t0, t0 + hours * 3600))
    yield a
    a.close()


def _history(app):
    from baler.single import faults

    return faults.history(app, f"{DAY0.date()}..{(DAY0 + timedelta(days=1)).date()}")


def test_a_fault_with_no_energy_model_is_not_costed_with_why(app):
    rows = {r["rule"]: r for r in _history(app)["rows"]}
    flat, plain, costed = rows["Sensor flatlined"], rows["Hand-written check"], rows["Coil valve leaking"]
    assert flat["cost"] is None and flat["cost_per_hour"] is None  # not 0.00
    assert flat["not_costed"] == "not an energy fault: no data, no analytics for this point"
    assert plain["cost"] is None and plain["not_costed"].startswith("no cost model for this rule")
    assert costed["cost"] == 60.0 and costed["not_costed"] is None


def test_totals_keep_null_apart_from_zero_and_say_what_they_leave_out(app):
    f = _history(app)
    t = f["totals"]
    assert t["hours"] == 20.0 and t["cost"] == 60.0  # only the costed fault's 6 h are in the cost
    assert (t["faults_not_costed"], t["hours_not_costed"]) == (2, 14.0)
    by_rule = {r["rule"]: r for r in f["by_rule"]}
    assert by_rule["Sensor flatlined"]["cost"] is None and by_rule["Sensor flatlined"]["hours_not_costed"] == 10.0
    by_site = {r["site_dis"]: r for r in f["by_site"]}
    assert by_site["Northgate Clinic"]["cost"] is None and by_site["Northgate Clinic"]["hours_not_costed"] == 4.0
    assert by_site["Riverside Hospital"]["cost"] == 60.0 and by_site["Riverside Hospital"]["hours_not_costed"] == 10.0


def test_the_pricer_never_says_zero_for_an_unsized_fault(app):
    from baler.single import fault_cost

    p = fault_cost.Pricer(app)
    flat = p.per_hour("sensor_flat", None, None, [(0, 3600)])
    assert flat["cost_per_hour"] is None and flat["not_costed"].startswith("not an energy fault")
    model = next(k for k, (streams, _) in fault_cost.MODELS.items() if streams)
    p._tariff[None] = {"currency": "USD", "energy_rate": 0.12}  # a rate, so what is missing is the size
    unsized = p.per_hour(model, None, None, [(0, 3600)])  # no equipment: nothing to size the fault by
    assert unsized["cost_per_hour"] is None and unsized["not_costed"].startswith("the equipment's size isn't known")


def test_the_report_says_not_costed(app):
    from baler.single import dashboards

    d = {"id": "d", "name": "Faults", "range": f"{DAY0.date()}..{(DAY0 + timedelta(days=1)).date()}", "scope": {},
         "tiles": [{"type": "faults", "title": "Faults"}]}
    v = dashboards.view(app, d)
    text = dashboards.render_text(v)
    assert "cost 60.00 USD (excludes 14.00 h of 2 faults not costed)" in text
    assert "Sensor flatlined on " in text and "10.00 h, cost not costed" in text
    assert "not costed" in dashboards.render_html(v)


def test_fault_history_in_a_browser_says_not_costed(app):
    """tests/e2e/single_ui_not_costed.js: the cost cell reads "not costed" with the reason on hover, and the
    period's cost says how many fault hours it leaves out."""
    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app.accounts.create_user("admin@example.com", "not-costed-pass-1", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_not_costed.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}",
                                                       "PASS": "not-costed-pass-1",
                                                       "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                           capture_output=True, text=True, timeout=180, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 3, r.stdout
    finally:
        srv.shutdown()
