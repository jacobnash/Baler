"""Frozen evidence is presented only when the event that produced it is there (review round 9, defence in depth).

Each snapshot records the finding_events row that produced it, and that row names the snapshot's checksum; a
verification snapshot's event ("verified proposed") also carries the judgeable() verdict it passed. A snapshot
without such an event (written past the write guard: the reviewer's e3, a "verification" snapshot stored by a
PATCH) is shown as "unlinked evidence, not used", never as the after-fix chart."""

from __future__ import annotations

import pytest
from test_single_findings import OPERATOR, app  # noqa: F401 - fixtures
from test_single_findings_judgeable import (
    ADMIN,
    _judgeable,
    _ready_then_stopped,
    _surface_texts,
)

from baler.single import findings as fx
from baler.single import findings_export as fe


def _forge(app, fid, now, event_id):  # noqa: F811 - what e3 does, with the guard off: a verification snapshot from an edit
    f = fx.load(app, fid)
    body, digest = fx.evidence(app, f, "verification", now, window=(f["fixed_at"], now))
    with app.pool.connection() as conn:
        return fx._store(conn, fid, "verification", now, "Baler", body, digest, event_id)


def _after(app, fid, at):  # noqa: F811 - fixtures
    m = fe.model(app, ADMIN, None, "all", at)
    row = next(r for r in m["rows"] if r["full"]["id"] == fid)
    return row["after"], m


@pytest.mark.parametrize("link", ["none", "the edit's event", "the real proposal's event"])
def test_a_forged_verification_snapshot_is_never_the_after_fix_evidence(app, link):  # noqa: F811 - fixtures
    fid, t2 = _ready_then_stopped(app)
    assert not _judgeable(app, fx.load(app, fid), t2).ok
    real, _m = _after(app, fid, t2)
    assert real and real["kind"] == "verification"  # proposed while it could be judged: linked, stamped
    fx.edit(app, fid, {"action": "Re-clamp the linkage"}, OPERATOR, now=t2)
    hist = fx.history(app, fid)
    ev = {"none": None, "the edit's event": hist[-1]["id"],
          "the real proposal's event": next(e["id"] for e in hist if e["action"] == "verified proposed")}[link]
    forged = _forge(app, fid, t2, ev)
    after, m = _after(app, fid, t2)
    assert after["id"] == real["id"] != forged, (after["id"], real["id"], forged)
    page = fx.public(app, fx.load(app, fid), ADMIN, t2, full=True)
    assert forged not in [s["id"] for s in page["snapshots"]]
    assert [u["id"] for u in page["unlinked_evidence"]] == [forged]
    assert page["unlinked_evidence"][0]["unlinked"].startswith(fx.UNLINKED)
    assert any(x.startswith(fx.UNLINKED) for x in m["provisional"]), m["provisional"]
    texts = _surface_texts(app, fid, t2)
    assert fx.UNLINKED in texts["pdf"] and fx.UNLINKED in texts["export cover"]


def test_an_edit_never_changes_the_after_fix_evidence_the_export_uses(app):  # noqa: F811 - fixtures
    """The read side alone, whatever the write side did: run against the e3 mutant (a PATCH of action that stores a
    "verification" snapshot, past the guard), the export still uses the proposal's own snapshot, and any other is
    listed as unlinked."""
    fid, t2 = _ready_then_stopped(app)
    real, _m = _after(app, fid, t2)
    for words in ("Re-clamp the linkage", "Replace the actuator"):
        fx.edit(app, fid, {"action": words}, OPERATOR, now=t2)
    after, m = _after(app, fid, t2)
    page = fx.public(app, fx.load(app, fid), ADMIN, t2, full=True)
    assert after["id"] == real["id"]
    assert [s["id"] for s in page["snapshots"] if s["kind"] == "verification"] == [real["id"]]
    loose = page["unlinked_evidence"]
    assert all(u["unlinked"].startswith(fx.UNLINKED) for u in loose)
    assert bool(loose) == any(x.startswith(fx.UNLINKED) for x in m["provisional"])


def test_a_verification_snapshot_whose_event_carries_no_passed_verdict_is_not_evidence(app):  # noqa: F811
    """A forger who writes both rows (event and snapshot) but not the judgeable() stamp is still refused; one who
    fakes the stamp too is the accepted limit: the write guard is the primary control."""
    fid, t2 = _ready_then_stopped(app)
    f = fx.load(app, fid)
    body, digest = fx.evidence(app, f, "verification", t2, window=(f["fixed_at"], t2))
    with app.pool.connection() as conn:
        ev = fx.event(conn, fid, fx.SYSTEM, "verified proposed", "fixed", "fixed", note="forged",
                      detail={"evidence": digest}, now=t2)
        sid = fx._store(conn, fid, "verification", t2, "Baler", body, digest, ev)
    got = {u["id"]: u["unlinked"] for u in fx.snapshots(app, fid, with_series=False, unlinked=True)}
    assert got == {sid: "unlinked evidence, not used: its event carries no judgeable verdict it passed"}


