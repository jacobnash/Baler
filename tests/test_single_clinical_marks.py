"""#408, the small ways a mark could protect nothing or say too little: a bad room type or a tag in other case
("Clinical") from a bulk edit, a change set, the tagging file or the points list; a point whose site doesn't exist;
Today's count of the units marked; and a "cleared" notice for an alarm that stopped only because its unit was
marked."""

from __future__ import annotations

import csv
import io
import time

import pytest
from test_single_clinical import _mark, _ref, _run, _uri, app, served  # noqa: F401 - fixtures

from baler.single import alarms, clinical, notify
from baler.single import health_safety as hs

requests = pytest.importorskip("requests")
oh = pytest.importorskip("openhay")


def test_a_bulk_edit_the_tagging_file_and_the_points_list_take_only_a_room_type(app, served):  # noqa: F811
    base, h = served
    for v in ("nonsense", "Operating Theatre", 1):
        r = requests.post(base + "/records/bulk", headers=h["operator"],
                          json={"ids": [_ref("hosp.ahu1")], "set": {"clinical": v}}, timeout=30)
        assert r.status_code == 400 and clinical.BAD_VALUE in r.json()["error"], (v, r.text)
    r = requests.post(base + "/records/bulk", headers=h["operator"],
                      json={"ids": [_ref("hosp.ahu1")], "set": {"Clinical": "operating theatre"}}, timeout=30)
    assert r.status_code == 400 and "lower case" in r.json()["error"], r.text
    r = requests.patch(base + "/records", headers=h["admin"], json={"id": _ref("hosp.ahu1"), "set": {"Clinical": True}},
                       timeout=30)
    assert r.status_code == 400 and "lower case" in r.json()["error"], r.text
    rec = app.backend.read_ids([oh.Ref(_ref("hosp.ahu1")[1:])])[0]
    assert rec.get("clinical") is None and rec.get("Clinical") is None  # nothing was changed
    ok = requests.post(base + "/records/bulk", headers=h["operator"],
                       json={"ids": [_ref("hosp.ahu1")], "set": {"clinical": "general ward"}}, timeout=30)
    assert ok.status_code == 200, ok.text
    # the change set the tagging file applies through (tagchanges): the same check, the row named by its id
    from baler.single import tagchanges

    with pytest.raises(tagchanges.ChangeError, match="clinical is the room a unit serves"):
        tagchanges._check_value(_uri("equip", "hosp.ahu2"), "clinical", "theatre")
    with pytest.raises(tagchanges.ChangeError, match="lower case"):
        tagchanges._check_value(_uri("equip", "hosp.ahu2"), "Lab", True)
    assert clinical.check_tag("clinical", "isolation room") is None and clinical.check_tag("clinical") is None


def test_the_tagging_file_refuses_a_bad_room_type_with_its_row(app, served):  # noqa: F811 - fixtures
    from baler.single import tagtable

    base, h = served
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    rows = list(csv.DictReader(io.StringIO(tagtable.export_csv(app, _uri("equip", "hosp")))))
    for r in rows:
        if r["name"] == "AHU-1":
            r["values"] = '{"clinical": "theatre"}'
        if r["name"] == "AHU-2":
            r["markers"] = (r["markers"] + " Clinical").strip()
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    _ops, info = tagtable.import_csv(app, _uri("equip", "hosp"), out.getvalue())
    said = {(p["row"], p["reason"]) for p in info["problems"]}
    row = {r["name"]: i + 2 for i, r in enumerate(rows)}
    assert any(n == row["AHU-1"] and clinical.BAD_VALUE in why for n, why in said), info["problems"]
    assert any(n == row["AHU-2"] and "lower case" in why for n, why in said), info["problems"]


