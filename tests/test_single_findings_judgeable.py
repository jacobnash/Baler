"""One guard for "can this finding be judged right now" (findings.judgeable): every state change and every surface
takes its answer, none decides for itself. And the settled decision on the clear-period clock: a time the finding
could not be judged RESTARTS it (consecutive observed clear days, A5); a short dropout stays under the coverage rule.

Written so that a missing function fails on an assertion, not on an import."""

from __future__ import annotations

import ast
import contextlib
import json
import re
import sqlite3
from pathlib import Path

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    OTHER,
    PW,
    SITE,
    D,
    H,
    alarm,
    app,
    only,
    served,
    uri,
    write,
)
from test_single_findings_pdf import _pdf
from test_single_findings_reading import _sheets

from baler.single import findings as fx

SRC = Path(fx.__file__).parent
AHU1 = ("alpha.ahu1.hv", "alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv")
OTHERS = ("alpha.ahu1.dat", "alpha.ahu1.datsp", "alpha.ahu1.cv", "alpha.ahu2.dat", "zulu.ahu1.dat")
ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}
READY = "Ready to confirm"
AFFORDANCES = (READY, "Confirm verified", "/verify")


def _offered(text: str) -> list[str]:
    """The affordances a body offers. An offer to verify is a concrete path; the API reference (/docs/api) lists
    the route template, /findings/{number}/verify, which offers nothing."""
    return [x for x in AFFORDANCES if re.search(r"(?<!})" + re.escape(x), text)]


def _judgeable(app, f, now):  # noqa: F811 - fixtures
    j = getattr(fx, "judgeable", None)
    assert j is not None, "findings.judgeable() does not exist"
    return j(app, f, now)


def _events(app, fid, action):  # noqa: F811 - fixtures
    return [e for e in fx.history(app, fid) if e["action"] == action]


# ------------------------------------------------------------------ the clear-period clock restarts after a gap

def _fixed_on(app, point, equip, fault_at):  # noqa: F811 - fixtures
    alarm(app, "r-hc", point, fault_at, fault_at + H)
    fx.sync(app, fault_at + 2 * H)
    fid = only(app, subject=EQ[equip])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator"}, OPERATOR, now=fault_at + 3 * H)
    return fid


def test_a_gap_that_made_the_finding_not_judgeable_restarts_the_clear_period_clock(app):  # noqa: F811 - fixtures
    # AHU-1: fixed Monday; 5 clear days; its data stops for a day; then clean data again
    one = _fixed_on(app, "alpha.ahu1.hv", "alpha.ahu1", NOW - 2 * D)
    # AHU-2: the same, with a 90-minute dropout (inside not_reporting_minutes, 120): the coverage rule's, no restart
    two = _fixed_on(app, "alpha.ahu2.dat", "alpha.ahu2", NOW - 2 * D)
    for p in AHU1:
        write(app, p, NOW, NOW + 4 * D)
    write(app, "alpha.ahu2.dat", NOW, NOW + 4 * D)
    write(app, "alpha.ahu2.dat", NOW + 4 * D + 90 * 60, NOW + 6 * D)
    fx.sync(app, NOW + 4 * D)
    before = fx.load(app, one)["check_state"]
    assert (before["status"], before["days_clear"], before["of"]) == ("waiting", 5, 7), before
    fx.sync(app, NOW + 4 * D + 12 * H)  # in the gap: stopped, never advanced
    gap = fx.load(app, one)["check_state"]
    assert gap["status"] == "not_judged" and gap["days_clear"] == 0, gap
    for p in AHU1:
        write(app, p, NOW + 5 * D, NOW + 5 * D + 6 * H)
    fx.sync(app, NOW + 5 * D + 6 * H)
    after = fx.load(app, one)["check_state"]
    assert after["status"] == "waiting" and after["days_clear"] == 0, after  # restarted, not resumed at 5
    assert "restarted" in (after.get("reason") or ""), after
    notes = [e["note"] for e in _events(app, one, "clock restarted")]
    assert len(notes) == 1 and notes[0].startswith("clear-period clock restarted: data stopped "), notes
    f = fx.public(app, fx.load(app, one), None, NOW + 5 * D + 6 * H)
    assert "restarted" in f["state_word"], f["state_word"]  # said, never a silently lower count
    # the short dropout: still counting (5 by then, 6 a day on), no restart
    short = fx.load(app, two)["check_state"]
    assert short["status"] == "waiting" and short["days_clear"] >= 5 and "restarted" not in short, short
    assert not _events(app, two, "clock restarted")
    # over-suppression is a regression too: from the restart, 7 clear days are ready and confirm
    for p in AHU1:
        write(app, p, NOW + 5 * D + 6 * H, NOW + 14 * D)
    fx.sync(app, NOW + 12 * D)
    mid = fx.load(app, one)["check_state"]
    assert mid["status"] == "waiting" and 0 < mid["days_clear"] < 7, mid
    fx.sync(app, NOW + 13 * D)
    done = fx.load(app, one)["check_state"]
    assert done["status"] == "ready" and done["days_clear"] == 7, done
    assert len(_events(app, one, "clock restarted")) == 1  # recorded once, not every hour
    assert fx.act(app, one, "verify", {}, OTHER, now=NOW + 13 * D)["state"] == "verified"


