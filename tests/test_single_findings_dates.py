"""#475: one fault, one start, everywhere. Findings, the finding's page, Today, Alarms, fault history, the repair
page and its text, the export and the notification give the same start for the same fault: when its condition
began, or "found <time>" where only when it was found is known, never "since" then. The same count, and hours
that agree with fault history; the periods of the same fault before a finding's are said with theirs.

Each case is a site with 20 days of stored readings and heating and cooling at once on its AHU (the rule pack's
ahu_heat_cool), switched on over that history (alarms.backfill, as a new site is), then judged live; or a rule a
person saved and ran with "Run now". Every surface is read as it prints, through the routes, for an admin and a
viewer limited to the site."""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")
requests = pytest.importorskip("requests")

import synthetic_dataset as dataset

from baler.single import findings as fx
from baler.single import findings_export as fe
from baler.single import findings_handoff as fh
from baler.single import notify

U = "urn:point:haystack/site/"
AHU = "urn:equip:haystack:site:s1.ahu1"
SITE1 = "urn:equip:haystack:site:s1"
HC = "ahu_heat_cool"
H, D = 3600, 86400
PW = "dates-pass-2026"
R0 = float(int(time.time()) // 900 * 900)  # the last reading: the 15-minute step before the test began


@pytest.fixture(autouse=True)
def _r0_is_now():
    """R0 is taken when each test starts, not when the file is collected: in a long run the file can start more
    than an hour after collection, and readings that end that long ago are too old for a rule to judge."""
    global R0
    R0 = float(int(time.time()) // 900 * 900)


def _app(path, monkeypatch, spans, days=20):
    """A site with `days` of readings to R0: the AHU's heating valve at 40% over each (start, end) of `spans`, its
    cooling valve always at 40%, its fan running."""
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    monkeypatch.setattr(notify, "deliver", lambda t, ev, a: (True, None))
    app = App(path, graph_in_memory=True)
    recs = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, [r for r in recs if r["id"].id == "s1" or getattr(r.get("siteRef"), "id", None) == "s1"],
                   "site")
    rows: list = []

    def series(point, value, unit=None):
        t = datetime.fromtimestamp(R0 - days * D, UTC)
        while t.timestamp() <= R0:
            rows.append((U + point, value(t.timestamp()), t, unit))
            t += timedelta(minutes=15)
    series("s1.ahu1.hcv", lambda t: 40.0 if any(a <= t < b for a, b in spans) else 0.0, "%")
    series("s1.ahu1.ccv", lambda t: 40.0, "%")
    series("s1.ahu1.sfs", lambda t: True)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    app.accounts.create_user("admin@example.com", PW, "admin")  # the install's first admin: the code grant too
    app.accounts.create_user("viewer@example.com", PW, "viewer", sites=[SITE1])
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    return app


@pytest.fixture
def served(tmp_path, monkeypatch):
    from baler.single.app import make_server

    made = []

    def make(spans, days=20):
        app = _app(tmp_path / f"d{len(made)}", monkeypatch, spans, days)
        srv = make_server(app, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append((app, srv))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW},
                                timeout=10).json()["token"] for r in ("admin", "viewer")}
        return app, base, {r: {"Authorization": f"Bearer {t}"} for r, t in tok.items()}
    yield make
    for app, srv in made:
        srv.shutdown()
        app.close()


def _switch_on(app, days=20):
    """The rule pack switched on over the stored history, then its live pass and the syncs after it."""
    from baler.single import alarms, rule_packs

    rule_packs.apply(app, [HC], backfill_days=days)
    alarms.evaluate_all(app)
    t = time.time()
    for x in (t, t + 1):
        fx.sync(app, x)


def _finding(app):
    from baler.scope import EVERYTHING

    fs = [f for f in fx.listing(app, EVERYTHING, state="all") if f["kind"] == "rule"]
    assert len(fs) == 1, fs
    return fs[0]


def _when(text: str) -> tuple[str, str]:
    """("since" or "found", the time) of what a surface prints."""
    m = re.match(r"(?i)\s*(since|found|opened)\b:?\s+(\d{4}-\d\d-\d\d \d\d:\d\d(?::\d\d)? [^\s,;.]+)", text)
    assert m, f"no start in {text!r}"
    return m.group(1).lower().replace("opened", "since"), m.group(2)


