"""Single-node Baler's browser screens (baler.single.ui): the static files
are served from the package under /ui/ with the right types, no caching and
no way out of the static directory. In-process server, no services."""

from __future__ import annotations

import http.client
import json
import re
import threading
from pathlib import Path

import pytest

oh = pytest.importorskip("openhay")
pytest.importorskip("pyoxigraph")

import synthetic_dataset as dataset

STATIC = Path(__file__).resolve().parents[1] / "src" / "baler" / "single" / "static"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    from baler.haystack_import import import_records
    from baler.single.app import App, make_server

    app = App(tmp_path_factory.mktemp("single-ui"), graph_in_memory=True)
    rows = [oh.from_hayson(r) for r in json.loads(json.dumps(dataset.records(dataset.SMALL)))]
    import_records(app.store, rows, "site")
    srv = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()
    app.close()


def _get(port: int, path: str):
    """Raw GET (no client-side path normalisation, so `..` reaches the server)."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path)
    res = conn.getresponse()
    body = res.read()
    conn.close()
    return res.status, {k.lower(): v for k, v in res.getheaders()}, body


def test_root_redirects_to_ui(server):
    status, headers, _ = _get(server, "/")
    assert status == 302 and headers["location"] == "/ui/"
    status, headers, _ = _get(server, "/ui")
    assert status == 302 and headers["location"] == "/ui/"


def test_ui_serves_index(server):
    status, headers, body = _get(server, "/ui/")
    assert status == 200
    assert headers["content-type"].startswith("text/html")
    assert headers["cache-control"] == "no-store"
    assert body == (STATIC / "index.html").read_bytes()
    assert b"<script src=\"app.js\">" in body
    status, _, same = _get(server, "/ui/index.html")
    assert status == 200 and same == body


@pytest.mark.parametrize("name,ctype", [("app.js", "text/javascript"), ("chart.js", "text/javascript"),
                                        ("style.css", "text/css")])
def test_static_files_content_type(server, name, ctype):
    status, headers, body = _get(server, f"/ui/{name}")
    assert status == 200
    assert headers["content-type"].startswith(ctype)
    assert headers["cache-control"] == "no-store"
    assert int(headers["content-length"]) == len(body) == (STATIC / name).stat().st_size


@pytest.mark.parametrize("path", [
    "/ui/../app.py", "/ui/..", "/ui/../../../../etc/passwd", "/ui/%2e%2e/app.py", "/ui/..%2fapp.py",
    "/ui/static/app.js", "/ui/.hidden", "/ui/nope.js", "/ui/../ui.py", "/ui//etc/passwd",
])
def test_traversal_and_unknown_files_refused(server, path):
    status, _, body = _get(server, path)
    assert status == 404
    assert b"import" not in body and b"root:" not in body


def test_ui_needs_no_login_but_api_does(server):
    assert _get(server, "/ui/app.js")[0] == 200
    assert _get(server, "/auth/me")[0] == 401


def test_pages_make_no_external_requests():
    """Offline sites: no CDN, fonts or other hosts referenced by the UI."""
    for f in STATIC.iterdir():
        text = f.read_text()
        assert not re.search(r"(src|href)\s*=\s*[\"'](https?:)?//", text), f.name
        assert not re.search(r"fetch\(\s*[\"'`]https?://", text), f.name
        assert "import " not in text or f.suffix != ".js", f.name


def test_ui_js_uses_the_api_contract():
    """The JS talks to the endpoints the server registers (read, not run)."""
    js = (STATIC / "app.js").read_text()
    for needle in ["/auth/setup", "/auth/login", "/auth/logout", "/auth/me", "/api/${op}", "\"nav\"", "\"read\"",
                   "\"hisRead\"", "X-Baler-After", "/alarms?state=", "/ack", "\"/rules\"", "/test`",
                   "\"/script/run\"", "\"/script/functions\"", "Authorization", "localStorage"]:
        assert needle in js, needle
    chart = (STATIC / "chart.js").read_text()
    assert "function downsample" in chart and "BalerChart" in chart


def test_big_numbers_read_as_grouped_digits_not_exponents():
    """Acceptance (operator, 5fc632b): the Portfolio energy tile showed "5.35e+6 kWh". fmtNum (chart.js, used by
    tiles, tables and axes) groups digits instead; only values below 0.001 keep exponent form."""
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = (STATIC / "chart.js").read_text()
    prog = ("const window = {};\n" + js + "\nconst f = window.BalerChart.fmtNum;\n"
            "console.log(JSON.stringify([f(5354123.4), f(3930000), f(14982.13), f(2182.4), f(0.0004), f(-1250000)]));")
    out = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=30, check=False)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == ["5,354,123", "3,930,000", "14,982.1", "2182.4", "4.00e-4", "-1,250,000"]


def test_dashboard_tiles_cannot_run_under_their_neighbours():
    """Acceptance (operator, 5fc632b): the Portfolio faults table ran past its grid track and a chart canvas
    covered it. Tiles are held to their track (min-width 0, their own horizontal scroll) and the faults and
    alarms tiles, which carry wide tables, span two columns on wide screens, one on narrow.
    Browser evidence: results/trustfix/portfolio-{before,after}.png on the acceptance copy."""
    css = (STATIC / "style.css").read_text()
    assert ".tiles > .tile { min-width: 0; overflow-x: auto; }" in css
    wide = next(line for line in css.splitlines() if line.startswith(".tiles .tile-chart"))
    assert ".tile-faults" in wide and ".tile-alarms" in wide and "span 2" in wide
    narrow = next(line for line in css.splitlines() if line.startswith("@media (max-width: 760px) { .tiles"))
    assert ".tile-faults" in narrow and "grid-column: auto" in narrow


def test_a_viewer_is_told_why_the_action_buttons_are_missing():
    """Acceptance (operator run, viewer rerun, 5fc632b): a viewer saw the alarm and fault pages with the
    Acknowledge and Mute buttons silently left out. A refusal says why: a read-only note by the account name,
    and on the alarms page, when there is something to acknowledge, that an operator or admin can.
    Browser evidence: results/trustfix/alarms-{viewer,operator}.png (the note shows for viewer only)."""
    page = (STATIC / "index.html").read_text()
    js = (STATIC / "app.js").read_text()
    assert 'id="role-note"' in page
    assert 'note.hidden = user.role !== "viewer"' in js
    assert "need an operator or admin account" in js
    assert "viewer: you can't acknowledge or mute (an operator or admin can)" in js


def test_the_point_page_says_whether_the_point_is_reporting_with_its_age():
    """Integrator acceptance A9: a dead controller's point showed "curStatus ok" and a value with no age. The point
    page says, above the tags, whether it is reporting (point_status), the last reading's age, and warns when not."""
    html = (STATIC / "index.html").read_text()
    js = (STATIC / "app.js").read_text()
    assert 'id="point-status"' in html
    assert "pointStatus(r);" in js and "⚠ Not reporting: " in js and "Reporting · last reading " in js
    assert "Reporting not checked: " in js


