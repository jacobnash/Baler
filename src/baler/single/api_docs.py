"""The API reference, made from the server itself (acceptance A6: "see the API docs" led nowhere, and /api/docs
answered "unknown op: docs").

    GET /docs/api        the reference as a page: every route the server answers, by area, with what its module's
                         documentation says of it (method, path, body, who may call it), or what baler.single.api_text
                         says where that is empty or written for us; a route neither describes is listed too, as
                         served and not yet described (tests/test_single_api_docs.py keeps there from being any)
    GET /docs/api.json   the same as JSON
    GET /api/docs        sends you to /docs/api (/api/ is the Haystack API's own namespace: GET /api/ops lists its ops)

The page needs no sign-in: it holds no data, only what the (public) source says. Calling the routes it lists
does: a token from POST /auth/login, or an API key, as Authorization: Bearer <token>.
"""

from __future__ import annotations

import html
import importlib
import inspect
import json
import re

from baler.single import api_text

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_LINE = re.compile(r"^(?P<indent>\s*)(?P<meth>(?:GET|POST|PUT|PATCH|DELETE|\*)(?:\s*(?:,|/|\|)\s*(?:GET|POST|PUT|PATCH|DELETE))*)"
                   r"\s+(?P<path>/[^\s]*)(?P<rest>.*)$")


def _key(path: str) -> str:
    """A path as routes and docs both spell it, ids and queries aside: /calcs/<id>/run ~ /calcs/{n}/run."""
    p = path.split("?")[0].rstrip(",.;:")
    p = re.sub(r"<[^>]*>|\{[^}]*\}|@id|\.\.\.", "*", p)
    return p.rstrip("/") or "/"


def _expand(path: str) -> list[str]:
    """A route's path as people write it: (a|b) alternatives each a path, an optional (/.*)? tail dropped."""
    path = re.sub(r"\(/\.\*\)\?$", "", path)
    m = re.search(r"\(([^()]*\|[^()]*)\)", path)
    if not m:
        return [path]
    return [x for alt in m[1].split("|") for x in _expand(path[:m.start()] + alt + path[m.end():])]


def _covers(doc_path: str, path: str) -> bool:
    """A documented path names this route: the same, or a prefix written with ... or * (all under it)."""
    k = _key(path)
    if _key(doc_path) == k:
        return True
    raw = doc_path.split("?")[0].rstrip(",;:")
    if not raw.endswith(("...", "/*")):
        return False
    base = _key(raw[:-3] if raw.endswith("...") else raw[:-2])
    return k.startswith(base + "/")


def _described(doc: str) -> list[dict]:
    """The route lines of a module's documentation, each with the lines indented under it."""
    out, cur, ind = [], None, 0
    for line in doc.splitlines():
        m = _LINE.match(line)
        if m and line.strip().split()[0].rstrip(",/|") in (*METHODS, "*"):
            ind = len(m["indent"])
            # two routes on one line ("GET /x   POST /x {...}"): each its own, split at a wide gap
            for piece in re.split(r"\s{2,}(?=(?:GET|POST|PUT|PATCH|DELETE)\s+/)", line.strip()):
                p = _LINE.match(piece)
                if p:
                    cur = {"method": re.sub(r"\s+", "", p["meth"]), "path": p["path"].rstrip(","),
                           "text": " ".join(p["rest"].split())}
                    out.append(cur)
            continue
        if cur is not None and line.strip() and len(line) - len(line.lstrip()) > ind:
            cur["text"] = (cur["text"] + " " + " ".join(line.split())).strip()
        else:
            cur = None
    return out


