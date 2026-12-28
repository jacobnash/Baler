"""#403's discovery walker: every place that states a unit's health, found from the route table (every GET route
the app registers) and Haystack's op table (ha.OPS, every read op), driven with a failed-rule fixture, and judged by effect: what each
response says. No surface may call a unit of the fixture healthy, "not happening now" or a point "ok", and every
statement of such a unit's health must name the rule that could not check it.

The fixture: four AHUs, both rules that apply to them failed (a calc named WALKER, failed as a whole, out of memory;
the loop rule r-hc, failed with a ZeroDivisionError), one finding open on AHU e1. A surface added later that states
a unit's health without the one definition (unit_health) says "Healthy" or carries no rule: the walk fails."""

from __future__ import annotations

import json
import threading
import time
from urllib.parse import quote

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_findings import RULE, SITE, H, uri
from test_single_routes import _examples
from test_single_unit_health import OOM, UNITS, build, calc_ran, equip, loop_ran

from baler import haystack_api as ha

PW = "correct-horse-9"
WALKER = "Walker Sentinel Flatline"
SENTINELS = (WALKER, RULE["name"])
# what calls a unit (or a point) judged and clean: no surface may say it of the fixture
CLEAN = ("Healthy", "not happening now", "Fault, not now", "Stopped 20", "stopped 20")  # #472: "Stopped <time>"
HEALTH_KEYS = ("state", "words", "state_word", "now_words", "sentence", "curStatus", "curErr", "reason")


@pytest.fixture(scope="module")
def walked(tmp_path_factory):
    from baler.single import findings as fx
    from baler.single import point_status
    from baler.single.app import make_server

    mp = pytest.MonkeyPatch()
    mp.setattr(point_status, "TTL", 0.0)
    now = time.time()
    a, c = build(tmp_path_factory.mktemp("walker"), now=now, name=WALKER)
    with a.pool.connection() as conn:
        conn.execute("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, inputs_valid, inputs_why) "
                     "VALUES ('r-hc', ?, 'm', 'warning', ?, 1, 'reporting')", (uri("alpha.e1.hv"), now - 2 * H))
    fx.sync(a, now)
    with a.pool.connection() as conn:  # the reporting rule, moved to a calc as on the instance, failing too
        conn.execute("UPDATE calc_versions SET definition = json_set(definition, '$.pack_rule', 'sensor_stale') "
                     "WHERE calc_id = ?", (c,))
    calc_ran(a, c, now - 60, "*: " + OOM)
    loop_ran(a, now - 60, "ZeroDivisionError: division by zero")
    a.accounts.create_user("admin@example.com", PW, "admin")
    mp.setattr(a.accounts, "hold", lambda h, email=None: 0)
    srv = make_server(a, "127.0.0.1", 0)  # a free port: never one another run holds
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}, timeout=30).json()
    hdr = {"Authorization": f"Bearer {tok['token']}"}
    fid = _fid(a, now)
    site = quote(SITE["alpha"])
    q = (f"?site={site}&filter={quote('point and his')}&range=today&state=all&id={quote('@' + ha.uri_to_ref(uri('alpha.e1.dat')))}"
         f"&equip={quote(equip('e1'))}")
    out = {}
    for m, _prefix, _fn, _pats, templates in list(a.routes):
        if m != "GET":
            continue
        for t in templates or (_prefix,):
            for p in _examples(t.replace("{n}", str(fid))):
                if p.startswith(("/auth/", "/static", "/ui/")) or p.endswith((".js", ".css", ".html", ".png")):
                    continue
                try:
                    r = requests.get(base + p + q, headers=hdr, timeout=120)
                except requests.RequestException as exc:
                    out[(t, p)] = (0, f"request failed: {exc}")
                    continue
                out[(t, p)] = (r.status_code, r.text)
    # Haystack's ops (served beside the route table, from ha.OPS): each read op, as Hayson JSON
    for name, _doc in ha.OPS:
        if name in ha.WRITE_OPS:
            continue
        p = f"/api/{name}"
        try:
            r = requests.get(base + p + q, headers={**hdr, "Accept": "application/json"}, timeout=120)
        except requests.RequestException as exc:
            out[(p, p)] = (0, f"request failed: {exc}")
            continue
        out[(p, p)] = (r.status_code, r.text)
    yield {"app": a, "out": out, "fid": fid, "base": base}
    srv.shutdown()
    a.close()
    mp.undo()


def _fid(a, now):
    from baler.scope import EVERYTHING
    from baler.single import findings as fx

    return next(f["id"] for f in fx.listing(a, EVERYTHING, SITE["alpha"], "all", now) if f["subject"] == equip("e1"))


NAMES = {f"AHU {e}" for e in UNITS} | {equip(e) for e in UNITS} | {uri(f"alpha.{e}.{p}") for e in UNITS
                                                                     for p in ("hv", "dat")}
NAMES |= {ha.uri_to_ref(n) for n in set(NAMES)} | {"@" + ha.uri_to_ref(n) for n in set(NAMES)}


