"""Today says what is not shown and what to do next (#420, #390), and "Since last shift" says each thing once
(#415). Each test names what it holds."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    SITE,
    D,
    H,
    alarm,
    app,
    rules_ran,
    served,
    write,
)
from test_single_findings_reading import (
    NONE_LEFT,
    _faults,
    _manual,
    _not_shown,
    _one_not_judged,
)

from baler.scope import EVERYTHING
from baler.single import access
from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin-1"}


def _operator(app, email, sites=None):  # noqa: F811 - fixtures
    u = app.accounts.create_user(email, PW, "operator", display_name=email.split("@")[0].title(), sites=sites)
    return {"role": "operator", "sub": u["id"], "email": email, "kind": "user"}


def _link(top_of) -> tuple[str, list[int]]:
    """(the site, the finding ids) the "Not shown" link names: #findings/?site=...&ids=..."""
    q = parse_qs(urlsplit(top_of["link"].removeprefix("#findings/")).query)
    return q["site"][0], [int(x) for x in q["ids"][0].split(",")]


# ------------------------------------------------------------------ #420


def test_old_complaints_take_at_most_two_places_while_other_findings_wait(app):  # noqa: F811 - fixtures
    """#420's case: five old complaints nobody closed, a comfort finding whose sensor stopped (not judged) and
    faults that cleared: every kind is in the top five, and the link names exactly the ones held back."""
    later, nj, nn = _one_not_judged(app, 0)
    old = [_manual(app, "alpha.ahu2", f"old complaint {k}", since=NOW - (40 + k) * D, at=NOW - (40 + k) * D)
           for k in range(5)]
    zulu = _faults(app, [("z-1", "zulu.ahu1.dat", NOW - 3 * H, None)], later)  # another site's: never counted here
    m = fm.morning(app, ADMIN, SITE["alpha"], now=later, record=False)
    by_id = {f["id"]: f for f in fx.listing(app, EVERYTHING, SITE["alpha"], "open", later)}
    groups = [fm.attention(by_id[x["id"]]) for x in m["top"]]
    # two complaints (the oldest), then the one not judged, then the two that cleared: three kinds, none crowded out
    assert groups == ["by_hand"] * 2 + ["not_judged", "not_now", "not_now"], [(x["ref"], x["state_word"]) for x in m["top"]]
    ids = [x["id"] for x in m["top"]]
    assert ids == [old[4]["id"], old[3]["id"], nj["id"], nn["id"], ids[4]], [x["ref"] for x in m["top"]]
    t = m["top_of"]
    assert t["left_out"] == {**NONE_LEFT, "by_hand": 3} == _not_shown(app, m, later)
    site, held = _link(t)
    assert site == SITE["alpha"] and held == t["left_out_ids"] == [old[2]["id"], old[1]["id"], old[0]["id"]]
    assert not set(held) & {f["id"] for f in zulu.values()}
    # a site with nothing held back has no link
    m = fm.morning(app, ADMIN, SITE["zulu"], now=later, record=False)
    assert m["top_of"]["link"] is None and m["top_of"]["left_out_ids"] == []


@pytest.mark.parametrize("n", [6, 12])
def test_more_than_the_cap_is_counted_and_the_link_names_each_one_held_back(app, n):  # noqa: F811 - fixtures
    rows = [(f"e-{k}", ("alpha.ahu1.dat", "alpha.ahu2.dat")[k % 2], NOW - (9 + k) * H, None) for k in range(n)]
    _faults(app, rows, NOW)
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    m = fm.morning(app, alpha, SITE["alpha"], now=NOW, record=False)
    t = m["top_of"]
    assert (t["shown"], t["of"]) == (5, n) and t["left_out"] == {**NONE_LEFT, "now": n - 5}
    site, held = _link(t)
    listed = {f["id"] for f in fx.listing(app, access.scope(app, alpha), SITE["alpha"], "open", NOW)}
    assert site == SITE["alpha"] and len(held) == n - 5 and set(held) <= listed
    assert set(held) | {x["id"] for x in m["top"]} == listed


