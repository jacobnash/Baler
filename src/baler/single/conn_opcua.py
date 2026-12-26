"""OPC UA connector (baler.single.fieldconn): variables of an OPC UA server read into points.

Settings: `url` (opc.tcp://host:4840/path), `username` (optional; the password is a secret), `items`
(`node id | point | unit`, e.g. `ns=2;s=AHU1.SAT | ahu1-sat | °F`), `history` (default on).

Each poll reads every item's value with its source timestamp. Where the server keeps the variable's
history (HistoryRead), every value since the last one held is read instead (at most HISTORY_CAP a node
a poll, oldest first; the next poll carries on), so an outage or a restart leaves no gap; a server that doesn't keep it gets the current value, written only when its source
timestamp is newer than the last held (nothing twice). A node that can't be read is a warning on the
connection; the others are still read. Reads only: nothing is written to the server.

Security: SecurityPolicy None, anonymous or user name and password. Servers that require signed or
encrypted sessions (certificates) aren't supported yet. Needs asyncua (`pip install 'baler[opcua]'`)."""

from __future__ import annotations

import asyncio
import importlib.util
from datetime import datetime, timezone
from typing import ClassVar

from baler.single import fieldconn

TIMEOUT = 10.0
MAX_BROWSE = 500
HISTORY_CAP = 10000  # values a node a poll from its history; the next poll carries on from the watermark
# what says the server keeps no history for a node (for good, until the connection is saved again);
# any other error reading history is a warning, and the node is tried again next poll
NO_HISTORY = ("BadHistoryOperationUnsupported", "BadServiceUnsupported", "BadNotImplemented", "BadNotSupported")


def _client(s, secrets):
    from asyncua import Client

    c = Client(s["url"], timeout=TIMEOUT)
    if s.get("username"):
        c.set_user(s["username"])
        c.set_password(secrets.get("password") or "")
    return c


def _node(client, address: str):
    from asyncua import ua

    try:
        return client.get_node(ua.NodeId.from_string(address))
    except Exception as exc:  # noqa: BLE001 - the library's own words for a malformed id
        raise ValueError(f"{address!r} isn't a node id (ns=2;s=Name, ns=2;i=7, i=2258): {exc}") from None


def _plain(v):
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if hasattr(v, "Text"):  # LocalizedText
        return v.Text
    return str(v)


def _epoch(dv) -> float:
    ts = dv.SourceTimestamp or dv.ServerTimestamp
    if ts is None:
        return datetime.now(timezone.utc).timestamp()
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)  # OPC UA times are UTC
    return ts.timestamp()


def _good(dv) -> bool:
    return dv.StatusCode is None or dv.StatusCode.is_good()