def test_the_points_list_refuses_a_clinical_mark_on_a_point(app):  # noqa: F811 - fixtures
    from baler.single import points_list

    app.windrow.settings = lambda: {"site": "s1"}
    text = ("equip,point,function,kind,unit,tags\n"
            "AHU-9,Fan status,sensor,Bool,,fan run\n"
            "AHU-9,Supply temp,sensor,Number,°C,clinical discharge air temp\n")
    site = app.backend.read_ids([oh.Ref(_ref("hosp")[1:])])[0]
    out, refused = points_list.read_list(app, text, _uri("equip", "hosp"), site)
    assert [r["row"] for r in refused] == [3] and "protects nothing" in refused[0]["why"], refused
    assert [p["dis"] for p in out] == ["Fan status"]


def test_a_point_whose_site_does_not_exist_is_protected_once_anything_is_marked(app, served):  # noqa: F811
    from baler.haystack_import import import_records

    base, h = served
    import_records(app.store, [oh.from_hayson({"id": {"_kind": "ref", "val": "lost.pt"}, "point": {"_kind": "marker"},
                                               "his": {"_kind": "marker"}, "kind": "Number", "dis": "lost point",
                                               "siteRef": {"_kind": "ref", "val": "no-such-site"}})], "site")
    assert not any(p.endswith("lost.pt") for p in hs.protected(app))  # nothing marked: nothing changes
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    prot = hs.protected(app)
    assert any(p.endswith("lost.pt") for p in prot), sorted(prot)


def test_today_says_how_many_of_the_units_are_marked_counting_lab_marks_and_the_air_chain(app, served):  # noqa: F811
    base, h = served
    assert _mark(base, h["admin"], "hosp.ahu2", "general ward").status_code == 200
    r = requests.patch(base + "/records", headers=h["admin"], json={"id": _ref("hosp.ahu1"), "set": {"lab": True}},
                       timeout=30)
    assert r.status_code == 200, r.text
    today = requests.get(base + "/morning", params={"site": _uri("equip", "hosp")}, headers=h["admin"],
                         timeout=60).json()["clinical"]
    assert today["marked"] == 2 and today["serving"] == 2, today
    assert today["says"].startswith("2 of 2 units here are marked"), today["says"]


def test_no_cleared_notice_for_an_alarm_that_stopped_because_its_unit_was_marked(app, served):  # noqa: F811
    base, h = served
    t = notify.save(app, {"name": "ops hook", "kind": "webhook", "target": "https://hooks.example.com/x",
                          "on_clear": True})
    with app.pool.connection() as conn:
        conn.execute("UPDATE notify_targets SET created_at = 0 WHERE id = ?", (t["id"],))
    got, _nj = _run(app)
    assert {"hosp.ahu1.sfs", "hosp.ahu2.sfs"} <= got, got
    with app.pool.connection() as conn:
        opened = dict(conn.execute("SELECT point_uri, id FROM alarms WHERE rule_id = 'r-fan' AND cleared_at IS NULL"))
        for aid in opened.values():
            conn.execute("INSERT INTO notify_log (alarm_id, target_id, event, at, ok) VALUES (?,?,'open',?,1)",
                         (aid, t["id"], time.time()))
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    got, nj = _run(app)
    assert "hosp.ahu2.sfs" not in got and nj["hosp.ahu2.sfs"] == hs.REASON
    aid = opened[_uri("point", "hosp.ahu2.sfs")]
    with app.pool.connection() as conn:
        cleared, why = conn.execute("SELECT cleared_at, cleared_why FROM alarms WHERE id = ?", (aid,)).fetchone()
    assert cleared is not None and why == alarms.CLINICAL_CLEAR
    assert not [x for x in notify.owed(app) if x[2]["id"] == aid and x[1] == "clear"]
    # an alarm that clears because its fault stopped still says so
    with app.pool.connection() as conn:
        other = opened[_uri("point", "hosp.ahu1.sfs")]
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (time.time(), other))
    assert [x[1] for x in notify.owed(app) if x[2]["id"] == other] == ["clear"]
