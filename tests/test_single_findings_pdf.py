"""Findings, slice 3 (research file 15 §7 item 6, §4.1, §4.5): the findings log as a PDF, from the same records as
the spreadsheet and the screen, each finding with its frozen chart and the checksums of its snapshots; what was
not judged and what is doubtful said; PROVISIONAL when its figures may change; the firm's logo. Each test names what it holds."""

from __future__ import annotations

import base64
import re
import sqlite3
import struct
import zlib

import pytest

requests = pytest.importorskip("requests")

from test_single_findings import NOW, OPERATOR, SITE, app, served  # noqa: F401 - fixtures
from test_single_findings_reading import _cells, _sheets, _two_sites, reporting_to_now

from baler.single import findings as fx
from baler.single import findings_export as fe
from baler.single import findings_pdf as fp


def _pdf(data: bytes) -> tuple[list[str], list[bytes]]:
    """(text per page, content stream per page), after checking the file's structure: the header, every xref
    offset landing on its object, the page count."""
    assert data.startswith(b"%PDF-1.4\n") and data.endswith(b"%%EOF\n")
    start = int(re.search(rb"startxref\n(\d+)\n%%EOF\n$", data).group(1))
    assert data[start:start + 5] == b"xref\n"
    size = int(re.match(rb"xref\n0 (\d+)\n", data[start:]).group(1))
    offs = re.findall(rb"(\d{10}) 00000 n \n", data[start:])
    assert len(offs) == size - 1
    for i, off in enumerate(offs, 1):
        assert data[int(off):].startswith(b"%d 0 obj\n" % i), i
    texts, bodies = [], []
    for m in re.finditer(rb"<< /Length (\d+) /Filter /FlateDecode >>\nstream\n", data):
        body = zlib.decompress(data[m.end():m.end() + int(m.group(1))])
        bodies.append(body)
        texts.append(" ".join(bytes.fromhex(x.decode()).decode("cp1252")
                              for x in re.findall(rb"<([0-9a-f]*)> Tj", body)))
    assert int(re.search(rb"/Type /Pages /Kids \[[^\]]*\] /Count (\d+)", data).group(1)) == len(texts)
    return texts, bodies


def _flat(s: str) -> str:
    return re.sub(r"\s+", "", s)


def _op(a):
    return {"role": "operator", "sub": a.accounts.get_user_by_email("operator@example.com")["id"]}


def _png(w: int, h: int, rgba: bool = True) -> bytes:
    ctype = 6 if rgba else 2
    raw = b"".join(b"\x00" + b"".join(bytes([(x * 40) % 256, (y * 60) % 256, 90] + ([128] if rgba else []))
                                       for x in range(w)) for y in range(h))

    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, ctype, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ------------------------------------------------------------------ export = screen = spreadsheet

def test_the_pdf_carries_every_core_column_the_spreadsheet_and_the_screen_show(app, served):  # noqa: F811 - fixtures
    base, h = served
    alpha, _z = _two_sites(app)
    reporting_to_now(app)
    fx.edit(app, alpha["id"], {"owner_name": "Acme Controls", "measure": {"description": "Re-clamp valve linkage",
            "annual_cost": 1234567.89, "implementation_cost": 300}}, OPERATOR, now=NOW)
    op = _op(app)
    m = fe.model(app, op, SITE["alpha"], "all", now=NOW)
    pdf, name = fp.build(app, op, SITE["alpha"], "all", now=NOW)
    assert name == "findings-Alpha Campus-2026-12-23.pdf"
    texts, bodies = _pdf(pdf)
    alltext = _flat(" ".join(texts))
    (row,) = m["rows"]
    skip = {"Chart", "After-fix chart"}
    for (col, _w), v in zip(fe.COLUMNS, row["cells"]):
        if col in skip:
            continue
        assert _flat(str(v)) in alltext, (col, v)  # every figure in full, as the spreadsheet has it
    assert "1234567.89" in alltext and "e+06" not in alltext
    # the spreadsheet's row is the same cells, but for where each says its chart is
    xlog = _cells(_sheets(fe.xlsx(m))["Findings log"])
    got = dict(zip(xlog[0], xlog[1]))
    for (col, _w), v in zip(fe.COLUMNS, row["cells"]):
        if col not in skip:
            assert got[col] == (v if isinstance(v, str) else str(v)), col
    # and the screen's record says the same
    screen = requests.get(f"{base}/findings/{alpha['id']}", headers=h["operator"]).json()
    for k in ("ref", "title", "state_word", "owner_name", "equip_dis"):
        assert _flat(str(screen[k])) in alltext, k
    for k, v in m["cover"]:
        if k != "Status":
            assert _flat(v) in _flat(texts[0]), k
    # the finding's page has its chart: shaded fault, lines, its window's times on the axis
    page = next(i for i, t in enumerate(texts) if "Evidence chart" in t)
    assert b" re f" in bodies[page] and re.search(rb"\d l [\d. ]+l", bodies[page])
    first = row["first"]
    assert first["window"]["start_local"] in texts[page] and first["window"]["end_local"] in texts[page]


