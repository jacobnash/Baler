"""BALER_HIDE_TARIFF_RATES=1 hides the tariff rates from everyone but admins, on every surface (review of 65a6f5f,
H1): the rates leaked through /energy (each month's demand and fixed charge), its cost note, the faults' cost
basis ("0.09 USD/kWh") and the dashboard tiles. A non-admin sees costs (totals, per site, per fault) but no
rate, no charge breakdown and no basis text a rate can be worked out from; the reports (printable, emailed,
scheduled) hide them whatever the role, since anyone may read them.

The guard: tariffs with rates no figure would hit by chance, then every GET route a viewer or an operator may
call (from the app's own route table, roles from test_single_routes.ACCESS), and the reports, searched for
those rates. A new route that leaks one fails here."""

from __future__ import annotations

import re

import pytest

requests = pytest.importorskip("requests")

from test_single_energy import END, MID, _rng, live  # noqa: F401
from test_single_routes import ACCESS, RANK, _examples

RATES = {"energy_rate": 0.123457, "demand_rate": 9.87654, "fixed_monthly": 43.2109, "gas_rate": 0.0314159}
TOU = 0.271828
TARIFF = {"name": "Landlord's", "currency": "USD", **RATES, "default": True,
          "tou": [{"days": "weekdays", "from": "14:00", "to": "19:00", "rate": TOU}]}
# each rate as written, and its 2-decimal form where no other figure here is likely to have it
SECRETS = [*(str(v) for v in (*RATES.values(), TOU)), "43.21", "9.88", "USD/kWh",
           f"{RATES['energy_rate']:.4g}"]  # (merge into sn-audit) the rate as a fault's cost basis shows it: 0.1235
CHARGES = ("cost_energy", "cost_demand", "cost_fixed", "demand_charge", "fixed_charge", "energy_rate",
           "demand_rate", "fixed_monthly", "gas_rate")
H = 3600.0


def _leaks(text: str) -> list[str]:
    found = [s for s in SECRETS if re.search(rf"(?<![\d.]){re.escape(s)}(?!\d)", text)]
    # a charge breakdown by name, with a figure: "cost_demand": 12.3
    found += [k for k in CHARGES if re.search(rf'"{k}":\s*-?\d', text)]
    return found


@pytest.fixture(scope="module")
def world(live):  # noqa: F811
    """The energy fixture, plus an operator, the tariff, a fault a pack's cost model prices at the tariff's
    rate, a dashboard with an energy, a faults and a KPI tile, and a calc."""
    app, base, hdr, s1 = live
    app.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    adm = hdr()
    assert requests.post(base + "/energy/tariffs", headers=adm, json=TARIFF).status_code == 200
    r = requests.post(base + "/rules", headers=adm, json={"name": "Fan on all day", "filter": "point",
                                                          "code": "latest > 1e9", "severity": "warning"})
    assert r.status_code == 200, r.text
    rid = r.json()["id"]
    # Merge into sn-audit: a fault's electricity is priced at the rate in force each quarter hour (review M8: the
    # tariff's time-of-use periods), so a fault overlapping the weekday 14:00-19:00 period showed their mean, not
    # energy_rate, depending on the clock. The fault is 00:00-10:00 site time on the last day that has ended by
    # then: outside every period, priced at energy_rate, a rate this guard looks for.
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    local = datetime.now(ZoneInfo("America/New_York"))
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if local - day < timedelta(hours=11):
        day -= timedelta(days=1)
    t_open = day.timestamp()
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET pack_rule = 'ahu_fan_24h', cost_per_hour = NULL WHERE id = ?", (rid,))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                     "VALUES (?,?,?,?,?,?)", (rid, "urn:point:haystack/site/s1.ahu1.dat", "fan", "warning",
                                              t_open, t_open + 10 * H))
    rng = _rng(MID, END)
    assert requests.post(base + "/script/run", headers=adm, json={"code": (
        "idx = pd.date_range(end=pd.Timestamp.now(tz='UTC').floor('D'), periods=3, freq='D')\n"
        "for _, s in read_all('site').iterrows():\n"
        "    kpi('Rates kWh', pd.Series([5.0] * 3, index=idx), site=s, unit='kWh')\n")}).json()["ok"]
    d = requests.post(base + "/dashboards", headers=adm, json={"name": "Rates", "range": rng, "tiles": [
        {"type": "energy", "title": "Energy"}, {"type": "faults", "title": "Faults"},
        {"type": "kpi", "title": "KPI", "name": "Rates kWh"}]})
    assert d.status_code == 200, d.text
    f = requests.get(base + "/faults", headers=adm, params={"range": "pastWeek"}).json()
    shown = f"{RATES['energy_rate']:.4g} USD/kWh"  # sn-audit's basis: the rate to 4 figures (fault_cost)
    assert any(shown in (x.get("cost_basis") or "") for x in f["rows"]), f["rows"]  # the fixture prices
    e = requests.get(base + "/energy", headers=adm, params={"range": rng}).json()
    assert any(m.get("fixed_charge") == 43.21 for r in e["sites"] for m in r["billing"]), e["sites"]
    return app, base, hdr, s1, d.json()["id"], rng


def _get_routes(app):
    """Every GET route this app serves, as (template, least role), each template once."""
    have = {(m, t) for m, prefix, _fn, _p, templates in app.routes for t in (templates or (prefix,))}
    missing = sorted(k for k in have if k not in ACCESS)
    assert not missing, f"add these to test_single_routes.ACCESS with their least role: {missing}"
    return sorted((t, ACCESS[(m, t)]) for m, t in have if m == "GET")


