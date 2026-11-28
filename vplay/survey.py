"""Controlled RF carrier survey: is a device on the air, and on which channels?

A *session* interleaves conditions over several rounds (A, B, C, A, B, C, ...), so slow
changes in ambient 2.4 GHz traffic (Wi-Fi, Bluetooth) affect every condition alike.
Each run sweeps channels 0-125 many times with the ``rf_survey`` payload and records
per-channel carrier-detect counts. Every run is saved with timestamps, so conclusions
can be re-derived from the raw file later (``vplay survey analyze FILE``).

A channel is attributed to the device under test only if, compared with the baseline
condition A, it is (1) higher in *every* round and (2) significant overall in a
one-sided two-proportion z-test with a Bonferroni correction across all channels.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import platform
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from vplay.config import Pins
from vplay.device import DeviceSession
from vplay.payloads import get_preset

PREFIX = "@SURVEY "
#: RF_SETUP data-rate bits (power bits are irrelevant in RX).
RATES = {"2M": 0x0F, "1M": 0x07, "250K": 0x27}
MIN_LISTEN_US = 170  # RX settling (<=130 us) + detector delay (40 us), see rf_survey.py

DEFAULT_CONDITIONS: dict[str, str] = {
    "A": "BASELINE: remove the batteries from EVERY controller (nothing of yours transmitting)",
    "B": "IDLE: put the batteries back in one controller and power it on; do not touch any button",
    "C": "ACTIVE: hold down one button on that controller for the whole run",
}


class SurveyError(Exception):
    pass


def sweep(dev: DeviceSession, pins: Pins, passes: int, listen_us: int = 300, rate: str = "2M",
          first: int = 0, last: int = 125) -> dict[str, Any]:
    """Run one survey sweep on the board and return its parsed result."""
    if rate not in RATES:
        raise SurveyError(f"rate must be one of {sorted(RATES)}")
    if listen_us < MIN_LISTEN_US:
        raise SurveyError(f"listen_us must be >= {MIN_LISTEN_US}")
    if not 0 <= first <= last <= 125:
        raise SurveyError("channels must satisfy 0 <= first <= last <= 125")
    args = {"passes": passes, "listen_us": listen_us, "rf_setup": RATES[rate], "first": first, "last": last}
    code = f"SURVEY = {args!r}\n" + get_preset("rf_survey").render(pins)
    # ~0.75 ms per channel sample was measured on the lab board at listen_us=300.
    budget = 10 + passes * (last - first + 1) * (listen_us + 600) / 1e6 * 2
    res = dev.exec(code, timeout=budget)
    if not res.ok:
        raise SurveyError(res.stderr.strip() or "survey sweep timed out")
    for line in res.stdout.splitlines():
        if line.startswith(PREFIX):
            return json.loads(line[len(PREFIX):])
    raise SurveyError(f"no survey result in output: {res.stdout[-200:]!r}")


def board_uid(dev: DeviceSession) -> str | None:
    res = dev.exec("import machine, binascii; print(binascii.hexlify(machine.unique_id()).decode())",
                   timeout=5)
    return res.stdout.strip() or None


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def run_session(dev: DeviceSession, pins: Pins, *, rounds: int = 3, passes: int = 300,
                listen_us: int = 300, rate: str = "2M", chip: str = "si24r1",
                conditions: dict[str, str] | None = None, note: str = "",
                prompt: Callable[[str], str] = input,
                log: Callable[[str], None] = print,
                record: dict[str, Any] | None = None) -> dict[str, Any]:
    """Interleave the conditions over ``rounds`` and return the full session record.

    Runs are appended to ``record`` (if given) as they finish, so a caller can still
    save a partial session after an interruption.
    """
    conditions = conditions or DEFAULT_CONDITIONS
    t0 = time.monotonic()
    data: dict[str, Any] = record if record is not None else {}
    data.update({
        "version": 1,
        "created": _now(),
        "host": platform.platform(),
        "board_uid": board_uid(dev),
        "chip": chip,
        "rate": rate,
        "listen_us": listen_us,
        "passes": passes,
        "channels": [0, 125],
        "conditions": conditions,
        "note": note,
        "runs": [],
    })
    for rnd in range(1, rounds + 1):
        for key, text in conditions.items():
            reply = prompt(f"\n[round {rnd}/{rounds}] Condition {key}: {text}\n"
                           f"Press Enter when ready (type a note first if useful): ")
            started, t_rel = _now(), round(time.monotonic() - t0, 1)
            log(f"  sweeping {passes} passes x 126 channels ...")
            res = sweep(dev, pins, passes, listen_us, rate)
            run = {"round": rnd, "condition": key, "started": started, "t_rel_s": t_rel,
                   "ms": res["ms"], "counts": res["counts"], "note": (reply or "").strip()}
            data["runs"].append(run)
            busy = {ch: c for ch, c in enumerate(res["counts"]) if c}
            log(f"  done in {res['ms'] / 1000:.1f} s; {len(busy)} channels with any detection, "
                f"{sum(res['counts'])} detections total")
    return data


def save(data: dict[str, Any], directory: str | Path = "captures") -> Path:
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = path / f"survey-{stamp}.json"
    out.write_text(json.dumps(data, indent=1), encoding="utf-8")
    return out


# ------------------------------------------------------------------ analysis


@dataclass
class ChannelResult:
    channel: int
    condition: str
    rate: float  # detections per sample under this condition
    baseline_rate: float
    z: float
    p: float
    every_round_higher: bool
    attributed: bool


def _one_sided_p(h1: int, n1: int, h0: int, n0: int) -> tuple[float, float]:
    """Two-proportion z-test, H1: rate1 > rate0. Returns (z, p)."""
    pooled = (h1 + h0) / (n1 + n0)
    if pooled in (0.0, 1.0):
        return 0.0, 1.0
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n0))
    z = (h1 / n1 - h0 / n0) / se
    return z, 0.5 * math.erfc(z / math.sqrt(2))


def analyze(data: dict[str, Any], baseline: str = "A", alpha: float = 0.05) -> dict[str, Any]:
    """Compare every non-baseline condition with the baseline, channel by channel."""
    runs = data["runs"]
    passes = data["passes"]
    n_ch = len(runs[0]["counts"]) if runs else 0
    conds = [c for c in data["conditions"] if c != baseline]
    rounds = sorted({r["round"] for r in runs})
    by = {(r["round"], r["condition"]): r["counts"] for r in runs}
    missing = [(rnd, c) for rnd in rounds for c in [baseline, *conds] if (rnd, c) not in by]
    # A round counts only if every condition ran in it; partial rounds are left out (and
    # reported) rather than compared unevenly.
    excluded = sorted({rnd for rnd, _ in missing})
    rounds = [rnd for rnd in rounds if rnd not in excluded]
    if not rounds:
        raise SurveyError(f"no complete round to analyze; missing runs: {missing}")
    threshold = alpha / max(1, n_ch)  # Bonferroni over channels (per condition)

    def total(cond: str, ch: int) -> int:
        return sum(by[(rnd, cond)][ch] for rnd in rounds)

    n = passes * len(rounds)
    results: list[ChannelResult] = []
    for cond in conds:
        for ch in range(n_ch):
            h1, h0 = total(cond, ch), total(baseline, ch)
            z, p = _one_sided_p(h1, n, h0, n)
            every = all(by[(rnd, cond)][ch] > by[(rnd, baseline)][ch] for rnd in rounds)
            results.append(ChannelResult(ch, cond, h1 / n, h0 / n, round(z, 2), p, every,
                                         every and p < threshold))
    baseline_busy = {ch: round(total(baseline, ch) / n, 4) for ch in range(n_ch) if total(baseline, ch)}
    return {
        "rounds": len(rounds),
        "excluded_rounds": excluded,
        "missing_runs": missing,
        "samples_per_condition": n,
        "bonferroni_p": threshold,
        "attributed": {c: [r.channel for r in results if r.condition == c and r.attributed] for c in conds},
        "baseline_busy": baseline_busy,
        "results": results,
    }


def report(data: dict[str, Any], baseline: str = "A") -> str:
    a = analyze(data, baseline)
    lines = [
        f"Survey {data.get('created')}  board {data.get('board_uid')}  rate {data.get('rate')}  "
        f"listen {data.get('listen_us')} us  {a['rounds']} rounds x {data['passes']} passes",
        f"Samples per condition per channel: {a['samples_per_condition']}; "
        f"attribution needs every round higher than {baseline} AND p < {a['bonferroni_p']:.1e}",
        *([f"EXCLUDED incomplete round(s) {a['excluded_rounds']}; missing runs {a['missing_runs']}"]
          if a["excluded_rounds"] else []),
        *(["NOTE: session marked aborted"] if data.get("aborted") else []),
        "",
        f"Baseline ({baseline}) busy channels (detection rate): "
        + (", ".join(f"{ch}:{r:.3f}" for ch, r in a["baseline_busy"].items()) or "none"),
    ]
    for cond, chans in a["attributed"].items():
        lines.append("")
        lines.append(f"Condition {cond} vs {baseline}: "
                     + (f"ATTRIBUTED channels {chans}" if chans else "no channel attributed"))
        rows = [r for r in a["results"] if r.condition == cond and (r.rate or r.baseline_rate)]
        rows.sort(key=lambda r: r.z, reverse=True)
        for r in rows[:12]:
            mark = "*" if r.attributed else " "
            lines.append(f"  {mark} ch {r.channel:>3} ({2400 + r.channel} MHz)  {cond} {r.rate:.4f}  "
                         f"{baseline} {r.baseline_rate:.4f}  z={r.z:>6}  p={r.p:.1e}  "
                         f"every-round-higher={r.every_round_higher}")
    return "\n".join(lines)
