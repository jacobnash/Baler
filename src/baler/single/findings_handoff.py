"""
Hand-off without a ticket system (research file 15 §3): the finding is sent, not copied.

"Send to..." names a person (a name and an email address; no account is made). The finding becomes Assigned
with that owner and a due date, and the person gets:

- an email that is complete on its own (H2): unit and location, what is wrong, since when, whether it is
  happening now, what to check first, who sent it, the due date, a small chart, and the link. Forwarded into a
  work-order system, nothing is lost;
- a link to that one finding (H3): a random token (256 bits) of which only the SHA-256 is stored, issued to the
  named person, expiring (setting findings.link_days, 14 days by default) and revocable. On the building network
  (private, loopback or link-local addresses) it opens the page. Elsewhere the setting repair_links decides (#579):
  "network", refused; "sign_in", it leads to sign-in and then that finding, under the person's own sites; "link", the
  same page. The page shows the unit, the problem in plain words, since when, what to check first and the frozen
  chart, and two forms: "I've seen this", and "Fixed" (what was found, what was done), which moves the finding to
  Fixed, awaiting verification, under the link holder's name. Opening it changes nothing. It says nothing the email
  didn't: no site, person, cost, rule, other equipment, setpoint or command, and runs no code.

The link's address is the server's public one (BALER_PUBLIC_URL), never what a request says it is. With none set the
email carries no link, and the sender is told.

#479: the link's path and the text sent with it are held in the server's memory, never on disk, so an operator of
the site can show and copy them again from the finding while the link works and the server runs; the address is
built again from the public one, as the email's was.

The same text is offered to copy (H4) for a site that pastes into its own system, and email is optional: with
none configured, the link and text come back to the sender to pass on. The finding says what the email did
(#479, findings.delivery): "emailed" only when the mail layer accepted it, else "link made, not emailed" and why.

    POST /findings/<id>/send {name, email, due?, note?}      operator: assign, make a link, email it
    GET  /findings/<id>/links                                 operator: the links and what each email did
    GET  /findings/<id>/links/<n>/message                     operator: one working link's address and text again
    POST /findings/<id>/links/<n>/revoke                      operator
    GET  /f/<token>                                           the link holder's page
    POST /f/<token>/ack                                       the link holder has seen it
    POST /f/<token>/fixed  (a form: found, done)              the link holder reports it fixed
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import math
import re
import secrets
import threading
import time
from html import escape
from urllib.parse import parse_qs, urlsplit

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
    """The caller is on the building network. A connecting address that is a proxy's says nothing about the client:
    off the network, then, for a request forwarded (it says so in X-Forwarded-For or Forwarded) by a proxy that isn't
    trusted (BALER_TRUSTED_PROXIES), and for one from a trusted proxy that doesn't name the client."""
    import os

    from baler.single.accounts import _is_trusted, _trusted, client_ip

    named = h.headers.get("X-Forwarded-For") is not None
    if _is_trusted(str(h.client_address[0]), _trusted(os.environ.get("BALER_TRUSTED_PROXIES", ""))):
        return named and on_network(client_ip(h))
    return not named and h.headers.get("Forwarded") is None and on_network(client_ip(h))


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
    """(link, finding) for a token that works now; LinkGone for one that never did, was withdrawn or ran out: one
    lookup and one comparison for each, and never which it was."""
    now = now or time.time()
    want = _hash(token)
    with app.pool.connection() as conn:
        row = conn.execute("SELECT id, finding_id, name, email, expires_at, revoked_at, last_used_at, token_hash "
                           "FROM finding_links WHERE token_hash = ?", (want,)).fetchone()
    row = row or (None, None, None, None, 0.0, None, None, "0" * 64)
    works = hmac.compare_digest(row[7], want) and row[5] is None and row[4] > now
    f = fx.load(app, row[1]) if works else None
    if f is None:
        raise LinkGone("no such link")
    return {"id": row[0], "finding_id": row[1], "name": row[2], "email": row[3], "expires_at": row[4],
            "last_used_at": row[6]}, f


def holder(link: dict) -> dict:
    return {"who": link["name"], "email": link["email"], "kind": "link", "role": None, "sub": None,
            "link": link["id"]}


def _problem(app, f: dict) -> str:
    """The problem in plain words: the rule's own description, frozen at creation, never its name or code."""
    snaps = fx.snapshots(app, f["id"], with_series=False)
    desc = ((snaps[0].get("rule") or {}).get("description") if snaps else None) or ""
    return desc or f["title"].split(": ", 1)[-1]


