"""#466: a unit is judged only by the rules about its kind of equipment that can run on it now, each unit has one
state, the same word on every page, and apart from its state whether it was fully checked (every check for its
kind ran): the only thing "judged" means in a total.

On the instance that raised it a newly tagged AHU had none of the points the AHU rules read: Tagging said "0 of 15
rules can run", Alarms "not judged", and Today "1 judged, 1 healthy", because a zone temperature rule (a VAV rule
whose filter names no kind) matched its zone sensor. On an established site Today counted units healthy whose
hunting and cycling checks could not judge them ("data too coarse"), which Alarms listed as not judged.

One site, alpha, every case side by side (two checks apply to an AHU here: the heating and cooling valve rule and
the discharge air calc), and one unit on zulu that a viewer limited to alpha can't see:

    zero          only a zone temperature and its setpoint: no AHU check can run (the VAV zone rule matches its
                  sensor and runs: it never makes an AHU judged)
    some          the valves: the valve rule runs, the discharge air calc has no point to look at
    all           every point both read; nothing found
    fault         as all, with a fault open now
    failed        as all; the discharge air calc's run could not check its sensor (#403: a failure)
    off           as all, and the points of a rule a person switched off: named, never counted
    offsib        as all, and a mixed air sensor without the return air the switched-off rule reads beside it
    earlier_some  as some, with a fault earlier (cleared): fault earlier, checked on 1 of 2
    earlier_all   as all, with a fault earlier: fault earlier, fully checked
    earlier_zero  as zero, with a fault earlier found by the zone rule: fault earlier, none of its own checks
    fault_zero    as zero, with a fault now found by the zone rule
    hand_zero     as zero, with a finding a person raised by hand
    hand_some     as some, with a finding a person raised by hand
    earlierstale  as all, a fault earlier, and its discharge air points stopped reporting 6 h ago
    handstale     as all, a finding raised by hand, and its discharge air points stopped reporting
    earlierfail   as failed, with a fault earlier
    handfail      as failed, with a finding raised by hand
    earlierhand   as zero, with a fault earlier found by the zone rule and a finding raised by hand
    faultstale    as fault, and its discharge air points stopped reporting: a fault now, never fully checked
    zz            (zulu) like zero

A unit's state differs from main's only where main said "healthy" (MAIN below); whatever else main said stands,
and nothing a unit has (a reason it can't be judged, a check that could not run, a fault earlier, a finding raised
by hand) is ever left out of what any page says about it.

Every test calls what main has (Today, GET /faults, the dashboard tile, the export rows, Tagging) and fails on main
for what it says."""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_findings import SITE, D, H, _point, _rec, uri, write
from test_single_unit_health import calc_ran

from baler import haystack_api as ha
from baler.single import (
    access,
    calcs,
    dashboards,
    rule_packs,
    tagbase,
    unit_health,
)
from baler.single import findings as fx
from baler.single import findings_morning as fm

ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com", "kind": "user"}
PW = "correct-horse-9"
POINTS = {  # each unit's points: (suffix, unit, markers)
    "zone": [("zt", "°F", ("zone", "air", "temp", "sensor")), ("zsp", "°F", ("zone", "air", "temp", "sp"))],
    "valves": [("hv", "%", ("heat", "valve", "cmd")), ("cv", "%", ("cool", "valve", "cmd"))],
    "dat": [("dat", "°F", ("discharge", "air", "temp", "sensor")), ("datsp", "°F", ("discharge", "air", "temp", "sp"))],
    "mixed": [("mat", "°F", ("mixed", "air", "temp", "sensor")), ("rat", "°F", ("return", "air", "temp", "sensor"))],
    "mat": [("mat", "°F", ("mixed", "air", "temp", "sensor"))],
}
HAS = {"zero": ["zone"], "some": ["valves"], "all": ["valves", "dat"], "fault": ["valves", "dat"],
       "failed": ["valves", "dat"], "off": ["valves", "dat", "mixed"], "offsib": ["valves", "dat", "mat"],
       "earlier_some": ["valves"], "earlier_all": ["valves", "dat"], "earlier_zero": ["zone"],
       "fault_zero": ["zone"], "hand_zero": ["zone"], "hand_some": ["valves"], "earlierstale": ["valves", "dat"],
       "handstale": ["valves", "dat"], "earlierfail": ["valves", "dat"], "handfail": ["valves", "dat"],
       "earlierhand": ["zone"], "faultstale": ["valves", "dat"], "zz": ["zone"]}
