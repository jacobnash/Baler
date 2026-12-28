"""src opens SQLite only through db.py (the pool every guard watches), plus the read-only opens listed here.

A connection of its own (sqlite3.Connection(path), or a sqlite3.connect captured at import) writes past the
findings guard's authorizer (review of f805ce5, x1 and x2). The sweep's terminal check reads the database file and
catches what such a write does to a finding; this is the backstop that says where a connection may come from at all.
Each sqlite3 module name is followed through `import sqlite3 as x`, `x = sqlite3`, and each connect or Connection
through `from sqlite3 import connect as c`, `c = sqlite3.connect`, `getattr(sqlite3, "connect")`."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
OPENERS = {"connect", "Connection"}
SQLITE = {"sqlite3", "_sqlite3"}  # the module's names: sqlite3, sqlite3.dbapi2, and the C module under them
# (file under src, function): (how many opens, why it may)
ALLOWED = {
    ("baler/single/db.py", "Db.__init__"): (1, "the pool's connections: every write the app makes goes through these"),
    ("baler/single/conn_sql.py", "SQL._connect"): (
        1, "a customer's SQLite file as a SQL connector source: mode=ro and PRAGMA query_only, never baler.db"),
    ("baler/single/backup.py", "_counts"): (1, "counts rows of the backup copy: mode=ro&immutable=1"),
    ("baler/single/backup.py", "backup"): (
        2, "the online backup: the live database read mode=ro, written only into the new copy in a temp dir"),
}


def _opens(source: str) -> list[tuple[str, int, str]]:
    """(function qualname, line, what) for each reach of sqlite3's connect or Connection in `source`."""
    tree = ast.parse(source)
    mods, fns = set(), set()  # names bound to the sqlite3 module; to its connect or Connection
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.asname or a.name.split(".")[0] for a in n.names if a.name.split(".")[0] in SQLITE}
        elif isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] in SQLITE:
            fns |= {a.asname or a.name for a in n.names if a.name in OPENERS or a.name == "*"}
            mods |= {a.asname or a.name for a in n.names if a.name == "dbapi2"}
    changed = True
    while changed:  # x = sqlite3, c = x.connect, d = c: followed until nothing new
        changed = False
        for n in ast.walk(tree):
            if isinstance(n, (ast.Assign, ast.AnnAssign, ast.NamedExpr)) and n.value is not None:
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                names = {t.id for t in targets if isinstance(t, ast.Name)}
                v = n.value
                if isinstance(v, ast.Name) and v.id in mods and not names <= mods:
                    mods |= names
                    changed = True
                elif _is_opener(v, mods, fns) and not names <= fns:
                    fns |= names
                    changed = True
    out = []

    def visit(node, qual):
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(c, f"{qual}.{c.name}" if qual else c.name)
                continue
            if _is_opener(c, mods, fns, names_too=False) or (isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
                                                             and c.func.id in fns):
                out.append((qual or "<module>", c.lineno, ast.unparse(c)[:80]))
            elif isinstance(c, ast.Call) and any(isinstance(a, ast.Constant) and a.value == "sqlite3" for a in c.args):
                out.append((qual or "<module>", c.lineno, ast.unparse(c)[:80]))  # __import__("sqlite3") and the like
            visit(c, qual)

    for n in ast.walk(tree):  # annotations name the class without opening anything
        for a in ("annotation", "returns"):
            if getattr(n, a, None) is not None:
                setattr(n, a, None)
    visit(tree, "")
    return out


def _root(v):
    while isinstance(v, ast.Attribute):
        v = v.value
    return v.id if isinstance(v, ast.Name) else None


def _is_opener(v, mods, fns, names_too=True) -> bool:
    if isinstance(v, ast.Attribute) and v.attr in OPENERS and _root(v.value) in mods:
        return True
    if isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "getattr" and v.args and \
            isinstance(v.args[0], ast.Name) and v.args[0].id in mods:
        return True
    return names_too and isinstance(v, ast.Name) and v.id in fns


def _found(root: Path = SRC) -> dict[tuple[str, str], list[tuple[int, str]]]:
    out: dict = {}
    for p in sorted(root.rglob("*.py")):
        for qual, line, what in _opens(p.read_text()):
            out.setdefault((str(p.relative_to(root)), qual), []).append((line, what))
    return out


def test_src_opens_sqlite_only_through_db_py_and_the_listed_read_only_opens():
    found = _found()
    extra = {k: v for k, v in found.items() if k not in ALLOWED}
    assert not extra, f"a SQLite connection opened outside db.py's pool: {extra}"
    counts = {k: len(v) for k, v in found.items()}
    assert counts == {k: n for k, (n, _why) in ALLOWED.items()}, (counts, found)


def test_the_discovery_follows_every_way_of_reaching_connect():
    src = ("import sqlite3\nimport sqlite3 as _s\nfrom sqlite3 import connect as c2, Connection\n"
           "_RAW = _s.connect\nalias = sqlite3\nk = _RAW\n"
           "def x1(app):\n    _s.Connection(app.pool.path, isolation_level=None)\n"
           "def x2(app):\n    _RAW(app.pool.path)\n"
           "def a(p):\n    k(p)\n"
           "def b(p):\n    alias.connect(p)\n"
           "def d(p):\n    c2(p)\n"
           "def e(p):\n    Connection(p)\n"
           "def g(p):\n    getattr(sqlite3, 'connect')(p)\n"
           "def h(p):\n    __import__('sqlite3').connect(p)\n"
           "def fine(conn: sqlite3.Connection) -> sqlite3.Connection:\n    return conn\n")
    hit = {q for q, _l, _w in _opens(src)}
    assert {"x1", "x2", "a", "b", "d", "e", "g", "h"} <= hit and "fine" not in hit, hit


