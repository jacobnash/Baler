"""QA writes items 6 and 7, and the two paths QA could not reach with three points.

6  Every attempt on a write route is in the audit, refused ones too: not signed in, a viewer,
   an operator on an admin's route, a missing reason, a bad level, with who (if anyone) and
   where from (client address, UI or Haystack). A site can ask for a real reason.
7  A level is a whole number (8.5, "8" and true are refused, not read as 8 or 1); errors are
   plain words; ending an override is an explicit `action: relinquish` (a request that drops
   the value is refused, not read as a relinquish); a malformed schedule is a 400 before
   anything is sent, and a controller that calls it invalid is a 400 too, while a controller
   that doesn't answer is still a 502.
Also: the ten-point cap and an admin's confirm past it (eleven writable points), and the
operator role end to end.
"""

from __future__ import annotations

import pytest

pytest.importorskip("amqtt")
requests = pytest.importorskip("requests")

from test_single_writes import EQUIP, SP, WEEK, _ref, bare, site  # noqa: F401 - fixtures

from baler import record_edit

VAVS = [f"urn:point:fbf/site-a/ahu-1/cap-{i}" for i in range(11)]


def _audit(base, hdr, **params):
    r = requests.get(base + "/writes/audit", headers=hdr("admin@example.com"), params={"limit": 50, **params})
    assert r.status_code == 200, r.text
    return r.json()


def _post(base, headers, path="/writes", **body):
    return requests.post(base + path, headers=headers, json=body, timeout=30)


# --------------------------------------------------------------------------- 6: who and where, refused ones too


def test_refused_at_the_door_is_audited_with_who_and_where(site):  # noqa: F811
    _app, base, hdr, win = site
    sent = len(win.seen)
    body = {"point": _ref(SP), "value": 70, "level": 8, "reason": "too warm in 3F"}
    assert _post(base, {}, **body).status_code == 401
    assert _post(base, hdr("viewer@example.com"), **body).status_code == 403
    assert _post(base, hdr(), "/writes/default", point=_ref(SP), value=71, reason="new default").status_code == 403
    assert _post(base, hdr(), "/writes/sites", site="site-a", enabled=False, reason="x").status_code == 403
    assert len(win.seen) == sent  # nothing reached the controller
    rows = [a for a in _audit(base, hdr) if a["action"] == "refused"][:4]
    got = [(a["who"], a["target"], a["error"], a["ip"], a["via"]) for a in reversed(rows)]
    # QA regression 6: the point, value, level and reason they sent are recorded too; the route goes in the error
    assert got == [
        ("not signed in", SP, "not signed in (route:POST /writes)", "127.0.0.1", "ui"),
        ("viewer@example.com", SP, "a viewer may not; needs operator (route:POST /writes)", "127.0.0.1", "ui"),
        ("op@example.com", SP, "a operator may not; needs admin (route:POST /writes/default)", "127.0.0.1", "ui"),
        ("op@example.com", "site:site-a", "a operator may not; needs admin (route:POST /writes/sites)", "127.0.0.1", "ui"),
    ]
    assert [(a["value"], a["level"], a["reason"]) for a in reversed(rows)] == [
        (70, 8, "too warm in 3F"), (70, 8, "too warm in 3F"), (71, None, "new default"), (None, None, "x")]


@pytest.mark.parametrize(("body", "says"), [
    ({"value": 70, "level": 8}, "say why (reason)"),
    ({"value": 70, "level": 8.5, "reason": "too warm in 3F"}, "level is a whole number, not 8.5"),
    ({"value": 70, "level": "8", "reason": "too warm in 3F"}, 'level is a whole number, not "8"'),
    ({"value": 70, "level": True, "reason": "too warm in 3F"}, "level is a whole number, not true"),
    ({"value": 70, "level": 8, "minutes": "abc", "reason": "too warm in 3F"}, 'minutes is a number of minutes, not "abc"'),
    ({"value": 70, "level": 8, "minutes": -5, "reason": "too warm in 3F"}, "minutes is a number over 0"),
    ({"value": 70, "level": 3, "reason": "too warm in 3F"}, "below the write floor"),
    ({"value": "warm", "level": 8, "reason": "too warm in 3F"}, "number"),
])
def test_every_refusal_says_why_in_plain_words_and_is_audited_once(site, body, says):  # noqa: F811
    _app, base, hdr, _win = site
    before = len(_audit(base, hdr))
    r = _post(base, hdr(), point=_ref(SP), **body)
    assert r.status_code in (400, 403) and says in r.json()["error"], r.json()
    assert "could not convert" not in r.json()["error"] and "invalid literal" not in r.json()["error"]
    rows = _audit(base, hdr)
    assert len(rows) == before + 1  # one row: not none, not two
    a = rows[0]
    assert (a["action"], a["who"], a["ok"], a["ip"], a["via"]) == ("refused", "op@example.com", False, "127.0.0.1", "ui")
    assert says in a["error"]


