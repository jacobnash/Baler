"""scripts/ci/test_selection.py: the path rules of the report-only test
selection. What the coverage map cannot place must run everything."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "test_selection", Path(__file__).resolve().parents[1] / "scripts" / "ci" / "test_selection.py")
sel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sel)


def test_path_rules():
    ui = {"tests/test_single_ui.py", "tests/test_single_ui_browser.py"}
    # a static file selects the UI tests, and (the real tests/ tree) every test file that names it
    why, must = sel.place(["src/baler/single/static/style.css"])
    assert why is None and ui <= must and "tests/test_query_values.py" not in must
    assert sel.place(["src/baler/single/static/x.css"], naming=lambda name: []) == (None, ui)
    # what the map cannot place: run everything, and say which path
    for path in ["pyproject.toml", ".github/workflows/ci.yml", "requirements.txt", "tests/conftest.py",
                 "rules/haystack_to_brick.yaml", "scripts/backup.py", "data.xyz", "Dockerfile"]:
        why, must = sel.place(["tests/cx_fixtures.py", path])
        assert why and path in why and not must, path
    assert sel.place(["tests/golden/report.html"], naming=lambda name: []) == (None, {"tests/test_commissioning_report_golden.py"})
    # a changed test file selects itself; a tests/ helper the map places selects nothing by rule
    assert sel.place(["tests/test_units.py", "tests/deploy/test_single_deploy.py", "tests/cx_fixtures.py"]) == (
        None, {"tests/test_units.py", "tests/deploy/test_single_deploy.py"})


# Tests a coverage map cannot tie to the source they check: they read it as text, or run it in another process.
READ_SOURCE = [
    "query_values", "sparql_terms", "single_write_guard", "single_db_connections", "single_alarm_ids", "rule_engine_review",
    "single_command_markers", "single_findings_judgeable", "single_kpi_rollup", "axon_parser", "single_codedoors", "hs_decisions",
]
RUN_SOURCE = ["single_node", "single_niagara", "baler_fn"]


def test_a_source_change_selects_the_tests_that_read_or_run_source():
    expected = {f"tests/test_{name}.py" for name in READ_SOURCE + RUN_SOURCE}
    for path in ["src/baler/single/db.py", "src/baler/a_new_module_nothing_imports.py"]:  # changed; brand new
        why, must = sel.place([path])
        assert why is None and expected <= must, sorted(expected - must)
        assert "tests/test_units.py" not in must  # not every test file
    assert sel.place(["src/baler/units.py"], source_readers=lambda: {"tests/test_x.py"}) == (None, {"tests/test_x.py"})
    assert sel.place(["todo/notes.md"]) == (None, set())
