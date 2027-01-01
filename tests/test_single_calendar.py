"""QA portfolio audit 2: the school's March break read as a 41 % saving. A site calendar (closed days,
holidays) the baseline reads, and two load levels the model can't explain found and said, not claimed.

The hand-worked building: weekdays use 1,000 kWh and weekends 400, give or take a fixed wobble of at
most 20 kWh (no weather). A planted break week uses 500 on its weekdays."""

from __future__ import annotations

import datetime as dt
import itertools
import math

import numpy as np
import pytest

from baler.single import mv


def _days(a: str, b: str) -> list[str]:
    d0, d1 = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    return [(d0 + dt.timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def _use(days, low=(), level=None, wobble=20.0):
    """Each day's kWh: 1,000 on weekdays (or `level`'s for a day it names), 400 at weekends, 500 on a
    weekday in `low`; plus 20 sin(i) (a wobble the model can't explain, but small)."""
    out = []
    for i, d in enumerate(days):
        wd = dt.date.fromisoformat(d).weekday() < 5
        v = (500.0 if d in low else (level or {}).get(d, 1000.0)) if wd else 400.0
        out.append(v + wobble * math.sin(i))
    return out


BASE = _days("2026-01-05", "2026-03-08")  # nine weeks, all term
BREAK = set(_days("2026-03-16", "2026-03-20"))
REPORT = _days("2026-03-09", "2026-03-29")  # three weeks, the break the middle one
CONTEXT = _days("2026-02-23", "2026-04-12")  # 14 days either side


def _context(low=BREAK, level=None):
    return {"days": CONTEXT, "actual": _use(CONTEXT, low, level), "hdd": None, "cdd": None}


def _closed(days, kind="closed"):
    return {d: {"kind": kind, "label": "March break"} for d in days}


def test_a_break_week_in_the_report_is_two_load_levels_not_a_saving():
    f = mv.fit(BASE, _use(BASE))
    assert f["reliable"] and f["best"]["kind"] == "daytype"
    for report in (REPORT, sorted(BREAK)):  # the three weeks, and the break week alone (QA's 41 %)
        r = mv.savings(f, report, _use(report, BREAK), context=_context())
        assert r["finding"] is False, r["verdict"]
        assert r["level_runs"] == [{"from": "2026-03-16", "to": "2026-03-20", "days": 5,
                                    "difference_kwh_per_day": pytest.approx(-500, abs=25),
                                    "difference_pct": pytest.approx(-50, abs=2.5)}]
        assert r["verdict"].startswith("No saving shown: the 5 weekdays 16 Mar to 20 Mar 2026 used ")
        assert "% less than the model expects, and the days around them didn't: two load levels" in r["verdict"]
        assert r["verdict"].endswith("Mark them in the site calendar as closed or holiday, or choose a report "
                                     "period without them.")
    # without the days around it, the week's use at a weekend's level still asks whether it was closed (#468)
    alone = mv.savings(f, sorted(BREAK), _use(sorted(BREAK), BREAK))
    assert alone["finding"] is False and alone["savings_pct"] == pytest.approx(50, abs=2.5)
    assert alone["verdict"].startswith("No saving shown: was this building closed?")


# #468: a winter break that runs up to today has no normal days after it, so it is no run between normal days: it
# read "Saved 5,128 kWh" with every check ok. Here the report ends with the break, and so do the days around it.
UP_TO_TODAY = _days("2026-02-23", "2026-03-22")  # four weeks, the last one the break


def _until_today(report, low=BREAK, level=None, calendar=None):
    f = mv.fit(BASE, _use(BASE), calendar=calendar)
    ctx = {"days": UP_TO_TODAY, "actual": _use(UP_TO_TODAY, low, level), "hdd": None, "cdd": None}
    return mv.savings(f, report, _use(report, low, level), calendar=calendar, context=ctx)


def test_a_closure_the_calendar_does_not_record_is_asked_about_not_saved():
    week = _days("2026-03-16", "2026-03-22")
    r = _until_today(week)
    assert r["level_runs"] == [] and r["finding"] is False and r["savings_kwh"] > r["uncertainty_kwh"]
    v = r["verdict"]
    assert "Saved" not in v and v.startswith("No saving shown: was this building closed? It used 2,")
    assert " kWh less than the baseline expects, but this looks like a closure that isn't in the site calendar: 5 " \
           "working days between 16 Mar 2026 and 20 Mar 2026 were each closer to a weekend day's use" in v
    assert "add the closure to the site calendar" in v and "have an admin record on this page that it was open" in v
    (row,) = r["checks"]
    assert row["ok"] is False and row["value"] == "5 (16 Mar 2026 to 20 Mar 2026)"
    # one closed week at the end of four: the same
    part = _until_today(UP_TO_TODAY)
    assert part["finding"] is False and ": 5 working days between 16 Mar 2026 and 20 Mar 2026" in part["verdict"]
    # with the week entered, as before: nothing asked, the closed days left out, the other three weeks compared
    marked = _until_today(UP_TO_TODAY, calendar=_closed(week))
    assert marked["closed_days_left_out"] == week and marked["days"] == 21 and "inside the" in marked["verdict"]
    assert marked["checks"][0]["ok"] is True and marked["checks"][0]["value"] == "none"


def test_a_real_saving_in_working_days_is_still_saved():
    """Weekdays at 750 (a quarter less, short of halfway to the weekend's 400) with the calendar empty: the saving,
    its size and its ± are what they were before #468's check, worked out here from the formula."""
    level = {d: 750.0 for d in UP_TO_TODAY if d >= "2026-03-09"}
    report = _days("2026-03-09", "2026-03-22")
    r = _until_today(report, (), level)
    t = r["uncertainty_terms"]
    u = mv.uncertainty(t["t"], t["cv"], t["expected_kwh"], t["n"], t["rho"], t["m"])
    assert r["finding"] is True and r["savings_kwh"] == pytest.approx(10 * 250, abs=40)
    assert r["verdict"].startswith(f"Saved {r['savings_kwh']:,.0f} kWh ± {u:,.0f} kWh (90 % confidence) against the baseline.")
    assert r["checks"] == [{"check": "no sign of an unrecorded closure", "ok": True, "value": "none", "limit":
                            "fewer than 4 working days in a row near weekend use (shorter closures aren't looked for)"}]


ASKS = "was this building closed?"


def _row(r):
    (row,) = r["checks"]
    return row


@pytest.mark.parametrize(("first", "asks"), [("2026-03-17", True), ("2026-03-18", False)])
def test_four_low_working_days_ask_and_three_do_not(first, asks):
    r = _until_today(_days("2026-03-09", "2026-03-22"), set(_days(first, "2026-03-20")))
    assert (ASKS in r["verdict"]) is asks and _row(r)["ok"] is not asks
    assert r["verdict"].startswith("No saving shown: was" if asks else "Saved ")


@pytest.mark.parametrize(("kwh", "asks"), [(730.0, False), (670.0, True)])
def test_the_mark_is_halfway_to_a_weekend_day(kwh, asks):
    """Weekdays 1,000, weekends 400: 730 is 45 % of the way down and a saving, 670 is 55 % and asked about."""
    r = _until_today(_days("2026-03-16", "2026-03-22"), (), dict.fromkeys(BREAK, kwh))
    assert (ASKS in r["verdict"]) is asks and r["finding"] is not asks


def test_a_partly_entered_break_is_still_asked_about():
    """Ten working days shut, some of them entered: the rest are judged. All entered: nothing left to ask."""
    shut = [d for d in _days("2026-03-09", "2026-03-20") if dt.date.fromisoformat(d).weekday() < 5]
    for entered in (0, 2, 4, 6):
        r = _until_today(UP_TO_TODAY, set(shut), calendar=_closed(shut[:entered]))
        assert ASKS in r["verdict"] and f": {10 - entered} working days between" in r["verdict"], (entered, r["verdict"])
    full = _until_today(UP_TO_TODAY, set(shut), calendar=_closed(shut))
    assert full["closed_days_left_out"] == shut and "inside the" in full["verdict"] and _row(full)["ok"] is True
    # a closed day elsewhere in the period doesn't switch the check off
    assert ASKS in _until_today(UP_TO_TODAY, {*BREAK, "2026-02-25"}, calendar=_closed(["2026-02-25"]))["verdict"]


def test_in_a_row_does_not_bridge_days_with_no_data():
    """Two low days, no data for 12 days, two low days: not four in a row. One working day with no data (a partial
    day, left out) neither counts nor ends the run; two in a row end it, a weekend between them or not. A recorded
    closed day or a holiday between low days doesn't end the run."""
    f = mv.fit(BASE, _use(BASE))
    low = {"2026-03-05", "2026-03-06", "2026-03-19", "2026-03-20"}
    r = mv.savings(f, sorted(low), _use(sorted(low), low))
    assert r["verdict"].startswith("Saved ") and _row(r)["ok"] is True and _row(r)["value"].startswith("2 ("), r["checks"]
    shut = _days("2026-03-09", "2026-03-20")
    for start, gone, n in (("2026-03-16", ["2026-03-18"], 4),                  # a closed week, its Wednesday missing
                           ("2026-03-12", ["2026-03-16", "2026-03-18"], 5),    # two missing, a day between them
                           ("2026-03-11", ["2026-03-16", "2026-03-17"], 3),    # two in a row: three days either side
                           ("2026-03-11", ["2026-03-13", "2026-03-16"], 4)):   # two in a row, over a weekend
        days = [d for d in shut if d >= start and d not in gone]
        r = mv.savings(f, days, _use(days, set(shut)))
        assert (ASKS in r["verdict"]) is (n >= 4) and _row(r)["value"].startswith(f"{n} ("), (gone, r["checks"])
    # Friday and Monday missing leave 11 and 12 March before them: with 17 to 19 after, neither side reaches four
    days = [d for d in _days("2026-03-11", "2026-03-19") if d not in ("2026-03-13", "2026-03-16")]
    r = mv.savings(f, days, _use(days, set(shut)))
    assert ASKS not in r["verdict"] and _row(r)["value"].startswith("3 ("), r["checks"]
    for kind in ("closed", "holiday"):
        r = _until_today(_days("2026-03-16", "2026-03-22"), calendar=_closed(["2026-03-18"], kind))
        assert ASKS in r["verdict"] and ": 4 working days (16 Mar to 17 Mar and 19 Mar to 20 Mar 2026)" in r["verdict"], kind


def test_the_question_names_the_closure_not_a_stray_low_day():
    report = _days("2026-03-09", "2026-04-05")
    r = mv.savings(mv.fit(BASE, _use(BASE)), report, _use(report, {"2026-03-10", *_days("2026-03-30", "2026-04-03")}))
    assert ": 5 working days between 30 Mar 2026 and 3 Apr 2026 were" in r["verdict"] and "10 Mar" not in r["verdict"]
    assert "(on average 50" in r["verdict"] or "(on average 49" in r["verdict"], r["verdict"]


def test_a_closure_inside_the_uncertainty_or_outweighed_is_not_asked_about():
    report = _days("2026-03-09", "2026-03-22")
    up = {d: 1420.0 for d in report if d < "2026-03-16"}  # a week shut (-2,500), a week 2,100 over: inside the ±
    f = mv.fit(BASE, _use(BASE, wobble=100.0))
    r = mv.savings(f, report, _use(report, BREAK, up))
    assert 0 < r["savings_kwh"] < r["uncertainty_kwh"] and "inside the ±" in r["verdict"], r["verdict"]
    assert _row(r)["ok"] is False
    # and a week 5,000 over: more was used in all, and the row says why it isn't a failure
    more = dict.fromkeys(up, 2000.0)
    r = mv.savings(mv.fit(BASE, _use(BASE)), report, _use(report, BREAK, more))
    assert r["verdict"].startswith("Used ") and _row(r)["ok"] is None
    assert "didn't use less than the baseline expects" in _row(r)["not_judged"]


def _office(days, cut=1.0, cdd=None, shut=()):
    """Weekdays 600 kWh and 40 a degree day, weekends 530 and 8: level on a mild day, far apart on a hot one.
    A day in `shut` runs as a weekend day."""
    n = [dt.date.fromisoformat(d).toordinal() for d in days]
    cdd = cdd or [max(0.0, 8 + 10 * math.sin(i / 11) + 2 * math.sin(i * 1.7)) for i in n]
    y = [(cut * (600 + 40 * c) if dt.date.fromisoformat(d).weekday() < 5 and d not in shut else 530 + 8 * c) + 6 * math.sin(i * 2.3)
         for d, c, i in zip(days, cdd, n)]
    return y, [0.0] * len(days), cdd


def test_a_real_cut_on_mild_days_is_still_saved():
    """A 10 % cut on working days. On mild days it is under halfway to the weekend's level, which is hardly lower:
    those days can't be judged, though over the period weekends are well over 30 % lower."""
    base, report = _days("2026-04-06", "2026-08-02"), _days("2026-08-03", "2026-09-27")
    f = mv.fit(base, *_office(base))
    assert f["reliable"] and f["best"]["kind"] == "weather*daytype"
    y, hdd, cdd = _office(report, 0.9)
    e = mv.predict(f["best"], report, hdd, cdd)
    q = mv.predict(f["best"], report, hdd, cdd, _closed(report, "holiday"))
    work = [i for i, d in enumerate(report) if dt.date.fromisoformat(d).weekday() < 5]
    assert sum(q[work]) < 0.7 * sum(e[work])  # the average passes; four days in a row don't
    assert max(len(list(g)) for k, g in itertools.groupby(work, key=lambda i: y[i] < (e[i] + q[i]) / 2) if k) >= 4
    r = mv.savings(f, report, y, hdd, cdd)
    assert r["verdict"].startswith("Saved 3,404 kWh ± 63 kWh "), r["verdict"]  # as before #468
    assert _row(r)["ok"] is None and _row(r)["value"].startswith("none; ")  # low on mild days: not sure, and says so
    assert r["savings_kwh"] == pytest.approx(sum(0.1 * (600 + 40 * cdd[i]) for i in work), rel=0.03)


def _office_report(start, end, mild, cut=1.0, shut=()):
    """The office from `start` to `end`, 10 degree days a day but 1 on the days in `mild`."""
    base, days = _days("2026-04-06", "2026-08-02"), _days(start, end)
    y, hdd, cdd = _office(days, cut, [1.0 if d in mild else 10.0 for d in days], shut)
    return mv.savings(mv.fit(base, *_office(base)), days, y, hdd, cdd)


def test_two_stoppages_weeks_apart_are_not_joined_over_mild_days():
    """Shut on 3 and 4 September and on 8 and 9 October, both hot; open between, a 12 % cut in five mild weeks."""
    shut = {"2026-09-03", "2026-09-04", "2026-10-08", "2026-10-09"}
    r = _office_report("2026-08-17", "2026-10-09", _days("2026-09-05", "2026-10-07"), 0.88, shut)
    assert r["verdict"].startswith("Saved ") and _row(r)["value"].startswith("2 (3 Sep 2026 to 4 Sep 2026); 23 low days")
    # a closed week with one mild day in it still asks; with two in a row, the row says it can't tell
    week = _days("2026-09-07", "2026-09-11")
    r = _office_report("2026-08-17", "2026-09-13", ["2026-09-09"], shut=week)
    assert ASKS in r["verdict"] and ": 4 working days between 7 Sep 2026 and 11 Sep 2026" in r["verdict"]
    assert "; 1 low day couldn't be judged" in _row(r)["value"]
    r = _office_report("2026-08-17", "2026-09-13", ["2026-09-08", "2026-09-09"], shut=week)
    assert r["verdict"].startswith("Saved ") and _row(r)["ok"] is None and "too mild to judge" in _row(r)["not_judged"]


@pytest.mark.parametrize(("first", "n", "ok"), [("2026-09-28", 10, None), ("2026-10-06", 4, None), ("2026-10-07", 3, True)])
def test_a_closure_in_mild_weather_is_not_called_ok(first, n, ok):
    """The last days of eight weeks shut, too mild for a weekend's use to stand out: the row can't say ok, unless
    they are too few to be looked for, and names them either way."""
    r = _office_report("2026-08-17", "2026-10-09", _days("2026-09-28", "2026-10-09"), shut=_days(first, "2026-10-09"))
    assert ASKS not in r["verdict"] and _row(r)["ok"] is ok
    assert _row(r)["value"] == f"none; {n} low days couldn't be judged because a weekend day would use nearly as much"
    assert ("closure can't be told from a saving" in _row(r).get("not_judged", "")) is (ok is None)


def test_a_normal_day_between_low_mild_days_ends_the_row_of_them():
    shut = ["2026-09-28", "2026-09-29", "2026-09-30", "2026-10-02", "2026-10-05", "2026-10-06"]  # open on 1 October
    r = _office_report("2026-08-17", "2026-10-09", _days("2026-09-28", "2026-10-09"), shut=shut)
    assert _row(r)["ok"] is True and _row(r)["value"].startswith("none; 6 low days"), r["checks"]


def test_a_period_with_too_few_working_days_says_so():
    r = _until_today(_days("2026-03-18", "2026-03-22"))
    assert _row(r)["ok"] is None and _row(r)["not_judged"] == "fewer than 4 working days in this period"


@pytest.mark.parametrize(("wednesday", "ok"), [(500.0, False), (600.0, True)])
def test_a_mild_day_in_a_closure_neither_counts_nor_ends_the_run_unless_it_was_busy(wednesday, ok):
    """Mild Wednesday: a weekend day would use 530 to a working day's 600, too close to judge. At 500 the four hot
    days around it still ask; at 600, a working day's use, it ends the run."""
    best = {"terms": ["intercept", "weekend", "per CDD", "per CDD, weekend extra"],
            "spec": {"kind": "weather*daytype", "heat": None, "cool": "fixed"},
            "coefficients": {"intercept": 600, "weekend": -70, "per CDD": 40, "per CDD, weekend extra": -32}}
    week, cdd = sorted(BREAK), [10.0, 10.0, 0.0, 10.0, 10.0]
    use = np.array([500.0, 500.0, wednesday, 500.0, 500.0])
    row, why = mv._closure(best, week, use, mv.predict(best, week, [0.0] * 5, cdd), [0.0] * 5, cdd, None)
    assert row["ok"] is ok and why.startswith("" if ok else "4 working days between 16 Mar 2026 and 20 Mar 2026"), row


def test_a_building_as_busy_at_weekends_is_not_judged_for_a_closure():
    """Weekends at 900 against weekdays at 1,000: a 20 % saving is under a weekend day's use and is no closure.
    With weekends level with weekdays there is no weekend level at all, and the row says that."""
    def use(days, k=1.0, weekend=900):
        return [k * (1000 if dt.date.fromisoformat(d).weekday() < 5 else weekend) + 5 * math.sin(i) for i, d in enumerate(days)]
    r = mv.savings(mv.fit(BASE, use(BASE)), REPORT, use(REPORT, 0.8))
    assert r["verdict"].startswith("Saved ")
    assert _row(r)["ok"] is None and "at least 30 % less, so a closure can't be told from a saving" in _row(r)["not_judged"]
    r = mv.savings(mv.fit(BASE, use(BASE, 1.0, 1000)), REPORT, use(REPORT, 0.8, 1000))
    assert r["verdict"].startswith("Saved ")
    assert _row(r)["ok"] is None and _row(r)["not_judged"].startswith("the baseline has no separate weekend level")


def test_marked_closed_the_break_is_left_out_and_the_rest_compared():
    f = mv.fit(BASE, _use(BASE))
    cal = _closed(sorted(BREAK))
    r = mv.savings(f, REPORT, _use(REPORT, BREAK), calendar=cal, context=_context())
    assert r["closed_days_left_out"] == sorted(BREAK) and r["days"] == 16
    assert r["level_runs"] == [] and r["finding"] is False  # the other two weeks are as usual
    assert abs(r["savings_pct"]) < 2
    assert r["verdict"].startswith("No saving shown: ") and "inside the" in r["verdict"]


def test_a_lasting_drop_is_still_a_saving():
    """A retrofit from 9 March: weekdays at 900 from then on, through the days after the report too. It
    doesn't come back inside the window, so it is a saving, not a closure."""
    after = {d: 900.0 for d in CONTEXT if d >= "2026-03-09"}
    f = mv.fit(BASE, _use(BASE))
    r = mv.savings(f, REPORT, _use(REPORT, level=after), context=_context((), after))
    assert r["level_runs"] == [] and r["finding"] is True
    assert r["verdict"].startswith("Saved ")


def test_a_baseline_holding_an_unmarked_closure_says_why_it_is_unreliable():
    """QA: a longer baseline was refused without saying why. Here the baseline holds the February break
    (16-20 Feb, weekdays at 500) unmarked: the model is unreliable and names the week."""
    feb = set(_days("2026-02-16", "2026-02-20"))
    f = mv.fit(BASE, _use(BASE, feb))
    assert f["reliable"] is False
    assert f["level_runs"][0]["from"] == "2026-02-16" and f["level_runs"][0]["to"] == "2026-02-20"
    assert "the 5 weekdays 16 Feb to 20 Feb 2026 used " in f["reason"] and "Mark them in the site calendar" in f["reason"]
    level = next(c for c in f["checks"] if c["check"] == "one load level")
    assert level["ok"] is False
    # marked closed: a day type of its own (five days, at least MIN_CLOSED), and the model is sound again
    g = mv.fit(BASE, _use(BASE, feb), calendar=_closed(sorted(feb)))
    assert g["reliable"] is True and g["closed_days"] == 5 and "closed" in g["best"]["terms"]
    assert g["best"]["coefficients"]["closed"] == pytest.approx(-500, abs=25)
    # and a closed day in the report is then predicted, not left out
    r = mv.savings(g, REPORT, _use(REPORT, BREAK), calendar=_closed(sorted(BREAK)), context=_context())
    assert r["closed_days_left_out"] == [] and r["days"] == 21 and r["level_runs"] == [] and abs(r["savings_pct"]) < 2


def test_too_few_closed_days_are_left_out_of_the_fit_and_a_holiday_is_a_weekend_day():
    two = _days("2026-02-16", "2026-02-17")
    f = mv.fit(BASE, _use(BASE, set(two)), calendar=_closed(two))
    assert f["closed_days_left_out"] == two and f["days"] == len(BASE) - 2 and f["reliable"]
    # Family Day (16 Feb) as a holiday: weekend-type, so a weekday at 400 isn't a surprise
    y = _use(BASE)
    y[BASE.index("2026-02-16")] = 400.0
    h = mv.fit(BASE, y, calendar=_closed(["2026-02-16"], "holiday"))
    assert h["weekend_days"] == 18 + 1 and h["closed_days"] == 0


def test_the_verdict_says_more_when_more_was_used():
    f = mv.fit(BASE, _use(BASE))
    up = {d: 1100.0 for d in CONTEXT if d >= "2026-03-09"}
    r = mv.savings(f, REPORT, _use(REPORT, level=up), context=_context((), up))
    assert r["verdict"].startswith("Used ") and " kWh more than the baseline expects, ± " in r["verdict"]


# ------------------------------------------------------------------ #497: what the reader is asked to mark

def test_a_run_that_used_more_is_not_asked_to_be_marked_closed():
    up = {d: 1218.0 for d in _days("2026-02-09", "2026-02-20")}
    f = mv.fit(BASE, _use(BASE, level=up))
    assert f["reliable"] is False
    assert "the 10 weekdays 9 Feb to 20 Feb 2026 used 1" in f["reason"] and "% more than the model expects" in f["reason"]
    assert "calendar" not in f["reason"] and "holiday" not in f["reason"]
    assert f["reason"].endswith("Find out what used more on them, or choose a baseline without them")
    # one week low and one high: each asked its own question
    both = mv._say_runs([{"from": "2026-02-02", "to": "2026-02-06", "days": 5, "difference_kwh_per_day": -500, "difference_pct": -50.0},
                         {"from": "2026-02-16", "to": "2026-02-20", "days": 5, "difference_kwh_per_day": 300, "difference_pct": 30.0}])
    low, high = both.split(". Also ")
    assert "2 Feb to 6 Feb 2026 used 50 % less" in low and low.endswith("Mark them in the site calendar as closed or holiday")
    assert "16 Feb to 20 Feb 2026 used 30 % more" in high and "calendar" not in high


def test_days_already_in_the_calendar_are_not_asked_for_again():
    """Three weeks shut, the middle one entered: the other two are asked about, by date."""
    shut, entered = set(_days("2026-02-02", "2026-02-20")), _closed(_days("2026-02-09", "2026-02-13"))
    base = _days("2026-01-05", "2026-04-12")
    f = mv.fit(base, _use(base, shut), calendar=entered)
    assert "the 10 weekdays 2 Feb to 6 Feb and 16 Feb to 20 Feb 2026 used " in f["reason"], f["reason"]
    # the same in the question about a closure at the end of the report
    report = _days("2026-03-02", "2026-03-20")
    cal = _closed(["2026-03-16"])
    r = mv.savings(mv.fit(BASE, _use(BASE)), report, _use(report, set(_days("2026-03-11", "2026-03-20"))), calendar=cal)
    assert ": 7 working days (11 Mar to 13 Mar and 17 Mar to 20 Mar 2026) were each" in r["verdict"], r["verdict"]
    assert r["checks"][0]["value"] == "7 (11 Mar to 13 Mar and 17 Mar to 20 Mar 2026)"


def test_a_balance_point_says_f_or_c():
    rng = np.random.default_rng(4)
    for base, unit in ((65.0, "°F"), (18.0, "°C")):
        temp = base - 10 + 25 * rng.random(120)
        y = 1000 + 30 * np.maximum(temp - base, 0) + rng.normal(0, 5, 120)
        days = _days("2026-01-05", "2026-05-04")
        f = mv.fit(days, y, np.maximum(base - temp, 0), np.maximum(temp - base, 0), base=base)
        named = [c["name"] for c in f["candidates"] if c["balance_points"]]
        assert named and all(n.count("°") == n.count(unit) > 0 for n in named), named


# ------------------------------------------------------------------ the calendar's own API

@pytest.fixture
def live(tmp_path):
    import json
    import threading

    import requests  # noqa: F401

    oh = pytest.importorskip("openhay")
    import synthetic_dataset as dataset

    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path, graph_in_memory=True)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    app.accounts.create_user("viewer@example.com", "correct-horse-9", "viewer")
    app.accounts.create_user("operator@example.com", "correct-horse-9", "operator")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    site = app.backend.read_filter('site and dis=="Riverside Hospital"', 1)[0]["id"].id
    yield app, base, site
    srv.shutdown()
    app.close()


def _login(base, who):
    import requests

    t = requests.post(base + "/auth/login", json={"email": who, "password": "correct-horse-9"}).json()["token"]
    return {"Authorization": "Bearer " + t}


def test_calendar_entries_are_checked_added_listed_and_deleted(live):
    import requests

    app, base, site = live
    a, v = _login(base, "admin@example.com"), _login(base, "viewer@example.com")
    e = {"site": site, "from": "2026-03-16", "to": "2026-03-20", "kind": "closed", "label": "March break"}
    assert requests.post(base + "/calendar", headers=v, json=e).status_code == 403
    for bad, says in (({**e, "kind": "shut"}, "kind is closed"), ({**e, "to": "2026-03-01"}, "is before from"),
                      ({**e, "from": "16/03/2026"}, "from is a date, YYYY-MM-DD"), ({**e, "site": "nope"}, "no such site"),
                      ({**e, "from": 20260316}, "from is a date"), ({**e, "label": 5}, "label must be text")):
        r = requests.post(base + "/calendar", headers=a, json=bad)
        assert r.status_code == 400 and says in r.json()["error"], (bad, r.text)
    # an import: a list, all or none
    r = requests.post(base + "/calendar", headers=a, json=[e, {**e, "kind": "nope"}])
    assert r.status_code == 400 and requests.get(base + "/calendar", headers=v).json() == []
    r = requests.post(base + "/calendar", headers=a, json=[e, {"site": site, "from": "2026-02-16", "kind": "holiday",
                                                                "label": "Family Day"}])
    assert r.status_code == 200 and len(r.json()["added"]) == 2
    got = requests.get(base + "/calendar", params={"site": site}, headers=v).json()
    assert [(x["from"], x["to"], x["kind"]) for x in got] == [("2026-02-16", "2026-02-16", "holiday"),
                                                               ("2026-03-16", "2026-03-20", "closed")]
    from baler.single import site_calendar

    days = site_calendar.days(app, site)
    assert sorted(days) == ["2026-02-16", *sorted(BREAK)] and days["2026-03-18"]["kind"] == "closed"
    assert requests.delete(base + f"/calendar/{got[0]['id']}", headers=v).status_code == 403
    assert requests.delete(base + f"/calendar/{got[0]['id']}", headers=a).json() == {"deleted": True}
    assert requests.delete(base + f"/calendar/{got[0]['id']}", headers=a).status_code == 404


def test_occupied_is_false_on_a_closed_day(live):
    """A frame rule `occupied()` on a point with no occupancy sensor, on an AHU whose fan runs throughout (with
    neither, it is unknown: false, rule-engine audit): true throughout, except the site's closed day, 20 Jan
    2026 in New York (05:00 20 Jan to 05:00 21 Jan UTC)."""
    from datetime import datetime, timedelta, timezone

    from baler.single import alarms, site_calendar
    from baler.single import history as hist

    app, _base, site = live
    utc = timezone.utc
    p = "urn:point:haystack/site/s1.ahu1.hcv"
    t0, t1 = datetime(2026, 1, 19, 12, tzinfo=utc), datetime(2026, 1, 21, 12, tzinfo=utc)
    rows, t = [], t0
    while t <= t1:
        rows.append((p, 10.0, t, "%"))
        rows.append(("urn:point:haystack/site/s1.ahu1.sfs", True, t, None))
        t += timedelta(minutes=15)
    with app.pool.connection() as conn:
        hist.write_point_values(conn, rows)
    rule = {"id": "occ", "form": "frame", "filter": 'heat and valve and cmd and dis=="S1.AHU1 Heating Valve"',
            "code": "occupied()", "lookback_min": 60}
    before = alarms.replay(app, rule, t0.timestamp(), t1.timestamp(), step_s=900)
    assert before["ok"], before
    site_calendar.add(app, [{"site": site, "from": "2026-01-20", "kind": "closed", "label": "snow day"}], "t")
    after = alarms.replay(app, rule, t0.timestamp(), t1.timestamp(), step_s=900)
    assert after["ok"], after
    spans = [(round(a), round(b)) for pid, a, b, _ in after["intervals"] if pid.endswith("s1.ahu1.hcv")]
    shut0 = datetime(2026, 1, 20, 5, tzinfo=utc).timestamp()
    shut1 = datetime(2026, 1, 21, 5, tzinfo=utc).timestamp()
    assert len([x for x in before["intervals"] if x[0].endswith("s1.ahu1.hcv")]) == 1
    assert len(spans) == 2, after["intervals"]
    assert spans[0][1] <= shut0 and spans[1][0] >= shut1 - 900 and spans[1][0] <= shut1 + 900, (spans, shut0, shut1)


def test_a_weekday_time_of_use_rate_does_not_apply_on_a_holiday(live):
    """100 kW all day on Monday 16 Feb 2026 (Family Day). A weekdays 08:00-20:00 period at 0.30 against 0.10:
    on an ordinary Monday 12 h x 100 x 0.30 + 12 h x 100 x 0.10 = 480; as a holiday 2,400 x 0.10 = 240."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from baler.single import energy, site_calendar
    from baler.single import history as hist

    app, _base, site = live
    ny = ZoneInfo("America/New_York")
    day = datetime(2026, 2, 16, tzinfo=ny)
    kw = "urn:point:haystack/site/s1.mtr1.kw"
    with app.pool.connection() as conn:
        hist.write_point_values(conn, [(kw, 100.0, day + timedelta(minutes=15 * i), "kW") for i in range(1, 97)])
    energy.save_tariff(app, {"name": "TOU", "currency": "USD", "energy_rate": 0.10, "default": True,
                             "tou": [{"days": "weekdays", "from": "08:00", "to": "20:00", "rate": 0.30}]})

    def cost():
        r = energy.summary(app, sites=[site], start=day.timestamp(), end=(day + timedelta(days=1)).timestamp())
        return r["sites"][0]["cost_energy"]
    assert cost() == pytest.approx(480.0, abs=0.01)
    site_calendar.add(app, [{"site": site, "from": "2026-02-16", "kind": "holiday", "label": "Family Day"}], "t")
    assert cost() == pytest.approx(240.0, abs=0.01)


def test_the_energy_page_keeps_the_calendar(live):
    """tests/e2e/single_ui_calendar.js: add, list and delete as an admin; a viewer reads it only."""
    import os
    import subprocess
    from pathlib import Path

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    _app, base, _site = live
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_calendar.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": "correct-horse-9",
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=180, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 12, r.stdout


def test_a_cold_spell_is_not_two_load_levels():
    """The demo school's clean term baseline (5 Jan to 8 Mar) was refused for "the 10 weekdays 2 Feb to 13 Feb
    used 5 % more": a cold snap a day-type model doesn't capture, beyond its tight band but no closure. A run
    must be at least MIN_LEVEL_PCT (15 %) from the model to count. Here 10 weekdays at 1,050, the wobble
    5 kWh (the school's tight spread), so the run is well past twice the band."""
    spell = {d: 1050.0 for d in _days("2026-02-02", "2026-02-13")}
    f = mv.fit(BASE, _use(BASE, level=spell, wobble=5.0))
    assert f["level_runs"] == [] and f["reliable"], f["reason"]


def test_two_unmarked_closed_days_in_the_baseline_dont_hide_a_break_in_the_report():
    """The demo school's baseline from 1 January holds New Year's two closed weekdays, unmarked (too few to
    be a run): they widen the model's band (CV 9.67 % there) until the March break's 42 % sat inside twice
    it, and "Saved 4,737 ± 4,575" came back. The report's check takes the baseline's median spread too."""
    base = _days("2026-01-01", "2026-03-08")
    ny = {"2026-01-01", "2026-01-02"}
    y = _use(base, ny)
    for d in ny:
        y[base.index(d)] = 100.0  # shut: next to nothing
    f = mv.fit(base, y)
    assert f["reliable"] and f["level_runs"] == []
    r = mv.savings(f, REPORT, _use(REPORT, BREAK), context=_context())
    assert r["finding"] is False and r["level_runs"][0]["from"] == "2026-03-16", r["verdict"]


def test_a_break_is_found_when_the_days_around_it_are_a_little_low():
    """With a tight baseline (wobble 5 kWh), the weekdays before and after the break a little under the
    model (970, 3 %), past its band: they mustn't join the break's run until it touches the window's edge
    and no longer has normal days either side (the demo school's break week read "Saved 4,730" so)."""
    f = mv.fit(BASE, _use(BASE, wobble=5.0))
    low = {d: 970.0 for d in CONTEXT}
    r = mv.savings(f, sorted(BREAK), _use(sorted(BREAK), BREAK, low, 5.0), context=_context(BREAK, low))
    assert r["finding"] is False and [x["from"] for x in r["level_runs"]] == ["2026-03-16"], r["verdict"]


def test_a_report_of_closed_days_only_says_there_is_nothing_to_compare():
    """The demo's break week as the report, marked closed, against a baseline with no closed days: every
    report day left out (it was a 500, formatting a missing uncertainty)."""
    f = mv.fit(BASE, _use(BASE))
    week = sorted(_days("2026-03-16", "2026-03-22"))
    r = mv.savings(f, week, _use(week, BREAK), calendar=_closed(week), context=_context())
    assert r["days"] == 0 and r["finding"] is False and r["closed_days_left_out"] == week
    assert r["verdict"].startswith("No saving shown: every report day is a closed day in the site calendar")


def test_a_report_with_no_readings_says_so_not_that_every_day_is_closed():
    """#631: a report period without a whole day of readings read as "every report day is a closed day"."""
    r = mv.savings(mv.fit(BASE, _use(BASE)), [], [], context=_context())
    assert r["finding"] is False and r["closed_days_left_out"] == []
    assert r["verdict"].startswith("No saving shown: the report period has no whole day of meter readings"), r["verdict"]


def test_who_added_an_entry_is_not_shown_to_a_viewer(live):
    """Review L5: created_by is an email now; a viewer doesn't see it (as /jobs), an operator and an admin do."""
    import requests

    app, base, site = live
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    a = _login(base, "admin@example.com")
    r = requests.post(base + "/calendar", headers=a, json={"site": site, "from": "2026-02-16", "kind": "holiday"})
    assert r.status_code == 200, r.text
    for who, shown in (("viewer@example.com", False), ("op@example.com", True), ("admin@example.com", True)):
        (e,) = requests.get(base + "/calendar", headers=_login(base, who)).json()
        assert ("created_by" in e) is shown, (who, e)
        if shown:
            assert e["created_by"] == "admin@example.com"