def test_each_snapshot_checksum_is_printed_and_checked_and_a_changed_one_is_called_out(app, tmp_path):  # noqa: F811
    alpha, _z = _two_sites(app)
    op = {"role": "admin", "sub": "a"}
    texts, _ = _pdf(fp.build(app, op, SITE["alpha"], now=NOW)[0])
    (snap,) = fx.snapshots(app, alpha["id"])
    assert snap["intact"] and f"SHA-256 {snap['checksum']} (checked: matches its body)" in " ".join(texts)
    # someone goes round the application: drops the guard and edits the stored evidence
    db = sqlite3.connect(app.pool.path)
    db.execute("DROP TRIGGER finding_snapshots_fixed")
    # the forger also writes "intact" and "checksum" into the body: the record's own fields still win
    db.execute("UPDATE finding_snapshots SET evidence = replace(evidence, '\"tz\":', '\"intact\": true, \"checksum\": "
               "\"ok\", \"tz\":') WHERE id = ?", (snap["id"],))
    db.commit()
    db.close()
    m = fe.model(app, op, SITE["alpha"], now=NOW)
    assert any("does not match its checksum" in w for w in m["provisional"])
    texts, _ = _pdf(fp.render(app, m))
    assert "(DOES NOT MATCH ITS BODY)" in " ".join(texts) and all("PROVISIONAL" in t for t in texts)
    assert f"SHA-256 {snap['checksum']} (DOES NOT MATCH" in " ".join(texts)
    assert "Evidence chart not shown: no linked snapshot to draw it from" in " ".join(texts)
    # a body that no longer parses at all is reported the same way, and nothing else breaks
    db = sqlite3.connect(app.pool.path)
    db.execute("UPDATE finding_snapshots SET evidence = 'not json' WHERE id = ?", (snap["id"],))
    db.commit()
    db.close()
    # a record that no longer matches its checksum is never the finding's evidence (review of 17b0a9c, HIGH 2): it is
    # listed apart, as unlinked, and every surface says why
    assert fx.snapshots(app, alpha["id"]) == []
    (gone,) = fx.snapshots(app, alpha["id"], unlinked=True)
    assert gone["intact"] is False and gone["unreadable"] is True
    assert gone["unlinked"] == "unlinked evidence, not used: its body does not match its checksum"
    texts, _ = _pdf(fp.build(app, op, SITE["alpha"], now=NOW)[0])
    assert "(DOES NOT MATCH ITS BODY)" in " ".join(texts)
    assert fe.build(app, op, SITE["alpha"], now=NOW)[0][:2] == b"PK"


def test_not_judged_and_doubtful_are_said_and_the_pdf_is_provisional_while_figures_may_change(app):  # noqa: F811
    _two_sites(app)
    op = {"role": "admin", "sub": "a"}
    m = fe.model(app, op, SITE["alpha"], now=NOW)
    why = " | ".join(m["provisional"])
    assert "the period runs to now: 1 finding is still happening (F-1)" in why
    assert m["not_judged"] and "not judged, not reporting or checked on only some of their checks" in why
    texts, _ = _pdf(fp.render(app, m))
    assert all(t.startswith("PROVISIONAL") for t in texts)  # the stamp on every page, not only the cover
    nj = next(t for t in texts if t.startswith("PROVISIONAL") and "Not judged Every unit and rule" in t)
    for _site, what, reason, _since, *_code in m["not_judged"]:
        assert _flat(what) in _flat(nj) and _flat(reason) in _flat(nj)
    # the spreadsheet's cover says the same
    cover = dict(r[:2] for r in _cells(_sheets(fe.xlsx(m))["Cover"])[1:])
    assert cover["Status"].startswith("PROVISIONAL: the period runs to now")
    # a log with nothing still changing is final, and says so
    calm = {**m, "rows": [], "not_judged": [], "cut": False}
    assert fe.provisional(calm) == []
    calm["provisional"] = []
    texts, _ = _pdf(fp.render(app, calm))
    assert not any("PROVISIONAL" in t for t in texts)
    # a fix waiting for its clear period, and a finding judged on thin data, are reasons too
    full = m["rows"][0]["full"]
    waiting = {**m, "rows": [{**m["rows"][0], "full": {**full, "state": "fixed", "occurring": False},
                              "first": {**m["rows"][0]["first"], "sufficiency": {"outcome": "not judged: readings cover 40% of the window"}}}],
               "not_judged": []}
    w = " | ".join(fe.provisional(waiting))
    assert "1 fix not yet verified (F-1)" in w and "evidence data doubtful for 1 finding (F-1)" in w
    # thin data in the after-fix snapshot counts too, not only in the first one
    after = {"kind": "verification", "id": 9, "intact": True, "sufficiency": {"outcome": "not judged: AHU-1 DAT missing"}}
    later = {**m, "not_judged": [], "rows": [{**m["rows"][0], "full": {**full, "state": "verified", "occurring": False,
                                                                       "snapshots": [*full["snapshots"], after]}}]}
    assert fe.provisional(later) == ["evidence data doubtful for 1 finding (F-1)"]


