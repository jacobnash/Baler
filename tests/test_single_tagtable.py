"""Tagging from tables filled in outside Baler (tagtable): refs from a two-column table (equip, parent). Each
import is one change set: previewed with what it can't apply, applied, undone, audited."""
from __future__ import annotations

import json
import threading

import pytest
from rdflib import RDF, Literal, URIRef

from baler import ingest, record_edit
from baler.single import tagchanges, tagops, tagtable, tagwork
from baler.store import TD

WHO = "x@example.invalid"
SITE = "urn:site:t/main"
PATHS = [f"//main/b1/f1/VAV-{i}/{p}" for i in (1, 2, 3) for p in ("ZNT", "DMPR")] + \
    ["//main/b1/ahu/AHU-1/DAT", "//main/b1/ahu/AHU-2/DAT", "//main/b1/misc/OAT"]


@pytest.fixture
def app(tmp_path):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    a.tag_engine = None
    record_edit.create_record(a.store, "site", SITE, {"dis": "Main", "tags": {"tz": "New_York"}})
    tr = []
    for path in PATHS:
        n = URIRef("urn:point:sql/t" + path[1:].replace("/", "_"))
        tr += [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t" + path))]
        for k, v in (("navName", path.rsplit("/", 2)[1] + " " + path.rsplit("/", 1)[1]), ("srcPath", path),
                     ("srcSite", "Main")):
            tr += [(n, p, o) for p, o in ingest._tag_triples(k, v)]
    a.store.add_many(tr)
    snap, _ = tagwork.state(a, None)
    site = next(k for k, s in snap["sites"].items() if s["uri"] == SITE)
    for pat in ("//main/b1/f1/<vav>/", "//main/b1/ahu/<ahu>/"):
        tagchanges.apply(a, tagops.equips_from_pattern(a, site, pat)[0], WHO, recompute=False)
    a.site_id = site
    yield a
    a.close()


def _eqs(app):
    return {e["dis"]: e for e in tagwork.state(app, app.site_id)[0]["equips"].values()}


def test_refs_from_a_pasted_table_match_names_case_aside_and_report_the_unknown(app):
    text = "Equipment\tParent\nvav-1\tAHU-1\nVAV-2\tahu-2\nVAV-9\tAHU-1\nVAV-3\tAHU-7\n"
    ops, info = tagtable.refs_from_table(app, app.site_id, "ahuRef", text=text)
    assert info["header"] == ["Equipment", "Parent"] and info["rows"] == 4 and info["refs"] == 2
    assert [(u["row"], u["name"]) for u in info["unknown"]] == [(4, "VAV-9"), (5, "AHU-7")]
    eqs = _eqs(app)
    assert {(o["id"], o["set"]["ahuRef"]["ref"]) for o in ops} == {(eqs["VAV-1"]["uri"], eqs["AHU-1"]["uri"]),
                                                                   (eqs["VAV-2"]["uri"], eqs["AHU-2"]["uri"])}
    assert not tagchanges.preview(app, ops)["errors"]
    res = tagchanges.apply(app, ops, WHO, "ahuRef from a table", recompute=False)
    eqs = _eqs(app)
    assert eqs["VAV-1"]["tags"]["ahuRef"] == "@" + eqs["AHU-1"]["id"]
    assert eqs["VAV-2"]["tags"]["ahuRef"] == "@" + eqs["AHU-2"]["id"]
    assert "ahuRef" not in eqs["VAV-3"]["tags"]
    # the same table again: nothing to do; an empty parent takes the ref away
    assert tagtable.refs_from_table(app, app.site_id, "ahuRef", text=text)[1]["unchanged"] == 2
    ops, _ = tagtable.refs_from_table(app, app.site_id, "ahuRef", rows=[["VAV-1", ""]])
    assert ops == [{"op": "tags", "id": eqs["VAV-1"]["uri"], "set": {}, "remove": ["ahuRef"]}]
    tagchanges.undo(app, res["id"], WHO)
    assert "ahuRef" not in _eqs(app)["VAV-1"]["tags"]


def test_a_refs_table_with_commas_any_ref_tag_and_rows_it_cant_take(app):
    ops, info = tagtable.refs_from_table(app, app.site_id, "airRef", text=(
        "VAV-1, AHU-1\nVAV-1, AHU-2\nVAV-2, VAV-2\nVAV-3,AHU-2\n"))
    assert info["header"] is None and len(ops) == 2
    assert [(p["row"], p["reason"].split(" (")[0].split(";")[0]) for p in info["problems"]] == [
        (2, "listed again"), (3, "an equip can't refer to itself")]
    assert all("airRef" in o["set"] for o in ops)
    for tag in ("siteRef", "equipRef", "ahu", "Ref", "ahu ref"):
        with pytest.raises(tagtable.TableError):
            tagtable.refs_from_table(app, app.site_id, tag, text="VAV-1,AHU-1")


def test_two_equips_of_one_name_are_reported_not_guessed(app):
    tagchanges.apply(app, [{"op": "equip", "id": "urn:equip:tag/x/ahu-1b", "dis": "ahu-1", "site": SITE, "tags": {}}],
                     WHO, recompute=False)
    ops, info = tagtable.refs_from_table(app, app.site_id, "ahuRef", rows=[["VAV-1", "AHU-1"]])
    assert ops == [] and info["unknown"][0]["reason"] == "2 equips have that name"


def test_the_refs_table_route_previews_applies_and_refuses_viewers(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    try:
        adm, viewer = login("admin@example.com"), login("viewer@example.com")
        req = {"site": app.site_id, "tag": "ahuRef", "text": "VAV-1,AHU-1\nVAV-2,AHU-1\nVAV-3,AHU-1\nnope,AHU-1"}
        assert requests.post(base + "/tagging/refs-table", headers=viewer, json=req).status_code == 403
        pv = requests.post(base + "/tagging/refs-table", headers=adm, json=req).json()
        assert pv["count"] == 3 and pv["refs"] == 3 and pv["unknown"][0]["name"] == "nope" and not pv["errors"]
        assert "ahuRef" not in _eqs(app)["VAV-1"]["tags"]  # a preview writes nothing
        r = requests.post(base + "/tagging/refs-table", headers=adm, json={**req, "dry_run": False})
        assert r.status_code == 200 and r.json()["applied"] == 3, r.text
        assert all(_eqs(app)[f"VAV-{i}"]["tags"]["ahuRef"] == "@" + _eqs(app)["AHU-1"]["id"] for i in (1, 2, 3))
        assert requests.get(base + "/tagging/changes", headers=adm).json()[0]["title"] == "ahuRef from a table"
        bad = requests.post(base + "/tagging/refs-table", headers=adm, json={**req, "tag": "siteRef"})
        assert bad.status_code == 400 and "Ref" in bad.json()["error"]
    finally:
        s.shutdown()


# ------------------------------------------------------------------ the site as a CSV grid, and back

def _grid(app):
    import csv
    import io

    rows = list(csv.DictReader(io.StringIO(tagtable.export_csv(app, app.site_id))))
    return rows, {r["name"]: r for r in rows}


def _write(rows, extra_cols=()):
    import csv
    import io

    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0]) + list(extra_cols), lineterminator="\r\n")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


