"""Haxall's Axon parser tests, ported to baler.axon.

Ported from Haxall 4.0.6 (tag v4.0.6), src/test/testAxon/fan:
  TokenizerTest.fan  Copyright (c) 2009, SkyFoundry LLC
  EvalTest.fan       Copyright (c) 2009, SkyFoundry LLC (verifyAst, verifySyntaxErr)
  ParseTest.fan      Copyright (c) 2026, SkyFoundry LLC
  ResolveTest.fan    Copyright (c) 2025, SkyFoundry LLC (qnames, qname parse errors)
All licensed under the Academic Free License version 3.0 (see
src/baler/axon/HAXALL_LICENSE). Each case names its source line.

Fantom `Str<|...|>` and triple-quoted test inputs are rewritten as Python
strings with the same columns relative to the opening quotes, which is all
the Axon tokenizer looks at.
"""

import datetime as dt

import pytest

from baler.axon import AxonSyntaxError, parse
from baler.axon.parser import Parser
from baler.axon.tokenizer import load_unit, tokenize
from baler.axon.values import MARKER, DateSpan, Number, Ref, Symbol, Time, Uri, to_zinc


def n(v, unit=None):
    return Number(float(v), load_unit(unit) if unit else None)


# --- TokenizerTest.test ------------------------------------------------------

TOKS = [
    ("", []),
    ("x", [("id", "x")]),
    ("fooBar", [("id", "fooBar")]),
    ("fooBar1999x", [("id", "fooBar1999x")]),
    ("foo_23", [("id", "foo_23")]),
    ("Str", [("typename", "Str")]),
    ("Foo_23", [("typename", "Foo_23")]),
    ("5", [("val", n(5))]),
    ("0x1234_abcd", [("val", n(0x1234_ABCD))]),
    ("5.0", [("val", n(5.0))]),
    ("5.42", [("val", n(5.42))]),
    ("123.2e32", [("val", n(123.2e32))]),
    ("123.2e+32", [("val", n(123.2e32))]),
    ("2_123.2e+32", [("val", n(2_123.2e32))]),
    ("4.2e-7", [("val", n(4.2e-7))]),
    ("-40ms", [("-", None), ("val", n(40, "ms"))]),
    ("1sec", [("val", n(1, "s"))]),
    ("5hr", [("val", n(5, "hr"))]),
    ("2.5day", [("val", n(2.5, "day"))]),
    ("12%", [("val", n(12, "%"))]),
    ("-1.2m/s", [("-", None), ("val", n(1.2, "m/s"))]),
    ("12kWh/ft²", [("val", n(12, "kilowatt_hours_per_square_foot"))]),
    ("3_000.5J/kg_dry", [("val", n(3_000.5, "joules_per_kilogram_dry_air"))]),
    ('""', [("val", "")]),
    ('"x y"', [("val", "x y")]),
    (r'"x\"y"', [("val", 'x"y')]),
    (r'"_į \n \t \\_ \u{1f973}"', [("val", "_į \n \t \\_ \U0001f973")]),
    ('""""""', [("val", "")]),
    ('"""triple"""', [("val", "triple")]),
    ('"""triple\n   LINE 2"""', [("val", "triple\nLINE 2")]),
    ('""" "foo"\n    "bar"\n    "baz" """', [("val", ' "foo"\n "bar"\n "baz" ')]),
    ('"""foo\n\n\n   bar\n\n   """', [("val", "foo\n\n\nbar\n\n")]),
    ('r""', [("val", "")]),
    (r'r"\n $ \r"', [("val", r"\n $ \r")]),
    ("2009-10-04", [("val", dt.date(2009, 10, 4))]),
    ("2023-03//commen", [("val", DateSpan.month(2023, 3))]),
    ("8:30", [("val", Time(8, 30))]),
    ("20:15", [("val", Time(20, 15))]),
    ("00:00", [("val", Time(0, 0))]),
    ("01:02:03", [("val", Time(1, 2, 3))]),
    ("23:59:59", [("val", Time(23, 59, 59))]),
    ("12:00:12.345", [("val", Time(12, 0, 12, 345_000_000))]),
    ("`http://foo/`", [("val", Uri("http://foo/"))]),
    (r"`_ \n \\ \`_`", [("val", Uri("_ \n \\\\ `_"))]),
    ("@125b780e-0684e169", [("val", Ref("125b780e-0684e169"))]),
    ("@demo:125b780e-0684e169", [("val", Ref("demo:125b780e-0684e169"))]),
    ("true", [("true", None)]),
    ("false", [("false", None)]),
    ("and", [("and", None)]),
    ("or", [("or", None)]),
    ("4 // foo bar\n       5", [("val", n(4)), ("val", n(5))]),
    ("/*\n         444\n       */\n       +", [("+", None)]),
    ("/*\n         /* foo */\n       */\n       *", [("*", None)]),
    ("foo *  barBaz/6", [("id", "foo"), ("*", None), ("id", "barBaz"), ("/", None), ("val", n(6))]),
]

