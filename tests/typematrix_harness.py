"""
Baler's half of the Haystack type matrix, in process and services-free:
the cases (each a value written as Axon), the cell encodings, and a
harness that imports a record holding the value into an Oxigraph or rdflib
store, reads it back through haystack_api's `read` and encode_grid, filters
on it, and hisWrites/hisReads it with point_history faked in memory.

tests/test_haystack_type_matrix.py drives it against reference encodings
captured from Haxall.
"""

from __future__ import annotations

import json

import openhay as oh

FORMATS = ("zinc", "hayson", "trio")
BALER_FORMATS = ("zinc", "hayson", "json3", "trio")
HIS_TS = "2026-12-01T00:00:00-05:00 New_York"

# (case, axon expression, his kind or None, unit for the his point)
# his kind: the point kind to hisWrite it to ("-" = try it on a Str point to
# see what each server does with a kind history can't hold).
CASES: list[tuple[str, str, str | None, str | None]] = [
    ("marker", "marker()", "-", None),
    ("na", "na()", "Number", None),
    ("remove", "removeMarker()", None, None),
    ("null", "null", None, None),
    ("bool_true", "true", "Bool", None),
    ("bool_false", "false", "Bool", None),
    ("num_int", "42", "Number", None),
    ("num_float", "3.25", "Number", None),
    ("num_negative", "-17.5", "Number", None),
    ("num_unit_degF", "72.5°F", "Number", "°F"),
    ("num_unit_fahrenheit_name", '72.5.as("fahrenheit")', "Number", "°F"),
    ("num_unit_kW", "5kW", "Number", "kW"),
    ("num_unit_kilowatt_name", '5.as("kilowatt")', "Number", "kW"),
    ("num_unit_ms", "1ms", "Number", "ms"),
    ("num_unit_percent", "50%", "Number", "%"),
    ("num_unit_m2", "100m²", None, None),
    ("num_neg_zero", "-0.0", "Number", None),
    ("num_nan", "nan()", "Number", None),
    ("num_posinf", "posInf()", "Number", None),
    ("num_neginf", "negInf()", "Number", None),
    ("num_1e300", "1e300", "Number", None),
    ("num_5e-324", "5e-324", "Number", None),
    ("num_2pow53_plus1", "9007199254740993", "Number", None),
    ("num_exp_unit", "1.5e3kW", None, None),
    ("str_plain", '"hello"', "Str", None),
    ("str_on_number_point", '"hello"', "Number", None),
    ("str_empty", '""', "Str", None),
    ("str_escapes", r'"q\"uote back\\slash nl\nline tab\t dollar\$ end"', "Str", None),
    ("str_unicode_escape", r'"caf\u00e9 \u2603"', "Str", None),
    ("str_emoji", '"temp 😀 🔥"', "Str", None),
    ("str_cjk", '"温度センサー"', "Str", None),
    ("str_combining", '"e\u0301 n\u0303"', "Str", None),
    ("str_comma_quote", '"a, b \\"c\\""', "Str", None),
    ("uri_plain", "`http://example.com/a?b=1&c=2`", "-", None),
    ("uri_escaped", r"`http://x/a\`b c`", None, None),
    ("ref_plain", "@typeMatrixTarget", "-", None),
    ("ref_dis", 'ioReadZinc("ver:\\"3.0\\"\\nv\\n@typeMatrixTarget \\"Target Dis\\"\\n").first->v', None, None),
    ("symbol", "^elec-meter", "-", None),
    ("date", "2026-03-08", "-", None),
    ("time", "02:30:00", "-", None),
    ("time_millis", "02:30:00.123", None, None),
    ("dt_utc", 'dateTime(2026-01-01, 00:00, "UTC")', "-", None),
    ("dt_ny", 'dateTime(2026-07-04, 12:00, "New_York")', None, None),
    ("dt_ny_dst_gap", 'dateTime(2026-03-08, 02:30, "New_York")', None, None),
    ("dt_ny_fall_first", 'parseDateTime("2026-11-01T01:30:00-04:00 New_York")', None, None),
    ("dt_ny_fall_second", 'parseDateTime("2026-11-01T01:30:00-05:00 New_York")', None, None),
    ("dt_sydney", 'dateTime(2026-12-21, 09:15, "Sydney")', None, None),
    ("dt_gmt_plus5", 'dateTime(2026-06-01, 12:00, "GMT+5")', None, None),
    ("dt_gmt_minus10", 'dateTime(2026-06-01, 12:00, "GMT-10")', None, None),
    ("dt_kolkata", 'dateTime(2026-06-01, 12:00, "Kolkata")', None, None),
    ("dt_millis", 'parseDateTime("2026-06-01T12:00:00.123-04:00 New_York")', None, None),
    ("coord", "coord(37.55, -77.45)", "-", None),
    ("xstr", 'xstr("Bin", "text/plain")', None, None),
    ("list_mixed", '[1, "a", marker(), 2kW]', "-", None),
    ("list_empty", "[]", None, None),
    ("list_refs", "[@typeMatrixTarget, @typeMatrixOther]", None, None),
    ("list_nested", "[[1, 2], [3]]", None, None),
    ("dict", '{a: 1, b: "x", m}', "-", None),
    ("dict_empty", "{}", None, None),
    ("dict_nested", "{a: {b: [1, {c: 2kW}]}}", None, None),
    ("list_of_dicts", "[{a: 1}, {b: 2}]", None, None),
    ("grid", "[{a: 1, b: \"x\"}, {a: 2}].toGrid", None, None),
]