def test_the_site_exports_as_a_csv_grid_a_row_per_equip_and_point(app):
    rows, by = _grid(app)
    assert list(rows[0]) == tagtable.COLS
    assert [r["name"] for r in rows if r["type"] == "equip"] == ["AHU-1", "AHU-2", "VAV-1", "VAV-2", "VAV-3"]
    assert by["VAV-1"]["markers"].split() == sorted(set(_eqs(app)["VAV-1"]["markers"]) - {"equip"})
    assert by["VAV-1 ZNT"]["equip"] == "VAV-1" and by["VAV-1 ZNT"]["path"] == "//main/b1/f1/VAV-1/ZNT"
    assert by["VAV-1 ZNT"]["kind"] == "Number" and by["misc OAT"]["equip"] == ""
    assert len(rows) == 5 + len(PATHS)
    # unchanged, it imports as nothing to do
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert ops == [] and info["problems"] == [] and info["cells"] == 0


def test_an_edited_csv_imports_as_its_differences_in_one_change_set_and_undoes(app):
    rows, by = _grid(app)
    _grid_before = _grid(app)[1]
    by["VAV-1 ZNT"].update(markers="zone air temp sensor", unit="°F")
    by["VAV-2 ZNT"].update(markers="discharge air temp sensor")  # one code, another meaning on another equip
    by["VAV-1 DMPR"].update(markers="damper cmd", kind="Bool")
    by["misc OAT"].update(equip="ahu-1", markers="outside air temp sensor", unit="°F")
    by["VAV-3 DMPR"].update(equip="")  # off its equip
    by["AHU-2 DAT"].update(equip="EF-1")  # onto a new equip, made by the file
    by["VAV-1"]["ahuRef"], by["VAV-2"]["ahuRef"] = "AHU-1", "ahu-2"
    rows.append({"type": "equip", "id": "", "name": "EF-1", "markers": "fan exhaust", "ahuRef": "AHU-2"})
    text = _write(rows, ["ahuRef"])
    ops, info = tagtable.import_csv(app, app.site_id, text)
    assert info["problems"] == [] and info["unknown_columns"] == [] and info["new_equips"] == ["EF-1"]
    assert info["cells"] == 15  # 12 cells on existing rows, a new row's name, tags and ref
    pv = tagchanges.preview(app, ops)
    assert not pv["errors"], pv["errors"]
    res = tagchanges.apply(app, ops, WHO, "from a CSV file", recompute=False)
    _, now = _grid(app)
    assert now["VAV-1 ZNT"]["markers"] == "air sensor temp zone" and now["VAV-1 ZNT"]["unit"] == "°F"
    assert now["VAV-2 ZNT"]["markers"] == "air discharge sensor temp"
    assert now["VAV-1 DMPR"]["kind"] == "Bool" and now["VAV-1 DMPR"]["markers"] == "cmd damper"
    assert now["misc OAT"]["equip"] == "AHU-1" and now["VAV-3 DMPR"]["equip"] == ""
    assert now["AHU-2 DAT"]["equip"] == "EF-1" and now["EF-1"]["markers"] == "exhaust fan"
    assert now["VAV-1"]["ahuRef"] == "AHU-1" and now["VAV-2"]["ahuRef"] == "AHU-2" and now["EF-1"]["ahuRef"] == "AHU-2"
    assert next(c for c in tagchanges.history(app) if c["id"] == res["id"])["count"] == len(ops)
    tagchanges.undo(app, res["id"], WHO)
    rows2, again = _grid(app)
    assert "EF-1" not in again and "ahuRef" not in rows2[0]
    assert again == _grid_before
    assert again["VAV-3 DMPR"]["equip"] == "VAV-3" and again["misc OAT"]["equip"] == ""