def test_haystack_point_write_is_audited_with_its_caller_and_address(site):  # noqa: F811
    import openhay as oh

    _app, base, hdr, _win = site

    def pw(headers, level):
        g = oh.Grid.from_rows([{"id": oh.Ref(_ref(SP)[1:]), "level": oh.Number(level), "val": oh.Number(69)}])
        return requests.post(base + "/api/pointWrite", data=oh.encode_grid(g, "zinc").encode(),
                             headers={**headers, "Content-Type": "text/zinc", "Accept": "text/zinc"})

    assert pw({}, 8).status_code == 401
    assert pw(hdr("viewer@example.com"), 8).status_code == 403
    g = oh.decode_grid(pw(hdr(), 8.5).text)
    assert g.is_error and "level is a whole number 1-17, not 8.5" in g.meta["dis"]
    assert not oh.decode_grid(pw(hdr(), 8).text).is_error
    rows = _audit(base, hdr)
    door = [(a["who"], a["target"], a["via"], a["value"], a["level"], a["error"]) for a in rows
            if "(haystack:pointWrite)" in (a["error"] or "")]
    assert door == [("viewer@example.com", SP, "haystack", 69, 8, "a viewer may not; needs operator (haystack:pointWrite)"),
                    ("not signed in", SP, "haystack", 69, 8, "not signed in (haystack:pointWrite)")]
    ok = next(a for a in rows if a["action"] == "pointWrite")
    assert (ok["who"], ok["ip"], ok["via"], ok["value"]) == ("op@example.com", "127.0.0.1", "haystack", 69)


def test_the_switch_has_a_history_of_its_own_and_the_write_audit_leaves_the_mutes_out(site):  # noqa: F811
    """#491: when a site's commands were turned on and off, by whom and why."""
    app, base, hdr, _ = site
    admin = hdr("admin@example.com")
    assert requests.post(base + "/writes/sites", headers=admin, json={"site": "site-a", "enabled": False, "reason": "season over"}).ok
    app.writes.audit("op@example.com", "mute", SP, value={"period": 1}, by={"key": None, "ip": None, "via": "mute"})
    read = lambda **q: requests.get(base + "/writes/audit", headers=hdr(), params=q).json()
    assert [(a["action"], a["who"], a["reason"]) for a in read(site="site-a")] == [
        ("disable", "admin@example.com", "season over"), ("enable", "admin@example.com", "commissioning done")]
    assert read(site="site-b") == []
    assert {a["action"] for a in read(via="write")} >= {"enable", "disable"} and "mute" not in {a["action"] for a in read(via="write")}
    assert [(a["action"], a["dis"]) for a in read(via="mute")] == [("mute", "AHU-1 Zone Setpoint")]


def test_each_row_of_the_write_audit_is_on_the_clock_of_the_site_it_is_about(site):  # noqa: F811
    from baler import record_edit

    app, base, hdr, _ = site
    unit = "urn:equip:fbf/site-b/rtu-1"
    for key, tz, conn, equip in (("harbor", "Los_Angeles", "site-a", "ahu-2"), ("pier", "Chicago", "site-b", "rtu-1"), ("elm", "Denver", "site-a", "ahu-3")):
        record_edit.create_record(app.store, "site", f"urn:site:test/{key}", {"dis": key, "tags": {"tz": tz}})
        record_edit.create_record(app.store, "equip", f"urn:equip:fbf/{conn}/{equip}", {"dis": equip, "tags": {
            "windrowSite": conn, "windrowInstance": "w1"}}, f"urn:site:test/{key}")
    by = {"who": "admin@example.com", "key": "user:test"}
    app.writes.set_site("site-b", by, "signed off", enabled=True)
    for target in (unit, "urn:equip:fbf/site-a/ahu-2 schedule,1", "urn:equip:fbf/site-a/gone"):
        app.writes.audit("op@example.com", "schedule", target)
    got = {a["target"]: a["tz"] for a in requests.get(base + "/writes/audit", headers=hdr(), params={"via": "write"}).json()}
    assert got[unit] == got["site:site-b"] == "America/Chicago"
    assert got["urn:equip:fbf/site-a/ahu-2 schedule,1"] == "America/Los_Angeles"
    assert got["site:site-a"] is None  # its connector reaches two sites with clocks of their own: the reader's
    serves = requests.get(base + "/writes", headers=hdr(), params={"point": _ref(SP)}).json()["site"]["serves"]
    assert {s["dis"]: s["tz"] for s in serves} == {"harbor": "America/Los_Angeles", "elm": "America/Denver"}


