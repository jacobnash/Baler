"""#408: an engineer marks the room a unit serves (operating theatre, isolation room, ...) where its record is edited;
on a marked unit the energy and setback rules are withheld (no finding, no advice, no cost), and the unit, the rule's
page and Today say so. A site that looks like a hospital with no unit marked says that plainly. Every energy or setback
rule in the packs goes through the one withholding check (health_safety.withheld), found by walking the packs."""

from __future__ import annotations

import ast
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

from baler import haystack_api as ha
from baler.single import alarms, clinical, rule_packs
from baler.single import findings as fx
from baler.single import health_safety as hs
from baler.single import history as hist

PW = "correct horse battery staple"
H = 3600
SPEC = rule_packs.RULES["ahu_fan_24h"]  # "AHU fan running around the clock": no unoccupied setback


def _rec(i, **tags):
    out = {"id": {"_kind": "ref", "val": i}, "dis": tags.pop("dis", i)}
    for k, v in tags.items():
        out[k] = {"_kind": "marker"} if v is True else {"_kind": "ref", "val": v[1:]} if str(v).startswith("@") else v
    return out


def _fan(equip, site):
    return _rec(f"{equip}.sfs", point=True, his=True, kind="Number", equipRef="@" + equip, siteRef="@" + site,
                tz="Toronto", discharge=True, air=True, fan=True, run=True, sensor=True, dis=f"{equip} fan status")


RECS = [_rec("hosp", site=True, tz="Toronto", dis="St Luke's Hospital"),
        _rec("office", site=True, tz="Toronto", dis="Harbour Offices"),
        _rec("hosp.ahu1", equip=True, ahu=True, siteRef="@hosp", dis="AHU-1"),
        _rec("hosp.ahu2", equip=True, ahu=True, siteRef="@hosp", dis="AHU-2"),
        _rec("office.ahu1", equip=True, ahu=True, siteRef="@office", dis="Office AHU-1"),
        _fan("hosp.ahu1", "hosp"), _fan("hosp.ahu2", "hosp"), _fan("office.ahu1", "office")]
FANS = ("hosp.ahu1.sfs", "hosp.ahu2.sfs", "office.ahu1.sfs")


def _uri(kind, i):
    return f"urn:{kind}:haystack/site/{i}" if kind == "point" else f"urn:equip:haystack:site:{i}"


def _ref(i):
    return "@" + ha.uri_to_ref(_uri("equip", i))


@pytest.fixture
def app(tmp_path):
    from baler.haystack_import import import_records
    from baler.single.app import App

    a = App(tmp_path / "data", graph_in_memory=True)
    import_records(a.store, [oh.from_hayson(r) for r in RECS], "site")
    now = time.time()
    with a.pool.connection() as conn:  # every fan on for two days straight
        hist.write_point_values(conn, [(_uri("point", p), 1.0, int(t * 1000), None) for p in FANS
                                       for t in range(int(now - 2 * 86400), int(now), 900)])
        conn.execute("INSERT INTO rules (id, name, filter, code, severity, enabled, created_at, form, lookback_min, "
                     "pack_rule, cost_per_hour) VALUES ('r-fan',?,?,?,'warning',1,0,'frame',?,'ahu_fan_24h',1.0)",
                     (SPEC["name"], SPEC["filter"], SPEC["code"], SPEC["lookback_min"]))
    yield a
    a.close()


@pytest.fixture
def served(app):
    from baler.single.app import make_server

    app.accounts.create_user("admin@example.com", PW, "admin")
    app.accounts.create_user("operator@example.com", PW, "operator", sites=[_uri("equip", "hosp")])
    app.accounts.create_user("office@example.com", PW, "operator", sites=[_uri("equip", "office")])
    app.accounts.create_user("viewer@example.com", PW, "viewer")
    app.accounts.throttle.wait_why = lambda keys: (0.0, "")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = {r: requests.post(base + "/auth/login", json={"email": f"{r}@example.com", "password": PW},
                            timeout=10).json()["token"] for r in ("admin", "operator", "office", "viewer")}
    yield base, {r: {"Authorization": f"Bearer {t}"} for r, t in tok.items()}
    srv.shutdown()


