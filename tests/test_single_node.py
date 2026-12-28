"""Single-node Baler (baler.single): the history codec and store, and the
one-process server end to end over real HTTP with openhay's client. No
services: SQLite and an in-memory Oxigraph."""

from __future__ import annotations

import json
import math
import sys
import threading
from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset

from baler.single import chunks
from baler.single import history as hist
from baler.single.db import Pool

UTC = timezone.utc


# ------------------------------------------------------------------ codec

@pytest.mark.parametrize("values", [
    np.array([1.5, 2.25, -3.0, 0.0]),
    np.array([math.pi, math.e, 1e-300, 1e300]),          # no exact decimal scale: float64 path
    np.array([1.0, np.nan, 3.0, 4.0]),                    # NaN = null
    np.array([True, False, True, True]),
    ["a", "ü€😀", "", "x\ny"],
    [1.0, "on", True, None],
])
def test_chunk_round_trip_is_exact(values):
    ts = np.array([0, 900_000, 1_800_000, 3_600_001], dtype=np.int64)  # irregular, ms
    got_ts, got = chunks.unpack(chunks.pack(ts, values))
    assert np.array_equal(got_ts, ts)
    if isinstance(values, np.ndarray):
        assert got.dtype == values.dtype
        assert np.array_equal(got, values, equal_nan=values.dtype.kind == "f")
    else:
        assert got == values


def test_negative_zero_and_regular_timestamps():
    ts = np.arange(0, 672 * 900_000, 900_000, dtype=np.int64)
    v = np.zeros(672)
    v[3] = -0.0
    blob = chunks.pack(ts, v)
    assert len(blob) < 100  # a regular week of a constant: header-sized
    got_ts, got = chunks.unpack(blob)
    assert np.array_equal(got, v)
    assert np.array_equal(got_ts, ts)


def test_dataset_point_compresses_well():
    rec = next(r for r in dataset.point_records(dataset.SMALL) if r["bid"] == "s1.ahu1.dat")
    t = dataset.timestamps()[:672]
    v = dataset.series(rec, t)
    blob = chunks.pack(t * 1000, v)
    assert len(blob) / 672 < 5  # bytes a sample (measured 3.6)
    assert np.array_equal(chunks.unpack(blob)[1], v)


# ------------------------------------------------------------------ history store

@pytest.fixture
def pool(tmp_path):
    p = Pool(tmp_path / "baler.db")
    yield p
    p.close()


def _t(minutes: int) -> datetime:
    return datetime(2026, 3, 1, tzinfo=UTC) + timedelta(minutes=minutes)


def test_bulk_and_hot_writes_read_back_in_order(pool):
    with pool.connection() as conn:
        bulk = [("urn:point:a", float(i), _t(15 * i)) for i in range(100)]
        assert hist.write_point_values(conn, bulk) == 100
        assert hist.stats(conn)["hotSamples"] == 0  # a bulk write lands in chunks
        hist.write_point_values(conn, [("urn:point:a", 999.0, _t(15 * 5))])  # overwrite one, hot
        hist.write_point_values(conn, [("urn:point:a", 1000.0, _t(15 * 100))])
        assert hist.stats(conn)["hotSamples"] == 2
        got = hist.read_range_many(conn, ["urn:point:a"], _t(0), _t(15 * 101), 10_000)["urn:point:a"]
        rows, truncated = got
        assert not truncated and len(rows) == 101
        assert rows[5] == (_t(75), 999.0)  # hot wins over the chunk
        assert rows[-1] == (_t(1500), 1000.0)
        before = rows
        assert hist.compact(conn) == 2
        assert hist.stats(conn)["hotSamples"] == 0
        assert hist.read_range_many(conn, ["urn:point:a"], _t(0), _t(15 * 101), 10_000)["urn:point:a"][0] == before


