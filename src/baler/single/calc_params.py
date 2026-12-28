"""Calc parameters (todo/calculations-design.md C): overrides, effective values, the tuning table.

- A calc declares its parameters (name, type, unit, default, range, doc); the expression uses them by name.
- An override sets one parameter at a scope, `calc_params (calc, param, scope, scope_ref, value, who, at, reason)`:
  `equip` (an equip's id), `equipType` (a marker on the equip, such as `ahu`), `site` (a site's id) or
  `portfolio` (scope_ref `*`). The most specific wins: equip, then equip type, then site, then portfolio, then
  the default. Every set and clear is audited (calc_params_audit: before, after, who, why, targets changed).
- A target's effective values that differ from the defaults are its overrides; their hash is stored with the
  target's span. When it no longer matches (an override set, changed or cleared), that target alone is
  recomputed, over everything stored: a parameter change on one equip recomputes that equip's targets only.
  The change applies directly (it is not staged and diffed like a change to the logic); its audit row says
  how many targets it changed.
- The tuning table (table()) is one screen per calc: the calc-wide settings (step, lag, lookback, ...), then a
  row per target with every parameter's effective value, where it came from, and the target's status.
"""
from __future__ import annotations

import hashlib
import json
import time
import unicodedata

from baler.single import calcs
from baler.single.calcs import CalcError, NotFound

SCOPES = ("equip", "equipType", "site", "portfolio")  # most specific first


def _uri(r) -> str:
    from baler import haystack_api as ha

    return ha.ref_to_uri(r["id"].id)


def _ref(v) -> str | None:
    return str(v.id) if v is not None and hasattr(v, "id") else None


def context(app, d: dict) -> dict:
    """{target uri: {"equip", "types", "site", "dis"}}: what each of the calc's targets is, for the scopes. A
    target that is an equip (or a site) is its own equip (site); a point's are its equipRef and siteRef."""
    import openhay as oh

    recs = app.backend.read_filter(d["targets"], None)
    eqs = {e for e in (_ref(r.get("equipRef")) for r in recs if "equip" not in r) if e}
    markers: dict[str, set] = {}
    if eqs:
        for e in app.backend.read_filter("equip", None):
            if str(e["id"].id) in eqs:
                markers[str(e["id"].id)] = {k for k, v in e.items() if v is oh.MARKER}
    out = {}
    for r in recs:
        rid = str(r["id"].id)
        own = "equip" in r
        eq = rid if own else _ref(r.get("equipRef"))
        types = {k for k, v in r.items() if v is oh.MARKER} if own else markers.get(eq or "", set())
        site = rid if "site" in r else _ref(r.get("siteRef"))
        out[_uri(r)] = {"equip": eq, "types": types, "site": site, "dis": r.get("dis") or rid}
    return out


def overrides(conn, cid: int) -> list[dict]:
    return [{"param": p, "scope": s, "ref": r, "value": json.loads(v), "who": w, "at": a, "reason": why}
            for p, s, r, v, w, a, why in conn.execute(
                "SELECT param, scope, scope_ref, value, who, at, reason FROM calc_params WHERE calc_id = ? "
                "ORDER BY at", (cid,))]


def _applies(o: dict, c: dict) -> bool:
    s = o["scope"]
    return (s == "portfolio" or (s == "site" and o["ref"] == c["site"]) or (s == "equip" and o["ref"] == c["equip"])
            or (s == "equipType" and o["ref"] in c["types"]))


class OverrideConflict(CalcError):
    """Two overrides at one level both apply to a target with different values (409)."""


CONFLICT_RULE = ("two equip-type overrides that both apply with different values are a conflict: neither is used, "
                 "the next level down (site, portfolio, the default) gives the value, and the table shows the "
                 "conflict until one is cleared. When it was set never decides it")


def effective(d: dict, ovs: list[dict], ctx: dict) -> dict:
    """{target uri: {param: {"value", "source", "conflict"?}}}; source None is the default, else the override that
    won: the most specific scope. Only equipType can hold two that apply (an equip carries several markers:
    `ahu` and `rooftop`); if their values differ, that is a conflict (QA B4), resolved by CONFLICT_RULE."""
    out = {}
    for t, c in ctx.items():
        row = {}
        for name, p in d.get("params", {}).items():
            mine = [o for o in ovs if o["param"] == name and _applies(o, c)]
            best, clash = None, None
            for scope in SCOPES:
                here = sorted((o for o in mine if o["scope"] == scope), key=lambda o: str(o["ref"]))
                if not here:
                    continue
                if len({json.dumps(o["value"], sort_keys=True) for o in here}) > 1:
                    clash = clash or here
                    continue
                best = here[0]
                break
            row[name] = {"value": best["value"] if best else p["default"], "source": best}
            if clash:
                row[name]["conflict"] = [{"scope": o["scope"], "ref": o["ref"], "value": o["value"]} for o in clash]
        out[t] = row
    return out


