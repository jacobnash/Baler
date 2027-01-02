"""A finding says which part is at fault (#481), its advice fits the kind of unit (#480), the export gives its
limits and delays (#507), the repair link says how long the check takes and what it sees so far (#530), and each
rule counts its findings by how they ended (#534)."""

from __future__ import annotations

import re

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    D,
    H,
    _everything,
    alarm,
    app,
    only,
    served,
    uri,
)

from baler.single import findings as fx
from baler.single import findings_chart
from baler.single import findings_export as fe
from baler.single import findings_handoff as fh

ADMIN = {"sub": "admin@example.com", "role": "admin", "kind": "user"}


def _raised(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW - 3 * H)
    return only(app, subject=EQ["alpha.ahu1"])


# ------------------------------------------------------------------ #481 the point at fault, by name

def test_a_finding_names_its_flagged_point_on_its_page_link_email_export_and_chart(app):  # noqa: F811 - fixtures
    f = _raised(app)
    assert f["at_fault"] == "AHU-1 heating valve"  # the list's record (prefetched)
    full = fx.public(app, fx.load(app, f["id"]), None, NOW, full=True)
    assert full["at_fault"] == "AHU-1 heating valve"
    page = fh.page(app, {"name": "Pat", "expires_at": NOW + D}, full, "t")
    assert "<b>At fault:</b> AHU-1 heating valve" in page
    assert "AHU-1 heating valve (flagged)" in page  # the chart's own line, the same name
    assert "At fault: AHU-1 heating valve" in fh.text(app, fx.load(app, f["id"]), "https://b/f/t", "x", NOW + D, NOW)
    row = next(r for r in fe.model(app, ADMIN, None, "all", NOW)["rows"] if r["full"]["id"] == f["id"])
    assert row["cells"][fe._COL["Point at fault"]] == "AHU-1 heating valve"
    flagged = [s for s in full["snapshots"][0]["series"] if s["role"] == "flagged"]
    assert [s["dis"] for s in flagged] == ["AHU-1 heating valve"]
    assert any(line.endswith("AHU-1 heating valve (flagged), %") or "AHU-1 heating valve (flagged)" in line
               for line in findings_chart.legend(full["snapshots"][0]))


def test_a_finding_raised_by_hand_on_a_unit_names_the_unit_and_invents_no_point(app):  # noqa: F811 - fixtures
    f, _ = fx.raise_finding(app, {"equip": EQ["alpha.ahu1"], "title": "Belt squeal"}, OPERATOR, _everything(), NOW)
    said = fx.public(app, f, None, NOW)["at_fault"]
    assert said == "AHU-1 as a whole (no single point)"
    for name in ("DAT", "valve"):
        assert name not in said


def test_a_point_no_longer_in_the_model_is_named_from_its_evidence_never_by_its_id(app):  # noqa: F811 - fixtures
    f = _raised(app)
    from baler import record_edit

    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    assert fx.at_fault(app, fx.load(app, f["id"])) == "AHU-1 heating valve"  # its creation snapshot's name


def test_a_point_named_as_the_end_of_its_id_is_named_so_not_said_to_have_no_name(app):  # noqa: F811 - fixtures
    """#632: a name equal to the last part of the point's id read "a point with no name"."""
    from baler import record_edit

    f = _raised(app)
    record_edit.apply_edit(app.store, uri("alpha.ahu1.hv"), {"id": uri("alpha.ahu1.hv"), "set": {"dis": "alpha.ahu1.hv"}})
    assert fx.at_fault(app, fx.load(app, f["id"])) == "alpha.ahu1.hv"


# ------------------------------------------------------------------ #480 advice that fits the kind of unit

