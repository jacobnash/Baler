"""The downloads, weather, evidence and summary pages in a real browser (tests/e2e/single_ui_data_out.js)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset
from test_single_ui_browser import SCRIPT, _playwright


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_data_out_weather_and_evidence_in_a_browser(tmp_path, monkeypatch):
    from baler import record_edit
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App, make_server

    monkeypatch.setenv("BALER_OPENMETEO_URL", "http://127.0.0.1:9/")  # nothing listens: no outside call, and a failed read
    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    pw = "data-out-pass-2026"
    app.accounts.create_user("admin@example.com", pw, "admin")
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    ts = [now - timedelta(days=10) + timedelta(hours=i) for i in range(240)]
    record_edit.apply_edit(app.store, "urn:point:haystack/site/s1.ahu1.dat", {"set": {"limitLow": 55, "limitHigh": 75, "limitSource": "design"}})
    with app.pool.connection() as conn:
        history.write_point_values(conn, [("urn:point:haystack/site/s1.ahu1.dat", 80.0 if 200 <= i < 206 else 60.0, t, "°F")
                                          for i, t in enumerate(ts)])
        history.write_point_values(conn, [("urn:point:haystack/site/s1.mtr1.kw", 100.0, now - timedelta(days=10) + timedelta(minutes=15 * i), "kW")
                                          for i in range(960)])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_data_out.js"))], env=env, capture_output=True, text=True,
                           timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ok all steps" in r.stdout, r.stdout
    finally:
        srv.shutdown()
        app.close()
