"""Signed Windrow commands, Baler's side (baler.command_sign, baler.single.command_keys; item 8a, part 7).

Every command Baler sends on cmd/<site>/<instance>/... carries a MAC under that instance's key, a counter and a
time. These tests check what goes on the wire with a verifier written here from the documented format (not
Baler's own code), so they also pin the format. Windrow's refusals are in test_single_writes_windrow.py (the
real Windrow) and in Windrow's tests/test_command_auth.py."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest

pytest.importorskip("amqtt")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from test_single_writes import SP, _ref, bare, site  # noqa: F401 - fixtures

ADMIN = "admin@example.com"

# one vector, also in Windrow's tests/test_command_auth.py: key bytes 0..31, id ck_00000001
VECTOR_KEY = "ck_00000001.AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
VECTOR_CMD = {"action": "point_write", "topic": "fbf/site-a/ahu-1/zone-sp", "value": 65, "priority": 8,
              "request_id": "r-1", "expires_at": 1797840060.5}
VECTOR_MAC = "16be11601cf6d997e4aa77936f0f4110c0bde5644aa40cfa7bd3de7c8d480355"


def _verify(key_text: str | None, topic: str, site_id: str, instance: str, cmd: dict) -> bool:
    """The receiver's MAC check, from the format as documented."""
    if not key_text or not isinstance(cmd.get("sig"), dict):
        return False
    kid, _, b64 = key_text.partition(".")
    key = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
    sig = cmd["sig"]
    body = json.dumps({k: v for k, v in cmd.items() if k != "sig"}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode()
    head = "\n".join(["baler-cmd-v1", topic, site_id, instance, cmd["action"], sig["kid"], str(sig["ctr"]),
                      str(sig["ts"])]) + "\n"
    want = hmac.new(key, head.encode() + body, hashlib.sha256).hexdigest()
    return sig["v"] == 1 and sig["kid"] == kid and hmac.compare_digest(sig["mac"], want)


def _admin(hdr):
    return hdr(ADMIN)


def _write(base, hdr, value):
    return requests.post(base + "/writes", headers=hdr(), json={"point": _ref(SP), "value": value, "level": 8,
                                                                "minutes": 10, "reason": "signed"})


def test_the_format_matches_the_documented_vector():
    from baler import command_sign

    kid, key = command_sign.decode_key(VECTOR_KEY)
    signed = command_sign.sign(key, kid, 7, 1797840000123, "cmd/site-a/w1/write", "site-a", "w1", VECTOR_CMD)
    assert signed["sig"] == {"v": 1, "kid": "ck_00000001", "ctr": 7, "ts": 1797840000123, "mac": VECTOR_MAC}
    assert _verify(VECTOR_KEY, "cmd/site-a/w1/write", "site-a", "w1", signed)
    assert command_sign.verify_mac(key, kid, "cmd/site-a/w1/write", "site-a", "w1", signed)
    # bound to the topic, the instance and the body
    assert not _verify(VECTOR_KEY, "cmd/site-a/w2/write", "site-a", "w1", signed)
    assert not _verify(VECTOR_KEY, "cmd/site-a/w1/write", "site-a", "w2", signed)
    assert not _verify(VECTOR_KEY, "cmd/site-a/w1/write", "site-a", "w1", {**signed, "value": 50})


def test_a_command_is_signed_for_its_instance_with_a_rising_counter_and_the_time(site):  # noqa: F811
    _app, base, hdr, win = site
    for v in (65, 66):
        r = _write(base, hdr, v)
        assert r.status_code == 200, r.text
    writes = [(t, c) for t, c in zip(win.topics, win.seen) if c["action"] == "point_write"]
    assert len(writes) == 2
    for topic, cmd in writes:
        assert _verify(win.key, topic, "site-a", "w1", cmd), cmd
        assert abs(cmd["sig"]["ts"] / 1000 - time.time()) < 30
    assert writes[1][1]["sig"]["ctr"] > writes[0][1]["sig"]["ctr"]


def test_a_key_from_another_site_does_not_verify(site):  # noqa: F811
    _app, base, hdr, win = site
    other = requests.post(base + "/writes/keys", headers=_admin(hdr), json={"site": "site-b", "instance": "w1"})
    assert other.status_code == 201, other.text
    assert _write(base, hdr, 64).status_code == 200
    topic, cmd = win.topics[-1], win.seen[-1]
    assert _verify(win.key, topic, "site-a", "w1", cmd)
    assert not _verify(other.json()["key"], topic, "site-a", "w1", cmd)
    assert not _verify(other.json()["key"], topic.replace("site-a", "site-b"), "site-b", "w1", cmd)


def test_after_rotation_the_old_key_fails(site):  # noqa: F811
    _app, base, hdr, win = site
    old = win.key
    new = requests.post(base + "/writes/keys", headers=_admin(hdr), json={"site": "site-a", "instance": "w1"})
    assert new.status_code == 201, new.text
    new = new.json()["key"]
    assert new != old and new.partition(".")[0] != (old or "").partition(".")[0]
    assert _write(base, hdr, 63).status_code == 200
    topic, cmd = win.topics[-1], win.seen[-1]
    assert _verify(new, topic, "site-a", "w1", cmd)
    assert not _verify(old, topic, "site-a", "w1", cmd)
    keys = requests.get(base + "/writes/keys", headers=_admin(hdr)).json()
    mine = [k for k in keys if (k["site"], k["instance"]) == ("site-a", "w1")]
    assert [k["revoked_at"] is None for k in mine] == [True, False]  # newest first: one live key
    assert not any("key" in k for k in keys)
    text = json.dumps(keys) + requests.get(base + "/health").text
    assert old.partition(".")[2] not in text and new.partition(".")[2] not in text


def test_a_revoked_instance_is_sent_nothing(site):  # noqa: F811
    _app, base, hdr, win = site
    r = requests.post(base + "/writes/keys/revoke", headers=_admin(hdr), json={"site": "site-a", "instance": "w1"})
    assert r.status_code == 200 and r.json()["revoked"] == 1, r.text
    before = len(win.seen)
    r = _write(base, hdr, 62)
    assert r.status_code != 200 and "command key" in r.text, r.text
    time.sleep(0.5)
    assert len(win.seen) == before


def test_only_an_admin_manages_command_keys(site):  # noqa: F811
    _app, base, hdr, _win = site
    for method, path in (("get", "/writes/keys"), ("post", "/writes/keys"), ("post", "/writes/keys/revoke")):
        r = getattr(requests, method)(base + path, headers=hdr(), json={"site": "site-a", "instance": "w1"})
        assert r.status_code == 403, (path, r.status_code, r.text)


def test_enrolling_a_windrow_device_issues_its_key_once_and_deleting_it_revokes_it(bare):  # noqa: F811
    app, base, hdr, _win = bare
    r = requests.post(base + "/auth/users", headers=_admin(hdr),
                      json={"email": "windrow@site-c", "role": "device", "instance": "w9"})
    assert r.status_code == 201, r.text
    got = r.json()
    key = got["command_key"]
    assert got["instance"] == "w9" and key.startswith("ck_")
    keys = requests.get(base + "/writes/keys", headers=_admin(hdr)).json()
    row = next(k for k in keys if (k["site"], k["instance"]) == ("site-c", "w9"))
    assert row["kid"] == key.partition(".")[0] and row["account"] == "windrow@site-c" and row["revoked_at"] is None
    users = requests.get(base + "/auth/users", headers=_admin(hdr)).text
    with app.pool.connection() as conn:
        audit = json.dumps(conn.execute("SELECT event, target, before, after FROM access_audit").fetchall())
    assert row["kid"] in audit and key.partition(".")[2] not in users + audit  # the audit names the key id only
    # an instance only for a Windrow device named <name>@<site>
    bad = requests.post(base + "/auth/users", headers=_admin(hdr),
                        json={"email": "ops@example.com", "role": "operator", "instance": "w9"})
    assert bad.status_code == 400 and not app.accounts.get_user_by_email("ops@example.com")
    gone = requests.delete(base + f"/auth/users/{got['id']}", headers=_admin(hdr))
    assert gone.status_code == 200, gone.text
    keys = requests.get(base + "/writes/keys", headers=_admin(hdr)).json()
    assert next(k for k in keys if k["kid"] == row["kid"])["revoked_at"] is not None


def test_a_restored_database_still_signs_above_what_windrow_accepted(site):  # noqa: F811
    """Review: the counter was the stored one plus one, so a database restored from a backup taken N commands ago
    signed N commands Windrow refuses as replayed. It is now never below the time in ms."""
    app, base, hdr, win = site
    assert _write(base, hdr, 65).status_code == 200
    first = win.seen[-1]["sig"]["ctr"]
    with app.pool.connection() as conn:  # as a restore from an older backup leaves it
        conn.execute("UPDATE command_keys SET counter = 0 WHERE revoked_at IS NULL")
    assert _write(base, hdr, 66).status_code == 200
    assert win.seen[-1]["sig"]["ctr"] > first
    assert _verify(win.key, win.topics[-1], "site-a", "w1", win.seen[-1])


@pytest.mark.parametrize("bad", ["s1\nw1", "s1\tw1", "s1\x00", "s1\x7f", "s1\u2028x"])
def test_a_site_or_instance_with_a_control_character_is_refused(site, bad):  # noqa: F811
    _app, base, hdr, _win = site
    for body in ({"site": bad, "instance": "w1"}, {"site": "site-a", "instance": bad}):
        r = requests.post(base + "/writes/keys", headers=_admin(hdr), json=body)
        assert r.status_code == 400, (body, r.status_code, r.text)
