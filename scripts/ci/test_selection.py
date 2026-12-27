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
import ast
import functools
import itertools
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
#   Python under src/, added or deleted   run everything: packages here find
#                      their modules by listing them, so a new or missing
#                      module changes code no line of which changed
#   Python under src/ that a worker process can run   run everything: src
#                      starts children (`worker_modules`), and a coverage map
#                      sees only the lines a test's own process ran
#   other Python under src/   the map places it, and the test files that read
#                      source as text or start a process run too
#                      (`source_readers`): the map cannot see that either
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


def source_readers(text: dict[str, str] | None = None) -> set[str]:
    """Test files matching SOURCE_READER, and those naming a tests/ helper module that does.
    `text`: path -> source, by default every Python file under tests/."""
    if text is None:
        text = {p.relative_to(REPO).as_posix(): p.read_text(encoding="utf-8", errors="replace") for p in (REPO / "tests").rglob("*.py")}

    def is_test(p: str) -> bool:
        return PurePosixPath(p).name.startswith("test_")

    hit = {p for p, s in text.items() if SOURCE_READER.search(s)}
    helpers = [PurePosixPath(p).stem for p in hit if not is_test(p) and PurePosixPath(p).name != "conftest.py"]
    hit |= {p for p, s in text.items() if any(re.search(rf"\b{h}\b", s) for h in helpers)}
    return {p for p in hit if is_test(p)}


# --- what runs in a process src starts ----------------------------------------
#
# Every file under src/ that starts a process, and what it starts. A file that
# starts one and is not here means run everything, until someone says here what
# it starts. The two that start Baler code do it as `python -m <module>`, which
# `worker_modules` reads from the source.
STARTS_A_PROCESS = {
    "src/baler/single/script.py": "the worker of every calc, rule, job and console run: -m baler.single.runner",
    "src/baler/mqtt_listener.py": "its own workers: -m baler.mqtt_listener --child",
    "src/baler/single/connectors.py": "Windrow (-m windrow.api): not code under src/",
    "src/baler/backup_status.py": "docker compose, and the operator's hook command",
    "src/baler/mapping_eval.py": "git",
}
IMPORT_IN_STRING = re.compile(  # a program kept as text: a script a test gives the console, a helper the worker runs
    r"^[ \t]*(?:from[ \t]+(baler[\w.]*)[ \t]+import[ \t]+\(?([\w ,]+)|import[ \t]+(baler[\w., ]*))", re.MULTILINE)


def _module_file(name: str) -> Path | None:
    base = (REPO / "src").joinpath(*name.split("."))
    return next((f for f in (base.with_suffix(".py"), base / "__init__.py") if f.is_file()), None)


def _reads(f: Path) -> tuple[set[str], set[str], set[str], bool, bool]:
    """Of one Python file: the modules it imports, those the programs in its strings import, those it starts
    with -m, whether it imports by a computed name, whether it starts a process."""
    parts = f.relative_to(REPO / "src").with_suffix("").parts if f.is_relative_to(REPO / "src") else ()
    package = parts[:-1]
    imports: set[str] = set()
    in_strings: set[str] = set()
    started: set[str] = set()
    computed = starts = False
    for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            base = ".".join([*package[: len(package) - node.level + 1], *([node.module] if node.module else [])]) if node.level else node.module or ""
            imports |= {base, *(f"{base}.{a.name}" for a in node.names)}
        elif isinstance(node, ast.Import):
            imports |= {a.name for a in node.names}
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for m in IMPORT_IN_STRING.finditer(node.value):
                names = [n.strip().split(" ")[0] for n in (m.group(2) or m.group(3)).split(",")]
                in_strings |= {m.group(1), *(f"{m.group(1)}.{n}" for n in names)} if m.group(1) else set(names)
        elif isinstance(node, (ast.List, ast.Tuple)):
            flat = [e.value if isinstance(e, ast.Constant) else None for e in node.elts]
            started |= {b for a, b in itertools.pairwise(flat) if a == "-m" and isinstance(b, str)}
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            owner = getattr(getattr(node.func, "value", None), "id", "")
            computed |= name in ("import_module", "__import__") and not (node.args and isinstance(node.args[0], ast.Constant))
            starts |= owner in ("subprocess", "multiprocessing") or name in ("Popen", "ProcessPoolExecutor") or (
                owner == "os" and name.startswith(("fork", "exec", "spawn", "posix_spawn", "system")))
    return imports, in_strings, started, computed, starts


