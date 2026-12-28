"""Every script the browser loads parses (#466: one bracket too many in static/app.js stopped every page loading,
and the browser tests that would have shown it skip without Playwright). Needs node only, not a browser."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "src" / "baler" / "single" / "static"
NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="node isn't installed")
@pytest.mark.parametrize("name", sorted(p.name for p in STATIC.glob("*.js")))
def test_each_static_script_parses(name):
    r = subprocess.run([NODE, "--check", str(STATIC / name)], capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
