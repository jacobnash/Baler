"""
The findings log as a PDF (research file 15 §4.1 and §7 item 6; file 11 CX-9): the same records as the spreadsheet
and the screen, from the same model (findings_export.model), so its figures are theirs. Each finding carries its
frozen chart, drawn from its snapshot, the after-fix chart beside it once verification was proposed, and each
snapshot's SHA-256, checked against its body when the file is made. A unit or rule not judged, and a finding
judged on doubtful data, is said; when the figures may still change the document is stamped PROVISIONAL, on its
cover and on every page, with the reasons.

    GET    /findings/export.pdf?site=&state=all|open|closed   any role; a limited user exports their sites only
    GET    /findings/logo                                    the firm's logo printed on the PDF (any role)
    POST   /findings/logo {png: base64}                      admin: a PNG, 8 bits per channel, 300 KB, 600 px
    DELETE /findings/logo                                    admin

Written with the standard library: the 14 standard PDF fonts (Helvetica), so text outside Windows-1252 prints
as "?" and the cover says so; the spreadsheet keeps the exact text. Charts are vector lines.
"""

from __future__ import annotations

import base64
import struct
import time
import zlib

from baler.single import findings as fx
from baler.single import findings_chart, findings_export

PAGE_W, PAGE_H = 612.0, 792.0  # US Letter, in points
M = 40.0                        # margin
LOGO_MAX_BYTES = 300 * 1024
LOGO_MAX_SIDE = 600  # it prints at most 160 x 48 pt; decoding is pure Python, done once at upload
MAX_CHARTS = findings_export.MAX_CHARTS

# Helvetica and Helvetica-Bold advance widths (Adobe AFM), characters 32 to 126; others are taken as 556 / 611
_W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + [
    278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556,
    278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334,
    260, 334, 584]
_WB = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + [
    333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556, 333, 556, 611, 556, 611, 556,
    333, 611, 611, 278, 278, 556, 278, 889, 611, 611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389,
    280, 389, 584]


class LogoError(ValueError):
    pass


# ------------------------------------------------------------------ a small PDF writer

def _enc(s: str) -> tuple[bytes, bool]:
    """Windows-1252 bytes for the standard fonts, and whether anything had to be replaced."""
    s = "".join(c if c >= " " or c == "\t" else " " for c in str(s)).replace("\t", " ")
    b = s.encode("cp1252", errors="replace")
    return b, b.count(b"?") != s.count("?")


def width(s: str, size: float, bold: bool = False) -> float:
    tab = _WB if bold else _W
    b, _ = _enc(s)
    return sum(tab[c - 32] if 32 <= c <= 126 else (611 if bold else 556) for c in b) * size / 1000


def _cw(c: int, bold: bool) -> int:
    return (_WB if bold else _W)[c - 32] if 32 <= c <= 126 else (611 if bold else 556)


def wrap(s: str, w: float, size: float, bold: bool = False) -> list[str]:
    """Lines no wider than w: broken at spaces, and a word longer than a line broken where it must be. Linear in
    the text's length (each character measured once per line it lands on)."""
    out, limit = [], w * 1000 / size
    for para in str(s).split("\n"):
        line, lw = "", 0
        space = _cw(32, bold)
        for word in para.split(" "):
            ww = sum(_cw(c, bold) for c in _enc(word)[0])
            if line and lw + space + ww <= limit:
                line, lw = f"{line} {word}", lw + space + ww
                continue
            if line:
                out.append(line)
            line, lw = "", 0
            if ww <= limit:
                line, lw = word, ww
                continue
            piece, pw = "", 0
            for ch, c in zip(word, _enc(word)[0]):  # cp1252 is one byte a character
                cw = _cw(c, bold)
                if piece and pw + cw > limit:
                    out.append(piece)
                    piece, pw = "", 0
                piece, pw = piece + ch, pw + cw
            line, lw = piece, pw
        out.append(line)
    return out


