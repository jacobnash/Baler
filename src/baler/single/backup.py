"""Backup and restore of a single-node data directory, one command each.

    baler-single backup  --data DIR --out baler-backup.tar.gz
    baler-single restore --from baler-backup.tar.gz --data NEW_DIR

`backup` runs beside a live server: the graph is copied through a read-only
open of its store (RocksDB's own backup, consistent at that moment) and the
SQLite database (history, accounts, rules, alarms, edits) through SQLite's
online backup API, consistent at its moment. The two are taken a few seconds
apart, graph first: a record added in between has its history but not its
record; the record can be re-added. Stop the server first for a backup that is
one instant.

The archive holds `graph/`, `baler.db` and `manifest.json`: when, from where,
counts (triples, points with history, stored history rows, users) and a SHA-256 of each file.
`restore` refuses a directory that already has data, unpacks, checks every
file's SHA-256 and the counts against the manifest, and exits 1 on a mismatch.
Both leave a note in the server's data directory (`note`), which its System page shows.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

FORMAT = 1
NOTES = "backup-notes.json"  # in the data directory: the last backup and the last tested restore, for the System page


def notes(data: str | Path) -> dict:
    try:
        got = json.loads((Path(data) / NOTES).read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


def note(data: Path, what: str, said: dict) -> None:
    """Keep `said` as the last `what` (backup or restore) of `data`. The backup or restore stands without it."""
    part = data / (NOTES + ".partial")
    try:
        part.write_text(json.dumps({**notes(data), what: said}))
        os.chmod(part, 0o644)  # no secret in it, and the server may run as another user than the backup
        part.replace(data / NOTES)
    except OSError as exc:
        print(f"backup: the System page won't show this: {exc}", file=sys.stderr)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _files(root: Path) -> dict[str, str]:
    """Each file's SHA-256, except SQLite's -wal/-shm, which opening the database makes."""
    return {str(p.relative_to(root)): _sha256(p) for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(("-wal", "-shm"))}


def _counts(db: Path, graph: Path) -> dict:
    import pyoxigraph as ox

    conn = sqlite3.connect(f"file:{db}?mode=ro&immutable=1", uri=True)  # reads, writes nothing beside it
    try:
        points = conn.execute("SELECT count(*) FROM points").fetchone()[0]
        # chunk samples plus hot rows (a hot row can repeat a chunk's until compaction folds it in):
        # stored rows, the same count before and after, not a count of distinct samples
        rows = (conn.execute("SELECT coalesce(sum(n), 0) FROM chunks").fetchone()[0]
                + conn.execute("SELECT count(*) FROM hot").fetchone()[0])
        users = conn.execute("SELECT count(*) FROM users").fetchone()[0]
    finally:
        conn.close()
    return {"triples": len(ox.Store.read_only(str(graph))), "points": points, "history_rows": rows, "users": users}


def backup(data: str | Path, out: str | Path) -> dict:
    import pyoxigraph as ox

    data, out = Path(data), Path(out)
    if not (data / "baler.db").exists():
        raise SystemExit(f"{data} is not a single-node data directory (no baler.db)")
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(dir=out.parent if out.parent.exists() else None) as tmp:
        tmp = Path(tmp)
        # Every quad through a read-only open, into a new store. Not RocksDB's own backup of
        # that open: it copies flushed files only, and a running server's recent writes are
        # still in its write-ahead log (a backup taken that way held 0 of a fresh store's
        # triples). A read-only open replays the log, so iterating it sees them.
        live = ox.Store.read_only(str(data / "graph"))
        copy = ox.Store(str(tmp / "graph"))
        copy.bulk_extend(live.quads_for_pattern(None, None, None, None))
        copy.flush()
        want = len(live)
        del copy, live
        src = sqlite3.connect(f"file:{data / 'baler.db'}?mode=ro", uri=True)
        dst = sqlite3.connect(tmp / "baler.db")
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")  # one file in the archive, no -wal/-shm
        finally:
            dst.close()
            src.close()
        os.chmod(tmp / "baler.db", 0o600)  # and so restored as owner-only
        manifest = {"format": FORMAT, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "source": str(data.resolve()), "counts": _counts(tmp / "baler.db", tmp / "graph"),
                    "live_triples_at_backup": want,
                    "files": _files(tmp)}
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=1))
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(out.name + ".partial")
        part.unlink(missing_ok=True)
        # owner only, from the first byte: the database holds the session-signing key and Windrow command keys
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw, \
                tarfile.open(fileobj=raw, mode="w:gz", compresslevel=3) as tar:
            for name in ["manifest.json", "baler.db", "graph"]:
                tar.add(tmp / name, arcname=name)
        part.replace(out)
    note(data, "backup", {"at": time.time(), "file": out.name, "bytes": out.stat().st_size})
    return {"out": str(out), "bytes": out.stat().st_size, "seconds": round(time.monotonic() - t0, 1),
            "counts": manifest["counts"]}


def restore(archive: str | Path, data: str | Path, live: str | Path | None = None) -> dict:
    """`live`: the running server's data directory. A backup of it restored elsewhere and checked is its tested
    restore, noted there for the System page."""
    archive, data = Path(archive), Path(data)
    if data.exists() and any(data.iterdir()):
        raise SystemExit(f"{data} already has files: restore into an empty or new directory")
    t0 = time.monotonic()
    data.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:*") as tar:
            if hasattr(tarfile, "data_filter"):  # 3.12, and 3.10.12+/3.11.4+
                tar.extractall(data, filter="data")
            else:  # older: plain files and directories only, none of them landing outside `data`
                members = tar.getmembers()
                for m in members:
                    if not (m.isfile() or m.isdir()) or m.name.startswith(("/", "..")) or ".." in Path(m.name).parts:
                        raise SystemExit(f"refusing archive member {m.name!r}")
                tar.extractall(data, members=members)
        if (data / "baler.db").exists():
            os.chmod(data / "baler.db", 0o600)  # whatever the archive said: it holds keys
        manifest = json.loads((data / "manifest.json").read_text())
        if manifest.get("format") != FORMAT:
            raise SystemExit(f"unknown backup format {manifest.get('format')!r}")
        problems = []
        got = _files(data)
        got.pop("manifest.json", None)
        for name, sha in manifest["files"].items():
            if got.get(name) != sha:
                problems.append(f"{name}: {'missing' if name not in got else 'checksum differs'}")
        problems += [f"{name}: not in the manifest" for name in sorted(set(got) - set(manifest["files"]))]
        counts = _counts(data / "baler.db", data / "graph") if not problems else {}
        for k, v in manifest["counts"].items():
            if counts and counts.get(k) != v:
                problems.append(f"{k}: backup says {v}, restored has {counts.get(k)}")
    except BaseException:  # a refused member (SystemExit) too
        shutil.rmtree(data, ignore_errors=True)  # half a restore is not a data directory
        raise
    (data / "manifest.json").rename(data / "restored-from.json")
    if live and (Path(live) / "baler.db").exists() and Path(live).resolve() != data.resolve() \
            and manifest.get("source") == str(Path(live).resolve()):
        note(Path(live), "restore", {"at": time.time(), "file": archive.name, "ok": not problems, "created": manifest["created"]})
    return {"data": str(data), "ok": not problems, "problems": problems, "counts": counts or manifest["counts"],
            "created": manifest["created"], "seconds": round(time.monotonic() - t0, 1)}