def test_the_links_list_is_exactly_the_held_back_findings_whatever_the_size_of_the_estate(app, served):  # noqa: F811
    """#420 review: the list is picked by the server (GET /findings?site=&ids=, inside the reader's scope), never
    the first page of every site's findings filtered in the browser: 500 open findings at Alpha, Zulu's link."""
    import requests

    base, hd = served
    for k in range(505):
        _manual(app, "alpha.ahu2", f"alpha complaint {k}")
    for k in range(7):
        _manual(app, "zulu.ahu1", f"zulu complaint {k}")
    t = fm.morning(app, ADMIN, SITE["zulu"], now=NOW, record=False)["top_of"]
    assert len(t["left_out_ids"]) == 2
    site, held = _link(t)
    q = {"state": "open", "limit": 2000, "site": site, "ids": ",".join(map(str, held))}
    got = requests.get(base + "/findings", headers=hd["admin"], params=q, timeout=60)
    assert got.status_code == 200 and sorted(f["id"] for f in got.json()) == sorted(t["left_out_ids"]), got.text[:300]
    # an operator of Alpha only asking for Zulu's: nothing; ids that are not whole numbers, or too many: refused
    assert requests.get(base + "/findings", headers=hd["operator"], params={**q, "site": None},
                        timeout=60).json() == []
    for bad in ("1,x", "-1", "1.5", ",".join(["1"] * (fx.IDS_MAX + 1))):
        r = requests.get(base + "/findings", headers=hd["admin"], params={**q, "ids": bad}, timeout=60)
        assert r.status_code == 400 and "ids" in r.json()["error"], (bad[:20], r.text)


def test_the_page_says_what_is_held_back_so_it_cannot_be_missed_and_links_to_exactly_those():
    """findings.js: the line is plain text (not small print) when something on now or raised by hand is held back,
    and its link is top_of.link; the Findings list reads ids= and site= from it and shows only those."""
    from pathlib import Path

    js = (Path(fm.__file__).parent / "static" / "findings.js").read_text()
    top = js[js.index("  function topBlock(m) {"):js.index("  function cameBack(m) {")]
    assert 'lo.now || lo.by_hand ? "warn mv-left-out"' in top and "href: t.link" in top, top
    lst = js[js.index("  async function findings(arg) {"):]
    assert 'only.get("ids")' in lst and "picked.has(f.id) && f.site === only.get(\"site\")" in lst
    assert '&site=${encodeURIComponent(only.get("site") || "")}&ids=${[...picked].join(",")}' in lst  # the server picks
    assert "const nowBox = !system && !of && !picked;" in lst  # its own list: never cut by the kept filters


# ------------------------------------------------------------------ #390


def _fault_now(app, point="alpha.ahu1.hv", at=NOW):  # noqa: F811 - fixtures
    alarm(app, "r-hc", point, at - 5 * H)
    fx.sync(app, at)
    return next(f for f in fx.listing(app, EVERYTHING, state="all", now=at) if f["kind"] == "rule")


def _top(app, f, at, who=ADMIN):  # noqa: F811 - fixtures
    m = fm.morning(app, who, SITE["alpha"], now=at, record=False)
    return m, next(x for x in m["top"] + m["action_now"] + m["came_back"] if x["id"] == f["id"])


