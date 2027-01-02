"""#408, the readers: a finding raised BEFORE its unit was marked as serving clinical rooms is withheld wherever a
stored finding is read (its own page, the hand-off, the unit's past, the exports, the committee summary, the rule's
counts, the shut-down check), by one decision (findings.withheld_gate, applied by findings.withhold), and a test
finds every reader so a new one can't skip it. On a protected unit a rule that still reports (a dry or cold clinical
room matters) shows a clinical wording in place of advice that touches air, hours, setpoints or tuning."""

from __future__ import annotations

import ast
import csv
import io
import re
import time
import zipfile
from pathlib import Path

import pytest
from test_single_clinical import H, _mark, _ref, _run, _uri, app, served  # noqa: F401 - fixtures

from baler.single import clinical, faults, rule_packs
from baler.single import findings as fx
from baler.single import findings_handoff as fh
from baler.single import health_safety as hs

requests = pytest.importorskip("requests")
oh = pytest.importorskip("openhay")
SRC = Path(fx.__file__).parent
ADVICE = fx.ACTIONS["ahu_fan_24h"]  # "Check the unit's occupancy schedule and any operator override holding the fan on."


def _raised_then_marked(app, base, h, measure: bool = False) -> int:  # noqa: F811 - fixtures
    """The fan rule's finding on AHU-2, raised while nothing is marked (with its advice, and with `measure` a yearly
    saving typed on it); then AHU-2 is marked an operating theatre. Its id."""
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    if measure:
        r = requests.patch(f"{base}/findings/{fid}", headers=h["admin"], json={"measure": {"annual_cost": 4321}},
                           timeout=60)
        assert r.status_code == 200, r.text
    before = requests.get(f"{base}/findings/{fid}", headers=h["admin"], timeout=60).json()
    assert before["action"] == ADVICE and before["withheld"] is None and before["tune"], before  # advice, until marked
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    return fid


# ------------------------------------------------------------------ each reader, before and after

def test_the_finding_page_gives_no_advice_no_tune_link_and_no_cost(app, served):  # noqa: F811 - fixtures
    base, h = served
    fid = _raised_then_marked(app, base, h, measure=True)
    one = requests.get(f"{base}/findings/{fid}", headers=h["admin"], timeout=60).json()
    assert one["withheld"].startswith(fx.WITHHELD), one["withheld"]
    assert one["action"] is None and one["tune"] is None and one["measure"] is None, one
    assert one["cost_as_captured"] is None and one["cost"]["costed"] is False and "payback_years" not in one, one
    assert ADVICE not in str(one)


def test_a_withheld_finding_is_not_sent_and_its_text_carries_no_advice(app, served):  # noqa: F811 - fixtures
    base, h = served
    fid = _raised_then_marked(app, base, h)
    r = requests.post(f"{base}/findings/{fid}/send", headers=h["admin"], json={"name": "Tom", "email": "tom@example.com"},
                      timeout=60)
    assert r.status_code == 409 and r.json()["error"] == fh.NOT_SENT, r.text
    assert not fh.links(app, fid)  # no link made
    body = fh.text(app, fx.load(app, fid), "http://x/f/t", "admin", time.time() + 86400)
    assert "occupancy schedule" not in body and f"What to check first: {fh.NO_ADVICE}" in body, body
    # the other steps: each is allowed (a person's own decision) and none hands on advice
    for action, req in (("ack", {}), ("assign", {"owner_name": "Ann", "owner_email": "ann@example.com"})):
        got = requests.post(f"{base}/findings/{fid}/{action}", headers=h["admin"], json=req, timeout=60)
        assert got.status_code == 200 and got.json()["action"] is None and ADVICE not in got.text, got.text
    bulk = requests.post(f"{base}/findings/bulk", headers=h["admin"], json={"ids": [fid], "action": "snooze",
                                                                           "until": "2999-01-01"}, timeout=60)
    assert ADVICE not in bulk.text, bulk.text


def test_a_link_sent_before_the_mark_cannot_show_its_text_again(app, served):  # noqa: F811 - fixtures
    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    sent = requests.post(f"{base}/findings/{fid}/send", headers=h["admin"], json={"name": "Tom", "email": "tom@example.com"},
                         timeout=60).json()
    lid = sent["link"]["id"]
    assert "occupancy schedule" in sent["text"]
    again = requests.get(f"{base}/findings/{fid}/links/{lid}/message", headers=h["admin"], timeout=60)
    assert again.status_code == 200 and "occupancy schedule" in again.json()["text"]
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    again = requests.get(f"{base}/findings/{fid}/links/{lid}/message", headers=h["admin"], timeout=60)
    assert again.status_code == 410 and again.json()["error"] == fh.NOT_SHOWN, again.text
    listed = requests.get(f"{base}/findings/{fid}/links", headers=h["admin"], timeout=60).json()
    assert [x["can_show"] for x in listed] == [False]


