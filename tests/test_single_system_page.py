"""#554: the System page says when the last backup and tested restore were, how much disk is left, whether each
service runs, and whether an update is out."""

from __future__ import annotations

import io
import json
import urllib.request

import pytest

pytest.importorskip("pyoxigraph")
pytest.importorskip("requests")

from test_single_users import PW, call, srv, tok  # noqa: F401

from baler.single import backup as bk
from baler.single import system_page


def test_the_page_says_backups_are_not_set_up_then_the_last_backup_and_tested_restore(tmp_path):
    from baler.single.app import App

    app = App(tmp_path / "live")
    try:
        assert system_page.state(app)["backup"] == {}
        bk.backup(tmp_path / "live", tmp_path / "b.tar.gz")
        got = system_page.state(app)["backup"]
        assert got["backup"]["file"] == "b.tar.gz" and got["backup"]["bytes"] > 0 and "restore" not in got
        other = tmp_path / "other"
        App(other).close()
        bk.restore(tmp_path / "b.tar.gz", tmp_path / "t1", other)  # another server's: not a test of this backup's
        assert bk.notes(other) == {}
        assert bk.restore(tmp_path / "b.tar.gz", tmp_path / "t2", tmp_path / "live")["ok"]
        got = system_page.state(app)["backup"]
        assert got["restore"]["ok"] is True and got["backup"]["file"] == "b.tar.gz"
    finally:
        app.close()


def test_the_page_is_for_admins_and_names_disk_services_and_retention(srv):  # noqa: F811
    base, _app = srv
    got = call(base, tok(base, "admin@example.com"), "GET", "/system").json()
    assert 0 < got["disk"]["free"] <= got["disk"]["total"] and got["disk"]["data"] > 0
    state = {s["name"]: s["state"] for s in got["services"]}
    assert state["MQTT broker"] == "off" and set(state.values()) <= {"ok", "off", "problem"}
    assert any(r["what"] == "Readings" for r in got["retention"]) and got["update"] is None
    viewer = tok(base, "viewer@example.com")
    assert call(base, viewer, "GET", "/system").status_code == 403
    assert call(base, viewer, "POST", "/system/update-check").status_code == 403


@pytest.mark.parametrize(("mine", "newer"), [("2026.12.28.9", True), ("2026.12.28.10", False), ("dev", None)])
def test_an_update_is_told_by_its_number_and_comes_with_a_commit_to_check(monkeypatch, mine, newer):
    monkeypatch.setenv("BALER_VERSION", mine)
    said = {"tag_name": "v2026.12.28.10", "target_commitish": "a" * 40, "html_url": "javascript:alert(1)"}
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: io.BytesIO(json.dumps(said).encode()))
    got = system_page.update_check()
    assert got["newer"] is newer and got["commit"] == "a" * 40
    assert got["url"] == system_page.RELEASES + "/tag/v2026.12.28.10"  # made here, never what the answer says


def test_a_started_server_has_no_service_called_stopped(tmp_path):
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    try:
        app.start_background()
        assert [s for s in system_page.services(app) if s["state"] == "problem"] == []
    finally:
        app.close()