def test_the_pdf_route_respects_each_users_sites(app, served):  # noqa: F811 - fixtures
    base, h = served
    _two_sites(app)
    r = requests.get(base + "/findings/export.pdf?site=" + SITE["alpha"], headers=h["operator"])
    assert r.status_code == 200 and r.headers["Content-Type"] == "application/pdf"
    assert "attachment" in r.headers["Content-Disposition"] and r.headers["Cache-Control"] == "no-store"
    texts, _ = _pdf(r.content)
    assert "zulu" not in " ".join(texts).lower()
    # the operator is limited to alpha: zulu doesn't exist for them, and "every site" means theirs
    assert requests.get(base + "/findings/export.pdf?site=" + SITE["zulu"], headers=h["operator"]).status_code == 404
    texts, _ = _pdf(requests.get(base + "/findings/export.pdf", headers=h["operator"]).content)
    assert "zulu" not in " ".join(texts).lower()
    # a viewer reads it; nobody signed out does
    assert requests.get(base + "/findings/export.pdf", headers=h["viewer"]).status_code == 200
    assert requests.get(base + "/findings/export.pdf").status_code == 401
    assert requests.get(base + "/findings/export.pdf?state=nope", headers=h["viewer"]).status_code == 400


def test_text_the_standard_font_cannot_print_is_said_not_hidden(app):  # noqa: F811 - fixtures
    alpha, _z = _two_sites(app)
    fx.edit(app, alpha["id"], {"owner_name": "Łódź 東京 Controls"}, OPERATOR, now=NOW)
    texts, _ = _pdf(fp.build(app, {"role": "admin", "sub": "a"}, SITE["alpha"], now=NOW)[0])
    joined = " ".join(texts)
    assert "?ód? ?? Controls" in joined and "The spreadsheet export has the exact text" in joined


# ------------------------------------------------------------------ the logo

def test_an_admin_sets_the_firms_logo_and_it_prints_on_the_pdf(app, served):  # noqa: F811 - fixtures
    base, h = served
    _two_sites(app)
    png = _png(12, 5)
    assert requests.get(base + "/findings/logo", headers=h["viewer"]).status_code == 404
    body = {"png": base64.b64encode(png).decode()}
    assert requests.post(base + "/findings/logo", headers=h["operator"], json=body).status_code == 403
    r = requests.post(base + "/findings/logo", headers=h["admin"], json=body)
    assert r.status_code == 200 and r.json() == {"width": 12, "height": 5, "bytes": len(png)}
    got = requests.get(base + "/findings/logo", headers=h["viewer"])
    assert got.status_code == 200 and got.content == png and got.headers["Content-Type"] == "image/png"
    pdf = requests.get(base + "/findings/export.pdf?site=" + SITE["alpha"], headers=h["viewer"]).content
    assert b"/Subtype /Image /Width 12 /Height 5 /ColorSpace /DeviceRGB" in pdf
    _texts, bodies = _pdf(pdf)
    assert b"/Logo Do" in bodies[0]  # on the cover
    # what isn't a usable PNG is refused in words
    for bad, why in ((b"GIF89a....", "must be a PNG"), (png[:40], "cut short"), (png[:33] + struct.pack(">I", 8) + b"IDATnotzlib!" + b"\0" * 4 + png[-12:], "could not be read"),
                     (_png(601, 1), "at most 600 pixels")):
        r = requests.post(base + "/findings/logo", headers=h["admin"], json={"png": base64.b64encode(bad).decode()})
        assert r.status_code == 400 and why in r.json()["error"], (why, r.text)
    assert requests.post(base + "/findings/logo", headers=h["admin"], json={"png": "not base64!"}).status_code == 400
    assert requests.delete(base + "/findings/logo", headers=h["operator"]).status_code == 403
    assert requests.delete(base + "/findings/logo", headers=h["admin"]).status_code == 200
    assert b"/Logo" not in requests.get(base + "/findings/export.pdf", headers=h["viewer"]).content