def test_the_units_past_leaves_the_withheld_finding_out_and_says_so(app, served):  # noqa: F811 - fixtures
    base, h = served
    _raised_then_marked(app, base, h)
    r = requests.get(f"{base}/findings/by-unit", params={"equip": _ref("hosp.ahu2")}, headers=h["admin"], timeout=60)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["faults"] == [] and d["entries"] == [] and "around the clock" not in r.text, d
    assert d["withheld"]["count"] == 1 and "left out" in d["withheld"]["says"], d["withheld"]


def test_the_exports_keep_the_row_flagged_withheld_with_no_advice(app, served):  # noqa: F811 - fixtures
    from baler.single import findings_export

    base, h = served
    fid = _raised_then_marked(app, base, h, measure=True)
    for params in ({}, {"site": _ref("hosp")}):  # every site, and the one site's
        r = requests.get(f"{base}/export/all.zip", params=params, headers=h["admin"], timeout=120)
        assert r.status_code == 200, r.text
        z = zipfile.ZipFile(io.BytesIO(r.content))
        rows = list(csv.DictReader(io.StringIO(z.read("findings.csv").decode())))
        (row,) = [x for x in rows if x["id"] == str(fid)]
        assert row["withheld"].startswith(fx.WITHHELD) and not row["action"] and not row["measure"], row
        assert not [n for n in z.namelist() if n.endswith(".csv") and ADVICE in z.read(n).decode()], params
    m = findings_export.model(app, {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}, None)
    (row,) = [x for x in m["rows"] if x["full"]["id"] == fid]
    col = {n: row["cells"][i] for i, (n, _w) in enumerate(findings_export.COLUMNS)}
    assert col["Recommended correction"] == findings_export.NONE and fx.WITHHELD in col["Status"], col
    assert col["Annual cost savings"] in ("", None, findings_export.NONE), col["Annual cost savings"]
    assert "occupancy" not in str(row["cells"])
    xlsx = requests.get(f"{base}/findings/export.xlsx", headers=h["admin"], timeout=120)
    pdf = requests.get(f"{base}/findings/export.pdf", headers=h["admin"], timeout=120)
    assert xlsx.status_code == 200 and pdf.status_code == 200


def test_the_committee_summary_and_the_rules_counts_agree_with_the_list(app, served):  # noqa: F811 - fixtures
    base, h = served
    _raised_then_marked(app, base, h, measure=True)
    listed = requests.get(base + "/findings", params={"state": "open"}, headers=h["admin"], timeout=60).json()
    assert [f for f in listed if f["subject"] == _uri("equip", "hosp.ahu2")] == []
    page = requests.get(f"{base}/reports/committee", headers=h["admin"], timeout=60).text
    assert "Still open: none" in page and "4,321" not in page and "Left out: 1 problem" in page, page
    d = requests.get(f"{base}/findings/by-rule", headers=h["admin"], timeout=60).json()
    (hosp,) = [x for x in d["rules"]["r-fan"] if x["site"] == _uri("equip", "hosp")]
    assert hosp["open"] == 0 and hosp["raised"] == 0 and hosp["withheld"] == 1, hosp
    assert d["withheld"]["r-fan"]["units"] == 1


def test_the_shutdown_check_names_no_clinical_unit_and_says_how_many_it_left_out(app, served):  # noqa: F811 - fixtures
    from baler.single import shutdown

    base, h = served
    now = time.time()
    _raised_then_marked(app, base, h)
    assert shutdown._faults_through(app, _uri("equip", "hosp"), now - 20 * H, now - H) == []
    # AHU-1 (not marked) is still named; AHU-2 not
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu1.sfs"), now - 30 * H))
    fx.sync(app, now)
    assert [f["equip_dis"] for f in shutdown._faults_through(app, _uri("equip", "hosp"), now - 20 * H, now - H)] == ["AHU-1"]
    names = [u["dis"] for u in shutdown._kept_running(app, _ref("hosp")[1:], now - 20 * H, now - H)]
    assert "AHU-2" not in names, names
    said = shutdown.left_out(app, _ref("hosp")[1:])
    assert said["units"] == 1 and said["says"].startswith("1 unit serving clinical rooms"), said
    assert shutdown.left_out(app, _ref("office")[1:]) is None