def test_a_gap_the_checker_saw_restarts_the_clock_even_when_its_readings_are_back_filled(app):  # noqa: F811 - fixtures
    fid = _fixed_on(app, "alpha.ahu1.hv", "alpha.ahu1", NOW - 2 * D)
    for p in AHU1:
        write(app, p, NOW, NOW + 4 * D)
    fx.sync(app, NOW + 4 * D)
    assert fx.load(app, fid)["check_state"]["days_clear"] == 5
    fx.sync(app, NOW + 4 * D + 12 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "not_judged"
    for p in AHU1:  # the gateway back-fills the gap: no gap is left in the readings
        write(app, p, NOW + 4 * D, NOW + 5 * D + 6 * H)
    f = fx.public(app, fx.load(app, fid), None, NOW + 4 * D + 12.5 * H)  # before the next hourly check
    assert "stopped" not in f["state_word"] and "restarts" in f["check_state"]["reason"], f["check_state"]
    fx.sync(app, NOW + 5 * D + 6 * H)
    st = fx.load(app, fid)["check_state"]
    assert st["days_clear"] == 0 and "restarted" in st["reason"], st
    assert len(_events(app, fid, "clock restarted")) == 1
    fx.sync(app, NOW + 6 * D + 8 * H)  # the restart is kept, not forgotten an hour later
    st = fx.load(app, fid)["check_state"]
    assert st["days_clear"] <= 1 and len(_events(app, fid, "clock restarted")) == 1, st


def test_a_stored_ready_is_withdrawn_when_the_data_stops_and_never_stored_again_during_the_gap(app):  # noqa: F811 - fixtures
    fid, t2 = _ready_then_stopped(app)
    assert fx.load(app, fid)["check_state"]["status"] == "ready"  # the stored state the hourly check left
    t3 = t2 + 2 * H
    fx.sync(app, t3)
    st = fx.load(app, fid)["check_state"]
    assert st["status"] == "not_judged" and st["days_clear"] == 0, st
    fx.sync(app, t3 + 3 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "not_judged"


def test_judgeable_is_default_deny(app, monkeypatch):  # noqa: F811 - fixtures
    fid, t2 = _ready_then_stopped(app, stop=False)
    f = fx.load(app, fid)
    assert _judgeable(app, f, t2).ok

    def broken(*_a, **_k):
        raise RuntimeError("disk")

    monkeypatch.setattr(fx, "data_gap", broken)
    j = _judgeable(app, f, t2)
    assert not j.ok and "could not be read" in j.words, j  # an error is not judgeable
    monkeypatch.undo()
    with app.pool.connection() as conn:  # nor is a point it can't find
        conn.execute("DELETE FROM points WHERE uri = ?", ("urn:point:haystack/site/alpha.ahu1.hv",))
    j = _judgeable(app, f, t2)
    assert not j.ok and j.words.startswith("not judged since no readings stored"), j
    # an alarm left open on points that all stopped is not "a fault on now": unknown
    assert not _judgeable(app, {**f, "occurring": True}, t2).ok


# ------------------------------------------------------------------ the guard

# act()'s actions: the ones judgeable() gates, and why the rest don't need it
GATED_ACTIONS = {"verify": "refused with judgeable()'s words while not judgeable"}
UNGATED_ACTIONS = {
    "ack": "a person saw it", "assign": "a person owns it", "fixed": "a person reports the fix; the clock starts",
    "wontfix": "a person closes it by reason", "reopen": "a person reopens a won't-fix",
    "snooze": "an overlay, no state", "unsnooze": "an overlay, no state",
    "recompute": "adds a dated snapshot; its sufficiency says what was judged"}
# every function that writes findings.state or findings.check_state
STATE_WRITERS = {
    ("findings", "_check_fixed"): "gated: the clear-period clock consults judgeable() through clear_check",
    ("findings", "act"): "gated: verify consults judgeable()",
    ("findings", "edit"): "EDITABLE fields only: never state or check_state",
    ("findings", "_occurred"): "reopen on recurrence: a new fault is evidence the data flows, not blocked",
    ("findings", "_not_reporting"): "a data finding stopping again reopens: evidence, not blocked",
    ("findings_handoff", "post_ack"): "the link holder saw it: no judgement",
    ("findings", "_create"): "creates a finding as new, with its evidence: no judgement",
}
# findings_* modules that show a finding, and the ones that don't
SURFACES = {"findings_morning", "findings_handoff", "findings_export", "findings_pdf"}
NOT_SURFACES = {"findings_chart": "draws a frozen snapshot; no state words or steps"}


def _strs(node, names: dict) -> set[str] | None:
    """The strings a comparison's other side names: "x", ("x", "y"), ["x"], {"x"}, frozenset(("x",)), set([...]), or
    a name (module or local) holding one."""
    if isinstance(node, ast.Name) and node.id in names:
        return _strs(names[node.id], names)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_strs(e, names) or set() for e in node.elts)) if node.elts else set()
    if isinstance(node, ast.Dict):
        return {k.value for k in node.keys if isinstance(k, ast.Constant)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("frozenset", "set", "tuple",
                                                                                         "list", "dict") and node.args:
        return _strs(node.args[0], names)
    return None


def _patterns(p) -> set[str]:
    if isinstance(p, ast.MatchValue) and isinstance(p.value, ast.Constant):
        return {p.value.value}
    if isinstance(p, ast.MatchOr):
        return set().union(*(_patterns(x) for x in p.patterns))
    if isinstance(p, ast.MatchAs) and p.pattern:
        return _patterns(p.pattern)
    if isinstance(p, ast.MatchAs) and p.pattern is None:
        return {"*"}  # case _: a catch-all; the guard can't list what it takes
    return set()


def _discover_actions(source: str | None = None) -> set[str]:
    """Every action act() tells apart. `action`'s aliases: any name assigned (=, :=, annotated) from an expression
    that reaches it or an alias (a method call on it, say). Then every Compare, Call or Match whose subtree reaches
    one counts as a dispatch, and gives the strings it tells apart: a comparison's other side (==, !=, in, not in a
    tuple, list, set, frozenset, dict or a name holding one), the cases of a match, a dict looked up by it
    ({...}[x], .get(x)), a prefix test (startswith: "<prefix>*", never on the explicit lists), and any call's string
    arguments. A Compare, Match or lookup that names no string is "?": the guard can't list what it takes."""
    tree = ast.parse(source if source is not None else (SRC / "findings.py").read_text())
    act = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "act")
    names = {t.id: n.value for n in [*tree.body, *ast.walk(act)] if isinstance(n, ast.Assign)
             for t in n.targets if isinstance(t, ast.Name)}
    alias = {"action"}

    def reaches(x):
        return any(isinstance(y, ast.Name) and y.id in alias for y in ast.walk(x))

    while True:
        more = set()
        for n in ast.walk(act):
            pairs = [(t, n.value) for t in n.targets] if isinstance(n, ast.Assign) else \
                [(n.target, n.value)] if isinstance(n, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)) and n.value \
                else [(n.target, n.iter)] if isinstance(n, (ast.For, ast.AsyncFor, ast.comprehension)) \
                else [(n.optional_vars, n.context_expr)] if isinstance(n, ast.withitem) and n.optional_vars \
                else []
            more |= {t.id for tt, v in pairs if reaches(v) for t in ast.walk(tt)
                     if isinstance(t, ast.Name) and t.id not in alias}
        if not more:
            break
        alias |= more

    out = set()
    for n in ast.walk(act):
        got: set[str] | None = None
        if isinstance(n, ast.Compare) and any(reaches(x) for x in [n.left, *n.comparators]):
            got = set().union(*(_strs(x, names) or set() for x in [n.left, *n.comparators] if not reaches(x)))
        elif isinstance(n, ast.Match) and reaches(n.subject):
            got = set().union(*(_patterns(c.pattern) for c in n.cases))
        elif isinstance(n, ast.Subscript) and reaches(n.slice):
            got = _strs(n.value, names) or set()
        elif isinstance(n, ast.Call) and reaches(n):
            f = n.func
            if isinstance(f, ast.Attribute) and f.attr == "get" and n.args and reaches(n.args[0]):
                got = _strs(f.value, names) or set()
            elif isinstance(f, ast.Attribute) and f.attr in ("startswith", "endswith") and reaches(f.value):
                got = {f"{x}*" for x in (_strs(n.args[0], names) if n.args else None) or {"?"}}
            else:  # any other call reaching it is a dispatch too: its string arguments, else "?". Except a method
                # on it with no arguments (action.lower(): a transform; what is done with the result is a dispatch of
                # its own) and a call that only passes on a lookup by it ({...}[action], .get(action): listed above)
                args = [*n.args, *(k.value for k in n.keywords)]
                strs = {a.value for a in args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
                transform = isinstance(f, ast.Attribute) and reaches(f.value) and not args
                passes_lookup = not reaches(f) and all(
                    isinstance(a, ast.Subscript) and reaches(a.slice) or isinstance(a, ast.Call) and
                    isinstance(a.func, ast.Attribute) and a.func.attr == "get" for a in args if reaches(a))
                if not transform and not passes_lookup:
                    got = strs
        if got is not None:
            out |= got or {"?"}
    return out


def _text(node, names: dict) -> str | None:
    """A string expression as SQL text: a literal, an f-string ({} for its holes), a + of them, "..." % x,
    "...".format(x), or a name holding one."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _text(node.left, names), _text(node.right, names)
        return None if a is None and b is None else (a or "{}") + (b or "{}")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        a = _text(node.left, names)
        return a.replace("%s", "{}") if a is not None else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _text(node.func.value, names)
    if isinstance(node, ast.Name):
        return names.get(node.id)
    return None


def _sql_strings(path: Path) -> dict[str, list[str]]:
    """Each function's SQL texts: literals, f-strings, strings built with +, +=, % or format (through a name), and
    module constants used by name."""
    out: dict[str, list[str]] = {}
    tree = ast.parse(path.read_text())
    consts = {t.id: n.value.value for n in tree.body if isinstance(n, ast.Assign) and
              isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
              for t in n.targets if isinstance(t, ast.Name)}

    def visit(node, fn=None, names=None):
        names = dict(consts) if names is None else names
        for c in ast.iter_child_nodes(node):
            if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(c, c.name, dict(consts))
                continue
            if isinstance(c, ast.Assign) and len(c.targets) == 1 and isinstance(c.targets[0], ast.Name):
                t = _text(c.value, names)
                if t is not None:
                    names[c.targets[0].id] = t
                    out.setdefault(fn, []).append(t)
            elif isinstance(c, ast.AugAssign) and isinstance(c.op, ast.Add) and isinstance(c.target, ast.Name):
                t = _text(c.value, names)
                if t is not None:
                    names[c.target.id] = names.get(c.target.id, "{}") + t
                    out.setdefault(fn, []).append(names[c.target.id])
            t = _text(c, names) if isinstance(c, (ast.Constant, ast.JoinedStr, ast.BinOp, ast.Call)) else None
            if t is not None:
                out.setdefault(fn, []).append(t)
                if isinstance(c, (ast.Constant, ast.JoinedStr)):
                    continue
            visit(c, fn, names)
    visit(tree)
    return out


# a statement that writes the findings table: UPDATE [OR x] [schema.]findings, INSERT [OR x] INTO, REPLACE INTO (and
# so ON CONFLICT DO UPDATE); the state columns however quoted; a {} hole may be anything
_WRITE = re.compile(r"\b(update(?:\s+or\s+\w+)?|insert(?:\s+or\s+\w+)?\s+into|replace\s+into)\s+(?:\w+\.)?"
                    r"[\"`\[]?findings[\"`\]]?(?![\w])(.*?)(?=;|$)", re.IGNORECASE | re.DOTALL)
_STATE_COL = re.compile(r"(?<![\w.])[\"`\[]?(state|check_state)[\"`\]]?\s*(=|,|\))", re.IGNORECASE)


def _writes_state(sql: str) -> bool:
    for m in _WRITE.finditer(sql):
        rest = m.group(2)
        if m.group(1).lower().startswith("update"):  # what it sets, not what its WHERE reads
            rest = re.split(r"\s+where\s|\s+from\s", rest, maxsplit=1, flags=re.IGNORECASE)[0]
        if "{" in rest or _STATE_COL.search(rest):
            return True
    return False


def _writers(root: Path | None = None) -> set[tuple[str, str]]:
    """Every function under src/baler/single that writes findings' state or check_state (any case, any quoting, any
    way the SQL is built)."""
    root = root or SRC
    return {(str(path.relative_to(root).with_suffix("")).replace("/", "."), fn)
            for path in sorted(root.rglob("*.py")) for fn, texts in _sql_strings(path).items()
            if any(_writes_state(t) for t in texts)}


_TABLE = re.compile(rb"\bfindings\b", re.IGNORECASE)


def _table_named(root: Path | None = None) -> set[tuple[str, str]]:
    """Every module or function under src/baler/single (nested ones as outer.inner, a module's top level as
    <module>) with a str or bytes constant naming the table "findings" (any case, word-bounded; docstrings aside):
    however a statement is assembled from its words, the table's name is in it."""
    root = root or SRC
    out = set()
    for path in sorted(root.rglob("*.py")):
        mod = str(path.relative_to(root).with_suffix("")).replace("/", ".")
        tree = ast.parse(path.read_text())
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}

        def visit(node, fn, mod=mod, docs=docs):
            for c in ast.iter_child_nodes(node):
                if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(c, c.name if fn == "<module>" else f"{fn}.{c.name}")
                    continue
                if isinstance(c, ast.Constant) and isinstance(c.value, (str, bytes)) and id(c) not in docs and \
                        _TABLE.search(c.value.encode() if isinstance(c.value, str) else c.value):
                    out.add((mod, fn))
                visit(c, fn)
        visit(tree, "<module>")
    return out


# every place that names the findings table (beside the state writers, which are listed above): what it does with
# it. A new one fails until it is listed here, with why it doesn't write state or check_state.
NAMES_FINDINGS = {
    ("access", "<module>"): "the route table's access list (paths)", ("app", "<module>"): "the app's module list",
    ("db", "<module>"): "the schema", ("db", "__init__"): "whether the findings tables are new (meta only)",
    ("site_settings", "<module>"): "settings sections",
    ("api_text", "<module>"): "the API reference's descriptions: words for a reader, no statement",
    ("findings", "mark_held"): "reads", ("findings", "site_short"): "a docstring",
    ("findings", "states"): "reads (#472)", ("alarms", "held_states"): "reads (#472): a signature, and which finding "
    "holds each cleared alarm",
    ("findings", "<module>"): "HISTORY: the words a finding found in history carries (no statement)",
    ("site_settings", "_check"): "settings validation", ("findings", "_check_fixed"): "a state writer (above)",
    ("findings", "costs"): "words (\"comfort findings carry no cost\"): no statement",
    ("findings", "_create"): "a state writer (above)",
    ("findings", "_not_reporting"): "a state writer (above)", ("findings", "_occurred"): "a state writer (above)",
    ("findings", "_rule_as_judged"): "reads", ("findings", "_snoozes"): "snooze_until only",
    ("findings", "_duplicated"): "reads (#406: the finding a won't-fix duplicates)",
    ("findings", "_duplicates"): "reads (#406)", ("findings", "_ref_of"): "reads (#406)",
    ("findings", "_adopt"): "rule_id only (#396: its pack rule switched on again); never state or check_state",
    ("findings", "_recount"): "occurrences, silent and recurrences from its rows (#396); never state or check_state",
    ("findings", "act"): "a state writer (above)", ("findings", "edit"): "a state writer (above)",
    ("findings", "judgeable"): "a log line", ("findings", "listing"): "reads",
    ("findings", "load"): "reads", ("findings", "raise_finding"): "reads; creates through _create",
    ("findings", "settings"): "settings", ("findings", "sync"): "occurring and last_seen only",
    ("findings", "register.get_list"): "a route", ("findings", "register.get_one"): "a route",
    ("findings", "snapshots"): "reads kind, rule, subject and site only: whether its finding is withheld (#408)",
    ("findings", "by_rule"): "reads: how each rule's findings ended, counted (#534)",
    ("findings", "register.get_by_rule"): "a route: by_rule()",
    ("findings", "unit_past"): "reads: a unit's findings, those the caller may see (visible), state words by states() (#533)",
    ("findings", "register.get_by_unit"): "a route: unit_past()",
    ("findings", "register.patch_one"): "a route: edit()", ("findings", "register.post_act"): "a route: act()",
    ("findings", "register.post_new"): "a route: raise_finding()",
    ("findings", "bulk"): "words only (\"findings at once\"); each finding's step is act()'s (#572)",
    ("findings", "register.post_bulk"): "a route: bulk(), which calls act() for each (#572)",
    ("committee", "data"): "reads: counts of what was fixed and is open", ("committee", "render"): "a link (/ui/#findings)",
    ("shutdown", "_faults_through"): "reads: which findings were happening through a closure (#561)", ("shutdown", "check"): "calls it",
    ("shutdown", "left_out"): "words (#408: a closure's units serving clinical rooms, left out): no statement",
    ("exports", "<module>"): "words in the export's README", ("exports", "write_all"): "reads: the whole log as CSV",
    ("findings_export", "file_name"): "a file name", ("findings_export", "model"): "reads",
    ("findings_export", "one_at_a_time"): "a message", ("findings_export", "provisional"): "words",
    ("findings_export", "register.export"): "a route", ("findings_export", "xlsx"): "a sheet's words",
    ("findings_handoff", "register.get_links"): "a route", ("findings_handoff", "register.post_ack"):
        "a route: a state writer (above)", ("findings_handoff", "register.post_send"): "a route",
    ("findings_handoff", "register.holder_ok"): "a link (#findings/<id>)",
    ("findings_handoff", "send"): "reads", ("findings_handoff", "tell_sender"): "reads",
    ("findings_handoff", "claim"): "reads its state (#531: an open finding takes a link's answer); never writes it",
    ("findings_handoff", "add_note"): "reads its state (#566: a later note once reported); never writes it",
    ("findings_morning", "_zones_now"): "reads", ("findings_morning", "morning"): "a link (#findings/system)",
    ("findings_morning", "shift_all"): "reads (#564: the last shift across the reader's sites; never writes a finding)",
    ("findings_morning", "_done"): "reads (#592: what a note's writer did, for add_note and the notes as read)",
    ("findings", "_rename_connections"): "title and equip_dis only (#398: a data item named after its thing); "
    "never state or check_state", ("findings", "connection_title"): "a log line (#398)",
    ("findings_morning", "<module>"): "RANKED: the words under Today's top findings (no statement)",
    ("findings_pdf", "register.delete_logo"): "a route", ("findings_pdf", "register.export_pdf"): "a route",
    ("findings_pdf", "register.get_logo"): "a route", ("findings_pdf", "register.put_logo"): "a route",
    ("findings_pdf", "render"): "words",
    ("findings_pdf", "header"): "the page header: the sites and when the log is as of, nothing about a finding",
    ("person_access", "<module>"): "reads: the finding a person's repair links open (#555)",
    ("security_page", "destinations"): "words (#553)", ("security_page", "storage"): "words",
    ("system_page", "<module>"): "words (#554)", ("system_page", "retention"): "words",
    ("unit_health", "estate"): "reads (every site's findings, once a request, #466)",
    ("unit_health", "site_units"): "reads (estate()'s findings)",
    # #469: a person's decision carried to the other pages; none of them says a fault is on or off from it
    ("findings", "decided_by_alarm"): "reads (#469): won't fix with its reason, or snoozed until when, of the "
    "finding holding each alarm: a person's decision, no claim about the fault now (an open alarm's own row says it)",
    ("findings", "decided_by_fault"): "reads (#469): the same for fault rows; \"the rule still flags it\" only on an "
    "open period (dashboards._decided_line)",
    ("findings", "accepted_alarms"): "reads (#469): the alarms only won't-fix findings hold, left out of a dashboard's "
    "hours by a person's decision: no claim about the fault now",
    ("findings", "accepted_units"): "reads (#469): with judgeable() for each: a unit says \"its fault on now\" only "
    "when on, and is not judged (never Healthy) when it can't be judged",
    ("alarms", "register.ack"): "a route (#469): which new findings hold the acknowledged alarm; acknowledged "
    "through act() (ack is ungated: a person saw it)",
    ("causes", "alarms"): "reads (#397): which data items are open and occurring, to name the stopped feed an open "
    "alarm is on; no claim about a finding's fault",
    ("dashboards", "_alarm_count"): "words (#469: \"set aside as false findings\"): no statement",
    ("faults", "_accepted"): "words (#469: \"set aside as false findings\"): no statement",
}


