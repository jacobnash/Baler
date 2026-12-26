"""Built-in HTTPS for single-node: the server's own TLS, with no proxy in front.

    python -m baler.single serve --data DIR --tls-cert cert.pem --tls-key key.pem
    python -m baler.single serve --data DIR --tls self-signed      (a certificate made once, in DIR/tls)

(or BALER_TLS_CERT / BALER_TLS_KEY / BALER_TLS=self-signed). TLS 1.2 and up, the standard library's
server defaults otherwise. The handshake runs on the connection's own thread, not the accept loop, so
a client that connects and says nothing can't hold up anyone else. A certificate file that changes
(a renewal) is loaded again for the next connections without a restart.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import os
import re
import socket
import ssl
import threading
import time
from pathlib import Path

RELOAD_CHECK_S = 60
WARN_DAYS = 30        # QA C6 F2: warn (the admin page and the log) from this many days before expiry ...
CHECK_EVERY_S = 12 * 3600  # ... checked this often; a self-signed certificate is renewed then, keeping its key
VALID_DAYS = 825


def self_signed(data_dir: Path, names: list[str]) -> tuple[Path, Path]:
    """DIR/tls/cert.pem and key.pem, made the first time (an EC P-256 key, valid 825 days, the names
    given as subject alternative names) and kept: a restart doesn't change what browsers were told
    to trust. Delete the folder to make a new one (for new names)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder = Path(data_dir) / "tls"
    cert, key = folder / "cert.pem", folder / "key.pem"
    if cert.exists() and key.exists():
        return cert, key
    folder.mkdir(parents=True, exist_ok=True)
    pk = ec.generate_private_key(ec.SECP256R1())
    alt = []
    for n in dict.fromkeys(names):  # in order, once each
        try:
            alt.append(x509.IPAddress(ipaddress.ip_address(n)))
        except ValueError:
            alt.append(x509.DNSName(n))
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, names[0]),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Baler single-node (self-signed)")])
    now = dt.datetime.now(dt.UTC)
    c = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(pk.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
         .not_valid_after(now + dt.timedelta(days=VALID_DAYS))
         .add_extension(x509.SubjectAlternativeName(alt), critical=False)
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
         .sign(pk, hashes.SHA256()))
    old = os.umask(0o077)  # the key readable by this user only
    try:
        key.write_bytes(pk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    finally:
        os.umask(old)
    cert.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    return cert, key


def _load(cert: Path):
    from cryptography import x509

    return x509.load_pem_x509_certificate(Path(cert).read_bytes())


def info(cert: Path, now: dt.datetime | None = None) -> dict:
    """What an admin checks a certificate by (F2): subject, issuer, names, SHA-256 fingerprint, validity, days
    left, whether it is self-signed, and a warning from WARN_DAYS before it expires."""
    from cryptography import x509

    c = _load(cert)
    now = now or dt.datetime.now(dt.UTC)
    try:
        names = [str(n.value) for n in c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value]
    except x509.ExtensionNotFound:
        names = []
    left = (c.not_valid_after_utc - now).total_seconds() / 86400
    out = {"file": str(cert), "subject": c.subject.rfc4514_string(), "issuer": c.issuer.rfc4514_string(),
           "names": names, "fingerprint_sha256": fingerprint(cert), "serial": format(c.serial_number, "x"),
           "not_before": c.not_valid_before_utc.isoformat(), "not_after": c.not_valid_after_utc.isoformat(),
           "days_left": round(left, 1), "self_signed": c.subject == c.issuer, "warning": None}
    if left <= 0:
        out["warning"] = f"the certificate expired {-left:.0f} days ago: browsers and clients refuse it"
    elif left <= WARN_DAYS:
        out["warning"] = (f"the certificate expires in {left:.0f} days ({c.not_valid_after_utc:%Y-%m-%d}): "
                          + ("it is renewed automatically, keeping its key" if out["self_signed"]
                             else "renew it and replace the file; it is loaded again without a restart"))
    return out


def renew(cert: Path, key: Path, now: dt.datetime | None = None) -> Path:
    """A self-signed certificate made again with the same key, subject and names, valid VALID_DAYS more
    (F2): a fingerprint pinned by a client changes, but the key it trusts doesn't. Written beside the old one
    and moved over it, so the server never loads half a file; Context picks it up at its next check."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization

    old = _load(cert)
    pk = serialization.load_pem_private_key(Path(key).read_bytes(), password=None)
    now = now or dt.datetime.now(dt.UTC)
    b = (x509.CertificateBuilder().subject_name(old.subject).issuer_name(old.subject).public_key(pk.public_key())
         .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
         .not_valid_after(now + dt.timedelta(days=VALID_DAYS)))
    for ext in old.extensions:
        b = b.add_extension(ext.value, critical=ext.critical)
    c = b.sign(pk, hashes.SHA256())
    tmp = Path(cert).with_suffix(".pem.new")
    tmp.write_bytes(c.public_bytes(serialization.Encoding.PEM))
    os.replace(tmp, cert)
    return Path(cert)


def check(cert: Path, key: Path, now: dt.datetime | None = None, log=print) -> dict:
    """The periodic check (F2): a self-signed certificate within WARN_DAYS of expiry is renewed, keeping its
    key; another one is warned of in the log. Returns info() after any renewal, with what was done."""
    i = info(cert, now)
    if i["warning"] and i["self_signed"]:
        renew(cert, key, now)
        n = info(cert, now)
        log(f"TLS: renewed the self-signed certificate {cert}, same key, valid to {n['not_after'][:10]}; "
            f"new SHA-256 fingerprint {n['fingerprint_sha256']}", flush=True)
        return n | {"renewed": True}
    if i["warning"]:
        log(f"TLS: {i['warning']} ({cert})", flush=True)
    return i | {"renewed": False}


_HOST_HEADER = re.compile(r"(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_.-]+)(?::[0-9]*)?")


def redirect_server(host: str, port: int, https_port: int):
    """Plain HTTP on `port` answering every request with 308 to the same path on HTTPS (F2), so an old
    bookmark or a typed http:// lands on the server. 308 keeps a POST a POST."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Redirect(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _go(self):
            # the host the client asked for, if it is one (a name, IPv4 or [IPv6], and a port): a Host header is the
            # client's, and one folded over two lines would otherwise carry a line break into Location
            m = _HOST_HEADER.fullmatch(self.headers.get("Host") or "")
            where = m.group(1) if m else (f"[{host}]" if ":" in host else host)
            target = f"https://{where}{'' if https_port == 443 else f':{https_port}'}{self.path}"
            self.send_response(308)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _go

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host, port), Redirect)
    srv.daemon_threads = True
    return srv