FILTER_SKIP = {"marker", "null", "na", "remove"}  # compared by has/missing instead


def filter_literal(zinc_cell: str) -> str:
    """A zinc cell as a filter literal: the same text, except Bool (T/F in
    zinc, true/false in the filter grammar)."""
    return {"T": "true", "F": "false"}.get(zinc_cell, zinc_cell)


# --------------------------------------------------------------- cell encodings


def cell(v, fmt: str, encode=None) -> str:
    """The text one value takes in `fmt`, as the cell of a one-column grid
    `v` (zinc: the row line; hayson/json3: the JSON of rows[0].v; trio: the
    text after `v:`). `encode` is the grid encoder (default openhay's)."""
    encode = encode or oh.encode_grid
    if v is None:  # a missing tag (zinc would need N on a one-column row; both servers leave it out)
        return "null" if fmt in ("hayson", "json3") else ""
    grid = oh.Grid(cols=[oh.Col("v")], rows=[{"v": v}] if v is not None else [{}])
    return grid_cell(encode(grid, fmt), fmt)


def grid_cell(text: str, fmt: str) -> str:
    if fmt == "zinc":
        lines = text.split("\n")
        return "\n".join(lines[2:]).rstrip("\n")  # more than one line only for a nested grid
    if fmt in ("hayson", "json3"):
        doc = json.loads(text)
        rows = doc.get("rows") or [{}]
        return json.dumps(rows[0].get("v"), ensure_ascii=False, sort_keys=True)
    if fmt == "trio":
        body = text.strip("\n")
        if body.startswith("v:"):
            return body[2:]
        if body == "v" or body.startswith("v\n"):  # a marker is a bare name in trio
            return "M"
        return body  # empty record / missing tag
    raise ValueError(fmt)


# --------------------------------------------------------------- Baler, in process


class OxiStore:
    """RemoteStore's read and write paths against pyoxigraph in memory: the
    same SPARQL text (add_many's INSERT DATA, iter_tsv's TSV decode) that
    production sends to `oxigraph serve`, with no HTTP."""

    def __new__(cls):
        import pyoxigraph as ox

        from baler.remote_store import RemoteStore

        class _Oxi(RemoteStore):
            def __init__(self):
                self.base_url = "mem:"
                self.ox = ox.Store()

            def _update(self, sparql):
                self.ox.update(sparql)

            def select(self, sparql):
                out = self.ox.query(sparql).serialize(format=ox.QueryResultsFormat.JSON)
                return json.loads(out)["results"]["bindings"]

            def iter_tsv(self, sparql):
                text = self.ox.query(sparql).serialize(format=ox.QueryResultsFormat.TSV).decode("utf-8")
                for line in text.split("\n")[1:]:
                    if line:
                        yield line.split("\t")

        return _Oxi()


class FakeHistory:
    """point_history in memory, keeping timeseries' column split:
    (value float, value_text, value_bool) in, the same precedence out."""

    def __init__(self):
        self.rows: dict[str, list] = {}

    def execute(self, sql, params=None):
        raise AssertionError(sql)

    def connection(self):
        from contextlib import nullcontext
        return nullcontext(self)

    def write_many(self, conn, rows):
        from baler.timeseries import _row_to_value, _value_columns
        for uri, val, ts, *_ in rows:
            stored = _row_to_value(_value_columns(val))
            self.rows.setdefault(uri, [])
            self.rows[uri] = [r for r in self.rows[uri] if r[0] != ts] + [(ts, stored)]
            self.rows[uri].sort(key=lambda r: r[0])
        return len(rows)

    def latest(self, conn, uris):
        return {u: self.rows[u][-1] for u in uris if self.rows.get(u)}

    def first(self, conn, uris):
        return {u: self.rows[u][0][0] for u in uris if self.rows.get(u)}

    def labels(self, conn, uris):
        return {}

    def range_many(self, conn, uris, start, end, limit):
        return {u: ([r for r in self.rows.get(u, []) if start <= r[0] < end], False) for u in uris}


