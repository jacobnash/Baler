"""Two apps with brokers in one process (a portfolio hub, an embedded test): each broker authenticates against its
own app's accounts, with its own internal client and topic prefix (Dec 23: they were module-wide, so the last
app started decided who could log in to every broker)."""
from __future__ import annotations

import socket
import threading

import pytest

mqtt = pytest.importorskip("paho.mqtt.client")


def _port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _connects(port, user, pw) -> bool:
    done, ok = threading.Event(), []

    def on_connect(c, u, f, rc, p):
        ok.append(not rc.is_failure)
        done.set()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    c.username_pw_set(user, pw)
    c.on_connect = on_connect
    c.connect("127.0.0.1", port)
    c.loop_start()
    try:
        done.wait(15)
        return bool(ok and ok[0])
    finally:
        c.loop_stop()
        c.disconnect()


def test_each_broker_answers_for_its_own_app(tmp_path, monkeypatch):
    from baler.single import mqtt as sm
    from baler.single.app import App

    apps, bridges = [], []
    try:
        for name in ("a", "b"):
            app = App(tmp_path / name, graph_in_memory=True)
            app.accounts.create_user(f"windrow@site-{name}", f"pass-{name}-correct-9", "device")
            monkeypatch.setenv("BALER_MQTT_PORT", str(_port()))
            monkeypatch.setenv("BALER_MQTT_TOPIC", f"{name}fbf/#")
            br = sm.start(app)
            apps.append(app)
            bridges.append(br)
        a, b = bridges
        assert _connects(a.port, "windrow@site-a", "pass-a-correct-9")  # the first app, started before the second
        assert _connects(b.port, "windrow@site-b", "pass-b-correct-9")
        assert not _connects(a.port, "windrow@site-b", "pass-b-correct-9")  # another app's account
        assert not _connects(b.port, "windrow@site-a", "pass-a-correct-9")
        assert not _connects(b.port, *a.internal)  # one broker's internal client isn't another's
        assert a.internal != b.internal and (a.prefix, b.prefix) == ("afbf/", "bfbf/")
    finally:
        for br in bridges:
            br.stop()
        for app in apps:
            app.close()
