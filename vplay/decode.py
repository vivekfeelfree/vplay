"""Decode raw agent telemetry into human-readable, UI-ready state.

The on-board agent only reports raw numbers; every interpretation lives here so it
is unit-testable and shared by the web UI (via :func:`schema`) and the CLI.

Sources: nRF24L01+ Product Specification v1.0 (register map, section 9), Si24R1
datasheet (3-bit PA table), ESP32 Technical Reference Manual (GPIO / IO_MUX).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from vplay.config import Pins

# ============================================================== nRF24L01+ radio


@dataclass(frozen=True)
class Field:
    name: str
    hi: int
    lo: int
    desc: str
    values: dict[int, str] | None = None
    writable: bool = True

    def extract(self, byte: int) -> int:
        return (byte >> self.lo) & ((1 << (self.hi - self.lo + 1)) - 1)

    @property
    def mask(self) -> int:
        return ((1 << (self.hi - self.lo + 1)) - 1) << self.lo


@dataclass(frozen=True)
class Register:
    addr: int
    name: str
    desc: str
    reset: str  # datasheet reset value, hex, LSByte first for multi-byte registers
    access: str = "rw"  # rw | r | w1c (STATUS flags are cleared by writing 1)
    size: int = 1
    fields: tuple[Field, ...] = field(default_factory=tuple)

    @property
    def writable(self) -> bool:
        return self.access != "r"


def _flag(name: str, bit: int, desc: str, writable: bool = True) -> Field:
    return Field(name, bit, bit, desc, None, writable)


def _pipes(prefix: str, desc: str) -> tuple[Field, ...]:
    return tuple(_flag(f"{prefix}{p}", p, f"{desc} pipe {p}") for p in range(5, -1, -1))


def _rx_pw(pipe: int) -> Register:
    return Register(0x11 + pipe, f"RX_PW_P{pipe}", f"Static payload width, pipe {pipe}", "00", fields=(
        Field(f"RX_PW_P{pipe}", 5, 0, "Bytes in RX payload (0 = pipe unused, 1-32)"),
    ))


def _rx_addr_lsb(pipe: int) -> Register:
    return Register(
        0x0A + pipe, f"RX_ADDR_P{pipe}",
        f"RX address pipe {pipe} (LSByte only, upper bytes shared with pipe 1)",
        f"{0xC1 + pipe:02X}",
    )


REGISTERS: tuple[Register, ...] = (
    Register(0x00, "CONFIG", "Power, mode, CRC and IRQ masks", "08", fields=(
        _flag("MASK_RX_DR", 6, "Hide RX_DR on the IRQ pin"),
        _flag("MASK_TX_DS", 5, "Hide TX_DS on the IRQ pin"),
        _flag("MASK_MAX_RT", 4, "Hide MAX_RT on the IRQ pin"),
        _flag("EN_CRC", 3, "Enable CRC (forced on if any EN_AA bit is set)"),
        Field("CRCO", 2, 2, "CRC length", {0: "1 byte", 1: "2 bytes"}),
        _flag("PWR_UP", 1, "Power up the radio"),
        Field("PRIM_RX", 0, 0, "Primary mode", {0: "PTX (transmitter)", 1: "PRX (receiver)"}),
    )),
    Register(0x01, "EN_AA", "Enhanced ShockBurst auto-acknowledge", "3F",
             fields=_pipes("ENAA_P", "Auto-ack on")),
    Register(0x02, "EN_RXADDR", "Enabled RX pipes", "03",
             fields=_pipes("ERX_P", "Receive on")),
    Register(0x03, "SETUP_AW", "Address width (all pipes)", "03", fields=(
        Field("AW", 1, 0, "Address width",
              {0: "illegal", 1: "3 bytes", 2: "4 bytes", 3: "5 bytes"}),
    )),
    Register(0x04, "SETUP_RETR", "Automatic retransmission", "03", fields=(
        Field("ARD", 7, 4, "Auto-retransmit delay, (n+1) x 250 us"),
        Field("ARC", 3, 0, "Auto-retransmit count (0 = disabled)"),
    )),
    Register(0x05, "RF_CH", "RF channel, F = 2400 + n MHz", "02", fields=(
        Field("RF_CH", 6, 0, "Channel 0-125"),
    )),
    Register(0x06, "RF_SETUP", "Data rate and output power", "0E", fields=(
        _flag("CONT_WAVE", 7, "Continuous carrier transmit (test mode)"),
        _flag("RF_DR_LOW", 5, "250 kbps (overrides RF_DR_HIGH)"),
        _flag("PLL_LOCK", 4, "Force PLL lock (test only; Si24R1: reserved, must be 0)"),
        _flag("RF_DR_HIGH", 3, "2 Mbps when RF_DR_LOW = 0"),
        Field("RF_PWR", 2, 0, "PA level; chip dependent, see radio summary"),
    )),
    Register(0x07, "STATUS", "IRQ flags, RX pipe and TX FIFO full", "0E", access="w1c", fields=(
        _flag("RX_DR", 6, "Data ready in RX FIFO (write 1 to clear)"),
        _flag("TX_DS", 5, "Packet transmitted (write 1 to clear)"),
        _flag("MAX_RT", 4, "Max retransmits hit (write 1 to clear)"),
        Field("RX_P_NO", 3, 1, "Pipe of the RX FIFO head",
              {**{p: f"pipe {p}" for p in range(6)}, 6: "not used", 7: "RX FIFO empty"},
              writable=False),
        _flag("TX_FULL", 0, "TX FIFO full", writable=False),
    )),
    Register(0x08, "OBSERVE_TX", "Transmit statistics", "00", access="r", fields=(
        Field("PLOS_CNT", 7, 4, "Lost packets (reset by writing RF_CH)", writable=False),
        Field("ARC_CNT", 3, 0, "Retransmits of the current packet", writable=False),
    )),
    Register(0x09, "RPD", "Received power detector", "00", access="r", fields=(
        _flag("RPD", 0, "Carrier detected on this channel (nRF24L01+ > -64 dBm, Si24R1 > -60 dBm)",
              writable=False),
    )),
    Register(0x0A, "RX_ADDR_P0", "RX address pipe 0", "E7E7E7E7E7", size=5),
    Register(0x0B, "RX_ADDR_P1", "RX address pipe 1", "C2C2C2C2C2", size=5),
    *(_rx_addr_lsb(p) for p in range(2, 6)),
    Register(0x10, "TX_ADDR", "Transmit address (= RX_ADDR_P0 for auto-ack)", "E7E7E7E7E7", size=5),
    *(_rx_pw(p) for p in range(6)),
    Register(0x17, "FIFO_STATUS", "FIFO state", "11", access="r", fields=(
        _flag("TX_REUSE", 6, "Reusing last TX payload", writable=False),
        _flag("TX_FULL", 5, "TX FIFO full", writable=False),
        _flag("TX_EMPTY", 4, "TX FIFO empty", writable=False),
        _flag("RX_FULL", 1, "RX FIFO full", writable=False),
        _flag("RX_EMPTY", 0, "RX FIFO empty", writable=False),
    )),
    Register(0x1C, "DYNPD", "Dynamic payload length per pipe", "00",
             fields=_pipes("DPL_P", "Dynamic payload on")),
    Register(0x1D, "FEATURE", "Optional features", "00", fields=(
        _flag("EN_DPL", 2, "Enable dynamic payload length"),
        _flag("EN_ACK_PAY", 1, "Enable payload with ACK"),
        _flag("EN_DYN_ACK", 0, "Enable W_TX_PAYLOAD_NOACK"),
    )),
)

REGISTER_BY_ADDR: dict[int, Register] = {r.addr: r for r in REGISTERS}
REGISTER_BY_NAME: dict[str, Register] = {r.name: r for r in REGISTERS}

#: Output power per RF_PWR code. The nRF24L01+ uses bits 2:1 (bit 0 is "don't care");
#: the Si24R1 uses all three bits and goes up to +7 dBm.
#: Si24R1 row: Si24R1 datasheet Rev 1.2 (2024-04-03), RF_SETUP, p. 22.
PA_TABLES: dict[str, dict[int, str]] = {
    "nrf24l01p": {0: "-18 dBm", 1: "-12 dBm", 2: "-6 dBm", 3: "0 dBm"},
    "si24r1": {0: "-12 dBm", 1: "-6 dBm", 2: "-4 dBm", 3: "0 dBm",
               4: "+1 dBm", 5: "+3 dBm", 6: "+4 dBm", 7: "+7 dBm"},
}
CHIPS = tuple(PA_TABLES)
#: Received-power detector threshold of register 0x09 (nRF24L01+ "RPD"; the Si24R1
#: datasheet calls it "RSSI": 0 means received power below -60 dBm).
CARRIER_THRESHOLD_DBM = {"nrf24l01p": -64, "si24r1": -60}
DEFAULT_CHIP = "si24r1"  # the PA+LNA module used in this lab (see JOURNAL.md)


def find_field(spec: str) -> tuple[Register, Field | None]:
    """Resolve ``"RF_CH"``, ``"CONFIG.PWR_UP"`` or ``"0x05"`` to a register (and field).

    A bare name that is not a register is looked up as a unique field name, so
    ``"PWR_UP"`` works too.
    """
    spec = spec.strip().upper()
    reg_name, _, field_name = spec.partition(".")
    reg: Register | None = None
    if reg_name.startswith("0X"):
        reg = REGISTER_BY_ADDR.get(int(reg_name, 16))
    else:
        reg = REGISTER_BY_NAME.get(reg_name)
    if reg is None and not field_name:
        hits = [(r, f) for r in REGISTERS for f in r.fields if f.name == reg_name]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            names = ", ".join(f"{r.name}.{f.name}" for r, f in hits)
            raise KeyError(f"{reg_name!r} is ambiguous: {names}")
    if reg is None:
        raise KeyError(f"unknown register {reg_name!r}")
    if not field_name:
        # A register with a single field (RF_CH, SETUP_AW, RX_PW_Px) means that field,
        # so named values work and reserved bits are preserved.
        return reg, (reg.fields[0] if len(reg.fields) == 1 else None)
    for f in reg.fields:
        if f.name == field_name:
            return reg, f
    raise KeyError(f"{reg.name} has no field {field_name!r}")


def parse_value(text: str, fld: Field | None = None) -> int:
    """Parse ``"58"``, ``"0x3A"``, ``"0b11"`` or a named value such as ``"2 bytes"``."""
    text = text.strip()
    if fld is not None and fld.values:
        for code, label in fld.values.items():
            if label.lower() == text.lower():
                return code
    if text.lower() in ("on", "true", "yes"):
        return 1
    if text.lower() in ("off", "false", "no"):
        return 0
    return int(text, 0)


def write_command(spec: str, value: int | str) -> dict[str, Any]:
    """Build the agent command that sets ``spec`` (see :func:`find_field`) to ``value``.

    Fields become read-modify-write ``reg_bits`` commands; whole registers become
    ``reg_write`` (multi-byte values are given MSByte first, as addresses are written).
    """
    reg, fld = find_field(spec)
    if not reg.writable:
        raise ValueError(f"{reg.name} is read-only")
    if fld is not None:
        if not fld.writable:
            raise ValueError(f"{reg.name}.{fld.name} is read-only")
        v = parse_value(value, fld) if isinstance(value, str) else int(value)
        limit = (1 << (fld.hi - fld.lo + 1)) - 1
        if not 0 <= v <= limit:
            raise ValueError(f"{reg.name}.{fld.name} takes 0..{limit}, got {v}")
        return {"c": "reg_bits", "reg": reg.addr, "mask": fld.mask, "val": v << fld.lo}
    if reg.size > 1:
        raw = value if isinstance(value, str) else f"{int(value):0{reg.size * 2}X}"
        data = bytes.fromhex(raw.removeprefix("0x").removeprefix("0X").replace(":", "").replace(" ", ""))
        if len(data) != reg.size:
            raise ValueError(f"{reg.name} takes {reg.size} bytes, got {len(data)}")
        return {"c": "reg_write", "reg": reg.addr, "val": list(reversed(data))}
    v = parse_value(value) if isinstance(value, str) else int(value)
    if not 0 <= v <= 0xFF:
        raise ValueError(f"{reg.name} takes one byte, got {v}")
    return {"c": "reg_write", "reg": reg.addr, "val": v}


def _addr_text(lsb_first: bytes, width: int) -> str:
    """Addresses are clocked out LSByte first; show them MSByte first as usual."""
    return ":".join(f"{b:02X}" for b in reversed(lsb_first[:width]))


def decode_radio(snap: dict[str, Any], chip: str = DEFAULT_CHIP) -> dict[str, Any]:
    """Interpret a ``radio`` message: ``{"st": int, "ce": 0|1, "r": {"00": "08", ...}}``."""
    if chip not in PA_TABLES:
        raise ValueError(f"unknown chip {chip!r}; choose from {CHIPS}")
    raw = {int(k, 16): bytes.fromhex(v) for k, v in snap.get("r", {}).items()}
    byte = {a: v[0] for a, v in raw.items() if v}

    registers = []
    for reg in REGISTERS:
        if reg.addr not in raw:
            continue
        value = raw[reg.addr]
        entry: dict[str, Any] = {
            "addr": reg.addr,
            "name": reg.name,
            "hex": value.hex().upper() if reg.size == 1 else _addr_text(value, reg.size),
            "reset": reg.reset,  # identical in the nRF24L01+ and Si24R1 datasheets
            "changed": value.hex().upper() != reg.reset,
            "fields": [],
        }
        if reg.size == 1:
            entry["value"] = value[0]
            for f in reg.fields:
                v = f.extract(value[0])
                label = f.values.get(v) if f.values else None
                if reg.name == "RF_SETUP" and f.name == "RF_PWR":
                    label = PA_TABLES[chip][v >> 1 if chip == "nrf24l01p" else v]
                entry["fields"].append({"name": f.name, "value": v, "label": label})
        registers.append(entry)

    warnings: list[str] = []
    values = [b for b in byte.values()]
    if values and (all(b == 0x00 for b in values) or all(b == 0xFF for b in values)):
        warnings.append(
            f"Every register reads 0x{values[0]:02X}: the radio is not answering on SPI "
            "(check power, wiring and the pin map)."
        )

    summary: dict[str, Any] = {"chip": chip, "ce": bool(snap.get("ce"))}
    cfg = byte.get(0x00)
    if cfg is not None:
        pwr_up, prim_rx, ce = bool(cfg & 0x02), bool(cfg & 0x01), bool(snap.get("ce"))
        if not pwr_up:
            mode = "power down"
        elif not ce:
            mode = "standby-I"
        elif prim_rx:
            mode = "RX"
        else:
            mode = "TX (standby-II if TX FIFO empty)"
        summary["mode"] = mode
        en_aa = byte.get(0x01, 0) & 0x3F
        crc_on = bool(cfg & 0x08) or bool(en_aa)
        summary["crc"] = ("2 bytes" if cfg & 0x04 else "1 byte") if crc_on else "off"
        if en_aa and not cfg & 0x08:
            warnings.append("EN_CRC is 0 but auto-ack is enabled, so the chip forces CRC on.")
    if 0x05 in byte:
        ch = byte[0x05] & 0x7F
        summary["channel"] = ch
        summary["freq_mhz"] = 2400 + ch
        if ch > 125:
            warnings.append(f"RF_CH = {ch} is above 125 (outside the 2.4 GHz ISM band).")
    if 0x06 in byte:
        rf = byte[0x06]
        low, high = bool(rf & 0x20), bool(rf & 0x08)
        summary["data_rate"] = "250 kbps" if low else ("2 Mbps" if high else "1 Mbps")
        if low and high:
            warnings.append("RF_DR_LOW and RF_DR_HIGH are both set (reserved combination).")
        pa = rf & 0x07
        summary["power"] = PA_TABLES[chip][pa >> 1 if chip == "nrf24l01p" else pa]
        if rf & 0x10:
            warnings.append("PLL_LOCK is set: test-only on the nRF24L01+, reserved (must be 0) on the Si24R1.")
        if rf & 0x80:
            warnings.append("CONT_WAVE is on: the radio is transmitting a constant carrier.")
    aw = None
    if 0x03 in byte:
        aw_code = byte[0x03] & 0x03
        if aw_code == 0:
            warnings.append("SETUP_AW = 0 is illegal: the receiver will not match any address.")
        else:
            aw = aw_code + 2
            summary["address_width"] = aw
    if 0x04 in byte:
        retr = byte[0x04]
        summary["retransmit"] = {"delay_us": ((retr >> 4) + 1) * 250, "count": retr & 0x0F}

    status = snap.get("st")
    if status is None:
        status = byte.get(0x07)
    if status is not None:
        summary["irq"] = [n for n, bit in (("RX_DR", 6), ("TX_DS", 5), ("MAX_RT", 4)) if status >> bit & 1]
        rx_p = (status >> 1) & 0x07
        summary["rx_pipe"] = rx_p if rx_p < 6 else None
    if 0x17 in byte:
        fifo = byte[0x17]
        summary["fifo"] = {
            "rx": "full" if fifo & 0x02 else ("empty" if fifo & 0x01 else "data"),
            "tx": "full" if fifo & 0x20 else ("empty" if fifo & 0x10 else "data"),
        }
    if 0x08 in byte:
        summary["lost"] = byte[0x08] >> 4
        summary["retries"] = byte[0x08] & 0x0F
    if 0x09 in byte:
        summary["carrier"] = bool(byte[0x09] & 0x01)
        summary["carrier_threshold_dbm"] = CARRIER_THRESHOLD_DBM[chip]

    width = aw or 5
    p1 = raw.get(0x0B, b"")
    pipes = []
    dyn_global = bool(byte.get(0x1D, 0) & 0x04)
    for p in range(6):
        if p < 2:
            addr = raw.get(0x0A + p, b"")
        else:
            lsb = raw.get(0x0A + p, b"")
            addr = lsb[:1] + p1[1:] if lsb and p1 else b""
        pipes.append({
            "pipe": p,
            "enabled": bool(byte.get(0x02, 0) >> p & 1),
            "auto_ack": bool(byte.get(0x01, 0) >> p & 1),
            "address": _addr_text(addr, width) if addr else None,
            "width": byte.get(0x11 + p, 0) & 0x3F,
            # DPL_Px needs FEATURE.EN_DPL and ENAA_Px too (both datasheets, DYNPD).
            "dynamic": dyn_global and bool(byte.get(0x1C, 0) >> p & 1) and bool(byte.get(0x01, 0) >> p & 1),
        })
    summary["tx_address"] = _addr_text(raw[0x10], width) if 0x10 in raw else None
    if summary.get("mode") == "RX":
        for pipe in pipes:
            if pipe["enabled"] and not pipe["dynamic"] and pipe["width"] == 0:
                warnings.append(
                    f"Pipe {pipe['pipe']} is enabled with RX_PW = 0 and no dynamic payload: "
                    "it will never receive."
                )

    return {"summary": summary, "pipes": pipes, "registers": registers, "warnings": warnings}


# ================================================================ ESP32 GPIO

STRAPPING_PINS = (0, 2, 5, 12, 15)
#: What each strapping pin selects at reset (ESP32 Series Datasheet v5.3, section 3).
STRAPPING_EFFECT = {
    0: "boot mode with GPIO2 (low = download mode; default pull-up)",
    2: "boot mode with GPIO0 (download mode needs both low; default pull-down)",
    5: "SDIO slave timing with MTDO (default pull-up)",
    12: "MTDI selects the flash supply; high at reset = 1.8 V VDD_SDIO, so a 3.3 V-flash "
        "board will not boot. Keep it from being driven high during reset (default pull-down)",
    15: "MTDO controls the UART0 boot log and SDIO slave timing (default pull-up)",
}
INPUT_ONLY_PINS = (34, 35, 36, 39)
LINK_PINS = {1: "U0TXD (USB serial link)", 3: "U0RXD (USB serial link)"}
GPIO_FUNC = 2  # IO_MUX MCU_SEL value that routes a pad to the GPIO matrix (PIN_FUNC_GPIO)
#: IO_MUX pad functions (ESP-IDF v5.1 soc/esp32/include/soc/io_mux_reg.h, FUNC_* macros).
#: MCU_SEL 2 is GPIO on every pad; on these pads MCU_SEL 0 (FUNC_GPIOn_GPIOn_0) is GPIO too.
GPIO_FUNC0_PADS = (0, 2, 5, 18, 19, 21, 22, 23)
IOMUX_FUNCS = {
    (0, 1): "CLK_OUT1", (1, 0): "U0TXD", (1, 1): "CLK_OUT3", (2, 1): "HSPIWP",
    (3, 0): "U0RXD", (3, 1): "CLK_OUT2", (5, 1): "VSPICS0",
    (12, 0): "MTDI", (12, 1): "HSPIQ", (13, 0): "MTCK", (13, 1): "HSPID",
    (14, 0): "MTMS", (14, 1): "HSPICLK", (15, 0): "MTDO", (15, 1): "HSPICS0",
    (18, 1): "VSPICLK", (19, 1): "VSPIQ", (21, 1): "VSPIHD", (22, 1): "VSPIWP", (23, 1): "VSPID",
}
#: Direction of IO_MUX peripheral functions. Their output enable comes from the
#: peripheral, not GPIO_ENABLE_REG, so the enable bit alone would call SCK an input.
PERIPH_DIRECTION = {
    "U0TXD": "out", "U0RXD": "in", "HSPICLK": "out", "HSPID": "out", "HSPICS0": "out",
    "HSPIQ": "in", "VSPICLK": "out", "VSPID": "out", "VSPICS0": "out", "VSPIQ": "in",
    "CLK_OUT1": "out", "CLK_OUT2": "out", "CLK_OUT3": "out",
}
#: GPIO matrix output signal numbers (ESP32 TRM, "Peripheral output via GPIO matrix").
OUT_SIGNALS = {
    0: "SPICLK", 1: "SPIQ", 2: "SPID", 5: "SPICS0",
    8: "HSPICLK", 9: "HSPIQ", 10: "HSPID", 11: "HSPICS0",
    14: "U0TXD", 63: "VSPICLK", 64: "VSPIQ", 65: "VSPID", 68: "VSPICS0",
    **{71 + i: f"LEDC_HS{i}" for i in range(8)},
    **{79 + i: f"LEDC_LS{i}" for i in range(8)},
    256: "GPIO",
}


#: RTC-capable pins take their pulls from RTC_IO pad registers, not IO_MUX (ESP-IDF
#: gpio_pullup_en -> rtc_gpio_pullup_en on ESP32; soc_caps.h). pin -> (offset from
#: DR_REG_RTCIO_BASE, pull-up bit, pull-down bit). Mapped on the lab board by toggling
#: each pin's pull and diffing RTC_IO (GPIO0/2/4/25/26/27/32/33); GPIO12-15 (radio
#: wired, not toggled) follow the same verified TOUCH_PADn = 0x94 + 4n layout.
RTC_PULLS: dict[int, tuple[int, int, int]] = {
    25: (0x84, 27, 28), 26: (0x88, 27, 28), 32: (0x8C, 22, 23), 33: (0x8C, 27, 28),
    4: (0x94, 27, 28), 0: (0x98, 27, 28), 2: (0x9C, 27, 28), 15: (0xA0, 27, 28),
    13: (0xA4, 27, 28), 12: (0xA8, 27, 28), 14: (0xAC, 27, 28), 27: (0xB0, 27, 28),
}
RTC_PAD_BASE_OFF = 0x84  # first word of the agent's "rtc" list
NO_PULL_PINS = (34, 35, 36, 37, 38, 39)  # RTC input-only pads without pull resistors


def _pull(pin: int, mux: int, rtc: list[int] | None) -> str | None:
    if pin in NO_PULL_PINS:
        return None
    if pin in RTC_PULLS:
        if not rtc:
            return "unknown"  # older agent without RTC_IO words
        off, up, down = RTC_PULLS[pin]
        word = rtc[(off - RTC_PAD_BASE_OFF) // 4]
    else:
        word, up, down = mux, 8, 7  # IO_MUX FUN_PU / FUN_PD
    return "up" if word >> up & 1 else ("down" if word >> down & 1 else None)


def _bit(lo: int, hi: int, pin: int) -> bool:
    return bool((lo >> pin) & 1) if pin < 32 else bool((hi >> (pin - 32)) & 1)


def pin_roles(pins: Pins | dict[str, int]) -> dict[int, str]:
    """Map GPIO number -> what vplay has wired there."""
    p = pins.as_dict() if isinstance(pins, Pins) else dict(pins)
    names = {"sck": "radio SCK", "mosi": "radio MOSI", "miso": "radio MISO",
             "csn": "radio CSN", "ce": "radio CE", "led": "status LED"}
    roles = {num: label for num, label in LINK_PINS.items()}
    for key, label in names.items():
        if key in p:
            roles[int(p[key])] = label
    return roles


def decode_gpio(msg: dict[str, Any], pins: Pins | dict[str, int] | None = None) -> dict[str, Any]:
    """Interpret a ``gpio`` message (GPIO_OUT/ENABLE/IN words, IO_MUX and OUT_SEL per pin)."""
    roles = pin_roles(pins or Pins())
    out_lo, out_hi = msg.get("out", 0), msg.get("out1", 0)
    en_lo, en_hi = msg.get("en", 0), msg.get("en1", 0)
    in_lo, in_hi = msg.get("in", 0), msg.get("in1", 0)
    rows = []
    warnings = []
    for pin, mux, osel in zip(msg.get("pins", ()), msg.get("mux", ()), msg.get("osel", ())):
        # IO_MUX pad register: MCU_SEL [14:12], FUN_DRV [11:10], FUN_IE 9, FUN_PU 8, FUN_PD 7.
        mcu_sel = (mux >> 12) & 0x07
        out_enabled = _bit(en_lo, en_hi, pin)
        input_enabled = bool(mux & (1 << 9))
        gpio_direction = "out" if out_enabled else ("in" if input_enabled else "off")
        if mcu_sel == GPIO_FUNC or (mcu_sel == 0 and pin in GPIO_FUNC0_PADS):
            # Routed through the GPIO matrix: GPIO_FUNCn_OUT_SEL_CFG OUT_SEL [8:0],
            # OEN_SEL bit 10 (1 = output enable from GPIO_ENABLE_REG, 0 = from the peripheral).
            sig = osel & 0x1FF
            function = OUT_SIGNALS.get(sig, f"signal {sig}")
            if sig != 256 and not osel & (1 << 10) and not out_enabled:
                direction = "periph"
            else:
                direction = gpio_direction
        else:
            function = IOMUX_FUNCS.get((pin, mcu_sel), f"IO_MUX func {mcu_sel}")
            direction = PERIPH_DIRECTION.get(function, "periph")
        pull = _pull(pin, mux, msg.get("rtc"))
        rows.append({
            "pin": pin,
            "role": roles.get(pin),
            "function": function,
            "direction": direction,
            "level": int(_bit(in_lo, in_hi, pin)),
            "out_level": int(_bit(out_lo, out_hi, pin)),
            "pull": pull,
            "drive_ma": (5, 10, 20, 40)[(mux >> 10) & 0x03],
            "input_only": pin in INPUT_ONLY_PINS,
            "strapping": pin in STRAPPING_PINS,
        })
    for pin, role in roles.items():
        if pin in STRAPPING_PINS and role.startswith("radio"):
            warnings.append(f"GPIO{pin} ({role}) is a strapping pin: {STRAPPING_EFFECT[pin]}.")
        if pin in INPUT_ONLY_PINS and role in ("radio SCK", "radio MOSI", "radio CSN", "radio CE",
                                               "status LED"):
            warnings.append(f"GPIO{pin} is input-only but is configured as {role}.")
    return {"pins": rows, "warnings": warnings}


def decode_strap(value: int) -> dict[str, Any]:
    """GPIO_STRAP_REG (16-bit GPIO_STRAPPING field); the ROM prints the low bits at boot
    as ``boot:0x13 (SPI_FAST_FLASH_BOOT)``, the normal run-from-flash mode."""
    code = value & 0x3F
    return {"raw": value, "boot": f"0x{code:02X}",
            "mode": "SPI flash boot" if code == 0x13 else None}


# ================================================================ board / hello


def decode_board(msg: dict[str, Any]) -> dict[str, Any]:
    free, alloc = msg.get("free", 0), msg.get("alloc", 0)
    total = free + alloc
    temp_f = msg.get("temp_f")
    bsize, blocks, bfree = (list(msg.get("fs") or []) + [0, 0, 0])[:3]
    return {
        "cpu_mhz": msg.get("freq", 0) // 1_000_000,
        "heap": {"free": free, "used": alloc, "total": total,
                 "used_pct": round(100 * alloc / total, 1) if total else None},
        # esp32.raw_temperature() returns the raw SENS_TSENS_OUT field (MicroPython
        # modesp32.c, no conversion, units undocumented). It is conventionally read as
        # degrees F; the sensor is uncalibrated, so treat the C value as a rough trend.
        "temp_raw": temp_f,
        "temp_c_approx": round((temp_f - 32) / 1.8, 1) if temp_f is not None else None,
        "fs": {"total": bsize * blocks, "free": bsize * bfree},
    }


def decode_hello(msg: dict[str, Any]) -> dict[str, Any]:
    return {
        "agent": msg.get("agent"),
        "firmware": msg.get("fw"),
        "machine": msg.get("machine"),
        "uid": msg.get("uid"),
        "reset_cause": msg.get("reset"),
        "strap": decode_strap(msg["strap"]) if "strap" in msg else None,
        "pins": msg.get("pins"),
    }


def decode(msg: dict[str, Any], pins: Pins | dict[str, int] | None = None,
           chip: str = DEFAULT_CHIP) -> dict[str, Any] | None:
    """Decode any agent message by type; ``None`` for types that carry no state."""
    t = msg.get("t")
    if t == "radio":
        return decode_radio(msg, chip)
    if t == "gpio":
        return decode_gpio(msg, pins)
    if t == "board":
        return decode_board(msg)
    if t == "hello":
        return decode_hello(msg)
    return None


# ===================================================================== schema


COMMANDS: dict[str, str] = {
    "ping": "Liveness check, answers 'pong'",
    "snapshot": "Send board, gpio and radio messages now",
    "rates": "Set report intervals in ms: board (250-10000), gpio/radio (0 = off, 50-10000)",
    "reg_write": "Write a whole radio register: reg, val (int or list of bytes, LSByte first)",
    "reg_bits": "Read-modify-write a 1-byte radio register: reg, mask, val",
    "ce": "Drive the radio CE pin: level",
    "flush_rx": "Empty the radio RX FIFO",
    "flush_tx": "Empty the radio TX FIFO",
    "gpio_out": "Make a free GPIO an output: pin, level",
    "gpio_in": "Make a free GPIO an input: pin, pull (up|down|null)",
    "adc": "Read a free ADC1 pin: pin",
    "freq": "Set CPU frequency: hz (80/160/240 MHz)",
}


def schema(pins: Pins | dict[str, int] | None = None) -> dict[str, Any]:
    """JSON-serialisable description of everything the UI can show or change."""
    def reg_dict(r: Register) -> dict[str, Any]:
        d = asdict(r)
        d["writable"] = r.writable
        for f in d["fields"]:
            if f["values"] is not None:
                f["values"] = {str(k): v for k, v in f["values"].items()}
        return d

    return {
        "registers": [reg_dict(r) for r in REGISTERS],
        "pa_tables": {chip: {str(k): v for k, v in t.items()} for chip, t in PA_TABLES.items()},
        "default_chip": DEFAULT_CHIP,
        "pin_roles": {str(k): v for k, v in pin_roles(pins or Pins()).items()},
        "strapping_pins": list(STRAPPING_PINS),
        "input_only_pins": list(INPUT_ONLY_PINS),
        "commands": COMMANDS,
    }
