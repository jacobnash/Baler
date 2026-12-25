# EU-level and multinational gap pass (08 + 08a, 10 + 10a), recorded 2026-12-23

Source: research artifact 625d5308, version 1798051896-166e. Read 08+08a and 10+10a
directly before coding. Only [P] coded. Engine-rule updates are in engine-rules.md.

## Retired / must not code
- RETIRE the old EN ISO 52120 class fixture (8.2): its class-C non-residential minimums
  were wrong (lighting -> 2, blinds -> 2, FDD -> 1; with the fix Building 3 is class D,
  Building 1 only "at least C"). The corrected values are SECONDARY (a thesis reproducing
  Table B.1): do not code them either. Class B/A minimums are in no free source.
  A 52120 class calculator is BLOCKED until the standard is purchased.
- Automation efficiency factors: do not code (office electrical values conflict; mostly
  vendor-sourced).

## Codable [P] (per the files' marks)
- EPBD Art 13(9)-(12) and 23(7); EU Taxonomy 7.7 + footnote.
- 2026 CEN checklist: scope and structure only, NOT its paywalled check rows.
- ISO 50001 / 50006 / 50015 clause headings.
- ESRS E1-7 / E1-8.
- UK 2026 electricity factor 0.13096 (T&D 0.01299).
- US / EU clock-change rules.
- ENERGY STAR floor-area wording; German and UK reference areas; Atemp per Boverket
  (garage sentence gone); UK "gross floor area".
- ASHRAE 223 (published 2026).
- Bill fixtures: Swedish 59,300.00 / 43,780.00 SEK; Hydro-Quebec Rate M 19,407.70 vs
  16,671.40 CAD with the 65% winter ratchet (exercises the demand-ratchet rule).
- Swedish power-tariff-mandate withdrawal confirmed.

## Status: pending / negative, never selected
- No Article 16 data-access implementing act found (a negative result, not proof).
- The > 290 kW readiness-indicator act is not adopted.
- Transposition reasoned opinions went to 10 states; the other 17 unconfirmed.

## Guards
- Glossary: only the 37 verified terms are safe. The 14 unverified, 6 partial and 3
  wording-changed terms must NOT go into translated screens without a native check
  (guard on the message-catalogue work).
- LICENSING: do NOT fetch or embed CRREM pathway values (download needs personal
  registration; embedding in paid software needs a licence).
- By-hand only, don't scrape: one audit-standard clause, eu.bac label thresholds, two
  Swedish price lists, a US 80% ratchet tariff.

## Jacob's decisions, not code (the reporter is putting them to him; don't act)
- Cyber Resilience Act scope: hosted browser-only isn't a product under the act; an
  installed gateway + its cloud back end are; NIS2 lists MSPs.
- EPBD positioning: read-only vs guarded-write.
