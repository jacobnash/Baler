"""Snoozing a finding (#401): the dialog is a date picker with quick choices, in the site's days; a day that has
come is refused in words that say so."""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from test_single_findings import EQ, NOW, OPERATOR, PW, _everything, alarm, app, only  # noqa: F401 - fixtures
from test_single_findings_operator import live  # noqa: F401 - fixture

from baler.single import findings as fx


def test_a_day_that_has_come_is_refused_in_plain_words(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * 3600)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    today = datetime.fromtimestamp(NOW, ZoneInfo(f["tz"])).date()
    with pytest.raises(fx.FindingError, match="^that date has already come: a snooze ends on a later day$"):
        fx.act(app, f["id"], "snooze", {"until": today.isoformat()}, OPERATOR, now=NOW)
    fx.act(app, f["id"], "snooze", {"until": (today + timedelta(days=1)).isoformat()}, OPERATOR, now=NOW)
    assert only(app, subject=EQ["alpha.ahu1"])["snoozed"]


def test_snooze_to_monday_in_two_clicks_in_a_browser(live):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_findings_snooze.js"""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    app, base, _ = live  # noqa: F811 - fixtures
    f = next(f for f in fx.listing(app, _everything(), state="all", now=time.time()) if f["subject"] == EQ["zulu.ahu1"])
    site = datetime.now(ZoneInfo(f["tz"]))
    # a browser zone where it is another day than at the site: 14 h ahead of UTC, or 11 h behind
    browser = "Pacific/Kiritimati" if datetime.now(ZoneInfo("Pacific/Kiritimati")).date() != site.date() else "Pacific/Pago_Pago"
    assert datetime.now(ZoneInfo(browser)).date() != site.date()
    day = lambda n: (site.date() + timedelta(days=n)).isoformat()
    monday = day((7 - site.weekday()) % 7 or 7)
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_findings_snooze.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "FID": str(f["id"]), "TZ": browser,
                                                   "TOMORROW": day(1), "MONDAY": monday, "WEEK": day(7),
                                                   "SHOTS": os.environ.get("BALER_UI_SHOTS", "")},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 5, r.stdout
    until = next(x for x in fx.listing(app, _everything(), state="all", now=time.time()) if x["id"] == f["id"])["snooze_until"]
    assert datetime.fromtimestamp(until, ZoneInfo(f["tz"])).isoformat()[:16] == monday + "T00:00"
