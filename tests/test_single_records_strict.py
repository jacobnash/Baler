"""QA step 4 security tester (black-box, on the demo): POST /records/bulk made a record for an id that named
none, and dropped a malformed id while changing the others; a quote in its filter was a 500; a dry run said
matched where the edit is refused; /records/edits showed a viewer who made each change; the tagging workbench
took any IRI, of any length, as a new equip's id. Each is refused now, and nothing is written."""

from __future__ import annotations

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

import test_single_tagbase as T
from test_single_record_editor import _read, srv  # noqa: F401 - the module's served app

from baler import record_edit
from baler.single import tagchanges


def _two(base, h):
    rows = _read(base, h, "point")[:2]
    return ["@" + r["id"]["val"] for r in rows]


@pytest.mark.parametrize("bad", ["~3E", "'", "#x", "%3E", "＞", " ", None])
def test_a_bulk_edit_with_an_id_that_names_no_record_changes_nothing_and_makes_nothing(srv, bad):  # noqa: F811
    app, base, h, _v = srv
    a, b = _two(base, h)
    third = 12345 if bad is None else b + bad
    n = len(app.store)
    r = requests.post(base + "/records/bulk", headers=h, json={"ids": [a, b, third], "set": {"qaAtom": "x"}})
    assert r.status_code in (400, 404) and "nothing was changed" in r.json()["error"], r.text
    assert len(app.store) == n
    for ref in (a, b):
        assert not any(row.get("qaAtom") for row in _read(base, h, f"id==@{ref.lstrip('@')}"))
    if isinstance(third, str) and third.startswith("@"):
        from baler import haystack_api as ha

        assert not record_edit.exists(app.store, ha.ref_to_uri(third))


def test_a_bulk_filter_with_a_quote_is_a_400_and_a_dry_run_refuses_what_the_edit_would(srv):  # noqa: F811
    _app, base, h, _v = srv
    a, b = _two(base, h)
    r = requests.post(base + "/records/bulk", headers=h, json={"filter": f"id=={a}'", "dry_run": True, "set": {"x": "y"}})
    assert r.status_code == 400 and r.json()["error"].startswith("filter:")
    r = requests.post(base + "/records/bulk", headers=h, json={"ids": [a, b, a], "dry_run": True, "set": {"x": "\ud800"}})
    assert r.status_code == 400
    r = requests.post(base + "/records/bulk", headers=h, json={"ids": [a, b, a], "dry_run": True, "set": {"x": "y"}})
    assert r.status_code == 200 and r.json()["matched"] == 2


def test_a_viewer_sees_a_records_history_without_who(srv):  # noqa: F811
    _app, base, h, viewer = srv
    a, _b = _two(base, h)
    assert requests.patch(base + "/records", headers=h, json={"id": a, "dis": "Seen by"}).ok
    mine = requests.get(base + "/records/edits", headers=h, params={"id": a}).json()
    theirs = requests.get(base + "/records/edits", headers=viewer, params={"id": a}).json()
    assert mine[0]["by"] == "admin@example.com" and theirs and all("by" not in x for x in theirs)
    assert theirs[0]["detail"] == mine[0]["detail"]


@pytest.mark.parametrize("new", ["urn:equip:x#y", "urn:equip:x'y", "urn:equip:x%3E", "urn:equip:x＞",
                                 "urn:equip:" + "a" * 201])
def test_a_new_equip_in_a_change_set_has_a_plain_id_or_nothing_in_the_set_is_written(tmp_path, new):
    app = next(T.app.__wrapped__(tmp_path))
    ops = [{"op": "tags", "id": T.U("s1.ahu1.x7"), "set": {"sp": True}},
           {"op": "equip", "id": new, "dis": "Crafted", "site": T.E("s1"), "tags": {}}]
    with pytest.raises(tagchanges.ChangeError, match="a new equip's id"):
        tagchanges.apply(app, ops, T.WHO, recompute=False)
    assert "sp" not in T._markers(app, T.U("s1.ahu1.x7")) and not record_edit.exists(app.store, new)