def test_a_csv_import_names_every_row_it_left_out_and_never_calls_an_empty_one_done():
    """Acceptance A7: a file from another site imported as 'Nothing to change' (a success toast) with its 32 points
    listed as cut-short problems. Rows not imported are counted by reason and each named; an import that brings
    nothing in stays open as a dialog, not a passing toast."""
    js = (STATIC / "tagging-ops.js").read_text()
    assert "d.summary" in js and "not_imported" in js and "Nothing was imported." in js
    i = js.index("async function confirmOps")
    body = js[i:js.index("\n  }\n", i)]
    assert body.index("Nothing was imported.") < body.index('"Nothing to change."' if '"Nothing to change."' in body else "Nothing to change.")


def test_a_site_in_the_point_tree_counts_all_its_equipment():
    """Acceptance: the tree showed "Demo Hospital site · 0" (it counted only equips the top of the tree listed, and
    the demo's are under the site); now "site" until every equip on the site is counted, then "site · N equips"."""
    js = (STATIC / "app.js").read_text()
    i = js.index("async function loadTree")
    body = js[i:js.index("\n  }\n", i)]
    assert "`site · ${equips.length}`" not in body
    assert 'readAll("equip and siteRef"' in body and "equip${k === 1 ? \"\" : \"s\"}" in body


def test_a_page_the_account_cannot_open_says_so_instead_of_a_silent_redirect():
    """Acceptance run 2 (commissioning provider, operator account): #users, #keys and #console silently showed
    Points. The server gates those routes (admin); the page now says which page, what it needs and the account's
    role before showing Points. Browser evidence: results/trustfix2/redirect-operator.png."""
    js = (STATIC / "app.js").read_text()
    assert "a page this account can't open says so" in js
    assert 'why = "needs an admin account"' in js and "you are signed in as ${user.role}): showing Today instead." in js


