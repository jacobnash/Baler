"""#452: a rule pack's "needs" are plain words for people, never run as a point filter. A finding's evidence checks
the points the rule really reads beside its target on the unit, lists as missing only one it checked and did not find,
and says "not checked" for one it could not check. Over every shipped pack rule.

#456: "really reads" is every input, through sib() or any frame helper that reads another point (a run status,
occupancy, a loop's setpoint and outputs, the site's outside air, the air handler's points), found by parsing the
code; which inputs a rule reads is taken here from the helpers themselves, run over the rule's code."""

from __future__ import annotations

import json
import logging
import re
import time

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pytest.importorskip("pandas")

import synthetic_dataset as dataset

from baler.single import findings as fx
from baler.single import rule_packs


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("needs"), graph_in_memory=True)
    recs = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(a.store, recs, "site")
    rule_packs.apply(a, list(rule_packs.RULES), backfill_days=0)  # every shipped pack rule, switched on
    yield a
    a.close()


def _subject(app, rule: dict) -> str:
    """A unit the rule judges: one with a point it targets, else any unit of its kind, else one that is not there."""
    from baler import haystack_api as ha

    try:
        got = app.backend.read_filter(rule["filter"], 1)
    except Exception:  # noqa: BLE001 - a unit of its kind instead
        got = []
    if got and got[0].get("equipRef"):
        return ha.ref_to_uri(got[0]["equipRef"].id)
    kinds, _ = rule_packs.needs(rule["pack_rule"])
    for k in kinds:
        units = app.backend.read_filter(f"equip and {k}", 1)
        if units:
            return ha.ref_to_uri(units[0]["id"].id)
    return "urn:equip:haystack:site:nowhere"


def test_every_pack_rules_evidence_checks_real_filters_only_and_never_prose(app, caplog):
    rules = [r for r in fx.all_rules(app).values() if r.get("pack_rule") in rule_packs.RULES]
    assert {r["pack_rule"] for r in rules} == set(rule_packs.RULES)
    now = time.time()
    caplog.set_level(logging.INFO)
    seen_missing = 0
    for rule in rules:
        subject = _subject(app, rule)
        f = {"id": None, "site": "", "kind": "rule", "rule_id": rule["id"], "subject": subject,
             "class": fx.classify(app, rule, rule["id"]), "first_seen": now - 3600, "last_seen": now}
        caplog.clear()
        body, _digest = fx.evidence(app, f, "creation", now)
        suff = json.loads(body)["sufficiency"]
        # missing: only an input the rule reads beside its target, in words; never a pack's prose need
        reads = {x["input"] for x in rule_packs.inputs(rule["code"])}
        assert set(suff["missing"]) <= reads, (rule["pack_rule"], suff["missing"])
        prose = [n for n in rule_packs.RULES[rule["pack_rule"]]["needs"] if re.search(r"[,()\-]", n)]
        assert not set(suff["missing"]) & set(prose), (rule["pack_rule"], suff["missing"])
        # nothing the graph could not read: no warning, no traceback, nothing left "not checked"
        # Baler's own loggers: a tracing exporter with nowhere to send to warns on its own clock, about nothing here
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("baler")], (
            rule["pack_rule"], caplog.text)
        assert suff.get("not_checked", []) == [], (rule["pack_rule"], suff)
        seen_missing += len(suff["missing"])
    assert seen_missing  # some unit in the dataset lacks a point a rule reads: the check does run


def test_a_need_the_graph_cannot_read_is_not_checked_never_missing(app, monkeypatch):
    rule = next(r for r in fx.all_rules(app).values() if r.get("pack_rule") == "ahu_heat_cool")
    subject = _subject(app, rule)

    def broken(flt, limit=None):
        raise ValueError("the store is down")
    monkeypatch.setattr(app.backend, "read_filter", broken)
    missing, unchecked = fx.needs_on(app, rule, subject)
    # every input it reads, the fan status read through running() too (#456), and none of them "missing"
    assert missing == [] and unchecked == [rule_packs._says_points("cool and valve and cmd"), "supply fan status"]


