"""The API reference (acceptance A6: "see the API docs" led nowhere; /api/docs said "unknown op: docs")."""
from __future__ import annotations

import re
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
    assert "not described yet" not in page.text


# what a customer can't read (#509): a commit, an issue or a review, our own files, modules and design notes
INTERNAL = re.compile(r"\b(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b|#\d|§|\bQA\b|\breview\b|\bresearch\b|\btodo\b|\baudit [A-Z]"
                      r"|\bstep \d|\bacceptance\b|\.py\b|\b[a-z_]{3,}\.[a-z_]{4,}\b|\b[A-Z]+_[A-Z]+\b|no /write"
                      r"|\b[Cc]ode grant|^[Tt]he same as JSON")


def test_every_route_says_what_it_does_in_words_a_customer_can_read(server):
    """#509: an empty description, or one that is only a body or a role, counts as none."""
    from baler.single import api_text
    from baler.single.api_docs import _key

    ref = requests.get(server[1] + "/docs/api.json").json()
    for a in ref:
        assert a["summary"] and not INTERNAL.search(a["summary"]), a["area"]
    routes = [r for a in ref for r in a["routes"]]
    said = {f"{r['method']} {r['path']}": re.sub(r"\{[^{}]*\}|\([^()]*\)", " ", r["text"]) for r in routes}
    roles = {"admin", "admins", "operator", "operators", "viewer", "viewers", "any", "anyone", "role", "logged", "in", "only", "and"}
    assert not [k for k, t in said.items() if len(set(re.findall(r"[A-Za-z']+", t.lower())) - roles) < 2], "no description"
    assert not {f"{r['method']} {r['path']}": r["text"] for r in routes if INTERNAL.search(r["text"])}, "an internal note"
    # and nothing described that the server doesn't answer
    assert set(api_text.ROUTES) <= {f"{r['method']} {_key(r['path'])}" for r in routes}
    assert set(api_text.AREAS) == {a["area"] for a in ref}


def test_the_ui_points_to_the_reference():
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "src" / "baler" / "single" / "static"
    assert "/docs/api#sources" in (static / "app.js").read_text()
    assert 'href="/docs/api"' in (static / "index.html").read_text()
