"""vplay resident telemetry agent (MicroPython, runs ON the ESP32).

Uploaded to ``/vplay_agent.py`` by the host and started over the Raw REPL with
``vplay_agent.run(pins)``. It never changes hardware state on its own: it only
reports raw values (registers, memory, pin muxing) and executes explicit commands.
All decoding happens on the host so it can be unit-tested.

Wire protocol (one message per line, both directions are JSON):
    device -> host : ``@V {"t": <type>, "ms": <ticks_ms>, ...}``
    host -> device : ``{"id": <int>, "c": <command>, ...}`` + ``\\n``
"""

import binascii
import gc
import json
import machine
import os
import select
import sys
import time

VERSION = "3"  # 2: scan_start / scan_stop for the live RF portal; 3: pkt mode (gamepad tracer)
PREFIX = "@V "

GPIO_BASE = 0x3FF44000
IOMUX_BASE = 0x3FF49000
# RTC_IO pad registers DR_REG_RTCIO_BASE + 0x84..0xB0 (PAD_DAC1/2, XTAL_32K, TOUCH_PAD0-7).
# On ESP32 the pulls of RTC-capable pins live here, not in IO_MUX FUN_PU/FUN_PD.
RTCIO_BASE = 0x3FF48400
RTC_PAD_OFFS = tuple(range(0x84, 0xB4, 4))
# IO_MUX_x_REG offsets (ESP32 TRM, IO_MUX register summary).
IOMUX_OFF = {
    36: 0x04, 39: 0x10, 34: 0x14, 35: 0x18, 32: 0x1C, 33: 0x20, 25: 0x24, 26: 0x28,
    27: 0x2C, 14: 0x30, 12: 0x34, 13: 0x38, 15: 0x3C, 2: 0x40, 0: 0x44, 4: 0x48,
    16: 0x4C, 17: 0x50, 5: 0x6C, 18: 0x70, 19: 0x74, 21: 0x7C, 22: 0x80, 3: 0x84,
    1: 0x88, 23: 0x8C,
}
PINS = tuple(sorted(IOMUX_OFF))
INPUT_ONLY = (34, 35, 36, 39)
LINK_PINS = (1, 3)  # UART0 = the USB serial link to the host
ADC1_PINS = (32, 33, 34, 35, 36, 39)

# nRF24L01+ register map: (address, size in bytes)
RADIO_REGS = tuple((a, 5 if a in (0x0A, 0x0B, 0x10) else 1) for a in tuple(range(0x18)) + (0x1C, 0x1D))
RADIO_READ_ONLY = (0x08, 0x09, 0x17)


def _hex(b):
    return binascii.hexlify(b).decode()


def _rd(addr):
    return machine.mem32[addr] & 0xFFFFFFFF


class Radio:
    def __init__(self, p):
        self.csn = machine.Pin(p["csn"], machine.Pin.OUT, value=1)
        self.ce = machine.Pin(p["ce"], machine.Pin.OUT)  # keeps the current CE level
        try:
            machine.SPI(p["spi_id"]).deinit()
        except Exception:
            pass
        self.spi = machine.SPI(
            p["spi_id"], baudrate=p["spi_baudrate"], polarity=0, phase=0,
            sck=machine.Pin(p["sck"]), mosi=machine.Pin(p["mosi"]), miso=machine.Pin(p["miso"]),
        )

    def xfer(self, tx):
        rx = bytearray(len(tx))
        self.csn(0)
        try:
            self.spi.write_readinto(tx, rx)
        finally:
            self.csn(1)
        return rx

    def read(self, reg, n=1):
        rx = self.xfer(bytes([reg & 0x1F]) + b"\xff" * n)
        return rx[0], bytes(rx[1:])

    def write(self, reg, data):
        return self.xfer(bytes([0x20 | (reg & 0x1F)]) + bytes(data))[0]

    def snapshot(self):
        regs = {}
        status = None
        for addr, size in RADIO_REGS:
            st, val = self.read(addr, size)
            if status is None:
                status = st
            regs["%02X" % addr] = _hex(val)
        return {"st": status, "ce": self.ce.value(), "r": regs}


SCAN_SAVE = (0x00, 0x01, 0x02, 0x03, 0x05, 0x06, 0x11)


