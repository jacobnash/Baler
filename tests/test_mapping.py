
import pytest
from oxi_store import make_store
from rdflib import RDF, RDFS, SKOS, Graph, Literal, Namespace

from baler.ingest import ingest_tags
from baler.mapping import (
    classify_point,
    classify_point_with_fallback,
    load_rules,
    reclassify,
)
from baler.store import BRICK, PROJ, TD

BLDG = Namespace("urn:test-mapping#")

RULES = load_rules()

# The real Brick ontology, verified once per test run - every rule's
# brick_class must exist in it, or the rule is asserting a class that
# doesn't exist and would produce a broken graph on real data.
BRICK_ONTOLOGY = Graph()
BRICK_ONTOLOGY.parse("tests/fixtures/brick_subset.ttl", format="turtle")


def test_load_rules_returns_at_least_the_expected_real_rules():
    brick_classes = {r["brick_class"] for r in RULES}
    assert {"Zone_Air_Temperature_Sensor", "Fan_Status", "Zone_CO2_Level_Sensor"}.issubset(brick_classes)
    assert len(RULES) >= 10


@pytest.mark.parametrize("rule", RULES, ids=[r["brick_class"] for r in RULES])
def test_every_rule_brick_class_exists_in_the_real_ontology(rule):
    """Guards against a typo'd or invented class name - every rule here
    must resolve to something that's actually in Brick, not a guess."""
    cls = BRICK[rule["brick_class"]]
    assert any(BRICK_ONTOLOGY.triples((cls, None, None))), f"{rule['brick_class']} is not a real Brick class"


def test_no_two_rules_share_an_identical_tag_set():
    """An authoring bug, not a runtime one - two rules with the same exact
    tag set make the 'most specific' tie-break in classify_point
    nondeterministic between them."""
    tag_sets = [frozenset(r["tags"]) for r in RULES]
    assert len(tag_sets) == len(set(tag_sets))


@pytest.mark.parametrize("rule", RULES, ids=[r["brick_class"] for r in RULES])
def test_classify_point_direct_match_for_every_rule_exact_tags(rule):
    store = make_store()
    point_uri = ingest_tags(store, f"test-mapping:{rule['brick_class']}", {t: True for t in rule["tags"]})

    outcome, matched = classify_point(store, point_uri, rules=RULES)

    assert (outcome, matched) == ("direct", rule["brick_class"])
    assert (point_uri, RDF.type, BRICK[rule["brick_class"]]) in store.graph


@pytest.mark.parametrize("rule", RULES, ids=[r["brick_class"] for r in RULES])
def test_classify_point_direct_match_survives_real_structural_extras(rule):
    """A real Haxall point always carries `point`/`cur`/`dis`/`kind`/`unit`
    alongside the domain markers a rule cares about - those extras must
    never demote a clean match to a fallback (see the generic tag export
    hardening this rule set was built to survive)."""
    store = make_store()
    tags = {t: True for t in rule["tags"]}
    tags["point"] = True
    tags["cur"] = True
    point_uri = ingest_tags(store, f"test-mapping:{rule['brick_class']}-real", tags)

    outcome, matched = classify_point(store, point_uri, rules=RULES)

    assert (outcome, matched) == ("direct", rule["brick_class"])


def test_classify_point_defaults_to_load_rules_when_rules_omitted():
    """AUDIT.md/mutmut: every other test here passes rules=RULES explicitly,
    so classify_point's `if rules is None: rules = load_rules()` fallback
    (mapping.py:59-60) had 100% line coverage but zero mutation coverage -
    deleting the load_rules() call entirely still passed every test. This
    calls classify_point with rules genuinely omitted to actually exercise
    that default."""
    rule = RULES[0]
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:default-rules-path", {t: True for t in rule["tags"]})

    outcome, matched = classify_point(store, point_uri)

    assert (outcome, matched) == ("direct", rule["brick_class"])


def test_classify_point_falls_back_to_proj_for_partial_overlap():
    """A return air temp setpoint has no rule of its own, but shares everything
    the zone air temp setpoint rule measures and does (air, temp, sp), lacking only
    its location (zone): a PROJ extension of that class, the extra tags named,
    rather than dropped."""
    store = make_store()
    point_uri = ingest_tags(
        store, "test-mapping:return-sp",
        {"return": True, "air": True, "temp": True, "sp": True},
    )

    outcome, matched = classify_point(store, point_uri, rules=RULES)

    assert outcome == "fallback"
    assert matched == "Zone_Air_Temperature_Setpoint"
    proj_class = PROJ["Zone_Air_Temperature_Setpoint_Return"]
    assert (point_uri, RDF.type, proj_class) in store.graph
    assert (proj_class, RDFS.subClassOf, BRICK.Zone_Air_Temperature_Setpoint) in store.graph
    assert (proj_class, SKOS.definition, Literal("air, return, sp, temp")) in store.graph


