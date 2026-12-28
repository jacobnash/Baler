"""
Hand-off without a ticket system (research file 15 §3): the finding is sent, not copied.

"Send to..." names a person (a name and an email address; no account is made). The finding becomes Assigned
with that owner and a due date, and the person gets:

- an email that is complete on its own (H2): unit and location, what is wrong, since when, whether it is
  happening now, what to check first, who sent it, the due date, a small chart, and the link. Forwarded into a
  work-order system, nothing is lost;
- a link to that one finding (H3): a random token (256 bits) of which only the SHA-256 is stored, issued to the
  named person, expiring (setting findings.link_days, 14 days by default), revocable, and answered only to an
  address on the building network (private, loopback or link-local: there is no off-network option). The page
  shows the unit, the problem in plain words, since when, what to check first and the frozen chart, and one form:
  "Fixed" (what was found, what was done), which moves the finding to Fixed, awaiting verification, under the
  link holder's name. Opening it counts as "seen". It shows no cost, rule, other equipment, setpoint or command,
  and runs no code.

The same text is offered to copy (H4) for a site that pastes into its own system, and email is optional: with
none configured, the link and text come back to the sender to pass on.

    POST /findings/<id>/send {name, email, due?, note?}      operator: assign, make a link, email it
    GET  /findings/<id>/links                                 operator: the links (never their tokens)
    POST /findings/<id>/links/<n>/revoke                      operator
    GET  /f/<token>                                           the link holder's page (on-network only)
    POST /f/<token>/fixed  (a form: found, done)              the link holder reports it fixed
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
import time
from html import escape
from urllib.parse import parse_qs

from baler.single import findings as fx

log = logging.getLogger(__name__)

TOKEN_BYTES = 32
_EMAIL = re.compile(r"^[^@\s<>,;\"']{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_HOST = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]{2,45}\](:[0-9]{1,5})?$")


class LinkGone(LookupError):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# the building network: RFC 1918, loopback, link-local, IPv6 unique-local; nothing else (is_private would also
# take Teredo and the benchmark and documentation ranges)
NETWORK = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                                  "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10"))


def on_network(ip: str) -> bool:
    """A client address on the building network (an IPv4 address mapped into IPv6 is read as the IPv4 one).
    Anything else, or an address that can't be read, is off the network."""
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return any(a.version == n.version and a in n for n in NETWORK)


def client_on_network(h) -> bool:
    """The caller is on the building network. A request a proxy forwarded (it says so in X-Forwarded-For or
    Forwarded) while no proxy is trusted (BALER_TRUSTED_PROXIES) is refused: the connecting address is then the
    proxy's, which says nothing about the client."""
    import os

    from baler.single.accounts import client_ip

    forwarded = h.headers.get("X-Forwarded-For") or h.headers.get("Forwarded")
    if forwarded and not os.environ.get("BALER_TRUSTED_PROXIES", "").strip():
        return False
    return on_network(client_ip(h))


def issue(app, fid: int, name: str, email: str | None, issued_by: str, now: float | None = None) -> tuple[str, dict]:
    """A new link to finding `fid` for a named person: (the token, shown once; the stored row)."""
    now = now or time.time()
    token = secrets.token_urlsafe(TOKEN_BYTES)
    days = fx.settings(app)["link_days"]
    with app.pool.connection() as conn:
        lid = conn.execute("INSERT INTO finding_links (finding_id, token_hash, name, email, issued_by, created_at, "
                           "expires_at) VALUES (?,?,?,?,?,?,?) RETURNING id",
                           (fid, _hash(token), name, email, issued_by, now, now + days * 86400)).fetchone()[0]
    return token, links(app, fid, lid)[0]


def _by(actor: dict) -> dict:
    """Who withdrew a link, for the finding's history: as the actor is (findings.actor_of: a person "user", an API
    key "key"), never assumed to be a person."""
    return {"who": actor["who"], "kind": actor.get("kind") or "user"}