class Scanner:
    """Continuous carrier-detect scanning for the live RF portal.

    Same rules as the rf_survey / rf_dwell presets, all measured on the lab Si24R1:
    register 0x09 only updates when CE drops (so every sample ends with CE low before
    the read), and in the CRC-off 55 55 55 sniffer setup it never reads 1 (so the
    scanner sets CRC on, the default 5-byte address and an empty RX FIFO).

    sweep: one pass over `channels` per frame; frame = bitmask of channels with a hit.
    dwell: round-robin over `channels` for `frame_ms`; frame = (sample index, channel
           index) of every hit plus the sample count, so the host can rebuild timing.
    """

    def __init__(self, radio, mode, channels, listen_us, rf_setup, frame_ms):
        if mode not in ("sweep", "dwell"):
            raise ValueError("mode must be sweep or dwell")
        if listen_us < 170:
            raise ValueError("listen_us must be >= 170 (RX settling + detector delay)")
        if not channels or len(channels) > 126:
            raise ValueError("1-126 channels")
        for c in channels:
            if not 0 <= c <= 125:
                raise ValueError("channels must be 0-125")
        self.r = radio
        self.mode = mode
        self.channels = list(channels)
        self.listen_us = int(listen_us)
        self.frame_ms = int(frame_ms)
        self.frames = 0
        self.saved = {a: radio.read(a)[1][0] for a in SCAN_SAVE}
        self.saved_addr = radio.read(0x0A, 5)[1]
        self.set_ch = [bytes([0x25, c]) for c in self.channels]  # W_REGISTER | RF_CH
        self.rx = bytearray(2)
        r = radio
        r.ce(0)
        r.write(0x00, b"\x0b")  # PWR_UP | PRIM_RX | EN_CRC
        r.write(0x01, b"\x00")
        r.write(0x02, b"\x01")
        r.write(0x03, b"\x03")
        r.write(0x0A, b"\xe7\xe7\xe7\xe7\xe7")
        r.write(0x11, b"\x20")
        r.xfer(b"\xe2")  # FLUSH_RX
        r.write(0x07, b"\x70")
        time.sleep_ms(5)
        r.write(0x06, bytes([rf_setup & 0x2F]))

    def stop(self):
        r = self.r
        r.ce(0)
        r.write(0x0A, self.saved_addr)
        for a, v in self.saved.items():
            r.write(a, bytes([v]))
        r.xfer(b"\xe2")
        r.write(0x07, b"\x70")

    def _sample(self, i):
        r = self.r
        csn, spi, ce, rx = r.csn, r.spi, r.ce, self.rx
        csn(0)
        spi.write(self.set_ch[i])
        csn(1)
        ce(1)
        time.sleep_us(self.listen_us)
        ce(0)
        csn(0)
        spi.write_readinto(b"\x09\xff", rx)
        csn(1)
        return rx[1] & 1

    def frame(self):
        """Scan for one frame and return the message body."""
        t0 = time.ticks_us()
        n = len(self.channels)
        if self.mode == "sweep":
            bits = 0
            for i in range(n):
                if self._sample(i):
                    bits |= 1 << i
            body = {"m": "s", "b": "%x" % bits}
        else:
            hits = []
            samples = 0
            end = self.frame_ms * 1000
            ci = 0
            while True:
                if self._sample(ci):
                    hits.append([samples, ci])
                samples += 1
                ci += 1
                if ci == n:
                    ci = 0
                    if time.ticks_diff(time.ticks_us(), t0) >= end:
                        break
            body = {"m": "d", "n": samples, "h": hits}
        body["t0"] = t0
        body["dt"] = time.ticks_diff(time.ticks_us(), t0)
        body["f"] = self.frames
        self.frames += 1
        return body


PKT_SAVE = SCAN_SAVE + (0x1C, 0x1D)


