"""r3: a one-frame 12h copy that runs out of memory: failed, never clean; other calcs unaffected."""
from __future__ import annotations

from datetime import timedelta

import pytest

pytest.importorskip("openhay")
import test_single_calcs_chunks as C
from test_single_calcs_chunks import END, _calc, uri

from baler.single import (
    alarms,
    calc_engine,
    calcs,
    faults,
    findings_morning,
    rule_packs,
)

# Out of memory for certain, not by the machine's luck: a frame spanning two days or more (the three-day catch-up
# below, judged as one frame; the first pass's frames span under two) asks for 8 GB at once, far past the worker's cap
# (RLIMIT_DATA at BALER_SCRIPT_MEM_MB, 1024 MB; the parent's RSS watchdog behind it). The real worker meets a real
# MemoryError and the engine takes it from there: its words, the halved batches, the suspect retry, the switch-off.
# (The rolling 12 h count alone ran out of memory on some machines and not others: CI, one maths thread, did not.)
CODE = "w = raw.rolling('12h')\nif len(raw) and (raw.index[-1] - raw.index[0]).days >= 2:\n    bytearray(8 << 30)\nw.count().gt(600)"

def test_oom_one_frame_reads_failed(tmp_path):
    app = C.build(tmp_path, 64)
    try:
        M = timedelta(minutes=1)
        t0 = END - timedelta(days=1)
        for i in range(64):
            C.write(app, uri(i), [(t0 + k * M + timedelta(seconds=i % 50), C.noisy(k, i)) for k in range(1440)])
        big = _calc(app, "sensor_flat", expr=CODE, lookback_min=360)
        other = _calc(app, "sensor_temp_range")
        assert not rule_packs.each({"pack_rule": "sensor_flat", "code": CODE, "lookback_min": 360})
        r0 = calc_engine.tick(app, C.ms(0))
        print("pass0", [(r.get("id"), r["error"]) for r in r0])
        def words():
            js = {(j["rule_id"], j["point_uri"]): (j["judged"], j["reason"]) for j in alarms.judgement(app)}
            return js
        print("judgement rows after pass0:", sum(1 for k in words() if k[0] == f"calc:{big}"))
        # three more days, after END, then one pass that judges them all in one frame
        for i in range(64):
            C.write(app, uri(i), [(END + k * M + timedelta(seconds=i % 50), C.noisy(k, i)) for k in range(3 * 1440)])
        at = int((END + timedelta(days=3)).timestamp() * 1000) + 120_000
        rs = calc_engine.tick(app, at)
        for r in rs:
            print("pass1", r.get("id"), (r["error"] or "")[:160])
        gb, go = calcs.get(app, big), calcs.get(app, other)
        print("big health", gb["enabled"], gb["health"]["state"], (gb["health"].get("says") or "")[:150])
        assert not gb["enabled"] and "memory" in (gb["health"].get("says") or ""), gb["health"]  # (CODE: certain)
        print("other health", go["enabled"], go["health"]["state"], go.get("last_run_at"))
        js = words()
        mine = {k[1]: v for k, v in js.items() if k[0] == f"calc:{big}"}
        print("big judgement rows", len(mine), "judged=1:", sum(1 for v in mine.values() if v[0]))
        from baler.single import calc_unchecked
        print("unchecked", len(calc_unchecked.unchecked_targets(app, big)))
        eqs = {e["equip"]: (e["state"], e["says"][:200]) for e in faults.judgement(app, [])["equips"]}
        print("equips", list(eqs.items())[:3])
        nj = findings_morning._calc_not_judged(app, "urn:site:haystack:site:s0", (END + timedelta(days=3)).timestamp())
        print("morning not judged s0:", nj[:3])
    finally:
        app.close()


# ---------------------------------------------------------------- the #403 merge condition (brief_403_integrate)
# The probe above, with its outcome asserted: a calc that ends "switched off after failing" (out of memory as one
# frame) while another calc judges the same units fine. Each unit the failed calc covers reads failed or not
# judged (unit_health switched_off_after_failure or rule_failed) in faults.judgement and in the morning view,
# never clean or healthy.

FAILED_CODES = {"switched_off_after_failure", "rule_failed"}
ADMIN = {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}


def test_a_unit_whose_calc_was_switched_off_after_failing_never_reads_clean(tmp_path):
    app = C.build(tmp_path, 64)
    try:
        M = timedelta(minutes=1)
        t0 = END - timedelta(days=1)
        for i in range(64):
            C.write(app, uri(i), [(t0 + k * M + timedelta(seconds=i % 50), C.noisy(k, i)) for k in range(1440)])
        big = _calc(app, "sensor_flat", expr=CODE, lookback_min=360)
        other = _calc(app, "sensor_temp_range")
        calc_engine.tick(app, C.ms(0))
        for i in range(64):
            C.write(app, uri(i), [(END + k * M + timedelta(seconds=i % 50), C.noisy(k, i)) for k in range(3 * 1440)])
        at = int((END + timedelta(days=3)).timestamp() * 1000) + 120_000
        calc_engine.tick(app, at)
        gb, go = calcs.get(app, big), calcs.get(app, other)
        # the scenario: the big calc switched off after failing, out of memory; the other judges the same units
        assert not gb["enabled"] and gb["health"]["state"] == "failed" and "memory" in (gb["health"].get("says") or ""), gb["health"]
        assert go["enabled"] and go["health"]["state"] == "ok", go["health"]
        from baler.single import findings as fx

        pm = fx._point_map(app)  # {point uri: (equip uri, site uri)}
        where = {pm[uri(i)] for i in range(64)}  # each unit the two calcs cover, with its site
        assert len(where) == 16, where
        units = {e for e, _s in where}

        now = (END + timedelta(days=3)).timestamp() + 120
        # #466: as of the same moment Today is read at below (each unit's state is Today's, its reporting too)
        eqs = {e["equip"]: e for e in faults.judgement(app, [], now=now)["equips"]}
        for u in units:
            e = eqs.get(u)
            assert e is not None, (u, sorted(eqs)[:3])
            assert e["state"] == "not_judged", e
            assert any(x.get("code") in FAILED_CODES for x in e["not_judged"]), e

        for unit, site in sorted(where):
            m = findings_morning.morning(app, ADMIN, site, now, record=False)
            mine = [x for x in m["units"] if x["equip"] == unit]
            assert mine, m["units"]
            for x in mine:
                assert x["state"] == "not_judged", x
                assert {r["code"] for r in x["reasons"]} & FAILED_CODES, x
            # the calc's whole-run record reaches the unit through the morning view's own not-judged source too
            nj = findings_morning._calc_not_judged(app, site, now)
            assert any(r["equip"] == unit for r in nj), nj
    finally:
        app.close()
