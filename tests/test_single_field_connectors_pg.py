"""The SQL field connector against a real PostgreSQL server. Needs BALER_TEST_PG (a libpq URL to an account
that may create databases and roles, without its password) and BALER_TEST_PG_PASSWORD; skipped otherwise.
Each test gets its own database and an unprivileged reader that can only SELECT the readings table."""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
ADMIN = os.environ.get("BALER_TEST_PG")
pytestmark = pytest.mark.skipif(not ADMIN, reason="set BALER_TEST_PG to a test PostgreSQL server")


def _admin(db=None):
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    info = conninfo_to_dict(ADMIN)
    if db:
        info["dbname"] = db
    return psycopg.connect(make_conninfo(**info), password=os.environ.get("BALER_TEST_PG_PASSWORD"), autocommit=True)


@pytest.fixture()
def pg():
    from psycopg.conninfo import conninfo_to_dict

    db, reader, pw = f"baler_t_{secrets.token_hex(4)}", f"reader_{secrets.token_hex(4)}", secrets.token_urlsafe(16)
    with _admin() as c:
        c.execute(f'CREATE DATABASE "{db}"')
        c.execute(f"CREATE ROLE \"{reader}\" LOGIN PASSWORD '{pw}'")
    with _admin(db) as c:
        c.execute("CREATE TABLE readings (meter text, ts timestamptz, kwh double precision, unit text)")
        c.execute("CREATE TABLE local_readings (meter text, ts timestamp, kwh double precision)")
        c.execute("CREATE SEQUENCE side_effect")
        c.execute(f'REVOKE ALL ON SCHEMA public FROM PUBLIC; GRANT USAGE ON SCHEMA public TO "{reader}"')
        c.execute(f'GRANT SELECT ON readings, local_readings TO "{reader}"')
    info = conninfo_to_dict(ADMIN)
    url = f"postgresql://{reader}@{info.get('host', '127.0.0.1')}:{info.get('port', 5432)}/{db}"
    yield {"db": db, "url": url, "password": pw, "admin_url": url.replace(reader, info.get("user", "postgres"))}
    with _admin() as c:
        c.execute(f'DROP DATABASE "{db}" WITH (FORCE)')
        c.execute(f'DROP ROLE "{reader}"')


def _rows(db, table, rows):
    with _admin(db) as c, c.cursor() as cur:
        n = len(rows[0])
        cur.executemany(f"INSERT INTO {table} VALUES ({', '.join(['%s'] * n)})", rows)


def _settings(pg, **kw):
    return {"url": pg["url"], "table": "readings", "id_column": "meter", "ts_column": "ts", "value_column": "kwh", **kw}


def _drain(d, s, secrets_, state):
    out = []
    while True:
        got, state = d.poll(s, secrets_, json.loads(json.dumps(state)))  # through JSON, as the database keeps it
        if not got:
            return out, state
        out += got


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc).timestamp()


def test_pg_timestamptz_rows_land_at_their_instant_with_the_password_as_a_secret(pg):
    from baler.single import conn_sql

    _rows(pg["db"], "readings", [("M1", "2026-03-01 00:00:00-05", 10.0, "kWh"), ("M2", "2026-03-01 05:00:00+00", 5.0, "kWh"),
                                 ("M1", "2026-03-01 00:15:00-05", 11.5, "kWh")])
    d = conn_sql.DRIVER
    s = d.check(_settings(pg, unit_column="unit", tz="America/New_York"))
    t = d.test(s, {"password": pg["password"]})
    assert t["columns"] == ["meter", "ts", "kwh", "unit"] and len(t["sample"]) == 3
    out, _st = _drain(d, s, {"password": pg["password"]}, {})
    assert [(p, v, e) for p, v, e, _u in out] == [("M1", 10.0, utc(2026, 3, 1, 5)), ("M2", 5.0, utc(2026, 3, 1, 5)),
                                                    ("M1", 11.5, utc(2026, 3, 1, 5, 15))]
    with pytest.raises(psycopg.OperationalError, match="password"):
        d.poll(s, {"password": "wrong"}, {})