def _rule(app):
    return next(r for r in alarms.rules(app) if r["id"] == "r-fan")


def _run(app):
    """The rules loop's live pass of the fan rule, now: {point: matched}, {point: not-judged reason}."""
    rule = _rule(app)
    res = alarms.evaluate(app, rule, now=datetime.now(timezone.utc))
    assert res["ok"], res
    alarms.apply(app, rule, res["matches"], judged=res)
    short = lambda p: ha.ref_to_uri(str(p)).rsplit("/", 1)[-1]
    return ({short(p) for p in res["matches"]},
            {short(p): x["reason"] for p, x in (res.get("not_judged") or {}).items()})


def _mark(base, who, equip, room):
    body = {"id": _ref(equip), **({"remove": ["clinical"]} if room == clinical.NOT_CLINICAL else {"set": {"clinical": room}})}
    return requests.patch(base + "/records", headers=who, json=body, timeout=30)


def test_an_unmarked_hospital_air_handler_gets_the_setback_rule_and_a_marked_one_does_not(app, served):
    """The acceptance test. Both of St Luke's AHUs run their fans around the clock: unmarked, both get the setback
    rule, and Today says the site looks like a hospital with no unit marked. An operator marks AHU-2 as serving an
    operating theatre; from the next pass AHU-2 is not judged by it (said why) while AHU-1 still is; AHU-2's page
    names the rule withheld there, the rule's page says "withheld on 1 clinical unit" with the reason, and Today no
    longer says none is marked. The change is in the record's edits, with who."""
    base, h = served
    got, _nj = _run(app)
    assert {"hosp.ahu1.sfs", "hosp.ahu2.sfs"} <= got, got
    today = requests.get(base + "/morning", params={"site": _uri("equip", "hosp")}, headers=h["operator"],
                         timeout=60).json()["clinical"]
    assert today["unmarked_hospital"] and today["looks_like_hospital"] == "its name", today
    assert "no unit here is marked as serving a clinical room" in today["says"]
    assert "does not mean there are none" in today["says"]
    before = requests.get(base + "/records/clinical", params={"id": _ref("hosp.ahu2")}, headers=h["operator"],
                          timeout=30).json()
    assert before["room_type"] == clinical.NOT_CLINICAL and not before["serves_clinical"] and before["can_mark"]

    r = _mark(base, h["operator"], "hosp.ahu2", "operating theatre")
    assert r.status_code == 200, r.text
    got, nj = _run(app)
    assert "hosp.ahu1.sfs" in got and "hosp.ahu2.sfs" not in got, got
    assert nj["hosp.ahu2.sfs"] == hs.REASON, nj

    unit = requests.get(base + "/records/clinical", params={"id": _ref("hosp.ahu2")}, headers=h["viewer"],
                        timeout=30).json()
    assert unit["room_type"] == "operating theatre" and unit["serves_clinical"], unit
    assert [x["rule_id"] for x in unit["withheld"]] == ["r-fan"] and unit["withheld"][0]["why"] == hs.REASON
    assert unit["says"].startswith("Serves clinical rooms (marked operating theatre)") and not unit["can_mark"]
    by_rule = requests.get(base + "/findings/by-rule", headers=h["viewer"], timeout=30).json()["withheld"]
    assert by_rule["r-fan"]["units"] == 1 and by_rule["r-fan"]["says"] == f"Withheld on 1 clinical unit: {hs.REASON}"
    today = requests.get(base + "/morning", params={"site": _uri("equip", "hosp")}, headers=h["admin"],
                         timeout=60).json()["clinical"]
    assert not today["unmarked_hospital"] and today["marked"] == 1 and today["says"].startswith(
        "1 of 2 units here is marked as serving clinical rooms"), today
    edits = requests.get(base + "/records/edits", params={"id": _ref("hosp.ahu2")}, headers=h["admin"],
                         timeout=30).json()
    assert "operator@example.com" in str(edits) and "operating theatre" in str(edits), edits