TOK_ERRS = [
    "125b780e-0684e169",
    '"fo..',
    "`fo..",
    r'"\u345x"',
    r'"\ua"',
    r'"\u234"',
    '"""x',
    '"""x"',
    '"""x""',
    "#",
    "4badUnit",
    ' "foo\n   " ',
    ' r"foo\n   " ',
    # triple quote leading spaces: text starts at column 5
    '  """foo\n  """',
    '  """foo\n   """',
    '  """foo\n    """',
    '  """foo\n  x"""',
    '  """foo\n   x"""',
    '  """foo\n    x"""',
    '  """foo\n    """"',
    '  """foo\n     """"',
]


@pytest.mark.parametrize("src,expected", TOKS)
def test_tokenizer(src, expected):
    assert tokenize(src) == expected


@pytest.mark.parametrize("src", TOK_ERRS)
def test_tokenizer_errors(src):
    with pytest.raises(AxonSyntaxError):
        tokenize(src)


# --- EvalTest verifyAst --------------------------------------------------------


def lit(v):
    return {"type": "literal", "val": v}


def var(name):
    return {"type": "var", "name": name}


def binop(t):
    return {"type": t, "lhs": var("x"), "rhs": var("y")}


AST = [
    ("true", lit(True)),  # EvalTest:52
    ("123", lit(n(123))),
    ("3ft", lit(n(3, "ft"))),
    ('"hello"', lit("hello")),
    ("x: 123", {"type": "def", "name": "x", "val": lit(n(123))}),  # :107
    ("not x", {"type": "not", "operand": var("x")}),  # :127
    ("x and y", binop("and")),
    ("x < y", binop("lt")),  # :208
    ("x <= y", binop("le")),
    ("x == y", binop("eq")),
    ("x + y", binop("add")),  # :337
    ("x - y", binop("sub")),
    ("x * y", binop("mul")),
    ("x / y", binop("div")),
    ("if (x) 123", {"type": "if", "cond": var("x"), "ifExpr": lit(n(123))}),  # :435
    ("if (x) 123 else 789", {"type": "if", "cond": var("x"), "ifExpr": lit(n(123)), "elseExpr": lit(n(789))}),
    ("x .. y", {"type": "range", "start": var("x"), "end": var("y")}),  # :452
    ("[x, y]", {"type": "list", "vals": [var("x"), var("y")]}),  # :480
    ("{x, y:z}", {"type": "dict", "names": ["x", "y"], "vals": [lit(MARKER), var("z")]}),  # :518
    ("do x; y; end", {"type": "block", "exprs": [var("x"), var("y")]}),  # :587
    ("foo(x, y)", {"type": "call", "func": var("foo"), "args": [var("x"), var("y")]}),  # :597
    ("foo.bar(x, y)", {"type": "dotCall", "func": var("bar"), "args": [var("foo"), var("x"), var("y")]}),
    ("(x) => 123", {"type": "func", "params": [{"name": "x"}], "body": lit(n(123))}),  # :652
    ("(x: null) => 123", {"type": "func", "params": [{"name": "x", "def": lit(None)}], "body": lit(n(123))}),
    ("f(_, 123, _)", {"type": "partialCall", "func": var("f"), "args": [None, lit(n(123)), None]}),  # :739
    ("return x", {"type": "return", "expr": var("x")}),  # :800
    ("throw x", {"type": "throw", "expr": var("x")}),  # :820
    ("try x catch y", {"type": "try", "tryExpr": var("x"), "catchExpr": var("y")}),  # :870
    ("try x catch (err) y", {"type": "try", "tryExpr": var("x"), "errVarName": "err", "catchExpr": var("y")}),
]


