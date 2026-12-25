"""baler.axon: the compiler and runtime that replace axon_convert and
axon_help's translation.

Expected values are Haxall 4.0.6's (checked with the haxall:side image where
noted "Haxall:"), or hand-worked for the SkySpark-only history functions
(hisRead, hisRollup), whose behaviour here is inferred - see
baler/axon/lib/data.py.  The broad check is tests/test_axon_measure.py
(Haxall's own test cases and the corpus, compared with Haxall's results).
"""

import datetime as dt
import json
import math
from pathlib import Path

import pytest

from baler.axon import rt
from baler.axon.compiler import ConversionError, compile_expr, compile_func, compile_lib
from baler.axon.lib import data
from baler.axon.values import MARKER, NA, Number, Ref


def ev(src, db=None):
    code = compile_expr(src)
    ns: dict = {}
    exec(compile(code, "<axon>", "exec"), ns)
    if db is None:
        return ns["axon_expr"]()
    with data.use(db):
        return ns["axon_expr"]()


def zinc(src, db=None):
    return rt.to_zinc(ev(src, db))


def n(v, u=None):
    return Number(float(v), u)


# --- language ------------------------------------------------------------------------------------


def test_generated_code_is_readable_and_keeps_axon_names():
    code = compile_expr("[1, 2, 3].map(x => x * 2).fold(sum)")
    assert "ax.fold(ax.map([n(1), n(2), n(3)], op.func(lambda x: op.mul(x, n(2)))), ax.sum)" in code
    code = compile_func("(a, b: 2) => do\n  c: a + b\n  c * 2\nend", "addTwice")
    assert "def addTwice(a, b=n(2)):" in code and "c = op.add(a, b)" in code


@pytest.mark.parametrize("src,expected", [
    ("1 + 2", "3"),
    ("1kW * 2h", "2kWh"),                 # Haxall: Unit.mult matches kWh
    ("1kW / 1h", "1_kW/hr"),              # Haxall: no unit matches: a custom one
    ("10 / 0", "INF"),
    ("0 / 0", "NaN"),
    ("1°F - 1°F", "0Δ°F"),
    ("75°F - 1Δ°F", "74°F"),
    ("null + 1", "N"),
    ("na() + 1", "NA"),
    ('"a" + null', '"anull"'),           # Str coercion comes before null propagation
    ('"x" + 1kW', '"x1kW"'),
    ("2024-01-31 + 1day", "2024-02-01"),
    ("2024-03-01 - 2024-02-01", "29day"),
    ("23:30 + 1h", "00:30:00"),
    ('dateTime(2024-03-10, 01:00, "New_York") + 2h', "2024-03-10T04:00:00-04:00 New_York"),  # across DST
    ('dateTime(2024-03-10, 12:00, "New_York") - dateTime(2024-03-10, 00:00, "New_York")', "11hr"),
    ("1.0e20", "1.0E20"),
    ("(1..3).toStr", '"1..3"'),
    ("2024-01-01..2024-01-03", 'DateSpan("2024-01-01,2024-01-03")'),
    ("2024-01 + 1day", 'DateSpan("2024-01-02,2024-02-01")'),
])
def test_values_and_operators(src, expected):
    assert zinc(src) == expected


@pytest.mark.parametrize("src,expected", [
    ("[1, 2] == [1, 2]", True),
    ("1m == 1", True),       # Haxall: a missing unit matches any
    ("1h == 60min", False),
    ("[1m] == [1]", False),  # inside a list, Fantom's equals: units must match
    ("1h < 61min", True),    # durations compare across units
    ("null < 1", True),
    ("@a == @a", True),
    ('{a:1} == {a:2}', False),
    ("if (1 < 2) \"y\" else \"n\"", "y"),
    ("not true", False),
    ("true and null == null", True),
])
def test_equality_comparison_truth(src, expected):
    assert ev(src) == expected


def test_dict_identity_is_refused_not_guessed():
    # Haxall: {} == {} is true (a singleton) and a constant dict literal is one object, while
    # {a:1} == {a:1} is false: Python cannot tell which, so equal-looking dicts are refused
    with pytest.raises(rt.Unsupported):
        ev("{a:1} == {a:1}")
    with pytest.raises(rt.Unsupported):
        ev("do f: () => {a:1}; f() == f() end")


@pytest.mark.parametrize("src,err", [
    ("1m < 1ft", rt.EvalErr),             # a UnitErr, wrapped by the operator
    ('1 < "a"', rt.EvalErr),              # Cannot compare types
    ("if (null) 1 else 2", rt.NullErr),
    ("not 1", rt.EvalErr),  # Haxall: axon::EvalErr wrapping sys::CastErr
    ("{a:1}->b", rt.UnknownNameErr),
    ("[1, 2, 3][5]", rt.IndexErr),
    ("2024-01-01 + 1h", rt.EvalErr),      # ArgErr "Duration must be even num of days", wrapped
    ("do f: (a, b) => a; f(1) end", rt.EvalErr),
])
def test_axon_errors(src, err):
    with pytest.raises(err):
        ev(src)


def test_try_catch_throw_and_return_inside_try():
    assert ev("try throw {x: 1} catch (e) e->x") == n(1)
    assert ev('try throw "boom" catch (e) e->dis') == "boom"
    # a return inside try ends the try expression, not the function (Haxall's TryCatch catches ReturnErr)
    assert ev("do f: () => do x: try return 1 catch 2; x + 10 end; f() end") == n(11)
    with pytest.raises(rt.ThrowErr):
        ev("2 + (throw {foo})")


def test_frames_and_defaults():
    assert ev("do x: 1; f: () => x + 1; f() end") == n(2)
    assert ev("do f: (a, b: 10) => a + b; [f(1), f(1, 2)] end") == [n(11), n(3)]
    assert ev("do f: (x: [7], y: {x:9}) => [x.first, y->x]; f() end") == [n(7), n(9)]
    assert ev("do f: (a) => a; f(1, 2, 3) end") == n(1)        # extra args are ignored
    assert ev("if (true) do x: 3; x end else do x: 4; x end") == n(3)  # one definition runs


def test_conversion_errors_name_the_line_and_function():
    with pytest.raises(ConversionError) as e:
        compile_expr("do\n  x: 1\n  noSuchFunc(x)\nend")
    assert e.value.line == 3 and e.value.func == "noSuchFunc"
    with pytest.raises(ConversionError) as e:
        compile_expr("do x: 1; x: 2; x end")
    assert "defined twice" in str(e.value)
    with pytest.raises(ConversionError):
        compile_func("(a, b: a) => b", "f")  # a default Haxall evaluates in the caller's frame


def test_library_functions_call_each_other():
    lib = compile_lib({"double": "(x) => x * 2", "quad": "(x) => double(double(x))",
                       "broken": "(x) => notAFunction(x)", "usesBroken": "(x) => broken(x) + 1"})
    ns: dict = {}
    exec(compile(lib["quad"], "<lib>", "exec"), ns)
    assert ns["quad"](n(3)) == n(12)
    assert isinstance(lib["usesBroken"], ConversionError) and "broken" in str(lib["usesBroken"])


# --- the priority functions: folds, call, func, evalToFunc ---------------------------------------