def test_unknown_columns_and_bad_values_are_reported_and_not_applied(app):
    rows, by = _grid(app)
    by["VAV-1 ZNT"].update(unit="furlongs", markers="zone air temp sensor")  # the unit is refused, the tags taken
    by["VAV-2 ZNT"].update(kind="Text")
    by["VAV-3 ZNT"].update(markers="zone Bad-Tag")
    by["VAV-1 DMPR"].update(equip="AHU-9")
    by["VAV-2 DMPR"].update(markers="damper kind")  # kind is a value, not a marker
    by["VAV-1"]["airRef"] = "nowhere"
    rows.append({"type": "point", "id": "@nope", "name": "x"})
    rows.append({"type": "space", "id": by["AHU-1"]["id"]})
    by["AHU-2 DAT"]["name"] = "renamed"
    for r in rows:
        r["notes"] = "hello"
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows, ["airRef"]))
    assert info["unknown_columns"] == ["notes"]
    got = {(p["column"], p["value"]) for p in info["problems"]}
    assert got == {("unit", "furlongs"), ("kind", "Text"), ("markers", "zone Bad-Tag"), ("equip", "AHU-9"),
                   ("markers", "damper kind"), ("airRef", "nowhere"), ("id", "@nope"), ("type", "space"),
                   ("name", "renamed")}, got
    assert all(p["reason"] and p["row"] > 1 for p in info["problems"])
    assert [(o["op"], o["id"].rsplit("_", 1)[-1], sorted(o["set"])) for o in ops] == [
        ("tags", "ZNT", ["air", "sensor", "temp", "zone"])]
    with pytest.raises(tagtable.TableError):
        tagtable.import_csv(app, app.site_id, "name,markers\nx,y\n")


