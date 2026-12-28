"""#476: a fault of a unit running when it should be off (the AHU and RTU "fan running around the clock" models) is
priced only for its hours outside the unit's schedule as Baler knows it (its occupancy sensor, the site calendar's
closed days and holidays); with no schedule known the cost is a range, never one figure. A seasonal part (the tenth
of the cooling) counts only for the share of those hours the unit's own cooling command shows it on, and is left out,
said, with no such signal. A yearly figure is given only from at least 28 days the site calendar has open: never one
week times 365. The finding says when the calendar has its period closed, and its assumptions show the hours priced
with arithmetic that gives the figure."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    NOW,
    RECS,
    SITE,
    D,
    H,
    _point,
    _rec,
    rules_ran,
    uri,
    write,
)

oh = pytest.importorskip("openhay")

from baler import haystack_api as ha
from baler.single import energy, faults, site_calendar
from baler.single import findings as fx

T0 = datetime(2026, 12, 14, 5, 0, tzinfo=timezone.utc).timestamp()  # Monday 00:00 in Toronto
WEEK = 7 * D
EQ2 = "urn:equip:haystack:site:alpha.ahu2"
ZEQ = "urn:equip:haystack:site:zulu.ahu1"
EXTRA = [
    _point("alpha.ahu2.fan", "alpha.ahu2", "alpha", None, "discharge", "air", "fan", "run", "sensor", dis="AHU-2 fan"),
    _point("alpha.ahu2.occ", "alpha.ahu2", "alpha", None, "occupied", "sensor", dis="AHU-2 occupied"),
    _point("alpha.ahu2.ccmd", "alpha.ahu2", "alpha", "%", "cool", "valve", "cmd", dis="AHU-2 cooling valve"),
    _point("zulu.ahu1.fan", "zulu.ahu1", "zulu", None, "discharge", "air", "fan", "run", "sensor", dis="Zulu fan"),
]


def occupied(t: float) -> float:
    """Weekdays 06:00 to 19:00 in Toronto (UTC-5 in December)."""
    lt = datetime.fromtimestamp(t - 5 * H, timezone.utc)
    return 1.0 if lt.weekday() < 5 and 6 <= lt.hour < 19 else 0.0


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS + EXTRA], "site")
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES ('r-fan', "
                     "'AHU fan running around the clock', 'discharge and air and fan and run and sensor', "
                     "'held(his.astype(float).eq(1), 1440)', 0, 'ahu_fan_24h')")
    rules_ran(a)
    energy.save_tariff(a, {"name": "Flat", "energy_rate": 0.10, "currency": "USD", "default": True})
    yield a
    a.close()


def fault(app, point, a, b):
    """A fan fault from a to b, found an hour in (its finding made then), cleared at b."""
    with app.pool.connection() as conn:
        aid = conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                           "('r-fan', ?, 'm', 'warning', ?, 1) RETURNING id", (uri(point), a)).fetchone()[0]
    fx.sync(app, a + H)
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (b, aid))
    fx.sync(app, NOW)


def finding(app, subject):
    from baler.scope import EVERYTHING

    [f] = [x for x in fx.listing(app, EVERYTHING, state="all", now=NOW) if x["subject"] == subject]
    return f


def test_a_fan_on_all_week_is_priced_only_outside_its_schedule_without_cooling_in_december(app):
    write(app, "alpha.ahu2.occ", T0 - 2 * D, T0 + WEEK + D, step=3600, value=occupied)
    write(app, "alpha.ahu2.ccmd", T0 - 2 * D, T0 + WEEK + D, step=3600, value=lambda t: 0.0)  # no cooling: December
    site_calendar.add(app, [{"site": ha.uri_to_ref(SITE["alpha"]), "from": "2026-12-18", "kind": "closed",
                             "label": "Winter closure"}], "test")
    fault(app, "alpha.ahu2.fan", T0, T0 + WEEK)
    c = finding(app, EQ2)["cost"]
    # 168 h in fault; 65 h occupied on the weekdays, 13 of them on the closed Friday: 116 h outside the schedule.
    # The whole fan (30 kW, the stated default) at 0.10 USD/kWh: 3.00 an hour; the tenth of the cooling on 0% of them
    assert c["costed"] and c["hours"] == 168.0 and c["hours_priced"] == 116.0, c
    assert c["exact_per_hour"] == pytest.approx(3.0)
    assert c["cost"] == 348.0, c
    # the cooling part is priced over the hours its command reads on: none, every priced hour with a reading
    assert "while its cooling command reads on" in c["basis"] and not c["estimated"], c["basis"]
    # the arithmetic shown gives the figure, part by part
    assert "116.000 h priced, of 168.000 h in fault" in c["formula"] and "52.000 h inside the unit's schedule" in c["formula"]
    assert "fan 116.000 h x 3.0000 USD/h = 348.00 USD" in c["formula"], c["formula"]
    assert "cooling (while its command reads on) 0.000 h = 0.00 USD; together 348.00 USD" in c["formula"]
    # a closed day is priced in full whatever the sensor reads, and said (review L1)
    assert "priced in full whatever the sensor reads" in c["schedule"], c["schedule"]
    assert round(c["hours_priced"] * c["exact_per_hour"], 2) == c["cost"]
    # one week, one of its days closed: no yearly figure, the cost so far with its period
    assert c["per_year"] is None and c["year_words"].startswith("no yearly figure: 6.0 days"), c["year_words"]
    assert "the cost so far is 348.00 USD from 2026-12-14 00:00" in c["year_words"]
    # the site calendar has a day of it closed: said
    assert "2026-12-18 (closed: Winter closure)" in c["calendar"], c
    # fault history and the dashboard count the same hours
    [row] = [r for r in faults.history(app, "2026-12-13..2026-12-22")["rows"] if r["equip"] == EQ2]
    assert row["cost"] == 348.0 and row["hours_priced"] == 116.0 and row["hours_in_schedule"] == 52.0


def test_with_no_schedule_known_the_cost_is_a_range_and_a_seasonal_part_with_no_signal_is_left_out(app):
    fault(app, "zulu.ahu1.fan", T0, T0 + WEEK)
    c = finding(app, ZEQ)["cost"]
    assert not c["costed"] and c.get("per_day") is None, c
    # nothing marked closed: the lowest is none of it; the highest every hour, the fan alone (no cooling signal)
    assert c["range"] == [0.0, 504.0] and c["hours_unknown"] == 168.0, c
    # more than half its hours have no occupancy data: said first
    assert c["why"].startswith("168.000 of 168.000 h have no occupancy data"), c["why"]
    assert "between 0.00 and 504.00 USD: 168.000 h with no occupancy data" in c["why"]
    assert "Baler has no default occupied hours" in c["why"]
    assert c["why"].endswith("; cooling left out for 168.000 h: no cooling command reading then (a seasonal part is "
                             "priced only while its command reads on)"), c["why"]
    [row] = [r for r in faults.history(app, "2026-12-13..2026-12-22")["rows"] if r["equip"] == ZEQ]
    assert row["cost"] is None and row["cost_range"] == [0.0, 504.0]
    assert row["season_left"] == [("cooling left out for 168.000 h: no cooling command reading then (a seasonal "
                                   "part is priced only while its command reads on)")], row


def test_a_yearly_figure_only_from_28_days_or_more_not_closed(app):
    a = NOW - 40 * D
    write(app, "alpha.ahu2.occ", a - 2 * D, NOW, step=3600, value=occupied)
    write(app, "alpha.ahu2.ccmd", a - 2 * D, NOW, step=3600, value=lambda t: 0.0)
    fault(app, "alpha.ahu2.fan", a, NOW - D)
    c = finding(app, EQ2)["cost"]
    # the year from the cost over the fault's own days (the per-day chip is the past week's, review H4)
    assert c["costed"] and c["per_year"] == pytest.approx(c["cost"] / c["days"] * 365, abs=0.5), c
    assert c["year_words"].endswith("a year, from 39 days the site calendar has open"), c["year_words"]
