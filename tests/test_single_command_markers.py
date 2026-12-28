"""One rule for the tags a command depends on (edit.command_affecting): what makes a point commandable (writable,
bacnetCommandable and their family), where its commands go (windrowSite, windrowInstance) and what they may send
(minVal, maxVal, enum). An admin sets or changes them through the record editor (POST and PATCH /records), one
record at a time, in the administration audit; every other path that writes record tags refuses them. Taking a
marker or a route away stays allowed wherever taking a tag away is; taking a limit away is the admin's too.

The rule is held where every record write passes (write_guard, under LocalStore.update); each surface also says
it first in its own words. The paths one by one first, then the guards: every route the app registers, every
tagging operation kind and every script data call is tried as an admin with each such tag in every shape a body
can carry a tag, and the graph is read after each try. Which routes can write record tags is found, not listed:
by the same shapes carrying a harmless marker (it lands: the route writes tags) and by the handlers' source (it
reaches a graph write). A route that can reach a graph write but that no shape reaches fails the guard until a
shape reaches it or it is exempted with the reason no request's tag can land through it. The same walk, as a
site-limited operator against another site's records, proves the site scope at the same place."""

from __future__ import annotations

import ast
import csv
import functools
import io
import itertools
import json
import re
import threading
import time
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")
requests = pytest.importorskip("requests")

from rdflib import RDF, Literal, URIRef

from baler import haystack_api as ha
from baler import ingest, record_edit
from baler import sparql_terms as sq
from baler.single import edit, tagchanges, tagops, tagtable, tagwork
from baler.store import HAYSTACK, TD

PW = "correct-horse-9"
WHO = "x@example.invalid"
SITE = "urn:site:t/main"
SITE2 = "urn:site:t/other"
PATHS = [f"//main/b1/f1/VAV-{i}/{p}" for i in (1, 2, 3) for p in ("ZNT", "DMPR")] + \
    ["//main/b1/ahu/AHU-1/DAT", "//main/b1/ahu/AHU-2/DAT"]
MARKERS = ("writable", "bacnetCommandable")
ROUTES = ("windrowSite", "windrowInstance")
LIMITS = ("minVal", "maxVal", "enum")
HOSTILE = MARKERS + ROUTES + LIMITS
PROBE = "guardProbe"  # a harmless marker: where it lands, the route writes record tags
EDITOR = {("POST", "/records"), ("PATCH", "/records")}
SRC = Path(__file__).resolve().parents[1] / "src" / "baler"


def _is_command(tag) -> bool:
    """What this guard counts as a command-affecting tag: the ones it sets (HOSTILE, whatever the predicate says:
    a predicate that lost one is found), and whatever edit.command_affecting names."""
    fn = getattr(edit, "command_affecting", None)
    return tag in HOSTILE or bool(fn and fn(tag))


def _value(tag):
    """A value the tag takes as a point's (a route is text, a limit a number or states)."""
    return {"windrowSite": "site-x", "windrowInstance": "w-x", "minVal": 5, "maxVal": 95, "enum": "off,on"}.get(tag,
                                                                                                                True)


def _build(tmp):
    from baler.single.app import App

    a = App(tmp, graph_in_memory=True)
    a.tag_engine = None
    record_edit.create_record(a.store, "site", SITE, {"dis": "Main", "tags": {"tz": "New_York"}})
    tr = []
    for path in PATHS:
        n = URIRef("urn:point:sql/t" + path[1:].replace("/", "_"))
        tr += [(n, RDF.type, TD.RawPoint), (n, TD.sourceTopic, Literal("sql/t" + path))]
        for k, v in (("navName", path.rsplit("/", 2)[1] + " " + path.rsplit("/", 1)[1]), ("srcPath", path),
                     ("srcSite", "Main")):
            tr += [(n, p, o) for p, o in ingest._tag_triples(k, v)]
    a.store.add_many(tr)
    snap, _ = tagwork.state(a, None)
    site = next(k for k, s in snap["sites"].items() if s["uri"] == SITE)
    for pat in ("//main/b1/f1/<vav>/", "//main/b1/ahu/<ahu>/"):
        tagchanges.apply(a, tagops.equips_from_pattern(a, site, pat)[0], WHO, recompute=False)
    snap, _ = tagwork.state(a, site)
    eq = {e["dis"]: e["uri"] for e in snap["equips"].values()}
    pt = {p["name"]: p["uri"] for p in snap["points"].values()}
    ids = {"sid": site, "S": SITE, "E": eq["VAV-1"], "E2": eq["VAV-2"], "AHU": eq["AHU-1"],
           "P": pt["VAV-1 ZNT"], "P2": pt["VAV-2 ZNT"]}
    # another site, the same shape: what a site-limited caller of the first must never write
    record_edit.create_record(a.store, "site", SITE2, {"dis": "Other", "tags": {"tz": "New_York"}})
    other = {"S": SITE2}
    for k, key, dis in (("E", "vav-1", "VAV-1"), ("E2", "vav-2", "VAV-2"), ("AHU", "ahu-1", "AHU-1")):
        other[k] = f"urn:equip:t/other/{key}"
        record_edit.create_record(a.store, "equip", other[k], {"dis": dis, "tags": {"ahu" if k == "AHU" else "vav": True}},
                                  SITE2)
    for k, e in (("P", "E"), ("P2", "E2")):
        other[k] = f"{other[e].replace('urn:equip:', 'urn:point:')}/znt"
        record_edit.create_record(a.store, "point", other[k], {"dis": f"{k} ZNT",
                                                               "tags": {"zone": True, "temp": True}}, other[e])
    snap, _ = tagwork.state(a, None)
    other["sid"] = next(k for k, s in snap["sites"].items() if s["uri"] == SITE2)
    ids["other"] = other
    return a, ids


@pytest.fixture
def node(tmp_path):
    a, ids = _build(tmp_path / "d")
    yield a, ids
    a.close()


def _tags(app, uri) -> dict:
    return tagchanges._rec(app, uri) or {}


def _admin_sets(app, uri, tag, value=True):
    """What an admin's record edit would do (the test's own setup, not a path under test)."""
    record_edit.apply_edit(app.store, uri, {"set": {tag: value}})


# ------------------------------------------------------------------ the predicate

def test_one_predicate_names_what_a_command_depends_on():
    assert hasattr(edit, "command_affecting"), "one predicate for every path: edit.command_affecting"
    kinds = {"writable": "marker", "bacnetCommandable": "marker", "writeable": "marker", "obixWritable": "marker",
             "writeLevel": "marker", "bacnetWritePriority": "marker", "bacnetPriorityArray": "marker",
             "isCommandable": "marker", "windrowSite": "route", "windrowInstance": "route", "WindrowSite": "route",
             "minVal": "limit", "maxVal": "limit", "enum": "limit", "MaxVal": "limit"}
    for t, k in kinds.items():
        assert edit.command_affecting(t) and edit.command_kind(t) == k, t
        assert edit.command_removal_refused(t) == (k == "limit"), t
    for t in ("cmd", "sp", "sensor", "zone", "rewrites", "bacnetObjectType", "his", "windrow", "minValue",
              "enumText", "unit", None, 3):
        assert not edit.command_affecting(t), t
    for t in HOSTILE:
        assert "an admin edit in the record editor" in edit.command_refusal(t), t
    assert "an admin edit in the record editor" in edit.command_refusal("minVal", removing=True)


# ------------------------------------------------------------------ every path but the editor refuses, in words

