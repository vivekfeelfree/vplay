"""Tests for the live RF portal: agent scan mode, monitor, intelligence and web API."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
import types
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.test_survey import LatchRadio
from vplay import rfintel
from vplay.agent import AGENT_SOURCE, PREFIX
from vplay.config import Pins
from vplay.rfmon import TICKS_PERIOD_US, RFMonitor

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------ agent scan mode


@pytest.fixture
def scan_agent(monkeypatch):
    pins = Pins()
    radio = LatchRadio(busy_channels={14, 37})
    clock = {"us": 0}
    out: list[str] = []

    class Pin:
        OUT, IN, PULL_UP, PULL_DOWN = 1, 0, 2, 3

        def __init__(self, n, mode=None, pull=None, value=None):
            self.n, self.v = n, value or 0
            if n == pins.ce:
                radio.set_ce(self.v)

        def __call__(self, v=None):
            if v is not None:
                self.v = v
                if self.n == pins.ce:
                    radio.set_ce(v)
            return self.v

        def value(self):
            return self.v

    class SPI:
        def __init__(self, *a, **k):
            pass

        def deinit(self):
            pass

        def write(self, b):
            radio.transfer(bytes(b))

        def write_readinto(self, tx, rx):
            rx[:] = radio.transfer(bytes(tx))

    def sleep_us(us):
        clock["us"] += us + 150

    machine = types.SimpleNamespace(Pin=Pin, SPI=SPI, mem32={}, freq=lambda *a: 240_000_000)
    fake_time = types.SimpleNamespace(
        sleep_us=sleep_us, sleep_ms=lambda ms: None, ticks_us=lambda: clock["us"],
        ticks_ms=lambda: clock["us"] // 1000, ticks_add=lambda a, b: a + b, ticks_diff=lambda a, b: a - b)
    monkeypatch.setitem(sys.modules, "machine", machine)
    monkeypatch.setitem(sys.modules, "select", types.SimpleNamespace(
        POLLIN=1, poll=lambda: types.SimpleNamespace(register=lambda *a: None)))
    spec = importlib.util.spec_from_file_location("vplay_agent_scan_test", AGENT_SOURCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.time = fake_time
    mod.sys = types.SimpleNamespace(stdout=types.SimpleNamespace(write=out.append), stdin=None)
    agent = mod.Agent(pins.as_dict())

    def messages():
        return [json.loads(line[len(PREFIX):]) for chunk in out for line in chunk.splitlines()
                if line.startswith(PREFIX)]

    return agent, radio, messages


def test_agent_scan_sweep_dwell_and_restore(scan_agent):
    agent, radio, messages = scan_agent
    radio.regs.update({0x00: 0x03, 0x03: 0x01, 0x0A: bytes([0x55] * 5)})  # left in sniffer setup
    before = {a: radio.regs[a] for a in (0x00, 0x01, 0x02, 0x03, 0x05, 0x06, 0x11, 0x0A)}

    agent.dispatch(json.dumps({"id": 1, "c": "scan_start", "mode": "sweep"}))
    assert messages()[-1]["ok"], messages()[-1]
    frame = agent.scanner.frame()
    bits = int(frame["b"], 16)
    assert [ch for ch in range(126) if bits >> ch & 1] == [14, 37]
    assert radio.sample_configs == {(0x0B, 0x03, bytes([0xE7] * 5))}  # CRC on, default address

    agent.dispatch(json.dumps({"id": 2, "c": "reg_write", "reg": 5, "val": 3}))
    assert "busy scanning" in messages()[-1]["err"]

    agent.dispatch(json.dumps({"id": 3, "c": "scan_start", "mode": "dwell", "channels": [14, 20],
                               "frame_ms": 5}))
    f = agent.scanner.frame()
    assert f["m"] == "d" and f["n"] >= 2 and f["n"] % 2 == 0
    assert {ci for _, ci in f["h"]} == {0}  # only channel 14 (index 0) is busy

    agent.dispatch(json.dumps({"id": 4, "c": "scan_stop"}))
    assert agent.scanner is None
    assert {a: radio.regs[a] for a in before} == before and radio.ce == 0

    agent.dispatch(json.dumps({"id": 5, "c": "scan_start", "mode": "dwell", "channels": [14], "listen_us": 100}))
    assert "170" in messages()[-1]["err"]


# ------------------------------------------------------------------- monitor


def _monitor(mode, channels, tmp_path):
    m = RFMonitor(device=None, capture_dir=tmp_path)
    m.cfg = {"mode": mode, "channels": channels, "listen_us": 170, "rate": "2M", "frame_ms": 100}
    return m


def test_monitor_timeline_wrap_coverage_and_rows(tmp_path):
    m = _monitor("sweep", list(range(126)), tmp_path)
    start = TICKS_PERIOD_US - 30_000  # the board counter wraps during this test
    for i in range(10):
        m.ingest({"t": "scan", "m": "s", "t0": (start + i * 50_000) % TICKS_PERIOD_US, "dt": 40_000,
                  "f": i, "b": "%x" % ((1 << 14) | (1 << 37))})
    assert m.t_acc_us == 9 * 50_000  # unwrapped, monotonic
    assert m._coverage() == pytest.approx(400_000 / 490_000, abs=1e-3)
    upd = m.snapshot_update()
    assert upd["row"] == {"sweeps": 10, "counts": {"14": 10, "37": 10}}
    assert upd["intel"]["rates"] == {"14": 1.0, "37": 1.0}


def test_monitor_baseline_flags_new_channels_and_records(tmp_path):
    m = _monitor("sweep", list(range(126)), tmp_path)
    path = m.record(True)
    t = 0

    def sweep(bits):
        nonlocal t
        m.ingest({"t": "scan", "m": "s", "t0": t, "dt": 40_000, "f": 0, "b": "%x" % bits})
        t += 45_000

    m.learn_baseline("start")
    for i in range(300):
        sweep((1 << 60) if i % 5 == 0 else 0)  # ambient: ch 60 in 20% of sweeps
    m.learn_baseline("stop")
    m.sweeps.clear()
    for i in range(300):
        sweep((1 << 60 if i % 5 == 0 else 0) | (1 << 14 if i % 4 == 0 else 0))  # device adds ch 14
    m._last_intel = 0
    intel = m.snapshot_update()["intel"]
    above = [f for f in intel["findings"] if f["kind"] == "above_baseline"]
    assert [f["channels"] for f in above] == [[14]]
    m.record(False)
    lines = [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "header"
    assert sum(1 for x in lines if x["type"] == "frame") == 600
    assert [x["action"] for x in lines if x["type"] == "baseline"] == ["start", "stop"]


def test_monitor_dwell_merges_events(tmp_path):
    m = _monitor("dwell", [14, 37], tmp_path)
    # 1000 samples over 100 ms (0.1 ms each): ch14 hits at samples 0,1 (one event) and 150
    m.ingest({"t": "scan", "m": "d", "t0": 0, "dt": 100_000, "f": 0, "n": 1000,
              "h": [[0, 0], [2, 0], [150, 0], [41, 1]]})
    assert [round(t, 1) for t in m.events[14]] == [0.0, 15.0]
    assert [round(t, 1) for t in m.events[37]] == [4.1]
    assert m.snapshot_update()["events"] == [(0.0, 14), (15.0, 14), (4.1, 37)]  # arrival order


# -------------------------------------------------------------- intelligence


def test_intel_on_real_capture_finds_hops_beacon_and_signature():
    """Regression on the lab recording (captures/dwell-20261128-30cm.json)."""
    d = json.loads((ROOT / "captures" / "dwell-20261128-30cm.json").read_text(encoding="utf-8"))

    def run(rnd, cond):
        r = next(x for x in d["runs"] if x["round"] == rnd and x["condition"] == cond and x["mode"] == "rotate")
        res = r["result"]
        per = res["elapsed_us"] / res["samples"] / 1000
        ev = {ch: rfintel.merge_events([s * per for s, c in res["hits"] if c == ci])
              for ci, ch in enumerate(res["channels"])}
        return rfintel.dwell_findings({k: v for k, v in ev.items() if v}, per * 3, res["elapsed_us"] / 1000)

    on = run(3, "B")
    hops = next(f for f in on if f.kind == "hops")
    assert "14->37" in hops.detail and "37->58" in hops.detail and "58->14" in hops.detail
    assert any(f.kind == "signature" for f in on)
    off = run(3, "A")
    assert any(f.kind == "beacon" and f.channels == [58] for f in off)
    assert not any(f.kind in ("hops", "signature") for f in off)


def test_intel_period_and_groups_synthetic():
    ev = [i * 15.0 + (0.8 if i % 3 else -0.6) for i in range(200) if i % 4]  # jittered, some missed
    p = rfintel.estimate_period(ev, 0.33)
    assert 14.0 <= p["period_ms"] <= 16.0 and p["fit"] >= 0.8
    assert rfintel.groups([3, 4, 5, 9, 11, 12]) == [(3, 5), (9, 9), (11, 12)]
    assert rfintel.wifi_overlap(10, 14) == [1] and rfintel.wifi_overlap(30, 31) == [6]
    assert rfintel.wifi_overlap(24, 25) == []  # 2424-2425 MHz: between ch 1 and ch 6


# ------------------------------------------------------------------- web API


def test_web_rf_endpoints_and_busy_guard(monkeypatch):
    from vplay.web import make_handler

    class FakeMonitor:
        running = True

        def status(self):
            return {"running": True, "config": {"mode": "sweep"}}

    class Session:
        config = types.SimpleNamespace(pins=Pins())

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Session(), FakeMonitor()))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        page = urllib.request.urlopen(base + "/rf").read().decode()
        assert "Gamepad detector" in page and "/api/rf/events" in page
        page = urllib.request.urlopen(base + "/rf/advanced").read().decode()
        assert "Live RF Portal" in page and "/api/rf/events" in page
        assert json.loads(urllib.request.urlopen(base + "/api/rf/status").read())["running"] is True
        req = urllib.request.Request(base + "/api/exec", data=b'{"code": "print(1)"}', method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 409
    finally:
        httpd.shutdown()


def test_presence_states_and_bases():
    assert rfintel.presence(0, 5)["state"] == "listening"
    # no calibration: pattern match only
    assert rfintel.presence(3, 70)["state"] == "active" and rfintel.presence(3, 70)["basis"] == "inferred"
    assert rfintel.presence(1, 70)["state"] == "weak"
    assert rfintel.presence(0, 70)["state"] == "quiet"
    # calibrated: two-proportion test against the gamepad-off sweeps
    on = rfintel.presence(10, 70, 0, 150)
    assert on["state"] == "active" and on["basis"] == "compared" and on["p"] < rfintel.PRESENCE_ALPHA
    noisy = rfintel.presence(10, 70, 20, 150)  # same rate as calibration -> not significant
    assert noisy["state"] == "weak" and noisy["basis"] == "compared"
    assert rfintel.presence(0, 70, 0, 150)["state"] == "quiet"


def test_band_flags_use_the_measured_gamepad_bands():
    assert rfintel.band_flags([14, 60]) == (True, False, False)
    assert rfintel.band_flags([37, 57]) == (False, True, True)
    assert rfintel.core_hit(rfintel.band_flags([57])) is False  # band C alone (Wi-Fi) never counts
    assert rfintel.core_hit(rfintel.band_flags([11])) is True


def test_monitor_presence_calibration_and_band_push(tmp_path):
    m = _monitor("sweep", list(range(126)), tmp_path)
    t = 0

    def sweep(bits):
        nonlocal t
        m.ingest({"t": "scan", "m": "s", "t0": t, "dt": 60_000, "f": 0, "b": "%x" % bits})
        t += 72_000  # ~13.9 sweeps/s, as measured

    m.learn_baseline("start")
    for i in range(150):
        sweep(1 << 57 if i % 3 == 0 else 0)  # gamepad off: only Wi-Fi in band C
    m.learn_baseline("stop")
    assert m.baseline_core == [0, 150] and m.baseline_info()["baseline_core_hits"] == 0
    upd = m.snapshot_update()
    assert upd["bands"]["sweeps"] == 150 and upd["bands"]["hits"] == [0, 0, 50]
    assert upd["presence"]["state"] == "quiet" and upd["presence"]["basis"] == "compared"
    for i in range(70):
        sweep((1 << 13) if i % 6 == 0 else 0)  # gamepad on
    p = m.presence()
    assert p["state"] == "active" and p["basis"] == "compared"
    assert p["sweeps"] <= 71  # only the last 5 s count
    m.learn_baseline("clear")
    assert m.baseline_core is None and m.presence()["basis"] == "inferred"
