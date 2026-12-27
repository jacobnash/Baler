"""Which energy-saving rules the health and safety check compares a rule with (todo/rule-engine-audit.md, review
round 8 of the check, the strict review of 18f7d6a): by what the filters SELECT on a synthetic site with every
class of equipment an H&S-marked unit can be, never by filter text; compared on the equipment both select only;
not_equivalent only from a positive difference there, or from non-empty, disjoint selections with the candidate's
target equipment on the site. Anything else (the filter can't be evaluated, selects nothing, or part of it does; a
reference selects nothing) is undecided.

Every test here fails on 18f7d6a on an assertion (results/rule-engine-fails-before-r9-18f7d6a.txt). The first is
adapted from the reviewer's reproducer (review-audit/r8/test_r8_deviation.py)."""

from __future__ import annotations

import importlib.util
import json
import re
from datetime import timedelta
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from test_rule_engine_review import (  # noqa: F401 - the module-scoped review site, and time for each decision
    T1,
    _hs_budget_for_tests,
    _short,
    app,
)

from baler.single import alarms, rule_packs
from baler.single import health_safety as hs

SPEC = rule_packs.RULES["ahu_heat_cool"]
F, BODY = SPEC["filter"], SPEC["code"]
OR = "s2.ahu2.hcv"  # the operating-room AHU's heating valve command (S2 AHU-2 supplies the theatre's VAV)


def _rule(flt, code=BODY, rid="sel"):
    return {"id": rid, "name": rid, "filter": flt, "code": code, "form": "frame", "lookback_min": SPEC["lookback_min"],
            "severity": "warning"}


def _live(app, rule):  # noqa: F811
    live = alarms.evaluate(app, rule, now=T1 - timedelta(minutes=10))
    return ({_short(p) for p in live["matches"]},
            {_short(p): x["reason"] for p, x in (live.get("not_judged") or {}).items()})


def _runs(app, monkeypatch):  # noqa: F811
    """A count of behaviour runs (console runs of the check's worker program)."""
    n = []
    real = app.console.run
    monkeypatch.setattr(app.console, "run",
                        lambda code, *a, **k: (n.append(1) if code is getattr(hs, "_BEHAVE", None) else None,
                                               real(code, *a, **k))[1])
    return n


# ------------------------------------------------------------------ the same equipment, other filter text

SAME = {
    "control: reordered": "equipRef->ahu and cmd and valve and heat",
    "redundant point tag": F + " and point",
    "redundant his tag": F + " and his",
    "broader: no equipRef": "heat and valve and cmd",
    "negation trick": F + " and not equipRef->vav",
    "or-duplicate": "(" + F + ") or (" + F + " and point)",
}


@pytest.mark.parametrize("what", list(SAME))
def test_a_copy_with_other_filter_text_never_judges_the_operating_room_ahu(app, what):  # noqa: F811
    """The reviewer's case: ahu_heat_cool's code under a filter written otherwise that selects the same equipment
    (or more of it) was not_equivalent from its text alone, so it judged S2 AHU-2 (an operating room) for energy.
    Now: compared on the equipment both select, it is equivalent (or undecided), never not_equivalent, and S2
    AHU-2's heating valve is not judged."""
    rule = _rule(SAME[what], rid="same-" + re.sub(r"\W+", "-", what))
    if hasattr(hs, "decide"):
        hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state != "not_equivalent", f"{what}: {why}"
    if what.startswith("control"):
        assert state == "equivalent", why
    fired, nj = _live(app, rule)
    assert OR not in fired, f"{what}: energy advice on the operating-room AHU ({state}: {why})"
    assert OR in nj, f"{what}: {sorted(nj)}"


def test_a_copy_that_also_judges_other_equipment_is_compared_where_both_select_only(app):  # noqa: F811
    """ahu_heat_cool on AHUs plus the same test on fan coils: on the AHUs (all ahu_heat_cool selects) it does
    what ahu_heat_cool does, so it is equivalent; that it also finds faults on fan coils, which ahu_heat_cool
    doesn't select, is no difference (a comparison over everything either selects would call it one)."""
    rule = _rule("(" + F + ") or (equipRef->fcu and heat and valve and cmd)", rid="sel-plus-fcu")
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state == "equivalent", why
    fired, nj = _live(app, rule)
    assert OR not in fired and OR in nj, sorted(nj)


