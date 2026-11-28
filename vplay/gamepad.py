"""Decoder for the lab gamepad's 2.4 GHz packets (measured on 2026-11-29, JOURNAL Session 11).

Everything here comes from captures of the lab controller, not from a datasheet:

* **Rate 1 Mbps.** The nRF24 demodulator gives pure noise at 2 Mbps. At 1 Mbps the frames
  repeat bit for bit (``captures/pkt2-20261129-000036-probe1m-0.json``: 113 of 155 frames
  carry the same 196-bit packet at the same offset).
* **Preamble 0xAA, then a fixed 40-bit word** ``84 53 BF C9 B1`` (on-air order, MSB first).
  Sniffed by matching the 2 bytes ``00 AA`` (run-in + preamble). Using the 40-bit word as
  the radio's own 5-byte RX address makes the radio lock onto real packets only.
* **CRC-16/CCITT polynomial 0x1021, MSB first, in bits 180-195.** It was found by testing
  all 65,536 16-bit polynomials on XORs of distinct packet pairs. Only 0x1021 fit all 12
  pairs (any init, whitening or prefix cancels in a pair XOR).
  Over bits 0..179 with init 0, ``crc ^ bits[180:196] == 0x9F9A`` for 137 of 162
  packets; the other 25 have bit errors.
* **Timing:** each packet is sent ~3 times about 0.85 ms apart, then the next one ~15 ms
  later. **Bits 62-63 are a 2-bit counter that counts down** by one per new packet (bits
  177-178 follow it too, so they vary while idle).
* **Bits 62-63 are the counter.** Bits ~150-179 take a few distinct values
  (candidate button/state data). What each bit *means* is learned per controller
  with :class:`ButtonMap` (idle vs. one button held), never assumed.

Bit numbering: bit 0 is the first bit after the 0xAA preamble, i.e. the MSB of 0x84.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ONAIR_ADDRESS = bytes.fromhex("8453bfc9b1")
# nRF24 RX_ADDR registers are written LSByte first and sent MSByte first on air.
REGISTER_ADDRESS_HEX = ONAIR_ADDRESS[::-1].hex()  # "b1c9bf5384"
ADDRESS_BITS = "".join(f"{b:08b}" for b in ONAIR_ADDRESS)
# Constant prefix used to align promiscuous (00 AA trigger) frames: bits 0..39.
SYNC_BITS = ADDRESS_BITS

PACKET_BITS = 196
CRC_START = 180
CRC_XOR = 0x9F9A  # crc16_ccitt(init=0, bits[0:180]) XOR bits[180:196] on every valid packet
COUNTER = (62, 64)

# Observed layout (start, end, name, what we know). Bits that change are found from data.
FIELDS: tuple[tuple[int, int, str, str], ...] = (
    (0, 40, "address", "fixed 40-bit sync/address 84 53 BF C9 B1"),
    (40, 62, "fixed", "constant in every capture"),
    (62, 64, "counter", "2-bit rolling counter"),
    (64, 150, "fixed", "constant in every capture so far"),
    (150, 180, "state", "takes a few distinct values; button/state candidate"),
    (180, 196, "crc", "CRC-16/CCITT 0x1021, MSB first"),
)

# Default receive setup for the board (agent pkt mode).
RF_SETUP_1M = 0x07  # 1 Mbps, +7 dBm (Si24R1 PA table; RX does not use the PA)
DEFAULT_CHANNELS = (37, 13, 58, 14, 38, 57, 12, 36, 59)  # strongest first (2026-11-28/29)
EXACT_PW = 20  # payload bytes after the 5-byte address: bits 40..199 (packet ends at 196)


def hex_bits(hexstr: str) -> str:
    return "".join(f"{b:08b}" for b in bytes.fromhex(hexstr))


def crc16_bits(bits: str, init: int = 0) -> int:
    c = init
    for ch in bits:
        fb = ((c >> 15) & 1) ^ (ch == "1")
        c = (c << 1) & 0xFFFF
        if fb:
            c ^= 0x1021
    return c


def crc_ok(bits: str) -> bool:
    if len(bits) < PACKET_BITS:
        return False
    return crc16_bits(bits[:CRC_START]) ^ int(bits[CRC_START:PACKET_BITS], 2) == CRC_XOR


@dataclass
class Packet:
    bits: str  # PACKET_BITS long, bit 0 = MSB of 0x84
    valid: bool
    counter: int
    t_us: int | None = None
    channel: int | None = None

    def field(self, start: int, end: int) -> str:
        return self.bits[start:end]

    def to_dict(self) -> dict[str, Any]:
        return {"bits": self.bits, "ok": self.valid, "ctr": self.counter, "t_us": self.t_us,
                "ch": self.channel}


def decode_frame(hexstr: str, exact: bool = True, t_us: int | None = None,
                 channel: int | None = None) -> Packet | None:
    """Decode one RX FIFO frame.

    exact=True : the radio matched the 5-byte address, so the frame starts at bit 40.
    exact=False: promiscuous frame (``00 AA`` match); find the 40-bit sync word inside it.
    Returns None when the frame does not hold a full packet.
    """
    raw = hex_bits(hexstr)
    if exact:
        bits = ADDRESS_BITS + raw
    else:
        i = raw.find(SYNC_BITS)
        if i < 0:
            return None
        bits = raw[i:]
    if len(bits) < PACKET_BITS:
        return None
    bits = bits[:PACKET_BITS]
    return Packet(bits=bits, valid=crc_ok(bits), counter=int(bits[COUNTER[0]:COUNTER[1]], 2),
                  t_us=t_us, channel=channel)


def varying_bits(packets: Iterable[Packet], start: int = 0, end: int = CRC_START) -> list[int]:
    """Bit positions (in [start, end)) that are not the same in every packet."""
    pk = [p for p in packets if p.valid]
    if not pk:
        return []
    ref = pk[0].bits
    return [i for i in range(start, end) if any(p.bits[i] != ref[i] for p in pk)]


def majority(packets: Iterable[Packet]) -> str:
    pk = [p.bits for p in packets if p.valid]
    if not pk:
        return ""
    return "".join(Counter(b[i] for b in pk).most_common(1)[0][0] for i in range(PACKET_BITS))


# ------------------------------------------------------------------ button map


@dataclass
class ButtonMap:
    """What each button does to the packet, learned from the controller itself.

    Learning a button: hold only that button while packets arrive. A bit belongs to the
    button when it is steady (>= ``STEADY`` of the held packets) at a value different
    from the idle majority, and it does not toggle while idle (counter, CRC and other
    idle-varying bits are excluded).
    """

    idle: str = ""
    idle_varying: list[int] = field(default_factory=list)
    buttons: dict[str, dict[str, int]] = field(default_factory=dict)  # name -> {bit: value}
    notes: dict[str, Any] = field(default_factory=dict)

    STEADY = 0.9
    MIN_PACKETS = 8

    def learn_idle(self, packets: list[Packet]) -> dict[str, Any]:
        pk = [p for p in packets if p.valid]
        if len(pk) < self.MIN_PACKETS:
            raise ValueError(f"need >= {self.MIN_PACKETS} CRC-valid packets, got {len(pk)}")
        self.idle = majority(pk)
        self.idle_varying = varying_bits(pk, 0, CRC_START)
        return {"packets": len(pk), "varying": self.idle_varying}

    def learn_button(self, name: str, packets: list[Packet]) -> dict[str, Any]:
        if not self.idle:
            raise ValueError("learn idle first (no buttons pressed)")
        pk = [p for p in packets if p.valid]
        if len(pk) < self.MIN_PACKETS:
            raise ValueError(f"need >= {self.MIN_PACKETS} CRC-valid packets, got {len(pk)}")
        skip = set(self.idle_varying) | set(range(COUNTER[0], COUNTER[1]))
        found: dict[str, int] = {}
        for i in range(CRC_START):
            if i in skip:
                continue
            ones = sum(p.bits[i] == "1" for p in pk) / len(pk)
            val = 1 if ones >= self.STEADY else 0 if ones <= 1 - self.STEADY else None
            if val is not None and str(val) != self.idle[i]:
                found[str(i)] = val
        if not found:
            raise ValueError(f"no bit changed steadily while {name!r} was held "
                             f"({len(pk)} packets); hold it for the whole window")
        self.buttons[name] = found
        return {"button": name, "packets": len(pk), "bits": found}

    def pressed(self, pkt: Packet) -> list[str]:
        if not pkt.valid:
            return []
        return [n for n, bits in self.buttons.items()
                if all(pkt.bits[int(i)] == str(v) for i, v in bits.items())]

    def overlaps(self) -> list[tuple[str, str, list[str]]]:
        """Button pairs that share bits (a mapping problem worth showing)."""
        names = sorted(self.buttons)
        out = []
        for a_i, a in enumerate(names):
            for b in names[a_i + 1:]:
                common = sorted(set(self.buttons[a]) & set(self.buttons[b]), key=int)
                if common:
                    out.append((a, b, common))
        return out

    def to_dict(self) -> dict[str, Any]:
        return {"version": 1, "idle": self.idle, "idle_varying": self.idle_varying,
                "buttons": self.buttons, "notes": self.notes}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ButtonMap":
        return cls(idle=d.get("idle", ""), idle_varying=list(d.get("idle_varying", [])),
                   buttons={k: {str(i): int(v) for i, v in b.items()} for k, b in d.get("buttons", {}).items()},
                   notes=dict(d.get("notes", {})))

    def save(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")

    @classmethod
    def load(cls, path: str | Path) -> "ButtonMap":
        p = Path(path)
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8"))) if p.exists() else cls()