def test_pg_polls_from_its_watermark_each_row_once(pg, monkeypatch):
    from baler.single import conn_sql

    _rows(pg["db"], "readings", [(f"M{i % 2}", f"2026-03-01T00:{m:02d}:00Z", float(m), None) for m in range(10) for i in range(2)])
    d = conn_sql.DRIVER
    monkeypatch.setattr(conn_sql, "MAX_BATCHES", 1)  # one batch a poll: the batch edges are what's tested
    s = d.check(_settings(pg, batch=3))
    sec = {"password": pg["password"]}
    out, st = _drain(d, s, sec, {})
    _rows(pg["db"], "readings", [("M0", "2026-03-01T00:10:00Z", 10.0, None)])
    more, st = _drain(d, s, sec, st)
    seen = [(p, e) for p, _v, e, _u in out + more]
    assert len(seen) == len(set(seen)) == 21  # every row exactly once, none skipped


def test_pg_naive_local_times_across_the_fall_back_hour(pg):
    from baler.single import conn_sql

    _rows(pg["db"], "local_readings", [("M", "2026-11-01 00:50:00", 1), ("M", "2026-11-01 01:50:00", 2)])
    d = conn_sql.DRIVER
    s = d.check(_settings(pg, table="local_readings", tz="America/New_York"))
    sec = {"password": pg["password"]}
    out1, st = _drain(d, s, sec, {})
    _rows(pg["db"], "local_readings", [("M", "2026-11-01 01:10:00", 3), ("M", "2026-11-01 01:50:00", 4),
                                       ("M", "2026-11-01 02:10:00", 5)])
    out2, st = _drain(d, s, sec, st)
    assert [(v, e) for _, v, e, _ in out1 + out2] == [
        (1, utc(2026, 11, 1, 4, 50)), (2, utc(2026, 11, 1, 5, 50)),  # EDT
        (3, utc(2026, 11, 1, 6, 10)), (4, utc(2026, 11, 1, 6, 50)), (5, utc(2026, 11, 1, 7, 10))]  # EST


def test_pg_query_mode_with_a_percent_sign_and_since(pg):
    from baler.single import conn_sql

    _rows(pg["db"], "readings", [("M1", "2026-03-01T00:00:00Z", 3.0, None), ("X1", "2026-03-01T00:00:00Z", 9.0, None),
                                 ("M1", "2026-03-01T00:01:00Z", 4.0, None)])
    d = conn_sql.DRIVER
    s = d.check({"url": pg["url"], "start": "2026-01-01T00:00:00Z",
                 "query": "SELECT 'meter-' || meter, ts, kwh * 2 FROM readings WHERE meter LIKE 'M%' AND ts > :since"})
    out, _st = _drain(d, s, {"password": pg["password"]}, {})
    assert [(p, v, e) for p, v, e, _u in out] == [("meter-M1", 6.0, utc(2026, 3, 1)), ("meter-M1", 8.0, utc(2026, 3, 1, 0, 1))]


def test_pg_reads_only_even_with_an_account_that_could_write(pg):
    """The session is read-only. A query that writes from inside its SELECT (nextval) fails through the reader
    (no grant) and through an account that may write: the server refuses a write in a read-only transaction,
    and a query can't switch the transaction back to read-write first. Nothing changes."""
    from baler.single import conn_sql

    _rows(pg["db"], "readings", [("M1", "2026-03-01T00:00:00Z", 1.0, None)])
    d = conn_sql.DRIVER
    writes = ["SELECT meter, ts, kwh FROM readings WHERE ts > :since AND nextval('side_effect') > 0",
              ("SELECT meter, ts, kwh FROM readings WHERE ts > :since "
               "AND set_config('transaction_read_only', 'off', true) IS NOT NULL AND nextval('side_effect') > 0")]
    s = d.check({"url": pg["url"], "start": "1970-01-01T00:00:00Z", "query": writes[0]})
    with pytest.raises(psycopg.Error):
        d.poll(s, {"password": pg["password"]}, {})
    for q in writes:
        s = d.check({"url": pg["admin_url"], "start": "1970-01-01T00:00:00Z", "query": q})
        with pytest.raises((psycopg.errors.ReadOnlySqlTransaction, psycopg.errors.ActiveSqlTransaction)):
            d.poll(s, {"password": os.environ.get("BALER_TEST_PG_PASSWORD")}, {})  # a write, or a switch to one
    with _admin(pg["db"]) as c:
        assert c.execute("SELECT count(*) FROM readings").fetchone()[0] == 1
        assert c.execute("SELECT last_value, is_called FROM side_effect").fetchone() == (1, False)  # never drawn