def test_refused_writes_cannot_push_the_switchs_history_out(site):  # noqa: F811
    """A refused write keeps what its sender called the point; that text must not read as a connector's switch."""
    app, base, hdr, _ = site
    for i in range(60):
        requests.post(base + "/writes", headers=hdr() if i % 2 else {}, json={"point": "site:site-a" if i % 3 else "@site:site-a",
                                                                              "value": 1, "reason": "x"})
    requests.post(base + "/writes/sites", json={"site": "site-a", "enabled": True, "reason": "x"})  # not signed in
    rows = requests.get(base + "/writes/audit", headers=hdr(), params={"site": "site-a", "limit": 50}).json()
    assert [(a["action"], a["who"], a["reason"]) for a in rows] == [("enable", "admin@example.com", "commissioning done")]
    with app.pool.connection() as conn:
        told = {r[0] for r in conn.execute("SELECT DISTINCT target FROM write_audit WHERE action = 'refused'").fetchall()}
    assert told == {"not an id: site:site-a", "not an id: @site:site-a", "site:site-a"}  # the last: the switch itself, refused


def test_a_site_can_ask_for_a_real_reason(site):  # noqa: F811
    import openhay as oh

    _app, base, hdr, _win = site
    admin = hdr("admin@example.com")
    r = _post(base, admin, "/writes/sites", site="site-a", require_reason="yes", reason="policy")
    assert r.status_code == 400 and "require_reason is true or false" in r.json()["error"]
    r = _post(base, admin, "/writes/sites", site="site-a", require_reason=True, reason="audit asked for it")
    assert r.status_code == 200 and r.json()["require_reason"] is True
    for weak in ("x", "test", "because"):
        r = _post(base, hdr(), point=_ref(SP), value=70, level=8, reason=weak)
        assert r.status_code == 400 and "asks for a real reason" in r.json()["error"], weak
    r = _post(base, hdr(), point=_ref(SP), value=70, level=8, reason="tenant on 3F too warm")
    assert r.status_code == 200, r.text
    # Haystack's pointWrite has no reason field: it isn't held to it, and is recorded with key and address
    g = oh.Grid.from_rows([{"id": oh.Ref(_ref(SP)[1:]), "level": oh.Number(9), "val": oh.Number(69)}])
    r = requests.post(base + "/api/pointWrite", data=oh.encode_grid(g, "zinc").encode(),
                      headers={**hdr(), "Content-Type": "text/zinc", "Accept": "text/zinc"})
    assert not oh.decode_grid(r.text).is_error
    weak = [a for a in _audit(base, hdr) if a["action"] == "refused" and "real reason" in (a["error"] or "")]
    assert [a["reason"] for a in weak] == ["because", "test", "x"]  # what they did say is kept


# --------------------------------------------------------------------------- 7: an explicit relinquish


def test_a_dropped_value_is_refused_not_read_as_a_relinquish(site):  # noqa: F811
    _app, base, hdr, win = site
    assert _post(base, hdr(), point=_ref(SP), value=68, level=8, reason="tenant too warm").status_code == 200
    for body, says in (({}, "no value: send the value to write, or action: relinquish"),
                       ({"value": None}, "value is null: to end this level send action: relinquish"),
                       ({"action": "relinquish", "value": 70}, "a relinquish takes no value"),
                       ({"action": "release"}, 'action is write or relinquish, not "release"')):
        r = _post(base, hdr(), point=_ref(SP), level=8, reason="client bug", **body)
        assert r.status_code == 400 and says in r.json()["error"], (body, r.json())
    assert win.arrays["fbf/site-a/ahu-1/zone-sp"] == {8: 68}  # still held
    r = _post(base, hdr(), point=_ref(SP), action="relinquish", level=8, reason="tenant happy")
    assert r.status_code == 200 and win.arrays["fbf/site-a/ahu-1/zone-sp"] == {}
    assert _audit(base, hdr)[0]["action"] == "relinquish"


