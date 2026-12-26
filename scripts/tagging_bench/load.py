"""Load a raw tagging-bench dataset (tagging-work/RAW-FORMAT.md) into a single-node data directory, the way
Baler's connectors bring points in.

    python scripts/tagging_bench/load.py DATASET_DIR DATA_DIR [--mode today|full]

mode `today`: what the connectors carry at single-node 4223edd -
  * BACnet (through Windrow): one equip per device (Windrow's connection prefix), points with Windrow's
    token tagger's markers (bacnet_tagger.py, from the Windrow checkout WINDROW_TAGGER names), bacnetObjectType, the unit
    Windrow maps, dis = the object name;
  * everything else (oBIX/Niagara, SQL, Modbus...): a raw point and its history, nothing else; the
    history's label is the point name and its unit is what the driver passed.
mode `full`: the same, plus the identification fields the connectors carry after this branch (navName,
  srcPath, srcDescription, srcDevice, srcDeviceId, srcObject, srcUnit, srcKind, srcSite, enum, writable).

Either way each site is made once (an operator maps a connection to a site: one decision, before and after).
Truth never goes in.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pandas as pd

# Windrow's src/windrow/bacnet_tagger.py, from a Windrow checkout (BACnet sites only)
WINDROW_TAGGER = os.environ.get("WINDROW_TAGGER", "")


def _slug(text) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text)).strip("_") or "x"


def _windrow():
    if not WINDROW_TAGGER or not Path(WINDROW_TAGGER).is_file():
        raise SystemExit("set WINDROW_TAGGER to a Windrow checkout's src/windrow/bacnet_tagger.py")
    spec = importlib.util.spec_from_file_location("wr_bacnet_tagger", WINDROW_TAGGER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, mod.load_default_rules()


def site_uri(name: str) -> str:
    return f"urn:site:bench/{_slug(name).lower()}"


def point_uri(ds: str, p: dict) -> str:
    return f"urn:point:{p['source']}/{_slug(ds)}/{_slug(p['key'])}"


def load(dataset: str | Path, app, mode: str = "today") -> dict:
    import openhay as oh
    from rdflib import RDF, Literal, URIRef

    from baler import ingest, record_edit
    from baler.single import history, tagvocab
    from baler.store import TD

    d = Path(dataset)
    ds = d.name
    pts = [json.loads(x) for x in (d / "points.jsonl").read_text().splitlines() if x.strip()]
    his = pd.read_parquet(d / "history.parquet")
    truth = json.loads((d / "truth.json").read_text())
    wr, rules = _windrow()
    sites = {}
    for name, s in truth["sites"].items():  # the site an operator maps the connection to
        uri = site_uri(name)
        if not record_edit.exists(app.store, uri):
            tz = s["tz"].split("/")[-1]
            record_edit.create_record(app.store, "site", uri, {"dis": name, "tags": {"tz": tz}})
        sites[name] = uri
    triples = []
    uris = {}
    for p in pts:
        uri = point_uri(ds, p)
        uris[p["key"]] = uri
        node = URIRef(uri)
        triples += [(node, RDF.type, TD.RawPoint), (node, TD.sourceTopic, Literal(uri[len("urn:point:"):]))]
        tags: dict = {}
        if p["source"] == "bacnet":
            obj = f"{p.get('object_type') or ''},{p.get('instance') or ''}"
            point = {"label": p["name"], "object_identifier": obj, "description": p.get("description")}
            tags.update(wr.tag_point(point, rules))
            if p.get("object_type"):
                tags["bacnetObjectType"] = p["object_type"]
            if p.get("state_text"):
                tags["bacnetStateText"] = json.dumps(p["state_text"])
            u = wr.haystack_unit(p.get("unit"))
            if u:
                tags["unit"] = u
            tags["dis"] = p["name"]
        if mode == "full":
            tags["navName"] = p["name"]
            for k, tag in (("path", "srcPath"), ("description", "srcDescription"), ("unit", "srcUnit"),
                           ("kind", "srcKind")):
                if p.get(k):
                    tags[tag] = str(p[k])
            if p.get("dis"):
                tags["dis"] = p["dis"]
            if p.get("device"):
                tags["srcDevice"] = p["device"]["name"]
                if p["device"].get("instance") is not None:
                    tags["srcDeviceId"] = float(p["device"]["instance"])
            if p.get("object_type"):
                tags["srcObject"] = f"{p['object_type']}:{p.get('instance')}"
            if p.get("state_text"):
                tags["enum"] = ",".join(p["state_text"])
            if p.get("facets"):
                tags["srcFacets"] = json.dumps(p["facets"])
            tags["srcSite"] = p["site"]
            if p.get("writable"):
                tags["writable"] = True
            u = tagvocab.unit_of(p.get("unit"))
            if u and "unit" not in tags:
                tags["unit"] = u
            if p.get("kind"):
                tags["kind"] = p["kind"]
        for tag, v in tags.items():
            triples += [(node, pr, o) for pr, o in ingest._tag_triples(tag, True if v is True else v)] \
                if v is not True else [(node, ingest.HAYSTACK.hasTag, Literal(tag))]
        if p["source"] == "bacnet" and p.get("device"):  # Windrow: an equip per connection (device)
            prefix = f"bacnet/{_slug(ds)}/{_slug(p['device']['name'])}"
            equ = URIRef(f"urn:equip:{prefix}")
            triples += [(equ, ingest.HAYSTACK.hasTag, Literal("equip")),
                        (equ, ingest.HAYSTACK.dis, Literal(p["device"]["name"])),
                        (node, ingest.BRICK.isPointOf, equ), (equ, ingest.BRICK.hasPoint, node)]
    app.store.add_many(triples)
    by_key = {p["key"]: p for p in pts}
    n = 0
    with app.pool.connection() as conn:
        for key, g in his.groupby("key", sort=False):
            p = by_key[key]
            unit = (wr.haystack_unit(p.get("unit")) if p["source"] == "bacnet" else p.get("unit")) or None
            label = p["name"]
            rows = []
            texts = g["text"].tolist()
            for ms, num, text in zip(g["ts"].tolist(), g["num"].tolist(), texts):
                if text is not None and not (isinstance(text, float)):
                    v = text
                elif p["kind"] == "Bool":
                    v = bool(num > 0.5)
                else:
                    v = float(num)
                rows.append((uris[key], v, int(ms), unit, label))
            n += history.write_point_values(conn, rows)
    del oh
    return {"points": len(pts), "samples": n, "sites": sites}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset")
    ap.add_argument("data")
    ap.add_argument("--mode", default="today", choices=("today", "full"))
    a = ap.parse_args(argv)
    from baler.single.app import App

    app = App(a.data)
    try:
        print(load(a.dataset, app, a.mode))
    finally:
        app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
