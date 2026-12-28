"""tests/e2e/single_ui_admin_pages.js, driven from here: the Audit, System, Security and In hand pages, and one
person's access ended from the Users page (#551, #553, #554, #555, #399). Screenshots go to $BALER_UI_SHOTS."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_site_access import POINT, RECS
from test_single_ui_users import _playwright, _serve

SCRIPT = Path(__file__).resolve().parent / "e2e" / "single_ui_admin_pages.js"
PW = "pages-e2e-" + os.urandom(6).hex()


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_admin_pages_in_the_browser(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(RECS))], "site")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    leaver = app.accounts.create_user("leaver@example.com", PW, "operator")
    app.accounts.create_api_key("leaver script", "viewer", user_id=leaver["id"], created_by="admin@example.com")
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO point_priority (point_uri, active, levels, ts, since) VALUES (?, 8, '{\"8\": 55}', 1767000000, "
                     "'{\"8\": [1767000000, true]}')", (POINT["alpha"],))
    srv = _serve(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": PW,
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert app.accounts.get_user_by_email("leaver@example.com")["disabled"]
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()
