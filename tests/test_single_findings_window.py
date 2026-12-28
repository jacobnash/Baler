"""#470: a finding's evidence chart, and the repair page sent to a contractor, cover its most recent fault period
with some time either side, whatever its date, with its fault periods shaded (fault_dates.chart_window: the
period plus a quarter of its length each side, at least 3 hours, at most 7 days, never past now; a longer one
shows its end). Evidence frozen before over another week is shown as it is, with its dates, and the period is
drawn beside it from the stored readings, said to be drawn now and never presented as the frozen evidence. A
period with no readings left is said, never drawn as an empty chart. The finding lists every period it counts,
each linked to the evidence Alarms has for it."""

from __future__ import annotations

import re
import time

import pytest
from test_single_findings_dates import (  # noqa: F401 - fixtures
    AHU,
    HC,
    R0,
    D,
    H,
    _alarm_starts,
    _switch_on,
    served,
)

requests = pytest.importorskip("requests")


@pytest.fixture(autouse=True)
def _r0_is_now():
    """R0 is taken when each test starts, here and in the file the fixtures come from: the copy imported above is
    from when the files were collected, and in a long run readings that end that long ago are too old to judge."""
    import test_single_findings_dates as dates

    global R0
    R0 = dates.R0 = float(int(time.time()) // 900 * 900)

MARGIN_MIN_S = 3 * H  # the rule (fault_dates.chart_window), written out: at least 3 hours either side
WINDOW_MAX_S = 7 * D  # and seven days at most

from baler.single import findings as fx
from baler.single import findings_handoff as fh


def _one(app, base, h):
    from baler.scope import EVERYTHING

    fs = [f for f in fx.listing(app, EVERYTHING, state="all") if f["kind"] == "rule"]
    assert len(fs) == 1, fs
    return requests.get(f"{base}/findings/{fs[0]['id']}", headers=h["admin"], timeout=30).json()


def _shaded(chart, a, b):
    """Whether chart (a snapshot or the chart drawn now) covers a..b and shades it."""
    w = chart["window"]
    inside = w["start"] <= a and b <= w["end"] + 1
    shade = sum(max(0.0, min(y, b) - max(x, a)) for x, y in chart.get("faults") or [])
    return inside and shade >= 0.95 * (b - a), (w, chart.get("faults"), (a, b))


def _shown(f):
    """The chart the finding's page shows for its most recent period: the frozen one that covers it, else the one
    drawn now (findings.js picks the same)."""
    ev = [s for s in f["snapshots"] if s["kind"] != "verification"]
    covering = [s for s in ev if s.get("covers_latest")]
    return covering[-1] if covering else (f.get("live_chart") or ev[0])


def _page(app, base, fid):
    tok, _link = fh.issue(app, fid, "Pat Contractor", "pat@example.com", "admin@example.com")
    return requests.get(f"{base}/f/{tok}", timeout=30).text


def _page_shades(page, a, b, chart):
    """The repair page's chart is over the period's window, shading it: its axis times are the window's."""
    w = chart["window"]
    return "<svg" in page and w["start_local"] in page and w["end_local"] in page and \
        page.count('fill="#ffe0b2"') >= 1


def test_the_issues_test_a_finding_from_a_fault_that_ended_two_weeks_ago_charts_and_shades_it(served):  # noqa: F811
    app, base, h = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app)
    (_aid, a, b, _bf, _why), = _alarm_starts(app)
    f = _one(app, base, h)
    creation = f["snapshots"][0]
    ok, why = _shaded(creation, a, b)
    assert ok, f"the frozen evidence does not cover the fault: {why}"
    w = creation["window"]  # the rule: a quarter of the period either side (here 6 h), never less than 3 h
    assert abs((a - w["start"]) - max(MARGIN_MIN_S, 0.25 * (b - a))) < 2, w
    assert f.get("live_chart") is None  # the frozen evidence shows it: nothing drawn beside it
    page = _page(app, base, f["id"])
    assert _page_shades(page, a, b, creation), page
    assert "drawn" not in page  # the frozen evidence, as frozen
    # every period it counts, each linked to fault history over its days, with Alarms' evidence opened
    (p,) = f["periods"]
    assert (p["start"], p["end"], p["counted"]) == (a, b, "counted")
    assert p["evidence_link"].startswith("#alarms/evidence?") and "range=" in p["evidence_link"]