# --------------------------------------------------------------------------- 7: schedules, 400 vs 502


@pytest.mark.parametrize(("body", "says"), [
    ({"weekly": {"monday": []}}, "weekly has all seven days"),
    ({"weekly": {**WEEK, "monday": [{"time": "25:00", "value": "active"}]}}, "weekly.monday[0].time is a time of day"),
    ({"weekly": {**WEEK, "monday": [{"at": "07:00", "value": "active"}]}}, "weekly.monday[0] is {time, value}"),
    ({"exceptions": [{"period": {"date": "2026-12-25"}, "priority": 0}]}, "exceptions[0].priority is a whole number 1-16"),
    ({"effective_period": ["2026-01-01"]}, "effective_period is [start date, end date]"),
    # QA R1: a reversed range was accepted and written; the schedule would never apply
    ({"effective_period": ["2026-12-31", "2026-01-01"]}, "effective_period ends before it starts: 2026-12-31 to 2026-01-01"),
    ({"effective_period": ["2026-02-30", "2026-12-31"]}, "effective_period start: 2026-02-30 is not a date"),
    ({"exceptions": [{"period": {"date_range": ["2026-12-27", "2026-12-24"]}, "times": []}]},
     "exceptions[0].period ends before it starts: 2026-12-27 to 2026-12-24"),
    ({"exceptions": [{"period": {"date": "2026-13-01"}}]}, "exceptions[0].period: '2026-13-01' has no such month or day"),
    ({"exceptions": [{"period": {"week_n_day": {"month": 12, "week": 7, "weekday": "monday"}}}]},
     "exceptions[0].period: week_n_day week is 1-5 (6 the last seven days) or null, not 7"),
    ({"exceptions": [{"period": {"week_n_day": {"weekday": "funday"}}}]}, "week_n_day weekday is monday to sunday"),
    ({"exceptions": [{"period": {"easter": True}}]}, "no such period 'easter'"),
    ({"default": "inactive", "minutes": "abc"}, 'minutes is a number of minutes, not "abc"'),
])
def test_a_malformed_schedule_is_a_400_and_nothing_is_sent(site, body, says):  # noqa: F811
    _app, base, hdr, win = site
    sent = len(win.seen)
    r = _post(base, hdr(), "/schedules", equip=_ref(EQUIP), object="schedule,1", reason="holiday hours", **body)
    assert r.status_code == 400 and says in r.json()["error"], r.json()
    assert len(win.seen) == sent
    a = _audit(base, hdr)[0]
    assert (a["action"], a["ok"], a["via"]) == ("refused", False, "ui") and says in a["error"]


def test_a_schedule_the_controller_calls_invalid_is_400_and_no_answer_is_502(site):  # noqa: F811
    app, base, hdr, win = site
    orig = win._do

    def invalid(cmd):
        if cmd["action"] == "write_schedule":
            raise RuntimeError("weekly.monday[0].value: a binary schedule takes active/inactive, got 72")
        return orig(cmd)

    # FakeWindrow answers {ok: false, error}; Windrow adds `invalid` for a malformed command
    def on(client, userdata, msg):
        import json

        if msg.topic.endswith(("/result", "/status")):
            return
        cmd = json.loads(msg.payload)
        win.seen.append(cmd)
        out = {"action": cmd["action"], "request_id": cmd.get("request_id")}
        try:
            out |= {"ok": True, "result": invalid(cmd)}
        except RuntimeError as exc:
            out |= {"ok": False, "error": str(exc), "invalid": True}
        client.publish(f"cmd/{win.site}/{win.inst}/result", json.dumps(out), qos=1)

    win.c.on_message = on
    r = _post(base, hdr(), "/schedules", equip=_ref(EQUIP), object="schedule,1", default=72, reason="holiday hours")
    assert r.status_code == 400 and "active/inactive" in r.json()["error"], r.json()
    win.c.on_message = lambda *a: None  # the site stops answering
    app.writes.commander.timeout = 1  # seconds to wait for an answer
    r = _post(base, hdr(), "/schedules", equip=_ref(EQUIP), object="schedule,1", default="active",
              reason="holiday hours")
    assert r.status_code == 502 and "didn't answer" in r.json()["error"], r.json()


# --------------------------------------------------------------------------- the ten-point cap, the operator role