def test_each_top_finding_and_unit_in_fault_says_its_next_step_from_what_it_holds(app):  # noqa: F811 - fixtures
    f = _fault_now(app)
    m, row = _top(app, f, NOW)
    assert row["next"] == "acknowledge", row  # new, nobody on it
    (unit,) = [u for u in m["units"] if u["state"] == "fault"]
    assert unit["equip"] == EQ["alpha.ahu1"] and unit["finding"] == {"id": f["id"], "ref": f["ref"]}
    assert unit["next"] == "acknowledge"
    fx.act(app, f["id"], "ack", {}, OPERATOR, now=NOW + 60)
    fx.edit(app, f["id"], {"action": "Check the heating valve is not stuck open. Then check its actuator."}, OPERATOR,
            now=NOW + 90)
    m, row = _top(app, f, NOW + 120)
    assert row["next"] == "check first: Check the heating valve is not stuck open.", row  # its first sentence
    fx.act(app, f["id"], "assign", {"owner_name": "Acme Controls", "owner_email": "acme@example.com",
                                    "due": "2026-12-30"}, OPERATOR, now=NOW + 180)
    m, row = _top(app, f, NOW + 240)
    assert row["next"].startswith("assigned to Acme Controls, due 2026-12-30"), row
    assert next(u for u in m["units"] if u["state"] == "fault")["next"] == row["next"]
    # repair reported: the repair check, with its days, on the row that lists it (came back, waiting, overdue)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ?", (NOW + 250,))
    fx.sync(app, NOW + 260)
    fx.act(app, f["id"], "fixed", {"done": "valve replaced"}, OPERATOR, now=NOW + 300)
    m, row = _top(app, f, NOW + 360)
    assert row["next"].startswith("waiting on the repair check (0 of ") and row["next"].endswith(" days clear)"), row


def test_next_step_says_each_case_in_a_few_words():
    base = {"state": "acknowledged", "check_state": None, "owner_name": None, "due_local": None, "action": None}
    cases = [({"state": "new"}, "acknowledge"),
             ({"state": "new", "owner_name": "Acme"}, "assigned to Acme"),
             ({"owner_name": "Acme", "due_local": "2026-12-30 17:00 EST"}, "assigned to Acme, due 2026-12-30 17:00 EST"),
             ({"action": "Check the damper linkage! It slips."}, "check first: Check the damper linkage!"),
             ({}, "assign it to someone"),
             ({"state": "recurred", "action": "One sentence"}, "check first: One sentence"),
             ({"state": "fixed", "check_state": {"status": "waiting", "days_clear": 2, "of": 7}},
              "waiting on the repair check (2 of 7 days clear)"),
             ({"state": "fixed", "check_state": {"status": "ready", "days_clear": 7, "of": 7}}, "confirm the repair"),
             ({"state": "fixed", "check_state": {"status": "manual"}}, "confirm the repair"),
             ({"state": "fixed", "check_state": {"status": "still_on"}},
              "look again: the fault is still on after the repair"),
             ({"state": "fixed", "check_state": {"status": "not_judged", "reason": "x: the clear-period clock is stopped"},
               "judgeable": {"words": "not judged since 2026-12-23 11:55 EST (1 of 1 of its points not reporting)"}},
              "not judged since 2026-12-23 11:55 EST (1 of 1 of its points not reporting): the repair check cannot run"),
             ({"state": "fixed", "check_state": {"status": "conditions_not_seen", "days_clear": 7, "of": 7,
                                                 "reason": "conditions not seen since the fix: no clear weekend yet"}},
              "waiting on the repair check: conditions not seen since the fix: no clear weekend yet"),
             ({"state": "verified"}, None), ({"state": "wontfix"}, None)]
    assert [fm.next_step({**base, **c}) for c, _w in cases] == [w for _c, w in cases]
    # a reader who cannot act: what the state says, never an instruction
    viewer = [fm.next_step({**base, **c}, can_act=False) for c, _w in cases]
    assert viewer == [None, "assigned to Acme", "assigned to Acme, due 2026-12-30 17:00 EST", None, None, None,
                      "waiting on the repair check (2 of 7 days clear)", "the repair is ready to be confirmed",
                      "the repair waits for a person to confirm it", "the fault is still on after the repair",
                      cases[10][1], cases[11][1], None, None], viewer


