"""History loaded from a file, and a Haystack source added on the page (#538): what the preview says, the hour the clocks
repeat, readings already held left alone, who may load and see it, and both forms in a browser
(tests/e2e/single_ui_setup.js)."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("pyoxigraph")
pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

PW = "correct-horse-9"
SAT = "urn:point:hand/hq/ahu/sat"


@pytest.fixture()
def node(tmp_path):
    from baler import record_edit
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    for key, dis, tz in (("hq", "HQ", "New_York"), ("pier", "Pier 9", "Chicago")):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": dis, "tags": {"tz": tz}})
        record_edit.create_record(app.store, "equip", f"urn:equip:hand/{key}/ahu", {"dis": "AHU-1", "tags": {}}, f"urn:site:test/{key}")
        for p, tags in (("sat", {"kind": "Number", "unit": "°F"}), ("fan", {"kind": "Bool"})):
            record_edit.create_record(app.store, "point", f"urn:point:hand/{key}/ahu/{p}", {"dis": {"sat": "Supply Temp", "fan": "Fan"}[p], "tags": tags},
                                      f"urn:equip:hand/{key}/ahu")
    for who, role, sites in (("admin", "admin", None), ("operator", "operator", None), ("viewer", "viewer", None),
                             ("hq", "viewer", ["urn:site:test/hq"]), ("pier", "viewer", ["urn:site:test/pier"])):
        app.accounts.create_user(f"{who}@example.com", PW, role, **({"sites": sites} if sites else {}))
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base, tokens = f"http://127.0.0.1:{srv.server_address[1]}", {}

    def hdr(who="admin"):
        if who not in tokens:
            tokens[who] = requests.post(base + "/auth/login", json={"email": f"{who}@example.com", "password": PW}).json()["token"]
        return {"Authorization": f"Bearer {tokens[who]}"}
    yield app, base, hdr
    srv.shutdown()
    app.close()


def _held(app, uri):
    from baler.single import history

    with app.pool.connection() as conn:
        ts, vals = history.read_arrays(conn, uri, 0, int(time.time() * 1000))
    return [(int(t) // 1000, round(float(v), 6)) for t, v in zip(ts, vals)]


def test_a_file_of_history_is_shown_first_and_never_changes_a_reading_held(node):
    from baler.single import history_load

    app, base, hdr = node
    post = lambda body, who="admin": requests.post(base + "/history/loads", headers=hdr(who), json={"file": "old.csv", "site": "urn:site:test~2Fhq", **body})
    # 2 November 2025: 01:30 comes twice in New York; 9 March: 02:30 doesn't come at all. °C in the file, °F on the point
    text = ("Timestamp,Supply Temp (°C),AHU-1 Fan,Nowhere\n2025-03-09T02:30:00,10,on,1\n2025-11-02T00:30:00,10,on,1\n2025-11-02T01:30:00,20,off,1\n"
            "2025-11-02T01:30:00,30,off,1\n2025-11-02T02:30:00,x,on,1\n2025-11-02T12:30:00,40,on,1\n2025-11-02T17:30:00Z,41,,1\n")
    pv = post({"csv": text})
    assert pv.status_code == 200, pv.text
    pv = pv.json()
    sat = next(p for p in pv["points"] if p["dis"] == "Supply Temp")
    assert (sat["tz"], sat["readings"], sat["new"], sat["repeated"], sat["gaps"], sat["longest_gap_s"]) == ("America/New_York", 4, 4, 1, 1, 39600)
    assert [u["name"] for u in pv["unmatched"]] == ["Nowhere"] and pv["loaded"] == 0
    assert [(p["row"], p["point"]) for p in pv["problems"]] == [(2, "Supply Temp (°C)"), (2, "AHU-1 Fan"), (6, "Supply Temp (°C)")]
    assert _held(app, SAT) == []  # a preview stores nothing

    t = 1762057800  # 00:30 EDT; then 01:30 EDT, 01:30 EST, 12:30 EST
    assert post({"csv": f"ts,point,value\n{'2025-11-02T01:30:00-04:00'},Supply Temp,99\n", "dry_run": False}).json()["loaded"] == 1
    assert post({"csv": text, "dry_run": False}).json()["loaded"] == 3 + 5  # 5 of the fan's
    assert _held(app, SAT) == [(t, 50.0), (t + 3600, 99.0), (t + 7200, 86.0), (t + 46800, 104.0)]
    assert post({"csv": text, "dry_run": False}).json()["loaded"] == 0

    # dates that read two ways are asked about; two sites' points of one name are not guessed between; the future isn't loaded
    assert "month or the day" in post({"csv": "ts,Supply Temp\n3/4/2025 1:00 PM,50\n"}).json()["problems"][0]["why"]
    one = post({"csv": "ts,Supply Temp\n3/4/2025 1:00 PM,50\n", "dates": "dmy", "tz": "UTC"}).json()["points"][0]
    assert one["from"] == 1743685200
    assert "2 points" in post({"csv": "ts,Supply Temp\n2025-01-01,50\n", "site": None}).json()["unmatched"][0]["why"]
    assert "future" in post({"csv": "ts,Supply Temp\n2999-01-01,50\n"}).json()["problems"][0]["why"]
    for old in ("0001-01-01", "1969-12-31T00:00:00Z"):  # #628: nor a time before any history could be
        assert "before 1970" in post({"csv": f"ts,Supply Temp\n{old},50\n"}).json()["problems"][0]["why"], old

    # a comma separates thousands and nothing else: 72,5 is refused with why, never kept as 725
    pv = post({"csv": 'ts,Supply Temp\n2025-01-01,"72,5"\n2025-01-02,"0,725"\n2025-01-03,"1.234,5"\n2025-01-04,1 234\n2025-01-05,"1,234.5"\n2025-01-06,"-1,234,567 °F"\n'}).json()
    assert [p["row"] for p in pv["problems"]] == [2, 3, 4, 5] and "'72,5'" in pv["problems"][0]["why"] and "thousands" in pv["problems"][0]["why"]
    rec = {"kind": "Number"}
    assert (history_load.read_value("1,234.5", rec, None), history_load.read_value("-1,234,567", rec, None)) == (1234.5, -1234567.0)

    # where it came from, to whoever sees the point: not another site's, and no name to an account limited to a site
    see = lambda who, q="": requests.get(base + "/history/loads" + q, headers=hdr(who)).json()
    assert [(r["file"], r["rows"], r["who"]) for r in see("viewer", "?point=@urn:point:hand~2Fhq~2Fahu~2Fsat")] == [("old.csv", 3, "admin@example.com"), ("old.csv", 1, "admin@example.com")]
    assert {r["who"] for r in see("hq")} == {None} and see("pier") == []
    theirs = len(see("hq"))
    # #628: the newest the caller may see, however many of another site's are newer
    with app.pool.connection() as conn:
        conn.executemany("INSERT INTO history_loads (ts, who, file, point_uri, tz, rows, from_ts, to_ts) VALUES (?,?,?,?,?,?,?,?)",
                         [(time.time(), "admin", "pier.csv", "urn:point:hand/pier/ahu/sat", "UTC", 1, 0, 0)] * (history_load.LIST_MAX + 1))
    assert len(see("hq")) == theirs > 0 and len(see("admin")) == history_load.LIST_MAX
    assert post({"csv": text}, "operator").status_code == 403


def test_a_source_is_tested_before_it_is_kept_and_its_password_stays_with_its_server(node):
    from baler.single import sources

    app, base, hdr = node
    body = {"name": "Old", "url": base + "/api", "username": "viewer@example.com", "password": PW}
    test = lambda b, who="admin": requests.post(base + "/sources/test", headers=hdr(who), json=b)
    got = test(body).json()
    assert got["ok"] and "4 points" in got["detail"], got
    assert sources.sources(app) == [] and test(body, "operator").status_code == 403
    assert test({**body, "password": "wrong"}).json()["ok"] is False
    sid = requests.post(base + "/sources", headers=hdr(), json={**body, "enabled": False}).json()["id"]
    kept = {k: v for k, v in body.items() if k != "password"} | {"id": sid}
    assert test(kept).json()["ok"]
    assert test({**kept, "url": "http://127.0.0.1:9/api"}).status_code == 400  # another server isn't sent the stored one
    assert requests.delete(base + f"/sources/{sid}", headers=hdr("operator")).status_code == 403
    assert requests.delete(base + f"/sources/{sid}", headers=hdr()).ok
    rows = requests.get(base + "/connectors/audit", headers=hdr()).json()["rows"]
    assert [(r["action"], r["who"], r["ok"]) for r in rows[:2]] == [("source delete", "admin@example.com", True), ("source delete", "operator@example.com", False)]
    assert PW not in str(rows)


@pytest.mark.skipif(not shutil.which("node") or subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode != 0,
                    reason="needs node with the playwright package")
def test_setting_up_from_files_in_a_browser(node):
    app, base, _hdr = node
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_setup.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ok all" in r.stdout
    assert len(_held(app, SAT)) == 3
