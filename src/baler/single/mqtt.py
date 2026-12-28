"""Live data into single-node: an MQTT broker in the process.

Windrow (BACnet/Modbus to MQTT) and anything else that publishes Baler's
envelope point `--mqtt-host` at single-node; there is no broker to install.
The broker is amqtt (pure Python, MIT), started on a thread of its own; an
internal client takes each message under `fbf/#` and hands it to the scale
profile's own handler (`mqtt_listener.make_on_message`), so readings, batch
envelopes, tags and equips mean exactly what they mean there. The broker
delivers those messages to it in an envelope naming the account that
published (INGEST_TOPIC, below), so a site's device account is held to its
own site's records as well as its own site's topics: tags naming another
site's equipment or site by Haystack id, equipRef or siteRef are refused and
counted against it (tag_ingest._SiteGuard; `refused` on /health, by account
on GET /connectors).

Who may connect: a single-node account with the `device` role, its name
as the MQTT username and its password as the password (Windrow:
`--mqtt-username/--mqtt-password`). A device password opens the broker and
nothing else - no UI or API login - so MQTT's cleartext password, read off
a building network, is not a Baler login; operator and admin passwords are
refused here for that reason. A device may publish and subscribe under the
ingest prefix (`fbf/`) and Windrow's command tree (`cmd/`), nothing else.
Anonymous clients only while the broker listens on loopback
(BALER_MQTT_ANONYMOUS=1 allows it elsewhere, e.g. a closed network).

The broker listens on loopback unless BALER_MQTT_HOST says otherwise: a
broker on the building network is the installer's choice (in the container,
`-e BALER_MQTT_HOST=0.0.0.0 -p 1883:1883`). There is no TLS listener yet.

Measured: 8,000 msg/s at QoS 0 and 4,300 at QoS 1 through the embedded
broker on one server; a 500-point site polled every 5 s is ~100 msg/s.

    BALER_MQTT_PORT   1883; 0 turns the broker off
    BALER_MQTT_HOST   the address it listens on (default 127.0.0.1)
    BALER_MQTT_TOPIC  fbf/#
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import secrets
import selectors
import threading
import traceback
from dataclasses import dataclass

from baler.single import write_guard

# Each broker authenticates against its own app, with its own internal client and topic prefix: a Bridge
# registers here under an id and passes the id to its plugins in their config. (Dec 23: one module-wide app,
# prefix and internal password meant two apps with brokers in one process, a portfolio hub or a test run, let
# the last one started decide who could log in to every broker.)
_BRIDGES: dict = {}
_CMD_PREFIX = "cmd/"  # Windrow's command, result and status topics
# Who published (item 8a, part 6). AccountsAuth stamps the account it authenticated on the broker's session
# (ACCOUNT); the broker hands each message under the ingest topic to the internal subscriber inside an envelope
# on INGEST_TOPIC that it builds itself, naming that account. A client can't publish there (a `$` topic, and
# outside the ACL), nor make the broker name another account: the name is the one its password proved.
ACCOUNT = "baler_account"
INGEST_TOPIC = "$baler/ingest"
_REFUSED_NAMES = 200  # device accounts Bridge.refused counts by name; the rest are "(others)"
_NOBODY = "@"  # a session the broker never authenticated: refused everywhere (not a valid device site)


def _account(session) -> str | None:
    """The account a session speaks as: the one AccountsAuth authenticated (never the session's `username`,
    which amqtt overwrites from any later CONNECT with the same client id, before checking its password).
    An object that isn't a broker session (a unit test's) is taken at its username."""
    if hasattr(session, ACCOUNT):
        return getattr(session, ACCOUNT)
    try:
        from amqtt.session import Session
    except ImportError:  # pragma: no cover
        Session = ()
    return _NOBODY if isinstance(session, Session) else getattr(session, "username", None)


def _normal(user: str | None) -> str:
    from baler import auth

    return auth.normalize_email(user) if user else ""


def _frame(account: str, topic: str, data) -> bytes:
    a, t = account.encode(), topic.encode()
    return len(a).to_bytes(2, "big") + a + len(t).to_bytes(2, "big") + t + bytes(data or b"")


def _unframe(raw: bytes) -> tuple[str, str, bytes]:
    n = int.from_bytes(raw[:2], "big")
    account = raw[2:2 + n].decode()
    m = int.from_bytes(raw[2 + n:4 + n], "big")
    return account, raw[4 + n:4 + n + m].decode(), raw[4 + n + m:]


def _loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return host == "localhost"
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _prefix(topic: str) -> str:
    """`fbf/#` -> `fbf/`: the tree outside clients may use."""
    return topic.split("#", 1)[0].split("+", 1)[0]


try:  # optional: pip install baler[mqtt]
    from amqtt.plugins.base import BaseAuthPlugin, BaseTopicPlugin
except ImportError:  # pragma: no cover - the extra isn't installed
    BaseAuthPlugin = BaseTopicPlugin = None


if BaseAuthPlugin is not None:

    def _bridge_of(plugin):
        b = plugin.__dict__.get("bridge")  # bound directly (a unit test), else named in the broker's plugin config
        return b if b is not None else _BRIDGES.get(plugin._get_config_option("bridge", ""))

    class AccountsAuth(BaseAuthPlugin):
        """MQTT CONNECT checked against the accounts of this broker's own app."""

        @dataclass
        class Config:
            bridge: str = ""

        async def authenticate(self, *, session) -> bool:
            b = _bridge_of(self)
            if b is None:
                return False
            user, pw = session.username, session.password
            if isinstance(pw, bytes):
                pw = pw.decode("utf-8", "replace")
            if (user, pw) == b.internal:
                ok = True
            elif not user:
                ok = bool(b.app.mqtt_anonymous)
            else:
                ok = await asyncio.get_running_loop().run_in_executor(None, b.app.accounts.check_device, user, pw or "")
            if ok:  # the account it proved, as stored (names are kept lower case: auth.normalize_email)
                setattr(session, ACCOUNT, user if user == b.internal[0] else _normal(user))
            return bool(ok)

    class TopicAcl(BaseTopicPlugin):
        """Outside clients publish and subscribe under their own site's ingest
        prefix and command tree only; the internal client anywhere.

        A device account's site is its name after "@" (`windrow@hospital-a`).
        It may use `fbf/<site>/...` and `cmd/<site>/...` and nothing else, so
        one site's credentials can't publish another site's readings, tags or
        equipment, send it a write, or read its results (item 8a).

        A device account named without a site (no "@": the whole name was
        taken as the site, as Windrow's docs have it) keeps `cmd/<name>/...`.
        Under the ingest prefix it may publish anywhere only while the install
        has at most one site, where there is no other site to reach; with
        more, it is refused there, and the fix is an account named
        `<name>@<site>` per site. An anonymous client, allowed on loopback
        only, is trusted like the host it runs on.

        The account is the one AccountsAuth authenticated (_account), not
        the session's username."""

        @dataclass
        class Config:
            bridge: str = ""

        @classmethod
        def bound(cls, bridge):
            """An ACL checking against one bridge, outside a broker."""
            acl = cls.__new__(cls)
            acl.bridge = bridge
            return acl

        async def topic_filtering(self, *, session=None, topic=None, action=None) -> bool:
            b = _bridge_of(self)
            if b is None:
                return False
            if str(action) == "receive" and session is not None and _account(session) != _NOBODY:
                return True  # delivery of what a subscription already allowed
            ok = _verdict(b, _account(session) if session is not None else None, topic or "")
            if ok == "one_site":
                return await asyncio.get_running_loop().run_in_executor(None, b.one_site)
            return ok


