"""
Haystack type matrix, services-free: every Haystack value kind stored on a
record through haystack_import, read back through haystack_api's `read`
and encode_grid, filtered on, and written/read as history - compared with
what Haxall does with the same value.

The reference encodings below were captured from Haxall 4.0.6 (and checked
against SkySpark 3.1.8's eval of the same literals) on 2026-12-21 by
scripts/bench/typematrix.py, which re-runs the comparison live and writes
results/typematrix.{json,md}. Per case: Haxall's cell for the value stored
on a record and read back (zinc / Hayson / trio), whether a `read` filter
`v == <zinc literal>` matched it, and the zinc of hisWrite-then-hisRead
(`error` = Haxall refused the write). Neither server speaks Haystack 3
JSON, so Baler's json3 is held to openhay's json3 of the same value.

Each test runs against both stores Baler uses: Oxigraph through
RemoteStore's TSV read path (production; pyoxigraph in memory) and the
in-memory rdflib Store (unit tests, tools).

Known bugs are `xfail(strict=True)`: fixing one flips its test to XPASS,
which fails the run until the marker is removed. Deliberate differences
are pinned to Baler's own output in PINNED, with the reason.
"""

import importlib.util
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

_spec = importlib.util.spec_from_file_location(
    "typematrix", Path(__file__).resolve().parent.parent / "scripts" / "bench" / "typematrix.py")
tm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tm)

