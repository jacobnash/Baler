"""Values never pasted into a query (sibling of test_sparql_terms, which covers SPARQL).

- A Haystack filter takes a record id through hisquery.ref(): pasted as `==@{id}`, an id like `x or point` ended
  the ref and the filter matched every point (fault_cost read the wrong equip's points; a backfill "for one
  site" replayed and replaced every site's).
- SQL takes values as parameters. Text pasted into SQL (an f-string, .format(), % or +) may only be placeholders
  (`?`, `%s`), a module constant in capitals, or an identifier reviewed below (REVIEWED, each with why).
The scans below fail on any new pasting, so the slip can't come back unnoticed."""

from __future__ import annotations

import ast
import json
import pathlib
import re

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "baler"

# --- Haystack filters ------------------------------------------------------


def test_ref_takes_a_record_id_and_refuses_filter_text():
    from baler import hisquery

    assert hisquery.ref("s1.ahu1") == "@s1.ahu1" and hisquery.ref("@a:b~2Fc-d") == "@a:b~2Fc-d"
    for bad in ("x or point", "a) or (point", "a\npoint", 'a"', ""):
        with pytest.raises(hisquery.HisQueryError):
            hisquery.ref(bad)


def test_an_equip_id_cant_widen_the_filter(tmp_path):
    """fault_cost reads an equip's points by a filter built around its id. Before: `x or point` matched points of
    every equip (50 of them, the read's limit); now no record has that id, and none is read."""
    oh = pytest.importorskip("openhay")
    pytest.importorskip("pyoxigraph")
    import synthetic_dataset as dataset

    from baler.haystack_import import import_records
    from baler.single import fault_cost
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    try:
        import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                       "site")
        assert fault_cost.Pricer(app)._equip_points("x or point", "his") == []
    finally:
        app.close()


_AT = re.compile(r"[=!]=\s*@$")  # a ref comparison's `==@`, `!= @`: what comes next is a record id


def filter_scan(root: pathlib.Path, files=None) -> list[tuple[str, int, str]]:
    """A value pasted straight after `@` in a filter: an f-string (`==@{x}`, `== @{x}`), `"==@" + x`,
    `"==@{}".format(x)` or `"==@%s" % x` (review L13: only the first was caught)."""
    out = []
    for path in files or sorted(root.rglob("*.py")):
        rel = str(path.relative_to(root))
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.JoinedStr):
                vals = node.values
                for i, v in enumerate(vals[1:], 1):
                    if isinstance(v, ast.FormattedValue) and isinstance(vals[i - 1], ast.Constant) \
                            and _AT.search(str(vals[i - 1].value)):
                        out.append((rel, node.lineno, ast.unparse(v.value)))
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add) and isinstance(node.left, ast.Constant) \
                    and _AT.search(str(node.left.value)) and not isinstance(node.right, ast.Constant):
                out.append((rel, node.lineno, ast.unparse(node.right)))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format" \
                    and isinstance(node.func.value, ast.Constant) and re.search(r"[=!]=\s*@\{", str(node.func.value.value)):
                out.append((rel, node.lineno, ast.unparse(node)))
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod) and isinstance(node.left, ast.Constant) \
                    and re.search(r"[=!]=\s*@%", str(node.left.value)):
                out.append((rel, node.lineno, ast.unparse(node.right)))
    return out


# commissioning/report.py: a link in a report (the his page's expression, URL-quoted) that the reader's own
# session runs under their own access; nothing is read on the server with it
# single/axon_help.py: Axon translated to a script's text (readById(@x) -> read("id==@" + ...)), code the user
# reads and runs in their own session; nothing is read on the server with it
FILTER_REVIEWED = {"commissioning/report.py", "single/axon_help.py"}


def test_no_record_id_is_pasted_into_a_filter():
    found = [f for f in filter_scan(SRC) if f[0] not in FILTER_REVIEWED]
    assert not found, "use hisquery.ref(id):\n" + "\n".join(f"  {f}:{n}: @{{{e}}}" for f, n, e in found)


# --- SQL -------------------------------------------------------------------

_SQL = re.compile(r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|PRAGMA|WITH|REINDEX|SAVEPOINT|RELEASE|"
                  r"ROLLBACK|VACUUM|SET|ANALYZE)\b", re.IGNORECASE)