@pytest.mark.parametrize("src,expected", [
    ("[1, 2, null, 3].fold(sum)", "6"),
    ("[2, 4, 9].fold(avg)", "5"),
    ("[1kW, 2kW].fold(avg)", "1.5kW"),
    ("[1, na()].fold(sum)", "NA"),
    ("[].fold(sum)", "N"),
    ("[4, null, 8].fold(count)", "3"),    # count counts nulls
    ("[4, 2, 8].fold(min)", "2"),
    ("min(3, 5)", "3"),
    ("[3m, 4m, 5m].fold(spread)", "2m"),
    ("[1, 2, 3, 4].fold(mean)", "2.5"),
    ("[5, 1, 3].fold(median)", "3"),
    ("[4, 2, 5, 8, 6].fold(standardDeviation)", "2.23606797749979"),
    ('[{v:1}, {v:2}, {v:null}].toGrid.foldCol("v", sum)', "3"),
    ("[7, 8, 9].first", "7"),
    ("[1, 5, 9].findAll(x => x > 2).last", "9"),
    ("(1..10).stream.findAll(x => x.isOdd).limit(2).collect", "[1,3]"),
    ("call((x, y) => x + y, [2, 3])", "5"),
    ('call("abs", [-3])', "3"),
    ('func("abs")->name', '"abs"'),
    ('do f: evalToFunc("(x) => x * 2"); f(4) end', "8"),
])
def test_priority_functions(src, expected):
    assert zinc(src) == expected


def test_fold_markers_are_identities_not_text():
    # Haxall compares foldStart() by identity: a string with the same text is an ordinary value
    assert ev('"__foldStart__" == foldStart()') is True
    with pytest.raises(rt.NullErr):          # not a start: (Fold)null, then add on null
        ev('sum("__foldStart__", null)')


def test_func_meta_other_than_name_is_refused():
    with pytest.raises(rt.Unsupported):
        ev('func("abs")->qname')
    with pytest.raises(rt.EvalErr):
        ev('func("noSuchFunction")')
    assert ev('func("noSuchFunction", false)') is None


# --- records: read, readAll ------------------------------------------------------------------


def _db():
    utc = dt.timezone.utc

    def ts(h, m):
        return rt.DateTime(dt.datetime(2024, 1, 1, h, m, tzinfo=utc), "UTC")
    recs = [
        {"id": Ref("s1"), "dis": "Site 1", "site": MARKER},
        {"id": Ref("e1"), "dis": "AHU-1", "equip": MARKER, "ahu": MARKER, "siteRef": Ref("s1")},
        {"id": Ref("p1"), "dis": "AHU-1 Power", "point": MARKER, "his": MARKER, "power": MARKER, "unit": "kW",
         "tz": "UTC", "equipRef": Ref("e1"), "siteRef": Ref("s1"), "area": n(100, "m²")},
        {"id": Ref("p2"), "dis": "AHU-1 DAT", "point": MARKER, "his": MARKER, "temp": MARKER, "unit": "°F",
         "tz": "UTC", "equipRef": Ref("e1"), "siteRef": Ref("s1")},
    ]
    his = {"p1": [(ts(0, 0), n(1, "kW")), (ts(0, 30), n(3, "kW")), (ts(1, 0), n(5, "kW")),
                  (ts(23, 59), n(7, "kW"))],
           "p2": [(ts(0, 30), n(55, "°F"))]}
    return data.MemoryData([rt.Dict(r) for r in recs], his)


def test_filters():
    db = _db()
    assert ev("readAll(point).size", db) == n(2)
    assert ev('readAll(point and dis == "AHU-1 DAT").first->id', db) == Ref("p2")
    assert ev("readAll(equipRef->ahu).size", db) == n(2)          # a path through a Ref
    assert ev("readAll(not equipRef).size", db) == n(2)
    assert ev("readAll(area > 50m²).size", db) == n(1)
    assert ev("readAll(area > 50).size", db) == n(0)               # Filter compare: units must be the same
    assert ev('read(site and dis == "x", false)', db) is None
    with pytest.raises(rt.UnknownRecErr):
        ev("read(fooBar)", db)
    with pytest.raises(rt.EvalErr):
        ev('readAll("site")', db)                                   # a string literal is not a filter
    assert zinc('readAll("else" or "return")', db) == 'ver:"3.0"\nempty\n'   # Haxall: keywords as tag names


def test_variables_in_filters_are_refused():
    with pytest.raises(ConversionError):
        compile_expr("do site: 1; read(site) end")


def test_readall_grid_and_to_points():
    db = _db()
    g = ev("readAll(point)", db)
    assert g.col_names() == ["id", "area", "dis", "equipRef", "his", "point", "power", "siteRef", "temp", "tz",
                             "unit"]  # Etc.makeDictsGrid: id first, the rest sorted
    g = ev("read(point and power).toPoints", db)  # a point maps to itself (tests/test_axon_topoints.py)
    assert [r.get("id").id for r in g.rows] == ["p1"]
    assert ev("read(point and power)->equipRef->dis", db) == "AHU-1"
    with pytest.raises(rt.Unsupported):
        ev("read(site)")  # no database


# --- history: hisRead, hisRollup (inferred; hand-worked expectations) ----------------------------


def test_his_read_one_point():
    g = ev("read(point and power).hisRead(2024-01-01)", _db())
    assert g.col_names() == ["ts", "val"]
    assert [rt.to_zinc(r.get("val")) for r in g.rows] == ["1kW", "3kW", "5kW", "7kW"]
    assert rt.to_zinc(g.meta.get("id")) == "@p1"
    assert rt.to_zinc(g.meta.get("hisStart")) == "2024-01-01T00:00:00Z"
    assert rt.to_zinc(g.meta.get("hisEnd")) == "2024-01-02T00:00:00Z"
    # [start, end): the next day has nothing
    assert ev("read(point and power).hisRead(2024-01-02).size", _db()) == n(0)


def test_his_read_several_points():
    g = ev("readAll(point).hisRead(2024-01-01)", _db())
    assert g.col_names() == ["ts", "v0", "v1"]
    rows = [(r.get("ts").time().zinc(), rt.to_zinc(r.get("v0")), rt.to_zinc(r.get("v1"))) for r in g.rows]
    assert rows == [("00:00:00", "1kW", "N"), ("00:30:00", "3kW", "55°F"), ("01:00:00", "5kW", "N"),
                    ("23:59:00", "7kW", "N")]
    assert rt.to_zinc(g.cols[1].meta.get("id")) == "@p1"


def test_his_rollup():
    db = _db()
    g = ev("read(point and power).hisRead(2024-01-01).hisRollup(sum, 1hr)", db)
    assert [(r.get("ts").time().zinc(), rt.to_zinc(r.get("val"))) for r in g.rows] == [
        ("00:00:00", "4kW"), ("01:00:00", "5kW"), ("23:00:00", "7kW")]   # empty hours are left out
    g = ev("read(point and power).hisRead(2024-01-01).hisRollup(avg, 1day)", db)
    assert [rt.to_zinc(r.get("val")) for r in g.rows] == ["4kW"]
    with pytest.raises(rt.Unsupported):
        ev("read(point and power).hisRead(2024-01-01).hisRollup(sum, 7min)", db)  # does not divide a day
    with pytest.raises(rt.Unsupported):
        ev("read(point and power).hisRead(2024-01-01, {limit: 2})", db)


def _rows(g, col="val"):
    return [(r.get("ts").time().zinc(), rt.to_zinc(r.get(col))) for r in g.rows]


def test_his_find_all():
    # inferred, hand-worked: fn(val) over kW values 1, 3, 5, 7; keep those above 2kW
    db = _db()
    base = "read(point and power).hisRead(2024-01-01)"
    g = ev(base + ".hisFindAll(v => v > 2kW)", db)
    assert _rows(g) == [("00:30:00", "3kW"), ("01:00:00", "5kW"), ("23:59:00", "7kW")]
    assert rt.to_zinc(g.meta.get("id")) == "@p1" and g.col_names() == ["ts", "val"]   # meta and columns kept
    assert ev(base + ".hisFindAll(v => false).size", db) == n(0)


