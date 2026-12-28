"""tests/e2e/single_ui_account.js, driven from here: what every role finds in the header and before signing in."""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_single_ui_users import _playwright, _serve

SCRIPT = Path(__file__).resolve().parent / "e2e" / "single_ui_account.js"


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_header_and_the_account_page_for_every_role(tmp_path):
    from baler.single.app import App

    pw = "river-oak-" + os.urandom(6).hex()
    app = App(tmp_path / "data", graph_in_memory=True)
    for role in ("admin", "operator", "viewer"):
        app.accounts.create_user(f"{role}@example.com", pw, role)
    srv = _serve(app)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        env = {**os.environ, "BASE": f"http://127.0.0.1:{srv.server_address[1]}", "PASS": pw,
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        changed = {e["who"] for e in app.accounts.throttle.recent(1000) if e["event"] == "password changed"}
        assert changed == {f"{role}@example.com" for role in ("admin", "operator", "viewer")}
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()