def test_the_csv_routes_export_and_import_with_a_preview(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": "correct-horse-9"}).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    try:
        adm, viewer = login("admin@example.com"), login("viewer@example.com")
        r = requests.get(base + f"/tagging/csv?site={app.site_id}", headers=viewer)
        assert r.status_code == 200 and r.headers["Content-Type"].startswith("text/csv")
        assert "attachment" in r.headers["Content-Disposition"] and r.text.startswith("type,id,name,")
        lines = r.text.splitlines(keepends=True)
        i = next(n for n, x in enumerate(lines) if x.startswith("point,") and ",VAV-3 ZNT,VAV-3," in x)
        lines[i] = lines[i].replace(",VAV-3 ZNT,VAV-3,", ",VAV-3 ZNT,VAV-2,")  # VAV-3 ZNT onto VAV-2
        text = "".join(lines)
        assert requests.post(base + "/tagging/csv", headers=viewer, json={"csv": text}).status_code == 403
        pv = requests.post(base + "/tagging/csv", headers=adm, json={"site": app.site_id, "csv": text}).json()
        assert pv["count"] == 1 and pv["ops"][0]["op"] == "move" and pv["cells"] == 1 and not pv["errors"]
        r = requests.post(base + "/tagging/csv", headers=adm, json={"site": app.site_id, "csv": text, "dry_run": False})
        assert r.status_code == 200 and r.json()["applied"] == 1
        assert len(next(e for e in tagops.site_equips(app, app.site_id)["equips"] if e["dis"] == "VAV-2")["points"]) == 3
        bad = requests.post(base + "/tagging/csv", headers=adm, json={"site": app.site_id, "csv": "a,b\n1,2"})
        assert bad.status_code == 400 and "header" in bad.json()["error"]
    finally:
        s.shutdown()


def _playwright() -> bool:
    import shutil
    import subprocess

    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_the_csv_round_trip_from_the_page(app, tmp_path):
    """tests/e2e/single_ui_tagging_csv.js: export, edit the file, import, preview, apply."""
    import os
    import subprocess
    from pathlib import Path

    from baler.single import tagbase
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging_csv.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9",
               "TMP_DIR": str(tmp_path)}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(x.startswith("ok ") for x in r.stdout.splitlines()) == 8, r.stdout
        snap = tagbase.snapshot(app, with_stats=False)
        eqs = {e["dis"]: e for e in snap["equips"].values()}
        pts = {p["name"]: p for p in snap["points"].values()}
        assert {"zone", "air", "temp", "sensor"} <= set(pts["VAV-1 ZNT"]["markers"]) and pts["VAV-1 ZNT"]["unit"] == "°F"
        assert "discharge" in pts["VAV-2 ZNT"]["markers"]
        assert pts["VAV-3 ZNT"]["equip"] == eqs["VAV-2"]["id"]
        assert pts["VAV-2 DMPR"]["unit"] is None  # the bad unit was not applied
        assert eqs["VAV-1"]["tags"]["ahuRef"] == eqs["VAV-2"]["tags"]["ahuRef"] == "@" + eqs["AHU-1"]["id"]
        assert len(tagchanges.history(app)) == 3  # two patterns (the fixture) and the import
    finally:
        s.shutdown()


def test_a_short_row_changes_only_the_columns_it_gives(app):
    """Review: a row cut short (`point,<id>` under the full header) read its missing cells as empty and wiped the
    point: tags removed, taken off its equip."""
    rows, by = _grid(app)
    header = ",".join(rows[0])
    ops, info = tagtable.import_csv(app, app.site_id, f"{header}\npoint,{by['VAV-1 ZNT']['id']}\n")
    assert ops == [] and info["problems"] == []
    # a short row that does reach the markers column changes the markers, and nothing past it
    ops, _ = tagtable.import_csv(app, app.site_id, f"{header}\npoint,{by['VAV-1 ZNT']['id']},VAV-1 ZNT,VAV-1,zone\n")
    assert [(o["op"], o.get("set"), o.get("remove")) for o in ops] == [("tags", {"zone": True}, None)]


def test_equips_with_no_name_or_a_shared_one_round_trip_by_id(app):
    """Review: a point on an equip with no dis exported an empty equip cell, which imported as "take it off"."""
    eqs = _eqs(app)
    znt = next(p for p in tagops.site_equips(app, app.site_id)["equips"] if p["dis"] == "VAV-1")["points"][0]
    tagchanges.apply(app, [
        {"op": "equip", "id": "urn:equip:tag/x/twin-a", "dis": "Twin", "site": SITE, "tags": {}},
        {"op": "equip", "id": "urn:equip:tag/x/twin-b", "dis": "twin", "site": SITE, "tags": {}},
        {"op": "move", "id": znt["uri"], "equip": "urn:equip:tag/x/twin-a"},
        {"op": "tags", "id": eqs["VAV-2"]["uri"], "set": {"ahuRef": {"ref": "urn:equip:tag/x/twin-b"}}}],
        WHO, recompute=False)
    nameless = eqs["VAV-3"]["uri"]
    record_edit.apply_edit(app.store, nameless, {"remove": ["dis"]})
    assert not _eqs(app).get("VAV-3")
    rows, _ = _grid(app)
    cells = {r["equip"] for r in rows if r["type"] == "point"} | {r["ahuRef"] for r in rows if r["type"] == "equip"}
    assert {c for c in cells if c.startswith("'@")} and not {c for c in cells if c.lower() == "twin"}
    ops, info = tagtable.import_csv(app, app.site_id, tagtable.export_csv(app, app.site_id))
    assert ops == [] and info["problems"] == [], (ops, info["problems"])


