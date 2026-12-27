"""CI's unit shards (tests/conftest.py, BALER_SHARD), split by SLOW_FILES' weights, are even by measured time."""

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import conftest

UNIT_SHARDS = 4  # .github/workflows/ci.yml, unit-shard matrix
# Serial seconds per file: one whole local unit run, or CI's runner where a file is slower there.
# scripts/ci/shard_seconds.py writes it.
MEASURED = json.loads((Path(__file__).parent / "shard_seconds.json").read_text())


def test_unit_shards_lose_no_file_and_are_even_by_measured_seconds():
    env = {k: v for k, v in os.environ.items() if k != "BALER_SHARD" and not k.startswith("PYTEST_")}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "not integration", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=Path(__file__).parent.parent, env=env, capture_output=True, text=True, check=False,
    ).stdout
    counts = Counter(line.split("::")[0] for line in out.splitlines() if "::" in line)
    assert len(counts) > 100, out[-2000:]

    shards = conftest._shard_files(dict(counts), UNIT_SHARDS)
    # a file in no shard is tests CI silently stops running
    assert sorted(f for s in shards for f in s) == sorted(counts)

    # The split is by the weights; the load is what was measured (a file measured since never: its
    # weight). 1.05 when written. Past 1.25 a weight is missing, mistyped or stale: set SLOW_FILES
    # from shard_seconds.json, regenerating that first if the suite has changed.
    load = [
        sum(MEASURED.get(f, conftest.SLOW_FILES.get(f, counts[f] * conftest.SECONDS_PER_TEST)) for f in s)
        for s in shards
    ]
    assert max(load) <= 1.25 * min(load), [round(x) for x in load]