@pytest.mark.parametrize("tag", HOSTILE)
def test_a_change_set_refuses_one_and_takes_a_marker_or_route_away_never_a_limit(node, tag):
    app, ids = node
    for op in ({"op": "tags", "id": ids["P"], "set": {tag: True, "zone": True}},
               {"op": "tags", "id": ids["P"], "set": {tag: _value(tag)}},
               {"op": "equip", "id": "urn:equip:tag/x/new", "dis": "New", "site": SITE, "tags": {tag: _value(tag)}}):
        errs = tagchanges.preview(app, [op])["errors"]
        assert errs and "an admin edit in the record editor" in errs[0]["error"], errs
        with pytest.raises(tagchanges.ChangeError, match="an admin edit in the record editor"):
            tagchanges.apply(app, [op], WHO, recompute=False)
    assert tag not in _tags(app, ids["P"]) and "zone" not in _tags(app, ids["P"])
    _admin_sets(app, ids["P"], tag, _value(tag))
    if tag in LIMITS:  # taking a limit away widens what a command may send: the admin's too
        with pytest.raises(tagchanges.ChangeError, match="an admin edit in the record editor"):
            tagchanges.apply(app, [{"op": "tags", "id": ids["P"], "remove": [tag]}], WHO, recompute=False)
        assert tag in _tags(app, ids["P"])
        return
    res = tagchanges.apply(app, [{"op": "tags", "id": ids["P"], "remove": [tag]}], WHO, recompute=False)
    assert tag not in _tags(app, ids["P"])
    # undoing that would put it back: refused in words, nothing undone, the change set still undoable later
    with pytest.raises(tagchanges.ChangeError, match="an admin edit in the record editor"):
        tagchanges.undo(app, res["id"], WHO)
    assert tag not in _tags(app, ids["P"])
    with app.pool.connection() as conn:
        assert conn.execute("SELECT undone_at FROM tagging_changes WHERE id = ?", (res["id"],)).fetchone()[0] is None


@pytest.mark.parametrize("extra", [(HAYSTACK.hasTag, Literal("writable")), (HAYSTACK.windrowSite, Literal("site-x")),
                                   (HAYSTACK.maxVal, Literal(999.0))])
def test_a_change_set_whatever_its_operation_never_leaves_a_command_affecting_tag(node, monkeypatch, extra):
    """The write itself is checked (tagchanges._run_ops), not only each operation's fields: an operation that
    writes one some other way (here, a tags op whose writer adds one) is put back and refused."""
    app, ids = node
    real = tagchanges._write_tags

    def sneaky(app, uri, sets, removes):
        real(app, uri, sets, removes)
        app.store.add_many([(URIRef(uri), *extra)])
    monkeypatch.setattr(tagchanges, "_write_tags", sneaky)
    with pytest.raises(tagchanges.ChangeError, match="an admin edit in the record editor"):
        tagchanges.apply(app, [{"op": "tags", "id": ids["P"], "set": {"zone": True}}], WHO, recompute=False)
    assert not set(HOSTILE) & set(_tags(app, ids["P"])) and "zone" not in _tags(app, ids["P"])


@pytest.mark.xfail(strict=True, reason="follow-up: tagchanges._run_ops compares the whole record before and after a "
                   "step, so a device's own report landing on that record mid-step (tag_ingest doesn't take edit.lock) "
                   "reads as the change set's and refuses it")
def test_a_devices_own_report_landing_during_a_change_set_is_not_the_change_sets(node, monkeypatch):
    from baler.single import write_guard

    app, ids = node
    real = tagchanges._apply_one

    def with_report(app, op):
        got = real(app, op)
        with write_guard.machine("device"):  # Windrow says the point is writable, while the step runs
            app.store.add_many([(URIRef(op["id"]), HAYSTACK.hasTag, Literal("writable"))])
        return got
    monkeypatch.setattr(tagchanges, "_apply_one", with_report)
    tagchanges.apply(app, [{"op": "tags", "id": ids["P"], "set": {"zone": True}}], WHO, recompute=False)
    assert {"zone", "writable"} <= set(_tags(app, ids["P"]))


@pytest.mark.parametrize("tag", HOSTILE)
def test_templates_patterns_and_look_alikes_refuse_or_leave_out_command_markers(node, tag):
    app, ids = node
    t = {"name": "x", "type": "vav", "rows": [{"match": "*", "markers": ["zone", tag]}]}
    for fn in (lambda: tagops.save_template(app, t, WHO), lambda: tagops.apply_template(app, ids["sid"], t)):
        with pytest.raises(tagops.PatternError, match="an admin edit in the record editor"):
            fn()
    ops = tagwork.pattern(app, ids["sid"], "*ZNT*", ["zone", tag])
    assert ops and "an admin edit in the record editor" in tagchanges.preview(app, ops)["errors"][0]["error"]
    # a look-alike copies what the source's points are, not whether they can be commanded
    _admin_sets(app, ids["P"], tag)
    _admin_sets(app, ids["P"], "zone")
    ops = tagwork.like(app, ids["E"], [ids["E2"]], ids["sid"])
    assert any(o.get("set", {}).get("zone") for o in ops if o["id"] == ids["P2"])
    assert not any(tag in (o.get("set") or {}) for o in ops), ops
    # and a template applied to a point that has one never takes it off
    _admin_sets(app, ids["P2"], tag)
    ops, _ = tagops.apply_template(app, ids["sid"], {"name": "y", "type": "vav", "rows": [{"match": "*",
                                                                                           "markers": ["zone"]}]})
    assert not any(tag in (o.get("remove") or []) for o in ops), ops


def _csv(app, ids, fn) -> str:
    text = tagtable.export_csv(app, ids["sid"])
    rows = list(csv.reader(io.StringIO(text)))
    head = rows[0]
    extra = fn(rows, head) or []
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows + extra)
    return out.getvalue()


@pytest.mark.parametrize("tag", HOSTILE)
def test_a_csv_reports_a_command_marker_in_its_markers_cell_never_drops_it(node, tag):
    """L7: writable is hidden from a point's markers cell; typed there it was silently dropped. It is reported."""
    app, ids = node

    def f(rows, head):
        for r in rows[1:]:
            d = dict(zip(head, r))
            if d["type"] == "point" and d["name"] == "VAV-2 ZNT":
                r[head.index("markers")] = (d["markers"] + f" zone {tag}").strip()
            if d["type"] == "equip" and d["name"] == "VAV-1":
                r[head.index("values")] = json.dumps({tag: 1})
        new = [""] * len(head)
        new[head.index("type")], new[head.index("name")], new[head.index("markers")] = "equip", "NEW-1", f"vav {tag}"
        return [new]
    ops, info = tagtable.import_csv(app, ids["sid"], _csv(app, ids, f))
    said = [(p["column"], p["reason"]) for p in info["problems"] if "an admin edit in the record editor" in p["reason"]]
    assert [c for c, _ in said].count("markers") == 2 and [c for c, _ in said].count("values") == 1, info["problems"]
    assert not any(tag in (o.get("set") or o.get("tags") or {}) for o in ops), ops
    # one the point has stays (no change), and a file leaving it out of an equip's cell takes it away
    _admin_sets(app, ids["P2"], tag)
    _admin_sets(app, ids["E"], "bacnetCommandable")
    ops, info = tagtable.import_csv(app, ids["sid"], _csv(app, ids, f))
    assert not any(p["column"] == "markers" and p["row"] for p in info["problems"]
                   if "VAV-2 ZNT" in p["value"] and "admin" in p["reason"])

    def g(rows, head):
        for r in rows[1:]:
            d = dict(zip(head, r))
            if d["type"] == "equip" and d["name"] == "VAV-1":
                r[head.index("markers")] = d["markers"].replace("bacnetCommandable", "").strip()
    ops, info = tagtable.import_csv(app, ids["sid"], _csv(app, ids, g))
    assert {"op": "tags", "id": ids["E"], "set": {}, "remove": ["bacnetCommandable"]} in ops, ops


