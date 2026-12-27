"""Run with PYTHONPATH on an older Baler's src/ (tests/test_single_start_older_files.py): the data file that code
makes, argv[1]. With argv[2] == "data", what that code stores in it: points with history (the newest since deleted),
a rule, alarms and findings, through that code's own connection."""

import sys

from baler.single import db
from baler.single import history as hist

path, data = sys.argv[1], sys.argv[2:] == ["data"]
pool = db.Pool(path)
if data:
    with hist.writer("machine", "legacy install"), pool.connection() as conn:
        hist.write_point_values(conn, [(f"urn:point:t/p{i}", float(i), 1_700_000_000_000 + k * 60_000, None)
                                       for i in range(1, 6) for k in range(3)])
    with pool.connection() as conn, conn.transaction():
        conn.execute("DELETE FROM points WHERE id = (SELECT max(id) FROM points)")
        conn.execute("INSERT INTO rules (id, name, filter, code, created_at) VALUES ('r1', 'Too warm', 'point', "
                     "'x > 1', 1.0)")
        conn.executemany("INSERT INTO alarms (rule_id, point_uri, message, severity, opened_at, cleared_at) "
                         "VALUES ('r1', ?, 'too warm', 'warning', ?, ?)",
                         [(f"urn:point:t/p{i}", 1000.0 * i, None if i == 3 else 1000.0 * i + 500) for i in (1, 2, 3)])
        fill = {"site": "urn:site:s1", "kind": "rule", "rule_id": "r1", "class": "comfort", "state": "open"}
        for n in (1, 2):
            cols = [r for r in conn.execute("PRAGMA table_info(findings)").fetchall()
                    if r[3] and r[4] is None and not r[5]]  # NOT NULL, no default, not the key
            vals = {c[1]: fill.get(c[1], n if c[2].upper() in ("INTEGER", "REAL") else f"{c[1]} {n}") for c in cols}
            vals["number"] = n
            conn.execute(f"INSERT INTO findings ({', '.join(vals)}) VALUES ({', '.join('?' * len(vals))})",
                         list(vals.values()))
pool.close()
print("built")
