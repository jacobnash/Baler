"""Review round 2 of the console's help (tests/test_single_console_help.py has the features):
- translated Axon runs unseen only when its Python is proved to read (axon_help.reads_only, default-deny on names
  and structure); every way of reaching a write through an expression comes back as a draft, and writes nothing;
- convert() trusts a column's unit only while its label and values are still the ones read (a snapshot, not the
  live frame), so changing a frame in place, assigning a column or renaming the labels drops the unit;
- names a Python program binds itself (parameters, import aliases) keep it Python; the marker note is not given for
  a Bool tag, nor for text inside single quotes."""

from __future__ import annotations

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pandas")

from test_single_console_help import _served, app, run  # noqa: F401 - the module's fixture, our own instance

S = "s: hisRead(read(discharge and air and temp and sensor), yesterday)\n"

# Axon whose Python reaches derive_once (a write) without calling it by its own name, or by it
EVASIONS = {
    "subscript of a list": S + '[derive_once][0]("Evasion 1", s)',
    "conditional": S + '(if (true) derive_once else null)("Evasion 2", s)',
    "elvis": S + '(null ?: derive_once)("Evasion 3", s)',
    "list in a variable": S + 'w: [derive_once]\nw[0]("Evasion 4", s)',
    "alias": S + 'w: derive_once\nw("Evasion 5", s)',
    "lambda wrapper": S + 'f: x => derive_once("Evasion 6", x)\nf(s)',
    "lambda in map": 'readAll(site).map(r => derive_once("Evasion 7", hisRead(read(dat), yesterday)))',
    "do block": S + 'do derive_once("Evasion 8", s) end',
    "dot call": S + 's.derive_once("Evasion 9")',
    "direct": S + 'derive_once("Evasion 10", s)',
    "hisWrite": 'hisWrite(hisRead(read(dat), yesterday), read(dat))',
    # a write passed as a value to a call that calls it, its name rebound later (review of 414c6aa)
    "fold, rebound later": S + 'r: [s].fold("Evasion 11", derive_once)\nderive_once: 0\nr',
    "sort, rebound later": S + 'r: [s, "Evasion 12"].sort(derive_once)\nderive_once: 0\nr',
    "eval through fold": 'x: readCount(site)\nr: [{}].fold("__import__(\'os\').getcwd()", eval)\neval: 0\nr',
    "open through fold": 'x: readCount(site)\nr: ["w"].fold("/nonexistent-dir/pwn", open)\nopen: 0\nr',
}


@pytest.mark.parametrize("name", list(EVASIONS))
def test_translated_axon_that_could_write_is_never_run_unseen(name):
    from baler.single.axon_help import console_code

    code, info = console_code(EVASIONS[name])
    assert info is None or info["ran"] is not True, (name, code)
    assert code == EVASIONS[name]  # what runs is the Axon as typed (which fails), never the translation


def test_no_evasion_writes_anything_end_to_end(app):  # noqa: F811
    with _served(app) as (base, s):
        for name, code in EVASIONS.items():
            got = s.post(base + "/script/run", json={"code": code}, timeout=120).json()
            assert not got.get("ok") and not (got.get("axon") or {}).get("ran"), (name, got)
    assert not [r for r in app.backend.read_filter("derived", None) if str(r.get("dis", "")).startswith("Evasion")]


# Python a translation might hold: each construct class the classifier can't prove read-only
UNPROVEN = {
    "getattr": "getattr(pd, 'read_csv')('x')",
    "dynamic attribute": "pd.read_csv('x')",
    "file write": "read_all('site').to_csv('x')",
    "numpy save": "np.save('x', 1)",
    "calling a subscript": "[read_all][0]('site')",
    "calling a call": "help(read_all)('x')",
    "conditional callee": "(read_all if True else len)('site')",
    "walrus": "(f := read_all)('site')",
    "lambda": "(lambda: 1)()",
    "lambda returning a callable": "g = lambda: read_all\ng()('site')",
    "comprehension of callables": "[f('site') for f in [read_all]]",
    "variable callee": "x = read_all\nx('site')",
    "decorator": "@read_all\ndef g():\n    pass",
    "def": "def g():\n    return 1\ng()",
    "exec": "exec('1')",
    "eval": "eval('1')",
    "compile": "compile('1', 'x', 'exec')",
    "__import__": "__import__('os')",
    "dunder attribute": "read_all.__call__('site')",
    "starred call": "a = ['site']\nread_all(*a)",
    "double-star call": "k = {}\nread_all('site', **k)",
    "unknown name": "derive_once('x', 1)",
    "rebinding a trusted name": "read_all = len\nread_all('x')",
    "import": "import os\nos.getcwd()",
    "attribute assignment": "x = read('site')\nx.y = 1",
    "subscript assignment": "x = {}\nx['a'] = 1",
    "augmented assignment": "x = 1\nx += 1",
    "try": "try:\n    read_all('site')\nexcept Exception:\n    pass",
    "a console name used before it is rebound": "import functools\nr = functools.reduce(derive_once, [1], 'x')\nderive_once = 0",
    "a builtin used before it is rebound": "r = sorted([1], key=open)\nopen = 0",
    "a variable used before it is assigned": "y = x\nx = 1",
    "a comprehension target outside it": "[v for v in [1]]\nv",
    "agg by method name": "s = read_all('site')\ns.agg('to_csv', path_or_buf='/tmp/x.csv')",
    "a for loop": "for x in [1]:\n    read_all('site')",
}


