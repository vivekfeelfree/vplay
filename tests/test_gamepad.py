"""Tests for the gamepad packet tracer: decoder, button learning, agent pkt mode, monitor."""

from __future__ import annotations

import importlib.util
import json
import sys
import types

import pytest

from vplay import gamepad as g
from vplay.agent import AGENT_SOURCE, PREFIX
from vplay.config import Pins
from vplay.rfmon import RFMonitor

# Real promiscuous frames (00 AA trigger, 1 Mbps, ch 37) from
# captures/pkt2-20261129-000036-probe1m-0.json. Each starts with the sync word 84 53 BF C9 B1.
REAL = {
    1: "8453bfc9b14eb13910fac3c0a8aca43af76ee47e60e6094502daa6fe9bdeeecd",
    3: "8453bfc9b14eb13b10fac3c0a8aca43af76ee47e60e6449c07dfbeeeeeffbdaa",
    2: "8453bfc9b14eb13a10fac3c0a8aca43af76ee47e60e6627087ffffffffffffff",
}
REAL_OTHER_STATE = "8453bfc9b14eb13b10fac3c0a8aca43af76ee47ee0e6d7148b7ef5aaf55befeb"  # ctr 3, bit 157 set
REAL_BIT_ERRORS = "8453bfc9b14eb13b10fa83c0a8aca43af76ee47e62e6449c03fffb74b736bb7f"


def exact_hex(promisc_hex: str) -> str:
    """What the radio returns in exact-address mode: the same packet minus the 5 address bytes."""
    return promisc_hex[10:10 + 2 * g.EXACT_PW].ljust(2 * g.EXACT_PW, "f")


def with_crc(bits: str) -> str:
    crc = g.crc16_bits(bits[:g.CRC_START]) ^ g.CRC_XOR
    return bits[:g.CRC_START] + f"{crc:016b}" + bits[g.PACKET_BITS:]


def bits_to_hex(bits: str) -> str:
    bits = bits + "1" * (-len(bits) % 8)
    return bytes(int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)).hex()


def pkt(bits: str) -> g.Packet:
    return g.Packet(bits=bits, valid=g.crc_ok(bits), counter=int(bits[62:64], 2))


# ------------------------------------------------------------------ decoder


def test_register_address_is_onair_address_reversed():
    assert g.REGISTER_ADDRESS_HEX == "b1c9bf5384"
    assert g.ADDRESS_BITS.startswith("10000100")  # 0x84 is the first byte on air


@pytest.mark.parametrize("ctr", [1, 2, 3])
def test_real_frames_pass_crc_and_give_the_counter(ctr):
    p = g.decode_frame(REAL[ctr], exact=False)
    assert p is not None and p.valid and p.counter == ctr
    q = g.decode_frame(exact_hex(REAL[ctr]), exact=True)
    assert q is not None and q.valid and q.bits == p.bits


def test_bit_errors_and_single_flips_fail_crc():
    assert not g.decode_frame(REAL_BIT_ERRORS, exact=False).valid
    bits = g.decode_frame(REAL[1], exact=False).bits
    for i in (0, 63, 100, 157, 179, 185):
        flipped = bits[:i] + ("0" if bits[i] == "1" else "1") + bits[i + 1:]
        assert not g.crc_ok(flipped), i


def test_promiscuous_frame_without_sync_is_rejected_and_offset_sync_is_found():
    assert g.decode_frame("00" * 32, exact=False) is None
    shifted = bits_to_hex("101" + g.hex_bits(REAL[1]))[:64]  # sync starts at bit 3
    p = g.decode_frame(shifted, exact=False)
    assert p is not None and p.valid and p.counter == 1


def test_real_state_variant_differs_only_in_state_counter_and_crc():
    a = g.decode_frame(REAL[3], exact=False).bits
    b = g.decode_frame(REAL_OTHER_STATE, exact=False).bits
    diff = [i for i in range(g.PACKET_BITS) if a[i] != b[i]]
    assert diff and all(150 <= i < 196 for i in diff)


