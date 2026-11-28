"""Tests for the RF survey: on-board sweep logic and the attribution analysis."""

from __future__ import annotations

import builtins
import json
import types

import pytest

from vplay import survey
from vplay.config import Pins
from vplay.payloads import get_preset


class LatchRadio:
    """Si24R1-like register file: 0x09 only updates when CE falls (RX -> standby)."""

    def __init__(self, busy_channels):
        self.regs = {0x00: 0x08, 0x01: 0x3F, 0x02: 0x03, 0x03: 0x03, 0x05: 0x02, 0x06: 0x0F,
                     0x07: 0x0E, 0x09: 0, 0x11: 0, 0x0A: bytes([0xE7] * 5)}
        self.busy = set(busy_channels)
        self.ce = 0
        self.flushes = 0
        self.sample_configs = set()  # (CONFIG, SETUP_AW, RX_ADDR_P0) seen at each sample

    def set_ce(self, v):
        if self.ce and not v:  # falling edge: latch the detector for the current channel
            self.sample_configs.add((self.regs[0x00], self.regs[0x03], self.regs[0x0A]))
            rx_on = self.regs[0x00] & 0x03 == 0x03
            self.regs[0x09] = int(rx_on and self.regs[0x05] in self.busy)
        self.ce = v

    def transfer(self, tx):
        cmd = tx[0]
        if cmd == 0xE2:  # FLUSH_RX
            self.flushes += 1
            return b"\x0e"
        a = cmd & 0x1F
        if cmd < 0x20:
            if a == 0x0A:
                return b"\x0e" + self.regs[0x0A][: len(tx) - 1]
            return bytes([0x0E, self.regs.get(a, 0)])
        self.regs[a] = bytes(tx[1:]) if a == 0x0A else tx[1]
        return b"\x0e" + b"\x00" * (len(tx) - 1)


def run_payload(radio: LatchRadio, args: dict, pins: Pins | None = None) -> dict:
    pins = pins or Pins()

    class Pin:
        OUT = 1

        def __init__(self, n, mode=None, value=0):
            self.n = n
            if n == pins.ce:
                radio.set_ce(value)

        def __call__(self, v):
            if self.n == pins.ce:
                radio.set_ce(v)

    class SPI:
        def __init__(self, *a, **k):
            pass

        def write(self, b):
            radio.transfer(bytes(b))

        def write_readinto(self, tx, rx):
            rx[:] = radio.transfer(bytes(tx))

    fake_time = types.SimpleNamespace(sleep_us=lambda us: None, sleep_ms=lambda ms: None,
                                      ticks_ms=lambda: 0, ticks_diff=lambda a, b: a - b)
    mods = {"machine": types.SimpleNamespace(Pin=Pin, SPI=SPI), "time": fake_time, "json": json}
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        return mods[name] if name in mods else real_import(name, *a, **k)

    out: list[str] = []
    env = {"__builtins__": {**vars(builtins), "__import__": fake_import, "print": out.append}}
    code = f"SURVEY = {args!r}\n" + get_preset("rf_survey").render(pins)
    exec(compile(code, "rf_survey.py", "exec"), env)  # noqa: S102 - our own payload
    line = next(o for o in out if o.startswith(survey.PREFIX))
    return json.loads(line[len(survey.PREFIX):])


def test_payload_counts_only_busy_channels_and_restores_registers():
    radio = LatchRadio(busy_channels={40, 77})
    res = run_payload(radio, {"passes": 5, "listen_us": 300, "rf_setup": 0x0F, "first": 0, "last": 125})
    assert len(res["counts"]) == 126
    assert {ch: c for ch, c in enumerate(res["counts"]) if c} == {40: 5, 77: 5}
    assert (radio.regs[0x00], radio.regs[0x05], radio.regs[0x06], radio.ce) == (0x08, 0x02, 0x0F, 0)


def test_payload_rejects_too_short_listen_window():
    with pytest.raises(ValueError, match="170"):
        run_payload(LatchRadio(set()), {"passes": 1, "listen_us": 100, "rf_setup": 0x0F,
                                         "first": 0, "last": 125})


