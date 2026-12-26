"""write_guard: the one place every record write passes (LocalStore.update), who is writing there, and the two
rules it holds callers to (site scope; what a command depends on). The route walks in test_single_command_markers
prove every HTTP route reaches it; here, the rules themselves, and that every thread the app starts that can write
the graph names its machine path."""

from __future__ import annotations

import ast
import contextvars
from pathlib import Path

import pytest

pytest.importorskip("pyoxigraph")

from baler import record_edit
from baler.single import tagchanges
from baler.store import HAYSTACK

try:
    from baler.single import write_guard
except ImportError:  # before the chokepoint existed: every test fails on its first assertion
    write_guard = None

SRC = Path(__file__).resolve().parents[1] / "src" / "baler"
SITE, SITE2 = "urn:site:g/a", "urn:site:g/b"
E, E2, EB = "urn:equip:g/a/ahu-1", "urn:equip:g/a/ahu-2", "urn:equip:g/b/ahu-1"
P, PB = "urn:point:g/a/ahu-1/sp", "urn:point:g/b/ahu-1/sp"
WHO = "x@example.invalid"


@pytest.fixture
def app(tmp_path):
    from baler.single.app import App

    assert write_guard is not None, "one place every record write passes: baler.single.write_guard"

    a = App(tmp_path / "d", graph_in_memory=True)
    a.tag_engine = None
    for s in (SITE, SITE2):
        record_edit.create_record(a.store, "site", s, {"dis": s[-1], "tags": {}})
    record_edit.create_record(a.store, "equip", E, {"dis": "AHU-1", "tags": {"ahu": True, "windrowSite": "a",
                                                                            "windrowInstance": "w1"}}, SITE)
    record_edit.create_record(a.store, "equip", E2, {"dis": "AHU-2", "tags": {"ahu": True, "windrowSite": "a",
                                                                             "windrowInstance": "w2"}}, SITE)
    record_edit.create_record(a.store, "equip", EB, {"dis": "AHU-B", "tags": {"ahu": True}}, SITE2)
    for p, e in ((P, E), (PB, EB)):
        record_edit.create_record(a.store, "point", p, {"dis": "SP", "tags": {"writable": True, "sp": True,
                                                                              "maxVal": 80}}, e)
    a.accounts.create_user("op@example.com", "correct-horse-9", "operator")
    a.accounts.create_user("lim@example.com", "correct-horse-9", "operator", sites=[SITE])
    a.accounts.create_user("ad@example.com", "correct-horse-9", "admin")
    yield a
    a.close()


def _claims(app, email):
    u = next(u for u in app.accounts.list_users() if u["email"] == email)
    return {"sub": u["id"], "role": u["role"], "email": email}


def _tags(app, uri):
    return tagchanges._rec(app, uri) or {}


def test_a_write_by_no_caller_and_no_machine_path_is_refused(app):
    def write():
        record_edit.apply_edit(app.store, P, {"set": {"zone": True}})
    with pytest.raises(write_guard.WriteRefused, match="no caller and no named machine path"):
        contextvars.Context().run(write)  # a thread's empty context: as a new thread starts
    with write_guard.caller(None), pytest.raises(write_guard.WriteRefused, match="before the caller is known"):
        write()
    assert "zone" not in _tags(app, P)
    with pytest.raises(KeyError):
        write_guard.machine("anything").__enter__()


@pytest.mark.parametrize("edit_", [{"set": {"zone": True, "bacnetCommandable": True}}, {"set": {"zone": True, "maxVal": 99}},
                                   {"set": {"zone": True}, "remove": ["maxVal"]}])