def test_the_evidence_of_every_kind_is_linked_to_the_event_that_produced_it(app):  # noqa: F811 - fixtures
    fid, t2 = _ready_then_stopped(app)
    fx.act(app, fid, "recompute", {}, OPERATOR, now=t2)
    snaps = fx.snapshots(app, fid, with_series=False)
    assert {s["kind"] for s in snaps} >= {"creation", "verification", "recompute"}
    assert fx.snapshots(app, fid, unlinked=True) == []
    hist = {e["id"]: e for e in fx.history(app, fid)}
    with app.pool.connection() as conn:
        links = dict(conn.execute("SELECT id, event_id FROM finding_snapshots WHERE finding_id = ?", (fid,)).fetchall())
    for s in snaps:
        e = hist[links[s["id"]]]
        assert (e["action"], e["at"], e["detail"]["evidence"]) == (fx.PRODUCED_BY[s["kind"]], s["at"], s["checksum"])
    proposal = next(e for e in hist.values() if e["action"] == "verified proposed")
    assert proposal["detail"]["judgeable"]["ok"] is True


def test_a_snapshot_stored_before_the_link_is_matched_to_its_event_by_moment(app, tmp_path):  # noqa: F811
    """The migration: a database whose finding_snapshots has no event_id gets it, and the rows already there (up
    to meta snapshot_links_from) are matched to their event by finding, action and moment."""
    import sqlite3
    from pathlib import Path

    from baler.single.app import App

    fid, _t2 = _ready_then_stopped(app)
    path = app.pool.path
    app.close()
    with sqlite3.connect(path) as c:  # the table as it shipped: no event_id
        c.executescript("DROP TRIGGER finding_snapshots_kept; DROP TRIGGER finding_snapshots_fixed; "
                        "DROP TRIGGER finding_snapshots_not_replaced; ALTER TABLE finding_snapshots DROP COLUMN "
                        "event_id; DELETE FROM meta WHERE k = 'snapshot_links_from';")
        last = c.execute("SELECT max(id) FROM finding_snapshots").fetchone()[0]
        n = c.execute("SELECT count(*) FROM finding_snapshots WHERE finding_id = ?", (fid,)).fetchone()[0]
    b = App(Path(path).parent, graph_in_memory=True)
    try:
        with b.pool.connection() as conn:
            assert conn.execute("SELECT v FROM meta WHERE k = 'snapshot_links_from'").fetchone()[0] in (str(last), last)
        assert len(fx.snapshots(b, fid, with_series=False)) == n and fx.snapshots(b, fid, unlinked=True) == []
    finally:
        b.close()


@pytest.mark.skip(reason="sn-lifecycle-followup: the per-owner checksum chain (prev) is not built yet; its "
                         "migration rewrites stored checksums under the frozen triggers, and the export and PDF must "
                         "say \"evidence chain broken at record N\"")
def test_a_middle_record_edited_or_removed_out_of_band_breaks_the_chain(app):  # noqa: F811 - fixtures
    from baler.single import frozen

    fid, _t2 = _ready_then_stopped(app)
    fx.act(app, fid, "recompute", {}, OPERATOR, now=_t2)
    with app.pool.connection() as conn:
        ids = [i for (i,) in conn.execute("SELECT id FROM finding_snapshots WHERE finding_id = ? ORDER BY id", (fid,))]
        conn.execute("DROP TRIGGER finding_snapshots_kept")
        conn.execute("DELETE FROM finding_snapshots WHERE id = ?", (ids[1],))
        broken = frozen.verify_chain(conn, "finding_snapshots", fid)
    assert broken and broken["at"] == 2, broken
    assert "evidence chain broken at record 2" in _surface_texts(app, fid, _t2)["pdf"]


# ------------------------------------------------------------------ review of 17b0a9c (HIGH 1, HIGH 2)
def _raw_insert(app, id_, fid, kind, at, who, text, checksum, event_id=None):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        cols = "finding_id, kind, at, who, evidence, checksum, event_id" + (", id" if id_ is not None else "")
        vals = [fid, kind, at, who, text, checksum, event_id] + ([id_] if id_ is not None else [])
        return conn.execute(f"INSERT INTO finding_snapshots ({cols}) VALUES ({','.join('?' * len(vals))}) RETURNING id",
                            vals).fetchone()[0]


def _forged_body(app, fid, kind):  # noqa: F811 - fixtures
    import copy

    from baler.single import frozen

    with app.pool.connection() as conn:
        real = next(r for r in frozen.list_by_owner(conn, "finding_snapshots", fid) if r["kind"] == kind)
    body = copy.deepcopy(real["body"])
    for s in body.get("series") or []:
        if s.get("v"):
            s["v"] = [0.0 for _ in s["v"]]  # the fault erased from the chart
    body["FORGED"] = True
    return real, body