def test_next_never_says_waiting_when_the_repair_check_cannot_run_and_a_viewer_is_told_no_step(app):  # noqa: F811
    """#390 review: a repair whose finding's data stopped: its row says the clock is stopped, and so does its next
    step, in the finding's own not-judged words; a viewer's Today gives no acknowledge or assign."""
    later = NOW + 6 * H
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, NOW, later)  # AHU-1's heating valve stops reporting at NOW
    fs = _faults(app, [("x-f", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H), ("x-n", "alpha.ahu2.dat", NOW - 3.5 * H, None)],
                 NOW - 3 * H)
    f, g = fs[("x-f", EQ["alpha.ahu1"])], fs[("x-n", EQ["alpha.ahu2"])]
    fx.act(app, f["id"], "fixed", {"done": "valve"}, OPERATOR, now=NOW - 2 * H)
    m, row = _top(app, f, later)
    assert row["words"].startswith("Fixed, not judged since") and "waiting" not in row["next"], row
    assert row["next"] == row["judgeable"]["words"] + ": the repair check cannot run", row
    viewer = {"role": "viewer", "sub": "v-1"}
    m, row = _top(app, g, later, viewer)
    assert row["next"] is None and not [u for u in m["units"] if u.get("next") in ("acknowledge", "assign it to someone")]


def test_a_unit_in_fault_names_only_a_finding_the_reader_may_see(app):  # noqa: F811 - fixtures
    f = _fault_now(app)
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    m = fm.morning(app, alpha, SITE["alpha"], now=NOW, record=False)
    assert [u["finding"]["id"] for u in m["units"] if u.get("finding")] == [f["id"]]
    zed = _operator(app, "zed@example.com", [SITE["zulu"]])
    assert not [u for u in fm.morning(app, zed, None, now=NOW, record=False)["units"] if u.get("finding")]


def test_the_page_says_next_on_each_row_and_each_unit_in_fault_links_its_finding():
    from pathlib import Path

    js = (Path(fm.__file__).parent / "static" / "findings.js").read_text()
    row = js[js.index("  const findingRow = "):js.index("  // the System line's words")]
    assert 'x.next ? h("div", { class: "small mv-next" }, h("b", {}, "Next: "), x.next)' in row, row
    units = js[js.index("  function totalsBlock(m) {"):js.index("  function sinceBlock(m) {")]
    assert "u.finding ? [" in units and "href: `#findings/${u.finding.id}`" in units and "Next: ${u.next}" in units


# ------------------------------------------------------------------ #415

HEADINGS = ("new", "found_in_history", "cleared", "came_back", "came_back_on", "reported_fixed", "done_by_last_shift")


def _shift(app):  # noqa: F811 - fixtures
    """Operator A's shift starts at NOW - 10 h; each case is its own rule, so its own finding. Returns
    ({case: finding id}, operator B's marks at NOW)."""
    a, b = {"role": "operator", "sub": "op-a"}, {"role": "operator", "sub": "op-b"}
    by_a = {**OPERATOR, "who": "op-a", "sub": "op-a"}
    p1, p2 = "alpha.ahu1.dat", "alpha.ahu2.dat"
    cases = {"on": p1, "cleared": p2, "refire": p1, "refire_cleared": p2, "recurred": p1, "fixed": p2, "snoozed": p1,
             "wontfix": p2}
    with app.pool.connection() as conn:
        for c in [*cases, "new"]:
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES (?,?,'point','his.gt(70)',0)",
                         (f"q-{c}", f"Rule {c}"))
    rules_ran(app)
    ids = {c: alarm(app, f"q-{c}", p, NOW - 30 * H) for c, p in cases.items()}
    fx.sync(app, NOW - 29 * H)
    with app.pool.connection() as conn:  # four clear before the shift
        for c, at in (("refire", 20), ("refire_cleared", 20), ("recurred", 25), ("fixed", 20)):
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - at * H, ids[c]))
    fx.sync(app, NOW - 19 * H)
    f = {x["rule_id"][2:]: x["id"] for x in fx.listing(app, EVERYTHING, state="all", now=NOW - 19 * H)}
    fx.act(app, f["recurred"], "fixed", {"done": "valve freed"}, by_a, now=NOW - 18 * H)  # fixed before the shift
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)  # A's shift starts
    fx.act(app, f["fixed"], "fixed", {"done": "belt replaced"}, by_a, now=NOW - 8 * H)
    fx.act(app, f["snoozed"], "snooze", {"until": "2026-12-30"}, by_a, now=NOW - 8 * H)
    fx.act(app, f["wontfix"], "wontfix", {"reason": "required operation or by design"}, by_a, now=NOW - 8 * H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - 5 * H, ids["cleared"]))
    late = {c: alarm(app, f"q-{c}", cases[c], NOW - 6 * H) for c in ("refire", "refire_cleared", "recurred")}
    late["new"] = alarm(app, "q-new", p2, NOW - 5 * H)
    fx.sync(app, NOW - 4.5 * H)
    with app.pool.connection() as conn:  # three clear again in the shift, and the new one
        for c, at in (("refire_cleared", 3), ("recurred", 3), ("new", 4)):
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - at * H, late[c]))
    fx.sync(app, NOW - 2 * H)
    f = {x["rule_id"][2:]: x for x in fx.listing(app, EVERYTHING, state="all", now=NOW)}
    return f, fm.morning(app, b, SITE["alpha"], now=NOW)["marks"]


