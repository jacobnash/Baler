"""The one read path, observed (round 7, L4: "observe the effect, not the path"): while a test runs, every frame run
(live, a replay, a batch of replays) has the store's history readers it is given (his_read, value_before,
last_before, samples_before: the console's own) wrapped, and each call records the function that made it. Any
read that reached the store other than from alarms' `_his` is a way round validity, whatever its spelling: the
static guard (test_rule_engine_review) is the backstop for what a test doesn't run.

    traced = trace(monkeypatch)   # from here on, every frame run in this test is traced
    ...                           # the replays, the oracle, the passes
    check(traced)                 # some reads, every one through _his
"""

from __future__ import annotations

READERS = ("his_read", "value_before", "last_before", "samples_before")

HEAD = r'''
import sys as _rt_sys
_RT = {"n": 0, "bad": {}}
def _rt_wrap(_rt_name, _rt_f):
    def _rt_reader(*a, **k):
        fr = _rt_sys._getframe(1)
        _RT["n"] += 1
        if fr is None or fr.f_code.co_name != "_his":
            chain = []
            while fr is not None and len(chain) < 6:
                chain.append(fr.f_code.co_name)
                fr = fr.f_back
            key = _rt_name + " from " + " <- ".join(chain)
            _RT["bad"][key] = _RT["bad"].get(key, 0) + 1
        return _rt_f(*a, **k)
    return _rt_reader
for _rt_n in READERS_TRACED:
    if _rt_n in globals():
        globals()[_rt_n] = _rt_wrap(_rt_n, globals()[_rt_n])
'''.replace("READERS_TRACED", repr(READERS))

TAIL = r'''
if isinstance(globals().get("result"), dict):
    result["_read_trace"] = {"n": _RT["n"], "bad": dict(_RT["bad"])}
'''


def trace(monkeypatch, frame: str | None = None) -> list:
    """Trace every frame run from now on (alarms._FRAME, or `frame`: a mutant of it); the list fills with each run's
    {"n": reads, "bad": {reader from caller chain: count}}."""
    from baler.single import alarms

    got: list = []
    monkeypatch.setattr(alarms, "_FRAME", HEAD + (frame if frame is not None else alarms._FRAME) + TAIL)
    run, many = alarms._frame_run, alarms.replay_many

    def _run(*a, **k):
        res = run(*a, **k)
        got.append(res.get("_read_trace"))
        return res

    def _many(*a, **k):
        out = many(*a, **k)
        got.extend(r.get("_read_trace") for r in out)
        return out

    monkeypatch.setattr(alarms, "_frame_run", _run)
    monkeypatch.setattr(alarms, "replay_many", _many)
    return got


def bad(got: list) -> dict:
    out: dict = {}
    for t in got:
        for k, n in ((t or {}).get("bad") or {}).items():
            out[k] = out.get(k, 0) + n
    return out


def check(got: list) -> None:
    """Some frame runs, some reads, and every read through _input's _his."""
    runs = [t for t in got if t is not None]
    assert runs, "no frame run was traced"
    assert sum(t["n"] for t in runs) > 0, "no history read was traced"
    assert not bad(got), bad(got)
