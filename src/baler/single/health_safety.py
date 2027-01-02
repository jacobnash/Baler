"""
Health and safety before energy (rule-engine audit, orchestrator's H&S guard).

Equipment that serves a clinical, laboratory or collection space gets no energy-saving advice: an energy-saving
pack rule (ENERGY_SAVING: setback and scheduling, economiser and outside air, simultaneous heating and cooling,
short-cycling savings and similar) does not judge it, and says "not judged for energy: serves a clinical, lab or
collection space (health and safety takes precedence)". The other rules (comfort, safety, control faults) still
judge it, and what they find there is a "health and safety" finding: listed above energy findings everywhere, with
no cost, no savings and no "not costed" line.

The tags that mark such a space, in one place (MARKERS, FUNCTIONS). Haystack 4 has no marker for clinical, lab or
collection use, and Brick's classes (Laboratory, Operating_Room...) aren't carried on records here, so Baler uses
its own markers, named as Brick and the ENERGY STAR property types name them, on the space, the equip or the site;
and a site's Haystack `primaryFunction` (ENERGY STAR property type text), already read for code-required
ventilation (alarms.ventilation_required).

An equip serves such a space when it, its site, its space (spaceRef, where a store carries space records; Baler's
import keeps only sites, equips and points today, so mark the equipment that serves the space: the operating
room's VAV, the lab's RTU), or an equip it supplies with air (a VAV whose airRef or ahuRef points at it, followed
up the chain: VAV, AHU, DOAS) is marked.
"""

from __future__ import annotations

MARKERS = {
    "clinical": "patient care: wards, theatres, treatment and isolation rooms (Baler marker; no Haystack 4 tag)",
    "lab": "a laboratory (Baler marker, as Brick's Laboratory class; no Haystack 4 tag)",
    "laboratory": "the same, spelled out",
    "collection": "a museum, archive or library collection held to a climate (Baler marker; no Haystack or Brick tag)",
}
# words in a site's primaryFunction (Haystack 4: the ENERGY STAR property type), letters only, lower case
FUNCTIONS = {
    "hospital": "Hospital (General Medical & Surgical)",
    "surgical": "Ambulatory Surgical Center",
    "urgentcare": "Urgent Care/Clinic/Other Outpatient",
    "laboratory": "Laboratory",
    "museum": "Museum (its collections)",
}
# pack rules whose advice is to use less: setback and scheduling, economiser and outside air, simultaneous heating
# and cooling, short-cycling savings, fan and pressure energy
ENERGY_SAVING = frozenset({
    "ahu_econ_missed", "ahu_excess_oa", "ahu_fan_24h", "rtu_fan_24h", "meter_night_load", "vav_damper_pinned",
    "ahu_heat_cool", "rtu_heat_cool", "vav_reheat_cooling", "boiler_warm_weather", "hp_aux_heat_mild",
    "chiller_cycling", "plant_cycling_kw", "rtu_compressor_cycling", "boiler_cycling", "ahu_static_sp",
})
REASON = "not judged for energy: serves a clinical, lab or collection space (health and safety takes precedence)"
CLASS = "health and safety"


def _id(v) -> str | None:
    i = getattr(v, "id", v)
    return str(i).lstrip("@") if i else None


def marked(rec: dict) -> bool:
    if any(rec.get(m) is not None and rec.get(m) is not False for m in MARKERS):
        return True
    f = "".join(ch for ch in str(rec.get("primaryFunction") or "").lower() if ch.isalnum())
    return bool(f) and any(w in f for w in FUNCTIONS)


def _places(app) -> dict:
    recs = {}
    for flt in ("site", "space", "equip"):  # (no space records in Baler's own store today: read where a source has them)
        for r in app.backend.read_filter(flt, None):
            recs[_id(r["id"])] = r
    return recs


def serving(app, recs: dict | None = None) -> set[str]:
    """The ids of every equip that serves a clinical, lab or collection space (see the module's docstring)."""
    recs = _places(app) if recs is None else recs
    hot = {i for i, r in recs.items() if marked(r)}
    equips = {i for i, r in recs.items() if r.get("equip") is not None}
    out = {e for e in equips if e in hot or _id(recs[e].get("siteRef")) in hot or _id(recs[e].get("spaceRef")) in hot}
    feeds = {}
    for e in equips:
        for tag in CHAIN:
            up = _id(recs[e].get(tag))
            if up:
                feeds.setdefault(e, set()).add(up)
    grew = True
    while grew:  # up the air chain: what supplies an equip that serves such a space serves it too
        grew = False
        for e, ups in feeds.items():
            if e in out:
                for u in ups - out:
                    out.add(u)
                    grew = True
    return out


def protected(app) -> set[str]:
    """What an energy-saving rule must not judge, as ids: every equip that serves a clinical, lab or collection space
    (serving), every site and space marked as one, and every point whose site can't be found (no siteRef, and no unit,
    or a unit that doesn't exist or has no site). A point is protected when its own id, its unit (equipRef), its site
    (siteRef) or its space (spaceRef) is in it (covers): a point with no unit takes its site's standing. On an install
    with nothing marked it is empty, so nothing changes there; where something is, a point whose site is unknown (no
    siteRef, or one naming a site that doesn't exist, and no unit on a site that does) is taken to be one that serves
    such a space (the safe side)."""
    recs = _places(app)
    out = serving(app, recs)
    out |= {i for i, r in recs.items() if (r.get("site") is not None or r.get("space") is not None) and marked(r)}
    if not out:
        return out
    sites = {i for i, r in recs.items() if r.get("site") is not None}
    sited = {i for i, r in recs.items() if r.get("equip") is not None and _id(r.get("siteRef")) in sites}
    for p in app.backend.read_filter("point", None):  # no siteRef, or one that names no site there is (#408)
        if _id(p.get("siteRef")) not in sites and _id(p.get("equipRef")) not in sited:
            out.add(_id(p["id"]))
    return out


def covers(prot: set[str], point=None, equip=None, site=None, space=None) -> bool:
    """Whether a point (or what it raised) with these refs is protected (protected(): `prot`)."""
    return bool(prot) and any(_id(x) in prot for x in (point, equip, site, space) if x is not None)


def text(reason: str) -> str:
    """A not-judged reason as shown: "not judged: <reason>", or the reason itself when it already says so."""
    return reason if reason.startswith("not judged") else f"not judged: {reason}"


# the starter templates (rule_library, window form) that give energy-saving advice, as ENERGY_SAVING the packs'
ENERGY_SAVING_TEMPLATES = frozenset({"heat_cool", "damper_pinned", "short_cycling"})


def _filter_tree(flt: str):
    from baler import hisquery

    try:
        return hisquery.parse_query(flt).filter
    except Exception:  # noqa: BLE001 - not a filter: compared as its text
        return None


def _canon(n) -> str:
    from baler import hisquery as q

    if isinstance(n, (q.And, q.Or)):
        kind, xs, todo = type(n), set(), [n]
        while todo:  # (a and b) and c is a and b and c; a and a is a
            x = todo.pop()
            if isinstance(x, kind):
                todo += [x.left, x.right]
            else:
                xs.add(_canon(x))
        word = " and " if kind is q.And else " or "
        return xs.pop() if len(xs) == 1 else "(" + word.join(sorted(xs)) + ")"
    if isinstance(n, q.Not):
        return "not " + _canon(n.node)
    if isinstance(n, q.Has):
        return n.name
    if isinstance(n, q.Cmp):
        v = n.value
        v = f"{v.val:g}{v.unit or ''}" if isinstance(v, q.Num) else repr(v)
        return f"{n.name} {n.op} {v}"
    if isinstance(n, q.Path):
        return "->".join(n.hops) + "->" + _canon(n.leaf)
    return repr(n)


def _filter_shape(flt: str) -> str:
    """A filter as a canonical text: parsed as a Haystack filter (baler.hisquery), spacing aside, the terms of each
    run of `and` (and of `or`) sorted with repeats dropped, so `ahu and equip and ahu` is `equip and ahu`; a
    comparison (`curVal > 1`) is one term. A text that doesn't parse is itself, spacing aside. Round 7 (L5): the
    tokens after a comparison's first word were lost, so `curVal > 1 and heat` read as `curVal < 1 and cool and
    sensor` did."""
    n = _filter_tree(flt or "")
    return _canon(n) if n is not None else " ".join((flt or "").split())


