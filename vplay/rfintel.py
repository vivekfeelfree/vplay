"""Interpretation for the live RF portal: every finding carries its evidence and basis.

Bases used in findings:
  * "measured"  - a direct count / timing from the current data
  * "compared"  - a statistical comparison against a baseline the user captured
  * "inferred"  - a match to a known pattern (cited); plausible, not proof

Nothing here decides *what* a transmitter is from a sweep alone; it reports what the
data shows and how strongly, the same rules as `vplay survey` (baseline, Bonferroni).
"""

from __future__ import annotations

import statistics
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Iterable

from vplay.survey import _one_sided_p

N_CHANNELS = 126
EVENT_MERGE_MS = 2.0  # detections closer than this are one transmission event

#: Wi-Fi 2.4 GHz channel centres (MHz) for the commonly used non-overlapping set.
WIFI_CENTRES = {1: 2412, 6: 2437, 11: 2462}
#: 100 time units of 1.024 ms: the beacon interval most access points use by default.
WIFI_BEACON_MS = 102.4

#: Measured on the lab controller (JOURNAL.md Session 10 items 14-15, 2026-11-28, 30 cm).
KNOWN_SIGNATURES = [{
    "name": "lab gamepad (unpaired, 2026-11-28)",
    "groups": [(11, 14), (36, 38), (56, 58)],
    "hop_order": [14, 37, 58],
    "period_ms": (13.0, 17.0),
    "source": "JOURNAL.md Session 10 items 14-15; captures/survey-20261128-30cm-2M.json, "
              "captures/dwell-20261128-30cm.json",
}]


@dataclass
class Finding:
    kind: str
    title: str
    basis: str  # measured | compared | inferred
    detail: str
    channels: list[int] = field(default_factory=list)
    strength: float | None = None  # 0..1 where meaningful

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ------------------------------------------------------------------ sweep statistics


@dataclass
class SweepWindow:
    """Detections per channel over a number of full sweeps."""
    counts: list[int]
    sweeps: int

    @classmethod
    def empty(cls) -> "SweepWindow":
        return cls([0] * N_CHANNELS, 0)

    def add(self, bits: Iterable[int]) -> None:
        for ch in bits:
            self.counts[ch] += 1
        self.sweeps += 1

    def rates(self) -> list[float]:
        return [c / self.sweeps if self.sweeps else 0.0 for c in self.counts]


def compare_to_baseline(live: SweepWindow, base: SweepWindow, alpha: float = 0.05) -> list[dict[str, Any]]:
    """Channels significantly above the baseline (one-sided, Bonferroni over channels)."""
    if not live.sweeps or not base.sweeps:
        return []
    thr = alpha / N_CHANNELS
    out = []
    for ch in range(N_CHANNELS):
        z, p = _one_sided_p(live.counts[ch], live.sweeps, base.counts[ch], base.sweeps)
        if p < thr:
            out.append({"channel": ch, "live": live.counts[ch] / live.sweeps,
                        "base": base.counts[ch] / base.sweeps, "z": round(z, 2), "p": p})
    return out


def groups(channels: Iterable[int]) -> list[tuple[int, int]]:
    """Contiguous runs of channel numbers as (first, last)."""
    out: list[tuple[int, int]] = []
    for ch in sorted(set(channels)):
        if out and ch == out[-1][1] + 1:
            out[-1] = (out[-1][0], ch)
        else:
            out.append((ch, ch))
    return out


def wifi_overlap(first: int, last: int) -> list[int]:
    """Wi-Fi channels (1/6/11) whose 20 MHz span overlaps radio channels first..last."""
    lo, hi = 2400 + first, 2400 + last
    return [w for w, c in WIFI_CENTRES.items() if lo <= c + 10 and hi >= c - 10]