@pytest.mark.parametrize("src,expected", AST)
def test_ast(src, expected):
    assert parse(src).encode() == expected


SYNTAX_ERRS = [
    "125fb380-0072e373",  # EvalTest:57
    '"foo',
    "`foo",
    "@",
    "^",
    "true ? 4 : 5",  # :360
    "x: true ? 4 : 5",
    "f(true ? 4 : 5)",
    "[",  # :483
    "[3",
    "[3,",
    "[a:1]",
    "[a:1, b:2]",
    '["a b":1]',
    "{",  # :520
    "{id",
    "{id:",
    "{id:3",
    "{id:3,",
    "{id=3}",
    "{-foo:5}",
    'do\n  f: () => "foo"\n  3.f\n  ()\nend',  # :684
    'do\n  f: () => "foo"\n  f\n  ()\nend',  # :690
    'do\n  return\n  "ok"\nend',  # :803
    'do\n  throw\n    "err"\nend',  # :823
    # ResolveTest:62-81
    "axon()::now()",
    "axon(123)::now()",
    "hx().test::testIncrement(3)",
    "hx(3).test::testIncrement(3)",
    "hx.test()::testIncrement(3)",
    "hx.test(3)::testIncrement(3)",
    "hx().test.xeto.deep::testDeepAdd(6, 3)",
    "hx(2).test.xeto.deep::testDeepAdd(6, 3)",
    "hx(2, 3).test.xeto.deep::testDeepAdd(6, 3)",
    "hx.test().xeto.deep::testDeepAdd(6, 3)",
    "hx.test(2).xeto.deep::testDeepAdd(6, 3)",
    "hx.test(2, 3).xeto.deep::testDeepAdd(6, 3)",
    "hx.test.xeto().deep::testDeepAdd(6, 3)",
    "hx.test.xeto(3).deep::testDeepAdd(6, 3)",
    "hx.test.xeto.deep()::testDeepAdd(6, 3)",
    "hx.test.xeto.deep(3)::testDeepAdd(6, 3)",
    # ParseTest.testExpr
    "x.",
    "x x",
]


@pytest.mark.parametrize("src", SYNTAX_ERRS)
@pytest.mark.parametrize("nl", ["", "\n"])
def test_syntax_errors(src, nl):
    with pytest.raises(AxonSyntaxError):
        parse(src + nl)


# --- ResolveTest qnames (parse side only) --------------------------------------

QNAMES = [
    ("hx.test.xeto::add2(2, 5)", {"type": "call", "func": {"type": "topName", "topName": "hx.test.xeto::add2"},
                                  "args": [lit(n(2)), lit(n(5))]}),
    ("hx.test.xeto.deep::testDeepAdd(6, 3)", None),
    ("Str", {"type": "topName", "topName": "Str"}),
    ("sys::Str", {"type": "topName", "topName": "sys::Str"}),
    ("ph.points::RunCmd", {"type": "topName", "topName": "ph.points::RunCmd"}),
]


@pytest.mark.parametrize("src,expected", QNAMES)
def test_qnames(src, expected):
    e = parse(src)
    if expected is not None:
        assert e.encode() == expected


def test_lowercase_qname_call_is_a_call_not_static():
    # Haxall's isTopNameType: only a Typename after "::" makes a static call
    assert parse("core::today()").type == "call"
    assert parse("Date.today").type == "staticCall"


