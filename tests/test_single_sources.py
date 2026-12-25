"""Continuous Haystack pull (baler.single.sources): one single-node pulls
another over the real Haystack API (SCRAM login, read, hisRead) on a
schedule. The first run brings records and history, a later run only
what's new, each run checks itself, and a bad password is recorded."""

from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "bench"))
import dataset

UTC = timezone.utc


def _serve(app):
    from baler.single.app import make_server

    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single import history as hist
    from baler.single.app import App

    src = App(tmp_path_factory.mktemp("src"), graph_in_memory=True)
    import_records(src.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    src.accounts.create_user("reader@example.com", "correct-horse-9", "viewer")
    t0 = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(hours=3)
    with src.pool.connection() as conn:
        hist.write_point_values(conn, [(f"urn:point:haystack/site/{b}", 50.0 + i, t0 + timedelta(minutes=15 * i))
                                       for b in ("s1.ahu1.dat", "s1.ahu2.dat") for i in range(8)])
    dst = App(tmp_path_factory.mktemp("dst"), graph_in_memory=True)
    dst.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    s_srv, s_base = _serve(src)
    d_srv, d_base = _serve(dst)
    tok = requests.post(d_base + "/auth/login", json={"email": "admin@example.com", "password": "correct-horse-9"}).json()
    yield src, dst, s_base, d_base, {"Authorization": f"Bearer {tok['token']}"}
    for s in (s_srv, d_srv):
        s.shutdown()
    src.close()
    dst.close()


def test_a_source_pulls_records_and_then_only_new_history(pair):
    from baler.single import history as hist
    from baler.single import sources

    src, dst, s_base, d_base, h = pair
    r = requests.post(d_base + "/sources", headers=h, json={
        "name": "Old Haxall", "url": s_base + "/api", "username": "reader@example.com",
        "password": "correct-horse-9", "schedule": "every 15min", "since": "2026-01-01"})
    assert r.status_code == 200, r.text
    s = r.json()
    assert "password" not in s and s["key"] == "old-haxall"
    run = requests.post(d_base + f"/sources/{s['id']}/run", headers=h).json()
    assert run["ok"], (run, requests.get(d_base + f"/sources/{s['id']}/report", headers=h).text[:3000])
    n_src = len(src.backend.read_filter("point", None))
    assert len(dst.backend.read_filter("point", None)) == n_src
    pts = dst.backend.read_filter('dis=="S1.AHU1 Discharge Air Temp"', None)
    assert len(pts) == 1 and pts[0]["curVal"].val == 57.0
    report = requests.get(d_base + f"/sources/{s['id']}/report", headers=h)
    assert report.status_code == 200 and "differ" in report.text.lower() or "0" in report.text
    # a new sample at the source: the next scheduled run brings just that
    with src.pool.connection() as conn:
        hist.write_point_values(conn, [("urn:point:haystack/site/s1.ahu1.dat", 99.0, datetime.now(UTC))])
    first = requests.get(d_base + "/sources", headers=h).json()[0]["last_start"]
    time.sleep(1)
    assert sources.tick(dst, time.time() + 16 * 60) == [s["id"]]
    deadline = time.time() + 120
    while time.time() < deadline and (dst.sources_running or
                                      requests.get(d_base + "/sources", headers=h).json()[0]["last_start"] == first):
        time.sleep(0.3)
    got = requests.get(d_base + "/sources", headers=h).json()[0]
    assert got["last_ok"] is True, got
    pts = dst.backend.read_filter('dis=="S1.AHU1 Discharge Air Temp"', None)
    assert pts[0]["curVal"].val == 99.0
    with dst.pool.connection() as conn:
        from baler import haystack_api as ha

        assert len(hist.read_arrays(conn, ha.ref_to_uri(pts[0]["id"].id), 0, 2**42)[0]) == 9


def test_a_bad_password_is_recorded_not_raised(pair):
    _, _, s_base, d_base, h = pair
    s = requests.post(d_base + "/sources", headers=h, json={
        "name": "wrong", "url": s_base + "/api", "username": "reader@example.com", "password": "nope"}).json()
    run = requests.post(d_base + f"/sources/{s['id']}/run", headers=h).json()
    assert run["ok"] is False and run["error"]
    listed = {x["name"]: x for x in requests.get(d_base + "/sources", headers=h).json()}
    assert listed["wrong"]["last_ok"] is False
    assert requests.delete(d_base + f"/sources/{s['id']}", headers=h).json() == {"deleted": 1}
    assert requests.post(d_base + "/sources", headers=h, json={"name": "x", "url": "ftp://x", "username": "u",
                                                               "password": "p"}).status_code == 400


@pytest.fixture
def outage(tmp_path):
    """A source single-node that can go down and come back on the same port, and a Baler pulling it."""
    from baler.haystack_import import import_records
    from baler.single import sources
    from baler.single.app import App, make_server

    src = App(tmp_path / "src", graph_in_memory=True)
    import_records(src.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))],
                   "site")
    src.accounts.create_user("reader@example.com", "correct-horse-9", "viewer")
    dst = App(tmp_path / "dst", graph_in_memory=True)
    box = {"srv": make_server(src, "127.0.0.1", 0)}
    port = box["srv"].server_address[1]
    threading.Thread(target=box["srv"].serve_forever, daemon=True).start()

    def down():
        box["srv"].shutdown()
        box["srv"].server_close()

    def up():
        box["srv"] = make_server(src, "127.0.0.1", port)
        threading.Thread(target=box["srv"].serve_forever, daemon=True).start()
    s = sources.save(dst, {"name": "Old SkySpark", "url": f"http://127.0.0.1:{port}/api", "username": "reader@example.com",
                           "password": "correct-horse-9", "schedule": "every 15min", "since": "2026-01-01",
                           "point_filter": 'point and dis=="S1.AHU1 Discharge Air Temp"'})
    yield src, dst, s, down, up
    box["srv"].shutdown()
    src.close()
    dst.close()


