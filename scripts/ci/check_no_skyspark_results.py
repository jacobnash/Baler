"""Fail if a tracked file states SkySpark results.

Naming SkySpark is fine (a product, a migration source, a compatibility
target). Publishing how SkySpark performed or behaved in our own runs is
not: timings, scores, benchmark numbers, side-by-side results.

Rule, per line of every file `git ls-files` lists (this script excepted):
a line fails if it
  - names an internal SkySpark test setup or its captured output
    (skyspark405, myskyspark, sn-skyspark, skyspark_zinc, SKYSPARK_API), or
  - says "SkySpark" and, on the same line, a measured number (a value
    with ms, s, sec, x, %, or a /s rate) or a result word (benchmark,
    faster, slower, speedup, timing, timed, score, side-by-side, U+FFFD).

    python scripts/ci/check_no_skyspark_results.py [path ...]

Exit 1 with the offending lines, 0 when clean. Paths default to every
tracked file.
"""

import re
import subprocess
import sys
from pathlib import Path

PRIVATE = re.compile(r"skyspark405|myskyspark|sn-skyspark|skyspark_zinc|skyspark_api", re.IGNORECASE)
NAMED = re.compile(r"skyspark", re.IGNORECASE)
RESULT = re.compile(
    r"\d+(\.\d+)?\s?(ms|s|sec|seconds|x|×|%|[a-z]*/s)\b"
    r"|\b(benchmark\w*|faster|slower|speed-?up|timings?|timed|scores?|side-by-side)\b|U\+FFFD",
    re.IGNORECASE,
)
SELF = Path(__file__).resolve()


def offending(path: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return []  # binary or unreadable: not prose
    return [f"{path}:{n}: {line.strip()[:200]}" for n, line in enumerate(text.splitlines(), 1)
            if PRIVATE.search(line) or (NAMED.search(line) and RESULT.search(line))]


def main(argv: list[str]) -> int:
    paths = argv or subprocess.run(["git", "ls-files"], capture_output=True, text=True, check=True).stdout.split("\n")
    hits = [h for p in paths if p and Path(p).resolve() != SELF and Path(p).is_file() for h in offending(Path(p))]
    for h in hits:
        print(h)
    if hits:
        print(f"{len(hits)} line(s) state SkySpark results; see scripts/ci/check_no_skyspark_results.py")
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