def test_half_open_range_limit_and_latest(pool):
    with pool.connection() as conn:
        hist.write_point_values(conn, [("urn:point:b", i * 1.5, _t(i)) for i in range(60)])
        rows, truncated = hist.read_range_many(conn, ["urn:point:b"], _t(10), _t(20), 5)["urn:point:b"]
        assert truncated and [r[0] for r in rows] == [_t(i) for i in range(10, 15)]
        rows, _ = hist.read_range_many(conn, ["urn:point:b"], _t(10), _t(20), 100)["urn:point:b"]
        assert rows[-1][0] == _t(19)  # end is exclusive
        assert hist.read_latest_many(conn, ["urn:point:b", "urn:point:none"]) == {"urn:point:b": (_t(59), 59 * 1.5)}
        assert hist.probe_points(conn, ["urn:point:b"], "ts", [], [], newest=False) == {"urn:point:b": (_t(0),)}
        # an older write doesn't move curVal back
        hist.write_point_values(conn, [("urn:point:b", -1.0, _t(-5))])
        assert hist.read_latest_many(conn, ["urn:point:b"])["urn:point:b"][1] == 59 * 1.5
        assert hist.probe_points(conn, ["urn:point:b"], "ts", [], [], newest=False)["urn:point:b"] == (_t(-5),)


def test_kinds_survive_chunks_and_hot(pool):
    with pool.connection() as conn:
        vals = [True, False] * 10
        hist.write_point_values(conn, [("urn:point:bool", v, _t(i)) for i, v in enumerate(vals)])
        hist.write_point_values(conn, [("urn:point:str", s, _t(i)) for i, s in enumerate(["on", "off", "ü"] * 6)])
        hist.write_point_values(conn, [("urn:point:mix", v, _t(i)) for i, v in enumerate([1.0, None, "x", True] * 5)])
        hist.write_point_values(conn, [("urn:point:nan", v, _t(i)) for i, v in enumerate([float("nan"), 1.0] * 10)])
        out = hist.read_range_many(conn, ["urn:point:bool", "urn:point:str", "urn:point:mix", "urn:point:nan"],
                                   _t(0), _t(100), 1000)
        assert [v for _, v in out["urn:point:bool"][0]] == vals
        assert [v for _, v in out["urn:point:str"][0]] == ["on", "off", "ü"] * 6
        assert [v for _, v in out["urn:point:mix"][0]] == [1.0, None, "x", True] * 5
        nan_vals = [v for _, v in out["urn:point:nan"][0]]
        assert math.isnan(nan_vals[0]) and nan_vals[1] == 1.0  # a NaN value is not a null


def test_ms_precision_and_numpy_fast_path(pool):
    with pool.connection() as conn:
        t0 = datetime(2026, 5, 1, 12, 0, 0, 123000, tzinfo=UTC)
        hist.write_point_values(conn, [("urn:point:c", float(i), t0 + timedelta(milliseconds=i)) for i in range(40)])
        ts, v = hist.read_arrays(conn, "urn:point:c")
        assert v.dtype == np.float64 and len(v) == 40
        assert ts[0] == int(t0.timestamp() * 1000) and ts[1] - ts[0] == 1


# ------------------------------------------------------------------ the server, over HTTP

@pytest.fixture(scope="module")
def server(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    data = tmp_path_factory.mktemp("single")
    app = App(data, graph_in_memory=True)
    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, rows, "site")
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield app, f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    app.close()


def _client(base):
    c = oh.Client(base + "/api")
    c.login("admin@example.com", "correct-horse-9")
    return c


def _rows(g):
    return g.rows if hasattr(g, "rows") else g


