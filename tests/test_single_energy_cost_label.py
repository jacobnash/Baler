"""#477: a cost's label says what the figure adds up (energy, demand, fixed), taken from the breakdown the figure
was summed from, and the dashboard's energy tile and the Energy page give one figure for one site and period.

The meter of test_single_energy_billing: 100 kW all through February and March 2026 (New York), a 400 kW quarter
hour on 10 February and a 300 kW one on 5 March; 0.10 a kWh, 15 a kW of the month's peak, 80 a month fixed.
February: 67,275 kWh (6,727.50), 6,000 demand, 80 fixed. March (743 hours: the clocks go forward on the 8th):
74,350 kWh (7,435.00), 4,500 demand, 80 fixed. The figures below are worked by hand from that."""

from __future__ import annotations

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

from test_single_energy_billing import FEB, TARIFF, _make

BOTH = "energy, demand and fixed"
# range: (cost, energy, demand, fixed, what the cost includes)
CASES = {
    "week": ("2026-03-09..2026-03-15", 1680.00, 1680.00, None, None,
             "energy only: demand and fixed are billed by calendar month, and no whole month is in this period"),
    "month": ("2026-02", 12807.50, 6727.50, 6000.00, 80.00, BOTH),
    "year": ("2026", 24822.50, 14162.50, 10500.00, 160.00, BOTH),
    # a month and a half: February's demand and fixed are in the figure, March's are not. On main the tile
    # said "energy only" here, over a figure with 6,080 of demand and fixed in it
    "month and a half": ("2026-02-01..2026-03-15", 16402.50, 10322.50, 6000.00, 80.00,
                         ("energy, and demand and fixed for the whole months only (2026-02); demand and fixed for "
                          "2026-03 are not included (billed by calendar month)")),
}


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.single import energy

    a = _make(tmp_path_factory.mktemp("label"), FEB)
    energy.save_tariff(a, {**TARIFF, "id": "bill"})
    yield a
    a.close()


@pytest.mark.parametrize("case", list(CASES))
def test_the_tile_and_the_energy_page_give_one_cost_and_say_what_it_includes(app, case):
    from baler.single import dashboards, energy

    rng, cost, e, d, f, says = CASES[case]
    page = energy.summary(app, rng, [app.site])
    tile = dashboards._energy_tile(app, [app.site], None, rng)
    site = page["sites"][0]
    assert (site["cost"], site["cost_energy"], site["cost_demand"], site["cost_fixed"]) == (cost, e, d, f)
    assert page["totals"]["cost"] == tile["totals"]["cost"] == tile["sites"][0]["cost"] == cost  # to the cent
    assert site["cost_includes"] == page["totals"]["cost_includes"] == tile["totals"]["cost_includes"] == says
    words = dashboards._energy_only(tile)
    assert words == f"(cost includes {says})"
    assert ("energy only" in words) == (d is None)  # never "energy only" over a figure with demand or fixed in it


def test_a_tariff_without_demand_or_fixed_says_so_and_no_cost_says_nothing():
    from baler.single import energy

    month = {"month": "2026-02", "whole": True, "no_data": False, "demand_charge": 0.0, "fixed_charge": 0.0}
    assert energy.cost_includes({"cost": 5.0, "billing": [month]}) == "energy (the tariff has no demand or fixed charge)"
    assert energy.cost_includes({"cost": 5.0, "billing": [{**month, "fixed_charge": 80.0}]}) == "energy and fixed"
    assert energy.cost_includes({"cost": 5.0, "billing": [{**month, "whole": False, "fixed_charge": 80.0}]}) == (
        "energy only: fixed is billed by calendar month, and no whole month is in this period")
    assert energy.cost_includes({"cost": None, "billing": [month]}) is None


def test_the_cost_names_only_the_months_in_it():
    """#477 review L4: whole months apart are named apart, never as one range over a month not in the figure."""
    from baler.single import energy

    m = {"demand_charge": 10.0, "fixed_charge": 5.0, "no_data": False}
    billing = [{**m, "month": "2026-01", "whole": True}, {"month": "2026-02", "whole": False, "no_data": True},
               {**m, "month": "2026-03", "whole": True}, {**m, "month": "2026-04", "whole": True},
               {**m, "month": "2026-05", "whole": False}]
    assert energy.cost_includes({"cost": 1.0, "billing": billing}) == (
        "energy, and demand and fixed for the whole months only (2026-01, 2026-03 to 2026-04); demand and fixed for "
        "2026-05 are not included (billed by calendar month)")
    # December to January runs on into the next year
    billing = [{**m, "month": x, "whole": x != "2027-02"} for x in ("2026-11", "2026-12", "2027-01", "2027-02")]
    assert "(2026-11 to 2027-01); demand and fixed for 2027-02" in energy.cost_includes({"cost": 1.0, "billing": billing})