def sweep_findings(live: SweepWindow, base: SweepWindow | None, min_rate: float = 0.01) -> list[Finding]:
    out: list[Finding] = []
    rates = live.rates()
    if base is not None and base.sweeps:
        sig = compare_to_baseline(live, base)
        chans = [s["channel"] for s in sig]
        for a, b in groups(chans):
            width = b - a + 1
            shape = "narrow" if width <= 4 else "wide"
            out.append(Finding(
                "above_baseline", f"Ch {a}-{b} above baseline ({shape}, {width} ch)", "compared",
                f"{live.sweeps} live vs {base.sweeps} baseline sweeps; each channel p < "
                f"{0.05 / N_CHANNELS:.1e} (one-sided, Bonferroni). Peak live rate "
                f"{max(rates[a:b + 1]):.3f}.", list(range(a, b + 1))))
        if not sig:
            out.append(Finding("no_change", "Nothing significantly above baseline", "compared",
                               f"{live.sweeps} live vs {base.sweeps} baseline sweeps."))
    active = [ch for ch, r in enumerate(rates) if r >= min_rate]
    for a, b in groups(active):
        width = b - a + 1
        w = wifi_overlap(a, b)
        if width >= 8:
            out.append(Finding(
                "wideband", f"Wide activity ch {a}-{b} ({width} ch)", "inferred",
                f"{width} adjacent channels at >= {min_rate:.0%} of sweeps. Wide blocks are typical of "
                f"Wi-Fi (20 MHz)" + (f"; overlaps Wi-Fi ch {w}" if w else "") + ". Not proof.",
                list(range(a, b + 1))))
        else:
            out.append(Finding(
                "narrowband", f"Narrow activity ch {a}-{b} ({width} ch)", "measured",
                f"Peak rate {max(rates[a:b + 1]):.3f} of sweeps"
                + (f"; inside the span of Wi-Fi ch {w}" if w else "") + ".",
                list(range(a, b + 1))))
    return out


# -------------------------------------------------------------------- dwell timing


def merge_events(times_ms: list[float], merge_ms: float = EVENT_MERGE_MS) -> list[float]:
    """Start times of events, merging detections closer than ``merge_ms``."""
    out: list[float] = []
    last = None
    for t in sorted(times_ms):
        if last is None or t - last >= merge_ms:
            out.append(t)
        last = t
    return out


def estimate_period(event_ms: list[float], resolution_ms: float, max_period_ms: float = 250.0) -> dict | None:
    """Fundamental repetition period from event gaps (gaps may skip missed events).

    Candidates are histogram peaks of the gaps; a candidate P is scored by the share of
    gaps within tolerance of k*P (k = 1..4), and P must itself be seen as a gap
    (>= 15% of gaps near k=1) so that tiny P values cannot "fit everything". The
    tolerance scales with P (12%) because real transmitters jitter: the lab controller's
    gaps spread over ~12.5-18 ms around ~15 ms.
    """
    gaps = [b - a for a, b in zip(event_ms, event_ms[1:]) if 0 < b - a <= 4 * max_period_ms]
    if len(gaps) < 8:
        return None
    floor = max(0.6, 1.5 * resolution_ms)
    hist = Counter(round(g / 0.5) * 0.5 for g in gaps if g <= max_period_ms)
    best = None
    for centre, _ in hist.most_common(12):
        tol = max(floor, 0.12 * centre)
        if centre < 3.0 or centre < 2 * floor:
            continue
        near = [g for g in gaps if abs(g - centre) <= tol]
        if len(near) < 0.15 * len(gaps):
            continue
        p = statistics.median(near)
        tol = max(floor, 0.12 * p)
        fit = sum(1 for g in gaps if 1 <= round(g / p) <= 4 and abs(g - round(g / p) * p) <= tol)
        score = fit / len(gaps)
        if best is None or score > best["fit"] + 0.02 or (abs(score - best["fit"]) <= 0.02 and p < best["period_ms"]):
            best = {"period_ms": round(p, 2), "fit": round(score, 3), "gaps": len(gaps), "tolerance_ms": round(tol, 2)}
    return best


