"""#564: one page lists the last shift's notes and actions for every site the reader may see, and a note can be
left for one building or for all. A reader limited to some sites sees only theirs, cannot leave a note for all, and
a note left for all names no site."""

from __future__ import annotations

import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single import findings_morning as fm

PW = "correct horse battery staple"
SITES = {s: f"urn:equip:haystack:site:{s}" for s in ("alpha", "zulu")}
RECS = [{"id": {"_kind": "ref", "val": s}, "dis": f"{s.title()} Campus", "site": {"_kind": "marker"}, "tz": "Toronto",
         "area": {"_kind": "number", "val": 1000, "unit": "ft²"}} for s in SITES]


@pytest.fixture()
def env(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in RECS], "site")
    now = time.time()
    with app.pool.connection() as conn:
        for n, (s, uri) in enumerate(SITES.items(), 1):
            fid = conn.execute(
                "INSERT INTO findings (site, number, kind, subject, title, class, state, first_seen, last_seen, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id",
                (uri, n, "manual", s, f"{s} boiler loud", "comfort", "new", now, now, now, now)).fetchone()[0]
            conn.execute("INSERT INTO finding_events (finding_id, at, who, who_kind, action) VALUES (?,?,?,?,?)",
                         (fid, now - 60, "Night Nora", "user", "snoozed"))
    claims = {}
    for who, role, sites in (("admin", "admin", None), ("op", "operator", [SITES["alpha"]]),
                             ("wide", "operator", None), ("view", "viewer", None)):
        app.accounts.create_user(f"{who}@example.com", PW, role, **({"sites": sites} if sites else {}))
        with app.pool.connection() as conn:
            uid = conn.execute("SELECT id FROM users WHERE email = ?", (f"{who}@example.com",)).fetchone()[0]
        claims[who] = {"sub": uid, "role": role}
    return app, claims


def test_every_site_lists_notes_and_actions_by_site(env):
    app, c = env
    fm.add_note(app, c["admin"], SITES["alpha"], "alpha fan is loud")
    fm.add_note(app, c["admin"], SITES["zulu"], "zulu door sticks")
    out = fm.morning(app, c["admin"], "all")
    by = {b["dis"]: b for b in out["by_site"]}
    assert set(by) == {"Alpha Campus", "Zulu Campus"}
    assert [n["text"] for n in by["Zulu Campus"]["notes"]] == ["zulu door sticks"]
    assert [(d["ref"], d["action"], d["who"]) for d in by["Alpha Campus"]["done"]] == [("F-1", "snoozed", "Night Nora")]
    assert out["can_leave_for_all"] is True


def test_a_limited_reader_sees_only_their_sites_and_a_note_for_all_only_as_a_note(env):
    app, c = env
    fm.add_note(app, c["admin"], SITES["zulu"], "zulu door sticks")
    fm.add_note(app, c["admin"], fm.EVERY, "hand sanitiser is out")
    out = fm.morning(app, c["op"], "all")
    text = str(out).lower()
    assert "zulu" not in text
    assert [b["dis"] for b in out["by_site"]] == ["Alpha Campus"]
    assert [n["text"] for n in out["notes_for_all"]] == ["hand sanitiser is out"]
    assert set(out["notes_for_all"][0]) == {"id", "text", "who", "at", "at_local"}
    assert out["can_leave_for_all"] is False


def test_a_note_for_all_shows_on_every_sites_page_and_lists_no_actions(env):
    app, c = env
    note = fm.add_note(app, c["admin"], fm.EVERY, "fire drill Friday")
    assert note["done"] == []
    for s in SITES.values():
        m = fm.morning(app, c["admin"], s, record=False)
        assert [(n["text"], n["for_all"]) for n in m["notes"]] == [("fire drill Friday", True)]
        assert [n["text"] for n in fm.notes(app, s, "UTC")] == ["fire drill Friday"]


def test_leaving_a_note_for_all_needs_the_role_and_every_site(env):
    import threading

    requests = pytest.importorskip("requests")
    from baler.single.app import make_server

    app, _c = env
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        def post(who, path, body):
            tok = requests.post(base + "/auth/login", json={"email": f"{who}@example.com", "password": PW},
                                timeout=10).json()["token"]
            return requests.post(base + path, json=body, headers={"Authorization": f"Bearer {tok}"}, timeout=10)

        assert post("wide", "/morning/notes", {"site": "all", "text": "bins out"}).status_code == 201
        assert post("view", "/morning/notes", {"site": "all", "text": "x"}).status_code == 403
        r = post("op", "/morning/notes", {"site": "all", "text": "x"})
        assert r.status_code == 403 and "zulu" not in r.text.lower()
        assert post("op", "/morning/notes", {"site": SITES["alpha"], "text": "alpha only"}).status_code == 201
        with app.pool.connection() as conn:
            assert [r[0] for r in conn.execute("SELECT site FROM shift_notes ORDER BY id")] == [fm.EVERY,
                                                                                               SITES["alpha"]]
            nid = conn.execute("SELECT id FROM shift_notes WHERE site = ?", (fm.EVERY,)).fetchone()[0]
        # a limited operator cannot take a note for all sites off everyone's page
        assert post("op", f"/morning/notes/{nid}/dismiss", {}).status_code == 404
        assert post("wide", f"/morning/notes/{nid}/dismiss", {}).status_code == 200
    finally:
        srv.shutdown()
