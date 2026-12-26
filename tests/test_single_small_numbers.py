"""QA B10: the small things. Times as ISO 8601 with offset on /energy (the faults side is in
test_single_faults.py); every energy figure says what it is per; the demo's air handlers protect
their heating coils from freezing with the fan off (they read 0 % at 29 °F). The others: -0.0
(test_single_mv_uncertainty.py), the comfort KPI's 94.99999999999997 (rounded in the demo's KPI job),
fault cost rates that didn't add up by month (test_single_demo.py)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset


def test_energy_times_are_iso_with_offset_and_figures_say_their_units(tmp_path):
    import threading

    requests = pytest.importorskip("requests")
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    app = App(tmp_path / "d", graph_in_memory=True)
    recs = [r for r in json.loads(json.dumps(dataset.records(dataset.SMALL))) if not str(r["id"]["val"]).endswith(".kwh")]
    import_records(app.store, [oh.from_hayson(r) for r in recs], "site")
    app.accounts.create_user("admin@example.com", "small-numbers-1", "admin")
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    with app.pool.connection() as conn:
        history.write_point_values(conn, [("urn:point:haystack/site/s1.mtr1.kw", 100.0, now - timedelta(minutes=15 * i), "kW")
                                          for i in range(4 * 24 * 3)])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "small-numbers-1"}).json()["token"]
        e = requests.get(base + "/energy", params={"range": "pastWeek"}, headers={"Authorization": f"Bearer {tok}"}).json()
    finally:
        srv.shutdown()
        app.close()
    assert e["start"].endswith(("-05:00", "-04:00")) and datetime.fromisoformat(e["start"]).timestamp() == e["start_ts"]
    assert e["resolved"]["start"] == e["start"] and e["resolved"]["start_ts"] == e["start_ts"]
    s1 = next(r for r in e["sites"] if r["dis"] == "Riverside Hospital")
    assert s1["area_unit"] == "ft²" and s1["kwh_per_area_unit"] == "kWh/ft²" and s1["kwh_per_area"] == round(s1["kwh"] / 120000, 4)
    assert e["totals"]["kwh_per_area_unit"] == "kWh/ft²" and e["units"]["peak_kw"] == "kW"
    assert all(len(r["peak_at"]) > 19 for r in e["sites"] if r["peak_at"])  # with its offset


def test_the_demo_air_handlers_protect_their_heating_coils_from_freezing(tmp_path):
    """With the fan off the outside air damper is shut (0 % is right), and below 38 °F the heating valve
    opens: (38 - oat) / 18 x 60 %, so 30 % at 29 °F."""
    from baler.single import demo, history
    from baler.single.app import App

    app = App(str(tmp_path))
    demo.build(app, datetime(2026, 1, 10, tzinfo=timezone.utc), datetime(2026, 1, 13, tzinfo=timezone.utc), fast=False)
    P = "urn:point:haystack/demo/d1.ahu1."
    with app.pool.connection() as conn:
        read = {k: history.read_arrays(conn, P + k) for k in ("oat", "sfs", "hcv", "oad")}
    app.close()
    ts = read["oat"][0]
    assert all((read[k][0] == ts).all() for k in read)
    oat, fan, hcv, oad = (np.asarray(read[k][1], dtype=float) for k in ("oat", "sfs", "hcv", "oad"))
    off_cold = (fan == 0) & (oat < 35)
    assert off_cold.sum() > 10, "the window has cold nights"
    want = np.clip((38 - oat[off_cold]) / 18 * 60, 0, 60)
    assert np.allclose(hcv[off_cold], want, atol=3.5)  # the oat point carries sensor noise (sd 0.3 °F, 1 % of valve each)
    assert (oad[off_cold] == 0).all()
    assert (hcv[off_cold] > 0).all()
