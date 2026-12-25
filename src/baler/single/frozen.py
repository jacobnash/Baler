"""
Frozen records: a JSON body written once, with its SHA-256, that nothing may change or remove afterwards
(research file 15 §4.5: "the data is stored with the finding ... later events do not rewrite it ... nobody can
quietly alter it"). A later fact is a new record beside the old one, never an update.

Used by findings (finding_snapshots). Built so another owner (file 17's frozen baselines) can reuse it by adding
its table to TABLES and its DDL to the schema; nothing here knows what a body means.

API
    seal(body) -> (text, checksum)
        The canonical JSON of body (sorted keys, no NaN or infinity) and the SHA-256 hex of its UTF-8 bytes.
        Writes nothing: compute the evidence outside a transaction, store it inside one.
    create(conn, table, owner_id, kind, at, who, text, checksum, event_id=None) -> id
        Insert one record. text and checksum are seal()'s; create checks they agree, so a record whose
        checksum does not match its body is never written. event_id: the id of the owner's own event row that
        produced the record (findings passes its finding_events row). What an event means, and whether one
        matches its record, is the owner's to say; this module only keeps the link.
    verify(text, checksum) -> bool
        True when text still hashes to checksum: a reviewer's check that a record (or an exported copy of it)
        is what was frozen.
    list_by_owner(conn, table, owner_id) -> [{id, kind, at, who, checksum, body, intact, event_id}]
        An owner's records, oldest first, each parsed and re-verified (intact = verify(text, checksum)). A body
        that no longer parses comes back as {"unreadable": true}, intact False: reported, never an exception.
    ddl(table, owner_col) -> str
        CREATE TABLE and the triggers that refuse UPDATE, DELETE and INSERT OR REPLACE over an existing record,
        for the schema script. The table must be in TABLES with that owner column.

Tables are a fixed list (TABLES): a table name never comes from a caller's data.
"""

from __future__ import annotations

import hashlib
import hmac
import json

TABLES = {"finding_snapshots": "finding_id"}  # table -> owner column; file 17 adds its baselines table here


def ddl(table: str, owner_col: str) -> str:
    if TABLES.get(table) != owner_col:
        raise ValueError(f"not a frozen table: {table} ({owner_col}); add it to frozen.TABLES first")
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    id INTEGER PRIMARY KEY, {owner_col} INTEGER NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL, who TEXT,
    evidence TEXT NOT NULL, checksum TEXT NOT NULL, event_id INTEGER
);
CREATE INDEX IF NOT EXISTS {table}_owner ON {table} ({owner_col}, id);
CREATE TRIGGER IF NOT EXISTS {table}_kept BEFORE DELETE ON {table}
    BEGIN SELECT RAISE(ABORT, 'frozen evidence is never removed'); END;
CREATE TRIGGER IF NOT EXISTS {table}_fixed BEFORE UPDATE ON {table}
    BEGIN SELECT RAISE(ABORT, 'frozen evidence is never changed: a recompute adds a snapshot'); END;
CREATE TRIGGER IF NOT EXISTS {table}_not_replaced BEFORE INSERT ON {table}
    WHEN EXISTS (SELECT 1 FROM {table} WHERE id = NEW.id)
    BEGIN SELECT RAISE(ABORT, 'frozen evidence is never changed: a recompute adds a snapshot'); END;
"""


def _owner(table: str) -> str:
    if table not in TABLES:
        raise ValueError(f"not a frozen table: {table}")
    return TABLES[table]


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def seal(body) -> tuple[str, str]:
    text = json.dumps(body, sort_keys=True, default=str, allow_nan=False)
    return text, digest(text)


def verify(text: str, checksum: str) -> bool:
    if not (isinstance(text, str) and isinstance(checksum, str)):
        return False
    return hmac.compare_digest(digest(text).encode(), checksum.encode("utf-8", "replace"))


def create(conn, table: str, owner_id: int, kind: str, at: float, who, text: str, checksum: str,
           event_id: int | None = None) -> int:
    col = _owner(table)
    if not verify(text, checksum):
        raise ValueError("the checksum does not match the body")
    return conn.execute(f"INSERT INTO {table} ({col}, kind, at, who, evidence, checksum, event_id) VALUES "
                        "(?,?,?,?,?,?,?) RETURNING id", (owner_id, kind, at, who, text, checksum, event_id)).fetchone()[0]


def list_by_owner(conn, table: str, owner_id: int) -> list[dict]:
    col = _owner(table)
    rows = conn.execute(f"SELECT id, kind, at, who, evidence, checksum, event_id FROM {table} WHERE {col} = ? "
                        "ORDER BY id", (owner_id,)).fetchall()
    out = []
    for i, k, at, who, t, c, ev in rows:
        try:
            body = json.loads(t)
        except (TypeError, ValueError):  # a body that no longer parses is reported, never fatal to its readers
            body = None
        if not isinstance(body, dict):
            body = {"unreadable": True}
        out.append({"id": i, "kind": k, "at": at, "who": who, "checksum": c, "body": body,
                    "intact": verify(t, c) and "unreadable" not in body, "event_id": ev})
    return out
