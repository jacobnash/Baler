"""A backlog of calcs catching up takes turns in the fast lane's pass (Dec 23: ties went by dependency rank,
so with ~100 calcs behind, 44 of 50 new ones never ran in 20 minutes)."""
from __future__ import annotations


def _simulate(order_fn, n=60, per_pass=6, runs_to_catch_up=3, passes=40):
    """Each pass runs the first `per_pass` calcs of the order; a calc stays behind until it has run
    `runs_to_catch_up` times. Returns the pass in which each calc first ran."""
    order = [(c, {"inputs": {}}) for c in range(1, n + 1)]
    rank = {c: i for i, (c, _d) in enumerate(order)}
    last, behind, runs, first = {c: None for c in rank}, {c: True for c in rank}, {c: 0 for c in rank}, {}
    for p in range(passes):
        key = {c: (False, False, not behind[c], (last[c] or 0) if behind[c] else 0, rank[c]) for c in rank}
        for c, _d in order_fn(order, key)[:per_pass]:
            runs[c] += 1
            last[c] = p + 1
            behind[c] = runs[c] < runs_to_catch_up
            first.setdefault(c, p)
    return first


def test_every_calc_in_a_backlog_runs_within_a_round_of_passes():
    from baler.single import calc_engine as ce

    first = _simulate(ce.pass_order)
    assert len(first) == 60 and max(first.values()) <= 60 // 6, first  # every calc within ten passes
    first = _simulate(ce.pass_order, runs_to_catch_up=10**6)  # catch-ups that never end still take turns
    assert len(first) == 60 and max(first.values()) <= 60 // 6, first


def test_a_calc_still_runs_after_the_calcs_it_reads():
    from baler.single import calc_engine as ce

    order = [(1, {"inputs": {}}), (2, {"inputs": {"a": {"calc": 1}}}), (3, {"inputs": {}})]
    key = {1: (False, False, False, 50, 0), 2: (False, False, False, 1, 1), 3: (False, False, False, 10, 2)}
    got = [c for c, _d in ce.pass_order(order, key)]
    assert got.index(1) < got.index(2)  # 2 waited longest but reads 1
    assert got.index(3) < got.index(1)


def test_the_old_order_starved_the_back_of_a_backlog():
    """What the pass did before: behind first, then dependency rank. The back of the backlog waits until the front
    has caught up (and with new data arriving, a catch-up that never ends, never)."""
    def old(order, key):
        return sorted(order, key=lambda x: (key[x[0]][2], key[x[0]][4]))
    first = _simulate(old)
    assert max(first.values()) >= 27  # the last calc's first run: pass 27 of a backlog the new order serves in 10
    assert len(_simulate(old, runs_to_catch_up=10**6)) == 6  # a catch-up that never ends: 54 calcs never run
