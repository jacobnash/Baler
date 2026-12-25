"""HTTPS to a station that has its own certificate (a Niagara station usually has a self-signed one).

Certificates are verified, always, the ordinary way (the system's CAs and the host name). When that
fails, nothing is sent: the connection is refused with the certificate's SHA-256 fingerprint (and its
subject and expiry when the `cryptography` package is there to read them). An admin who has checked that
fingerprint with the station's owner accepts it for that one source; it is stored with the source and
pinned. A pinned connection succeeds only while the station presents exactly that certificate: the CA
and host-name checks are skipped then and only then. A different certificate is refused with both
fingerprints named. There is no way to turn checking off.

Standard library only (the owner's check, baler.single.niagara_check, runs from the package alone)."""

from __future__ import annotations

import functools
import hashlib
import http.client
import re
import ssl
import urllib.error
import urllib.request

TIMEOUT = 15.0
HOW = "If the station's owner confirms this fingerprint, an admin can accept it for this source."


class CertRefused(ConnectionError):
    """The station's certificate was not accepted; nothing was sent. `presented` is its SHA-256
    fingerprint (None if it couldn't be read), `pinned` the one accepted before (a changed certificate)."""

    def __init__(self, msg: str, presented: str | None, pinned: str | None = None):
        super().__init__(msg)
        self.presented, self.pinned = presented, pinned


def normalize(fp: str) -> str:
    """A SHA-256 fingerprint as browsers show it (AB:CD:...); colons, spaces, case and a SHA256 prefix
    are taken as given. ValueError if it isn't 64 hex digits."""
    h = re.sub(r"[\s:]", "", re.sub(r"(?i)^\s*sha-?256\s*[:=]?", "", str(fp or ""))).upper()
    if not re.fullmatch(r"[0-9A-F]{64}", h):
        raise ValueError("a certificate fingerprint is its SHA-256: 64 hex digits (colons allowed)")
    return ":".join(h[i:i + 2] for i in range(0, 64, 2))


def fingerprint(der: bytes) -> str:
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, 64, 2))


def describe(der: bytes) -> str:
    """Subject and expiry, when `cryptography` can read them; else nothing (the fingerprint is what counts)."""
    try:
        from cryptography import x509

        c = x509.load_der_x509_certificate(der)
        own = " (self-signed)" if c.issuer == c.subject else f", issued by {c.issuer.rfc4514_string()}"
        return f"; subject {c.subject.rfc4514_string() or '(none)'}{own}, expires {c.not_valid_after_utc:%Y-%m-%d}"
    except Exception:  # noqa: BLE001 - only a description: missing package or an odd certificate
        return ""


def presented(host: str, port: int, timeout: float = TIMEOUT, tunnel: tuple | None = None) -> bytes:
    """The certificate the server presents, read without trusting it (a handshake, nothing sent after).
    Behind an HTTPS proxy (`tunnel`: the station's host, port and the CONNECT headers, while host and port
    are the proxy's), through the proxy's tunnel to the station, as the refused connection went."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    c = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    if tunnel:
        c.set_tunnel(*tunnel)
    try:
        c.connect()
        return c.sock.getpeercert(binary_form=True)
    finally:
        c.close()


def refused_text(where: str, why: str, der: bytes | None, how: str) -> str:
    if der is None:
        return f"{where}: its certificate could not be verified ({why}) and could not be read either. Nothing was sent."
    return (f"{where}: its certificate could not be verified ({why}). Nothing was sent. Its SHA-256 fingerprint is "
            f"{fingerprint(der)}{describe(der)}. {how} Baler then connects only while the station presents exactly "
            "this certificate.")


def changed_text(where: str, pinned: str, der: bytes, how: str) -> str:
    return (f"WARNING: {where} presented a different certificate from the one accepted for this source. Accepted: "
            f"{pinned}. Presented now: {fingerprint(der)}{describe(der)}. Nothing was sent. The station's certificate may "
            "have been renewed or replaced, or something between Baler and the station is presenting its own. "
            f"{how.replace('this fingerprint', 'the new fingerprint')}")


class _Conn(http.client.HTTPSConnection):
    def __init__(self, host, port=None, *, pin: str | None = None, how: str = HOW, **kw):
        self.pin, self.how = pin, how
        if pin:  # the fingerprint decides, after the handshake and before anything is sent
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        else:
            ctx = ssl.create_default_context()
        kw.pop("context", None)
        super().__init__(host, port, context=ctx, **kw)

    def connect(self):
        tunnel = (self._tunnel_host, self._tunnel_port, self._tunnel_headers) if getattr(self, "_tunnel_host", None) else None
        where = f"{tunnel[0]}:{tunnel[1]} (through the proxy {self.host}:{self.port})" if tunnel else f"{self.host}:{self.port}"
        timeout = self.timeout if isinstance(self.timeout, (int, float)) else TIMEOUT
        if not self.pin:
            try:
                super().connect()
            except ssl.SSLCertVerificationError as exc:
                why = getattr(exc, "verify_message", None) or str(exc)
                try:
                    der = presented(self.host, self.port, timeout, tunnel)
                except (OSError, ssl.SSLError):
                    der = None
                raise CertRefused(refused_text(where, why, der, self.how), fingerprint(der) if der else None) from None
            return
        super().connect()
        der = self.sock.getpeercert(binary_form=True)
        if fingerprint(der) != self.pin:
            self.sock.close()
            self.sock = None
            raise CertRefused(changed_text(where, self.pin, der, self.how), fingerprint(der), self.pin)


class Handler(urllib.request.HTTPSHandler):
    """urllib's HTTPS, verified, or pinned to `pin` (a SHA-256 fingerprint)."""

    def __init__(self, pin: str | None = None, how: str = HOW):
        super().__init__()
        self.pin, self.how = (normalize(pin) if pin else None), how

    def https_open(self, req):
        return self.do_open(functools.partial(_Conn, pin=self.pin, how=self.how), req)


def unwrap(exc: BaseException) -> CertRefused | None:
    """The CertRefused inside urllib's URLError, if that is what it is."""
    if isinstance(exc, CertRefused):
        return exc
    r = getattr(exc, "reason", None) if isinstance(exc, urllib.error.URLError) else None
    return r if isinstance(r, CertRefused) else None
