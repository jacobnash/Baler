"""QA C6 and built-in HTTPS, through the real single-node server.

- HTTP/1.1: a client's connection is kept for its next request (it was HTTP/1.0, closed after every
  response: 247 one-day hisReads took 10.8 s across QA's network, mostly connection set-up). A body
  the route never read (a 404, a 401, an unknown op) can't be taken for the next request; a kept
  connection that goes quiet is closed after BALER_KEEPALIVE_S.
- gzip when Accept-Encoding allows it (q=0 refuses), on JSON, the UI's files and Haystack grids; not
  on small bodies. A streamed grid is gzipped as it goes.
- HTTPS: --tls-cert/--tls-key or a self-signed certificate made once in DATA/tls; keep-alive over it;
  a client that connects and never handshakes doesn't hold up anyone else; a renewed certificate is
  served without a restart; plain HTTP to the TLS port doesn't stop the server.
"""

from __future__ import annotations

import gzip
import http.client
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

PW = "http11-password-1"


def _recs():
    m = oh.MARKER
    return [
        {"id": oh.Ref("site-1"), "site": m, "dis": "Site", "tz": "New_York"},
        {"id": oh.Ref("ahu-1"), "equip": m, "ahu": m, "dis": "AHU-1", "siteRef": oh.Ref("site-1")},
        {"id": oh.Ref("dat"), "point": m, "his": m, "temp": m, "sensor": m, "air": m, "discharge": m,
         "kind": "Number", "unit": "°F", "dis": "DAT", "equipRef": oh.Ref("ahu-1"), "siteRef": oh.Ref("site-1")},
    ]


def _start(tmp, monkeypatch=None, **tls):
    from baler.haystack_import import import_records
    from baler.single import tls as tls_mod
    from baler.single.app import App, make_server

    app = App(tmp, graph_in_memory=True)
    import_records(app.store, _recs(), "t")
    app.accounts.create_user("admin@example.com", PW, "admin")
    server = make_server(app, "127.0.0.1", 0)
    cert = None
    if tls:
        cert, key = tls_mod.self_signed(app.data, ["localhost", "127.0.0.1"]) if tls.get("self_signed") \
            else (tls["cert"], tls["key"])
        tls_mod.wrap(server, tls_mod.Context(cert, key))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return app, server, server.server_address[1], cert


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import os

    os.environ["BALER_KEEPALIVE_S"] = "1"  # read when the handler class is made
    try:
        app, server, port, _ = _start(tmp_path_factory.mktemp("http11"))
    finally:
        del os.environ["BALER_KEEPALIVE_S"]
    base = f"http://127.0.0.1:{port}"
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": PW}).json()["token"]
    # a day of one-minute history for the DAT: 1,440 rows, a body well worth compressing
    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    rows = [{"ts": now - timedelta(minutes=i), "val": oh.Number(55 + (i % 37) / 10, "°F")} for i in range(1440)]
    g = oh.Grid(meta={"id": oh.Ref("t:dat")}, cols=[oh.Col("ts"), oh.Col("val")], rows=rows)
    ids = {str(r["dis"]): r["id"].id for r in oh.decode_grid(requests.get(
        base + "/api/read?filter=point", headers={"Authorization": f"Bearer {tok}", "Accept": "text/zinc"}).text).rows}
    g.meta["id"] = oh.Ref(ids["DAT"])
    r = requests.post(base + "/api/hisWrite", data=oh.encode_grid(g, "zinc").encode(),
                      headers={"Authorization": f"Bearer {tok}", "Content-Type": "text/zinc", "Accept": "text/zinc"})
    assert r.status_code == 200 and " err" not in r.text.split("\n")[0], r.text[:300]
    yield port, tok, ids["DAT"]
    server.shutdown()
    app.close()


def _conn(port):
    return http.client.HTTPConnection("127.0.0.1", port, timeout=10)


def _his(pid):
    d = datetime.now(timezone.utc).date()
    return f'ver:"3.0"\nid,range\n@{pid},"{d - timedelta(days=2)},{d + timedelta(days=1)}"\n'.encode()


# --------------------------------------------------------------------------- HTTP/1.1 keep-alive