def test_an_operator_never_changes_what_a_command_depends_on_and_the_whole_write_goes_back(app, edit_):
    with write_guard.caller(_claims(app, "op@example.com")):
        with pytest.raises(write_guard.WriteRefused, match="an admin edit in the record editor"):
            record_edit.apply_edit(app.store, PB if "bacnetCommandable" in edit_.get("set", {}) else P, edit_)
        with pytest.raises(write_guard.WriteRefused, match="an admin edit in the record editor"):
            record_edit.apply_edit(app.store, E, {"set": {"windrowSite": "b"}})
    for uri in (P, PB):
        assert "zone" not in _tags(app, uri) and _tags(app, uri)["maxVal"].val == 80
    assert _tags(app, E)["windrowSite"] == "a"


def test_taking_a_marker_or_a_route_away_is_anyones_and_the_editors_admin_does_the_rest(app):
    with write_guard.caller(_claims(app, "op@example.com")):
        record_edit.apply_edit(app.store, PB, {"remove": ["writable"]})
        record_edit.apply_edit(app.store, E2, {"remove": ["windrowInstance"]})
    assert "writable" not in _tags(app, PB) and "windrowInstance" not in _tags(app, E2)
    with write_guard.caller(_claims(app, "ad@example.com")):
        with pytest.raises(write_guard.WriteRefused):  # an admin, but not through the record editor
            record_edit.apply_edit(app.store, PB, {"set": {"writable": True}})
        with write_guard.editor():
            record_edit.apply_edit(app.store, PB, {"set": {"writable": True}, "remove": ["maxVal"]})
    assert "writable" in _tags(app, PB) and "maxVal" not in _tags(app, PB)
    with write_guard.caller(_claims(app, "op@example.com")), write_guard.editor(), \
            pytest.raises(write_guard.WriteRefused):  # the editor's path is the admin's only
        record_edit.apply_edit(app.store, P, {"set": {"maxVal": 90}})
    with write_guard.machine("device"):  # a device says what it is
        record_edit.apply_edit(app.store, P, {"set": {"maxVal": 90}})
    assert _tags(app, P)["maxVal"].val == 90


def test_a_commandable_point_moves_only_onto_an_equip_with_the_same_route(app):
    with write_guard.caller(_claims(app, "op@example.com")):
        with pytest.raises(write_guard.WriteRefused, match="where its commands go"):
            tagchanges.apply(app, [{"op": "move", "id": P, "equip": E2}], WHO, recompute=False)
        assert tagchanges._equip_of(app, P) == E
        record_edit.apply_edit(app.store, E2, {"remove": ["windrowSite", "windrowInstance"]})
        tagchanges.apply(app, [{"op": "move", "id": P, "equip": E2}], WHO, recompute=False)  # no route: no commands
    assert tagchanges._equip_of(app, P) == E2


def test_a_site_limited_caller_writes_only_their_sites_records(app):
    with write_guard.caller(_claims(app, "lim@example.com")):
        for uri in (PB, EB, SITE2):
            with pytest.raises(write_guard.WriteRefused, match="not on your sites"):
                record_edit.apply_edit(app.store, uri, {"set": {"zone": True}})
        with pytest.raises(write_guard.WriteRefused, match="not on your sites"):  # linking theirs to the other's
            app.store.add_many([(record_edit.URIRef(E), HAYSTACK.hasTag, record_edit.Literal("x")),
                                (record_edit.URIRef(SITE2), HAYSTACK.hasTag, record_edit.Literal("x"))])
        with pytest.raises(write_guard.WriteRefused, match="doesn't name the records"):
            app.store.update(f"INSERT {{ ?s <{HAYSTACK.hasTag}> 'x' }} WHERE {{ ?s <{HAYSTACK.hasTag}> 'equip' }}")
        record_edit.apply_edit(app.store, P, {"set": {"zone": True}})
        record_edit.create_record(app.store, "point", "urn:point:g/a/ahu-1/new", {"dis": "N", "tags": {}}, E)
        record_edit.apply_edit(app.store, "urn:point:g/a/ahu-1/new", {"set": {"zone": True}})  # theirs, made here
    assert "zone" in _tags(app, P) and "zone" not in _tags(app, PB) and "zone" not in _tags(app, EB)
    with write_guard.machine("engine"):  # a machine path has no sites
        record_edit.apply_edit(app.store, PB, {"set": {"zone": True}})