def test_cells_a_spreadsheet_would_run_are_quoted_and_round_trip(app):
    """Review: a navName like =HYPERLINK(...) went into the CSV as a formula."""
    evil = '=HYPERLINK("http://example.invalid/x","y")'
    pt = next(p for p in tagops.site_equips(app, app.site_id)["equips"] if p["dis"] == "VAV-1")["points"][0]
    record_edit.apply_edit(app.store, pt["uri"], {"set": {"navName": evil}})
    text = tagtable.export_csv(app, app.site_id)
    assert "'" + evil.replace('"', '""') in text and "\n=" not in text and ",=" not in text
    assert all(not line.startswith(("=", "+", "-", "@")) and ",@" not in line for line in text.splitlines())
    ops, info = tagtable.import_csv(app, app.site_id, text)
    assert ops == [] and info["problems"] == []


def test_a_first_row_of_unknown_names_is_reported_not_taken_for_a_header(app):
    ops, info = tagtable.refs_from_table(app, app.site_id, "ahuRef", text="VAV-9,AHU-7\nVAV-1,AHU-1\n")
    assert info["header"] is None and [(u["row"], u["name"]) for u in info["unknown"]] == [(1, "VAV-9")]
    assert len(ops) == 1
    assert tagtable.refs_from_table(app, app.site_id, "ahuRef", text="Box,ahuRef\nVAV-1,AHU-1\n")[1]["header"] == \
        ["Box", "ahuRef"]