def test_the_pages_show_words_not_internal_names():
    """#576: what each page's own text may not say, and the driver called the BACnet driver on every page."""
    import re

    html = re.sub(r"<!--.*?-->", "", (STATIC / "index.html").read_text(), flags=re.DOTALL)
    parts = re.split(r'<section id="view-(\w+)"', html)
    page = {n: re.sub(r'<(?:"[^"]*"|[^">])*>', " ", text) for n, text in zip(parts[1::2], parts[2::2])}
    ranges = ["pastWeek", "pastMonth", "thisMonth", "lastMonth", "thisYear", "pastYear"]
    banned = {"points": ["Haystack filter", "read_all", "airRef", "brickClass", "curVal", "navId"], "alarms": [], "dash": [],
              "energy": ["occupied()", "HDD", "CDD"], "console": ["Landlock", "namespace"]}
    assert {n: [w for w in words + ranges if w in page[n]] for n, words in banned.items()} == {n: [] for n in banned}
    assert [n for n in page if "Windrow" in page[n]] == ["connectors"] and page["connectors"].count("Windrow") == 1  # introduced once
    js = (STATIC / "app.js").read_text()
    code = "\n".join(line.split("  // ")[0] for line in js.split("\n") if not line.strip().startswith("//"))
    assert [x for x in re.findall(r"[^\n]*Windrow[^\n]*", code) if "the BACnet driver (Windrow)" not in x] == []
    words = js.split('id: "bl-words"', 1)[1][:700]  # the model's terms, explained above the form for a site's own limits
    assert all(w in words for w in ("HDD and CDD are", "CV(RMSE) is", "NMBE how"))
    assert "POST /sources (see" not in js and 'Setting code_confinement' in js.split('"Technical details"', 1)[1][:80]
    for tag in ("airRef", "brickClass", "curVal", "navId"):
        assert f"{tag}: \"" in js.split("const TAG_WORDS", 1)[1].split("}", 1)[0]


def test_the_tariffs_show_read_only_to_every_role():
    """Acceptance run 3: the tariff list sat inside the admin-only panel, so a viewer or operator never saw it.
    The list is outside it, loaded for every role; only an admin gets Edit and Delete and the form."""
    html = (STATIC / "index.html").read_text()
    js = (STATIC / "app.js").read_text()
    admin_panel = html[html.index('id="en-admin"'):html.index("</form>", html.index('id="en-admin"'))]
    assert 'id="tariff-list"' in html and 'id="tariff-list"' not in admin_panel
    assert 'if (user.role === "admin") loadTariffs();' not in js and "loadTariffs();  // every role" in js
    assert '!admin ? null : h("td", {}, h("button", { type: "button", onclick: () => editTariff(t) }, "Edit")' in js
    assert "Tariff rates are shown to admins only on this installation" in js


def test_a_range_that_runs_to_now_says_its_last_day_is_in_progress():
    """The Energy view counts today so far; a KPI leaves the day out. Over pastMonth the two read differently for
    one meter (acceptance, energy register question), so every page's period says when it runs to now, in one zone
    or several."""
    js = (STATIC / "app.js").read_text()
    body = js[js.index("  function period(r) {"):js.index("  }", js.index("  function period(r) {"))]
    assert 'r.partial ? ", to now: the last day in progress" : ""' in body
    assert body.count("${now})") == 3, body  # one zone, several zones each with its own days, several sharing them


