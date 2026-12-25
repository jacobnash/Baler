# Mandates pack (reserved structure; nothing coded yet)

Status: fixtures ingested as PENDING. Coding waits until the pack is scheduled, behind
the safety items, the fail-closed demo rebuild and cold journey B. Prerequisite: the
SI/UTC + i18n + dated-coefficient plumbing from the multinational pass.

## Layout (when coded)
    src/baler/mandates/<jurisdiction>/<mandate>.py   one module per mandate
        TABLES   dated tables keyed (jurisdiction, effective_from, carrier)
        compute  the calculation; limits are FUNCTIONS (a + b*Fgeo), not constants
        report   the report section
    tests/mandates/test_<jurisdiction>_<mandate>.py  worked examples as tests

## Design rules (orchestrator, 2026-12-23)
- Rule set chosen by the EFFECTIVE DATE of the assessment/permit, never "latest".
  Sweden: BFS 2026:9 from 2026-10-01; BBR 29 still valid for permits filed before
  2027-10-01; minima 2030 and 2033. Germany GEG -> GModG July 2026 (s71a -> s56).
- Limits are parameterised formulas; mixed use is an Atemp-weighted combination.
- Tariff engine: rolling 12-month windows; distinct-day peaks (three highest daily
  means on DIFFERENT days; two peaks on one day count once). Tests: F7, F9.
- Product artifact reserved: "function-evidence report" (a compliant automation
  system removes periodic heating/vent/AC inspection in SE and DE). Goes in the EU
  report set (queue item 9), tied to automation duties: SE >290 kW now, >70 kW from
  2030; DE >70 kW by 2029-12-31.

## Provenance (hard rule)
P = primary-source coefficient (may be coded as fact); S = secondary; I = inferred;
U = unconfirmed recall. Only P is coded. I/U/S: test scaffolded as skip/pending with
its tag, never asserting. Every worked example is re-derived independently; any
disagreement with the fixture STOPS that item until resolved.

Order when scheduled: Sweden -> France -> Germany -> UK/NL/IE.

## Fixture sets
- fixtures-eu-national-1.md (F1-F16), received 2026-12-23. Re-derived: all
  arithmetic agrees (see that file). Four more sets to follow.

## Function-evidence report: EPBD Art. 13 claim (corrected 2026-12-23)
- Capability (a) = continuously monitor, log, analyse AND allow for adjusting energy
  use. (d) = indoor-environmental-quality monitoring. The Commission's "could
  correspond to B-class" covers (a)-(c).
- Baler has guarded point writes through Windrow, off by default, so the claim is
  per site and COMPUTED FROM THE ACTUAL CONFIG, never stated statically:
  - writes enabled AND signed commands complete: Baler evidences all of (a),
    including the adjusting part;
  - writes off: Baler evidences monitoring/logging/analysis + (b) + (c) + (d), and
    the report says adjusting relies on the existing building system.
- Hard gates: never claim (a) in full while writes are off; never while any unsigned
  Windrow point_write path is open (haystack_source.on_command today). Same gate as
  the "only Baler can command" claim. Needs a test for each gate.
