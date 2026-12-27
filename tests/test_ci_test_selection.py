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


def test_a_source_change_outside_every_worker_selects_the_tests_that_read_or_run_source():
    expected = {f"tests/test_{name}.py" for name in READ_SOURCE + RUN_SOURCE}
    outside = "src/baler/lifecycle/routes.py"
    assert outside not in sel.worker_modules()
    why, must = sel.place([outside])
    assert why is None and expected <= must, sorted(expected - must)
    assert "tests/test_units.py" not in must  # not every test file
    assert sel.place(["src/baler/units.py"], source_readers=lambda: {"tests/test_x.py"}, worker_modules=dict) == (None, {"tests/test_x.py"})


def test_which_test_files_read_or_run_source():
    text = {
        "tests/test_getsource.py": "inspect.getsource(f)", "tests/test_lines.py": "getsourcelines(f)",
        "tests/test_parse.py": "ast.parse(s)", "tests/test_walk.py": "for n in ast.walk(t): pass",
        "tests/test_popen.py": "subprocess.run(cmd)", "tests/test_tree.py": "ROOT / 'src' / 'baler'",
        "tests/starts_things.py": "import multiprocessing",  # a helper: the test files that name it count
        "tests/test_uses_helper.py": "from starts_things import go", "tests/test_plain.py": "assert 1 + 1 == 2",
        "tests/conftest.py": "import subprocess",
    }
    assert sel.source_readers(text) == {f"tests/test_{n}.py" for n in ["getsource", "lines", "parse", "walk", "popen", "tree", "uses_helper"]}


def test_source_a_worker_process_runs_means_run_everything():
    # src starts children (script.py: -m baler.single.runner; mqtt_listener.py: itself); what only they run, no map sees
    workers = sel.worker_modules()
    assert workers["src/baler/single/runner.py"] == "baler.single.runner"
    for path in ["src/baler/single/sandbox.py", "src/baler/single/runner.py", "src/baler/mqtt_listener.py"]:
        assert path in workers
        why, must = sel.place([path, "tests/test_units.py"])
        assert why and path in why and "worker" in why and not must
    # every file under src/ that starts a process is described, or everything runs
    assert set(sel.STARTS_A_PROCESS) == {p.relative_to(sel.REPO).as_posix() for p in (sel.REPO / "src").rglob("*.py") if sel._reads(p)[4]}
    # a module added or deleted: packages list their modules, so run everything
    for path in ["src/baler/lifecycle/new_module.py", "src/baler/lifecycle/routes.py"]:
        why, must = sel.place([path], added_or_deleted={path})
        assert why and "added or deleted" in why and not must
    # and when the closure cannot be worked out
    def broken():
        raise RuntimeError("x.py starts a process")
    assert "could not be worked out" in sel.place(["src/baler/units.py"], worker_modules=broken)[0]
