"""#532: a unit's location, make, model and serial number (text tags on its equip, set in the record editor or from
the tagging file) show on its finding, its repair link's page and the text sent or copied, or are said to be not
recorded. Only the finding's own unit, and only while it is on the finding's site."""

from __future__ import annotations

import pytest
from test_single_findings import (  # noqa: F401 - fixtures
    EQ,
    NOW,
    OPERATOR,
    PW,
    SITE,
    alarm,
    app,
    only,
    served,
)

requests = pytest.importorskip("requests")

from baler import haystack_api as ha
from baler import record_edit
from baler.single import findings as fx
from baler.single import findings_handoff as fh

NONE = "Location, make, model and serial number: not recorded."
XSS = "<img src=x onerror=alert(1)>"


def _open(app):  # noqa: F811 - fixtures
    alarm(app, "r-hc", "alpha.ahu1.hv", NOW - 2 * 3600)
    fx.sync(app, NOW)
    return only(app, subject=EQ["alpha.ahu1"])


def _says(app, f):  # noqa: F811 - fixtures
    """(the finding's own page's facts, the sent or copied text, the repair link's page)."""
    full = fx.public(app, fx.load(app, f["id"]), None, NOW + 60, full=True)
    text = fh.text(app, fx.load(app, f["id"]), None, "Olive", None, now=NOW + 60)
    page = fh.page(app, {"name": "Pat", "expires_at": NOW + 86400}, fx.load(app, f["id"]), "t")
    return full["unit_facts"], text, page


def test_a_unit_with_none_recorded_says_so_on_the_finding_the_text_and_the_repair_page(app):  # noqa: F811
    f = _open(app)
    facts, text, page = _says(app, f)
    assert [(x["label"], x["value"]) for x in facts] == [("Location", None), ("Make", None), ("Model", None),
                                                         ("Serial number", None)]
    assert NONE in text.split("\n") and f'<p id="unit-facts">{NONE}</p>' in page


def test_the_units_facts_set_in_the_record_editor_show_everywhere_and_are_escaped(app, served):  # noqa: F811
    base, h = served
    f = _open(app)
    ref = "@" + ha.uri_to_ref(EQ["alpha.ahu1"])
    r = requests.patch(base + "/records", headers=h["admin"], timeout=30, json={
        "id": ref, "set": {"location": "Roof, north end", "manufacturer": "Trane", "model": XSS}})
    assert r.status_code == 200, r.text
    facts, text, page = _says(app, f)
    assert {x["tag"]: x["value"] for x in facts} == {"location": "Roof, north end", "manufacturer": "Trane",
                                                      "model": XSS, "serialNumber": None}
    line = f"Location: Roof, north end. Make: Trane. Model: {XSS}. Serial number: not recorded."
    assert text.split("\n")[1] == line, text
    assert "Model: &lt;img src=x" in page and XSS not in page
    # the site-limited operator of the site reads them on the finding's own page
    got = requests.get(f"{base}/findings/{f['id']}", headers=h["operator"], timeout=30).json()
    assert [x["value"] for x in got["unit_facts"]] == ["Roof, north end", "Trane", XSS, None]
    # and the link holder on the link's page (on the building network: loopback)
    token, _link = fh.issue(app, f["id"], "Tom Tech", None, "x")
    r = requests.get(f"{base}/f/{token}", timeout=30)
    assert r.status_code == 200 and "Make: Trane." in r.text and "Serial number: not recorded." in r.text


def test_a_unit_on_another_site_than_its_findings_says_nothing_of_it(app):  # noqa: F811 - fixtures
    record_edit.apply_edit(app.store, EQ["alpha.ahu1"], {"set": {"manufacturer": "Trane"}})
    mine = fx.unit_facts(app, {"subject": EQ["alpha.ahu1"], "site": SITE["alpha"]})
    moved = fx.unit_facts(app, {"subject": EQ["alpha.ahu1"], "site": SITE["zulu"]})  # a unit moved since
    assert mine[1]["value"] == "Trane" and all(x["value"] is None for x in moved)


def test_a_point_finding_with_no_unit_says_not_recorded(app):  # noqa: F811 - fixtures
    assert fx.unit_words(fx.unit_facts(app, {"subject": "urn:point:haystack/site/alpha.ahu1.dat",
                                              "site": SITE["alpha"]})) == NONE




def test_the_units_fields_in_the_record_editor_and_on_the_finding_in_a_browser(app, served):  # noqa: F811
    """tests/e2e/single_ui_unit_facts.js"""
    import os
    import subprocess
    from pathlib import Path

    if subprocess.run(["node", "-e", "require('playwright')"], capture_output=True, check=False).returncode:
        pytest.skip("Playwright isn't available to node")
    base, _h = served
    f = _open(app)
    script = Path(__file__).resolve().parent / "e2e" / "single_ui_unit_facts.js"
    r = subprocess.run(["node", str(script)], env={**os.environ, "BASE": base, "PASS": PW, "FID": str(f["id"])},
                       capture_output=True, text=True, timeout=240, check=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert sum(line.startswith("ok ") for line in r.stdout.splitlines()) == 4, r.stdout
    tags = {x["tag"]: x["value"] for x in fx.unit_facts(app, fx.load(app, f["id"]))}
    assert tags == {"location": "Roof, north end", "manufacturer": "Trane", "model": None, "serialNumber": "K12345"}