def test_a_fault_still_on_that_came_back_after_its_finding_was_frozen_is_drawn_now_beside_the_frozen_evidence(served):  # noqa: F811
    """Found two weeks ago (frozen then, over that period); the fault is back now and still on. The frozen
    evidence is kept as it is, with its own dates; the period on now is drawn from the stored readings, said to be
    drawn now, on the finding and on the repair page."""
    from datetime import UTC, datetime

    from baler.single import alarms
    from baler.single import history as hist

    app, base, h = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app, days=20)
    f0 = _one(app, base, h)
    first = f0["snapshots"][0]
    with app.pool.connection() as conn:  # the heating valve opens again: the fault is back, on now
        hist.write_point_values(conn, [("urn:point:haystack/site/s1.ahu1.hcv", 40.0,
                                        datetime.fromtimestamp(t, UTC), "%") for t in range(int(R0 - 5 * H), int(R0) + 1, 900)])
    alarms.evaluate_all(app)
    fx.sync(app, time.time() + 2)
    f = _one(app, base, h)
    live = [r for r in _alarm_starts(app) if not r[3]]
    assert len(live) == 1 and live[0][2] is None
    page = _page(app, base, f["id"])  # the contractor's page: the fault on now, drawn now, said so
    assert "not the frozen evidence" in page and fx.local(live[0][1] - MARGIN_MIN_S, f["tz"]) in page, page
    on = [p for p in f["periods"] if p["on"]]
    assert len(on) == 1 and len(f["periods"]) == 2, f["periods"]
    assert f["snapshots"][0]["checksum"] == first["checksum"]  # never rewritten
    lc = f["live_chart"]
    assert lc and lc["frozen"] is False and "not the frozen evidence" in lc["says"]
    assert lc["window"]["end"] >= on[0]["start"] and lc["window"]["start"] <= on[0]["start"] - MARGIN_MIN_S + 1
    ok, why = _shaded(lc, on[0]["start"], lc["window"]["end"] - 60)
    assert ok, why


def test_three_periods_the_chart_covers_the_most_recent_and_the_finding_links_all_three(served):  # noqa: F811
    spans = [(R0 - 20 * D, R0 - 19.5 * D), (R0 - 15 * D, R0 - 14 * D), (R0 - 10 * D, R0 - 9.5 * D)]
    app, base, h = served(spans, days=25)
    _switch_on(app, days=25)
    rows = _alarm_starts(app)
    assert len(rows) == 3
    f = _one(app, base, h)
    ok, why = _shaded(_shown(f), rows[-1][1], rows[-1][2])
    assert ok, why
    assert [(p["start"], p["end"]) for p in f["periods"]] == [(r[1], r[2]) for r in rows]
    assert all(p["evidence_link"] for p in f["periods"])
    page = _page(app, base, f["id"])
    assert _page_shades(page, rows[-1][1], rows[-1][2], _shown(f)), page


def test_a_period_longer_than_the_cap_shows_its_end_and_says_when_it_began(served):  # noqa: F811
    app, base, h = served([(R0 - 22 * D, R0 - 12 * D)], days=25)
    _switch_on(app, days=25)
    (_aid, a, b, _bf, _why), = _alarm_starts(app)
    f = _one(app, base, h)
    chart = _shown(f)
    w = chart["window"]
    assert abs((w["end"] - w["start"]) - WINDOW_MAX_S) < 2, w  # seven days, no more
    assert w["start"] > a and w["start"] < b < w["end"]  # its end, with time after it
    ok, why = _shaded(chart, w["start"], b)
    assert ok, why
    assert chart["period"]["start"] == a  # when it began is said beside it


def _rule_and_alarm(app, base, h, opened, cleared, valid=1):
    r = requests.post(base + "/rules", headers=h["admin"], json={
        "name": "Heating valve open (by hand)", "filter": "heat and valve and cmd", "code": "latest > 10"}, timeout=30)
    rid = r.json()["id"]
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, backfilled, "
                     "inputs_valid) VALUES (?, ?, 'm', 'warning', ?, ?, 0, ?)",
                     (rid, "urn:point:haystack/site/s1.ahu1.hcv", opened, cleared, valid))
    r = requests.post(base + "/findings", headers=h["admin"], json={"rule_id": rid, "equip": "@" + AHU}, timeout=30)
    assert r.status_code == 201, r.text
    return r.json()