STALE = {"earlierstale", "handstale", "faultstale"}  # their discharge air points stopped reporting 6 h ago
FAILED = {"failed", "earlierfail", "handfail"}  # the discharge air calc could not check them (#403)
EARLIER = {"earlier_some": "r-hc", "earlier_all": "r-hc", "earlier_zero": "r-zone", "earlierstale": "r-hc",
           "earlierfail": "r-hc", "earlierhand": "r-zone"}  # a fault earlier, cleared, by that rule
HAND = {"hand_zero", "hand_some", "handstale", "handfail", "earlierhand"}  # a finding raised by hand
# What origin/main (befc0cc) gave each unit of this estate on Today: produced once by running build() and
# fm.morning() with origin/main's src on the path (scripts kept out of the repo); main had no fully_checked
MAIN = {"zero": "healthy", "some": "healthy", "all": "healthy", "fault": "fault", "failed": "not_judged",
        "off": "healthy", "offsib": "healthy", "earlier_some": "fault_earlier", "earlier_all": "fault_earlier",
        "earlier_zero": "fault_earlier", "fault_zero": "fault", "hand_zero": "open_finding",
        "hand_some": "open_finding", "earlierstale": "not_judged", "handstale": "not_judged",
        "earlierfail": "not_judged", "handfail": "not_judged", "earlierhand": "fault_earlier", "faultstale": "fault",
        "zz": "healthy"}
# each unit's one state, and whether it was fully checked
WANT = {"zero": ("not_judged", False), "some": ("partly_checked", False), "all": ("healthy", True),
        "fault": ("fault", True), "failed": ("not_judged", False), "off": ("healthy", True),
        "offsib": ("healthy", True), "earlier_some": ("fault_earlier", False), "earlier_all": ("fault_earlier", True),
        "earlier_zero": ("fault_earlier", False), "fault_zero": ("fault", False),
        "hand_zero": ("open_finding", False), "hand_some": ("open_finding", False),
        "earlierstale": ("not_judged", False), "handstale": ("not_judged", False),
        "earlierfail": ("not_judged", False), "handfail": ("not_judged", False),
        "earlierhand": ("fault_earlier", False), "faultstale": ("fault", False), "zz": ("not_judged", False)}
ALPHA = [e for e in HAS if e != "zz"]
SHORT = {e for e in ALPHA if "dat" not in HAS[e]}  # the units a check is short of points on


def equip(e):
    return f"urn:equip:haystack:site:{'zulu' if e == 'zz' else 'alpha'}.{e}"


def dis(e):
    return f"AHU {e}"


def _loop_rule(conn, rid, key, enabled=1):
    spec = rule_packs.RULES[key]
    conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule, enabled) VALUES (?,?,?,?,0,?,?)",
                 (rid, spec["name"], spec["filter"], spec["code"], key, enabled))


def _alarm(conn, rule, pt, opened, cleared=None):
    conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at, inputs_valid, "
                 "inputs_why) VALUES (?, ?, 'm', 'warning', ?, ?, 1, 'reporting')", (rule, uri(pt), opened, cleared))


