"""Unified command-line interface for vplay (`vplay` or `python -m vplay`).

Subcommands
-----------
* ``vplay doctor``             inspect host OS, drivers, serial ports, USB devices & board link
* ``vplay presets``            list all built-in MicroPython hardware/RF presets
* ``vplay run <preset>``       execute a built-in preset on the ESP32 with live streaming output
* ``vplay exec <code|-f FILE>`` execute custom MicroPython code or a local .py file on the ESP32
* ``vplay repl``               open an interactive MicroPython REPL terminal
* ``vplay flash [FIRMWARE]``   flash MicroPython firmware onto the ESP32
* ``vplay web``                launch the Web Control Center (http://127.0.0.1:8080)
* ``vplay agent watch``        run the telemetry agent and print decoded radio/GPIO/board state
* ``vplay agent snapshot``     print one decoded snapshot (``--json`` for machine-readable)
* ``vplay agent set F V``      write a radio register or field by name, e.g. ``RF_CH 58``
* ``vplay agent schema``       print the register/command schema the UI is built from
* ``vplay survey run``         controlled RF survey: baseline vs device-on, interleaved rounds
* ``vplay survey analyze F``   re-analyze a saved survey file
* ``vplay survey quick``       one carrier-detect sweep of channels 0-125
* ``vplay survey dwell``       time-stamped detections on one or a few channels (burst timing)
* ``vplay pad watch``          decode the gamepad's packets live; one line per state change
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from vplay import __version__, hostinfo
from vplay.config import Config, load_config
from vplay.decode import CHIPS, DEFAULT_CHIP, LINK_PINS
from vplay.device import DeviceSession
from vplay.payloads import PRESET_LIST, PRESETS, get_preset
from vplay.transport import BACKENDS, TransportError, resolve_backend
from vplay.transport.serial_port import WINDOWS_DRIVER_HINT, list_serial_ports, probe_windows_pnp


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vplay",
        description="vplay: Cross-Platform 2.4GHz Retro Gamepad RF Sniffer & Emulation Engine",
    )
    parser.add_argument("--version", action="version", version=f"vplay {__version__}")
    parser.add_argument("--config", help="Path to vplay.toml configuration file")
    parser.add_argument(
        "--backend",
        choices=BACKENDS,
        help="Transport backend: auto (default), serial (COM/tty), or usb (raw CP210x/PyUSB)",
    )
    parser.add_argument("--port", help="Serial port (e.g. COM5 or /dev/ttyUSB0) for serial backend")
    parser.add_argument("--baud", type=int, help="UART baud rate (default: 115200)")

    sub = parser.add_subparsers(dest="subcommand")

    sub.add_parser("doctor", help="Check host OS, drivers, serial ports, USB devices & board link")
    sub.add_parser("presets", help="List all built-in MicroPython hardware & RF presets")

    p_run = sub.add_parser("run", help="Run a built-in preset on the connected ESP32")
    p_run.add_argument("preset", choices=list(PRESETS.keys()), help="Preset name to execute")
    p_run.add_argument("--timeout", type=float, help="Override execution timeout in seconds")
    p_run.add_argument("--show-code", action="store_true", help="Print the rendered MicroPython code and exit")

    p_exec = sub.add_parser("exec", help="Execute custom MicroPython code or a file on the ESP32")
    p_exec.add_argument("code", nargs="?", help="Inline MicroPython snippet to execute")
    p_exec.add_argument("-f", "--file", help="Path to a local MicroPython .py file to execute")
    p_exec.add_argument("--timeout", type=float, default=30.0, help="Execution timeout in seconds")

    sub.add_parser("repl", help="Open an interactive MicroPython REPL terminal")

    p_flash = sub.add_parser("flash", help="Flash MicroPython firmware onto the ESP32")
    p_flash.add_argument("firmware", nargs="?", help="Path to firmware .bin (default: bundled v1.22.2)")
    p_flash.add_argument("--erase", action="store_true", help="Erase full SPI flash before writing")
    p_flash.add_argument("--flash-baud", type=int, default=460800, help="Flashing baud rate (default: 460800)")

    p_web = sub.add_parser("web", help="Start the local Web Control Center dashboard")
    p_web.add_argument("--bind", help="Bind address (default: 127.0.0.1)")
    p_web.add_argument("--web-port", type=int, help="HTTP port (default: 8080)")

    p_agent = sub.add_parser("agent", help="Run the resident telemetry agent on the ESP32")
    p_agent.add_argument("--chip", choices=CHIPS, default=DEFAULT_CHIP,
                         help=f"Radio chip, for the PA power table (default: {DEFAULT_CHIP})")
    p_agent.add_argument("--json", action="store_true", help="Print decoded messages as JSON")
    p_agent.add_argument("--reinstall", action="store_true", help="Re-upload the agent even if unchanged")
    agent_sub = p_agent.add_subparsers(dest="agent_action")
    p_watch = agent_sub.add_parser("watch", help="Stream decoded telemetry until Ctrl+C (default)")
    p_watch.add_argument("--radio-ms", type=int, help="Radio report interval in ms (0 = off)")
    p_watch.add_argument("--gpio-ms", type=int, help="GPIO report interval in ms (0 = off)")
    agent_sub.add_parser("snapshot", help="Print one decoded board/GPIO/radio snapshot and exit")
    p_set = agent_sub.add_parser("set", help="Write a radio register or field, e.g. RF_CH 58")
    p_set.add_argument("field", help="REGISTER, REGISTER.FIELD, FIELD or 0xADDR")
    p_set.add_argument("value", help="Number (58, 0x3A), on/off, or a named value ('2 bytes')")
    agent_sub.add_parser("schema", help="Print the register & command schema as JSON")

    p_survey = sub.add_parser("survey", help="Controlled RF carrier survey (which channels are busy, and why)")
    survey_sub = p_survey.add_subparsers(dest="survey_action")
    for name, help_text in (("run", "Interleaved baseline/idle/active session, saved to captures/"),
                            ("quick", "One sweep of channels 0-125, printed")):
        sp = survey_sub.add_parser(name, help=help_text)
        sp.add_argument("--passes", type=int, default=300 if name == "run" else 100,
                        help="Sweeps of all 126 channels per run")
        sp.add_argument("--listen-us", type=int, default=300, help="RX time per sample, >= 170 us")
        sp.add_argument("--rate", choices=["2M", "1M", "250K"], default="2M",
                        help="Receive data rate (sets the receive filter bandwidth)")
        if name == "run":
            sp.add_argument("--rounds", type=int, default=3, help="Rounds of A,B,C (default 3)")
            sp.add_argument("--out", default="captures", help="Directory for the session file")
            sp.add_argument("--note", default="", help="Free-text note stored in the file")
    p_dw = survey_sub.add_parser("dwell", help="Time-stamped detections on one or a few channels")
    p_dw.add_argument("--channels", type=int, nargs="+", default=[14], help="Channels, visited round-robin")
    p_dw.add_argument("--seconds", type=float, default=10.0, help="Listening time")
    p_dw.add_argument("--listen-us", type=int, default=170, help="RX time per sample, >= 170 us")
    p_dw.add_argument("--rate", choices=["2M", "1M", "250K"], default="2M")
    p_dw.add_argument("--save", help="Write the raw result (all hits) to this JSON file")
    p_an = survey_sub.add_parser("analyze", help="Analyze a saved survey session file")
    p_an.add_argument("file", help="captures/survey-*.json")

    p_pad = sub.add_parser("pad", help="Gamepad packet tracer (1 Mbps, CRC-checked)")
    pad_sub = p_pad.add_subparsers(dest="pad_action")
    p_pw = pad_sub.add_parser("watch", help="Print every change of the gamepad's state bits until Ctrl+C")
    p_pw.add_argument("--channels", default=None, help="comma list (default: the gamepad's measured channels)")
    p_pw.add_argument("--promisc", action="store_true", help="00 AA trigger instead of the exact address")
    p_pw.add_argument("--all", action="store_true", help="print every valid packet, not only changes")
    p_pw.add_argument("--record", action="store_true", help="record raw frames to captures/rfmon-*.jsonl")

    return parser


def _resolve_config(args: argparse.Namespace) -> Config:
    cfg = load_config(args.config)
    cfg = cfg.replace(
        device={
            "backend": args.backend,
            "port": args.port,
            "baudrate": args.baud,
        },
        web={
            "host": getattr(args, "bind", None),
            "port": getattr(args, "web_port", None),
        },
    )
    return cfg


def _stream_printer(text: str, stream: str) -> None:
    target = sys.stderr if stream == "stderr" else sys.stdout
    target.write(text)
    target.flush()


def cmd_doctor(cfg: Config) -> int:
    backend = resolve_backend(cfg.device.backend)
    print("======================================================================")
    print(f"🩺 vplay Platform & Hardware Diagnostics (v{__version__})")
    print("======================================================================")
    print(f"  Host OS         : {hostinfo.HOST.value} ({sys.platform})")
    print(f"  Python          : {sys.version.split()[0]} ({sys.executable})")
    print(f"  Config Source   : {cfg.source}")
    print(f"  Active Backend  : {backend} (configured: {cfg.device.backend})")
    print(
        f"  NRF24 Pins      : SCK={cfg.pins.sck}, MOSI={cfg.pins.mosi}, MISO={cfg.pins.miso}, "
        f"CSN={cfg.pins.csn}, CE={cfg.pins.ce}, LED={cfg.pins.led}"
    )

    if hostinfo.is_windows():
        pnp = probe_windows_pnp(cfg.device.vid, cfg.device.pid)
        if pnp and pnp.present:
            state = (
                "✅ Driver OK"
                if pnp.problem_code == 0
                else f"⚠️ Driver Missing (PnP Error Code {pnp.problem_code})"
            )
            print(f"  Windows USB PnP : {pnp.description} [{pnp.instance_id}] -> {state}")

    print("\n--- Enumerated Serial Ports (pyserial) ---")
    ports = list_serial_ports()
    if not ports:
        print("  (none detected)")
    else:
        for p in ports:
            tag = "  <-- CP2102 MATCH" if p.is_cp210x else ""
            vid_pid = f"{p.vid:04x}:{p.pid:04x}" if p.vid is not None and p.pid is not None else "n/a"
            print(f"  * {p.device:<12} [{vid_pid}] {p.description}{tag}")

    print("\n--- Probing ESP32 MicroPython Link ---")
    with DeviceSession(cfg) as session:
        try:
            res = session.exec(
                "import sys, machine, ubinascii; "
                "print('  MicroPython     :', sys.version); "
                "print('  CPU Frequency   :', machine.freq() // 1000000, 'MHz'); "
                "print('  Unique Chip ID  :', ubinascii.hexlify(machine.unique_id()).decode())",
                timeout=5.0,
            )
            sys.stdout.write(res.stdout)
            if res.stderr:
                sys.stderr.write(res.stderr)
            print("  Status          : ✅ ONLINE & READY")
            return 0
        except TransportError as exc:
            print(f"  Status          : ❌ OFFLINE ({exc})")
            return 1


def cmd_presets(cfg: Config) -> int:
    print(f"Available vplay presets ({len(PRESET_LIST)}):")
    print("-" * 72)
    for p in PRESET_LIST:
        print(f"  {p.key:<16} {p.title}")
        print(f"  {'':<16} {p.desc}")
    return 0


def cmd_run(cfg: Config, args: argparse.Namespace) -> int:
    preset = get_preset(args.preset)
    code = preset.render(cfg.pins)
    if args.show_code:
        print(code)
        return 0
    timeout = args.timeout if args.timeout is not None else preset.timeout
    try:
        with DeviceSession(cfg) as session:
            res = session.exec(code, timeout=timeout, on_output=_stream_printer)
        if res.timed_out:
            print(f"\n⚠️ Timed out after {timeout:.1f}s (interrupted with Ctrl+C).", file=sys.stderr)
            return 124
        return 0 if res.ok else 1
    except TransportError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def cmd_exec(cfg: Config, args: argparse.Namespace) -> int:
    if args.file:
        code = Path(args.file).read_text(encoding="utf-8")
    elif args.code:
        code = args.code
    elif not sys.stdin.isatty():
        code = sys.stdin.read()
    else:
        print("Pass inline code, --file PATH, or pipe code on stdin.", file=sys.stderr)
        return 2

    try:
        with DeviceSession(cfg) as session:
            res = session.exec(code, timeout=args.timeout, on_output=_stream_printer)
        return 0 if res.ok else 1
    except TransportError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def _fields_text(reg: dict) -> str:
    return "  ".join(
        f"{f['name']}={f['label'] if f['label'] is not None else f['value']}" for f in reg["fields"]
    )


def _print_radio(radio: dict) -> None:
    s = radio["summary"]
    parts = [
        f"mode={s.get('mode', '?')}",
        f"ch={s.get('channel', '?')} ({s.get('freq_mhz', '?')} MHz)",
        f"rate={s.get('data_rate', '?')}",
        f"pwr={s.get('power', '?')}",
        f"crc={s.get('crc', '?')}",
        f"aw={s.get('address_width', '?')}",
    ]
    fifo = s.get("fifo")
    if fifo:
        parts.append(f"fifo rx={fifo['rx']} tx={fifo['tx']}")
    if s.get("irq"):
        parts.append("irq=" + ",".join(s["irq"]))
    if s.get("carrier"):
        parts.append("CARRIER")
    print("radio  " + "  ".join(parts), flush=True)


def _print_snapshot(state: dict) -> None:
    hello = state.get("hello", {})
    print(f"board  {hello.get('machine')}  uid={hello.get('uid')}  reset={hello.get('reset_cause')}")
    board = state.get("board")
    if board:
        heap = board["heap"]
        print(f"       {board['cpu_mhz']} MHz  heap {heap['used']}/{heap['total']} B ({heap['used_pct']}%)"
              f"  temp~{board['temp_c_approx']} C (uncalibrated)  fs free {board['fs']['free']} B")
    radio = state.get("radio")
    if radio:
        _print_radio(radio)
        for p in radio["pipes"]:
            if p["enabled"]:
                width = "dyn" if p["dynamic"] else p["width"]
                print(f"       pipe {p['pipe']}  addr={p['address']}  width={width}  aa={int(p['auto_ack'])}")
        print(f"       tx addr={radio['summary'].get('tx_address')}")
        for r in radio["registers"]:
            mark = "*" if r["changed"] else " "
            print(f"     {mark} {r['addr']:02X} {r['name']:<12} {r['hex']:<15} {_fields_text(r)}")
    gpio = state.get("gpio")
    if gpio:
        print("gpio")
        for p in gpio["pins"]:
            if p["role"] or p["direction"] == "out":
                print(f"       GPIO{p['pin']:<3} {p['function']:<8} {p['direction']:<3} level={p['level']}"
                      f"  {p['role'] or ''}")
    for w in (radio or {}).get("warnings", []) + (gpio or {}).get("warnings", []):
        print(f"⚠️  {w}")


def _agent_set(agent, args: argparse.Namespace) -> int:
    import time

    from vplay import decode

    res = agent.set(args.field, args.value)
    print(f"wrote {res['wrote']}  read back {res['read']}")
    time.sleep(0.1)  # let the radio message triggered by the write arrive
    reg, _ = decode.find_field(args.field)
    for r in agent.state.get("radio", {}).get("registers", []):
        if r["addr"] == reg.addr:
            print(f"{r['name']} = {r['hex']}  {_fields_text(r)}")
    if res["wrote"] != res["read"] and reg.access == "rw":
        print("⚠️  Read-back differs from the value written.", file=sys.stderr)
        return 1
    return 0


def _agent_watch(agent, args: argparse.Namespace) -> int:
    import json
    import time

    rates = {k: v for k, v in (("radio", args.radio_ms), ("gpio", args.gpio_ms)) if v is not None}
    if rates:
        agent.command("rates", **rates)
    seen_warnings: set[str] = set()
    last: dict[str, object] = {}

    def on_message(msg: dict, decoded: dict | None) -> None:
        t = msg.get("t")
        if args.json:
            print(json.dumps({"t": t, "ms": msg.get("ms"), "data": decoded or msg}), flush=True)
            return
        if t == "log":
            print(f"log    {msg.get('msg')}", flush=True)
        if decoded is None:
            return
        if t == "radio":
            key = json.dumps(decoded["summary"], sort_keys=True)
            if key != last.get("radio"):
                last["radio"] = key
                _print_radio(decoded)
        elif t == "gpio":
            levels = {p["pin"]: (p["direction"], p["level"]) for p in decoded["pins"]}
            prev = last.get("gpio")
            last["gpio"] = levels
            if prev:
                for p in decoded["pins"]:
                    if p["pin"] in LINK_PINS:
                        continue  # UART0 TX/RX toggle with every byte of the link itself
                    if prev.get(p["pin"]) != levels[p["pin"]]:
                        print(f"gpio   GPIO{p['pin']} {p['direction']} level={p['level']}"
                              f"  {p['role'] or ''}", flush=True)
        for w in decoded.get("warnings", []):
            if w not in seen_warnings:
                seen_warnings.add(w)
                print(f"⚠️  {w}", flush=True)

    agent.command("snapshot")
    time.sleep(0.3)
    if not args.json:
        # Print the full state once, then only changes from it.
        _print_snapshot(agent.state)
        print("-- watching (Ctrl+C to stop) --", flush=True)
        if "radio" in agent.state:
            last["radio"] = json.dumps(agent.state["radio"]["summary"], sort_keys=True)
        for kind in ("radio", "gpio"):
            seen_warnings.update(agent.state.get(kind, {}).get("warnings", []))
    agent.subscribe(on_message)
    try:
        # Short waits: on Windows a blocking Event.wait() can swallow Ctrl+C.
        while not agent.wait(0.2):
            pass
    except KeyboardInterrupt:
        pass
    return 0


def cmd_agent(cfg: Config, args: argparse.Namespace) -> int:
    import json
    import time

    from vplay import decode
    from vplay.agent import AgentError, AgentSession

    action = args.agent_action or "watch"
    if action == "schema":
        print(json.dumps(decode.schema(cfg.pins), indent=2))
        return 0
    if action == "watch" and not hasattr(args, "radio_ms"):
        args.radio_ms = args.gpio_ms = None

    try:
        with DeviceSession(cfg) as dev:
            agent = AgentSession(dev, chip=args.chip)
            if agent.install(force=args.reinstall):
                print("Uploaded agent to /vplay_agent.py", file=sys.stderr)
            agent.start(install=False)
            try:
                if action == "set":
                    return _agent_set(agent, args)
                if action == "snapshot":
                    agent.command("snapshot")
                    time.sleep(0.3)
                    if args.json:
                        print(json.dumps(agent.state, indent=2))
                    else:
                        _print_snapshot(agent.state)
                    return 0
                return _agent_watch(agent, args)
            finally:
                agent.stop()
                if agent.error is not None and not isinstance(agent.error, KeyboardInterrupt):
                    print(f"❌ Agent stopped: {agent.error}", file=sys.stderr)
    except (TransportError, AgentError, KeyError, ValueError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def cmd_survey(cfg: Config, args: argparse.Namespace) -> int:
    import json

    from vplay import survey

    action = args.survey_action
    if action == "analyze":
        data = json.loads(Path(args.file).read_text(encoding="utf-8"))
        print(survey.report(data))
        return 0
    if action == "dwell":
        try:
            with DeviceSession(cfg) as dev:
                res = survey.dwell(dev, cfg.pins, args.channels, args.seconds, args.listen_us, args.rate)
        except (TransportError, survey.SurveyError) as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        print(survey.report_dwell(res))
        print("Note: without a batteries-out baseline this does not say what is transmitting.")
        if args.save:
            Path(args.save).parent.mkdir(parents=True, exist_ok=True)
            Path(args.save).write_text(json.dumps(res), encoding="utf-8")
            print(f"Saved {args.save}")
        return 0
    if action not in ("run", "quick"):
        print("Usage: vplay survey {run,quick,dwell,analyze} (see --help)", file=sys.stderr)
        return 2
    try:
        with DeviceSession(cfg) as dev:
            if action == "quick":
                res = survey.sweep(dev, cfg.pins, args.passes, args.listen_us, args.rate)
                busy = {ch: c for ch, c in enumerate(res["counts"]) if c}
                print(f"{args.passes} passes in {res['ms'] / 1000:.1f} s at {args.rate}; "
                      f"detections per channel (of {args.passes}):")
                print("  " + (", ".join(f"{ch}:{c}" for ch, c in busy.items()) or "none"))
                print("Note: without a baseline this does not say what is transmitting.")
                return 0
            print("vplay RF survey: conditions alternate each round; follow each prompt.")
            data: dict = {}
            try:
                survey.run_session(dev, cfg.pins, rounds=args.rounds, passes=args.passes,
                                   listen_us=args.listen_us, rate=args.rate, note=args.note,
                                   record=data)
            except KeyboardInterrupt:
                if data.get("runs"):
                    data["aborted"] = True
                    path = survey.save(data, args.out)
                    print(f"\nAborted; {len(data['runs'])} completed runs saved to {path} "
                          "(marked aborted).", file=sys.stderr)
                else:
                    print("\nAborted before any run completed; nothing saved.", file=sys.stderr)
                return 130
        path = survey.save(data, args.out)
        print(f"\nSaved {path}\n")
        print(survey.report(data))
        return 0
    except (TransportError, survey.SurveyError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def cmd_pad(cfg: Config, args: argparse.Namespace) -> int:
    """Live gamepad tracer in the terminal (same decoder and button map as the /pad page)."""
    import queue
    import time

    from vplay import gamepad
    from vplay.agent import AgentError
    from vplay.rfmon import MonitorError, RFMonitor

    chans = [int(c) for c in args.channels.split(",")] if args.channels else None
    try:
        with DeviceSession(cfg) as dev:
            mon = RFMonitor(dev)
            q = mon.subscribe()
            cfg_run = mon.start(mode="pkt", channels=chans, exact=not args.promisc, record=args.record,
                                frame_ms=50)
            bm = mon.button_map
            print(f"Listening {cfg_run['rate']} on channels {cfg_run['channels']} "
                  f"({'exact address' if cfg_run['exact'] else 'promiscuous'}); "
                  f"{len(bm.buttons)} learned button(s). Ctrl+C to stop.", flush=True)
            prev = None
            last_stat = time.monotonic()
            try:
                while True:
                    try:
                        msg = q.get(timeout=1)
                    except queue.Empty:
                        msg = {}
                    if msg.get("type") == "error":
                        print(f"❌ {msg.get('msg')}", file=sys.stderr)
                        return 1
                    for r in msg.get("packets", []):
                        if not r["ok"]:
                            continue
                        b = r["bits"]
                        if prev is not None and not (args.all or r["chg"]):
                            continue
                        ch = [] if prev is None else [f"{i}:{prev[i]}>{b[i]}" for i in range(gamepad.CRC_START)
                                                      if i not in (62, 63) and b[i] != prev[i]]
                        prev = b
                        btn = "+".join(r.get("btn") or []) or "-"
                        print(f"{r['t'] / 1000:9.3f}s ch{r['ch']:<3} ctr{r['ctr']} state "
                              f"{b[150:180]} [{btn}] {' '.join(ch)}", flush=True)
                    if time.monotonic() - last_stat > 5 and msg.get("pad"):
                        last_stat = time.monotonic()
                        p = msg["pad"]
                        print(f"   · {p['rate_hz']} pkt/s, CRC ok {p['crc_ok_ratio']}, missed {p['counter_skips']}, "
                              f"by channel {p['by_channel']}", flush=True)
            except KeyboardInterrupt:
                pass
            finally:
                mon.stop()
                if mon.record_path:
                    print(f"recorded: {mon.record_path}")
    except (MonitorError, AgentError, TransportError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    hostinfo.configure_console()
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.subcommand:
        parser.print_help()
        return 0

    try:
        cfg = _resolve_config(args)
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.subcommand == "doctor":
        return cmd_doctor(cfg)
    if args.subcommand == "presets":
        return cmd_presets(cfg)
    if args.subcommand == "run":
        return cmd_run(cfg, args)
    if args.subcommand == "exec":
        return cmd_exec(cfg, args)
    if args.subcommand == "repl":
        from vplay.terminal import run_interactive_repl

        try:
            return run_interactive_repl(cfg.device)
        except TransportError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
    if args.subcommand == "flash":
        from vplay.flasher import flash_micropython

        try:
            flash_micropython(
                cfg.device,
                args.firmware,
                baudrate=args.flash_baud,
                erase=args.erase,
            )
            return 0
        except (TransportError, FileNotFoundError) as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
    if args.subcommand == "survey":
        return cmd_survey(cfg, args)
    if args.subcommand == "agent":
        return cmd_agent(cfg, args)
    if args.subcommand == "pad":
        return cmd_pad(cfg, args)
    if args.subcommand == "web":
        from vplay.web import run_web_server

        return run_web_server(cfg)

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