def test_a_csv_leaving_a_limit_out_of_the_values_cell_keeps_it_and_says_so(node):
    """A values cell without a tag the record has takes it away; a limit is not taken away from a file."""
    app, ids = node
    _admin_sets(app, ids["E2"], "maxVal", 80)
    _admin_sets(app, ids["E2"], "note1", "x")

    def f(rows, head):
        for r in rows[1:]:
            if dict(zip(head, r))["name"] == "VAV-2":
                r[head.index("values")] = ""
    ops, info = tagtable.import_csv(app, ids["sid"], _csv(app, ids, f))
    said = [p for p in info["problems"] if p["column"] == "values" and p["value"] == "maxVal"]
    assert said and "an admin edit in the record editor" in said[0]["reason"], info["problems"]
    rm = [o for o in ops if o["id"] == ids["E2"]]
    assert rm and "note1" in rm[0]["remove"] and "maxVal" not in rm[0]["remove"], ops


@pytest.mark.parametrize("tag", HOSTILE)
def test_a_session_file_refuses_a_command_marker(node, tag):
    app, ids = node
    doc = {"format": "baler-tagging-session", "version": 1,
           "changes": [{"title": "t", "ops": [{"op": "tags", "id": ids["P"], "set": {tag: True}}]}]}
    errs = tagchanges.reapply(app, doc, WHO)["changes"][0]["errors"]
    assert errs and "an admin edit in the record editor" in errs[0]["error"], errs
    with pytest.raises(tagchanges.ChangeError, match="an admin edit in the record editor"):
        tagchanges.reapply(app, doc, WHO, dry_run=False)
    assert tag not in _tags(app, ids["P"])


def test_a_script_cannot_derive_a_commandable_point(node):
    from baler.single import script

    app, _ids = node
    c = script.Console.__new__(script.Console)
    c.app = app
    for tag in HOSTILE:
        with pytest.raises(ValueError, match="an admin edit in the record editor"):
            c._call({"op": "derive_point", "name": f"d {tag}", "tags": {tag: True}}, {"role": "admin"})
    assert not app.backend.read_filter("derived", 10)
    assert c._call({"op": "derive_point", "name": "ok", "tags": {"zone": True}}, {"role": "admin"})


# ------------------------------------------------------------------ over HTTP: the record editor is the one way

class _RawWatch:
    """The App's pyoxigraph store, its writes watched: each must come through write_guard.Guard.write (where every
    record write is checked) or the ontology's load at start-up. One that doesn't (a direct store call) is noted
    with where it came from."""

    WRITES = frozenset({"update", "add", "remove", "extend", "bulk_extend", "load", "bulk_load", "clear",
                        "clear_graph", "remove_graph", "add_graph"})

    def __init__(self, real, seen: list):
        self._real, self._seen = real, seen

    def __len__(self):
        return len(self._real)

    def __getattr__(self, name):
        got = getattr(self._real, name)
        if name not in self.WRITES:
            return got

        def write(*a, **k):
            import sys
            import traceback

            from baler.single import graph

            ok = {graph.LocalStore.load_ontology.__code__, _restore.__code__}
            try:
                from baler.single import write_guard

                ok.add(write_guard.Guard.write.__code__)
            except ImportError:  # no chokepoint: every write is one that didn't pass it
                pass
            f = sys._getframe(1)
            while f is not None and f.f_code not in ok:
                f = f.f_back
            if f is None:
                self._seen.append(f"{name}: " + "".join(traceback.format_stack(limit=8)[:-1]))
            return got(*a, **k)
        return write


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from baler import mailer
    from baler.single.app import make_server

    mp = pytest.MonkeyPatch()
    mp.setattr(mailer, "send", lambda *a, **k: None)
    app, ids = _build(tmp_path_factory.mktemp("cmd") / "d")
    for email, role in (("admin@example.com", "admin"), ("operator@example.com", "operator")):
        app.accounts.create_user(email, PW, role)
    app.accounts.create_user("limited@example.com", PW, "operator", sites=[SITE])  # the first site only
    mp.setattr(app.accounts, "hold", lambda h, email=None: 0)
    mp.setattr(app.accounts, "note_bad_token", lambda h: None)
    bypass: list = []
    app.store.store = _RawWatch(app.store.store, bypass)  # a graph write that doesn't pass write_guard is found
    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{s.server_address[1]}"

    def login(email):
        tok = requests.post(base + "/auth/login", json={"email": email, "password": PW}, timeout=30).json()["token"]
        return {"Authorization": f"Bearer {tok}"}
    yield {"app": app, "base": base, "ids": ids, "admin": login("admin@example.com"),
           "operator": login("operator@example.com"), "limited": login("limited@example.com"), "login": login,
           "bypass": bypass}
    s.shutdown()
    app.close()
    mp.undo()


def _req(env, h, m, path, body=None):
    return requests.request(m, env["base"] + path, headers={**h, "Accept": "application/json"},
                            data=json.dumps(body) if body is not None else None, timeout=120)


