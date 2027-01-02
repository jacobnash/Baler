"""
Shared setup for the OpenAPI contract tests (test_*_openapi.py) - see
PLAN.md Stage 1.3. AUDIT.md's jscpd pass found this exact
schema-validation helper duplicated verbatim across files; extracted
here so a future OpenAPI-contract-test file doesn't have to copy it a
sixth time. Not a place for per-service fixtures (live_server, DB pool
setup, etc.) - each service's handler takes different constructor args,
and forcing those into one shared fixture would trade a small amount of
duplication for real coupling between otherwise-independent test files.
"""

import yaml
from jsonschema.validators import validator_for
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012


def load_spec(path: str) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def assert_matches_schema(instance, schema: dict, spec: dict) -> None:
    resource = Resource.from_contents(spec, default_specification=DRAFT202012)
    registry = Registry().with_resource(uri="spec", resource=resource)
    if "$ref" in schema and schema["$ref"].startswith("#"):
        schema = {"$ref": f"spec{schema['$ref']}"}
    validator_cls = validator_for(schema)
    validator_cls(schema, registry=registry).validate(instance)


# --- shared-DB hygiene for integration tests ---------------------------------
#
# Site scoping (#16) switches on for the whole database the moment any site
# has a topic prefix: from then on a caller with no token sees nothing. Many
# integration tests read without a token, so one test that leaves a prefixed
# site behind silently empties every later test's results (CI's integration
# job was red from fd6d208 to the fix for exactly this). After each
# integration test, sites it created keep no prefixes, with a warning naming
# the test, so a leak can't spread.

import warnings

import pytest

# --- who writes the graph in a test ------------------------------------------
#
# A single-node App's graph refuses a write by no caller and no named machine path (baler.single.write_guard).
# A test's own code (its setup, and the functions it calls directly) is one more machine path, "test"; a
# request a test sends is its caller's, as in production, and a thread the app starts names its own path.
try:
    from baler.single import write_guard as _write_guard

    _write_guard.MACHINES.setdefault("test", "a test's own setup and the functions it calls directly")
    _write_guard.CTX.set(_write_guard.Writer("test"))
except ImportError:
    pass
else:
    # A thread a test starts itself is the test's too (a new thread starts with no context); one the app starts
    # (from src/) is not: it names its own machine path, as in production (test_single_write_guard checks each).
    import contextvars as _cv
    import sys as _sys
    import threading as _th
    from pathlib import Path as _Path

    _TESTS = str(_Path(__file__).resolve().parent)
    _init, _run = _th.Thread.__init__, _th.Thread.run

    def _thread_init(self, *a, **k):
        _init(self, *a, **k)
        f = _sys._getframe(1)
        while f is not None and f.f_code.co_filename.endswith("threading.py"):
            f = f.f_back  # a Thread subclass's own __init__
        self._baler_ctx = _cv.copy_context() if f is not None and f.f_code.co_filename.startswith(_TESTS) else None

    def _thread_run(self):
        ctx = getattr(self, "_baler_ctx", None)
        return ctx.run(_run, self) if ctx is not None else _run(self)

    _th.Thread.__init__, _th.Thread.run = _thread_init, _thread_run


def _site_ids(conn) -> set[str] | None:
    try:
        return {r[0] for r in conn.execute("SELECT id FROM sites").fetchall()}
    except Exception:  # noqa: BLE001 - no sites table yet, or no DB: nothing to guard
        return None


@pytest.fixture(autouse=True, scope="session")
def _a_tests_own_writes_are_its_setup():
    """A write of stored readings under no writer is refused (history.Unattributed, review 4 of c20b640, M1). A
    test's own setup (history.write_point_values in the test, a tick it drives) writes in the test's thread as
    "test setup", an engine writer: no policy, no audit (for the whole session, so a module's fixture's setup too).
    A request's thread, and a loop's, start without it, as in production; a test of what runs under no writer sets
    WRITER to None itself."""
    try:
        from baler.single import history
    except Exception:  # noqa: BLE001 - the single-node extra not installed: nothing to name
        yield
        return
    tok = history.WRITER.set({"kind": "engine", "admin": False, "actor": "test setup", "ip": None})
    yield
    history.WRITER.reset(tok)


@pytest.fixture(autouse=True)
def _close_consoles_a_test_left_open():
    """A test's app that is never closed (a fixture that failed in setup, a test without close) would keep its
    console's warm worker processes until the pytest worker exits: a full suite piled up dozens of them, gigabytes.
    After each test (its own fixtures torn down first), close every console it made. A closed console still runs
    scripts, with no warm pool, so an app a module fixture shares keeps working."""
    try:
        from baler.single import script
    except Exception:  # noqa: BLE001 - the single-node extra not installed: nothing to close
        yield
        return
    before = set(map(id, script.CONSOLES))
    yield
    for c in list(script.CONSOLES):
        if id(c) not in before and not c.closed:
            c.close()