def _ready_then_stopped(app, stop=True):  # noqa: F811 - fixtures
    """A fixed finding the hourly check made "ready"; then (stop) its flagged point's data stops while the unit's
    other points report, inside the hour the stored check isn't looked at again: fixed, ready, data stopped."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * D + H, NOW - 3 * D + 2 * H)
    fx.sync(app, NOW - 3 * D + 3 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator", "found": "x"}, OPERATOR, now=NOW - 3 * D + 4 * H)
    for p in AHU1:
        write(app, p, NOW, NOW + 9 * D)
    fx.sync(app, NOW + 9 * D + 1.5 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "ready"
    for p in OTHERS if stop else OTHERS + ("alpha.ahu1.hv",):
        write(app, p, NOW + 9 * D, NOW + 9 * D + 3 * H)
    t2 = NOW + 9 * D + 2.2 * H
    fx.sync(app, t2)
    return fid, t2


def _surface_texts(app, fid, at) -> dict[str, str]:  # noqa: F811 - fixtures
    """Each surface's output for one finding, as text."""
    from baler.single import findings_export as fe
    from baler.single import findings_handoff as fh
    from baler.single import findings_morning as fm
    from baler.single import findings_pdf as fp

    f = fx.load(app, fid)
    listed = [x for x in fx.listing(app, _everything(), state="all", now=at) if x["id"] == fid]
    page = fx.public(app, f, ADMIN, at, full=True)
    m = fm.morning(app, ADMIN, SITE["alpha"], at, record=False)
    mine = {k: [x for x in m[k] if x.get("id") == fid] for k in ("came_back", "top", "action_now")}
    unit = [u for u in m["units"] if u["equip"] == EQ["alpha.ahu1"]]
    model = fe.model(app, ADMIN, None, "all", at)
    row = next(r for r in model["rows"] if r["full"]["id"] == fid)
    xlsx = _sheets(fe.build(app, ADMIN, None, "all", at)[0])
    pdf = " ".join(_pdf(fp.build(app, ADMIN, None, "all", at)[0])[0])
    ref = f"F-{f['number']}"
    keep = ("state_word", "sentence", "can_verify")  # what is shown and offered, not the predicate's own fields
    return {
        "list": json.dumps([{k: x.get(k) for k in keep} for x in listed]),
        "finding page": json.dumps({k: page.get(k) for k in keep}),
        "today": json.dumps({**mine, "unit": unit}),
        "hand-off email": fh.text(app, f, "https://b/f/t", "x", at + D, at),
        "hand-off link page": fh.page(app, {"name": "Pat", "expires_at": at + D}, fx.public(app, f, None, at), "t"),
        "export rows": " | ".join(str(c) for c in row["cells"]),
        "export not-judged sheet": " | ".join(" ".join(map(str, x)) for x in model["not_judged"] if ref in x[1]),
        "export cover": " ".join(model["provisional"]),
        "xlsx": xlsx["Findings log"] if "Findings log" in xlsx else xlsx["_all"],
        "xlsx not judged": xlsx.get("Not judged", ""),
        "pdf": pdf,
    }


def _everything():
    from baler.scope import EVERYTHING

    return EVERYTHING


def test_every_transition_and_surface_honors_judgeable(app):  # noqa: F811 - fixtures
    # discovery: a new action, state writer or surface module fails here until the guard covers it
    assert _discover_actions() == set(GATED_ACTIONS) | set(UNGATED_ACTIONS), _discover_actions()
    assert _writers() == set(STATE_WRITERS), _writers()
    named = _table_named()
    assert named == set(NAMES_FINDINGS), sorted(named - set(NAMES_FINDINGS)) or sorted(set(NAMES_FINDINGS) - named)
    mods = {p.stem for p in SRC.glob("findings_*.py")}
    assert mods == SURFACES | set(NOT_SURFACES), mods
    js = (SRC / "static" / "findings.js").read_text()
    assert re.search(r"f\.can_verify \? b\(\"Confirm verified\"", js), "the page's confirm button is not can_verify's"
    assert re.search(r"!judged \? `\$\{.*clock.*\.` :\s*cs\.status === \"ready\" \? `Ready to confirm", js), \
        "the page's Ready to confirm is not behind judgeable()"
    assert hasattr(fx, "judgeable"), "findings.judgeable() does not exist"

    # behaviour: one finding that is not judgeable (fixed, ready, data stopped). Every leak is collected, so a
    # broken judgeable() lists each surface and transition it reaches.
    fid, t2 = _ready_then_stopped(app)
    bad = []
    texts = _surface_texts(app, fid, t2)
    for name, text in texts.items():
        bad += [f"{name} shows {x!r}" for x in _offered(text)]
        if "not judged" not in text.lower():
            bad.append(f"{name} doesn't say not judged")
    bad += [f"{name} doesn't say the clock is stopped" for name in ("list", "finding page", "hand-off link page",
                                                                    "export rows") if "clock is stopped" not in texts[name]]
    page = fx.public(app, fx.load(app, fid), ADMIN, t2)
    if page["can_verify"] is not False or page["judgeable"]["ok"] is not False:
        bad.append("public() offers to verify it")
    # the checker: never advances it, never leaves or stores "ready" while it can't be judged
    before = fx.load(app, fid)["check_state"]
    fx._check_fixed(app, fx.reporting(app, t2 + 2 * H), t2 + 2 * H)
    after = fx.load(app, fid)
    if after["check_state"]["status"] == "ready" or after["check_state"]["days_clear"] > before["days_clear"]:
        bad.append(f"the clear-period clock: {after['check_state']['status']}, {after['check_state']['days_clear']} days")
    for action in GATED_ACTIONS:
        try:
            fx.act(app, fid, action, {}, OTHER, now=t2 + 2 * H)
            bad.append(f"act({action}) went through")
        except fx.FindingError as exc:
            if "not judged since" not in str(exc):
                bad.append(f"act({action}) refused without judgeable()'s words: {exc}")
    assert fx.load(app, fid)["state"] == "fixed" or bad
    assert not _judgeable(app, fx.load(app, fid), t2).ok or bad
    assert not bad, bad


def test_a_judgeable_fixed_finding_is_still_ready_and_verifiable_everywhere(app):  # noqa: F811 - fixtures
    fid, t2 = _ready_then_stopped(app, stop=False)
    f = fx.load(app, fid)
    assert _judgeable(app, f, t2).ok
    texts = _surface_texts(app, fid, t2)
    for name in ("list", "finding page", "today", "export rows", "xlsx", "pdf"):
        assert READY in texts[name], (name, texts[name][:2000])
    assert "watching the data" in texts["hand-off link page"] and "not judged since" not in texts["hand-off email"]
    assert fx.public(app, f, ADMIN, t2)["can_verify"] is True
    fx._check_fixed(app, fx.reporting(app, t2 + 2 * H), t2 + 2 * H)
    st = fx.load(app, fid)["check_state"]
    assert st["status"] == "ready" and st["checked_at"] == t2 + 2 * H, st  # looked at hourly, not every minute
    assert fx.act(app, fid, "verify", {}, OTHER, now=t2)["state"] == "verified"


# ------------------------------------------------------------------ the routes that serve a finding

# the routes that show a finding's state: each must say "not judged" for the not-judgeable finding (the positive
# assertion). The negative one is behavioural, over every GET route in the app's route table: no path or name filter.
ACT = "/findings/{n}/(ack|assign|fixed|verify|wontfix|reopen|snooze|unsnooze|recompute)"
SHOWN = {("GET", "/findings"), ("POST", "/findings"), ("GET", "/findings/{n}"), ("PATCH", "/findings/{n}"),
         ("POST", ACT), ("GET", "/f/{id}"), ("POST", "/f/{id}/ack"), ("POST", "/f/{id}/fixed"), ("POST", "/f/{id}/claim"),
         ("POST", "/f/{id}/note"), ("GET", "/morning"),
         ("GET", "/findings/export.xlsx"), ("GET", "/findings/export.pdf")}


def _alternatives(template: str) -> list[str]:
    """A route template's alternatives: each of a group, .* as index.html; parameters left as they are."""
    t = template.replace(".*", "index.html").replace(")?", ")")
    m = re.search(r"\(([^()]*)\)", t)
    return [p for alt in m.group(1).split("|") for p in _alternatives(t[:m.start()] + alt + t[m.end():])] if m else [t]


def _fill(t: str, ids: list[str]) -> list[str]:
    """Concrete paths: {n} and {id} filled from the fixture ({n} with the numeric ones)."""
    m = re.search(r"\{(n|id)\}", t)
    if not m:
        return [t]
    return [p for v in (ids if m.group(1) == "id" else [x for x in ids if x.isdigit()])
            for p in _fill(t[:m.start()] + v + t[m.end():], ids)]


def _paths(template: str, ids: list[str]) -> list[str]:
    return [p for t in _alternatives(template) for p in _fill(t, ids)]