@pytest.mark.parametrize("src", [
    "readAll(point).hisRead(2024-01-01).hisFindAll(v => true)",            # two value columns
    "read(point and power).hisRead(2024-01-01).hisFindAll((v, ts) => true)",  # what a 2nd param gets
    "read(point and power).hisRead(2024-01-01).hisFindAll((v, t, h) => true)",
    "read(point and power).hisRead(2024-01-01).hisFindAll(v => 1)",         # not a Bool
    "readAll(point).hisRead(2024-01-01).keepCols([\"ts\", \"v1\"]).hisFindAll(v => true)",  # null values
    "[{ts: dateTime(2024-01-01, 00:00, \"UTC\"), val: 1}].toGrid.hisClip",              # no hisStart/hisEnd
    # a row exactly at hisStart or at hisEnd: whether either end is inclusive is not known
    "read(point and power).hisRead(2024-01-01).hisClip",
    ("read(point and power).hisRead(2024-01-01).addMeta({hisStart: dateTime(2024-01-01, 00:15, \"UTC\"), "
     "hisEnd: dateTime(2024-01-01, 01:00, \"UTC\")}).hisClip"),
])
def test_his_grid_refusals(src):
    with pytest.raises(rt.Unsupported):
        ev(src, _db())


def test_his_clip():
    # inferred, hand-worked: rows strictly inside the hisStart/hisEnd meta are kept
    db = _db()
    g = ev("read(point and power).hisRead(2024-01-01).addMeta({hisStart: dateTime(2024-01-01, 00:15, \"UTC\"), "
           "hisEnd: dateTime(2024-01-01, 12:00, \"UTC\")}).hisClip", db)
    assert _rows(g) == [("00:30:00", "3kW"), ("01:00:00", "5kW")]
    assert rt.to_zinc(g.meta.get("id")) == "@p1" and g.col_names() == ["ts", "val"]


@pytest.mark.parametrize("name", ["hisWrite", "hisFindPeriods", "hisPeriodUnion", "hisPeriodIntersection",
                                  "hisSlidingWindows", "hisJoin"])
def test_his_functions_refused_by_name(name):
    with pytest.raises(ConversionError, match=f"'{name}' is not supported: "):
        compile_expr(f"(x) => x.{name}(1)")
    with pytest.raises(ConversionError, match=f"'{name}' is not supported: "):
        compile_expr(f"{name}")


# --- never wrong: what is not reproduced is refused ----------------------------------------------


@pytest.mark.parametrize("src", [
    "isMetric(4)",                      # falls back to the locale's country
    "2016-02-01.weekOfYear",            # the locale's start of week
    'reMatches(r"\\p{L}+", "abc")',      # a Java regex feature outside the shared subset
    'reMatches(r"a.c", "a\\nc")',         # line terminators: Java and Python differ
    "parseNumber(\"1_000kWh\")",
    "date(71, 10, 1).toStr",            # Fantom does not pad a year below 1000
    'do f: (x) => x; g: (x) => x; f == g end',
])
def test_refused(src):
    with pytest.raises(rt.Unsupported):
        ev(src)


def test_runtime_matches_fantom_number_text():
    assert rt.num_to_str(Number(1e-4)) == "1.0E-4"
    assert rt.num_to_str(Number(1.5e-7)) == "1.5E-7"
    assert rt.num_to_str(Number(1e13)) == "1.0E13"
    assert rt.num_to_str(Number(123456789012.0)) == "123456789012"
    assert math.isnan(ev("nan()").val)
    assert ev("na()") is NA


# --- format, parse, uri, io, misc (checkpoint 2; every expected value is Haxall's) ---------------


def ev_en(src):
    with rt.use_locale("en-US"):
        return ev(src)


@pytest.mark.parametrize("src,expected", [
    ('12$.format', '"\\$12.00"'),
    ('(-12$).format("U#.#;(U#)")', '"(\\$12)"'),
    ('1234.0.format("#,###.0")', '"1,234.0"'),
    ('99.995.format', '"100.0"'),
    ('(-0.5).format("#.#")', '"-.5"'),
    ('1.0e-5.format', '"0.00001"'),
    ('1.0e20.format', '"9,223,372,036,854,775,807"'),
    ('25hr.format', '"1.04day"'),
    ('(-48hr).format("0.0")', '"-48.0hr"'),
    ('6kilogram.format', '"6kg"'),
    ('18:03:45.format("k:mmAA")', '"6:03PM"'),
    ('dateTime(2024-07-05, 13:05, "New_York").format', '"5-Jul-2024 Fri 1:05:00PM EDT"'),
    ('2024-03-05.format("V VV VVV")', '"10 10 10th"'),
    ('true.format', '"True"'),
    ('format(@foo)', '"foo"'),
    ('"7.May.10".parseDate("D.MMM.YY")', '2010-05-07'),
    ('"xyz".parseDate("D.MMM.YY", false)', 'N'),
    ('"4:20pm".parseTime("k:mma")', '16:20:00'),
    ('"12:30".parseTime', '12:30:00'),
    ('"10-May-10 5:56p".parseDateTime("D-MMM-YY k:mma", "New_York")', '2010-05-10T17:56:00-04:00 New_York'),
    ('"2010-05-10T17:55:48.378-04:00 New_York".parseDateTime', '2010-05-10T17:55:48.378-04:00 New_York'),
    ('"2024-01-01 10:00 Chicago".parseDateTime("YYYY-MM-DD hh:mm zzzz", "New_York")',
     '2024-01-01T10:00:00-06:00 Chicago'),
    ('2016-02-01.weekOfYear', '6wk'),
    ('`foo/bar/` + "../file.txt"', '`foo/file.txt`'),
    ('`http://a.com/x/y` + `../z?q#f`', '`http://a.com/z?q#f`'),
    ('uriEncode(parseUri("http://h/a b?x=1 2&y#f g"))', '"http://h/a%20b?x=1+2&y#f%20g"'),
    ('uriDecode("a%2Fb/c").uriPath', '["a\\\\/b","c"]'),
    ('`/foo/bar/baz.txt?query`.uriBasename', '"baz"'),
    ('ioSkip("a\\n\\nc\\nd\\ne", {lines:2}).ioReadLines', '["c","d","e"]'),
    ('ioReadLines("a\\r\\nb\\rc\\n", {limit:1})', '["a","","b","","c",""]'),
    ('ioReadStr("a\\r\\nb\\rc")', '"a\\nb\\nc"'),
    ('ioHmac("foo", "SHA-1", "secret").ioToBase64', '"m67ZG+f1i1fIJLYNp8smKy7K+9I="'),
    ('ioPbk("PBKDF2WithHmacSHA1", "secret", "_salt_", 1000, 20).ioToBase64', '"imy7W5LGesblV3VpENW1ZazFWQ8="'),
    ('ioCrc("foo", "CRC-32").toHex', '"8c736521"'),
    ('ioWriteJson("75°F", "")', '"\\"75\\\\u00b0F\\""'),
    ('{src:"source", c: "C", b:"B", a:"A"}.ioWriteTrio("")', '"a:A\\nb:B\\nc:C\\nsrc:source\\n"'),
    ('toTagName("Hello World/Floor 2.5")', '"helloWorld_Floor2_5"'),
    ('parseRef("a/b/c", "Dis", false)', 'N'),
    ('refProjName(@p:demo:r:xxx)', '"demo"'),
    ('parseSymbol("lib:his")', '^lib:his'),
    ('relDis("Foo Bar", "Foo Bar - Baz")', '"Baz"'),
    ('coord(0.5,-0.000001)', 'C(0.5,-0.000001)'),
    ('callByName(parseDate, {pattern:"DD-MM-YY", val:"01-02-03"})', '2003-02-01'),
    ('[{a:1}.toGrid, {a:2, b:3}.toGrid].flatten', 'ver:"3.0"\na,b\n1,\n2,3\n'),
])
def test_checkpoint2_functions(src, expected):
    assert rt.to_zinc(ev_en(src)) == expected