def test_a_withheld_findings_frozen_evidence_shows_no_cost_and_no_setback_words(app, served):  # noqa: F811
    """Its evidence was frozen with a cost (30 h at 1.00 an hour) and its rule's description (no unoccupied setback):
    shown withheld, with neither, on its page, the spreadsheet and PDF's rows and the link's page; the stored
    snapshot is kept as it was taken."""
    from baler.single import findings_export

    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    token, _ = fh.issue(app, fid, "Tom Tech", None, "admin")
    (stored,) = fx.snapshots(app, fid, withheld=None)  # as taken, before the mark: costed, with its description
    assert stored["cost"]["costed"] and stored["cost"]["cost"] == 30, stored["cost"]
    assert "setback" in rule_packs.RULES["ahu_fan_24h"]["description"]  # what the export's limits said of it
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    one = requests.get(f"{base}/findings/{fid}", headers=h["admin"], timeout=60).json()
    (snap,) = one["snapshots"]
    assert snap["withheld"] and snap["cost"] == {"costed": False, "withheld": True, "why": fx.COST_WITHHELD}, snap["cost"]
    assert not [a for a in snap["assumptions"] if a["what"] in fx.COST_ASSUMPTIONS], snap["assumptions"]
    assert not snap["rule"].get("description") and snap["checksum"] == stored["checksum"], snap["rule"]
    assert "30.00" not in str(one) and "setback" not in str(one), one
    js = (SRC / "static" / "findings.js").read_text()
    assert "s.withheld ?" in js and "withheld, as its unit is now marked" in js  # the page says withheld, no figure
    m = findings_export.model(app, {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}, None)
    (row,) = [x for x in m["rows"] if x["full"]["id"] == fid]
    col = {n: row["cells"][i] for i, (n, _w) in enumerate(findings_export.COLUMNS)}
    assert col["Thresholds and delays"].startswith("withheld"), col["Thresholds and delays"]
    for bad in ("30.00", "setback", "cost per hour", "hours priced", "cost so far"):
        assert bad not in str(row["cells"]), (bad, col)
    page = requests.get(f"{base}/f/{token}", timeout=60).text
    assert "30.00" not in page and "setback" not in page
    (again,) = fx.snapshots(app, fid, withheld=None)  # never rewritten
    assert again["cost"] == stored["cost"] and again["checksum"] == stored["checksum"] and again["intact"]