def _session(counts_by_run):
    return {
        "version": 1, "passes": 100, "conditions": {"A": "off", "B": "idle", "C": "button"},
        "runs": [{"round": r, "condition": c, "counts": counts}
                 for (r, c), counts in counts_by_run.items()],
    }


def _counts(**hits):
    c = [0] * 126
    for ch, v in hits.items():
        c[int(ch[2:])] = v
    return c


def test_analysis_attributes_only_consistent_significant_channels():
    runs = {}
    for r in (1, 2, 3):
        # ch 60: ambient Wi-Fi, equally busy in every condition -> never attributed
        # ch 30: only with the button held, every round -> attributed to C
        # ch 90: high in C in only one round -> not consistent -> not attributed
        runs[(r, "A")] = _counts(ch60=20)
        runs[(r, "B")] = _counts(ch60=21)
        runs[(r, "C")] = _counts(ch60=19, ch30=25, ch90=60 if r == 2 else 0)
    a = survey.analyze(_session(runs))
    assert a["attributed"] == {"B": [], "C": [30]}
    assert a["baseline_busy"] == {60: 0.2}  # 20 hits per 100-pass round
    text = survey.report(_session(runs))
    assert "ATTRIBUTED channels [30]" in text and "no channel attributed" in text


def test_analysis_excludes_incomplete_rounds():
    with pytest.raises(survey.SurveyError, match="no complete round"):
        survey.analyze(_session({(1, "A"): _counts(), (1, "B"): _counts()}))
    runs = {(1, c): _counts() for c in "ABC"}
    runs.update({(2, "A"): _counts(), (2, "B"): _counts()})  # round 2 lost its C run
    a = survey.analyze(_session(runs))
    assert a["rounds"] == 1 and a["excluded_rounds"] == [2] and a["missing_runs"] == [(2, "C")]
    assert "EXCLUDED incomplete round(s) [2]" in survey.report(_session(runs))


def test_run_session_interleaves_and_keeps_partial_record(monkeypatch, tmp_path):
    order = []

    def fake_sweep(dev, pins, passes, listen_us=300, rate="2M", first=0, last=125):
        return {"counts": _counts(ch1=1), "ms": 10}

    monkeypatch.setattr(survey, "sweep", fake_sweep)
    monkeypatch.setattr(survey, "board_uid", lambda dev: "abc")
    prompts = iter(["", "batteries in", "", "", "", ""])

    def prompt(text):
        order.append(text.split("Condition ")[1][0])
        return next(prompts)

    data = survey.run_session(object(), Pins(), rounds=2, passes=10, prompt=prompt, log=lambda m: None)
    assert order == ["A", "B", "C", "A", "B", "C"]
    assert [r["note"] for r in data["runs"]][:2] == ["", "batteries in"]
    path = survey.save(data, tmp_path)
    assert json.loads(path.read_text())["board_uid"] == "abc"

    record: dict = {}

    def interrupting(text):
        if len(record.get("runs", [])) == 2:
            raise KeyboardInterrupt
        return ""

    with pytest.raises(KeyboardInterrupt):
        survey.run_session(object(), Pins(), rounds=3, passes=10, prompt=interrupting,
                           log=lambda m: None, record=record)
    assert [r["condition"] for r in record["runs"]] == ["A", "B"]


def test_payload_takes_a_known_setup_even_after_a_sniffer_run():
    """Measured on the lab module: in the CRC-off 55 55 55 sniffer setup the detector never
    reads 1, so the survey must not inherit it, and must put it back afterwards."""
    radio = LatchRadio(busy_channels={60})
    sniffer = {0x00: 0x03, 0x01: 0x00, 0x02: 0x01, 0x03: 0x01, 0x11: 32, 0x0A: bytes([0x55] * 5)}
    radio.regs.update(sniffer)
    res = run_payload(radio, {"passes": 3, "listen_us": 300, "rf_setup": 0x0F, "first": 0, "last": 125})
    assert res["counts"][60] == 3
    assert radio.sample_configs == {(0x0B, 0x03, bytes([0xE7] * 5))}  # CRC on, 5-byte default
    assert radio.flushes >= 2  # emptied before and after
    for a, v in sniffer.items():
        assert radio.regs[a] == v


