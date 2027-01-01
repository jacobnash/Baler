"""#576: what each page shows is plain words. Per page, tokens a viewer or operator cannot use, checked against the
words the page's own source puts on screen (its text, attributes and string literals, not its comments)."""
import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "src" / "baler" / "single" / "static"
PERIODS = ["pastWeek", "pastMonth", "lastMonth", "thisMonth", "thisYear", "lastYear", "pastYear", "thisWeek", "lastWeek"]

# file -> tokens it may not put on screen
FORBIDDEN = {
    "findings.js": ["findings.new_since_days", "Frozen evidence", "Creation snapshot", "SHA-256", "Recompute", " snapshot", "Snapshot"],
    "calcs.js": ["Rules not yet on the engine", "POST /rules/to-calcs", "to-calcs", "POST /"],
    "connectors.js": ["Haystack filter", "POST /sources", "Windrow"],
    "app.js": ["Haystack filter", "as in read_all", "Off: off", "Code confinement", "Landlock active", "namespace active",
               "POST /sources", "to-calcs", "Rules not yet on the engine"],
}


def shown(text: str) -> str:
    """The words a static JS file can put on screen: its string and template literals, and not its // comments."""
    code = "\n".join(re.sub(r"(^|\s)//.*$", "", line) for line in text.split("\n"))
    return "\n".join(re.findall(r'"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`', code))


def test_each_page_shows_no_internal_name_or_code():
    bad = {}
    for name, tokens in FORBIDDEN.items():
        words = shown((STATIC / name).read_text())
        hit = [t for t in tokens if t in words]
        if hit:
            bad[name] = hit
    assert bad == {}


def test_period_menus_and_the_calculations_page_say_periods_in_words():
    html = re.sub(r"<!--.*?-->", "", (STATIC / "index.html").read_text(), flags=re.DOTALL)
    text = " ".join(re.findall(r"<option[^>]*>([^<]*)</option>", html))
    assert [p for p in PERIODS if p in text] == []  # an option's words, never the name the server reads
    assert [p for p in PERIODS if f'placeholder="{p}"' in html] == []
    calcs = shown((STATIC / "calcs.js").read_text())
    assert "UI.rangeWords(r)" in (STATIC / "calcs.js").read_text() and "pastMonth" not in calcs.replace('"pastMonth"', "")


def test_one_map_names_every_period_and_every_menu_takes_its_words_from_it():
    js = (STATIC / "app.js").read_text()
    table = js.split("const RANGE_WORDS = {", 1)[1].split("}", 1)[0]
    for p in PERIODS:
        assert f"{p}:" in table
    # "past month" and "last month" say what they mean
    assert 'pastMonth: "past 30 days"' in table and 'lastMonth: "last calendar month"' in table
    assert "select[data-periods] option" in js
    html = (STATIC / "index.html").read_text()
    for menu in ("faults-range", "dash-range", "en-range"):
        assert f'id="{menu}" data-periods' in html


def test_the_bacnet_driver_is_called_that_where_a_user_meets_it():
    from baler.single import connectors, findings

    assert "Windrow" not in connectors.fault_text({"arguments": ["--x"]})
    assert "Windrow" not in findings.connector_name("fbf/site1")