def test_ten_points_then_an_admin_must_confirm(site):  # noqa: F811
    app, base, hdr, _win = site
    for i, uri in enumerate(VAVS):
        record_edit.create_record(app.store, "point", uri, {"dis": f"Cap VAV-{i}", "tags": {
            "writable": True, "sp": True, "kind": "Number"}}, EQUIP)

    def write(email, uri, **kw):
        return _post(base, hdr(email), point=_ref(uri), value=70, level=9, reason="balancing the floor", **kw)

    assert [write("op@example.com", u).status_code for u in VAVS[:10]] == [200] * 10
    r = write("op@example.com", VAVS[10])
    assert r.status_code == 409 and r.json()["needs_confirm"] is False and "more than 10" in r.json()["error"]
    assert write("op@example.com", VAVS[3]).status_code == 200  # a point already commanded doesn't count again
    assert _post(base, hdr(), point=_ref(VAVS[0]), action="relinquish", level=9,
                 reason="done with it").status_code == 200  # ending one is never capped
    # an admin past the cap is asked to confirm, and may
    assert [write("admin@example.com", u).status_code for u in VAVS[:10]] == [200] * 10
    r = write("admin@example.com", VAVS[10])
    assert r.status_code == 409 and r.json()["needs_confirm"] is True
    r = write("admin@example.com", VAVS[10], confirm=True)
    assert r.status_code == 200, r.text
    caps = [a for a in _audit(base, hdr) if a["action"] == "refused" and "more than 10" in (a["error"] or "")]
    assert [a["who"] for a in caps] == ["admin@example.com", "op@example.com"]


def test_haystack_point_write_null_relinquishes_audited_and_never_capped(site):  # noqa: F811
    """The /writes route wants action: relinquish; Haystack pointWrite keeps the spec's null val."""
    import openhay as oh

    app, base, hdr, _win = site
    for i, uri in enumerate(VAVS):
        record_edit.create_record(app.store, "point", uri, {"dis": f"Cap VAV-{i}", "tags": {
            "writable": True, "sp": True, "kind": "Number"}}, EQUIP)

    def pw(uri, *, val=..., level=9):
        row = {"id": oh.Ref(_ref(uri)[1:]), "level": oh.Number(level)}
        if val is not ...:
            row["val"] = val
        g = oh.Grid.from_rows([row], cols=list(row))
        r = requests.post(base + "/api/pointWrite", data=oh.encode_grid(g, "zinc").encode(),
                          headers={**hdr(), "Content-Type": "text/zinc", "Accept": "text/zinc"})
        return oh.decode_grid(r.text)

    assert [pw(u, val=oh.Number(70)).is_error for u in VAVS[:10]] == [False] * 10
    g = pw(VAVS[10], val=oh.Number(70))
    assert g.is_error and "more than 10" in g.meta["dis"]  # the operator is at the cap
    assert not pw(VAVS[0], val=None).is_error  # a null val relinquishes, even at the cap
    assert [r["level"] for r in app.writes.levels(VAVS[0])] == []
    g = pw(VAVS[1])  # no val column at all: a dropped field, refused
    assert g.is_error and "needs a val column" in g.meta["dis"]
    assert [r["level"] for r in app.writes.levels(VAVS[1])] == [9]
    a = next(a for a in _audit(base, hdr) if a["value"] is None and a["ok"])
    assert (a["who"], a["via"], a["level"]) == ("op@example.com", "haystack", 9)


def test_haystack_point_write_with_a_value_and_no_level_is_refused_and_id_alone_reads(site):  # noqa: F811
    """QA R3: a val with no level was answered with the priority array, as a read, and nothing was
    written: the client took it as done. Haxall 4.0.6 does the same (checked); Baler is stricter."""
    import openhay as oh

    _app, base, hdr, win = site

    def pw(**row):
        g = oh.Grid.from_rows([{"id": oh.Ref(_ref(SP)[1:]), **row}], cols=["id", *row])
        r = requests.post(base + "/api/pointWrite", data=oh.encode_grid(g, "zinc").encode(),
                          headers={**hdr(), "Content-Type": "text/zinc", "Accept": "text/zinc"})
        return oh.decode_grid(r.text)

    sent = len(win.seen)
    for row, names in (({"val": oh.Number(70)}, "val"), ({"val": None}, "val"),
                       ({"val": oh.Number(70), "who": "bms"}, "val, who"), ({"level": None, "val": oh.Number(70)}, "level, val")):
        g = pw(**row)
        assert g.is_error and g.meta["dis"].startswith(f"level required: pointWrite with {names} writes at a level"), g.meta
    assert len(win.seen) == sent  # nothing reached the controller
    rows = _audit(base, hdr)[:4]  # each attempt audited, as every refused write is (QA writes 6)
    assert [(a["action"], a["ok"], a["via"], a["who"], a["target"]) for a in rows] == [
        ("refused", False, "haystack", "op@example.com", SP)] * 4
    assert all(a["error"].startswith("level required") for a in rows)
    assert [a["value"] for a in rows] == [70, None, 70, 70][::-1]
    g = pw()  # id alone: the priority array, as before
    assert not g.is_error and [r["level"].val for r in g.rows] == list(range(1, 18))


