# RF dwell: time-stamped carrier detections on one channel, or a small channel set
# visited round-robin (`vplay survey dwell`). Same latch read and known receive setup as
# rf_survey.py: on the Si24R1 register 0x09 only updates when CE drops, and in the
# CRC-off sniffer setup it never read 1 on the lab module.
#
# Each sample: RF_CH = next channel -> CE high -> wait listen_us -> CE low -> read 0x09.
# Only detections are stored (sample index, channel index); the host gets the exact
# sample count and the elapsed microseconds, so timing is reconstructed as
#     t(sample i) ~= i * elapsed_us / samples.
#
# The host may define DWELL = {...} before this file; otherwise the defaults below run.
import gc
import json
import time
from array import array
from machine import Pin, SPI

_DEFAULTS = {"channels": [14], "seconds": 10, "listen_us": 170, "rf_setup": 0x0F, "max_hits": 8000}
_cfg = dict(_DEFAULTS)
_cfg.update(globals().get("DWELL") or {})


def _dwell(channels, seconds, listen_us, rf_setup, max_hits):
    if listen_us < 170:
        raise ValueError("listen_us must be >= 170 (RX settling + detector delay)")
    if not channels or any(not 0 <= c <= 125 for c in channels):
        raise ValueError("channels must be 0-125")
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
    gc.collect()
    # Built from range(): no temporary list, so only one contiguous block is needed
    # (a [0] * n list doubled the peak and hit MemoryError on a fragmented heap).
    hit_sample = array("I", range(max_hits))
    hit_chan = bytearray(max_hits)
    hits = 0
    samples = 0
    overflow = False
    # Pre-built SPI frames so the loop does no allocation.
    set_ch = [bytes([0x25, c]) for c in channels]  # W_REGISTER | RF_CH
    read_rpd = b"\x09\xff"
    nch = len(channels)
    try:
        ce(0)
        wr(0x00, 0x0B)  # PWR_UP | PRIM_RX | EN_CRC
        wr(0x01, 0x00)
        wr(0x02, 0x01)
        wr(0x03, 0x03)
        wbuf(0x0A, b"\xe7\xe7\xe7\xe7\xe7")
        wr(0x11, 32)
        flush_rx()
        wr(0x07, 0x70)
        time.sleep_ms(5)
        wr(0x06, rf_setup & 0x2F)
        sleep_us = time.sleep_us
        ticks_us = time.ticks_us
        ticks_diff = time.ticks_diff
        swrite = spi.write
        sxfer = spi.write_readinto
        t_end_us = int(seconds * 1000000)
        t0 = ticks_us()
        ci = 0
        while True:
            csn(0)
            swrite(set_ch[ci])
            csn(1)
            ce(1)
            sleep_us(listen_us)
            ce(0)
            csn(0)
            sxfer(read_rpd, rx)
            csn(1)
            if rx[1] & 1:
                if hits < max_hits:
                    hit_sample[hits] = samples
                    hit_chan[hits] = ci
                    hits += 1
                else:
                    overflow = True
            samples += 1
            ci += 1
            if ci == nch:
                ci = 0
                if ticks_diff(ticks_us(), t0) >= t_end_us:
                    break
        elapsed_us = ticks_diff(ticks_us(), t0)
    finally:
        ce(0)
        wbuf(0x0A, saved_addr)
        for a, v in saved.items():
            wr(a, v)
        flush_rx()
        wr(0x07, 0x70)
    # Stream hits in chunks so a long run never builds one huge string on the heap.
    for i in range(0, hits, 400):
        j = min(hits, i + 400)
        print("@DWH " + json.dumps([[hit_sample[k], hit_chan[k]] for k in range(i, j)]))
    print("@DWELL " + json.dumps({
        "channels": channels, "listen_us": listen_us, "rf_setup": rf_setup,
        "samples": samples, "elapsed_us": elapsed_us, "overflow": overflow, "hits": hits,
    }))


_dwell(**_cfg)