# ------------------------------------------------------------------ learning


def _variants(base: str, set_bits: dict[int, str], n: int = 12) -> list[g.Packet]:
    out = []
    for k in range(n):
        b = list(base)
        ctr = f"{-k % 4:02b}"  # the real counter counts down
        b[62], b[63] = ctr[0], ctr[1]
        for i, v in set_bits.items():
            b[i] = v
        out.append(pkt(with_crc("".join(b))))
    return out


def test_button_map_learns_bits_and_ignores_counter_and_idle_noise():
    base = g.decode_frame(REAL[1], exact=False).bits
    idle = _variants(base, {})
    idle[3] = pkt(with_crc(idle[3].bits[:170] + ("0" if base[170] == "1" else "1") + idle[3].bits[171:]))
    bm = g.ButtonMap()
    res = bm.learn_idle(idle)
    assert res["varying"] == [62, 63, 170]  # the counter varies while idle too
    a_bits = {157: "0" if base[157] == "1" else "1", 160: "0" if base[160] == "1" else "1"}
    held = _variants(base, {**a_bits, 170: "0" if base[170] == "1" else "1"})
    r = bm.learn_button("A", held)
    assert set(r["bits"]) == {"157", "160"}  # 170 toggles while idle: excluded
    assert bm.pressed(held[0]) == ["A"] and bm.pressed(idle[0]) == []
    bad = g.Packet(bits=held[0].bits, valid=False, counter=0)
    assert bm.pressed(bad) == []


def test_button_map_refuses_too_few_packets_no_idle_and_no_change(tmp_path):
    base = g.decode_frame(REAL[1], exact=False).bits
    bm = g.ButtonMap()
    with pytest.raises(ValueError, match="idle first"):
        bm.learn_button("A", _variants(base, {}))
    with pytest.raises(ValueError, match=">= 8"):
        bm.learn_idle(_variants(base, {}, n=3))
    bm.learn_idle(_variants(base, {}))
    with pytest.raises(ValueError, match="no bit changed"):
        bm.learn_button("B", _variants(base, {}))
    bm.learn_button("B", _variants(base, {158: "0" if base[158] == "1" else "1"}))
    bm.save(tmp_path / "m.json")
    again = g.ButtonMap.load(tmp_path / "m.json")
    assert again.buttons == bm.buttons and again.idle == bm.idle


# --------------------------------------------------------- agent pkt mode


class FifoRadio:
    """Register file + RX FIFO keyed by channel; frames arrive only while CE is high."""

    def __init__(self, frames_by_channel):
        self.regs = {0x00: 0x08, 0x01: 0x3F, 0x02: 0x03, 0x03: 0x03, 0x05: 0x02, 0x06: 0x0F,
                     0x07: 0x0E, 0x09: 0, 0x11: 0, 0x1C: 0, 0x1D: 0, 0x0A: bytes([0xE7] * 5)}
        self.pending = {ch: list(f) for ch, f in frames_by_channel.items()}
        self.fifo: list[bytes] = []
        self.ce = 0
        self.tuned: list[int] = []

    def set_ce(self, v):
        if v and not self.ce:
            self.tuned.append(self.regs[0x05])
        self.ce = v

    def _status(self):
        if self.ce and not self.fifo and self.pending.get(self.regs[0x05]):
            self.fifo.append(self.pending[self.regs[0x05]].pop(0))
        return 0x40 if self.fifo else 0x0E  # RX_P_NO = 0 when a frame waits, 111 when empty

    def transfer(self, tx):
        cmd = tx[0]
        st = self._status()
        if cmd == 0xFF:
            return bytes([st])
        if cmd == 0x61:
            data = self.fifo.pop(0) if self.fifo else b"\x00" * 32
            return bytes([st]) + data[: len(tx) - 1].ljust(len(tx) - 1, b"\x00")
        if cmd == 0xE2:
            self.fifo.clear()
            return bytes([st])
        a = cmd & 0x1F
        if cmd < 0x20:
            if a == 0x0A:
                return bytes([st]) + self.regs[0x0A][: len(tx) - 1]
            return bytes([st, self.regs.get(a, 0)])
        self.regs[a] = bytes(tx[1:]) if a == 0x0A else tx[1]
        return bytes([st]) + b"\x00" * (len(tx) - 1)


