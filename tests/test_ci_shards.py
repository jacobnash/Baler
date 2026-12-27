"""CI's unit shards (tests/conftest.py, BALER_SHARD) stay balanced by measured time."""

import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import conftest

UNIT_SHARDS = 4  # .github/workflows/ci.yml, unit-shard matrix


def test_unit_shards_cover_every_file_once_and_stay_balanced():
    env = {k: v for k, v in os.environ.items() if k != "BALER_SHARD" and not k.startswith("PYTEST_")}
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "not integration", "--collect-only", "-q", "-p", "no:cacheprovider"],
        cwd=Path(__file__).parent.parent, env=env, capture_output=True, text=True, check=False,
    ).stdout
    counts = Counter(line.split("::")[0] for line in out.splitlines() if "::" in line)
    assert len(counts) > 100, out[-2000:]

    shards = conftest._shard_files(dict(counts), UNIT_SHARDS)
    assert sorted(f for s in shards for f in s) == sorted(counts)  # each file in exactly one shard

    load = [sum(conftest.SLOW_FILES.get(f, counts[f] * conftest.SECONDS_PER_TEST) for f in s) for s in shards]
    # 1.00 by weight when written (1.08 by measured seconds). Past 1.1, one file outweighs a whole
    # shard: split that file, or add a shard.
    assert max(load) <= 1.1 * min(load), load