_SQL_MORE = re.compile(r"^\s*(?:AND|OR|WHERE|ORDER BY|GROUP BY|LIMIT|OFFSET|SET|VALUES|JOIN|LEFT JOIN|HAVING|,)\b|"
                       r"^\s*(?:AND|OR|WHERE)\s")
_SPARQL_TEXT = re.compile(r"(?:^|[\s({,])\?[A-Za-z_]\w*|\bWHERE\s*\{|\bDATA\s*\{|\bPREFIX\s")
_PLACEHOLDERS = re.compile(r"""^(?:.*\.join\(.*['"](?:\?|%s)['"].*\)|['"](?:\?|%s)['"] \* .*|.*\.join\(\(f['"]\{\w+\} = %s['"].*\))$""")
_CONSTANT = re.compile(r"""^(?:[\w.]*\.)?_?[A-Z][A-Z0-9_]*$|^['"][^'"]*['"]\.join\((?:[\w.]*\.)?_?[A-Z][A-Z0-9_]*\)$""")

# (file, pasted expression): reviewed. Identifiers chosen from fixed sets, or text built from placeholders
# and fixed fragments one step earlier; never a value from outside.
REVIEWED = {
    "a table name from a fixed tuple in the same module (_TRASHED, the schema's own tables, a migration's)": [
        ("single/calcs.py", "t"), ("single/calc_versions.py", "t"), ("commissioning/db.py", "table"),
        ("single/db.py", "table"), ("schema.py", "TABLE"), ("single/edit.py", "table"), ("lifecycle/rows.py", "t.table"),
        # frozen.py: a frozen evidence table, refused by _owner() unless it is one of frozen.TABLES
        ("single/frozen.py", "table"),
        # db._autoincrement: the rebuilt copy's name, made from the fixed table name ("<table>__autoincrement")
        ("single/db.py", "new"),
    ],
    "the DDL of a frozen evidence table: frozen.ddl() refuses a table and owner column not in frozen.TABLES": [
        ("single/db.py", "frozen.ddl('finding_snapshots', 'finding_id')"),
    ],
    "a column name from a fixed tuple or from the table's own description (PRAGMA, cursor.description), or a "
    "whitelisted key (_clean_changes)": [
        ("single/edit.py", "col"), ("single/calc_periods.py", "col"), ("single/db.py", "column"),
        ("single/db.py", "decl"), ("single/calcs.py", "', '.join(cols)"), ("single/calc_versions.py", "', '.join(cols)"),
        ("commissioning/db.py", "', '.join(cols)"), ("commissioning/db.py", "cols"), ("single/accounts.py", "', '.join(sets)"),
        ("lifecycle/rows.py", "', '.join(t.cols)"), ("equip_inference.py", "', '.join(keys)"),
        ("mapping_proposals.py", "', '.join(self._COLS)"), ("commissioning/db.py", "self._RUN_COLS"),
        ("commissioning/db.py", "self._PROJECT_COLS"), ("commissioning/db.py", "', '.join(self._SCHEDULE_COLS)"),
        ("single/db.py", "', '.join(keep)"), ("timeseries.py", "cols"),
        # frozen.py: the owner column frozen.TABLES gives the table (_owner)
        ("single/frozen.py", "col"),
        # findings.py: an update's keys, each written as a literal in the action or edit that sets it
        ("single/findings.py", "', '.join((k + ' = ?' for k in sets))"),
    ],
    "a WHERE / ORDER BY / SET clause assembled from fixed fragments with %s / ? placeholders, values as parameters":
    [
        ("commissioning/db.py", "where"), ("commissioning/db.py", "order"), ("lifecycle/rows.py", "order"),
        ("lifecycle/rows.py", "' AND '.join(where) or 'TRUE'"), ("timeseries.py", "' AND '.join(where)"),
        ("single/history.py", "order"), ("single/calc_quality.py", "' OR '.join(who)"),
        ("single/calc_engine.py", "masking"), ("single/calc_engine.py", "q"), ("single/writes.py", "marks"),
        ("timeseries.py", "' AND ' + _GOOD if good_only else ''"), ("timeseries.py", "order"),
        ("timeseries.py", "bucket_sql"), ("timeseries.py", "_FOLD_SQL[fold]"), ("timeseries.py", "_EPOCH_SQL if epoch else 'bucket'"),
        ("timeseries.py", "direction"), ("single/calc_periods.py", "q"),
        # #474: `q` is ",".join("?" * n), the placeholders for an IN list whose values are parameters
        ("single/point_status.py", "q"),
        # #564: `mark` is ",".join("?" * n), the placeholders for the reader's sites; the sites are parameters
        ("single/findings_morning.py", "mark"),
        # #472: the same, in fault_dates.not_now_facts (a list's rules and calcs)
        ("single/fault_dates.py", "q"),
        # review M5 (after sn-duefix): calc_periods' `stray` is a WHERE built from fixed fragments and `?`
        ("single/calc_periods.py", "stray"),
        # fault_validity.stamp's `where`: each caller passes fixed text with `?` (calc_periods, findings, the
        # backfill: id IN (?,...), cleared_at > ?, 1); the values are its args
        ("single/fault_validity.py", "where"),
        # fault_dates.decide's `where` (#475): as stamp's, fixed text with `?` from each caller (the backfill's ids,
        # calc_periods' rule, point and span, a test's rule id; fill: "1"); the values are its args
        ("single/fault_dates.py", "where"),
        # findings.list: fixed clauses with `?` (state, site, rule, class, the caller's sites)
        ("single/findings.py", "'WHERE ' + ' AND '.join(where) if where else ''"),
        ("single/findings.py", "' AND '.join(where)"),  # by_rule: fixed clauses, values as parameters (#534)
        # throttle.recent: "event = ?" and "ts < ?", whichever were asked for
        ("single/throttle.py", "' WHERE ' + ' AND '.join(where) if where else ''"),
    ],
    "a savepoint name of our own counter (sp1, sp2...), or a pragma value of ours": [
        ("single/db.py", "name"), ("single/db.py", "_synchronous()"), ("single/db.py", "cache_kb()"),
        # throttle.writing: how long to wait for another writer, and putting back what the connection had
        ("single/throttle.py", "int(wait_ms)"), ("single/throttle.py", "int(was)"),
    ],
    "a relation or index name from the database's own catalogue, quoted there with format('%I.%I')": [
        ("history_keeper.py", "rel"), ("history_keeper.py", "sql.SQL(idx)"), ("history_keeper.py", "sql.SQL(c.compressed_rel)"),
        ("history_keeper.py", "sql.SQL(after.compressed_rel)"),
    ],
    "the alarms AUTOINCREMENT upgrade (#418, db._alarms_autoincrement): the table's own CREATE text, and names and "
    "types of the views and triggers on it, read from sqlite_master and PRAGMA table_info, double-quoted": [
        ("single/db.py", "new[paren:]"), ("single/db.py", "n.replace(chr(34), chr(34) * 2)"),
        ("single/db.py", "t.upper()"), ("single/db.py", "cols"), ("single/db.py", "t"),
    ],
    "a table chosen from a fixed set (SERIAL_TABLES, ('chunks', 'hot'), lifecycle's registry via _table())": [
        ("export.py", "table"), ("single/history.py", "t"), ("lifecycle/rows.py", "table"),
    ],
    "a column chosen in code from two or three fixed names": [
        ("single/history.py", "col"), ("single/writes.py", "col"),
        ("commissioning/db.py", "', '.join((f'{c} = EXCLUDED.{c}' for c in cols if c != 'id'))"),
    ],
    "fixed SQL fragments chosen by a flag (a WHERE built from fixed clauses with placeholders, a LIMIT, an ON "
    "CONFLICT), or a prepared statement text built the same way one step earlier": [
        ("export.py", "upsert"), ("fault_detector.py", "where"), ("faults.py", "where"), ("single/alarms.py", "where"),
        ("single/alarms.py", "'' if scope is not None else ' LIMIT 2000'"),
        ("single/calcs.py", "', failures = 0, last_error = NULL' if on else ''"),
        ("sources.py", "' WHERE enabled' if enabled_only else ''"), ("single/calc_quality.py", "q"),
        ("single/calc_versions.py", "q"), ("ops_status.py", "sql"), ("single/accounts.py", "sql"),
        ("quality.py", "int(LOOKBACK.total_seconds())"),
        ("timeseries.py", "', '.join((f\"'{n}'\" for n in _PLANNER_WORKAROUNDS))"),
    ],
    "an external SQL source's configured table and columns, each through _ident() (letters, digits, _; quoted)": [
        ("single/conn_sql.py", "', '.join(cols)"), ("single/conn_sql.py", "_ident(s['table'], 'table')"),
        ("single/conn_sql.py", "cols[1]"),
    ],
}
_REVIEWED = {x for v in REVIEWED.values() for x in v}