_CMP = {"gt": "Gt", "ge": "GtE", "lt": "Lt", "le": "LtE", "eq": "Eq", "ne": "NotEq"}
_FLIP = {"Gt": "Lt", "GtE": "LtE"}  # a > b is b < a: one orientation
_COMMUTE = ("BitAnd", "BitOr", "BitXor", "Add", "Mult")
_FILTERS = ("sib", "running", "upstream", "read_all", "_read", "_by_point")  # helpers that take a filter


def _texty(x) -> bool:
    """An operand that is text: a string or an f-string (`+` on text is not commutative: 'a' + 'b' is not 'b' + 'a')."""
    import ast

    return (isinstance(x, ast.Constant) and isinstance(x.value, str)) or isinstance(x, ast.JoinedStr)


def _code_shape(tree):
    """The tree, with what an equivalent rewrite changes made one form: `x.gt(y)` (ge, lt, le, eq, ne) is `x > y`;
    `a > b` is `b < a`; the operands of &, |, ^, +, * and of and/or (and of == and !=) in one order, nested chains of
    one of them flattened (not a `+` with text in it: round 7, L5); every number 0 (a negative one too). Each
    number keeps, as attributes ast.dump doesn't show, where it was (_k, set by _numbered) and its value (_v)."""
    import ast

    def zero(n, k, v):
        z = ast.Constant(0)
        if k is not None:
            z._k, z._v = k, v
        return z

    class N(ast.NodeTransformer):
        def visit_UnaryOp(self, n):
            if isinstance(n.op, ast.USub) and isinstance(n.operand, ast.Constant) and \
                    isinstance(n.operand.value, (int, float)) and not isinstance(n.operand.value, bool):
                return zero(n, getattr(n, "_k", None), -n.operand.value)
            self.generic_visit(n)
            return n

        def visit_Constant(self, n):
            if isinstance(n.value, (int, float)) and not isinstance(n.value, bool):
                return zero(n, getattr(n, "_k", None), n.value)
            return n

        def visit_Call(self, n):
            self.generic_visit(n)
            f = n.func
            if getattr(f, "id", None) in _FILTERS:  # sib('a and b') is sib('b and a')
                n.args = [ast.Constant(_filter_shape(x.value)) if isinstance(x, ast.Constant)
                          and isinstance(x.value, str) else x for x in n.args]
            if isinstance(f, ast.Attribute) and f.attr in _CMP and len(n.args) == 1 and not n.keywords:
                return self.visit_Compare(ast.Compare(left=f.value, ops=[getattr(ast, _CMP[f.attr])()],
                                                      comparators=[n.args[0]]), visited=True)
            return n

        def visit_Compare(self, n, visited=False):
            if not visited:
                self.generic_visit(n)
            if len(n.ops) == 1:
                op, left, right = type(n.ops[0]).__name__, n.left, n.comparators[0]
                if op in _FLIP:
                    op, left, right = _FLIP[op], right, left
                elif op in ("Eq", "NotEq") and ast.dump(left) > ast.dump(right):
                    left, right = right, left
                return ast.Compare(left=left, ops=[getattr(ast, op)()], comparators=[right])
            return n

        def _chain(self, n, kind):
            out = []
            for x in (n.left, n.right):
                if isinstance(x, ast.BinOp) and type(x.op).__name__ == kind:
                    out += self._chain(x, kind)
                else:
                    out.append(x)
            return out

        def visit_BinOp(self, n):
            self.generic_visit(n)
            kind = type(n.op).__name__
            if kind not in _COMMUTE:
                return n
            xs = self._chain(n, kind)
            if kind == "Add" and any(_texty(x) for x in xs):
                return n
            xs = sorted(xs, key=ast.dump)
            acc = xs[0]
            for x in xs[1:]:
                acc = ast.BinOp(left=acc, op=getattr(ast, kind)(), right=x)
            return acc

        def visit_BoolOp(self, n):
            self.generic_visit(n)
            xs = []
            for x in n.values:
                xs += x.values if isinstance(x, ast.BoolOp) and type(x.op) is type(n.op) else [x]
            return ast.BoolOp(op=n.op, values=sorted(xs, key=ast.dump))

    return N().visit(tree)


def _shape(flt: str, code: str):
    """What a rule looks like, not how it is written: its filter (_filter_shape) and its code's syntax tree with
    comments and layout gone, every number one placeholder, and an equivalent rewrite made one form (_code_shape);
    None for code that doesn't parse. A prefilter only (round 7 review, H-A): it orders the references a rule is
    compared with (a likely copy first); a decision is made only by what the rule does (_compare)."""
    import ast

    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return None
    return _filter_shape(flt), ast.dump(_code_shape(tree), annotate_fields=False)


def _numbered(code: str):
    """(the code's tree with each number (a negative one as one) marked _k = its place in the text, its shape's
    dump, its numbers' marks in the shape's order, their values in that order, its numbers' marks in the text's
    order); None for code that doesn't parse."""
    import ast
    import copy

    try:
        tree = ast.parse(code or "")
    except SyntaxError:
        return None
    nums = []
    for n in ast.walk(tree):
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub) and isinstance(n.operand, ast.Constant):
            v = n.operand.value
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                nums.append(n)
                n.operand._inner = True
        elif isinstance(n, ast.Constant) and isinstance(n.value, (int, float)) and not isinstance(n.value, bool) \
                and not getattr(n, "_inner", False):
            nums.append(n)
    nums = [n for n in nums if not getattr(n, "_inner", False)]
    nums.sort(key=lambda n: (n.lineno, n.col_offset))
    for k, n in enumerate(nums):
        n._k = k
    shaped = _code_shape(copy.deepcopy(tree))
    seen = [n for n in ast.walk(shaped) if isinstance(n, ast.Constant) and hasattr(n, "_k")]
    return (tree, ast.dump(shaped, annotate_fields=False), [n._k for n in seen], [n._v for n in seen],
            list(range(len(nums))))


def _with_numbers(tree, values: dict) -> str:
    """The code of `tree` (from _numbered) with the number marked k replaced by values[k]."""
    import ast
    import copy

    class R(ast.NodeTransformer):
        def visit_UnaryOp(self, n):
            if getattr(n, "_k", None) in values:
                return ast.copy_location(ast.Constant(values[n._k]), n)
            self.generic_visit(n)
            return n

        def visit_Constant(self, n):
            if getattr(n, "_k", None) in values:
                return ast.copy_location(ast.Constant(values[n._k]), n)
            return n

    return ast.unparse(R().visit(copy.deepcopy(tree)))


def _variants(ref_code: str, code: str) -> list[str]:
    """`code` as written, and with the reference's numbers in place of its own (thresholds aside: a copy with its
    limit changed is the same rule): matched by the shape where the shapes agree, else in the order written where
    both have as many numbers. Distinct texts only."""
    out = [code]
    r, c = _numbered(ref_code), _numbered(code)
    if r is not None and c is not None:
        if r[1] == c[1]:  # one shape: number for number as the shape lines them up
            out.append(_with_numbers(c[0], dict(zip(c[2], r[3]))))
        if len(r[4]) == len(c[4]):  # in the order written
            rv = dict(zip(r[2], r[3]))
            out.append(_with_numbers(c[0], {k: rv[j] for k, j in zip(c[4], r[4])}))
    return list(dict.fromkeys(out))


# ---- behaviour: both rules run on the same synthetic equipment (round 7, L5) ---------------------------------
# A rule is an energy-saving one when it does what one does: run, as the engine runs it (alarms._FRAME, or the
# window form's alarms._REPLAY), in a sandboxed worker whose readers are answered from synthetic records and
# seeded history instead of the store, it finds the same faults at the same times on the same points as the
# energy-saving rule with its filter. The records are made from the filters the rules read (each filter's least
# set of tags, on each of a few equips of one site), found as the rules run: a filter no record answers yet is
# noted, given its records, and the rules run again, until none is new.
_T0 = 1767571200  # 2026-01-05T00:00Z, a Monday
_DAYS, _STEP_S, _EQUIPS, _SEEDS = 10, 120, 4, (11, 23, 37)
_VALUES = (0.0, 1.0, 0.0, 1.0, -5.0, 5.0, 15.0, 30.0, 45.0, 55.0, 70.0, 90.0, 97.0, 100.0)