# the points a unit of each kind can have (its markers), and the parts it can have that advice may name
KIND_POINTS = {
    "ahu": ["discharge air temp sensor", "discharge air temp sp", "discharge air pressure sensor",
            "discharge air pressure sp", "heat valve cmd", "cool valve cmd", "outside air damper cmd",
            "mixed air temp sensor", "return air temp sensor", "return air humidity sensor", "outside air temp sensor",
            "discharge air fan run sensor", "discharge air fan run cmd", "filter pressure sensor", "fan speed cmd",
            "zone air temp sensor", "zone air temp sp"],
    "vav": ["zone air temp sensor", "zone air temp sp", "discharge air flow sensor", "discharge air flow sp",
            "damper cmd", "reheat valve cmd", "occupied sensor", "discharge air temp sensor"],
    "rtu": ["zone air temp sensor", "zone air temp sp", "discharge air temp sensor", "discharge air temp sp",
            "fan run sensor", "heat cmd", "cool cmd", "compressor run sensor", "outside air damper cmd",
            "return air temp sensor", "return air humidity sensor", "filter pressure sensor", "elec power sensor"],
    "heatPump": ["zone air temp sensor", "zone air temp sp", "discharge air temp sensor", "discharge air temp sp",
                 "fan run sensor", "heat cmd", "cool cmd", "compressor run sensor", "aux heat cmd",
                 "filter pressure sensor"],
    "fcu": ["zone air temp sensor", "zone air temp sp", "fan run sensor", "cool valve cmd", "heat valve cmd"],
    "chiller": ["leaving chilled water temp sensor", "leaving chilled water temp sp", "entering chilled water temp sensor",
                "entering condenser water temp sensor", "run sensor", "enable cmd", "compressor run sensor",
                "elec power sensor"],
    "boiler": ["leaving hot water temp sensor", "leaving hot water temp sp", "entering hot water temp sensor",
               "fire sensor", "run sensor", "elec power sensor"],
    "pump": ["run sensor", "elec power sensor"],
    "meter": ["elec power sensor", "elec pf sensor", "elec volt sensor", "elec energy sensor"],
}
# a part advice may name, and the words that name it
PART_WORDS = {"box": r"\bbox\b", "reheat": r"\breheat\b", "air handler": r"\bair handler\b",
              "compressor": r"\bcompressors?\b", "refrigerant": r"\brefrigerant\b", "chiller": r"\bchillers?\b",
              "boiler": r"\bboilers?\b", "cooling tower": r"\btowers?\b", "economizer": r"\beconomizer\b",
              "outside air damper": r"\boutside air damper\b", "humidifier": r"\bhumidifier\b",
              "auxiliary heat": r"\bauxiliary heat\b", "defrost": r"\bdefrost\b", "filter": r"\bfilters?\b",
              "fire or smoke damper": r"\bfire or smoke damper\b", "duct static": r"\bduct static\b",
              "capacitor": r"\bcapacitor", "coil": r"\bcoils?\b", "starter or drive": r"\bstarter\b|\bdrive\b"}
PARTS = {
    "ahu": {"filter", "outside air damper", "economizer", "humidifier", "coil", "duct static", "fire or smoke damper",
            "reheat", "starter or drive"},
    "vav": {"box", "reheat", "air handler"},
    "rtu": {"compressor", "refrigerant", "economizer", "outside air damper", "filter", "coil", "starter or drive"},
    "heatPump": {"compressor", "refrigerant", "auxiliary heat", "defrost", "filter", "coil", "starter or drive"},
    "fcu": {"filter", "coil"},
    "chiller": {"chiller", "compressor", "refrigerant", "cooling tower", "coil"},  # its loop's coils: chw_low_dt
    "boiler": {"boiler", "coil"},
    "pump": set(),
    "meter": {"capacitor"},
}


def _matches():
    """(rule key, kind) for every shipped rule and each kind of unit with a point its filter matches."""
    import re

    from baler.single import rule_packs, tagbase

    for key, r in rule_packs.RULES.items():
        named = set(re.findall(r"equipRef->(\w+)", r["filter"]))
        flt = rule_packs.point_filter(r["filter"])
        for kind, points in KIND_POINTS.items():
            if named and kind not in named:
                continue
            if any(tagbase.matches(set(p.split()) | {"point", "his"}, flt) for p in points):
                yield key, kind


def test_every_shipped_rules_advice_names_only_parts_its_kind_of_unit_can_have():
    import re

    pairs = list(_matches())
    assert ("vav_zone_sp", "rtu") in pairs and ("vav_zone_sp", "vav") in pairs  # the zone rules match any unit
    from baler.single import rule_packs

    assert {k for k, _ in pairs} == set(rule_packs.RULES), set(rule_packs.RULES) - {k for k, _ in pairs}
    wrong = []
    for key, kind in pairs:
        said = fx.action_for(key, {kind: True})
        if said is None:  # Sensor not reporting: a data item, its own words (findings._not_reporting)
            assert key == "sensor_stale", key
            continue
        named = {p for p, w in PART_WORDS.items() if re.search(w, said, re.IGNORECASE)}
        if named - PARTS[kind]:
            wrong.append((key, kind, sorted(named - PARTS[kind]), said))
    assert not wrong, wrong