class PacketRx:
    """Listen-only packet receiver for the gamepad tracer (nothing is transmitted).

    CRC off, no auto-ack, pipe 0 with a caller-given address. Every RX FIFO frame is
    returned raw; the host checks the gamepad's own CRC (vplay/gamepad.py). With several
    channels it hunts: it stays on a channel while packets arrive and moves on after
    `hop_ms` of silence.
    The gamepad sends each packet ~3 times about 0.85 ms apart; a frame identical to the
    previous one is counted in "d" instead of being sent (keeps the 115200-baud link light).
    frame: {"m": "p", "p": [[us since t0, channel index, hex], ...], "x": dropped, "d": dups, "ci": idx}
    """

    def __init__(self, radio, channels, addr, aw, rf_setup, pw, frame_ms, hop_ms, max_pkts):
        if not channels or len(channels) > 16:
            raise ValueError("1-16 channels")
        for c in channels:
            if not 0 <= c <= 125:
                raise ValueError("channels must be 0-125")
        ab = binascii.unhexlify(addr)
        if not 0 <= aw <= 3 or len(ab) != (aw + 2 if aw else 2):
            raise ValueError("addr must have aw+2 bytes (aw 0 = 2 bytes)")
        if not 1 <= pw <= 32:
            raise ValueError("pw must be 1-32")
        self.r = radio
        self.mode = "pkt"
        self.channels = list(channels)
        self.listen_us = 0
        self.frame_ms = int(frame_ms)
        self.hop_us = int(hop_ms) * 1000
        self.max_pkts = int(max_pkts)
        self.pw = pw
        self.frames = 0
        self.saved = {a: radio.read(a)[1][0] for a in PKT_SAVE}
        self.saved_addr = radio.read(0x0A, 5)[1]
        self.nop = bytearray(b"\xff")
        self.st = bytearray(1)
        self.tpl = bytearray(b"\x61" + b"\xff" * pw)  # R_RX_PAYLOAD
        self.pb = bytearray(pw + 1)
        r = radio
        r.ce(0)
        r.write(0x00, b"\x03")  # PWR_UP | PRIM_RX, CRC off
        r.write(0x01, b"\x00")
        r.write(0x02, b"\x01")
        r.write(0x1C, b"\x00")
        r.write(0x1D, b"\x00")
        r.write(0x03, bytes([aw]))
        r.write(0x0A, ab)
        r.write(0x11, bytes([pw]))
        r.write(0x06, bytes([rf_setup & 0x2F]))
        self.ci = 0
        self.last_data = b""
        self._tune(0)
        self.last_rx = time.ticks_us()

    def _tune(self, ci):
        r = self.r
        r.ce(0)
        r.write(0x05, bytes([self.channels[ci]]))
        r.xfer(b"\xe2")
        r.write(0x07, b"\x70")
        r.ce(1)
        self.ci = ci

    def stop(self):
        r = self.r
        r.ce(0)
        r.write(0x0A, self.saved_addr)
        for a, v in self.saved.items():
            r.write(a, bytes([v]))
        r.xfer(b"\xe2")
        r.write(0x07, b"\x70")

    def frame(self):
        r = self.r
        csn, xfer = r.csn, r.spi.write_readinto
        nop, st, tpl, pb = self.nop, self.st, self.tpl, self.pb
        tus, tdf = time.ticks_us, time.ticks_diff
        t0 = tus()
        end = self.frame_ms * 1000
        pk = []
        dropped = 0
        dups = 0
        n = len(self.channels)
        while True:
            csn(0)
            xfer(nop, st)
            csn(1)
            now = tus()
            if (st[0] & 0x0E) != 0x0E:  # RX_P_NO != 111: a frame is waiting
                csn(0)
                xfer(tpl, pb)
                csn(1)
                data = bytes(pb[1:])
                if data == self.last_data:
                    dups += 1  # the gamepad repeats each packet ~3x; send it once
                elif len(pk) < self.max_pkts:
                    pk.append([tdf(now, t0), self.ci, _hex(data)])
                else:
                    dropped += 1
                self.last_data = data
                self.last_rx = now
            elif n > 1 and tdf(now, self.last_rx) >= self.hop_us:
                self._tune((self.ci + 1) % n)
                self.last_rx = now
            if tdf(now, t0) >= end:
                break
        body = {"m": "p", "p": pk, "x": dropped, "d": dups, "ci": self.ci, "t0": t0, "dt": tdf(tus(), t0),
                "f": self.frames}
        self.frames += 1
        return body