def _hours(text: str) -> float | None:
    m = re.search(r"(\d+(?:\.\d+)?) h\b", text)
    return float(m.group(1)) if m else None


def _times(text: str) -> int:
    m = re.search(r"(\d+) times?\b", text)
    assert m, f"no count in {text!r}"
    return int(m.group(1))


def _surfaces(app, base, h, who):
    """What each surface prints of the one finding's start: {surface: (word, time)}, its count and its hours."""
    fid = _finding(app)["id"]
    listed = requests.get(base + "/findings?state=all", headers=h[who], timeout=30).json()
    row = next(x for x in listed if x["id"] == fid)
    one = requests.get(f"{base}/findings/{fid}", headers=h[who], timeout=30).json()
    morning = requests.get(base + "/morning?site=" + SITE1, headers=h[who], timeout=30).json()
    item = next(x for k in ("action_now", "top", "came_back") for x in morning.get(k) or [] if x["id"] == fid)
    out = {
        # the list's column: its words (before: the bare first seen under the header "Since")
        "list": _when(row.get("start_words") or f"since {row['first_seen_local']}"),
        "finding": _when(one["sentence"]),
        "today": _when(item["since_local"] if not item["since_local"][:1].isdigit() else f"since {item['since_local']}"),
    }
    counts = {"finding": _times(one["sentence"]), "today": item["events"]}
    hours = {"finding": _hours(one["sentence"].split(";")[0])}
    # the repair page and its text (no sign-in: the link)
    tok, link = fh.issue(app, fid, "Pat Contractor", "pat@example.com", "admin@example.com")
    page = requests.get(f"{base}/f/{tok}", timeout=30).text
    m = re.search(r"<p>((?:Since|Found) [^<]+?)\.\s*<span", page)
    out["repair page"] = _when(m.group(1)) if m else ("missing", page[:200])
    text = fh.text(app, fx.load(app, fid), f"{base}/f/{tok}", "admin@example.com", link["expires_at"])
    line = next(x for x in text.splitlines() if re.match(r"(Since|Found) ", x))
    out["repair text"] = _when(line)
    counts["repair text"] = _times(line)
    m_ = fe.model(app, {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}, None)
    cells = next(r["cells"] for r in m_["rows"] if r["full"]["id"] == fid)
    out["export"] = _when(cells[fe._COL["Description (observation)"]])
    counts["export"] = _times(cells[fe._COL["Description (observation)"]])
    alarms_ = requests.get(base + "/alarms?state=all", headers=h[who], timeout=30).json()
    alarms_ = alarms_ if isinstance(alarms_, list) else alarms_.get("alarms") or []
    tz = one["tz"]
    for a in alarms_:  # each live alarm of the fault, as Alarms prints it, and as its notification says it
        out[f"alarms {a['id']}"] = _when(a.get("start_words") or f"opened {fx.local(a['opened_at'], tz)}")
        _subject, body = notify._subject_body("open", a)
        # the machine-readable line as it always was, and the start in the site's zone, named, beside it
        opened = [x for x in body.splitlines() if x.startswith("Opened: ")]
        assert opened == [f"Opened: {notify._when(a['opened_at'])}"] and opened[0].endswith(" UTC"), body
        line = next((x for x in body.splitlines() if re.match(r"(Since|Found)\b", x)), opened[0])
        out[f"notification {a['id']}"] = _when(line)
    return out, counts, hours, one


def _truth(app, start, known):
    tz = fx.site_tz(app, SITE1)
    return ("since" if known else "found", fx.local(start, tz))


def _alarm_starts(app):
    with app.pool.connection() as conn:
        return conn.execute("SELECT id, opened_at, cleared_at, backfilled, cleared_why FROM alarms "
                            "WHERE rule_id NOT LIKE 'connector:%' ORDER BY id").fetchall()


