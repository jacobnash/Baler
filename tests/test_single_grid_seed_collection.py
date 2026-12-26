"""The cadence grid's seed is in its test ids, so every xdist worker of one run must pick the same seed.

A seed from the clock alone differs when two workers import the module in different seconds; xdist then
refuses the run ("Different tests were collected between gw0 and gw1"). Workers of one run share
PYTEST_XDIST_TESTRUNUID, so the seed comes from it when it is set.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TESTS = Path(__file__).resolve().parent

_PROBE = """
import sys, time
sys.path.insert(0, {tests!r})
real = time.time
time.time = lambda: real() + {shift}
import test_single_calcs_periods as m
print(m.GRID_SEED)
"""


def _seed(shift: int, env: dict[str, str]) -> str:
    out = subprocess.run([sys.executable, "-c", _PROBE.format(tests=str(TESTS), shift=shift)],
                         env=env, capture_output=True, text=True, timeout=300, check=True)
    return out.stdout.strip().splitlines()[-1]


def test_workers_of_one_run_pick_the_same_grid_seed_whatever_second_they_import_in():
    env = {k: v for k, v in os.environ.items() if k != "VALIDITY_GRID_SEED"}
    env["PYTEST_XDIST_TESTRUNUID"] = "0123456789abcdef0123456789abcdef"
    assert _seed(0, env) == _seed(7, env)


def test_another_run_can_pick_another_seed_and_the_env_override_still_wins():
    env = {k: v for k, v in os.environ.items() if k != "VALIDITY_GRID_SEED"}
    env["PYTEST_XDIST_TESTRUNUID"] = "0123456789abcdef0123456789abcdef"
    a = _seed(0, env)
    env["PYTEST_XDIST_TESTRUNUID"] = "fedcba9876543210fedcba9876543210"
    assert _seed(0, env) != a
    env["VALIDITY_GRID_SEED"] = "7966"
    assert _seed(0, env) == "7966"
