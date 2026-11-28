"""Live RF monitor: drives the on-board agent's scan mode and feeds the web portal.

The agent streams one ``scan`` message per frame (see ``Scanner`` in
``agent/device/vplay_agent.py``). This module rebuilds a continuous timeline from the
board's microsecond counter, keeps rolling windows, optionally learns a baseline and
records every raw frame to ``captures/rfmon-*.jsonl``, and publishes compact updates
(waterfall rows, dwell events, findings) to subscribers about every 100 ms.
"""

from __future__ import annotations

import datetime as _dt
import json
import queue
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from vplay import rfintel
from vplay.agent import AgentError, AgentSession
from vplay.device import DeviceSession
from vplay.survey import RATES

TICKS_PERIOD_US = 1 << 30  # MicroPython ticks_us wraps at 2**30 on the ESP32 port
PUSH_INTERVAL_S = 0.1
INTEL_INTERVAL_S = 1.0


class MonitorError(Exception):
    pass


class RFMonitor:
    def __init__(self, device: DeviceSession, capture_dir: str | Path = "captures", window_s: float = 20.0):
        self.device = device
        self.capture_dir = Path(capture_dir)
        self.window_s = window_s
        self.agent: AgentSession | None = None
        self.cfg: dict[str, Any] | None = None
        self._lock = threading.RLock()
        self._subs: list[queue.Queue] = []
        self._pusher: threading.Thread | None = None
        self._running = threading.Event()
        self._reset_state()

    # ------------------------------------------------------------------ state

    def _reset_state(self) -> None:
        self.t_last_raw: int | None = None
        self.t_acc_us = 0  # host timeline (us) of the latest frame start
        self.first_frame_us: int | None = None
        self.listen_us_total = 0
        self.frames = 0
        self.sweeps: deque[tuple[float, list[int]]] = deque()  # (t_ms, hit channels)
        self.events: dict[int, deque[float]] = {}  # channel -> event start times (ms)
        self._last_hit_ms: dict[int, float] = {}
        self._row_counts = [0] * rfintel.N_CHANNELS
        self._row_sweeps = 0
        self._new_events: list[tuple[float, int]] = []
        self.baseline: rfintel.SweepWindow | None = None  # sweep mode only
        self.learning: rfintel.SweepWindow | None = None
        # Gamepad presence: per sweep (t_ms, core hit) for the presence window, the
        # per-push band tally, and [hits, sweeps] of core-band hits for calibration.
        self.presence_sweeps: deque[tuple[float, bool]] = deque()
        self._band_push = [0, [0] * len(rfintel.GAMEPAD_BANDS)]
        self.learning_core: list[int] | None = None
        self.baseline_core: list[int] | None = None
        self._sample_ms = 0.0  # dwell: time per sample, from the latest frame
        self._last_dt_us = 0
        self.record_file = None
        self.record_path: Path | None = None
        self.findings: list[dict[str, Any]] = []
        self._last_intel = 0.0

    @property
    def running(self) -> bool:
        return self._running.is_set()

    # ----------------------------------------------------------------- control

    def start(self, mode: str = "sweep", channels: list[int] | None = None, listen_us: int = 170,
              rate: str = "2M", frame_ms: int = 100, record: bool = False) -> dict[str, Any]:
        if rate not in RATES:
            raise MonitorError(f"rate must be one of {sorted(RATES)}")
        if mode == "sweep":
            # None = all 126 channels on the board side: a 126-number list would exceed the
            # agent's reliable command length (see agent.MAX_COMMAND_BYTES).
            channels = None if not channels or len(channels) == rfintel.N_CHANNELS else channels
        elif not channels:
            raise MonitorError("dwell mode needs channels")
        if channels is not None and len(channels) > 40:
            raise MonitorError("give at most 40 explicit channels (or none for all 126)")
        with self._lock:
            if self.running:
                self.stop()
            self._reset_state()
            agent = AgentSession(self.device)
            agent.subscribe(self._on_message)
            try:
                hello = agent.start()
                if str(hello.get("agent")) < "2":
                    raise MonitorError("on-board agent is too old for scanning; reinstall")
                res = agent.command("scan_start", mode=mode, channels=channels, listen_us=listen_us,
                                    rf_setup=RATES[rate], frame_ms=frame_ms)
            except Exception:
                agent.stop()
                raise
            self.agent = agent
            self.cfg = {"mode": mode, "channels": res["channels"], "listen_us": res["listen_us"],
                        "rate": rate, "frame_ms": res["frame_ms"], "board_uid": hello.get("uid"),
                        "started": _now()}
            self._running.set()
            if record:
                self.record(True)
            self._pusher = threading.Thread(target=self._push_loop, name="rfmon-push", daemon=True)
            self._pusher.start()
            self._publish({"type": "config", "config": self.cfg})
            return dict(self.cfg)

    def stop(self) -> None:
        with self._lock:
            self._running.clear()
            agent, self.agent = self.agent, None
        if agent is not None:
            try:
                agent.command("scan_stop", timeout=3)
            except AgentError:
                pass
            agent.stop()
        self.record(False)
        self._publish({"type": "stopped"})

    def learn_baseline(self, action: str) -> dict[str, Any]:
        """start: begin collecting baseline sweeps; stop: freeze it; clear: forget it.

        Baselines are defined for sweep mode, where every channel is sampled once per
        sweep and the survey statistics apply.
        """
        with self._lock:
            if action == "start":
                if (self.cfg or {}).get("mode") != "sweep":
                    raise MonitorError("baselines are available in sweep mode")
                self.learning = rfintel.SweepWindow.empty()
                self.learning_core = [0, 0]
            elif action == "stop":
                if self.learning is None:
                    raise MonitorError("baseline learning was not started")
                self.baseline, self.learning = self.learning, None
                self.baseline_core, self.learning_core = self.learning_core, None
            elif action == "clear":
                self.baseline = self.learning = None
                self.baseline_core = self.learning_core = None
            else:
                raise MonitorError("action must be start, stop or clear")
            self._write_record({"type": "baseline", "action": action, "t_ms": self._now_ms()})
            return self.baseline_info()

    def presence(self) -> dict[str, Any]:
        hits = sum(1 for _, c in self.presence_sweeps if c)
        bc = self.baseline_core
        return rfintel.presence(hits, len(self.presence_sweeps), bc[0] if bc else None, bc[1] if bc else None)

    def baseline_info(self) -> dict[str, Any]:
        b = self.baseline
        return {"learning": self.learning is not None,
                "learning_sweeps": self.learning.sweeps if self.learning else 0,
                "baseline_sweeps": b.sweeps if b else 0,
                # sweeps with gamepad-band (A/B) activity during calibration: should be 0
                "baseline_core_hits": self.baseline_core[0] if self.baseline_core else 0}

    def record(self, on: bool) -> str | None:
        with self._lock:
            if on and self.record_file is None:
                self.capture_dir.mkdir(parents=True, exist_ok=True)
                stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
                self.record_path = self.capture_dir / f"rfmon-{stamp}.jsonl"
                self.record_file = open(self.record_path, "w", encoding="utf-8")
                self._write_record({"type": "header", "version": 1, "config": self.cfg, "created": _now(),
                                    "note": "one JSON object per line; 'frame' lines are raw agent scan frames"})
            elif not on and self.record_file is not None:
                self.record_file.close()
                self.record_file = None
            return str(self.record_path) if self.record_path else None

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=300)
        with self._lock:
            self._subs.append(q)
            if self.cfg and self.running:  # a stopped monitor keeps cfg; do not replay it
                q.put_nowait({"type": "config", "config": self.cfg})
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {"running": self.running, "config": self.cfg, "frames": self.frames,
                    "coverage": self._coverage(),
                    "recording": str(self.record_path) if self.record_file else None,
                    "baseline": self.baseline_info(),
                    "presence": self.presence() if (self.cfg or {}).get("mode") == "sweep" else None,
                    "bands": rfintel.GAMEPAD_BANDS}

    # ----------------------------------------------------------- frame intake

    def _now_ms(self) -> float:
        return self.t_acc_us / 1000

    def _write_record(self, obj: dict[str, Any]) -> None:
        if self.record_file is not None:
            self.record_file.write(json.dumps(obj, separators=(",", ":")) + "\n")

    def _on_message(self, msg: dict[str, Any], decoded: Any) -> None:
        t = msg.get("t")
        if t == "log":
            self._publish({"type": "log", "msg": msg.get("msg")})
        if t != "scan":
            return
        with self._lock:
            self.ingest(msg)

    def ingest(self, msg: dict[str, Any]) -> None:
        """Add one agent scan frame (public for tests)."""
        cfg = self.cfg or {}
        raw = int(msg["t0"])
        if self.t_last_raw is None:
            self.first_frame_us = 0
            self.t_acc_us = 0
        else:
            self.t_acc_us += (raw - self.t_last_raw) % TICKS_PERIOD_US
        self.t_last_raw = raw
        self.frames += 1
        self.listen_us_total += int(msg["dt"])
        self._last_dt_us = int(msg["dt"])
        t_ms = self._now_ms()
        chans = cfg.get("channels", list(range(rfintel.N_CHANNELS)))
        self._write_record({"type": "frame", "t_ms": round(t_ms, 3), "frame": msg})
        if msg.get("m") == "s":
            bits = int(msg["b"], 16)
            hit = [chans[i] for i in range(len(chans)) if bits >> i & 1]
            self.sweeps.append((t_ms, hit))
            while self.sweeps and t_ms - self.sweeps[0][0] > self.window_s * 1000:
                self.sweeps.popleft()
            for ch in hit:
                self._row_counts[ch] += 1
            self._row_sweeps += 1
            if self.learning is not None:
                self.learning.add(hit)
            flags = rfintel.band_flags(hit)
            core = rfintel.core_hit(flags)
            self.presence_sweeps.append((t_ms, core))
            while self.presence_sweeps and t_ms - self.presence_sweeps[0][0] > rfintel.PRESENCE_WINDOW_S * 1000:
                self.presence_sweeps.popleft()
            self._band_push[0] += 1
            for i, f in enumerate(flags):
                self._band_push[1][i] += f
            if self.learning_core is not None:
                self.learning_core[0] += core
                self.learning_core[1] += 1
        elif msg.get("m") == "d":
            n = max(1, int(msg["n"]))
            per_ms = int(msg["dt"]) / n / 1000
            self._sample_ms = per_ms
            for s, ci in msg["h"]:
                ch = chans[ci]
                tt = t_ms + s * per_ms
                last = self._last_hit_ms.get(ch)
                self._last_hit_ms[ch] = tt
                if last is not None and tt - last < rfintel.EVENT_MERGE_MS:
                    continue  # same transmission event
                dq = self.events.setdefault(ch, deque())
                dq.append(tt)
                while dq and tt - dq[0] > self.window_s * 1000:
                    dq.popleft()
                self._new_events.append((round(tt, 3), ch))

    # ---------------------------------------------------------------- publish

    def _publish(self, obj: dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(obj)
            except queue.Full:
                pass  # slow client: drop rather than stall the monitor

    def snapshot_update(self) -> dict[str, Any] | None:
        """Build one push message from what arrived since the last one (public for tests)."""
        with self._lock:
            cfg = self.cfg or {}
            upd: dict[str, Any] = {"type": "update", "t_ms": round(self._now_ms(), 1), "status": None}
            if cfg.get("mode") == "sweep" and self._row_sweeps:
                upd["row"] = {"sweeps": self._row_sweeps,
                              "counts": {str(ch): c for ch, c in enumerate(self._row_counts) if c}}
                self._row_counts = [0] * rfintel.N_CHANNELS
                self._row_sweeps = 0
            if cfg.get("mode") == "sweep" and self._band_push[0]:
                upd["bands"] = {"sweeps": self._band_push[0], "hits": self._band_push[1]}
                self._band_push = [0, [0] * len(rfintel.GAMEPAD_BANDS)]
                upd["presence"] = self.presence()
            if self._new_events:
                upd["events"] = self._new_events
                self._new_events = []
            now = time.monotonic()
            if now - self._last_intel >= INTEL_INTERVAL_S:
                self._last_intel = now
                upd["intel"] = self._intel()
            if len(upd) == 3 and "intel" not in upd:
                return None
            upd["status"] = {"frames": self.frames, "coverage": self._coverage(),
                             "baseline": self.baseline_info(), "recording": bool(self.record_file)}
            return upd

    def _coverage(self) -> float | None:
        """Share of wall time the radio was actually scanning (the rest went to the
        serial link and the agent loop)."""
        if not self.frames:
            return None
        span_us = self.t_acc_us - (self.first_frame_us or 0) + self._last_dt_us
        return round(min(1.0, self.listen_us_total / span_us), 3) if span_us > 0 else None

    def _intel(self) -> dict[str, Any]:
        cfg = self.cfg or {}
        if cfg.get("mode") == "sweep":
            live = rfintel.SweepWindow.empty()
            for _, hit in self.sweeps:
                live.add(hit)
            findings = rfintel.sweep_findings(live, self.baseline)
            rates = {str(ch): round(r, 4) for ch, r in enumerate(live.rates()) if r}
            base = ({str(ch): round(r, 4) for ch, r in enumerate(self.baseline.rates()) if r}
                    if self.baseline else None)
            return {"window_sweeps": live.sweeps, "rates": rates, "baseline_rates": base,
                    "findings": [f.to_dict() for f in findings]}
        chans = cfg.get("channels", [])
        span_ms = min(self.window_s * 1000, self._now_ms()) if self.frames else 0
        res_ms = self._sample_ms * max(1, len(chans))  # revisit time of one channel
        ev = {ch: list(self.events.get(ch, ())) for ch in chans if self.events.get(ch)}
        findings = rfintel.dwell_findings(ev, res_ms, span_ms) if span_ms and res_ms else []
        rates = {str(ch): round(len(self.events.get(ch, ())) / (span_ms / 1000), 2) if span_ms else 0
                 for ch in chans}
        return {"window_ms": round(span_ms), "event_rates": rates, "resolution_ms": round(res_ms, 3),
                "findings": [f.to_dict() for f in findings]}

    def _push_loop(self) -> None:
        while self._running.is_set():
            time.sleep(PUSH_INTERVAL_S)
            upd = self.snapshot_update()
            if upd is not None:
                self._publish(upd)
            agent = self.agent
            if agent is not None and not agent.running:
                self._publish({"type": "error", "msg": f"agent stopped: {agent.error or 'link closed'}"})
                self._running.clear()


def _now() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")