def _fault_history(base, h, who, a, b, tz):
    """Fault history's row for the AHU over the days a..b (site's dates): (occurrences, hours)."""
    da = datetime.fromtimestamp(a, __import__("zoneinfo").ZoneInfo(tz)).date()
    db = datetime.fromtimestamp(b, __import__("zoneinfo").ZoneInfo(tz)).date()
    got = requests.get(f"{base}/faults?range={da}..{db}", headers=h[who], timeout=60).json()
    rows = [r for r in got["rows"] if r["equip"] and r["equip"].endswith("s1.ahu1")]
    assert len(rows) == 1, got["rows"]
    return rows[0]["occurrences"], rows[0]["hours"]


def _same(out, want):
    bad = {k: v for k, v in out.items() if v != want}
    assert not bad, f"every surface says {want}; these do not: {bad}"


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_fault_that_ran_two_weeks_ago_has_one_start_count_and_hours_everywhere(served, who):
    """Switched on over stored history where the fault ran and ended two weeks ago: its replayed period is the truth
    (it began where the replay found it), and its hours are fault history's."""
    app, base, h = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app)
    (_aid, opened, cleared, bf, _why), = _alarm_starts(app)
    assert bf  # found mid-history (its replay began a day before it): its start is when it began
    out, counts, hours, one = _surfaces(app, base, h, who)
    _same(out, _truth(app, opened, True))
    assert set(counts.values()) == {1}, counts
    occ, fh_hours = _fault_history(base, h, who, opened, cleared, one["tz"])
    assert occ == 1 and hours["finding"] is not None and abs(hours["finding"] - fh_hours) <= 0.5, (hours, fh_hours)


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_fault_still_on_when_its_rules_were_switched_on_is_dated_from_when_it_began_on_alarms_too(served, who):
    """The issue: Alarms said "opened" at the moment the rules were switched on (the live alarm row), the finding
    said when it began two weeks before. Both, and the notification, now say when it began."""
    app, base, h = served([(R0 - 15 * D, R0 + 2 * H)])
    _switch_on(app)
    rows = _alarm_starts(app)
    replayed = [r for r in rows if r[3]]
    live = [r for r in rows if not r[3]]
    assert len(replayed) == 1 and len(live) == 1 and live[0][1] > replayed[0][1] + 13 * D
    out, counts, hours, one = _surfaces(app, base, h, who)
    assert f"alarms {live[0][0]}" in out and f"notification {live[0][0]}" in out
    _same(out, _truth(app, replayed[0][1], True))
    assert set(counts.values()) == {1}, counts
    _occ, fh_hours = _fault_history(base, h, who, replayed[0][1], time.time(), one["tz"])
    assert hours["finding"] is not None and abs(hours["finding"] - fh_hours) <= 1.0, (hours, fh_hours)


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_fault_on_where_its_replay_began_is_found_then_never_since_then(served, who):
    """Switched on with a replay that began inside a fault already on: when it began is not stored anywhere (it
    was on at the replay's first step). Every surface says "found" at that moment, never "since"."""
    app, base, h = served([(R0 - 15 * D, R0 + 2 * H)])
    _switch_on(app, days=0.25)
    rows = _alarm_starts(app)
    replayed = [r for r in rows if r[3]]
    assert len(replayed) == 1
    out, counts, _hours, _one = _surfaces(app, base, h, who)
    _same(out, _truth(app, replayed[0][1], False))
    assert set(counts.values()) == {1}, counts


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_rule_saved_and_run_now_dates_its_finding_found_not_since(served, who):
    """09-analytics: a rule saved on Alarms and run with "Run now" opens its alarm at that moment; nothing says
    when the condition began (the rule had never run). Found then, everywhere."""
    app, base, h = served([(R0 - 15 * D, R0 + 2 * H)])
    r = requests.post(base + "/rules", headers=h["admin"], json={
        "name": "Heating valve open (by hand)", "filter": "heat and valve and cmd", "code": "latest > 10"}, timeout=30)
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    r = requests.post(f"{base}/rules/{rid}/run", headers=h["admin"], json={}, timeout=60)
    assert r.status_code == 200 and r.json()["applied"]["opened"] == 1, r.text
    fx.sync(app, time.time())
    (_aid, opened, *_x), = _alarm_starts(app)
    out, counts, _hours, _one = _surfaces(app, base, h, who)
    _same(out, _truth(app, opened, False))
    assert set(counts.values()) == {1}, counts