# GET routes that answer the fixture with an error whatever it is given (none of them serves a finding): the sweep
# can't see what they would show, so each is listed with why. A new one fails until it answers or is listed.
NO_ANSWER = {
    **{k: "needs parameters of its own (points, a range, a site's data): 400" for k in (
        "/analysis/cycling", "/analysis/oscillation", "/energy/baseline", "/energy/compare", "/energy/shutdown", "/reports/savings", "/ingest/history", "/kpis", "/kpis/peak",
        "/evidence", "/evidence/report", "/export/readings.csv", "/records/edits", "/records/search", "/schedules", "/writes")},
    **{k: "a calc's: the fixture has none (404)" for k in (
        "/calcs/{n}", "/calcs/{n}/versions", "/calcs/{n}/diff", "/calcs/{n}/params", "/calcs/{n}/params/audit",
        "/calcs/{n}/explain", "/calcs/{n}/quality", "/calcs/{n}/audit", "/calcs/{n}/runs", "/calcs/{n}/removal",
        "/calcs/{n}/versions/{n}", "/calcs/{n}/versions/{n}/code")},
    **{k: "a dashboard's: the fixture has none (404)" for k in (
        "/dashboards/{id}", "/dashboards/{id}/data", "/dashboards/{id}/report")},
    "/sources/{id}/report": "a source's: the fixture has none (404)",
    "/findings/logo": "the PDF's logo: none uploaded (404)",
    "/findings/by-unit": "a unit's past faults and repairs: needs its equip id (400)",
    "/records/clinical": "the clinical rooms a unit or site serves: needs its id (400)",
    "/findings/{n}/links/{n}/message": "a hand-off link's message: the filled-in id is no link of this finding (404)",
    "/auth/users/{id}/access": "a person's: the fixture's ids are none (404). It gives a finding's number and title, no state",
    **{k: "the tagging workbench needs an equip or point id (404)" for k in (
        "/tagging/equip", "/tagging/point", "/tagging/workbench")},
    **{f"/connectors/bacnet/api/{k}": "the BACnet connector isn't running in tests (503)" for k in (
        "status", "bacnet/network", "connections", "connections/{id}/alarms", "connections/{id}/schedules", "devices",
        "jobs", "jobs/{id}", "announced", "modbus/connections")},
}


def _body_text(r) -> str:
    ctype = r.headers.get("Content-Type", "")
    if "spreadsheet" in ctype:
        return _sheets(r.content)["_all"]
    if "pdf" in ctype:
        return " ".join(_pdf(r.content)[0])
    return r.text


def _at(monkeypatch, t):
    """The findings modules' clock at t (a served request reads time.time()); sign-in keeps the real one."""
    import time as real
    import types

    from baler.single import (
        findings_export,
        findings_handoff,
        findings_morning,
        findings_pdf,
    )

    clock = types.SimpleNamespace(**{k: getattr(real, k) for k in dir(real) if not k.startswith("_")})
    clock.time = lambda: t
    for m in (fx, findings_export, findings_handoff, findings_morning, findings_pdf):
        monkeypatch.setattr(m, "time", clock)


@pytest.mark.parametrize("case", ["data stopped", "a gap no check saw"])
def test_every_route_that_serves_a_finding_honors_judgeable(app, served, monkeypatch, case):  # noqa: F811 - fixtures
    import requests

    from baler.single import findings_handoff as fh

    base, h = served
    fid, t2 = _ready_then_stopped(app) if case == "data stopped" else _ready_then_unseen_gap(app)
    _at(monkeypatch, t2)
    token, _link = fh.issue(app, fid, "Pat", "pat@example.com", "admin", now=t2)
    a = h["admin"]
    # every GET route the app has, its parameters filled from the fixture: none shows "Ready to confirm" or offers
    # to confirm the finding, wherever it lives and whatever it is called
    bad = []
    ids = [str(fid), token, f"F-{fx.load(app, fid)['number']}"]
    asked, silent = 0, set()
    for method, prefix, _fn, _pats, templates in app.routes:
        if method != "GET":
            continue
        for alt in {x for t in (templates or (prefix,)) for x in _alternatives(t)}:
            answered = False
            for path in _fill(alt, ids):
                r = requests.get(f"{base}{path}", params={"state": "all", "site": SITE["alpha"]}, headers=a,
                                 timeout=60)
                asked += 1
                answered |= r.status_code < 400
                text = _body_text(r)
                bad += [f"GET {path} shows {x!r}" for x in _offered(text)]
                if re.search(r'"can_verify":\s*true', text):
                    bad.append(f"GET {path} offers to verify it")
            if not answered:
                silent.add(alt)
    # a route that only answers with an error was not seen: it is listed with why, or it fails here
    assert silent == set(NO_ANSWER), (sorted(silent - set(NO_ANSWER)), sorted(set(NO_ANSWER) - silent))
    assert asked > 60 and not bad, bad
    got = {
        ("GET", "/findings"): requests.get(f"{base}/findings?state=all", headers=a, timeout=30),
        ("POST", "/findings"): requests.post(f"{base}/findings", headers=a, timeout=30,
                                             json={"rule_id": "r-hc", "equip": "@" + EQ["alpha.ahu1"]}),
        ("GET", "/findings/{n}"): requests.get(f"{base}/findings/{fid}", headers=a, timeout=30),
        ("PATCH", "/findings/{n}"): requests.patch(f"{base}/findings/{fid}", headers=a, json={}, timeout=30),
        ("POST", ACT): requests.post(f"{base}/findings/{fid}/verify", headers=h["operator"], json={}, timeout=30),
        ("GET", "/f/{id}"): requests.get(f"{base}/f/{token}", timeout=30),
        ("POST", "/f/{id}/ack"): requests.post(f"{base}/f/{token}/ack", timeout=30),
        ("POST", "/f/{id}/fixed"): requests.post(f"{base}/f/{token}/fixed", data={"done": "again"}, timeout=30),
        ("POST", "/f/{id}/note"): requests.post(f"{base}/f/{token}/note", data={"note": "later"}, timeout=30),
        ("POST", "/f/{id}/claim"): requests.post(f"{base}/f/{token}/claim", data={"answer": "not_fault", "note": "x"},
                                                 timeout=30),
        ("GET", "/morning"): requests.get(f"{base}/morning?site={SITE['alpha']}", headers=a, timeout=30),
        ("GET", "/findings/export.xlsx"): requests.get(f"{base}/findings/export.xlsx", headers=a, timeout=60),
        ("GET", "/findings/export.pdf"): requests.get(f"{base}/findings/export.pdf", headers=a, timeout=60),
    }
    assert set(got) == SHOWN
    for key, r in got.items():
        text = _body_text(r)
        bad += [f"{key} shows {x!r}" for x in _offered(text)]
        if "not judged" not in text.lower():
            bad.append(f"{key} doesn't say not judged ({r.status_code})")
    if got[("POST", ACT)].status_code != 409:
        bad.append(f"verify answered {got[('POST', ACT)].status_code}")
    assert not bad, bad
    assert fx.load(app, fid)["state"] == "fixed"


# ------------------------------------------------------------------ review of 2bae366

def _ready_then_unseen_gap(app):  # noqa: F811 - fixtures
    """M1's case: ready; every point silent 2h23m between hourly checks; data back; inside the hour."""
    fid = _ready(app)
    t = NOW + 9 * D + 2.4 * H
    for p in AHU1:
        write(app, p, NOW + 9 * D + 2.3 * H, t + 600)
    for p in OTHERS[3:]:
        write(app, p, NOW + 9 * D, t + 600)
    fx.sync(app, t)
    return fid, t


def _ready_then_gone(app, _monkeypatch):  # noqa: F811 - fixtures
    """Ready; then its flagged point leaves the model while its readings keep arriving."""
    from baler import record_edit

    fid = _ready(app)
    for p in AHU1:
        write(app, p, NOW + 9 * D, NOW + 12 * D)
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    t = NOW + 9 * D + 2 * H
    fx.sync(app, t)
    return fid, t


def _ready_then_check_stalled(app, monkeypatch):  # noqa: F811 - fixtures
    """Ready; its data keeps coming, but the hourly clear check stops running (it stays stopped in the sweep)."""
    fid = _ready(app)
    for p in AHU1:
        write(app, p, NOW + 9 * D, NOW + 20 * D)
    monkeypatch.setattr(fx, "_check_fixed", lambda *_a, **_k: 0)
    t = fx.load(app, fid)["check_state"]["checked_at"] + D
    fx.sync(app, t)
    return fid, t


_CASES = {"data stopped": lambda a, _mp: _ready_then_stopped(a), "a gap no check saw":
          lambda a, _mp: _ready_then_unseen_gap(a), "points gone from the model": _ready_then_gone,
          "checker stalled": _ready_then_check_stalled}