def _about_fixture(d: dict) -> bool:
    """A dict that names one of the fixture's units or points (by URI, ref or name), or a finding about one."""
    for k in ("equip", "subject", "dis", "id", "point_ref", "equip_dis", "what", "uri"):
        v = d.get(k)
        v = v.get("val") if isinstance(v, dict) else v
        if isinstance(v, str) and (v in NAMES or v.lstrip("r:@") in NAMES):
            return True
    return False


def _statements(node, path=""):
    """(path, dict) for every dict in a JSON answer that states the health of a fixture unit or point."""
    if isinstance(node, list):
        for i, x in enumerate(node):
            yield from _statements(x, f"{path}[{i}]")
    elif isinstance(node, dict):
        if _about_fixture(node) and any(k in node for k in HEALTH_KEYS):
            yield path, node
        for k, v in node.items():
            yield from _statements(v, f"{path}.{k}")


def _judge(t, p, code, text) -> tuple[list[str], list[str]]:
    """(problems, statements found) for one route's answer."""
    bad, found = [], []
    if code == 500:  # a 503 (a connector not running) is an honest answer
        return [f"{t} {p}: {code}: {text[:200]}"], found
    if any(n in text for n in NAMES) and "Healthy" in text:
        bad.append(f"{t} {p}: says Healthy beside a unit of the fixture")
    try:
        body = json.loads(text)
    except ValueError:
        return bad, found
    for where, d in _statements(body):
        found.append(p)
        said = " ".join(str(d.get(k) or "") for k in HEALTH_KEYS if k != "curStatus")
        if d.get("state") == "healthy" or d.get("curStatus") == "ok" or any(w in said for w in CLEAN):
            bad.append(f"{t} {p}{where}: calls it judged and clean: {said[:300]}")
        elif d.get("curStatus") is not None and "doesn't cover this point" in str(d.get("curErr") or ""):
            pass  # a point no reporting rule applies to: unknown, and it says so (no rule failed for it)
        elif (d.get("state") in ("healthy", "fault", "fault_earlier", "not_judged") or any(
                k in d for k in ("words", "state_word", "now_words", "curErr"))) and not any(s in said for s in SENTINELS):
            bad.append(f"{t} {p}{where}: states its health without the rule that could not check it: {said[:300]}")
    # a census anywhere: no unit of this all-failed site is healthy, and its parts add up
    for where, d in _census(body):
        found.append(p)
        if d.get("healthy") or d.get("judged"):
            bad.append(f"{t} {p}{where}: counts units healthy or judged: {d}")
    return bad, found


def _census(node, path=""):
    if isinstance(node, list):
        for i, x in enumerate(node):
            yield from _census(x, f"{path}[{i}]")
    elif isinstance(node, dict):
        if "units" in node and isinstance(node.get("units"), int) and ("healthy" in node or "judged" in node):
            yield path, node
        for k, v in node.items():
            yield from _census(v, f"{path}.{k}")


def test_every_surface_that_states_a_units_health_says_not_judged_with_the_rule(walked):
    problems, found = [], []
    for (t, p), (code, text) in sorted(walked["out"].items()):
        b, f = _judge(t, p, code, text)
        problems += b
        found += f
    assert not problems, "\n".join(problems)
    surfaces = sorted(set(found))
    print("\nroutes stating a unit's or a point's health:", *surfaces, sep="\n  ")
    # what the walk found must include each kind the brief names: Today (census, header, Every unit, the fault
    # flag), the findings list and one finding's header, and Haystack's read (curStatus): else it walked nothing
    for need in ("/morning", "/findings", f"/findings/{walked['fid']}", "/api/read"):
        assert need in surfaces, (need, surfaces)


def test_no_route_answers_a_500_with_a_rule_that_cannot_be_read(walked):
    """The reader raising (caveat i) is never a 500: a rule whose targets filter no longer reads, failed whole."""
    a = walked["app"]
    with a.pool.connection() as conn:
        cid = conn.execute("SELECT id FROM calcs").fetchone()[0]
        d = json.loads(conn.execute("SELECT definition FROM calc_versions WHERE calc_id = ?", (cid,)).fetchone()[0])
        conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ?",
                     (json.dumps({**d, "targets": "point and (("}), cid))
    try:
        hdr = {"Authorization": "Bearer " + requests.post(walked["base"] + "/auth/login", json={
            "email": "admin@example.com", "password": PW}, timeout=30).json()["token"]}
        r = requests.get(walked["base"] + f"/morning?site={quote(SITE['alpha'])}", headers=hdr, timeout=120)
        assert r.status_code == 200, r.text[:500]
        units = r.json()["units"]
        assert {u["state"] for u in units} == {"not_judged"} and all(WALKER in u["words"] for u in units), units
    finally:
        with a.pool.connection() as conn:
            conn.execute("UPDATE calc_versions SET definition = ? WHERE calc_id = ?", (json.dumps(d), cid))