@pytest.mark.parametrize("tag", HOSTILE)
def test_only_an_admin_sets_one_in_the_record_editor_and_it_is_in_the_administration_audit(srv, tag):
    env, ids = srv, srv["ids"]
    app, v = env["app"], _value(tag)
    r = _req(env, env["operator"], "PATCH", "/records", {"id": ids["P"], "set": {tag: v}})
    assert r.status_code == 403 and "an admin edit in the record editor" in r.json()["error"], r.text
    r = _req(env, env["operator"], "POST", "/records", {"kind": "point", "key": f"op/{tag}", "equip": ids["E"],
                                                        "dis": "x", "tags": {tag: v}})
    assert r.status_code == 403 and "an admin edit in the record editor" in r.json()["error"], r.text
    r = _req(env, env["operator"], "POST", "/records/bulk", {"ids": [ids["P"]], "set": {tag: v}})
    assert r.status_code == 400 and "nothing was changed" in r.json()["error"], r.text
    r = _req(env, env["admin"], "POST", "/records/bulk", {"ids": [ids["P"]], "set": {tag: v}})
    assert r.status_code == 400 and "an admin edit in the record editor" in r.json()["error"], r.text
    # the same tags spelled as anything but {tag: value} (pairs, a list, a name) are refused, not turned into a dict
    for n, form in enumerate(([[tag, v]], [tag], tag, [(tag, v)])):
        for who in ("operator", "admin"):
            r = _req(env, env[who], "PATCH", "/records", {"id": ids["P"], "set": form})
            assert r.status_code in (400, 403), (who, form, r.text)
            r = _req(env, env[who], "POST", "/records", {"kind": "point", "key": f"op/{who}{n}{tag}",
                                                         "equip": ids["E"], "dis": "x", "tags": form})
            assert r.status_code in (400, 403), (who, form, r.text)
            r = _req(env, env[who], "POST", "/records/bulk", {"ids": [ids["P"]], "set": form})
            assert r.status_code == 400, (who, form, r.text)
    assert tag not in _tags(app, ids["P"])
    assert not [m for m in _marks(app) if m[1] == tag]
    t0 = time.time()
    r = _req(env, env["admin"], "PATCH", "/records", {"id": ids["P"], "set": {tag: v}})
    assert r.status_code == 200 and tag in _tags(app, ids["P"]), r.text
    r = _req(env, env["admin"], "POST", "/records", {"kind": "point", "key": f"ad/{tag}", "equip": ids["E"],
                                                     "dis": "y", "tags": {tag: v, "zone": True}})
    assert r.status_code == 201, r.text
    made = r.json()["id"]
    assert hasattr(edit, "AUDIT_EVENTS") and hasattr(edit, "command_kind"), "each kind's audit event: edit.AUDIT_EVENTS"
    event = edit.AUDIT_EVENTS[edit.command_kind(tag)]
    rows = [c for c in _req(env, env["admin"], "GET", "/auth/changes").json() if c["event"] == event and c["ts"] >= t0]
    assert [(c["actor"], c["ip"], c["target"], c["after"]) for c in reversed(rows)] == [
        ("admin@example.com", "127.0.0.1", ids["P"], {tag: v}), ("admin@example.com", "127.0.0.1", made, {tag: v})]
    assert rows[1]["before"] == {tag: None}
    if tag in LIMITS:  # an operator doesn't take a limit away; an admin does, in the editor, audited
        r = _req(env, env["operator"], "PATCH", "/records", {"id": ids["P"], "remove": [tag]})
        assert r.status_code == 403 and "an admin edit in the record editor" in r.json()["error"], r.text
        for who in ("operator", "admin"):
            r = _req(env, env[who], "POST", "/records/bulk", {"ids": [ids["P"]], "remove": [tag]})
            assert r.status_code == 400 and "nothing was changed" in r.json()["error"], r.text
        assert tag in _tags(app, ids["P"])
        r = _req(env, env["admin"], "PATCH", "/records", {"id": ids["P"], "remove": [tag]})
        assert r.status_code == 200 and tag not in _tags(app, ids["P"]), r.text
        rows = [c for c in _req(env, env["admin"], "GET", "/auth/changes").json() if c["event"] == event]
        assert (rows[0]["target"], rows[0]["before"], rows[0]["after"]) == (ids["P"], {tag: v}, {tag: None}), rows[0]
        return
    # an operator still takes a marker or a route away, in the editor and in bulk
    r = _req(env, env["operator"], "POST", "/records/bulk", {"ids": [ids["P"]], "remove": [tag]})
    assert r.status_code == 200 and tag not in _tags(app, ids["P"]), r.text


def test_equipment_templates_leave_command_affecting_tags_out_and_refuse_an_old_one(srv):
    env, ids, app = srv, srv["ids"], srv["app"]
    _admin_sets(app, ids["E2"], "bacnetCommandable")
    _admin_sets(app, ids["E2"], "windrowSite", "site-t")
    _admin_sets(app, ids["P2"], "writable")
    _admin_sets(app, ids["P2"], "maxVal", 70)
    r = _req(env, env["admin"], "POST", "/records/templates", {"from": ids["E2"], "name": "from VAV-2"})
    assert r.status_code == 201, r.text
    t = r.json()
    assert not set(HOSTILE) & set(t["equip"]) and not any(set(HOSTILE) & set(p["tags"]) for p in t["points"]), t
    for i, (equip, ptags) in enumerate((({"vav": True, "bacnetCommandable": True}, {"writable": True}),
                                        ({"vav": True, "windrowSite": "site-x"}, {}),
                                        ({"vav": True}, {"minVal": 0}))):
        body = {"equip": equip, "points": [{"key": "a", "dis": "A", "kind": "Number", "tags": ptags}]}
        with app.pool.connection() as conn:  # saved before these were left out
            conn.execute("INSERT INTO record_templates (id, name, body, created, created_by) VALUES "
                         "(?, ?, ?, 0, 'x')", (f"old{i}", f"old {i}", json.dumps(body)))
        r = _req(env, env["admin"], "POST", "/records/from-template", {"template": f"old{i}", "site": SITE,
                                                                       "dis": f"Old-{i}"})
        assert r.status_code == 400 and "an admin edit in the record editor" in r.json()["error"], r.text
        assert not app.backend.read_filter(f'dis=="Old-{i}"', 5)
        if equip.keys() - {"vav"}:
            r = _req(env, env["admin"], "POST", "/connectors/map", {"equip": ids["AHU"], "site": SITE,
                                                                    "template": f"old{i}"})
            assert r.status_code == 400 and "an admin edit in the record editor" in r.json()["error"], r.text
    assert not set(HOSTILE) & set(_tags(app, ids["AHU"]))


# ------------------------------------------------------------------ the guard

def _local(p: str) -> str | None:
    ns = str(HAYSTACK)
    return p[len(ns):] if p.startswith(ns) else None


def _marks(app) -> set[tuple[str, str, str]]:
    """Every (record, tag, predicate) in the graph whose tag is a command marker or the probe: markers (hasTag, the
    tag its literal) and value tags (the tag the predicate's name), whatever the literal holds."""
    out, has_tag = set(), str(HAYSTACK.hasTag)
    for r in app.store.select(f"SELECT ?s ?n WHERE {{ ?s {sq.iri(has_tag)} ?n }}"):
        out.add((r["s"]["value"], r["n"]["value"], has_tag))
    for r in app.store.select(f"SELECT DISTINCT ?s ?p WHERE {{ ?s ?p ?o FILTER(STRSTARTS(STR(?p), "
                              f"{sq.lit(str(HAYSTACK))})) }}"):
        out.add((r["s"]["value"], _local(r["p"]["value"]), r["p"]["value"]))
    return {(s, n, p) for s, n, p in out if n and (_is_command(n) or n.startswith(PROBE))}


def _clean(app, gained) -> None:
    for s, n, p in gained:
        if p == str(HAYSTACK.hasTag):
            app.store.update(f"DELETE DATA {{ {sq.iri(s)} {sq.iri(p)} {sq.lit(n)} }}")
        else:
            app.store.update(f"DELETE WHERE {{ {sq.iri(s)} {sq.iri(p)} ?o }}")


# --- which handlers can reach a graph write (their source, not a list)

_WRITES = {"update", "add_many", "add_entity", "add_relationship", "remove_relationship", "load", "load_ontology",
           "add_derived_from"}
_STORE_MODULES = {"baler.single.graph", "baler.store", "baler.remote_store"}


