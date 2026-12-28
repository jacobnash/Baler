"""Failed sign-ins and bad keys, slowed down (QA A2).

What is held, and when (each a 429 with Retry-After, 2, 4, 8 ... seconds after
the last failure, at most MAX_DELAY):
- an account *from one address*, after FREE wrong passwords in a row. The
  attacker's address is held, not the account: the admin signing in from
  their own machine is never refused because someone elsewhere is guessing.
- an address, after ADDRESS_FREE wrong passwords across any accounts (a
  spray from one machine).
- an address, after FREE tokens or API keys that were never ours.
- a repair link's page (findings_handoff): an address, after LINK_FREE links that don't work; and the links that
  begin alike, after LINK_USES requests for them, working or not.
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

import contextlib
import threading
import time

from baler.single import db

FREE = 5
ADDRESS_FREE = 20
LINK_FREE = 20
LINK_USES = 60
ACCOUNT_SLOW = 30
SLOW_DELAY = 1.0
MAX_DELAY = 300.0
FORGET = 900.0
FAILS = 4000  # counts held before the forgotten ones (FORGET) are dropped
KEEP = 10_000  # audit rows kept of each event: a flood of bad keys can't fill the disk, nor push the sign-ins out
# ponytail: a refusal, a dead key's use or a Console run repeated by the same caller from the same address is one row
# for REPEAT_S from its first, with a count. The count is kept in memory and stored at each power of two (a loop would
# otherwise be a write a time): a restart loses what came after the last one stored, up to half, and starts a new row
REPEAT_S = 600.0
# an admin's own runs could otherwise push out the ones before them: kept without limit, as reading changes are
KEPT = ("Console run",)
WHO = 254  # characters of a name kept in a row: what a sign-in calls itself is whatever was sent
QUICK_MS = 100  # how long an answer waits for its audit row when another writer holds the database

_FREE = {"pair": FREE, "ip": ADDRESS_FREE, "token": FREE, "link_ip": LINK_FREE, "link": LINK_USES}
# what a 429 says held it (QA R4: a hold on the address's wrong passwords was taken for the token hold)
WHY = {"pair": "too many wrong passwords for this account from this address",
       "ip": "too many wrong passwords from this address",
       "token": "too many tokens or API keys that aren't ours from this address",
       "link_ip": "too many links that don't work from this address", "link": "too many requests for one link"}

SCHEMA = """CREATE TABLE IF NOT EXISTS auth_audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, event TEXT NOT NULL, who TEXT, ip TEXT, detail TEXT)"""
EVENT_INDEX = "CREATE INDEX IF NOT EXISTS auth_audit_event ON auth_audit (event, id)"  # what the trim reads


def _times(detail: str, n: int) -> str:
    return f"{detail[:440]} ({n} times within {REPEAT_S / 60:.0f} minutes)"


def _norm(email: str) -> str:
    return email.strip().lower()[:WHO]  # as typed by anyone: no account has a longer one


class Throttle:
    def __init__(self, pool, now=time.monotonic, wall=time.time):
        self.pool, self._now, self._wall = pool, now, wall
        self._lock = threading.Lock()
        self._fails: dict[tuple, tuple[int, float]] = {}  # key -> (failures in a row, monotonic time of the last)
        self._sweep_at = FAILS  # entries in _fails at which failed() next drops the forgotten ones
        self._rows: dict[tuple, tuple[int, int, float]] = {}  # audit_repeats: what -> (row id, times, when it began)
        with pool.connection() as conn:
            conn.execute(SCHEMA)
            conn.execute(EVENT_INDEX)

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
        self.count(keys + ([("account", _norm(who))] if who else []))
        self.audit(event, who, ip, detail)

    def count(self, keys: list[tuple]) -> None:
        now = self._now()
        with self._lock:
            for k in keys:
                n, _ = self._count(k, now)
                self._fails[k] = (n + 1, now)
            if len(self._fails) > self._sweep_at:
                self._fails = {k: v for k, v in self._fails.items() if now - v[1] <= FORGET}
                self._sweep_at = max(FAILS, 2 * len(self._fails))  # not a pass over all of them at every failure

    def succeeded(self, email: str, ip: str | None) -> None:
        with self._lock:
            self._fails.pop(("pair", _norm(email), ip or "?"), None)

    def refused(self, who: str | None, ip: str | None, why: str = "") -> None:
        """A sign-in or token told to wait. Anyone can send these in a loop, so one row for what is held (REPEAT_S):
        the account from that address, or the address alone, whatever accounts it names."""
        who = _norm(who or "") if why == WHY["pair"] else None
        self.audit_repeats("throttled", who, ip, f"told to wait: {why}", quick=True)

    def audit(self, event: str, who: str | None, ip: str | None, detail: str = "", wait_ms: int | None = None) -> int:
        """One row; its id. `wait_ms`: how long to wait for another writer (sqlite3.OperationalError after it)."""
        with self.writing(wait_ms) as conn, conn.transaction():
            rid = conn.execute("INSERT INTO auth_audit (ts, event, who, ip, detail) VALUES (?,?,?,?,?) RETURNING id",
                               (self._wall(), event, who and who[:WHO], ip, detail[:500])).fetchone()[0]
            if event not in KEPT:
                conn.execute("DELETE FROM auth_audit WHERE event = ? AND id <= (SELECT id FROM auth_audit WHERE event = ? "
                             "ORDER BY id DESC LIMIT 1 OFFSET ?)", (event, event, KEEP))
        return rid

    @contextlib.contextmanager
    def writing(self, wait_ms: int | None):
        """The connection, waiting `wait_ms` for another writer (None: the usual 30 s)."""
        with self.pool.connection() as conn:
            was = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            if wait_ms is not None:
                conn.execute(f"PRAGMA busy_timeout={int(wait_ms)}")
            try:
                yield conn
            finally:
                if wait_ms is not None:
                    conn.execute(f"PRAGMA busy_timeout={int(was)}")

    def audit_repeats(self, event: str, who: str | None, ip: str | None, detail: str = "", quick: bool = False) -> None:
        """audit() for what a client can do in a loop: the same again within REPEAT_S counts up in the row it has.
        `quick`: an answer is waiting on it. When another writer holds the database it is written from a thread."""
        what, now = (event, who and who[:WHO], ip, detail), self._now()
        with self._lock:
            row = self._rows.get(what)
            if row and now - row[2] < REPEAT_S:
                row[1] += 1
                if row[0] is None or row[1] & (row[1] - 1):  # its row is being written, or this count is kept here only
                    return
            else:
                if len(self._rows) >= 1000:  # bounded, oldest first
                    for k in list(self._rows)[:500]:
                        del self._rows[k]
                self._rows.pop(what, None)
                row = self._rows[what] = [None, 1, now]

        def write(wait_ms=None):
            try:
                if row[0] is None:
                    row[0] = self.audit(event, who, ip, detail, wait_ms)
                else:
                    with self.writing(wait_ms) as conn:
                        conn.execute("UPDATE auth_audit SET detail = ? WHERE id = ?", (_times(detail, row[1]), row[0]))
            except Exception:
                if wait_ms is None and row[0] is None:
                    with self._lock:
                        self._rows.pop(what, None)  # not written: the next one tries again
                raise

        try:
            write(QUICK_MS if quick else None)
        except Exception as exc:
            if not quick or not db.failed(exc, operational=True):
                raise
            threading.Thread(target=write, name="audit", daemon=True).start()

    def recent(self, limit: int = 100, event: str | None = None, before: float | None = None) -> list[dict]:
        """The newest rows, each count as it stands now. `event`: only those of that name, so that no other kind can
        crowd them out; `before`: only those earlier than that time (epoch seconds), for the ones beyond `limit`."""
        with self._lock:
            counts = {r[0]: _times(what[3], r[1]) for what, r in self._rows.items() if r[0] is not None and r[1] > 1}
        where = [w for w, v in (("event = ?", event), ("ts < ?", before)) if v is not None]
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT id, ts, event, who, ip, detail FROM auth_audit"
                                + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?",
                                (*(v for v in (event, before) if v is not None), limit)).fetchall()
        return [dict(zip(("ts", "event", "who", "ip", "detail"), (*r[1:5], counts.get(r[0], r[5])))) for r in rows]