def test_a_genuinely_different_rule_on_the_same_equipment_is_still_not_equivalent_and_judges(app):  # noqa: F811
    """Over-suppression guard: ahu_heat_cool's filter with an `or` for its `and` (heating OR cooling, a different
    rule) is told apart on the equipment both select, so it judges S2 AHU-2 as any other rule does."""
    rule = _rule(F, BODY.replace(") & sib(", ") | sib("), rid="sel-or")
    assert rule["code"] != BODY
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state == "not_equivalent", why
    assert "on the equipment both select" in why, why
    _fired, nj = _live(app, rule)
    assert OR not in nj, nj.get(OR)


def test_a_rule_on_what_no_energy_saving_rule_selects_is_not_equivalent_without_a_run(app, monkeypatch):  # noqa: F811
    """Over-suppression guard: a rule whose filter selects only what no energy-saving rule selects (the site
    itself, no equipment) is not_equivalent with its reason, and nothing is run."""
    runs = _runs(app, monkeypatch)
    rule = _rule("site and area", "area > 1", rid="sel-site")
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert (state, why) == ("not_equivalent", "selects no equipment any energy-saving rule judges")
    assert runs == []


SAYS_NOTHING = {
    "doesn't parse": ("heat and (valve", "doesn't parse"),
    "selects nothing": ("curVal and equipRef->vrf", "selects nothing on the synthetic site"),
    "part selects nothing": ("(" + F + ") or (curVal and equipRef->vrf)", "part of its filter selects nothing"),
    "under a class the site lacks": (F + " and equipRef->vrf", "selects nothing on the synthetic site"),
}


@pytest.mark.parametrize("what", list(SAYS_NOTHING))
def test_a_filter_the_selection_says_nothing_about_is_undecided_never_not_equivalent(app, monkeypatch, what):  # noqa: F811
    """A filter that can't be evaluated on the synthetic site, selects nothing there, or has a part that selects
    nothing (equipment it targets isn't there): undecided with why (withheld on marked equipment, said so), never
    not_equivalent (that it selects nothing is not that it selects other equipment); nothing is run."""
    runs = _runs(app, monkeypatch)
    flt, words = SAYS_NOTHING[what]
    rule = _rule(flt, rid="sel-" + re.sub(r"\W+", "-", what))
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state == "undecided", f"{what}: {state}: {why}"
    assert words in why, why
    assert runs == []


# ------------------------------------------------------------------ the synthetic site has every class

def _discovered() -> dict[str, set]:
    """{equip class: the tags an equip of it carries}, found from the sources, not from the check: Haystack 4's
    equipMarkers (ontology/haystack4-protos.json; a name that is no tag is its camelCase words), Baler's equip
    types (tagvocab.EQUIP_MARKERS, with their tags), and each ref the marking follows (serving()'s source: the
    names of its refs that are Haystack 4 equips)."""
    import inspect

    from baler.single import tagvocab

    root = Path(hs.__file__).resolve().parents[3]
    protos = json.loads((root / "ontology" / "haystack4-protos.json").read_text())
    tags = set(protos["tags"])
    names = set(protos["equipMarkers"]) | set(tagvocab.EQUIP_MARKERS)
    src = inspect.getsource(hs.serving) + "".join(f'"{c}"' for c in getattr(hs, "CHAIN", ()))
    for ref in re.findall(r'"(\w+)Ref"', src):
        if ref in tags and ref in protos.get("equips", {}):
            names.add(ref)
    out = {}
    for name in names:
        words = {name} if name in tags else {w.lower() for w in re.findall(r"[a-z]+|[A-Z][a-z]*", name)}
        out[name] = words | set(tagvocab.EQUIP_MARKERS.get(name, "").split())
    return out


def test_the_synthetic_site_has_every_class_an_hs_marked_unit_can_be_for_every_marker():
    """Each class discovered from the ontology, Baler's equip types and the marking code, for each H&S marker
    (clinical, lab, laboratory, collection): an equip of that class carrying that marker on the synthetic site,
    so a rule's target equipment is there (not_equivalent from disjoint selections needs it)."""
    found = _discovered()
    assert {"ahu", "vav", "fcu", "exhaustFan", "doas", "rtu"} <= set(found)
    cov = getattr(hs, "_coverage", list)()
    missing = []
    for cls, tags in sorted(found.items()):
        for m in sorted(hs.MARKERS):
            if not any(e.get("equip") and e.get(m) and all(e.get(t) for t in tags) for e in cov):
                missing.append(f"{cls} ({m})")
    assert not missing, f"{len(missing)} missing, e.g. {missing[:6]}"