def test_a_connection_is_kept_for_the_next_request(srv):
    port, tok, pid = srv
    c = _conn(port)
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "text/zinc", "Accept": "text/zinc"}
    socks = set()
    for _ in range(5):
        c.request("POST", "/api/hisRead", body=_his(pid), headers=hdr)
        r = c.getresponse()
        assert r.version == 11 and r.status == 200
        assert r.getheader("Connection") != "close"
        body = r.read()
        assert body.count(b"\n") > 1000
        socks.add(id(c.sock))
    assert len(socks) == 1 and c.sock is not None, "five requests, one connection"
    c.request("GET", "/health")
    assert c.getresponse().status == 200


@pytest.mark.parametrize(("method", "path", "headers"), [
    ("POST", "/no/such/route", {}),  # a 404 from the UI routes: the body is never read
    ("POST", "/api/about", {}),  # a 401 before the Haystack op runs
    ("POST", "/api/noSuchOp", "auth"),  # an unknown op
    ("POST", "/auth/login", {"Content-Type": "application/json"}),  # a 400: the body isn't JSON
])
def test_a_body_the_route_never_read_is_not_taken_for_the_next_request(srv, method, path, headers):
    port, tok, _pid = srv
    c = _conn(port)
    h = {"Authorization": f"Bearer {tok}"} if headers == "auth" else headers
    # a body that is itself a valid request line: if it were left unread, it would be "served" next
    c.request(method, path, body=b"GET /ui/app.js HTTP/1.1\r\nHost: x\r\n\r\n", headers=h)
    r = c.getresponse()
    r.read()
    assert r.status in (200, 400, 401, 404)
    c.request("GET", "/health")
    r = c.getresponse()
    assert r.status == 200 and b"ok" in r.read().lower()


def test_a_quiet_kept_connection_is_closed_after_the_idle_allowance(srv):
    port, _tok, _pid = srv
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    t = time.monotonic()
    s.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
    got = b""
    while chunk := s.recv(65536):  # the answer (headers and body may come apart), then the server's close
        got += chunk
    assert got.startswith(b"HTTP/1.1 200") and b"Connection: close" not in got
    assert 0.5 < time.monotonic() - t < 5  # BALER_KEEPALIVE_S=1 here
    s.close()


def test_every_response_says_its_length_or_closes(srv):
    port, _tok, _pid = srv
    c = _conn(port)
    for path in ("/", "/ui", "/health", "/nothing-here"):
        c.request("GET", path)
        r = c.getresponse()
        r.read()
        assert r.getheader("Content-Length") is not None or r.getheader("Connection") == "close", path
    c.request("GET", "/health")
    assert c.getresponse().status == 200  # and the connection survived all four


def test_head_and_a_chunked_body_end_the_connection_cleanly(srv):
    port, tok, _pid = srv
    c = _conn(port)
    c.request("HEAD", "/ui/app.js")
    r = c.getresponse()
    assert r.status == 200 and r.read() == b"" and int(r.getheader("Content-Length")) > 1000
    c.request("GET", "/health")  # the same connection after a HEAD: this answer is sent, not swallowed
    r = c.getresponse()
    assert r.status == 200 and r.read()
    s = socket.create_connection(("127.0.0.1", port), timeout=10)
    s.sendall(b"POST /api/about HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer " + tok.encode()
              + b"\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n")
    got = b""
    while chunk := s.recv(65536):
        got += chunk
    assert got.startswith(b"HTTP/1.1 ")  # answered, then closed (no chunked request bodies)
    s.close()


# --------------------------------------------------------------------------- gzip