class BalerHarness:
    """A Baler Haystack API over one store, with history faked as above.
    Patches haystack_api's module-level history hooks for its lifetime
    (call close())."""

    def __init__(self, store_kind: str = "oxigraph"):
        from baler import haystack_api as ha
        from baler.store import Store

        self.ha = ha
        self.store = OxiStore() if store_kind == "oxigraph" else Store()
        self.his = FakeHistory()
        self._saved = [(ha, "read_latest_many"), (ha, "read_first_ts_many"),
                       (ha.timeseries, "read_point_labels"), (ha.timeseries, "read_range_many"),
                       (ha.timeseries, "write_point_values")]
        self._saved = [(m, n, getattr(m, n)) for m, n in self._saved]
        ha.read_latest_many = self.his.latest
        ha.read_first_ts_many = self.his.first
        ha.timeseries.read_point_labels = self.his.labels
        ha.timeseries.read_range_many = self.his.range_many
        ha.timeseries.write_point_values = self.his.write_many
        self.backend = ha.Backend(self.store, self.his)

    def close(self):
        for m, n, f in self._saved:
            setattr(m, n, f)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def import_rec(self, rec: dict, source: str = "tm") -> None:
        from baler import haystack_import as hi
        hi.import_records(self.store, [rec], source)

    def read(self, flt: str) -> list[dict]:
        g = self.ha.dispatch(self.backend, "read", oh.Grid.from_rows([{"filter": flt}]))
        return g.rows

    def encode(self, grid: oh.Grid, fmt: str) -> str:
        return self.ha.encode_grid(grid, fmt)


def record_for(case: str, v, kind: str = "equip", extra: dict | None = None) -> dict:
    rec = {"id": oh.Ref(f"tm-{case}"), "dis": f"tm {case}", "typeMatrix": oh.MARKER, "tmCase": case,
           kind: oh.MARKER, **(extra or {})}
    if v is not None:
        rec["v"] = v
    return rec


def decode_value(zinc_cell: str):
    """A value from its zinc cell text (as Haxall wrote it). Empty = null."""
    if zinc_cell == "":
        return None
    return oh.decode_grid(f'ver:"3.0"\nv\n{zinc_cell}\n', "zinc").rows[0].get("v")


def baler_cells(h: BalerHarness, case: str, v) -> dict:
    """Import a record holding `v`, read it back through `read`, and encode
    its `v` in every Baler format. {fmt: cell} or {"error": ...}."""
    try:
        h.import_rec(record_for(case, v))
        rows = h.read(f'tmCase == "{case}"')
        if len(rows) != 1:
            return {"error": f"read returned {len(rows)} rows"}
        got = rows[0].get("v")
        return {fmt: cell(got, fmt, h.encode) for fmt in BALER_FORMATS} | {"_value": got}
    except Exception as exc:  # noqa: BLE001 - recorded, not raised
        return {"error": f"{type(exc).__name__}: {exc}"}


def baler_filter(h: BalerHarness, case: str, zinc_cell: str) -> str:
    try:
        flt = f'tmCase == "{case}" and v' if case in FILTER_SKIP else f'tmCase == "{case}" and v == {filter_literal(zinc_cell)}'
        return "match" if h.read(flt) else "no match"
    except Exception as exc:  # noqa: BLE001
        return f"error: {type(exc).__name__}: {str(exc)[:120]}"


def baler_his(h: BalerHarness, case: str, v, kind: str, unit: str | None) -> dict:
    """hisWrite v to a fresh point, hisRead it back: {fmt: cell} or error."""
    extra = {"his": oh.MARKER, "tz": "New_York", "kind": kind if kind != "-" else "Str"}
    if unit:
        extra["unit"] = unit
    try:
        h.import_rec(record_for(f"his-{case}", None, kind="point", extra=extra), "tmhis")
        rows = h.read(f'tmCase == "his-{case}"')
        ref = rows[0]["id"]
        ts = oh.decode_grid(f'ver:"3.0"\nts\n{HIS_TS}\n', "zinc").rows[0]["ts"]
        g = h.ha.dispatch(h.backend, "hisWrite", oh.Grid(meta={"id": ref}, cols=[oh.Col("ts"), oh.Col("val")],
                                                         rows=[{"ts": ts, "val": v}]))
        if g.is_error:
            return {"error": g.meta.get("dis")}
        g = h.ha.dispatch(h.backend, "hisRead", oh.Grid.from_rows([{"id": ref, "range": "2026-12-01"}]))
        if not g.rows:
            return {"error": "hisRead returned no rows"}
        got = g.rows[0].get("val")
        return {fmt: cell(got, fmt, h.encode) for fmt in FORMATS}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}