def _ran_clean_for_an_hour(app, rid):
    """The rule saved two hours ago and run clean by the rules loop every minute for the last hour (its record)."""
    from baler.single import alarms

    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET created_at = ? WHERE id = ?", (time.time() - 2 * H, rid))
    for t in range(int(time.time()) - 3600, int(time.time()) - 50, 60):
        alarms.record_run(app, rid, t, None)


def test_a_fault_found_live_by_a_rule_that_had_run_clean_is_dated_since_it_opened(served):
    """The same rule, run every minute and clean before the fault began: the alarm opened within a run of when
    it began. "Since", everywhere."""
    app, base, h = served([(R0 - 2 * H, R0 + 2 * H)])
    r = requests.post(base + "/rules", headers=h["admin"], json={
        "name": "Heating valve open (by hand)", "filter": "heat and valve and cmd", "code": "latest > 10"}, timeout=30)
    rid = r.json()["id"]
    _ran_clean_for_an_hour(app, rid)
    r = requests.post(f"{base}/rules/{rid}/run", headers=h["admin"], json={}, timeout=60)  # its next run finds it
    assert r.status_code == 200 and r.json()["applied"]["opened"] == 1, r.text
    fx.sync(app, time.time())
    (_aid, opened, *_x), = _alarm_starts(app)
    out, _counts, _hours, _one = _surfaces(app, base, h, "admin")
    _same(out, _truth(app, opened, True))


def test_an_edited_rules_first_run_finds_its_fault_it_does_not_see_it_begin(served):
    """Review: a rule that ran clean for an hour as `latest > 90`, saved again under the same id as `latest > 10`
    and run with "Run now". The condition had been true for 15 days: its clean runs were of other code, so its
    first run of this code found the fault. Found, everywhere, never "since" the moment it was run."""
    app, base, h = served([(R0 - 15 * D, R0 + 2 * H)])
    rule = {"name": "Heating valve open (by hand)", "filter": "heat and valve and cmd", "code": "latest > 90"}
    r = requests.post(base + "/rules", headers=h["admin"], json=rule, timeout=30)
    rid = r.json()["id"]
    _ran_clean_for_an_hour(app, rid)
    r = requests.post(base + "/rules", headers=h["admin"], json={**rule, "id": rid, "code": "latest > 10"}, timeout=30)
    assert r.status_code == 200 and r.json()["id"] == rid, r.text
    r = requests.post(f"{base}/rules/{rid}/run", headers=h["admin"], json={}, timeout=60)
    assert r.status_code == 200 and r.json()["applied"]["opened"] == 1, r.text
    fx.sync(app, time.time())
    (_aid, opened, *_x), = _alarm_starts(app)
    out, _counts, _hours, _one = _surfaces(app, base, h, "admin")
    _same(out, _truth(app, opened, False))