def test_since_last_shift_says_each_thing_once_and_a_refire_is_never_missed(app):  # noqa: F811 - fixtures
    """#415's case table: created before or in the shift, on or not, cleared, on again with no repair, on again
    after a repair, reported fixed, snoozed, won't fix: each finding on exactly one line, under the heading that
    matters most (SINCE_ORDER), its line saying the rest in order; nothing that changed left out. Times on the
    site's clock: the shift starts 02:00, read at 12:00."""
    f, marks = _shift(app)
    where = {c: [k for k in HEADINGS for x in marks[k] if x["id"] == g["id"]] for c, g in f.items()}
    assert where == {"on": [], "cleared": ["cleared"], "refire": ["came_back_on"], "refire_cleared": ["came_back_on"],
                     "recurred": ["came_back"], "fixed": ["reported_fixed"], "snoozed": ["done_by_last_shift"],
                     "wontfix": ["done_by_last_shift"], "new": ["cleared"]}, where
    words = {c: next(x["words"] for k in HEADINGS for x in marks[k] if x["id"] == g["id"]) for c, g in f.items()
             if c != "on"}
    assert words == {"cleared": "cleared 07:00 EST", "refire": "on again 06:00 EST", "refire_cleared": "on again 06:00 EST · cleared 09:00 EST",
                     "recurred": "came back 06:00 EST · cleared 09:00 EST", "fixed": "reported fixed 04:00 EST by op-a",
                     "snoozed": "snoozed 04:00 EST by op-a", "wontfix": "won't fix 04:00 EST by op-a",
                     "new": "new 07:00 EST · cleared 08:00 EST"}, words
    tz = f["new"]["tz"]
    assert marks["cleared"][0]["at_local"] == fx.local(NOW - 5 * H, tz)  # the alarm's own clear
    assert [(x["who"], x["action"]) for x in marks["reported_fixed"]] == [("op-a", "reported fixed")]
    assert sorted(x["action"] for x in marks["done_by_last_shift"]) == ["snoozed", "won't fix"]


REVIEW = {  # the review's six: (heading, words), the shift starting 02:00
    "fix_then_recur": ("came_back", "reported fixed 03:00 EST by op-a · came back 06:00 EST"),
    "fix_while_on_then_clear": ("reported_fixed", "reported fixed 03:00 EST by op-a · cleared 07:00 EST"),
    "snooze_then_clear": ("cleared", "snoozed 03:00 EST by op-a · cleared 07:00 EST"),
    "new_acked": ("new", "new 03:00 EST · acknowledged 03:42 EST by op-a"),
    "new_fix_recur": ("came_back", "new 03:00 EST · reported fixed 03:48 EST by op-a · came back 06:00 EST"),
    "refire_acked": ("came_back_on", "on again 06:00 EST · acknowledged 06:12 EST by op-a"),
}