def test_a_period_seconds_long_is_charted_with_hours_either_side_and_shaded(served):  # noqa: F811
    app, base, h = served([(R0 - 14 * D, R0 - 14 * D + 900)])
    a = R0 - 14 * D + 30
    made = _rule_and_alarm(app, base, h, a, a + 20)
    f = requests.get(f"{base}/findings/{made['id']}", headers=h["admin"], timeout=30).json()
    chart = _shown(f)
    w = chart["window"]
    assert w["start"] <= a - MARGIN_MIN_S + 1 and w["end"] >= a + 20 + MARGIN_MIN_S - 1, w
    ok, why = _shaded(chart, a, a + 20)
    assert ok, why
    page = _page(app, base, f["id"])
    assert _page_shades(page, a, a + 20, chart), page


def test_a_period_with_no_readings_left_is_said_never_an_empty_chart(served):  # noqa: F811
    """Its readings are gone (never stored for those days here): the page says so, with no chart, and the
    finding's evidence says so in place of a chart."""
    app, base, h = served([(R0 - 2 * D, R0 - D)], days=3)
    a = R0 - 14 * D
    made = _rule_and_alarm(app, base, h, a, a + 4 * H)
    f = requests.get(f"{base}/findings/{made['id']}", headers=h["admin"], timeout=30).json()
    chart = _shown(f)
    assert chart["window"]["start"] <= a <= chart["window"]["end"], chart["window"]
    assert chart.get("no_readings") and "no readings" in chart["no_readings"], chart.get("no_readings")
    assert not any(s.get("n") for s in chart.get("series") or [] if s.get("role") == "flagged")
    page = _page(app, base, f["id"])
    assert "<svg" not in page and re.search(r"No readings of .+ are stored from", page), page


def test_evidence_frozen_on_the_wrong_week_stays_as_it_is_and_the_period_is_drawn_now_beside_it(served, monkeypatch):  # noqa: F811
    """A finding stored before this fix: its creation snapshot froze the seven days before it was made, not the
    fault's. It is shown as it is, with its dates (never redrawn, never relabelled), and the fault's period is
    drawn now beside it, said so, on the finding and the repair page."""
    real = fx.evidence

    def as_before(app, f, kind, now, window=None, flagged=None, period=None):  # main's window: the 7 days before
        a = max(f["first_seen"] - max(3 * H, 0.25 * max(now - f["first_seen"], 0)), now - 7 * D)
        return real(app, f, kind, now, window=window or (a, now), flagged=flagged)
    monkeypatch.setattr(fx, "evidence", as_before)
    app, base, h = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app)
    monkeypatch.setattr(fx, "evidence", real)
    (_aid, a, b, _bf, _why), = _alarm_starts(app)
    f = _one(app, base, h)
    page = _page(app, base, f["id"])
    m = max(MARGIN_MIN_S, 0.25 * (b - a))  # the rule: a quarter of the period either side, 3 h at least
    assert "not the frozen evidence" in page and fx.local(a - m, f["tz"]) in page, page  # the period, said drawn now
    frozen = f["snapshots"][0]
    assert frozen["faults"] == [] and frozen["intact"]  # the wrong week, as it was frozen
    assert not frozen["covers_latest"]
    lc = f["live_chart"]
    ok, why = _shaded(lc, a, b)
    assert ok, why
    assert lc["frozen"] is False and "checksum" not in lc and lc["drawn_at_local"] in lc["says"]
    assert _page_shades(page, a, b, lc), page
    # the public page shows nothing more than before but the corrected window: no other period, rule code or link
    assert "evidence in Alarms" not in page and "Before that" not in page, page