@pytest.mark.parametrize(("tags", "want"), [
    # QA C10: these went under Discharge_Air_Temperature_Sensor / Zone_Air_Temperature_Sensor
    # as "..._His_Point_Pressure" for sharing discharge/air/sensor
    ({"discharge", "air", "pressure", "sensor", "his", "point"}, ("direct", "Supply_Air_Static_Pressure_Sensor")),
    ({"discharge", "air", "pressure", "sp", "his", "point"}, ("direct", "Supply_Air_Static_Pressure_Setpoint")),
    ({"filter", "pressure", "sensor", "his", "point"}, ("direct", "Filter_Differential_Pressure_Sensor")),
    ({"water", "pressure", "sensor", "his", "point"}, ("direct", "Water_Pressure_Sensor")),
    ({"zone", "air", "pressure", "sensor"}, ("direct", "Pressure_Sensor")),
    # water temperatures: before, `chilled water leaving temp sensor` fell back to
    # Zone_Air_Temperature_Sensor_Chilled_Leaving_Water
    ({"chilled", "water", "leaving", "temp", "sensor", "point"}, ("direct", "Chilled_Water_Supply_Temperature_Sensor")),
    ({"chilled", "water", "entering", "temp", "sensor"}, ("direct", "Chilled_Water_Return_Temperature_Sensor")),
    ({"hot", "water", "leaving", "temp", "sensor"}, ("direct", "Hot_Water_Supply_Temperature_Sensor")),
    ({"hot", "water", "entering", "temp", "sensor"}, ("direct", "Hot_Water_Return_Temperature_Sensor")),
    ({"condenser", "water", "leaving", "temp", "sensor"}, ("direct", "Leaving_Condenser_Water_Temperature_Sensor")),
    ({"condenser", "water", "entering", "temp", "sensor"}, ("direct", "Entering_Condenser_Water_Temperature_Sensor")),
    ({"hot", "water", "temp", "sensor"}, ("direct", "Water_Temperature_Sensor")),
    # the demo's other points (QA C10 follow-up): before C10 these fell back under the wrong class
    # (Discharge_Air_Temperature_Sensor_Flow, Fan_Status for a pump, Wind_Speed_Sensor for a fan)
    ({"discharge", "air", "flow", "sensor", "his", "point"}, ("direct", "Discharge_Air_Flow_Sensor")),
    ({"discharge", "air", "flow", "sp", "point"}, ("direct", "Discharge_Air_Flow_Setpoint")),
    ({"discharge", "air", "temp", "sp", "point"}, ("direct", "Discharge_Air_Temperature_Setpoint")),
    ({"discharge", "air", "fan", "speed", "sensor"}, ("direct", "Speed_Sensor")),
    ({"speed", "sensor", "point"}, ("direct", "Speed_Sensor")),  # a pump's: was Wind_Speed_Sensor_His_Point
    ({"weather", "wind", "speed", "sensor"}, ("direct", "Wind_Speed_Sensor")),
    ({"fan", "speed", "cmd"}, ("direct", "Fan_Speed_Command")),
    ({"enable", "cmd", "point"}, ("direct", "Enable_Command")),
    ({"run", "sensor", "point"}, ("direct", "Run_Status")),
    ({"fan", "run", "sensor"}, ("direct", "Fan_Status")),
    ({"occupied", "sensor"}, ("direct", "Occupancy_Sensor")),
    ({"gas", "flow", "sensor"}, ("direct", "Flow_Sensor")),
    ({"naturalGas", "flow", "sensor"}, ("direct", "Natural_Gas_Flow_Sensor")),
    ({"chilled", "water", "leaving", "temp", "sp"}, ("direct", "Leaving_Chilled_Water_Temperature_Setpoint")),
    ({"hot", "water", "leaving", "temp", "sp"}, ("direct", "Leaving_Hot_Water_Temperature_Setpoint")),
    ({"elec", "power", "sensor"}, ("direct", "Electric_Power_Sensor")),
    ({"elec", "volt", "sensor"}, ("direct", "Voltage_Sensor")),
    ({"elec", "pf", "sensor"}, ("direct", "Power_Factor_Sensor")),
    ({"heat", "cmd", "point"}, ("direct", "Heating_Command")),  # the demo office's rooftop units
    ({"cool", "cmd", "point"}, ("direct", "Cooling_Command")),
    # no Brick class says these: unmapped, not a temperature sensor with extra words
    ({"fire", "rate", "sensor"}, ("miss", None)),
    ({"load", "sensor"}, ("miss", None)),
    # a bare `temp sensor` says neither air nor water: unmapped, for review
    ({"temp", "sensor"}, ("miss", None)),
    # a quantity no rule measures is unmapped, not a temperature sensor with extra words
    ({"zone", "air", "sensor", "tvoc"}, ("miss", None)),
])
def test_a_fallback_never_crosses_quantity_or_point_function(tags, want):
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:" + "-".join(sorted(tags)), dict.fromkeys(tags, True))
    assert classify_point(store, point_uri, rules=RULES) == want
    for t in store.graph.objects(point_uri, RDF.type):
        assert "Air_Temperature" not in str(t) or "Air_Temperature" in str(want[1]), t