@pytest.mark.parametrize("src", [
    "12$.format",                           # number symbols and the unit's pattern come from the locale
    '2010-05-07.format("D-MMM-YY")',        # month names
    "2016-02-01.weekOfYear",                # the locale's start of week
    '"7.May.10".parseDate("D.MMM.YY")',
])
def test_locale_dependent_results_are_refused_without_a_locale(src):
    with pytest.raises(rt.Unsupported):
        ev(src)


@pytest.mark.parametrize("src", [
    '"2024-01-01 10:00 EST".parseDateTime("YYYY-MM-DD hh:mm zzz", "New_York")',  # abbreviations: Fantom's db
    '1.23456789012e-5.format',              # DecimalFormat rounding
    'ioReadStr(`io/test.txt`)',             # no project file system
    'ioWriteJson("x", "", {noEscapeUnicode})',  # depends on the server's json settings
    'debugType([1])',
])
def test_checkpoint2_refusals(src):
    with pytest.raises(rt.Unsupported):
        ev_en(src)


# --- review findings on 3f5829b: the reviewer's probes, each checked against Haxall 4.0.6 -----------
# (haxall:side, `axon '<expr>'`); the value Haxall printed is the expected zinc.

@pytest.mark.parametrize("src,expected", [
    # 1: a try whose body has a return runs its body, in the enclosing frame
    ("do x: 0; try do x = 5; if (false) return 0; 1 end catch x = 9; x end", "5"),
    ("do x: 0; try do x = 5; if (false) return 0; throw 1 end catch x = 9; x end", "9"),
    ("(() => do try return 1 catch 2; 3 end)()", "3"),
    # a try body with a return defines its variables in the enclosing frame (op.TryReturn)
    ("do x: try do y: 5; if (false) return 1; 2 end catch 0; y end", "5"),
    ("do x: try do y: 5; if (true) return 1; 2 end catch 0; [x, y] end", "[1, 5]"),
    ("do f: () => do x: try do try return 1 catch 5; 7 end catch 2; x + 10 end; f() end", "17"),
    ("do r: try do try throw 1 catch return 4; 7 end catch 2; r end", "4"),  # a return in a catch, in a try
    ("do f: () => do try do g: () => do return 3; 9 end; g() end catch 0 end; f() end", "3"),
    ("do try return 5 catch 0; 6 end", "6"),
    # 2: names are mangled injectively
    ("do in: 1; in_: 2; in end", "1"),
    ("do n: 1; n_: 2; n + n_ end", "3"),
    ("(op_ => do op: 1; op_ end)(5)", "5"),
    # 3: the function variable is read before the arguments run
    ("do f: x => x + 1; f(do f = (x => x * 100); 2 end) end", "3"),
    ("do f: x => x + 1; g: f(_, 1); g(do f = (x => x * 100); 2 end) end", "3"),
    ("do f: (a, b) => a + b; g: f(_, do f = ((a, b) => a * b); 2 end); g(10) end", "12"),
    # 5: unit symbols are the unit's own (hr, sec, wk), not the alias
    ("10:30:15.hour == 10h", "T"),
    ("10:30:15.hour + 1h", "11hr"),
    ('"" + 10:30:15.hour', '"10hr"'),
    ('"" + 10:30:15.second', '"15sec"'),
    ('"" + 2016-02-01.weekOfYear(6)', '"5wk"'),
    # 6: tag order of derived dicts is the Java HashMap's; a literal keeps its order
    ("{b:1, a:2}.map(v => v * 10).names", '["a", "b"]'),
    ("{b:1, a:2, c:3}.findAll(v => v > 0).names", '["a", "b", "c"]'),
    ('{b:1, a:2}.set("c", 3).names', '["a", "b", "c"]'),
    ('{c:1, b:2, a:3}.remove("b").names', '["a", "c"]'),
    ("{z:1, y:2, x:3, w:4, v:5, u:6, t:7, s:8, r:9}.map(v => v).names",
     '["r", "s", "t", "u", "v", "w", "x", "y", "z"]'),
    ('{z:1, y:2, x:3, w:4, v:5, u:6, t:7, s:8, r:9}.set("q", 1).names',
     '["q", "r", "s", "t", "u", "v", "w", "x", "y", "z"]'),
    ("{z:1, y:2, x:3, w:4, v:5, u:6, t:7, s:8, r:9}.names", '["z", "y", "x", "w", "v", "u", "t", "s", "r"]'),
    ("{b:1, a:2}.merge({c:3}).names", '["b", "a", "c"]'),
    ("{z:1, y:2, x:3, w:4, v:5, u:6, t:7}.map(v => v).merge({a:1}).names",
     '["a", "t", "u", "v", "w", "x", "y", "z"]'),
    (("{alpha:1, beta:2, gamma:3, delta:4, epsilon:5, zeta:6, eta:7, theta:8, iota:9, kappa:10, lambda:11, mu:12, "
      "nu:13}.map(v => v).names"),
     '["zeta", "iota", "nu", "delta", "mu", "theta", "epsilon", "lambda", "eta", "alpha", "kappa", "beta", "gamma"]'),
    ('{site, dis:"x", area:3, geoCity:"y", tz:"z", id:@a, mod:4, ahu, equip, siteRef:@s}.findAll(v => true).names',
     '["area", "mod", "tz", "siteRef", "geoCity", "dis", "ahu", "site", "equip", "id"]'),
    ('try parseNumber("x") catch (e) e.names', '["err", "errTrace", "type", "dis"]'),
    ("try throw 5 catch (e) e.names", '["err", "errTrace", "dis"]'),
    ('try throw {dis:"y", z:1} catch (e) e.names', '["err", "z", "errTrace", "dis"]'),
    ('[{b:1, a:2}].toGrid.first.set("c", 3).names', '["b", "a", "c"]'),  # a Row keeps its order in dictSet
    ("do acc: []; {b:1, a:2}.map(v => v).each((v, k) => acc = acc.add(k)); acc end", '["a", "b"]'),
    ('{a:1}.set("a", removeMarker())', "{a:R}"),
    # 6: Dict.toStr is Etc.dictToStr
    ('"" + {a:1, b:2}', '"{a:1, b:2}"'),
    ('"" + {a:1, b:"x", c}', '"{a:1, b:x, c}"'),
    ('"" + {b:1, a:2}.map(v => v)', '"{a:2, b:1}"'),
    ('"" + {r:@x, d:2024-01-01, n:[1,2], s:{q:1}}', '"{r:@x, d:2024-01-01, n:[1, 2], s:{q:1}}"'),
    # 8: closures that run while their frame is live still see it
    ("do y: 1; f: () => y; y = 50; f() end", "50"),
    ("do g: (f) => do z: 7; f() end; z: 1; g(() => z) end", "1"),
    ("[1,2].map(k => [3].map(x => x + k))", "[[4], [5]]"),
    ("do x: []; 3.times(i => x = x.add(i)); x end", "[0, 1, 2]"),
    # 12: INF/NaN literals do not go through a name a variable can shadow
    ("do float: 1; [1e400, -1e400, float] end", "[INF, -INF, 1]"),
    # 14: Double.toString's two-digit minimum
    ('"" + 5e-324', '"4.9E-324"'),
    ('"" + 1e-323', '"9.9E-324"'),
    ('"" + 7e-323', '"6.9E-323"'),
    # 4: an assignment before the function defines the variable assigns the root frame's
    ("do x: 1; f: () => do x = 5; x: 7; x end; f(); x end", "5"),
])
def test_review_probes_match_haxall(src, expected):
    # lists are written here with ", " for reading; zinc has none
    assert rt.to_zinc(ev(src)) == (expected.replace(", ", ",") if expected[:1] == "[" else expected)