def test_when_a_fault_began_is_decided_once_and_not_changed_by_deleting_history(served):
    """Review: the answer is stored when the period is stored. Deleting the rule's run history and the point's
    readings afterwards changes nothing any page says."""
    app, base, h = served([(R0 - 2 * H, R0 + 2 * H)])
    r = requests.post(base + "/rules", headers=h["admin"], json={
        "name": "Heating valve open (by hand)", "filter": "heat and valve and cmd", "code": "latest > 10"}, timeout=30)
    rid = r.json()["id"]
    _ran_clean_for_an_hour(app, rid)
    r = requests.post(f"{base}/rules/{rid}/run", headers=h["admin"], json={}, timeout=60)
    assert r.status_code == 200 and r.json()["applied"]["opened"] == 1, r.text
    fx.sync(app, time.time())
    before, _c, _h, _o = _surfaces(app, base, h, "admin")
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rule_runs")
        conn.execute("DELETE FROM rule_judgement")
        conn.execute("UPDATE rules SET last_run_at = NULL")
        conn.execute("UPDATE points SET first_ts = ?", (int(time.time() * 1000),))
    fx.sync(app, time.time())
    after, _c, _h, _o = _surfaces(app, base, h, "admin")
    assert after == before and set(before.values()) == {before["list"]} and before["list"][0] == "since", (before, after)


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_fault_that_ran_three_times_is_counted_and_timed_as_fault_history_has_it(served, who):
    """Three periods found in stored history: three times, from the first, and the hours fault history gives."""
    spans = [(R0 - 15 * D, R0 - 14 * D), (R0 - 9 * D, R0 - 8.5 * D), (R0 - 3 * D, R0 - 2 * D)]
    app, base, h = served(spans)
    _switch_on(app)
    rows = _alarm_starts(app)
    assert len(rows) == 3
    out, counts, hours, one = _surfaces(app, base, h, who)
    _same(out, _truth(app, rows[0][1], True))
    assert set(counts.values()) == {3}, counts
    occ, fh_hours = _fault_history(base, h, who, rows[0][1], rows[-1][2], one["tz"])
    assert occ == 3 and hours["finding"] is not None and abs(hours["finding"] - fh_hours) <= 0.5, (hours, fh_hours)


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_a_finding_says_the_earlier_periods_of_the_same_fault_as_fault_history_counts_them(served, who):
    """04-retail, 06-technician: "since 10:15 today, 1 time" while fault history counted hundreds of hours. The
    periods older than findings reach (new_since_days) are not the finding's, and it says them: how many, how
    long, since when, the same as fault history over their days."""
    from baler.single import site_settings

    spans = [(R0 - 15 * D, R0 - 14 * D), (R0 - 12 * D, R0 - 11.5 * D), (R0 - 9 * D, R0 - 8 * D), (R0 - 6 * H, R0 + H)]
    app, base, h = served(spans)
    site_settings.put(app, {"findings": {"new_since_days": 5}}, "admin@example.com")
    _switch_on(app)
    rows = _alarm_starts(app)
    old = [r for r in rows if r[2] is not None and r[2] < R0 - 5 * D]
    assert len(old) == 3
    now_on = min(r[1] for r in rows if r[2] is None or r[2] > R0 - 5 * D)
    out, counts, _hours, one = _surfaces(app, base, h, who)
    _same(out, _truth(app, now_on, True))
    assert set(counts.values()) == {1}, counts
    m = re.search(r"Before that: (\d+) times?, (\d+(?:\.\d+)?) h since (.+?)\.", one["sentence"])
    assert m, one["sentence"]
    occ, fh_hours = _fault_history(base, h, who, old[0][1], old[-1][2], one["tz"])
    assert (int(m.group(1)), m.group(3)) == (occ, fx.local(old[0][1], one["tz"])), (m.groups(), occ)
    assert abs(float(m.group(2)) - fh_hours) <= 0.5, (m.groups(), fh_hours)


def test_no_surface_prints_a_findings_or_an_alarms_start_of_its_own():
    """Every surface takes the start from the one answer (fault_dates, through findings.public and
    alarms.list_alarms): none formats a finding's first seen, or an alarm's open, as its start."""
    from pathlib import Path

    src = Path(fx.__file__).resolve().parent
    own = {"findings_handoff.py": ("local(f['first_seen']", 'local(f["first_seen"]'),
           "findings_morning.py": ('f["first_seen_local"]', "now - f[\"first_seen\"])"),
           "findings_export.py": ('f["first_seen_local"]', 'full["first_seen"]', "local(f['first_seen']"),
           "static/findings.js": ("f.first_seen_local",),
           "static/app.js": ("`opened ${fmtEpoch(a.opened_at)}`, a.cleared_at",)}
    bad = [(name, s) for name, says in own.items() for s in says if s in (src / name).read_text()]
    assert not bad, f"a surface prints a start of its own: {bad}"