# Captured from Haxall 4.0.6 / SkySpark 3.1.8 on 2026-12-21 (see module docstring).
# `stored: refused` = Haxall would not store it on a record (zinc is its eval encoding).
# `skyspark_zinc` = where SkySpark's eval of the same literal differs from Haxall's.
REF = {
    'marker': {'zinc': 'M', 'hayson': '{"_kind": "marker"}', 'trio': 'M', 'filter': 'match', 'his': 'error'},
    'na': {'zinc': 'NA', 'stored': 'refused', 'filter': 'no match', 'his': 'NA'},
    'remove': {'zinc': '', 'hayson': 'null', 'trio': '', 'filter': 'no match'},
    'null': {'zinc': '', 'hayson': 'null', 'trio': '', 'filter': 'no match'},
    'bool_true': {'zinc': 'T', 'hayson': 'true', 'trio': 'true', 'filter': 'match', 'his': 'T'},
    'bool_false': {'zinc': 'F', 'hayson': 'false', 'trio': 'false', 'filter': 'match', 'his': 'F'},
    'num_int': {'zinc': '42', 'hayson': '42', 'trio': '42', 'filter': 'match', 'his': '42'},
    'num_float': {'zinc': '3.25', 'hayson': '3.25', 'trio': '3.25', 'filter': 'match', 'his': '3.25'},
    'num_negative': {'zinc': '-17.5', 'hayson': '-17.5', 'trio': '-17.5', 'filter': 'match', 'his': '-17.5'},
    'num_unit_degF': {'zinc': '72.5°F', 'hayson': '{"_kind": "number", "unit": "°F", "val": 72.5}', 'trio': '72.5°F', 'filter': 'match', 'his': '72.5°F'},
    'num_unit_fahrenheit_name': {'zinc': '72.5°F', 'hayson': '{"_kind": "number", "unit": "°F", "val": 72.5}', 'trio': '72.5°F', 'filter': 'match', 'his': '72.5°F'},
    'num_unit_kW': {'zinc': '5kW', 'hayson': '{"_kind": "number", "unit": "kW", "val": 5}', 'trio': '5kW', 'filter': 'match', 'his': '5kW'},
    'num_unit_kilowatt_name': {'zinc': '5kW', 'hayson': '{"_kind": "number", "unit": "kW", "val": 5}', 'trio': '5kW', 'filter': 'match', 'his': '5kW'},
    'num_unit_ms': {'zinc': '1ms', 'hayson': '{"_kind": "number", "unit": "ms", "val": 1}', 'trio': '1ms', 'filter': 'match', 'his': '1ms'},
    'num_unit_percent': {'zinc': '50%', 'hayson': '{"_kind": "number", "unit": "%", "val": 50}', 'trio': '50%', 'filter': 'match', 'his': '50%'},
    'num_unit_m2': {'zinc': '100m²', 'hayson': '{"_kind": "number", "unit": "m²", "val": 100}', 'trio': '100m²', 'filter': 'match'},
    'num_neg_zero': {'zinc': '0', 'hayson': '0', 'trio': '0', 'filter': 'match', 'his': '0'},
    'num_nan': {'zinc': 'NaN', 'hayson': '{"_kind": "number", "val": "NaN"}', 'trio': 'NaN', 'filter': 'error', 'his': 'NaN'},
    'num_posinf': {'zinc': 'INF', 'hayson': '{"_kind": "number", "val": "INF"}', 'trio': 'INF', 'filter': 'error', 'his': 'INF'},
    'num_neginf': {'zinc': '-INF', 'hayson': '{"_kind": "number", "val": "-INF"}', 'trio': '-INF', 'filter': 'error', 'his': '-INF'},
    'num_1e300': {'zinc': '1.0E300', 'hayson': '1e+300', 'trio': '1.0E300', 'filter': 'match', 'his': 'INF'},
    'num_5e-324': {'zinc': '4.9E-324', 'hayson': '5e-324', 'trio': '4.9E-324', 'filter': 'match', 'his': '0'},
    'num_2pow53_plus1': {'zinc': '9.007199254740992E15', 'hayson': '9007199254740992.0', 'trio': '9.007199254740992E15', 'filter': 'match', 'his': '9007199254740992'},
    'num_exp_unit': {'zinc': '1500kW', 'hayson': '{"_kind": "number", "unit": "kW", "val": 1500}', 'trio': '1500kW', 'filter': 'match'},
    'str_plain': {'zinc': '"hello"', 'hayson': '"hello"', 'trio': 'hello', 'filter': 'match', 'his': '"hello"'},
    'str_on_number_point': {'zinc': '"hello"', 'hayson': '"hello"', 'trio': 'hello', 'filter': 'match', 'his': 'error'},
    'str_empty': {'zinc': '""', 'hayson': '""', 'trio': '""', 'filter': 'match', 'his': '""'},
    'str_escapes': {'zinc': '"q\\"uote back\\\\slash nl\\nline tab\\t dollar\\$ end"', 'hayson': '"q\\"uote back\\\\slash nl\\nline tab\\t dollar$ end"', 'trio': '\n  q"uote back\\slash nl\n  line tab\t dollar$ end', 'filter': 'match', 'his': '"q\\"uote back\\\\slash nl\\nline tab\\t dollar\\$ end"'},
    'str_unicode_escape': {'zinc': '"café ☃"', 'hayson': '"café ☃"', 'trio': '"café ☃"', 'filter': 'match', 'his': '"café ☃"'},
    'str_emoji': {'zinc': '"temp 😀 🔥"', 'hayson': '"temp 😀 🔥"', 'trio': '"temp 😀 🔥"', 'filter': 'match', 'his': '"temp 😀 🔥"', 'skyspark_zinc': '"temp � �"'},
    'str_cjk': {'zinc': '"温度センサー"', 'hayson': '"温度センサー"', 'trio': '温度センサー', 'filter': 'match', 'his': '"温度センサー"'},
    'str_combining': {'zinc': '"é ñ"', 'hayson': '"é ñ"', 'trio': '"é ñ"', 'filter': 'match', 'his': '"é ñ"'},
    'str_comma_quote': {'zinc': '"a, b \\"c\\""', 'hayson': '"a, b \\"c\\""', 'trio': '"a, b \\"c\\""', 'filter': 'match', 'his': '"a, b \\"c\\""'},
    'uri_plain': {'zinc': '`http://example.com/a?b=1&c=2`', 'hayson': '{"_kind": "uri", "val": "http://example.com/a?b=1&c=2"}', 'trio': '`http://example.com/a?b=1&c=2`', 'filter': 'match', 'his': 'error'},
    'uri_escaped': {'zinc': '`http://x/a\\`b c`', 'hayson': '{"_kind": "uri", "val": "http://x/a`b c"}', 'trio': '`http://x/a\\`b c`', 'filter': 'match'},
    'ref_plain': {'zinc': '@typeMatrixTarget', 'hayson': '{"_kind": "ref", "val": "typeMatrixTarget"}', 'trio': '@typeMatrixTarget', 'filter': 'match', 'his': 'error'},
    'ref_dis': {'zinc': '@typeMatrixTarget', 'hayson': '{"_kind": "ref", "val": "typeMatrixTarget"}', 'trio': '@typeMatrixTarget', 'filter': 'match', 'skyspark_zinc': "error: axon::EvalErr: Unknown symbol 'ioReadZinc' [eval:1]"},
    'symbol': {'zinc': '^elec-meter', 'hayson': '{"_kind": "symbol", "val": "elec-meter"}', 'trio': '^elec-meter', 'filter': 'match', 'his': 'error'},
    'date': {'zinc': '2026-03-08', 'hayson': '{"_kind": "date", "val": "2026-03-08"}', 'trio': '2026-03-08', 'filter': 'match', 'his': 'error'},
    'time': {'zinc': '02:30:00', 'hayson': '{"_kind": "time", "val": "02:30:00"}', 'trio': '02:30:00', 'filter': 'match', 'his': 'error'},
    'time_millis': {'zinc': '02:30:00.123', 'hayson': '{"_kind": "time", "val": "02:30:00.123"}', 'trio': '02:30:00.123', 'filter': 'match'},
    'dt_utc': {'zinc': '2026-01-01T00:00:00Z', 'hayson': '{"_kind": "dateTime", "tz": "UTC", "val": "2026-01-01T00:00:00Z"}', 'trio': '2026-01-01T00:00:00Z', 'filter': 'match', 'his': 'error'},
    'dt_ny': {'zinc': '2026-07-04T12:00:00-04:00 New_York', 'hayson': '{"_kind": "dateTime", "tz": "New_York", "val": "2026-07-04T12:00:00-04:00"}', 'trio': '2026-07-04T12:00:00-04:00 New_York', 'filter': 'match'},
    'dt_ny_dst_gap': {'zinc': '2026-03-08T02:30:00-04:00 New_York', 'hayson': '{"_kind": "dateTime", "tz": "New_York", "val": "2026-03-08T02:30:00-04:00"}', 'trio': '2026-03-08T02:30:00-04:00 New_York', 'filter': 'match'},
    'dt_ny_fall_first': {'zinc': '2026-11-01T01:30:00-04:00 New_York', 'hayson': '{"_kind": "dateTime", "tz": "New_York", "val": "2026-11-01T01:30:00-04:00"}', 'trio': '2026-11-01T01:30:00-04:00 New_York', 'filter': 'match'},
    'dt_ny_fall_second': {'zinc': '2026-11-01T01:30:00-05:00 New_York', 'hayson': '{"_kind": "dateTime", "tz": "New_York", "val": "2026-11-01T01:30:00-05:00"}', 'trio': '2026-11-01T01:30:00-05:00 New_York', 'filter': 'match'},
    'dt_sydney': {'zinc': '2026-12-21T09:15:00+11:00 Sydney', 'hayson': '{"_kind": "dateTime", "tz": "Sydney", "val": "2026-12-21T09:15:00+11:00"}', 'trio': '2026-12-21T09:15:00+11:00 Sydney', 'filter': 'match'},
    'dt_gmt_plus5': {'zinc': '2026-06-01T12:00:00-05:00 GMT+5', 'hayson': '{"_kind": "dateTime", "tz": "GMT+5", "val": "2026-06-01T12:00:00-05:00"}', 'trio': '2026-06-01T12:00:00-05:00 GMT+5', 'filter': 'match'},
    'dt_gmt_minus10': {'zinc': '2026-06-01T12:00:00+10:00 GMT-10', 'hayson': '{"_kind": "dateTime", "tz": "GMT-10", "val": "2026-06-01T12:00:00+10:00"}', 'trio': '2026-06-01T12:00:00+10:00 GMT-10', 'filter': 'match'},
    'dt_kolkata': {'zinc': '2026-06-01T12:00:00+05:30 Kolkata', 'hayson': '{"_kind": "dateTime", "tz": "Kolkata", "val": "2026-06-01T12:00:00+05:30"}', 'trio': '2026-06-01T12:00:00+05:30 Kolkata', 'filter': 'match'},
    'dt_millis': {'zinc': '2026-06-01T12:00:00.123-04:00 New_York', 'hayson': '{"_kind": "dateTime", "tz": "New_York", "val": "2026-06-01T12:00:00.123-04:00"}', 'trio': '2026-06-01T12:00:00.123-04:00 New_York', 'filter': 'match'},
    'coord': {'zinc': 'C(37.55,-77.45)', 'hayson': '{"_kind": "coord", "lat": 37.55, "lng": -77.45}', 'trio': 'C(37.55,-77.45)', 'filter': 'error', 'his': 'error'},
    'xstr': {'zinc': 'Bin("text/plain")', 'hayson': '{"_kind": "xstr", "type": "Bin", "val": "text/plain"}', 'trio': 'Bin("text/plain")', 'filter': 'error'},
    'list_mixed': {'zinc': '[1,"a",M,2kW]', 'hayson': '[1, "a", {"_kind": "marker"}, {"_kind": "number", "unit": "kW", "val": 2}]', 'trio': '[1,"a",M,2kW]', 'filter': 'error', 'his': 'error'},
    'list_empty': {'zinc': '[]', 'hayson': '[]', 'trio': '[]', 'filter': 'error'},
    'list_refs': {'zinc': '[@typeMatrixTarget,@typeMatrixOther]', 'hayson': '[{"_kind": "ref", "val": "typeMatrixTarget"}, {"_kind": "ref", "val": "typeMatrixOther"}]', 'trio': '[@typeMatrixTarget,@typeMatrixOther]', 'filter': 'error'},
    'list_nested': {'zinc': '[[1,2],[3]]', 'hayson': '[[1, 2], [3]]', 'trio': '[[1,2],[3]]', 'filter': 'error'},
    'dict': {'zinc': '{a:1 b:"x" m}', 'hayson': '{"a": 1, "b": "x", "m": {"_kind": "marker"}}', 'trio': '{a:1 b:"x" m}', 'filter': 'error', 'his': 'error'},
    'dict_empty': {'zinc': '{}', 'hayson': '{}', 'trio': '{}', 'filter': 'error'},
    'dict_nested': {'zinc': '{a:{b:[1,{c:2kW}]}}', 'hayson': '{"a": {"b": [1, {"c": {"_kind": "number", "unit": "kW", "val": 2}}]}}', 'trio': '{a:{b:[1,{c:2kW}]}}', 'filter': 'error'},
    'list_of_dicts': {'zinc': '[{a:1},{b:2}]', 'hayson': '[{"a": 1}, {"b": 2}]', 'trio': '[{a:1},{b:2}]', 'filter': 'error'},
    'grid': {'zinc': '<<\nver:"3.0"\na,b\n1,"x"\n2,\n\n>>', 'hayson': '{"_kind": "grid", "cols": [{"name": "a"}, {"name": "b"}], "meta": {"ver": "3.0"}, "rows": [{"a": 1, "b": "x"}, {"a": 2}]}', 'trio': 'Zinc:\n  ver:"3.0"\n  a,b\n  1,"x"\n  2,\n  \n  ', 'filter': 'error'},
}