@pytest.fixture(autouse=True)
def _no_leaked_site_prefixes(request):
    if request.node.get_closest_marker("integration") is None:
        yield
        return
    try:
        from baler.timeseries import connect

        conn = connect()
    except Exception:  # noqa: BLE001 - DB unreachable: the test itself will say so
        yield
        return
    before = _site_ids(conn)
    try:
        yield
    finally:
        try:
            if before is not None:
                leaked = conn.execute(
                    "UPDATE sites SET topic_prefixes = '{}' WHERE cardinality(topic_prefixes) > 0 "
                    "AND NOT (id = ANY(%s)) RETURNING name",
                    (list(before),),
                ).fetchall()
                if leaked:
                    warnings.warn(
                        f"{request.node.nodeid} left site(s) {[r[0] for r in leaked]} with topic prefixes; "
                        "cleared them so later tests aren't scoped (clean up in the test's teardown)",
                        stacklevel=1,
                    )
        except Exception as exc:  # noqa: BLE001 - the guard must never fail a test itself
            warnings.warn(f"site-prefix guard skipped: {exc!r}", stacklevel=1)
        conn.close()


# --- CI sharding (#27) ---------------------------------------------------------
# BALER_SHARD=i/n keeps only shard i of n (whole files, so module-scoped
# fixtures stay together), so n CI jobs split the integration suite (each with
# its own stack) and the unit suite. Shards are balanced by estimated duration.