def test_a_rooftop_units_zone_finding_gets_rooftop_advice_and_a_vav_box_keeps_its_own(app):  # noqa: F811 - fixtures
    from baler.single import rule_packs

    rtu = fx.action_for("vav_zone_sp", {"rtu": True, "ahu": True, "equip": True})
    assert "box" not in rtu and "reheat" not in rtu and "zone sensor" in rtu
    assert "box airflow" in fx.action_for("vav_zone_sp", {"vav": True, "equip": True})
    assert fx.action_for("ahu_dat_sp", {"rtu": True}) == fx.ACTIONS["ahu_dat_sp"]  # one text where none differs
    assert fx.action_for("my_rule", {"rtu": True}) is None  # a rule a person wrote: none until one is typed
    assert set(rule_packs.RULES) - set(fx.ACTIONS) == {"sensor_stale"}


def test_a_zone_finding_raised_on_a_unit_that_is_not_a_box_is_given_that_units_advice(app):  # noqa: F811 - fixtures
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at, pack_rule) VALUES "
                     "('r-zone', 'Zone off setpoint', 'discharge and air and temp and sensor', 'held(his.gt(3), 60)', 0, "
                     "'vav_zone_sp')")
    from test_single_findings import rules_ran

    rules_ran(app)
    alarm(app, "r-zone", "alpha.ahu1.dat", NOW - 5 * H)
    fx.sync(app, NOW - 3 * H)
    f = next(f for f in fx.listing(app, _everything(), state="all", now=NOW) if f["rule_id"] == "r-zone")
    assert f["action"] == fx.ACTIONS["vav_zone_sp"][""]
    assert "box" not in f["action"] and "reheat" not in f["action"]


# ------------------------------------------------------------------ #507 the export's limits and delays

def _shipped(app, key="ahu_heat_cool"):  # noqa: F811 - fixtures
    """The fixture's rule as its pack ships it: its code and description."""
    from baler.single import rule_packs

    r = rule_packs.RULES[key]
    with app.pool.connection() as conn:
        conn.execute("UPDATE rules SET code = ?, description = ? WHERE id = 'r-hc'", (r["code"], r["description"]))
    return r


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_the_export_gives_the_limits_and_delays_the_rule_held_with_their_source(app, role):  # noqa: F811 - fixtures
    from test_single_findings import write

    r = _shipped(app)
    for p in ("alpha.ahu1.hv", "alpha.ahu1.cv"):
        write(app, p, NOW - 3 * D, NOW)
    f = _raised(app)
    claims = {"sub": f"{role}@example.com", "role": role, "kind": "user"}
    row = next(x for x in fe.model(app, claims, None, "all", NOW)["rows"] if x["full"]["id"] == f["id"])
    cell = row["cells"][fe._COL["Thresholds and delays"]]
    page = fx.public(app, fx.load(app, f["id"]), claims, NOW, full=True)["snapshots"][0]["rule"]
    assert page["description"] == r["description"] and cell.startswith(r["description"].rstrip("."))  # the page's own words
    assert "30 minutes" in cell and f"source: {r['thresholds']}" in cell
    assert cell != fe.NONE and "code" not in cell


def test_a_rule_edited_from_its_pack_gives_its_code_as_run_and_no_shipped_source(app):  # noqa: F811 - fixtures
    f = _raised(app)  # the fixture's rule: the pack's key, its own code
    row = next(x for x in fe.model(app, ADMIN, None, "all", NOW)["rows"] if x["full"]["id"] == f["id"])
    cell = row["cells"][fe._COL["Thresholds and delays"]]
    assert cell == "code as run: held(his.gt(10), 30)"


def test_the_thresholds_column_is_never_not_recorded_for_a_rule_that_records_its_limits():
    assert fe._thresholds({"id": fx.NOT_REPORTING, "thresholds": "no reading for 60 minutes (site setting)"}) == \
        "no reading for 60 minutes (site setting)"
    assert fe._thresholds({"description": "Above 80°F for an hour.", "code": "held(his.gt(80), 60)"}) == \
        "Above 80°F for an hour; code as run: held(his.gt(80), 60)"


# ------------------------------------------------------------------ #530 after a repair: how long, and so far

def _link_page(app, fid, at):  # noqa: F811 - fixtures
    import time as _t

    from test_single_findings import rules_ran

    rules_ran(app, end=at)
    fx.sync(app, at)  # the hourly clear check, as the jobs loop runs it
    real = _t.time
    _t.time = lambda: at  # the page reads the clock itself
    try:
        return fh.page(app, {"name": "Pat", "expires_at": at + D, "last_used_at": at}, fx.public(app, fx.load(app, fid), None, at), "t")
    finally:
        _t.time = real


