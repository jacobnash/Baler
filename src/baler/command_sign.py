"""Signed commands on Windrow's command channel (`cmd/<site>/<instance>/...`), format v1.

The broker's topic ACL keeps one site's devices off another site's command tree, but a command that
writes a point or sets a credential must not rest on the broker alone: the embedded broker has been seen
to deliver a message its ACL never checked (a client's last will). So every command Baler sends carries a
MAC under a key issued to that one Windrow instance, and Windrow refuses anything that does not verify.

A signed command is the usual JSON object plus one field, `sig`:

    {"action": "point_write", "topic": "...", "value": 70, "priority": 8, "request_id": "...", ...,
     "sig": {"v": 1, "kid": "ck_3f2a9c1d", "ctr": 41, "ts": 1797840000123, "mac": "<64 hex digits>"}}

- `kid`: the key's id. The key itself is 32 random bytes, handed to the instance once, as
  `<kid>.<base64url key>` (WINDROW_COMMAND_KEY).
- `ctr`: a counter, strictly increasing for each key: the last one plus one, or the time in ms if larger (so a
  restored database still signs above what was accepted). The receiver keeps the highest it has accepted (on
  disk, across restarts) and refuses any command whose counter isn't above it: a replay.
- `ts`: when it was signed, in milliseconds since the epoch. The receiver refuses one outside a small window
  of its own clock: stale.
- `mac`: HMAC-SHA256 under the key, in lower-case hex, of the UTF-8 bytes of these lines joined by "\n":

      baler-cmd-v1
      <topic the command is published on>
      <site>
      <instance>
      <action>
      <kid>
      <ctr>
      <ts>
      <the command without `sig`, as JSON: keys sorted, separators "," and ":", ASCII only>

The receiver checks topic, site and instance against what it is and where the message arrived, so a
command signed for one instance (or one action) can't be moved to another. Compare MACs in constant time.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets

VERSION = 1
PREFIX = "baler-cmd-v1"
KEY_BYTES = 32


def new_key() -> tuple[str, bytes]:
    """A new key id and key."""
    return f"ck_{secrets.token_hex(4)}", secrets.token_bytes(KEY_BYTES)


def encode_key(kid: str, key: bytes) -> str:
    """The form an instance is given its key in: `<kid>.<base64url key>`."""
    return f"{kid}.{base64.urlsafe_b64encode(key).decode().rstrip('=')}"


def decode_key(text: str) -> tuple[str, bytes]:
    kid, _, b64 = str(text).strip().partition(".")
    if not kid or not b64:
        raise ValueError("a command key is <kid>.<base64url key>")
    key = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
    if len(key) < 16:
        raise ValueError("a command key is at least 16 bytes")
    return kid, key


def body_bytes(command: dict) -> bytes:
    """The command without `sig`, as the MAC covers it."""
    return json.dumps({k: v for k, v in command.items() if k != "sig"}, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode()


def mac(key: bytes, topic: str, site: str, instance: str, action: str, kid: str, ctr: int, ts: int,
        command: dict) -> str:
    head = "\n".join([PREFIX, topic, site, instance, str(action), kid, str(int(ctr)), str(int(ts))]) + "\n"
    return hmac.new(key, head.encode() + body_bytes(command), hashlib.sha256).hexdigest()


def sign(key: bytes, kid: str, ctr: int, ts: int, topic: str, site: str, instance: str, command: dict) -> dict:
    """The command with its `sig`."""
    out = {k: v for k, v in command.items() if k != "sig"}
    out["sig"] = {"v": VERSION, "kid": kid, "ctr": int(ctr), "ts": int(ts),
                  "mac": mac(key, topic, site, instance, out.get("action"), kid, ctr, ts, out)}  # type: ignore[arg-type]
    return out


def verify_mac(key: bytes, kid: str, topic: str, site: str, instance: str, command: dict) -> bool:
    """The MAC alone (constant time); the receiver checks the counter and the time itself."""
    sig = command.get("sig")
    if not isinstance(sig, dict) or sig.get("v") != VERSION or sig.get("kid") != kid:
        return False
    try:
        want = mac(key, topic, site, instance, command.get("action"), kid, int(sig["ctr"]), int(sig["ts"]), command)  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(want, str(sig.get("mac", "")))