def build(root, now):
    """The sites above, every rule's run a minute before `now`, every point reporting. The rules are the packs' own
    (their filter and code), so Tagging's answer for a unit and Today's can be compared rule by rule."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    recs = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus"),
            _rec("zulu", site=True, tz="Toronto", dis="Zulu Campus")]
    for e, groups in HAS.items():
        site = "zulu" if e == "zz" else "alpha"
        recs.append(_rec(f"{site}.{e}", equip=True, ahu=True, siteRef=f"@{site}", dis=dis(e)))
        recs += [_point(f"{site}.{e}.{p}", f"{site}.{e}", site, unit, *markers)
                 for g in groups for p, unit, markers in POINTS[g]]
    a = App(root / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
    with a.pool.connection() as conn:
        _loop_rule(conn, "r-hc", "ahu_heat_cool")      # about AHUs (its pack); reads the cooling valve beside
        _loop_rule(conn, "r-zone", "vav_zone_cold")    # about VAVs (its pack), though its filter names no kind
        _loop_rule(conn, "r-mat", "ahu_mat_bounds", enabled=0)  # about AHUs, switched off by a person
        conn.execute("UPDATE rules SET last_run_at = ?", (now - 60,))
    for e, groups in HAS.items():
        site = "zulu" if e == "zz" else "alpha"
        for g in groups:
            for p, _u, _m in POINTS[g]:
                write(a, f"{site}.{e}.{p}", now - D, now - (6 * H if e in STALE and g == "dat" else 0))
    cids = {}
    for key in ("ahu_dat_sp", "sensor_flat"):  # a calc about AHUs, and the sensor health one (about points)
        spec = rule_packs.RULES[key]
        cids[key] = calcs.save(a, {"name": spec["name"], "shape": "periods", "targets": spec["filter"],
                                   "expr": spec["code"], "form": "frame", "lookback_min": spec["lookback_min"],
                                   "step": spec["step"], "severity": "info", "pack_rule": key}, "admin@example.com")["id"]
    calc_ran(a, cids["sensor_flat"], now - 60)
    # #403: the discharge air calc ran and could not check AHU failed's sensor
    calc_ran(a, cids["ahu_dat_sp"], now - 60, None, rows={uri(f"alpha.{e}.dat"): "MemoryError: chunk" for e in FAILED})
    with a.pool.connection() as conn:
        _alarm(conn, "r-hc", "alpha.fault.hv", now - H)                         # faults now
        _alarm(conn, "r-hc", "alpha.faultstale.hv", now - H)
        for e, rule in EARLIER.items():  # faults earlier, cleared
            _alarm(conn, rule, f"alpha.{e}.{'hv' if rule == 'r-hc' else 'zt'}", now - 5 * H, now - 3 * H)
        _alarm(conn, "r-zone", "alpha.fault_zero.zt", now - H)
    fx.sync(a, now)
    for e in sorted(HAND):
        fx.raise_finding(a, {"equip": equip(e), "title": f"Noisy fan on {e}"},
                         {"who": "admin@example.com", "kind": "user"}, access.scope(a, ADMIN), now)
    a.accounts.create_user("admin@example.com", PW, "admin")
    viewer = a.accounts.create_user("viewer@example.com", PW, "viewer", sites=[SITE["alpha"]])
    return a, {"role": "viewer", "sub": viewer["id"], "email": "viewer@example.com", "kind": "user"}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    now = time.time()
    a, viewer = build(tmp_path_factory.mktemp("u466"), now)
    yield a, viewer, now
    a.close()


@pytest.fixture(scope="module")
def http(site):
    """The app served on a free port, with each person's headers."""
    from baler.single.app import make_server

    a, _v, _now = site
    mp = pytest.MonkeyPatch()
    mp.setattr(a.accounts, "hold", lambda h, email=None: 0)
    srv = make_server(a, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    hdr = {}
    for email in ("admin@example.com", "viewer@example.com"):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": PW}, timeout=30).json()["token"]
        hdr[email.split("@")[0]] = {"Authorization": f"Bearer {tok}"}
    yield base, hdr
    srv.shutdown()
    mp.undo()


def _today(a, claims, now, site=None):
    return fm.morning(a, claims, site, now, record=False)


def _units(a, now, site=SITE["alpha"]):
    return {u["equip"]: u for u in _today(a, ADMIN, now, site)["units"]}


# ------------------------------------------------------------------ the one answer, unit by unit


def test_a_unit_no_check_for_its_kind_can_run_on_is_not_judged_with_the_reason(site):
    a, _v, now = site
    u = _units(a, now)[equip("zero")]
    assert u["state"] == "not_judged" and u.get("fully_checked") is False, u
    assert u["words"].startswith("Not judged: none of its 2 checks can run: "), u["words"]
    assert "insufficient points (cool valve cmd)" in u["words"] and "discharge air temp sensor" in u["words"], u
    assert {x["code"] for x in u["reasons"]} == {"points_missing"}, u["reasons"]
    # the VAV zone rule matched its zone sensor and ran: it is not about an AHU, so it judges nothing here
    assert "Zone too cold" not in u["words"], u["words"]


def test_a_unit_only_some_checks_can_run_on_says_so_and_names_the_rest(site):
    a, _v, now = site
    u = _units(a, now)[equip("some")]
    assert u["state"] == "partly_checked" and u.get("fully_checked") is False, u
    assert u["words"] == ("Healthy on 1 of 2 checks; not checked: AHU discharge air off setpoint: insufficient "
                          "points (discharge air temp sensor, discharge air temp sp)"), u["words"]


def test_each_unit_has_one_state_and_says_what_its_own_checks_could_do(site):
    a, _v, now = site
    us = _units(a, now)
    assert {e: (us[equip(e)]["state"], us[equip(e)].get("fully_checked")) for e in ALPHA} == \
        {e: WANT[e] for e in ALPHA}, {e: us[equip(e)]["words"] for e in ALPHA}
    words = {e: us[equip(e)]["words"] for e in ALPHA}
    assert "target_unchecked" in {x["code"] for x in us[equip("failed")]["reasons"]}, us[equip("failed")]
    # a switched-off rule is named where its target is, never counted; its sibling missing or not
    for e in ("off", "offsib"):
        assert words[e] == "Healthy · not checked by AHU mixed air outside its possible range (switched off)", words
    assert "switched off" not in words["all"], words["all"]
    assert words["earlier_some"].startswith("Fault earlier, not now") and \
        " · checked on 1 of 2 checks; not checked: AHU discharge air off setpoint" in words["earlier_some"], words
    assert "checked on" not in words["earlier_all"] and "can run" not in words["earlier_all"], words
    for e in ("earlier_zero", "fault_zero", "hand_zero"):  # the finding stands; its own checks could not run
        assert " · none of its 2 own checks can run: " in words[e], (e, words[e])
    assert words["hand_some"].startswith("Open finding ") and " · checked on 1 of 2 checks" in words["hand_some"]


def test_a_unit_main_did_not_call_healthy_keeps_mains_state(site):
    """The invariant: a unit's state differs from main's (MAIN) only where main said healthy; there it is healthy,
    partly checked or not judged, by what its checks could do."""
    a, _v, now = site
    us = _units(a, now) | _units(a, now, SITE["zulu"])
    got = {e: us[equip(e)]["state"] for e in HAS}
    assert {e: st for e, st in got.items() if MAIN[e] != "healthy"} == \
        {e: st for e, st in MAIN.items() if st != "healthy"}, got
    assert all(got[e] in ("healthy", "partly_checked", "not_judged") for e in HAS if MAIN[e] == "healthy"), got


# each fact a unit has, which every page that speaks of it must still say (never dropped by its state)
FACTS = {"earlierstale": ("2 of its 4 points not reporting", "fault earlier"),
         "handstale": ("2 of its 4 points not reporting", "raised by hand: F-"),
         "earlierfail": ("out of memory", "fault earlier"),
         "handfail": ("out of memory", "raised by hand: F-"),
         "earlierhand": ("Fault earlier", "raised by hand: F-", "none of its 2 own checks can run"),
         "hand_zero": ("Open finding F-", "none of its 2 own checks can run")}


def test_no_fact_about_a_unit_is_dropped_on_any_page(site, http):
    """A unit not judged (points stopped, a rule failed) with a fault earlier or a finding raised by hand stays not
    judged, as on main, and says all of it; a fault earlier with a finding raised by hand says both; none is fully
    checked; each is listed where main listed it (Can't vouch, the export, the caveat), and GET /faults says what
    Today says."""
    a, _v, now = site
    base, hdr = http
    m = _today(a, ADMIN, now, SITE["alpha"])
    us = {u["equip"]: u for u in m["units"]}
    cant = {u["equip"] for u in m["cant_vouch"]}
    rows = {r["what"]: r for r in fm.not_judged_rows(a, SITE["alpha"], access.scope(a, ADMIN), now)}
    f = requests.get(base + "/faults?range=today", headers=hdr["admin"], timeout=120).json()
    eqs = {access.to_uri(e["equip"]): e for e in f["judgement"]["equips"]}
    for e, facts in FACTS.items():
        u, x = us[equip(e)], eqs[equip(e)]
        assert (u["state"], u.get("fully_checked")) == WANT[e] == (x["state"], x.get("fully_checked")), (e, u, x)
        for said in (u["words"], rows[dis(e)]["reason"], x.get("health_words") or ""):
            assert all(w.lower() in said.lower() for w in facts), (e, facts, said)
        assert (equip(e) in cant) == (WANT[e][0] == "not_judged"), (e, sorted(cant))
        if e in FAILED:  # Today and Alarms name the failure alike
            assert "target_unchecked" in {r["code"] for r in u["reasons"]}, u
            assert any("out of memory" in r["reason"].lower() for r in x["not_judged"]), x
        if e in STALE:
            assert "not_reporting" in {r["code"] for r in u["reasons"]}, u
            assert any("not reporting" in r["reason"] for r in x["not_judged"]), x
    cav = unit_health.caveat(a, [SITE["alpha"]], [], now)
    assert cav["not_judged"] == sum(WANT[e][0] == "not_judged" for e in ALPHA), cav


# ------------------------------------------------------------------ every surface, the same word for each unit


def _surfaces(a, claims, now, base, hdr) -> dict:
    """{surface: {unit URI: (state, fully checked)}} and {surface: {site URI: counts}} for every surface that says
    a unit's state, or counts a site's units."""
    sc = access.scope(a, claims)
    seen = [s["uri"] for s in access.all_sites(a) if not access.limited(sc) or s["uri"] in sc.sites]
    per_unit: dict = {}
    per_site: dict = {}
    for s in seen:
        m = _today(a, claims, now, s)
        for u in m["units"]:
            per_unit.setdefault("today: every unit", {})[u["equip"]] = (u["state"], u.get("fully_checked"))
        hd, t = m["health"], m["totals"]
        per_site.setdefault("today: header", {})[s] = (
            {k: hd.get(k, 0) for k in unit_health.STATES if k not in ("not_reporting",)},
            hd.get("fully_checked"), hd["words"].endswith(f"{hd.get('fully_checked')} of {hd['units']} unit{'s' if hd['units'] != 1 else ''} fully checked"))
        per_site.setdefault("today: totals", {})[s] = (
            {k: t.get(k, 0) for k in unit_health.STATES if k not in ("not_reporting",)}, t.get("fully_checked"), True)
        for r in fm.not_judged_rows(a, s, sc, now):  # the export's "Not judged" sheet: its units' rows
            e = next((u["equip"] for u in m["units"] if u["dis"] == r["what"]), None)
            if e:
                per_unit.setdefault("export rows", {})[e] = (r.get("state"), r.get("fully_checked"))
        cav = unit_health.caveat(a, [s], [], now) or {}  # a dashboard's "not judged" caveat
        per_site.setdefault("dashboard caveat", {})[s] = (
            {"not_judged": cav.get("not_judged", 0), "not_fully_checked": cav.get("not_fully_checked", 0)}, None, True)
        tile = dashboards._faults_tile(a, [ha.uri_to_ref(s)], None, "today")
        units = tile.get("units") or {}
        per_site.setdefault("dashboard faults tile", {})[s] = (
            {k: units.get(k, 0) for k in unit_health.STATES if k not in ("not_reporting",)}, tile.get("fully_checked"),
            # its "Judged, no fault" is Today's healthy count, and its census Today's header, word for word
            tile["judged_clean"] == units.get("healthy", 0) and tile.get("units_words") == hd["words"])
    first = _today(a, claims, now)  # the first screen: the caller's first site
    per_unit["today: first screen"] = {u["equip"]: (u["state"], u.get("fully_checked")) for u in first["units"]}
    who = "admin" if claims is ADMIN else "viewer"
    f = requests.get(base + "/faults?range=today", headers=hdr[who], timeout=120).json()  # Alarms, GET /faults
    per_unit["/faults"] = {access.to_uri(e["equip"]): (e["state"], e.get("fully_checked")) for e in f["judgement"]["equips"]}
    for k, v in f["judgement"]["by_site"].items():
        per_site.setdefault("/faults by site", {})[access.to_uri(k)] = (
            {st: v.get(st, 0) for st in unit_health.STATES if st not in ("not_reporting",)}, v.get("fully_checked"),
            v.get("clean") == v.get("healthy"))
    return per_unit, per_site


def _want_site(units: list[str]) -> dict:
    states = [WANT[e][0] for e in units]
    return {k: states.count(k) for k in unit_health.STATES if k not in ("not_reporting",)}


@pytest.mark.parametrize("who", ["admin", "viewer"])
def test_every_surface_says_the_same_state_and_fully_checked_for_each_unit(site, http, who):
    a, viewer, now = site
    claims = ADMIN if who == "admin" else viewer
    per_unit, per_site = _surfaces(a, claims, now, *http)
    mine = ALPHA if who == "viewer" else list(HAS)
    want = {equip(e): WANT[e] for e in mine}
    for name in ("today: every unit", "/faults"):
        assert per_unit[name] == want, (name, {k: (v, want.get(k)) for k, v in per_unit[name].items() if v != want.get(k)})
    first = per_unit["today: first screen"]
    assert first == {k: v for k, v in want.items() if k in first} and first, first
    if who == "viewer":
        assert set(first) == {equip(e) for e in ALPHA}
    # a row for each unit not fully checked; a fault now whose own words say which of its points stopped is not
    # on the Not judged sheet, as on main (test_single_findings_judgeable pins it)
    listed = per_unit["export rows"]
    assert listed == {k: v for k, v in want.items() if not v[1] and k != equip("faultstale")}, listed
    sites = {SITE["alpha"]: ALPHA} | ({SITE["zulu"]: ["zz"]} if who == "admin" else {})
    for s, units in sites.items():
        counts = _want_site(units)
        full = sum(WANT[e][1] for e in units)
        for name in ("today: header", "today: totals", "dashboard faults tile", "/faults by site"):
            assert per_site[name][s] == (counts, full, True), (name, s, per_site[name][s], counts, full)
        # the caveat: the units not judged, and of the rest those not fully checked (a fault earlier on 1 of 2 too)
        rest = sum(1 for e in units if not WANT[e][1] and WANT[e][0] not in ("not_judged", "not_reporting"))
        assert per_site["dashboard caveat"][s] == ({"not_judged": counts["not_judged"], "not_fully_checked": rest},
                                                   None, True), (s, per_site["dashboard caveat"][s])
    assert set(per_site["/faults by site"]) == set(sites)


def test_todays_header_counts_each_state_and_judged_means_fully_checked(site):
    """The header's parts add up, each unit in one, and "judged" is the fully checked count: a fault earlier
    checked on 1 of 2 is a fault earlier, never judged."""
    a, _v, now = site
    hd = _today(a, ADMIN, now, SITE["alpha"])["health"]
    counts = _want_site(ALPHA)
    full = sum(WANT[e][1] for e in ALPHA)
    assert hd["words"] == (", ".join(f"{counts[k]} {w}" for k, w in fm.HEALTH_PARTS if counts.get(k))
                           + f" · {full} of {len(ALPHA)} units fully checked"), hd["words"]
    assert hd["fully_checked"] == full == 5 and "judged" not in hd, hd


def test_morning_not_judged_by_counts_only_the_units_not_judged(site):
    a, _v, now = site
    m = _today(a, ADMIN, now, SITE["alpha"])
    nj = [u for u in m["units"] if u["state"] in ("not_judged", "not_reporting")]
    assert sum(m["not_judged_by"].values()) >= len(nj) and max(m["not_judged_by"].values()) <= len(nj), m
    assert m["not_judged_by"] == {"points_missing": 1, "target_unchecked": 3, "not_reporting": 2}, m["not_judged_by"]
    # the checks that could not run on units in other states are counted apart
    assert m.get("not_checked_by") == {"points_missing": 7}, m.get("not_checked_by")


def test_tagging_and_today_agree_on_which_checks_have_their_points(site):
    """Tagging's "N of M rules can run" and Today's checks are one answer (rule_packs.can_run): for each unit, the
    installed rules Tagging says can't run for want of points are the ones Today says are not checked for it."""
    a, _v, now = site
    today = _units(a, now)
    markers = {ha.ref_to_uri(r["id"].id): {k for k, v in r.items() if v is oh.MARKER}
               for r in a.backend.read_filter("point and his", None)}
    installed = {"AHU heating and cooling at once", "AHU discharge air off setpoint"}
    for e in ALPHA:
        pts = [markers[p] for p, (q, _s) in fx._point_map(a).items() if q == equip(e)]
        blocked = {b["name"] for b in tagbase.runnable("ahu", pts)["blocked"]} & installed
        u = today[equip(e)]
        assert all(f"{n}:" in u["words"] or f"{n}," in u["words"] for n in blocked), (e, blocked, u["words"])
        assert bool(blocked) == (e in SHORT), (e, blocked)


# ------------------------------------------------------------------ rules a person wrote that name no kind


def test_a_rule_that_names_no_kind_never_makes_a_unit_judged_and_the_words_say_what_to_do(tmp_path):
    """An estate with only a rule a person wrote, about sensors (no kind of equipment): it runs on the AHUs'
    points, and a fault it finds is a fault; an AHU it found nothing on is not judged, and the words say why and
    what to do. On main it read Healthy."""
    from baler.haystack_import import import_records
    from baler.single.app import App

    now = time.time()
    recs = [_rec("alpha", site=True, tz="Toronto", dis="Alpha Campus")]
    for e in ("quiet", "loud"):
        recs.append(_rec(f"alpha.{e}", equip=True, ahu=True, siteRef="@alpha", dis=dis(e)))
        recs += [_point(f"alpha.{e}.{p}", f"alpha.{e}", "alpha", unit, *m) for p, unit, m in POINTS["dat"]]
    a = App(tmp_path / "data", graph_in_memory=True)
    try:
        import_records(a.store, [oh.from_hayson(r) for r in recs], "site")
        with a.pool.connection() as conn:
            conn.execute("INSERT INTO rules (id, name, filter, code, created_at, last_run_at) VALUES "
                         "('r-user', 'My sensor check', 'point and his and sensor', 'his.gt(1000)', 0, ?)", (now - 60,))
            _alarm(conn, "r-user", "alpha.loud.dat", now - H)
        for e in ("quiet", "loud"):
            for p, _u, _m in POINTS["dat"]:
                write(a, f"alpha.{e}.{p}", now - D, now)
        fx.sync(a, now)
        us = {u["dis"]: u for u in _today(a, ADMIN, now, SITE["alpha"])["units"]}
        q = us[dis("quiet")]
        assert q["state"] == "not_judged", q
        assert q["words"] == ("Not judged: no check for this kind of equipment. 1 rule reads its points (My sensor "
                              "check) but does not say what kind of equipment it checks; add the kind to the rule or "
                              "switch on a rule pack"), q["words"]
        assert us[dis("loud")]["state"] == "fault", us[dis("loud")]
        assert not us[dis("loud")].get("fully_checked"), us[dis("loud")]
    finally:
        a.close()


# ------------------------------------------------------------------ every route, by what it says


def _about_zero(d: dict) -> bool:
    names = {equip("zero"), ha.uri_to_ref(equip("zero")), "@" + ha.uri_to_ref(equip("zero")), dis("zero")}
    for k in ("equip", "subject", "dis", "id", "equip_dis", "what", "uri"):
        v = d.get(k)
        v = v.get("val") if isinstance(v, dict) else v
        if isinstance(v, str) and v in names:
            return True
    return False


def _walk(node, path=""):
    if isinstance(node, list):
        for i, x in enumerate(node):
            yield from _walk(x, f"{path}[{i}]")
    elif isinstance(node, dict):
        yield path, node
        for k, v in node.items():
            yield from _walk(v, f"{path}.{k}")


def test_no_route_calls_the_unit_no_check_can_run_on_judged_or_healthy(site, http):
    """Every GET route the app registers, as an admin and as a viewer limited to alpha: a statement about AHU zero
    never says it is healthy, clean or partly checked, and a viewer's answers never name the zulu unit. A surface
    that stated a unit's health without unit_health would say Healthy here (on main, Today does)."""
    from test_single_routes import _examples

    a, _viewer, _now = site
    base, hdr = http
    q = f"?site={quote(SITE['alpha'])}&range=today&state=all&equip={quote(equip('zero'))}"
    bad, seen = [], set()
    for who in ("admin", "viewer"):
        for m, _prefix, _fn, _pats, templates in list(a.routes):
            if m != "GET":
                continue
            for t in templates or (_prefix,):
                for p in _examples(t):
                    if p.startswith(("/auth/", "/static", "/ui/")) or p.endswith((".js", ".css", ".html", ".png")):
                        continue
                    r = requests.get(base + p + q, headers=hdr[who], timeout=120)
                    if r.status_code == 500:
                        bad.append(f"{who} {p}: 500")
                    try:
                        body = json.loads(r.text)
                    except ValueError:
                        continue
                    if who == "viewer" and (equip("zz") in r.text or dis("zz") in r.text):
                        bad.append(f"viewer {p}: names a unit on a site it can't see")
                    for where, d in _walk(body):
                        if not _about_zero(d):
                            continue
                        said = " ".join(str(d.get(k) or "") for k in ("state", "health", "words", "says", "state_word"))
                        if any(k in d for k in ("state", "health", "words", "says")):
                            seen.add(p)
                        if d.get("state") in ("healthy", "clean", "partly_checked") or "Healthy" in said or \
                                d.get("health") in ("healthy", "partly_checked") or d.get("fully_checked"):
                            bad.append(f"{who} {p}{where}: {said[:200]}")
    assert not bad, "\n".join(bad)
    assert {"/morning", "/faults"} <= seen, sorted(seen)
