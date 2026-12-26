"""The build version: BALER_VERSION (an image build arg), else "dev"; GET /health
reports it and the UI header shows it. In-process server, no services."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

import pytest

pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

from baler.single.version import build_version

STATIC = Path(__file__).resolve().parents[1] / "src" / "baler" / "single" / "static"


def test_version_comes_from_the_environment_else_dev(monkeypatch):
    monkeypatch.delenv("BALER_VERSION", raising=False)
    assert build_version() == "dev"
    monkeypatch.setenv("BALER_VERSION", "  ")
    assert build_version() == "dev"
    monkeypatch.setenv("BALER_VERSION", "8c79672")
    assert build_version() == "8c79672"


def test_health_reports_the_version(tmp_path, monkeypatch):
    from baler.single.app import App, make_server

    monkeypatch.setenv("BALER_VERSION", "v-test-1")
    app = App(tmp_path, graph_in_memory=True)
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/health", timeout=10) as r:
            assert json.loads(r.read())["version"] == "v-test-1"
    finally:
        srv.shutdown()
        app.close()


def test_ui_header_shows_the_version():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    header = html[html.index('<header id="top">'):html.index("</header>")]
    assert 'id="build-version"' in header
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'fetch("/health")' in js and '$("#build-version").textContent = j.version' in js