# --- ParseTest ------------------------------------------------------------------


@pytest.mark.parametrize("src", ["x", "x + y", "(x + y) * 123",
                                 "not [1, 2, 3].contains(2)", "[1, 2, 3].size", '{a, b}.has("a")'])
def test_parse(src):
    assert parse(src) is not None


PIPELINE_BLOCKS = """do
  foo().bar()
  echo(123)
end | do
  bar()
end

|

do
  baz()
  qux()
end"""


@pytest.mark.parametrize("src,expect", [
    ("x", ["x"]),
    ("x | y", ["x", "y"]),
    ("x | y | z", ["x", "y", "z"]),
    ("foo() | bar() | 3 + n", ["foo()", "bar()", "3 + n"]),
    (PIPELINE_BLOCKS, ["do (foo()).bar(); echo(123); end", "do bar(); end", "do baz(); qux(); end"]),
])
def test_pipeline(src, expect):
    # Haxall compares printed forms; we compare against the parse of that form
    got = Parser(src).parse_pipeline()
    assert [e.encode() for e in got] == [parse(s).encode() for s in expect]


@pytest.mark.parametrize("src", ["x.", "x |", "x | foo("])
def test_pipeline_errors(src):
    with pytest.raises(AxonSyntaxError):
        Parser(src).parse_pipeline()


# --- parse score floor -------------------------------------------------------------
# Every Haxall case must agree with Haxall (parses, or is a syntax error in
# Haxall too), and every vendored corpus function must parse unless Haxall's
# own parser rejects it. scripts/axon_measure/parse_score.py prints the score.


def _parse_score():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "axon_measure"))
    import parse_score

    return parse_score


def test_parse_score_haxall_cases():
    ps = _parse_score()
    import json

    cases = json.loads(ps.FIXTURE.read_text())["cases"]
    assert len(cases) == 1282
    hx = ps.score_haxall(cases)
    assert hx["failures"] == []
    assert hx["agree"] == 1282


def test_parse_score_vendored_corpus(tmp_path):
    ps = _parse_score()
    funcs, _ = ps.corpus.all_functions(tmp_path)  # empty fetch dir: vendored sources only
    cp = ps.score_corpus(funcs)
    assert cp["total"] >= 200
    assert cp["failures"] == []
    assert cp["agree"] == cp["total"]


def test_parse_score_can_fail():
    ps = _parse_score()
    bad = [{"id": "x", "axon": "f(", "haxall_err": None},
           {"id": "y", "axon": "1 + 2", "haxall_err": "axon::SyntaxErr: x"}]
    assert len(ps.score_haxall(bad)["failures"]) == 2
    cp = ps.score_corpus([{"source": "s", "file": "f", "name": "g", "src": "(x) => x +"}])
    assert len(cp["failures"]) == 1


# --- behaviour checked against haxall:side (not from Haxall's tests) --------------
# Uri literals are Fantom Uris in Haxall: `axon '[`https://www.nrel.gov`, ...]'`
# printed the right-hand column (2026-12-22).
URIS = [
    ("https://www.nrel.gov", "https://www.nrel.gov/"), ("http://a.com:80", "http://a.com/"),
    ("https://a.com:443", "https://a.com/"), ("HTTP://A.com", "http://A.com/"),
    ("http://a.com:80?x", "http://a.com/?x"), ("http://a.com#f", "http://a.com/#f"),
    ("ftp://a.com", "ftp://a.com/"), ("http://a.com/a/../b", "http://a.com/b"),
    ("http://a.com/./b", "http://a.com/b"), ("a/../b", "b"), ("ftp://a.com:21", "ftp://a.com/"),
    ("ws://a.com:80", "ws://a.com:80"), ("../a", "../a"), ("./a", "a"), ("a/./b/", "a/b/"),
    ("/a/b/../../..", "/.."), ("a/..", ""), ("x:a/../b", "x:b"), ("HTTP://a.com:8080", "http://a.com:8080/"),
    ("http://a.com?x", "http://a.com/?x"), ("mailto:A@B.com", "mailto:A@B.com"), ("a/b/..", "a/"),
    ("a/b/../", "a/"), ("/x/./", "/x/"), (".", "."), ("..", ".."), ("http://a.com/a/%41", "http://a.com/a/%41"),
]


