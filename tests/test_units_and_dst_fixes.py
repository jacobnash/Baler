"""Two compose Baler bugs found by the single-node benchmark:

- the autumn DST hour lost samples: write_point_values de-duplicated on aware
  datetimes, and Python compares same-zone datetimes by wall clock (fold is
  ignored), so 01:15 EDT and 01:15 EST were one key;
- units outside the Haystack unit database (ft³/h, _) vanished from hisRead
  and read: openhay's codec drops them without a word.
"""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import openhay as oh

from baler import haystack_api
from baler.single.records import _zinc_cell
from baler.timeseries import _latest_rows

NY = ZoneInfo("America/New_York")


def test_autumn_dst_hour_keeps_both_passes():
    start = datetime(2026, 11, 1, 0, 0, tzinfo=NY)  # 00:00 EDT; clocks fall back at 02:00 EDT
    utc = start.astimezone(timezone.utc)
    stamps = [(utc + timedelta(minutes=15 * k)).astimezone(NY) for k in range(4 * 4)]  # 4 hours of 15-min
    walls = [t.replace(tzinfo=None) for t in stamps]
    assert len(set(walls)) == 12  # the 01:xx wall times happen twice
    rows = [("urn:p", float(k), t) for k, t in enumerate(stamps)]
    latest = _latest_rows(rows)
    assert len(latest) == 16
    assert [r[1] for r in latest.values()] == stamps  # the rows written are the instants given


def test_same_instant_still_collapses_last_wins():
    t = datetime(2026, 11, 1, 5, 15, tzinfo=timezone.utc)
    rows = [("urn:p", 1.0, t), ("urn:p", 2.0, t.astimezone(NY)), ("urn:q", 3.0, t)]
    latest = _latest_rows(rows)
    assert len(latest) == 2 and latest[("urn:p", t)][2] == 2.0


def _his_grid():
    return oh.Grid.from_rows([{"ts": datetime(2026, 6, 15, tzinfo=NY), "val": oh.Number(515.367, "ft³/h")},
                              {"ts": datetime(2026, 6, 15, 0, 15, tzinfo=NY), "val": oh.Number(0.9, "_")}],
                             cols=["ts", "val"])


def test_hayson_keeps_units_outside_the_database():
    doc = json.loads(haystack_api.encode_grid(_his_grid(), "hayson"))
    assert [r["val"]["unit"] for r in doc["rows"]] == ["ft³/h", "_"]


def test_text_rows_keep_units_in_zinc_and_json():
    import numpy as np

    from baler.single.history import his_rows_text

    ts = np.array([1781496000000], dtype=np.int64)
    vals = np.array([515.367])
    assert his_rows_text(ts, vals, "New_York", "America/New_York", "ft³/h", "zinc").endswith(",515.367ft³/h")
    row = json.loads(his_rows_text(ts, vals, "New_York", "America/New_York", "ft³/h", "json"))
    assert row["val"] == {"_kind": "number", "unit": "ft³/h", "val": 515.367}


def test_spliced_hisread_json_keeps_unit():
    import numpy as np

    from baler.single.history import his_rows_text

    ts = np.array([1781496000000], dtype=np.int64)
    vals = np.array([515.367])
    g = oh.Grid(meta={}, cols=[oh.Col("ts"), oh.Col("val")], rows=[])
    g._rows_text = lambda fmt: his_rows_text(ts, vals, "New_York", "America/New_York", "ft³/h", fmt)
    doc = json.loads(haystack_api.encode_grid(g, "hayson"))
    assert doc["rows"][0]["val"]["unit"] == "ft³/h"


def test_zinc_cell_keeps_unit_outside_the_database():
    assert _zinc_cell(json.dumps({"_kind": "number", "unit": "ft³/h", "val": 179.746})) == "179.746ft³/h"
    assert _zinc_cell(json.dumps({"_kind": "number", "unit": "_", "val": 0.887})) == "0.887_"
    assert _zinc_cell(json.dumps({"_kind": "number", "unit": "°F", "val": 72.5})) == "72.5°F"


def test_zinc_keeps_units_outside_the_database():
    text = haystack_api.encode_grid(_his_grid(), "zinc")
    assert ",515.367ft³/h" in text and ",0.9_" in text


def test_known_unit_names_still_come_out_canonical():
    g = oh.Grid.from_rows([{"v": oh.Number(72.5, "fahrenheit")}, {"v": oh.Number(1.0, "ft³/h")}], cols=["v"])
    rows = json.loads(haystack_api.encode_grid(g, "hayson"))["rows"]
    assert rows[0]["v"]["unit"] == "°F" and rows[1]["v"]["unit"] == "ft³/h"