def revoke_all(app, fid: int, actor: dict, why: str, now: float | None = None) -> int:
    """Withdraw every working link to a finding (re-sent, verified or closed), as `actor` (findings.actor_of)."""
    now = now or time.time()
    who = actor["who"]
    with app.pool.connection() as conn, conn.transaction():
        n = conn.execute("UPDATE finding_links SET revoked_at = ?, revoked_by = ? WHERE finding_id = ? AND revoked_at IS "
                         "NULL AND expires_at > ?", (now, who, fid, now)).rowcount
        if n:
            f = fx.load(app, fid)
            fx.event(conn, fid, _by(actor), "link withdrawn", f["state"], f["state"], note=why,
                     detail={"links": n}, now=now)
    return n


def links(app, fid: int, only: int | None = None) -> list[dict]:
    with app.pool.connection() as conn:
        rows = conn.execute("SELECT id, name, email, issued_by, created_at, expires_at, revoked_at, revoked_by, "
                            "last_used_at FROM finding_links WHERE finding_id = ? AND (? IS NULL OR id = ?) ORDER BY id",
                            (fid, only or None, only or None)).fetchall()
    keys = ("id", "name", "email", "issued_by", "created_at", "expires_at", "revoked_at", "revoked_by", "last_used_at")
    return [dict(zip(keys, r)) for r in rows]


def revoke(app, fid: int, lid: int, actor: dict, now: float | None = None) -> dict:
    """Withdraw one link, as `actor` (findings.actor_of)."""
    now = now or time.time()
    who = actor["who"]
    with app.pool.connection() as conn, conn.transaction():
        n = conn.execute("UPDATE finding_links SET revoked_at = ?, revoked_by = ? WHERE id = ? AND finding_id = ? AND "
                         "revoked_at IS NULL", (now, who, lid, fid)).rowcount
        if not n:
            there = conn.execute("SELECT 1 FROM finding_links WHERE id = ? AND finding_id = ?", (lid, fid)).fetchone()
            raise fx.FindingError("already withdrawn" if there else "no such link", 409 if there else 404)
        f = fx.load(app, fid)
        fx.event(conn, fid, _by(actor), "link withdrawn", f["state"], f["state"],
                 detail={"link": lid}, now=now)
    return links(app, fid, lid)[0]


def by_token(app, token: str, now: float | None = None) -> tuple[dict, dict]:
    """(link, finding) for a token that works now; LinkGone for one that never did, was withdrawn or ran out."""
    now = now or time.time()
    if not isinstance(token, str) or not 20 <= len(token) <= 100:
        raise LinkGone("no such link")
    with app.pool.connection() as conn:
        row = conn.execute("SELECT id, finding_id, name, email, expires_at, revoked_at FROM finding_links "
                           "WHERE token_hash = ?", (_hash(token),)).fetchone()
    if row is None:
        raise LinkGone("no such link")
    if row[5] is not None:
        raise LinkGone("this link was withdrawn")
    if row[4] <= now:
        raise LinkGone("this link has expired")
    f = fx.load(app, row[1])
    if f is None:
        raise LinkGone("no such link")
    return {"id": row[0], "finding_id": row[1], "name": row[2], "email": row[3], "expires_at": row[4]}, f


def holder(link: dict) -> dict:
    return {"who": link["name"], "email": link["email"], "kind": "link", "role": None, "sub": None,
            "link": link["id"]}


def _problem(app, f: dict) -> str:
    """The problem in plain words: the rule's own description, frozen at creation, never its name or code."""
    snaps = fx.snapshots(app, f["id"], with_series=False)
    desc = ((snaps[0].get("rule") or {}).get("description") if snaps else None) or ""
    return desc or f["title"].split(": ", 1)[-1]