CASES = {c: (expr, his_kind, unit) for c, expr, his_kind, unit in tm.CASES}
STORES = ("oxigraph", "rdflib")

# Known bugs: (case, store or None for both) -> reason. Each fails the record round trip.
# Fixed 2026-12-21 (typed storage: Bool true as xsd:boolean, Symbol/Coord/XStr/List/Grid as
# HAYSTACK.Zinc literals, a Ref list's order under HORDER). Kept for the next one found.
RECORD_BUGS: dict[tuple[str, str | None], str] = {}
# Same value, different spelling: zinc/trio bytes only (Hayson and the decoded value match).
SPELLING_BUGS = {
    "grid": "openhay's zinc writer ends a nested grid `2,\\n>>` where Haxall writes `2,\\n\\n>>`; same grid",
    "num_1e300": "openhay's zinc/trio writer spells 1e300 out as 301 digits (Haxall: 1.0E300); same double, valid zinc",
    "num_5e-324": "openhay's zinc/trio writer spells 5e-324 out as 330 chars (Haxall: 4.9E-324); same double, valid zinc",
}
# Deliberate differences: case -> (Baler's zinc, reason). Asserted as-is.
_NS = "import namespaces every Ref with its source id (haystack_import._namespaced) and _literal maps an id with no " \
      "record to urn:equip:haystack:<id>, so a Ref keeps pointing at the record imported from the same source"