def test_the_table_routes_refuse_a_body_over_5_mb_and_a_cell_csv_cant_read(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    adm = {"Authorization": f"Bearer {tok['token']}", "Content-Type": "application/json"}
    try:
        big = b'{"csv": "' + b"x" * 5_000_001 + b'"}'
        for path in ("/tagging/csv", "/tagging/refs-table"):
            r = requests.post(base + path, headers=adm, data=big)
            assert r.status_code == 413 and "5 MB" in r.json()["error"], (path, r.status_code, r.text[:200])
        long_cell = {"site": app.site_id, "csv": "type,id\npoint," + "x" * 200_000 + "\n"}  # over csv's field limit
        r = requests.post(base + "/tagging/csv", headers=adm, json=long_cell)
        assert r.status_code == 400 and "CSV" in r.json()["error"], r.text
        r = requests.post(base + "/tagging/refs-table", headers=adm, json={**long_cell, "tag": "ahuRef",
                                                                          "text": long_cell["csv"]})
        assert r.status_code == 400 and "CSV" in r.json()["error"], r.text
    finally:
        s.shutdown()


def test_a_type_that_is_no_text_is_a_400(app):
    import requests

    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    try:
        for bad in ({"vav": 1}, ["vav"], 3):
            r = requests.post(base + "/tagging/equips-from-pattern", headers={"Authorization": f"Bearer {tok['token']}"},
                              json={"site": app.site_id, "pattern": "//main/b1/f1/<vav>/", "type": bad})
            assert r.status_code == 400 and "type is one of" in r.json()["error"], r.text
    finally:
        s.shutdown()


# ------------------------------------------------------------------ A7: the round trip loses nothing silently

def _site_key(app, uri):
    return next(k for k, s in tagwork.state(app, None)[0]["sites"].items() if s["uri"] == uri)


def test_a_csv_round_trip_brings_back_every_value_or_names_what_it_skipped(app):
    """Acceptance A7: a re-import brought back 0 of 32 points, and the equips' capacities were never in the file.
    Every capacity must come back through the file, and every row a file can't import is named with why."""

    eqs = _eqs(app)
    pt = next(p for p in tagwork.state(app, app.site_id)[0]["points"].values() if p["name"] == "VAV-1 ZNT")
    tagchanges.apply(app, [
        {"op": "tags", "id": eqs["AHU-1"]["uri"], "set": {"coolingCapacity": {"val": 30, "unit": "tonref"},
                                                            "designAirFlow": {"val": 4000, "unit": "cfm"}}},
        {"op": "tags", "id": pt["uri"], "set": {"area": 90, "note": "near the window"}}], WHO, recompute=False)
    before = tagtable.export_csv(app, app.site_id)
    rows, by = _grid(app)
    assert '"coolingCapacity": {"val": 30.0, "unit": "tonref"}' in by["AHU-1"].get("values", ""), by["AHU-1"]
    assert by["VAV-1 ZNT"]["values"] == '{"area": 90.0, "note": "near the window"}'
    # unchanged, the same site: nothing to do, nothing skipped
    ops, info = tagtable.import_csv(app, app.site_id, before)
    assert ops == [] and info["problems"] == [] and info["not_imported"] == [] and info["summary"] == []

    # the values lost on the site come back from the file, units and all
    tagchanges.apply(app, [{"op": "tags", "id": eqs["AHU-1"]["uri"], "set": {}, "remove": ["coolingCapacity",
                                                                                           "designAirFlow"]},
                           {"op": "tags", "id": pt["uri"], "set": {"area": 80}, "remove": ["note"]}],
                     WHO, recompute=False)
    ops, info = tagtable.import_csv(app, app.site_id, before)
    assert info["problems"] == [] and info["cells"] == 2
    tagchanges.apply(app, ops, WHO, "from a CSV file", recompute=False)
    assert tagtable.export_csv(app, app.site_id) == before

    # into another site: every row named, none silently dropped
    tower = "urn:site:t/tower"
    record_edit.create_record(app.store, "site", tower, {"dis": "Tower", "tags": {"tz": "New_York"}})
    ops, info = tagtable.import_csv(app, _site_key(app, tower), before)
    assert ops == []
    assert len(info["not_imported"]) == len(rows) == info["rows"]
    assert {x["reason"] for x in info["not_imported"]} == {
        "a record of another site (Main): a file edits the site it was exported from"}
    assert info["summary"] == [(f"{len(rows)} of {len(rows)} rows not imported (5 equips and {len(PATHS)} points): "
                               "a record of another site (Main): a file edits the site it was exported from")]

    # as a starting point for the new site (the ids cleared): its equips are made with their capacities, and
    # each point is named as not made, with why
    for r in rows:
        r["id"] = ""
    ops, info = tagtable.import_csv(app, _site_key(app, tower), _write(rows))
    made = {o["dis"]: o["tags"] for o in ops if o["op"] == "equip"}
    assert sorted(made) == ["AHU-1", "AHU-2", "VAV-1", "VAV-2", "VAV-3"]
    assert made["AHU-1"]["coolingCapacity"] == {"val": 30.0, "unit": "tonref"}
    assert made["AHU-1"]["designAirFlow"] == {"val": 4000.0, "unit": "cfm"}
    assert sorted(x["name"] for x in info["not_imported"]) == sorted(r["name"] for r in rows if r["type"] == "point")
    assert all(x["reason"].startswith("a point isn't made from a file") for x in info["not_imported"])
    assert len(info["summary"]) == 1 and info["summary"][0].startswith(f"{len(PATHS)} of {len(rows)} rows")
    assert not tagchanges.preview(app, ops)["errors"]


def test_a_values_cell_it_cant_take_is_reported_and_the_rest_applies(app):
    rows, by = _grid(app)
    by["AHU-1"]["values"] = '{"coolingCapacity": {"val": 25, "unit": "tonref"}, "curVal": 3, "flag": true}'
    by["AHU-2"]["values"] = "capacity 30"
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    got = {(p["row"], p["value"].split(":")[0]) for p in info["problems"]}
    assert {v for _, v in got} == {"curVal", "flag", "capacity 30"}, info["problems"]
    assert info["not_imported"] == []
    assert [(o["op"], o["set"]) for o in ops] == [("tags", {"coolingCapacity": {"val": 25, "unit": "tonref"}})]


def test_a_values_cell_never_sets_what_a_record_is_or_whether_it_can_be_commanded(app):
    rows, by = _grid(app)
    by["AHU-1"]["values"] = json.dumps({"site": 1, "point": "x", "cur": 2, "writable": 3, "equip": 4,
                                        "note": "y" * 100_000, "coolingCapacity": {"val": 25, "unit": "tonref"}})
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    refused = {p["value"].split(":")[0] for p in info["problems"]}
    assert refused == {"site", "point", "cur", "writable", "equip", "note"}, info["problems"]
    assert [(o["op"], o["set"]) for o in ops] == [("tags", {"coolingCapacity": {"val": 25, "unit": "tonref"}})]


def test_a_site_limited_caller_is_not_told_another_sites_name(app):
    from baler.single import access

    rows, _by = _grid(app)
    before = _write(rows)
    tower = "urn:site:t/tower"
    record_edit.create_record(app.store, "site", tower, {"dis": "Tower", "tags": {"tz": "New_York"}})
    sc = access.SiteScope(prefixes=(), sites=(tower,), members=access._members(app, (tower,)))
    _ops, info = tagtable.import_csv(app, _site_key(app, tower), before, sc)
    reasons = {x["reason"] for x in info["not_imported"]}
    assert reasons == {"a record of another site: a file edits the site it was exported from"}, reasons


def test_the_values_cell_takes_only_value_tags_it_knows_default_deny(app):
    """Orchestrator: an import that can set structural tags is an injection path, so what the values cell may
    set is an allowlist (a Haystack value tag, or a tag this install carries or carried as a value), not a list
    of what it may not."""
    eqs = _eqs(app)
    pt0 = next(p for p in tagwork.state(app, app.site_id)[0]["points"].values())
    tagchanges.apply(app, [{"op": "tags", "id": pt0["uri"], "set": {"zoneMark": True}},  # a marker on the point
                           {"op": "tags", "id": eqs["AHU-2"]["uri"], "set": {"zoneMark": "b"}}],  # a value elsewhere
                     WHO, recompute=False)
    own = "zoneMark"
    rows, by = _grid(app)
    pt = next(r for r in rows if r["type"] == "point" and r["id"].lstrip("@") == pt0["id"].lstrip("@"))
    by["AHU-1"]["values"] = json.dumps({"coolingCapacity": {"val": 25, "unit": "tonref"},  # Haystack number: yes
                                        "madeUpFlag": "x",                # unknown anywhere: no
                                        "bacnetCommandable": "yes",       # would make it look commandable: no
                                        "ahu": "no",                      # a Haystack marker as a value: no
                                        "writeLevelOverride": 3})         # command-ish name: no
    pt["values"] = json.dumps({own: "no"})                                # its own marker: no
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    refused = {(p["value"].split(":")[0]) for p in info["problems"]}
    assert refused == {"madeUpFlag", "bacnetCommandable", "ahu", "writeLevelOverride", own}, \
        info["problems"]
    assert [o["set"] for o in ops] == [{"coolingCapacity": {"val": 25, "unit": "tonref"}}]
    # a tag this install already carries as a value (here: set once through the editor) is taken
    tagchanges.apply(app, [{"op": "tags", "id": eqs["AHU-2"]["uri"], "set": {"madeUpFlag": "y"}}], WHO,
                     recompute=False)
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert "madeUpFlag" not in {p["value"].split(":")[0] for p in info["problems"]}


def test_the_markers_cell_never_makes_an_equip_a_site_or_a_point(app):
    rows, by = _grid(app)
    by["AHU-1"]["markers"] = by["AHU-1"]["markers"] + " site point"
    _ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert any(p["column"] == "markers" and "what the record is" in p["reason"] for p in info["problems"]), \
        info["problems"]


def _values_refused(app, values: dict) -> dict:
    """{tag: reason} the values cell refuses when VAV-3's cell is `values`."""
    rows, by = _grid(app)
    by["VAV-3"]["values"] = json.dumps(values)
    _ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    return {p["value"].split(":")[0]: p["reason"] for p in info["problems"] if p["column"] == "values"}


def test_one_change_set_cant_launder_a_haystack_marker_into_a_value_a_file_sets_anywhere(app):
    """Review L2: a change set that set sensor and occupied as values on AHU-1 made them 'used', so a file could
    then set them on any record. A Haystack marker is never a value from a file, whatever records carry."""
    eqs = _eqs(app)
    tagchanges.apply(app, [{"op": "tags", "id": eqs["AHU-1"]["uri"], "set": {"sensor": "x", "occupied": "y"}}], WHO,
                     recompute=False)
    got = _values_refused(app, {"sensor": "z", "occupied": "q"})
    assert sorted(got) == ["occupied", "sensor"] and all("Haystack marker" in r for r in got.values()), got


def test_used_is_what_records_carry_now_not_what_a_change_once_set(app):
    """Review L2: "used" comes from the current records (and what a change set took away, for a restore), not
    from every value any change set ever set."""
    eqs = _eqs(app)
    tagchanges.apply(app, [{"op": "tags", "id": eqs["AHU-1"]["uri"], "set": {"siteLabel": "a"}}], WHO,
                     recompute=False)
    record_edit.apply_edit(app.store, eqs["AHU-1"]["uri"], {"remove": ["siteLabel"]})  # gone, not by a change set
    assert "siteLabel" in _values_refused(app, {"siteLabel": "b"})


def test_an_undo_doesnt_make_what_it_took_away_used(app):
    """Review L2 (branch review): an undo's own undo data holds what the undone change set had set, as removed. That
    isn't a value a change set took away from a record, so setting a tag once and undoing it leaves it unused."""
    eqs = _eqs(app)
    cid = tagchanges.apply(app, [{"op": "tags", "id": eqs["AHU-1"]["uri"], "set": {"siteLabel": "a"}}], WHO,
                           recompute=False)["id"]
    tagchanges.undo(app, cid, WHO)
    assert "siteLabel" in _values_refused(app, {"siteLabel": "b"})


def test_a_capacity_removed_by_mistake_comes_back_from_the_earlier_file(app):
    """Review L2: the restore round trip still works: the value a change set took away is in its undo data."""
    eqs = _eqs(app)
    vav1 = eqs["VAV-1"]["uri"]
    tagchanges.apply(app, [{"op": "tags", "id": vav1, "set": {"zzCapacity": 5.0}}], WHO, recompute=False)
    saved = tagtable.export_csv(app, app.site_id)
    tagchanges.apply(app, [{"op": "tags", "id": vav1, "remove": ["zzCapacity"]}], WHO, recompute=False)
    ops, info = tagtable.import_csv(app, app.site_id, saved)
    assert info["problems"] == [], info["problems"]
    assert {"op": "tags", "id": vav1, "set": {"zzCapacity": 5.0}} in ops, ops


def test_a_refused_enum_is_told_what_it_is_not_called_a_marker(app):
    """Review L3: enum is a Haystack value (of kind val), not a marker: its refusal says so. Round 2: what it is
    is a write limit (the states a command may send), so that is what a file is told, as for minVal and maxVal."""
    got = _values_refused(app, {"enum": "off,on", "minVal": 1, "maxVal": 9, "windrowSite": "x"})
    assert sorted(got) == ["enum", "maxVal", "minVal", "windrowSite"], got
    for t in ("enum", "minVal", "maxVal"):
        assert "marker" not in got[t] and "a write limit is an admin edit in the record editor" in got[t], got[t]
    assert "a command route is an admin edit in the record editor" in got["windrowSite"], got


def test_532_a_units_location_make_model_and_serial_number_import_in_bulk_from_the_tagging_file(app):
    """#532: the tagging file has a column each for a unit's location, make, model and serial number: filled, they
    are set on the equip in one change set; exported, they read back as set; emptied, taken away; a file without
    the columns (exported before them) leaves them as they are; on a point row, refused by name."""
    rows, by = _grid(app)
    assert [c for c in tagtable.UNIT_FACTS if c not in rows[0]] == []
    by["AHU-1"].update(location="Roof, north end", manufacturer="Trane", model="M-40", serialNumber="K12345")
    by["AHU-2"].update(model="IntelliPak 2")
    by["VAV-1 ZNT"].update(serialNumber="S-1")  # a point's: refused, named
    rows.append({"type": "equip", "id": "", "name": "EF-1", "markers": "fan exhaust", "location": "Level 3 plant room"})
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert [(p["row"], p["column"]) for p in info["problems"]] == [
        (next(i for i, r in enumerate(rows, 2) if r["name"] == "VAV-1 ZNT"), "serialNumber")], info["problems"]
    assert "set it on its equip's row" in info["problems"][0]["reason"]
    tagchanges.apply(app, ops, WHO, "from a CSV file", recompute=False)
    eqs = _eqs(app)
    assert {k: eqs["AHU-1"]["tags"].get(k) for k in tagtable.UNIT_FACTS} == {
        "location": "Roof, north end", "manufacturer": "Trane", "model": "M-40", "serialNumber": "K12345"}
    assert eqs["AHU-2"]["tags"]["model"] == "IntelliPak 2" and eqs["EF-1"]["tags"]["location"] == "Level 3 plant room"
    assert "serialNumber" not in next(p for p in tagwork.state(app, app.site_id)[0]["points"].values()
                                      if p["name"] == "VAV-1 ZNT")["tags"]
    rows, by = _grid(app)  # read back in their own columns, never in the values cell
    assert (by["AHU-1"]["manufacturer"], by["AHU-1"]["values"]) == ("Trane", "")
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert ops == [] and info["problems"] == []
    # a file from before the columns: nothing taken away
    old = [{k: v for k, v in r.items() if k not in tagtable.UNIT_FACTS} for r in rows]
    ops, info = tagtable.import_csv(app, app.site_id, _write(old))
    assert ops == [] and info["problems"] == [] and info["unknown_columns"] == []
    # an emptied cell takes that one away
    by["AHU-1"]["serialNumber"] = ""
    ops, _info = tagtable.import_csv(app, app.site_id, _write(rows))
    tagchanges.apply(app, ops, WHO, "from a CSV file", recompute=False)
    tags = _eqs(app)["AHU-1"]["tags"]
    assert "serialNumber" not in tags and tags["model"] == "M-40"


def test_532_a_file_exported_and_imported_unedited_changes_no_unit_fact_with_spaces_at_its_ends(app):
    from baler import record_edit

    record_edit.apply_edit(app.store, _eqs(app)["AHU-1"]["uri"], {"set": {
        "location": " padded ", "manufacturer": "'quoted", "model": "=SUM(1)", "serialNumber": "a\nb"}})
    rows, _by = _grid(app)
    ops, info = tagtable.import_csv(app, app.site_id, _write(rows))
    assert ops == [] and not info["problems"], (ops, info["problems"])