def hop_transitions(events: dict[int, list[float]], window_ms: float = 30.0) -> list[dict[str, Any]]:
    """For each channel, which other channel's event most often comes next, and how soon."""
    merged = sorted((t, ch) for ch, ts in events.items() for t in ts)
    nxt: dict[int, Counter] = {ch: Counter() for ch in events}
    lags: dict[tuple[int, int], list[float]] = {}
    for i, (t, ch) in enumerate(merged):
        for t2, ch2 in merged[i + 1:]:
            if t2 - t > window_ms:
                break
            if ch2 != ch:
                nxt[ch][ch2] += 1
                lags.setdefault((ch, ch2), []).append(t2 - t)
                break
    out = []
    for ch, c in nxt.items():
        total = sum(c.values())
        if not total:
            continue
        to, n = c.most_common(1)[0]
        out.append({"from": ch, "to": to, "share": round(n / total, 3), "n": total,
                    "lag_ms": round(statistics.median(lags[(ch, to)]), 2)})
    return sorted(out, key=lambda d: d["from"])


def dwell_findings(events: dict[int, list[float]], resolution_ms: float, span_ms: float) -> list[Finding]:
    out: list[Finding] = []
    for ch, ev in sorted(events.items()):
        rate = len(ev) / (span_ms / 1000) if span_ms else 0
        per = estimate_period(ev, resolution_ms)
        if per is None:
            out.append(Finding("events", f"Ch {ch}: {len(ev)} events ({rate:.1f}/s)", "measured",
                               "Too few events for a period estimate.", [ch]))
            continue
        strong = per["fit"] >= 0.6
        title = (f"Ch {ch}: repeats every ~{per['period_ms']} ms" if strong
                 else f"Ch {ch}: possible period ~{per['period_ms']} ms (weak fit)")
        detail = (f"{per['fit']:.0%} of {per['gaps']} gaps are 1-4x {per['period_ms']} ms "
                  f"(+/-{per['tolerance_ms']} ms); {len(ev)} events, {rate:.1f}/s.")
        if not strong and len(events) > 1:
            detail += " Round-robin sampling misses short transmissions; dwell on this channel alone for timing."
        out.append(Finding("period", title, "measured", detail, [ch], per["fit"]))
        if abs(per["period_ms"] - WIFI_BEACON_MS) <= 2.0:
            out.append(Finding(
                "beacon", f"Ch {ch}: Wi-Fi beacon-like rhythm", "inferred",
                f"Period {per['period_ms']} ms is close to {WIFI_BEACON_MS} ms (100 TU), the beacon interval "
                f"most access points use. Timing match only.", [ch], per["fit"]))
    trans = hop_transitions(events) if len(events) > 1 else []
    strong = [t for t in trans if t["share"] >= 0.5 and t["n"] >= 20]
    if strong:
        chain = ", ".join(f"{t['from']}->{t['to']} ~{t['lag_ms']} ms ({t['share']:.0%} of {t['n']})" for t in strong)
        out.append(Finding("hops", "Consistent channel-to-channel order", "measured",
                           f"Next event on another channel: {chain}.", sorted({t['from'] for t in strong})))
    out.extend(signature_findings(events, trans, resolution_ms))
    return out


def signature_findings(events: dict[int, list[float]], trans: list[dict[str, Any]],
                       resolution_ms: float) -> list[Finding]:
    out: list[Finding] = []
    for sig in KNOWN_SIGNATURES:
        order = sig["hop_order"]
        if not all(ch in events and len(events[ch]) >= 8 for ch in order):
            continue
        lo, hi = sig["period_ms"]
        pers = [estimate_period(events[ch], resolution_ms) for ch in order]
        # In round-robin mode many events are missed, so accept the period or its multiples.
        ok_period = [p is not None and any(lo <= p["period_ms"] / k <= hi for k in (1, 2, 3, 4)) for p in pers]
        want = {(order[i], order[(i + 1) % len(order)]) for i in range(len(order))}
        got = {(t["from"], t["to"]) for t in trans if t["share"] >= 0.4}
        matched = len(want & got)
        score = (sum(ok_period) + matched) / (len(order) * 2)
        if score >= 0.5:
            out.append(Finding(
                "signature", f"Consistent with: {sig['name']}", "inferred",
                f"Period in {lo}-{hi} ms (or a multiple) on {sum(ok_period)}/{len(order)} channels; "
                f"hop order {'->'.join(map(str, order))} matched {matched}/{len(order)} transitions. "
                f"Reference: {sig['source']}.", order, round(score, 2)))
    return out


