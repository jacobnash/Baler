"""App.close() and the HTTP server's shutdown() leave no files open (Dec 23: each test app kept
its pooled SQLite connections, three files each, and each server its listening socket; a suite
worker passed 1024 open files, where paho's select() loop stops)."""
from __future__ import annotations

import os
import threading


def _open_files(part: str) -> list[str]:
    out = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if part in target:
            out.append(target)
    return out


def test_app_close_closes_its_sqlite_connections(tmp_path):
    from baler.single.app import App

    app = App(tmp_path / "data", graph_in_memory=True)
    with app.pool.connection() as conn:
        conn.sql.execute("SELECT 1").fetchall()
    assert _open_files(str(tmp_path / "data" / "baler.db"))  # held while the app runs
    app.close()
    assert _open_files(str(tmp_path / "data" / "baler.db")) == []


def test_server_shutdown_closes_the_listening_socket(tmp_path):
    from baler.single.app import App, make_server

    app = App(tmp_path / "data", graph_in_memory=True)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    srv.shutdown()
    try:
        assert srv.socket.fileno() == -1
    finally:
        srv.server_close()
        app.close()