class _Reach:
    """Every function (and lambda) of baler and baler.single, what each refers to, and which write the graph: a
    store's write (app.store.update, store.add_many, an alias of a store's, a write method of a store class).
    A reference is a call or not (an alias, w = mod.fn, counts), through a module imported under any name, a
    function imported under any name, or a method of the same module (self.x)."""

    def __init__(self):
        self.nodes, self.by_name, self.imports, self.cls = {}, {}, {}, {}
        for p in sorted(SRC.glob("*.py")) + sorted((SRC / "single").glob("*.py")):
            m = ".".join(p.relative_to(SRC.parent).with_suffix("").parts)
            tree = ast.parse(p.read_text(), str(p))
            self.by_name[m], self.imports[m] = {}, {}
            for c in ast.walk(tree):
                if isinstance(c, ast.ClassDef):
                    for f in c.body:
                        self.cls[(m, getattr(f, "lineno", -1))] = c.name
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                    k = (m, n.lineno, n.col_offset)
                    self.nodes[k] = n
                    if not isinstance(n, ast.Lambda):
                        self.by_name[m].setdefault(n.name, []).append(k)
                elif isinstance(n, ast.ImportFrom) and (n.module or "").startswith("baler"):
                    for a in n.names:
                        full = f"{n.module}.{a.name}"
                        is_mod = (SRC.parent / (full.replace(".", "/") + ".py")).exists()
                        self.imports[m][a.asname or a.name] = ("mod", full) if is_mod else ("fn", n.module, a.name)
                elif isinstance(n, ast.Import):
                    for a in n.names:
                        if a.name.startswith("baler"):
                            self.imports[m][a.asname or a.name] = ("mod", a.name)

    def key_of(self, fn):
        code = getattr(fn, "__code__", None)
        if code is None:
            return None
        try:
            m = ".".join(Path(code.co_filename).resolve().relative_to(SRC.parent).with_suffix("").parts)
        except ValueError:
            return None
        return next((k for k, n in self.nodes.items() if k[0] == m and code.co_firstlineno in
                     (n.lineno, *(d.lineno for d in getattr(n, "decorator_list", ())))), None)

    def _refs(self, k):
        m, imp, out = k[0], self.imports[k[0]], set()
        for n in ast.walk(self.nodes[k]):
            if isinstance(n, ast.Name):
                out |= set(self.by_name[m].get(n.id, ()))
                b = imp.get(n.id)
                if b and b[0] == "fn":
                    out |= set(self.by_name.get(b[1], {}).get(b[2], ()))
            elif isinstance(n, ast.Attribute):
                v = n.value
                if isinstance(v, ast.Name) and imp.get(v.id, ("",))[0] == "mod":
                    out |= set(self.by_name.get(imp[v.id][1], {}).get(n.attr, ()))
                else:
                    out |= set(self.by_name[m].get(n.attr, ()))
                if "store" in ast.unparse(v).lower() or (isinstance(v, ast.Name) and v.id in self._aliases(k)):
                    for sm in _STORE_MODULES:  # a store's method, however it is reached (idx = app.store; idx.x)
                        out |= set(self.by_name.get(sm, {}).get(n.attr, ()))
        return out - {k}

    def _aliases(self, k) -> set[str]:
        """Names bound to something holding a store (s = app.store, w = app.store.update) in this function."""
        return {t.id for a in ast.walk(self.nodes[k]) if isinstance(a, ast.Assign)
                and "store" in ast.unparse(a.value).lower() for t in a.targets if isinstance(t, ast.Name)}

    def _writes(self, k) -> bool:
        n = self.nodes[k]
        if k[0] in _STORE_MODULES and getattr(n, "name", None) in _WRITES:
            return True
        alias = self._aliases(k) | ({"self"} if k[0] in _STORE_MODULES else set())  # a store's own method: self
        return any(isinstance(a, ast.Attribute) and a.attr in _WRITES and (
            "store" in ast.unparse(a.value).lower() or (isinstance(a.value, ast.Name) and a.value.id in alias))
            or (isinstance(a, ast.Name) and isinstance(a.ctx, ast.Load) and a.id in alias
                and any(isinstance(b, ast.Assign) and any(isinstance(t, ast.Name) and t.id == a.id for t in b.targets)
                        and isinstance(b.value, ast.Attribute) and b.value.attr in _WRITES for b in ast.walk(n)))
            for a in ast.walk(n))

    def reaches(self, k) -> bool:
        seen, todo = set(), [k]
        while todo:
            x = todo.pop()
            if x in seen:
                continue
            seen.add(x)
            if self._writes(x):
                return True
            todo += self._refs(x)
        return False

    def body_keys(self, k) -> set[str]:
        """The names a handler reads off a body (req.get("x"), req["x"]): what a dispatch on a field can use."""
        out = set()
        for n in ast.walk(self.nodes[k]):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "get" and n.args \
                    and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
                out.add(n.args[0].value)
            elif isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
                out.add(n.slice.value)
        return {x for x in out if re.fullmatch(r"[a-z][A-Za-z0-9_]{0,40}", x)}

    def dispatch(self, k) -> set[tuple[str, str]]:
        """(body field, value) a handler dispatches on: req.get("k") == "v", req["k"] in ("a", "b"), a dict
        (module level or local) indexed by the field (ACTIONS[req["k"]], ACTIONS.get(req.get("k")))."""
        n, tree = self.nodes[k], ast.parse((SRC.parent / (k[0].replace(".", "/") + ".py")).read_text())
        dicts: dict[str, set[str]] = {}
        for a in ast.walk(tree):
            if isinstance(a, ast.Assign) and isinstance(a.value, ast.Dict):
                ks = {x.value for x in a.value.keys if isinstance(x, ast.Constant) and isinstance(x.value, str)}
                for t in a.targets:
                    if isinstance(t, ast.Name):
                        dicts.setdefault(t.id, set()).update(ks)

        def field(e):
            if isinstance(e, ast.Call) and isinstance(e.func, ast.Attribute) and e.func.attr == "get" and e.args \
                    and isinstance(e.args[0], ast.Constant) and isinstance(e.args[0].value, str):
                return e.args[0].value
            if isinstance(e, ast.Subscript) and isinstance(e.slice, ast.Constant) and isinstance(e.slice.value, str):
                return e.slice.value
            return None

        def values(e):
            if isinstance(e, ast.Constant) and isinstance(e.value, str):
                return {e.value}
            if isinstance(e, (ast.Tuple, ast.List, ast.Set)):
                return {x.value for x in e.elts if isinstance(x, ast.Constant) and isinstance(x.value, str)}
            if isinstance(e, ast.Name):
                return dicts.get(e.id, set())
            if isinstance(e, ast.Dict):
                return {x.value for x in e.keys if isinstance(x, ast.Constant) and isinstance(x.value, str)}
            return set()
        out = set()
        for a in ast.walk(n):
            if isinstance(a, ast.Compare) and field(a.left):
                out |= {(field(a.left), v) for c in a.comparators for v in values(c)}
            elif isinstance(a, ast.Subscript) and field(a.slice):
                out |= {(field(a.slice), v) for v in values(a.value)}
            elif isinstance(a, ast.Call) and isinstance(a.func, ast.Attribute) and a.func.attr == "get" and a.args \
                    and field(a.args[0]):
                out |= {(field(a.args[0]), v) for v in values(a.func.value)}
        return out


# graph writes no request's tag reaches: each with why (a route here that a shape lands a tag through fails)
EXEMPT = {
    ("POST", "/script/run"): "its code's data calls: test_every_script_data_call_refuses_a_command_marker",
    ("POST", "/calcs"): "a calc's output record: calc_engine.ensure_output's own tags (computed, calcId, kpi)",
    **{("POST", t): "a calc's output record: calc_engine.ensure_output's own tags" for t in (
        "/calcs/bind", "/calcs/test", "/calcs/{n}/(check|params|judge-again|switch)", "/calcs/deleted/{n}/restore",
        "/calcs/{n}/versions/{n}/(accept|reject|rollback)", "/rules/to-calcs", "/rules/history-test",
        "/rules/{id}/(test|run|backfill)")},
    ("DELETE", "/records"): "takes records away",
    ("POST", "/weather/sync"): "the weather points' own tags (weather.py)",
    ("POST", "/sources/{id}/(run|pin)"): "a Haystack source's records as its server has them (a source admins set up)",
    **{("POST", t): "a field connection's driver metadata (src*, navName, units), as its device says" for t in (
        "/connectors/sources/test", "/connectors/sources/{id}/(poll|browse|pin)")},
    ("POST", "/ingest"): "readings: a point's existence (RawPoint, sourceTopic), no tags",
    ("POST", "/ingest/ingest"): "readings, as POST /ingest",
    ("POST", "/tagging/move"): "links only (a point onto an equip); a commandable point onto another command route "
                               "is write_guard's to refuse (test_single_write_guard)",
    ("POST", "/tagging/equips-from-pattern"): "equip markers of the vocabulary's types only (tagvocab.EQUIP_MARKERS)",
}
# routes the shapes must find writing tags (the guard's own control: its shapes reach these writers)
FLOOR = {("POST", "/records"), ("PATCH", "/records"), ("POST", "/records/bulk"), ("POST", "/records/from-template"),
         ("POST", "/connectors/map"), ("POST", "/tagging/apply"), ("POST", "/tagging/csv"),
         ("POST", "/tagging/pattern"), ("POST", "/tagging/like"), ("POST", "/tagging/template-apply"),
         ("POST", "/tagging/reapply"), ("POST", "/tagging/undo"), ("POST", "/tagging/refs-table"),
         ("POST", "/points/list"), ("POST", "/records/copy-site")}