def test_a_room_type_is_one_of_the_list_and_only_operators_and_admins_set_it(app, served):
    base, h = served
    r = _mark(base, h["operator"], "hosp.ahu1", "not clinical please")
    assert r.status_code == 400 and "isolation room" in r.json()["error"], r.text
    assert _mark(base, h["viewer"], "hosp.ahu1", "general ward").status_code == 403
    assert _mark(base, h["office"], "hosp.ahu1", "general ward").status_code == 404  # another site's unit
    for room in clinical.ROOM_TYPES:
        assert _mark(base, h["admin"], "hosp.ahu1", room).status_code == 200
        assert clinical.room_type(app.backend.read_ids([oh.Ref(_ref("hosp.ahu1")[1:])])[0]) == room
    assert _mark(base, h["admin"], "hosp.ahu1", clinical.NOT_CLINICAL).status_code == 200
    assert clinical.room_type(app.backend.read_ids([oh.Ref(_ref("hosp.ahu1")[1:])])[0]) is None
    assert clinical.room_type({"clinical": oh.MARKER}) == clinical.ROOM_UNSAID  # an imported marker still counts


def test_a_reader_of_other_sites_learns_nothing_of_the_hospitals_units(app, served):
    base, h = served
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    mine = requests.get(base + "/records/clinical", params={"id": _ref("hosp.ahu2")}, headers=h["office"], timeout=30)
    none = requests.get(base + "/records/clinical", params={"id": "@no.such"}, headers=h["office"], timeout=30)
    assert mine.status_code == none.status_code == 404
    assert mine.json()["error"].replace(_ref("hosp.ahu2"), "X") == none.json()["error"].replace("@no.such", "X")
    assert requests.get(base + "/findings/by-rule", headers=h["office"], timeout=30).json()["withheld"] == {}
    assert requests.get(base + "/findings/by-rule", headers=h["admin"], timeout=30).json()["withheld"]["r-fan"][
        "units"] == 1


def test_a_finding_raised_before_its_unit_was_marked_is_kept_but_no_longer_advice(app, served):
    """At upgrade nothing is marked, so nothing changes. When a unit is marked, the finding its withheld rule raised
    before is kept (its row, events and evidence) but leaves the findings list and Today, costs nothing and says why
    on its own page; taking the mark off brings it back."""
    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    listed = lambda who: [f for f in requests.get(base + "/findings", params={"state": "all"},
                                                    headers=h[who], timeout=60).json()
                          if f["subject"] == _uri("equip", "hosp.ahu2")]
    (f,) = listed("admin")
    assert f["withheld"] is None and f["cost"]["costed"], f["cost"]
    assert _mark(base, h["admin"], "hosp.ahu2", "protective environment").status_code == 200
    assert listed("admin") == []
    one = requests.get(f"{base}/findings/{f['id']}", headers=h["admin"], timeout=60).json()
    assert one["withheld"].startswith(fx.WITHHELD) and hs.REASON in one["withheld"], one["withheld"]
    assert fx.costs(app, [one], time.time())[0] == {
        "costed": False, "why": "withheld: its unit is marked as serving clinical rooms"}
    assert fx.load(app, f["id"]) is not None  # kept
    today = requests.get(base + "/morning", params={"site": _uri("equip", "hosp")}, headers=h["admin"],
                         timeout=60).json()
    assert f["id"] not in [x["id"] for x in today["top"] + today["action_now"]]
    assert _mark(base, h["admin"], "hosp.ahu2", clinical.NOT_CLINICAL).status_code == 200
    assert [x["id"] for x in listed("admin")] == [f["id"]]