def conflicts(d: dict, ovs: list[dict], ctx: dict, param: str, ref: str, value) -> list[str]:
    """The targets where an equipType override (param, ref, value) would meet another one that applies with a
    different value."""
    others = [o for o in ovs if o["param"] == param and o["scope"] == "equipType" and o["ref"] != ref
              and o["value"] != value]
    return sorted(str(c["dis"]) + " (" + ", ".join(sorted(o["ref"] for o in others if o["ref"] in c["types"])) + ")"
                  for c in ctx.values() if ref in c["types"] and any(o["ref"] in c["types"] for o in others))


def values(app, cid: int, d: dict) -> dict:
    """{target uri: {param: value}}: each target's effective values that come from an override (none: {})."""
    if not d.get("params") or not takes_overrides(d):
        return {}
    with app.pool.connection() as conn:
        ovs = [o for o in overrides(conn, cid) if o["param"] in d["params"]]
    if not ovs:
        return {}
    eff = effective(d, ovs, context(app, d))
    return {t: {k: v["value"] for k, v in row.items() if v["source"] is not None and not judged_only(d, k)}
            for t, row in eff.items()}


def judged_only(d: dict, param: str) -> bool:
    """A KPI's goal and band judge its values (kpis.py); they don't make them: changing one recomputes nothing."""
    return d.get("shape") == "kpi" and param in calcs.GOAL_PARAMS


def takes_overrides(d: dict) -> bool:
    """A window-form rule judges each point on its own window with its defaults: overrides need frame form."""
    return not (d["shape"] == "periods" and (d.get("form") or "frame") != "frame")


def hash_of(p: dict | None) -> str:
    """What a target's span stores of the overrides it was computed with: '' for none."""
    if not p:
        return ""
    return "p:" + hashlib.sha256(json.dumps(p, sort_keys=True, default=str).encode()).hexdigest()[:12]


def same(stored: str | None, p: dict | None) -> bool:
    """Was a span computed with these overrides? A span stored before overrides existed (an expression hash, or
    '') was computed with none."""
    want = hash_of(p)
    stored = (stored or "").split(VTAG, 1)[0]  # the validity settings it was judged with: calc_periods' to compare
    return stored == want or (not want and not stored.startswith("p:"))


VTAG = "|v:"  # a periods target's span hash, after the overrides': the validity settings it was judged with


def _listed(xs) -> str:
    xs = sorted(xs)
    return ", ".join(xs[:20]) + (f" and {len(xs) - 20} more" if len(xs) > 20 else "") if xs else "none"


def _check(app, cid: int, param: str, scope: str, ref, clear: bool = False):
    """(definition, the stored ref): CalcError naming what exists when the parameter, scope or ref isn't one this
    calc's overrides can take. An equip type is a marker one of the calc's targets' equips carries, an equip is one
    of its targets' equips (QA B5: "spaceship" was stored as given); a portfolio override has no ref (QA B6: any
    ref was quietly made "*"). Clearing also takes a ref an override is stored under, so an old one can go."""
    c = calcs.get(app, cid)
    if c is None:
        raise NotFound(f"no calc {cid}")
    d = c["definition"]
    if not isinstance(param, str) or param not in d.get("params", {}):
        raise CalcError(f"{c['name']} has no parameter {param!r}" + (
            f": it has {', '.join(sorted(d['params']))}" if d.get("params") else ""))
    if not isinstance(scope, str) or scope not in SCOPES:
        raise CalcError(f"scope is one of {', '.join(SCOPES)}")
    if not takes_overrides(d):
        raise CalcError(f"{c['name']} is a window-form rule: it judges with its defaults; overrides need frame form")
    if ref is not None and (not isinstance(ref, str) or len(ref) > 500):
        raise CalcError("ref is text: an equip's or a site's id, or an equip type's marker")
    ref = (ref or "").lstrip("@").strip()
    if scope == "portfolio":
        if ref not in ("", "*"):
            raise CalcError(f"a portfolio override applies everywhere: leave ref out (or \"*\"), not {ref!r}")
        return d, "*"
    if not ref:
        raise CalcError(f"a {scope} override names the {'marker' if scope == 'equipType' else scope}")
    if clear:
        with app.pool.connection() as conn:
            if any((o["param"], o["scope"], o["ref"]) == (param, scope, ref) for o in overrides(conn, cid)):
                return d, ref
    ctx = context(app, d)
    if scope == "equipType":
        types = set().union(*(x["types"] for x in ctx.values()))
        if ref not in types:
            raise CalcError(f"no equip type {ref!r} among {c['name']}'s targets: their equips carry {_listed(types)}")
        return d, ref
    # an equip or a site by its id, or the id's last part (s1.ahu2 for urn:equip:haystack:site:s1.ahu2)
    ids = [str(r["id"].id) for r in app.backend.read_filter(scope, None)]
    got = [i for i in ids if i == ref] or [i for i in ids if i.endswith((":" + ref, "/" + ref))]
    if len(got) != 1:
        raise CalcError(f"no {scope} {ref!r}" if not got else f"{ref!r} names {len(got)} {scope}s: give its id")
    if scope == "equip":
        mine = {x["equip"] for x in ctx.values() if x["equip"]}
        if got[0] not in mine:
            raise CalcError(f"equip {ref!r} isn't one of {c['name']}'s targets: their equips are "
                            f"{_listed(m.rsplit(':', 1)[-1] for m in mine)}")
    return d, got[0]