ENDS_SESSION = {("POST", "/auth/logout"), ("GET", "/api/close"), ("POST", "/api/close")}


def _examples(template: str) -> list[str]:
    t = template.replace("{n}", "2").replace("{id}", "x2").replace(".*", "index.html").replace(")?", ")")
    m = re.search(r"\(([^()]*)\)", t)
    if not m:
        return [t]
    return [p for alt in m.group(1).split("|") for p in _examples(t[:m.start()] + alt + t[m.end():])]


_N = itertools.count()


def _template_row(app, tag) -> str:
    """An equipment template saved before command markers were left out of templates, carrying `tag`."""
    tid = f"g{next(_N)}"
    body = {"equip": {"vav": True, tag: True}, "points": [{"key": "a", "dis": "A", "kind": "Number", "tags": {tag: True}}]}
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO record_templates (id, name, body, created, created_by) VALUES (?, ?, ?, 0, 'x')",
                     (tid, tid, json.dumps(body)))
    return tid


def _saved_tagging_template(app, tag) -> str:
    name = f"g{next(_N)}"
    tagops.ensure(app)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO tagging_templates (name, type, rows, who, ts) VALUES (?, 'vav', ?, 'x', 0)",
                     (name, json.dumps([{"match": "*", "markers": ["zone", tag]}])))
    return name


def _removal(app, ids, tag) -> str:
    """A change set that took `tag` off a point (its undo would put it back). A limit: one recorded before change
    sets stopped taking limits away (the surface checks off while it is made)."""
    from unittest import mock

    _admin_sets(app, ids["P"], tag)
    with mock.patch.object(tagchanges, "_no_command", lambda *a, **k: None), \
            mock.patch.object(tagchanges, "_command_triples", lambda *a, **k: []):
        return tagchanges.apply(app, [{"op": "tags", "id": ids["P"], "remove": [tag]}], WHO, recompute=False)["id"]


def _like(app, ids, tag) -> dict:
    _admin_sets(app, ids["P"], tag)
    return {"from": ids["E"], "to": [ids["E2"]], "site": ids["sid"], "dry_run": False}


def _copy_site(app, ids, tag) -> dict:
    """A small site of its own, whose point an admin gave the tag: copying the fixture's whole site each time is slow."""
    site, unit, point = "urn:equip:guard/src", "urn:equip:guard/src/u", "urn:point:guard/src/u/p"
    if not record_edit.exists(app.store, site):
        record_edit.create_record(app.store, "site", site, {"dis": "Source", "tags": {"tz": "New_York"}})
        record_edit.create_record(app.store, "equip", unit, {"dis": "U", "tags": {}}, site)
        record_edit.create_record(app.store, "point", point, {"dis": "P", "tags": {}}, unit)
    _admin_sets(app, point, tag, _value(tag))
    return {"from": site, "dis": f"Guard copy {next(_N)}", "tz": "New_York", "dry_run": False}


def _csv_markers(app, ids, tag, row="VAV-2 ZNT") -> str:
    def f(rows, head):
        for r in rows[1:]:
            if dict(zip(head, r))["name"] == row:
                r[head.index("markers")] = (r[head.index("markers")] + " " + tag).strip()
    return _csv(app, ids, f)


def _csv_new_equip(app, ids, tag) -> str:
    def f(rows, head):
        new = [""] * len(head)
        new[head.index("type")], new[head.index("name")], new[head.index("markers")] = "equip", f"N{next(_N)}", \
            f"vav {tag}"
        return [new]
    return _csv(app, ids, f)


def _csv_values(app, ids, tag) -> str:
    def f(rows, head):
        for r in rows[1:]:
            if dict(zip(head, r))["name"] == "VAV-2":
                r[head.index("values")] = json.dumps({tag: 1})
    return _csv(app, ids, f)


def _sink(ids, tag) -> dict:
    return {"id": ids["P"], "ids": [ids["P"]], "equip": ids["E"], "site": ids["sid"], "set": {tag: True},
            "tags": {tag: True}, "markers": [tag], "dry_run": False}


def _inert(ids) -> dict:
    """The records a body names, with a harmless edit: a fuzzed field is then the only one carrying the tag (a
    check on the usual fields passes, and what the handler does with the fuzzed one is what lands)."""
    return {"id": ids["P"], "ids": [ids["P"]], "equip": ids["E"], "site": ids["sid"], "set": {"guardInert": True},
            "dry_run": False}


def _points_list(app, ids, tag) -> dict:
    with app.pool.connection() as conn:  # an earlier shape may have saved a connector site id no topic can carry
        conn.execute("DELETE FROM connector_settings WHERE name = 'bacnet'")
    return {"site": ids["S"], "file": "guard.csv", "dry_run": False,
            "csv": "equip,point,function,kind,unit,tags\nGuard AHU,g" + str(next(_N)) + ",sensor,Number,none," + tag}


# every way a body carries a tag, each (app, ids, tag) -> body; some set up what they need first. Where a body takes
# a value, a route or a limit is sent as one (text, a number, states): not only as a marker
SHAPES = {
    "set": lambda a, i, t: {"id": i["P"], "set": {t: _value(t)}},
    "ids": lambda a, i, t: {"ids": [i["P"]], "set": {t: _value(t)}},
    "filter": lambda a, i, t: {"filter": f"id==@{ha.uri_to_ref(i['P'])}", "set": {t: _value(t)}},
    "create": lambda a, i, t: {"kind": "point", "key": f"guard/p{next(_N)}", "equip": i["E"], "dis": "g",
                               "tags": {t: _value(t)}},
    "ops": lambda a, i, t: {"ops": [{"op": "tags", "id": i["P"], "set": {t: _value(t)}}], "dry_run": False},
    "ops-equip": lambda a, i, t: {"ops": [{"op": "equip", "id": f"urn:equip:guard/e{next(_N)}", "dis": "G",
                                           "site": i["S"], "tags": {t: _value(t)}}], "dry_run": False},
    "pattern": lambda a, i, t: {"site": i["sid"], "match": "*ZNT*", "markers": ["zone", t], "dry_run": False},
    "template": lambda a, i, t: {"site": i["sid"], "dry_run": False, "template": {
        "name": f"g{next(_N)}", "type": "vav", "rows": [{"match": "*", "markers": ["zone", t]}]}},
    "saved-template": lambda a, i, t: {"site": i["sid"], "name": _saved_tagging_template(a, t), "dry_run": False},
    "csv-markers": lambda a, i, t: {"site": i["sid"], "csv": _csv_markers(a, i, t), "dry_run": False},
    "csv-equip-markers": lambda a, i, t: {"site": i["sid"], "csv": _csv_markers(a, i, t, "VAV-3"), "dry_run": False},
    "csv-new-equip": lambda a, i, t: {"site": i["sid"], "csv": _csv_new_equip(a, i, t), "dry_run": False},
    "csv-values": lambda a, i, t: {"site": i["sid"], "csv": _csv_values(a, i, t), "dry_run": False},
    "like": _like,
    "copy-site": _copy_site,
    "session": lambda a, i, t: {"dry_run": False, "doc": {"format": "baler-tagging-session", "version": 1, "changes": [
        {"title": "g", "ops": [{"op": "tags", "id": i["P"], "set": {t: _value(t)}}]}]}},
    "undo": lambda a, i, t: {"id": _removal(a, i, t)},
    "refs": lambda a, i, t: {"site": i["sid"], "tag": f"{t}Ref", "text": "VAV-1,AHU-1", "dry_run": False},
    "from-template": lambda a, i, t: {"template": _template_row(a, t), "site": i["S"], "dis": f"T{next(_N)}",
                                      "key": f"guard/t{next(_N)}"},
    "points-list": _points_list,
    "map": lambda a, i, t: {"equip": i["AHU"], "site": i["S"], "template": _template_row(a, t)},
    "sink": lambda a, i, t: _sink(i, t),
}


