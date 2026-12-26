"""Failed sign-ins and bad keys, slowed down (QA A2).

What is held, and when (each a 429 with Retry-After, 2, 4, 8 ... seconds after
the last failure, at most MAX_DELAY):
- an account *from one address*, after FREE wrong passwords in a row. The
  attacker's address is held, not the account: the admin signing in from
  their own machine is never refused because someone elsewhere is guessing.
- an address, after ADDRESS_FREE wrong passwords across any accounts (a
  spray from one machine).
- an address, after FREE tokens or API keys that were never ours.
Across all addresses, an account that has seen ACCOUNT_SLOW failures is
slowed, never refused: each sign-in attempt for it waits SLOW_DELAY first.
That is the backstop against a guess spread over many addresses.

Never a permanent lockout: a success clears that (account, address) count,
and a key quiet for FORGET seconds starts again from nothing. Every failure,
refusal and sign-in goes in `auth_audit`, with who and where from.

What counts: a wrong password (UI sign-in, Haystack's SCRAM) and a token or
API key that isn't one of ours (bad signature, garbage). An expired or revoked
token of ours doesn't: a browser left open after sign-out sends those.

Kept in memory: a restart forgets the counts (the audit stays). Simpler than
a table, and an attacker gains one restart's worth of tries."""

from __future__ import annotations

import threading
import time

FREE = 5
ADDRESS_FREE = 20
ACCOUNT_SLOW = 30
SLOW_DELAY = 1.0
MAX_DELAY = 300.0
FORGET = 900.0
KEEP = 10_000  # audit rows kept: a flood of bad keys can't fill the disk

_FREE = {"pair": FREE, "ip": ADDRESS_FREE, "token": FREE}
# what a 429 says held it (QA R4: a hold on the address's wrong passwords was taken for the token hold)
WHY = {"pair": "too many wrong passwords for this account from this address",
       "ip": "too many wrong passwords from this address",
       "token": "too many tokens or API keys that aren't ours from this address"}

SCHEMA = """CREATE TABLE IF NOT EXISTS auth_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, event TEXT NOT NULL, who TEXT, ip TEXT, detail TEXT)"""


def _norm(email: str) -> str:
    return email.strip().lower()


class Throttle:
    def __init__(self, pool, now=time.monotonic, wall=time.time):
        self.pool, self._now, self._wall = pool, now, wall
        self._lock = threading.Lock()
        self._fails: dict[tuple, tuple[int, float]] = {}  # key -> (failures in a row, monotonic time of the last)
        with pool.connection() as conn:
            conn.execute(SCHEMA)

    @staticmethod
    def login_keys(ip: str | None, email: str | None) -> list[tuple]:
        """A sign-in: this account from this address, and this address."""
        ip = ip or "?"
        return ([("pair", _norm(email), ip)] if email else []) + [("ip", ip)]

    @staticmethod
    def token_keys(ip: str | None) -> list[tuple]:
        return [("token", ip or "?")]

    def _count(self, key: tuple, now: float) -> tuple[int, float]:
        n, last = self._fails.get(key, (0, 0.0))
        if n and now - last > FORGET:
            self._fails.pop(key, None)
            return 0, 0.0
        return n, last

    @staticmethod
    def _delay(kind: str, n: int) -> float:
        free = _FREE[kind]
        return 0.0 if n < free else min(MAX_DELAY, 2.0 ** (n - free + 1))

    def wait(self, keys: list[tuple]) -> float:
        """Seconds until these may try again (0: now)."""
        return self.wait_why(keys)[0]

    def wait_why(self, keys: list[tuple]) -> tuple[float, str]:
        """Seconds until these may try again (0: now), and which count holds them, in words."""
        now, worst, why = self._now(), 0.0, ""
        with self._lock:
            for k in keys:
                n, last = self._count(k, now)
                left = self._delay(k[0], n) - (now - last)
                if left > worst:
                    worst, why = left, WHY[k[0]]
        return max(0.0, worst), why

    def slow(self, email: str | None) -> float:
        """The backstop: seconds to wait before checking a password for this account (0 or SLOW_DELAY)."""
        if not email:
            return 0.0
        with self._lock:
            n, _ = self._count(("account", _norm(email)), self._now())
        return SLOW_DELAY if n >= ACCOUNT_SLOW else 0.0

    def failed(self, keys: list[tuple], event: str, who: str | None, ip: str | None, detail: str = "") -> None:
        now = self._now()
        with self._lock:
            for k in keys + ([("account", _norm(who))] if who else []):
                n, _ = self._count(k, now)
                self._fails[k] = (n + 1, now)
        self.audit(event, who, ip, detail)

    def succeeded(self, email: str, ip: str | None) -> None:
        with self._lock:
            self._fails.pop(("pair", _norm(email), ip or "?"), None)

    def refused(self, who: str | None, ip: str | None, wait: float, why: str = "") -> None:
        self.audit("throttled", who, ip, f"told to wait {wait:.0f} s" + (f": {why}" if why else ""))

    def audit(self, event: str, who: str | None, ip: str | None, detail: str = "") -> None:
        with self.pool.connection() as conn:
            conn.execute("INSERT INTO auth_audit (ts, event, who, ip, detail) VALUES (?,?,?,?,?)",
                         (self._wall(), event, who, ip, detail[:500]))
            conn.execute("DELETE FROM auth_audit WHERE id <= (SELECT max(id) FROM auth_audit) - ?", (KEEP,))

    def recent(self, limit: int = 100) -> list[dict]:
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT ts, event, who, ip, detail FROM auth_audit ORDER BY id DESC LIMIT ?",
                                (limit,)).fetchall()
        return [dict(zip(("ts", "event", "who", "ip", "detail"), r)) for r in rows]