def _least(n, own: dict, via: dict) -> None:
    """The tags a record (and the records its refs reach) needs to match filter tree `n`: the left of an `or`, none
    for a `not`."""
    from baler import hisquery as q

    if isinstance(n, q.And):
        _least(n.left, own, via)
        _least(n.right, own, via)
    elif isinstance(n, q.Or):
        _least(n.left, own, via)
    elif isinstance(n, q.Has):
        own.setdefault(n.name, True)
    elif isinstance(n, q.Cmp):
        v = n.value
        if isinstance(v, q.Num):
            x = v.val + {">": 1, "<": -1, "!=": 1}.get(n.op, 0)
            own[n.name] = x
        elif isinstance(v, (str, bool)) and n.op == "==":
            own[n.name] = v
        else:
            own.setdefault(n.name, True)
    elif isinstance(n, q.Path) and n.hops:
        tags = via.setdefault(n.hops[0], {})
        if len(n.hops) == 1:
            _least(n.leaf, tags, {})


def _least_of(n) -> tuple[dict, dict]:
    own, via = {}, {}
    _least(n, own, via)
    return own, via


def _dnf(n, cap: int = 32) -> list:
    """Filter tree `n` as its alternatives: each a tree with no `or` above a `not` (an `and` of terms), at most
    `cap` of them (more: None, the filter can't be taken apart here)."""
    from baler import hisquery as q

    if isinstance(n, q.Or):
        a, b = _dnf(n.left, cap), _dnf(n.right, cap)
        return None if a is None or b is None or len(a) + len(b) > cap else a + b
    if isinstance(n, q.And):
        a, b = _dnf(n.left, cap), _dnf(n.right, cap)
        if a is None or b is None or len(a) * len(b) > cap:
            return None
        return [q.And(x, y) for x in a for y in b]
    if isinstance(n, q.Path) and isinstance(n.leaf, q.Or) and len(n.hops) == 1:
        alts = _dnf(n.leaf, cap)
        return None if alts is None else [q.Path(n.hops, x) for x in alts]
    return [n]


def _alternatives(n) -> list[tuple[dict, dict]]:
    """The least tags (_least) of each of the filter's alternatives (_dnf), so each branch of an `or` is made."""
    alts = _dnf(n) or [n]
    return [_least_of(a) for a in alts]