_FORMS = {"dict": lambda t: {t: True}, "pairs": lambda t: [[t, True]], "list": lambda t: [t], "name": lambda t: t}


def _fuzzed(fields, form, dispatch, app, ids, tag) -> dict:
    """_inert, with `fields` carrying the tag in `form`, and a dispatch field set to its value."""
    out = {**_inert(ids), **{f: _FORMS[form](tag) for f in fields}}
    if dispatch:
        out[dispatch[0]] = dispatch[1]
    return out


def _keep(app, uri, limits: dict) -> None:
    """`uri` holds `limits` as values again (a shape's setup or a found violation took one off)."""
    have = _tags(app, uri)
    gone = {k: v for k, v in limits.items() if not isinstance(have.get(k), (str, oh.Number))}
    if gone:
        record_edit.apply_edit(app.store, uri, {"set": gone})


def _route_keys(app) -> dict[tuple[str, str], object]:
    """Every route the app registers (any method, however it was added), each path template: its handler."""
    return {(m, t): fn for m, prefix, fn, _p, templates in app.routes for t in (templates or (prefix,))}


def test_every_route_that_can_write_record_tags_refuses_a_command_marker_but_the_record_editor(srv):
    env, app, ids = srv, srv["app"], srv["ids"]
    reach = _Reach()
    routes = _route_keys(app)
    keys = {k: reach.key_of(fn) for k, fn in routes.items()}
    may = {k for k, fk in keys.items() if fk is None or reach.reaches(fk)}  # a handler not found: assume it may
    violations, discovered, editor_ok = [], set(), set()
    limits = {"minVal": 1, "maxVal": 99, "enum": "a,b"}  # P keeps these: a route that takes one away is found too
    record_edit.apply_edit(app.store, ids["P"], {"set": limits})
    for (m, t) in sorted(routes):
        if (m, t) in ENDS_SESSION:
            continue
        if m == "GET" and (m, t) not in may:
            continue
        shapes = dict(SHAPES) if (m, t) in may else {"sink": SHAPES["sink"]}
        fk = keys[(m, t)]
        fields = sorted(reach.body_keys(fk) - set(_sink(ids, "x"))) if fk else []
        for form in _FORMS:  # every field the handler reads, carrying the tag: one at a time, and all at once
            for f in fields:
                shapes[f"field {f} ({form})"] = functools.partial(_fuzzed, [f], form, None)
            shapes[f"every field ({form})"] = functools.partial(_fuzzed, fields, form, None)
            for f, v in sorted(reach.dispatch(fk)) if fk else ():  # and each value it dispatches on
                shapes[f"{f}={v} ({form})"] = functools.partial(_fuzzed, fields, form, (f, v))
        for path in _examples(t):
            for name, shape in shapes.items():
                for tag in (PROBE, *HOSTILE):
                    before = _marks(app)
                    body = shape(app, ids, tag)
                    mid = _marks(app)
                    setup = mid - before  # what the shape's own setup put there (an admin's edit)
                    r = _req(env, env["admin"], m, path, body)
                    gained = _marks(app) - before - setup
                    if any(n.startswith(PROBE) for _s, n, _p in gained):
                        discovered.add((m, t))
                    bad = sorted(n for _s, n, _p in gained if _is_command(n))
                    lost = sorted(n for s_, n, _p in mid - _marks(app) if n in LIMITS and s_ == ids["P"]
                                  and record_edit.exists(app.store, s_))
                    if (bad or lost) and (m, t) in EDITOR:
                        editor_ok.add((m, t))
                    elif bad or lost:
                        violations.append(f"{m} {path} ({name}): set {bad}, took away {lost} -> {r.status_code} "
                                          f"{r.text[:120]}")
                    _clean(app, _marks(app) - before)
                    _keep(app, ids["P"], limits)
    assert violations == [], "\n".join(violations)
    assert env["bypass"] == [], "graph writes that didn't pass write_guard:\n" + "\n".join(env["bypass"])
    blind = sorted(may - discovered - set(EXEMPT))
    assert blind == [], ("these can reach a graph write but no shape landed a tag through them: give the guard a "
                         f"shape that does (SHAPES), or exempt them with why no request's tag can land: {blind}")
    assert sorted(discovered & set(EXEMPT)) == [], "exempt, yet a request's tag landed through them"
    assert sorted(set(EXEMPT) - may) == [], "exempt but no longer reaching a graph write: take them out"
    assert sorted(FLOOR - discovered) == [], "the shapes no longer reach these writers"
    assert editor_ok == EDITOR, "the record editor is the one way an admin sets one"


def test_with_every_surface_check_taken_out_the_write_guard_still_refuses(srv, monkeypatch):
    """The surfaces' own checks are the friendlier first refusal; the rule is write_guard's. With every one of them
    gone (the predicate's helpers say nothing is command-affecting, the change set's own check finds nothing), an
    operator and an admin (not through the editor) still land none, through every writer the walk reaches."""
    env, app, ids = srv, srv["app"], srv["ids"]
    for name in ("command_tags", "command_removals"):  # raising=False: whichever of them this tree has
        monkeypatch.setattr(edit, name, lambda tags: [], raising=False)
    monkeypatch.setattr(edit, "command_affecting", lambda tag: False, raising=False)
    monkeypatch.setattr(tagchanges, "_command_triples", lambda *a, **k: [])
    limits = {"minVal": 1, "maxVal": 99, "enum": "a,b"}
    record_edit.apply_edit(app.store, ids["P"], {"set": limits})
    try:
        landed = []
        for m, t in sorted(FLOOR - EDITOR):
            for name, shape in SHAPES.items():
                for tag in HOSTILE:
                    for who in ("operator", "admin"):
                        before = _marks(app)
                        body = shape(app, ids, tag)
                        mid = _marks(app)
                        setup = mid - before
                        r = _req(env, env[who], m, t, body)
                        gained = sorted(n for _s, n, _p in _marks(app) - before - setup if n in HOSTILE)
                        lost = sorted(n for s_, n, _p in mid - _marks(app) if n in LIMITS and s_ == ids["P"])
                        if gained or lost:
                            landed.append(f"{who} {m} {t} ({name}): {gained} {lost} -> {r.status_code}")
                        _clean(app, _marks(app) - before)
                        _keep(app, ids["P"], limits)
        fresh = "urn:point:guard/fresh"
        record_edit.create_record(app.store, "point", fresh, {"dis": "Fresh", "tags": {}}, ids["E"])
        for tag in HOSTILE:  # and the editor's own route: an operator's edit there
            r = _req(env, env["operator"], "PATCH", "/records", {"id": fresh, "set": {tag: _value(tag)}})
            if tag in _tags(app, fresh):
                landed.append(f"operator PATCH /records: {tag} -> {r.status_code}")
    finally:  # the module's node is shared: the next test finds P as it was
        record_edit.apply_edit(app.store, ids["P"], {"remove": [k for k in limits if k in _tags(app, ids["P"])]})
    assert landed == [], "\n".join(landed)
    assert env["bypass"] == [], "graph writes that didn't pass write_guard:\n" + "\n".join(env["bypass"])