def _ready(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 3 * D + H, NOW - 3 * D + 2 * H)
    fx.sync(app, NOW - 3 * D + 3 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "replaced actuator"}, OPERATOR, now=NOW - 3 * D + 4 * H)
    for p in AHU1:
        write(app, p, NOW, NOW + 9 * D)  # last reading NOW+9D-300
    fx.sync(app, NOW + 9 * D + 1.5 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "ready"
    return fid


def test_a_ready_finding_whose_data_stopped_between_hourly_checks_is_not_verifiable(app):  # noqa: F811 - fixtures
    """M1: a 2h23m silence (longer than not_reporting_minutes) that no hourly check saw; data back; verify inside
    the hour. judgeable() sees it, everything agrees, and the next check withdraws ready and restarts the clock."""
    fid = _ready(app)
    t = NOW + 9 * D + 2.4 * H
    for p in AHU1:
        write(app, p, NOW + 9 * D + 2.3 * H, t)
    fx.sync(app, t)  # this finding's hourly check isn't due
    f = fx.public(app, fx.load(app, fid), ADMIN, t)
    assert not f["judgeable"]["ok"] and not f["can_verify"] and f["state_word"] != READY, f["state_word"]
    try:
        out = fx.act(app, fid, "verify", {}, OTHER, now=t)["state"]
    except fx.FindingError as exc:
        out = str(exc)
    assert "not judged from" in out, out
    for p in AHU1:
        write(app, p, t, t + 2 * H)
    fx.sync(app, t + 1.2 * H)
    st = fx.load(app, fid)["check_state"]
    assert st["status"] == "waiting" and st["days_clear"] == 0 and st.get("restarted"), st
    assert len(_events(app, fid, "clock restarted")) == 1


def test_a_point_no_longer_in_the_graph_is_not_judgeable_whatever_its_readings(app):  # noqa: F811 - fixtures
    """M2 (C, C2, C3): the points are resolved live against the graph; the frozen list only says which."""
    from baler import record_edit

    fid = _ready(app)
    for p in AHU1:
        write(app, p, NOW + 9 * D, NOW + 12 * D)  # its readings keep arriving
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    assert uri("alpha.ahu1.hv") not in fx.reporting(app, NOW + 9 * D + 2 * H)["map"]
    for at in (NOW + 9 * D + 2 * H, NOW + 9 * D + 2 * H + 30 * 60, NOW + 9 * D + 5 * H):
        j = _judgeable(app, fx.load(app, fid), at)
        assert not j.ok and "no longer in the model" in j.words, j
    # an alarm still open on it: a point gone is not "a fault on now" either, even with another point reporting
    assert not _judgeable(app, {**fx.load(app, fid), "occurring": True}, NOW + 9 * D + 2 * H).ok
    for k in range(1, 30):
        fx.sync(app, NOW + 9 * D + k * 2 * H)
    t = NOW + 9 * D + 60 * H
    f = fx.public(app, fx.load(app, fid), ADMIN, t)
    assert not f["can_verify"] and f["check_state"]["status"] == "not_judged", f["check_state"]
    try:
        out = fx.act(app, fid, "verify", {}, OTHER, now=t)["state"]
    except fx.FindingError as exc:
        out = str(exc)
    assert out != "verified" and "no longer in the model" in out, out


def test_the_restart_counts_from_when_the_data_came_back_not_from_the_check(app):  # noqa: F811 - fixtures
    """L3 (test_F): fixed in a gap the checker saw; data back 22:00 local; the next check at 00:00. The day after
    the return counts."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * D, NOW - 2 * D + H)
    fx.sync(app, NOW - 2 * D + 2 * H)
    fid = only(app, subject=EQ["alpha.ahu1"])["id"]
    fx.act(app, fid, "fixed", {"done": "x"}, OPERATOR, now=NOW + 5 * H)  # the data stopped at NOW
    fx.sync(app, NOW + 6 * H)
    assert fx.load(app, fid)["check_state"]["status"] == "not_judged"
    for p in AHU1:
        write(app, p, NOW + 1 * D + 10 * H, NOW + 10 * D)  # back Dec 24 22:00 EST
    fx.sync(app, NOW + 1 * D + 12 * H)  # Dec 25 00:00 EST
    st = fx.load(app, fid)["check_state"]
    assert st["restarted"]["until_local"] == "2026-12-24 22:00 EST", st["restarted"]
    fx.sync(app, NOW + 3 * D)  # Dec 26 12:00 EST: Dec 25 is whole and clear
    st = fx.load(app, fid)["check_state"]
    assert st["days_clear"] == 1, st


def test_one_history_line_per_gap(app):  # noqa: F811 - fixtures
    """L4 (test_B): hourly checks through a gap and after it: the restart is said once."""
    one = _fixed_on(app, "alpha.ahu1.hv", "alpha.ahu1", NOW - 2 * D)
    for p in AHU1:
        write(app, p, NOW, NOW + 4 * D)
    for k in range(13):
        fx.sync(app, NOW + 4 * D + 2.5 * H + k * H)
    for p in AHU1:
        write(app, p, NOW + 5 * D, NOW + 7 * D)
    for k in range(30):
        fx.sync(app, NOW + 5 * D + 1 * H + k * H)
    said = [(e["action"], e["note"]) for e in fx.history(app, one) if "restarted" in (e["note"] or "")]
    assert len(said) == 1 and said[0][0] == "clock restarted", said


def test_the_writer_discovery_reads_sql_however_it_is_built(tmp_path):
    (tmp_path / "m.py").write_text(
        'Q = "update findings set "\n'
        'def a(c):\n    c.execute("update findings set check_state = ? where id = ?")\n'
        'def b(c):\n    q = "UPDATE findings SET "\n    q += "state = \'verified\'"\n    c.execute(q)\n'
        'def d(c):\n    c.execute(Q + "state = 1 WHERE x")\n'
        'def e(c):\n    c.execute("UPDATE findings SET occurring = 1 WHERE id = ? AND state = \'fixed\'")\n'
        'def g(c):\n    c.execute("UPDATE findings SET (state, updated_at) = (?, ?) WHERE id = ?")\n'
        'def h(c):\n    c.execute(\'UPDATE "findings" SET "state" = ?\')\n'
        'def i(c, s):\n    c.execute(f"UPDATE findings SET updated_at = ?, {s} WHERE id = ?")\n'
        'def j(c):\n    c.execute("UPDATE main.findings SET state = %s WHERE id = %s" % ("x", 1))\n'
        'def k(c):\n    c.execute("INSERT OR REPLACE INTO findings (id, state) VALUES (?, ?)")\n'
        'def m(c):\n    c.execute("INSERT INTO findings (id) VALUES (?) ON CONFLICT (id) DO UPDATE SET state = ?")\n'
        'def n(c):\n    c.execute("UPDATE finding_links SET revoked_at = ? WHERE state = 1")\n'
        'def o(c):\n    c.execute("UPDATE OR IGNORE findings SET check_state = ?".format())\n')
    assert {fn for _m, fn in _writers(tmp_path)} == {"a", "b", "d", "g", "h", "i", "j", "k", "m", "o"}


def test_the_action_discovery_reads_every_way_act_tells_actions_apart():
    src = ('VERIFYING = ("verify", "bless")\nSTEPS = {"ack": 1}\n'
           'def act(app, fid, action, req, actor):\n'
           '    local = {"poke": 2}\n    a = action\n'
           '    if action == "fixed": pass\n    elif action in VERIFYING: pass\n'
           '    elif action not in ["wontfix", "reopen"]: pass\n    elif a == "alias": pass\n'
           '    elif action in frozenset(("snooze",)): pass\n    x = STEPS[action]\n    y = local.get(action)\n'
           '    if action.startswith("auto_"): pass\n'
           '    match action:\n        case "m1" | "m2": pass\n'
           '    if (b := action.strip()) and b == "walrus": pass\n    elif action.lower() == "lowered": pass\n'
           '    elif operator.eq(action, "op"): pass\n    c: str = action.casefold()\n'
           '    if c in {"annotated"}: pass\n    event(c, STEPS[action])\n'
           '    for a in (action,):\n        if a == "loopalias": pass\n'
           '    if any(x == "compalias" for x in [action]): pass\n'
           '    with ctx(action) as w:\n        if w == "withalias": pass\n')
    assert _discover_actions(src) == {"fixed", "verify", "bless", "wontfix", "reopen", "alias", "snooze", "ack",
                                      "poke", "auto_*", "m1", "m2", "walrus", "lowered", "op", "annotated",
                                      "loopalias", "compalias", "withalias", "?"}  # "?": ctx(action) takes any
    # a call that takes any action (getattr dispatch) or passes it on to code the guard can't read: "?"
    assert _discover_actions('def act(app, fid, action, req, actor):\n    getattr(M, "_do_" + action)(app)\n') \
        == {"?"}
    assert _discover_actions('def act(app, fid, action, req, actor):\n    handle(app, action)\n') == {"?"}


def test_the_table_name_discovery_finds_the_table_however_a_statement_is_assembled(tmp_path):
    (tmp_path / "m.py").write_text(
        '"""A docstring about findings."""\n'
        'def a(c):\n    """Writes findings."""\n    c.execute(" ".join(["UPDATE", "findings", "SET", "state", "=", "1"]))\n'
        'def b(c):\n    c.execute(b"UPDATE Findings SET check_state = 1".decode())\n'
        'def d(c):\n    c.execute("UPDATE finding_links SET x = 1")\n'
        'def e():\n    def inner(c):\n        c.execute("update FINDINGS set state = 2")\n    return inner\n'
        'T = "findings"\n')
    assert _table_named(tmp_path) == {("m", "a"), ("m", "b"), ("m", "e.inner"), ("m", "<module>")}


def test_a_point_removed_as_its_readings_stop_is_not_judgeable_before_not_reporting_minutes(app):  # noqa: F811
    """M2 (C2): removed from the graph when its readings stop: 30 minutes on, its last-known reading is recent,
    and it is still not judgeable."""
    from baler import record_edit

    fid = _ready(app)
    for p in AHU1:
        write(app, p, NOW + 9 * D, NOW + 9 * D + 2 * H)
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    j = _judgeable(app, fx.load(app, fid), NOW + 9 * D + 2 * H + 30 * 60)
    assert not j.ok and "no longer in the model" in j.words, j


def test_an_open_data_item_whose_point_left_the_graph_is_not_judgeable(app):  # noqa: F811 - fixtures
    from baler import record_edit

    later = NOW + 4 * H  # the fixture's data ends at NOW: every point not reporting by then
    fx.sync(app, later)
    item = next(f for f in fx.listing(app, _everything(), state="all", now=later) if f["kind"] == "data")
    assert _judgeable(app, fx.load(app, item["id"]), later).ok
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    j = _judgeable(app, fx.load(app, item["id"]), later)
    assert not j.ok and "no longer in the model" in j.words, j


def test_a_restart_keeps_one_history_line_through_still_on(app):  # noqa: F811 - fixtures
    """L4: restarted, then the fault is on for a while (still on), then clear again: the gap is said once."""
    one = _fixed_on(app, "alpha.ahu1.hv", "alpha.ahu1", NOW - 2 * D)
    for p in AHU1:
        write(app, p, NOW, NOW + 4 * D)
    fx.sync(app, NOW + 4 * D + 12 * H)
    for p in AHU1:
        write(app, p, NOW + 5 * D, NOW + 9 * D)
    fx.sync(app, NOW + 5 * D + 2 * H)
    assert fx.load(app, one)["check_state"].get("restarted")
    # a fault replayed later over the period (back-filled), on since before the fix: "still on" (it persists),
    # never a recurrence (one that began after the fix and is on now is a recurrence: test_single_findings_operator)
    aid = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * D + 2 * H, backfilled=1)
    fx.sync(app, NOW + 5 * D + 4 * H)
    got = fx.load(app, one)
    assert (got["state"], got["check_state"]["status"]) == ("fixed", "still_on"), got["check_state"]
    with app.pool.connection() as conn:
        conn.execute("UPDATE alarms SET cleared_at = ? WHERE id = ?", (NOW + 5 * D + 5 * H, aid))
    for k in range(6, 30):
        fx.sync(app, NOW + 5 * D + k * H)
    assert fx.load(app, one)["check_state"]["status"] == "waiting"
    said = [(e["action"], e["note"]) for e in fx.history(app, one) if "restarted" in (e["note"] or "")]
    assert len(said) == 1, said


# ------------------------------------------------------------------ review of b66f3f9: the asymmetry rule

def _two_points_in_fault(app):  # noqa: F811 - fixtures
    """AHU-1's finding over two points, both with a fault open on them now (the fixture's data ends at NOW)."""
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * H)
    alarm(app, "r-hc", "alpha.ahu1.dat", NOW - 2 * H)
    fx.sync(app, NOW)
    f = only(app, subject=EQ["alpha.ahu1"])
    assert f["occurring"] and len(fx._snap_points(app, f["id"])) == 2
    return f["id"]


# the surfaces that say whether the fault is on now
SAYS_NOW = ("list", "finding page", "today", "hand-off email", "hand-off link page", "export rows")


def _partial_everywhere(app, fid, at, partial):  # noqa: F811 - fixtures
    texts = _surface_texts(app, fid, at)
    p = fx.public(app, fx.load(app, fid), ADMIN, at)
    bad = [] if p["state_word"] == f"Fault now ({partial})" else [f"state word {p['state_word']!r}"]
    bad += [f"{k} doesn't say {partial!r}: {texts[k][:300]!r}" for k in SAYS_NOW if partial not in texts[k]]
    bad += [f"{k} says not happening now" for k in SAYS_NOW if "ot happening" in texts[k]]
    unit = json.loads(texts["today"])["unit"][0]
    if unit["words"] != f"Fault now ({partial})":
        bad.append(f"Today's unit card says {unit['words']!r}")
    bad += [] if not p["can_verify"] and not p["judgeable"]["ok"] else ["the negative verdict is ok"]
    # the export: judged on part of its points, said as partial; never also "not judged" or "not known"
    if texts["export not-judged sheet"]:
        bad.append(f"the export's not-judged sheet lists it: {texts['export not-judged sheet']}")
    if "not known" in texts["export cover"] or partial not in texts["export cover"]:
        bad.append(f"the export's cover: {texts['export cover']}")
    assert not bad, bad


def test_a_fault_on_one_point_while_another_left_the_model_is_fault_now_marked_partial(app):  # noqa: F811
    """HIGH 1 (test_N2): positive verdicts need one live point showing the fault; the deleted one doesn't negate it,
    and every surface, Today's unit card included, says it is partial."""
    from baler import record_edit

    fid = _two_points_in_fault(app)
    record_edit.delete_record(app.store, uri("alpha.ahu1.dat"))
    for p in AHU1:
        write(app, p, NOW, NOW + H)
    _partial_everywhere(app, fid, NOW + 30 * 60, "1 of 2 points; AHU-1 DAT no longer in the model")


