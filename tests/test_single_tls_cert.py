"""QA C6 F2: the HTTPS certificate an admin can check and that doesn't lapse unseen.

- GET /tls (admins): subject, names, SHA-256 fingerprint, validity, days left; a warning from 30 days before
  expiry, on the page and in the log.
- A self-signed certificate within 30 days of expiry is made again at the periodic check, keeping its key
  (a client that trusts the key still does), and the server serves it without a restart.
- A certificate from a CA is warned of, never replaced.
- --http-redirect: plain HTTP on a second port answers 308 to the same path over HTTPS.
"""

from __future__ import annotations

import datetime as dt
import socket
import ssl
import threading

import pytest

pytest.importorskip("cryptography")
requests = pytest.importorskip("requests")

from baler.single import tls

NOW = dt.datetime(2026, 12, 22, 12, tzinfo=dt.UTC)


def _pub(path) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return tls._load(path).public_key().public_bytes(serialization.Encoding.PEM,
                                                    serialization.PublicFormat.SubjectPublicKeyInfo)


def test_a_certificate_is_described_by_what_an_admin_checks(tmp_path):
    cert, _key = tls.self_signed(tmp_path, ["baler.local", "localhost", "127.0.0.1"])
    i = tls.info(cert)
    assert i["self_signed"] and i["names"] == ["baler.local", "localhost", "127.0.0.1"]
    assert i["subject"].startswith("O=Baler single-node (self-signed),CN=baler.local") or "CN=baler.local" in i["subject"]
    assert i["fingerprint_sha256"] == tls.fingerprint(cert) and len(i["fingerprint_sha256"]) == 95
    assert 824 < i["days_left"] <= 825 and i["warning"] is None


def test_a_self_signed_certificate_near_expiry_is_renewed_with_the_same_key(tmp_path):
    cert, key = tls.self_signed(tmp_path, ["localhost"])
    before = tls.info(cert)
    assert tls.check(cert, key, NOW)["renewed"] is False  # 825 days left: nothing to do
    later = dt.datetime.fromisoformat(before["not_after"]) - dt.timedelta(days=29)  # 29 days left
    assert "expires in 29 days" in tls.info(cert, later)["warning"]
    said = []
    after = tls.check(cert, key, later, log=lambda m, **k: said.append(m))
    assert after["renewed"] is True and after["warning"] is None
    assert dt.datetime.fromisoformat(after["not_after"]) > later + dt.timedelta(days=824)
    assert after["fingerprint_sha256"] != before["fingerprint_sha256"]
    assert after["names"] == before["names"] and after["subject"] == before["subject"]
    from cryptography.hazmat.primitives import serialization
    pk = serialization.load_pem_private_key(key.read_bytes(), password=None)
    assert pk.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo) \
        == _pub(cert)  # the same key
    assert said and said[0].startswith("TLS: renewed the self-signed certificate")


def _ca_issued(tmp_path, days: int):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    sub = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "baler.example")])
    c = (x509.CertificateBuilder().subject_name(sub).issuer_name(ca).public_key(key.public_key())
         .serial_number(1).not_valid_before(NOW - dt.timedelta(days=60)).not_valid_after(NOW + dt.timedelta(days=days))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName("baler.example")]), critical=False)
         .sign(ca_key, hashes.SHA256()))
    cp, kp = tmp_path / "c.pem", tmp_path / "k.pem"
    cp.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    return cp, kp


def test_a_certificate_from_a_ca_is_warned_of_and_never_replaced(tmp_path):
    cert, key = _ca_issued(tmp_path, 20)
    was = cert.read_bytes()
    said = []
    i = tls.check(cert, key, NOW, log=lambda m, **k: said.append(m))
    assert i["renewed"] is False and not i["self_signed"] and cert.read_bytes() == was
    assert i["warning"] == ("the certificate expires in 20 days (2027-01-11): renew it and replace the file; it is "
                            "loaded again without a restart")
    assert said == [f"TLS: {i['warning']} ({cert})"]
    cert2, _ = _ca_issued(tmp_path, -3)
    assert tls.info(cert2, NOW)["warning"] == "the certificate expired 3 days ago: browsers and clients refuse it"