def text(app, f: dict, link_url: str | None, sender: str, expires: float | None, now: float | None = None) -> str:
    """H2 and H4: the hand-off as plain text, complete on its own."""
    now = now or time.time()
    if "state_word" not in f:  # the stored record: the words every other surface uses come from public()
        f = fx.public(app, f, None, now)
    tz = fx.site_tz(app, f["site"] or None)
    j = f["judgeable"]  # judgeable(), through public()
    now_word = j["now_words"]  # a fault still on since the fix: its one PERSISTS sentence
    lines = [f"{f['equip_dis']} - {f['location'] or 'location not recorded'}",
             _problem(app, f),
             (f"{f['start_words'][0].upper()}{f['start_words'][1:]}; {now_word}"
             f" ({f['timeline']['count']} time{'s' if f['timeline']['count'] != 1 else ''})."),
             *([f"Data: {f['judged']} (the evidence this finding was raised on)"]
               if f.get("judged") and f["judged"] != "judged" else []),
             f"What to check first: {f['action'] or 'no first check recorded yet: ask the sender'}",
             f"Sent by {sender} on {fx.local(now, tz)}. Due: {fx.local(f['due_at'], tz) or 'no due date'}.",
             f"Finding F-{f['number']} at {f['location'].split(',')[0] if f['location'] else 'the site'}."]
    if link_url:
        lines.append(f"Open it, and report it fixed, here (on the building network only; until "
                     f"{fx.local(expires, tz)}): {link_url}")
    return "\n".join(lines)


def live_label(snap: dict) -> str:
    """#470: what a chart drawn now (fx.live_chart) is called wherever it is shown or sent: when it was drawn, and
    that it is not the frozen evidence."""
    return f"Chart {snap['says']}."


def _html_email(app, f: dict, body: str, snap: dict | None, frozen: bool = True) -> str:
    from baler.single import findings_chart

    paras = "".join(f"<p>{escape(x)}</p>" for x in body.split("\n"))
    chart = ""
    if snap:
        said = [] if frozen else [live_label(snap)]  # a chart drawn now says so, in its caption and its alt text
        alt = "evidence chart" if frozen else live_label(snap)
        chart = (f'<p><img src="cid:chart" alt="{escape(alt)}" width="560" height="180"></p><p style="font-size:12px;'
                 'color:#555">' + "<br>".join(escape(x) for x in said + findings_chart.legend(snap)) + "</p>")
    return f"<html><body style=\"font-family:sans-serif\">{paras}{chart}</body></html>"


def base_url(app, handler) -> str:
    """Where the sender reached this server: the link points back there (the building network). A Host header that
    isn't a plain host[:port] is not used."""
    host = (handler.headers.get("Host") or "").strip()
    if not _HOST.match(host):
        host = "{}:{}".format(*handler.server.server_address[:2])
    return ("https" if getattr(app, "tls", None) else "http") + "://" + host


def send(app, fid: int, req: dict, actor: dict, base: str, now: float | None = None) -> dict:
    """H1: assign to a named person, make their link, and email them when email is set up."""
    from baler import mailer
    from baler.single import findings_chart

    now = now or time.time()
    name = fx._text(req, "name", 200, required=True)
    email = fx._text(req, "email", 200, required=True)
    if not _EMAIL.match(email):
        raise fx.FindingError("email is one address, like name@example.com")
    f = fx.load(app, fid)
    if f["state"] not in fx.OPEN:
        raise fx.FindingError(f"a {fx.WORDS[f['state']].lower()} finding isn't sent", 409)
    snap, frozen = fx.chart_for(app, f, now or time.time())  # #470: the most recent fault period
    png = findings_chart.png(snap) if snap and snap.get("series") else None  # before any change: it can't fail after
    f = fx.act(app, fid, "assign", {"owner_name": name, "owner_email": email, "due": req.get("due"),
                                    "note": req.get("note"), "how": "sent by email and link"}, actor, now=now)
    revoke_all(app, fid, actor, "sent to someone else", now)  # one holder at a time
    token, link = issue(app, fid, name, email, actor["who"], now)
    url = f"{base}/f/{token}"
    body = text(app, f, url, actor["who"], link["expires_at"], now)
    if png and not frozen:  # the plain-text part says what the attached chart is, as the page and caption do
        body += "\n" + live_label(snap)
    elif snap and snap.get("no_readings"):
        body += f"\nNo chart: {snap['no_readings']}."
    note = fx._text(req, "note", 1000)
    if note:
        body = f"{note}\n\n{body}"
    emailed, error = False, None
    if mailer.configured():
        try:
            tz = fx.site_tz(app, f["site"] or None)
            subject = f"{f['equip_dis']}: {_problem(app, f)[:80]} (due {fx.local(f['due_at'], tz) or 'not set'})"
            mailer.send([email], subject.replace("\n", " ").replace("\r", " "), body,
                        html=_html_email(app, f, body, snap if png else None, frozen), images=[("chart", png)] if png else None)
            emailed = True
        except mailer.MailError as exc:
            error = str(exc)
        except Exception as exc:
            log.exception("findings: sending F-%s", f["number"])
            error = f"the email could not be built: {exc}"
    else:
        error = "email is not set up on this server: pass the link and text on yourself"
    with app.pool.connection() as conn:
        fx.event(conn, fid, actor, "sent", f["state"], f["state"], note=f"to {name} <{email}>",
                 detail={"to": name, "email": email, "link": link["id"], "emailed": emailed, "error": error,
                         # who sent it by name (edit._who: an API key by its name), and an address to tell them
                         # later only when they have one: never a key's or a device's subject id
                         "sender": actor.get("who"), "sender_email": _mailbox(app, actor),
                         "expires_at": link["expires_at"]}, now=now)
    return {"finding": f, "link": link, "url": url, "text": body, "emailed": emailed, "email_error": error}


