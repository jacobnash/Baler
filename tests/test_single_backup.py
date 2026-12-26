"""backup/restore: a round trip gives the same records and history; restore
refuses a directory with data and an archive that doesn't match its manifest."""

import io
import json
import tarfile
from datetime import timedelta

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
import synthetic_dataset as dataset

from baler.single import backup as bk


@pytest.fixture()
def data(tmp_path):
    from baler.haystack_import import import_records
    from baler.single import history
    from baler.single.app import App

    d = tmp_path / "data"
    app = App(d)
    import_records(app.store, [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))], "site")
    pts = {r["bid"]: r for r in dataset.point_records(dataset.SMALL)}
    ts = dataset.timestamps(dataset.YEAR_START, dataset.YEAR_START + timedelta(days=3))
    with app.pool.connection() as conn:
        vals = dataset.series(pts["s1.ahu1.dat"], ts)
        history.write_point_values(conn, [("urn:point:haystack/site/s1.ahu1.dat", float(v), t, "°F")
                                          for t, v in zip(ts, vals.tolist())])
    app.accounts.create_user("admin@example.com", "correct-horse-9", "admin")
    yield d, app  # left open: backup runs beside a live App, as beside a running server
    app.close()


def _state(app):
    from baler.single import history

    recs = sorted(oh.to_zinc(oh.Grid.from_rows([dict(r)])) for r in app.backend.read_filter("id", None))
    with app.pool.connection() as conn:
        ts, v = history.read_arrays(conn, "urn:point:haystack/site/s1.ahu1.dat")
    return recs, ts.tolist(), v.tolist()


def test_backup_beside_a_live_app_restores_the_same_records_and_history(data, tmp_path):
    from baler.single.app import App

    d, live = data
    out = bk.backup(d, tmp_path / "b.tar.gz")
    assert out["counts"]["points"] >= 1 and out["counts"]["users"] == 1
    assert out["counts"]["triples"] == len(live.store) > 1000  # the live store's unflushed writes too
    res = bk.restore(tmp_path / "b.tar.gz", tmp_path / "restored")
    assert res["ok"], res
    restored = App(tmp_path / "restored")
    try:
        assert _state(restored) == _state(live)
    finally:
        restored.close()


def test_restore_refuses_a_directory_with_data(data, tmp_path):
    d, _live = data
    bk.backup(d, tmp_path / "b.tar.gz")
    with pytest.raises(SystemExit):
        bk.restore(tmp_path / "b.tar.gz", d)


def test_restore_reports_an_archive_that_doesnt_match_its_manifest(data, tmp_path):
    d, _live = data
    bk.backup(d, tmp_path / "b.tar.gz")
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(tmp_path / "b.tar.gz") as src, tarfile.open(bad, "w:gz") as dst:
        for m in src.getmembers():
            f = src.extractfile(m) if m.isfile() else None
            if m.name == "baler.db":
                body = f.read()
                body = body[:-1] + bytes([body[-1] ^ 1])
                m.size = len(body)
                dst.addfile(m, io.BytesIO(body))
            else:
                dst.addfile(m, f)
    res = bk.restore(bad, tmp_path / "r2")
    assert not res["ok"] and any("baler.db" in p for p in res["problems"]), res


def test_the_database_the_archive_and_a_restore_are_owner_only(data, tmp_path):
    """They hold the session-signing key, source passwords and the keys Baler signs Windrow commands with."""
    import os
    import stat

    d, _live = data
    mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)
    assert mode(d / "baler.db") == 0o600
    old = os.umask(0o022)
    try:
        bk.backup(d, tmp_path / "b.tar.gz")
    finally:
        os.umask(old)
    assert mode(tmp_path / "b.tar.gz") == 0o600
    with tarfile.open(tmp_path / "b.tar.gz") as tar:
        assert tar.getmember("baler.db").mode & 0o077 == 0
    assert bk.restore(tmp_path / "b.tar.gz", tmp_path / "restored")["ok"]
    assert mode(tmp_path / "restored" / "baler.db") == 0o600


@pytest.mark.parametrize("filtered", [True, False], ids=["data-filter", "older-python"])
@pytest.mark.parametrize("kind", ["dotdot", "absolute", "symlink", "fifo"])
def test_restore_refuses_a_member_that_is_not_a_plain_file_inside_the_directory(tmp_path, monkeypatch, kind, filtered):
    """Code scanning #75: with tarfile's data filter (3.12, 3.10.12+, 3.11.4+)
    or without it, an archive member that would land outside the data
    directory, or that is a link or a device/FIFO, is refused and nothing of
    the restore is left behind."""
    if not filtered:
        monkeypatch.delattr(tarfile, "data_filter", raising=False)
    elif not hasattr(tarfile, "data_filter"):
        pytest.skip("this Python has no tarfile data filter")
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.addfile(tarfile.TarInfo("manifest.json"), io.BytesIO(b""))
        m = tarfile.TarInfo({"dotdot": "../escaped", "absolute": str(tmp_path / "escaped")}.get(kind, "graph"))
        m.type = {"symlink": tarfile.SYMTYPE, "fifo": tarfile.FIFOTYPE}.get(kind, tarfile.REGTYPE)
        m.linkname = str(tmp_path / "escaped") if kind == "symlink" else ""
        tar.addfile(m, io.BytesIO(b""))
    refused = (SystemExit, tarfile.FilterError) if filtered else SystemExit
    if filtered and kind == "absolute":  # the data filter drops the leading /: inside, then the empty manifest fails
        refused = ValueError
    with pytest.raises(refused):
        bk.restore(bad, tmp_path / "r" / "data")
    assert not (tmp_path / "escaped").exists() and not (tmp_path / "r" / "data").exists()