def test_haystack_read_nav_and_his_round_trip(server):
    _app, base = server
    c = _client(base)
    assert c.about()["productName"] == "Baler"
    points = _rows(c.read("point"))
    assert len(points) == len(dataset.point_records(dataset.SMALL))
    assert len(_rows(c.read("site"))) == 2
    assert len(_rows(c.read("ahu"))) == 4
    nav = _rows(c.nav(None))
    # Haxall's shape: the root is the sites alone, each site's nav its equips (siteRef)
    assert sorted(r.get("dis") for r in nav) == sorted(r["dis"] for r in dataset.records(dataset.SMALL) if r.get("site"))
    s1 = next(r for r in nav if r.get("dis") == "Riverside Hospital")
    under = _rows(c.nav(s1["navId"]))
    want = [r for r in dataset.records(dataset.SMALL) if r.get("equip") and r["bid"].startswith("s1.")]
    assert sorted(r["bid"] for r in under) == sorted(r["bid"] for r in want)
    rec = next(r for r in points if r.get("bid") == "s1.ahu1.dat")
    src = next(r for r in dataset.point_records(dataset.SMALL) if r["bid"] == "s1.ahu1.dat")
    ts = dataset.timestamps(dataset.YEAR_START, dataset.YEAR_START + timedelta(days=2))
    vals = dataset.series(src, ts)
    zone = oh.haystack_tz("New_York")
    grid = oh.Grid(meta={"id": rec["id"]}, cols=[oh.Col("ts"), oh.Col("val")],
                   rows=[{"ts": datetime.fromtimestamp(int(t), UTC).astimezone(zone), "val": oh.Number(float(v), "°F")}
                         for t, v in zip(ts, vals)])
    c.call("hisWrite", grid)
    his = c.his_read(rec["id"], "2026-01-02")
    assert np.array_equal(np.array([r["val"].val for r in his.rows]), vals[96:192])
    assert his.rows[0]["ts"].tzinfo.key == "America/New_York"
    cur = _rows(c.read('bid=="s1.ahu1.dat"'))[0]
    assert cur["curVal"].val == vals[-1] and "his" in cur
    wid, watched = c.watch_sub("t", [rec["id"]])
    assert len(watched) == 1 and c.watch_poll(wid) == []


def test_auth_is_required_and_setup_is_first_run_only(server):
    import requests

    _app, base = server
    assert requests.get(base + "/api/about").status_code == 401
    assert requests.get(base + "/api/read", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert requests.get(base + "/auth/setup").json() == {"needsSetup": False}
    r = requests.post(base + "/auth/setup", json={"email": "x@example.com", "password": "another-pass-1"})
    assert r.status_code == 409
    assert requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "bad"}).status_code == 401
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com",
                                                    "password": "correct-horse-9"}).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    assert requests.get(base + "/auth/me", headers=h).json()["email"] == "admin@example.com"
    assert requests.post(base + "/auth/logout", headers=h).status_code == 200
    assert requests.get(base + "/auth/me", headers=h).status_code == 401  # revoked


def test_http_ingest_creates_point_and_history(server):
    import requests

    _app, base = server
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com",
                                                    "password": "correct-horse-9"}).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    r = requests.post(base + "/ingest", headers=h, json=[{"point": "bench/ahu-9/sat", "value": 55.5, "ts": 1767225600},
                                                         {"point": "bench/ahu-9/sat", "value": 56.0, "ts": 1767226500}])
    assert r.json() == {"written": 2}
    c = _client(base)
    his = c.his_read(oh.Ref("urn:point:bench~2Fahu-9~2Fsat"), "2026-01-01,2026-01-02")
    assert [x["val"].val if hasattr(x["val"], "val") else x["val"] for x in his.rows] == [55.5, 56.0]
    # the id exactly as the API shows it lands on the same point
    r = requests.post(base + "/ingest", headers=h, json={"point": "urn:point:bench~2Fahu-9~2Fsat", "value": 57.0,
                                                         "ts": 1767227400})
    assert r.json() == {"written": 1}
    his = c.his_read(oh.Ref("urn:point:bench~2Fahu-9~2Fsat"), "2026-01-01,2026-01-02")
    assert len(his.rows) == 3