PINNED = {
    "na": ("", "Haxall refuses NA as a record tag (InvalidTagValErr); haystack_import drops it (plain(NA) is None)"),
    "num_2pow53_plus1": ("9007199254740992", ("the same double; openhay writes an integral double as an integer, "
                                              "Haxall as 9.007199254740992E15")),
    "dt_utc": ("2026-01-01T00:00:00Z UTC", "the timezone name is optional after Z; openhay writes it, Haxall doesn't"),
    "dt_ny_dst_gap": ("2026-03-08T01:30:00-05:00 New_York",
                      ("02:30 doesn't exist in New York on 2026-03-08: Haxall echoes the impossible wall time "
                       "02:30-04:00, Baler gives the same instant (06:30Z) as New York shows it, 01:30-05:00")),
    "ref_plain": ("@urn:equip:haystack:tm:typeMatrixTarget", _NS),
    "ref_dis": ("@urn:equip:haystack:tm:typeMatrixTarget", _NS + "; neither server stores a Ref's dis on the tag"),
    "list_refs": ("[@urn:equip:haystack:tm:typeMatrixTarget,@urn:equip:haystack:tm:typeMatrixOther]", _NS),
}
FILTER_BUGS: dict[str, str] = {}
FILTER_PINNED = {
    "symbol": ("error", ("Baler's filter parser rejects a ^symbol value (test_tag_paths_units_and_literals_in_filters); "
                         "Haxall 4 accepts `v == ^elec-meter` and matches")),
    "ref_plain": ("no match", "the filter names Haxall's id; in Baler the Ref is namespaced (see PINNED)"),
    "ref_dis": ("no match", "as ref_plain"),
}
_HIS_ANY = ("hisWrite stores any value on any point: Backend.his_write never checks the value against the point's "
            "kind and str()s what isn't a bool/number/str (Python reprs like \"Uri(val=...)\"); Haxall refuses "
            "(HisWriteErr: Mismatched value type)")