class OPCUA:
    kind, title = "opcua", "OPC UA"
    secrets = ("password",)
    target = ("url",)
    scope = ("url", "items")
    fields: ClassVar[list[dict]] = [
        {"name": "url", "label": "Endpoint", "type": "text", "placeholder": "opc.tcp://10.0.0.20:4840"},
        {"name": "username", "label": "User (optional)", "type": "text"},
        {"name": "password", "label": "Password", "type": "secret"},
        {"name": "items", "label": "Nodes (node id | point | unit)", "type": "lines",
         "placeholder": "ns=2;s=AHU1.SAT | ahu1-sat | °F"},
        {"name": "history", "label": "Read the server's history to fill gaps", "type": "bool", "default": True},
    ]

    @staticmethod
    def available():
        return None if importlib.util.find_spec("asyncua") else "needs pip install 'baler[opcua]'"

    def check(self, s: dict) -> dict:
        url = str(s.get("url") or "").strip()
        if not url.startswith("opc.tcp://"):
            raise ValueError("url is the server's endpoint, opc.tcp://host:port[/path]")
        fieldconn.no_password_in(url)
        out = {"url": url, "username": str(s.get("username") or "").strip(),
               "history": s.get("history", True) is not False}
        out["items"] = fieldconn.items(s.get("items") or [])
        if not out["items"]:
            raise ValueError("list the nodes to read (browse the server to find them)")
        return out

    def _run(self, coro):
        if importlib.util.find_spec("asyncua") is None:
            raise RuntimeError("asyncua isn't installed: pip install 'baler[opcua]'")
        return asyncio.run(coro)

    # --- test
    def test(self, s, secrets) -> dict:
        async def go():
            async with _client(s, secrets) as c:
                sample = []
                for it in s["items"][:10]:
                    try:
                        dv = await _node(c, it["address"]).read_data_value()
                        sample.append({"point": it["point"], "value": _plain(dv.Value.Value if dv.Value else None),
                                       "status": dv.StatusCode.name if dv.StatusCode else "Good"})
                    except Exception as exc:  # noqa: BLE001 - shown per node
                        sample.append({"point": it["point"], "error": f"{type(exc).__name__}: {exc}"[:200]})
                return sample

        sample = self._run(go())
        bad = sum("error" in x for x in sample)
        return {"detail": f"connected; {len(sample) - bad} of {len(sample)} node(s) read", "sample": sample}

    # --- poll
    def poll(self, s, secrets, state) -> tuple[list, dict]:
        wm: dict = dict(state.get("wm") or {})
        no_history: set = set(state.get("no_history") or [])
        out, errors = [], {}

        async def one(c, it):
            node, p = _node(c, it["address"]), it["point"]
            since = wm.get(p)
            got = []
            if s["history"] and since is not None and p not in no_history:
                from asyncua import ua

                try:
                    start = datetime.fromtimestamp(since, timezone.utc)
                    got = list(await node.read_raw_history(start, datetime.now(timezone.utc), numvalues=HISTORY_CAP,
                                                           return_bounds=False))
                except ua.UaStatusCodeError as exc:
                    if type(exc).__name__ not in NO_HISTORY:
                        raise  # transient: a warning, no current value (it would step over the gap), tried next poll
                    no_history.add(p)  # not historized here: current values from now on
                    got = None
            if not got:
                got = [await node.read_data_value()]
            for dv in got:
                if not _good(dv) or dv.Value is None:
                    continue
                ts = _epoch(dv)
                if since is not None and ts <= since:
                    continue
                out.append((p, _plain(dv.Value.Value), ts, it["unit"]))
                wm[p] = max(wm.get(p, ts), ts)

        async def go():
            async with _client(s, secrets) as c:
                for it in s["items"]:
                    try:
                        await one(c, it)
                    except (ConnectionError, OSError, asyncio.TimeoutError):
                        raise
                    except Exception as exc:  # noqa: BLE001 - one node: a warning, the others are still read
                        errors[it["point"]] = f"{type(exc).__name__}: {exc}"[:200]

        self._run(go())
        if errors and len(errors) == len(s["items"]):
            raise RuntimeError("no node could be read: " + "; ".join(f"{k}: {v}" for k, v in errors.items())[:400])
        new = {**state, "wm": wm, "no_history": sorted(no_history)}
        if errors:
            new["errors"] = errors
        return out, new

    # --- identification (fieldconn.identify, a point's first sight)
    def describe(self, s, secrets, addresses: dict[str, str]) -> dict[str, dict]:
        """{uri: tags} from each node's own attributes: DisplayName (navName), BrowseName (srcObject),
        Description, the EngineeringUnits property's unit (srcUnit), and the state names of a two-state
        or multi-state variable (TrueState/FalseState, EnumStrings or EnumValues: enum)."""
        async def attrs(c, address):
            node, out = _node(c, address), {}
            for tag, read in (("navName", node.read_display_name), ("srcDescription", node.read_description)):
                try:
                    v = _plain(await read())
                    if v:
                        out[tag] = str(v)
                except Exception:  # noqa: BLE001, S112 - an attribute the server doesn't give is left out
                    continue
            try:
                out["srcObject"] = (await node.read_browse_name()).to_string()
            except Exception:  # noqa: BLE001, S110
                pass
            props = {}
            try:
                for k in await node.get_properties():
                    props[(await k.read_browse_name()).Name] = k
            except Exception:  # noqa: BLE001, S110
                pass
            try:
                if "EngineeringUnits" in props:
                    eu = await props["EngineeringUnits"].read_value()
                    unit = _plain(getattr(eu, "DisplayName", None))
                    if unit:
                        out["srcUnit"] = str(unit)
                states = []
                if "TrueState" in props and "FalseState" in props:
                    states = [_plain(await props["FalseState"].read_value()), _plain(await props["TrueState"].read_value())]
                elif "EnumStrings" in props:
                    states = [_plain(x) for x in await props["EnumStrings"].read_value()]
                elif "EnumValues" in props:
                    states = [_plain(getattr(x, "DisplayName", x)) for x in await props["EnumValues"].read_value()]
                if any(states):
                    out["enum"] = ",".join(str(x or "") for x in states)
            except Exception:  # noqa: BLE001, S110
                pass
            return out

        async def go():
            async with _client(s, secrets) as c:
                return {u: await attrs(c, a) for u, a in addresses.items()}

        return self._run(go())

    # --- browse
    def browse(self, s, secrets, at) -> list[dict]:
        from asyncua import ua

        async def go():
            async with _client(s, secrets) as c:
                node = _node(c, at) if at else c.nodes.objects
                kids = (await node.get_children())[:MAX_BROWSE]
                out = []
                for k in kids:
                    cls = await k.read_node_class()
                    row = {"address": k.nodeid.to_string(), "name": (await k.read_browse_name()).Name,
                           "class": cls.name}
                    if cls == ua.NodeClass.Variable:
                        try:
                            dv = await k.read_data_value()
                            row["value"] = _plain(dv.Value.Value if dv.Value else None)
                        except Exception as exc:  # noqa: BLE001 - shown on the row
                            row["error"] = str(exc)[:200]
                    out.append(row)
                return out

        return self._run(go())


DRIVER = OPCUA()