def test_state_colours_hold_up_for_colour_blind_users():
    """A state never rests on colour alone, and what is written in a state's colour can be read. In light and in
    dark: under simulated protanopia, deuteranopia and tritanopia (Machado 2009) the five main states are at least
    15 apart (CIE76) and every pair of the seven at least 12 (the first palette had warn/high 5 and ok/stale 8);
    ok, warn and fault, which are also text, keep 4.5:1 on the base, a panel and a hovered row, the rest 3:1; each
    state on Today's census and each severity has a glyph, and the rules that draw the glyph are there."""
    import itertools
    import re
    css = (STATIC / "style.css").read_text()
    sims = {"protan": [[0.152286, 1.052583, -0.204868], [0.114503, 0.786281, 0.099216], [-0.003882, -0.048116, 1.051998]],
            "deutan": [[0.367322, 0.860646, -0.227968], [0.280085, 0.672501, 0.047413], [-0.011820, 0.042940, 0.968881]],
            "tritan": [[1.255528, -0.076749, -0.178779], [-0.078411, 0.930809, 0.147602], [0.004733, 0.691367, 0.303900]]}

    def linear(hexc):
        return [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in (int(hexc[i:i + 2], 16) / 255 for i in (1, 3, 5))]

    def f(t):
        return t ** (1 / 3) if t > .008856 else 7.787 * t + 16 / 116

    def lab(hexc, m):
        r, g, b = linear(hexc)
        r, g, b = (min(1, max(0, m[k][0] * r + m[k][1] * g + m[k][2] * b)) for k in range(3))
        x, y, z = ((.4124 * r + .3576 * g + .1805 * b) / .9505, .2126 * r + .7152 * g + .0722 * b,
                   (.0193 * r + .1192 * g + .9505 * b) / 1.089)
        return 116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))

    def contrast(a, b):
        la, lb = sorted((sum(w * c for w, c in zip((.2126, .7152, .0722), linear(h))) for h in (a, b)), reverse=True)
        return (la + .05) / (lb + .05)

    main, text = ("ok", "warn", "fault", "njudged", "nreport"), ("ok", "warn", "fault")
    states = main + ("stale", "high")
    light, dark = css.split("@media (prefers-color-scheme: dark)")[:2]
    for mode, block in (("light", light), ("dark", dark.split("}\n}")[0])):
        def token(name, block=block):
            return re.search(rf"--{name}: (#[0-9A-Fa-f]{{6}});", block).group(1)
        cols = {s: token(s) for s in states}
        for kind, m in sims.items():
            for a, b in itertools.combinations(states, 2):
                d = sum((p - q) ** 2 for p, q in zip(lab(cols[a], m), lab(cols[b], m))) ** .5
                need = 15 if a in main and b in main else 12
                assert d >= need, f"{mode} {kind}: {a} {cols[a]} and {b} {cols[b]} are only {d:.0f} apart"
        for s, c in cols.items():
            for bg in ("bg-base", "bg-panel", "bg-hover"):
                need = 4.5 if s in text else 3.0
                assert contrast(c, token(bg)) >= need, f"{mode}: {s} {c} on {bg} is {contrast(c, token(bg)):.2f}:1"
    for cls in ("mv-fault", "mv-fault_earlier", "mv-open_finding", "mv-healthy", "mv-not_judged", "mv-not_reporting",
                "sev-critical", "sev-high", "sev-medium", "sev-low", "state-ok", "state-suspect", "state-gone"):
        assert re.search(rf"\.{cls} \{{[^}}]*--g: \"", css), f".{cls} has no glyph"
    assert ".sev::before, .calc-state::before { content: var(--g, none);" in css
    assert ".mv-total b::after { content: var(--g, none);" in css
    assert "var(--text-faint)" not in css.split("* { box-sizing")[1], "faint text is under 4.5:1"
    # the plain hover must not out-rank the primary button's own: its label was 1.2:1 on the hover grey
    assert "button:hover:not(:disabled):where(:not(.link, .data-mark)) { background: var(--bg-hover); }" in css
    assert "button.primary:hover:not(:disabled) { background: var(--accent-hover); }" in css


def test_no_page_formats_a_time_outside_the_shared_formatter():
    """#407: every time a page shows comes from BalerChart.fmtTime (chart.js), in the sites' zone and naming it.
    Nothing reads the browser's zone: no Date turned to text by the browser's locale, no browser-local hours or
    offsets, and one Intl.DateTimeFormat, the shared one."""
    import re

    browser_zone = re.compile(r'toLocale(Time|Date)String(?!\("en-GB", \{ timeZone: "UTC", weekday)'  # a bare date's label, UTC in and out
                              r"|getTimezoneOffset|\.get(Hours|Minutes|Date|Month|FullYear)\("
                              r"|\.set(Hours|Date)\(|Date\([^()]*\)\.toLocaleString|\.toISOString\(\)\.slice\(0, 19\)"
                              r'|replace\("T", " "\)')
    for f in sorted(STATIC.glob("*.js")):
        text = f.read_text()
        assert not browser_zone.findall(text), f.name
        # a time without an offset is read on the browser's clock by Date.parse and new Date: BalerChart.parse reads
        # it on the sites'. `ymd` is a bare date, UTC by the language's rules, and goes back to a UTC date
        if f.name != "chart.js":
            assert not re.findall(r"Date\.parse\((?!ymd\)).*", text), f.name
            assert not re.findall(r"new Date\((?!\)|Date\.parse\(ymd\)|BalerChart\.unwall\().*", text), f.name
        assert text.count("Intl.DateTimeFormat") == (1 if f.name == "chart.js" else 0), f.name
    assert "BalerChart.setZone(user.tz)" in (STATIC / "app.js").read_text()


def test_the_rules_screen_says_past_readings_not_stored_history():
    """#629: a backfilled alarm's hover words match every other page's."""
    js = (STATIC / "app.js").read_text()
    assert "found in past readings, when the rule was replayed over them" in js
    assert "from the rule replayed over stored history" not in js