@pytest.mark.parametrize("src,expected", URIS)
def test_uri_literal_normalised_like_fantom(src, expected):
    assert tokenize(f"`{src}`") == [("val", Uri(expected))]


def test_if_else_null_is_if_without_else():
    # Haxall's If.walk omits a null elseExpr
    assert parse("if (x) 1 else null").encode() == parse("if (x) 1").encode()


# --- syntax trees identical to Haxall's -----------------------------------------------
# tests/fixtures/axon_parse_baseline.json holds, per Haxall case and corpus
# function, a SHA-256 of Haxall 4.0.6's own syntax tree (Expr.encode, recorded
# with `parse_score.py --record`), or Haxall's error type.


def test_trees_match_haxall(tmp_path):
    ps = _parse_score()
    import json

    cases = json.loads(ps.FIXTURE.read_text())["cases"]
    funcs, _ = ps.corpus.all_functions(tmp_path)  # vendored sources only
    trees = json.loads(ps.BASELINE.read_text())["trees"]
    res = ps.compare_trees(ps.tree_items(cases, funcs), trees)
    assert res["failures"] == []
    assert res["total"] == 1282 + len(funcs)


def test_tree_comparison_can_fail():
    ps = _parse_score()
    import json

    trees = json.loads(ps.BASELINE.read_text())["trees"]
    key = next(k for k, v in trees.items() if not v.startswith("err"))
    assert ps.compare_trees([{"id": key, "src": "zzz(1, 2, 3)", "top": False}], trees)["failures"]


# Time literals keep Fantom's nanosecond precision and print as Fantom does;
# right-hand column from haxall:side (2026-12-22).
@pytest.mark.parametrize("src,zinc", [
    ("8:30", "08:30:00"), ("00:00", "00:00:00"), ("12:30:15.1", "12:30:15.1"),
    ("12:30:15.100", "12:30:15.1"), ("12:30:15.000", "12:30:15"),
    ("12:30:15.123456789", "12:30:15.123456789"), ("12:30:15.0000000001", "12:30:15"),
    ("23:59:59.999999999", "23:59:59.999999999"),
])
def test_time_literal_precision(src, zinc):
    assert to_zinc(parse(src).val) == zinc


@pytest.mark.parametrize("sym", ["a.b", "a-b.c", "lib:foo.bar_4", "a.Foo", "B", "2a", "a.b.c.", "a:b:c.",
                                 "a--b", "a-7b", "a-Boo", "a:-b", "a-:b", "a:3b", "a:Foo", "foo::Bar",
                                 "a~b", "a:", "a-", "a.", "a:b:c"])
def test_invalid_symbols_rejected(sym):
    # Haxall's haystack::Symbol.parse rejects each (ParseErr in haxall:side)
    with pytest.raises(AxonSyntaxError):
        tokenize("^" + sym)


@pytest.mark.parametrize("sym", ["a", "foo_bar", "a-b", "a-b-c-d", "foo1-bar2", "a:b", "lib:ph", "a:b-c",
                                 "a-b:c", "a:b_", "x_-y"])
def test_valid_symbols(sym):
    assert tokenize("^" + sym) == [("val", Symbol(sym))]


def test_units_are_haxall_406s():
    # haxall:side rejects 1BTU/lb_dry ("Invalid unit name", the line it is on);
    # Baler's newer unit database has it, the 4.0.6 parser must not
    with pytest.raises(AxonSyntaxError) as e:
        parse("do\n  x\n  1BTU/lb_dry\nend")
    assert e.value.line_no == 3
    assert tokenize("1W/m²_irr") == [("val", Number(1.0, "W/m²_irr"))]


