"""The browser screens of single-node Baler, served by this process under
/ui/ from the files in ./static (plain HTML + vanilla JS, no build step, no
external requests: the site may be offline).

    GET /ui/          index.html (login/first run, points + trends, alarms, console)
    GET /ui/<file>    a file directly in static/ (no subdirectories, no `..`)
"""

from __future__ import annotations

import mimetypes
from pathlib import Path

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json",
}


def resolve(rel: str) -> Path | None:
    """The static file for the part of the path after /ui/, or None."""
    name = rel or "index.html"
    if "/" in name or "\\" in name or name.startswith(".") or "\0" in name:
        return None
    path = STATIC / name
    if path.parent != STATIC or not path.is_file():
        return None
    return path


def register(app) -> None:
    from baler.http_handler_base import maybe_gzip
    from baler.single.app import send_json

    @app.route("GET", "/ui/", "/ui/.*")
    def static(h, app, path, query, body):
        file = resolve(path[len("/ui/"):])
        if file is None:
            send_json(h, 404, {"error": "not found"})
            return
        ctype = TYPES.get(file.suffix) or mimetypes.guess_type(file.name)[0] or "application/octet-stream"
        data, enc = maybe_gzip(h, file.read_bytes(), ctype)
        h.send_response(200)
        h.send_header("Content-Type", ctype)
        for k, v in enc.items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.end_headers()
        h.wfile.write(data)

    @app.route("GET", "/ui")
    def bare(h, app, path, query, body):
        h.send_response(302)
        h.send_header("Location", "/ui/")
        h.send_header("Content-Length", "0")
        h.end_headers()