def test_gzip_when_asked_and_not_when_refused(srv):
    port, tok, pid = srv
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "text/zinc", "Accept": "text/zinc"}
    c = _conn(port)
    c.request("POST", "/api/hisRead", body=_his(pid), headers={**hdr, "Accept-Encoding": "identity"})
    r = c.getresponse()
    plain = r.read()
    assert r.getheader("Content-Encoding") is None and r.getheader("Vary") == "Accept-Encoding"
    for enc in ("gzip", "gzip, deflate, br", "br;q=1, gzip;q=0.5", "*"):
        c.request("POST", "/api/hisRead", body=_his(pid), headers={**hdr, "Accept-Encoding": enc})
        r = c.getresponse()
        wire = r.read()
        assert r.getheader("Content-Encoding") == "gzip", enc
        assert int(r.getheader("Content-Length")) == len(wire) < len(plain) / 4
        assert gzip.decompress(wire) == plain
    for enc in ("gzip;q=0", "deflate", "x-gzip-not"):
        c.request("POST", "/api/hisRead", body=_his(pid), headers={**hdr, "Accept-Encoding": enc})
        r = c.getresponse()
        assert r.getheader("Content-Encoding") is None and r.read() == plain, enc


def test_gzip_on_the_ui_files_and_json_but_not_on_small_bodies(srv):
    port, tok, _pid = srv
    c = _conn(port)
    c.request("GET", "/ui/app.js", headers={"Accept-Encoding": "gzip"})
    r = c.getresponse()
    js = r.read()
    assert r.getheader("Content-Encoding") == "gzip" and gzip.decompress(js).startswith(b"")
    assert len(gzip.decompress(js)) > 3 * len(js)
    c.request("GET", "/health", headers={"Accept-Encoding": "gzip"})
    r = c.getresponse()
    assert r.getheader("Content-Encoding") is None and r.read()  # a few bytes: not worth it
    c.request("GET", "/api/read?filter=point", headers={"Authorization": f"Bearer {tok}", "Accept": "application/json",
                                                        "Accept-Encoding": "gzip"})
    r = c.getresponse()
    r.read()
    assert r.status == 200  # small: plain, and the connection still fine
    big = requests.get(f"http://127.0.0.1:{port}/ui/app.js")  # requests asks for gzip and undoes it
    assert big.headers["Content-Encoding"] == "gzip" and big.text.lstrip().startswith(("//", "\"use", "(", "'use"))


def test_a_streamed_body_gzips_as_it_goes():
    from baler.http_handler_base import gzip_pieces

    pieces = [f"row {i},{i * 1.5}\n" for i in range(20000)]
    assert gzip.decompress(b"".join(gzip_pieces(pieces))).decode() == "".join(pieces)


# --------------------------------------------------------------------------- HTTPS


@pytest.fixture
def tls_srv(tmp_path):
    app, server, port, cert = _start(tmp_path / "data", self_signed=True)
    yield app, server, port, cert
    server.shutdown()
    app.close()


def test_https_with_a_self_signed_certificate_kept_alive(tls_srv):
    from baler.single import tls as tls_mod

    app, _server, port, cert = tls_srv
    assert cert == app.data / "tls" / "cert.pem" and (app.data / "tls" / "key.pem").stat().st_mode & 0o077 == 0
    assert len(tls_mod.fingerprint(cert).split(":")) == 32
    ctx = ssl.create_default_context(cafile=str(cert))
    c = http.client.HTTPSConnection("localhost", port, context=ctx, timeout=10)
    for _ in range(3):
        c.request("GET", "/health")
        r = c.getresponse()
        assert r.status == 200 and r.version == 11
        r.read()
    assert c.sock.version() in ("TLSv1.2", "TLSv1.3")
    tok = requests.post(f"https://localhost:{port}/auth/login", json={"email": "admin@example.com", "password": PW},
                        verify=str(cert)).json()["token"]
    assert tok
    with pytest.raises(requests.exceptions.SSLError):  # an unknown certificate is refused by a careful client
        requests.get(f"https://localhost:{port}/health")
    # made once: a restart on the same data keeps the same certificate
    assert tls_mod.self_signed(app.data, ["localhost"]) == (cert, app.data / "tls" / "key.pem")


def test_a_silent_client_or_plain_http_does_not_hold_up_others(tls_srv):
    _app, _server, port, cert = tls_srv
    quiet = socket.create_connection(("127.0.0.1", port))  # connects, never says hello
    plain = socket.create_connection(("127.0.0.1", port), timeout=5)
    plain.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")  # HTTP to the HTTPS port
    try:
        plain.recv(100)
    except (TimeoutError, ConnectionError):
        pass
    t = time.monotonic()
    r = requests.get(f"https://localhost:{port}/health", verify=str(cert), timeout=5)
    assert r.status_code == 200 and time.monotonic() - t < 2
    quiet.close()
    plain.close()


