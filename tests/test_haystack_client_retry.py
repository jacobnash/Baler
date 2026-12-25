"""QA C6 F1: a Haystack source closes a kept-alive connection it thinks idle just as Baler reuses it, and the
request fails before any answer ("Remote end closed connection without response"; openhay: "error sending
request"). Reads (about, read, hisRead, nav, ops, formats, defs) go again once on a fresh connection; writes
(hisWrite, pointWrite, invokeAction) are never sent twice: they may have been applied.

The source here answers the first request on each connection and closes the next one on it as it arrives:
the race, made certain. A second source closes connections idle for a second, as servers do."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

oh = pytest.importorskip("openhay")
requests = pytest.importorskip("requests")

from baler.haystack_client import HaystackClient, RetryingClient


def _source(close_reused: bool, idle_s: float | None = None):
    seen: list[tuple[str, int]] = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = idle_s  # the server's idle allowance for a kept connection

        def setup(self):
            super().setup()
            self.n = 0

        def _go(self):
            op = self.path.split("?")[0].rsplit("/", 1)[-1]
            n = int(self.headers.get("Content-Length") or 0)
            if n:
                self.rfile.read(n)
            seen.append((op, self.n))
            if close_reused and self.n >= 1:
                self.close_connection = True
                self.connection.close()
                return
            self.n += 1
            row = ({"serverName": "src", "productName": "x", "productVersion": "1", "haystackVersion": "4.0"}
                   if op == "about" else {"id": oh.Ref("p1"), "dis": "P1", "point": oh.MARKER})
            fmt = "zinc" if "zinc" in (self.headers.get("Accept") or "") else "json"
            body = oh.encode_grid(oh.Grid.from_rows([row]), fmt).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/zinc" if fmt == "zinc" else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _go

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/api", seen


@pytest.fixture
def stale():
    srv, url, seen = _source(close_reused=True)
    yield url, seen
    srv.shutdown()


def test_a_read_on_a_connection_the_source_closed_goes_again_once(stale):
    url, seen = stale
    hc = HaystackClient(url, token="t")
    assert hc.about()["serverName"] == "src"
    assert [r["dis"] for r in hc.read("point")] == ["P1"]
    assert hc.retries == 1
    assert seen == [("about", 0), ("read", 1), ("read", 0)]  # refused on the kept connection, then a fresh one


def test_a_write_on_a_closed_connection_is_never_sent_twice(stale):
    url, seen = stale
    hc = HaystackClient(url, token="t")
    hc.about()
    with pytest.raises(requests.ConnectionError):
        hc.his_write("p1", [(datetime(2026, 12, 22, tzinfo=timezone.utc), 1.0)])
    assert hc.retries == 0 and [s for s in seen if s[0] == "hisWrite"] == [("hisWrite", 1)]


def test_openhays_client_reads_go_again_and_its_writes_do_not(stale):
    url, seen = stale
    c = RetryingClient(oh.Client(url))
    assert c.about() is not None
    assert [r["dis"] for r in c.read("point")] == ["P1"]
    assert c.retries == 1
    assert seen[-2:] == [("read", 1), ("read", 0)]
    c2 = RetryingClient(oh.Client(url))
    c2.about()
    g = oh.Grid.from_rows([{"ts": datetime(2026, 12, 22, tzinfo=timezone.utc), "val": oh.Number(1)}])
    g.meta["id"] = oh.Ref("p1")
    with pytest.raises(Exception, match="error sending request"):
        c2.his_write(oh.Ref("p1"), g)
    c3 = RetryingClient(oh.Client(url))  # its own kept connection, used once
    c3.about()
    with pytest.raises(Exception, match="error sending request"):
        c3.point_write(oh.Ref("p1"), 8, oh.Number(70))
    assert c2.retries == 0 and c3.retries == 0
    assert [s for s in seen if s[0] in ("hisWrite", "pointWrite")] == [("hisWrite", 1), ("pointWrite", 1)]


def test_a_source_that_closes_idle_connections_after_a_second_is_read_through(stale):
    srv, url, _seen = _source(close_reused=False, idle_s=1.0)
    try:
        hc, c = HaystackClient(url, token="t"), RetryingClient(oh.Client(url))
        for _ in range(3):
            assert [r["dis"] for r in hc.read("point")] == ["P1"]
            assert [r["dis"] for r in c.read("point")] == ["P1"]
            time.sleep(1.3)  # past the source's idle allowance: it has closed the kept connections
    finally:
        srv.shutdown()