def test_the_findings_spreadsheet_uses_one_gate_not_one_per_row(app, served, monkeypatch):  # noqa: F811 - fixtures
    from baler.single import findings_export

    base, h = served
    kept = ("ahu_filter", "ahu_fan_mismatch", "ahu_mat_bounds", "ahu_dat_sp", "ahu_humidity", "ahu_humidity_low",
            "ahu_valve_hunting", "ahu_static_hunting", "ahu_fan_hunting", "ahu_dat_hunting")
    now = time.time()
    with app.pool.connection() as conn:
        for i, k in enumerate(kept):
            r = rule_packs.RULES[k]
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                         "pack_rule) VALUES (?,?,?,?,'warning',1,0,'frame',60,?)", (f"r-k{i}", r["name"], r["filter"],
                                                                                    r["code"], k))
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                         "(?, ?, 'm', 'warning', ?, 1)", (f"r-k{i}", _uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    calls = {"rules": 0, "gates": 0}
    real_rules, real_gate = faults.rules_and_calcs, clinical.withheld_gate
    monkeypatch.setattr(faults, "rules_and_calcs",
                        lambda *a, **kw: (calls.__setitem__("rules", calls["rules"] + 1), real_rules(*a, **kw))[1])
    monkeypatch.setattr(clinical, "withheld_gate",
                        lambda *a, **kw: (calls.__setitem__("gates", calls["gates"] + 1), real_gate(*a, **kw))[1])
    m = findings_export.model(app, {"role": "admin", "sub": "admin@example.com", "email": "admin@example.com"}, None)
    n = len([r for r in m["rows"] if r["full"]["subject"] == _uri("equip", "hosp.ahu2")])
    assert n == len(kept)
    # a gate for the log (and one for each list it reads), never one per row; each gate reads every rule once. The
    # one other read per row is the evidence link's rule name (findings._evidence_link), marked or not
    assert calls["gates"] <= 4 and calls["rules"] <= n + calls["gates"], (n, calls)


def test_the_committee_leaves_out_only_what_a_count_would_hold(app, served):  # noqa: F811 - fixtures
    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    r = requests.post(f"{base}/findings/{fid}/wontfix", headers=h["admin"], json={"reason": "accepted by owner"},
                      timeout=60)
    assert r.status_code == 200, r.text
    counts = re.compile(r"Fixed in the period: [^.]*\. Still open: [^.]*\.")
    before = requests.get(f"{base}/reports/committee", headers=h["admin"], timeout=60).text
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    after = requests.get(f"{base}/reports/committee", headers=h["admin"], timeout=60).text
    assert counts.search(before).group(0) == counts.search(after).group(0)
    assert "Left out" not in after, "a closed finding, in no count before the mark either, said left out"


def test_a_repair_reported_on_a_withheld_finding_says_no_data_will_confirm_it(app, served):  # noqa: F811
    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    token, _ = fh.issue(app, fid, "Tom Tech", None, "admin")
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    r = requests.post(f"{base}/f/{token}/fixed", data={"done": "reset the override"}, timeout=60)
    assert r.status_code == 200, r.text
    text = r.text.replace("&#x27;", "'")
    assert fh.NOT_WATCHED in text and "watch the data" not in text and "watching the data" not in text, text
    assert 'id="after-repair"' not in text  # no "the check can answer from ..."
    again = requests.get(f"{base}/f/{token}", timeout=60).text.replace("&#x27;", "'")
    assert fh.NOT_WATCHED in again and "watching the data" not in again


def test_todays_sentence_says_one_unit_gets(app, served):  # noqa: F811 - fixtures
    base, h = served
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    got = clinical.for_today(app, _uri("equip", "hosp"))
    assert got and got["serving"] == 1 and "1 gets no energy or setback advice" in got["says"], got


def test_a_tag_in_other_case_never_stops_an_import_and_marks_nothing(app):  # noqa: F811 - fixtures
    """A source's own "Lab" or "Clinical" tag (not the mark, which is lower case) must not stop its pull: the
    records import as before, and the unit is not protected by it."""
    from baler import haystack_import

    rows = [{"id": oh.Ref("s1"), "site": oh.MARKER, "dis": "Hospital"},
            {"id": oh.Ref("a1"), "equip": oh.MARKER, "ahu": oh.MARKER, "siteRef": oh.Ref("s1"), "Clinical": oh.MARKER,
             "Lab": "Lab 3.12"}]
    before = len(app.backend.read_filter("equip", None))
    got = haystack_import.import_records(app.store, rows, "src")
    assert got["equip"] >= 1 and len(app.backend.read_filter("equip", None)) > before
    assert not app.backend.read_filter("equip and (clinical or lab)", None)



# ------------------------------------------------------------------ one gate per list or request

def test_one_gate_per_list_not_one_per_row(app, served, monkeypatch):  # noqa: F811 - fixtures
    base, h = served
    kept = ("ahu_filter", "ahu_fan_mismatch", "ahu_mat_bounds", "ahu_dat_sp", "ahu_humidity", "ahu_humidity_low",
            "ahu_valve_hunting", "ahu_static_hunting", "ahu_fan_hunting", "ahu_dat_hunting")  # kept: still listed there
    now = time.time()
    with app.pool.connection() as conn:
        for i, k in enumerate(kept):
            r = rule_packs.RULES[k]
            conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                         "pack_rule) VALUES (?,?,?,?,'warning',1,0,'frame',60,?)", (f"r-k{i}", r["name"], r["filter"],
                                                                                    r["code"], k))
            conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                         "(?, ?, 'm', 'warning', ?, 1)", (f"r-k{i}", _uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    calls = {"rules": 0, "gates": 0}
    real_rules, real_gate = faults.rules_and_calcs, clinical.withheld_gate
    monkeypatch.setattr(faults, "rules_and_calcs",
                        lambda *a, **kw: (calls.__setitem__("rules", calls["rules"] + 1), real_rules(*a, **kw))[1])
    monkeypatch.setattr(clinical, "withheld_gate",
                        lambda *a, **kw: (calls.__setitem__("gates", calls["gates"] + 1), real_gate(*a, **kw))[1])
    got = requests.get(base + "/findings", params={"state": "all"}, headers=h["admin"], timeout=120).json()
    n = len([f for f in got if f["subject"] == _uri("equip", "hosp.ahu2")])
    assert n == len(kept) and calls["gates"] == 1, (n, calls)
    assert calls["rules"] < 5, f"{calls['rules']} reads of every rule for {n} rows"
    # and the rows a list has put through the gate are not put through it again, one by one
    with app.pool.connection() as conn:
        rows = [fx._row(r) for r in conn.execute(f"SELECT {', '.join(fx.COLS)} FROM findings").fetchall()]
    calls.update(rules=0, gates=0)
    fx.withhold(app, rows)
    for f in rows[:10]:
        fx.public(app, f, None, now)
    assert calls["gates"] == 1 and calls["rules"] <= 1, calls


# ------------------------------------------------------------------ the clinical wording

def _variants(a) -> list[str]:
    return list(a.values()) if isinstance(a, dict) else [a] if a else []


# words that mean an advice text touches the air a room gets, the hours a unit runs, its setpoints or its control
TOUCHES = re.compile(r"outside air|minimum|schedul|run time|off time|stagger|tuning|retun|\bgain\b|integral|and reset|"
                     r"dead band|lockout (setting|temp)|override|setback|occupan|too high|\blower\b|reduc|\bless\b|fewer|shorter|"
                     r"calibration factor|k.factor", re.IGNORECASE)
# words that would suggest less of any of them: never in a clinical wording
CUTS = re.compile(r"reduc|\blower\b|\bless\b|fewer|shorter|minimum|schedul|setback|stagger|turn (it )?off|\bshut|relax|"
                  r"\bcut\b|too high|lockout|dead band|\breset\b", re.IGNORECASE)


def test_every_rule_shown_on_a_clinical_unit_has_advice_that_never_cuts_air_hours_or_control(app):  # noqa: F811
    """Walk the real packs: every rule that still judges a unit serving clinical rooms (health_safety.withheld gives
    None: as installed), where its advice (every unit kind's text in findings.ACTIONS) touches air, hours, setpoints or
    tuning, has a clinical wording (clinical.CLINICAL_ACTIONS); and no clinical wording suggests less of any of them. A
    rule added later with such advice fails here by name."""
    shown = [k for k, r in rule_packs.RULES.items()
             if hs.withheld(app, {"id": k, "filter": r["filter"], "code": r["code"], "form": r.get("form", "frame"),
                                  "lookback_min": r.get("lookback_min"), "pack_rule": k}) is None]
    assert "ahu_humidity_low" in shown and "vav_zone_cold" in shown and "ahu_fan_24h" not in shown
    unworded = sorted(k for k in shown if any(TOUCHES.search(t) for t in _variants(fx.ACTIONS.get(k)))
                      and k not in clinical.CLINICAL_ACTIONS)
    assert not unworded, f"advice that touches air, hours or control, shown on clinical units as it is: {unworded}"
    for k, t in clinical.CLINICAL_ACTIONS.items():
        assert k in rule_packs.RULES and k in shown, f"{k}: a clinical wording for a rule that isn't shown there"
        assert not CUTS.search(t), f"{k}'s clinical wording suggests less: {CUTS.search(t).group(0)!r}"
    for k in ("ahu_humidity_low", "vav_zone_cold", "ahu_static_hunting", "chw_supply_sp", "meter_demand_spike",
              "vav_flow_sp"):  # vav_flow_sp: its airflow calibration factor sets the air a room gets
        assert any(TOUCHES.search(t) for t in _variants(fx.ACTIONS[k])), k  # the words find the advice the review did


def test_a_kept_rule_on_a_clinical_unit_shows_the_clinical_wording_everywhere(app, served):  # noqa: F811 - fixtures
    base, h = served
    k = rule_packs.RULES["ahu_humidity_low"]
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "pack_rule) VALUES ('r-dry',?,?,?,'warning',1,0,'frame',60,'ahu_humidity_low')",
                     (k["name"], k["filter"], k["code"]))
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-dry', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    mine = lambda: [f for f in requests.get(base + "/findings", params={"state": "all"}, headers=h["admin"],
                                            timeout=60).json() if f["rule_id"] == "r-dry"]
    (f,) = mine()
    assert "outside air" in f["action"], f["action"]  # the ordinary advice, while nothing is marked
    assert _mark(base, h["admin"], "hosp.ahu2", "operating theatre").status_code == 200
    (f,) = mine()  # still reported: a dry clinical room matters
    want = clinical.CLINICAL_ACTIONS["ahu_humidity_low"]
    assert f["withheld"] is None and f["action"] == want, f["action"]
    one = requests.get(f"{base}/findings/{f['id']}", headers=h["admin"], timeout=60).json()
    assert one["action"] == want
    sent = requests.post(f"{base}/findings/{f['id']}/send", headers=h["admin"],
                         json={"name": "Tom", "email": "tom@example.com"}, timeout=60).json()
    assert want in sent["text"] and "outside air is not above" not in sent["text"]
    r = requests.get(f"{base}/export/all.zip", headers=h["admin"], timeout=120)
    rows = list(csv.DictReader(io.StringIO(zipfile.ZipFile(io.BytesIO(r.content)).read("findings.csv").decode())))
    assert [x["action"] for x in rows if x["rule_id"] == "r-dry"] == [want]