def _not_judged(j: dict) -> str:
    """What someone outside is told of a finding that can't be judged: since when, never why. The reason can hold the
    rule's name and its error, which can name another site's points."""
    return f"not judged since {j['since_local']}" if j.get("since_local") else "not judged right now"


def _persists(j: dict) -> str | None:
    """The sentence for a fault still on since the fix, its reason left out as _not_judged does."""
    said = j.get("persists")
    if not said or j["ok"]:
        return said
    return said.rpartition(", not yet cleared")[0] + f", not yet cleared ({_not_judged(j)})"


def _now_words(f: dict) -> str:
    """Whether it is happening now, for the email and the link's page (`f` through findings.public)."""
    from baler.single import fault_dates

    j, nn = f["judgeable"], f.get("not_now")
    if j.get("persists"):
        return _persists(j)
    if (nn["state"] == fault_dates.CANNOT_CHECK) if nn else not (j["ok"] or j["on"]):
        return _not_judged(j)
    return j["now_words"]


def text(app, f: dict, link_url: str | None, sender: str, expires: float | None, now: float | None = None) -> str:
    """H2 and H4: the hand-off as plain text, complete on its own."""
    now = now or time.time()
    if "state_word" not in f:  # the stored record: the words every other surface uses come from public()
        f = fx.public(app, f, None, now)
    tz = fx.site_tz(app, f["site"] or None)
    now_word = _now_words(f)  # a fault still on since the fix: its one PERSISTS sentence
    lines = [f"{f['equip_dis']} - {f['location'] or 'location not recorded'}",
             f"At fault: {f['at_fault']}",  # #481
             _problem(app, f),
             (f"{f['start_words'][0].upper()}{f['start_words'][1:]}; {now_word}"
             f" ({f['timeline']['count']} time{'s' if f['timeline']['count'] != 1 else ''})."),
             *([f"Data: {f['judged']} (the evidence this finding was raised on)"]
               if f.get("judged") and f["judged"] != "judged" else []),
             f"What to check first: {f['action'] or 'no first check recorded yet: ask the sender'}",
             f"Sent by {sender} on {fx.local(now, tz)}. Due: {fx.local(f['due_at'], tz) or 'no due date'}.",
             f"Finding F-{f['number']} at {f['location'].split(',')[0] if f['location'] else 'the site'}."]
    if link_url:
        where = {"sign_in": "away from the building network it asks you to sign in to Baler; ", "link": ""}.get(
            reach(app), "on the building network only; ")
        lines.append(f"Open it, and report it fixed, here ({where}until {fx.local(expires, tz)}): {link_url}")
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


def reach(app) -> str:
    """Where a link opens (setting repair_links, #579): "network", "sign_in" or "link"."""
    from baler.single import site_settings

    return site_settings.get(app, "repair_links")


NO_ADDRESS = ("This server has no public address, so emails can't carry a link. Set BALER_PUBLIC_URL on the server to the "
              "https address people open Baler at, like https://baler.example.com with nothing after it, and restart it.")


def public_address() -> str | None:
    """The address links are sent with: BALER_PUBLIC_URL, when it is https:// and a host[:port] and nothing else."""
    from baler.password_reset import public_url

    url = public_url()
    try:
        got = urlsplit(url)
    except ValueError:
        return None
    plain = url.lower() == f"https://{got.netloc}".lower() and _HOST.match(got.netloc)
    return f"https://{got.netloc}" if plain else None