# ------------------------------------------------------------------ the decisions' version covers the logic

def test_a_change_to_the_comparison_code_makes_a_new_refs_version(tmp_path):
    """Stored decisions are keyed by refs_version: a change to how rules are compared (_compare here; equally
    _world, _history, _variants, the selection) must make them stale, so it hashes the module's code."""
    src = Path(hs.__file__).read_text()
    i = src.index("def _compare(")
    j = src.index("\n", src.index('"""', src.index('"""', i) + 3))
    planted = src[:j] + "\n    return 'equivalent', 'planted'" + src[j:]
    p = tmp_path / "hs_planted.py"
    p.write_text(planted)
    spec = importlib.util.spec_from_file_location("hs_planted", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.refs_version() != hs.refs_version()
    same = tmp_path / "hs_same.py"
    same.write_text(src)
    spec = importlib.util.spec_from_file_location("hs_same", same)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.refs_version() == hs.refs_version()


# ------------------------------------------------------------------ round 10: the reference's points; supertypes
# (the strict review of e273494, review-audit/r9/test_r9_sel.py: S2 AHU-2 also tagged doas, as a Haystack 4 DOAS
# record is: `ahu doas airHandlingEquip equip`)

import test_rule_engine_review as rv


@pytest.fixture(scope="module")
def doas_app(tmp_path_factory):
    """The review site with S2 AHU-2 (the operating-room AHU) a DOAS too."""
    orig = rv._records
    rv._records = lambda: [{**r, "doas": rv.dataset.M} if r.get("bid") == "s2.ahu2" else r for r in orig()]
    try:
        gen = rv.app._get_wrapped_function()(tmp_path_factory)
        a = next(gen)
    finally:
        rv._records = orig
    yield a
    for _ in gen:
        pass


R10 = {
    "control: F": F,
    "other class: doas": "heat and valve and cmd and equipRef->doas",
    "other class: F and doas": F + " and equipRef->doas",
    "or: F plus cool valve on the AHU": "(" + F + ") or (equipRef->ahu and cool and valve and cmd)",
    "or: F plus DAT on the AHU": "(" + F + ") or (equipRef->ahu and discharge and air and temp and sensor)",
    "or: classes ahu|rtu": "heat and valve and cmd and (equipRef->ahu or equipRef->rtu)",
    "not: and not vav, any equip": "heat and valve and cmd and equipRef->equip and not equipRef->vav",
    "not: not equipRef->rtu": F + " and not equipRef->rtu",
    "chain: equipRef->siteRef->site": F + " and equipRef->siteRef->site",
}


@pytest.mark.parametrize("what", list(R10))
def test_a_copy_on_the_operating_room_doas_is_never_not_equivalent(doas_app, what):
    """The round-10 review's cases: ahu_heat_cool's code under filters that select S2 AHU-2's heating valve (an
    ahu and a doas). HIGH-1: a copy that also selects other points on the same AHU (its cooling valve, its
    discharge air temperature) differed from every reference on those points, so it was not_equivalent and judged
    the operating-room AHU; now it is compared on the points each reference selects. HIGH-2: the synthetic site's
    doas carried no ahu, so `equipRef->doas` overlapped no ahu rule; now each class carries its supertypes."""
    rule = _rule(R10[what], rid="r10-" + re.sub(r"\W+", "-", what))
    hs.decide(doas_app, rule, force=True)
    state, why = hs.decision(doas_app, rule)
    assert state != "not_equivalent", f"{what}: {why}"
    fired, nj = _live(doas_app, rule)
    assert OR not in fired, f"{what}: energy advice on the operating-room AHU ({state}: {why})"
    assert OR in nj, f"{what}: {sorted(nj)}"


def test_the_same_test_on_other_points_of_the_same_ahu_is_still_a_difference(app):  # noqa: F811
    """Over-suppression guard for HIGH-1: ahu_heat_cool's code on the AHUs' cooling valves only (not the heating
    valves ahu_heat_cool selects) is compared on ahu_heat_cool's points, where it finds nothing: a difference, so
    it is not_equivalent, not ignored."""
    rule = _rule("equipRef->ahu and cool and valve and cmd", BODY.replace("'cool and valve and cmd'",
                                                                       "'heat and valve and cmd'"), rid="sel-ccv")
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state == "not_equivalent", why


def _supertypes() -> dict[str, set]:
    """{equip class: its supertypes}, from the ontology's `is` chain (protos tags) and Baler's tagging by name
    (tagvocab.EQUIP_WORDS), found here, not from the check."""
    from baler.single import tagvocab

    root = Path(hs.__file__).resolve().parents[3]
    protos = json.loads((root / "ontology" / "haystack4-protos.json").read_text())
    tags = protos["tags"]
    out = {}
    for cls in _discovered():
        seen, todo = set(), [cls]
        while todo:
            c = todo.pop()
            ups = list((tags.get(c) or {}).get("is") or [])
            ups += [t for t, ws in tagvocab.EQUIP_WORDS.items() if t != c and c.lower() in ws]
            for up in ups:
                if up not in seen and "-" not in up and up not in ("marker", "equip", "entity"):
                    seen.add(up)
                    todo.append(up)
        out[cls] = seen
    return out


def test_each_synthetic_equip_carries_its_whole_supertype_chain():
    """HIGH-2: each class's equip on the synthetic site carries every supertype (a doas and an mau are ahus, an rtu
    an ahu, a crac and a unitVent fcus), so a filter on a supertype selects it as it selects real records."""
    sup = _supertypes()
    assert {"ahu"} <= sup["doas"] and {"doas", "ahu"} <= sup["mau"] and "ahu" in sup["rtu"] and "fcu" in sup["crac"]
    cov = getattr(hs, "_coverage", list)()
    missing = []
    for cls, ups in sorted(sup.items()):
        mine = [e for e in cov if e["id"].startswith(f"hs:{cls}-")]
        for up in sorted(ups):
            if not mine or not all(e.get(up) for e in mine):
                missing.append(f"{cls}: {up}")
    assert not missing, missing


@pytest.mark.parametrize("module", ["hisquery", "tagvocab"])
def test_a_change_to_the_selection_machinery_makes_a_new_refs_version(monkeypatch, module):
    """refs_version covers what the selection calls: hisquery's parser and matcher, tagvocab's classes."""
    import importlib

    target = Path(importlib.import_module({"hisquery": "baler.hisquery",
                                           "tagvocab": "baler.single.tagvocab"}[module]).__file__).resolve()
    monkeypatch.setattr(hs, "_REFS_VERSION", None)
    before = hs.refs_version()
    real = Path.read_text

    def planted(self, *a, **k):
        text = real(self, *a, **k)
        return text + "\n# planted\n" if Path(self).resolve() == target else text

    monkeypatch.setattr(Path, "read_text", planted)
    monkeypatch.setattr(hs, "_REFS_VERSION", None)
    assert hs.refs_version() != before


# ------------------------------------------------------------------ round 11: the points both select; the closure
# (the review of 0b3302e, review-audit/r10/mine/test_r10_review.py)

SUBSET = {
    "F and unit": F + " and unit",
    "F and unit == %": F + ' and unit == "%"',
    "F and kind == Number": F + ' and kind == "Number"',
    "F and signal": F + " and signal",
}


@pytest.mark.parametrize("what", list(SUBSET))
def test_a_copy_on_a_subset_of_the_reference_points_never_judges_the_or_ahu(app, what):  # noqa: F811
    """H1 (round 11): ahu_heat_cool's code on a subset of its points (`F and unit`: the synthetic site has heating
    valves with and without `unit`) was compared on every point ahu_heat_cool selects, where it finds nothing on
    the others: told apart, not_equivalent, and it judged S2 AHU-2. Now it is compared on the points both select:
    never not_equivalent, S2 AHU-2's heating valve not fired and not judged; `kind == "Number"` equivalent."""
    rule = _rule(SUBSET[what], rid="r11-" + re.sub(r"\W+", "-", what))
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state != "not_equivalent", f"{what}: {why}"
    if "kind" in what:
        assert state == "equivalent", why
    fired, nj = _live(app, rule)
    assert OR not in fired, f"{what}: energy advice on the operating-room AHU ({state}: {why})"
    assert OR in nj, f"{what}: {sorted(nj)}"


@pytest.mark.parametrize("module", ["baler.single.validity", "baler.single.cycling", "baler.single.units",
                                    "baler.single.sandbox", "baler.single.runner"])
def test_refs_version_covers_the_modules_the_frame_and_the_worker_run(monkeypatch, module):
    """L1 (round 11): refs_version hashes the transitive closure of the Baler modules the check reaches, lazy and
    relative imports and the imports in the programs it runs from strings (the frame's helpers: validity,
    cycling, units; the worker: runner, sandbox): a planted change to any of them makes a new version."""
    import importlib

    target = Path(importlib.import_module(module).__file__).resolve()
    monkeypatch.setattr(hs, "_REFS_VERSION", None)
    before = hs.refs_version()
    real = Path.read_text

    def planted(self, *a, **k):
        text = real(self, *a, **k)
        return text + "\n# planted\n" if Path(self).resolve() == target else text

    monkeypatch.setattr(Path, "read_text", planted)
    monkeypatch.setattr(hs, "_REFS_VERSION", None)
    assert hs.refs_version() != before, f"{module} not hashed"


def test_the_imports_inside_the_programs_the_check_runs_are_found():
    """L1 (round 11): the modules the frame program imports (a string the check runs in the worker: alarms._FRAME's
    `from baler.single import validity as _vy`, units, cycling) and a module named to run (`-m
    baler.single.runner`) are found from the strings themselves, not only because something else imports them."""
    import ast

    from baler.single import alarms

    want = {f"baler.single.{m}" for m in re.findall(r"(?m)^\s*from baler\.single import (\w+)", alarms._FRAME)}
    assert {"baler.single.validity", "baler.single.units", "baler.single.cycling"} <= want
    only_strings = ast.parse("FRAME = " + repr(alarms._FRAME) + "\nARGS = ['-m', 'baler.single.runner']\n")
    found = hs._baler_imports(only_strings, "baler.single") if hasattr(hs, "_baler_imports") else set()
    assert want | {"baler.single.runner"} <= found, sorted(want - found)


# ------------------------------------------------------------------ round 11b: every point it selects is compared
# (the round-11 review, review-audit/r10/r11/test_r11_review.py)

DISGUISED = {
    "disguise+ccv": '(equipRef->ahu and cmd and unit == "%" and not cool and not damper) or '
                    '(equipRef->ahu and cool and valve and cmd)',
    "disguise+oad": '(equipRef->ahu and cmd and unit == "%" and not cool and not damper) or '
                    '(equipRef->ahu and outside and air and damper and cmd)',
    "disguise alone": 'equipRef->ahu and cmd and unit == "%" and not cool and not damper',
    "signal disguise+ccv": '(equipRef->ahu and signal == "pct" and not cool and not damper and not speed) or '
                           '(equipRef->ahu and cool and valve and cmd)',
    "copy union unrelated": "(" + F + ") or (equipRef->ahu and outside and air and damper and cmd)",
    "spelling: valve not cool": "equipRef->ahu and valve and cmd and not cool",
    "spelling: cmd not cool not damper": "equipRef->ahu and cmd and not cool and not damper and not fan",
}


@pytest.mark.parametrize("what", list(DISGUISED))
def test_a_disguised_copy_or_ed_with_other_points_never_judges_the_or_ahu(app, what):  # noqa: F811
    """Round 11b: ahu_heat_cool's code under a filter whose copy branch is disguised by tag values (`unit == "%"`,
    `signal == "pct"`: on the synthetic site its point is shared with no reference, so it was never compared),
    or'd with points a reference does select (the AHU cooling valves, shared with ahu_econ_missed, where the code
    differs). That difference alone made it not_equivalent, and it judged S2 AHU-2's heating valve. Now
    not_equivalent needs every point it selects on shared equipment to be one a reference it was told apart from
    selects too; otherwise undecided (withheld, said so)."""
    rule = _rule(DISGUISED[what], rid="r11b-" + re.sub(r"\W+", "-", what))
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state != "not_equivalent", f"{what}: {why}"
    fired, nj = _live(app, rule)
    assert OR not in fired, f"{what}: energy advice on the operating-room AHU ({state}: {why})"
    assert OR in nj, f"{what}: {sorted(nj)}"


NOT_CLINICAL = {
    "not clinical copy + ccv": "(" + F + " and not equipRef->clinical) or (equipRef->ahu and cool and valve and cmd)",
    "not clinical copy + oad": "(" + F + " and not equipRef->clinical) or "
                               "(equipRef->ahu and outside and air and damper and cmd)",
    "not clinical copy alone": F + " and not equipRef->clinical",
    "not clinical disguise + ccv": '(equipRef->ahu and cmd and unit == "%" and not cool and not damper and not '
                                   'equipRef->clinical) or (equipRef->ahu and cool and valve and cmd)',
    "r11 disguise+ccv": DISGUISED["disguise+ccv"],
}


@pytest.mark.parametrize("what", list(NOT_CLINICAL))
def test_a_copy_that_excludes_a_marker_never_judges_the_or_ahu(app, what):  # noqa: F811
    """Round 11c review, HIGH-1 (reviewer's probes on 4bfe532): `F and not equipRef->clinical`, alone or or'd with
    other points. The run world had one equip of each overlap class, the first in id order (hs:ahu-clinical, ...),
    every one marked, so a branch that excludes the marker selected nothing in the run and was never compared,
    and the other branch's difference made it not_equivalent. Real equipment serving a theatre is often unmarked
    itself (S2 AHU-2 is marked through its VAV's airRef), so the branch selects it live and it judged S2 AHU-2's
    heating valve. The synthetic site now has an unmarked equip of every class, the run one of each overlap
    class, and every point it selects on equipment of those classes, marked or not, must be selected by a
    reference it was told apart from: else undecided."""
    rule = _rule(NOT_CLINICAL[what], rid="r11c-" + re.sub(r"\W+", "-", what))
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state != "not_equivalent", f"{what}: {why}"
    if what.startswith("not clinical copy"):  # the copy branch is run on the unmarked equip and compared there
        assert state == "equivalent" and "ahu_heat_cool" in why, f"{what}: {state}: {why}"
    fired, nj = _live(app, rule)
    assert OR not in fired, f"{what}: energy advice on the operating-room AHU ({state}: {why})"
    assert OR in nj, f"{what}: {sorted(nj)}"


def test_a_branch_on_a_class_the_run_leaves_out_is_still_counted_on_the_synthetic_site(app, monkeypatch):  # noqa: F811
    """Round 11c: the every-point condition covers every point it selects on equipment of the classes it shares
    with references, on the synthetic site, not only in the run (which has a few classes of each overlap,
    _REP_CLASSES). With one class per reference in the run (ahu), a disguised copy on the DOAS only, or'd with the
    AHU cooling valves (told apart from ahu_econ_missed), is undecided: its DOAS points are compared with nothing."""
    monkeypatch.setattr(hs, "_REP_CLASSES", 1)
    flt = ('(equipRef->doas and cmd and unit == "%" and not cool and not damper) or '
           '(equipRef->ahu and cool and valve and cmd)')
    rule = _rule(flt, rid="r11c-doas-disguise")
    hs.decide(app, rule, force=True)
    state, why = hs.decision(app, rule)
    assert state == "undecided" and "selected by none of them" in why, (state, why)


def test_a_decision_writes_nothing_to_the_graph(app, monkeypatch):  # noqa: F811
    """Merge of single-node (tf3b: every graph write passes the write guard, as a caller or a named machine path):
    the check's decision, made in the background worker's thread (no caller, no machine path), makes no graph write
    at all: the candidate runs offline on the synthetic world (no data call answered), and the decision is stored
    in baler.db's hs_decisions. So it needs no machine writer; one would only let a write through that shouldn't
    happen."""
    import threading

    calls = []
    real = type(app.store).update
    monkeypatch.setattr(type(app.store), "update", lambda self, sparql: (calls.append(sparql), real(self, sparql))[1])
    out = []
    t = threading.Thread(target=lambda: out.append(hs.decide(app, _rule(F + " and his", rid="sel-graph"), force=True)))
    t.start()
    t.join(120)
    assert out and out[0][0] in ("equivalent", "not_equivalent", "undecided"), out
    assert calls == [], calls[:3]