def test_the_operator_role_end_to_end(site):  # noqa: F811
    _app, base, hdr, win = site
    op = hdr()
    st = requests.get(base + "/writes", headers=op, params={"point": _ref(SP)}).json()
    assert st["allowed_levels"] == list(range(8, 17)) and st["can_set_default"] is False
    assert _post(base, op, point=_ref(SP), value=67, level=10, minutes=15, reason="cooling test").status_code == 200
    assert _post(base, op, point=_ref(SP), value=67, level=10, permanent=True,
                 reason="cooling test").status_code == 403  # an override that never ends is an admin's
    assert _post(base, op, point=_ref(SP), action="relinquish", level=10, reason="test over").status_code == 200
    assert _post(base, op, "/writes/default", point=_ref(SP), value=73, reason="new default").status_code == 403
    assert _post(base, op, "/writes/sites", site="site-a", enabled=False, reason="stop").status_code == 403
    r = _post(base, op, "/schedules", equip=_ref(EQUIP), object="schedule,1", default="active", minutes=60,
              reason="event tonight")
    assert r.status_code == 200, r.text
    r = _post(base, op, "/schedules/revert", id=r.json()["id"], reason="event cancelled")
    assert r.status_code == 200 and r.json()["state"] == "reverted"
    assert win.arrays["fbf/site-a/ahu-1/zone-sp"] == {}


def test_the_audit_list_takes_a_plain_limit(site):  # noqa: F811
    _app, base, hdr, _win = site
    r = requests.get(base + "/writes/audit", headers=hdr(), params={"limit": "abc"})
    assert r.status_code == 400 and "limit is a whole number above zero" in r.json()["error"]


# --------------------------------------------------------------------------- QA regressions 5 and 6


@pytest.mark.parametrize("extra", [{"minutes": 30}, {"level": 8}, {"permanent": True}])
def test_a_relinquish_default_refuses_minutes_and_levels_rather_than_ignoring_them(site, extra):  # noqa: F811
    _app, base, hdr, win = site
    sent = len(win.seen)
    r = _post(base, hdr("admin@example.com"), "/writes/default", point=_ref(SP), value=73, reason="summer", **extra)
    k = next(iter(extra))
    assert r.status_code == 400 and r.json()["error"].startswith(f"a relinquish default has no {k}"), r.text
    assert len(win.seen) == sent
    a = _audit(base, hdr)[0]
    assert (a["action"], a["target"], a["value"], a["reason"]) == ("refused", SP, 73, "summer")


def test_a_refused_write_records_what_was_typed_not_the_error(site):  # noqa: F811
    """A refusal inside the command (no such point, a value out of range) kept the error's words as the reason."""
    _app, base, hdr, _win = site
    admin = hdr("admin@example.com")
    r = _post(base, admin, "/writes/default", point="@nope", value=71, reason="new default for spring")
    assert r.status_code in (400, 404), r.text
    a = _audit(base, hdr)[0]
    assert (a["action"], a["value"], a["reason"]) == ("refused", 71, "new default for spring")
    assert a["error"].startswith("set default: ") and a["reason"] not in a["error"]
    r = _post(base, hdr(), point=_ref(SP), value=70, level=3, reason="tenant asked for 70")
    assert r.status_code in (400, 403) and "below the write floor" in r.json()["error"], r.text
    a = _audit(base, hdr)[0]
    assert (a["value"], a["level"], a["reason"]) == (70, 3, "tenant asked for 70")


def test_a_refused_nan_is_recorded_as_sent(site):  # noqa: F811
    _app, base, hdr, _win = site
    r = requests.post(base + "/writes", headers={**hdr(), "Content-Type": "application/json"},
                      data='{"point": "' + _ref(SP) + '", "value": NaN, "level": 8, "reason": "probe"}', timeout=30)
    assert r.status_code == 400, r.text
    a = _audit(base, hdr)[0]
    assert (a["action"], a["value"], a["reason"]) == ("refused", "NaN", "probe")