# Fixed 2026-12-21: Backend.his_write checks the value against the point's kind (_his_kind_ok).
HIS_BUGS: dict[str, str] = {}
HIS_BUGS["na"] = "NA written to history reads back as the Str \"NA\" (Haxall keeps NA)"
HIS_PINNED = {
    "num_1e300": ("1" + "0" * 300,
                  "Baler keeps the double; Haxall's history returned INF (it narrows to 32-bit float)"),
    "num_5e-324": ("0." + "0" * 323 + "5", "Baler keeps the double; Haxall's history returned 0"),
}


def _param(case, store=None, bugs=None, key=None):
    reason = (bugs or {}).get(key if key is not None else case)
    marks = [pytest.mark.xfail(strict=True, reason=reason)] if reason else []
    return pytest.param(case, *(() if store is None else (store,)), marks=marks,
                        id=case if store is None else f"{store}-{case}")


def _record_bug(case, store):
    return RECORD_BUGS.get((case, None)) or RECORD_BUGS.get((case, store))


@pytest.fixture
def harness(request):
    store = getattr(request, "param", "oxigraph")
    with tm.BalerHarness(store) as h:
        yield h


def _read_back(h, case):
    got = tm.baler_cells(h, case, tm.decode_value(REF[case]["zinc"]) if case != "na" else oh.NA)
    assert "error" not in got, got
    return got