def _pasted(node) -> list[ast.AST]:
    """The expressions an f-string, .format(), % or + puts into SQL text."""
    if isinstance(node, ast.JoinedStr):
        return [v.value for v in node.values if isinstance(v, ast.FormattedValue)]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return [*node.args, *(k.value for k in node.keywords)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return list(node.right.elts) if isinstance(node.right, ast.Tuple) else [node.right]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [p for side in (node.left, node.right) for p in
                (_pasted(side) if isinstance(side, (ast.BinOp, ast.JoinedStr)) else
                 [] if isinstance(side, ast.Constant) else [side])]
    return []


def _text(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) for v in node.values if isinstance(v, ast.Constant))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return _text(node.func.value)
    if isinstance(node, ast.BinOp):
        return _text(node.left) or _text(node.right)
    return ""


def sql_scan(root: pathlib.Path, files=None) -> list[tuple[str, int, str]]:
    out = []
    for path in files or sorted(root.rglob("*.py")):
        rel = str(path.relative_to(root))
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            built = None
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and \
                    node.func.attr in ("execute", "executemany", "executescript") and node.args:
                built = node.args[0]
            elif isinstance(node, ast.Assign) and _SQL.match(_text(node.value)):
                built = node.value
            elif isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add) and \
                    _SQL_MORE.search(_text(node.value)) and not _SPARQL_TEXT.search(_text(node.value)):
                built = node.value  # `q += f" AND x = {v}"`: more of a statement built earlier (review L13)
            if built is None or not (_SQL.match(_text(built) or "SELECT") or isinstance(node, ast.AugAssign)) \
                    or _SPARQL_TEXT.search(_text(built)):
                continue  # SPARQL has its own scan (test_sparql_terms)
            for e in _pasted(built):
                src = ast.unparse(e)
                if isinstance(e, ast.Constant) or _PLACEHOLDERS.match(src) or _CONSTANT.match(src) or \
                        (rel, src) in _REVIEWED:
                    continue
                out.append((rel, node.lineno, src))
    return sorted(set(out))