def _matches(n, rec: dict, recs: dict) -> bool:
    from baler import hisquery as q

    if isinstance(n, q.And):
        return _matches(n.left, rec, recs) and _matches(n.right, rec, recs)
    if isinstance(n, q.Or):
        return _matches(n.left, rec, recs) or _matches(n.right, rec, recs)
    if isinstance(n, q.Not):
        return not _matches(n.node, rec, recs)
    if isinstance(n, q.Has):
        return rec.get(n.name) not in (None, False)
    if isinstance(n, q.Cmp):
        a, v = rec.get(n.name), n.value
        b = v.val if isinstance(v, q.Num) else v.id if isinstance(v, q.Ref) else v
        if a is None or type(a) is bool and not isinstance(b, bool):
            return False
        try:
            return {"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[n.op]
        except TypeError:
            return False
    if isinstance(n, q.Path):
        for h in n.hops:
            rec = recs.get(rec.get(h)) if isinstance(rec.get(h), str) else None
            if rec is None:
                return False
        return _matches(n.leaf, rec, recs)
    return False


def _world(filters: set[str], mains: set[str] = frozenset(), equips: list[dict] | None = None,
           recs_out: dict | None = None) -> tuple[dict, dict]:
    """({filter: records it matches}, {point id: its tags}) for the synthetic site: one site, _EQUIPS equips and an
    air handler that supplies none of its points, and on each equip a point with each filter's least tags (those
    tags on the site, or on every equip, for a filter of sites or equips); the last equip has only the points of
    `mains` (the rules' own filters), so a rule's handling of a missing input is run too."""
    site = {"id": "hs:site", "dis": "Site", "site": True, "tz": "UTC"}
    up = {"id": "hs:up", "dis": "Upstream", "equip": True, "ahu": True, "siteRef": "hs:site"}
    typed = equips is not None  # equips given (their tags fixed: a class each): a point only where its filter's
    # equipRef tags are the equip's own (round 9); else _EQUIPS equips that carry every filter's equipRef tags
    eqs = [dict(e) for e in equips] if typed else \
        [{"id": f"hs:e{i}", "dis": f"Equip {i}", "equip": True, "siteRef": "hs:site"} for i in range(_EQUIPS)]
    pts: dict[frozenset, dict] = {}
    where: dict[frozenset, list] = {}  # (typed) a point's tags: the equipRef tags each of its filters needs
    for f in sorted(filters):
        n = _filter_tree(f)
        if n is None:
            continue
        for own, via in (_alternatives(n) if typed else [_least_of(n)]):
            for k, v in list(own.items()):
                if k.endswith("Ref") and k not in ("equipRef", "siteRef") and v is True:
                    own[k] = "hs:up"
            if "site" in own:
                site.update({k: (v if k != "primaryFunction" or v is not True else "Office") for k, v in own.items()})
            elif "equip" in own:
                if not typed:
                    for e in eqs:
                        e.update(own)
            else:
                own.pop("equipRef", None)
                own.pop("siteRef", None)
                key = frozenset((k, str(v)) for k, v in own.items())
                pts.setdefault(key, own)
                where.setdefault(key, []).append(via.get("equipRef") or {})
            if not typed:
                for e in eqs:
                    e.update(via.get("equipRef") or {})
            site.update(via.get("siteRef") or {})
    recs = {r["id"]: r for r in (site, up, *eqs)}
    main = set()
    for f in mains:
        n = _filter_tree(f)
        if n is not None:
            for own, _via in (_alternatives(n) if typed else [_least_of(n)]):
                for k, v in list(own.items()):
                    if k.endswith("Ref") and k not in ("equipRef", "siteRef") and v is True:
                        own[k] = "hs:up"
                own.pop("equipRef", None)
                own.pop("siteRef", None)
                main.add(frozenset((k, str(v)) for k, v in own.items()))
    tags = {}

    def fits(e, key) -> bool:  # (typed) the equip has every equipRef tag of one of the point's filters
        return not typed or any(all(e.get(k) == v or (v is True and e.get(k) not in (None, False))
                                    for k, v in need.items()) for need in where.get(key, [{}]))

    for j, (key, own) in enumerate(sorted(pts.items(), key=lambda kv: sorted(kv[0]))):
        for e in eqs if key in main else eqs[:-1]:
            if not fits(e, key):
                continue
            pid = f"{e['id']}.p{j}"
            recs[pid] = {"id": pid, "dis": pid, **own, "point": True, "his": True, "kind": "Number",
                         "equipRef": e["id"], "siteRef": "hs:site", "tz": "UTC"}
            tags[pid] = sorted(key)
    out = {}
    for f in filters:
        n = _filter_tree(f)
        out[f] = [] if n is None else [r for i, r in sorted(recs.items()) if _matches(n, r, recs)]
    if recs_out is not None:
        recs_out.update(recs)
    return out, tags


_BINARY = ("run", "status", "occupied", "enable", "alarm")  # a point with one of these tags reads 0 or 1


def _history(pid: str, tags, seed: int) -> list:
    """A point's seeded history: every _STEP_S for _DAYS, in stretches of 6 hours to 2 days, each one of: two
    values by turns (each held 4 to 40 minutes), one value held, or values held 15 minutes to 3 hours; values of
    _VALUES, or 0 and 1 for a point tagged as one of _BINARY."""
    import zlib

    import numpy as np

    rng = np.random.default_rng(zlib.crc32(f"{seed}|{pid.split('.')[0]}|{tags}".encode()))
    vals = (0.0, 1.0) if any(k in _BINARY for k, _ in tags) else _VALUES
    n = _DAYS * 86400 // _STEP_S
    v = np.empty(n)
    i = 0
    while i < n:
        seg = v[i:i + int(rng.choice([6, 12, 24, 48])) * 3600 // _STEP_S]
        kind = int(rng.integers(3))
        if kind == 0:
            per = int(rng.choice([2, 2, 3, 4, 6, 10, 20]))
            lo, hi = sorted(rng.choice(vals, 2, replace=False)) if len(vals) > 2 else vals
            seg[:] = np.where(((np.arange(len(seg)) + int(rng.integers(per))) // per) % 2, hi, lo)
        elif kind == 1:
            seg[:] = rng.choice(vals)
        else:
            j = 0
            while j < len(seg):
                k = int(rng.integers(900, 10800)) // _STEP_S
                seg[j:j + k] = rng.choice(vals)
                j += k
        i += len(seg)
    return v  # the values, one each _STEP_S from _T0 (every point has the same times: _MS, sent once)


_BEHAVE = r"""
import ast as _ast, traceback as _tb
import time as _time
_c0 = _time.process_time()
_base = dict(globals())
# no write path from here: what writes (or reaches the real site's stores) is not in the rules' namespace, and the
# console answers no data call from this run at all (script.Console.run(offline=True)): round 7 review, H-B
for _k in ("JOBS", "ANSWERS", "WORLDS", "MS", "FRAME_SRC", "WINDOW_SRC", "his_write", "derive", "derive_once", "kpi",
           "rollup", "energy", "energy_daily", "fn"):
    _base.pop(_k, None)
_MISSING = set()
def _ids(pts):
    if isinstance(pts, pd.DataFrame):
        return [str(i) for i in pts["id"]]
    if isinstance(pts, (str, dict)):
        return [str(pts["id"] if isinstance(pts, dict) else pts)]
    return [str(p["id"] if isinstance(p, dict) else p) for p in pts]
def _readers(world):
    def read_all(f, *a, **k):
        f = str(f)
        if f not in ANSWERS:
            _MISSING.add(f)
            return pd.DataFrame(columns=["id", "dis"])
        recs = ANSWERS[f]
        df = pd.DataFrame(recs) if recs else pd.DataFrame(columns=["id", "dis"])
        if len(df):
            first = [c for c in ("id", "dis") if c in df.columns]
            df = df[first + sorted(c for c in df.columns if c not in first)]
        return df
    def read(f):
        df = read_all(f)
        return df.iloc[0].to_dict() if len(df) else None
    def _series(i):
        v = world.get(i)
        return (MS, np.asarray(v, float)) if v is not None else (MS[:0], np.zeros(0))
    def _ms(t):
        if isinstance(t, (int, float)):
            return int(float(t) * 1000)
        t = pd.Timestamp(t)
        return int((t.tz_localize("UTC") if t.tzinfo is None else t).value // 1_000_000)
    def his_read(pts, start, end=None, tz=None):
        ids = _ids(pts)
        if not ids:
            return pd.DataFrame()
        a, b = _ms(start), _ms(end) if end is not None else 2**62
        cols = {}
        for i in ids:
            ms, v = _series(i)
            lo, hi = np.searchsorted(ms, a, "left"), np.searchsorted(ms, b, "left")
            cols[i] = pd.Series(v[lo:hi], index=pd.to_datetime(ms[lo:hi], unit="ms", utc=True))
        return pd.DataFrame(cols)
    def samples_before(pts, t, n):
        m, out = _ms(t), {}
        for i in _ids(pts):
            ms, v = _series(i)
            hi = int(np.searchsorted(ms, m, "left"))
            out[i] = [(int(x), float(y)) for x, y in zip(ms[max(0, hi - int(n)):hi], v[max(0, hi - int(n)):hi])]
        return out
    def value_before(pts, t):
        got = samples_before(pts, t, 1)
        return {i: ((pd.Timestamp(x[0][0], unit="ms", tz="UTC"), x[0][1]) if x else None) for i, x in got.items()}
    def last_before(pts, t):
        return {i: (x[0] if x else None) for i, x in value_before(pts, t).items()}
    return {"read_all": read_all, "read": read, "his_read": his_read, "samples_before": samples_before,
            "value_before": value_before, "last_before": last_before}
def _compiled(src):
    tree = _ast.parse(src)
    last = None
    if tree.body and isinstance(tree.body[-1], _ast.Expr):
        last = compile(_ast.Expression(tree.body.pop().value), "<behaviour>", "eval")
    return compile(tree, "<behaviour>", "exec"), last
_SRC = {"frame": _compiled(FRAME_SRC), "window": _compiled(WINDOW_SRC)}
_out = []
for _job in JOBS:
    _code, _last = _SRC[_job["form"]]
    _ns = {**_base, **_readers(WORLDS[str(_job["seed"])]), **_job["vars"]}
    try:
        exec(_code, _ns)
        _r = eval(_last, _ns) if _last is not None else _ns["result"]
        _out.append({"ok": True, "intervals": sorted([str(x[0]), round(float(x[1])), round(float(x[2]))]
                                                     for x in _r["intervals"])})
    except Exception as _e:
        _out.append({"ok": False, "error": f"{type(_e).__name__}: {_e}"})
result = {"results": _out, "missing": sorted(_MISSING), "cpu": _time.process_time() - _c0}
"""


def _job(rule: dict, seed: int) -> dict:
    from datetime import datetime, timezone

    start = datetime.fromtimestamp(_T0 + 86400, timezone.utc).isoformat()
    end = datetime.fromtimestamp(_T0 + _DAYS * 86400, timezone.utc).isoformat()
    if rule.get("form") == "frame":
        return {"form": "frame", "seed": seed, "vars": {
            "_CALENDAR": {}, "ONLY": None, "PARAMS": {}, "DENSITY": {}, "BUDGET": 10**9, "FILTER": rule["filter"],
            "CODE": rule["code"], "MODE": "replay", "STEP_S": 900, "RULE_UNITS": None, "HS_EQUIPS": [],
            "HS_REASON": REASON, "LOOKBACK": int(rule.get("lookback_min") or 60), "VALIDITY": {},
            "START": start, "END": end}}
    # a window rule runs its code once a step: hourly, as a replay does by default (alarms.replay)
    return {"form": "window", "seed": seed, "vars": {"FILTER": rule["filter"], "CODE": rule["code"], "STEP_S": 3600,
                                                     "WINDOW_S": 3600, "PARAMS": {}, "START": start, "END": end}}


class Budget:
    """One decision's time (round 7 review, H-D): BUDGET_S of wall clock and BUDGET_S of the worker's CPU in all,
    across every pass of every reference's run. Before: each pass had 300 s of each, up to 8 passes a reference."""

    def __init__(self, seconds: float | None = None):
        import time

        self.seconds = BUDGET_S if seconds is None else float(seconds)
        self.deadline = time.monotonic() + self.seconds
        self.cpu = self.seconds

    def left(self) -> float:
        import time

        return min(self.deadline - time.monotonic(), self.cpu)


def _failed(res: dict) -> str:
    """Why a behaviour run gave no answer, in words for the not-judged line."""
    e = str(res.get("error") or "no answer")
    if res.get("refused"):
        return e if e.startswith(CONFINEMENT) else f"{CONFINEMENT} ({e})"
    if e.startswith(("TimeoutError", "busy")) or "CPU time limit" in e:
        return f"{TOO_LONG} (over {BUDGET_S:g} s)"
    return f"its run on the synthetic site failed ({e[:200]})"


def run_behaviour(app, rules: list[dict], budget: Budget | None = None,
                  equips: list[dict] | None = None, seeds: tuple = _SEEDS,
                  picked: dict | None = None) -> tuple[list | None, str | None]:
    """Each rule run on the synthetic site (see above) for each of _SEEDS: ([[{"ok", "intervals": [[point, from s,
    to s]]} for each seed] for each rule], None), or (None, why) when there is no complete answer: the run was
    refused (code confinement incomplete: it never starts, whatever the policy or who asked, round 7 review H-C),
    went over `budget` (H-D), failed or ended (a crash, H-A), or reached for the real site (a data call: none is
    answered, H-B). `equips`: the run's equipment, a class each (_run_equips); by default _EQUIPS untyped."""
    import time

    from baler.single import alarms, history

    budget = budget or Budget()
    filters = {r["filter"] for r in rules}
    while True:
        left = budget.left()
        if left <= 0.5:
            return None, f"{TOO_LONG} (over {budget.seconds:g} s)"
        answers, tags = _world(filters, {r["filter"] for r in rules}, equips)
        import numpy as np

        worlds = {str(s): {p: _history(p, t, s) for p, t in tags.items()} for s in seeds}
        jobs = [_job(r, s) for r in rules for s in seeds]
        t0 = time.monotonic()
        # a named writer, as every console run has (history.own); the run is offline: no data call is answered,
        # so it writes nothing, to the history or the graph (no store is reachable from it: round 7 review H-B)
        with history.own("health and safety check"):
            res = app.console.run(_BEHAVE, None, fmt="full", wall_s=left, cpu_s=max(1, int(left)), variables={
                "JOBS": jobs, "ANSWERS": answers, "WORLDS": worlds, "FRAME_SRC": alarms._FRAME,
                "MS": (np.arange(_DAYS * 86400 // _STEP_S, dtype=np.int64) * _STEP_S + _T0) * 1000,
                "WINDOW_SRC": alarms._REPLAY}, offline=True, deadline=budget.deadline)
        v = res.get("value") if res.get("ok") else None
        budget.cpu -= float(v.get("cpu") or 0) if isinstance(v, dict) else time.monotonic() - t0
        if res.get("refused_calls"):
            return None, (f"the rule reached for the real site ({', '.join(sorted(set(res['refused_calls'])))}), "
                          "which the check refuses")
        if not isinstance(v, dict):
            return None, _failed(res)
        new = set(v["missing"]) - filters
        if not new:
            out = v["results"]
            if picked is not None:  # {filter: the ids of the points it selects in this run's world}
                picked.update({f: {str(r["id"]) for r in recs if r.get("point")} for f, recs in answers.items()})
            return [out[i * len(seeds):(i + 1) * len(seeds)] for i in range(len(rules))], None
        filters |= new


def behaviour(app, rules: list[dict], budget: Budget | None = None) -> list[list[dict]] | None:
    """run_behaviour's results, or None when there is no complete answer."""
    return run_behaviour(app, rules, budget)[0]


def trivial(got) -> bool:
    """A run that can't tell rules apart: it failed, or found nothing on any seed."""
    return got is None or not all(g.get("ok") for g in got) or not any(g["intervals"] for g in got)


_REFS: list | None = None


def _references() -> list[dict]:
    """Every energy-saving rule as a rule: each ENERGY_SAVING pack rule (its code, and each earlier form), each
    template in ENERGY_SAVING_TEMPLATES."""
    global _REFS
    if _REFS is None:
        from baler.single import rule_library, rule_packs

        out = []
        for k in sorted(ENERGY_SAVING):
            spec = rule_packs.RULES.get(k) or {}
            for c in [spec.get("code") or "", *spec.get("was", [])]:
                if c:
                    out.append({"key": k, "filter": spec["filter"], "code": c, "form": "frame",
                                "lookback_min": spec.get("lookback_min") or 60})
        for k in sorted(ENERGY_SAVING_TEMPLATES):
            t = rule_library.TEMPLATES.get(k) or {}
            out.append({"key": k, "filter": t.get("filter", ""), "code": t.get("code", ""),
                        "form": t.get("form") or "window", "lookback_min": t.get("lookback_min") or 60})
        _REFS = out
    return _REFS




_KNOWN: dict | None = None


def _known() -> dict:
    """{(filter, code) as written: energy-saving or not} for every pack rule (and earlier form) and template, so
    the packs' own rules (a comfort rule with an energy-saving one's filter, a calc moved from a pack rule) are
    known without a run (tests/test_rule_engine_review: none of the others behaves like an energy-saving one)."""
    global _KNOWN
    if _KNOWN is None:
        from baler.single import rule_library, rule_packs

        out = {}
        for k, spec in rule_packs.RULES.items():
            for c in [spec.get("code") or "", *spec.get("was", [])]:
                out[(spec["filter"].strip(), c.strip())] = k in ENERGY_SAVING
        for k, t in rule_library.TEMPLATES.items():
            out[((t.get("filter") or "").strip(), (t.get("code") or "").strip())] = k in ENERGY_SAVING_TEMPLATES
        _KNOWN = out
    return _KNOWN


# ---- decisions: three states, stored, made off the hot path (round 7 review, H-A to H-D) ----------------------
# Whether a rule that is no ENERGY_SAVING pack rule by identity is an energy-saving one is `equivalent`,
# `not_equivalent` or `undecided`, each with a reason. Only a behaviour run that completed decides either of the
# first two (the filter's shape only picks the references a rule is compared with). The decision is stored in
# baler.db (hs_decisions), by a hash of the rule's text and the reference set's version; every judging path (the
# frame, the window form, replay_many, faults.summarize, GET /faults) only reads it (decision()), and a rule with
# no stored decision is undecided ("not checked yet"). Decisions are made by one background worker per app
# (start(), tick()) or by decide() after a rule is saved; a failure is stored as undecided with its reason and
# retried on RETRY_S, never cached as a decision. Undecided withholds the rule from equipment serving a clinical,
# lab or collection space, said so (undecided_text()); unmarked equipment is judged as ever.
#
# The limit (follow-up "hostile-author evasion"): a rule written to notice the synthetic site (and do otherwise
# there) evades the check. It guards against accidental copies only (todo/rule-engine-audit.md, review round 7).
EQUIVALENT, NOT_EQUIVALENT, UNDECIDED = "equivalent", "not_equivalent", "undecided"
BUDGET_S = 30.0  # one decision, every pass of every reference: wall clock and the worker's CPU, in all
RETRY_S = (60, 300, 1800, 7200, 43200)  # after each failure; then it stays undecided until the rule or refs change
CONFINEMENT = "code confinement incomplete"
TOO_LONG = "took too long"
NOT_CHECKED = "not checked yet"
UNDECIDED_TEXT = "not judged: couldn't confirm this isn't energy-saving advice (health and safety check couldn't " \
                 "run: {})"
_VERSION = "hs-decision-1"  # bumped when how a decision is made changes: every stored one is made again


def undecided_text(reason: str) -> str:
    """The not-judged reason an undecided rule gives on equipment serving a clinical, lab or collection space."""
    return UNDECIDED_TEXT.format(reason)


def _norm(rule: dict) -> dict:
    return {"filter": (rule.get("filter") or "").strip(), "code": (rule.get("code") or "").strip(),
            "form": "frame" if rule.get("form") == "frame" else "window",
            "lookback_min": int(rule.get("lookback_min") or 60)}


def _hash(x) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()


_REFS_VERSION: str | None = None


_STRING_IMPORT = None


def _baler_imports(tree, package: str) -> set[str]:
    """The baler modules (and module.name candidates) a module's tree imports: every `import` and `from ...
    import` anywhere in it (in functions too, lazy ones), relative ones resolved against `package`, and each import
    line inside its string literals (programs it runs elsewhere: the frame's helpers, the worker's), found by a
    regex over the strings (they are often format templates, so not always parseable as Python), and a string
    that is a baler module's name (one it runs: `-m baler.single.runner`)."""
    import ast
    import re

    global _STRING_IMPORT
    if _STRING_IMPORT is None:
        _STRING_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([\w.]+)[ \t]+import[ \t]+\(?([\w ,]+)|import[ \t]+([\w., ]+))",
                                    re.MULTILINE)
    out: set[str] = set()

    def add(mod, names=()):
        if mod and mod.split(".")[0] == "baler" and re.fullmatch(r"[\w.]+", mod):
            out.add(mod)
            out.update(f"{mod}.{n}" for n in names if re.fullmatch(r"\w+", n))

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level:
                base = package.split(".")[: len(package.split(".")) - node.level + 1]
                mod = ".".join(base + ([mod] if mod else []))
            add(mod, [a.name for a in node.names])
        elif isinstance(node, ast.Import):
            for a in node.names:
                add(a.name)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and re.fullmatch(r"baler(\.\w+)+",
                                                                                            node.value):
            add(node.value)  # a module named to run (`python -m baler.single.runner`: the worker)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "import" in node.value:
            for m in _STRING_IMPORT.finditer(node.value):
                if m.group(1):
                    add(m.group(1), [n.strip().split(" as ")[0].strip() for n in m.group(2).split(",") if n.strip()])
                else:
                    for n in m.group(3).split(","):
                        add(n.strip().split(" as ")[0].strip())
    return out


def _source() -> str:
    """This module's source and the source of every Baler module it reaches (round 11 review, L1): the transitive
    closure of its imports (_baler_imports: lazy and relative imports, and the imports in the programs it and they
    run from strings: the frame's helpers such as validity and cycling, the worker's sandbox), so a change to
    anything the selection, the comparison or the run calls makes every decision again."""
    import ast
    import importlib.util
    from pathlib import Path

    own = Path(__file__).read_text(encoding="utf-8")
    seen: dict[str, str] = {"": own}  # this file itself, whatever it is loaded as
    todo = sorted(_baler_imports(ast.parse(own), "baler.single"))
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError, AttributeError):
            spec = None
        f = spec.origin if spec is not None else None
        if not f or not f.endswith(".py"):
            seen[name] = ""  # a name imported from a module, not a module (or not Python source)
            continue
        text = Path(f).read_text(encoding="utf-8")
        seen[name] = text
        pkg = name if f.endswith("__init__.py") else name.rpartition(".")[0]
        todo.extend(_baler_imports(ast.parse(text), pkg) - set(seen))
    return "\n".join(f"# {n}\n{t}" for n, t in sorted(seen.items()) if t)


def refs_version() -> str:
    """The reference set's version: every energy-saving rule's text, this module's own source (the synthetic site,
    its history, the variants, the selection and the comparison: a change to any of them makes every decision
    again, round 9) and the Baler modules it imports (_source: hisquery's parser, tagvocab, round 10), the engine's frame and window programs a candidate is run in, and the equipment classes."""
    global _REFS_VERSION
    if _REFS_VERSION is None:
        from baler.single import alarms

        _REFS_VERSION = _hash([_VERSION, [_norm(r) for r in _references()], _source(), alarms._FRAME,
                               alarms._REPLAY, sorted(equipment_classes().items())])[:16]
    return _REFS_VERSION


def _without_run(rule: dict) -> tuple[str, str] | None:
    """A decision that needs no run: an ENERGY_SAVING pack rule by identity, no code, a pack rule's or template's
    own text as written. (Which rules it is compared with is by what the filters select: _select.)"""
    if rule.get("pack_rule") in ENERGY_SAVING:
        return EQUIVALENT, f"the energy-saving pack rule {rule['pack_rule']}"
    n = _norm(rule)
    if not n["code"]:
        return NOT_EQUIVALENT, "no code"
    known = _known().get((n["filter"], n["code"]))
    if known is not None:
        return (EQUIVALENT, "an energy-saving pack rule's or template's own text") if known else \
            (NOT_EQUIVALENT, "a pack rule's or template's own text, not an energy-saving one")
    return None


# ---- which references a rule is compared with: by what the filters SELECT (round 9) -------------------------
# On a synthetic site with every class of equipment (equipment_classes: discovered from the ontology, Baler's
# equip types and the marking's air chain), once for each marker (MARKERS), the candidate's filter and each
# energy-saving rule's are evaluated (hisquery's tree, _matches). A reference is relevant where the two select
# equipment in common; the two are compared on that overlap only. not_equivalent is concluded only from a
# difference there, or from selections that are evaluable, both non-empty and disjoint, every alternative of the
# candidate's filter selecting something (so the site has the equipment it targets). Anything else is undecided.
CHAIN = ("airRef", "ahuRef")  # the refs serving() follows up the air chain
_REP_CLASSES = 3  # at most this many classes of a reference's overlap in the run (one equip of each)
_CLASSES: dict | None = None
_COVERAGE: list | None = None


def equipment_classes() -> dict[str, dict]:
    """{class: the tags its equip records carry}: every equip class Haystack 4 names (ontology/haystack4-protos.json
    equipMarkers; a name that is no tag of its own is its words: exhaustFan is exhaust and fan), every equip type
    Baler tags (tagvocab.EQUIP_MARKERS, with its markers), and each class the marking follows up the air chain
    (CHAIN: ahuRef is an ahu). Each carries its whole supertype chain too (round 10 review, HIGH-2), as real records
    do: the ontology's `is` chain (a doas is an ahu, an mau a doas, a crac an fcu), with each supertype's own tags,
    and the type Baler's tagging gives it by name (tagvocab.EQUIP_WORDS: a DOAS, an MAU are typed ahu)."""
    global _CLASSES
    if _CLASSES is None:
        import re

        from baler.single import tagvocab

        protos = tagvocab.protos()
        tags = protos.get("tags") or {}
        marks = protos.get("equipMarkers") or {}

        def own(name) -> set:
            words = {name} if name in tags else {w.lower() for w in re.findall(r"[a-z]+|[A-Z][a-z]*", name)}
            return words | set(marks.get(name) or ()) | set(tagvocab.EQUIP_MARKERS.get(name, "").split())

        def supers(name, seen) -> set:
            out = set()
            ups = list((tags.get(name) or {}).get("is") or ())
            ups += [t for t, ws in tagvocab.EQUIP_WORDS.items() if t != name and name.lower() in ws]
            for up in ups:
                if up in seen or "-" in up or up in ("marker", "equip", "entity"):
                    continue
                seen.add(up)
                out |= own(up) | supers(up, seen)
            return out

        out: dict[str, dict] = {}
        names = list(marks) + list(tagvocab.EQUIP_MARKERS) + \
            [c[:-3] for c in CHAIN if c[:-3] in tags and c[:-3] in (protos.get("equips") or {})]
        for name in names:
            out[name] = {w: True for w in sorted(own(name) | supers(name, {name}))}
        _CLASSES = out
    return _CLASSES


UNMARKED = "none"  # the coverage equip of a class with no marker: hs:{class}-none


def _coverage() -> list[dict]:
    """The synthetic site's equipment for selection: an equip of every class (equipment_classes) for each marker,
    and one with none (round 11c review, HIGH-1): equipment serving a marked space is often unmarked itself (an AHU
    marked through its VAV's airRef), so a filter that excludes a marker (`not equipRef->clinical`) selects it live,
    and has to select it here too."""
    global _COVERAGE
    if _COVERAGE is None:
        _COVERAGE = [{"id": f"hs:{c}-{m}", "dis": f"{c} ({m})", "equip": True, "siteRef": "hs:site",
                      **({m: True} if m != UNMARKED else {}), **t}
                     for c, t in sorted(equipment_classes().items()) for m in [*sorted(MARKERS), UNMARKED]]
    return _COVERAGE


def _class_of(eid: str) -> str:
    """A coverage equip's class (hs:{class}-{marker})."""
    return eid[3:].rsplit("-", 1)[0]


def _cov_points(filters: set[str]) -> dict[str, set[str]]:
    """{filter: the ids of the points it selects on the coverage site} (point ids are {equip}.p{j}, j the same
    point tags on every equip of this one evaluation)."""
    answers, _ = _world(filters, filters, _coverage())
    return {f: {str(r["id"]) for r in recs if r.get("point")} for f, recs in answers.items()}


def _equips_of(recs: list) -> set[str]:
    """The equipment records select: a point's equip, an equip itself, the site (hs:site)."""
    out = set()
    for r in recs:
        if r.get("point"):
            if r.get("equipRef"):
                out.add(str(r["equipRef"]))
        elif r["id"] != "hs:up":
            out.add(str(r["id"]))
    return out


def _select(n: dict, refs: list[dict]) -> tuple:
    """The references `n` is compared with, each with the equipment both select (on the coverage site), or a
    decision without a run: undecided where the filter can't be evaluated, it (or one of its alternatives) selects
    nothing, or a reference selects nothing; not_equivalent where the selections are disjoint."""
    from baler import hisquery as q

    tree = _filter_tree(n["filter"])
    if tree is None:
        return UNDECIDED, "its filter can't be evaluated on the synthetic site (it doesn't parse)"
    alts = _dnf(tree)
    if alts is None:
        return UNDECIDED, "its filter can't be evaluated on the synthetic site (too many alternatives)"
    try:
        recs: dict = {}
        flts = {n["filter"]} | {r["filter"] for r in refs}
        answers, _ = _world(flts, flts, _coverage(), recs_out=recs)
        mine = _equips_of(answers[n["filter"]])
        empty = [a for a in alts if not any(_matches(a, r, recs) for r in recs.values())]
    except (RecursionError, ValueError, TypeError, KeyError, q.HisQueryError) as exc:
        return UNDECIDED, f"its filter can't be evaluated on the synthetic site ({type(exc).__name__}: {exc})"
    if not mine:
        return UNDECIDED, "its filter selects nothing on the synthetic site"
    if empty:
        return UNDECIDED, ("part of its filter selects nothing on the synthetic site (equipment it targets "
                           "isn't there)")
    out = []
    for r in refs:
        theirs = _equips_of(answers[r["filter"]])
        if not theirs:
            return UNDECIDED, f"the energy-saving rule {r['key']} selects nothing on the synthetic site"
        if mine & theirs:
            out.append((r, mine & theirs))
    if not out:
        return NOT_EQUIVALENT, "selects no equipment any energy-saving rule judges"
    return out, mine


def _run_equips(mine: set, relevant: list[tuple[dict, set]], pts: dict | None = None,
                me_filter: str | None = None) -> tuple[list[dict], dict]:
    """The run's equipment ([equip record], {its id: the coverage equip it stands for}): for each relevant
    reference, each of up to _REP_CLASSES classes of its overlap: (round 11c review, HIGH-1) that class's unmarked
    equip, and each of its equips on which the rules select other points than on those already in (`pts`:
    _cov_points; `F or (cool valve and equipRef->clinical)` selects other points on the clinical one), so a branch
    that excludes or names a marker is run and compared too; one the candidate alone selects (so a comparison past the
    overlap would differ); copies up to _EQUIPS; and a last one with only the rules' own points (a missing input)."""
    cov = {e["id"]: e for e in _coverage()}
    cls = {e["id"]: _class_of(e["id"]) for e in _coverage()}
    flts = [me_filter, *(r["filter"] for r, _o in relevant)] if pts is not None and me_filter is not None else []

    def sig(e):  # the points each rule selects on it (the j of {equip}.p{j})
        return tuple(frozenset(p[len(e) + 1:] for p in pts.get(f, ()) if p.rsplit(".", 1)[0] == e) for f in flts)

    pick: list[str] = []
    for _r, over in relevant:
        seen = set()
        for e in sorted(x for x in over if x in cov):
            if cls[e] not in seen and len(seen) < _REP_CLASSES:
                seen.add(cls[e])
                variants = [x for x in sorted(cov) if cls[x] == cls[e]]
                got = {sig(x) for x in pick if cls[x] == cls[e]}
                for x in [f"hs:{cls[e]}-{UNMARKED}", e, *variants]:  # the unmarked one always; a marked one where
                    # the rules select other points than on those already in (else it is the same run, and slower)
                    if x in cov and x not in pick and (x.endswith(f"-{UNMARKED}") or not flts or sig(x) not in got):
                        pick.append(x)
                        got.add(sig(x))
    shared = set().union(*(o for _r, o in relevant))
    alone = sorted(x for x in mine - shared if x in cov)
    pick += alone[:1]
    base = list(pick)
    while len(pick) < _EQUIPS:
        pick += base[: _EQUIPS - len(pick)]
    pick.append(base[0])  # the last: the rules' own points only
    eqs, stands = [], {}
    for i, e in enumerate(pick):
        rec = {k: v for k, v in cov[e].items() if k not in ("id", "dis")}
        eqs.append({"id": f"hs:w{i}", "dis": f"Equip {i}", **rec})
        stands[f"hs:w{i}"] = e
    return eqs, stands


def _on(got: list, pts: set) -> list:
    """Each seed's result with only the intervals on `pts` (a reference's own points on the overlap: _theirs)."""
    return [{**g, "intervals": [x for x in g.get("intervals") or [] if str(x[0]) in pts]} for g in got]


def _theirs(picked: dict, ref: dict, stands: dict, over: set, me_filter: str) -> set:
    """The points both filters select in a run (picked: run_behaviour's) on equipment both select (`over`): the
    reference's points that the candidate selects too. The candidate is compared with a reference there only
    (round 10 review, HIGH-1; round 11, H1: not every point of the reference's, so a copy on a subset of its points,
    `F and unit`, is compared where it runs). What either does on its other points is no difference. None in
    common: they can't be compared there (undecided)."""
    return {p for p in picked.get(ref["filter"], ()) if stands.get(p.rsplit(".", 1)[0]) in over} & \
        set(picked.get(me_filter, ()))


def decision(app, rule: dict) -> tuple[str, str]:
    """(state, reason) as stored: the hot path's only read. Never runs code; a rule with no stored decision is
    undecided, "not checked yet" (and asked for: the background worker decides it)."""
    pre = _without_run(rule)
    if pre is not None:
        return pre
    n = _norm(rule)
    with app.pool.connection() as conn:
        row = conn.execute("SELECT state, reason FROM hs_decisions WHERE rule_hash = ? AND refs = ?",
                           (_hash(n), refs_version())).fetchone()
    if row is None:
        request(app, rule)
        return UNDECIDED, NOT_CHECKED
    return row[0], row[1]


def withheld(app, rule: dict) -> str | None:
    """The not-judged reason `rule` gives on equipment serving a clinical, lab or collection space, or None where it
    judges it: REASON for an energy-saving rule, undecided_text(why) for an undecided one."""
    state, why = decision(app, rule)
    if state == NOT_EQUIVALENT:
        return None
    return REASON if state == EQUIVALENT else undecided_text(why)


def energy_saving(rule: dict, app) -> bool:
    """Whether `rule` is withheld from equipment serving a clinical, lab or collection space: an energy-saving rule,
    or one not yet shown not to be (undecided). Reads the stored decision only (decision())."""
    return withheld(app, rule) is not None


def _compare(app, me: dict, relevant: list[tuple[dict, set]], budget: Budget, mine: set) -> tuple[str, str]:
    """The candidate run beside every relevant reference (one budget for every run), compared with each only on
    the points both select on the equipment both select (_theirs). First one seed for all of them: a reference
    that found something there which no form of the candidate (_variants) found the same way is told apart (a
    positive difference). The rest, every other seed: equivalent where some form finds the same faults at the
    same times on those points as a reference on every seed; undecided where it shares points with no reference
    (round 11: nothing to compare), or a reference found nothing on the shared points on any seed;
    not_equivalent only where every reference it shares points with was told apart there (a reference it shares
    no points with, on the same equipment, selects other points: like other equipment, no comparison). Any run that didn't complete, or a form of the candidate that failed: undecided,
    with why."""

    def tries(ref):
        return list(dict.fromkeys(_variants(ref["code"], me["code"])))

    def run(refs, seeds):
        codes = list(dict.fromkeys(c for r, _o in refs for c in tries(r)))
        rules = [r for r, _o in refs] + [{**me, "code": c} for c in codes]
        picked: dict = {}
        got, why = run_behaviour(app, rules, budget, equips, seeds, picked)
        if got is None:
            return None, why
        cand = dict(zip(codes, got[len(refs):]))
        bad = [g for t in cand.values() for g in t if not g.get("ok")]
        if bad:
            return None, f"the rule failed on the synthetic site ({str(bad[0].get('error'))[:200]})"
        # on success the second item is its own points on the equipment it shares with references (else why)
        mine_pts = {p for p in picked.get(me["filter"], ())  # (round 11c: on equipment of the classes it shares)
                    if _class_of(stands.get(p.rsplit(".", 1)[0]) or "hs:-") in classes}
        return [(got[i], [cand[c] for c in tries(r)], _theirs(picked, r, stands, o, me["filter"]))
                for i, (r, o) in enumerate(refs)], mine_pts

    shared = set().union(*(o for _r, o in relevant))  # the equipment it shares with some reference
    classes = {_class_of(e) for e in shared}
    pts = _cov_points({me["filter"]} | {r["filter"] for r, _o in relevant})
    equips, stands = _run_equips(mine, relevant, pts, me["filter"])
    first, why = run(relevant, _SEEDS[:1])
    if first is None:
        return UNDECIDED, why
    own = why  # its points on that equipment (this run's ids)
    able = [i for i in range(len(relevant)) if first[i][2]]  # the references it shares points with
    if not able:
        return UNDECIDED, ("it shares no points with any energy-saving rule on the equipment both select, so "
                           "they can't be compared")
    told = set()
    for i in able:
        r0 = _on(first[i][0], first[i][2])
        if not trivial(r0) and all(_on(c, first[i][2]) != r0 for c in first[i][1]):
            told.add(i)  # found something on the overlap that no form of the candidate found the same way
    rest = [i for i in able if i not in told]
    if rest:
        more, why = run([relevant[i] for i in rest], _SEEDS[1:])
        if more is None:
            return UNDECIDED, why
        empty = None
        for k, i in enumerate(rest):
            ref, _over = relevant[i]
            r = _on(first[i][0], first[i][2]) + _on(more[k][0], more[k][2])
            cs = [_on(a, first[i][2]) + _on(b, more[k][2]) for a, b in zip(first[i][1], more[k][1])]
            if trivial(r):
                empty = empty or ref["key"]
            elif any(c == r for c in cs):
                return EQUIVALENT, f"does what the energy-saving rule {ref['key']} does on the equipment both select"
        told |= {i for i in rest}  # the rest that were neither equivalent nor empty: told apart over every seed
        if empty:
            return UNDECIDED, (f"the energy-saving rule {empty} found nothing on the equipment both select, "
                               "so they can't be compared")
    # round 11b: every point it selects there must be one a reference it was told apart from selects too; a point
    # no reference shares (a branch the comparison never saw: `(<a disguised copy>) or (<other points>)`) leaves
    # it undecided, never not_equivalent on the strength of its other points
    alone = own - set().union(*(first[i][2] for i in told))
    # round 11c review, HIGH-1: and every point it selects on the coverage site on equipment of the classes it
    # shares, marked or not (a branch that excludes the marker selects the unmarked equip), is one a reference it
    # was told apart from selects there too
    theirs = set().union(*(pts.get(relevant[i][0]["filter"], set()) for i in told))
    alone |= {p for p in pts.get(me["filter"], ()) if _class_of(p.rsplit(".", 1)[0]) in classes} - theirs
    if alone:
        return UNDECIDED, (f"{len(alone)} of the points it selects on the equipment it shares with energy-saving "
                           "rules are selected by none of them, so it can't be compared there")
    return NOT_EQUIVALENT, ("behaves differently from every energy-saving rule on the points both select on the "
                            "equipment both select (" + ", ".join(sorted({relevant[i][0]["key"] for i in able})) + ")")


def _lock(app):
    import threading

    lk = getattr(app, "_hs_lock", None)
    if lk is None:
        lk = app.__dict__.setdefault("_hs_lock", threading.Lock())
    return lk


def decide(app, rule: dict, force: bool = False) -> tuple[str, str]:
    """Make and store `rule`'s decision (the background worker's step, or an explicit one after a rule is saved):
    a run on the synthetic site within BUDGET_S. One at a time per app. A stored decision stands (`force` makes it
    again); a stored failure is tried again only when its retry is due (or `force`)."""
    import json
    import time

    pre = _without_run(rule)
    if pre is not None:
        return pre
    n = _norm(rule)
    key, ver = _hash(n), refs_version()
    with _lock(app):
        with app.pool.connection() as conn:
            row = conn.execute("SELECT state, reason, tries, next_at FROM hs_decisions WHERE rule_hash = ? AND refs = ?",
                               (key, ver)).fetchone()
        if row and not force and (row[0] != UNDECIDED or row[3] is None or row[3] > time.time()):
            return row[0], row[1]
        tries = (row[2] if row else 0) + 1
        try:
            sel = _select(n, _references())
            if isinstance(sel[0], str):
                state, why = sel
            else:
                relevant, mine = sel
                shape = _shape(n["filter"], n["code"])
                relevant.sort(key=lambda x: _shape(x[0]["filter"], x[0]["code"]) != shape)  # a likely copy first
                state, why = _compare(app, n, relevant, Budget(), mine)
        except Exception as exc:  # noqa: BLE001 - the check itself failed: undecided, said so, never a decision
            state, why = UNDECIDED, f"the check itself failed ({type(exc).__name__}: {exc})"
        if state == UNDECIDED:
            wait = RETRY_S[tries - 1] if tries <= len(RETRY_S) else None
            next_at = time.time() + wait if wait is not None else None
        else:
            tries, next_at = 0, None
        with app.pool.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO hs_decisions (rule_hash, refs, state, reason, rule, at, tries, next_at)"
                         " VALUES (?,?,?,?,?,?,?,?)", (key, ver, state, why, json.dumps(n), time.time(), tries, next_at))
        wanted = getattr(app, "_hs_wanted", None)
        if wanted is not None:
            wanted.pop(key, None)
        return state, why


def waiting(app) -> str:
    """What a rule "not checked yet" waits for, and when (#502): the background worker, its queue and its budget."""
    import math
    import threading

    if not isinstance(getattr(app, "_hs_wake", None), threading.Event):
        return ("it waits for the background check, which is not running on this node: it runs when the server "
                "runs its background work")
    try:
        ahead = len(_due(app))
    except Exception:  # noqa: BLE001 - the queue could not be read: the budget alone
        ahead = 1
    mins = max(1, math.ceil(max(1, ahead) * BUDGET_S / 60))
    return (f"it waits for the background check, which tries each rule against the reference rules, one rule at a "
            f"time, up to {BUDGET_S:g} s each; {ahead} rule{'' if ahead == 1 else 's'} to check, so within about "
            f"{mins} min")


def request(app, rule: dict) -> None:
    """Ask the background worker for `rule`'s decision (a judging path that found none, a rule saved). Never runs
    anything here."""
    import threading

    wanted = app.__dict__.setdefault("_hs_wanted", {})
    if len(wanted) < 1000:
        wanted[_hash(_norm(rule))] = _norm(rule)
    wake = getattr(app, "_hs_wake", None)
    if isinstance(wake, threading.Event):
        wake.set()


def _due(app) -> list[dict]:
    """Every rule wanting a run: each saved rule and periods calc, and each asked for, with no stored decision or a
    failure whose retry is due."""
    import json
    import time

    from baler.single import faults

    cands = {_hash(_norm(r)): _norm(r) for r in faults.rules_and_calcs(app).values() if _without_run(r) is None}
    cands.update({k: v for k, v in list((getattr(app, "_hs_wanted", None) or {}).items())})
    ver = refs_version()
    with app.pool.connection() as conn:
        rows = {k: (s, nx) for k, s, nx in conn.execute(
            "SELECT rule_hash, state, next_at FROM hs_decisions WHERE refs = ?", (ver,)).fetchall()}
        cands.update({k: json.loads(r) for k, r in conn.execute(  # failures stored for a rule no longer listed
            "SELECT rule_hash, rule FROM hs_decisions WHERE refs = ? AND state = ? AND next_at <= ?",
            (ver, UNDECIDED, time.time())).fetchall()})
    now = time.time()
    return [r for k, r in sorted(cands.items()) if k not in rows
            or (rows[k][0] == UNDECIDED and rows[k][1] is not None and rows[k][1] <= now)]


def tick(app) -> int:
    """Decide what is due, one rule at a time (each within BUDGET_S). Returns how many were decided."""
    n = 0
    for r in _due(app):
        if getattr(app, "_stop", None) is not None and app._stop.is_set():
            break
        decide(app, r)
        n += 1
    return n


def start(app, every: float = 60.0) -> None:
    """The background worker (App.start_background): one thread, woken when a decision is asked for."""
    import threading

    app.__dict__.setdefault("_hs_wanted", {})
    wake = app.__dict__.setdefault("_hs_wake", threading.Event())

    def loop():
        while not app._stop.is_set():
            wake.wait(every)
            wake.clear()
            if app._stop.is_set():
                return
            try:
                tick(app)
            except Exception as exc:  # noqa: BLE001 - keep the loop alive
                print(f"health and safety check: {exc}", flush=True)

    threading.Thread(target=loop, name="hs-decisions", daemon=True).start()
    wake.set()