def send(app, fid: int, req: dict, actor: dict, base: str | None, now: float | None = None) -> dict:
    """H1: assign to a named person, make their link, and email them when email is set up. `base`: public_address();
    with none the email has no link, and the sender is told and given its path."""
    from baler import mailer
    from baler.single import findings_chart

    now = now or time.time()
    name = fx._text(req, "name", 200, required=True, label="Name")  # #484: the form's labels
    email = fx._text(req, "email", 200, required=True, label="Email")
    if not _EMAIL.match(email):
        raise fx.FindingError("Email is one address, like name@example.com")
    f = fx.load(app, fid)
    if f["state"] not in fx.OPEN:
        raise fx.FindingError(f"a {fx.WORDS[f['state']].lower()} finding isn't sent", 409)
    snap, frozen = fx.chart_for(app, f, now or time.time())  # #470: the most recent fault period
    png = findings_chart.png(snap) if snap and snap.get("series") else None  # before any change: it can't fail after
    f = fx.act(app, fid, "assign", {"owner_name": name, "owner_email": email, "due": req.get("due"),
                                    "note": req.get("note"), "how": "link made"}, actor, now=now)  # #479: no claim of email
    revoke_all(app, fid, actor, "sent to someone else", now)  # one holder at a time
    token, link = issue(app, fid, name, email, actor["who"], now)
    path = f"/f/{token}"
    url = base and base + path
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
        error = fx.NO_MAIL
    detail = {"to": name, "email": email, "link": link["id"], "emailed": emailed, "error": error,
              # who sent it by name (edit._who: an API key by its name), and an address to tell them
              # later only when they have one: never a key's or a device's subject id
              "sender": actor.get("who"), "sender_email": _mailbox(app, actor), "expires_at": link["expires_at"]}
    with app.pool.connection() as conn:
        fx.event(conn, fid, actor, "sent", f["state"], f["state"], note=f"to {name} <{email}>", detail=detail, now=now)
    with _HELD_LOCK:  # #479: to show again, in memory only (only the token's hash is stored)
        held = _held(app)
        held[link["id"]] = (path, body)
        while len(held) > HELD_MAX:
            held.pop(next(iter(held)))
    return {"finding": f, "link": link, "url": url, "path": path, "text": body, "emailed": emailed, "email_error": error,
            "link_error": None if url else NO_ADDRESS, "delivery": fx.delivery(detail)}


HELD_MAX = 2000  # links whose address and text this server holds to show again; the oldest go first
_HELD_LOCK = threading.RLock()


def _held(app) -> dict:
    """#479: {link id: (its path, the text sent with it)} for the links this server made since it started:
    held in memory, never written anywhere (H3: only a token's hash is stored)."""
    with _HELD_LOCK:
        got = getattr(app, "_handoff_held", None)
        if got is None:
            got = app._handoff_held = {}
        return got


def message(app, fid: int, lid: int, now: float | None = None) -> dict:
    """#479: a link's address and the text sent with it, again: {url, text, delivery}. Only while it works (not
    withdrawn, not expired) and this server holds them (it made the link since it started)."""
    now = now or time.time()
    with app.pool.connection() as conn:
        row = conn.execute("SELECT revoked_at, expires_at FROM finding_links WHERE id = ? AND finding_id = ?",
                           (lid, fid)).fetchone()
    if row is None:
        raise fx.FindingError("no such link", 404)
    if row[0] is not None:
        raise fx.FindingError("this link was withdrawn: send the finding again for a new one", 410)
    if row[1] <= now:
        raise fx.FindingError("this link has expired: send the finding again for a new one", 410)
    got = _held(app).get(lid)
    if got is None:
        raise fx.FindingError("this link can't be shown again: only its fingerprint is stored, and Baler has "
                              "restarted since it was made. Send the finding again for a new one", 410)
    path, text_ = got
    base = public_address()  # the address as send() is given it (#579): the server's public one, never the request's
    url = base and base + path
    sent = [e for e in fx.history(app, fid) if e["action"] == "sent" and (e["detail"] or {}).get("link") == lid]
    return {"url": url, "path": path, "text": text_, "link_error": None if url else NO_ADDRESS,
            "delivery": fx.delivery(sent[-1]["detail"] if sent else None)}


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


