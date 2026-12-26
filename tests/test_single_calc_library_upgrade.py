"""Library calcs installed from an earlier template (review 5 of 8d8bd24, HIGH-A).

M4 (9390d0b) fixed "Meter kWh a day" for a fresh install only: an install from before it, with a siteMeter and a
second main meter, still added both (144 kWh a day against the Energy view's 96). At start (calc_library.upgrade)
every library calc that equals a known earlier version of its template (calc_library_past.PAST) becomes the
current template: a new version through the versions path, staged over its history and accepted, audited as
"library upgrade" with the from and to versions. One its owner edited is left alone, and the Calcs and KPI pages
say it differs from the current template, and in what.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from baler.single import calc_engine, calc_library, calc_versions, calcs, energy, kpis
from baler.single import history as hist

try:
    from baler.single.calc_library_past import PAST
except ImportError:  # before the upgrade existed: test_the_earlier_templates_are_kept says so
    PAST = {}

Z = ZoneInfo("America/New_York")
D0 = datetime(2026, 6, 1, tzinfo=Z)
DAYS = 3
WHO = "admin@example.com"
NOW_MS = int((D0 + timedelta(days=DAYS, hours=3)).timestamp() * 1000)
WHOLE = {(D0 + timedelta(days=i)).date().isoformat() for i in range(DAYS)}


def _rec(i, **tags):
    def val(v):
        if v is True:
            return {"_kind": "marker"}
        if isinstance(v, str) and v.startswith("@"):
            return {"_kind": "ref", "val": v[1:]}
        return v
    return {"id": {"_kind": "ref", "val": i}, "dis": i.upper(), **{k: val(v) for k, v in tags.items()}}


# the reviewer's probe: a site with a siteMeter (1 kWh a quarter hour) and another main meter (0.5)
RECS = [_rec("m1", site=True, tz="New_York"),
        _rec("m1.m", equip=True, meter=True, elec=True, siteMeter=True, siteRef="@m1"),
        _rec("m1.t", equip=True, meter=True, elec=True, siteRef="@m1"),
        _rec("m1.kwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.m", siteRef="@m1",
             tz="New_York", elec=True, energy=True, sensor=True),
        _rec("m1.tkwh", point=True, his=True, kind="Number", unit="kWh", equipRef="@m1.t", siteRef="@m1",
             tz="New_York", elec=True, energy=True, sensor=True)]


def _reg(step):
    out, x, t = [], 1000.0, D0.astimezone(timezone.utc)
    while t <= (D0 + timedelta(days=DAYS, hours=2)).astimezone(timezone.utc):  # into the day after: live
        x += step
        out.append((t, x))
        t += timedelta(minutes=15)
    return out


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "a", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    with a.pool.connection() as conn:
        for uri, step in (("urn:point:haystack/site/m1.kwh", 1.0), ("urn:point:haystack/site/m1.tkwh", 0.5)):
            hist.write_point_values(conn, [(uri, v, t, "kWh") for t, v in _reg(step)])
    yield a
    a.close()


def _legacy(rev: str = "5eb0259", **change) -> dict:
    """"Meter kWh a day" as installed from an earlier template, with `change`: by default 5eb0259's, the one a
    single-node install from before the fixes on this branch has (review 6 of 3e44df3)."""
    d = dict(next(v["definition"] for v in PAST["meter_kwh"] if v["rev"] == rev))
    return {**d, **change}


def _has_upgrade():
    assert callable(getattr(calc_library, "upgrade", None)), "calc_library has no upgrade of earlier installs"


def test_the_earlier_templates_are_kept():
    assert [v["rev"] for v in PAST.get("meter_kwh", [])] == ["8152070", "5eb0259", "65a6f5f", "d4d6e6c"], PAST


def _settle(app):
    for _ in range(12):
        rs = calc_engine.tick(app, NOW_MS)
        if not any(r.get("behind") for r in rs):
            break


def _days(app, cid) -> dict:
    out = {}
    for row in calcs.bind(app, calcs.get(app, cid)["definition"], cid)["bound"]:
        with app.pool.connection() as conn:
            tt, vv = hist.read_arrays(conn, row["output"])
        for t, v in zip(tt.tolist(), vv.tolist()):
            day = datetime.fromtimestamp(t / 1000, Z).date().isoformat()
            out[day] = out.get(day, 0) + v
    return {k: v for k, v in out.items() if k in WHOLE}


def _view(app) -> dict:
    return energy.summary(app, "x", None, D0.timestamp(), (D0 + timedelta(days=DAYS)).timestamp())["sites"][0]["daily"]


def _upgraded(app, cid) -> None:
    """The upgrade, then its staging run to the live edge, accepted."""
    for i in range(12):  # each pass a quarter hour on: staged to the live edge, then ready
        calc_versions.stage_tick(app, NOW_MS + i * 900_000)
        if not any(v["state"] == "pending" for v in calcs.get(app, cid)["versions"]):
            break


def test_a_legacy_meter_kwh_install_is_upgraded_and_counts_the_site_meter_alone(app):
    _has_upgrade()
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    before = _days(app, cid)
    # the siteMeter and the other main meter, added (5eb0259 also books the first rise of a day on the day before)
    assert [before[d] for d in sorted(before)][1:] == [144.0, 144.0], before
    assert set(_view(app).values()) == {96.0}

    got = calc_library.upgrade(app)
    assert [(r["id"], r["key"], r["from"]) for r in got] == [(cid, "meter_kwh", "5eb0259")], got
    _upgraded(app, cid)
    c = calcs.get(app, cid)
    assert c["definition"]["pick"] == "site meters" and c["version"] == 2, c["versions"]
    assert calc_library.matches(c)["differs"] is False
    # its description was the old template's own wording: now the current template's
    assert c["definition"]["description"] == calc_library.definition("meter_kwh")["description"]
    after = _days(app, cid)
    assert after == _view(app) and set(after.values()) == {96.0}, (after, _view(app))


def test_the_upgrade_is_audited_and_idempotent(app):
    _has_upgrade()
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    first = calc_library.upgrade(app)
    assert len(first) == 1 and first[0]["state"] == "pending", first
    again = calc_library.upgrade(app)  # while it stages: not a second version
    assert again == [{"id": cid, "key": "meter_kwh", "skipped": "a pending version is open"}], again
    _upgraded(app, cid)
    assert calc_library.upgrade(app) == []  # current: nothing to do
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT action, who, detail, version FROM calc_audit WHERE calc_id = ? AND action LIKE "
                            "'library upgrade%' ORDER BY id", (cid,)).fetchall()
    import json

    assert [(a, w, v) for a, w, _d, v in rows] == [("library upgrade", "library upgrade", 2),
                                                    ("library upgrade accepted", "library upgrade", 2)], rows
    detail = json.loads(rows[0][2])
    assert detail["from"] == "5eb0259" and detail["to"].startswith("current ") and detail["key"] == "meter_kwh", detail
    assert [v["version"] for v in calcs.get(app, cid)["versions"]] == [1, 2]


def test_an_edited_library_calc_is_left_alone_and_flagged(app):
    _has_upgrade()
    cid = calcs.save(app, _legacy(precision=2), WHO)["id"]  # its owner changed it: no known version
    _settle(app)
    assert calc_library.upgrade(app) == []
    c = calcs.get(app, cid)
    assert c["version"] == 1 and [v for _d, v in sorted(_days(app, cid).items())][1:] == [144.0, 144.0]
    m = calc_library.matches(c)
    assert m == {"key": "meter_kwh", "version": None, "differs": True,
                 "what": "targets, expr, precision, quality, pick", "declined": None}, m
    k = kpis.kpi(app, "Meter kWh a day", "2026-06-01..2026-06-03")
    assert [(x["calc"], x["differs"], x["what"]) for x in k["library"]] == [(cid, True, "targets, expr, precision, quality, pick")]
    assert [x["library"] for x in kpis.every(app, "2026-06-01..2026-06-03")["kpis"]] == [k["library"]]


def test_a_calc_not_from_the_library_isnt_one():
    assert callable(getattr(calc_library, "matches", None)), "calc_library can't tell which template a calc is"
    assert calc_library.matches({"definition": {"name": "My own", "shape": "series", "targets": "site",
                                                "expr": "1"}}) is None


@pytest.mark.parametrize(("key", "rev"), [(k, v["rev"]) for k, vs in sorted(PAST.items()) for v in vs])
def test_every_earlier_template_is_known_and_none_is_the_current_one(key, rev):
    """Each earlier version, saved as it was, matches that version (so it is upgraded); the current template is
    never among them (a template changed without its old version here would leave its installs behind)."""
    old = next(v["definition"] for v in PAST[key] if v["rev"] == rev)
    m = calc_library.matches({"definition": calcs.parse(old) if _parses(old) else old})
    assert m["key"] == key and m["differs"] and m["version"] == rev, m
    assert calc_library._canon(old) != calc_library._canon(calc_library.definition(key))


def _parses(d) -> bool:
    try:
        calcs.parse(d)
        return True
    except calcs.CalcError:
        return False



def test_the_upgrade_runs_at_start(app, monkeypatch):
    """App.start_background upgrades before its loops start."""
    _has_upgrade()
    from baler.single import notify, rule_packs, weather, writes

    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    for m in (notify, weather, rule_packs, writes):  # nothing of theirs here
        monkeypatch.setattr(m, "start", lambda *_a, **_k: None)
    app.start_background(compact_every=3600, rules_every=3600, jobs_every=3600, calcs_every=3600)
    with app.pool.connection() as conn:
        got = conn.execute("SELECT version, state, saved_by FROM calc_versions WHERE calc_id = ? ORDER BY version",
                           (cid,)).fetchall()
    assert got == [(1, "current", WHO), (2, "pending", "library upgrade")], got


def test_the_calcs_page_says_a_library_calc_differs_and_in_what(app):
    import threading


    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    calcs.save(app, _legacy(precision=2), WHO)
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = requests.post(base + "/auth/login", json={"email": "viewer@example.com", "password": "correct-horse-9"},
                            timeout=10).json()["token"]
        [row] = requests.get(base + "/calcs", headers={"Authorization": f"Bearer {tok}"}, timeout=10).json()
        assert row.get("library") == {"key": "meter_kwh", "version": None, "differs": True,
                                  "what": "targets, expr, precision, quality, pick", "declined": None}, row.get("library")
    finally:
        srv.shutdown()


def test_the_owners_own_settings_are_carried_into_the_upgrade(app):
    """Review 6 of 3e44df3 (the reviewer's test_owner_refresh_and_description_are_overwritten, inverted): refresh,
    reach and the description don't change what is computed, so they aren't compared, and the upgrade keeps the
    owner's; only the computing fields become the template's."""
    _has_upgrade()
    cid = calcs.save(app, _legacy(refresh=3600, reach="week", description="Owner's note: billing meter"), WHO)["id"]
    _settle(app)
    got = calc_library.upgrade(app)
    assert [r["from"] for r in got] == ["5eb0259"], got
    _upgraded(app, cid)
    d = calcs.get(app, cid)["definition"]
    assert (d.get("refresh"), d.get("reach"), d["description"]) == (3600, "week", "Owner's note: billing meter"), d
    assert d["pick"] == "site meters" and d["targets"] == calc_library.definition("meter_kwh")["targets"], d


def _declines(app, cid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT who, version FROM calc_audit WHERE calc_id = ? AND action = 'library upgrade "
                            "declined'", (cid,)).fetchall()


def test_a_rejected_upgrade_is_declined_and_not_offered_again(app):
    """The reviewer's reject probe: a person's reject is a decision; the next start doesn't undo it."""
    from baler.single import calc_versions

    _has_upgrade()
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    v = calc_library.upgrade(app)[0]["version"]
    calc_versions.reject(app, cid, v, WHO, reason="we bill on both meters")
    assert _declines(app, cid) == [(WHO, v)]
    again = calc_library.upgrade(app)  # the next start
    assert again == [{"id": cid, "key": "meter_kwh", "skipped": f"library upgrade declined by {WHO}"}], again
    _upgraded(app, cid)
    assert calcs.get(app, cid)["version"] == 1
    m = calc_library.matches(calcs.get(app, cid), app)
    assert m["declined"] == WHO and m["says"] == (f"library upgrade declined by {WHO}; differs from the current "
                                                  "template"), m


def test_a_rollback_of_the_upgrade_is_declined_and_not_undone(app):
    """The reviewer's rollback probe."""
    from baler.single import calc_versions

    _has_upgrade()
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    calc_library.upgrade(app)
    _upgraded(app, cid)
    assert calcs.get(app, cid)["version"] == 2
    calc_versions.rollback(app, cid, 1, WHO, reason="back to what we bill on")
    assert _declines(app, cid) == [(WHO, 2)]
    assert calc_library.upgrade(app) == [{"id": cid, "key": "meter_kwh",
                                          "skipped": f"library upgrade declined by {WHO}"}]
    _upgraded(app, cid)
    assert calcs.get(app, cid)["version"] == 1


def test_a_later_template_version_is_offered_after_a_decline(app, monkeypatch):
    from baler.single import calc_versions

    _has_upgrade()
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    v = calc_library.upgrade(app)[0]["version"]
    calc_versions.reject(app, cid, v, WHO)
    monkeypatch.setitem(calc_library.TEMPLATES, "meter_kwh", {**calc_library.TEMPLATES["meter_kwh"], "precision": 3})
    got = calc_library.upgrade(app)  # another template version: a new offer
    assert len(got) == 1 and got[0]["from"] == "5eb0259" and got[0]["state"] == "pending", got


@pytest.mark.xfail(strict=True, reason="follow-up (sn-trustfix2-followup, review 7 MEDIUM): the decline is recorded "
                                       "only when a rollback starts from the upgrade's own version")
def test_a_rollback_to_before_the_upgrade_after_a_later_edit_is_declined(app):
    """The reviewer's probe (review 7 of 12b4e6d): upgrade accepted (v2), the owner saves v3 (a refresh change),
    then rolls back to v1 (the 5eb0259 definition). That is a decline of the upgrade too: the next start must not
    re-apply it."""
    cid = calcs.save(app, _legacy(), WHO)["id"]
    _settle(app)
    calc_library.upgrade(app)
    _upgraded(app, cid)
    assert calcs.get(app, cid)["version"] == 2
    d = dict(calcs.get(app, cid)["definition"])
    d["refresh"] = 1800
    calcs.save(app, {**d, "id": cid}, WHO)
    _upgraded(app, cid)
    for v in calcs.get(app, cid)["versions"]:
        if v["state"] == "pending":
            calc_versions.accept(app, cid, v["version"], WHO)
    calc_versions.rollback(app, cid, 1, WHO, reason="back to what we bill on")
    for i in range(12):
        calc_versions.stage_tick(app, NOW_MS + i * 900_000)
    for v in calcs.get(app, cid)["versions"]:
        if v["state"] == "pending":
            calc_versions.accept(app, cid, v["version"], WHO)
    again = calc_library.upgrade(app)
    assert not any("from" in x for x in again), again
