"""The keys single-node signs Windrow commands with (baler.command_sign; item 8a, part 7).

One live key per Windrow instance, (site, instance), as its commands are addressed
(`cmd/<site>/<instance>/...`). Baler makes the key and shows it once: when an admin enrols a device
account with an instance (POST /auth/users {role: device, instance}), when a key is issued or rotated
(POST /writes/keys), and to the Windrow Baler runs itself (baler.single.connectors, in its private
directory like its broker password). After that it is never shown again: not in any answer, not in
/health, not in a log. It is kept in the database file, like the session-signing key and source
passwords: whoever can read that file can sign commands.

    GET  /writes/keys                     admin: each key's id, site, instance, counter, when made and revoked
    POST /writes/keys {site, instance}    admin: a new key for that instance (the old one stops at once)
    POST /writes/keys/revoke {site, instance}   admin: no live key; commands to it are refused here

Without a live key Baler doesn't send a command to that instance at all (CommandKeyMissing).
"""

from __future__ import annotations

import base64
import threading
import time

from baler import command_sign

_COLS = ("kid", "site", "instance", "counter", "account", "created_at", "created_by", "revoked_at", "revoked_by")


class CommandKeyMissing(RuntimeError):
    pass


class CommandKeys:
    def __init__(self, pool):
        self.pool = pool
        self.lock = threading.Lock()  # counter order is publish order: held by the Commander around both

    @staticmethod
    def _check(site, instance) -> tuple[str, str]:
        site, instance = str(site or "").strip(), str(instance or "").strip()
        for name, v in (("site", site), ("instance", instance)):
            if not v or any(c in "/#+" or not c.isprintable() or c.isspace() for c in v) or len(v) > 128:
                raise ValueError(f"{name} is one MQTT topic level, without '/', '#', '+', spaces or control "
                                 "characters")
        return site, instance

    def issue(self, site, instance, by: str | None, account: str | None = None) -> str:
        """A new live key for (site, instance), replacing any live one; returned once, as `<kid>.<key>`."""
        site, instance = self._check(site, instance)
        kid, key = command_sign.new_key()
        now = time.time()
        with self.lock, self.pool.connection() as conn:
            conn.execute("UPDATE command_keys SET revoked_at = ?, revoked_by = ? WHERE site = ? AND instance = ? "
                         "AND revoked_at IS NULL", (now, by, site, instance))
            conn.execute("INSERT INTO command_keys (kid, site, instance, key, counter, account, created_at, created_by) "
                         "VALUES (?,?,?,?,0,?,?,?)",
                         (kid, site, instance, base64.b64encode(key).decode(), account, now, by))
        return command_sign.encode_key(kid, key)

    def revoke(self, site, instance, by: str | None) -> int:
        site, instance = self._check(site, instance)
        with self.lock, self.pool.connection() as conn:
            cur = conn.execute("UPDATE command_keys SET revoked_at = ?, revoked_by = ? WHERE site = ? AND instance = ? "
                               "AND revoked_at IS NULL", (time.time(), by, site, instance))
            return cur.rowcount

    def revoke_account(self, account: str, by: str | None) -> int:
        """When a device account is deleted, the keys enrolled with it go too."""
        with self.lock, self.pool.connection() as conn:
            cur = conn.execute("UPDATE command_keys SET revoked_at = ?, revoked_by = ? WHERE account = ? "
                               "AND revoked_at IS NULL", (time.time(), by, account))
            return cur.rowcount

    def live_kid(self, site, instance) -> str | None:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT kid FROM command_keys WHERE site = ? AND instance = ? AND revoked_at IS NULL",
                               (site, instance)).fetchone()
        return row[0] if row else None

    def list(self) -> list[dict]:
        """Every key, live and revoked, without the key itself."""
        with self.pool.connection() as conn:
            rows = conn.execute(f"SELECT {', '.join(_COLS)} FROM command_keys ORDER BY created_at DESC").fetchall()
        return [dict(zip(_COLS, r)) for r in rows]

    def sign(self, site: str, instance: str, topic: str, command: dict) -> dict:
        """`command` signed with the instance's live key and its next counter. Call with `self.lock` held through
        the publish, so counters go out in order."""
        with self.pool.connection() as conn:
            row = conn.execute("SELECT kid, key, counter FROM command_keys WHERE site = ? AND instance = ? "
                               "AND revoked_at IS NULL", (site, instance)).fetchone()
            if row is None:
                raise CommandKeyMissing(f"no command key for Windrow {site}/{instance}: issue one "
                                        f"(POST /writes/keys) and give it to that instance")
            # above the last one signed, and never below the time in ms: a database restored from a backup (an
            # older counter) still signs above whatever Windrow last accepted, as long as the clock moves on
            now_ms = int(time.time() * 1000)
            kid, key, ctr = row[0], base64.b64decode(row[1]), max(int(row[2]) + 1, now_ms)
            conn.execute("UPDATE command_keys SET counter = ? WHERE kid = ?", (ctr, kid))
        return command_sign.sign(key, kid, ctr, now_ms, topic, site, instance, command)
