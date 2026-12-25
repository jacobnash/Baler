# North America audits, tune-ups, Canada: fixtures and status (07 + 07a), recorded 2026-12-23

Source: research artifact 625d5308, 07-mandates-na-audit-rcx-canada.md and
07a-gaps-na-audit-canada.md (version 1798051729-2908). Read both directly before coding.
Sites that refused automated access are NOT to be scraped (07a section 9 lists by-hand
addresses). Web-sourced numbers: spot-check against the primary first. Only [P] coded.

## Corrections to report 07
- NYC LL88: covers buildings > 25,000 gross sq ft; report was due 2025-05-01; penalties
  $1,500/yr per missing report + $500/yr per unmetered covered tenant space.
- NYC LL87: RCx agent needs a licence class AND a listed commissioning credential (not
  "or"); stack temperature is net of combustion air; deadline 2027-03-31.
  Major-equipment table CONFIRMED (layout-preserving read): Group R 2,500 cfm / 2.5 hp;
  others 5,000 cfm / 5 hp; water heaters strictly > 155,000 Btu/h. The fixture stands;
  the earlier "verify against the PDF" caveat (engine-rules.md) is closed.
  BOUNDARY GUARD: "exactly 80% pass rate" and "exactly 30 F" are ambiguous in the rule.
  Do NOT code behaviour at the boundary as fact: leave it explicitly undefined/flagged.
- California Title 24, 2025 edition: fault-detection threshold 33,000 Btu/h (the 2019
  appendix's 54,000 is superseded). Five faults and the imposed-fault matrix unchanged
  from 2019, now primary; plus the 2025 acceptance-test form list, mechanical-test pass
  criteria, AHU and VAV FDD test steps, and twelve new fixtures (in 07a).

## Codable [P]
- Los Angeles: 20,000 / 7,500 sq ft thresholds; Level II audit; exemptions; $202 fee.
- San Francisco: thresholds, five-year cycle, filing format. Penalties OPEN: don't code.
- Montreal: 2,000 m2 or 25 dwellings; due 30 June.
- Canada National Energy Code 2025: NO commissioning requirement (code as "none").
- Philadelphia: itemised mandatory tune-up list (differs from Seattle's).
- Boulder: 16-item required scope; measures with payback <= 2 years must be implemented.
- BC Hydro: programme and report spec.
- Toronto standards: PROPOSED only -> status proposed, never selected.

## Secondary only, do NOT code
- Vancouver: every City host refused. A news report says the by-law resumed 2026-11-18,
  limits on 2027 data, reports due 2028-06-01, natural-gas factor still missing; all
  secondary.
- BC step-code tables (municipally hosted copy); CSA standards; LEED v4.1 and v5
  (third-party copies).
- ASHRAE 90.1-2022 and IECC 2024 fault-detection wording: unread (only Washington's
  derived 54,000 Btu/h and the same five faults were read).

## Product pointer (queue item C / functional tests)
LL87 and Title 24 are the best primary sources for the functional-test feature: both give
sample sizes, escalation rules and numeric pass criteria per test. Use them when that
item is scheduled (behind safety, the rebuild and B).