def test_a_sibling_with_an_alternative_is_missing_only_with_the_alternative(app, monkeypatch):
    """The economizer rules read the unit's outside air sensor, else the site's (fillna(site_oat())): a unit without
    its own sensor is not missing one while its site has outside air; with neither, both are said (#456)."""
    rule = next(r for r in fx.all_rules(app).values() if r.get("pack_rule") == "ahu_econ_missed")
    own, site = rule_packs._says_points("outside and air and temp and sensor"), "the site's outside air temp (a sensor or weather)"
    missing, _ = fx.needs_on(app, rule, "urn:equip:haystack:site:nowhere")
    assert own in missing and site in missing
    assert rule_packs._says_points("return and air and temp and sensor") in missing
    subject = _ahu(app, having="outside and air and temp and sensor")
    real = app.backend.read_filter
    ours = {r["id"].id for r in real(f"point and equipRef=={_ref(subject)} and outside and air and temp and sensor", None)}
    _without(app, monkeypatch, ours)
    got = {x["input"]: x for x in fx.inputs_on(app, rule, subject)}
    assert got[site]["status"] == "present"  # the dataset's sites have outside air
    assert got[own]["status"] == "missing" and not got[own]["blocks"] and site in got[own]["reason"]
    assert own not in fx.needs_on(app, rule, subject)[0]


def _ref(uri: str) -> str:
    from baler import haystack_api as ha

    return f"@{ha.uri_to_ref(uri)}"


# ------------------------------------------------------------------ #456: every input, through every helper

def test_every_frame_helper_says_whether_it_reads_another_point():
    """A helper added to alarms.FRAME_HELPERS fails here until rule_packs.HELPER_READS says what it reads."""
    from baler.single import code_places

    assert set(rule_packs.HELPER_READS) == set(code_places._frame_helpers())


# Reads that are not of a point: the unit's and site's own records (an air handler link, whether it is an air handler,
# a site's function) and the ventilation marker on a unit or site. Whether such a tag is there is an answer, not a gap.
_RECORD_READS = ("equip ", "site ", "criticalVentilation")


def _reads(code: str) -> list[list[str]]:
    """What the real frame helpers read running the rule's code over no points: one group a read, the filters a run
    status tries in order as one group. Not of a point (_RECORD_READS): left out, and only ever read by the helpers
    HELPER_READS says read no point, or as a unit's own record."""
    import numpy as np
    import pandas as pd

    from baler.single import alarms

    groups, stack, records = [], [], []

    def read_all(f):
        if f.startswith(_RECORD_READS):
            records.append(f)
        elif stack:
            stack[-1].append(f)
        else:
            groups.append([f])
        return pd.DataFrame()
    t = pd.Timestamp("2026-01-01", tz="UTC")
    empty = pd.DataFrame(index=pd.DatetimeIndex([], tz="UTC"))
    ns = {"np": np, "pd": pd, "read_all": read_all, "his": empty, "raw": empty,
          "points": pd.DataFrame(), "A": t, "B": t, "his_read": None, "_CALENDAR": {}}
    exec(alarms.FRAME_HELPERS, ns)  # noqa: S102 - the engine's own helpers, as the engine runs them
    orig = ns["_status_key"]

    def status_key(flt, air=False):
        stack.append([])
        try:
            return orig(flt, air)
        finally:
            groups.append(stack.pop())
    ns["_status_key"] = status_key
    exec(compile(code, "<rule>", "exec"), ns)  # noqa: S102
    return [g for g in groups if g]


def test_the_evidence_lists_every_input_the_helpers_read():
    """Completeness: every read the frame helpers really make for a shipped rule is an input of its evidence."""
    for key, spec in rule_packs.RULES.items():
        listed = [set(x["filters"]) for x in rule_packs.inputs(spec["code"])]
        for g in _reads(spec["code"]):
            assert set(g) in listed, (key, g, listed)


def _without(app, monkeypatch, removed: set):
    """The store as if the points `removed` were not there."""
    real = app.backend.read_filter

    def read_filter(flt, limit=None):
        got = [r for r in real(flt, None) if r["id"].id not in removed]
        return got[:limit] if limit else got
    monkeypatch.setattr(app.backend, "read_filter", read_filter)
    return real


def test_removing_any_input_a_rule_reads_is_said_on_its_evidence(app, monkeypatch):
    """#456's acceptance: for every shipped pack rule (a rule added later included), each input it reads removed
    one at a time, the evidence names it as missing, not applicable or not checked; never present."""
    rules = [r for r in fx.all_rules(app).values() if r.get("pack_rule") in rule_packs.RULES]
    assert {r["pack_rule"] for r in rules} == set(rule_packs.RULES)
    now, tried = time.time(), 0
    real = app.backend.read_filter
    for rule in rules:
        subject = _subject(app, rule)
        try:
            target = {r["id"].id for r in real(rule["filter"], None)}
        except Exception:  # noqa: BLE001 - a filter the store can't read: nothing to leave in place
            target = set()
        f = {"id": None, "site": "", "kind": "rule", "rule_id": rule["id"], "subject": subject,
             "class": fx.classify(app, rule, rule["id"]), "first_seen": now - 3600, "last_seen": now}
        for g in _reads(rule["code"]):
            gone = {r["id"].id for flt in g for r in real(f"point and ({flt})", None)} - target
            _without(app, monkeypatch, gone)
            try:
                body, _ = fx.evidence(app, f, "creation", now)
            finally:
                monkeypatch.setattr(app.backend, "read_filter", real)
            inputs = json.loads(body)["sufficiency"]["inputs"]
            said = [x for x in inputs if set(x["filters"]) == set(g)]
            assert said and said[0]["status"] in ("missing", "not applicable", "not checked"), (rule["pack_rule"], g, inputs)
            if said[0]["status"] != "missing":
                assert said[0]["reason"], (rule["pack_rule"], said)
            tried += 1
    assert tried > 50