# ------------------------------------------------------------------ discovery: every reader goes through the gate

_TABLE = re.compile(r"\bfindings\b|\bfinding_snapshots\b", re.IGNORECASE)  # the findings and their frozen evidence
_ADVICE_NAMES = {"ACTIONS", "action_for", "BRING", "_bring", "CLINICAL_ACTIONS"}
# advice, and the cost figures: the finding's own and its frozen evidence's (a snapshot's cost and assumptions)
_ADVICE_KEYS = {"action", "measure", "annual_cost", "cost_as_captured", "payback_years", "tune", "assumptions",
                "snapshots"}
# "cost" is a finding's cost and its frozen evidence's, but also a meter's, a budget's and a fault period's: a key
# read in a module that reads findings (any of its functions does, by the other signs) counts; elsewhere it is energy
_COST_KEY = "cost"
# a call that goes through the one decision (findings.withheld_gate), or a reader that is itself gated and tested
# here by behaviour: withhold stamps rows, public and listing call it, unit_past and by_rule call it, snapshots
# (a finding's frozen evidence) calls it unless given its finding's decision
GATES = {("findings", g) for g in ("withhold", "withheld_gate", "public", "listing", "unit_past", "by_rule",
                                   "snapshots")} | {("clinical", "withheld_gate")}