# ---------------------------------------------------------------- gamepad presence

#: The lab gamepad's three bands (KNOWN_SIGNATURES). A and B were quiet with the gamepad
#: off in every survey in this room; C (56-58) sits inside the ambient activity measured at
#: ch 54-69 (the local Wi-Fi), so it is shown but not used to decide presence.
GAMEPAD_BANDS = [
    {"key": "A", "first": 11, "last": 14, "core": True},
    {"key": "B", "first": 36, "last": 38, "core": True},
    {"key": "C", "first": 56, "last": 58, "core": False},
]
PRESENCE_WINDOW_S = 5.0
PRESENCE_MIN_SWEEPS = 20
#: Without a calibration: hits in bands A+B needed to call it active. Grounding: the
#: 2026-11-28 surveys (captures/survey-20261128-*-2M.json) had 0 detections in ch 11-14 and
#: 36-38 over 2100 batteries-out sweeps (7 runs x 300), while every batteries-in run at
#: 30 cm had 20-67 detections per 300 sweeps in ch 11-14 alone. At 2 m it saw none.
PRESENCE_MIN_HITS = 2
PRESENCE_ALPHA = 0.001  # one test per update against the calibration


def band_flags(hit: Iterable[int]) -> tuple[bool, ...]:
    """Per GAMEPAD_BANDS entry: did this sweep see anything in that band?"""
    hs = set(hit)
    return tuple(any(b["first"] <= ch <= b["last"] for ch in hs) for b in GAMEPAD_BANDS)


def core_hit(flags: tuple[bool, ...]) -> bool:
    return any(f for f, b in zip(flags, GAMEPAD_BANDS) if b["core"])


def presence(core_hits: int, sweeps: int, base_hits: int | None = None,
             base_sweeps: int | None = None) -> dict[str, Any]:
    """Is the gamepad transmitting right now? State: listening | active | weak | quiet.

    With a calibration (sweeps taken with the gamepad off) the decision is a one-sided
    two-proportion test ("compared"); without one it is a match to the measured bands
    ("inferred"), because another device could use the same channels.
    """
    if sweeps < PRESENCE_MIN_SWEEPS:
        return {"state": "listening", "basis": "measured", "hits": core_hits, "sweeps": sweeps,
                "detail": f"Collecting sweeps ({sweeps}/{PRESENCE_MIN_SWEEPS})."}
    rate = core_hits / sweeps
    base = f"{core_hits} of the last {sweeps} sweeps had activity in bands A/B ({rate:.0%})"
    if base_sweeps:
        _, p = _one_sided_p(core_hits, sweeps, base_hits or 0, base_sweeps)
        brate = (base_hits or 0) / base_sweeps
        cmp_ = f"; calibration (gamepad off): {base_hits}/{base_sweeps} ({brate:.0%})"
        if p < PRESENCE_ALPHA:
            return {"state": "active", "basis": "compared", "hits": core_hits, "sweeps": sweeps, "p": p,
                    "detail": f"{base}{cmp_}. Higher than calibration, p = {p:.1e}."}
        state = "weak" if core_hits else "quiet"
        return {"state": state, "basis": "compared", "hits": core_hits, "sweeps": sweeps, "p": p,
                "detail": f"{base}{cmp_}. Not significantly above calibration."}
    if core_hits >= PRESENCE_MIN_HITS:
        state = "active"
    elif core_hits:
        state = "weak"
    else:
        state = "quiet"
    return {"state": state, "basis": "inferred", "hits": core_hits, "sweeps": sweeps,
            "detail": f"{base}. Matches the gamepad's measured bands; calibrate to rule out other devices."}