def test_pool_lends_connections_instead_of_one_per_thread(tmp_path):
    """A thread per HTTP request used to leave a connection (and its file
    handles) behind until its locals were collected; on free-threaded CPython
    that ran a container out of descriptors at 1,024."""
    import threading

    from baler.single.db import Pool

    pool = Pool(tmp_path / "t.db")

    def work():
        with pool.connection() as conn, pool.connection() as again:  # nested: the same one
            assert conn is again
            conn.execute("SELECT 1").fetchone()

    for _ in range(30):
        ts = [threading.Thread(target=work) for _ in range(10)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
    assert pool.opened <= Pool.MAX_IDLE + 10
    with pool.connection() as conn, pytest.raises(ZeroDivisionError), conn.transaction():
        conn.execute("CREATE TABLE IF NOT EXISTS x (a)")
        raise ZeroDivisionError
    with pool.connection() as conn:
        assert not conn.sql.in_transaction
    pool.close()


def test_records_create_edit_and_delete_over_http(server):
    """POST/PATCH/DELETE /records, as compose's ingest_api serves them; the
    read index sees each change, and every change is logged."""
    import requests

    app, base = server
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com",
                                                    "password": "correct-horse-9"}).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}
    c = _client(base)
    ahu = _rows(c.read('bid=="s1.ahu1"'))[0]["id"]
    r = requests.post(base + "/records", headers=h, json={"kind": "point", "key": "hand/ahu1/rat", "dis": "Return Air",
                                                          "equip": str(ahu), "tags": {"sensor": True, "temp": True}})
    assert r.status_code == 201, r.text
    assert requests.post(base + "/records", headers=h, json={"kind": "point", "key": "hand/ahu1/rat", "dis": "x",
                                                             "equip": str(ahu)}).status_code == 409
    new = _rows(c.read('dis=="Return Air"'))
    assert len(new) == 1 and new[0]["equipRef"] == ahu and "sensor" in new[0]
    pid = new[0]["id"]
    r = requests.patch(base + "/records", headers=h, json={"id": str(pid), "set": {"soak": "yes"}, "remove": ["temp"]})
    assert r.status_code == 200, r.text
    got = _rows(c.read('soak=="yes"'))
    assert [g["id"] for g in got] == [pid] and "temp" not in got[0]
    assert requests.patch(base + "/records", headers=h, json={"id": str(pid), "set": {"id": "x"}}).status_code == 400
    assert requests.delete(base + "/records", headers=h, params={"id": str(pid)}).status_code == 200
    assert _rows(c.read('soak=="yes"')) == []
    assert requests.delete(base + "/records", headers=h, params={"id": str(pid)}).status_code == 404
    with app.pool.connection() as conn:
        acts = [a for (a,) in conn.execute("SELECT action FROM record_edits ORDER BY id")]
    assert acts[-3:] == ["create", "edit", "delete"]


def test_a_worker_pool_serves_and_idle_clients_cannot_hold_it(tmp_path, monkeypatch):
    """BALER_WORKERS bounds the threads serving connections; a client that
    connects and sends nothing holds a worker only until the client timeout."""
    import socket
    import time
    import urllib.request

    from baler.single.app import App, make_server

    monkeypatch.setenv("BALER_WORKERS", "2")
    monkeypatch.setenv("BALER_CLIENT_TIMEOUT_S", "1")
    app = App(tmp_path, graph_in_memory=True)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert urllib.request.urlopen(base + "/health", timeout=5).status == 200
        idle = [socket.create_connection(srv.server_address) for _ in range(2)]  # both workers, waiting
        t = time.perf_counter()
        assert urllib.request.urlopen(base + "/health", timeout=10).status == 200
        waited = time.perf_counter() - t
        assert 0.5 < waited < 4, waited  # served once the idle ones timed out, not never
        for s in idle:
            s.close()
    finally:
        srv.shutdown()
        srv.server_close()
        app.close()


