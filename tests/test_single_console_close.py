"""Closing an app stops its console's warm worker processes (Dec 23: each closed app left its warm workers
running until garbage collection; a full suite's closed apps piled up gigabytes of them and its memory scope
killed it)."""
from __future__ import annotations

import time


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ", 1)[1][0] != "Z"
    except OSError:
        return False


def test_closing_the_app_kills_its_warm_workers(tmp_path):
    from baler.single import script
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    console = getattr(app, "console", None)
    assert console is not None
    deadline = time.time() + 60
    while console.pool.qsize() < min(script.WARM_WORKERS, 1) and time.time() < deadline:
        time.sleep(0.05)
    with console._fill:  # the warm workers as they stand
        pids = [w.proc.pid for w in list(console.pool.queue)]
    assert pids, "no warm worker started"
    assert all(_alive(p) for p in pids)
    app.close()
    deadline = time.time() + 5
    while any(_alive(p) for p in pids) and time.time() < deadline:
        time.sleep(0.05)
    assert not any(_alive(p) for p in pids), [p for p in pids if _alive(p)]
    assert console.pool.qsize() == 0


_LEFT: dict = {}


def test_an_app_a_test_leaves_open_is_found_by_the_teardown(tmp_path):
    """The first half: an app left open (as a fixture that failed in setup leaves it)."""
    from baler.single.app import App

    app = App(tmp_path / "d", graph_in_memory=True)
    deadline = time.time() + 60
    while app.console.pool.qsize() < 1 and time.time() < deadline:
        time.sleep(0.05)
    with app.console._fill:
        _LEFT["pids"] = [w.proc.pid for w in list(app.console.pool.queue)]
    assert _LEFT["pids"]
    _LEFT["app"] = app  # kept alive on purpose: only the conftest teardown can stop its workers


def test_and_after_that_test_its_warm_workers_are_gone():
    """The second half (runs after the first, in file order): conftest closed the console the first left open."""
    pids = _LEFT.get("pids")
    if not pids:
        import pytest

        pytest.skip("runs after the first half")
    deadline = time.time() + 5
    while any(_alive(p) for p in pids) and time.time() < deadline:
        time.sleep(0.05)
    assert not any(_alive(p) for p in pids)
    _LEFT.pop("app").close()