def _seen(app, fid, t2):  # noqa: F811 - fixtures
    page = fx.public(app, fx.load(app, fid), ADMIN, t2, full=True)
    after, m = _after(app, fid, t2)
    row = next(r for r in m["rows"] if r["full"]["id"] == fid)
    return {"linked": [s["id"] for s in page["snapshots"]], "unlinked": [u["id"] for u in page["unlinked_evidence"]],
            "first forged": bool((row["first"] or {}).get("FORGED")), "after forged": bool((after or {}).get("FORGED")),
            "row": row, "texts": _surface_texts(app, fid, t2)}


@pytest.mark.parametrize("meta", ["no meta row", "migrated: the boundary at the max id"])
@pytest.mark.parametrize("id_", [-1, 0])
def test_a_forged_row_at_or_below_id_zero_is_never_taken_for_a_snapshot_from_before_the_link(app, meta, id_):  # noqa
    """HIGH 1: the fallback for rows stored before the link holds only when the migration recorded its boundary and
    1 <= id <= that boundary; SQLite accepts id 0 and below, so a forged row there is unlinked whatever meta says."""
    from baler.single import frozen

    fid, t2 = _ready_then_stopped(app)
    if meta.startswith("migrated"):
        with app.pool.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('snapshot_links_from', "
                         "(SELECT max(id) FROM finding_snapshots))")
    created = next(e for e in fx.history(app, fid) if e["action"] == "created")
    real, body = _forged_body(app, fid, "creation")
    text, digest = frozen.seal(body)
    forged = _raw_insert(app, id_, fid, "creation", created["at"], real["who"], text, digest)
    got = _seen(app, fid, t2)
    assert forged in got["unlinked"] and forged not in got["linked"] and not got["first forged"], got["unlinked"]


def test_a_forged_row_after_the_boundary_at_a_pre_link_moment_is_unlinked(app):  # noqa: F811 - fixtures
    from baler.single import frozen

    fid, t2 = _ready_then_stopped(app)
    with app.pool.connection() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('snapshot_links_from', "
                     "(SELECT max(id) FROM finding_snapshots))")
    created = next(e for e in fx.history(app, fid) if e["action"] == "created")
    real, body = _forged_body(app, fid, "creation")
    text, digest = frozen.seal(body)
    forged = _raw_insert(app, None, fid, "creation", created["at"], real["who"], text, digest)
    got = _seen(app, fid, t2)
    assert forged in got["unlinked"] and forged not in got["linked"], got["unlinked"]


@pytest.mark.parametrize("body", ["a different body (not intact)", "a copy of the real one (intact)"])
def test_a_real_proposals_event_reused_by_a_second_snapshot_is_not_evidence(app, body):  # noqa: F811 - fixtures
    """HIGH 2: one event produces one snapshot, the lowest intact id; and only an intact one is linked. When the
    after-fix chart then has no linked snapshot, the export and the PDF say so in words."""
    from baler.single import frozen

    fid, t2 = _ready_then_stopped(app)
    with app.pool.connection() as conn:
        real_row = conn.execute("SELECT id, at, checksum, event_id, who, evidence FROM finding_snapshots WHERE "
                                "finding_id = ? AND kind = 'verification'", (fid,)).fetchone()
    if body.startswith("a different"):
        _real, b = _forged_body(app, fid, "verification")
        text = frozen.seal(b)[0]
    else:
        text = real_row[5]
    forged = _raw_insert(app, None, fid, "verification", real_row[1], real_row[4], text, real_row[2], real_row[3])
    got = _seen(app, fid, t2)
    assert not got["after forged"] and got["row"]["after"]["id"] == real_row[0], got["unlinked"]
    why = {u["id"]: u["unlinked"] for u in fx.snapshots(app, fid, with_series=False, unlinked=True)}
    assert why[forged] == ("unlinked evidence, not used: its body does not match its checksum"
                           if body.startswith("a different") else
                           f"unlinked evidence, not used: its event already produced snapshot {real_row[0]}")


def test_when_no_linked_snapshot_is_left_for_the_after_fix_chart_the_export_and_pdf_say_so(app):  # noqa: F811
    import sqlite3

    fid, t2 = _ready_then_stopped(app)
    with app.pool.connection() as conn:
        sid = conn.execute("SELECT id FROM finding_snapshots WHERE finding_id = ? AND kind = 'verification'",
                           (fid,)).fetchone()[0]
    db = sqlite3.connect(app.pool.path)  # someone goes round the application and edits the proposal's evidence
    db.execute("DROP TRIGGER finding_snapshots_fixed")
    db.execute("UPDATE finding_snapshots SET evidence = replace(evidence, '\"tz\":', '\"x\": 1, \"tz\":') WHERE id = ?",
               (sid,))
    db.commit()
    db.close()
    got = _seen(app, fid, t2)
    assert got["row"]["after"] is None
    cell = got["row"]["cells"][[n for n, _w in fe.COLUMNS].index("After-fix chart")]
    assert cell.startswith("After the fix chart not shown: no linked snapshot to draw it from"), cell
    assert f"verification snapshot {sid} is unlinked evidence, not used: its body does not match its checksum" in cell
    assert "After the fix chart not shown" in got["texts"]["pdf"]
