"""Where a no-interval calc's recompute starts (calc_engine._snap; review of fbe78e4, H3, and its second review).

A calc with no interval whose expression resamples is stamped at each bin's label. A change recomputes from the
start of the bin holding it, and from the period before's last day for a bin that holds that day too (anchored at
its period's end, or labelled at its left edge). It goes no further back: a month started bin ('MS') recomputes its
own month, not the one before. Bins it can't line up with the local day's grid (moved by offset or origin, or a
fixed width that doesn't divide an hour, which a clock change shifts) recompute everything.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("pandas")

from baler.single import calc_engine

TZ = "America/New_York"
Z = ZoneInfo(TZ)


def _ms(*a):
    return int(datetime(*a, tzinfo=Z).timestamp() * 1000)


def _snap(expr, at):
    d = {"expr": expr, "fold": "expr", "shape": "series"}
    reach = calc_engine.derive_reach(expr, None)
    assert not reach["whole"], reach["why"]
    return datetime.fromtimestamp(calc_engine._snap(at, d, TZ, reach) / 1000, Z)


@pytest.mark.parametrize("expr,want", [
    ("result = e.resample('MS').sum()", datetime(2026, 3, 1, tzinfo=Z)),  # its own month only
    ("result = e.resample('YS').sum()", datetime(2026, 1, 1, tzinfo=Z)),
    ("result = e.resample('D').mean()", datetime(2026, 3, 18, tzinfo=Z)),
    ("result = e.resample('M').sum()", datetime(2026, 2, 28, tzinfo=Z)),  # (Feb 28 00:00, Mar 31 00:00]
    ("result = e.resample('Y').sum()", datetime(2025, 12, 31, tzinfo=Z)),
    ("result = e.resample('W', label='left').sum()", datetime(2026, 3, 15, tzinfo=Z)),  # the Sunday before
    ("result = e.resample('15min').mean()", datetime(2026, 3, 18, 13, 0, tzinfo=Z)),
])
def test_a_change_recomputes_from_its_bins_start(expr, want):
    assert _snap(expr, _ms(2026, 3, 18, 13, 7)) == want


@pytest.mark.parametrize("expr", [
    "result = e.resample('1D', offset='6h').mean()",
    "result = e.resample('6h', origin='epoch').mean()",
    "result = e.resample('6h').mean()",  # 6 hours: a clock change moves its bins off local midnight
    "result = e.resample('90min').mean()",
    "result = e.resample('1D', closed=c).mean()",
])
def test_bins_it_cant_line_up_recompute_everything(expr):
    assert calc_engine.derive_reach(expr, None)["whole"], expr
