"""Bad input on every write route (QA A1, and writes QA item 5): whatever the body or
Content-Length, the server answers - 4xx with an error in plain words, never a dropped
connection and never a 500 - and a bug that does slip through is a JSON 500 with a
request id the caller can quote.

Every POST/PATCH/DELETE route the UI's server offers (test_single_roles.WRITES, which a
test there keeps complete) gets: a body that isn't JSON, JSON that isn't an object (a list,
a string, a number, null), bytes that aren't UTF-8, NaN and Infinity, an object whose
values are all the wrong type, and a Content-Length that is not a number or is negative.
Sent as an admin, so the role check doesn't stop it first."""

from __future__ import annotations

import http.client
import json
from urllib.parse import urlsplit

import pytest
from test_single_roles import WRITES, server  # noqa: F401 - server is a fixture

requests = pytest.importorskip("requests")

BODIES = {
    "not JSON": b"{not json",
    "a list": b"[1, 2]",
    "a string": b'"text"',
    "a number": b"42",
    "null": b"null",
    "not UTF-8": b"\xff\xfe\x00{",
    "NaN and Infinity": b'{"value": NaN, "level": Infinity, "minutes": -Infinity}',
}
UI_WRITES = [w for w in WRITES if not w[1].startswith("/api/")]


def _send(base, token, method, path, body: bytes | None, length: str | None = None):
    """(status, parsed JSON or the raw text). Raises if the server drops the connection."""
    u = urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
    try:
        conn.putrequest(method, path)
        conn.putheader("Authorization", f"Bearer {token}")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", length if length is not None else str(len(body or b"")))
        conn.endheaders()
        if body and length is None:
            conn.send(body)
        resp = conn.getresponse()
        raw = resp.read()
        try:
            return resp.status, json.loads(raw)
        except ValueError:
            return resp.status, raw.decode("utf-8", "replace")
    finally:
        conn.close()


def _wrong_types(sample) -> dict:
    """The route's own sample body with every value of the wrong kind."""
    keys = list(sample) if isinstance(sample, dict) else ["point", "value"]
    return {k: [{"nested": []}] for k in keys}


@pytest.mark.parametrize(("method", "path", "sample", "least"), UI_WRITES, ids=[f"{m} {p}" for m, p, _, _ in UI_WRITES])
def test_bad_bodies_get_a_plain_4xx(server, method, path, sample, least):  # noqa: F811
    base, tokens, _ = server
    bodies = {**BODIES, "values of the wrong type": json.dumps(_wrong_types(sample)).encode()}
    bad = []
    for what, body in bodies.items():
        try:
            status, got = _send(base, tokens["admin"], method, path, body)
        except (ConnectionError, http.client.HTTPException) as exc:
            bad.append(f"{what}: the connection dropped ({exc!r})")
            continue
        # 503 (Windrow off, say) is an honest answer; any other 5xx is a bug
        if status in (500, 502, 504) or (status >= 400 and not (isinstance(got, dict) and got.get("error"))):
            bad.append(f"{what}: {status} {str(got)[:200]}")
    for what, length in (("Content-Length abc", "abc"), ("Content-Length -5", "-5")):
        try:
            status, got = _send(base, tokens["admin"], method, path, None, length)
        except (ConnectionError, http.client.HTTPException) as exc:
            bad.append(f"{what}: the connection dropped ({exc!r})")
            continue
        if status != 400 or "Content-Length" not in str(got):
            bad.append(f"{what}: {status} {str(got)[:200]}")
    assert not bad, f"{method} {path}:\n" + "\n".join(bad)


def test_login_with_a_body_that_isnt_an_object(server):  # noqa: F811
    """QA A1: a list for a login dropped the connection. Unauthenticated, too."""
    base, _, _ = server
    for body, says in ((b"[1]", "must be a JSON object"), (b"{oops", "isn't valid JSON"), (b'"me"', "must be a JSON object")):
        r = requests.post(base + "/auth/login", data=body, headers={"Content-Type": "application/json"})
        assert r.status_code == 400 and says in r.json()["error"], (body, r.status_code, r.text)
    r = requests.post(base + "/auth/login", json={"email": ["x"], "password": {"a": 1}})
    assert r.status_code in (400, 401) and r.json().get("error"), r.text