def test_a_renewed_certificate_is_served_without_a_restart(tmp_path, monkeypatch):
    from baler.single import tls as tls_mod

    first_c, first_k = tls_mod.self_signed(tmp_path / "a", ["localhost"])
    second_c, second_k = tls_mod.self_signed(tmp_path / "b", ["localhost"])
    live_c, live_k = tmp_path / "cert.pem", tmp_path / "key.pem"
    live_c.write_bytes(first_c.read_bytes())
    live_k.write_bytes(first_k.read_bytes())
    monkeypatch.setattr(tls_mod, "RELOAD_CHECK_S", 0)
    app, server, port, _ = _start(tmp_path / "data", cert=live_c, key=live_k)
    try:
        assert requests.get(f"https://localhost:{port}/health", verify=str(first_c)).status_code == 200
        time.sleep(0.05)
        live_k.write_bytes(second_k.read_bytes())  # the renewal: key, then certificate
        live_c.write_bytes(second_c.read_bytes())
        import os

        os.utime(live_c, (time.time() + 1, time.time() + 1))
        os.utime(live_k, (time.time() + 1, time.time() + 1))
        assert requests.get(f"https://localhost:{port}/health", verify=str(second_c)).status_code == 200
        with pytest.raises(requests.exceptions.SSLError):
            requests.get(f"https://localhost:{port}/health", verify=str(first_c))
    finally:
        server.shutdown()
        app.close()


def test_the_cli_takes_a_certificate_and_key_together():
    from baler.single.__main__ import main

    with pytest.raises(SystemExit):
        main(["serve", "--data", "x", "--tls-cert", "c.pem"])
    with pytest.raises(SystemExit):
        main(["serve", "--data", "x", "--tls", "self-signed", "--tls-cert", "c.pem", "--tls-key", "k.pem"])
    with pytest.raises(SystemExit):  # F2: a redirect to HTTPS needs HTTPS
        main(["serve", "--data", "x", "--http-redirect", "8080"])


# --------------------------------------------------------------------------- QA regression 8: request bodies


def _raw(port, head: bytes, body: bytes = b"", wait: float = 5.0) -> tuple[bytes, float]:
    s = socket.create_connection(("127.0.0.1", port), timeout=wait)
    t = time.monotonic()
    s.sendall(head + body)
    got = b""
    try:
        while chunk := s.recv(65536):
            got += chunk
    except TimeoutError:
        pass
    s.close()
    return got, time.monotonic() - t


def test_a_sign_in_past_its_limit_is_refused_on_its_length_before_the_body_is_read(srv):
    """16 KB for /auth/: a 20 MB sign-in was read in full before it was refused. Only the headers are sent
    here: a server that read first would wait for 20 MB that never come."""
    port, _tok, _pid = srv
    got, took = _raw(port, b"POST /auth/login HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                           b"Content-Length: 20000000\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 413"), got[:200]
    assert b"the request body is too large for /auth/login (at most 16 KB)" in got and b"Connection: close" in got
    assert took < 2
    got, _ = _raw(port, b"POST /writes HTTP/1.1\r\nHost: x\r\nContent-Length: 300000\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 413") and b"(at most 256 KB)" in got
    # under the limit, the same route answers as ever
    r = requests.post(f"http://127.0.0.1:{port}/auth/login", json={"email": "admin@example.com", "password": PW})
    assert r.status_code == 200


@pytest.mark.parametrize("path", ["/auth/login", "/api/read"])
def test_a_chunked_body_is_a_411_not_read_as_no_body(srv, path):
    """A chunked body read as none: a sign-in answered 'wrong email or password', a read answered as if
    unfiltered. Now 411 Length Required, then the connection closes."""
    port, tok, _pid = srv
    got, _ = _raw(port, f"POST {path} HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {tok}\r\n"
                        "Content-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n".encode(),
                  b"2\r\n{}\r\n0\r\n\r\n")
    assert got.startswith(b"HTTP/1.1 411"), got[:300]
    assert b"chunked request bodies aren't accepted" in got