@pytest.mark.parametrize("src,err", [
    # 8: a closure that outlives its frame sees no variable (Haxall: EvalErr "Unknown symbol")
    ("do fs: []; [1,2,3].each(i => fs = fs.add(() => i)); fs.map(f => f()) end", rt.EvalErr),
    ("do f: () => do y: 3; () => y end; g: f(); g() end", rt.EvalErr),
    ("do mk: (k) => (x => x + k); add2: mk(2); add2(5) end", rt.EvalErr),
    ("do adders: [1,2].map(k => (x => x + k)); adders.map(a => a(10)) end", rt.EvalErr),
    ("do mk: () => do c: 0; () => do c = c + 1; c end end; g: mk(); g() end", rt.EvalErr),
    # 13: the separator is one UTF-16 unit (Haxall: ArgErr "Split string must be one char")
    ('"a😀b".split("😀")', rt.ArgErr),
    # refused where Haxall returns a value not reproduced
    ("do f: (n, g) => if (n == 0) g() else do k: n; f(n - 1, () => k) end; f(2, null) end", rt.Unsupported),  # 1
    ('dateTime(2024-06-01, 12:00, "Rel")', rt.Unsupported),  # 9: Haxall 2024-06-01T12:00:00Z Rel
    ('dateTime(2024-06-01, 12:00, "Rel").tz', rt.Unsupported),  # 9: Haxall "Rel"
    ("do f: (n) => if (n == 0) 0 else 1 + f(n - 1); f(900) end", rt.Unsupported),  # 10: Haxall StackOverflow
    ('do f: (n) => if (n == 0) 0 else 1 + f(n - 1); try f(100000) catch "deep" end', rt.Unsupported),  # 10: "deep"
    ("do toList: (s) => 1; [1,2].stream.collect(toList) end", rt.Unsupported),  # 11: Haxall [1,2]
])
def test_review_probes_raise_or_refuse(src, err):
    with pytest.raises(err) as ei:
        ev(src)
    if err is rt.EvalErr:
        assert str(ei.value).startswith("Unknown symbol")


@pytest.mark.parametrize("src", [
    "do a: max(1,2); max: 5; a end",  # Haxall 2
])
def test_review_probes_refused_at_compile_time(src):
    with pytest.raises(ConversionError):
        compile_expr(src)


def test_lib_siblings_with_colliding_names():
    # 2: op and op_ are two functions; mangling keeps them apart
    out = compile_lib({"op": "() => 1", "op_": "() => op() + 10"})
    ns: dict = {}
    exec(compile(out["op_"], "<axon>", "exec"), ns)
    assert ns["op__"]() == Number(11.0)


@pytest.mark.parametrize("name", ["op.inspect.os.system", "x; import os", "__import__", "_x", "a b", "1a", "é"])
def test_function_names_never_reach_generated_code(name):
    # 7: a function name is an Axon identifier or nothing is generated
    with pytest.raises(ConversionError):
        compile_func("() => 1", name)
    with pytest.raises(ConversionError):
        compile_expr("1", name)
    out = compile_lib({name: "() => 1", "ok": "() => 2"})
    assert isinstance(out[name], ConversionError) and isinstance(out["ok"], str)
    assert name not in out["ok"]


def test_his_rollup_takes_only_the_core_fold():
    # 11: a user function named sum is not the sum fold
    g = rt.Grid([rt.Col("ts"), rt.Col("v")], [])
    with pytest.raises(rt.Unsupported):
        data.hisRollup(g, rt.Fn(lambda a, b: 0, "sum"), Number(1.0, "hr"))


def test_frames_track_the_live_call():
    fr = rt.Frames()
    a = fr.enter()
    assert fr.live(a, "x")
    b = fr.enter()  # a newer call of the same function
    with pytest.raises(rt.Unsupported):
        fr.live(a, "x")
    fr.exit(b)
    fr.exit(a)
    assert fr.live(a, "x") is False  # no live frame: the lookup goes on (Compiler.fallback)


def test_is_metric_falls_back_to_the_locale():
    # AxonFuncs.isMetric: Locale.cur.country != "US" (Haxall 4.0.6, en-US: isMetric(4) is false)
    with rt.use_locale("en-US"):
        assert ev("isMetric(4)") is False and ev("isMetric({})") is False and ev("isMetric(4°C)") is True
    with rt.use_locale("en-UK"), pytest.raises(rt.Unsupported):
        ev("isMetric(4)")  # only en-US's locale data is reproduced
    with pytest.raises(rt.Unsupported):
        ev("isMetric(4)")  # no locale set


# --- grid functions (lib/grid.py), each checked against Haxall 4.0.6 -----------------------------------

