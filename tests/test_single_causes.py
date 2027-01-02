"""#397: one data feed that stopped is said once, on Today and on Alarms, with how many items wait on it and each of
them under it; never grouped on a guess (some of the feed's points still reporting), and a reader limited to some
sites learns nothing of another's feed through it. Each test names what it holds."""

from __future__ import annotations

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    PW,
    SITE,
    H,
    alarm,
    app,
    rules_ran,
    write,
)

from baler.single import alarms as al
from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
LATER = NOW + 6 * H
ALPHA = ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv", "alpha.ahu2.dat")
FEED = f"conn:{SITE['alpha']}:haystack/site"


def _three_waiting(app, stop=ALPHA, zulu_stops=False):  # noqa: F811 - fixtures
    """Three findings at Alpha (AHU-1 twice, AHU-2 once), each with an alarm open; then the points in `stop` stop
    reporting at NOW while the others (and Zulu's, unless zulu_stops) go on to LATER."""
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES "
                     "('r-warm', 'Discharge too warm', 'discharge', 'held(his.gt(90), 30)', 0)")
    rules_ran(app)
    ids = [alarm(app, "r-hc", "alpha.ahu1.hv", NOW - H), alarm(app, "r-warm", "alpha.ahu1.dat", NOW - H),
           alarm(app, "r-warm", "alpha.ahu2.dat", NOW - H), alarm(app, "r-warm", "zulu.ahu1.dat", NOW - H)]
    fx.sync(app, NOW)
    for p in set(ALPHA + ("zulu.ahu1.dat",)) - set(stop) - ({"zulu.ahu1.dat"} if zulu_stops else set()):
        write(app, p, NOW, LATER)
    fx.sync(app, LATER)
    return ids


def test_one_feed_down_is_one_line_on_today_with_its_three_findings_and_two_units_under_it(app):  # noqa: F811
    _three_waiting(app)
    m = fm.morning(app, ADMIN, SITE["alpha"], LATER, record=False)
    (c,) = m["causes"]
    assert c["key"] == FEED and c["title"] == "Not reporting: Haystack source site", c
    assert c["words"] == "none of its 5 points has reported since 2026-12-23 11:55 EST", c["words"]
    titles = sorted(x["title"] for x in c["findings"])
    assert titles == ["AHU-1: AHU heating and cooling at once", "AHU-1: Discharge too warm", "AHU-2: Discharge too warm"]
    assert all(x["state_word"].lower().startswith("not judged since") for x in c["findings"]), c["findings"]
    assert sorted(u["dis"] for u in c["units"]) == ["AHU-1", "AHU-2"]
    # Top findings: not in its ranked places, and never missing: counted, and in the link to exactly those held back
    t = m["top_of"]
    waiting = {x["id"] for x in c["findings"]}
    assert not waiting & {x["id"] for x in m["top"]} and t["waiting"] == 3, (m["top"], t)
    assert t["of"] == 3 and t["shown"] == 0 and set(t["left_out_ids"]) == waiting and t["link"]
    # the units: still counted as they were, marked as on the feed where Not checked and Since last shift list them
    assert m["totals"]["not_reporting"] == 2 and m["health"]["not_reporting"] == 2
    assert {u["dis"]: u.get("waiting_on") for u in m["cant_vouch"]} == {"AHU-1": FEED, "AHU-2": FEED}
    assert {u["dis"]: u["waiting_on"] for u in m["marks"]["went_quiet"]} == {"AHU-1": FEED, "AHU-2": FEED}
    assert m["system"]["count"] == 1  # the feed's data item is the System line's one item, as before


def test_one_feed_down_is_one_group_of_alarms_naming_the_units(app):  # noqa: F811 - fixtures
    ids = _three_waiting(app)
    rows = {a["id"]: a for a in al.list_alarms(app, now=LATER)}
    assert len(rows) == 4 and rows[ids[3]]["waiting_on"] is None  # Zulu's feed reports
    got = [rows[i]["waiting_on"] for i in ids[:3]]
    assert {g["key"] for g in got} == {FEED} and sorted(g["unit"] for g in got) == ["AHU-1", "AHU-1", "AHU-2"]
    assert got[0]["words"] == "none of its 5 points has reported since 2026-12-23 11:55 EST"
    assert got[0]["finding"]["ref"].startswith("F-")