class PatternRadio(LatchRadio):
    """Busy on a channel according to a pattern over that channel's visit number."""

    def __init__(self, pattern):  # pattern(channel, sample_index) -> bool
        super().__init__(set())
        self.pattern = pattern
        self.samples = 0

    def set_ce(self, v):
        if self.ce and not v:
            self.regs[0x09] = int(bool(self.pattern(self.regs[0x05], self.samples)))
            self.samples += 1
        self.ce = v


def run_dwell(radio, args, pins=None):
    pins = pins or Pins()
    clock = {"us": 0}

    class Pin:
        OUT = 1

        def __init__(self, n, mode=None, value=0):
            self.n = n
            if n == pins.ce:
                radio.set_ce(value)

        def __call__(self, v):
            if self.n == pins.ce:
                radio.set_ce(v)

    class SPI:
        def __init__(self, *a, **k):
            pass

        def write(self, b):
            radio.transfer(bytes(b))

        def write_readinto(self, tx, rx):
            rx[:] = radio.transfer(bytes(tx))

    def sleep_us(us):
        clock["us"] += us + 300  # listen time + loop overhead

    fake_time = types.SimpleNamespace(sleep_us=sleep_us, sleep_ms=lambda ms: None,
                                      ticks_us=lambda: clock["us"], ticks_ms=lambda: clock["us"] // 1000,
                                      ticks_diff=lambda a, b: a - b)
    mods = {"machine": types.SimpleNamespace(Pin=Pin, SPI=SPI), "time": fake_time, "json": json,
            "gc": types.SimpleNamespace(collect=lambda: None), "array": __import__("array")}
    real_import = builtins.__import__
    out: list[str] = []
    env = {"__builtins__": {**vars(builtins), "print": out.append,
                            "__import__": lambda name, *a, **k: mods.get(name) or real_import(name, *a, **k)}}
    exec(compile(f"DWELL = {args!r}\n" + get_preset("rf_dwell").render(pins), "rf_dwell.py", "exec"), env)
    hits = [h for line in out if line.startswith(survey.DWELL_HITS_PREFIX)
            for h in json.loads(line[len(survey.DWELL_HITS_PREFIX):])]
    meta = json.loads(next(o for o in out if o.startswith(survey.DWELL_PREFIX))[len(survey.DWELL_PREFIX):])
    assert len(hits) == meta["hits"]
    meta["hits"] = hits
    return meta


def test_dwell_recovers_burst_timing_and_restores_radio():
    # Channel 14 is on for 2 consecutive visits out of every 20; channel 37 never.
    radio = PatternRadio(lambda ch, i: ch == 14 and (i // 2) % 20 < 2)
    before = dict(radio.regs)
    res = run_dwell(radio, {"channels": [14, 37], "seconds": 0.5, "listen_us": 200,
                            "rf_setup": 0x0F, "max_hits": 8000})
    a = survey.analyze_dwell(res)
    assert a["sample_period_us"] == 500.0 and a["visit_period_us"] == 1000.0
    c14, c37 = a["channels"][14], a["channels"][37]
    assert c37["detections"] == 0
    assert c14["burst_len_visits"]["median"] == 2
    assert c14["gap_ms"]["median"] == 20.0  # one burst every 20 visits of 1 ms
    assert 0.09 <= c14["rate"] <= 0.11
    restored = (0x00, 0x01, 0x02, 0x03, 0x05, 0x06, 0x11, 0x0A)  # what the payload saves
    assert {k: radio.regs[k] for k in restored} == {k: before[k] for k in restored}
    assert radio.ce == 0
    assert "ch  14" in survey.report_dwell(res)


def test_dwell_flags_hit_buffer_overflow():
    res = run_dwell(PatternRadio(lambda ch, i: True), {"channels": [14], "seconds": 0.05, "listen_us": 200,
                                                       "rf_setup": 0x0F, "max_hits": 10})
    assert res["overflow"] is True and len(res["hits"]) == 10