def _verdict(b, user: str | None, topic: str):
    """TopicAcl's answer for `user` on `topic`: True, False, or "one_site" (allowed while the install has at most
    one Site: Bridge.one_site, which reads the graph). Also asked again at ingest, for what the broker delivers
    without asking the ACL (a client's last will)."""
    if user == _NOBODY:
        return False
    if user == b.internal[0]:
        return True
    if topic.startswith(b.prefix):
        if not user:
            return True
        if "@" in user:
            return _site_ok(user) and topic.startswith(f"{b.prefix}{device_site(user)}/")
        return "one_site"
    if not topic.startswith(_CMD_PREFIX):
        return False
    if not user:
        return True
    return _site_ok(user) and topic.startswith(f"{_CMD_PREFIX}{device_site(user)}/")


class ClientLoop:
    """Runs a paho client's network loop on its own thread with `selectors` (epoll), not
    paho's loop_start: paho's loop uses select(), which can't take a descriptor of 1024 or
    more. A process holding over 1024 open files (a busy node: SQLite, HTTP clients,
    histories) then gets a client that connects and never sends CONNECT, and ingest stops
    (Dec 23: the writes tests failed late in long suite runs). Reconnects like loop_start."""

    def __init__(self, client):
        self.client, self.sel, self.lock = client, selectors.DefaultSelector(), threading.Lock()
        self.stopping = threading.Event()
        client.on_socket_open = lambda c, u, sock: self._set(sock, selectors.EVENT_READ)
        client.on_socket_close = lambda c, u, sock: self._set(sock, 0)
        client.on_socket_register_write = lambda c, u, sock: self._set(sock, selectors.EVENT_READ | selectors.EVENT_WRITE)
        client.on_socket_unregister_write = lambda c, u, sock: self._set(sock, selectors.EVENT_READ)
        self.thread = threading.Thread(target=write_guard.machine_target("device", self._run), name="mqtt-client", daemon=True)

    def _set(self, sock, events) -> None:
        with self.lock:
            try:
                key = self.sel.get_map().get(sock)
                if not events:
                    if key is not None:
                        self.sel.unregister(sock)
                elif key is None:
                    self.sel.register(sock, events)
                elif key.events != events:
                    self.sel.modify(sock, events)
            except (ValueError, OSError, KeyError, AttributeError):  # a socket, or (no map) the selector, already closed
                pass

    def connect(self, host: str, port: int) -> ClientLoop:
        self.client.connect(host, port)  # the socket is opened here, so on_socket_open registered it
        self.thread.start()
        return self

    def _run(self) -> None:
        import paho.mqtt.client as mqtt

        wait = 1.0
        while not self.stopping.is_set():
            if self.client.socket() is None:  # dropped: reconnect, backing off as loop_start does
                if self.stopping.wait(wait):
                    return
                try:
                    self.client.reconnect()
                    wait = 1.0
                except OSError:
                    wait = min(wait * 2, 30.0)
                continue
            try:
                events = self.sel.select(1.0) if self.sel.get_map() else []
            except (OSError, ValueError):
                events = []
            for key, mask in events:
                rc = mqtt.MQTT_ERR_SUCCESS
                if mask & selectors.EVENT_READ:
                    rc = self.client.loop_read()
                if mask & selectors.EVENT_WRITE and rc == mqtt.MQTT_ERR_SUCCESS:
                    self.client.loop_write()
            self.client.loop_misc()

    def stop(self) -> None:
        self.stopping.set()
        with contextlib.suppress(Exception):
            self.client.disconnect()
        if self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(5)
        self.sel.close()