def _audit(conn, cid, param, scope, ref, before, after, who, reason, targets):
    conn.execute("INSERT INTO calc_params_audit (ts, calc_id, param, scope, scope_ref, before, after, who, reason, "
                 "targets) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (time.time(), cid, param, scope, ref, None if before is None else json.dumps(before),
                  None if after is None else json.dumps(after), who, reason, targets))


def _change(app, cid: int, d: dict, param: str, scope: str, ref: str, value, who: str, reason: str | None,
            clear: bool) -> dict:
    ctx = context(app, d)
    with app.pool.connection() as conn, conn.transaction():
        ovs = overrides(conn, cid)
        was = effective(d, ovs, ctx)
        old = next((o["value"] for o in ovs if (o["param"], o["scope"], o["ref"]) == (param, scope, ref)), None)
        if not clear and scope == "equipType":
            clash = conflicts(d, ovs, ctx, param, ref, value)
            if clash:
                raise OverrideConflict(
                    f"equip type {ref!r} would conflict on {len(clash)} target(s), which also carry another equip "
                    f"type with a different {param}: {'; '.join(clash[:10])}. Set it per equip or per site, or clear "
                    "the other first")
        if not clear and old is not None and old == value:  # the same override posted again: nothing changes, said so
            calcs.audit_calc(conn, cid, "override-unchanged", who, {"param": param, "scope": scope, "ref": ref},
                             before=old, after=value, reason=reason)
            return {"id": cid, "param": param, "scope": scope, "ref": ref, "value": value, "before": old,
                    "targets": 0, "changed": [], "unchanged": True,
                    "note": "the same value was already set here: nothing changed"}
        if clear:
            conn.execute("DELETE FROM calc_params WHERE calc_id = ? AND param = ? AND scope = ? AND scope_ref = ?",
                         (cid, param, scope, ref))
        else:
            conn.execute("INSERT OR REPLACE INTO calc_params (calc_id, param, scope, scope_ref, value, who, at, reason) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (cid, param, scope, ref, json.dumps(value), who,
                                                             time.time(), reason))
        conn.execute("UPDATE calcs SET wake = wake + 1 WHERE id = ?", (cid,))  # due, in this transaction (calc_due)
        now = effective(d, overrides(conn, cid), ctx)
        moved = sorted(t for t in ctx if was[t][param]["value"] != now[t][param]["value"])
        _audit(conn, cid, param, scope, ref, old, None if clear else value, who, reason, len(moved))
        calcs.audit_calc(conn, cid, "override-cleared" if clear else "override-set", who,
                         {"param": param, "scope": scope, "ref": ref, "targets": len(moved)},
                         version=conn.execute("SELECT version FROM calcs WHERE id = ?", (cid,)).fetchone()[0], before=old, after=None if clear else value, reason=reason)
    return {"id": cid, "param": param, "scope": scope, "ref": ref, "value": None if clear else value,
            "before": old, "targets": len(moved), "changed": moved[:50],
            "note": f"{len(moved)} of {len(ctx)} targets take a new {param}: nothing is recomputed, the goal judges "
                    "the stored values" if judged_only(d, param) else
                    f"{len(moved)} of {len(ctx)} targets take a new value and are recomputed; the others are untouched"}


