"""Tests for the telemetry agent: decoding, the device-side agent and the host session."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import re
import sys
import threading
import time
import types

import pytest

from vplay import decode
from vplay.agent import AGENT_SOURCE, PREFIX, AgentError, AgentSession, agent_source
from vplay.config import Config, Pins
from vplay.device import DeviceSession
from vplay.repl import CTRL_A, CTRL_D, RAW_BANNER
from vplay.transport import Transport

# --------------------------------------------------------------- fake radio

# Datasheet resets, except RF_SETUP: the lab module powers up at 0x0F (+7 dBm) where
# both datasheets give 0x0E (confirmed by a power-cycle marker test, JOURNAL Session 10).
RESET = {r.addr: bytes.fromhex(r.reset) for r in decode.REGISTERS}
RESET[0x06] = b"\x0f"


class FakeRadioRegs:
    """nRF24 register file behind an SPI bus (command byte + data, status echoed first)."""

    def __init__(self) -> None:
        self.regs = {a: bytearray(v) for a, v in RESET.items()}

    def transfer(self, tx: bytes) -> bytes:
        cmd = tx[0]
        status = self.regs[0x07][0]
        if cmd < 0x20:
            data = bytes(self.regs.get(cmd & 0x1F, bytearray(len(tx) - 1)))
            return bytes([status]) + data[: len(tx) - 1].ljust(len(tx) - 1, b"\x00")
        if cmd < 0x40:
            addr = cmd & 0x1F
            if addr == 0x07:  # write 1 to clear the IRQ flags
                self.regs[0x07][0] &= ~(tx[1] & 0x70)
            elif addr in self.regs:
                self.regs[addr][:] = tx[1:]
        return bytes([status]) + b"\x00" * (len(tx) - 1)


def _snapshot(regs: FakeRadioRegs, ce: int = 0) -> dict:
    return {"st": regs.regs[0x07][0], "ce": ce, "r": {f"{a:02X}": bytes(v).hex() for a, v in regs.regs.items()}}


# ------------------------------------------------------------------ decode


def test_register_map_covers_agent_registers():
    spec = importlib.util.spec_from_file_location("agent_src", AGENT_SOURCE)
    src = AGENT_SOURCE.read_text(encoding="utf-8")
    m = re.search(r"RADIO_REGS = (.+)", src)
    assert spec and m
    radio_regs = eval(m.group(1))  # noqa: S307 - our own constant expression
    for addr, size in radio_regs:
        assert decode.REGISTER_BY_ADDR[addr].size == size
    assert {r.addr for r in decode.REGISTERS} == {a for a, _ in radio_regs}
    for reg in decode.REGISTERS:
        assert len(bytes.fromhex(reg.reset)) == reg.size
        bits = 0
        for f in reg.fields:
            assert not bits & f.mask, f"overlapping field {reg.name}.{f.name}"
            bits |= f.mask


def test_decode_reset_values():
    out = decode.decode_radio(_snapshot(FakeRadioRegs()), chip="si24r1")
    s = out["summary"]
    assert s["mode"] == "power down"
    assert s["channel"] == 2 and s["freq_mhz"] == 2402
    assert s["data_rate"] == "2 Mbps"
    assert s["power"] == "+7 dBm"
    assert s["crc"] == "1 byte"
    assert s["address_width"] == 5
    assert s["fifo"] == {"rx": "empty", "tx": "empty"}
    assert s["tx_address"] == "E7:E7:E7:E7:E7"
    pipes = {p["pipe"]: p for p in out["pipes"]}
    assert pipes[0]["enabled"] and pipes[1]["enabled"] and not pipes[2]["enabled"]
    assert pipes[2]["address"] == "C2:C2:C2:C2:C3"
    assert out["warnings"] == []
    assert [r["name"] for r in out["registers"] if r["changed"]] == ["RF_SETUP"]
    assert out["summary"]["carrier_threshold_dbm"] == -60
    nrf = decode.decode_radio(_snapshot(FakeRadioRegs()), chip="nrf24l01p")
    assert nrf["summary"]["power"] == "0 dBm"


def test_decode_flags_journal_bugs():
    regs = FakeRadioRegs()
    regs.regs[0x03][:] = b"\x00"  # the illegal SETUP_AW from JOURNAL session 8
    regs.regs[0x00][:] = b"\x03"  # PWR_UP | PRIM_RX, CRC off, auto-ack still on
    out = decode.decode_radio(_snapshot(regs, ce=1))
    assert out["summary"]["mode"] == "RX"
    text = " ".join(out["warnings"])
    assert "SETUP_AW = 0 is illegal" in text
    assert "forces CRC on" in text
    assert "RX_PW = 0" in text

    dead = {"st": 0, "ce": 0, "r": {f"{a:02X}": "00" * r.size for a, r in decode.REGISTER_BY_ADDR.items()}}
    assert "not answering on SPI" in decode.decode_radio(dead)["warnings"][0]


def test_write_command_and_lookup():
    assert decode.write_command("RF_CH", 58) == {"c": "reg_bits", "reg": 5, "mask": 0x7F, "val": 58}
    assert decode.write_command("CONFIG", "0x0B") == {"c": "reg_write", "reg": 0, "val": 11}
    assert decode.write_command("SETUP_AW", "3 bytes")["val"] == 1
    assert decode.write_command("CONFIG.PWR_UP", "on") == {"c": "reg_bits", "reg": 0, "mask": 2, "val": 2}
    assert decode.write_command("PRIM_RX", "PRX (receiver)")["val"] == 1
    assert decode.write_command("SETUP_AW.AW", "3 bytes") == {"c": "reg_bits", "reg": 3, "mask": 3, "val": 1}
    assert decode.write_command("0x0A", "55:55:55:55:D5")["val"] == [0xD5, 0x55, 0x55, 0x55, 0x55]
    with pytest.raises(ValueError):
        decode.write_command("OBSERVE_TX", 0)
    with pytest.raises(ValueError):
        decode.write_command("STATUS.TX_FULL", 1)
    with pytest.raises(ValueError):
        decode.write_command("SETUP_RETR.ARC", 16)
    with pytest.raises(KeyError):
        decode.write_command("TX_FULL", 1)  # ambiguous: STATUS and FIFO_STATUS
    json.dumps(decode.schema())


def test_decode_gpio_and_board():
    pins = (2, 12, 16)
    msg = {
        "out": 1 << 2, "out1": 0, "en": (1 << 2) | (1 << 16), "en1": 0, "in": (1 << 2) | (1 << 12), "in1": 0,
        "pins": pins,
        "mux": [2 << 12, (1 << 12) | (1 << 9), (2 << 12) | (1 << 8)],
        "osel": [256, 0, 256],
    }
    out = decode.decode_gpio(msg, Pins())
    rows = {r["pin"]: r for r in out["pins"]}
    assert rows[2] == {**rows[2], "role": "status LED", "function": "GPIO", "direction": "out", "level": 1}
    assert rows[12]["function"] == "HSPIQ" and rows[12]["direction"] == "in" and rows[12]["strapping"]
    assert rows[16]["pull"] == "up" and rows[16]["role"] == "radio CE"
    assert any("GPIO12" in w and "1.8 V VDD_SDIO" in w for w in out["warnings"])

    board = decode.decode_board({"freq": 240_000_000, "free": 75_000, "alloc": 25_000, "temp_f": 122,
                                 "fs": [4096, 512, 500]})
    assert board["cpu_mhz"] == 240 and board["heap"]["used_pct"] == 25.0
    assert board["temp_raw"] == 122 and board["temp_c_approx"] == 50.0 and board["fs"] == {"total": 2_097_152, "free": 2_048_000}


# ---------------------------------------------------- device agent on CPython


@pytest.fixture
def device_agent(monkeypatch: pytest.MonkeyPatch):
    """Import device/vplay_agent.py against a fake ``machine`` wired to FakeRadioRegs."""
    radio = FakeRadioRegs()
    out: list[str] = []

    class Pin:
        OUT, IN, PULL_UP, PULL_DOWN = 1, 0, 2, 3

        def __init__(self, n, mode=None, pull=None, value=None):
            self.n, self.v = n, value or 0

        def __call__(self, v=None):
            if v is not None:
                self.v = v
            return self.v

        def value(self):
            return self.v

    class SPI:
        def __init__(self, *a, **k):
            pass

        def deinit(self):
            pass

        def write_readinto(self, tx, rx):
            rx[:] = radio.transfer(bytes(tx))

    machine = types.SimpleNamespace(Pin=Pin, SPI=SPI, mem32={}, freq=lambda *a: 240_000_000)
    fake_time = types.SimpleNamespace(ticks_ms=lambda: 1234, ticks_add=lambda a, b: a + b,
                                      ticks_diff=lambda a, b: a - b)
    fake_select = types.SimpleNamespace(POLLIN=1, poll=lambda: types.SimpleNamespace(register=lambda *a: None))
    monkeypatch.setitem(sys.modules, "machine", machine)
    monkeypatch.setitem(sys.modules, "select", fake_select)
    spec = importlib.util.spec_from_file_location("vplay_agent_under_test", AGENT_SOURCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.time = fake_time
    mod.sys = types.SimpleNamespace(stdout=types.SimpleNamespace(write=out.append), stdin=None)
    agent = mod.Agent(Pins().as_dict())

    def messages():
        return [json.loads(line[len(PREFIX):]) for chunk in out for line in chunk.splitlines()
                if line.startswith(PREFIX)]

    return agent, radio, messages


def test_device_agent_round_trip(device_agent):
    agent, radio, messages = device_agent
    for spec, value in (("RF_CH", 58), ("CONFIG.PWR_UP", 1), ("PRIM_RX", 1), ("SETUP_AW", "3 bytes"),
                        ("RX_ADDR_P0", "D5:55:55:55:55")):
        cmd = decode.write_command(spec, value)
        agent.dispatch(json.dumps({"id": 7, **cmd}))
        ack = [m for m in messages() if m["t"] == "ack"][-1]
        assert ack["ok"], ack
        assert ack["res"]["wrote"] == ack["res"]["read"]
    snap = [m for m in messages() if m["t"] == "radio"][-1]
    out = decode.decode_radio(snap)
    assert out["summary"]["channel"] == 58
    assert out["summary"]["address_width"] == 3
    assert out["pipes"][0]["address"] == "55:55:55"  # 3-byte width shows the low bytes
    assert radio.regs[0x00][0] == 0x0B

    agent.dispatch(json.dumps({"id": 8, "c": "reg_write", "reg": 0x17, "val": 0}))
    assert "not writable" in messages()[-1]["err"]
    agent.dispatch(json.dumps({"id": 9, "c": "gpio_out", "pin": 14, "level": 1}))
    assert "wired to the radio" in messages()[-1]["err"]


# ------------------------------------------------------------ host session


class FakeAgentBoard(Transport):
    """Raw-REPL board that stores uploaded files and runs a scripted agent."""

    backend = "fake"

    def __init__(self) -> None:
        self._open = False
        self.rx = bytearray()
        self.code = bytearray()
        self.files: dict[str, bytes] = {}
        self.running = False
        self.cond = threading.Condition()
        self.runs = 0
        self.uploads = 0

    description = "FakeAgentBoard"

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def set_lines(self, *, dtr: bool, rts: bool) -> None:
        pass

    def set_baudrate(self, baudrate: int) -> None:
        pass

    def _push(self, data: bytes) -> None:
        with self.cond:
            self.rx += data
            self.cond.notify_all()

    def _sha(self, path: str) -> bytes:
        return (hashlib.sha256(self.files[path]).hexdigest() if path in self.files else "missing").encode()

    def write(self, data: bytes) -> None:
        if self.running:
            if b"\x03" in data:
                self.running = False
                self._push(b"\x04Traceback (most recent call last):\r\nKeyboardInterrupt: \r\n\x04>")
                return
            for line in data.decode().splitlines():
                req = json.loads(line)
                msg = {"t": "ack", "id": req["id"], "ok": req["c"] != "bad", "res": "pong"}
                if req["c"] == "bad":
                    msg["err"] = "ValueError: unknown command 'bad'"
                self._push(f"{PREFIX}{json.dumps(msg)}\r\n".encode())
            return
        if data == b"\x05A\x01":
            self._push(b"R\x00")
        elif data.endswith(CTRL_A):
            self.code.clear()
            self._push(RAW_BANNER)
        elif data == CTRL_D:
            self._exec(self.code.decode())
        elif not data.startswith(b"\r"):
            self.code += data

    def _exec(self, code: str) -> None:
        out = b""
        if "a2b_base64" in code:
            path, mode, b64 = re.search(r"open\('(.+?)', '(\w+)'\).*a2b_base64\('(.*?)'\)", code, re.S).groups()
            data = base64.b64decode(b64)
            self.files[path] = data if mode == "wb" else self.files.get(path, b"") + data
        elif "os.rename" in code:
            self.uploads += 1
            self.files["/vplay_agent.py"] = self.files.pop("/vplay_agent.py.tmp")
            out = self._sha("/vplay_agent.py") + b"\r\n"
        elif "hashlib" in code:
            out = self._sha(re.search(r"open\('(.+?)'", code).group(1)) + b"\r\n"
        elif "vplay_agent.run" in code:
            self.runs += 1
            self.running = True
            hello = {"t": "hello", "ms": 1, "agent": "1", "uid": "abc", "reset": "SOFT_RESET",
                     "strap": 0x13, "pins": Pins().as_dict()}
            radio = {"t": "radio", "ms": 2, **_snapshot(FakeRadioRegs())}
            self._push(b"OK" + f"{PREFIX}{json.dumps(hello)}\r\n{PREFIX}{json.dumps(radio)}\r\n".encode())
            return
        self._push(b"OK" + out + b"\x04\x04>")

    def read(self, max_bytes: int = 4096, timeout: float = 0.05) -> bytes:
        with self.cond:
            if not self.rx:
                self.cond.wait(timeout)
            data, self.rx = bytes(self.rx[:max_bytes]), self.rx[max_bytes:]
            return data


def test_agent_session_lifecycle(monkeypatch: pytest.MonkeyPatch):
    board = FakeAgentBoard()
    monkeypatch.setattr("vplay.device.open_transport", lambda cfg: (board.open(), board)[1])
    with DeviceSession(Config()) as dev:
        agent = AgentSession(dev)
        assert agent.install() is True
        assert board.files["/vplay_agent.py"] == agent_source()
        assert agent.install() is False and board.uploads == 1

        seen: list[str] = []
        agent.subscribe(lambda msg, decoded: seen.append(msg["t"]))
        hello = agent.start()
        assert hello["strap"]["mode"] == "SPI flash boot"
        assert agent.command("ping") == "pong"
        with pytest.raises(AgentError, match="unknown command"):
            agent.command("bad")
        deadline = time.monotonic() + 2
        while "radio" not in agent.state and time.monotonic() < deadline:
            time.sleep(0.01)
        assert agent.state["radio"]["summary"]["channel"] == 2
        assert "hello" in seen and "radio" in seen

        agent.stop()
        assert not agent.running and agent.error is None
        assert "KeyboardInterrupt" in agent.result.stderr
        with pytest.raises(AgentError, match="not running"):
            agent.command("ping")
        # The link is released, so ordinary execs work again.
        assert dev.exec("import hashlib\nopen('/x', 'rb')", timeout=2).stdout.strip() == "missing"


def test_device_agent_survives_garbage(device_agent):
    agent, _, messages = device_agent
    agent.dispatch(b"\xff\xfe{garbage")
    ack = messages()[-1]
    assert ack["t"] == "ack" and not ack["ok"] and ack["id"] is None
    agent.dispatch(b'{"id": 3, "c": "ping"}')
    assert messages()[-1] == {**messages()[-1], "id": 3, "ok": True, "res": "pong"}


def test_serial_read_never_reconfigures_port(monkeypatch: pytest.MonkeyPatch):
    """On Windows each ``Serial.timeout`` assignment reprograms the UART and corrupts
    bytes a concurrent write is sending (seen on hardware as lost agent commands)."""
    from vplay.transport.serial_port import SerialTransport

    class FakeSerial:
        is_open = True

        def __init__(self):
            self.buf = bytearray(b"hello")
            self.reads = 0

        @property
        def in_waiting(self):
            return len(self.buf)

        def read(self, n):
            self.reads += 1
            out, self.buf[:] = bytes(self.buf[:n]), self.buf[n:]
            return out

        def __setattr__(self, name, value):
            if name == "timeout":
                raise AssertionError("read() must not change the port timeout")
            object.__setattr__(self, name, value)

    t = SerialTransport.__new__(SerialTransport)
    t._serial = FakeSerial()
    t._port_name = "COMX"
    assert t.read(4096, timeout=0.5) == b"hello"
    start = time.monotonic()
    assert t.read(4096, timeout=0.05) == b""
    assert 0.04 <= time.monotonic() - start < 0.5


# Captured from the lab board (agent running, radio idle) on 2026-11-28.
REAL_GPIO = {
    "pins": [0, 1, 2, 3, 4, 5, 12, 13, 14, 15, 16, 17, 18, 19, 21, 22, 23, 25, 26, 27, 32, 33, 34, 35, 36, 39],
    "mux": [2816, 2560, 2688, 2816, 2688, 2816, 6784, 6656, 6656, 11008, 10752, 2560, 2560, 2560, 2560,
            2560, 2560, 2048, 2048, 2560, 2048, 2048, 2048, 2048, 2048, 2048],
    "osel": [256] * 14 + [257, 257] + [256] * 10,
    "out": 32768, "out1": 0, "en": 102272, "en1": 0, "in": 39593, "in1": 0,
}


def test_decode_real_board_gpio():
    rows = {r["pin"]: r for r in decode.decode_gpio(REAL_GPIO, Pins())["pins"]}
    # HSPI pads are driven by the IO_MUX peripheral function, not GPIO_ENABLE.
    assert (rows[14]["function"], rows[14]["direction"]) == ("HSPICLK", "out")
    assert (rows[13]["function"], rows[13]["direction"]) == ("HSPID", "out")
    assert (rows[12]["function"], rows[12]["direction"]) == ("HSPIQ", "in")
    # Capture predates RTC_IO words: RTC pins must say "unknown", not echo stale IO_MUX bits.
    assert rows[12]["pull"] == "unknown" and rows[34]["pull"] is None
    # CSN / CE are plain GPIO outputs: CSN idles high, CE low (radio snapshot said ce=0).
    assert (rows[15]["function"], rows[15]["direction"], rows[15]["out_level"]) == ("GPIO", "out", 1)
    assert (rows[16]["function"], rows[16]["direction"], rows[16]["out_level"]) == ("GPIO", "out", 0)
    assert (rows[1]["function"], rows[1]["direction"]) == ("U0TXD", "out")
    assert (rows[3]["function"], rows[3]["direction"]) == ("U0RXD", "in")
    # BOOT button pin: GPIO via MCU_SEL 0, input with pull-up, reads high.
    assert (rows[0]["function"], rows[0]["direction"], rows[0]["level"]) == ("GPIO", "in", 1)
    assert all(r["drive_ma"] == 20 for r in rows.values())  # FUN_DRV reset value 2


def test_rtc_pin_pulls_come_from_rtc_io():
    """GPIO4's IO_MUX word says pull-down (its reset value) while RTC_IO says pull-up:
    the board read 1, so RTC_IO wins (seen on hardware)."""
    rtc = [0] * 12
    rtc[(0x94 - 0x84) // 4] = 1 << 27  # TOUCH_PAD0 (GPIO4) RUE
    rtc[(0x8C - 0x84) // 4] = 1 << 23  # XTAL_32K: GPIO32 (X32P) RDE
    msg = {"pins": [4, 32, 33, 17], "mux": [(2 << 12) | (1 << 7), 2 << 12, 2 << 12, (2 << 12) | (1 << 8)],
           "osel": [256] * 4, "rtc": rtc}
    rows = {r["pin"]: r["pull"] for r in decode.decode_gpio(msg)["pins"]}
    assert rows == {4: "up", 32: "down", 33: None, 17: "up"}


def test_dynamic_payload_needs_feature_and_auto_ack():
    regs = FakeRadioRegs()
    regs.regs[0x1D][:] = b"\x04"  # EN_DPL
    regs.regs[0x1C][:] = b"\x03"  # DPL_P0, DPL_P1
    regs.regs[0x01][:] = b"\x01"  # auto-ack on pipe 0 only
    pipes = decode.decode_radio(_snapshot(regs))["pipes"]
    assert (pipes[0]["dynamic"], pipes[1]["dynamic"]) == (True, False)


def test_agent_refuses_commands_longer_than_the_board_receives(monkeypatch):
    board = FakeAgentBoard()
    monkeypatch.setattr("vplay.device.open_transport", lambda cfg: (board.open(), board)[1])
    with DeviceSession(Config()) as dev:
        agent = AgentSession(dev)
        agent.start()
        try:
            with pytest.raises(AgentError, match="bytes"):
                agent.command("ping", pad="x" * 300)
            assert agent.command("ping") == "pong"  # the session is still usable
        finally:
            agent.stop()
