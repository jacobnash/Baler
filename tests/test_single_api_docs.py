"""The API reference (acceptance A6: "see the API docs" led nowhere; /api/docs said "unknown op: docs")."""
from __future__ import annotations

import threading

import pytest
import requests


@pytest.fixture
def server(tmp_path):
    from baler.single.app import App, make_server

    a = App(tmp_path / "d", graph_in_memory=True)
    s = make_server(a, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield a, f"http://127.0.0.1:{s.server_address[1]}"
    s.shutdown()
    a.close()


def test_the_api_reference_lists_every_route_the_server_answers(server):
    app, base = server
    r = requests.get(base + "/api/docs", allow_redirects=False)
    assert r.status_code == 302 and r.headers["Location"] == "/docs/api"
    page = requests.get(base + "/api/docs")
    assert page.status_code == 200 and page.headers["Content-Type"].startswith("text/html")
    assert "POST /auth/login" in page.text and "/api/ops" in page.text
    ref = requests.get(base + "/docs/api.json").json()
    listed = {(x["method"], x["path"]) for a in ref for x in a["routes"]}
    # every route, described or not: none left out
    from baler.single.api_docs import _expand, _key

    keys = {(m, _key(p)) for m, p in listed}
    for method, prefix, _fn, _pats, paths in app.routes:
        for path in [x for p in (paths or [prefix]) for x in _expand(p)]:
            assert (method, _key(path)) in keys, (method, path)
    sources = next(a for a in ref if a["area"] == "sources")
    post = next(x for x in sources["routes"] if x["method"] == "POST" and x["path"].startswith("/sources"))
    assert post["described"] and "url" in post["text"]
    # most are described from their modules' own documentation
    described = sum(x["described"] for a in ref for x in a["routes"])
    assert described >= 0.8 * len(listed), (described, len(listed))


def test_the_ui_points_to_the_reference():
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "src" / "baler" / "single" / "static"
    assert "/docs/api#sources" in (static / "app.js").read_text()
    assert 'href="/docs/api"' in (static / "index.html").read_text()