def test_the_plain_history_api(server):
    """History by topic with a Bearer token: POST /ingest, GET /ingest/history?point=&start=&end=,
    DELETE /ingest/history?point=&ts=."""
    import requests

    _app, base = server
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"},
                        timeout=10).json()["token"]
    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {tok}"
    ing = base + "/ingest/"
    body = [{"point": "p:demo:r:ext1", "value": 70.0 + i, "ts": 1767225600.0 + 900 * i} for i in range(4)]
    assert s.post(base + "/ingest", json=body, timeout=10).json() == {"written": 4}
    got = s.get(ing + "history", params={"point": "p:demo:r:ext1", "start": 1767225600, "end": 1767225600 + 2700},
                timeout=10).json()
    assert got == [{"ts": 1767225600.0 + 900 * i, "value": 70.0 + i} for i in range(3)]  # [start, end)
    r = s.delete(ing + "history", params={"point": "p:demo:r:ext1", "ts": 1767225600 + 900, "reason": "test"}, timeout=10)
    assert r.status_code == 204
    assert s.delete(ing + "history", params={"point": "p:demo:r:ext1", "ts": 1767225600 + 900, "reason": "test"}, timeout=10).status_code == 404
    left = s.get(ing + "history", params={"point": "p:demo:r:ext1"}, timeout=10).json()
    assert [x["value"] for x in left] == [70.0, 72.0, 73.0]
    assert requests.get(ing + "history", params={"point": "p:demo:r:ext1"}, timeout=10).status_code == 401


def test_deleting_one_sample_from_a_chunk_and_the_ends(tmp_path):
    from datetime import datetime, timedelta, timezone

    from baler.single import history as hist
    from baler.single.app import App

    app = App(tmp_path, graph_in_memory=True)
    try:
        t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        uri = "urn:point:x/chunked"
        with app.pool.connection() as conn:
            hist.write_point_values(conn, [(uri, float(i), t0 + timedelta(minutes=15 * i)) for i in range(400)])
            assert conn.execute("SELECT count(*) FROM hot").fetchone()[0] == 0  # it went to chunks
            ms = lambda i: int((t0 + timedelta(minutes=15 * i)).timestamp() * 1000)
            assert hist.delete_point_value(conn, uri, ms(5))
            assert not hist.delete_point_value(conn, uri, ms(5))
            assert hist.delete_point_value(conn, uri, ms(399)) and hist.delete_point_value(conn, uri, ms(0))
            ts, v = hist.read_arrays(conn, uri)
            assert len(ts) == 397 and 5.0 not in v.tolist() and v[0] == 1.0 and v[-1] == 398.0
            first, last, lv = conn.execute("SELECT first_ts, last_ts, last_v FROM points WHERE uri = ?", (uri,)).fetchone()
            assert (first, last, lv) == (ms(1), ms(398), 398.0)
    finally:
        app.close()


def test_api_keys_work_as_bearer_and_in_haystack_and_revoke_at_once(server):
    """A named key, shown once, usable as `Bearer <key>` on the JSON routes and
    as Haystack's `BEARER authToken=<key>`; refused on the next request after
    an admin revokes it, and never able to manage keys unless it is an admin key."""
    import requests

    _app, base = server
    tok = requests.post(base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"},
                        timeout=10).json()["token"]
    admin = {"Authorization": f"Bearer {tok}"}
    r = requests.post(base + "/auth/api-keys", json={"name": "haxall his ext", "role": "operator"}, headers=admin,
                      timeout=10)
    assert r.status_code == 201
    made = r.json()
    key = made.pop("key")
    assert made["name"] == "haxall his ext" and made["role"] == "operator" and made["revoked_at"] is None
    listed = requests.get(base + "/auth/api-keys", headers=admin, timeout=10).json()
    assert key not in str(listed) and any(k["id"] == made["id"] for k in listed)  # shown once, never listed

    s = requests.Session()
    s.headers["Authorization"] = f"Bearer {key}"
    body = [{"point": "p:demo:r:key1", "value": 1.5, "ts": 1767225600.0}]
    assert s.post(base + "/ingest/ingest", json=body, timeout=10).status_code == 200  # an operator writes (compose's URL)
    # sites: None, every site (a key made for nobody; item 8a)
    assert s.get(base + "/auth/me", timeout=10).json() == {"apiKey": "haxall his ext", "role": "operator", "sites": None,
                                                              "tz": "America/New_York"}  # the zone times show in (#407)
    assert s.get(base + "/auth/api-keys", timeout=10).status_code == 403  # not an admin key
    assert s.post(base + "/auth/logout", timeout=10).status_code == 400  # revoked by an admin, not logged out
    hay = requests.get(base + "/api/about", headers={"Authorization": f"BEARER authToken={key}"}, timeout=10)
    assert hay.status_code == 200

    assert requests.delete(base + f"/auth/api-keys/{made['id']}", headers=admin, timeout=10).status_code == 200
    assert s.get(base + "/ingest/history", params={"point": "p:demo:r:key1"}, timeout=10).status_code == 401
    hay = requests.get(base + "/api/about", headers={"Authorization": f"BEARER authToken={key}"}, timeout=10)
    assert hay.status_code in (401, 403)
    assert requests.delete(base + "/auth/api-keys/nope", headers=admin, timeout=10).status_code == 404
    bad = requests.post(base + "/auth/api-keys", json={"name": "", "role": "viewer"}, headers=admin, timeout=10)
    assert bad.status_code == 400
    bad = requests.post(base + "/auth/api-keys", json={"name": "x", "role": "device"}, headers=admin, timeout=10)
    assert bad.status_code == 400