def test_each_finding_is_one_line_with_the_rest_said_in_order(app):  # noqa: F811 - fixtures
    """#415 review: a finding new in the shift then reported fixed then back, one fixed then back, one fixed while
    on then cleared, one snoozed then cleared, one new then acknowledged, one on again then acknowledged: one line
    each, under the heading that matters most, the other events in its words; a heading counts findings."""
    a, b = {"role": "operator", "sub": "op-a"}, {"role": "operator", "sub": "op-b"}
    by_a = {**OPERATOR, "who": "op-a", "sub": "op-a"}
    p1, p2 = "alpha.ahu1.dat", "alpha.ahu2.dat"
    cases = {"fix_then_recur": p1, "fix_while_on_then_clear": p2, "snooze_then_clear": p1, "new_acked": p2,
             "new_fix_recur": p1, "refire_acked": p2}
    with app.pool.connection() as conn:
        for c in cases:
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES (?,?,'point','his.gt(70)',0)",
                         (f"q-{c}", f"Rule {c}"))
    rules_ran(app)
    ids = {c: alarm(app, f"q-{c}", cases[c], NOW - 30 * H) for c in
           ("fix_then_recur", "fix_while_on_then_clear", "snooze_then_clear", "refire_acked")}
    fx.sync(app, NOW - 29 * H)
    with app.pool.connection() as conn:
        for c in ("fix_then_recur", "refire_acked"):
            conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW - 12 * H, ids[c]))
    fx.sync(app, NOW - 11 * H)
    fm.morning(app, a, SITE["alpha"], now=NOW - 10 * H)  # A's shift starts
    f = {x["rule_id"][2:]: x["id"] for x in fx.listing(app, EVERYTHING, state="all", now=NOW - 10 * H)}
    fx.act(app, f["fix_then_recur"], "fixed", {"done": "x"}, by_a, now=NOW - 9 * H)
    fx.act(app, f["fix_while_on_then_clear"], "fixed", {"done": "x"}, by_a, now=NOW - 9 * H)
    fx.act(app, f["snooze_then_clear"], "snooze", {"until": "2026-12-30"}, by_a, now=NOW - 9 * H)
    alarm(app, "q-new_acked", p2, NOW - 9 * H)
    alarm(app, "q-new_fix_recur", p1, NOW - 9 * H, NOW - 8.5 * H)
    fx.sync(app, NOW - 8.4 * H)
    f = {x["rule_id"][2:]: x["id"] for x in fx.listing(app, EVERYTHING, state="all", now=NOW - 8.4 * H)}
    fx.act(app, f["new_acked"], "ack", {}, by_a, now=NOW - 8.3 * H)
    fx.act(app, f["new_fix_recur"], "fixed", {"done": "x"}, by_a, now=NOW - 8.2 * H)
    for c, p in (("fix_then_recur", p1), ("new_fix_recur", p1), ("refire_acked", p2)):
        alarm(app, f"q-{c}", p, NOW - 6 * H)  # back on in the shift
    fx.sync(app, NOW - 5.9 * H)
    fx.act(app, f["refire_acked"], "ack", {}, by_a, now=NOW - 5.8 * H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id IN (?, ?)",
                     (NOW - 5 * H, ids["fix_while_on_then_clear"], ids["snooze_then_clear"]))
    fx.sync(app, NOW - 2 * H)
    marks = fm.morning(app, b, SITE["alpha"], now=NOW)["marks"]
    got = {c: [(k, x["words"]) for k in HEADINGS for x in marks[k] if x["id"] == f[c]] for c in cases}
    assert got == {c: [w] for c, w in REVIEW.items()}, got
    assert sum(len(marks[k]) for k in HEADINGS) == len(cases)  # a heading counts findings: one line each


