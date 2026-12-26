"""Every Python example in docs-site/pages/single-node-scripting.mdx runs
against the benchmark dataset's small shape (a week of history), through
the real console (worker process and all), and gives the answer the
Axon beside it would."""

from __future__ import annotations

import json
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
pd = pytest.importorskip("pandas")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "bench"))
import dataset

DOC = ROOT / "docs-site" / "pages" / "single-node-scripting.mdx"


def _examples() -> list[tuple[str, str]]:
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## Axon idioms in Python", 1)[1].split("## Saved functions", 1)[0]
    out = []
    for block in re.split(r"^### ", section, flags=re.MULTILINE)[1:]:
        title = block.splitlines()[0].strip()
        code = re.search(r"```python\n(.*?)```", block, re.DOTALL).group(1)
        out.append((title, code))
    return out


EXAMPLES = _examples()


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    a = App(tmp_path_factory.mktemp("examples"), graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    ts = dataset.timestamps(dataset.YEAR_START, dataset.YEAR_START + timedelta(days=8))
    from datetime import datetime, timezone

    stamps = [datetime.fromtimestamp(int(t), timezone.utc) for t in ts]
    with a.pool.connection() as conn:
        for rec in dataset.point_records(dataset.SMALL):
            vals = dataset.series(rec, ts).tolist()
            hist.write_point_values(conn, [(f"urn:point:haystack/site/{rec['bid']}", v, t)
                                           for t, v in zip(stamps, vals)])
    yield a
    a.close()


def test_there_are_at_least_a_dozen_examples():
    assert len(EXAMPLES) >= 12


CHECKS = {
    "1. Find equipment": lambda r: r["kind"] == "table" and len(r["rows"]) == 4,
    "2. One record": lambda r: r["value"] == "Boston",
    "3. Count points through a ref": lambda r: r["value"] == 2 * 2 * 15,
    "4. Keep a few columns": lambda r: r["columns"] == ["id", "dis", "unit"] and len(r["rows"]) > 10,
    "5. History of one point for a day": lambda r: len(r["rows"]) == 96 and r["chartable"]
    and r["index"][0].startswith("2026-01-02T00:00:00-05:00"),
    "6. Many points over a range": lambda r: len(r["rows"]) == 96 * 7 and len(r["columns"]) == 4,
    "7. Hourly average": lambda r: len(r["rows"]) == 24 and len(r["columns"]) == 4,
    "8. Daily maximum": lambda r: len(r["rows"]) == 7,
    "9. Time above a limit": lambda r: isinstance(r["value"], (int, float)) and 0 <= r["value"] <= 7 * 24,
    "10. Join two points and compute (delta T)": lambda r: "delta T" in r["columns"] and len(r["rows"]) == 96,
    "11. Average per equipment": lambda r: len(r["rows"]) == 4,
    "12. Daily energy from a meter register": lambda r: len(r["rows"]) == 6 and all(v[0] > 0 for v in r["rows"]),
    "13. Fan runtime hours per day": lambda r: len(r["rows"]) == 7 and all(0 <= v[0] <= 24 for v in r["rows"]),
    "14. Write a result back as a history": lambda r: isinstance(r["value"], str) and "derived" in r["value"],
}


@pytest.mark.parametrize("title,code", EXAMPLES, ids=[t for t, _ in EXAMPLES])
def test_example_runs_and_answers(app, title, code):
    res = app.console.run(code, None)
    assert res["ok"], res.get("traceback") or res.get("error")
    assert title in CHECKS, f"add a check for {title!r}"
    assert CHECKS[title](res), json.dumps(res)[:2000]


def test_derived_point_is_a_real_point(app):
    code = dict(EXAMPLES)["14. Write a result back as a history"]
    ref = app.console.run(code, None)["value"]
    rec = app.backend.read_ids([oh.Ref(ref)])[0]
    assert rec["dis"] == "S1 AHU-1 Delta T" and "his" in rec and "derived" in rec
    grid = app.backend.his_read(oh.Ref(ref), "2026-01-02")
    assert len(grid.rows) == 96


# ------------------------------------------------------------------ the console's "From Axon" help

def _axon_examples() -> dict[str, str]:
    text = DOC.read_text(encoding="utf-8")
    section = text.split("## Axon idioms in Python", 1)[1].split("## Saved functions", 1)[0]
    return {b.splitlines()[0].strip(): re.search(r"```axon\n(.*?)```", b, re.DOTALL).group(1).strip()
            for b in re.split(r"^### ", section, flags=re.MULTILINE)[1:]}


AXON = _axon_examples()
# what the converted Axon must answer: the doc's Python where that is the same computation...
SAME_AS_DOC = ["1. Find equipment", "3. Count points through a ref", "4. Keep a few columns",
               "5. History of one point for a day", "6. Many points over a range", "7. Hourly average",
               "8. Daily maximum"]
# ...and the Axon's own meaning where the doc's Python goes further
OWN = {"2. One record": lambda r: r["value"]["geoCity"] == "Boston",
       "11. Average per equipment": lambda r: len(r["rows"]) == 1 and len(r["columns"]) == 4}


@pytest.mark.parametrize("title", SAME_AS_DOC + list(OWN))
def test_converted_axon_gives_the_same_answer(app, title):
    from baler.single.axon_help import to_python

    conv = to_python(AXON[title])
    assert conv["status"] == "converted", conv
    got = app.console.run(conv["python"], None)
    assert got["ok"], got.get("traceback") or got.get("error")
    if title in OWN:
        assert OWN[title](got), json.dumps(got, default=str)[:1500]
        return
    want = app.console.run(dict(EXAMPLES)[title], None)
    for k in ("kind", "value", "columns", "rows", "index"):
        assert got.get(k) == want.get(k), (k, str(got.get(k))[:300], str(want.get(k))[:300])


def test_axon_the_console_cant_do_yet_is_flagged_not_guessed():
    from baler.single.axon_help import to_python

    for title in ("9. Time above a limit", "12. Daily energy from a meter register", "13. Fan runtime hours per day"):
        conv = to_python(AXON[title])
        assert conv["status"] == "partial" and conv["python"].startswith("# AXON: "), conv
    assert to_python("hisJoin(x).hisMap(...)")["status"] == "failed"
