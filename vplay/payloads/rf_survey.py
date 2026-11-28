# RF survey: per-channel carrier-detect counts (vplay survey / `vplay run rf_survey`).
#
# Reads register 0x09 (nRF24L01+ "RPD", Si24R1 "RSSI") with the latch method: on the
# Si24R1 the bit only updates on a valid packet or when the chip leaves RX for standby
# (CE low), per Si24R1 datasheet Rev 1.2 section 6; reading it while CE stays high
# returned 0 on every channel on the lab module. Each sample is therefore
#     CE low -> RF_CH = ch -> CE high -> wait listen_us -> CE low -> read 0x09
# listen_us must cover RX settling (Si24R1: 120-130 us; nRF24L01+: 130 us) plus the
# detector delay (nRF24L01+: 40 us), i.e. >= 170 us.
#
# The host may define SURVEY = {...} before this file; otherwise the defaults below run.
import json
import time
from machine import Pin, SPI

_DEFAULTS = {"passes": 100, "listen_us": 300, "rf_setup": 0x0F, "first": 0, "last": 125}
_cfg = dict(_DEFAULTS)
_cfg.update(globals().get("SURVEY") or {})


def _survey(passes, listen_us, rf_setup, first, last):
    if listen_us < 170:
        raise ValueError("listen_us must be >= 170 (RX settling + detector delay)")
    csn = Pin(PIN_CSN, Pin.OUT, value=1)
    ce = Pin(PIN_CE, Pin.OUT, value=0)
    spi = SPI(SPI_ID, baudrate=SPI_BAUDRATE, polarity=0, phase=0,
              sck=Pin(PIN_SCK), mosi=Pin(PIN_MOSI), miso=Pin(PIN_MISO))
    rx = bytearray(2)

    def rr(a):
        csn(0)
        spi.write_readinto(bytes([a & 0x1F, 0xFF]), rx)
        csn(1)
        return rx[1]

    def wr(a, v):
        csn(0)
        spi.write(bytes([0x20 | a, v]))
        csn(1)

    def rbuf(a, n):
        b = bytearray(n + 1)
        csn(0)
        spi.write_readinto(bytes([a & 0x1F]) + b"\xff" * n, b)
        csn(1)
        return bytes(b[1:])

    def wbuf(a, data):
        csn(0)
        spi.write(bytes([0x20 | a]) + data)
        csn(1)

    def flush_rx():
        csn(0)
        spi.write(b"\xe2")
        csn(1)

    saved = {a: rr(a) for a in (0x00, 0x01, 0x02, 0x03, 0x05, 0x06, 0x11)}
    saved_addr = rbuf(0x0A, 5)
    counts = [0] * (last - first + 1)
    try:
        # A known receive setup, whatever ran before. Measured on the lab module: with
        # CRC off and a 3-byte 55 55 55 address (the sniffer presets) noise fills the RX
        # FIFO and register 0x09 never reads 1, so CRC stays on and the address is the
        # 5-byte default, which noise practically never matches.
        ce(0)
        wr(0x00, 0x0B)  # PWR_UP | PRIM_RX | EN_CRC
        wr(0x01, 0x00)  # no auto-ack
        wr(0x02, 0x01)  # pipe 0 only
        wr(0x03, 0x03)  # 5-byte address
        wbuf(0x0A, b"\xe7\xe7\xe7\xe7\xe7")
        wr(0x11, 32)
        flush_rx()
        wr(0x07, 0x70)
        time.sleep_ms(5)  # power-down -> standby start-up
        wr(0x06, rf_setup & 0x2F)  # data rate selects the receive filter bandwidth
        t0 = time.ticks_ms()
        for _ in range(passes):
            for i in range(len(counts)):
                wr(0x05, first + i)
                ce(1)
                time.sleep_us(listen_us)
                ce(0)
                counts[i] += rr(0x09) & 1
        ms = time.ticks_diff(time.ticks_ms(), t0)
    finally:
        ce(0)
        wbuf(0x0A, saved_addr)
        for a, v in saved.items():
            wr(a, v)
        flush_rx()
        wr(0x07, 0x70)
    print("@SURVEY " + json.dumps({"counts": counts, "passes": passes, "listen_us": listen_us,
                                   "rf_setup": rf_setup, "first": first, "last": last, "ms": ms}))


_survey(**_cfg)