def _mailbox(app, actor: dict) -> str | None:
    """The sender's own email address: a signed-in user's, never a subject id (an API key's sub is a key id)."""
    if actor.get("kind") != "user" or not actor.get("sub"):
        return None
    try:
        u = app.accounts.get_user(actor["sub"]) or {}
    except Exception:  # noqa: BLE001 - a key or device subject isn't a user
        return None
    return u.get("email") or None


def tell_sender(app, fid: int, what: str) -> None:
    """H9: the last sender hears once that the finding was confirmed fixed, or came back."""
    from baler import mailer

    sent = [e for e in fx.history(app, fid) if e["action"] == "sent"]
    # the last sender, whoever it was: an API key has no mailbox, and then nobody is told (never an earlier one)
    to = (sent[-1]["detail"] or {}).get("sender_email") if sent else None
    if not to or not mailer.configured():
        return
    f = fx.load(app, fid)
    word = {"verified": "confirmed fixed (verified from the data)", "recurred": "came back after the fix"}[what]
    try:
        mailer.send([to], f"F-{f['number']} {f['equip_dis']}: {word}",
                    f"{f['title']}\n{f['location']}\nIt was {word}. Open Baler's findings to see it.")
        ok = True
    except mailer.MailError:
        ok = False
    with app.pool.connection() as conn:
        fx.event(conn, fid, fx.SYSTEM, "sender told", f["state"], f["state"], note=f"{word}: {to}",
                 detail={"emailed": ok})


# ------------------------------------------------------------------ the link holder's page

_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src data:; form-action 'self'; frame-ancestors 'none'; "
        "base-uri 'none'")


def _send_html(h, status: int, html: str) -> None:
    data = html.encode()
    h.send_response(status)
    h._baler_sent = True
    for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                 ("Cache-Control", "no-store"), ("Content-Security-Policy", _CSP), ("Referrer-Policy", "no-referrer"),
                 ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                 ("X-Robots-Tag", "noindex, nofollow")):
        h.send_header(k, v)
    h.end_headers()
    h.wfile.write(data)


_STYLE = ("body{font-family:system-ui,sans-serif;margin:0;padding:12px;max-width:640px;color:#1b1f24}"
          "h1{font-size:1.2rem;margin:.2rem 0}.muted{color:#6a737d}.now{font-weight:bold}"
          "label{display:block;margin:.5rem 0}textarea{width:100%;font:inherit;box-sizing:border-box}"
          "button{font:inherit;padding:.6rem 1rem;background:#0b6bcb;color:#fff;border:0;border-radius:4px}"
          ".card{border:1px solid #d0d7de;border-radius:6px;padding:10px;margin:10px 0;background:#f6f8fa}"
          "svg{max-width:100%;height:auto}")


def _page(title: str, body: str) -> str:
    return (f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" "
            f"content=\"width=device-width, initial-scale=1\"><title>{escape(title)}</title><style>{_STYLE}</style>"
            f"</head><body>{body}</body></html>")


