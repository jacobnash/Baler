"""Report which unit tests a change can affect. Report only: nothing reads
this script's answer to decide what CI runs (.github/workflows/test-selection.yml).

Two parts make the answer:

1. The path rules below (`place`), for what a coverage map cannot see.
2. pytest-testmon's map of which lines each test ran, built on main by the
   same workflow, one file per unit shard. testmon cannot merge the files,
   so each is asked in turn; a test only one file knows is "new" to the
   others, so the tests the change affects are those every file selects.

    python scripts/ci/test_selection.py --maps DIR [--base REV]

Writes Markdown to $GITHUB_STEP_SUMMARY (and stdout). With no map files in
DIR it says so and still reports what the path rules decide.
"""

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path, PurePosixPath

REPO = Path(__file__).resolve().parents[2]

# --- the path rules -----------------------------------------------------------
#
# A changed path is, in this order:
#   ignored            ci.yml does not run for it either
#   a conftest.py      test infrastructure: run everything
#   a test file        runs itself
#   under READ_BY      a file tests read: those tests run, and every test file
#                      that names the changed file
#   Python under src/  the map places it, as far as the test's own process ran
#                      it; SOURCE_READERS run too: the test files that read
#                      source as text or start it in another process, which
#                      a coverage map never sees (a new file no test imports
#                      is one more such case)
#   Python under tests/   a helper tests import: the map places it
#   anything else      run everything (build and CI config, requirements,
#                      scripts tests start as a subprocess, data the code
#                      loads, file types nobody has written a rule for)
IGNORED = ("todo/",)
READ_BY = {
    "src/baler/single/static/": ["tests/test_single_ui.py", "tests/test_single_ui_browser.py"],
    "tests/golden/": ["tests/test_commissioning_report_golden.py"],
}
# What marks a test file as reading source or running it elsewhere: it starts a
# process, inspects or parses source, or names the src tree or a module's file.
# Broad on purpose: a file wrongly matched only runs when it need not have.
SOURCE_READER = re.compile(
    r"subprocess|Popen|sys\.executable|multiprocessing|inspect\.getsource|getsourcelines|\bast\.(parse|walk)"
    r"""|["']src["']|/src/|src/baler|\bSRC\b|\.__file__""")


def is_test_file(path: str) -> bool:
    return path.startswith("tests/") and PurePosixPath(path).match("test_*.py")


def naming(name: str) -> list[str]:
    """Test files whose source names `name` (a changed file's base name)."""
    return [p.relative_to(REPO).as_posix() for p in sorted((REPO / "tests").rglob("test_*.py"))
            if name in p.read_text(encoding="utf-8", errors="replace")]


def source_readers() -> set[str]:
    """Test files matching SOURCE_READER, and those naming a tests/ helper module that does."""
    text = {p: p.read_text(encoding="utf-8", errors="replace") for p in (REPO / "tests").rglob("*.py")}
    hit = {p for p, s in text.items() if SOURCE_READER.search(s)}
    helpers = [p.stem for p in hit if not p.name.startswith("test_") and p.name != "conftest.py"]
    hit |= {p for p, s in text.items() if any(re.search(rf"\b{h}\b", s) for h in helpers)}
    return {p.relative_to(REPO).as_posix() for p in hit if p.name.startswith("test_")}


def place(changed: list[str], naming=naming, source_readers=source_readers) -> tuple[str | None, set[str]]:
    """(why everything must run, or None; the test files the rules select)."""
    must: set[str] = set()
    for path in changed:
        name = PurePosixPath(path).name
        if path.startswith(IGNORED):
            continue
        if name == "conftest.py":
            return f"test infrastructure changed: {path}", set()
        if is_test_file(path):
            must.add(path)
            continue
        rule = next((prefix for prefix in READ_BY if path.startswith(prefix)), None)
        if rule:
            must.update(READ_BY[rule])
            must.update(naming(name))
            continue
        if path.endswith(".py") and path.startswith("src/"):
            must.update(source_readers())
            continue
        if path.endswith(".py") and path.startswith("tests/"):
            continue
        return f"no rule places {path}", set()
    return None, must


# --- the report ---------------------------------------------------------------