def _readers(root: Path = SRC, extra: dict | None = None) -> dict[tuple[str, str], tuple[set, bool]]:
    """Every function (nested ones as outer.inner, a module's top level as <module>) under src/baler/single that
    names the findings table in a string (docstrings aside: however a statement is built, the name is in it), reads
    a stored row (findings.load or _row), or reads advice or a cost figure (ACTIONS, action_for, BRING, _bring,
    CLINICAL_ACTIONS; a key action, measure, annual_cost, cost_as_captured, payback_years or tune): {(module,
    function): (why, gated)}, gated when it calls one of GATES. `extra`: {module: source} added, for the test of
    the discovery itself."""
    sources = {str(p.relative_to(root).with_suffix("")).replace("/", "."): p.read_text() for p in sorted(root.rglob("*.py"))}
    sources.update(extra or {})
    out: dict = {}
    for mod, text in sources.items():
        tree = ast.parse(text)
        docs = {id(n.body[0].value) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.body
                and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}

        def visit(node, fn, mod=mod, docs=docs):
            for c in ast.iter_child_nodes(node):
                if isinstance(c, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    visit(c, c.name if fn == "<module>" else f"{fn}.{c.name}")
                    continue
                why, gated = out.setdefault((mod, fn), (set(), [False]))
                if isinstance(c, ast.Constant) and isinstance(c.value, (str, bytes)) and id(c) not in docs and \
                        _TABLE.search(c.value if isinstance(c.value, str) else c.value.decode("latin-1")):
                    why.add("names the table")
                if isinstance(c, ast.Call):
                    f = c.func
                    nm = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
                    base = f.value.id if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) else None
                    owner = "findings" if base in ("fx", "findings") or (base is None and mod == "findings") else \
                        "clinical" if base == "clinical" or (base is None and mod == "clinical") else None
                    if (owner, nm) in GATES:
                        gated[0] = True
                    if owner == "findings" and nm in ("load", "_row"):
                        why.add("reads a stored row")
                    if owner == "findings" and nm == "snapshots":
                        why.add("reads frozen evidence")
                    if nm == "get" and c.args and isinstance(c.args[0], ast.Constant) and c.args[0].value in _ADVICE_KEYS:
                        why.add("reads advice or cost")
                    if nm == "get" and c.args and isinstance(c.args[0], ast.Constant) and c.args[0].value == _COST_KEY:
                        why.add("reads a cost")
                if isinstance(c, (ast.Name, ast.Attribute)) and getattr(c, "id", getattr(c, "attr", None)) in _ADVICE_NAMES:
                    why.add("reads advice")
                if isinstance(c, ast.Subscript) and isinstance(c.slice, ast.Constant) and c.slice.value in _ADVICE_KEYS:
                    why.add("reads advice or cost")
                if isinstance(c, ast.Subscript) and isinstance(c.slice, ast.Constant) and c.slice.value == _COST_KEY:
                    why.add("reads a cost")
                visit(c, fn)
        visit(tree, "<module>")
    readers = {m for (m, _f), (why, _g) in out.items() if why - {"reads a cost"}}
    for (m, _f), (why, _g) in out.items():
        if m not in readers:
            why.discard("reads a cost")
    return {k: (why, g[0]) for k, (why, g) in out.items() if why}


_WORDS = "words, a path or a link only: no statement, no finding read"
_EVENT = "the \"action\" of a history line, a request or a note: not a finding's advice"
_WRITER = "the engine keeping findings up to date (raises, occurrences, state): it shows nothing to anyone"
_STATE = "a finding's state or its people's decisions only: no advice, no cost"
_HISTORY = "what people did on findings (history may stay): titles and steps, no advice, no cost"
_ROUTE_LOAD = "loads the row to check it exists and may be seen; what it answers goes through public()"
_LISTED = "reads rows a gated reader produced (listing() or public()): already withheld"
_BUDGET = "an energy budget's cost: no finding"
_FAULTS = ("fault history's cost (alarms, not stored findings): the engine gives a clinical unit no run of the rule, "
           "and fault history leaves its earlier periods out")
_PRICED = "works out a cost for costs(), which gives a withheld finding none before it gets here"
_POINTS = "a snapshot's points and their names only: no cost, no advice"