def test_a_site_limited_caller_cant_rename_their_site_to_reach_anothers_raw_records(app):
    """What tagging counts as a site's own before it is placed is the raw records whose source names the site
    (tagbase.snapshot: src_site == its dis), so renaming a site widens what its callers reach: not theirs to do."""
    with write_guard.caller(_claims(app, "lim@example.com")):
        with pytest.raises(write_guard.WriteRefused, match="renaming it changes what your sites reach"):
            record_edit.apply_edit(app.store, SITE, {"dis": "b"})
        record_edit.apply_edit(app.store, SITE, {"set": {"area": 100}})  # anything else on it is theirs
    assert _tags(app, SITE)["dis"] == "a"
    with write_guard.caller(_claims(app, "op@example.com")):  # an unlimited caller reaches every site anyway
        record_edit.apply_edit(app.store, SITE, {"dis": "A"})
    assert _tags(app, SITE)["dis"] == "A"


def test_a_site_limited_caller_cant_make_a_record_by_another_sites_device_name_ahead_of_it(app):
    """A Windrow device names its points and equipment `urn:point:<root><site>/...`, and equip/tags takes in the
    points it lists by name: a record made by one of those names first would become the device's (with its route
    and its limits) while staying on the caller's site."""
    with write_guard.machine("test"):
        record_edit.apply_edit(app.store, SITE, {"set": {"windrowSite": "site-a"}})
    with write_guard.caller(_claims(app, "lim@example.com")):
        for uri in ("urn:point:fbf/site-b/dev/analogValue,1", "urn:equip:fbf/site-b/dev"):
            kind = uri.split(":")[1]
            with pytest.raises(write_guard.WriteRefused, match="another site's device"):
                record_edit.create_record(app.store, kind, uri, {"dis": "X", "tags": {}}, E if kind == "point" else SITE)
            assert not record_edit.exists(app.store, uri)
        record_edit.create_record(app.store, "point", "urn:point:fbf/site-a/dev/analogValue,1", {"dis": "X", "tags": {}}, E)
        record_edit.create_record(app.store, "point", "urn:point:hand/x", {"dis": "X", "tags": {}}, E)
    with write_guard.caller(_claims(app, "op@example.com")):  # an unlimited caller's records are on every site already
        record_edit.create_record(app.store, "point", "urn:point:fbf/site-b/dev/analogValue,2", {"dis": "X", "tags": {}}, E)


def test_a_record_known_only_as_another_records_link_is_not_new(app):
    """A site-limited caller's "new record" is one nothing in the graph names, not one with no tags of its own."""
    ghost = "urn:point:g/b/ahu-1/ghost"
    app.store.add_many([(record_edit.URIRef(EB), HAYSTACK.hasTag, record_edit.Literal("x")),
                        (record_edit.URIRef(EB), record_edit.BRICK.hasPoint, record_edit.URIRef(ghost))])
    with write_guard.caller(_claims(app, "lim@example.com")), pytest.raises(write_guard.WriteRefused, match="not on your sites"):
        record_edit.apply_edit(app.store, ghost, {"set": {"zone": True}})


def test_deleting_a_record_takes_its_limits_away_so_it_is_the_editors_admins(app):
    with write_guard.caller(_claims(app, "op@example.com")), \
            pytest.raises(write_guard.WriteRefused, match="an admin edit in the record editor"):
        record_edit.delete_record(app.store, P)
    assert _tags(app, P)["maxVal"].val == 80
    with write_guard.caller(_claims(app, "ad@example.com")), write_guard.editor():
        record_edit.delete_record(app.store, P)
    assert not record_edit.exists(app.store, P)


