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
        why, must = sel.place(["src/baler/units.py", path])
        assert why and path in why and not must, path
    # a changed test file selects itself; Python the map places selects nothing by rule
    assert sel.place(["tests/test_units.py", "tests/deploy/test_single_deploy.py", "src/baler/units.py", "tests/cx_fixtures.py"]) == (
        None, {"tests/test_units.py", "tests/deploy/test_single_deploy.py"})
    assert sel.place(["todo/notes.md"]) == (None, set())