def test_classify_point_miss_becomes_unmapped():
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:mystery", {"someRandomTag": True})

    outcome, matched = classify_point(store, point_uri, rules=RULES)

    assert (outcome, matched) == ("miss", None)
    assert (point_uri, RDF.type, TD.UnmappedPoint) in store.graph


def test_reclassify_replaces_prior_direct_class_when_rules_change():
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:reclassify-1", {"zone": True, "air": True, "temp": True, "sensor": True})
    classify_point(store, point_uri, rules=RULES)  # -> Zone_Air_Temperature_Sensor

    # simulate a rules-file change: the exact same tag set now maps elsewhere
    new_rules = [{"tags": ["zone", "air", "temp", "sensor"], "brick_class": "Fan_Status"}]
    outcome, matched = reclassify(store, point_uri, rules=new_rules)

    assert (outcome, matched) == ("direct", "Fan_Status")
    assert (point_uri, RDF.type, BRICK.Fan_Status) in store.graph
    assert (point_uri, RDF.type, BRICK.Zone_Air_Temperature_Sensor) not in store.graph


def test_reclassify_from_direct_to_fallback_removes_old_direct_type():
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:reclassify-2", {"return": True, "air": True, "temp": True, "sp": True})
    old_rules = [{"tags": ["return", "air", "temp", "sp"], "brick_class": "Zone_Air_Temperature_Setpoint"}]
    classify_point(store, point_uri, rules=old_rules)
    assert (point_uri, RDF.type, BRICK.Zone_Air_Temperature_Setpoint) in store.graph

    # reclassify against the real rules, where this tag combo is only a fallback
    outcome, _matched = reclassify(store, point_uri, rules=RULES)

    assert outcome == "fallback"
    assert (point_uri, RDF.type, BRICK.Zone_Air_Temperature_Setpoint) not in store.graph
    proj_class = PROJ["Zone_Air_Temperature_Setpoint_Return"]
    assert (point_uri, RDF.type, proj_class) in store.graph


def test_reclassify_on_never_classified_point_behaves_like_classify_point():
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:reclassify-3", {"fan": True, "run": True, "sensor": True})
    outcome, matched = reclassify(store, point_uri, rules=RULES)
    assert (outcome, matched) == ("direct", "Fan_Status")


def test_reclassify_does_not_touch_non_classification_type_triples():
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:reclassify-4", {"zone": True, "air": True, "temp": True, "sensor": True})
    store.add_entity(point_uri, TD.RawPoint)  # unrelated type, asserted by ingest_reading in real usage
    classify_point(store, point_uri, rules=RULES)

    reclassify(store, point_uri, rules=RULES)  # same rules - re-asserts the same class

    assert (point_uri, RDF.type, TD.RawPoint) in store.graph  # untouched by reclassify
    assert (point_uri, RDF.type, BRICK.Zone_Air_Temperature_Sensor) in store.graph


def test_classify_point_prefers_most_specific_rule_when_multiple_subsets_match():
    """Synthetic rules where a shorter tag set is itself a subset of a
    longer one - both would qualify as a 'direct' match, and the longer
    (more specific) rule must win the tie-break."""
    store = make_store()
    synthetic_rules = [
        {"tags": ["zone", "sensor"], "brick_class": "Sensor"},
        {"tags": ["zone", "air", "temp", "sensor"], "brick_class": "Zone_Air_Temperature_Sensor"},
    ]
    point_uri = ingest_tags(
        store, "test-mapping:specificity-tiebreak",
        {"zone": True, "air": True, "temp": True, "sensor": True},
    )

    outcome, matched = classify_point(store, point_uri, rules=synthetic_rules)

    assert (outcome, matched) == ("direct", "Zone_Air_Temperature_Sensor")


def test_classify_point_with_fallback_is_classify_point_now():
    """The LLM hook moved to model_step (#182); pullers still call this name."""
    store = make_store()
    point_uri = ingest_tags(store, "test-mapping:fallback-none", {"someRandomTag": True})

    assert classify_point_with_fallback(store, point_uri, rules=RULES) == ("miss", None)
    assert (point_uri, RDF.type, TD.UnmappedPoint) in store.graph