def _site_ok(username: str) -> bool:
    """A site that is one plain topic level: never empty, a wildcard or a path (`x@+` would reach every site)."""
    from baler.single.accounts import DEVICE_SITE

    return DEVICE_SITE.fullmatch(device_site(username)) is not None


def device_site(username: str) -> str:
    """The site a device account speaks for: `windrow@hospital-a` -> hospital-a."""
    return username.rsplit("@", 1)[-1]


def _controller_alarm(app, msg) -> bool:
    """A Windrow-forwarded controller alarm goes to the alarm list
    (alarms.controller_alarm); the scale profile's handler would skip it."""
    if not (msg.topic.endswith("/alarm") or "/alarms/" in msg.topic):
        return False
    import json

    from baler import bacnet_alarms
    from baler.single import alarms

    try:
        payload = json.loads(msg.payload)
    except ValueError:
        return False
    value = payload.get("value") if isinstance(payload, dict) else None
    if not bacnet_alarms.is_alarm(msg.topic, value):
        return False
    alarms.controller_alarm(app, msg.topic, value, payload.get("ts"))
    return True


class Bridge:
    """The broker plus the internal subscriber; `stats` for /health."""

    def __init__(self, app, host: str, port: int, topic: str):
        self.app, self.host, self.port, self.topic = app, host, port, topic
        self.id = secrets.token_hex(8)
        self.prefix = _prefix(topic)
        self.internal = ("baler-single-internal", secrets.token_urlsafe(24))  # this broker's own client
        self.stats = {"messages": 0, "alarms": 0, "skipped": 0, "errors": 0, "refused": 0}
        self.refused: dict[str, int] = {}  # device account -> messages refused at ingest (stats["refused"] in all)
        self._sites: tuple = (None, 0)  # (the graph's (id, generation) when counted, how many sites it had)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._broker = None
        self._client = None

    def one_site(self) -> bool:
        """At most one site in the graph: a device account named without a site may then publish anywhere under
        the ingest prefix, as before item 8a. Counted again only when the graph has changed."""
        store = self.app.store
        key = (id(store), getattr(store, "generation", None))
        if self._sites[0] != key or key[1] is None:
            from baler import sparql_terms as sq
            from baler.single.access import SITE_CLASS

            rows = store.select(f"SELECT (COUNT(DISTINCT ?s) AS ?n) WHERE {{ ?s a {sq.iri(SITE_CLASS)} }}")
            self._sites = (key, int(rows[0]["n"]["value"]) if rows else 0)
        return self._sites[1] <= 1

    def refuse(self, account: str, topic: str, why: str) -> None:
        """A message ingest won't take from `account`: counted, by account (/health has the total; GET /connectors
        the names), and logged."""
        name = account or "(anonymous)"
        if name not in self.refused and len(self.refused) >= _REFUSED_NAMES:
            name = "(others)"  # the table stays small whatever names arrive
        self.stats["refused"] += 1
        self.refused[name] = self.refused.get(name, 0) + 1
        if self.refused[name] <= 20:
            print(f"mqtt: refused from {name} on {topic}: {why}", flush=True)

    def may_publish(self, account: str, topic: str) -> bool:
        ok = _verdict(self, account, topic)
        return self.one_site() if ok == "one_site" else bool(ok)

    def start(self) -> None:
        _BRIDGES[self.id] = self
        cfg = {"listeners": {"default": {"type": "tcp", "bind": f"{self.host}:{self.port}"}},
               "plugins": {f"{__name__}.AccountsAuth": {"bridge": self.id}, f"{__name__}.TopicAcl": {"bridge": self.id}}}
        ready, failed = threading.Event(), []

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                self._broker = _broker_class()(self, cfg, loop=loop)
                loop.run_until_complete(self._broker.start())
            except Exception as exc:  # noqa: BLE001 - reported to the caller below
                failed.append(exc)
                ready.set()
                return
            ready.set()
            loop.run_forever()

        threading.Thread(target=write_guard.machine_target("device", run), name="mqtt-broker", daemon=True).start()
        ready.wait(30)
        if failed:
            raise failed[0]
        self._subscribe()

    def _subscribe(self) -> None:
        from types import SimpleNamespace

        import paho.mqtt.client as mqtt

        from baler import tag_ingest
        from baler.mqtt_listener import make_on_message

        app = self.app

        def on_message(client, userdata, frame):
            self.stats["messages"] += 1
            try:
                account, topic, payload = _unframe(frame.payload)
            except (UnicodeDecodeError, ValueError):
                self.stats["errors"] += 1
                return
            msg = SimpleNamespace(topic=topic, payload=payload, qos=frame.qos, retain=frame.retain, mid=frame.mid)
            try:
                if not self.may_publish(account, topic):  # a last will: the broker sends it without asking the ACL
                    self.refuse(account, topic, "not its site's topic")
                    return
                if account and "@" in account and tag_ingest.is_tags(topic):  # a site's device: checked for its site
                    try:
                        env = json.loads(payload)
                    except ValueError:
                        env = None  # malformed: make_on_message says so, as for anyone's
                    if isinstance(env, dict):
                        got = tag_ingest.apply(app.store, [(topic, env.get("value"), env.get("ts"))],
                                               site=f"{self.prefix}{device_site(account)}/")
                        if got["refused"]:
                            self.refuse(account, topic, "names a record on another site, or sets windrowSite/windrowInstance")
                        return
                if _controller_alarm(app, msg):
                    self.stats["alarms"] += 1
                    return
                if b'"priority"' in msg.payload and getattr(app, "writes", None) is not None:
                    payload = json.loads(msg.payload)  # the controller's priority array rides on the reading
                    if isinstance(payload, dict):
                        app.writes.note_priority(msg.topic, payload.get("priority"))
                from baler.single import history as hist

                # a device restating a reading is the device's to send; audited (history._audit_in)
                with app.pool.connection() as conn, hist.writer("machine", f"MQTT {account or 'device'}"):
                    make_on_message(app.store, conn)(client, userdata, msg)
            except Exception:  # noqa: BLE001 - one bad message must not stop ingest
                self.stats["errors"] += 1
                if self.stats["errors"] <= 20:
                    print(f"mqtt: {msg.topic}: {traceback.format_exc(limit=3)}", flush=True)

        subscribed = threading.Event()

        def on_connect(client, userdata, flags, reason_code, properties):
            client.subscribe(INGEST_TOPIC, qos=1)

        def on_subscribe(client, userdata, mid, reason_codes, properties):
            subscribed.set()

        # a client id nobody can guess: a CONNECT naming a live session's id takes it over (or, before part 6,
        # cleared its subscriptions unauthenticated)
        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"baler-single-ingest-{secrets.token_hex(8)}")
        c.username_pw_set(*self.internal)
        c.on_message, c.on_connect, c.on_subscribe = on_message, on_connect, on_subscribe
        self._client = ClientLoop(c).connect("127.0.0.1" if self.host in ("0.0.0.0", "") else self.host, self.port)
        # a publisher that connects the moment start() returns must not
        # publish into a broker nobody has subscribed to yet
        if not subscribed.wait(30):
            raise RuntimeError("the MQTT ingest subscriber did not subscribe")

    def stop(self) -> None:
        _BRIDGES.pop(self.id, None)
        if self._client is not None:
            self._client.stop()
        if self._loop is not None and self._broker is not None:
            fut = asyncio.run_coroutine_threadsafe(self._broker.shutdown(), self._loop)
            with contextlib.suppress(Exception):
                fut.result(10)
            self._loop.call_soon_threadsafe(self._loop.stop)


