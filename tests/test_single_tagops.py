"""The site-at-a-time tagging operations (tagops): equips from a name pattern with a capture, points moved by
pattern, and templates per equip type saved on the node and applied to every equip of that type. Each is one
change set: previewed, applied, in the audit, undone."""
from __future__ import annotations

import pytest
from rdflib import RDF, Literal, URIRef

from baler import ingest, record_edit
from baler.single import tagchanges, tagops, tagwork
from baler.store import TD

WHO = "x@example.invalid"
SITE = "urn:site:t/main"
PATHS = ["//main/b1/f1/VAV-1/ZNT", "//main/b1/f1/VAV-1/ZNT-SP", "//main/b1/f1/VAV-1/DMPR",
         "//main/b1/f1/VAV-2/ZNT", "//main/b1/f1/VAV-2/ZNT-SP", "//main/b1/f1/VAV-2/DMPR",
         "//main/b1/plant/CHWP-1/SS", "//main/b1/plant/HWP-1/SS", "//main/b1/misc/OAT"]


def _make_app(tmp_path, paths):
    from baler.single.app import App

    a = App(tmp_path / "d", graph_in_memory=True)
    a.tag_engine = None
    record_edit.create_record(a.store, "site", SITE, {"dis": "Main", "tags": {"tz": "New_York"}})
    tr = []
    for path in paths:
        n = URIRef("urn:point:sql/t" + path[1:].replace("/", "_"))
        tr += [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t" + path))]
        tr += [(n, p, o) for p, o in ingest._tag_triples("navName", path.rsplit("/", 2)[1] + " " + path.rsplit("/", 1)[1])]
        tr += [(n, p, o) for p, o in ingest._tag_triples("srcPath", path)]
        tr += [(n, p, o) for p, o in ingest._tag_triples("srcSite", "Main")]
    a.store.add_many(tr)
    return a


@pytest.fixture
def app(tmp_path):
    a = _make_app(tmp_path, PATHS)
    yield a
    a.close()


def _site_id(app):
    snap, _ = tagwork.state(app, None)
    return next(k for k, s in snap["sites"].items() if s["uri"] == SITE)


def test_a_pattern_with_a_capture_makes_every_equip_it_finds_with_its_points(app):
    site = _site_id(app)
    ops, info = tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")
    assert sorted(e["equip"] for e in info["equips"]) == ["VAV-1", "VAV-2"]
    assert all(e["new"] and e["points"] == 3 and e["type"] == "vav" for e in info["equips"])
    pv = tagchanges.preview(app, ops)
    assert not pv["errors"]
    res = tagchanges.apply(app, ops, WHO, "equips from pattern")
    eq = tagops.site_equips(app, site)
    vavs = [e for e in eq["equips"] if e["type"] == "vav"]
    assert len(vavs) == 2 and all(len(e["points"]) == 3 for e in vavs)
    assert {"chilled", "hot"} & set(vavs[0]["markers"]) == set()
    # again: nothing new to do
    assert tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")[0] == []
    tagchanges.undo(app, res["id"], WHO)
    assert not [e for e in tagops.site_equips(app, site)["equips"] if e["type"] == "vav"]


JUNK = ["//main/Drivers/BacnetNetwork/AHU1_PUB6438/points/DAT", "//main/Drivers/BacnetNetwork/AHU1_PUB6438/points/RAT",
        "//main/Drivers/BacnetNetwork/AHU2_PUB6438/points/DAT", "//main/Drivers/BacnetNetwork/AHU2_PUB6438/points/RAT",
        "//main/b1/1/ZNT", "//main/b1/05/ZNT", "//main/b1/B2/ZNT", "//main/b1/VAV-7/ZNT"]


@pytest.mark.parametrize("pattern, refused, made", [
    ("//main/Drivers/<equip>/", {"BacnetNetwork": "network"}, []),
    ("*_<equip>/points/*", {"PUB6438": "different folders"}, []),
    ("*/<ahu>_PUB*/points/*", {}, ["AHU1", "AHU2"]),
    ("//main/b1/<equip>/*", {"1": "no letter", "05": "no letter", "B2": "fewer than 3"}, ["VAV-7"]),
])
def test_a_capture_that_names_no_equipment_is_refused_in_the_preview_with_its_reason(tmp_path, pattern, refused, made):
    app = _make_app(tmp_path, JUNK)
    try:
        site = _site_id(app)
        ops, info = tagops.equips_from_pattern(app, site, pattern)
        assert sorted(e["equip"] for e in info["equips"]) == made
        assert {r["equip"]: r["reason"] for r in info["refused"]}.keys() == refused.keys()
        for r in info["refused"]:
            assert refused[r["equip"]] in r["reason"] and r["points"] >= 1
        made_ids = {op["id"] for op in ops if op["op"] == "equip"}
        assert len(made_ids) == len(made)
        assert all(op["equip"] in made_ids for op in ops if op["op"] == "move")  # no point goes to a refused name
    finally:
        app.close()


def test_pumps_from_a_pattern_carry_only_what_their_names_show(app):
    site = _site_id(app)
    ops, _ = tagops.equips_from_pattern(app, site, "//main/b1/plant/<pump>/*")
    tagchanges.apply(app, ops, WHO)
    got = {e["dis"]: set(e["markers"]) for e in tagops.site_equips(app, site)["equips"]}
    assert got["CHWP-1"] >= {"pump", "chilled", "water"} and "hot" not in got["CHWP-1"]
    assert got["HWP-1"] >= {"pump", "hot", "water"} and "chilled" not in got["HWP-1"]


def test_a_pattern_without_a_capture_or_site_is_refused(app):
    with pytest.raises(tagops.PatternError):
        tagops.equips_from_pattern(app, _site_id(app), "//main/b1/f1/*")
    with pytest.raises(tagops.PatternError):
        tagops.equips_from_pattern(app, None, "//main/<x>/")


def test_points_move_by_pattern_onto_one_equip_or_the_one_their_capture_names(app):
    site = _site_id(app)
    tagchanges.apply(app, tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")[0], WHO)
    eqs = {e["dis"]: e for e in tagops.site_equips(app, site)["equips"]}
    ops, info = tagops.move_by_pattern(app, site, "//main/b1/misc/*", eqs["VAV-1"]["uri"])
    assert info == {"points": 1, "moved": 1, "no_such_equip": []}
    tagchanges.apply(app, ops, WHO)
    assert len({e["dis"]: e for e in tagops.site_equips(app, site)["equips"]}["VAV-1"]["points"]) == 4
    ops, info = tagops.move_by_pattern(app, site, "//main/b1/plant/<equip>/*")
    assert ops == [] and {x["equip"] for x in info["no_such_equip"]} == {"CHWP-1", "HWP-1"}
    with pytest.raises(tagops.PatternError):
        tagops.move_by_pattern(app, site, "//main/b1/misc/*", None)


def test_a_saved_template_tags_every_equip_of_its_type_and_is_there_for_the_next_site(app):
    site = _site_id(app)
    tagchanges.apply(app, tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")[0], WHO)
    t = tagops.save_template(app, {"name": "vav std", "type": "vav", "rows": [
        {"match": "znt", "markers": ["zone", "air", "temp", "sensor"]},
        {"match": "zntsp", "markers": ["zone", "air", "temp", "sp"]}]}, WHO)
    assert [x["name"] for x in tagops.templates(app)] == ["vav std"]
    ops, info = tagops.apply_template(app, site, t)
    assert info["equips"] == 2 and info["points_matched"] == 4 and info["points_unmatched"] == 2
    # all of the name or all of the code: a part of either matches nothing, and the names compared are given (#505)
    def matched(pattern):
        return tagops.apply_template(app, site, {**t, "rows": [{"match": pattern, "markers": ["zone"]}]})[1]

    none = matched("ZN")
    assert none["points_matched"] == 0 and {"name": "VAV-1 ZNT", "code": "znt"} in none["compared"]
    assert matched("vav-1 znt")["points_matched"] == 1 and matched("*zn?")["points_matched"] == 2
    res = tagchanges.apply(app, ops, WHO, "template")
    pts = {p["name"]: p["markers"] for e in tagops.site_equips(app, site)["equips"] for p in e["points"]}
    assert set(pts["VAV-1 ZNT"]) >= {"zone", "air", "temp", "sensor"}
    assert "sp" in pts["VAV-2 ZNT-SP"]
    assert any(c["id"] == res["id"] for c in tagchanges.history(app))
    tagchanges.undo(app, res["id"], WHO)
    pts = {p["name"]: p["markers"] for e in tagops.site_equips(app, site)["equips"] for p in e["points"]}
    assert "sensor" not in pts["VAV-1 ZNT"]
    assert tagops.delete_template(app, "vav std") and tagops.templates(app) == []


def test_a_point_is_taken_off_its_equip_previewed_audited_and_undone(app):
    site = _site_id(app)
    tagchanges.apply(app, tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")[0], WHO)
    eqs = {e["dis"]: e for e in tagops.site_equips(app, site)["equips"]}
    znt = next(p for p in eqs["VAV-1"]["points"] if p["name"] == "VAV-1 ZNT")
    op = {"op": "unassign", "id": znt["uri"]}
    pv = tagchanges.preview(app, [op])
    assert not pv["errors"] and pv["changes"][0]["before"] == {"equip": eqs["VAV-1"]["uri"]}
    assert pv["changes"][0]["after"]["equip"] is None
    assert len(tagops.site_equips(app, site)["equips"][0]["points"]) == 3  # a preview writes nothing
    res = tagchanges.apply(app, [op], WHO, "off")
    now = tagops.site_equips(app, site)
    assert {p["name"] for p in now["loose"]} >= {"VAV-1 ZNT"}
    assert "VAV-1 ZNT" not in {p["name"] for e in now["equips"] for p in e["points"]}
    snap, _ = tagwork.state(app, site)
    assert next(p for p in snap["points"].values() if p["name"] == "VAV-1 ZNT")["equip"] is None
    with app.pool.connection() as conn:  # audited, with the change set's id
        assert conn.execute("SELECT COUNT(*) FROM record_edits WHERE entity_uri = ? AND detail LIKE ?",
                            (znt["uri"], f'%{res["id"]}%')).fetchone()[0] == 1
    # refused: a point on no equip, a record that is no point
    assert "on no equip" in tagchanges.preview(app, [op])["errors"][0]["error"]
    assert "isn't a point" in tagchanges.preview(app, [{"op": "unassign", "id": eqs["VAV-2"]["uri"]}])["errors"][0]["error"]
    tagchanges.undo(app, res["id"], WHO)
    eqs = {e["dis"]: e for e in tagops.site_equips(app, site)["equips"]}
    assert "VAV-1 ZNT" in {p["name"] for p in eqs["VAV-1"]["points"]}
    # every point off an equip, then the equip dropped, in one change set
    ops = [{"op": "unassign", "id": p["uri"]} for p in eqs["VAV-2"]["points"]] + [{"op": "drop", "id": eqs["VAV-2"]["uri"]}]
    assert not tagchanges.preview(app, ops)["errors"]


def test_the_change_list_names_the_site_of_each_change(app):
    """#506: every entry names its site, an undo too (the site of what it undid)."""
    record_edit.create_record(app.store, "site", "urn:site:t/other", {"dis": "Other", "tags": {"tz": "New_York"}})
    record_edit.create_record(app.store, "equip", "urn:equip:t/x", {"dis": "X", "tags": {}}, "urn:site:t/other")
    made = tagchanges.apply(app, tagops.equips_from_pattern(app, _site_id(app), "//main/b1/f1/<vav>/")[0], WHO, "main")
    tagchanges.apply(app, [{"op": "tags", "id": "urn:equip:t/x", "set": {"fan": True}}], WHO, "other")
    tagchanges.undo(app, made["id"], WHO)
    assert [c["sites"] for c in tagchanges.history(app)] == [["Main"], ["Other"], ["Main"]]


def test_equipment_with_no_kind_is_offered_the_one_its_name_says(app):
    """#574: AHU-1 with no kind is offered Air handler; one with a kind, or a name that says none, is offered nothing.
    Each kind comes with the tags setting it writes. And a rooftop unit is one of the built-in templates."""
    from baler.single import edit

    for name, tags in (("AHU-1", {}), ("Thing", {}), ("RTU-2", {"rtu": True})):
        record_edit.create_record(app.store, "equip", "urn:equip:t/" + name, {"dis": name, "tags": tags}, SITE)
    d = tagops.site_equips(app, _site_id(app))
    assert {e["dis"]: (e["type"], e["likely"]) for e in d["equips"]} == {
        "AHU-1": (None, "ahu"), "Thing": (None, None), "RTU-2": ("rtu", None)}
    assert next(t["markers"] for t in d["types"] if t["type"] == "ahu") == ["ahu", "airHandlingEquip"]
    rtu = next(t for t in edit.templates(app) if t["name"] == "Rooftop unit")
    made = edit.stamp(app, rtu, SITE, "t/rtu-9", "RTU-9", {})
    assert made and next(e for e in tagops.site_equips(app, _site_id(app))["equips"] if e["dis"] == "RTU-9")["type"] == "rtu"


def test_move_by_pattern_onto_none_takes_points_off_their_equips(app):
    site = _site_id(app)
    tagchanges.apply(app, tagops.equips_from_pattern(app, site, "//main/b1/f1/<vav>/")[0], WHO)
    ops, info = tagops.move_by_pattern(app, site, "//main/b1/f1/*/DMPR", "none")
    assert info["points"] == 2 and info["moved"] == 2 and {o["op"] for o in ops} == {"unassign"}
    res = tagchanges.apply(app, ops, WHO)
    assert {p["name"] for p in tagops.site_equips(app, site)["loose"]} >= {"VAV-1 DMPR", "VAV-2 DMPR"}
    assert tagops.move_by_pattern(app, site, "//main/b1/f1/*/DMPR", "none")[0] == []  # already off
    tagchanges.undo(app, res["id"], WHO)
    assert all(len(e["points"]) == 3 for e in tagops.site_equips(app, site)["equips"])


@pytest.mark.parametrize("bad", [{}, {"name": "x", "type": "spaceship", "rows": [{"match": "a", "markers": ["b"]}]},
                                 {"name": "x", "type": "vav", "rows": []},
                                 {"name": "x", "type": "vav", "rows": [{"match": "a", "markers": ["Bad Tag"]}]}])
def test_a_bad_template_is_refused(app, bad):
    with pytest.raises(tagops.PatternError):
        tagops.save_template(app, bad, WHO)


SITE_PATHS = [f"//main/b1/f1/VAV-{i}/{p}" for i in (1, 2, 3) for p in ("ZNT", "ZNT-SP", "DMPR")] + \
    ["//main/b1/plant/HWP-1/SS", "//main/b1/plant/HWP-2/SS", "//main/b1/ahu/AHU-1/DAT", "//main/b1/ahu/AHU-1/SF-S",
     "//main/b1/misc/OAT"]


def _playwright() -> bool:
    import shutil
    import subprocess

    if not shutil.which("node"):
        return False
    return subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode == 0


@pytest.mark.skipif(not _playwright(), reason="needs node with the playwright package")
def test_one_small_site_is_tagged_end_to_end_from_the_page(tmp_path):
    """tests/e2e/single_ui_tagging_site.js: a junk capture refused with its reason; 14 loose points to typed equipment, tagged points, a saved template,
    like and refs, a point taken off its equip and points moved onto none, airRef from a pasted table, through the page alone; every action
    previewed, one change set each, three undone."""
    import os
    import subprocess
    import threading
    from pathlib import Path

    from baler.single import tagbase
    from baler.single.app import App, make_server

    app = App(tmp_path / "d", graph_in_memory=True)
    app.tag_engine = None
    record_edit.create_record(app.store, "site", SITE, {"dis": "Main", "tags": {"tz": "New_York"}})
    tr = []
    for path in SITE_PATHS:
        n = URIRef("urn:point:sql/t" + path[1:].replace("/", "_"))
        tr += [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t" + path))]
        for k, v in (("navName", path.rsplit("/", 2)[1] + " " + path.rsplit("/", 1)[1]), ("srcPath", path),
                     ("srcSite", "Main")):
            tr += [(n, p, o) for p, o in ingest._tag_triples(k, v)]
    app.store.add_many(tr)
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s = make_server(app, "127.0.0.1", 0)  # any free loopback port: never a fixed one
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_tagging_site.js"
        env = {**os.environ, "BASE": f"http://127.0.0.1:{s.server_address[1]}", "PASS": "correct-horse-9",
               "SHOTS": os.environ.get("BALER_UI_SHOTS", "")}
        r = subprocess.run(["node", str(script)], env=env, capture_output=True, text=True, timeout=300, check=False)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sum(x.startswith("ok ") for x in r.stdout.splitlines()) == 28, r.stdout
        snap = tagbase.snapshot(app, with_stats=False)
        eqs = {e["dis"]: e for e in snap["equips"].values()}
        pts = {p["name"]: p for p in snap["points"].values()}
        assert all(p["equip"] for p in pts.values())
        ahu = eqs["AHU-1"]["id"]
        for i in (1, 2, 3):
            assert "vav" in eqs[f"VAV-{i}"]["markers"]
            assert str(eqs[f"VAV-{i}"]["tags"].get("ahuRef", "")).lstrip("@") == ahu, eqs[f"VAV-{i}"]["tags"]
            assert {"zone", "air", "temp", "sensor"} <= set(pts[f"VAV-{i} ZNT"]["markers"])
            assert {"zone", "air", "temp", "sp"} <= set(pts[f"VAV-{i} ZNT-SP"]["markers"])
            assert {"damper", "cmd"} <= set(pts[f"VAV-{i} DMPR"]["markers"])
        assert {"run", "cmd"} <= set(pts["HWP-2 SS"]["markers"])
        assert not any("chilled" in e["markers"] for e in eqs.values())
        assert pts["misc OAT"]["equip"] == ahu
        assert [str(eqs[f"VAV-{i}"]["tags"].get("airRef", "")).lstrip("@") for i in (1, 2, 3)] == [ahu, ahu, ""]
        print([x for x in r.stdout.splitlines() if x.startswith("tally")])
    finally:
        s.shutdown()
        app.close()


def test_the_routes_preview_by_default_refuse_viewers_and_say_what_is_wrong(app):
    import threading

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
        site = _site_id(app)
        req = {"site": site, "pattern": "//main/b1/f1/<vav>/"}
        assert requests.post(base + "/tagging/equips-from-pattern", headers=viewer, json=req).status_code == 403
        pv = requests.post(base + "/tagging/equips-from-pattern", headers=adm, json=req).json()
        assert len(pv["equips"]) == 2 and pv["count"] == len(pv["ops"]) and not pv["errors"]
        assert tagops.site_equips(app, site)["equips"] == []  # a preview writes nothing
        r = requests.post(base + "/tagging/equips-from-pattern", headers=adm, json={**req, "dry_run": False})
        assert r.status_code == 200 and r.json()["applied"] == len(pv["ops"]), r.text
        assert requests.get(base + "/tagging/changes", headers=viewer).json()[0]["title"].startswith("equipment from")
        bad = requests.post(base + "/tagging/equips-from-pattern", headers=adm, json={"site": site, "pattern": "*"})
        assert bad.status_code == 400 and "<name>" in bad.json()["error"]
        assert requests.post(base + "/tagging/move", headers=adm, json={"site": site, "match": "*"}).status_code == 400
        t = {"name": "v", "type": "vav", "rows": [{"match": "znt", "markers": ["zone", "air", "temp", "sensor"]}]}
        assert requests.post(base + "/tagging/saved-templates", headers=viewer, json=t).status_code == 403
        assert requests.post(base + "/tagging/saved-templates", headers=adm, json=t).status_code == 200
        assert [x["name"] for x in requests.get(base + "/tagging/saved-templates", headers=viewer).json()] == ["v"]
        pv = requests.post(base + "/tagging/template-apply", headers=adm, json={"site": site, "name": "v"}).json()
        assert pv["points_matched"] == 2 and pv["count"] == 2
        assert requests.post(base + "/tagging/template-apply", headers=adm,
                             json={"site": site, "name": "nope"}).status_code == 404
        eq = requests.get(base + f"/tagging/equips?site={site}", headers=viewer).json()
        assert len(eq["equips"]) == 2 and eq["loose_count"] == 3
    finally:
        s.shutdown()


def _old_regex(pattern: str):
    """The regex compile_pattern used to make (what a GlobPattern must agree with)."""
    import re

    out = ""
    for tok in re.split(r"(<[A-Za-z_][A-Za-z0-9_]*>|\*|\?)", pattern):
        out += {"*": ".*", "?": "."}.get(tok) or (f"(?P<{tok[1:-1]}>[^/]+?)" if tok.startswith("<") and len(tok) > 2
                                                  else re.escape(tok))
    return re.compile(out + (".+" if pattern.endswith("/") else ""), re.IGNORECASE | re.DOTALL)


def test_a_pattern_with_many_stars_takes_no_time_and_too_many_are_refused():
    """Review: *a*a*a*a*a*a*a*a*a*a b took 11 s a point as a regex, holding the GIL, even in a dry run."""
    class Counted(list):
        """The pattern's tokens, counting each time the search tries one at a position: work, not time (a slow
        machine took 1.001 s of a 1 s limit, #455). Stops at the first try over the bound: a runaway search
        would not come back to be counted."""
        tries = 0

        def __getitem__(self, i):
            self.tries += 1
            assert self.tries <= most, f"over {most} tries for one name: the search repeats itself"
            return super().__getitem__(i)

    names = [("a" * 39 + str(i % 10))[:40] for i in range(300)]
    rx, _ = tagops.compile_pattern("*a*a*a*a*a*a*a*a b")  # 8 stars: allowed
    most = len(rx.toks) * (40 + 1)  # each token at each position of a 40-character name, once
    for n in names:
        rx.toks = Counted(rx.toks)
        assert rx.fullmatch(n) is None
        assert rx.toks.tries > 0  # the search was counted
    with pytest.raises(tagops.PatternError, match="at most 8"):
        tagops.compile_pattern("*a*a*a*a*a*a*a*a*a*a b")
    assert tagops.compile_pattern("a**b")[0].toks == tagops.compile_pattern("a*b")[0].toks  # runs of * are one


@pytest.mark.parametrize("pattern", ["//main/b1/f1/<vav>/", "*/<equip>/points/D*", "<equip>.DA*", "P*F*_<equip>_C*",
                                     "*_<fcu>_Z*", "<vav>'VVS'*", "*rtu_<rtu>/", "VAV-?-*", "*/<ahu>_PUB*/points/AO*",
                                     "*a*b", "//main/<x>/"])
def test_the_matcher_finds_what_the_regex_found(pattern):
    texts = ["//main/b1/f1/VAV-1/ZNT", "//x/Drivers/BacnetNetwork/VAV1/points/DAT", "AHU1.DA-T", "P1F2_FCU3_CHW",
             "a_FCU-2_ZNT", "B'VVS'01'VVS'T", "//s/rtu_RTU-4/x", "vav-3-12", "//a/AHU2_PUB6438/points/AO1", "xaxbab",
             "//main/b1/", "//main/b1/x", "//MAIN/B1/F1/vav-2/sp"]
    rx, names = tagops.compile_pattern(pattern)
    old = _old_regex(pattern)
    for t in texts:
        a, b = rx.fullmatch(t), old.fullmatch(t)
        assert (a is None) == (b is None), (pattern, t)
        if a is not None:
            assert [a.group(n) for n in names] == [b.group(n) for n in names], (pattern, t)
            assert [a.end(n) for n in names] == [b.end(n) for n in names]


def test_a_point_on_a_site_only_through_its_equip_stays_on_it_when_taken_off(tmp_path):
    """Review: with two sites, a point with no siteRef of its own, taken off its equip, was on no site: in no
    site's loose points and in no CSV."""
    from baler.single import tagtable

    app = _make_app(tmp_path, [])
    try:
        record_edit.create_record(app.store, "site", "urn:site:t/other", {"dis": "Other", "tags": {}})
        n = URIRef("urn:point:sql/t/x/p1")
        app.store.add_many([(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t/x/p1"))])
        app.store.add_many([(n, p, o) for p, o in ingest._tag_triples("navName", "Lonely")])
        eq = "urn:equip:tag/main/e1"
        tagchanges.apply(app, [{"op": "equip", "id": eq, "dis": "E1", "site": SITE, "tags": {}},
                               {"op": "move", "id": str(n), "equip": eq}], WHO, recompute=False)
        site = _site_id(app)
        assert [p["name"] for e in tagops.site_equips(app, site)["equips"] for p in e["points"]] == ["Lonely"]
        op = {"op": "unassign", "id": str(n)}
        assert tagchanges.preview(app, [op])["changes"][0]["after"] == {"equip": None, "siteRef": {"ref": SITE}}
        res = tagchanges.apply(app, [op], WHO, recompute=False)
        eqs = tagops.site_equips(app, site)
        assert eqs["loose_count"] == 1 and eqs["loose"][0]["name"] == "Lonely"
        assert ",Lonely," in tagtable.export_csv(app, site)
        tagchanges.undo(app, res["id"], WHO)
        assert [p["name"] for e in tagops.site_equips(app, site)["equips"] for p in e["points"]] == ["Lonely"]
        assert not app.store.select(f"SELECT ?o WHERE {{ <{n}> <urn:baler:haystack#siteRef> ?o }}")
    finally:
        app.close()