# ------------------------------------------------------------------ review of b8db0af (LOW 5): how sqlite3 is reached
# Outside the files listed here, src never imports sqlite3, sqlite3.dbapi2 or _sqlite3 in any form, never reads a
# module attribute named sqlite3 (another module's: `_db.sqlite3`), never looks a module up in sys.modules, and
# never imports a module whose name it computes: each one a way to the module this backstop could not follow.
IMPORTERS = {
    "baler/single/db.py": "the pool's connections (Db.__init__)",
    "baler/single/conn_sql.py": "a customer's SQLite file as a read-only connector source",
    "baler/single/backup.py": "the online backup and its read-only counts",
    "baler/single/findings.py": "catches sqlite3.IntegrityError; opens nothing (the opens check above still applies)",
    "baler/single/accounts.py": "catches sqlite3.Error when a session's last-use write must give way; opens nothing",
    "baler/single/throttle.py": "catches sqlite3.OperationalError when an audit write must give way; opens nothing",
}
# (file, function): why a computed module name is safe there
DYNAMIC = {
    ("baler/lifecycle/routes.py", "load"): "the modules of the baler.lifecycle package, found by pkgutil",
    ("baler/commissioning/record_tools.py", "_mod"): "a baler.commissioning module, by its literal prefix",
    ("baler/single/api_docs.py", "reference"): "the module of a registered route (fn.__module__), already imported, "
    "for its docstring",
}


def _reaches(source: str) -> list[tuple[str, int, str]]:
    """(function qualname, line, what) for each way `source` reaches sqlite3 besides the opens: an import of it, a
    module attribute named sqlite3, sys.modules, and an import by a computed name (or a literal naming sqlite3)."""
    tree = ast.parse(source)
    sysmods = {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
               if a.name == "sys"}
    importers = {"__import__"} | {a.asname or a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)
                                  and n.module == "importlib" for a in n.names if a.name == "import_module"}
    out = []

    def visit(node, qual):
        for c in ast.iter_child_nodes(node):
            q = qual
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{qual}.{c.name}" if qual else c.name
            what = None
            if isinstance(c, ast.Import) and any(a.name.split(".")[0] in SQLITE for a in c.names):
                what = "import"
            elif isinstance(c, ast.ImportFrom) and ((c.module or "").split(".")[0] in SQLITE or
                                                    any(a.name in SQLITE for a in c.names)):
                what = "from-import"
            elif isinstance(c, ast.Attribute) and c.attr in SQLITE:
                what = "a module attribute named sqlite3"
            elif isinstance(c, ast.Attribute) and c.attr == "modules" and _root(c.value) in sysmods:
                what = "sys.modules"
            elif isinstance(c, ast.Call) and ((isinstance(c.func, ast.Name) and c.func.id in importers) or
                                              (isinstance(c.func, ast.Attribute) and c.func.attr == "import_module")):
                arg = c.args[0] if c.args else None
                if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                    what = "an import by a computed name"
                elif arg.value.split(".")[0] in SQLITE:
                    what = "an import of sqlite3 by name"
            if what:
                out.append((q or "<module>", c.lineno, f"{what}: {ast.unparse(c)[:80]}"))
            visit(c, q)

    visit(tree, "")
    return out


def test_src_reaches_sqlite3_only_from_the_listed_files_and_imports_no_computed_module():
    bad, dynamic = [], set()
    for p in sorted(SRC.rglob("*.py")):
        rel = str(p.relative_to(SRC))
        for qual, line, what in _reaches(p.read_text()):
            if what.startswith("an import by a computed name") and (rel, qual) in DYNAMIC:
                dynamic.add((rel, qual))
            elif not (rel in IMPORTERS and what.startswith(("import", "from-import"))):
                bad.append(f"{rel}:{line} ({qual}) {what}")
    assert not bad, bad
    assert dynamic == set(DYNAMIC), (dynamic, set(DYNAMIC))  # each listed use is still there, and needed


def test_the_reach_discovery_finds_every_form():
    src = ("import sqlite3.dbapi2 as _d\nimport _sqlite3\nfrom sqlite3 import dbapi2\nfrom sqlite3.dbapi2 import connect\n"
           "import sys\nimport importlib\nfrom importlib import import_module as im\n"
           "def s2(app):\n    from baler.single import db as _db\n    _db.sqlite3.connect(app.pool.path)\n"
           "def sm():\n    sys.modules['sqlite3'].connect('x')\n"
           "def i1():\n    importlib.import_module('sql' + 'ite3')\n"
           "def i2():\n    im('sqlite3')\n"
           "def i3(n):\n    __import__(n)\n"
           "def fine():\n    importlib.import_module('baler.single.db')\n")
    got = _reaches(src)
    whats = {w.split(":")[0] for _q, _l, w in got}
    assert whats == {"import", "from-import", "a module attribute named sqlite3", "sys.modules",
                     "an import by a computed name", "an import of sqlite3 by name"}, got
    assert {q for q, _l, _w in got} >= {"<module>", "s2", "sm", "i1", "i2", "i3"} and "fine" not in \
        {q for q, _l, _w in got}, got
    assert {q for q, _l, _w in _opens("import sqlite3.dbapi2 as _d\ndef s1(p):\n    _d.connect(p)\n")} == {"s1"}