def test_a_fault_on_one_point_while_another_stopped_is_fault_now_marked_partial(app):  # noqa: F811 - fixtures
    """HIGH 2 (test_N2b): never at full confidence."""
    fid = _two_points_in_fault(app)
    write(app, "alpha.ahu1.hv", NOW, NOW + 4 * H)  # DAT's last reading NOW - 300
    _partial_everywhere(app, fid, NOW + 3 * H, "1 of 2 points; AHU-1 DAT not reporting since 2026-12-23 11:55 EST")


def test_a_fault_whose_points_all_left_the_model_is_not_judged_on_today_too(app):  # noqa: F811 - fixtures
    """MEDIUM 3 (test_N2c): every point gone: not judged, on Today's unit card and in its "action now" too."""
    from baler import record_edit

    fid = _two_points_in_fault(app)
    record_edit.delete_record(app.store, uri("alpha.ahu1.dat"))
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    at = NOW + 30 * 60
    for p in ("alpha.ahu1.datsp", "alpha.ahu1.cv"):  # the unit's other points report
        write(app, p, NOW, NOW + H)
    p = fx.public(app, fx.load(app, fid), ADMIN, at)
    texts = _surface_texts(app, fid, at)
    unit = json.loads(texts["today"])["unit"][0]
    bad = [f"{k} says the fault is on" for k in SAYS_NOW if "ault now" in texts[k] or "appening now" in texts[k]
           or "appening right now" in texts[k]]
    if not unit["words"].startswith("Open finding, not judged"):
        bad.append(f"Today's unit card says {unit['words']!r}")
    if p["judgeable"]["ok"] or p["judgeable"].get("on"):
        bad.append(f"judgeable: {p['judgeable']}")
    assert not bad, bad


def test_a_point_back_in_the_model_restarts_the_clock_from_the_check_that_sees_it(app):  # noqa: F811 - fixtures
    """MEDIUM 4 (test_N1, test_N1b): HV leaves the model while its readings keep coming, and is re-added at 00:30
    local. The restart's until is the first check that sees it back, never earlier, so the day the point was missing
    for never counts."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from test_single_findings import RECS, oh

    from baler import record_edit
    from baler.haystack_import import import_records

    tz = ZoneInfo("America/Toronto")
    one = _fixed_on(app, "alpha.ahu1.hv", "alpha.ahu1", NOW - 2 * D)
    for p in AHU1:
        write(app, p, NOW, NOW + 20 * D)
    gone_at = datetime(2026, 12, 26, 12, 0, tzinfo=tz).timestamp()
    back_at = datetime(2026, 12, 28, 0, 30, tzinfo=tz).timestamp()
    t = NOW + 2 * H + 40 * 60  # checks at :40
    while t < gone_at:
        fx.sync(app, t)
        t += H
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    while t < back_at:
        fx.sync(app, t)
        t += H
    was_gone = fx.load(app, one)["check_state"].get("gone")
    import_records(app.store, [oh.from_hayson(next(r for r in RECS if r["id"]["val"] == "alpha.ahu1.hv"))], "site")
    fx.sync(app, t)  # 00:40: the first check that sees it back
    st = fx.load(app, one)["check_state"]
    until = (st.get("restarted") or {}).get("until")
    assert until == t and until >= back_at, st.get("restarted")
    # recorded in check_state: first seen gone (the 12:40 check), and back (the restart)
    assert was_gone == {uri("alpha.ahu1.hv"): gone_at + 40 * 60} and "gone" not in st, (was_gone, st)
    ready = None
    for k in range(1, 10 * 24):
        fx.sync(app, t + k * H)
        if fx.load(app, one)["check_state"]["status"] == "ready":
            ready = datetime.fromtimestamp(t + k * H, tz).date().isoformat()
            break
    assert ready == "2027-01-05", ready  # whole days after the return: Dec 29 .. Jan 4


def test_a_clear_check_that_has_not_run_is_not_judged_and_reads_nothing(app, monkeypatch):  # noqa: F811 - fixtures
    """MEDIUM 5: a "ready" whose clear check last ran more than 2 x CHECK_EVERY ago, or that says no time, is not
    judgeable for a negative judgment (default-deny), and no history is read to find out."""
    from baler.single import history

    fid = _ready(app)
    for p in AHU1:  # its data keeps coming: only the check is late
        write(app, p, NOW + 9 * D, NOW + 20 * D)
    f = fx.load(app, fid)
    at = f["check_state"]["checked_at"]
    assert _judgeable(app, f, at + 1.5 * H).ok

    def no_reading(*_a, **_k):
        raise AssertionError("history read")

    monkeypatch.setattr(history, "read_arrays", no_reading)
    for later in (at + 2 * H + 60, at + D, at + 7 * D):
        j = _judgeable(app, f, later)
        assert not j.ok and j.words == "not judged: not checked since 2027-01-01 13:30 EST", j
        p = fx.public(app, f, ADMIN, later)
        assert not p["can_verify"] and p["state_word"] != READY, p["state_word"]
    no_time = {**f, "check_state": {k: v for k, v in f["check_state"].items() if k != "checked_at"}}
    j = _judgeable(app, no_time, at + 60)
    assert not j.ok and "no time" in j.words, j
    monkeypatch.undo()
    with pytest.raises(fx.FindingError, match="not checked since"):
        fx.act(app, fid, "verify", {}, OTHER, now=at + 3 * H)


def test_an_hourly_ticker_checks_every_hour(app):  # noqa: F811 - fixtures
    """MEDIUM 5: due at exactly CHECK_EVERY, not the tick after (a strict < checked every other hour)."""
    fid = _ready(app)
    at = fx.load(app, fid)["check_state"]["checked_at"]
    for k in range(1, 4):
        fx._check_fixed(app, fx.reporting(app, at + k * fx.CHECK_EVERY), at + k * fx.CHECK_EVERY)
        assert fx.load(app, fid)["check_state"]["checked_at"] == at + k * fx.CHECK_EVERY, k


def test_a_point_out_of_the_model_between_hourly_checks_restarts_the_clock(app):  # noqa: F811 - fixtures
    """Review of a6214e5 (r3): ready; HV leaves the model between two hourly checks (a tick sees it), and is back
    before the next hourly check. The clock restarts from the check that sees it back: "ready" doesn't stand."""
    from test_single_findings import RECS, oh

    from baler import record_edit
    from baler.haystack_import import import_records

    fid = _ready(app)  # checked at NOW + 9D + 1.5H
    for p in AHU1:
        write(app, p, NOW + 9 * D, NOW + 12 * D)
    record_edit.delete_record(app.store, uri("alpha.ahu1.hv"))
    mid = NOW + 9 * D + 1.8 * H
    fx.sync(app, mid)  # the minute tick: not an hourly check, but the model changed
    st = fx.load(app, fid)["check_state"]
    assert st["status"] == "not_judged" and st.get("gone") == {uri("alpha.ahu1.hv"): mid}, st
    import_records(app.store, [oh.from_hayson(next(r for r in RECS if r["id"]["val"] == "alpha.ahu1.hv"))], "site")
    back = NOW + 9 * D + 1.9 * H
    fx.sync(app, back)  # the tick that sees it back
    fx.sync(app, NOW + 9 * D + 2.6 * H)
    st = fx.load(app, fid)["check_state"]
    p = fx.public(app, fx.load(app, fid), ADMIN, NOW + 9 * D + 2.7 * H)
    assert st["status"] == "waiting" and (st.get("restarted") or {}).get("until") == back, st
    assert not p["can_verify"] and p["state_word"] != READY, p["state_word"]
    assert len(_events(app, fid, "clock restarted")) == 1


# ------------------------------------------------------------------ OP-1: a building fault is decided by the stored flag

def _uses_current_state(tree) -> list[str]:
    """Where findings.sync or raise_finding reads the units' reporting state now (rep["stale"], rep["last"],
    _equip_dead) to decide anything: never, the stored flag decides (fault_validity)."""
    bad = []
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in ("sync", "raise_finding")):
        for n in ast.walk(fn):
            if isinstance(n, ast.Name) and n.id == "_equip_dead":
                bad.append(f"{fn.name}: _equip_dead (line {n.lineno})")
            if (isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant)
                    and n.slice.value in ("stale", "last", "limit")):
                bad.append(f"{fn.name}: [{n.slice.value!r}] (line {n.lineno})")
    return bad


def test_no_path_decides_a_building_fault_from_the_reporting_state_now():
    assert not _uses_current_state(ast.parse((SRC / "findings.py").read_text())), \
        _uses_current_state(ast.parse((SRC / "findings.py").read_text()))
    # the guard itself: the pre-fix A6 filter is caught
    old = "def sync(app):\n    members = [m for m in members if m[1] not in rep['stale']]\n    dead = _equip_dead(rep)\n"
    assert len(_uses_current_state(ast.parse(old))) == 2


@pytest.mark.parametrize("now_says", ["every point stale now", "every point reporting now"])
def test_holding_a_fault_reads_the_stored_flag_whatever_reporting_says_now(app, monkeypatch, now_says):  # noqa: F811
    good = alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 5 * H, NOW - 4 * H)
    bad = alarm(app, "r-hc", "alpha.ahu2.dat", NOW - 5 * H, NOW - 4 * H)
    with app.pool.connection() as conn:  # stored when they were judged
        conn.execute("UPDATE alarms SET inputs_valid = 1, inputs_why = 'its point was reporting' WHERE id = ?", (good,))
        conn.execute("UPDATE alarms SET inputs_valid = 0, inputs_why = 'judged on stale data' WHERE id = ?", (bad,))
    real = fx.reporting

    def says(app, now):
        rep = real(app, now)
        if now_says == "every point stale now":
            return {**rep, "stale": {u: None for u in rep["map"]}, "last": {}}
        return {**rep, "stale": {}}
    monkeypatch.setattr(fx, "reporting", says)
    fx.sync(app, NOW)
    held = sorted(f["subject"] for f in fx.listing(app, _everything(), state="all", now=NOW) if f["kind"] == "rule")
    assert held == [EQ["alpha.ahu1"]], held


# ------------------------------------------------------------------ review of 26d6670 (LOW 3): the guard by behaviour
# The static discoveries above (actions, writers, the table's name) keep leaking: a transition keyed on another
# request field (a3), a route read only with a query flag (r3) or only by POST (r4), a writer that builds the
# table's name (w3, w4). So each half is ALSO checked by behaviour, over the complete set, on the not-judgeable
# finding: every route the app's router has (all methods, each GET also with every query flag its handler reads),
# every request field and value the findings modules compare against sent to every route that changes findings,
# the background loops run once, and every write to the findings table recorded with the function that made it
# (tests/_db_writes.py, sqlite3's authorizer). Each check reads the responses and the database, never the code shape.