# every reader found above that does not call the gate itself, with why it doesn't need to. A new one fails here
# until it calls the gate or is listed, with a reason.
REVIEWED = {
    ("access", "<module>"): _WORDS, ("api_text", "<module>"): _WORDS, ("app", "<module>"): _WORDS,
    ("db", "<module>"): "the schema", ("db", "__init__"): "whether the tables are new (meta only)",
    ("site_settings", "<module>"): _WORDS, ("site_settings", "_check"): _WORDS, ("system_page", "<module>"): _WORDS,
    ("system_page", "retention"): _WORDS, ("security_page", "destinations"): _WORDS,
    ("security_page", "storage"): _WORDS, ("dashboards", "_alarm_count"): _WORDS, ("faults", "_accepted"): _WORDS,
    ("exports", "<module>"): _WORDS, ("committee", "render"): _WORDS + " (its figures are data()'s, gated)",
    ("findings_pdf", "header"): _WORDS, ("findings_pdf", "render"): _WORDS + " (its rows are model()'s, gated)",
    ("findings_pdf", "register.delete_logo"): _WORDS, ("findings_pdf", "register.export_pdf"): _WORDS + " (model())",
    ("findings_pdf", "register.get_logo"): _WORDS, ("findings_pdf", "register.put_logo"): _WORDS,
    ("findings_pdf", "_finding"): _LISTED + " (model()'s rows, says withheld)",
    ("findings_export", "file_name"): _WORDS, ("findings_export", "one_at_a_time"): _WORDS,
    ("findings_export", "provisional"): _WORDS, ("findings_export", "register.export"): _WORDS + " (model())",
    ("findings_export", "xlsx"): _LISTED + " (model()'s rows)",
    ("findings_morning", "<module>"): _WORDS, ("findings_morning", "_zones_now"): "reads zone readings, no finding",
    ("findings_morning", "_item"): _LISTED + " (Today's rows come from listing())",
    ("findings_morning", "next_step"): _LISTED + " (Today's rows come from listing())",
    ("findings_morning", "_done"): _HISTORY, ("findings_morning", "shift_all"): _HISTORY,
    ("person_access", "<module>"): "the links a person holds: finding number and title only, no advice",
    ("shutdown", "check"): _WORDS + " (_faults_through and left_out are gated)",
    ("shutdown", "left_out"): _WORDS + " (it counts protected units, health_safety.protected)",
    ("unit_health", "site_units"): _LISTED + " (estate()'s findings, from listing())",
    ("causes", "alarms"): "reads only the open \"Not reporting\" data items of feeds (id, number, title): no rule advice, no cost",
    ("alarms", "held_states"): _STATE + ": which finding holds an alarm, as findings.states says it",
    ("alarms", "register.ack"): _STATE + ": acknowledged through act()",
    ("evidence", "register.add_note"): _EVENT, ("evidence", "render"): _EVENT,
    ("writes", "register.post_write"): _EVENT,
    ("clinical", "<module>"): "the clinical wording itself", ("clinical", "advice"): "Gate.advice: the one mechanism",
    ("findings", "<module>"): "ACTIONS and BRING themselves", ("findings", "action_for"): "an advice text for _create "
    "(stored; every reader shows it through withhold())",
    ("findings", "_adopt"): _WRITER, ("findings", "_check_fixed"): _WRITER, ("findings", "_create"): _WRITER,
    ("findings", "_not_reporting"): _WRITER, ("findings", "_occurred"): _WRITER, ("findings", "_recount"): _WRITER,
    ("findings", "_rename_connections"): _WRITER, ("findings", "_snoozes"): _WRITER, ("findings", "sync"): _WRITER,
    ("findings", "raise_finding"): _WRITER + " (a person's; answered through public())",
    ("findings", "act"): _WRITER + " (a person's step; answered through public())",
    ("findings", "edit"): _WRITER + " (a person's fields; answered through public())",
    ("findings", "bulk"): _WRITER + ": its answer is ids and refs only",
    ("findings", "register.post_bulk"): _EVENT + " (bulk()'s step)", ("findings", "register.found"): _ROUTE_LOAD,
    ("findings", "load"): "THE raw row, for writers; every reader shows it through public() or withhold()",
    ("findings", "with_costs"): "public() rows only (cost_as_captured is public()'s cost, None when withheld)",
    ("findings", "_dup_seen"): _EVENT, ("findings", "_repair_held"): _EVENT, ("findings", "_since_sent"): _EVENT,
    ("findings", "_duplicated"): "the finding a won't-fix duplicates: its ref only",
    ("findings", "_duplicates"): "the findings closed as duplicates: their refs and titles only",
    ("findings", "_ref_of"): "another finding as a link names it: id and ref only",
    ("findings", "_rule_as_judged"): _STATE, ("findings", "accepted_alarms"): _STATE,
    ("findings", "accepted_units"): _STATE, ("findings", "decided_by_alarm"): _STATE,
    ("findings", "decided_by_fault"): _STATE, ("findings", "mark_held"): _STATE + " (fault history's link words)",
    ("findings", "states"): _STATE, ("findings", "connection_title"): _WORDS, ("findings", "judgeable"): _WORDS,
    ("findings", "settings"): _WORDS, ("findings", "site_short"): _WORDS,
    ("findings_handoff", "_notes_part"): _EVENT, ("findings_handoff", "_sent"): _EVENT,
    ("findings_handoff", "add_note"): _STATE, ("findings_handoff", "claim"): _STATE,
    ("findings_handoff", "by_token"): "the link's finding, for page(), which shows it through public()",
    ("findings_handoff", "decide"): _WRITER + " (answered through public())",
    ("findings_handoff", "register.found"): _ROUTE_LOAD, ("findings_handoff", "register.holder_ok"): _WORDS,
    ("findings_handoff", "register.post_ack"): _ROUTE_LOAD + " (page())",
    ("findings_handoff", "revoke"): _STATE + " (a link withdrawn)", ("findings_handoff", "revoke_all"): _STATE,
    ("findings_handoff", "tell_sender"): "tells the sender it was confirmed fixed or came back: title and location "
    "only, no advice",
    # a cost that is no finding's, or one worked out for costs(), which decides withheld before it
    ("committee", "_budget"): _BUDGET, ("dashboards", "_cost_cell"): _FAULTS, ("dashboards", "_energy_only"): _FAULTS,
    ("dashboards", "_fault_cost"): _FAULTS, ("dashboards", "_money"): _FAULTS, ("dashboards", "render_html"): _FAULTS,
    ("dashboards", "render_text"): _FAULTS, ("faults", "_count_streams_once"): _FAULTS, ("faults", "_off_fields"): _FAULTS,
    ("faults", "_price"): _FAULTS, ("faults", "_real_starts"): _FAULTS, ("faults", "_season_fields"): _FAULTS,
    ("faults", "summarize"): _FAULTS, ("faults", "summarize.money"): _FAULTS, ("faults", "summarize.roll"): _FAULTS,
    ("findings", "_cost_of"): _PRICED, ("findings", "_week_of"): _PRICED,
    ("findings_morning", "rank"): _LISTED + " (Today's rows come from listing(): a withheld one's cost is none)",
    # frozen evidence read for what is no cost and no advice: its points and their names, how many, its storage
    ("findings", "_point_names"): _POINTS, ("findings", "_prefetch"): _POINTS, ("findings", "_snap_points"): _POINTS,
    ("findings", "_store"): _WRITER + " (frozen evidence stored whole; shown through snapshots())",
    ("findings", "withhold_snapshot"): "the gate applied to frozen evidence as shown (snapshots())",
    ("frozen", "<module>"): "the evidence table's name: its storage; read through findings.snapshots",
}