def fingerprint(cert: Path) -> str:
    """The certificate's SHA-256 fingerprint, as browsers show it, to check a self-signed one by."""
    der = ssl.PEM_cert_to_DER_cert(Path(cert).read_text())
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


def default_names(host: str) -> list[str]:
    names = [n.strip() for n in os.environ.get("BALER_TLS_NAMES", "").split(",") if n.strip()]
    if host not in ("", "0.0.0.0", "::"):
        names.append(host)
    names += [socket.gethostname(), "localhost", "127.0.0.1"]
    return names


class Context:
    """The server's SSL context, loaded from the files again when they change."""

    def __init__(self, cert: Path, key: Path):
        self.cert, self.key = Path(cert), Path(key)
        self._lock = threading.Lock()
        self._checked = 0.0
        self._stamp = self._mtimes()
        self.ctx = self._make()

    def _mtimes(self) -> tuple[float, float]:
        return self.cert.stat().st_mtime, self.key.stat().st_mtime

    def _make(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.set_alpn_protocols(["http/1.1"])
        ctx.load_cert_chain(self.cert, self.key)  # a bad pair fails here, at start, in plain words from ssl
        return ctx

    def current(self) -> ssl.SSLContext:
        now = time.monotonic()
        if now - self._checked < RELOAD_CHECK_S:
            return self.ctx
        with self._lock:
            self._checked = now
            try:
                stamp = self._mtimes()
                if stamp != self._stamp:
                    self.ctx, self._stamp = self._make(), stamp
                    print(f"TLS: loaded the renewed certificate {self.cert}", flush=True)
            except (OSError, ssl.SSLError) as exc:  # a half-written renewal: keep serving the old one
                print(f"TLS: kept the current certificate ({exc})", flush=True)
        return self.ctx


def wrap(server, context: Context) -> None:
    """Serve TLS on `server` (a socketserver TCPServer): each accepted socket is wrapped with the
    current context, its handshake left to the handler's thread."""
    plain_get_request = server.get_request

    def get_request():
        sock, addr = plain_get_request()
        return context.current().wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    server.get_request = get_request
    plain_handle_error = server.handle_error

    def handle_error(request, client_address):  # a failed handshake (a port scan, plain HTTP): one line, no traceback
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, (ssl.SSLError, ConnectionError, TimeoutError, socket.timeout)):
            if os.environ.get("BALER_ACCESS_LOG"):
                print(f"TLS: {client_address[0]}: {exc}", flush=True)
            return
        plain_handle_error(request, client_address)

    server.handle_error = handle_error