def reference(app) -> list[dict]:
    """[{area, summary, routes: [{method, path, text, described}]}], an area per module that registers routes."""
    by_mod: dict[str, list[tuple[str, str, tuple]]] = {}
    for method, prefix, fn, _pats, paths in app.routes:
        by_mod.setdefault(fn.__module__, []).append((method, prefix, paths, fn))
    areas = []
    for mod, served in sorted(by_mod.items()):
        doc = inspect.getdoc(importlib.import_module(mod)) or ""
        said = _described(doc)
        routes, seen = [], set()
        for method, prefix, paths, fn in served:
            for path in [x for p in (paths or [prefix]) for x in _expand(p)]:
                k = _key(path)
                hit = [d for d in said if _key(d["path"]) == k and (d["method"] in ("*", method) or method in d["method"])]
                hit = hit or [d for d in said if _covers(d["path"], path)
                              and (d["method"] in ("*", method) or method in d["method"])]
                if (method, k) in seen:
                    continue
                seen.add((method, k))
                d = hit[0] if hit else None
                if d is None and (fn_doc := (inspect.getdoc(fn) or "").split("\n\n", 1)[0].strip()):
                    d = {"path": path, "text": " ".join(fn_doc.split())}  # the handler's own word
                if text := api_text.ROUTES.get(f"{method} {k}"):
                    d = {"path": d["path"] if d else path, "text": text}
                routes.append({"method": method, "path": d["path"] if d and _key(d["path"]) == k
                               else re.sub(r"\{n\}", "{number}", path),
                               "text": d["text"] if d else "", "described": d is not None})
        routes.sort(key=lambda r: (r["path"], METHODS.index(r["method"]) if r["method"] in METHODS else 9))
        area = mod.rsplit(".", 1)[-1]
        areas.append({"area": area, "summary": api_text.AREAS.get(area, ""), "routes": routes})
    return areas


def page(app) -> str:
    areas = reference(app)
    n = sum(len(a["routes"]) for a in areas)
    todo = sum(not r["described"] for a in areas for r in a["routes"])
    e = html.escape
    parts = ["<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>Baler API</title>",
             "<link rel='stylesheet' href='/ui/style.css'></head><body class='docs'><main>",
             "<h1>Baler API</h1>",
             ("<p>Every route this server answers, by area. Call them with <code>Authorization: Bearer &lt;token&gt;</code>: "
             "a token from <code>POST /auth/login {\"email\", \"password\"}</code>, or an API key (API keys page). "
             "Bodies are JSON. The Haystack API is under <code>/api/</code> (<code>GET /api/ops</code> lists its ops: "
             "about, read, nav, hisRead, hisWrite, pointWrite, watches...).</p>"),
             f"<p class='small'>{n} routes"
             + (f"; {todo} not described yet (listed as served)" if todo else "") + ". "
             "<a href='/docs/api.json'>As JSON</a>.</p><nav class='small'>"
             + " · ".join(f"<a href='#{e(a['area'])}'>{e(a['area'])}</a>" for a in areas) + "</nav>"]
    for a in areas:
        parts.append(f"<section id='{e(a['area'])}'><h2>{e(a['area'])}</h2><p class='small'>{e(a['summary'])}</p>"
                     "<table class='grid small'><thead><tr><th>Method</th><th>Path</th><th>What it does</th></tr></thead><tbody>")
        for r in a["routes"]:
            parts.append(f"<tr><td class='mono'>{e(r['method'])}</td><td class='mono'>{e(r['path'])}</td><td>"
                         + (e(r["text"]) if r["described"] else "<span class='muted'>served; not described yet</span>")
                         + "</td></tr>")
        parts.append("</tbody></table></section>")
    parts.append("</main></body></html>")
    return "".join(parts)


def register(app) -> None:
    def _send(h, status, ctype, body: bytes):
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)

    @app.route("GET", "/docs/api")
    def get_docs(h, app, path, query, body):
        _send(h, 200, "text/html; charset=utf-8", page(app).encode())

    @app.route("GET", "/docs/api.json")
    def get_docs_json(h, app, path, query, body):
        _send(h, 200, "application/json", json.dumps(reference(app)).encode())