RECORD_PARAMS = [
    pytest.param(store, case, marks=[pytest.mark.xfail(strict=True, reason=r)] if (r := _record_bug(case, store)) else [],
                 id=f"{store}-{case}")
    for store in STORES for case in REF
]


@pytest.mark.parametrize("store,case", RECORD_PARAMS)
def test_record_value_reads_back_as_haxall_has_it(store, case):
    """Imported, read through `read`, decoded: the same Haystack value
    (kind, unit, timezone) Haxall reads back, in zinc and Hayson."""
    with tm.BalerHarness(store) as h:
        got = _read_back(h, case)
    if case in PINNED:
        want = tm.decode_value(PINNED[case][0])
    else:
        want = tm.decode_value(REF[case]["zinc"])
    for fmt in ("zinc", "hayson"):
        back = oh.decode_grid(_wrap(got[fmt], fmt), fmt).rows[0].get("v") if got[fmt] not in ("", "null") else None
        assert _same(back, want), (fmt, got[fmt])


@pytest.mark.parametrize("store,case", [p for p in RECORD_PARAMS if p.values[1] not in SPELLING_BUGS] + [
    pytest.param(s, c, marks=[pytest.mark.xfail(strict=True, reason=SPELLING_BUGS[c])], id=f"{s}-{c}")
    for s in STORES for c in SPELLING_BUGS])
def test_record_wire_text_matches_haxall(store, case):
    """Byte for byte: Baler's zinc and Hayson cell for the value is Haxall's
    (or, for a deliberate difference, the pinned text); trio by value (openhay
    quotes every Str, Haxall leaves a plain one bare; both are valid trio);
    json3 is openhay's json3 of Haxall's value."""
    with tm.BalerHarness(store) as h:
        got = _read_back(h, case)
    if case in PINNED:
        assert got["zinc"] == PINNED[case][0]
        return
    ref = REF[case]
    assert got["zinc"] == ref["zinc"]
    assert got["hayson"] == ref["hayson"]
    assert got["json3"] == tm.cell(tm.decode_value(ref["zinc"]), "json3")
    want_trio = _trio_value(ref["trio"])
    assert _same(_trio_value(got["trio"]), want_trio)
    if case in SPELLING_BUGS:  # same value; the text is what differs
        assert got["trio"] == ref["trio"]


@pytest.mark.parametrize("case", [
    pytest.param(c, marks=[pytest.mark.xfail(strict=True, reason=FILTER_BUGS[c])] if c in FILTER_BUGS else [], id=c)
    for c in REF if c != "str_on_number_point"])
def test_filter_on_the_value_matches_like_haxall(case):
    """`read` with `v == <the value's zinc>` (or `v` for marker/null/na):
    matches where Haxall matches; a literal the filter grammar has no
    syntax for (NaN, INF, Coord, List, Dict, Grid) is an error in both."""
    with tm.BalerHarness("oxigraph") as h:
        _read_back(h, case)
        got = tm.baler_filter(h, case, REF[case]["zinc"])
    got = "error" if got.startswith("error") else got
    want = FILTER_PINNED[case][0] if case in FILTER_PINNED else REF[case]["filter"]
    assert got == want


