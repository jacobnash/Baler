# Fixture set 1: national Europe (F1-F16), received 2026-12-23 via the reporter

Data, not direction. Inputs marked synthetic are invented. Tags: P primary, S secondary,
I inferred, U unrecalled/unchecked. "Re-derived" = computed independently here
(python, 2026-12-23) and compared to the fixture's expected value.

| id | what | tag | codable when scheduled | re-derived |
|---|---|---|---|---|
| F1 | SE Etal office Stockholm: weights el 1.8, fjv 0.7, fjk 0.6, renew 0.6, fossil 1.8 (BFS 2026:9 annex 1 t1, annex 2 t1-2, annex 3). Atemp 5000; fjv 250000, fjk 40000, el 75000; Fgeo 1.0 -> Etal 66.8; limit kontor 29+46*Fgeo=75 pass; zero-emission 27+41*Fgeo=68 pass | P | yes | agrees 66.8 / 75 / 68 |
| F2 | SE Etal flerbostadshus Kiruna: Atemp 2400; fjv 264000, el 24000; Fgeo 1.8 -> 95.0; limit 40+35*1.8=103.0 pass; table 2 39+29*1.8=91.2 fail | P | yes | agrees |
| F3 | BBR 29 legacy primarenergital; coefficients tables 9:2a-c P, formula layout U. Office Goteborg Fgeo 0.9 -> 59.1 <=70 pass; Kiruna (old Fgeo 1.9) -> 65.2 <=75 pass. Point: Fgeo divides heating in old method, scales the limit in new | coeffs P, layout U | NO (layout U) - skip/pending | arithmetic agrees 59.11 / 65.16 |
| F4 | SE energy class office (BFS 2007:4 annex 1 t5; BFS 2026:16 t7; BFS 2026:17). Stockholm bounds A68 B93 C118 D142 E167 F204. Etal 131 -> D, 2030 limit 204 pass, 2033 limit 167 pass. Etal 190 -> F, 2030 pass, 2033 fail. Malmo 0.8: E 53+114*Fgeo=144.2, F 62+142*Fgeo=175.6, Etal 150 -> F. Boundary Etal 142 at Fgeo 1.0 -> D (upper bound inclusive) | P | yes | agrees |
| F5 | SE mixed use: Atemp-weighted limit. Goteborg 0.9, 60% kontor 70.4, 40% handel 58+41*0.9=94.9 -> 80.2 | P | yes | agrees |
| F6 | Normal-year correction: 80 + 330*3620/3350 = 436.6 MWh; energy-index variant; zero actual DD month left uncorrected | SMHI service P, formula I | NO - skip/pending | arithmetic agrees 436.597 |
| F7 | District heating bill Goteborg Energi Jan 2026: 180 MWh*531 = 95580; power mean(410,395,380)=395 kW, bracket 250-500, annual 29320+1303*395=544005, Jan *31/365 = 46203.16; return temp +4C*7*180 = 5040; total 146823.16 kr excl VAT | P (prices); inputs synthetic | yes | agrees |
| F8 | Tekniska verken Linkoping Jan: energy 95580; power 1075*395*31/365=36064.04; annual fee 27410/12=2284.17; flow 4000*5.35=21400; total 155328.21; -10% flow saves 2140 | prices P (year not stated); twelfths I | NO (twelfths I) - skip/pending | arithmetic agrees |
| F9 | Goteborg Energi Nat 2026. Over 63 A: fixed 800 + 62000*0.105 + 185*66.30 = 19575.50; tax 62000*0.36=22320; 41895.50 excl, 52369.38 incl 25% VAT. Max 63 A: peaks on three different days 31.2/28.9/27.4 -> 29.1667*39.20=1143.33 +164 +9000*0.184 -> 2963.33. Point: two top hours same day count once | P | yes | agrees |
| F10 | SE thresholds: inspection (2006:985 10 s) sum of heat+cool generators 360>290 -> every 3 yrs unless exempt via compliant automation (P). Automation 4 kap 2 s per-system reading (I - DO NOT CODE, confirm with Boverket). Audit duty mean 2.80 GWh > 2.778 under PROPOSED law (prop. 2026/27:20, from 2027-04-01, not adopted); <23.6 no EnMS; 10 TJ=2.778 GWh, 85 TJ=23.61 GWh (P). OVK: school FTX 2024-03-10 -> 2027-03-10; office F system 6 yrs (P). Automation functions list (P) | mixed P/I; proposal not law | inspection, OVK, TJ conversions, functions list: yes. Automation-or reading: NO. Audit duty: only as dated "proposed" set, not in force | arithmetic agrees 2.80 / 2.778 / 23.61 |
| F11 | FR EET relative: Cref 210 -> 2030 126, 2040 105, 2050 84; 2025 140.0 (33.3% reduction) not met; EV deduction 12000 -> 137.14 not met; after measures 120 <=126 met -> compliant (relative OR absolute) | rules P; Cabs illustrative | relative only; absolute targets NO (OPERAT tables unread) | agrees |
| F12 | FR BACS payback exemption: S/savings, round UP, exempt only if strictly >10. 48000/5500=8.73->9 required; /4500=10.67->11 exempt; /4800=10 exactly -> required | P | yes | agrees |
| F13 | DE GModG s56 (formerly GEG s71a): existing >70 kW -> six functions by 2029-12-31; new 180 kW level C, 320 kW level B (P). Anlage 4 from 2027: gas 1.1, grid el 1.5, own PV 0.0 -> 665 MWh, 110.8 kWh/m2 over 6000 m2 (P). Previous el factor 1.8 -> 710 / 118.3 (U). Class: ref factor 1.60 -> C (>1.48, <=1.97) (P). Company 9.2 GWh: in-force law 7.5 GWh -> EnMS; bill 23.6 GWh (Bundesrat pending) -> no EnMS but >2.77 -> audit + published plan | P except old el factor U; bill pending | yes for P; old factor NO; bill thresholds only as dated "pending" set | agrees 665 / 110.83 / 710 / 118.33 |
| F14 | DE data centre PUE 13140/8760=1.50: meets <=1.6 from 2027-07-01, fails <=1.4 from 2030-07-01 | P, Bundesrat pending | as dated pending set | agrees |
| F15 | UK: MEES office 1450 m2 band D lawful now (min E); 2031 proposal >1000 m2 needs B -> shortfall; 950 m2 D compliant (P). Payback 84000/10500=8.0>7 fails -> exemption route (7-yr test P, cost basis U). ESOS 260 employees qualifies; 11.9/12.4=95.97% >=95% met (P) | P / U as noted | yes except cost-basis detail; 2031 rule as proposal set | agrees |
| F16 | NL utility 310 kW heating on 2026-12-23 -> GACS required since 2026-01-01; 120 kW -> from 2030-01-01. IE non-dwelling 300 kW AC -> by 2025-12-31 where feasible | P | yes | n/a (date logic) |

