"""QA B5, B6, B7 (an override's equip type, equip, portfolio ref and clear, checked), A11 (one meaning per status
code across the calc routes: 400 bad input, 404 not there, 409 a state conflict) and A5 (what a calc definition
takes, checked field by field). Each fails without its fix."""

from __future__ import annotations

import json
import math
import threading

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import test_single_calcs_params as P

from baler.single import calc_params, calcs
from baler.single.calcs import CalcError

app = P.app


def _stored(app, cid):
    with app.pool.connection() as conn:
        return conn.execute("SELECT param, scope, scope_ref, value FROM calc_params WHERE calc_id = ?", (cid,)).fetchall()


def test_an_override_for_an_equip_type_or_equip_the_calc_does_not_compute_is_refused_naming_what_it_does(app):
    cid = P.offset(app)  # targets: the three ahus
    with pytest.raises(CalcError, match=r"no equip type 'spaceship'.*\bahu\b"):
        calc_params.set_override(app, cid, "gain", "equipType", "spaceship", 2, P.WHO)
    with pytest.raises(CalcError, match=r"equip 's1.vav1' isn't one of Offset's targets.*s1.ahu1, s1.ahu2, s2.ahu1"):
        calc_params.set_override(app, cid, "gain", "equip", "s1.vav1", 2, P.WHO)  # an equip, not one of its targets
    assert _stored(app, cid) == []
    calc_params.set_override(app, cid, "gain", "equipType", "ahu", 2, P.WHO)
    calc_params.set_override(app, cid, "gain", "equip", "s1.ahu2", 3, P.WHO)
    assert len(_stored(app, cid)) == 2


def test_a_portfolio_override_with_a_ref_is_refused_not_made_everywhere(app):
    cid = P.offset(app)
    with pytest.raises(CalcError, match="a portfolio override applies everywhere: leave ref out"):
        calc_params.set_override(app, cid, "gain", "portfolio", "s1", 2, P.WHO)
    assert _stored(app, cid) == []
    calc_params.set_override(app, cid, "gain", "portfolio", "*", 2, P.WHO)
    calc_params.set_override(app, cid, "gain", "portfolio", None, 3, P.WHO)
    assert _stored(app, cid) == [("gain", "portfolio", "*", "3")]


@pytest.mark.parametrize("field,value", [("name", {"a": 1}), ("description", 5), ("targets", ["ahu"]),
                                         ("expr", True), ("refresh", 1e308), ("refresh", math.inf), ("reach", math.inf),
                                         ("unit", {"u": 1}), ("note", ["n"]), ("interval", {"1h": 1}),
                                         ("quality", [1]), ("quality", {"mask_faulted": "no"}), ("replace", "yes"),
                                         ("id", True), ("id", 1e308), ("name", "x" * 100_000)])
def test_a_definition_field_of_the_wrong_kind_is_refused_by_name(app, field, value):
    if field == "id":  # true was calc 1
        assert P.offset(app) == 1
    with pytest.raises(CalcError):
        calcs.parse({**P.OFFSET, field: value}) if field != "id" else calcs.save(app, {**P.OFFSET, field: value}, P.WHO)


@pytest.mark.parametrize("spec", [{"filter": {"a": 1}}, {"filter": "discharge", "unit": ["°F"]}, {"calc": [5]}])
def test_an_input_or_parameter_of_the_wrong_kind_is_refused(spec):
    with pytest.raises(CalcError, match="input 'dat'"):
        calcs.parse({**P.OFFSET, "inputs": {"dat": spec}})
    for p in ({"default": 1e308}, {"default": 1, "min": 2**64}, {"default": 1, "doc": {"d": 1}},
              {"type": "text", "default": "x" * 100_000}):
        with pytest.raises(CalcError, match="parameter 'gain'"):
            calcs.parse({**P.OFFSET, "params": {"gain": p}})


@pytest.fixture
def served(app):
    import requests

    from baler.single.app import make_server

    cid = P.offset(app)
    assert calcs.save(app, {**P.OFFSET, "id": cid, "expr": "dat * gain + 1"}, P.WHO)["state"] == "pending"  # version 2
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    t = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"})
    s = requests.Session()
    s.headers.update({"Authorization": "Bearer " + t.json()["token"]})
    try:
        yield app, s, base, cid
    finally:
        srv.shutdown()


def test_clear_is_exactly_true_and_takes_no_value(served):
    app, s, base, cid = served
    url = f"{base}/calcs/{cid}/params"
    body = {"param": "gain", "scope": "equip", "ref": "s1.ahu2", "reason": "qa"}
    assert s.post(url, json={**body, "value": 2}).status_code == 200
    for clear in ("yes", 1, "true", {"x": 1}):
        r = s.post(url, json={**body, "clear": clear})
        assert r.status_code == 400 and "clear is true" in r.json()["error"], (clear, r.text)
    r = s.post(url, json={**body, "clear": True, "value": 5})
    assert r.status_code == 400 and "no value" in r.json()["error"]
    assert [x[3] for x in _stored(app, cid)] == ["2"]  # still set
    assert s.post(url, json={**body, "clear": True}).status_code == 200 and _stored(app, cid) == []
    r = s.post(url, json={**body, "clear": True})  # nothing set there now
    assert r.status_code == 404 and "no override of gain" in r.json()["error"]
    assert s.post(url, json={**body, "clear": False, "value": 3}).status_code == 200


def test_status_codes_mean_one_thing_across_the_calc_routes(served):
    app, s, base, cid = served
    c = f"{base}/calcs/{cid}"
    # 404: what the request names isn't there
    assert s.post(f"{base}/calcs/deleted/{cid}/restore", json={"reason": "qa"}).status_code == 404  # not deleted
    assert s.post(f"{base}/calcs", json={**P.OFFSET, "id": 999}).status_code == 404
    assert s.post(f"{base}/calcs/bind", json={**P.OFFSET, "id": 999}).status_code == 404
    r = s.post(f"{c}/check", json={"target": "urn:equip:nowhere"})
    assert r.status_code == 404 and "no target" in r.json()["error"]
    r = s.post(f"{c}/judge-again", json={"span": 999})
    assert r.status_code == 404 and "no span 999" in r.json()["error"]
    with app.pool.connection() as conn:  # and nothing audited for it
        assert not conn.execute("SELECT 1 FROM calc_audit WHERE action = 'judge-again'").fetchone()
    assert s.get(f"{c}/diff?version=99").status_code == 404
    assert s.get(f"{c}/versions/99").status_code == 404
    r = s.get(f"{c}/explain", params={"target": "nowhere", "at": "2026-06-01"})
    assert r.status_code == 404 and "no target 'nowhere'" in r.json()["error"]
    # 409: there, but not in the state asked for
    assert s.get(f"{c}/versions/1").status_code == 409  # nothing staged for the current version
    # 400: input it can't take
    assert s.get(f"{c}/quality?start=abc").status_code == 400
    assert s.get(f"{c}/quality?end=1e308").status_code == 400
    assert s.delete(f"{c}?force=maybe&reason=qa").status_code == 400 and calcs.get(app, cid)
    assert s.post(f"{c}/versions/2/accept", json={"override": "yes", "reason": "qa"}).status_code == 400
    assert s.post(f"{c}/versions/1/rollback", json={"replace": 1, "reason": "qa"}).status_code == 400
    r = s.post(f"{c}/switch", data=json.dumps({"on": "yes"}), headers={"Content-Type": "application/json"})
    assert r.status_code == 400