def test_hidden_rates_reach_no_non_admin_on_any_route_or_report(world, monkeypatch):
    app, base, hdr, s1, did, rng = world
    monkeypatch.setenv("BALER_HIDE_TARIFF_RATES", "1")
    calc = (requests.get(base + "/calcs", headers=hdr()).json() or [{}])
    n = str((calc[0] if isinstance(calc, list) and calc else {}).get("id") or 2)
    query = {"range": rng, "site": s1, "sites": s1, "kpi": "Rates kWh", "baseline": _rng(MID - (END - MID), MID),
             "point": "s1.ahu1.dat", "id": "urn:point:haystack/site/s1.ahu1.dat"}
    leaks, seen = [], 0
    who = {"viewer": hdr("viewer@example.com"), "operator": hdr("op@example.com")}
    for template, least in _get_routes(app):
        if least not in ("public", "viewer", "operator"):
            continue
        for path in _examples(template.replace("{id}", did if template.startswith("/dashboards") else "{id}")
                              .replace("{n}", n)):
            for role, h in who.items():
                if least != "public" and RANK[role] < RANK[least]:
                    continue
                r = requests.get(base + path, headers=h, params=query, timeout=120)
                seen += r.status_code == 200
                bad = _leaks(r.text)
                if bad:
                    leaks.append(f"GET {path} as {role}: {bad}")
    # the reports: the printable page (as an admin too: it is passed on), and the emailed text and HTML
    for role, h in (("admin", hdr()), *who.items()):
        r = requests.get(base + f"/dashboards/{did}/report", headers=h, timeout=120)
        assert r.status_code == 200
        if _leaks(r.text):
            leaks.append(f"report as {role}: {_leaks(r.text)}")
    from baler import mailer
    from baler.single import dashboards

    sent = []
    monkeypatch.setattr(mailer, "send", lambda to, subject, body, html=None: sent.append(subject + body + (html or "")))
    dashboards.send_report(app, {**dashboards.get(app, did), "report_to": "anyone@example.com"})
    assert sent and not _leaks(sent[0]), _leaks(sent[0])
    assert seen > 40, seen  # the walk reached the routes, not a wall of 400s
    assert not leaks, "\n".join(leaks)


def test_a_non_admin_still_sees_the_costs_and_an_admin_sees_everything(world, monkeypatch):
    _app, base, hdr, _s1, did, rng = world
    monkeypatch.setenv("BALER_HIDE_TARIFF_RATES", "1")
    adm = requests.get(base + "/energy", headers=hdr(), params={"range": rng}).json()
    v = requests.get(base + "/energy", headers=hdr("viewer@example.com"), params={"range": rng}).json()
    assert [r["cost"] for r in v["sites"]] == [r["cost"] for r in adm["sites"]] and v["totals"]["cost"] is not None
    assert v["totals"]["rates_hidden"] and v["totals"]["cost_note"] == "rates are hidden on this installation"
    assert "fixed for the month" in adm["totals"]["cost_note"] and not adm["totals"].get("rates_hidden")
    fv = requests.get(base + "/faults", headers=hdr("op@example.com"), params={"range": "pastWeek"}).json()
    fa = requests.get(base + "/faults", headers=hdr(), params={"range": "pastWeek"}).json()
    assert [x["cost"] for x in fv["rows"]] == [x["cost"] for x in fa["rows"]]
    # (#476: the fixture's fan fault has no occupancy data, so a cost range: its basis is hidden the same)
    assert {x["cost_basis"] for x in fv["rows"] if x["cost"] is not None or x.get("cost_range")} == {
        "rates are hidden on this installation"}
    tile = requests.get(base + f"/dashboards/{did}/data", headers=hdr()).json()["tiles"][0]["data"]
    assert "fixed for the month" in tile["totals"]["cost_note"]  # the admin's own screen: everything
    monkeypatch.delenv("BALER_HIDE_TARIFF_RATES")
    v = requests.get(base + "/energy", headers=hdr("viewer@example.com"), params={"range": rng}).json()
    assert "fixed for the month" in v["totals"]["cost_note"]  # off: every role sees them, read-only


def test_the_setting_says_a_flat_rate_can_be_worked_out_from_a_total():
    """Ruling on the review fix: totals stay visible with the rates hidden, and the setting says what that leaves:
    on a flat tariff, cost / kWh is the rate."""
    from baler.single import energy

    for doc in (energy.__doc__, energy.rates_hidden.__doc__):
        assert "On a flat tariff a rate can still be worked out from a total" in " ".join(doc.split())


def test_the_deployment_docs_say_hiding_rates_leaves_the_totals():
    """Review ruling: the docs where the setting is described say plainly that it does not hide cost totals, that a
    flat rate follows from a total and its kWh, and that a truly confidential rate needs the totals kept away too.
    The UI note a non-admin sees says the same, so neither promises more than the setting does."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    doc = " ".join((root / "docs-site/pages/single-node-sign-in.mdx").read_text().split())
    assert "BALER_HIDE_TARIFF_RATES=1" in doc
    assert "This setting does not hide cost totals." in doc
    assert "On a flat tariff the rate can be worked out from those two figures: the cost divided by the kWh." in doc
    assert "hiding the rates is not enough: the roles that must not learn it must not see cost totals either" in doc
    js = (root / "src/baler/single/static/app.js").read_text()
    assert "Costs still show, so on a flat tariff a rate can be worked out from a cost and its kWh." in js