Open, do not code: Boverket's two dates for the new declaration method
(2026-10-01 vs 2027-10-01); the SMHI Energi-Index formula; OPERAT import format and
French absolute tables; "each service tested separately" 290 kW reading.

Note for coding: three items are law-in-waiting (SE prop. 2026/27:20, DE bill,
UK 2031 proposal). They belong in dated tables flagged proposed/pending, never
selected for an assessment date unless and until adopted.

## Gap pass 1 (report 09a, artifact 625d5308 version 1798051569-85f1), recorded 2026-12-23
Read 09 AND 09a directly when coding (09a is deltas). Sections A-E agent-read; F-H from
sub-passes not re-read: treat F-H one notch weaker than their marks. Only [P] coded.

Status changes (now codable, with guards):
- F10 automation duty, per country: SE each system tested on its own (NOT summed);
  the SE inspection duty still uses the sum. FR sums heat pumps and networked boilers.
- F6 SE normal-year: corrected = base + (measured - base) / (actual/normal); base 17 C,
  Apr-Oct cut-offs, normal period 1991-2020. Guards: Energi-Index is a model OUTPUT,
  never synthesised (Boverket's form applies its own correction); anything
  Sveby-specific is UNCONFIRMED (method docs unread).
- F11 FR absolute: 2030 tables only (e.g. standard office, zone H1a, <400 m:
  57 + 50 = 107 kWh/m2.yr, with the modulation formula; schools and hotels too).
  NO 2040/2050 values: do not invent. Declaration-import CSV: semicolon-delimited,
  strict filename, kWh PCI; COLUMN LIST UNCONFIRMED (site refused automated access),
  leave columns uncoded.
- SE declaration date: 2026-10-01 governs (P). 2027-10-01 is only the old-rules
  transition for building work under BFS 2026:9. The Boverket page showing 2027 as an
  "error" is the agent's inference, not Boverket-confirmed: not settled.

Corrections to the dated tables (fixtures F10-b, F6-R, F6-D, F11-R, F12-b, F13, F15-b, F16):
- Poland: 70 kW, 2024-12-31. Finland: 2024-12-31.
- Austria electricity factor 1.43 (not ~1.63).
- UK SECR thresholds GBP 54m / 27m.
- England automation trigger 180 kW, NO retrofit date -> status "no date", never selected.
- Norway 290 kW enacted but NOT in force -> status "enacted-not-in-force", never selected.
- France electricity coefficient 1.7 from 2027-01-01.
- A Swedish act started 2026-07-01, not October (see 09a for which).
Table statuses needed: in-force | proposed | pending | enacted-not-in-force | no-date.
Only in-force rows are selected for an assessment date.

Still open, do not code (09a section J lists the by-hand source for each): French
import columns, Legifrance wording, FR 2040/2050 tables, Sveby's method, Switzerland,
several smaller country items. Sites that refused automated access are NOT to be scraped.