@pytest.mark.parametrize("name", list(UNPROVEN))
def test_python_the_classifier_cant_prove_read_only_is_a_draft(name):
    from baler.single.axon_help import reads_only

    assert reads_only(UNPROVEN[name]) is False, name


@pytest.mark.parametrize("code", [
    'len(read_all("ahu"))',
    'x = read_all("ahu")\n[r for r in _rows(x)]'.replace("_rows(x)", "list(x)"),
    'x = 1\ny = x + 1\ny',
    'read("site")["dis"]',
    'his_read(read("ahu and equip"), "yesterday")',
    'rollup(his_read(read("dat"), "yesterday"), "1h", "mean")',
    ('import functools\ndef _rows(g): return g.to_dict("records") if hasattr(g, "columns") else list(g)\n'
    '_rows(read_all("ahu"))[0]'),
])
def test_translations_that_only_read_still_run(code):
    from baler.single.axon_help import reads_only

    assert reads_only(code) is True


def test_a_helper_only_counts_by_the_translator_s_exact_text():
    from baler.single.axon_help import reads_only

    assert reads_only("def _rows(g): return derive_once('x', g)\n_rows(1)") is False


# ------------------------------------------------------------------ units: a snapshot, not the live frame

TWO = ("df = his_read([read('discharge and air and temp and sensor'), "
       "read('discharge and air and pressure and sensor')], 'yesterday')\n"
       "t, p = df.columns[0], df.columns[1]\n")


@pytest.mark.parametrize("change,then", [
    ("df *= 1000", "convert(df[[t]], 'degC')"),
    ("df[t] = df[t] * 24", "convert(df[[t]], 'degC')"),
    ("df[t] = (df[t] - 32) * 5 / 9", "convert(df[[t]], 'degC')"),
    ("df.columns = [p, t]", "convert(df[[t]], 'degC')"),
])
def test_a_frame_changed_in_place_no_longer_carries_its_unit(app, change, then):  # noqa: F811
    got = run(app, TWO + change + "\n" + then)
    assert not got["ok"] and "has no unit" in got["error"], (change, got.get("error"), got.get("value"))
    got = run(app, TWO + change + "\ndf[[t]]")
    assert got["ok"] and "units" not in got, (change, got.get("units"))


def test_an_unchanged_frame_still_carries_its_units(app):  # noqa: F811
    got = run(app, TWO + "df")
    assert got["ok"] and got["units"] == ["°F", "inH₂O"]


# ------------------------------------------------------------------ LOW

@pytest.mark.parametrize("code", [
    "def f(hisRead):\n    return hisRead\nf(1)",
    "g = lambda readAll: readAll\ng(2)",
    "import json as hisRead\nhisRead.dumps(1)",
    "[readCount for readCount in range(3)]",
])
def test_python_that_binds_an_axon_name_itself_is_not_sent_to_the_translator(code, monkeypatch):
    from baler.single import axon_help

    called = []
    monkeypatch.setattr(axon_help, "to_python", lambda src: called.append(src) or {"status": "failed"})
    assert axon_help.console_code(code) == (code, None)
    assert not called


def test_no_marker_note_for_a_bool_tag_or_text_in_single_quotes(app, monkeypatch):  # noqa: F811
    import openhay as oh

    from baler.haystack_import import import_records

    import_records(app.store, [oh.from_hayson({"id": {"_kind": "ref", "val": "boolthing"}, "dis": "Bool thing",
                                               "equip": {"_kind": "marker"}, "boolTest": True})], "site")
    got = run(app, "read_all('equip and boolTest == false')")
    assert got["ok"] and not got.get("notes"), got.get("notes")
    from baler.single import runner

    runner._NOTES.clear()
    monkeypatch.setattr(runner, "_call", lambda op, **kw: [])
    runner._marker_check("dis == 'a == false'", 0)
    assert runner._NOTES == []
    runner._marker_check("ahu and airHandlingEquip == false", 0)
    assert runner._NOTES and "`not airHandlingEquip`" in runner._NOTES[0]
    runner._NOTES.clear()
