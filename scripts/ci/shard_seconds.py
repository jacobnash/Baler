"""Measured serial seconds per test file, for tests/shard_seconds.json.

    python scripts/ci/shard_seconds.py LOG > tests/shard_seconds.json

LOG has one line per finished test from a whole unit run under pytest-xdist
(`pytest -m "not integration" -n 2`), written by a pytest_runtest_logfinish
hook: `HH:MM:SS <worker> ... <nodeid>`, the worker being PYTEST_XDIST_WORKER
(gw0, gw1, ...). Lines whose worker is `-` (the controller's copy) are skipped.
A test's time is the gap since the same worker's previous finish, so setup,
teardown and fixtures count; seconds are summed per file and rounded.

tests/conftest.py's SLOW_FILES holds the weights CI's shards are split by;
tests/test_ci_shards.py checks that split against these measured seconds.
"""

import json
import sys
from collections import Counter
from pathlib import Path

seconds: Counter[str] = Counter()
last: dict[str, int] = {}
for line in Path(sys.argv[1]).read_text().splitlines():
    parts = line.split(" ", 5)
    stamp, worker, nodeid = parts[0], parts[1], parts[5]
    if worker == "-":
        continue
    h, m, s = (int(x) for x in stamp.split(":"))
    now = h * 3600 + m * 60 + s
    if worker in last:
        seconds[nodeid.split("::")[0]] += (now - last[worker]) % 86400  # a run may cross midnight
    last[worker] = now
json.dump({f: seconds[f] for f in sorted(seconds)}, sys.stdout, indent=0)
print()