def test_a_calc_period_is_judged_against_where_its_inputs_readings_begin(tmp_path, monkeypatch):
    """Review: a periods calc's period was judged against its own point's first reading, not the inputs it was
    judged from. One that begins where a later-starting input's readings begin is found then; one well after,
    since. (Where the calc's stored span starts says nothing: a rule moved to a calc records its earliest period
    there.)"""
    from baler.single import fault_dates

    app = _app(tmp_path / "d", monkeypatch, [(R0 - 10 * D, R0)])
    hcv, ccv = U + "s1.ahu1.hcv", U + "s1.ahu1.ccv"
    edge = R0 - 5 * D
    with app.pool.connection() as conn, conn.transaction():
        conn.execute("UPDATE points SET first_ts = ? WHERE uri = ?", (int(edge * 1000), ccv))
        conn.execute("INSERT INTO calc_read_sets (calc_id, ident, vsets) VALUES (7, 'live:x', '[]')")
        conn.execute("INSERT INTO calc_read_points (calc_id, ident, uri) VALUES (7, 'live:x', ?)", (ccv,))
        # an input whose readings begin after both: not read when they began, so it says nothing of them
        conn.execute("UPDATE points SET first_ts = ? WHERE uri = ?", (int((edge + 3 * D) * 1000), U + "s1.ahu1.sfs"))
        conn.execute("INSERT INTO calc_read_points (calc_id, ident, uri) VALUES (7, 'live:x', ?)", (U + "s1.ahu1.sfs",))
        ids = [conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, "
                            "backfilled) VALUES ('calc:7', ?, 'm', 'warning', ?, ?, 1) RETURNING id",
                            (hcv, t, t + H)).fetchone()[0] for t in (edge + 900, edge + 2 * D)]
        fault_dates.decide(app, conn, "a.rule_id = 'calc:7'")
        got = {r[0]: r[1:] for r in conn.execute("SELECT id, start_known, opened_why FROM alarms WHERE rule_id = 'calc:7'")}
    assert got[ids[0]] == (0, fault_dates.EDGE) and got[ids[1]] == (1, fault_dates.CALC), got
    app.close()


def test_the_fill_decides_each_period_stored_before_once_by_the_rule_it_states(tmp_path, monkeypatch):
    """Periods stored before the answer was kept are decided once, at start-up, by the rule fault_dates states:
    a loop period with no run history before it is "since" only if its rule was switched on, unchanged, two loop
    passes before it opened; with run history, only after clean runs of unchanged code. Starting again decides
    nothing again, and the stored answers outlive the run history and readings they were decided from."""
    from baler.single import fault_dates
    from baler.single.app import App

    app = _app(tmp_path / "d", monkeypatch, [(R0 - 10 * D, R0)])
    hcv = U + "s1.ahu1.hcv"
    t = R0 - 3 * D
    with app.pool.connection() as conn, conn.transaction():
        for rid, created, edited in [("old", t - D, None), ("new", t - 30, None), ("edited", t - D, t - 30),
                                     ("ran", t - D, None), ("ran-edited", t - D, t - 60)]:
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, code_edited_at) VALUES "
                         "(?, ?, 'point', 'x', ?, ?)", (rid, rid, created, edited))
        for rid in ("ran", "ran-edited"):
            conn.execute("INSERT INTO rule_runs (key, target, start, end, error, window) VALUES (?, '*', ?, ?, NULL, "
                         "900)", (rid, t - 2 * H, t))
        for rid in ("old", "new", "edited", "ran", "ran-edited", "gone"):
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) VALUES "
                         "(?, ?, 'm', 'warning', ?, ?)", (rid, hcv, t, t + H))
        conn.execute("UPDATE alarms SET start_known = NULL, opened_why = NULL")  # as stored before it was kept
    app.close()
    app = App(tmp_path / "d", graph_in_memory=True)  # started again: the fill
    with app.pool.connection() as conn:
        got = dict(conn.execute("SELECT rule_id, start_known || ' ' || opened_why FROM alarms"))
    assert got == {"old": f"1 {fault_dates.UNCHANGED}", "new": f"0 {fault_dates.FIRST_RUN}",
                   "edited": f"0 {fault_dates.FIRST_RUN}", "ran": f"1 {fault_dates.RAN_CLEAN}",
                   "ran-edited": f"0 {fault_dates.FIRST_RUN}", "gone": f"0 {fault_dates.NO_RULE}"}, got
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rule_runs")
        conn.execute("DELETE FROM rules")
    assert fault_dates.fill(app) == {}  # nothing left to decide, nothing decided again
    with app.pool.connection() as conn:
        assert dict(conn.execute("SELECT rule_id, start_known || ' ' || opened_why FROM alarms")) == got
    app.close()