def page(app, link: dict, f: dict, token: str, done: str | None = None) -> str:
    """§3.2 items 1, 3 and 6: the unit, the problem, since when and now; the frozen trend with the fault shaded;
    and the Fixed form. Nothing else of the install."""
    from baler.single import findings_chart

    tz = fx.site_tz(app, f["site"] or None)
    snap, frozen_ = fx.chart_for(app, f, time.time())  # #470: the frozen chart, or the fault period drawn now
    if "state_word" not in f:
        f = fx.public(app, f, None)
    j = f["judgeable"]  # judgeable(), through public()
    w = j["now_words"].replace("happening now", "happening right now", 1)
    now_word = "" if j.get("persists") else escape(w[0].upper() + w[1:] + ".")  # PERSISTS: the fixed card says it
    parts = [f"<p class=\"muted\">Sent to {escape(link['name'])}</p>", f"<h1>{escape(f['equip_dis'] or '')}</h1>",
             f"<p class=\"muted\">{escape(f['location'] or '')}</p>", f"<p>{escape(_problem(app, f))}</p>",
             f"<p>{escape(f['start_words'][0].upper() + f['start_words'][1:])}. <span class=\"now\">{now_word}</span></p>"]
    if f.get("judged") and f["judged"] != "judged":
        parts.append(f"<p class=\"muted\">Data: {escape(f['judged'])} (the evidence this finding was raised on)</p>")
    if f["action"]:
        parts.append(f"<div class=\"card\"><b>Check first:</b> {escape(f['action'])}</div>")
    if snap and snap.get("no_readings"):  # nothing stored left for the period: said, never an empty chart
        parts.append(f"<div class=\"card\"><p class=\"muted\">{escape(snap['no_readings'][0].upper() + snap['no_readings'][1:])}"
                     ".</p></div>")
    elif snap:
        said = [] if frozen_ else [live_label(snap)]  # #470: drawn now from the stored readings, never frozen
        parts.append("<div class=\"card\">" + findings_chart.svg(snap, 640, 220) + "<p class=\"muted\" style=\"font-size:"
                     "12px\">" + "<br>".join(escape(x) for x in said + findings_chart.legend(snap)) + "</p></div>")
    if done:
        parts.append(f"<div class=\"card\"><b>{escape(done)}</b></div>")
    if f["state"] in fx.OPEN:
        parts.append(f"<form method=\"post\" action=\"/f/{escape(token)}/fixed\" class=\"card\"><b>Fixed</b>"
                     "<label>What did you find?<textarea name=\"found\" rows=\"3\" maxlength=\"2000\"></textarea></label>"
                     "<label>What did you do? (needed)<textarea name=\"done\" rows=\"3\" maxlength=\"2000\" required>"
                     "</textarea></label><button type=\"submit\">Report it fixed</button></form>")
    elif f["state"] == "fixed":
        c = f["correction"] or {}
        parts.append(f"<div class=\"card\">Reported fixed by {escape(str(c.get('by') or ''))} on "
                     f"{escape(fx.local(c.get('at'), tz) or '')}. " + (
                         escape(j["persists"] + ".") if j.get("persists") else
                         "Baler is watching the data to confirm it stays fixed." if j["ok"] else
                         escape(j["words"][0].upper() + j["words"][1:] + ": " + j["clock"]) + (
                             "" if j["restarts"] else " until its data comes back, then it restarts") + ".") + "</div>")
    else:
        parts.append(f"<div class=\"card\">{escape(fx.WORDS[f['state']])}.</div>")
    parts.append(f"<p class=\"muted\" style=\"font-size:12px\">This page shows one finding and works until "
                 f"{escape(fx.local(link['expires_at'], tz) or '')}. Finding F-{f['number']}.</p>")
    return _page(f"{f['equip_dis']} - finding F-{f['number']}", "".join(parts))


def _gone(why: str) -> str:
    return _page("Link not available", f"<h1>This link doesn't work</h1><p>{escape(why)}.</p><p class=\"muted\">Ask "
                 "whoever sent it for a new one.</p>")