@functools.cache
def worker_modules() -> dict[str, str]:
    """Each file under src/ that a process src starts can run -> the module that process is started as. The
    files are the import closure, inside src/, of the modules started with -m and of the modules that scripts
    kept as text under tests/ import; a module that imports by a computed name brings its whole package.
    Raises (SyntaxError, RuntimeError) when that cannot be worked out: the caller runs everything."""
    src = sorted((REPO / "src").rglob("*.py"))
    reads = {f: _reads(f) for f in src}
    unknown = sorted(f.relative_to(REPO).as_posix() for f in src if reads[f][4] and f.relative_to(REPO).as_posix() not in STARTS_A_PROCESS)
    if unknown:
        raise RuntimeError(f"{unknown[0]} starts a process that STARTS_A_PROCESS does not describe")
    todo = [(name, "a script a test runs") for t in sorted((REPO / "tests").rglob("*.py")) for name in sorted(_reads(t)[1])]
    todo += [(name, name) for f in src for name in sorted(reads[f][2])]  # last, so taken first: they name the entry
    out: dict[str, str] = {}
    while todo:
        name, entry = todo.pop()
        parts = name.split(".")
        for f in filter(None, (_module_file(".".join(parts[:i])) for i in range(1, len(parts) + 1))):  # its packages too
            if f.relative_to(REPO).as_posix() in out:
                continue
            out[f.relative_to(REPO).as_posix()] = entry
            todo += [(n, entry) for n in reads[f][0] | reads[f][1] | reads[f][2]]
            if reads[f][3]:
                todo += [(".".join(g.relative_to(REPO / "src").with_suffix("").parts), entry) for g in src if f.parent in g.parents]
    return out


def place(changed: list[str], naming=naming, source_readers=source_readers, worker_modules=worker_modules,
          added_or_deleted: frozenset[str] | set[str] = frozenset()) -> tuple[str | None, set[str]]:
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
            if path in added_or_deleted:
                return f"a source module was added or deleted: {path}", set()
            try:
                entry = worker_modules().get(path)
            except (SyntaxError, RuntimeError, OSError, ValueError) as e:
                return f"what runs in worker processes could not be worked out: {e}", set()
            if entry:
                return f"{path} can run in a worker process ({entry}), where the map cannot see", set()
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

    status = subprocess.run(["git", "diff", "--name-status", "--no-renames", "-z", args.base, "HEAD"],
                            cwd=REPO, capture_output=True, text=True, check=True).stdout.split("\0")
    letters, changed = status[0:-1:2], status[1::2]  # "M", path, "A", path, ..., ""
    everything_because, must = place(changed, added_or_deleted={p for letter, p in zip(letters, changed) if letter in "AD"})
    readers = source_readers() & must if any(p.startswith("src/") and p.endswith(".py") for p in changed) else set()
    try:
        every = collect("-p", "no:testmon")
    except RuntimeError as e:  # a selective run could not know what to run either
        everything_because, every = everything_because or str(e), set()
    by_rule = {t for t in every if t.split("::")[0] in must}

    maps = sorted(args.maps.glob("shard-*.testmondata"))
    by_map: set[str] | None = None
    notes: list[str] = []
    try:
        workers = worker_modules()
        entries = ", ".join(f"`{e}`" for e in sorted(set(workers.values())))
        notes.append(f"Worker processes: {len(workers)} of the {len(list((REPO / 'src').rglob('*.py')))} Python files under `src/` "
                     f"can run in a process src starts ({entries}); a change to any of them means run everything.")
    except (SyntaxError, RuntimeError, OSError, ValueError) as e:
        notes.append(f"Worker processes: could not be worked out ({e}); any change under `src/` means run everything.")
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