def test_sql_takes_values_as_parameters():
    found = sql_scan(SRC)
    assert not found, "values pasted into SQL (pass them as parameters, or review the identifier here):\n" + \
        "\n".join(f"  {f}:{n}: {e}" for f, n, e in found)


def test_the_scans_catch_a_pasted_value(tmp_path):
    probe = tmp_path / "probe.py"
    probe.write_text('def f(conn, site, uri):\n'
                     '    conn.execute(f"SELECT * FROM points WHERE uri = \'{uri}\'")\n'
                     '    q = "DELETE FROM alarms WHERE rule_id = \'%s\'" % site\n'
                     '    conn.execute("SELECT 1 FROM t WHERE a = " + uri)\n'
                     '    app.backend.read_filter(f"siteRef==@{site}")\n')
    assert sorted(e for _, _, e in sql_scan(tmp_path, [probe])) == ["site", "uri", "uri"]
    assert [e for _, _, e in filter_scan(tmp_path)] == ["site"]


def test_a_bad_record_id_in_a_calc_input_is_the_callers_mistake():
    """Review L13: a calc input whose ref isn't a record id is a CalcError (a 400), not a server error."""
    from types import SimpleNamespace

    from baler.single import calcs

    app = SimpleNamespace(backend=SimpleNamespace(read_filter=lambda flt, n: []))
    with pytest.raises(calcs.CalcError, match="input 'x'"):
        calcs.bind(app, {"targets": "site", "inputs": {"x": {"ref": "a or point"}}})