class Agent:
    def __init__(self, pins):
        self.pins = pins
        self.radio_pins = tuple(pins[k] for k in ("sck", "mosi", "miso", "csn", "ce"))
        self.radio = Radio(pins)
        self.rates = {"board": 1000, "gpio": 250, "radio": 250}
        self.due = {"board": 0, "gpio": 0, "radio": 0}
        self.poll = select.poll()
        self.poll.register(sys.stdin, select.POLLIN)
        self.stdin = getattr(sys.stdin, "buffer", sys.stdin)
        self.line = bytearray()
        self.scanner = None

    # --------------------------------------------------------------- output

    def emit(self, t, d):
        d["t"] = t
        d["ms"] = time.ticks_ms()
        sys.stdout.write(PREFIX + json.dumps(d) + "\n")

    def hello(self):
        import ubinascii

        causes = {}
        for name in ("PWRON_RESET", "HARD_RESET", "WDT_RESET", "DEEPSLEEP_RESET", "SOFT_RESET"):
            if hasattr(machine, name):
                causes[getattr(machine, name)] = name
        rc = machine.reset_cause()
        self.emit("hello", {
            "agent": VERSION,
            "fw": sys.version,
            "machine": os.uname().machine,
            "uid": ubinascii.hexlify(machine.unique_id()).decode(),
            "reset": causes.get(rc, str(rc)),
            "strap": _rd(GPIO_BASE + 0x38),
            "pins": self.pins,
        })

    def board(self):
        fs = os.statvfs("/")
        try:
            import esp32

            temp = esp32.raw_temperature()
        except Exception:
            temp = None
        return {
            "freq": machine.freq(),
            "free": gc.mem_free(),
            "alloc": gc.mem_alloc(),
            "temp_f": temp,
            "fs": [fs[0], fs[2], fs[3]],
        }

    def gpio(self):
        return {
            "out": _rd(GPIO_BASE + 0x04),
            "out1": _rd(GPIO_BASE + 0x10),
            "en": _rd(GPIO_BASE + 0x20),
            "en1": _rd(GPIO_BASE + 0x2C),
            "in": _rd(GPIO_BASE + 0x3C),
            "in1": _rd(GPIO_BASE + 0x40),
            "pins": PINS,
            "mux": [_rd(IOMUX_BASE + IOMUX_OFF[p]) for p in PINS],
            "osel": [_rd(GPIO_BASE + 0x530 + 4 * p) & 0x7FF for p in PINS],
            "rtc": [_rd(RTCIO_BASE + o) for o in RTC_PAD_OFFS],
        }

    def send(self, kind):
        if kind == "board":
            self.emit("board", self.board())
        elif kind == "gpio":
            self.emit("gpio", self.gpio())
        else:
            self.emit("radio", self.radio.snapshot())

    # ------------------------------------------------------------- commands

    def _check_gpio_writable(self, pin):
        if pin not in PINS:
            raise ValueError("GPIO%d is not on the header" % pin)
        if pin in LINK_PINS:
            raise ValueError("GPIO%d carries the USB serial link" % pin)
        if pin in self.radio_pins:
            raise ValueError("GPIO%d is wired to the radio" % pin)
        if pin in INPUT_ONLY:
            raise ValueError("GPIO%d is input-only" % pin)

    def handle(self, req):
        c = req.get("c")
        if self.scanner is not None and c in ("reg_write", "reg_bits", "ce", "flush_rx", "flush_tx"):
            raise ValueError("radio is busy scanning; send scan_stop first")
        if c == "ping":
            return "pong"
        if c == "snapshot":
            for k in ("board", "gpio", "radio"):
                self.send(k)
            return None
        if c == "rates":
            for k in ("board", "gpio", "radio"):
                if k in req:
                    v = int(req[k])
                    if k == "board":
                        v = min(max(v, 250), 10000)  # board doubles as the heartbeat
                    elif v:
                        v = min(max(v, 50), 10000)
                    self.rates[k] = v
                    self.due[k] = 0
            return self.rates
        if c in ("reg_write", "reg_bits"):
            reg = int(req["reg"])
            size = dict(RADIO_REGS).get(reg)
            if size is None or reg in RADIO_READ_ONLY:
                raise ValueError("register 0x%02X is not writable" % reg)
            if c == "reg_bits":
                if size != 1:
                    raise ValueError("reg_bits needs a 1-byte register")
                mask = int(req["mask"]) & 0xFF
                cur = self.radio.read(reg)[1][0]
                data = bytes([(cur & ~mask) | (int(req["val"]) & mask)])
            else:
                val = req["val"]
                data = bytes(val) if isinstance(val, list) else bytes([int(val) & 0xFF])
                if len(data) != size:
                    raise ValueError("register 0x%02X takes %d byte(s)" % (reg, size))
            self.radio.write(reg, data)
            back = self.radio.read(reg, size)[1]
            self.send("radio")
            return {"reg": reg, "wrote": _hex(data), "read": _hex(back)}
        if c == "ce":
            self.radio.ce(1 if req["level"] else 0)
            self.send("radio")
            return {"ce": self.radio.ce.value()}
        if c in ("flush_rx", "flush_tx"):
            self.radio.xfer(bytes([0xE2 if c == "flush_rx" else 0xE1]))
            self.send("radio")
            return None
        if c == "gpio_out":
            pin = int(req["pin"])
            self._check_gpio_writable(pin)
            machine.Pin(pin, machine.Pin.OUT, value=1 if req["level"] else 0)
            self.send("gpio")
            return {"pin": pin}
        if c == "gpio_in":
            pin = int(req["pin"])
            self._check_gpio_writable(pin)
            pull = {"up": machine.Pin.PULL_UP, "down": machine.Pin.PULL_DOWN}.get(req.get("pull"))
            machine.Pin(pin, machine.Pin.IN, pull)
            self.send("gpio")
            return {"pin": pin}
        if c == "adc":
            pin = int(req["pin"])
            if pin not in ADC1_PINS or pin in self.radio_pins:
                raise ValueError("GPIO%d is not a free ADC1 pin" % pin)
            adc = machine.ADC(machine.Pin(pin), atten=machine.ADC.ATTN_11DB)
            res = {"pin": pin, "raw": adc.read_u16(), "uv": adc.read_uv()}
            self.send("gpio")
            return res
        if c == "scan_start":
            if self.scanner is not None:
                self.scanner.stop()
                self.scanner = None
            mode = req.get("mode", "sweep")
            if mode == "pkt":
                self.scanner = PacketRx(self.radio, req.get("channels") or [37], str(req.get("addr", "")),
                                        int(req.get("aw", 3)), int(req.get("rf_setup", 0x07)),
                                        int(req.get("pw", 20)), int(req.get("frame_ms", 100)),
                                        int(req.get("hop_ms", 50)), int(req.get("max_pkts", 24)))
                return {"mode": mode, "channels": self.scanner.channels, "listen_us": 0,
                        "frame_ms": self.scanner.frame_ms, "pw": self.scanner.pw}
            channels = req.get("channels") or list(range(126))
            self.scanner = Scanner(self.radio, mode, channels, int(req.get("listen_us", 170)),
                                   int(req.get("rf_setup", 0x0F)), int(req.get("frame_ms", 100)))
            return {"mode": mode, "channels": self.scanner.channels, "listen_us": self.scanner.listen_us,
                    "frame_ms": self.scanner.frame_ms}
        if c == "scan_stop":
            if self.scanner is not None:
                self.scanner.stop()
                self.scanner = None
            self.send("radio")
            return None
        if c == "freq":
            hz = int(req["hz"])
            if hz not in (80000000, 160000000, 240000000):
                raise ValueError("CPU frequency must be 80, 160 or 240 MHz")
            machine.freq(hz)
            self.send("board")
            return {"freq": machine.freq()}
        raise ValueError("unknown command %r" % c)

    def dispatch(self, line):
        rid = None
        try:
            if not isinstance(line, str):
                line = line.decode()
            req = json.loads(line)
            rid = req.get("id")
            res = self.handle(req)
            self.emit("ack", {"id": rid, "ok": True, "res": res})
        except KeyboardInterrupt:
            raise
        except Exception as e:
            self.emit("ack", {"id": rid, "ok": False, "err": "%s: %s" % (type(e).__name__, e)})

    # ----------------------------------------------------------------- loop

    def pump_input(self):
        # Read raw bytes: a corrupted byte must become an error ack, not a UnicodeError
        # that kills the agent.
        while self.poll.poll(0):
            ch = self.stdin.read(1)
            if not ch:
                break
            if isinstance(ch, str):
                ch = ch.encode()
            if ch == b"\n":
                line, self.line = bytes(self.line), bytearray()
                if line:
                    self.dispatch(line)
            elif ch != b"\r":
                self.line += ch
                if len(self.line) > 1024:
                    self.line = bytearray()

    def run(self):
        self.hello()
        try:
            self._loop()
        finally:
            if self.scanner is not None:  # Ctrl-C / error: leave the radio as we found it
                self.scanner.stop()
                self.scanner = None

    def _loop(self):
        while True:
            now = time.ticks_ms()
            if self.scanner is not None:
                try:
                    self.emit("scan", self.scanner.frame())
                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    self.emit("log", {"msg": "scan failed, stopped: %s" % e})
                    self.scanner.stop()
                    self.scanner = None
            for kind in ("board", "gpio", "radio"):
                if self.scanner is not None and kind != "board":
                    continue  # register / pin reads would interleave with scanning
                rate = self.rates[kind]
                if rate and time.ticks_diff(now, self.due[kind]) >= 0:
                    self.due[kind] = time.ticks_add(now, rate)
                    try:
                        self.send(kind)
                    except KeyboardInterrupt:
                        raise
                    except Exception as e:
                        self.emit("log", {"msg": "%s read failed: %s" % (kind, e)})
            if self.scanner is None:
                self.poll.poll(5)
            self.pump_input()


def run(pins):
    gc.collect()
    Agent(pins).run()
