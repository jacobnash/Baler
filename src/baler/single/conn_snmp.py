"""SNMP connector (baler.single.fieldconn): OIDs of an SNMP agent read into points.

Settings: `host`, `port` (161), `items` (`oid | point | unit`); an OID ending in `.*` is a subtree
walked on every poll, each object under it a point named `<point>.<the rest of its OID>` (e.g.
`1.3.6.1.2.1.2.2.1.10.* | if-in-octets` gives if-in-octets.1, if-in-octets.2). The community is a
secret. SNMP v2c; v1 and v3 aren't supported yet.

SNMP keeps no history and no timestamps: a poll writes each value at the time it was read (UTC),
once, so polls never repeat a sample, and a time the agent couldn't be reached has no samples (there
is nothing to fill it from). Counters are written as read (not as rates). An OID the agent doesn't
have is a warning on the connection; the others are still read. Reads only (GET, GETNEXT): no SET.
Needs pysnmp (`pip install 'baler[snmp]'`)."""

from __future__ import annotations

import asyncio
import importlib.util
import re
import time
from typing import ClassVar

from baler.single import fieldconn

_OID = re.compile(r"^\.?\d+(\.\d+)+$")
BATCH = 20
MAX_WALK = 2000
NUMERIC = ("Integer", "Integer32", "Unsigned32", "Gauge32", "Counter32", "Counter64", "TimeTicks")


def _plain(v):
    name = type(v).__name__
    if name in NUMERIC:
        return int(v)
    if name in ("NoSuchObject", "NoSuchInstance", "EndOfMibView", "Null"):
        return None
    if name == "OctetString":
        raw = bytes(v)
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return v.prettyPrint()
    return v.prettyPrint()


def _missing(v) -> str | None:
    name = type(v).__name__
    return {"NoSuchObject": "no such object", "NoSuchInstance": "no such instance",
            "EndOfMibView": "end of the MIB"}.get(name)