HIS_CASES = [c for c in REF if "his" in REF[c]]


@pytest.mark.parametrize("case", [
    pytest.param(c, marks=[pytest.mark.xfail(strict=True, reason=HIS_BUGS[c])] if c in HIS_BUGS else [], id=c)
    for c in HIS_CASES])
def test_his_write_then_read_like_haxall(case):
    """hisWrite the value to a point of the case's kind, hisRead it back:
    the value Haxall gives back, or a refusal where Haxall refuses."""
    _, his_kind, unit = CASES[case]
    v = tm.decode_value(REF[case]["zinc"]) if case != "na" else oh.NA
    with tm.BalerHarness("oxigraph") as h:
        got = tm.baler_his(h, case, v, his_kind, unit)
    want = HIS_PINNED[case][0] if case in HIS_PINNED else REF[case]["his"]
    if want == "error":
        assert "error" in got, got
    else:
        assert got.get("zinc") == want, got


def test_skyspark_and_haxall_encode_alike_except_astral_chars():
    """The only literal SkySpark 3.1.8 encoded differently from Haxall: it
    turns characters outside the BMP (emoji) into U+FFFD. A SkySpark quirk,
    recorded so the reference set says which server it came from."""
    differs = {c for c, r in REF.items() if "skyspark_zinc" in r and not r["skyspark_zinc"].startswith("error")}
    assert differs == {"str_emoji"}


def test_unit_names_come_out_as_their_symbols():
    """Haxall stores and writes a unit by its symbol whatever name it was
    given ("fahrenheit" -> °F, "kilowatt" -> kW). So does Baler: openhay's
    decoder and Baler's encoder both canonicalise, even for a Number built
    in Python with the long name."""
    with tm.BalerHarness("oxigraph") as h:
        f = tm.baler_cells(h, "unit_f", oh.Number(72.5, "fahrenheit"))
        k = tm.baler_cells(h, "unit_k", tm.decode_value("5kilowatt"))
    assert (f["zinc"], f["hayson"]) == ("72.5°F", '{"_kind": "number", "unit": "°F", "val": 72.5}')
    assert k["zinc"] == "5kW"


@pytest.mark.xfail(strict=True, reason="hisquery keeps a filter literal's unit as typed: `v == 72.5fahrenheit` "
                                       "doesn't match 72.5°F (Haxall 4.0.6 matches; both refuse a unitless 72.5)")
def test_filter_unit_names_match_their_symbols():
    with tm.BalerHarness("oxigraph") as h:
        tm.baler_cells(h, "unit_f", oh.Number(72.5, "°F"))
        assert h.read('tmCase == "unit_f" and v == 72.5°F')
        assert not h.read('tmCase == "unit_f" and v == 72.5')
        assert h.read('tmCase == "unit_f" and v == 72.5fahrenheit')


# --- helpers ------------------------------------------------------------------


def _wrap(cell, fmt):
    if fmt == "zinc":
        return f'ver:"3.0"\nv\n{cell}\n'
    return f'{{"_kind": "grid", "meta": {{"ver": "3.0"}}, "cols": [{{"name": "v"}}], "rows": [{{"v": {cell}}}]}}'


def _trio_value(text):
    if text == "":
        return None
    if text == "M":
        return oh.MARKER
    return oh.decode_grid("v:" + text + "\n", "trio").rows[0].get("v")


def _same(a, b):
    """Equality that holds NaN equal to NaN and compares DateTimes by
    instant and zone."""
    if isinstance(a, oh.Number) and isinstance(b, oh.Number):
        return (a.unit == b.unit) and (a.val == b.val or (a.val != a.val and b.val != b.val))
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if type(a) is not type(b):
        return False
    if hasattr(a, "tzinfo") and getattr(a, "tzinfo", None) is not None:
        return a == b and str(a.tzinfo) == str(b.tzinfo)
    return a == b
