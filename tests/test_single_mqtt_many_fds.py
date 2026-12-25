"""The broker's own clients work in a process holding over 1024 open files (Dec 23): paho's
loop_start uses select(), which can't take a descriptor of 1024 or more, so the ingest
subscriber connected and never subscribed; late in long suite runs every writes test failed.
Run in a fresh process: in a suite worker another test's thread can free a low descriptor mid-test."""
from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

SCENARIO = r'''
import json, os, resource, socket, sys, tempfile, threading, time
import paho.mqtt.client as mqtt
from baler import ingest
from baler.single import mqtt as sm
from baler.single.app import App

held = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
app = App(tempfile.mkdtemp(), graph_in_memory=True)
app.accounts.create_user("windrow@site-a", "correct-horse-9", "device")
s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
b = sm.Bridge(app, "127.0.0.1", port, "fbf/#")
out = {}
try:
    b.start()
    out["fd"] = b._client.client.socket().fileno()
    sent, codes = threading.Event(), []
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    c.username_pw_set("windrow@site-a", "correct-horse-9")
    c.on_connect = lambda cl, u, f, rc, p: (codes.append(rc), sent.set())
    loop = sm.ClientLoop(c).connect("127.0.0.1", port)
    sent.wait(10)
    out["connected"] = bool(codes) and not codes[0].is_failure
    c.publish("fbf/site-a/ahu-1/Discharge_Air_Temp", '{"value": 55.5, "ts": 1797840000}', qos=1)
    deadline, rows = time.time() + 10, []
    while time.time() < deadline and not rows:
        rows = [r for r in app.backend.read_filter("point", None) if r.get("curVal") is not None]
        time.sleep(0.1)
    out["value"] = rows[0]["curVal"].val if rows else None
    loop.stop()
except Exception as exc:
    out["error"] = f"{type(exc).__name__}: {exc}"
finally:
    b.stop()
    app.close()
print("RESULT " + json.dumps(out))
'''


def test_ingest_subscribes_and_reads_with_descriptors_past_1024():
    import resource

    pytest.importorskip("paho.mqtt.client")
    soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft < 1300:
        pytest.skip(f"open-file limit {soft}")
    env = {**os.environ, "BALER_MQTT_PORT": "0"}
    r = subprocess.run([sys.executable, "-c", SCENARIO], check=False, capture_output=True, text=True, timeout=120, env=env)
    line = next((x for x in r.stdout.splitlines() if x.startswith("RESULT ")), None)
    assert line, r.stdout[-2000:] + r.stderr[-2000:]
    out = json.loads(line[7:])
    assert "error" not in out, out  # before: RuntimeError("the MQTT ingest subscriber did not subscribe")
    assert out["fd"] >= 1024 and out["connected"] and out["value"] == 55.5, out