def test_api_key_cli(tmp_path):
    import subprocess

    def cli(*a):
        return subprocess.run([sys.executable, "-m", "baler.single", "api-key", *a, "--data", str(tmp_path)],
                              capture_output=True, text=True, timeout=60, check=False)

    made = cli("create", "--name", "grafana", "--role", "viewer", "--expires-days", "30")
    assert made.returncode == 0, made.stderr
    assert made.stdout.strip().splitlines()[-1].count(".") == 2  # the JWT, on the last line
    row = json.loads(cli("list").stdout)[0]
    kid = row["id"]
    assert 29 * 86400 < row["expires_at"] - row["created_at"] < 31 * 86400
    assert cli("create", "--name", "plain").returncode == 0  # not said: 90 days
    assert cli("create", "--name", "forever", "--expires-days", "never").returncode == 0
    rows = {k["name"]: k for k in json.loads(cli("list").stdout)}
    assert 89 * 86400 < rows["plain"]["expires_at"] - rows["plain"]["created_at"] < 91 * 86400
    assert rows["forever"]["expires_at"] is None and rows["plain"]["sites"] == "all"
    pool = Pool(tmp_path / "baler.db")
    from baler.single.accounts import SingleAccounts

    SingleAccounts(pool).create_user("ann@example.com", "a long password 1", "viewer", sites=["urn:equip:a", "urn:equip:b"])
    pool.close()
    assert cli("create", "--name", "one", "--sites", "@urn:equip:a, urn:equip:b").returncode == 0
    assert cli("create", "--name", "ann's", "--user", "ann@example.com", "--sites", "urn:equip:a").returncode == 0
    rows = {k["name"]: k for k in json.loads(cli("list").stdout)}
    assert rows["one"]["sites"] == ["urn:equip:a", "urn:equip:b"] and rows["one"]["user"] is None
    assert rows["ann's"]["sites"] == ["urn:equip:a"] and rows["ann's"]["user"] == "ann@example.com"
    for bad, says in ((("--expires-days", "abc"), "expires_in_days must be"), (("--sites", "alpha"), "not a site id"), (("--sites", ""), "not a site id"),
                      (("--user", "nobody@example.com"), "no such user"),
                      (("--user", "ann@example.com", "--sites", "urn:equip:c"), "can't reach a site they can't")):
        r = cli("create", "--name", "bad", *bad)
        assert r.returncode == 2 and says in r.stderr and "Traceback" not in r.stderr, (bad, r.stderr)
    assert cli("revoke", "--id", kid).returncode == 0
    assert {k["name"]: k["revoked_at"] is not None for k in json.loads(cli("list").stdout)}["grafana"]
    assert cli("revoke", "--id", "nope").returncode == 1


def test_synchronous_is_a_setting(tmp_path, monkeypatch):
    monkeypatch.setenv("BALER_SYNCHRONOUS", "full")
    p = Pool(tmp_path / "a.db")
    with p.connection() as conn:
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    p.close()
    monkeypatch.setenv("BALER_SYNCHRONOUS", "off")
    with pytest.raises(ValueError):
        Pool(tmp_path / "b.db")