@pytest.mark.parametrize("zinc", ['{v:"a\\u{8}b"}', '{v:`a\\`b`}', "{v:`a\\\\b` w:1}"])
def test_zinc_reader_reads_what_haxall_writes(zinc):
    ps = _parse_score()
    assert not ps.tree_hash(zinc).startswith("unreadable")


def test_tree_hash_never_raises():
    ps = _parse_score()
    assert ps.tree_hash("{v:").startswith("unreadable:")


def test_error_line_must_match():
    ps = _parse_score()
    item = {"id": "x", "src": "do\n  x\n  f(\nend", "top": False}
    _, _, line = ps.our_tree(item["src"], False)
    assert ps.compare_trees([item], {"x": f"err: axon::SyntaxErr@{line}"})["failures"] == []
    assert ps.compare_trees([item], {"x": f"err: axon::SyntaxErr@{line + 1}"})["failures"]


def test_ported_sources_are_in_notice_with_headers():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    notice = (root / "tests" / "fixtures" / "NOTICE").read_text()
    ported = ["parser/Tokenizer.fan", "parser/Token.fan", "parser/Parser.fan"] + [
        f"ast/{n}.fan" for n in ("Block", "Call", "DefineVar", "Expr", "ExprType", "Fn", "Literal", "Operators",
                                 "TopFn", "TopName", "Var")]
    for f in ported:
        assert "src/core/axon/fan/" + f in notice, f
    assert "src/core/haystack/fan/Symbol.fan" in notice and "haxall_units.txt" in notice
    for mod in ("tokenizer.py", "parser.py", "syntax.py"):
        head = (root / "src" / "baler" / "axon" / mod).read_text()[:800]
        assert "SkyFoundry LLC" in head and "Academic Free License" in head, mod
    # the runtime: every module that ports Haxall or Fantom code says so in its docstring, and
    # every .fan/.java file a docstring names is in NOTICE with its copyright notice
    import ast
    import re

    axon = root / "src" / "baler" / "axon"
    mods = [axon / "rt.py", axon / "units.py", axon / "haystack_io.py"] + sorted(p for p in (axon / "lib").glob("*.py")
                                                       if p.name != "__init__.py")
    assert {m.name for m in mods} >= {"rt.py", "core.py", "data.py", "grid.py", "io.py", "misc.py", "more.py",
                                      "text.py", "uri.py"}
    for m in mods:
        doc = " ".join((ast.get_docstring(ast.parse(m.read_text())) or "").split())
        assert "Academic Free License" in doc and ("SkyFoundry LLC" in doc or "Brian Frank" in doc), m.name
        for f in set(re.findall(r"(\w+\.(?:fan|java))", doc)):
            hit = re.search(r"\n(src/\S*/" + re.escape(f) + r")\n    (Copyright .*)\n    (Licensed under the "
                            r"Academic Free License version 3\.0)", notice)
            assert hit, (m.name, f)
    for f in ("src/core/axon/fan/lib/AxonFuncs.fan", "src/core/haystack/fan/Number.fan",
              "src/core/haystack/fan/Filter.fan", "src/core/haystack/fan/Etc.fan",
              "src/core/axon/fan/parser/ExprToFilter.fan", "src/core/hxm/fan/HxFuncs.fan",
              "src/ext/hxMath/fan/MathFuncs.fan", "src/core/axon/fan/stream/TerminalStreams.fan",
              "src/sys/java/fan/sys/Uri.java", "src/sys/java/fan/sys/DateTimeStr.java"):
        assert "\n" + f + "\n" in notice, f


def test_uri_with_backtick_round_trips_through_zinc():
    ps = _parse_score()
    z = to_zinc(parse(r"`a\`b`").val)
    assert z == r"`a\`b`"
    assert ps.zincval.read_zinc(z) == {"t": "uri", "v": "a`b"}
    assert ps.zincval.read_zinc(r"`a\\b`") == {"t": "uri", "v": "a\\\\b"}