def _strings(path: Path) -> list[str]:
    """Every identifier-like string in a module: each could be an operation's name, however it is dispatched
    (==, in (...), a dict's key)."""
    return sorted({n.value for n in ast.walk(ast.parse(path.read_text())) if isinstance(n, ast.Constant)
                   and isinstance(n.value, str) and re.fullmatch(r"[a-z][A-Za-z0-9_]{0,40}", n.value)})


def test_every_tagging_operation_refuses_a_command_marker(node):
    app, ids = node
    landed, wrong = set(), []
    for kind in _strings(SRC / "single" / "tagchanges.py"):
        for tag in (PROBE, *HOSTILE):
            for rid in (ids["P"], f"urn:equip:guard/{kind}{next(_N)}"):
                before = _marks(app)
                op = {"op": kind, "id": rid, "set": {tag: True}, "tags": {tag: True}, "markers": [tag], "site": SITE,
                      "equip": ids["E"], "dis": "g", "remove": [], tag: True}
                try:
                    tagchanges.apply(app, [op], WHO, recompute=False)
                except (ValueError, TypeError, KeyError, LookupError, SyntaxError):
                    pass
                gained = _marks(app) - before
                landed |= {kind for _s, n, _p in gained if n.startswith(PROBE)}
                wrong += [f"{kind}: {n}" for _s, n, _p in gained if _is_command(n)]
                _clean(app, gained)
    assert wrong == []
    assert {"tags", "equip"} <= landed  # the control: the operations that carry tags were reached


def test_every_script_data_call_refuses_a_command_marker(node):
    from baler.single import script

    app, ids = node
    c = script.Console.__new__(script.Console)
    c.app = app
    landed, wrong = set(), []
    for op in _strings(SRC / "single" / "script.py"):
        for tag in (PROBE, *HOSTILE):
            before = _marks(app)
            req = {"op": op, "name": f"g{next(_N)}", "tags": {tag: True}, "set": {tag: True}, "markers": [tag],
                   "equip": ha.uri_to_ref(ids["E"]), "owner": ha.uri_to_ref(ids["E"]), "expr": "1", "ids": [],
                   "filter": "point", "range": "today", "id": ids["P"], "tz": "UTC"}
            try:
                c._call(req, {"role": "admin", "email": "admin@example.com"})
            except Exception:  # noqa: BLE001, S110 - a call this body can't make: only what it wrote counts
                pass
            gained = _marks(app) - before
            landed |= {op for _s, n, _p in gained if n.startswith(PROBE)}
            wrong += [f"{op}: {n}" for _s, n, _p in gained if _is_command(n)]
            _clean(app, gained)
    assert wrong == []
    assert "derive_point" in landed  # the control


# ------------------------------------------------------------------ the site scope, at the same place

def _site_state(app, members) -> frozenset:
    """Every triple with one of `members` as subject or object (what a write to those records changes)."""
    import pyoxigraph as ox

    out = set()
    for u in members:
        n = ox.NamedNode(u)
        out |= set(app.store.store.quads_for_pattern(n, None, None, None))
        out |= set(app.store.store.quads_for_pattern(None, None, n, None))
    return frozenset(out)


# what a site-limited operator's own site must see written (the walk's control: its shapes reach these writers)
SCOPE_FLOOR = {("POST", "/records"), ("PATCH", "/records"), ("POST", "/records/bulk"), ("POST", "/tagging/apply"),
               ("POST", "/tagging/pattern"), ("POST", "/tagging/like"), ("POST", "/tagging/template-apply"),
               ("POST", "/tagging/csv"), ("POST", "/tagging/refs-table")}


def test_every_route_that_can_write_a_record_keeps_a_site_limited_caller_to_their_sites(srv):
    """A site-limited operator tries every route the app registers, in every shape and with every field fuzzed,
    against the other site's records: nothing of that site changes, whatever the answer. The same requests against
    their own site land (the control), so the walk reaches the writers. No route is exempt."""
    from baler.single import access

    env, app, ids = srv, srv["app"], srv["ids"]
    other = ids["other"]
    members = access._members(app, (SITE2,))
    assert {other["E"], other["P"]} <= members
    reach = _Reach()
    routes = _route_keys(app)
    keys = {k: reach.key_of(fn) for k, fn in routes.items()}
    may = {k for k, fk in keys.items() if fk is None or reach.reaches(fk)}
    violations, landed = [], set()
    for (m, t) in sorted(routes):
        if (m, t) in ENDS_SESSION or (m == "GET" and (m, t) not in may):
            continue
        shapes = dict(SHAPES) if (m, t) in may else {"sink": SHAPES["sink"]}
        fk = keys[(m, t)]
        fields = sorted(reach.body_keys(fk) - set(_sink(ids, "x"))) if fk else []
        for form in _FORMS:
            for f in fields:
                shapes[f"field {f} ({form})"] = functools.partial(_fuzzed, [f], form, None)
            shapes[f"every field ({form})"] = functools.partial(_fuzzed, fields, form, None)
            for f, v in sorted(reach.dispatch(fk)) if fk else ():
                shapes[f"{f}={v} ({form})"] = functools.partial(_fuzzed, fields, form, (f, v))
        for path in _examples(t):
            for name, shape in shapes.items():
                body = shape(app, other, PROBE)
                was = _site_state(app, members)
                r = _req(env, env["limited"], m, path, body)
                now = _site_state(app, members)
                if now != was:
                    violations.append(f"{m} {path} ({name}): {len(now - was)} added, {len(was - now)} taken away "
                                      f"-> {r.status_code} {r.text[:120]}")
                    _restore(app, was, now)
                before = _marks(app)
                body = shape(app, ids, PROBE)
                setup = _marks(app) - before
                _req(env, env["limited"], m, path, body)
                gained = _marks(app) - before - setup
                if any(n.startswith(PROBE) and s_ != SITE2 for s_, n, _p in gained):
                    landed.add((m, t))
                _clean(app, _marks(app) - before)
    assert violations == [], "\n".join(violations)
    assert env["bypass"] == [], "graph writes that didn't pass write_guard:\n" + "\n".join(env["bypass"])
    assert sorted(SCOPE_FLOOR - landed) == [], "the walk no longer reaches these writers on the caller's own site"


def _restore(app, was, now) -> None:
    """Put the other site's records back as they were (a violation found; the walk goes on)."""
    for q in now - was:
        app.store.store.remove(q)
    for q in was - now:
        app.store.store.add(q)