GRID_VALUES = [
    ('[{a:1,b:2}].toGrid.meta', '{}'),
    ('[{a:1,b:2}].toGrid.cols.map(c => c.name)', '["a","b"]'),
    ('[{a:1,b:2}].toGrid.col("b").name', '"b"'),
    ('[{a:1,b:2}].toGrid.col("z", false)', 'N'),
    ('[{a:1,b:2}].toGrid.setMeta({x:1})', 'ver:"3.0" x:1\na,b\n1,2\n\n'),
    ('[{a:1,b:2}].toGrid.setMeta({x:1}).addMeta({y:2, x:removeMarker()})', 'ver:"3.0" y:2\na,b\n1,2\n\n'),
    ('[{a:1,b:2}].toGrid.addCol("c", r => r->a + r->b)', 'ver:"3.0"\na,b,c\n1,2,3\n\n'),
    ('[{a:1,b:2}].toGrid.addCol("c", r => null)', 'ver:"3.0"\na,b,c\n1,2,\n\n'),
    ('[{a:1,b:2}].toGrid.addCol("c", r => 3, {dis:"C"})', 'ver:"3.0"\na,b,c\n1,2,3\n\n'),
    ('[{a:1,b:2}].toGrid.renameCol("a", "z")', 'ver:"3.0"\nz,b\n1,2\n\n'),
    ('[{a:1,b:2}].toGrid.renameCols({a:"x", b:"y"})', 'ver:"3.0"\nx,y\n1,2\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.reorderCols(["c","a","b"])', 'ver:"3.0"\nc,a,b\n3,1,2\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.reorderCols(["c","a"])', 'ver:"3.0"\nc,a\n3,1\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.reorderCols(["c","a","q"])', 'ver:"3.0"\nc,a\n3,1\n\n'),
    ('[{a:1,b:2}].toGrid.setColMeta("a", {dis:"A"}).col("a").meta', '{dis:"A"}'),
    ('[{a:1,b:2}].toGrid.setColMeta("a", {dis:"A"}).addColMeta("a", {u:1}).col("a").meta', '{dis:"A" u:1}'),
    ('[{a:1,b:2,c:3}].toGrid.removeCol("b")', 'ver:"3.0"\na,c\n1,3\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.removeCol("q")', 'ver:"3.0"\na,b,c\n1,2,3\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.removeCols(["a","q"])', 'ver:"3.0"\nb,c\n2,3\n\n'),
    ('[{a:1,b:2,c:3}].toGrid.keepCols(["c","a"])', 'ver:"3.0"\na,c\n1,3\n\n'),
    ('[{a:1,b:2}].toGrid.addRow({a:3, c:4})', 'ver:"3.0"\na,b,c\n1,2,\n3,,4\n\n'),
    ('[{a:1,b:2}].toGrid.addRows([{a:3}, {d:5}])', 'ver:"3.0"\na,b,d\n1,2,\n3,,\n,,5\n\n'),
    ('[{a:1,b:2}].toGrid.addRows([{a:3}].toGrid)', 'ver:"3.0"\na,b\n1,2\n3,\n\n'),
    ('join([{id:@a, x:1}, {id:@b, x:2}].toGrid, [{id:@a, y:3}].toGrid, "id")', 'ver:"3.0"\nid,x,y\n@a,1,3\n@b,2,\n\n'),
    ('join([{id:@a, x:1}, {id:@a, x:2}].toGrid, [{id:@a, y:3}].toGrid, "id")', 'ver:"3.0"\nid,x,y\n@a,1,3\n@a,2,\n\n'),
    ('joinAll([[{id:@a, x:1}].toGrid, [{id:@a, y:2}, {id:@b, y:3}].toGrid, [{id:@b, z:4}].toGrid], "id")', 'ver:"3.0"\nid,x,y,z\n@a,1,2,\n@b,,3,4\n\n'),
    ('[].toGrid.addCol("c", r => 1)', 'ver:"3.0"\nempty,c\n\n'),
    ('[{a:1,b:2}].toGrid.removeCols(["a","b"])', 'ver:"3.0"\nnoCols\n\n\n'),
    ('[{a:1,b:2}].toGrid.keepCols([])', 'ver:"3.0"\nnoCols\n\n\n'),
    ('[{b:1}, {a:2}].toGrid.addRow({c:1}).colNames', '["a","b","c"]'),
    ('[{a:1}].toGrid.renameCols(null)', 'ver:"3.0"\na\n1\n\n'),
    ('[{a:1,b:2}].toGrid.keepCols([]).size', '1'),
]

GRID_ERRORS = [
    ('[{a:1,b:2}].toGrid.col("z")', rt.UnknownNameErr),  # xeto::UnknownNameErr: z
    ('[{a:1,b:2}].toGrid.addCol("a", r => 5)', rt.Err),  # sys::Err: Duplicate col name: a
    ('[{a:1,b:2}].toGrid.renameCol("a", "b")', rt.Err),  # sys::Err: Duplicate col name: b
    ('[{a:1,b:2}].toGrid.renameCol("q", "z")', rt.UnknownNameErr),  # xeto::UnknownNameErr: q
    ('[{a:1,b:2}].toGrid.renameCols(["x", "y"])', rt.ArgErr),  # sys::ArgErr: java.lang.IllegalArgumentException: argument ty
    ('join([{id:@a, x:1}].toGrid, [{id:@a, x:3}].toGrid, "id")', rt.Err),  # sys::Err: Join column name conflict x
    ('[{a:1,b:2}].toGrid.addCol("bad name", r => 1)', rt.ArgErr),  # sys::ArgErr: Invalid col name: bad name (must be valid tag n
    ('[{a:1}].toGrid.renameCol("a", "B")', rt.ArgErr),  # sys::ArgErr: Invalid col name: B (must be valid tag name, se
    ('[{a:1,b:2}].toGrid.first.name', rt.ArgErr),  # sys::ArgErr: Invalid arg 'haystack::GbRow' to 'core::name'
    ('cols(5)', rt.ArgErr),  # sys::ArgErr: java.lang.IllegalArgumentException: argument ty
    ('[{a:1}].toGrid.addRow(5)', rt.ArgErr),  # sys::ArgErr: java.lang.IllegalArgumentException: argument ty
    ('[{a:1}].toGrid.addRow(null)', rt.NullErr),  # sys::NullErr: Coerce to non-null
    ('[{a:1}].toGrid.addCol(5, r=>1)', rt.NullErr),  # sys::NullErr: Coerce to non-null
    ('[{a:1}].toGrid.addRows(5)', rt.ArgErr),  # sys::ArgErr: Invalid newRows type: haystack::Number
]


@pytest.mark.parametrize("src,expected", GRID_VALUES)
def test_grid_functions(src, expected):
    # Haxall's zinc ends a grid with a blank line
    assert rt.to_zinc(ev(src)).rstrip("\n") == expected.rstrip("\n")


@pytest.mark.parametrize("src,err", GRID_ERRORS)
def test_grid_function_errors(src, err):
    with pytest.raises(err):
        ev(src)


@pytest.mark.parametrize("src,expected", [
    # Grid.unique (Haxall 4.0.6)
    ('[{a:1,b:2},{a:1,b:3},{a:1,b:2}].toGrid.unique(["a","b"])', 'ver:"3.0"\na,b\n1,2\n1,3\n'),
    ('[{a:1,b:2},{b:3},{a:1,b:2}].toGrid.unique("a")', 'ver:"3.0"\na,b\n1,2\n,3\n'),
    ('[{a:1.0,b:2},{a:1,b:3}].toGrid.unique("a")', 'ver:"3.0"\na,b\n1,2\n'),
    ('[{a:1kW,b:2},{a:1,b:3}].toGrid.unique("a")', 'ver:"3.0"\na,b\n1kW,2\n1,3\n'),
    ('[{a:1,b:2},{a:1,b:3}].toGrid.setMeta({m:1}).unique("a")', 'ver:"3.0" m:1\na,b\n1,2\n'),
    # isEmpty is val->isEmpty
])
def test_grid_unique(src, expected):
    assert rt.to_zinc(ev(src)) == expected


@pytest.mark.parametrize("src,err", [
    ("[{a:1}].toGrid.unique", rt.NullErr),
    ('[{a:1,b:2}].toGrid.unique("q")', rt.UnknownNameErr),
    ("[{a:1,b:2}].toGrid.unique(5)", rt.ArgErr),
    ("isEmpty(72)", rt.UnknownSlotErr),
    ("isEmpty(@x)", rt.UnknownSlotErr),
    ("isEmpty(`x`)", rt.UnknownSlotErr),
    ("isEmpty(null)", rt.NullErr),
])
def test_unique_and_is_empty_errors(src, err):
    with pytest.raises(err):
        ev(src)


@pytest.mark.parametrize("src,expected", [
    # each checked against Haxall 4.0.6 (en-US for startOfWeek)
    ("startOfWeek()", "0day"),
    ("do acc: []; eachDay(2024-02-27..2024-03-02, d => acc = acc.add(d)); acc end",
     "[2024-02-27,2024-02-28,2024-02-29,2024-03-01,2024-03-02]"),
    ("do acc: []; eachMonth(2024-01-30..2024-03-02, d => acc = acc.add(d)); acc end",
     '[DateSpan("2024-01-01,month"),DateSpan("2024-02-01,month"),DateSpan("2024-03-01,month")]'),
    ("do acc: []; eachMonth(2024, d => acc = acc.add(d)); acc.size end", "12"),
    ("eachDay(2024-01-01, d => d)", "N"),
    ("params((a, b: 5) => a)", 'ver:"3.0"\nname,def\n"a",\n"b",5\n'),
    ('params((in, n_: "x") => 1)', 'ver:"3.0"\nname,def\n"in",\n"n_","x"\n'),
    ("params(() => 1)", 'ver:"3.0"\nname,def\n'),
])
def test_dates_iteration_and_params(src, expected):
    assert rt.to_zinc(ev_en(src)) == expected