def test_a_repair_link_to_a_finding_on_a_unit_marked_later_gives_no_advice(app, served):
    """The holder of a repair link sent before the unit was marked: its page no longer says "Check first" (the rule's
    advice) nor what to bring, and tells them not to act on it, without saying why (the mark is the site's)."""
    from baler.single import findings_handoff as fh

    base, h = served
    now = time.time()
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid) VALUES "
                     "('r-fan', ?, 'm', 'warning', ?, 1)", (_uri("point", "hosp.ahu2.sfs"), now - 30 * H))
    fx.sync(app, now)
    with app.pool.connection() as conn:
        (fid,) = conn.execute("SELECT id FROM findings WHERE subject = ?", (_uri("equip", "hosp.ahu2"),)).fetchone()
    token, _link = fh.issue(app, fid, "Tom Tech", None, "x")
    before = requests.get(f"{base}/f/{token}", timeout=60).text
    assert "Check first" in before and fh.NO_ADVICE not in before
    assert _mark(base, h["admin"], "hosp.ahu2", "isolation room").status_code == 200
    after = requests.get(f"{base}/f/{token}", timeout=60).text
    assert "Check first" not in after and "What to bring" not in after and fh.NO_ADVICE in after
    assert "clinical" not in after.lower() and "isolation" not in after.lower()


def test_a_site_marked_by_its_building_type_needs_no_unit_marked():
    assert clinical.looks_like_hospital({"dis": "Harbour Offices"}) is None
    assert clinical.looks_like_hospital({"dis": "Northside Clinic"}) == "its name"
    assert clinical.looks_like_hospital({"dis": "B1", "primaryFunction": "Hospital (General Medical & Surgical)"}) == \
        "its building type"


# ------------------------------------------------------------------ discovery: no energy or setback rule skips it

def test_every_energy_or_setback_pack_rule_is_withheld_or_kept_with_a_reason(app):
    """Walk the real packs: every rule of the energy class, and every rule whose words advise less running, less air
    or a setback, is either an energy-saving rule (health_safety.ENERGY_SAVING: withheld on clinical units) or kept
    on them with a written reason (clinical.KEPT_ON_CLINICAL). A pack rule added later fails here by name until it
    is put in one of the two."""
    energy = {k for k, r in rule_packs.RULES.items() if fx.classify(app, {**r, "pack_rule": k}, k) == "energy"}
    assert energy, "no energy rule found in the packs"
    unplaced = sorted(energy - hs.ENERGY_SAVING - set(clinical.KEPT_ON_CLINICAL))
    assert not unplaced, f"energy rules neither withheld on clinical units nor kept there with a reason: {unplaced}"
    assert not hs.ENERGY_SAVING & set(clinical.KEPT_ON_CLINICAL)
    assert set(clinical.KEPT_ON_CLINICAL) <= set(rule_packs.RULES) and hs.ENERGY_SAVING <= set(rule_packs.RULES)
    worded = {k for k, r in rule_packs.RULES.items()
              if any(w in f"{r['name']} {r['description']}".lower() for w in clinical.SETBACK_WORDS)}
    assert not sorted(worded - hs.ENERGY_SAVING), f"setback rules not withheld: {sorted(worded - hs.ENERGY_SAVING)}"


def test_every_energy_saving_pack_rule_as_installed_goes_through_the_one_check(app):
    """Each ENERGY_SAVING pack rule, as the packs install it and as a copy of its text under another name, gives the
    withheld reason on a clinical unit (health_safety.withheld, the engine's gate), and reaches the marked unit where
    its filter does (clinical.rule_units: the same decision the rule's page counts from)."""
    for k in sorted(hs.ENERGY_SAVING):
        r = rule_packs.RULES[k]
        rule = {"id": k, "filter": r["filter"], "code": r["code"], "form": "frame", "lookback_min": r["lookback_min"]}
        assert hs.withheld(app, {**rule, "pack_rule": k}) == hs.REASON, k
        assert hs.withheld(app, rule) == hs.REASON, f"{k}: a copy of its text is judged on clinical units"
    record_rules = clinical.rule_units(app)
    assert record_rules["r-fan"]["why"] == hs.REASON
    assert record_rules["r-fan"]["units"] == {ha.uri_to_ref(_uri("equip", e)) for e in ("hosp.ahu1", "hosp.ahu2",
                                                                                         "office.ahu1")}