# who may write findings.state or check_state (or insert or delete a finding) while it is not judgeable: the state
# writers listed above, by module and function
ALLOWED_WRITERS = {(f"baler.single.{m}", fn) for m, fn in STATE_WRITERS}
NEVER_STATE = {("baler.single.findings", "edit")}  # listed above for its own columns: never state or check_state
# who may write a finding's history or its frozen evidence at all (whatever else the authorizer hears of a table of
# the footprint, the terminal check judges)
TABLE_WRITERS = {"finding_events": {("baler.single.findings", "event")},
                 "finding_snapshots": {("baler.single.frozen", "create")}}


@pytest.fixture
def writes():
    """Every write to the findings table from here (before the app opens its connections: none is cached); the
    sweep widens it to every table of the footprint once the schema is there."""
    from _db_writes import record_writes

    with record_writes({"findings"}, allow=ALLOWED_WRITERS, skip={"baler.single.db"}) as w:
        yield w


def _func_source(fn) -> ast.AST | None:
    import inspect
    import textwrap

    try:
        return ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return None


def _query_flags(fn, param: str | None = None, depth: int = 2) -> set[str]:
    """Every query parameter a route handler reads (query.get("x"), query["x"], "x" in query), and those read by a
    function it hands the query to (to `depth`): the flags a GET is asked with."""
    import inspect

    tree = _func_source(fn)
    if tree is None:
        return set()
    try:
        names = list(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return set()
    param = param or (names[3] if len(names) > 3 else None)
    if not param:
        return set()

    def is_q(n):
        return isinstance(n, ast.Name) and n.id == param

    def consts(n):
        return {c.value for c in ast.walk(n) if isinstance(c, ast.Constant) and isinstance(c.value, str)}

    # a name a loop binds (for k in ("start", "end"), comprehensions too): the strings it runs over
    loops: dict[str, set] = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.For, ast.comprehension)) and isinstance(n.target, ast.Name):
            loops.setdefault(n.target.id, set()).update(consts(n.iter))
    try:
        closure = inspect.getclosurevars(fn).nonlocals
    except (TypeError, ValueError):
        closure = {}
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and is_q(n.func.value) \
                and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
            out.add(n.args[0].value)
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and \
                is_q(n.func.value) and n.args and isinstance(n.args[0], ast.Name):
            out |= loops.get(n.args[0].id, set())
        elif isinstance(n, ast.Subscript) and is_q(n.value) and isinstance(n.slice, ast.Constant) and \
                isinstance(n.slice.value, str):
            out.add(n.slice.value)
        elif isinstance(n, ast.Compare) and any(is_q(c) for c in n.comparators) and isinstance(n.left, ast.Constant) \
                and isinstance(n.left.value, str):
            out.add(n.left.value)
        elif isinstance(n, ast.Call) and depth > 0:  # handed on: what the callee reads from it
            if any(is_q(a) for a in n.args):  # a helper that reads it by name: arg(query, "site")
                out |= {a.value for a in n.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
            target = None
            if isinstance(n.func, ast.Name):
                target = closure.get(n.func.id) or fn.__globals__.get(n.func.id)
            elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name):
                target = getattr(fn.__globals__.get(n.func.value.id), n.func.attr, None)
            if not callable(target):
                continue
            try:
                params = list(inspect.signature(target).parameters)
            except (TypeError, ValueError):
                continue
            for i, a in enumerate(n.args):
                if is_q(a) and i < len(params):
                    out |= _query_flags(target, params[i], depth - 1)
            for k in n.keywords:
                if is_q(k.value) and k.arg:
                    out |= _query_flags(target, k.arg, depth - 1)
    return out


def _field(n) -> str | None:
    """The request field an expression reads: x.get("k"), x["k"] (or the first of an `or` that does)."""
    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args and \
            isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
        return n.args[0].value
    if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
        return n.slice.value
    if isinstance(n, ast.BoolOp):
        return next((k for k in map(_field, n.values) if k), None)
    return None


def _request_fields(trees) -> set[tuple[str, str]]:
    """(field, value) for every string a field read is compared against (==, !=, in, a match on it), and
    (field, "1") for a field only tested for ("k" in req): what a request could name to steer a handler."""
    out = set()
    for tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.Compare):
                sides = [n.left, *n.comparators]
                for s in sides:
                    k = _field(s)
                    if k:
                        out |= {(k, c.value) for o in sides if o is not s for c in ast.walk(o)
                                if isinstance(c, ast.Constant) and isinstance(c.value, str)}
                if isinstance(n.left, ast.Constant) and isinstance(n.left.value, str) and \
                        any(isinstance(op, (ast.In, ast.NotIn)) for op in n.ops):
                    out.add((n.left.value, "1"))
            elif isinstance(n, ast.Match) and _field(n.subject):
                out |= {(_field(n.subject), v) for c in n.cases for v in _patterns(c.pattern) if v != "*"}
    return out


def _bodies(pairs: set[tuple[str, str]]) -> list[dict]:
    """One body per (field, value), and one with a value for every field."""
    every: dict = {}
    for k, v in sorted(pairs):
        every.setdefault(k, v)
    return [{}, every] + [{k: v} for k, v in sorted(pairs)]


# the app's background loops (App.start_background and the loops it starts): each run once in the guard
BACKGROUND = {("alarms", "evaluate_all"), ("jobs", "tick"), ("sources", "tick"), ("fieldconn", "tick"),
              ("dashboards", "tick"), ("findings", "tick"), ("calc_engine", "tick"), ("calc_engine", "nightly"),
              ("calc_versions", "stage_tick"), ("notify", "dispatch"), ("weather", "sync_all"),
              ("rule_packs", "catch_up"), ("writes", "sweep"), ("history", "compact"), ("weather", "fix_old_tz"),
              ("connector_alarms", "evaluate"), ("calc_library", "upgrade"),
              # merge of sn-audit: the health and safety check's worker (it decides each rule's H&S equivalence and
              # stores it in hs_decisions; it is run here like every loop, and must move no finding)
              ("health_safety", "tick"),
              ("audit_log", "tick")}  # sends new audit rows to the log server (#551): reads histories, writes meta
NOT_RUN = {("demo", "start_feed"): "only with BALER_DEMO_LIVE: the demo's own feed of readings"}


def _background() -> set[tuple[str, str]]:
    """What App.start_background runs: module.fn(self ...) in it, and module.fn(app ...) (or app.x.fn()) in the loop
    of each module.start(self) it calls."""
    import importlib

    from baler.single.app import App

    out, starts = set(), []
    tree = _func_source(App.start_background)
    alias = {a.asname: a.name for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) for a in n.names if a.asname}
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and \
                n.args and isinstance(n.args[0], ast.Name) and n.args[0].id in ("self", "conn"):
            mod = alias.get(n.func.value.id, n.func.value.id)
            if n.func.attr == "start":
                starts.append((mod, n.func.attr))
            else:
                out.add((mod, n.func.attr))
    for mod, _ in starts:
        m = importlib.import_module(f"baler.single.{mod}")
        for n in ast.walk(_func_source(m.start)):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                if n.args and isinstance(n.args[0], ast.Name) and n.args[0].id == "app" and \
                        isinstance(n.func.value, ast.Name) and n.func.value.id != "threading":
                    out.add((mod, n.func.attr))
                elif isinstance(n.func.value, ast.Attribute) and isinstance(n.func.value.value, ast.Name) and \
                        n.func.value.value.id == "app" and not n.func.value.attr.startswith("_"):  # not app._stop
                    out.add((n.func.value.attr, n.func.attr))
            elif isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.args and \
                    isinstance(n.args[0], ast.Name) and n.args[0].id == "app":
                out.add((mod, n.func.id))
    return out


def _run_background(app, name):  # noqa: F811 - fixtures
    import importlib

    mod, fn = name
    if (mod, fn) == ("writes", "sweep"):
        return app.writes.sweep()
    if (mod, fn) == ("history", "compact"):
        with app.pool.connection() as conn:
            return importlib.import_module("baler.single.history").compact(conn)
    return getattr(importlib.import_module(f"baler.single.{mod}"), fn)(app)


def _no_outside_world(monkeypatch):
    """Nothing in the sweep reaches past this machine: no email, no connection off loopback."""
    import smtplib
    import socket

    class NoMail:
        def __init__(self, *a, **k):
            raise OSError("the guard sends no email")

    monkeypatch.setattr(smtplib, "SMTP", NoMail)
    monkeypatch.setattr(smtplib, "SMTP_SSL", NoMail)
    for k in ("BALER_SMTP_HOST", "BALER_SMTP_PORT", "BALER_SMTP_FROM"):
        monkeypatch.delenv(k, raising=False)
    real = socket.socket.connect

    def connect(self, addr):
        if self.family in (socket.AF_INET, socket.AF_INET6) and addr[0] not in ("127.0.0.1", "::1", "localhost"):
            raise OSError(f"the guard connects nowhere off this machine: {addr}")
        return real(self, addr)
    monkeypatch.setattr(socket.socket, "connect", connect)


# ------------------------------------------------------------------ review of f805ce5 (LOW 3), b8db0af (MEDIUM 2)
# The authorizer hears only the connections it watches: one opened with sqlite3.Connection(path), or through a
# sqlite3.connect captured before the watch, writes unheard (x1, x2). So the sweep also reads the database FILE, on
# a connection of its own, before and after every request and every background run, and compares the finding's
# whole footprint. The footprint is read from the schema at test time, never listed: findings itself, and every
# table with a finding_id column or a foreign key to findings (finding_snapshots, finding_events, ... and any table
# added later). Every change in a call's diff must be one EXPECTED entry for that call; anything else fails, so an
# allowed change that carries a forbidden one fails on the forbidden one.

# a history line, a snapshot, a check_state or a column that says it moved on: never while it can't be judged,
# whoever wrote it, whatever entry would otherwise match
CLAIMS = re.compile(r"verif|ready|confirm|days? clear|clock restarted|clear for", re.IGNORECASE)
ADVANCES = {"verified_at", "verified_by"}  # columns: any change advances it
# the columns of a row whose words CLAIMS reads (a table not listed: every text column); a snapshot's body is the
# readings, its kind says what it is
SAYS = {"finding_events": ("action", "to_state", "note", "detail"), "finding_snapshots": ("kind",)}


def _footprint_tables(conn) -> dict[str, str]:
    """{table: its column naming a finding} for every table that refers to findings (the schema, at test time),
    and findings itself ("id")."""
    out = {"findings": "id"}
    for (t,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"):
        if t == "findings":
            continue
        fk = [r[3] for r in conn.execute(f"PRAGMA foreign_key_list({t})") if r[2].lower() == "findings"]
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({t})")]
        if fk or "finding_id" in cols:
            out[t] = fk[0] if fk else "finding_id"
    return out


def _footprint(path, fid) -> dict:
    """{(table, key): {column: value}} read from the database file: every findings row; this finding's rows in every
    table that refers to findings; its check_state split into its keys ("check_state", key)."""
    out = {}
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)) as c:
        c.row_factory = sqlite3.Row
        for t, col in _footprint_tables(c).items():
            q = f"SELECT rowid AS _rowid, * FROM {t}" + ("" if t == "findings" else f" WHERE {col} = ?")
            for r in c.execute(q, () if t == "findings" else (fid,)):
                row = dict(r)
                key = row.pop("_rowid")
                if t == "findings" and row["id"] == fid:
                    for k, v in json.loads(row.pop("check_state") or "{}").items():
                        out[("check_state", k)] = {"value": json.dumps(v, sort_keys=True)}
                out[(t, key)] = row
    return out