def test_a_feed_with_a_point_still_reporting_is_not_grouped(app):  # noqa: F811 - fixtures
    # AHU-1 stops, AHU-2's point on the same connection reports: each silent point may be its own problem
    ids = _three_waiting(app, stop=("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.hv", "alpha.ahu1.cv"))
    m = fm.morning(app, ADMIN, SITE["alpha"], LATER, record=False)
    assert m["causes"] == [] and m["top_of"]["waiting"] == 0
    assert {x["title"] for x in m["top"]} >= {"AHU-1: AHU heating and cooling at once", "AHU-1: Discharge too warm"}
    assert not any(u.get("waiting_on") for u in m["units"])
    assert all(a["waiting_on"] is None for a in al.list_alarms(app, now=LATER)), ids


def test_a_finding_whose_own_rule_cannot_judge_it_is_not_said_to_wait_on_the_feed(app):  # noqa: F811 - fixtures
    _three_waiting(app)
    with app.pool.connection() as conn:  # r-warm's runs stop before its data did: its own rule is the reason
        conn.execute("UPDATE rule_runs SET end = ? WHERE key = 'r-warm'", (NOW - 2 * H,))
    m = fm.morning(app, ADMIN, SITE["alpha"], LATER, record=False)
    (c,) = m["causes"]
    assert [x["title"] for x in c["findings"]] == ["AHU-1: AHU heating and cooling at once"], c["findings"]
    assert m["top_of"]["waiting"] == 1


def test_a_reader_limited_to_a_site_learns_nothing_of_another_sites_feed(app):  # noqa: F811 - fixtures
    from baler.single import access

    ids = _three_waiting(app, zulu_stops=True)
    app.accounts.create_user("al@example.com", PW, "operator", sites=[SITE["alpha"]])
    with app.pool.connection() as conn:
        uid = conn.execute("SELECT id FROM users WHERE email = 'al@example.com'").fetchone()[0]
    al_claims = {"sub": uid, "role": "operator"}
    rows = al.list_alarms(app, scope=access.scope(app, al_claims), now=LATER)
    assert sorted(a["id"] for a in rows) == sorted(ids[:3]) and {a["waiting_on"]["key"] for a in rows} == {FEED}
    assert "zulu" not in str(rows).lower() and "Zulu" not in str(rows)
    m = fm.morning(app, al_claims, SITE["alpha"], LATER, record=False)
    assert [c["key"] for c in m["causes"]] == [FEED] and "zulu" not in str(m["causes"]).lower()
    with pytest.raises(access.NotFound):
        fm.morning(app, al_claims, SITE["zulu"], LATER, record=False)
    # the admin sees Zulu's own feed, of its one point, apart from Alpha's
    z = fm.morning(app, ADMIN, SITE["zulu"], LATER, record=False)["causes"]
    assert [(c["key"], c["words"].split(" has")[0]) for c in z] == [(f"conn:{SITE['zulu']}:haystack/site",
                                                                       "its one point")], z


# ------------------------------------------------------------------ in a real browser


def test_today_and_alarms_say_one_stopped_feed_once_in_a_browser(app):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_causes.js"""
    import os
    import subprocess
    import threading
    import time
    from pathlib import Path

    from baler.single.app import make_server

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    t = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES "
                     "('r-warm', 'Discharge too warm', 'discharge', 'held(his.gt(90), 30)', 0)")
    rules_ran(app, t - 30 * 86400, t + 86400)
    for p in ALPHA:
        write(app, p, t - 2 * 86400, t - 6 * H)
    write(app, "zulu.ahu1.dat", t - 2 * 86400, t + 60)
    alarm(app, "r-hc", "alpha.ahu1.hv", t - 7 * H)
    alarm(app, "r-warm", "alpha.ahu1.dat", t - 7 * H)
    alarm(app, "r-warm", "alpha.ahu2.dat", t - 7 * H)
    alarm(app, "r-warm", "zulu.ahu1.dat", t - 7 * H)
    fx.sync(app, t - 6.5 * H)  # raised while the feed reported
    fx.sync(app, t)
    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        script = Path(__file__).resolve().parent / "e2e" / "single_ui_causes.js"
        r = subprocess.run(["node", str(script)], env={**os.environ, "PASS": PW, "ALPHA": SITE["alpha"],
                                                       "BASE": f"http://127.0.0.1:{srv.server_address[1]}"},
                           capture_output=True, text=True, timeout=240, check=False)
    finally:
        srv.shutdown()
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 13, r.stdout


def test_a_groups_count_of_alarms_says_how_many_the_header_counts_open():
    """The header's "N open" leaves out accepted and set-aside alarms; a group that holds one says both numbers."""
    from pathlib import Path

    import baler.single

    js = (Path(baler.single.__file__).parent / "static" / "app.js").read_text()
    assert "const openN = xs.filter((x) => !x.accepted && !x.set_aside).length" in js
    assert "open, as counted above" in js