def _console_users(src: str) -> list[str]:
    """The functions (and lambdas, and the module's own top level) of `src` that touch the worker that runs code in
    any way: an attribute, a name or a string "console" (app.console.run, con = app.console; con.run(...),
    getattr(app, "console"), a run= passed on), without passing the gate's equipment (_hs_vars) or filtering the
    result through it (_hs_window) in the same function."""
    def touches(node) -> bool:
        return any(isinstance(n, ast.Attribute) and n.attr == "console" or isinstance(n, ast.Name) and n.id == "console"
                   or isinstance(n, ast.Constant) and isinstance(n.value, str) and "console" in n.value.split(".")
                   for n in ast.walk(node))

    tree = ast.parse(src)
    bad = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        calls = {getattr(n.func, "attr", getattr(n.func, "id", None)) for n in ast.walk(fn) if isinstance(n, ast.Call)}
        if touches(fn) and not calls & {"_hs_vars", "_hs_window"}:
            bad.append(getattr(fn, "name", f"lambda at line {fn.lineno}"))
    top = [n for n in tree.body if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import,
                                                          ast.ImportFrom))
           and not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant))]
    if any(touches(n) for n in top):
        bad.append("<module>")
    return bad


def test_every_place_the_engine_runs_rule_code_applies_the_gate():
    """Every function in alarms.py that touches the worker that runs code (console, however it is reached) passes the
    gate's equipment to it (_hs_vars) or filters its result through it (_hs_window): a new way to run a rule can't
    skip the check. The discovery is itself tested on the ways the review slipped past it."""
    src = Path(alarms.__file__).read_text(encoding="utf-8")
    bad = _console_users(src)
    assert not bad, f"runs rule code without the clinical gate: {bad}"
    for sneak in ("def f(app, code):\n    con = app.console\n    return con.run(code, None)\n",
                  "def f(app, code):\n    return getattr(app, 'console').run(code, None)\n",
                  "def f(app):\n    return lambda c: app.console.run(c, None)\n",
                  "RUN = App.console\n"):
        assert _console_users(src + "\n\n" + sneak), f"not caught: {sneak!r}"
    # ... and the gate covers points that belong to no unit: what it withholds is health_safety.protected (units,
    # marked sites and spaces, points whose site can't be found), never serving() alone (units only); the frame's
    # check reads each point's own id, unit, site and space; the window form's goes through health_safety.covers
    tree = ast.parse(src)
    fns = {fn.name: fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)}
    names = lambda fn: {getattr(n.func, "attr", getattr(n.func, "id", None))
                        for n in ast.walk(fn) if isinstance(n, ast.Call)}
    units_only = sorted(f for f, fn in fns.items() if "serving" in names(fn))
    assert not units_only, f"withholds on units only (serving), not on points of no unit (protected): {units_only}"
    assert "_protected" in names(fns["_hs_gate"]), "the gate's ids are not health_safety.protected"
    assert "covers" in names(fns["_hs_window"]), "the window form's check doesn't read a point's site"
    block = src[src.index('_hsg = set(globals().get("HS_EQUIPS")'):src.index("_fold(a, b, MODE")]
    for tag in ('"id"', '"equipRef"', '"siteRef"', '"spaceRef"'):
        assert tag in block, f"the frame's check doesn't read a point's {tag}"
    assert '"equipRef" in points' not in block, "the frame's check is skipped where no point has a unit"


def test_the_clinical_pages_in_a_browser(app, served):
    """tests/e2e/single_ui_clinical.js: Today says the hospital has no unit marked; the record editor's Room served
    marks AHU-2; its page then names the room and the rule withheld there, and the rule's page says on how many."""
    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_clinical.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 6, r.stdout
