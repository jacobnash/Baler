"""tests/e2e/single_ui_users.js, driven from here (item 8a): an admin adds a viewer limited to one site, that
viewer signs in and is shown that site only, and a viewer can't open Users. The server binds 127.0.0.1 on the
first free port of 8150-8159 (BALER_E2E_PORTS to change the range); screenshots go to $BALER_UI_SHOTS."""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_site_access import RECS

SCRIPT = Path(__file__).resolve().parent / "e2e" / "single_ui_users.js"
PW = "users-e2e-" + os.urandom(6).hex()


def _playwright() -> bool:
    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


def _serve(app):
    from baler.single.app import make_server

    lo, hi = (int(x) for x in os.environ.get("BALER_E2E_PORTS", "8150-8159").split("-"))
    for port in range(lo, hi + 1):
        try:
            return make_server(app, "127.0.0.1", port)
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
    pytest.skip(f"no free port in {lo}-{hi}")
    return None


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_an_admin_limits_a_user_to_one_site_in_the_browser(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(RECS))], "site")
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    app.accounts.create_user("second@example.com", PW, "admin")
    app.accounts.create_user("plain@example.com", PW, "admin")
    srv = _serve(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    lapse, over = tmp_path / "lapse", threading.Event()

    def hours_pass():  # the script makes this file when every session should have gone an hour unused
        while not over.wait(0.1):
            if lapse.exists():
                with app.pool.connection() as conn:
                    conn.execute("UPDATE sessions SET seen = seen - 3600")
                lapse.unlink()

    threading.Thread(target=hours_pass, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": PW, "LAPSE": str(lapse),
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 81, r.stdout
        scoped = app.accounts.get_user_by_email("scoped@example.com")
        assert scoped["sites"] == ["urn:equip:haystack:site:alpha"] and not scoped["must_change"]
    finally:
        over.set()
        srv.shutdown()
        srv.server_close()
        app.close()
