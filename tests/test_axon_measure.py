"""The Axon -> Python measurement (scripts/axon_measure/), and a regression
floor on its numbers.

tests/fixtures/axon_measure_baseline.json records, per input and converter,
the counts and the ids that match / run but mismatch / convert.  The floor
tests fail if a recorded match is lost, a new runs-but-mismatches case
appears, a recorded conversion stops converting, or a count drops.
Regenerate with scripts/axon_measure/baseline.py after converter work.

Inputs: Haxall 4.0.6's test cases (tests/fixtures/haxall_axon_cases.json);
the vendored corpus (tests/fixtures/axon_corpus/); the non-vendored corpus
(fetched by `python -I scripts/axon_measure/corpus.py fetch`, never
committed; skipped when absent); probes of Jacob's most-used functions.

Nothing here depends on today's date: clock-dependent cases are marked and
not scored, and recorded Haxall results for clock-dependent corpus functions
are never reused.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "axon_measure"))

import corpus
import measure
import zincval
from build_haxall_fixture import CLOCK
from priority import score_probes

FIX = ROOT / "tests" / "fixtures"
BASE = json.loads((FIX / "axon_measure_baseline.json").read_text())
CASES = json.loads(measure.FIXTURE.read_text())["cases"]
CONVERTERS = ("axon_convert", "axon_help", "baler_axon")


def floor_violations(now_rows, base) -> list[str]:
    """What got worse between the recorded state and now_rows."""
    out = []
    for conv in CONVERTERS:
        rs = [r for r in now_rows if r["converter"] == conv]
        b = base[conv]
        matches = {r["id"] for r in rs if r.get("matches")}
        mism = {r["id"] for r in rs if r.get("mismatch")}
        conv_ids = {r["id"] for r in rs if r.get("converts")}
        out += [f"{conv}: lost match {i}" for i in sorted(set(b["match_ids"]) - matches)]
        out += [f"{conv}: new runs-but-mismatches {i}" for i in sorted(mism - set(b["mismatch_ids"]))]
        out += [f"{conv}: no longer converts {i}" for i in sorted(set(b["convert_ids"]) - conv_ids)]
        for k in ("converts", "clean", "runs", "matches"):
            n = sum(bool(r.get(k)) for r in rs)
            if n < b[k]:
                out.append(f"{conv}.{k}: {n} < {b[k]}")
    return out


# --- the floors --------------------------------------------------------------


def test_haxall_cases_do_not_regress():
    rows = measure.measure_haxall(CASES)["rows"]
    assert not floor_violations(rows, BASE["haxall_cases"])
    # baler.axon: "runs but mismatches" is its own number, and it is zero - each such case would be listed here
    assert [r["id"] for r in rows if r["converter"] == "baler_axon" and r["mismatch"]] == []


def _live_mismatches(rows) -> list[str]:
    return [r["id"] for r in rows if r["converter"] == "baler_axon" and r.get("mismatch")]


def test_baler_axon_has_no_recorded_mismatches():
    for part in ("haxall_cases", "corpus_vendored", "corpus_all", "priority_probe_results"):
        assert BASE[part]["baler_axon"]["mismatch_ids"] == [], part
        assert BASE[part]["baler_axon"]["runs_but_mismatches"] == 0, part


def test_baler_axon_has_no_live_mismatches():
    """Not the recorded numbers: baler_axon run now, against Haxall 4.0.6's recorded results (the
    fixture's expectations and the baseline's cached corpus results), with the strict comparison.
    A value where Haxall raises counts as a mismatch."""
    assert _live_mismatches(measure.measure_haxall(CASES)["rows"]) == []
    co = measure.measure_corpus(corpus.FETCH_DIR if all(corpus.source_root(c) for c in corpus.SOURCES)
                                else Path("/nonexistent"))
    measure.compare_corpus_with_haxall(co["rows"], co["functions"], None, BASE["corpus_haxall_results"])
    assert _live_mismatches(co["rows"]) == []
    assert _live_mismatches(score_probes(BASE["priority_probes"])) == []


def test_a_value_where_haxall_raises_is_a_corpus_mismatch():
    f = {"id": "s|f|g", "source": "s", "name": "g", "src": "() => 1", "file": "f", "nparams": 0}
    row = {"id": "s|f|g", "source": "s", "name": "g", "converter": "baler_axon", "converts": True, "runs": True,
           "matches": False, "mismatch": False, "value": {"zinc": "1"}}
    key = next(iter(measure.corpus_haxall_exprs([row], [f])))
    expr = measure.corpus_haxall_exprs([row], [f])[key]
    cached = {key: {"ok": False, "err": "axon::EvalErr: boom", "expr_sha256": measure.expr_hash(expr)}}
    measure.compare_corpus_with_haxall([row], [f], None, cached)
    assert row["mismatch"] and not row["matches"]


def test_baler_axon_compare_is_strict():
    """baler_axon results are compared as zinc: unit symbol, tz name, column order, dict tag order
    and kind all count."""
    import zincval
    num = zincval.read_zinc
    # one unit to Number.equals, but Axon code sees the symbol ("" + 10:30:15.hour is "10hr")
    assert zincval.compare_strict(num("3hr"), num("3h")) == "wrong unit"
    assert zincval.compare_strict(num("{a:1, b:2}"), num("{b:2, a:1}")) == "wrong tag order"
    assert zincval.compare_strict(num("{a:1, b:2}"), num("{a:1, b:2}")) is None
    assert zincval.compare_strict(num("3hr"), num("3min")) == "wrong unit"
    assert zincval.compare_strict(num("3"), num("3m")) == "wrong unit"
    assert zincval.compare_strict(num("2024-01-01T00:00:00Z UTC"), num("2024-01-01T00:00:00Z")) is None
    assert zincval.compare_strict(num("2024-01-01T00:00:00-05:00 New_York"),
                                  num("2024-01-01T05:00:00Z")) == "wrong value"
    assert zincval.compare_strict(num('ver:"3.0"\na,b\n1,2\n'), num('ver:"3.0"\nb,a\n2,1\n')) \
        == "wrong grid columns"
    assert zincval.compare_strict(num("M"), num("NA")) == "type: expected marker, got na"
    assert zincval.compare_strict(num('ObjRange("2..3")'), num('ObjRange("2..4")')) == "wrong value"
    # only an error of Axon's own type reproduces an expected error
    assert measure.err_matches("UnitErr#", "UnitErr: x", strict=True)
    assert not measure.err_matches("CastErr#", "TypeError: x", strict=True)
    assert measure.err_matches(None, "EvalErr: Invalid number of args 1, expected 2", strict=True)
    assert not measure.err_matches(None, "ArgErr: x", strict=True)


def test_vendored_corpus_does_not_regress():
    for cfg in corpus.SOURCES:
        if cfg["cls"] == "vendor":
            d = corpus.VENDOR_DIR / cfg["key"]
            assert (d / cfg["licence"]).exists() and (d / "SOURCE.txt").exists(), cfg["key"]
    co = measure.measure_corpus(Path("/nonexistent"))
    measure.compare_corpus_with_haxall(co["rows"], co["functions"], None, BASE["corpus_haxall_results"])
    assert not floor_violations(co["rows"], BASE["corpus_vendored"])


def test_fetched_corpus_does_not_regress():
    if any(corpus.source_root(c) is None for c in corpus.SOURCES):
        pytest.skip("non-vendored corpus not fetched (python -I scripts/axon_measure/corpus.py fetch)")
    co = measure.measure_corpus(corpus.FETCH_DIR)
    measure.compare_corpus_with_haxall(co["rows"], co["functions"], None, BASE["corpus_haxall_results"])
    assert not floor_violations(co["rows"], BASE["corpus_all"])


def test_priority_probes_do_not_regress():
    rows = score_probes(BASE["priority_probes"])
    assert not floor_violations(rows, BASE["priority_probe_results"])


def test_floor_can_fail():
    """Each floor fails on a lost match, a new mismatch, a lost conversion -
    even where the recorded count is 0."""
    base = {c: {"match_ids": ["a"], "mismatch_ids": [], "convert_ids": ["a", "b"], "converts": 2, "clean": 0,
                "runs": 1, "matches": 1} for c in CONVERTERS}
    ok = [{"id": "a", "converter": c, "converts": True, "runs": True, "matches": True} for c in CONVERTERS] + \
         [{"id": "b", "converter": c, "converts": True} for c in CONVERTERS]
    assert floor_violations(ok, base) == []
    worse = [dict(r, matches=False, mismatch=True) if r["id"] == "a" else r for r in ok]
    v = floor_violations(worse, base)
    assert any("lost match a" in x for x in v) and any("new runs-but-mismatches a" in x for x in v)
    lost = [dict(r, converts=False) if r["id"] == "b" else r for r in ok]
    assert any("no longer converts b" in x for x in floor_violations(lost, base))


# --- stage-0 fixes, each with the failure it guards against ----------------------


def test_expected_error_needs_the_right_kind_of_error():
    # incomplete conversions are never "Axon raised an error"
    for err in ("NameError: name 'x' is not defined", "SyntaxError: bad", "NotImplementedError: AXON: f()",
                "Refused: dunder"):
        assert not measure.err_matches("null", err)
        assert not measure.err_matches("UnitErr#", err)
    assert measure.err_matches("null", "TypeError: f() missing 1 required positional argument")
    assert measure.err_matches("UnitErr#", "UnitErr: m + ft")
    assert not measure.err_matches("UnitErr#", "ValueError: x")


def test_untyped_expected_error_is_only_an_arity_error():
    # EvalTest:655/656 expect Haxall's untyped EvalErr for a wrong argument count;
    # an unrelated TypeError must not match them
    assert measure.err_matches("null", "TypeError: <lambda>() takes 1 positional argument but 2 were given")
    assert not measure.err_matches("null", "TypeError: unsupported operand type(s) for +: 'int' and 'str'")
    assert not measure.err_matches("null", "TypeError: 'NoneType' object is not subscriptable")


def test_expected_error_match_counts_as_runs_and_unmapped_is_not_a_match():
    base = dict(CASES[0], mode="err", expected_source="error", expected_zinc=None, interpolated=False,
                duplicate_of=None)
    rows = measure.measure_haxall([dict(base, id="t1", axon="readById(@nope)", expected_fantom="UnknownRecErr#")])
    for r in rows["rows"]:
        assert not r["matches"]  # an unmapped call (NameError / stub) is not an UnknownRecErr
    rows = measure.measure_haxall([dict(base, id="t2", axon="((x, y) => [x,y])(3)", expected_fantom="null")])
    for r in rows["rows"]:
        assert not r["matches"] or r["runs"]


def test_clock_dependent_cases_are_marked_and_not_scored():
    clock = [c for c in CASES if CLOCK.search(c["axon"])]
    assert len(clock) >= 40
    assert all(c["clock_dependent"] for c in clock)
    assert all(c["expected_source"] in ("clock", "error") or c["interpolated"] for c in clock)
    rows = measure.measure_haxall([c for c in clock if not c["interpolated"]][:10])["rows"]
    assert not any(r["matches"] or r.get("mismatch") for r in rows if r["clock"])


def test_python_runs_in_utc_like_haxall():
    code = '(pd.Timestamp.now().tz_localize("UTC") - pd.Timestamp.now(tz="UTC")).total_seconds()'
    r = measure.run_jobs([{"id": "tz", "code": code, "mode": "console"}])["tz"]
    assert r["ok"] and abs(r["value"]["v"]) < 5


def test_locale_cases_take_the_tests_setup_not_haxalls_default():
    by = {c["id"]: c for c in CASES}
    for cid in ("CoreLibTest:303", "CoreLibTest:304", "CoreLibTest:307"):  # en-UK: metric
        assert by[cid]["locale"] == "en-UK"
        assert by[cid]["expected_source"] == "fantom-literal" and by[cid]["expected_zinc"] == "T"
    nn = [c for c in CASES if c["locale"] == "nn"]
    assert nn and all(c["expected_source"] != "haxall-eval" for c in nn)
    # baler_axon runs each case in its own locale: en-UK's isMetric fallback is refused, en-US's runs
    rows = {r["id"]: r for r in measure.measure_haxall([by[i] for i in ("CoreLibTest:303", "CoreLibTest:322")])["rows"]
            if r["converter"] == "baler_axon"}
    assert not rows["CoreLibTest:303"]["runs"] and rows["CoreLibTest:303"]["cause"] == "run: Unsupported"
    assert rows["CoreLibTest:322"]["matches"]


def test_duplicates_are_scored_once():
    scored = measure.scored_cases(CASES)
    keys = [(c["axon"], c["mode"], c["expected_zinc"], c["expected_fantom"], c["locale"], c["context"]) for c in scored]
    assert len(keys) == len(set(keys))
    assert len(scored) == BASE["haxall_cases"]["axon_convert"]["count"]


def test_corpus_datetime_functions_get_datetimes():
    args = measure.CORPUS_ARGS["maxDatetime"]
    assert all(t["t"] == "datetime" for t, _ in args)
    exp = zincval.read_zinc("2024-03-01T17:45:00Z UTC")
    assert zincval.compare(exp, {"t": "datetime", "v": "2024-03-01T17:45:00+00:00"}) is None
    assert zincval.compare(exp, {"t": "datetime", "v": "2024-03-01T08:30:00+00:00"}) == "wrong value"
    assert zincval.compare(exp, {"t": "num", "v": 72.0}) is not None


def test_recorded_clock_results_are_never_reused():
    rows = [{"id": "x", "runs": True, "matches": False, "value": {"t": "date", "v": "2026-12-23"}}]
    funcs = [{"id": "x", "name": "tomorrow", "src": "() => today() + 1day", "nparams": 0}]
    exprs = measure.corpus_haxall_exprs(rows, funcs)
    cached = {"x": {"ok": True, "zinc": "2026-12-23", "expr_sha256": measure.expr_hash(exprs["x"])}}
    measure.compare_corpus_with_haxall(rows, funcs, None, cached)
    assert not rows[0]["matches"] and rows[0].get("clock")


def test_baseline_never_stores_corpus_code():
    # only a hash of each corpus call: regenerating the baseline cannot commit
    # code from a fetch-only (GPL / unlicensed) source
    base = json.loads((measure.REPO / "tests" / "fixtures" / "axon_measure_baseline.json").read_text())
    for r in base["corpus_haxall_results"].values():
        assert "expr" not in r and len(r["expr_sha256"]) == 64
    rows = [{"id": "x", "runs": True, "matches": False, "value": {"t": "num", "v": 2.0, "u": None}}]
    funcs = [{"id": "x", "name": "two", "src": "() => 2", "nparams": 0}]
    exprs = measure.corpus_haxall_exprs(rows, funcs)
    got = measure.compare_corpus_with_haxall(
        rows, funcs, None, {"x": {"ok": True, "zinc": "2", "expr_sha256": measure.expr_hash(exprs["x"])}})
    assert rows[0]["matches"] and "expr" not in got["x"]


def test_duplicates_need_same_test_method_and_expected_text():
    cases = json.loads(measure.FIXTURE.read_text())["cases"]
    by_id = {c["id"]: c for c in cases}
    for c in cases:
        if c.get("duplicate_of"):
            o = by_id[c["duplicate_of"]]
            assert (o["context"], o["expected_fantom"], o["axon"]) == (c["context"], c["expected_fantom"], c["axon"])
    # same expression and Haxall value, but the test expected another value there (task state)
    assert by_id["TaskTest:280"]["duplicate_of"] is None


def test_start_of_week_is_locale_not_clock():
    cases = {c["id"]: c for c in json.loads(measure.FIXTURE.read_text())["cases"]}
    assert not cases["CoreLibTest:606"]["clock_dependent"]
    assert cases["CoreLibTest:606"]["expected_zinc"] == "1day"  # the test's own value, locale "nn"
    assert cases["CoreLibTest:600"]["clock_dependent"]  # numDaysInMonth() with no argument: this month


def test_runner_refuses_dunder_access_and_runs_in_a_temp_dir():
    jobs = [{"id": "d", "code": "().__class__.__mro__", "mode": "console"},
            {"id": "cwd", "code": "pd.io.common.os.getcwd()", "mode": "console"},
            {"id": "loop", "code": "def f():\n    while True: pass\nf()", "mode": "console"}]
    r = measure.run_jobs(jobs)
    assert r["d"]["err"].startswith("Refused")
    assert r["cwd"]["ok"] and "axon-pyrun-" in r["cwd"]["value"]["v"]
    assert not r["loop"]["ok"]


def test_haxall_fixture_provenance():
    d = json.loads(measure.FIXTURE.read_text())
    assert d["meta"]["haxall_version"] == "4.0.6"
    assert d["meta"]["haxall_commit"] == "0348eb71e25c8a2340a3f53d971d2cfb503bfe2d"
    assert len(d["cases"]) == 1282
    assert (FIX / "HAXALL_LICENSE").exists()
    notice = (FIX / "NOTICE").read_text()
    for f in {c["file"] for c in d["cases"]}:
        assert f in notice, f
    assert "Copyright" in notice


def test_mark_duplicates_key():
    from build_haxall_fixture import mark_duplicates

    base = {"axon": "f()", "mode": "eq", "expected_zinc": "1", "expected_fantom": "n(1)", "locale": None,
            "context": "A.fan#testA"}
    cases = [dict(base, id="a"), dict(base, id="b"), dict(base, id="c", expected_fantom="n(2)"),
             dict(base, id="d", context="A.fan#testB"), dict(base, id="e", locale="nn")]
    mark_duplicates(cases)
    assert [c["duplicate_of"] for c in cases] == [None, "a", None, None, None]


def test_live_corpus_results_store_only_a_hash(monkeypatch):
    monkeypatch.setattr(measure, "haxall_eval", lambda todo, work: {k: {"ok": True, "zinc": "2"} for k in todo})
    rows = [{"id": "x", "runs": True, "matches": False, "value": {"t": "num", "v": 2.0, "u": None}}]
    funcs = [{"id": "x", "name": "two", "src": "() => 2", "nparams": 0}]
    got = measure.compare_corpus_with_haxall(rows, funcs, Path("/nonexistent-work"))
    assert rows[0]["matches"] and set(got["x"]) == {"ok", "zinc", "expr_sha256"}


def test_an_escaped_python_error_is_a_failure():
    """A Python error escaping generated code (NameError, TypeError, ...) is a defect: pyrun marks it
    `escaped`, an Axon error or a refusal is not."""
    jobs = [{"id": "n", "mode": "axon", "code": "def axon_fn():\n    return undefined_name\n"},
            {"id": "u", "mode": "axon", "code": "def axon_fn():\n    raise op.Unsupported('x')\n"},
            {"id": "e", "mode": "axon", "code": "def axon_fn():\n    raise op.EvalErr('x')\n"}]
    from baler.axon.compiler import HEADER
    for j in jobs:
        j["code"] = HEADER + "\n" + j["code"]
    ran = measure.run_jobs(jobs)
    assert ran["n"].get("escaped") and not ran["u"].get("escaped") and not ran["e"].get("escaped")


def test_pyrun_uses_this_worktree():
    """pyrun imports this worktree's baler.axon (the venv's editable install points at another
    checkout): op.return_in_operand exists only here."""
    from baler.axon.compiler import HEADER
    ran = measure.run_jobs([{"id": "w", "mode": "axon", "code": HEADER + "\ndef axon_fn():\n"
                                                                     "    return op.return_in_operand(1).msg\n"}])
    assert ran["w"] == {"id": "w", "ok": True, "value": {"zinc": '"axon::ReturnErr"'}}


def test_probe_matches_are_reported_by_source():
    """Hand-worked expectations (SkySpark-only functions, inferred) are counted apart from
    Haxall-checked ones."""
    import json
    b = json.loads((measure.REPO / "tests" / "fixtures" / "axon_measure_baseline.json").read_text())
    src = b["priority_probe_sources"]
    assert set(src) <= {"haxall-4.0.6", "hand-worked", "none"}
    assert sum(v["baler_axon_matches"] for v in src.values()) == b["priority_probe_results"]["baler_axon"]["matches"]
    hand = {p["axon"] for p in b["priority_probes"] if p["expected_from"] == "hand-worked"}
    assert any("hisRollup" in a for a in hand)  # hisRollup's semantics are inferred: never Haxall-checked


# --- licence: nothing from Haxall's "All Rights Reserved" files ------------------------------------

# Haxall 4.0.6 / main files whose header says "All Rights Reserved" with no licence notice.  Listed
# here (in tests/, outside the scanned directories) only so the scan below can look for them; the
# extraction scripts find such files from their headers (licence.py), not from this list.
ARR_FILES = [
    "src/core/xeto/genjava.fan",
    "src/ext/hxPoint/fan/PointRecSet.fan",
    "src/test/testXeto/fan/ChoiceTest.fan",
    "src/test/testXeto/fan/ExportTest.fan",
    "src/test/testXeto/fan/JsonTest.fan",
    "src/test/testXeto/fan/PrinterTest.fan",
    "src/test/testXeto/fan/UtilTest.fan",
    "src/test/testXeto/fan/TemplateTest.fan",
    "src/xeto/hx.energystar/funcs.xeto",
    "src/xeto/hx.energystar/lib.xeto",
    "src/xeto/hx.energystar/mixins.xeto",
    "src/xeto/hx.energystar/pi.xeto",
]
SCANNED = [ROOT / "src" / "baler" / "axon", ROOT / "tests" / "fixtures", ROOT / "scripts" / "axon_measure"]
HAXALL_SRC = Path(__import__("os").environ.get("HAXALL_SRC", "/mnt/data/single-node/axon-corpus/haxall-4.0.6"))


def _scanned_texts():
    for d in SCANNED:
        for p in sorted(d.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                yield p, p.read_text(encoding="utf-8", errors="replace")


def _arr_name_patterns(arr_files):
    import re
    pats = []
    for rel in arr_files:
        parent, name = rel.split("/")[-2:]
        stem = name.rsplit(".", 1)[0]
        if name.endswith(".xeto"):  # hx.energystar/funcs.xeto, "hx.energystar funcs.xeto"
            pats.append(re.compile(re.escape(parent) + r"[/ ]+" + re.escape(stem) + r"(\.xeto)?\b"))
        else:
            pats.append(re.compile(r"(?<![\w.])" + re.escape(name)))
            if not stem.endswith("Test"):  # PointRecSet, genjava: names no open file uses
                pats.append(re.compile(r"\b" + re.escape(stem) + r"\b"))
    return pats


def _haxall_arr_files():
    import licence
    if not HAXALL_SRC.is_dir():
        return []
    return [str(p.relative_to(HAXALL_SRC)) for p in sorted((HAXALL_SRC / "src").rglob("*"))
            if p.is_file() and p.suffix in (".fan", ".xeto") and licence.is_arr(p)]


def test_no_scanned_file_names_an_all_rights_reserved_file():
    files = sorted(set(ARR_FILES) | set(_haxall_arr_files()))
    pats = _arr_name_patterns(files)
    hits = [(str(p.relative_to(ROOT)), m.group(0)) for p, text in _scanned_texts() for pat in pats
            for m in [pat.search(text)] if m]
    assert hits == []


KEY = 24


def _norm_lines(text):
    """Each line without its comment marker and without whitespace, if KEY characters or longer."""
    import re
    out = set()
    for line in text.splitlines():
        t = re.sub(r"\s+", "", re.sub(r"^\s*(\*\*|//|\*)", "", line))
        if len(t) >= KEY:
            out.add(t)
    return out


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for k, x in v.items():
            yield k
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def test_no_scanned_file_quotes_an_all_rights_reserved_file():
    """No line of an All Rights Reserved file (KEY characters or longer, whitespace and comment markers
    ignored) that no open Haxall file also has may occur in Baler's Axon sources, fixtures or
    measurement scripts; JSON fixtures are also read string by string."""
    import re

    import licence
    if not HAXALL_SRC.is_dir():
        pytest.skip(f"{HAXALL_SRC} not present")
    arr, afl = set(), set()
    for p in sorted((HAXALL_SRC / "src").rglob("*")):
        if p.is_file() and p.suffix in (".fan", ".xeto", ".trio", ".axon", ".md", ".fandoc", ".props", ".java"):
            (arr if licence.is_arr(p) else afl).update(_norm_lines(p.read_text(encoding="utf-8", errors="replace")))
    arr -= afl
    assert arr
    keys = {}
    for t in arr:
        keys.setdefault(t[:KEY], []).append(t)
    hits = []
    for p, text in _scanned_texts():
        texts = [text]
        if p.suffix == ".json":
            try:
                texts += list(_strings(json.loads(text)))
            except ValueError:
                pass
        for t in texts:
            flat = re.sub(r"\s+", "", t)
            found = {full for i in range(len(flat) - KEY + 1) for full in keys.get(flat[i:i + KEY], ())
                     if flat.startswith(full, i)}
            if found:
                hits.append((str(p.relative_to(ROOT)), len(found)))
    assert hits == []


def test_extractors_skip_and_refuse_all_rights_reserved_files(tmp_path):
    import extract_haxall_cases
    import haxall_sigs
    import licence
    head = "//\n// Copyright (c) 2022, Example\n// All Rights Reserved\n//\n"
    d = tmp_path / "src" / "test" / "testAxon" / "fan"
    d.mkdir(parents=True)
    body = 'class T : Test {\n  @Axon static Obj? f(Str a) { a }\n  Void t() { verifyEval("1 + 2", n(3)) }\n}\n'
    (d / "Closed.fan").write_text(head + body)
    (d / "Open.fan").write_text("//\n// Licensed under the Academic Free License version 3.0\n//\n"
                                + body.replace("f(Str", "g(Str"))
    skipped = []
    assert haxall_sigs.extract(tmp_path, skipped) == {"g": ["Str"]}
    assert skipped == [d / "Closed.fan"]
    arr = []
    cases, _ = extract_haxall_cases.extract(tmp_path, arr)
    assert {c["file"] for c in cases} == {"src/test/testAxon/fan/Open.fan"} and arr == [d / "Closed.fan"]
    with pytest.raises(licence.ArrSource):
        haxall_sigs.extract(d / "Closed.fan")
    with pytest.raises(licence.ArrSource):
        extract_haxall_cases.extract(d / "Closed.fan")


def test_no_extracted_signature_case_or_function_comes_from_an_all_rights_reserved_file():
    import haxall_sigs
    import licence
    arr = set(ARR_FILES) | set(_haxall_arr_files())
    cases = json.loads((FIX / "haxall_axon_cases.json").read_text())["cases"]
    funcs = json.loads((FIX / "haxall_4.0.6_functions.json").read_text())["functions"]
    used = {c["file"] for c in cases} | {f["file"] for f in funcs if f["file"]}
    assert used and not (used & arr)
    sigs = json.loads((ROOT / "src" / "baler" / "axon" / "haxall_sigs.json").read_text())
    if HAXALL_SRC.is_dir():
        assert not [f for f in used if (HAXALL_SRC / f).exists() and licence.is_arr(HAXALL_SRC / f)]
        assert haxall_sigs.extract(HAXALL_SRC) == sigs  # the extraction skips those files


def test_same_error_needs_the_same_message_where_baler_reproduces_it():
    # third review: read(fooBar) and func("x") matched Haxall by error type alone
    assert measure.err_message_differs("haystack::UnknownRecErr: fooBar", "UnknownRecErr: <class 'Has'>")
    assert not measure.err_message_differs("haystack::UnknownRecErr: fooBar [eval:2]", "UnknownRecErr: fooBar")
    assert measure.err_message_differs("axon::EvalErr: Unknown symbol 'f'", "EvalErr: Unknown func: f")
    assert not measure.err_message_differs("axon::EvalErr: Unknown symbol 'f'", "EvalErr: Unknown symbol 'f'")
    # other errors are still compared by type only
    assert not measure.err_message_differs("sys::ParseErr: Invalid Int", "ParseErr: something else")