# Seconds per file. The integration files' were measured from CI's log
# timestamps (run 42376887272, the gap between consecutive per-file progress
# lines); the unit files' on a local run (below). Every file not listed counts
# SECONDS_PER_TEST per test. Re-measure when a shard gets slow.
SLOW_FILES = {
    "tests/test_single_finding_says.py": 12.0,
    "tests/test_single_clinical_readers.py": 55.0,  # measured locally (#408): each reader over a served app, exports  # measured locally: a browser check, the repair link's clear check
    "tests/test_gateway_auth.py": 50.0,  # waits out the gateway's 30 s revocation poll
    "tests/test_restore_drill.py": 40.0,
    "tests/test_single_rule_authoring.py": 55.0,  # measured locally (45 s, before the Recalculate browser check): each place's runtime walked, browser checks
    "tests/test_restore_drill_offsite.py": 45.0,  # source stack, backup + upload, drill from the bucket  # measured locally (38 s): two scratch stacks, backup, restore, compare
    "tests/test_haystack_conformance.py": 17.0,
    "tests/test_schema_upgrade.py": 10.0,  # measured locally: scratch databases, one per release built by its own code
    "tests/test_his_route.py": 10.5,
    "tests/test_site_scoping_integration.py": 9.0,
    "tests/test_broker_accounts.py": 7.5,
    "tests/test_rollup_views.py": 7.5,
    "tests/test_tags_route.py": 5.5,
    "tests/test_validate_openapi.py": 5.0,
    "tests/test_e2e_journey.py": 4.5,
    "tests/test_auth_openapi.py": 4.5,
    "tests/test_history_routes.py": 4.0,
    "tests/test_derivation_openapi.py": 4.0,
    "tests/test_openapi.py": 4.0,
    "tests/test_haystack_brick_e2e.py": 3.5,
    "tests/test_auth.py": 3.0,
    "tests/test_webhooks.py": 2.5,
    # Unit files (-m "not integration") whose time is far from SECONDS_PER_TEST
    # per test: serial seconds from full local runs (-n 2), measured the way
    # scripts/ci/shard_seconds.py does. Without these the four unit shards got
    # equal test counts and took 6 to 35 minutes. tests/test_ci_shards.py splits
    # by these weights and fails if the shards are then uneven by the measured
    # seconds in tests/shard_seconds.json. Neither sees a file that got slow
    # since that json was written: the unit job's log lists its slowest tests.
    # Even shards still finish minutes apart: one hosted runner takes up to 1.9x
    # as long as another over the same test, so before changing a weight compare
    # a test with itself in another run (#448).
    "tests/test_single_calc_late_equivalence.py": 515.0,
    "tests/test_hs_selection.py": 420.0,
    "tests/test_single_command_markers.py": 401.0,
    "tests/test_rule_engine_review.py": 381.0,
    "tests/test_single_demo.py": 327.0,
    "tests/test_single_calcs_due.py": 292.0,
    "tests/test_single_findings_judgeable.py": 207.0,
    "tests/test_single_findings_dates.py": 57.0,  # measured locally: rule packs replayed and judged on a served site
    "tests/test_single_findings_window.py": 36.0,  # measured locally: the same, with readings drawn for the charts
    "tests/test_single_findings_actions.py": 36.0,  # measured locally: one browser run per finding dialog
    "tests/test_single_findings_bulk.py": 42.0,  # measured locally: a browser run, a served app per test (#572)
    "tests/test_single_state_carry.py": 21.0,  # measured locally: a served site, each action read on four pages, a browser run
    "tests/test_single_window_quiet_reads_442.py": 12.0,  # measured locally: three small sites built and read
    "tests/test_single_demo_fast.py": 191.0,
    "tests/test_single_calcs_periods.py": 154.0,
    "tests/test_hs_decisions.py": 131.0,
    "tests/test_single_niagara.py": 129.0,
    "tests/test_single_calcs_runaway.py": 120.0,
    "tests/test_rule_engine_audit.py": 111.0,
    "tests/test_single_calcs_chunks.py": 103.0,
    "tests/test_single_writes_audit.py": 99.0,
    "tests/test_single_records.py": 81.0,
    "tests/test_single_ui_browser.py": 73.0,
    "tests/test_single_calclib.py": 71.0,
    "tests/test_single_history_writers.py": 71.0,
    "tests/test_single_kpis.py": 71.0,
    "tests/test_single_output_marks_walk.py": 70.0,
    "tests/test_single_writes.py": 64.0,
    "tests/test_single_kpi_rollup_review.py": 62.0,
    "tests/test_single_access.py": 61.0,
    "tests/test_single_stale_sensor_72h.py": 61.0,
    "tests/test_single_calcui.py": 58.0,
    "tests/test_single_calc_identity_legacy.py": 180.0,  # measured locally: builds a pre-#414 install by running that code
    "tests/test_single_mqtt_broker_regressions.py": 56.0,
    "tests/test_audit_followups.py": 50.0,
    "tests/test_single_kpi_rollup_walk.py": 49.0,
    "tests/test_single_calcs_each.py": 45.0,
    "tests/test_single_field_connectors.py": 45.0,
    "tests/test_single_bacnet_proof.py": 85.0,  # a real driver and a simulated device: waits out polls and alarms
    "tests/test_single_findings_pack_history.py": 76.0,  # measured locally: rule packs replayed over a site's history
    "tests/test_single_users.py": 35.0,
    "tests/test_single_mqtt.py": 33.0,
    "tests/test_single_routes.py": 31.0,
    "tests/test_single_sources.py": 31.0,
    "tests/test_single_kpi_rollup.py": 30.0,
    "tests/test_single_signed_commands.py": 29.0,
    "tests/test_single_calc_identity.py": 20.0,  # measured locally, alone
    "tests/test_single_roles.py": 10.0,
    "tests/test_haystack_type_matrix.py": 7.0,
    "tests/test_single_bad_input.py": 6.0,
    "tests/test_single_never_sum.py": 2.0,
    "tests/test_axon_convert.py": 1.0,
    "tests/test_axon_parser.py": 1.0,
    "tests/test_axon_runtime.py": 1.0,
    "tests/test_haxall_filter_vectors.py": 1.0,
    "tests/test_hisquery.py": 1.0,
    "tests/test_mapping.py": 1.0,
}
SECONDS_PER_TEST = 0.4


def _shard_files(counts: dict[str, int], total: int) -> list[set[str]]:
    """Greedy: heaviest file first, each into the currently lightest shard."""
    weight = {f: SLOW_FILES.get(f, n * SECONDS_PER_TEST) for f, n in counts.items()}
    shards: list[set[str]] = [set() for _ in range(total)]
    load = [0.0] * total
    for f in sorted(weight, key=lambda f: (-weight[f], f)):
        i = load.index(min(load))
        shards[i].add(f)
        load[i] += weight[f]
    return shards


# trylast: after pytest's own -m/-k deselection, so the shards are balanced
# over the tests that will actually run (not every test in each file).
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    import os
    from collections import Counter

    spec = os.environ.get("BALER_SHARD", "").strip()
    if not spec:
        return
    index, total = (int(x) for x in spec.split("/"))
    counts = Counter(item.nodeid.split("::")[0] for item in items)
    mine = _shard_files(dict(counts), total)[index - 1]
    keep = [item for item in items if item.nodeid.split("::")[0] in mine]
    dropped = [item for item in items if item.nodeid.split("::")[0] not in mine]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
        items[:] = keep