def test_params_refusals():
    with pytest.raises(rt.ArgErr):
        ev("params(72)")  # Haxall: ArgErr (argument type mismatch)
    with pytest.raises(rt.Unsupported):
        ev("params(max)")  # a core function's Fantom parameter names
    with pytest.raises(rt.Unsupported):
        ev("startOfWeek()")  # no locale


# --- Zinc and Trio readers, toAxonCode (ports of ZincReader/TrioReader/Etc.toAxon) ------------------
# Each case's expected result is Haxall 4.0.6's (haxall:side image), recorded in the fixture.

_IO_CASES = json.loads((Path(__file__).parent / "fixtures" / "axon_haystack_io_haxall.json").read_text("utf-8"))
_IO_REFUSED = {  # Haxall gives a value or error not reproduced: refused (rt.Unsupported)
    'ioReadZinc("ver:\\"3.0\\"\\nval\\n2024-07-01T00:00:00-05:00 New_York")',  # offset not the zone's
    'ioReadZinc("ver:\\"3.0\\"\\nval\\nFoo(\\"x\\")")',  # XStr
    'ioReadZinc("ver:\\"3.0\\"\\nval\\n2024-01-01T00:00:00.123456789Z")',  # below a microsecond
    'ioReadZinc(`file.zinc`)',  # file handles
    "toAxonCode(x => x)", "toAxonCode(2024-01-01..2024-01-05)", "toAxonCode(1..2)",
}


@pytest.mark.parametrize("case", _IO_CASES, ids=[c["src"][:60] for c in _IO_CASES])
def test_haystack_io_matches_haxall(case):
    src = case["src"]
    if src in _IO_REFUSED:
        with pytest.raises(rt.Unsupported):
            ev(src)
        return
    if "zinc" in case:
        assert rt.to_zinc(ev(src)).rstrip("\n") == case["zinc"].rstrip("\n")
        return
    fantom = case["err"].split(":", 2)
    fantom = fantom[0] + "::" + fantom[2].split(":")[0] if len(fantom) > 2 else case["err"]
    if fantom == "axon::SyntaxErr":
        with pytest.raises(ConversionError):
            ev(src)
        return
    with pytest.raises(rt.AxonErr) as ei:
        ev(src)
    assert ei.value.fantom == fantom


# --- Haxall's reflection type check: a wrongly typed argument is an ArgErr (Haxall-checked) ---------


@pytest.mark.parametrize("src", ['parseNumber(5)', 'dateTime(1, 2:00)', 'split(5, ",")',
                                 'addCol([1].toGrid, "x", 5)', '[1].map(5)', 'format(1, 5)', 'coord("a", 1)',
                                 'toGrid([1], 5)', 'dateTime(2024-01-01, 2:00, 5)'])
def test_wrongly_typed_argument_is_arg_err(src):
    with pytest.raises(rt.ArgErr, match="argument type mismatch"):
        ev(src)


def test_haxall_sigs_cover_the_core_functions():
    from baler.axon.lib import haxall_sig
    assert haxall_sig("dateTime") == ["Date", "Time", "Str?"]
    assert haxall_sig("map") == ["Obj", "Fn"]


# --- second review (3f5829b..d0afde8): each expectation is Haxall 4.0.6's ------------------------------

@pytest.mark.parametrize("src,expected", [
    # 1: a return inside an operator's operand is EvalErr("axon::ReturnErr") (Operators.fan UnaryOp/BinaryOp.eval)
    ('do f: () => do r: try 1 + (do return 2 end) catch (e) 0; r end; f() end', "0"),
    ('do f: () => do v: 0; r: try do v = (do return 2 end); 1 end catch (e) 0; r + 100 end; f() end', "100"),
    ('do f: () => do r: try not (do return true end) catch (e) 0; r end; f() end', "0"),
    ('do f: () => do r: try -(do return 2 end) catch (e) 0; r end; f() end', "0"),
    ('do f: () => do r: try (do return true end) and false catch (e) 0; r end; f() end', "0"),
    ('do f: () => do r: try (do return 2 end) == 2 catch (e) 0; r end; f() end', "0"),
    # ... but not inside a list, call argument, index, if condition or a try nested in the operand
    ('do f: () => do r: try [1, do return 2 end] catch (e) 0; r + 100 end; f() end', "102"),
    ('do f: () => do r: try abs(do return -2 end) catch (e) 0; r + 100 end; f() end', "98"),
    ('do f: () => do r: try (if (do return 2 end) 1 else 0) catch (e) 0; r + 100 end; f() end', "102"),
    ('do f: (a) => do v: if (a == null) return "none" else a + 1; v end; f(null) end', '"none"'),
    # 2: a closure whose frame has ended still sees the root frame's variables
    ("do mk: (k) => (x => x + k); add2: mk(2); k: 10; add2(5) end", "15"),
    ("do fs: []; [1,2,3].each(i => fs = fs.add(() => i)); i: 7; fs.map(f => f()) end", "[7,7,7]"),
    ('do mk: () => do y: 3; () => y end; g: mk(); y: 50; try g() catch (e) "caught" end', "50"),
    ("do mk: (k) => (() => k = k + 1); g: mk(2); k: 10; g() end", "11"),
    ("do mk: () => do c: 0; () => do c = c + 1; c end end; g: mk(); c: 100; g(); g() end", "102"),
    # 3: a variable not bound yet: the lookup goes on (root frame, else Unknown symbol)
    ('do f: () => x; r: try f() catch (e) "caught"; x: 5; r end', '"caught"'),
    ('do if (false) x: 1; try x catch (e) "caught" end', '"caught"'),
    ('do x: 1; f: () => do if (false) x: 5; x end; try f() catch (e) "c" end', "1"),
    ('do x: 1; m: () => do i: () => x; r: i(); x: 2; r end; try m() catch (e) "c" end', "1"),
    ('do x: 1; f: () => do y: x; x: 2; y end; try f() catch (e) "c" end', "1"),
    ("do x: 1; f: () => do x = 7; x: 2; x end; [f(), x] end", "[2,7]"),
    ("do f: () => x; x: 5; f() end", "5"),
    # 6: catch (e) twice in one function: TryCatch defines or assigns e (AxonContext.defOrAssign)
    ("do f: () => do x: try (try return 1 catch (e) 2) catch (e) 3; x + 100 end; f() end", "101"),
    ('do f: () => do x: try do try throw "a" catch (e) return 5; 6 end catch (e) 7; x + 100 end; f() end', "105"),
    ("do f: () => do x: (try 1 catch (e) 2) + (try do return 3 end catch (e) 4); x end; f() end", "4"),
    ('do a: try throw "p" catch (e) e->dis; b: try throw "q" catch (e) e->dis; [a, b] end', '["p","q"]'),
    ('do try (try throw "a" catch (e) throw "b") catch (e) e->dis end', '"b"'),
])
def test_second_review_values(src, expected):
    assert rt.to_zinc(ev(src)) == expected