def _reason(reason) -> str | None:
    if reason is not None and (not isinstance(reason, str) or len(reason) > 500):
        raise CalcError("reason is text, up to 500 characters")
    return reason or None


BLANK = ("{param}: give a value. A blank is not 0 (type 0 for 0); to put it back on the rule's default, remove "
         "the override")


_INVISIBLE = set("\u115f\u1160\u2800\u3164\uffa0")  # fillers that draw as nothing but are letters or symbols


def _blank(text: str) -> bool:
    """Nothing to see: spaces, and characters that draw as nothing (zero-width space, joiners, marks, fillers)."""
    return all(ch.isspace() or ch in _INVISIBLE or unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp")
               for ch in text)


def set_override(app, cid: int, param: str, scope: str, ref: str | None, value, who: str,
                 reason: str | None = None) -> dict:
    """Set one override. A blank value (none, or only spaces) is refused, never taken as 0 or false (#467): the
    form sent a cleared box as 0 and the live rule judged with it at once."""
    reason = _reason(reason)
    d, ref = _check(app, cid, param, scope, ref)
    if value is None or (isinstance(value, str) and _blank(value)):
        raise CalcError(BLANK.format(param=param))
    calcs.check_value(param, d["params"][param], value)
    out = _change(app, cid, d, param, scope, ref, value, who, reason, clear=False)
    if not out.get("unchanged") and value == d["params"][param].get("default"):
        out["note"] += (f". {value} is the rule's default: this override keeps it at {value} if the default changes "
                        "later; remove the override to follow the default")
    _retry(app, cid)
    return out


def _retry(app, cid: int) -> None:
    from baler.single.calc_engine import judge_again

    judge_again(app, cid, "a parameter changed")  # what wasn't judged may be now (calc_failed)


def clear_override(app, cid: int, param: str, scope: str, ref: str | None, who: str, reason: str | None = None) -> dict:
    reason = _reason(reason)
    d, ref = _check(app, cid, param, scope, ref, clear=True)
    with app.pool.connection() as conn:
        if not any((o["param"], o["scope"], o["ref"]) == (param, scope, ref) for o in overrides(conn, cid)):
            raise NotFound(f"no override of {param} at {scope} {ref} to clear")
    out = _change(app, cid, d, param, scope, ref, None, who, reason, clear=True)
    _retry(app, cid)
    return out


def audit(app, cid: int, limit: int = 200) -> list[dict]:
    with app.pool.connection() as conn:
        return [{"ts": ts, "param": p, "scope": s, "ref": r, "before": None if b is None else json.loads(b),
                 "after": None if a is None else json.loads(a), "who": w, "reason": why, "targets": n}
                for ts, p, s, r, b, a, w, why, n in conn.execute(
                    "SELECT ts, param, scope, scope_ref, before, after, who, reason, targets FROM calc_params_audit "
                    "WHERE calc_id = ? ORDER BY id DESC LIMIT ?", (cid, limit))]


def _settings(d: dict) -> list[dict]:
    """The calc-wide settings, as the tuning table lists them: value, default, and whether the calc sets it."""
    from baler.single.calcs import LAG_S

    out = []
    if d["shape"] == "periods":
        for k, dflt, unit, what in (("step", 900, "s", "judged every"), ("lag_s", LAG_S, "s", "judged this long after"),
                                    ("lookback_min", 60, "min", "history each moment reads"),
                                    ("history_days", 30, "days", "how far back it first looks"),
                                    ("severity", "warning", None, "severity"),
                                    ("cost_per_hour", None, "$/h", "cost per hour in fault")):
            v = d.get(k, dflt)
            out.append({"name": k, "value": v, "default": dflt, "unit": unit, "doc": what,
                        "source": "calc" if k in d and d[k] != dflt else "default"})
    q = d.get("quality") or {}
    out.append({"name": "min_coverage", "value": q.get("min_coverage", 0.9), "default": 0.9, "unit": None,
                "doc": "share of the period with data, below which it is partial",
                "source": "calc" if q.get("min_coverage", 0.9) != 0.9 else "default"})
    return out