def collect(*args: str, **env: str) -> set[str]:
    """Node ids of the unit tests pytest would run with `args`; nothing is run."""
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "-m", "not integration", "--collect-only", "-q", "-p", "no:cacheprovider", *args],
        cwd=REPO, env={**os.environ, **env}, capture_output=True, text=True, check=False,
    )
    if out.returncode not in (0, 5):  # 5: nothing collected, every test deselected
        print(out.stdout[-3000:], out.stderr[-3000:], sep="\n", file=sys.stderr)
        raise RuntimeError(f"collection failed (pytest exit {out.returncode})")
    return {line for line in out.stdout.splitlines() if line.startswith("tests/") and "::" in line}


def packages() -> set[str]:
    out = subprocess.run([sys.executable, "-m", "pip", "freeze", "--exclude-editable"], capture_output=True, text=True, check=True)
    return {line for line in out.stdout.splitlines() if line and not line.startswith("baler")}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--maps", type=Path, required=True, help="directory of shard-*.testmondata (and commit-*, freeze-*.txt)")
    ap.add_argument("--base", default="HEAD^1", help="diff base; a pull request's merge commit has the target branch as HEAD^1")
    args = ap.parse_args()

    changed = subprocess.run(["git", "diff", "--name-only", "--no-renames", "-z", args.base, "HEAD"],
                             cwd=REPO, capture_output=True, text=True, check=True).stdout.split("\0")
    changed = [p for p in changed if p]
    everything_because, must = place(changed)
    readers = source_readers() & must if any(p.startswith("src/") and p.endswith(".py") for p in changed) else set()
    try:
        every = collect("-p", "no:testmon")
    except RuntimeError as e:  # a selective run could not know what to run either
        everything_because, every = everything_because or str(e), set()
    by_rule = {t for t in every if t.split("::")[0] in must}

    maps = sorted(args.maps.glob("shard-*.testmondata"))
    by_map: set[str] | None = None
    notes: list[str] = []
    if maps:
        try:
            for m in maps:  # testmon writes to the file even with --testmon-nocollect: these are throwaway copies
                picked = collect("--testmon-nocollect", "--testmon-forceselect", TESTMON_DATAFILE=str(m))
                by_map = picked if by_map is None else by_map & picked
        except RuntimeError as e:
            everything_because, by_map = everything_because or f"{e}, with a map", set()
        commits = sorted({p.read_text().strip()[:10] for p in args.maps.glob("commit-*")})
        notes.append(f"Map: {len(maps)} shard file(s), built on main at {', '.join(commits) or 'an unrecorded commit'}. "
                     "testmon compares file contents with the map, so changes on main since then count too.")
        notes.append(f"The map alone selects **{len(by_map or ())}** tests; the path rules add "
                     f"**{len(by_rule - (by_map or set()))}** more.")
        then = {line for p in args.maps.glob("freeze-*.txt") for line in p.read_text().splitlines() if line and not line.startswith("baler")}
        drift = sorted(then ^ packages()) if then else []
        if drift:
            notes.append(f"Installed packages differ from the map's ({len(drift)} lines, e.g. `{'`, `'.join(drift[:6])}`). "
                         "testmon selects everything when a package's major.minor version changes.")
    else:
        notes.append("**No map yet.** Nothing has been built on main (the scheduled `map` job of this workflow, "
                     "or Actions -> Test selection -> Run workflow), so only the path rules are reported.")

    if everything_because:
        would = every
    elif by_map is None:
        would = None
    else:
        would = by_map | by_rule
    files = Counter(t.split("::")[0] for t in (would if would is not None else by_rule))

    out = ["## Test selection (report only)", "",
           "CI ran every test as usual. This says what a selective run would have run; nothing reads it.", ""]
    if not every:
        out.append("**Would run every unit test**: they could not be counted.")
    elif would is None:
        out.append(f"**Unknown without a map**; the path rules alone select {len(by_rule)} of {len(every)} unit tests.")
    else:
        out.append(f"**Would run {len(would)} of {len(every)} unit tests** ({len(files)} files).")
    out += ["",
            f"- Changed files against `{args.base}`: {len(changed)}",
            f"- Run everything: {'**yes**, ' + everything_because if everything_because else 'no rule asked for it'}",
            f"- Test files the path rules select: {len(must)}",
            f"- Of those, added because they read source as text or run it in another process (the map cannot see that): {len(readers)}",
            *(f"- {n}" for n in notes),
            "- Integration tests are not in the map: a selective run would still run all of them.",
            "", "<details><summary>Selected test files</summary>", "",
            *(f"- `{f}` ({n})" for f, n in sorted(files.items())),
            "", "</details>", ""]
    text = "\n".join(out)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