def register(app) -> None:
    from baler.single import access
    from baler.single.app import BadRequest, body_length, json_body, require, send_json

    def found(h, claims, fid):
        f = fx.load(app, fid)
        if f is None or not fx.visible(access.scope(app, claims), f):
            send_json(h, 404, {"error": "no such finding"})
            return None
        return f

    @app.route("POST", "/findings/", "/findings/{n}/send", "/findings/{n}/links/{n}/revoke")
    def post_send(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        parts = path.strip("/").split("/")
        f = found(h, claims, int(parts[1]))
        if not f:
            return
        actor = fx.actor_of(app, claims)
        try:
            if parts[2] == "send":
                out = send(app, f["id"], json_body(h), actor, base_url(app, h))
                out["finding"] = fx.public(app, out["finding"], claims)
                send_json(h, 200, out)
            else:
                send_json(h, 200, revoke(app, f["id"], int(parts[3]), actor))
        except fx.FindingError as exc:
            send_json(h, exc.status, {"error": str(exc)})

    @app.route("GET", "/findings/", "/findings/{n}/links")
    def get_links(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        f = found(h, claims, int(path.strip("/").split("/")[1]))
        if f:
            tz = fx.site_tz(app, f["site"] or None)
            send_json(h, 200, [{**x, **{f"{k}_local": fx.local(x[k], tz) for k in ("created_at", "expires_at", "revoked_at",
                                                                                 "last_used_at")}}
                               for x in links(app, f["id"])])

    def holder_ok(h, token):
        """The link's page is for the building network only; then the token must work."""
        if not client_on_network(h):
            _send_html(h, 403, _page("Not available here", "<h1>This link works on the building network only</h1>"
                                     "<p>Open it from a device on the building's network.</p>"))
            return None
        try:
            return by_token(app, token)
        except LinkGone as exc:
            _send_html(h, 410, _gone(str(exc)))
            return None

    @app.route("GET", "/f/", "/f/{id}")
    def get_page(h, app, path, query, body):
        token = path.strip("/").split("/")[1]
        got = holder_ok(h, token)
        if not got:
            return
        link, f = got
        now = time.time()
        with app.pool.connection() as conn, conn.transaction():
            conn.execute("UPDATE finding_links SET last_used_at = ? WHERE id = ?", (now, link["id"]))
            # opening the link counts as seen (a HEAD, a link checker, doesn't)
            if h.command == "GET" and conn.execute("UPDATE findings SET state = 'acknowledged', updated_at = ? WHERE id = ? "
                                                   "AND state = 'new'", (now, f["id"])).rowcount:
                fx.event(conn, f["id"], holder(link), "acknowledged", "new", "acknowledged", "opened the link", now=now)
        _send_html(h, 200, page(app, link, fx.load(app, f["id"]), token))

    @app.route("POST", "/f/", "/f/{id}/fixed")
    def post_fixed(h, app, path, query, body):
        token = path.strip("/").split("/")[1]
        got = holder_ok(h, token)
        if not got:
            return
        link, f = got
        n = body_length(h)
        raw = h.rfile.read(n) if n else b""
        ctype = (h.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype == "application/json":
            try:
                req = json.loads(raw or b"{}")
            except ValueError:
                raise BadRequest("the request body isn't valid JSON") from None
            req = req if isinstance(req, dict) else {}
        else:
            form = parse_qs(raw.decode("utf-8", "replace"), max_num_fields=10)
            req = {k: v[0] for k, v in form.items() if k in ("found", "done")}
        req = {k: v for k, v in req.items() if k in ("found", "done")}  # nothing else of the record is reachable
        try:
            fx.act(app, f["id"], "fixed", {**req, "by": link["name"]}, holder(link))
            done = "Thank you: recorded as fixed. Baler will watch the data to confirm it stays fixed."
            status = 200
        except fx.FindingError as exc:
            done, status = f"Not recorded: {exc}", exc.status if exc.status in (400, 409) else 400
        _send_html(h, status, page(app, link, fx.load(app, f["id"]), token, done))