class SNMP:
    kind, title = "snmp", "SNMP"
    secrets = ("community",)
    target = ("host", "port")
    scope = ("host", "port", "items")
    fields: ClassVar[list[dict]] = [
        {"name": "host", "label": "Agent", "type": "text", "placeholder": "10.0.0.31"},
        {"name": "port", "label": "UDP port", "type": "number", "placeholder": "161"},
        {"name": "community", "label": "Community", "type": "secret"},
        {"name": "items", "label": "OIDs (oid | point | unit; oid.* walks a table)", "type": "lines",
         "placeholder": "1.3.6.1.2.1.33.1.2.4.0 | ups-charge | %"},
    ]

    @staticmethod
    def available():
        return None if importlib.util.find_spec("pysnmp") else "needs pip install 'baler[snmp]'"

    def check(self, s: dict) -> dict:
        host = str(s.get("host") or "").strip()
        if not host or any(c in host for c in "/ :@"):
            raise ValueError("host is the agent's address or name (no port: that is its own field)")
        port = int(s.get("port") or 161)
        if not 1 <= port <= 65535:
            raise ValueError("port is 1 to 65535")
        its = fieldconn.items(s.get("items") or [])
        if not its:
            raise ValueError("list the OIDs to read")
        for it in its:
            oid = it["address"].removesuffix(".*")
            if not _OID.match(oid):
                raise ValueError(f"{it['address']!r} isn't a numeric OID (e.g. 1.3.6.1.2.1.1.3.0, or 1.3.6.1.2.1.2.2.1.10.*)")
            it["address"] = oid.lstrip(".") + (".*" if it["address"].endswith(".*") else "")
        return {"host": host, "port": port, "items": its,
                "timeout": float(s.get("timeout") or 2.0), "retries": int(s.get("retries") if s.get("retries") is not None else 1)}

    # --- the agent
    def _run(self, s, secrets, fn):
        if importlib.util.find_spec("pysnmp") is None:
            raise RuntimeError("pysnmp isn't installed: pip install 'baler[snmp]'")
        from pysnmp.hlapi.v3arch import asyncio as h

        async def go():
            eng = h.SnmpEngine()
            try:
                target = await h.UdpTransportTarget.create((s["host"], s["port"]), timeout=s["timeout"], retries=s["retries"])
                return await fn(h, eng, h.CommunityData(secrets.get("community") or "public", mpModel=1), target)
            finally:
                eng.close_dispatcher()

        return asyncio.run(go())

    @staticmethod
    async def _get(h, eng, auth, target, oids: list[str]) -> dict[str, object]:
        """{oid: value} for `oids`, BATCH a request; a missing object is an Exception value."""
        out: dict[str, object] = {}
        for i in range(0, len(oids), BATCH):
            chunk = oids[i:i + BATCH]
            err, status, index, vbs = await h.get_cmd(eng, auth, target, h.ContextData(),
                                                      *(h.ObjectType(h.ObjectIdentity(o)) for o in chunk))
            if err:
                raise ConnectionError(f"{err}")
            if status:
                raise RuntimeError(f"the agent answered {status.prettyPrint()} at {chunk[int(index) - 1] if index else '?'}")
            for o, (_, v) in zip(chunk, vbs):
                out[o] = LookupError(_missing(v)) if _missing(v) else _plain(v)
        return out

    @staticmethod
    async def _walk(h, eng, auth, target, root: str, limit: int = MAX_WALK) -> list[tuple[str, object]]:
        out = []
        async for err, status, _, vbs in h.walk_cmd(eng, auth, target, h.ContextData(),
                                                     h.ObjectType(h.ObjectIdentity(root)), lexicographicMode=False):
            if err:
                raise ConnectionError(f"{err}")
            if status:
                raise RuntimeError(f"the agent answered {status.prettyPrint()} walking {root}")
            for o, v in vbs:
                out.append((str(o), _plain(v)))
            if len(out) >= limit:
                break
        return out

    def _read(self, s, secrets, items) -> tuple[list[tuple[str, object, str | None]], dict]:
        """(point, value, unit) for each item, and {point: why} for those that couldn't be read."""
        async def fn(h, eng, auth, target):
            got, errors = [], {}
            plain = [it for it in items if not it["address"].endswith(".*")]
            values = await self._get(h, eng, auth, target, [it["address"] for it in plain]) if plain else {}
            for it in plain:
                v = values[it["address"]]
                if isinstance(v, Exception):
                    errors[it["point"]] = f"{it['address']}: {v}"
                else:
                    got.append((it["point"], v, it["unit"]))
            for it in items:
                if not it["address"].endswith(".*"):
                    continue
                root = it["address"][:-2]
                rows = await self._walk(h, eng, auth, target, root)
                if not rows:
                    errors[it["point"]] = f"{root}: nothing under it"
                for oid, v in rows:
                    got.append((f"{it['point']}.{oid[len(root) + 1:]}", v, it["unit"]))
            return got, errors

        return self._run(s, secrets, fn)

    def test(self, s, secrets) -> dict:
        got, errors = self._read(s, secrets, s["items"][:10])
        return {"detail": f"the agent answered; {len(got)} value(s)" + (f", {len(errors)} missing" if errors else ""),
                "sample": [{"point": p, "value": v} for p, v, _ in got[:20]] + [{"point": p, "error": e} for p, e in errors.items()]}

    def poll(self, s, secrets, state) -> tuple[list, dict]:
        now = time.time()
        got, errors = self._read(s, secrets, s["items"])
        if errors and not got:
            raise RuntimeError("nothing could be read: " + "; ".join(errors.values())[:400])
        new = {**state, "last": now}
        if errors:
            new["errors"] = errors
        return [(p, v, now, u) for p, v, u in got if v is not None], new

    def browse(self, s, secrets, at) -> list[dict]:
        root = str(at or "1.3.6.1.2.1.1").strip().lstrip(".")
        if not _OID.match(root):
            raise ValueError("at is a numeric OID")
        rows = self._run(s, secrets, lambda h, eng, auth, target: self._walk(h, eng, auth, target, root, 200))
        return [{"address": o, "value": v} for o, v in rows]


DRIVER = SNMP()