def test_a_bug_is_a_json_500_with_a_request_id(server, monkeypatch, capsys):  # noqa: F811
    """A route that raises something unexpected: JSON, a request id in the body and a header, the
    traceback in the server's log under the same id - not a dropped connection."""
    from baler.single.accounts import SingleAccounts

    base, tokens, _ = server

    def boom(*a, **k):
        raise RuntimeError("deliberate")
    monkeypatch.setattr(SingleAccounts, "create_api_key", boom)
    r = requests.post(base + "/auth/api-keys", headers={"Authorization": f"Bearer {tokens['admin']}"},
                      json={"name": "k", "role": "viewer"})
    assert r.status_code == 500, r.text
    rid = r.json()["request_id"]
    assert r.headers["X-Request-Id"] == rid and rid in r.json()["error"] and "deliberate" not in r.text
    assert f"error {rid}: POST /auth/api-keys" in capsys.readouterr().err


HAYSTACK_OPS = ["about", "read", "nav", "hisRead", "hisWrite", "pointWrite", "watchSub", "watchPoll", "invokeAction", "ops"]


def _err_grid(got) -> bool:
    """A Hayson error grid: meta has err and dis."""
    meta = got.get("meta", {}) if isinstance(got, dict) else {}
    return "err" in meta and bool(meta.get("dis"))


@pytest.mark.parametrize("op", HAYSTACK_OPS)
def test_haystack_posts_with_bad_bodies_get_an_error_grid(server, op):  # noqa: F811
    """QA C3: malformed bodies get an error grid (Haystack's own way of saying no), a body of a type
    it can't read 415, and a bad Content-Length 400 - none drops the connection or answers 500."""
    base, tokens, _ = server
    bad = []
    for ctype in ("application/json", "text/zinc"):
        for what, body in BODIES.items():
            u = urlsplit(base)
            conn = http.client.HTTPConnection(u.hostname, u.port, timeout=30)
            try:
                conn.request("POST", f"/api/{op}", body=body, headers={
                    "Authorization": f"Bearer {tokens['admin']}", "Content-Type": ctype, "Accept": "application/json"})
                resp = conn.getresponse()
                raw = resp.read()
            except (ConnectionError, http.client.HTTPException) as exc:
                bad.append(f"{ctype} {what}: the connection dropped ({exc!r})")
                continue
            finally:
                conn.close()
            try:
                got = json.loads(raw)
            except ValueError:
                got = raw.decode("utf-8", "replace")
            if resp.status != 200 or not _err_grid(got):
                bad.append(f"{ctype} {what}: {resp.status} {str(got)[:160]}")
    assert not bad, f"POST /api/{op}:\n" + "\n".join(bad)


def test_haystack_refuses_what_it_cant_read(server):  # noqa: F811
    base, tokens, _ = server
    hdr = {"Authorization": f"Bearer {tokens['admin']}"}
    r = requests.post(base + "/api/read", data=b"\x89PNG....", headers={**hdr, "Content-Type": "image/png"})
    assert r.status_code == 415 and "text/zinc" in r.text, (r.status_code, r.text)
    for length in ("abc", "-5"):
        status, got = _send(base, tokens["admin"], "POST", "/api/read", None, length)
        assert status == 400 and "Content-Length" in str(got), (length, status, got)
    # a body that does parse still works, with or without a Content-Type
    r = requests.post(base + "/api/read", data=b'ver:"3.0"\nfilter\n"site"\n', headers={**hdr, "Content-Type": "text/zinc"})
    assert r.status_code == 200 and "err" not in r.text.split("\n")[0], r.text[:200]
    r = requests.post(base + "/api/read", data=b'ver:"3.0"\nfilter\n"site"\n', headers=hdr)
    assert r.status_code == 200 and "err" not in r.text.split("\n")[0], r.text[:200]