def test_a_devices_report_is_the_devices_whoever_asked_for_it_and_the_engine_keeps_the_callers_sites(app):
    """A poll an operator starts is the poll an admin configured: what the device reports lands wherever its points
    are. Code run for a caller (a script, as the engine) keeps that caller's sites."""
    with write_guard.caller(_claims(app, "lim@example.com")):
        for name in ("connector", "source", "device"):
            with write_guard.machine(name):
                try:
                    record_edit.apply_edit(app.store, PB, {"set": {"area": 1}})
                    refused = None
                except write_guard.WriteRefused as exc:
                    refused = str(exc)
            assert refused is None, (name, refused)
        with write_guard.machine("engine"), pytest.raises(write_guard.WriteRefused, match="not on your sites"):
            record_edit.apply_edit(app.store, PB, {"set": {"zone": True}})


def test_every_request_starts_with_no_writer_whatever_thread_serves_it(app, monkeypatch):
    """Threads may inherit their starter's context (Python 3.14's thread_inherit_context): a request served on one
    must not run as the start-up's machine path, on any way in (the dispatcher's routes, or /api)."""
    from baler.single.app import make_server

    s = make_server(app, "127.0.0.1", 0)
    try:
        handler = s.RequestHandlerClass
        base = handler.__mro__[1]
        seen = []
        monkeypatch.setattr(base, "handle", lambda self: seen.append(write_guard.CTX.get()))
        with write_guard.machine("startup"):
            handler.handle(object.__new__(handler))
        assert seen == [None]
    finally:
        s.server_close()


def test_who_started_a_code_run_is_never_the_last_request_on_the_same_connection(app):
    """script.STARTED_BY (who starts any code run a request makes: Console.refusal) is set by require. A pooled or
    kept-alive thread answers the next request too: one that names no caller starts code as nobody (ANONYMOUS:
    handle_one_request sets it for each request and puts it back), never as the last request's caller."""
    import threading

    import requests

    from baler.single import script
    from baler.single.app import make_server, send_json

    @app.route("GET", "/test/started-by")
    def started_by(h, app_, path, query, body):  # names no caller: what it would start code as
        send_json(h, 200, {"started_by": script.STARTED_BY.get()})

    s = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{s.server_address[1]}"
        with requests.Session() as http:  # one kept-alive connection: one handler thread for both requests
            tok = http.post(base + "/auth/login", json={"email": "ad@example.com", "password": "correct-horse-9"}).json()
            hdr = {"Authorization": f"Bearer {tok['token']}"}
            assert http.get(base + "/auth/me", headers=hdr).status_code == 200
            got = http.get(base + "/test/started-by").json()["started_by"]
            assert got == script.ANONYMOUS, got
    finally:
        s.shutdown()
        s.server_close()


# ------------------------------------------------------------------ every thread the app starts names its path

def test_every_thread_the_app_starts_that_can_write_the_graph_names_its_machine_path():
    """A new thread starts with no context: one whose target can reach a graph write (test_single_command_markers'
    _Reach) must be started as write_guard.machine_target(name, target), or its writes are refused."""
    from test_single_command_markers import _Reach

    assert write_guard is not None, "one place every record write passes: baler.single.write_guard"
    reach, bare = _Reach(), []
    for p in sorted((SRC / "single").glob("*.py")):
        m = ".".join(p.relative_to(SRC.parent).with_suffix("").parts)
        for n in ast.walk(ast.parse(p.read_text())):
            if not (isinstance(n, ast.Call) and ast.unparse(n.func).endswith("Thread")):
                continue
            target = next((k.value for k in n.keywords if k.arg == "target"), None)
            if target is None:
                continue
            if isinstance(target, ast.Call) and ast.unparse(target.func).endswith("machine_target"):
                assert isinstance(target.args[0], ast.Constant) and target.args[0].value in write_guard.MACHINES
                continue
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            keys = reach.by_name[m].get(name, []) if name else [None]
            if any(k is None or reach.reaches(k) for k in keys):
                bare.append(f"{p.name}:{n.lineno}: {ast.unparse(target)}")
    assert bare == [], "threads that can write the graph without naming their machine path: " + ", ".join(bare)