def test_quotes_and_spacing_read_the_same():
    """An edited copy of a pack rule that writes its reads with double quotes or extra spaces reads the same inputs."""
    code = rule_packs.RULES["ahu_econ_missed"]["code"]
    edited = code.replace("sib('", 'sib( "').replace("')", '" )').replace("running(FAN_STATUS)", "running( FAN_STATUS )")
    assert edited != code

    def strip(x):
        return [{k: v for k, v in i.items() if k != "alt"} for i in x]
    assert strip(rule_packs.inputs(edited)) == strip(rule_packs.inputs(code))


def _ahu(app, lacking: str | None = None, having: str | None = None) -> str:
    from baler import haystack_api as ha

    for u in app.backend.read_filter("equip and ahu", None):
        ref = f"@{u['id'].id}"
        if lacking and app.backend.read_filter(f"point and equipRef=={ref} and ({lacking})", 1):
            continue
        if having and not app.backend.read_filter(f"point and equipRef=={ref} and ({having})", 1):
            continue
        return ha.ref_to_uri(u["id"].id)
    pytest.skip("no such air handler in the dataset")


def test_an_optional_component_the_unit_lacks_is_not_applicable_never_missing(app, monkeypatch):
    rule = next(r for r in fx.all_rules(app).values() if r.get("pack_rule") == "ahu_econ_missed")
    subject = _ahu(app, having="outside and air and damper and cmd")
    real = app.backend.read_filter
    _without(app, monkeypatch, {r["id"].id for r in real("point and outside and air and damper and cmd", None)})
    got = {x["input"]: x for x in fx.inputs_on(app, rule, subject)}
    missing, _ = fx.needs_on(app, rule, subject)
    d = got["outside air damper cmd"]
    assert d["status"] == "not applicable" and d["reason"] == rule_packs.not_applicable_reason("outside air (economizer) damper")
    assert "outside air damper cmd" not in missing


def test_a_source_another_stands_in_for_is_missing_without_blocking(app, monkeypatch):
    """occupied(): the occupancy sensor, else the supply fan status. One gone while the other is there is said, and
    names the other; the two gone is missing."""
    rule = next(r for r in fx.all_rules(app).values() if r.get("pack_rule") == "vav_zone_cold")
    from baler import haystack_api as ha

    vav = app.backend.read_filter("equip and vav", 1)[0]
    subject = ha.ref_to_uri(vav["id"].id)
    real = app.backend.read_filter
    _without(app, monkeypatch, {r["id"].id for r in real("point and occupied and sensor", None)})
    got = {x["input"]: x for x in fx.inputs_on(app, rule, subject)}
    occ = got["occupied sensor"]
    fan = next(v for k, v in got.items() if k.startswith("supply fan status"))
    assert fan["status"] == "present"  # the dataset's air handlers have a fan status
    assert occ["status"] == "missing" and not occ["blocks"] and fan["input"] in occ["reason"]
    _without(app, monkeypatch, {r["id"].id for r in real("point and (occupied and sensor or fan and run and sensor or "
                                                         "fan and status and sensor)", None)})
    got = {x["input"]: x for x in fx.inputs_on(app, rule, subject)}
    assert got["occupied sensor"]["status"] == "missing" and got["occupied sensor"]["blocks"]


def test_a_read_whose_filter_is_not_written_out_is_not_checked(app):
    rule = {"pack_rule": "ahu_heat_cool", "code": "f = 'cool and valve and cmd'\nheld(his.gt(10) & sib(f).gt(10), 30)"}
    got = fx.inputs_on(app, rule, "urn:equip:haystack:site:nowhere")
    assert [x["status"] for x in got] == ["not checked"] and "not written out" in got[0]["reason"]
    assert fx.needs_on(app, rule, "urn:equip:haystack:site:nowhere") == ([], [got[0]["input"]])