def test_after_a_repair_the_link_says_how_long_to_run_then_clear_so_far_and_the_long_confirmation(app):  # noqa: F811
    from test_single_findings import _fixed

    fid = _fixed(app, NOW - 6 * H)  # reported fixed at NOW - 3 h; the rule's own delay is 30 minutes
    a = fx.after_repair(app, fx.load(app, fid), NOW)
    assert a["minutes"] == 30 and a["minutes_are"] == "this rule's own delay"
    page = _link_page(app, fid, NOW)
    assert "The unit must run 30 minutes after the repair before the check can answer (this rule&#x27;s own delay)." in page
    assert "Clear so far: the fault has not shown since the repair (last checked " in page
    assert "Confirmed fixed only after 7 days clear with" in page and "the site&#x27;s default (Baler&#x27;s own, not " \
        "from a standard)" in page and "0 of 7 days clear so far" in page
    early = _link_page(app, fid, NOW - 3 * H + 10 * 60)  # 10 minutes after the repair: too early
    assert "Too early to say: the check can answer from " in early and "Clear so far" not in early


def test_a_fault_still_on_after_the_repair_says_still_showing_and_keeps_its_honest_sentence(app):  # noqa: F811
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 6 * H)  # never clears
    fx.sync(app, NOW - 5 * H)
    f = only(app, subject=EQ["alpha.ahu1"])
    fx.act(app, f["id"], "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW - 4 * H)
    page = _link_page(app, f["id"], NOW)
    assert "fault still showing on AHU-1 heating valve, not yet cleared" in page
    assert "Still showing (last checked " in page and "Clear so far" not in page


def test_a_rules_delay_is_its_longest_hold_else_its_look_back():
    assert fx.rule_delay({"code": "held((his - sib('a')).abs().gt(3) & occupied(), 60)"}) == (60, "this rule's own delay")
    assert fx.rule_delay({"code": "x = held(a, 15)\nheld(b & held(c, 5), 1440)"})[0] == 1440
    assert fx.rule_delay({"code": "hunting_frame()", "lookback_min": 360})[0] == 360
    assert fx.rule_delay({"code": "his.lt(0)"}) == (None, "")


# ------------------------------------------------------------------ #534 a rule's findings, by how they ended

def _ended(app):  # noqa: F811 - fixtures
    """Four findings of rule r-hc, ended four ways: alpha's AHU-1 a false finding, AHU-2 by design, Zulu's AHU-1
    confirmed fixed, and one at alpha raised by hand (no rule: never counted)."""
    for p in ("alpha.ahu1.hv", "alpha.ahu2.dat", "zulu.ahu1.dat"):
        alarm(app, "r-hc", p, NOW - 5 * H, NOW - 4 * H)
    fx.sync(app, NOW - 3 * H)
    got = {f["subject"]: f["id"] for f in fx.listing(app, _everything(), state="all", now=NOW)}
    fx.act(app, got[EQ["alpha.ahu1"]], "wontfix", {"reason": fx.FALSE_FINDING}, ADMIN_ACTOR, now=NOW - 2 * H)
    fx.act(app, got[EQ["alpha.ahu2"]], "wontfix", {"reason": "required operation or by design"}, ADMIN_ACTOR,
           now=NOW - 2 * H)
    with app.pool.connection() as conn:  # confirmed fixed (the clear period's own path: test_single_findings a4)
        conn.execute("UPDATE findings SET state = 'verified' WHERE id = ?", (got[EQ["zulu.ahu1"]],))
    fx.raise_finding(app, {"equip": EQ["alpha.ahu1"], "title": "Belt squeal"}, OPERATOR, _everything(), NOW - 2 * H)
    return got


ADMIN_ACTOR = {"who": "Ada Admin", "email": "admin@example.com", "kind": "user", "role": "admin", "sub": "u0"}


def test_each_rule_counts_its_findings_per_site_by_how_they_ended_and_each_count_lists_them(app):  # noqa: F811
    from baler.single import access

    _ended(app)
    sites = {s["dis"]: s["uri"] for s in access.all_sites(app)}
    got = fx.by_rule(app, _everything(), NOW - 30 * D, NOW)
    assert set(got) == {"r-hc"}  # the finding raised by hand has no rule
    by = {c["site_dis"]: c for c in got["r-hc"]}
    assert {k: by["Alpha Campus"][k] for k in ("raised", "confirmed", "false", "other", "open")} == \
        {"raised": 2, "confirmed": 0, "false": 1, "other": 1, "open": 0}
    assert {k: by["Zulu Campus"][k] for k in ("raised", "confirmed", "false", "other", "open")} == \
        {"raised": 1, "confirmed": 1, "false": 0, "other": 0, "open": 0}
    for site, c in by.items():  # each count is the list it opens
        for o in fx.OUTCOMES:
            listed = fx.listing(app, _everything(), sites[site], "all", NOW, rule_id="r-hc", outcome=o,
                                raised=(NOW - 30 * D, NOW))
            assert len(listed) == c[o], (site, o)
        assert len(fx.listing(app, _everything(), sites[site], "all", NOW, rule_id="r-hc",
                              raised=(NOW - 30 * D, NOW))) == c["raised"]
    assert fx.by_rule(app, _everything(), NOW - 2 * H, NOW) == {}  # raised before the period: not counted


def test_a_reader_sees_only_their_sites_counts_in_one_request_and_opens_the_list(app, served):  # noqa: F811
    base, h = served
    _ended(app)
    r = requests.get(base + "/findings/by-rule?days=30", headers=h["operator"], timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [c["site_dis"] for c in body["rules"]["r-hc"]] == ["Alpha Campus"]  # the operator's one site
    assert set(body["outcomes"]) == {"confirmed", "false", "other", "open"}
    q = {"state": "all", "rule": "r-hc", "outcome": "false", "from": body["from"], "to": body["to"]}
    listed = requests.get(base + "/findings", params=q, headers=h["operator"], timeout=30).json()
    assert [f["subject"] for f in listed] == [EQ["alpha.ahu1"]]
    assert requests.get(base + "/findings", params={**q, "outcome": "fixed"}, headers=h["operator"],
                        timeout=30).status_code == 400


def test_the_point_at_fault_and_a_rules_counts_in_a_browser(app, served):  # noqa: F811 - fixtures
    """tests/e2e/single_ui_finding_says.js"""
    import os
    import subprocess
    from pathlib import Path

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    got = _ended(app)
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_finding_says.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW,
                                                   "FID": str(got[EQ["alpha.ahu1"]])},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 12, r.stdout


# ------------------------------------------------------------------ the review of batch/finding-says

def test_a_fixed_findings_link_whose_rule_was_removed_says_so_and_never_its_next_run(app):  # noqa: F811 - fixtures
    from test_single_findings import _fixed

    fid = _fixed(app, NOW - 6 * H)
    with app.pool.connection() as conn:
        conn.execute("DELETE FROM rules WHERE id = 'r-hc'")
    a = fx.after_repair(app, fx.load(app, fid), NOW)
    assert a["removed"] and a["minutes"] == 30  # the delay as frozen with its evidence
    page = _link_page(app, fid, NOW)
    assert "The rule that raised this finding has been removed: no further check will answer." in page
    assert "next run" not in page and "Clear so far" not in page and "records no delay" not in page
    assert "It needed the unit to run 30 minutes after the repair" in page


def test_a_rules_delay_is_read_from_its_syntax_not_its_text():
    assert fx.rule_delay({"code": "# held(x, 999) is how this used to read\nheld(a, 30)"})[0] == 30
    assert fx.rule_delay({"code": "held(a, 30.0)"})[0] == 30
    assert fx.rule_delay({"code": "held(a, minutes=45)"})[0] == 45
    assert fx.rule_delay({"code": "x = 'held(a, 600)'\nheld(a, 5)"})[0] == 5
    assert fx.rule_delay({"code": "held(a, "}) == (None, "")  # code that does not parse: no delay claimed


def test_by_rule_and_the_list_refuse_a_period_that_is_not_a_finite_number(app, served):  # noqa: F811 - fixtures
    base, h = served
    for days in ("nan", "inf", "-inf"):
        assert requests.get(base + f"/findings/by-rule?days={days}", headers=h["admin"], timeout=30).status_code == 400
    for bad in ({"from": "nan", "to": "1"}, {"from": "0", "to": "inf"}, {"from": "-inf", "to": "nan"}):
        r = requests.get(base + "/findings", params={"state": "all", "rule": "r-hc", **bad}, headers=h["admin"],
                         timeout=30)
        assert r.status_code == 400, (bad, r.status_code)


def test_the_rule_counts_route_has_a_site_decision():
    from baler.single import access

    assert access.ROUTES[("GET", "/findings/by-rule")] == access.SCOPED


def test_a_fixed_findings_link_page_not_judged_keeps_its_zone_as_written(app):  # noqa: F811 - fixtures
    """#632: "Not judged since ... EST" was capitalised as a whole word: "... est"."""
    from test_single_findings import _fixed

    fid = _fixed(app, NOW - 3 * D + H)  # its data stops at NOW: nine days on it can't be judged
    page = _link_page(app, fid, NOW + 9 * D)
    said = re.search(r"Not judged since \d{4}-\d\d-\d\d \d\d:\d\d (\w+):", page)
    assert said and said.group(1) in ("EST", "EDT"), page[-1500:]
