"""A unit's page, a building's contacts and copy, saved groups and the inspection register in a real browser
(tests/e2e/single_ui_unit_page.js)."""

from __future__ import annotations

import os
import subprocess
import threading
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_site_access import PW
from test_single_ui_browser import SCRIPT, _playwright
from test_single_unit_page import RECS, uri


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_unit_and_building_pages_in_a_browser(tmp_path):
    from baler.haystack_import import import_records
    from baler.single import findings, history
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    now = time.time()
    with app.pool.connection() as conn:
        history.write_point_values(conn, [(uri(n), v, int(now * 1000) - 60_000, None) for n, v in (
            ("alpha.ahu1.dat", 61.0), ("alpha.ahu1.datsp", 55.0), ("alpha.vav1.zat", 78.5), ("alpha.vav1.zsp", 72.0), ("alpha.ahu1.run", True))])
        history.write_point_values(conn, [(uri("alpha.vav1.zat"), 78.0, int((now - k * 600) * 1000), None) for k in range(1, 50)])
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES ('hot', 'Zone too warm', 'point', 'False', 0)")
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at) VALUES (?,?,?,?,?)",
                     ("hot", uri("alpha.vav1.zat"), "too warm", "warning", now - 3600))
    findings.sync(app)
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("operator@example.com", PW, "operator", sites=[uri("alpha", "equip")])
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": PW, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT.with_name("single_ui_unit_page.js"))], env=env, capture_output=True, text=True,
                           timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "ok all steps" in r.stdout, r.stdout
    finally:
        srv.shutdown()
        app.close()