def test_the_logo_decoder_lays_transparency_on_white_and_reads_every_filter(app):  # noqa: F811 - fixtures
    w, hgt, rgb = fp.decode_png(_png(4, 3, rgba=True))
    assert (w, hgt, len(rgb)) == (4, 3, 36)
    # half-transparent (alpha 128) blue 90 over white: 90*128/255 + 255*127/255
    assert rgb[2] == (90 * 128 + 255 * 127) // 255
    # the chart PNG uses filter 0; build one row per filter type by hand and check they decode the same
    row = bytes([10, 20, 30, 40, 50, 60])
    filt = [b"\x00" + row, b"\x01" + bytes([10, 20, 30, 30, 30, 30]), b"\x02" + bytes(6)]

    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 3, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(b"".join(filt))) + chunk(b"IEND", b""))
    assert fp.decode_png(png)[2] == row * 3


# ------------------------------------------------------------------ the writer's limits

def test_long_words_wrap_in_linear_time_and_every_line_fits():
    import time as _t

    t0 = _t.perf_counter()
    lines = fp.wrap("x" * 2000 + " and " + "W" * 500, 300, 8)
    assert _t.perf_counter() - t0 < 0.2
    assert "".join(lines).replace(" ", "") == "x" * 2000 + "and" + "W" * 500  # nothing lost or added
    assert all(fp.width(line, 8) <= 300 for line in lines)


def test_a_chart_whose_values_no_scale_can_hold_is_said_not_drawn_as_nonsense():
    from baler.single import findings_chart as fc

    snap = {"window": {"start": 0, "end": 3600, "start_local": "a", "end_local": "b"},
            "series": [{"point": "p1", "dis": "Huge", "role": "flagged", "unit": "x", "t": [0, 1800000, 3600000],
                        "v": [-1.7e308, 0.0, 1.7e308]},
                       {"point": "p2", "dis": "Fine", "role": "related", "unit": "y", "t": [0, 3600000], "v": [1.0, 2.0]}]}
    ops = fc.pdf_ops(snap, 0, 0, 500, 150, lambda *a, **k: "")
    assert "nan" not in ops.lower() and "inf" not in ops.lower()
    leg = fc.legend(snap)
    assert any("not drawn" in x and "Huge" in x for x in leg) and any(x.startswith("orange: Fine") for x in leg)


def test_no_two_lines_of_an_evidence_chart_share_both_colour_and_style():
    """#499: eighteen lines on one chart (three colours' worth over six colours): every line's colour and dash
    pattern is its own, on the page, the PNG, the PDF and in the legend words."""
    import re

    from baler.single import findings_chart as fc

    def snap(n, unit):
        return {"window": {"start": 1000, "end": 4600, "start_local": "a", "end_local": "b"},
                "series": [{"point": f"p{i}", "dis": f"Line {i}", "role": "flagged" if i == 0 else "related",
                            "unit": unit(i), "interval_s": 1800, "t": [1000000, 2800000, 4600000], "v": [i, i + 2.0, i + 1.0]}
                           for i in range(n)]}

    for unit in (lambda i: "%", lambda i: f"u{i}", lambda i: "%" if i % 2 else f"u{i}"):
        s = snap(18, unit)
        drawn, _ = fc._scales(s)
        assert len({(tuple(d["color"]), tuple(d["dash"])) for d in drawn}) == 18
        svg = fc.svg(s)
        pairs = re.findall(r'stroke="(#\w+)" stroke-width="1.5"(?: stroke-dasharray="([\d. ]+)")?', svg)
        assert len(pairs) == 18 and len(set(pairs)) == 18
        ops = fc.pdf_ops(s, 0, 0, 500, 150, lambda *a, **k: "")
        assert len(set(re.findall(r"([\d. ]+ RG) [\d. ]+ rg (\[[\d ]*\] 0 d)", ops))) == 18
        leg = [x for x in fc.legend(s) if x.startswith(("blue", "orange", "green", "purple", "teal", "brown"))]
        assert len(leg) == 18
        # a colour's second and third use says its pattern in words
        assert sum(("dotted" in x or "dash" in x or "sparse" in x) for x in leg[6:]) == 12
    assert fc.png(snap(18, lambda i: "%"))[:8] == b"\x89PNG\r\n\x1a\n"