HEADER_SIZE = 7
STAMP_W = 100  # the PROVISIONAL stamp at the header's left, with a gap


def header(m: dict) -> str:
    """The running header, on one line inside the margins beside the stamp (#607): "as of" once, on the first clock
    where the sites' differ (the cover gives each); a site list too long for the line said as "Alpha and 4 more"."""
    room = PAGE_W - 2 * M - (STAMP_W if m.get("provisional") else 0)
    names = [s["dis"] for s in m["chosen"]]
    tail = f" · as of {m.get('as_of_short') or m['as_of']}"
    for sites in (", ".join(names) or "no sites", f"{names[0]} and {len(names) - 1} more" if len(names) > 1 else None):
        if sites and width(f"Findings log · {sites}{tail}", HEADER_SIZE) <= room:
            return f"Findings log · {sites}{tail}"
    out = f"Findings log{tail}"  # still too long (a very long name): the sites are on the cover
    while width(out, HEADER_SIZE) > room and len(out) > 20:
        out = out[:-2] + "…"
    return out


class Doc:
    def __init__(self, header: str, stamp: str | None, logo: tuple[int, int, bytes] | None):
        self.pages: list[list[str]] = []
        self.header, self.stamp, self.logo = header, stamp, logo
        self.replaced = False
        self.y = 0.0
        self.new_page()

    def text_op(self, x: float, y: float, s: str, size: float = 9, bold: bool = False, right: bool = False,
                color: str = "0 g") -> str:
        b, bad = _enc(s)
        self.replaced |= bad
        if right:
            x -= width(s, size, bold)
        return f"BT {color} /{'F2' if bold else 'F1'} {size} Tf {x:.2f} {y:.2f} Td <{b.hex()}> Tj ET"

    def new_page(self):
        self.pages.append([])
        self.y = PAGE_H - M
        top = PAGE_H - 24
        if self.stamp:
            self.op(f"0.80 0.10 0.10 rg {M:.1f} {top - 5:.1f} 92 15 re f")
            self.op(self.text_op(M + 5, top, "PROVISIONAL", 10, True, color="1 g"))
        self.op(self.text_op(PAGE_W - M, top, self.header, HEADER_SIZE, color="0.4 g", right=True))
        self.y = PAGE_H - M - 8

    def op(self, s: str):
        if s:
            self.pages[-1].append(s)

    def need(self, h: float):
        if self.y - h < M + 14:
            self.new_page()

    def para(self, s, size: float = 9, bold: bool = False, indent: float = 0, gap: float = 2, color: str = "0 g"):
        lead = size * 1.25
        for line in wrap(str(s), PAGE_W - 2 * M - indent, size, bold):
            self.need(lead)
            self.y -= lead
            self.op(self.text_op(M + indent, self.y + 2, line, size, bold, color=color))
        self.y -= gap

    def pair(self, k: str, v, key_w: float = 150, size: float = 8.5):
        """A key and its value side by side; each wraps in its own column."""
        keys = wrap(str(k), key_w - 6, size, True)
        lines = wrap(str(v), PAGE_W - 2 * M - key_w, size)
        lead = size * 1.25
        for i in range(max(len(keys), len(lines))):
            self.need(lead)
            self.y -= lead
            if i < len(keys):
                self.op(self.text_op(M, self.y + 2, keys[i], size, True))
            if i < len(lines):
                self.op(self.text_op(M + key_w, self.y + 2, lines[i], size))
        self.y -= 1.5

    def rule(self):
        self.need(8)
        self.y -= 4
        self.op(f"0.82 G 0.5 w {M:.1f} {self.y:.1f} m {PAGE_W - M:.1f} {self.y:.1f} l S")
        self.y -= 4

    def bytes(self) -> bytes:
        objs: list[bytes] = []

        def add(b: bytes) -> int:
            objs.append(b)
            return len(objs)

        f1 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
        f2 = add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
        xo = b""
        if self.logo:
            lw, lh, rgb = self.logo
            data = zlib.compress(rgb, 6)  # small: at most 600 x 600
            im = add(b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB "
                     b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n" % (lw, lh, len(data))
                     + data + b"\nendstream")
            xo = b" /XObject << /Logo %d 0 R >>" % im
        res = add(b"<< /Font << /F1 %d 0 R /F2 %d 0 R >>%s >>" % (f1, f2, xo))
        pages_id = len(objs) + 1 + 2 * len(self.pages)  # after every page and its content
        kids = []
        n = len(self.pages)
        for i, ops in enumerate(self.pages, 1):
            foot = self.text_op(PAGE_W - M, 22, f"page {i} of {n}", 7, color="0.4 g", right=True)
            body = zlib.compress("\n".join([*ops, foot]).encode("latin-1"), 6)
            c = add(b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(body) + body + b"\nendstream")
            kids.append(add(b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %d %d] /Resources %d 0 R /Contents %d 0 R >>"
                            % (pages_id, PAGE_W, PAGE_H, res, c)))
        assert len(objs) + 1 == pages_id
        add(b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), n))
        cat = add(b"<< /Type /Catalog /Pages %d 0 R >>" % pages_id)
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offs = []
        for i, o in enumerate(objs, 1):
            offs.append(len(out))
            out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
        out += b"".join(b"%010d 00000 n \n" % o for o in offs)
        out += b"trailer\n<< /Size %d /Root %d 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, cat, xref)
        return bytes(out)


