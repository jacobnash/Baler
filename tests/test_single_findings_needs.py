"""#452: a rule pack's "needs" are plain words for people, never run as a point filter. A finding's evidence checks
the points the rule really reads beside its target (its sib() filters) on the unit, lists as missing only one it
checked and did not find, and says "not checked" for one it could not check. Over every shipped pack rule."""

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


def _sibs(code: str) -> list[str]:
    return re.findall(r"sib\('([^']+)'\)", code)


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
        # missing: only a point the rule reads beside its target, in words; never a pack's prose need
        sibs = {rule_packs._says_points(s) for s in _sibs(rule["code"])}
        assert set(suff["missing"]) <= sibs, (rule["pack_rule"], suff["missing"])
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
    assert missing == [] and unchecked == [rule_packs._says_points("cool and valve and cmd")]


def test_a_sibling_with_an_alternative_is_never_missing(app):
    """The economizer rules read the unit's outside air sensor, else the site's (fillna(site_oat())): a unit without
    its own sensor is not missing one."""
    rule = next(r for r in fx.all_rules(app).values() if r.get("pack_rule") == "ahu_econ_missed")
    missing, _ = fx.needs_on(app, rule, "urn:equip:haystack:site:nowhere")
    assert rule_packs._says_points("outside and air and temp and sensor") not in missing
    assert rule_packs._says_points("return and air and temp and sensor") in missing