def _status(app, cid: int, d: dict, targets: list[str], vals: dict) -> dict:
    """Each target's status in the table: "in fault" (periods, open now), "recomputing" (its overrides changed
    since it was computed), "ok", or "not computed yet"."""
    with app.pool.connection() as conn:
        spans = {t: h for t, h in conn.execute("SELECT target, params_hash FROM calc_spans WHERE calc_id = ?", (cid,))}
        open_ = set()
        if d["shape"] == "periods":
            open_ = {u for (u,) in conn.execute("SELECT DISTINCT point_uri FROM alarms WHERE calc_id = ? AND "
                                                "cleared_at IS NULL", (cid,))}
    out = {}
    for t in targets:
        if t not in spans:
            out[t] = "not computed yet"
        elif not same(spans[t], vals.get(t)):
            out[t] = "recomputing"
        else:
            out[t] = "in fault" if t in open_ else "ok"
    return out


def table(app, cid: int) -> dict:
    """The tuning table: settings, parameters, and per target every effective value, its source and status."""
    c = calcs.get(app, cid)
    if c is None:
        raise CalcError(f"no calc {cid}")
    d = c["definition"]
    ctx = context(app, d)
    with app.pool.connection() as conn:
        ovs = overrides(conn, cid)
    eff = effective(d, ovs, ctx)
    vals = {t: {k: v["value"] for k, v in row.items() if v["source"] is not None} for t, row in eff.items()}
    st = _status(app, cid, d, list(ctx), vals)

    recs = app.backend.read_filter("site or equip", None)
    names = {str(r["id"].id): str(r.get("dis") or r["id"].id) for r in recs}
    site_of = {str(r["id"].id): str(r["id"].id) if "site" in r else _ref(r.get("siteRef")) for r in recs}

    def src(o, conflict=None):
        if conflict:
            return ("conflict: " + ", ".join(f"equip type {x['ref']} = {x['value']}" for x in conflict) +
                    "; neither used, so " + (src(o) if o else "the default"))
        if o is None:
            return "default"
        n = names.get(o["ref"], o["ref"])
        where = {"portfolio": "portfolio", "site": f"site {n}", "equip": f"equip {n}",
                 "equipType": f"equip type {o['ref']}"}[o["scope"]]
        when = time.strftime("%b %d", time.gmtime(o["at"]))
        return f"{where}, set by {o['who'] or '?'}, {when}" + (f": {o['reason']}" if o.get("reason") else "")

    rows = [{"target": t, "dis": ctx[t]["dis"], "equip": ctx[t]["equip"], "site": ctx[t]["site"],
             "site_dis": names.get(ctx[t]["site"] or "", ctx[t]["site"]), "status": st[t],
             "values": {k: {"value": v["value"], "source": src(v["source"], v.get("conflict")),
                            "overridden": v["source"] is not None, **({"conflict": v["conflict"]} if v.get("conflict") else {})}
                        for k, v in eff[t].items()}}
            for t in sorted(ctx, key=lambda u: (str(ctx[u]["dis"]), str(names.get(ctx[u]["site"] or "", ""))))]
    # every override as it is stored, with where it applies by name, its site, and the default beside it (#467):
    # an override saved as 0 by a cleared box looks like any other, so each one is shown for an admin to check
    # `site` None: it holds no site (portfolio, equip type), or, for a site or an equip, its site can't be worked
    # out (the record was deleted, or has no siteRef): `gone` says the record is no longer in the model. A
    # site-limited caller is shown a site or equip override only when its site is one of theirs (calcs.py)
    site_ids = {str(r["id"].id) for r in recs if "site" in r}
    listed = []
    for o in ovs:
        everywhere = o["scope"] in ("portfolio", "equipType")
        site = None if everywhere else site_of.get(o["ref"])
        site = site if site in site_ids else None
        listed.append({**o, "dis": names.get(o["ref"], o["ref"]) if not everywhere else o["ref"],
                       "gone": not everywhere and o["ref"] not in names,
                       "site": site, "site_dis": names.get(site, site) if site else None,
                       "default": d.get("params", {}).get(o["param"], {}).get("default")})
    sites = sorted({x["site"] for x in ctx.values() if x["site"]}, key=lambda i: (names.get(i, i).lower(), i))
    return {"id": cid, "name": c["name"], "version": c["version"], "settings": _settings(d),
            "params": [{"name": k, **p} for k, p in d.get("params", {}).items()],
            "overrides": listed, "sites": [{"id": i, "dis": names.get(i, i)} for i in sites],
            "rows": rows, "conflict_rule": CONFLICT_RULE,
            "counts": {s: sum(1 for r in rows if r["status"] == s) for s in sorted({r["status"] for r in rows})}}