def test_the_renewed_certificate_is_served_without_a_restart(tmp_path, monkeypatch):
    from baler.single.app import App, make_server

    monkeypatch.setattr(tls, "RELOAD_CHECK_S", 0)
    app = App(tmp_path / "d", graph_in_memory=True)
    cert, key = tls.self_signed(app.data, ["localhost", "127.0.0.1"])
    server = make_server(app, "127.0.0.1", 0)
    tls.wrap(server, tls.Context(cert, key))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def served() -> str:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2  # the build's default already; said, not assumed
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # a self-signed certificate: its fingerprint is checked
        with socket.create_connection(("127.0.0.1", server.server_address[1])) as s, \
                ctx.wrap_socket(s, server_hostname="localhost") as ss:
            import hashlib
            h = hashlib.sha256(ss.getpeercert(binary_form=True)).hexdigest().upper()
            return ":".join(h[i:i + 2] for i in range(0, len(h), 2))
    try:
        first = served()
        assert first == tls.fingerprint(cert)
        later = dt.datetime.fromisoformat(tls.info(cert)["not_after"]) - dt.timedelta(days=10)
        tls.check(cert, key, later, log=lambda *a, **k: None)
        import os
        os.utime(cert, (os.stat(key).st_mtime + 5,) * 2)  # past the file-time resolution, for the reload check
        assert served() == tls.fingerprint(cert) != first
    finally:
        server.shutdown()
        app.close()


def test_plain_http_on_a_second_port_redirects_to_https(tmp_path):
    red = tls.redirect_server("127.0.0.1", 0, 8443)
    threading.Thread(target=red.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{red.server_address[1]}"
        r = requests.get(base + "/ui/?x=1", allow_redirects=False, timeout=5)
        assert r.status_code == 308 and r.headers["Location"] == "https://127.0.0.1:8443/ui/?x=1"
        r = requests.post(base + "/auth/login", json={}, allow_redirects=False, timeout=5,
                          headers={"Host": "baler.example:80"})
        assert r.status_code == 308 and r.headers["Location"] == "https://baler.example:8443/auth/login"
    finally:
        red.shutdown()


def test_the_redirect_takes_only_a_host_from_the_host_header(tmp_path):
    """Code scanning #69: a Host header folded over two lines reached
    Location with its line break, so the client's request could add a
    header of its choosing to the answer. Anything that isn't a host
    (and port) now redirects to the server's own address."""
    red = tls.redirect_server("127.0.0.1", 0, 8443)
    threading.Thread(target=red.serve_forever, daemon=True).start()

    def raw(host_lines: bytes) -> bytes:
        with socket.create_connection(red.server_address, timeout=5) as s:
            s.sendall(b"GET /ui/ HTTP/1.1\r\n" + host_lines + b"\r\n")
            out = b""
            while chunk := s.recv(65536):
                out += chunk
        return out.split(b"\r\n\r\n", 1)[0]
    try:
        head = raw(b"Host: baler.example\r\n Set-Cookie: a=b\r\n")
        assert b"Set-Cookie" not in head and b"\r\nLocation: https://127.0.0.1:8443/ui/\r\n" in head, head
        head = raw(b"Host: baler.example/x?y\r\n")
        assert b"\r\nLocation: https://127.0.0.1:8443/ui/\r\n" in head, head
        head = raw(b"Host: [::1]:80\r\n")
        assert b"\r\nLocation: https://[::1]:8443/ui/\r\n" in head, head
    finally:
        red.shutdown()


def test_a_header_value_with_a_line_break_is_refused_not_sent(tmp_path):
    """Code scanning #67: every header the app sends goes through one
    send_header; a value with CR or LF raises there (a 400, or the
    connection closed) instead of becoming a second header."""
    from baler.single.app import App, make_server

    app = App(tmp_path, graph_in_memory=True)
    server = make_server(app, "127.0.0.1", 0)
    try:
        handler = object.__new__(server.RequestHandlerClass)
        for value in ("a\r\nSet-Cookie: x=y", "a\nb", "a\rb"):
            with pytest.raises(ValueError, match="line break"):
                handler.send_header("X-Test", value)
    finally:
        server.server_close()
        app.close()


def test_the_tls_route_is_for_admins_and_says_when_the_server_is_plain(tmp_path):
    from baler.single.app import App, make_server

    app = App(tmp_path, graph_in_memory=True)
    app.accounts.create_user("admin@example.com", "admin-password-1", "admin")
    app.accounts.create_user("viewer@example.com", "viewer-password-1", "viewer")
    server = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def tok(who, pw):
        return {"Authorization": "Bearer " + requests.post(base + "/auth/login", json={"email": who, "password": pw}).json()["token"]}
    try:
        admin, viewer = tok("admin@example.com", "admin-password-1"), tok("viewer@example.com", "viewer-password-1")
        assert requests.get(base + "/tls", headers=viewer).status_code == 403
        assert requests.get(base + "/tls", headers=admin).json() == {"https": False}
        cert, key = tls.self_signed(app.data, ["localhost"])
        app.tls = {"cert": cert, "key": key}
        got = requests.get(base + "/tls", headers=admin).json()
        assert got["https"] is True and got["fingerprint_sha256"] == tls.fingerprint(cert) and got["warning"] is None
    finally:
        server.shutdown()
        app.close()