# ------------------------------------------------------------------ the logo

def decode_png(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, RGB bytes) from a PNG of 8 bits per channel (grey, RGB, grey+alpha, RGBA or a palette),
    not interlaced; transparency is laid on white. Anything else is a LogoError in plain words."""
    if len(data) > LOGO_MAX_BYTES:
        raise LogoError(f"the logo is too large: at most {LOGO_MAX_BYTES // 1024} KB")
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise LogoError("the logo must be a PNG")
    pos, ihdr, idat, plte, trns = 8, None, bytearray(), None, None
    try:
        while pos + 8 <= len(data):
            n, kind = struct.unpack(">I4s", data[pos:pos + 8])
            chunk = data[pos + 8:pos + 8 + n]
            if len(chunk) != n:
                raise LogoError("the PNG is cut short")
            pos += 12 + n
            if kind == b"IHDR":
                ihdr = struct.unpack(">IIBBBBB", chunk)
            elif kind == b"PLTE":
                plte = chunk
            elif kind == b"tRNS":
                trns = chunk
            elif kind == b"IDAT":
                idat += chunk
            elif kind == b"IEND":
                break
        else:
            raise LogoError("the PNG is cut short")
        if not ihdr:
            raise LogoError("the PNG has no header")
        w, h, depth, ctype, _comp, _filt, interlace = ihdr
        if not (0 < w <= LOGO_MAX_SIDE and 0 < h <= LOGO_MAX_SIDE):
            raise LogoError(f"the logo must be at most {LOGO_MAX_SIDE} pixels a side")
        if depth != 8 or interlace or ctype not in (0, 2, 3, 4, 6):
            raise LogoError("save the logo as a PNG with 8 bits per channel, not interlaced")
        if ctype == 3 and not plte:
            raise LogoError("the PNG's palette is missing")
        ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
        stride = w * ch
        d = zlib.decompressobj()
        raw = d.decompress(bytes(idat), h * (stride + 1) + 1)
        if len(raw) != h * (stride + 1):
            raise LogoError("the PNG's image data is the wrong size")
    except (struct.error, zlib.error):
        raise LogoError("the PNG could not be read") from None
    rows, prev = [], bytearray(stride)
    for y in range(h):
        ft, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - ch] if i >= ch else 0
            b, c = prev[i], (prev[i - ch] if i >= ch else 0)
            if ft == 1:
                line[i] = (line[i] + a) & 255
            elif ft == 2:
                line[i] = (line[i] + b) & 255
            elif ft == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            elif ft != 0:
                raise LogoError("the PNG could not be read")
        rows.append(line)
        prev = line
    out = bytearray()
    for line in rows:
        for x in range(w):
            if ctype == 3:
                k = line[x]
                if 3 * k + 3 > len(plte):
                    raise LogoError("the PNG's palette is too short")
                r, g, b = plte[3 * k:3 * k + 3]
                al = trns[k] if trns and k < len(trns) else 255
            elif ctype in (0, 4):
                r = g = b = line[x * ch]
                al = line[x * ch + 1] if ctype == 4 else 255
            else:
                r, g, b = line[x * ch:x * ch + 3]
                al = line[x * ch + 3] if ctype == 6 else 255
            out += bytes(((v * al + 255 * (255 - al)) // 255) for v in (r, g, b))
    return w, h, bytes(out)


def logo(app) -> dict | None:
    """The logo as uploaded (png) and as decoded once at upload (width, height, rgb): exports never decode it."""
    with app.pool.connection() as conn:
        row = conn.execute("SELECT png, width, height, rgb, set_by, set_at FROM report_logo WHERE id = 1").fetchone()
    if not row:
        return None
    return {"png": bytes(row[0]), "width": row[1], "height": row[2], "rgb": bytes(row[3]), "set_by": row[4],
            "set_at": row[5]}


def set_logo(app, png: bytes, who: str) -> dict:
    w, h, rgb = decode_png(png)
    with app.pool.connection() as conn:
        conn.execute("INSERT INTO report_logo (id, png, width, height, rgb, set_by, set_at) VALUES (1, ?, ?, ?, ?, ?, ?) "
                     "ON CONFLICT (id) DO UPDATE SET png = excluded.png, width = excluded.width, height = "
                     "excluded.height, rgb = excluded.rgb, set_by = excluded.set_by, set_at = excluded.set_at",
                     (png, w, h, zlib.compress(rgb, 6), who, time.time()))
    return {"width": w, "height": h, "bytes": len(png)}


# ------------------------------------------------------------------ the document

def render(app, m: dict) -> bytes:
    lg = logo(app)
    decoded = None
    if lg:
        try:
            rgb = zlib.decompressobj().decompress(lg["rgb"], 3 * LOGO_MAX_SIDE * LOGO_MAX_SIDE + 1)
            if len(rgb) == 3 * lg["width"] * lg["height"] and 0 < max(lg["width"], lg["height"]) <= LOGO_MAX_SIDE:
                decoded = (lg["width"], lg["height"], rgb)
        except zlib.error:
            decoded = None  # a stored logo that doesn't read (or a newer limit) is left off, never fatal
    sites = ", ".join(s["dis"] for s in m["chosen"]) or "no sites"
    doc = Doc(header(m), "; ".join(m["provisional"]) or None, decoded)
    # the cover
    if decoded:
        lw, lh, _ = decoded
        s = min(160 / lw, 48 / lh)
        doc.op(f"q {lw * s:.2f} 0 0 {lh * s:.2f} {M:.1f} {doc.y - lh * s:.2f} cm /Logo Do Q")
        doc.y -= lh * s + 10
    doc.para("Findings log", 18, True, gap=4)
    doc.para(sites, 11, gap=8)
    if m["provisional"]:
        doc.para("PROVISIONAL: these figures may still change", 11, True, color="0.8 0.1 0.1 rg", gap=2)
        for why in m["provisional"]:
            doc.para(f"- {why}", 8.5, indent=10, gap=1)
        doc.y -= 6
    for k, v in m["cover"]:
        if k != "Status":
            doc.pair(k, v)
    doc.pair("This file", "the same records as the spreadsheet export and the screen, as of the date above; each "
             "snapshot's checksum below was checked against its stored body when this file was made")
    # the log, one finding at a time
    charts = 0
    for r in m["rows"]:
        doc.new_page()
        charts += _finding(doc, r, r["charted"])
    # not judged
    doc.new_page()
    doc.para("Not judged", 14, True, gap=4)
    doc.para("Every unit and rule that could not be judged, with the reason and what is missing.", 8.5, gap=6)
    if not m["not_judged"]:
        doc.para("Nothing: every unit reporting and checked by a rule at the time of export.", 9)
    for site, what, reason, since, *_code in m["not_judged"]:
        doc.pair(f"{what}", f"{reason} (since {since}){'; ' + site if len(m['chosen']) > 1 else ''}")
    if m["cut"]:
        doc.para(f"Stopped at {findings_export.MAX_FINDINGS:,} findings: export one site or one state at a time for "
                 "the rest.", 9, True)
    if doc.replaced:
        doc.para("Some text holds characters this PDF's font cannot print; they show as \"?\". The spreadsheet "
                 "export has the exact text.", 8, color="0.4 g")
    return doc.bytes()


def _finding(doc: Doc, r: dict, draw: bool) -> int:
    full, first, after, cells = r["full"], r["first"], r["after"], r["cells"]
    col = {n: cells[i] for i, (n, _w) in enumerate(findings_export.COLUMNS)}
    doc.para(f"{full['ref']}  {full['title']}", 13, True, gap=1)
    doc.para(f"{full['equip_dis']} · {col['Location']} · {full['class']} · {full['state_word']}", 9, gap=6)
    if full.get("withheld"):  # #408: kept in the log as a record, with no advice and no cost
        doc.para(full["withheld"], 8.5, color="0.8 0.1 0.1 rg", bold=True)
    drawn = 0
    for label, snap in (("Evidence", first), ("After the fix", after)):
        if not snap:
            why = fx.no_chart_why(full, label)  # an unlinked snapshot is never drawn: said in words instead
            if why:
                doc.para(why, 8.5, color="0.8 0.1 0.1 rg", bold=True)
            continue
        if not snap.get("series") or not (snap.get("window") or {}).get("start"):
            if label == "Evidence":
                doc.para("No chart: no points were recorded with this finding.", 8.5, color="0.4 g")
            continue
        if not draw:
            doc.para(f"{label} chart left out: more than {MAX_CHARTS} charts; " + (
                "the spreadsheet export holds its samples." if r.get("in_evidence") == "all" else
                "the spreadsheet export holds the first of its samples (its evidence rows are capped)."
                if r.get("in_evidence") == "part" else
                "its samples are past the spreadsheet's evidence rows too: export one site or one state at a time."),
                8.5)
            continue
        doc.need(190)
        doc.para(f"{label} chart (frozen {snap.get('captured_at_local') or ''})", 9, True, gap=2)
        h = 150
        doc.op(findings_chart.pdf_ops(snap, M, doc.y - h, PAGE_W - 2 * M, h, doc.text_op))
        doc.y -= h + 4
        for line in findings_chart.legend(snap):
            doc.para(line, 7.5, gap=0, color="0.25 g")
        doc.y -= 4
        drawn = 1
    doc.rule()
    for n, _w in findings_export.COLUMNS:
        if n in ("Number", "Name", "Chart", "After-fix chart", "Evidence checksum (SHA-256)"):
            continue
        v = col[n]
        doc.pair(n, v)  # str() of each figure, as the spreadsheet writes it: never rounded for print
    doc.rule()
    doc.para("Frozen evidence", 9, True, gap=2)
    for s in full["snapshots"]:
        ok = s.get("intact", True)
        doc.para(f"{s['kind']} snapshot {s['id']}, {fx.local(s['at'], full['tz'])}, by {s.get('who') or 'Baler'}: "
                 f"SHA-256 {s['checksum']} {'(checked: matches its body)' if ok else '(DOES NOT MATCH ITS BODY)'}",
                 7.5, gap=1, color="0 g" if ok else "0.8 0.1 0.1 rg", bold=not ok)
    for s in full.get("unlinked_evidence") or []:
        ok = s.get("intact", True)
        doc.para(f"{s['kind']} snapshot {s['id']}, {fx.local(s['at'], full['tz'])}, by {s.get('who') or 'Baler'}: "
                 f"SHA-256 {s['checksum']} {'' if ok else '(DOES NOT MATCH ITS BODY) '}({s['unlinked'].upper()})",
                 7.5, gap=1, color="0.8 0.1 0.1 rg", bold=True)
    doc.y -= 4
    if full["history"]:
        doc.para("History", 9, True, gap=2)
        for e in full["history"]:
            frm, to = fx.WORDS.get(e.get("from") or "", e.get("from")), fx.WORDS.get(e.get("to") or "", e.get("to"))
            change = f" ({frm} to {to})" if frm and to and frm != to else ""
            note = fx.says_text(e)
            doc.para(f"{e['at_local']}  {e['who']}: {e.get('what') or e['action']}{change}{': ' + note if note else ''}",
                     7.5, gap=0.5)
    return drawn


def build(app, claims: dict, site: str | None, state: str = "all", now: float | None = None) -> tuple[bytes, str]:
    with findings_export.one_at_a_time():
        m = findings_export.model(app, claims, site, state, now)
        return render(app, m), findings_export.file_name(m, "pdf")


def register(app) -> None:
    from baler.single import access
    from baler.single.app import BadRequest, json_body, require, send_json

    def _download(h, data: bytes, name: str, ctype: str):
        from urllib.parse import quote

        h.send_response(200)
        h._baler_sent = True
        h.send_header("Content-Type", ctype)
        ascii_name = "".join(c if (c.isascii() and c.isalnum()) or c in "-._" else "-" for c in name)
        h.send_header("Content-Disposition", f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}")
        h.send_header("Content-Length", str(len(data)))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.end_headers()
        h.wfile.write(data)

    @app.route("GET", "/findings/export.pdf")
    def export_pdf(h, app, path, query, body):
        claims = require(h, app)
        if not claims:
            return
        state = (query.get("state") or ["all"])[0]
        if state not in ("all", "open", "closed"):
            send_json(h, 400, {"error": "state is all, open or closed"})
            return
        try:
            data, name = build(app, claims, (query.get("site") or [None])[0], state)
        except access.NotFound as exc:
            send_json(h, 404, {"error": str(exc)})
            return
        except findings_export.Busy as exc:
            send_json(h, 503, {"error": str(exc)})
            return
        _download(h, data, name, "application/pdf")

    @app.route("GET", "/findings/logo")
    def get_logo(h, app, path, query, body):
        if not require(h, app):
            return
        got = logo(app)
        if not got:
            send_json(h, 404, {"error": "no logo set: an admin can add one for the PDF"})
            return
        h.send_response(200)
        h._baler_sent = True
        h.send_header("Content-Type", "image/png")
        h.send_header("Content-Length", str(len(got["png"])))
        h.send_header("Cache-Control", "no-store")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Content-Security-Policy", "default-src 'none'")
        h.end_headers()
        h.wfile.write(got["png"])

    @app.route("POST", "/findings/logo")
    def put_logo(h, app, path, query, body):
        claims = require(h, app, "admin")
        if not claims:
            return
        req = json_body(h)
        raw = req.get("png")
        if not isinstance(raw, str):
            raise BadRequest("png must be the PNG file, base64-encoded")
        try:
            png = base64.b64decode(raw, validate=True)
        except ValueError:
            raise BadRequest("png must be the PNG file, base64-encoded") from None
        try:
            out = set_logo(app, png, fx.actor_of(app, claims)["who"])
        except LogoError as exc:
            send_json(h, 400, {"error": str(exc)})
            return
        send_json(h, 200, out)

    @app.route("DELETE", "/findings/logo")
    def delete_logo(h, app, path, query, body):
        if not require(h, app, "admin"):
            return
        with app.pool.connection() as conn:
            conn.execute("DELETE FROM report_logo WHERE id = 1")
        send_json(h, 200, {"logo": None})