def test_every_reader_of_stored_findings_goes_through_the_one_gate():
    found = _readers()
    loose = sorted(k for k, (_why, gated) in found.items() if not gated and k not in REVIEWED)
    assert not loose, ("reads stored findings or their advice without findings.withheld_gate (call it, or "
                       f"findings.withhold, public or listing; or list it in REVIEWED with why): {loose}")
    stale = sorted(k for k in REVIEWED if k not in found or found[k][1])
    assert not stale, f"in REVIEWED but no longer an ungated reader (take it out): {stale}"
    for k in (("committee", "data"), ("shutdown", "_faults_through"), ("exports", "write_all"),
              ("findings_export", "model"), ("findings_handoff", "send"), ("findings_handoff", "text"),
              ("findings_handoff", "message"), ("findings_handoff", "page"), ("findings", "costs"),
              ("findings_morning", "morning"), ("unit_health", "estate"), ("findings", "snapshots"),
              ("findings", "chart_for"), ("findings", "after_repair"), ("findings", "_public_rest"),
              ("findings_handoff", "_problem"), ("findings_handoff", "_bring")):
        assert found.get(k, (None, False))[1], f"{k} no longer goes through the gate"


def test_the_reader_discovery_finds_a_reader_however_it_reads():
    for src in ("def f(app):\n    with app.pool.connection() as c:\n        return c.execute('SELECT * FROM ' + 'findings')\n",
                "def f(app, fid):\n    return fx.load(app, fid)['title']\n",
                "def f(row):\n    return row.get('action')\n",
                "def f(k):\n    from baler.single.findings import ACTIONS\n    return ACTIONS[k]\n",
                "def f(o):\n    return o['measure']\n",
                "def f(c):\n    return c.execute('SELECT evidence FROM finding_snapshots')\n",
                "def f(full):\n    return full['snapshots'][0]\n",
                "def f(s):\n    return s.get('assumptions')\n"):
        got = _readers(extra={"zz_new": src})
        assert ("zz_new", "f") in got and not got[("zz_new", "f")][1], src
    gated = _readers(extra={"zz_new": "def f(app, fid):\n    return fx.withhold(app, [fx.load(app, fid)])[0]\n"})
    assert gated[("zz_new", "f")][1]
    # a cost read in a module that reads findings is a reader; in one that reads none, an energy figure
    got = _readers(extra={"zz_new": "def f(app, fid):\n    return fx.load(app, fid)\ndef g(s):\n    return s['cost']\n",
                          "zz_energy": "def g(s):\n    return s['cost']\n"})
    assert ("zz_new", "g") in got and not got[("zz_new", "g")][1] and ("zz_energy", "g") not in got
    snap = _readers(extra={"zz_new": "def f(app, fid):\n    return fx.snapshots(app, fid)[0]['cost']\n"})
    assert snap[("zz_new", "f")][1]  # snapshots() decides withheld itself