def test_a_finding_that_came_back_twice_is_one_line(app):  # noqa: F811 - fixtures
    by_a = {**OPERATOR, "who": "op-a", "sub": "op-a"}
    fm.morning(app, {"role": "operator", "sub": "op-a"}, SITE["alpha"], now=NOW - 10 * H)
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 9 * H, NOW - 8.5 * H)
    fx.sync(app, NOW - 8.4 * H)
    fid = next(x["id"] for x in fx.listing(app, EVERYTHING, state="all", now=NOW))
    for k, at in enumerate((NOW - 8 * H, NOW - 5 * H)):
        fx.act(app, fid, "fixed", {"done": f"try {k}"}, by_a, now=at)
        alarm(app, "r-hc", "alpha.ahu1.hv", at + H, at + 1.5 * H)
        fx.sync(app, at + 1.6 * H)
    marks = fm.morning(app, {"role": "operator", "sub": "op-b"}, SITE["alpha"], now=NOW)["marks"]
    (row,) = marks["came_back"]
    assert row["id"] == fid and "came back twice, last 08:00 EST" in row["words"], row
    assert not [x for k in HEADINGS if k != "came_back" for x in marks[k] if x["id"] == fid], marks


def test_the_page_says_one_line_a_finding_with_its_words_and_counts():
    from pathlib import Path

    js = (Path(fm.__file__).parent / "static" / "findings.js").read_text()
    since = js[js.index("  function sinceBlock(m) {"):js.index("  // ------------------------------------------------------------ the findings list")]
    assert '["Came back on", k.came_back_on || []]' in since and "x.words" in since, since
    assert "`${label} (${xs.length}): `" in since  # a heading's count is of findings
    heads = re.findall(r'\["[^"]+", k\.(\w+)', since)
    assert tuple(heads) == fm.SINCE_ORDER, heads  # the page's order is the server's


# ------------------------------------------------------------------ in a real browser, as an operator of one site


@pytest.fixture
def live(app):  # noqa: F811 - fixtures
    """A served app on real time: on Alpha, a fault the last shift had that came back on in this one, and seven more
    faults on now (two units in fault, three findings held back); one on Zulu; an operator of Alpha only."""
    import threading
    import time

    from baler.single.app import make_server

    t = time.time()
    for p in ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        write(app, p, t - 2 * D, t + 60)
    with app.pool.connection() as conn:
        for k in range(8):
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES (?,?,'point','his.gt(70)',0)",
                         (f"b-{k}", f"Rule b-{k}"))
    rules_ran(app, t - 3 * D, t + D)
    alarm(app, "b-0", "alpha.ahu1.dat", t - 30 * H, t - 20 * H)
    fx.sync(app, t - 19 * H)
    fm.morning(app, {"role": "operator", "sub": "op-a"}, SITE["alpha"], now=t - 10 * H)  # the last shift starts
    alarm(app, "b-0", "alpha.ahu1.dat", t - 6 * H)  # on again, no repair reported
    for k in range(1, 8):
        alarm(app, f"b-{k}", ("alpha.ahu1.dat", "alpha.ahu2.dat")[k % 2], t - (5 + k / 10) * H)
    alarm(app, "b-1", "zulu.ahu1.dat", t - 5 * H)
    fx.sync(app, t - 60)
    alpha = _operator(app, "al@example.com", [SITE["alpha"]])
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    app.held = fm.morning(app, alpha, SITE["alpha"], now=t, record=False)["top_of"]["left_out_ids"]
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_today_says_what_it_held_back_and_what_to_do_next_in_a_browser(live):
    """tests/e2e/single_ui_today_next.js"""
    import os
    import subprocess
    from pathlib import Path

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base = live  # noqa: F811 - fixtures
    assert len(app.held) == 3
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_today_next.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW,
                                                   "HELD": ",".join(map(str, app.held)),
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 7, r.stdout