SRC_URI = "urn:point:haystack/site/s1.ahu1.dat"


def _held(app, uri):
    from baler.single import history as hist

    with app.pool.connection() as conn:
        ts, vals = hist.read_arrays(conn, uri, 0, 2**42)
    return dict(zip((int(t) for t in ts), (float(v) for v in vals)))


def _dst_uri(dst):
    from baler import haystack_api as ha

    return ha.ref_to_uri(dst.backend.read_filter('dis=="S1.AHU1 Discharge Air Temp"', None)[0]["id"].id)


def _rewind(dst, seconds):
    """As if the last good run was `seconds` ago: every checkpoint moved back."""
    with dst.pool.connection() as conn:
        conn.execute("UPDATE haystack_pull_checkpoint SET last_pulled_ts = last_pulled_ts - ?", (seconds,))


@pytest.mark.parametrize("gap_s", [600, 86400], ids=["10 minutes", "a day"])
def test_a_source_outage_is_caught_up_without_gaps(outage, gap_s):
    """The source unreachable for a while: runs fail and say so, the pull shows how far behind it is,
    and when the source is back one run brings every sample written meanwhile, none missing."""
    from baler.single import history as hist
    from baler.single import sources

    src, dst, _, down, up = outage
    now = datetime.now(UTC).replace(microsecond=0)
    with src.pool.connection() as conn:  # history before the outage
        hist.write_point_values(conn, [(SRC_URI, 50.0 + i, now - timedelta(seconds=gap_s) - timedelta(minutes=15 * (8 - i)))
                                       for i in range(8)])
    assert sources.run(dst, sources.sources(dst, with_password=True)[0])["ok"]
    _rewind(dst, gap_s)  # the last good run, `gap_s` ago
    step = 60 if gap_s <= 3600 else 900
    during = [(SRC_URI, 70.0 + i, now - timedelta(seconds=gap_s) + timedelta(seconds=step * i))
              for i in range(gap_s // step)]
    with src.pool.connection() as conn:  # the source keeps collecting while Baler can't reach it
        hist.write_point_values(conn, during)
    down()
    res = sources.run(dst, sources.sources(dst, with_password=True)[0])
    listed = sources.sources(dst)[0]
    assert res["ok"] is False and res["error"] and listed["last_ok"] is False
    assert listed["state"] == "failing" and listed["behind_s"] >= gap_s - 5, listed
    up()
    res = sources.run(dst, sources.sources(dst, with_password=True)[0])
    assert res["ok"], res
    listed = sources.sources(dst)[0]
    assert listed["state"] == "ok" and listed["behind_s"] < 60, listed
    want, got = _held(src, SRC_URI), _held(dst, _dst_uri(dst))
    assert len(want) == 8 + len(during) and got == want  # every sample, the same values at the same times


def test_a_late_write_at_the_source_still_arrives(outage):
    """A sample the source writes after Baler's run, stamped before it (a connector catching up):
    the next run's overlap re-reads the last hour and brings it."""
    from baler.single import history as hist
    from baler.single import sources

    src, dst, _, _, _ = outage
    now = datetime.now(UTC).replace(microsecond=0)
    with src.pool.connection() as conn:
        hist.write_point_values(conn, [(SRC_URI, 50.0 + i, now - timedelta(minutes=15 * (8 - i))) for i in range(8)])
    assert sources.run(dst, sources.sources(dst, with_password=True)[0])["ok"]
    with src.pool.connection() as conn:  # late: stamped 20 minutes ago, written now
        hist.write_point_values(conn, [(SRC_URI, 99.5, now - timedelta(minutes=22))])
    assert sources.run(dst, sources.sources(dst, with_password=True)[0])["ok"]
    assert _held(dst, _dst_uri(dst)) == _held(src, SRC_URI)


def test_a_late_write_older_than_the_overlap_is_flagged_not_silently_lost(outage):
    """A sample stamped two hours before the last run, written after it: past the one-hour overlap,
    so the pull doesn't fetch it. The run's check (the source's hisSize against what is held) sees
    the difference and the source shows failing, rather than reporting ok with a hole."""
    from baler.single import history as hist
    from baler.single import sources

    src, dst, _, _, _ = outage
    now = datetime.now(UTC).replace(microsecond=0)
    with src.pool.connection() as conn:
        hist.write_point_values(conn, [(SRC_URI, 50.0 + i, now - timedelta(minutes=15 * (12 - i))) for i in range(12)])
    assert sources.run(dst, sources.sources(dst, with_password=True)[0])["ok"]
    with src.pool.connection() as conn:
        hist.write_point_values(conn, [(SRC_URI, 99.5, now - timedelta(minutes=125))])
    res = sources.run(dst, sources.sources(dst, with_password=True)[0])
    assert res["ok"] is False and "check found differences" in res["error"]
    assert sources.sources(dst)[0]["state"] == "failing"
    assert len(_held(dst, _dst_uri(dst))) == 12  # not fetched: the check is what says so