def test_a_chart_drawn_now_is_called_so_wherever_it_is_sent(served, monkeypatch):  # noqa: F811
    """Review: the repair email attached the chart drawn now as "evidence chart", its legend its only caption.
    Every carrier of a chart drawn now says when it was drawn and that it is not the frozen evidence: the repair
    page, the email's HTML caption, its image's alt text and its plain-text part (the export and PDF draw only
    frozen snapshots). A frozen chart is sent as the evidence, as before."""
    from baler import mailer

    real = fx.evidence

    def as_before(app, f, kind, now, window=None, flagged=None, period=None):  # main's window: the 7 days before
        a = max(f["first_seen"] - max(3 * H, 0.25 * max(now - f["first_seen"], 0)), now - 7 * D)
        return real(app, f, kind, now, window=window or (a, now), flagged=flagged)
    monkeypatch.setattr(fx, "evidence", as_before)
    app, base, h = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app)
    monkeypatch.setattr(fx, "evidence", real)
    sent = []
    monkeypatch.setattr(mailer, "configured", lambda: True)
    monkeypatch.setattr(mailer, "send", lambda to, subject, text, html=None, images=None: sent.append((text, html)))
    f = _one(app, base, h)
    actor = {"who": "admin@example.com", "kind": "user", "sub": None, "role": "admin"}
    out = fh.send(app, f["id"], {"name": "Pat Contractor", "email": "pat@example.com"}, actor, base)
    (text, html), = sent
    m = re.search(r"Chart drawn (\d{4}-\d\d-\d\d \d\d:\d\d \S+) from the stored readings: not the frozen evidence\.", text)
    assert m, text  # the plain-text part
    label = m.group(0)
    assert out["text"].endswith(label)
    assert f'alt="{label}"' in html, html  # the image's alt text
    assert html.count(label) == 3, html  # and its caption (and the text, as a paragraph)
    page = _page(app, base, f["id"])
    assert re.search(r"Chart drawn \d{4}-\d\d-\d\d \d\d:\d\d \S+ from the stored readings: not the frozen evidence\.",
                     page), page  # the repair page

    # a finding whose frozen evidence shows its latest period: sent as the evidence, with nothing said drawn now
    sent.clear()
    app2, base2, h2 = served([(R0 - 15 * D, R0 - 14 * D)])
    _switch_on(app2)
    f2 = _one(app2, base2, h2)
    fh.send(app2, f2["id"], {"name": "Pat Contractor", "email": "pat@example.com"}, actor, base2)
    (text2, html2), = sent
    assert "drawn" not in text2 and 'alt="evidence chart"' in html2 and "not the frozen evidence" not in html2


def test_a_fault_still_on_frozen_over_its_first_hours_is_drawn_now_too(served):  # noqa: F811
    """Review: a fault still on whose creation snapshot froze only its first hours counted as shown, so its page
    never showed what it did since. A frozen chart shows a period only if the period's end (now, for one still on)
    is inside it: hours later, a chart drawn now goes beside it."""
    app, base, h = served([(R0 - 2 * D, R0 + 2 * H)])
    _switch_on(app)
    fid = _one(app, base, h)["id"]
    now = time.time()
    f = fx.public(app, fx.load(app, fid), None, now, full=True)
    assert f["snapshots"][0]["covers_latest"] and f["live_chart"] is None  # just frozen: it shows the fault to now
    later = fx.public(app, fx.load(app, fid), None, now + 6 * H, full=True)
    assert not later["snapshots"][0]["covers_latest"]
    lc = later["live_chart"]
    assert lc and lc["frozen"] is False and lc["window"]["end"] == now + 6 * H, lc and lc["window"]


def test_a_period_stored_in_the_future_is_drawn_up_to_now_with_its_own_times(served):  # noqa: F811
    """Review: a period stored as beginning after now (a clock ahead) drew nothing. It is drawn up to now, with the
    margin before, and its own times are said beside the chart."""
    from baler.single import fault_dates

    now = time.time()
    for start, end in [(now + H, None), (now + H, now + 2 * H), (now - H, now + H)]:
        a, b = fault_dates.chart_window(start, end, now)
        assert b == now and a <= min(start, now) - MARGIN_MIN_S and b - a >= MARGIN_MIN_S, (start, end, a, b)
    app, base, h = served([(R0 - 2 * D, R0 - D)])
    _switch_on(app)
    f = fx.load(app, _one(app, base, h)["id"])
    lc = fx.live_chart(app, f, {"start": now + H, "end": None, "on": True, "start_known": False}, now)
    assert lc["window"]["end"] == now and lc["series"] and lc["period"]["start_local"] == fx.local(now + H, lc["tz"])