def _send_html(h, status: int, html: str, headers: tuple = ()) -> None:
    data = html.encode()
    h.send_response(status)
    h._baler_sent = True
    for k, v in (("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))),
                 ("Cache-Control", "no-store"), ("Content-Security-Policy", _CSP), ("Referrer-Policy", "no-referrer"),
                 ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                 ("X-Robots-Tag", "noindex, nofollow"), *headers):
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
    and the forms. Nothing else of the install, and nothing the email didn't say: no site name, no person."""
    from baler.single import findings_chart

    tz = fx.site_tz(app, f["site"] or None)
    snap, frozen_ = fx.chart_for(app, f, time.time())  # #470: the frozen chart, or the fault period drawn now
    if "state_word" not in f:
        f = fx.public(app, f, None)
    j = f["judgeable"]  # judgeable(), through public()
    w = _now_words(f).replace("happening now", "happening right now", 1)
    now_word = "" if j.get("persists") else escape(w[0].upper() + w[1:] + ".")  # PERSISTS: the fixed card says it
    where = fx.location_of(app, fx._records(app, [f["subject"]]).get(f["subject"]), "")  # floor and room, not the site
    parts = [f"<h1>{escape(f['equip_dis'] or '')}</h1>",
             f"<p class=\"muted\">{escape(where)}</p>",
             f"<p id=\"at-fault\"><b>At fault:</b> {escape(f['at_fault'])}</p>",  # #481: the chart's flagged line
             f"<p>{escape(_problem(app, f))}</p>",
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
    if f["state"] in fx.OPEN and (f["state"] == "new" or not link.get("last_used_at")):
        parts.append(f"<form method=\"post\" action=\"/f/{escape(token)}/ack\" class=\"card\">"
                     "<button type=\"submit\">I've seen this</button></form>")
    if f["state"] in fx.OPEN:
        parts.append(f"<form method=\"post\" action=\"/f/{escape(token)}/fixed\" class=\"card\"><b>Fixed</b>"
                     "<label>What did you find?<textarea name=\"found\" rows=\"3\" maxlength=\"2000\"></textarea></label>"
                     "<label>What did you do? (needed)<textarea name=\"done\" rows=\"3\" maxlength=\"2000\" required>"
                     "</textarea></label><button type=\"submit\">Report it fixed</button></form>")
    elif f["state"] == "fixed":
        c = f["correction"] or {}
        said = "".join(f"<br><b>{escape(label)}:</b> {escape(str(text))}" for label, text in fx.repair_says(c))  # #483
        parts.append(f"<div class=\"card\">Reported fixed on "
                     f"{escape(fx.local(c.get('at'), tz) or '')}.{said}<br>" + (
                         escape(_persists(j) + ".") if j.get("persists") else
                         "Baler is watching the data to confirm it stays fixed." if j["ok"] else
                         escape(_not_judged(j).capitalize() + ": " + j["clock"]) + (
                             "" if j["restarts"] else " until its data comes back, then it restarts") + ".") + "</div>")
        parts.append(_after_repair(app, f, j))
    else:
        parts.append(f"<div class=\"card\">{escape(fx.WORDS[f['state']])}.</div>")
    parts.append(f"<p class=\"muted\" style=\"font-size:12px\">This page shows one finding and works until "
                 f"{escape(fx.local(link['expires_at'], tz) or '')}. Finding F-{f['number']}.</p>")
    return _page(f"{f['equip_dis']} - finding F-{f['number']}", "".join(parts))


def _after_repair(app, f: dict, j: dict) -> str:
    """#530: on a fixed finding's link page, how long the unit must run before the check can answer; then what the
    check says so far ("clear so far" or "still showing") with the time it last checked; then, apart, the long
    confirmation with its length and where that length comes from. Times and minutes only: nothing more of the
    site."""
    a = fx.after_repair(app, f, time.time())
    if a is None:
        return ""
    if a["removed"]:  # its rule was deleted: nothing will check it again, said plainly
        held = (f" It needed the unit to run {a['minutes']} minutes after the repair ({a['minutes_are']}, as it was "
                "when this finding was raised)." if a["minutes"] else "")
        return (f"<div class=\"card\" id=\"after-repair\"><p><b>The rule that raised this finding has been removed: no "
                f"further check will answer.</b>{escape(held)}</p></div>")
    at = f" (last checked {a['last_check_local']})" if a["last_check_local"] else " (not checked since the repair yet)"
    wait = (f"The unit must run {a['minutes']} minutes after the repair before the check can answer "
            f"({a['minutes_are']})." if a["minutes"] else "This rule records no delay: the check answers at its next run.")
    if j.get("persists"):
        now = f"Still showing{at}."
    elif not j["ok"]:
        now = ""  # not judged: said above, with since when
    elif not a["answered"]:
        now = f"Too early to say: the check can answer from {a['answer_from_local']}{at}."
    else:
        now = f"Clear so far: the fault has not shown since the repair{at}."
    return (f"<div class=\"card\" id=\"after-repair\"><p>{escape(wait)}</p>"
            + (f"<p><b>{escape(now)}</b></p>" if now else "")
            + f"<p class=\"muted\">Confirmed fixed only after {escape(a['confirm_words'])}; {a['days_clear']} of "
              f"{a['clear_days']} days clear so far.</p></div>")


# the one refusal, whatever the reason: an unknown, expired or withdrawn link, or links not open from outside
GONE = _page("Link not available", "<h1>This link doesn't work here</h1><p>It may have expired or been withdrawn, or it may "
             "open on the building network only.</p><p class=\"muted\">Try from the building's network, or ask whoever "
             "sent it for a new one.</p>")
HELD = _page("Try again later", "<h1>Too many requests</h1><p>Wait a few minutes, then open the link again.</p>")


def register(app) -> None:
    from baler.single import access
    from baler.single.accounts import client_ip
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
                out = send(app, f["id"], json_body(h), actor, public_address())
                out["finding"] = fx.public(app, out["finding"], claims)
                send_json(h, 200, out)
            else:
                send_json(h, 200, revoke(app, f["id"], int(parts[3]), actor))
        except fx.FindingError as exc:
            send_json(h, exc.status, {"error": str(exc)})

    @app.route("GET", "/findings/", "/findings/{n}/links", "/findings/{n}/links/{n}/message")
    def get_links(h, app, path, query, body):
        claims = require(h, app, "operator")
        if not claims:
            return
        parts = path.strip("/").split("/")
        f = found(h, claims, int(parts[1]))
        if f and len(parts) == 5:  # #479: one link's address and text, again
            try:
                send_json(h, 200, message(app, f["id"], int(parts[3])))
            except fx.FindingError as exc:
                send_json(h, exc.status, {"error": str(exc)})
        elif f:
            tz = fx.site_tz(app, f["site"] or None)
            # #479: what each one's email did, from its "sent" event; and whether it can be shown again
            sent = {(e["detail"] or {}).get("link"): e["detail"] for e in fx.history(app, f["id"]) if e["action"] == "sent"}
            kept = _held(app)
            send_json(h, 200, [{**x, **{f"{k}_local": fx.local(x[k], tz) for k in ("created_at", "expires_at", "revoked_at",
                                                                                 "last_used_at")},
                                "delivery": fx.delivery(sent.get(x["id"])), "can_show": x["id"] in kept}
                               for x in links(app, f["id"])])

    def holder_ok(h, path):
        """(link, finding, token) when the page may answer this request; else None, answered: the refusal, the same
        for every reason, or, off the network where links ask for a sign-in, the way to that finding in the app."""
        token = path.strip("/").split("/")[1]
        throttle, ip, mode = app.accounts.throttle, client_ip(h), reach(app)
        outside = not client_on_network(h)
        off = outside and mode not in ("sign_in", "link")  # refused before the token is looked at
        by_ip, by_link = [("link_ip", ip)], [] if off else [("link", token[:8])]
        wait = throttle.wait(by_ip + by_link)
        if wait > 0:
            _send_html(h, 429, HELD, (("Retry-After", str(math.ceil(wait))),))
            return None
        throttle.count(by_link)
        try:
            if off:
                raise LinkGone("off the network")
            link, f = by_token(app, token)
        except LinkGone:
            throttle.count(by_ip)
            throttle.audit_repeats("link refused", None, ip, "a repair link that doesn't work, or not from there", quick=True)
            _send_html(h, 410, GONE)
            return None
        if outside and mode == "sign_in":
            _send_html(h, 303, "", (("Location", f"/ui/#findings/{int(f['id'])}"),))
            return None
        return link, f, token

    def used(conn, link, now):
        conn.execute("UPDATE finding_links SET last_used_at = ? WHERE id = ?", (now, link["id"]))

    @app.route("GET", "/f/", "/f/{id}")
    def get_page(h, app, path, query, body):
        got = holder_ok(h, path)
        if got:  # nothing is changed: a mail scanner opens links too
            link, f, token = got
            _send_html(h, 200, page(app, link, f, token))

    @app.route("POST", "/f/", "/f/{id}/ack")
    def post_ack(h, app, path, query, body):
        got = holder_ok(h, path)
        if not got:
            return
        link, f, token = got
        now = time.time()
        with app.pool.connection() as conn, conn.transaction():
            used(conn, link, now)
            if conn.execute("UPDATE findings SET state = 'acknowledged', updated_at = ? WHERE id = ? AND state = 'new'",
                            (now, f["id"])).rowcount:
                fx.event(conn, f["id"], holder(link), "acknowledged", "new", "acknowledged", "from the link", now=now)
        _send_html(h, 200, page(app, {**link, "last_used_at": now}, fx.load(app, f["id"]), token,
                                "Thank you: recorded as seen."))

    @app.route("POST", "/f/", "/f/{id}/fixed")
    def post_fixed(h, app, path, query, body):
        got = holder_ok(h, path)
        if not got:
            return
        link, f, token = got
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
            with app.pool.connection() as conn:
                used(conn, link, time.time())
            done = "Thank you: recorded as fixed. Baler will watch the data to confirm it stays fixed."
            status = 200
        except fx.FindingError as exc:
            done, status = f"Not recorded: {exc}", exc.status if exc.status in (400, 409) else 400
        _send_html(h, status, page(app, link, fx.load(app, f["id"]), token, done))