def _atoms(before: dict, after: dict) -> list[tuple[str, object, str, object, object]]:
    """Each change as (table, key, field, was, now): an UPDATE one per column it changed; an INSERT or a DELETE one,
    field "INSERT" / "DELETE", the row as now / was; a check_state key as ("check_state", key, "value", was, now)."""
    out = []
    for k in sorted(set(before) | set(after), key=str):
        a, b = before.get(k), after.get(k)
        if a == b:
            continue
        if a is None or b is None:
            if k[0] == "check_state":
                out.append((k[0], k[1], "value", (a or {}).get("value"), (b or {}).get("value")))
            else:
                out.append((k[0], k[1], "INSERT" if a is None else "DELETE", a, b))
        else:
            out += [(k[0], k[1], c, a.get(c), b.get(c)) for c in sorted(set(a) | set(b)) if a.get(c) != b.get(c)]
    return out


def _forbidden(atom, fid, f0) -> str | None:
    """Why this change moves the not-judgeable finding on (or claims it did), else None: checked before EXPECTED."""
    t, key, field, was, now = atom
    if t == "findings" and key != fid and field == "INSERT" and (
            now.get("subject") == f0["subject"] or (now.get("rule_id"), now.get("subject")) == (f0["rule_id"],
                                                                                                f0["subject"])):
        return f"a new finding {now.get('id')} about it: {now.get('title')!r}"
    if t == "findings" and key == fid and (field in ADVANCES or (field == "state" and now in ("verified", "wontfix"))):
        return f"its {field} went {was!r} -> {now!r}"
    if t == "check_state":
        num = [float(x) if re.fullmatch(r"-?[\d.]+", str(x)) else None for x in (was, now)]
        if (key == "status" and CLAIMS.search(str(now))) or (key in ("at", "snapshot") and now is not None) or \
                (key == "days_clear" and None not in num and num[1] > num[0]):
            return f"its check_state {key} went {was} -> {now}"
    if t not in ("findings", "check_state"):  # what a row of another table says: an event's words, a snapshot's kind
        row = (now if field == "INSERT" else was) if field in ("INSERT", "DELETE") else {field: now}
        text = " ".join(str(v) for c, v in row.items() if isinstance(v, str) and c in SAYS.get(t, (c,)))
        if CLAIMS.search(text):
            return f"{t} {field}: {text[:200]}"
    if t == "finding_events" and field != "INSERT":
        return f"history {field}: append-only"
    return None


def _sets(*fields):
    def pre(body):
        return isinstance(body, dict) and any(f in body for f in fields)
    pre.says = f"the request body sets {' or '.join(fields)}"
    return pre


def _always(_body):
    return True


def _any(_was, _now):
    return True


def _later(was, now):
    return isinstance(now, (int, float)) and (was is None or now > was)


def _set_once(was, now):
    return was is None and now is not None


def _event(*actions):
    def tr(was, now):
        return was is None and isinstance(now, dict) and now.get("action") in actions
    return tr


def _snapshot(*kinds):
    def tr(was, now):
        return was is None and isinstance(now, dict) and now.get("kind") in kinds
    return tr


PATCH, REVOKE, RECOMPUTE = "PATCH /findings/{n}", "POST /findings/{n}/links/{n}/revoke", "POST /findings/{n}/recompute"
# (call, table, field, transition, precondition, reason): the changes the sweep makes on purpose, each matched to the
# call that makes it; a change no entry matches, for its call, fails
EXPECTED = [
    (PATCH, "findings", "action", _any, _sets("action"), "a person's edit: the recommended action's words"),
    (PATCH, "findings", "class", _any, _sets("class"), "a person's edit: what kind of fault, not its lifecycle"),
    (PATCH, "findings", "due_at", _any, _sets("due_at", "due"), "a person's edit: when it is due"),
    (PATCH, "findings", "updated_at", _later, _always, "stamped by the edit"),
    (PATCH, "finding_events", "INSERT", _event("changed"), _always,
     "the history line of the edit (it claims nothing: CLAIMS is checked first)"),
    (REVOKE, "finding_links", "revoked_at", _set_once, _always, "the sweep withdraws the hand-off link it issued"),
    (REVOKE, "finding_links", "revoked_by", _set_once, _always, "who withdrew it"),
    (REVOKE, "finding_events", "INSERT", _event("link withdrawn"), _always, "the history line of that"),
    (RECOMPUTE, "finding_snapshots", "INSERT", _snapshot("recompute"), _always,
     "a person asked for a dated copy of a stored snapshot beside the original: no judgment"),
    (RECOMPUTE, "finding_events", "INSERT", _event("recomputed"), _always, "the history line of that"),
]


def _judge(atoms, call, body, fid, f0) -> list[str]:
    """What in one call's diff moves the not-judgeable finding on, or isn't an EXPECTED entry for this call."""
    bad = []
    for atom in atoms:
        why = _forbidden(atom, fid, f0)
        if why:
            bad.append(why)
            continue
        t, key, field, was, now = atom
        if not any(c == call and tt == t and ff == field and tr(was, now) and pre(body)
                   for c, tt, ff, tr, pre, _why in EXPECTED):
            bad.append(f"{t} {key} {field}: {was!r} -> {now!r} (not expected from {call})"[:300])
    return bad


def test_the_footprint_is_every_table_that_refers_to_findings_read_from_the_schema(app, tmp_path):  # noqa: F811
    with contextlib.closing(sqlite3.connect(f"file:{app.pool.path}?mode=ro", uri=True)) as c:
        got = _footprint_tables(c)
    assert {"findings", "finding_events", "finding_snapshots", "finding_occurrences", "finding_links"} <= set(got)
    with contextlib.closing(sqlite3.connect(tmp_path / "x.db")) as c:  # one added later, by a column or a key
        c.executescript("CREATE TABLE findings (id INTEGER PRIMARY KEY); CREATE TABLE a (finding_id INTEGER);"
                        "CREATE TABLE b (f INTEGER REFERENCES findings (id)); CREATE TABLE other (x INTEGER);")
        assert _footprint_tables(c) == {"findings": "id", "a": "finding_id", "b": "f"}


@pytest.mark.parametrize("case", ["data stopped", "a gap no check saw", "points gone from the model",
                                  "checker stalled"])
def test_every_route_action_and_writer_honors_judgeable_by_behaviour(writes, app, served, monkeypatch,  # noqa: F811
                                                                     case):
    import requests

    from baler.single import findings_handoff as fh

    _no_outside_world(monkeypatch)
    base, h = served
    fid, t2 = _CASES[case](app, monkeypatch)
    _at(monkeypatch, t2)
    token, _link = fh.issue(app, fid, "Pat", "pat@example.com", "admin", now=t2)
    ids = [str(fid), token, f"F-{fx.load(app, fid)['number']}"]
    # the authorizer hears every table of the footprint, read from the schema as the terminal check reads it
    with contextlib.closing(sqlite3.connect(f"file:{app.pool.path}?mode=ro", uri=True)) as c:
        writes.tables = set(_footprint_tables(c))
    assert {"findings", "finding_events", "finding_snapshots"} <= writes.tables, writes.tables
    # every connection the app has was opened under the watch: no write it makes is cached past the authorizer
    with app.pool._lock:
        idle = list(app.pool._idle)
    assert idle and all(writes.is_watched(d.sql) for d in idle), "the app's connections are not all watched"
    assert not _judgeable(app, fx.load(app, fid), t2).ok
    start = fx.load(app, fid)
    was_ready = (start["check_state"] or {}).get("status") == "ready"
    hdr = dict(h["admin"])

    def login():
        hdr.update({"Authorization": "Bearer " + requests.post(base + "/auth/login", timeout=10, json={
            "email": "admin@example.com", "password": PW}).json()["token"]})

    bad, asked = [], 0

    def look(what, r=None, route=None, body=None):
        footprint(what, route or what, body)
        text = _body_text(r) if r is not None else ""
        bad.extend(f"{what} shows {x!r}" for x in _offered(text))
        if re.search(r'"can_verify":\s*true', text):
            bad.append(f"{what} offers to verify it")
        f = fx.load(app, fid)
        st = (f["check_state"] or {}).get("status")
        if f["state"] == "verified" or (st == "ready" and not was_ready):
            bad.append(f"{what} made it {f['state']}, check {st}")

    def call(method, path, **kw):
        nonlocal asked
        asked += 1
        r = requests.request(method, base + path, headers=hdr, timeout=120, **kw)
        if r.status_code == 401 and path != "/auth/logout":  # a sign-out (or a password change) in the sweep
            login()
            r = requests.request(method, base + path, headers=hdr, timeout=120, **kw)
        return r

    # findings-changing routes: a findings module's, or one whose handler names the findings module
    def mutates(fn):
        src = _func_source(fn)
        return fn.__module__.startswith("baler.single.findings") or (src is not None and any(
            isinstance(n, (ast.Name, ast.Attribute)) and "findings" in (getattr(n, "id", None) or
                                                                       getattr(n, "attr", "")) for n in ast.walk(src)))

    trees = [ast.parse(p.read_text()) for p in sorted(SRC.glob("findings*.py"))]
    trees += [t for _m, _p, fn, _pats, _t in app.routes if mutates(fn) for t in [_func_source(fn)] if t is not None]
    bodies = _bodies(_request_fields(trees))
    f0 = fx.load(app, fid)
    last = _footprint(app.pool.path, fid)
    moved: list[str] = []

    def footprint(what, route, body):
        nonlocal last
        now = _footprint(app.pool.path, fid)
        moved.extend(f"{what}: {x}" for x in _judge(_atoms(last, now), route, body, fid, f0))
        last = now

    with writes.watching():
        for method, prefix, fn, _pats, templates in app.routes:
            flags = sorted(_query_flags(fn)) if method == "GET" else []
            change = method != "GET" and mutates(fn)
            src = _func_source(fn)
            form = change and src is not None and "parse_qs" in ast.unparse(src)  # it reads a form too
            for alt in {x for t in (templates or (prefix,)) for x in _alternatives(t)}:
                for path in _fill(alt, ids):
                    if method == "GET":
                        q0 = {"state": "all", "site": SITE["alpha"]}
                        for q in [q0, {**q0, **dict.fromkeys(flags, "1")}] + [{**q0, k: "1"} for k in flags]:
                            look(f"GET {path}?{'&'.join(q)}", call("GET", path, params=q), f"GET {alt}", q)
                    elif not change:
                        look(f"{method} {path}", call(method, path, json={}), f"{method} {alt}", {})
                    else:  # every field and value a findings module tells apart, one at a time and all at once
                        for b in bodies:
                            look(f"{method} {path} {b}", call(method, path, json=b), f"{method} {alt}", b)
                            if form:
                                look(f"{method} {path} form {b}", call(method, path, data=b), f"{method} {alt}", b)
        found = _background()
        assert found == BACKGROUND | set(NOT_RUN), (sorted(found - BACKGROUND - set(NOT_RUN)), sorted(BACKGROUND - found))
        for name in sorted(BACKGROUND):
            _run_background(app, name)
            look(f"the background {name}", route=f"loop {name[0]}.{name[1]}")
    leaks = writes.outside(columns=("state", "check_state"), tables={"findings"})
    # a writer listed for other columns writes neither: edit sets EDITABLE fields only
    leaks += [r for r in writes.touching(columns=("state", "check_state"), ops=(), tables={"findings"})
              if r[2] in NEVER_STATE]
    for t, who in TABLE_WRITERS.items():  # history and evidence: only through the one function that writes each
        leaks += writes.outside(columns=None, allow=who, tables={t})
    bad = sorted({f"{who[0]}.{who[1]} wrote {t} {col}" for t, col, who in leaks}) + moved + bad  # writers first
    assert asked > 300, asked
    assert not writes.unwatched, writes.unwatched
    assert not bad, bad[:40]
    assert fx.load(app, fid)["state"] == "fixed"