@pytest.fixture
def pkt_agent(monkeypatch):
    pins = Pins()
    # REAL[2] arrives twice in a row: the gamepad's repeat copy, sent to the host once
    radio = FifoRadio({37: [bytes.fromhex(exact_hex(REAL[c])) for c in (1, 2, 2, 3)]})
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
            clock["us"] += 100
            rx[:] = radio.transfer(bytes(tx))

    machine = types.SimpleNamespace(Pin=Pin, SPI=SPI, mem32={}, freq=lambda *a: 240_000_000)
    fake_time = types.SimpleNamespace(
        sleep_us=lambda us: None, sleep_ms=lambda ms: None, ticks_us=lambda: clock["us"],
        ticks_ms=lambda: clock["us"] // 1000, ticks_add=lambda a, b: a + b, ticks_diff=lambda a, b: a - b)
    monkeypatch.setitem(sys.modules, "machine", machine)
    monkeypatch.setitem(sys.modules, "select", types.SimpleNamespace(
        POLLIN=1, poll=lambda: types.SimpleNamespace(register=lambda *a: None)))
    spec = importlib.util.spec_from_file_location("vplay_agent_pkt_test", AGENT_SOURCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.time = fake_time
    mod.sys = types.SimpleNamespace(stdout=types.SimpleNamespace(write=out.append), stdin=None)
    agent = mod.Agent(pins.as_dict())

    def messages():
        return [json.loads(line[len(PREFIX):]) for chunk in out for line in chunk.splitlines()
                if line.startswith(PREFIX)]

    return agent, radio, messages


def test_agent_pkt_mode_receives_hunts_and_restores(pkt_agent):
    agent, radio, messages = pkt_agent
    before = {a: radio.regs[a] for a in (0x00, 0x01, 0x02, 0x03, 0x05, 0x06, 0x11, 0x1C, 0x1D, 0x0A)}
    cmd = {"id": 1, "c": "scan_start", "mode": "pkt", "channels": [13, 37], "addr": g.REGISTER_ADDRESS_HEX,
           "aw": 3, "rf_setup": 7, "pw": g.EXACT_PW, "frame_ms": 30, "hop_ms": 5}
    assert len(json.dumps(cmd)) < 200  # agent.MAX_COMMAND_BYTES
    agent.dispatch(json.dumps(cmd))
    assert messages()[-1]["ok"], messages()[-1]
    assert radio.regs[0x00] == 0x03 and radio.regs[0x03] == 3 and radio.regs[0x06] == 7
    assert radio.regs[0x0A] == bytes.fromhex("b1c9bf5384") and radio.regs[0x11] == g.EXACT_PW
    f = agent.scanner.frame()
    assert f["m"] == "p" and 13 in radio.tuned and 37 in radio.tuned  # hunted from 13 to 37
    got = [g.decode_frame(hx, exact=True) for _, ci, hx in f["p"]]
    assert [p.counter for p in got] == [1, 2, 3] and all(p.valid for p in got) and f["d"] == 1
    assert {ci for _, ci, _ in f["p"]} == {1}
    agent.dispatch(json.dumps({"id": 2, "c": "reg_write", "reg": 5, "val": 3}))
    assert "busy scanning" in messages()[-1]["err"]
    agent.dispatch(json.dumps({"id": 3, "c": "scan_stop"}))
    assert agent.scanner is None
    assert {a: radio.regs[a] for a in before} == before and radio.ce == 0


def test_agent_pkt_mode_validates_arguments(pkt_agent):
    agent, _, messages = pkt_agent
    agent.dispatch(json.dumps({"id": 1, "c": "scan_start", "mode": "pkt", "addr": "b1c9", "aw": 3}))
    assert "aw+2" in messages()[-1]["err"]
    agent.dispatch(json.dumps({"id": 2, "c": "scan_start", "mode": "pkt", "addr": "aa00", "aw": 0, "pw": 40}))
    assert "pw" in messages()[-1]["err"]


# ------------------------------------------------------------------ monitor


def _pkt_monitor(tmp_path, exact=True):
    m = RFMonitor(device=None, capture_dir=tmp_path)
    m.cfg = {"mode": "pkt", "channels": [37, 13], "exact": exact, "rate": "1M", "frame_ms": 100}
    return m


def test_monitor_pkt_ingest_stats_changes_and_learning(tmp_path):
    m = _pkt_monitor(tmp_path)
    base = g.decode_frame(REAL[1], exact=False).bits
    idle = [bits_to_hex(p.bits)[10:10 + 2 * g.EXACT_PW] for p in _variants(base, {}, n=12)]
    m.pad_learn("start", "idle")
    m.ingest({"m": "p", "t0": 0, "dt": 100000, "f": 0, "x": 2, "ci": 0,
              "p": [[k * 15000, 0, hx] for k, hx in enumerate(idle)]})
    m.ingest({"m": "p", "t0": 200000, "dt": 100000, "f": 1, "x": 0, "ci": 0,
              "p": [[0, 0, exact_hex(REAL_BIT_ERRORS)], [10, 0, "00"]]})
    st = m.pad_info()
    assert st["valid"] == 12 and st["bad_crc"] == 1 and st["partial"] == 1 and st["dropped"] == 2
    assert st["by_channel"] == {"37": 12} and st["counter_skips"] == 0 and st["learning"] == "idle"
    r = m.pad_learn("stop")
    assert r["result"]["packets"] == 12 and (tmp_path / "gamepad-map.json").exists()

    flip = {157: "0" if base[157] == "1" else "1"}
    held = [bits_to_hex(p.bits)[10:10 + 2 * g.EXACT_PW] for p in _variants(base, flip, n=10)]
    m.pad_learn("start", "A")
    m.ingest({"m": "p", "t0": 400000, "dt": 100000, "f": 2, "x": 0, "ci": 1,
              "p": [[k * 15000, 1, hx] for k, hx in enumerate(held)]})
    assert m.pad_learn("stop")["result"]["bits"] == {"157": int(flip[157])}
    m.ingest({"m": "p", "t0": 600000, "dt": 100000, "f": 3, "x": 0, "ci": 1,
              "p": [[0, 1, idle[0]], [15000, 1, held[0]]]})
    upd = m.snapshot_update()
    pk = [p for p in upd["packets"] if p["ok"]]
    assert pk[-2]["btn"] == [] and pk[-1]["btn"] == ["A"]  # recognised once learned
    # state changes: first packet, A pressed, A released, A pressed (counter changes ignored)
    assert sum(p["chg"] for p in pk) == 4
    assert RFMonitor(device=None, capture_dir=tmp_path).button_map.buttons == {"A": {"157": int(flip[157])}}


def test_monitor_pkt_promiscuous_frames(tmp_path):
    m = _pkt_monitor(tmp_path, exact=False)
    m.ingest({"m": "p", "t0": 0, "dt": 1000, "f": 0, "x": 0, "ci": 0,
              "p": [[0, 0, REAL[1]], [10, 0, "55" * 32]]})
    st = m.pad_info()
    assert st["valid"] == 1 and st["partial"] == 1


def test_web_serves_pad_page():
    import threading
    import urllib.request
    from http.server import ThreadingHTTPServer

    from vplay.web import make_handler

    class FakeMonitor:
        running = False

        def status(self):
            return {"running": False, "config": None}

    class Session:
        config = types.SimpleNamespace(pins=Pins())

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Session(), FakeMonitor()))
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{httpd.server_address[1]}/pad").read().decode()
        assert "Gamepad tracer" in page and "/api/rf/pad" in page
    finally:
        httpd.shutdown()