@pytest.mark.parametrize("src,err", [
    ("do f: (a) => 1 + (if (a == null) return 0 else a); f(null) end", rt.EvalErr),  # axon::ReturnErr
    ("do f: () => 1 + (do return 2 end); f() end", rt.EvalErr),
    ('do f: (a) => do v: 0; v = if (a == null) return "none" else a + 1; v end; f(null) end', rt.EvalErr),
    ("do if (false) x: 1; x = 5; x end", rt.EvalErr),  # Unknown symbol
    ("do mk: (k) => (x => x + k); add2: mk(2); add2(5) end", rt.EvalErr),
    # an enclosing function's frame might have it: refused
    ('do x: 1; g: () => do x: 3; f: () => do y: x; x: 2; y end; f() end; try g() catch (e) "c" end',
     rt.Unsupported),
])
def test_second_review_errors(src, err):
    with pytest.raises(err) as ei:
        ev(src)
    if err is rt.EvalErr and "ReturnErr" not in src:
        assert "Unknown symbol" in str(ei.value) or "ReturnErr" in str(ei.value)


def test_return_in_operand_message():
    with pytest.raises(rt.EvalErr, match="axon::ReturnErr"):
        ev("do f: () => 1 + (do return 2 end); f() end")


def test_closure_in_a_function_record_refuses_the_root_lookup():
    # a function record's root frame is its caller's: unknown when compiling it
    code = compile_func("(k) => do g: () => k; g end", "mk")
    ns: dict = {}
    exec(compile(code, "<axon>", "exec"), ns)
    g = ns["mk"](rt.Number(2.0))
    with pytest.raises(rt.Unsupported):
        g()


# --- second review, item 7: tests that a broken implementation fails -----------------------------------


def test_small_hash_dicts_keep_the_order_for_dict_to_map():
    # a dict of up to 6 tags Haxall builds from a HashMap is a Dict1..6: isOrdered, so merge keeps its
    # (hash) order and appends (Haxall 4.0.6: [y, z, a])
    assert rt.to_zinc(ev('{z:1,y:2}.map(v=>v).merge({a:1}).names')) == '["y","z","a"]'


def test_hash_bucket_treeify_is_refused_in_a_table_of_64():
    collide = ['aaa', 'acc', 'aee', 'agg', 'aii', 'akk', 'amm', 'aoo', 'aqq']  # bucket 0 of 64
    assert all((rt.java_hash(k) ^ (rt.java_hash(k) >> 16)) & 63 == 0 for k in collide)
    jm = rt.JMap()
    for i in range(25):
        jm.put(f"f{i}x", 1)
    assert jm.cap == 64
    for k in collide[:8]:
        jm.put(k, 1)
    with pytest.raises(rt.Unsupported):
        jm.put(collide[8], 1)  # the ninth in one bucket of a 64 table: OpenJDK makes a tree


def test_a_discarded_call_still_runs():
    assert rt.to_zinc(ev("do x: []; f: () => x = x.add(1); f(); f(); x end")) == "[1,1]"
    assert rt.to_zinc(ev("do x: 0; g: () => x = x + 1; if (true) g(); g(); x end")) == "2"


# --- third review (d0afde8..06f95e8): each expectation is Haxall 4.0.6's (haxall:side) ------------------

@pytest.mark.parametrize("src,expected", [
    # 1: TrioReader.readIndentedText joins with StrBuf.join: no separator while the buffer is empty
    ('ioReadTrio("src:\\n\\n  (a) => a\\n").first->src', '"(a) => a"'),
    ('ioReadTrio("x:Zinc:\\n\\n  ver:\\"3.0\\"\\n  a\\n  1\\n").first->x.first->a', "1"),
    ('ioReadTrio("src:\\n  a\\n\\n  b\\n").first->src', '"a\\n\\nb"'),
    # 2: hex ints are Int.fromStr(s, 16): 64-bit, wrapping; no digits is 0
    ("0x8000000000000000", "-9.223372036854776E18"),
    ("0xFFFFFFFFFFFFFFFFF", "-1"),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n0x").first->v', "0"),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n0x_").first->v', "0"),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n0x8000000000000000").first->v', "-9.223372036854776E18"),
    # 4: an offset of 0 is written Z in any zone
    ('toAxonCode(dateTime(2024-01-01, 0:00, "London"))', '"parseDateTime(\\"2024-01-01T00:00:00Z London\\")"'),
    ('toAxonCode(dateTime(2024-01-01, 0:00, "GMT"))', '"parseDateTime(\\"2024-01-01T00:00:00Z GMT\\")"'),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n2024-01-01T00:00:00Z London").first->v.toStr', '"2024-01-01T00:00:00Z London"'),
    ('dateTime(2024-01-01, 0:00, "London").toStr', '"2024-01-01T00:00:00Z London"'),
    # 5: a backslash before $ goes (Uri.fromStr); Uri.toCode escapes $ and newline
    ("`a b\\$c`.toStr", '"a b\\$c"'),
    ("toAxonCode(`a b\\$c`)", '"`a b\\\\\\$c`"'),
    ('toAxonCode(ioReadZinc("ver:\\"3.0\\"\\nv\\n`a\\\\nb`").first->v)', '"`a\\\\nb`"'),
])
def test_third_review_values(src, expected):
    assert rt.to_zinc(ev(src)) == expected


def test_zero_offset_zinc_and_uri_zinc():
    d = ev('dateTime(2024-01-01, 0:00, "London")')
    assert rt.to_zinc(d) == "2024-01-01T00:00:00Z London"
    assert rt.to_zinc(rt.uri("a$b\nc")) == "`a\\$b\\nc`"


@pytest.mark.parametrize("src,msg", [
    # 3: a custom unit must pass Unit.checkId; the message escapes non-ASCII (toCode('"', true))
    ("1_a0", "Invalid unit name '_a0' [\"_a0\"]"),
    ("1__0", "Invalid unit name '__0' [\"__0\"]"),
    ("1kWh_per_ft²", "Invalid unit name 'kWh_per_ft²' [\"kWh_per_ft\\u{b2}\"]"),
])
def test_third_review_unit_names_in_axon(src, msg):
    with pytest.raises(ConversionError) as ei:
        compile_expr(src)
    assert msg in str(ei.value)


@pytest.mark.parametrize("src,msg", [
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n1_a0")', "Invalid unit name '_a0' [\"_a0\"] [line 3]"),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n1__0")', "Invalid unit name '__0' [\"__0\"] [line 3]"),
    ('ioReadZinc("ver:\\"3.0\\"\\nv\\n1.0kWh_per_ft²")', "Invalid unit name 'kWh_per_ft²' [\"kWh_per_ft\\u{b2}\"]"),
])
def test_third_review_unit_names_in_zinc(src, msg):
    with pytest.raises(rt.ParseErr) as ei:
        ev(src)
    assert msg in str(ei.value)


@pytest.mark.parametrize("src,err,msg", [
    # 5: read's UnknownRecErr carries the normalized Filter.toStr; func's EvalErr "Unknown symbol"
    ("read(fooBar)", rt.UnknownRecErr, "fooBar"),
    ("read(fooBar and baz)", rt.UnknownRecErr, "baz and fooBar"),
    ("read(qux or (fooBar and baz) or abc)", rt.UnknownRecErr, "abc or qux or (baz and fooBar)"),
    ("read(baz and (fooBar or qux))", rt.UnknownRecErr, "baz and (fooBar or qux)"),
    ("read(a->b and c)", rt.UnknownRecErr, "a->b and c"),
    ('func("badFuncNotFound")', rt.EvalErr, "Unknown symbol 'badFuncNotFound'"),
])
def test_third_review_error_messages(src, err, msg):
    with pytest.raises(err) as ei:
        ev(src, _db())
    assert str(ei.value) == msg


def test_read_message_not_reproduced_is_refused():
    with pytest.raises(rt.Unsupported):
        ev('read(fooBar == "x")', _db())