def test_a_wrong_password_records_the_account_tried(site):  # noqa: F811
    _app, base, hdr, _win = site
    for body in ({"email": "someone@example.com", "password": "nope"}, {"password": "nope"},
                 {"email": "   ", "password": "nope"}):
        assert requests.post(base + "/auth/login", json=body, timeout=30).status_code in (401, 429)
    rows = requests.get(base + "/auth/audit", headers=hdr("admin@example.com"), timeout=30).json()
    who = [x["who"] for x in rows if x["event"] == "wrong password"][:3]
    assert who == ["(no email given)", "(no email given)", "someone@example.com"]


def test_schedule_messages_name_the_equipment_first(site):  # noqa: F811
    """QA regression 9: GET /schedules with no equip said "no such equipment: " (naming nothing); a POST for an
    unknown equipment with no payload said "nothing to write" (or complained of the object), not that the
    equipment doesn't exist."""
    _app, base, hdr, _win = site
    r = requests.get(base + "/schedules", headers=hdr(), timeout=30)
    assert r.status_code == 400 and r.json()["error"] == "which equipment? (equip: its @id)", r.text
    r = _post(base, hdr(), "/schedules", equip="@nope", reason="new hours")
    assert r.status_code == 400 and r.json()["error"] == "no such equipment: @nope", r.text
    r = _post(base, hdr(), "/schedules", equip=_ref(EQUIP), reason="new hours")
    assert r.status_code == 400 and "schedule's BACnet id" in r.json()["error"], r.text
    r = _post(base, hdr(), "/schedules", equip=_ref(EQUIP), object="schedule,1", reason="new hours")
    assert r.status_code == 400 and r.json()["error"].startswith("nothing to write"), r.text


def test_the_audit_names_an_api_key_by_its_name_not_its_id(site):  # noqa: F811
    """Acceptance: 'The audit names an API caller by key UUID (4fd5c3a1-...) instead of the key's name.'"""
    app, base, hdr, _win = site
    r = requests.post(base + "/auth/api-keys", headers=hdr("admin@example.com"),
                      json={"name": "Grafana bot", "role": "operator"})
    assert r.status_code in (200, 201), r.text
    key = r.json()
    r = requests.post(base + "/writes", headers={"Authorization": f"Bearer {key['key']}"},
                      json={"point": _ref(SP), "value": 70, "level": 9, "reason": "nightly setback test"})
    assert r.status_code == 200, r.text
    a = _audit(base, hdr)[0]
    assert a["who"] == 'API key "Grafana bot"', a
    # a row written before (who: the key's id) reads by the key's name too
    with app.pool.connection() as conn:
        conn.execute("UPDATE write_audit SET who = ? WHERE id = (SELECT max(id) FROM write_audit)", (key["id"],))
    assert _audit(base, hdr)[0]["who"] == 'API key "Grafana bot"'


def test_the_administration_audit_names_an_api_key_as_every_audit_does(site):  # noqa: F811
    """Review L4: one wording for an API key everywhere (edit._who): 'API key "<name>"', the access audit too."""
    _app, base, hdr, _win = site
    r = requests.post(base + "/auth/api-keys", headers=hdr("admin@example.com"), json={"name": "Ops bot", "role": "admin"})
    assert r.status_code in (200, 201), r.text
    key = {"Authorization": f"Bearer {r.json()['key']}"}
    r = requests.post(base + "/auth/api-keys", headers=key, json={"name": "child", "role": "viewer"})
    assert r.status_code in (200, 201), r.text
    rows = requests.get(base + "/auth/changes", headers=hdr("admin@example.com")).json()
    made = next(c for c in rows if c["event"] == "API key created" and c["target"] == "child")
    assert made["actor"] == 'API key "Ops bot"', made