class _Subscriptions(dict):
    """amqtt's table of filter -> subscribers. amqtt awaits inside its loops over it, and a client subscribing or
    leaving meanwhile changed it under the loop: the message being sent on was dropped for every subscriber not
    yet reached (#602). A loop is over what was there when it began; a session gone since is skipped by amqtt."""

    def __iter__(self):
        return iter(list(super().keys()))

    def items(self):
        return [(topic, list(subs)) for topic, subs in super().items()]


_BROKER = None


def _broker_class():
    """amqtt's Broker with Baler's four changes (item 8a, part 6; #602). They override amqtt's private methods
    (amqtt 0.12.2): the MQTT tests go through the real broker, so an amqtt that changes them fails there.

    1. A CONNECT is authenticated on its own new session before amqtt looks at the cached one. amqtt copies
       the CONNECT's will, username and password onto a cached session with the same client id, and deletes
       it for a clean CONNECT, before authenticating, then takes the live connection over whether or not
       the password was right. Here a refused CONNECT changes nothing. A CONNECT whose last will the ACL
       wouldn't let that account publish is refused too (amqtt sends wills without asking the ACL).
    2. A session belongs to the account that made it. Another account naming its client id is refused while
       the session is connected; when it isn't, the old session is discarded first (its subscriptions and
       queued messages go with it).
    3. Each message under the ingest topic goes to the internal subscriber again, framed with the account
       that sent it (_frame, on INGEST_TOPIC). Anything a client's session sends - a last will included - is
       checked against the ACL here as well.
    4. Clients may subscribe and leave while a message is sent on (_Subscriptions), and a message that can't be
       sent on is counted (`errors` on /health) and printed, not left as a task's unread exception. No reading
       was lost this way: ingest reads INGEST_TOPIC, which only it can subscribe to. A command could be."""
    global _BROKER
    if _BROKER is not None:
        return _BROKER
    import paho.mqtt.client as paho
    from amqtt.broker import Broker
    from amqtt.errors import AMQTTError, MQTTError, NoDataError
    from amqtt.mqtt.connack import NOT_AUTHORIZED, ConnackPacket
    from amqtt.mqtt.protocol.broker_handler import BrokerProtocolHandler
    from amqtt.mqtt.protocol.handler import ProtocolHandlerConfig
    from amqtt.utils import gen_client_id

    admitted = "baler_admitted"

    class _Broker(Broker):
        def __init__(self, bridge, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.bridge = bridge
            self._subscriptions = _Subscriptions()

        async def _run_broadcast(self, running_tasks) -> None:
            try:
                await super()._run_broadcast(running_tasks)
            except Exception:  # noqa: BLE001 - one message must not stop the rest
                self.bridge.stats["errors"] += 1
                if self.bridge.stats["errors"] <= 20:
                    print(f"mqtt: a message was not sent on to every subscriber: {traceback.format_exc(limit=3)}", flush=True)

        async def _may(self, account, topic) -> bool:
            ok = _verdict(self.bridge, account, topic or "")
            if ok == "one_site":
                return await asyncio.get_running_loop().run_in_executor(None, self.bridge.one_site)
            return bool(ok)

        async def _admit(self, fresh, listener_name) -> bool:
            if not await super()._authenticate(fresh, self.listeners_config[listener_name]):
                return False
            account = _account(fresh)
            if fresh.will_flag and (str(fresh.will_topic or "").startswith("$")
                                    or not await self._may(account, fresh.will_topic)):
                return False
            cached = self._sessions.get(fresh.client_id) if fresh.client_id else None
            if cached is not None and _account(cached[0]) != account:
                if cached[0].transitions.is_connected():
                    return False
                await self._delete_session(fresh.client_id)
            return True

        async def _initialize_client_session(self, reader, writer, remote_address, remote_port, listener_name):
            # amqtt 0.12.2's, with the CONNECT admitted (_admit) before any cached session is touched
            handler_config = ProtocolHandlerConfig.init_from_config(self.config)
            ssl_object = writer.get_ssl_info()
            try:
                handler, client_session = await BrokerProtocolHandler.init_from_connect(
                    reader, writer, self.plugins_manager, handler_config=handler_config)
            except MQTTError:
                self._pop_inbound_sni(ssl_object)
                await writer.close()
                raise
            except (AMQTTError, NoDataError) as exc:
                self._pop_inbound_sni(ssl_object)
                raise AMQTTError(exc) from exc
            client_session.ssl_object = ssl_object
            client_session.inbound_sni = self._pop_inbound_sni(ssl_object)

            if not await self._admit(client_session, listener_name):
                await ConnackPacket.build(0, NOT_AUTHORIZED).to_stream(writer)
                await writer.close()
                raise MQTTError(f"{client_session.client_id}: not authorized")
            account = _account(client_session)

            if client_session.clean_session:
                if client_session.client_id:
                    cached = self._sessions.get(client_session.client_id)
                    if (cached is not None and _account(cached[0]) != account
                            and cached[0].transitions.is_connected()):  # another account's, since _admit looked
                        await ConnackPacket.build(0, NOT_AUTHORIZED).to_stream(writer)
                        await writer.close()
                        raise MQTTError(f"{client_session.client_id}: session taken meanwhile")
                    await self._delete_session(client_session.client_id)
                else:
                    client_session.client_id = gen_client_id()
                client_session.parent = 0
            elif client_session.client_id and client_session.client_id in self._sessions:
                existing, _ = self._sessions[client_session.client_id]
                if _account(existing) != account:  # another CONNECT got in while this one was checked
                    await ConnackPacket.build(0, NOT_AUTHORIZED).to_stream(writer)
                    await writer.close()
                    raise MQTTError(f"{client_session.client_id}: session taken meanwhile")
                for attr in ("will_flag", "will_message", "will_topic", "will_qos", "keep_alive", "username",
                             "password", "remote_address", "remote_port", "ssl_object", "inbound_sni"):
                    setattr(existing, attr, getattr(client_session, attr))
                client_session = existing
                client_session.parent = 1
            else:
                client_session.parent = 0
            setattr(client_session, admitted, True)

            delay = self.config.get("timeout-disconnect-delay", 0)
            if client_session.keep_alive > 0 and isinstance(delay, int):
                client_session.keep_alive += delay
            return handler, client_session

        async def _authenticate(self, session, _listener) -> bool:
            # asked again by _handle_client_session: answered by _admit, once per CONNECT; nothing else is let in
            ok = bool(getattr(session, admitted, False))
            setattr(session, admitted, False)
            return ok

        async def _broadcast_message(self, session, topic, data, force_qos=None):
            if session is not None:
                account = _account(session)
                if str(topic or "").startswith("$") or not await self._may(account, topic):
                    return  # never a client's to send (a will is the way round the ACL)
            await super()._broadcast_message(session, topic, data, force_qos)
            if session is not None and topic and paho.topic_matches_sub(self.bridge.topic, topic):
                await super()._broadcast_message(None, INGEST_TOPIC, _frame(account or "", topic, data), force_qos)

    _BROKER = _Broker
    return _BROKER


def start(app) -> Bridge | None:
    """Start the broker for `app`, or say why not; None when it's off."""
    port = int(os.environ.get("BALER_MQTT_PORT", "1883") or 0)
    if not port:
        return None
    if BaseAuthPlugin is None:
        print("MQTT ingest off: the broker needs the mqtt extra (pip install 'baler[single,mqtt]')", flush=True)
        return None
    host = os.environ.get("BALER_MQTT_HOST") or "127.0.0.1"
    app.mqtt_anonymous = _loopback(host) or os.environ.get("BALER_MQTT_ANONYMOUS") == "1"
    bridge = Bridge(app, host, port, os.environ.get("BALER_MQTT_TOPIC", "fbf/#"))
    bridge.start()
    who = "anonymous allowed (loopback)" if app.mqtt_anonymous else "device accounts only"
    print(f"MQTT broker: {host}:{port}, ingesting {bridge.topic} ({who})", flush=True)
    return bridge
