# Engine-level rules for the multinational pass (orchestrator, 2026-12-23)

Source: research artifact 625d5308-af1e-44ae-8cdd-f3fa4a74cb4f (reports 06, 08, 10;
owned by Jacob, readable from this session). Read files directly with read_file, not relayed.

1. Physical conversions are code constants. Factors that depend on jurisdiction, date
   or method are dated tables: site->source, energy->emissions, gas volume->energy,
   steam mass->energy, district-heat flow->energy, degree-day base. The exact list is
   in report 10 s1.2.
   UPDATE (08a/10a): factor rows carry a REVISION as well as a year (eGRID: 770.884 is
   Revision 2, current; 775.218 was Revision 1; no newer year). Degree-day base table by
   jurisdiction: 65 F (US), 15.5 C (UK). This settles the 65 F vs runner.py 18 C
   disagreement: 18 C was a guess; use the jurisdiction's base.
2. Emissions engine and EUI engine stay INDEPENDENT; either may be struck down
   without the other (US court risk to EUI-based standards).
3. Every emissions figure names its factor basis. Roll-ups never mix bases
   (location-based vs residual-mix: about 40x apart for Sweden).
   UPDATE (08a): ESRS E1-8 (adopted, applies FY2027) requires scope-2 reported BOTH
   location-based AND market-based: the emissions engine produces both, never one.
4. Rounding is configurable per programme. Never assume pure arithmetic equals the
   agency's figure; compliance tests match the agency's own worked examples.
   CORRECTED (06a, 2026-12-23): there is NO confirmed NYC rounding rule. The
   "$4,984.80 vs $4,853.91" figure is the LL97 guide's sample for an OFFSET PURCHASE, not
   a penalty: do not code it as a penalty fixture, and do not assert an NYC rounding
   rule (how the filing portal rounds is open). DC does have a demonstrable rounding
   step: the proration factor is rounded to two decimals of a percent (47.83%) BEFORE
   multiplying (see fixtures-us-bps.md).
5. ENERGY STAR score is not reproduced locally: read it from the web service and
   store every submission locally in full.
6. Time: interval-ending convention; 23- and 25-hour DST days; live tz data, never
   hardcoded offsets. British Columbia has been fixed UTC-7 since 2026-03-08.
7. Unit multipliers are stored explicitly per meter, never inferred from a letter.
   "M" = thousand (US trade) or mega (SI). Therm US vs EC. Gas kWh carries its
   gross/net basis.
8. Licensing: do NOT bundle TMYx weather files (All Rights Reserved).

Provenance unchanged: only [P] is coded as fact; [S]/[B]/[I] are scaffolded pending.
Data issues to watch:
- (Resolved 07a) LL87 equipment table confirmed from a layout-preserving read; see
  fixtures-na-audit-canada.md. Boundary cases (exactly 80%, exactly 30 F) stay undefined.
- (Resolved 06a) Washington State: statute and rule agree, $5,000 + $1/sf/yr accrued
  daily, capped at 18 months. The earlier "$1.50/sf" was 1.5 years of the $1 rate (the
  cap): agent arithmetic consistent with the cap, not an agency sentence. No conflict.

Queued behind the safety items, the fail-closed rebuild and B.