# (file, text on the line): each allowed use of the "sub" claim, and what it is for
SUB_LOOKUPS = {
    ("access.py", '(claims.get("sub"),)).fetchone()'), ("accounts.py", '(claims.get("sub"),)).fetchone()'), ("accounts.py", 'uid = claims.get("sub")'),
    ("app.py", 'k["id"] == claims'), ("app.py", "get_user(claims"), ("app.py", "change_own_password(claims"),
    ("accounts.py", '(jti, claims.get("sub"), started'), ("accounts.py", "_password_expired(claims"),  # sessions.user_id; a lookup
    ("app.py", 'uid != claims["sub"]'),  # is it their own password they reset
    ("edit.py", "api_key_label(claims"), ("edit.py", "get_user(claims"), ("edit.py", 'claims.get("name") or claims'),
    ("edit.py", "(time.time(), uri, action, claims"),  # record_edits.user_sub; its detail carries "by" (the name)
    ("calc_engine.py", '"add", "sub", "mul"'),  # the operator, not a claim
    ("findings.py", "get_user(claims"),
    ("findings.py", 'email = u.get("email") or claims.get("sub")'),  # who they are: a morning's notes are keyed by it
    ("findings.py", '"sub": claims.get("sub")}'), ("findings.py", '"role": None, "sub": None}'),  # the actor's identity
    ("findings.py", '"recorded_sub": actor.get("sub")'), ("findings.py", '(actor.get("sub") and actor["sub"] == corr.get("recorded_sub"))'),
    ("findings_handoff.py", '"role": None, "sub": None'),
    ("findings_handoff.py", 'or not actor.get("sub")'), ("findings_handoff.py", "get_user(actor"),  # who, by name
    ("site_groups.py", 'return str(claims.get("sub"))'),  # whose group it is, matched and never shown
    ("writes.py", "else f\"user:{claims.get('sub')}\""),  # the rate limit's key: who, not a name
}


def _covers(line: str, allowed: str, col: int) -> bool:
    """The allowed text is this "sub" string's own expression: it holds the string, or the string follows it
    straight away (claims["sub"], claims.get("sub")). Elsewhere on the line it allows nothing: a second, raw
    fallback on an allowed line is found (get_user(claims.get("sub")) or str(claims.get("sub")))."""
    i = line.find(allowed)
    while i >= 0:
        if i <= col < i + len(allowed) + 8:
            return True
        i = line.find(allowed, i + 1)
    return False


def _sub_uses(paths) -> list[str]:
    """Every "sub" string in these modules' syntax trees not allowed by SUB_LOOKUPS: claims["sub"], .get('sub'),
    getattr(c, "sub"), an alias of claims (who = claims; who["sub"]), a variable key (k = "sub"; claims[k]), an
    f-string's -- a "sub" string at all, however it is quoted or reached."""
    import ast

    found = []
    for p in sorted(paths):
        text = p.read_text()
        lines = text.splitlines()
        for n in ast.walk(ast.parse(text)):
            if not (isinstance(n, ast.Constant) and n.value == "sub"):
                continue
            line = lines[n.lineno - 1]
            if not any(_covers(line, t, n.col_offset) for t in ["who_is(app, claims) or claims",
                                                               *(t for f, t in SUB_LOOKUPS if f == p.name)]):
                found.append(f"{p.name}:{n.lineno}: {line.strip()}")
    return found


def test_no_audit_trail_names_a_caller_by_its_subject_id():
    """Every place that records who did something names an API key by its name (edit._who), never by its id.
    Any use of the raw subject (the "sub" claim) must be a lookup by it, a name resolver itself, or the fallback
    after who_is: a new one fails here by file and line until it is one of those (_sub_uses: every spelling)."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "baler" / "single"
    assert _sub_uses(src.glob("*.py")) == []


def test_the_who_guard_finds_every_spelling_of_the_subject(tmp_path):
    """The guard, on a module naming its caller by the subject id in each way a reviewer tried: each is found."""
    code = (
        "def a(claims):\n    return claims['sub']\n"
        "def b(claims):\n    return claims.get('sub')\n"
        "def c(claims):\n    return claims.get(\"sub\")\n"
        "def d(claims):\n    return getattr(claims, 'sub', None)\n"
        "def e(claims):\n    who = claims\n    return who['sub']\n"
        "def f(claims):\n    k = 'sub'\n    return claims[k]\n"
        "def g(claims):\n    return f\"{claims['sub']}\"\n"
        # an allowed lookup, then a raw fallback on the same line: the lookup passes, the fallback is found
        "def h(app, claims):\n    return app.accounts.get_user(claims[\"sub\"]) or str(claims.get(\"sub\"))\n"
        "def i(app, claims):\n    return who_is(app, claims) or claims.get(\"sub\") or claims[\"sub\"]\n")
    (tmp_path / "edit.py").write_text(code)  # the file name of an allowed one: its allowed lines still don't match
    got = sorted((int(x.split(":")[1]), x.count("sub")) for x in _sub_uses([tmp_path / "edit.py"]))
    assert [n for n, _c in got] == [2, 4, 6, 8, 11, 13, 16, 18, 20], got
