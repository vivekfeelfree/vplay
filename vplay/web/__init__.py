"""Local Web Control Center for vplay.

Binds to ``127.0.0.1:8080`` by default so untrusted peers on shared Wi-Fi networks
cannot execute MicroPython code on your attached hardware.
"""

from __future__ import annotations

import json
import queue
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from vplay import hostinfo
from vplay.config import Config, load_config
from vplay.device import DeviceSession
from vplay.agent import AgentError
from vplay.payloads import PRESETS, get_preset, serialize_presets
from vplay.rfmon import MonitorError, RFMonitor
from vplay.transport import TransportError


class _QuietServer(ThreadingHTTPServer):
    """A browser closing an idle keep-alive connection is normal; do not print a traceback."""

    def handle_error(self, request, client_address) -> None:
        import sys
        if isinstance(sys.exc_info()[1], (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)

_STATIC_DIR = Path(__file__).resolve().parent / "static"


def render_dashboard_html(config: Config) -> str:
    template = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
    presets_json = json.dumps(serialize_presets(config.pins))
    return template.replace("/*__PRESET_DATA__*/{}", presets_json)


def _format_exec_response(session: DeviceSession, code: str, timeout: float = 20.0) -> dict[str, Any]:
    try:
        res = session.exec(code, timeout=timeout)
    except TransportError as exc:
        return {"success": False, "error": str(exc)}
    except Exception as exc:
        return {"success": False, "error": f"Unexpected error: {exc}"}

    combined = res.stdout
    if res.stderr.strip():
        combined = f"{combined}\n[STDERR]\n{res.stderr}".lstrip()
    if res.timed_out:
        combined = f"{combined}\n[Timed out after {timeout:.1f}s - interrupted with Ctrl+C]".lstrip()
    return {
        "success": res.ok,
        "output": combined,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "duration": round(res.duration, 3),
        "timed_out": res.timed_out,
        **({"error": res.stderr.strip() or "Execution timed out"} if not res.ok else {}),
    }


def make_handler(session: DeviceSession, monitor: RFMonitor | None = None):
    """Create a request handler class bound to ``session`` (and the live RF monitor)."""
    monitor = monitor or RFMonitor(session)

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep server stdout concise and UTF-8 safe.
            sys_msg = fmt % args
            print(f"[web] {self.address_string()} - {sys_msg}", flush=True)

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", 0))
            raw = self.rfile.read(length) if length else b"{}"
            return json.loads(raw.decode("utf-8") or "{}")

        def _monitor_busy(self) -> bool:
            if monitor.running:
                self._send_json({"success": False, "error": "The live RF monitor is using the board; "
                                 "stop it on /rf first."}, 409)
                return True
            return False

        def _serve_events(self) -> None:
            """Server-Sent Events stream of monitor updates."""
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = monitor.subscribe()
            try:
                self.wfile.write(b"retry: 2000\n\n")
                while True:
                    try:
                        msg = q.get(timeout=15)
                        data = json.dumps(msg, separators=(",", ":"))
                        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
                    except queue.Empty:
                        self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                monitor.unsubscribe(q)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            pages = {"/rf": "rf_simple.html", "/rf/advanced": "rf.html", "/rf.html": "rf.html",
                     "/pad": "pad.html"}
            if parsed.path in pages:
                body = (_STATIC_DIR / pages[parsed.path]).read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/rf/events":
                self._serve_events()
                return
            if parsed.path == "/api/rf/status":
                self._send_json(monitor.status())
                return
            if parsed.path in ("/", "/index.html"):
                body = render_dashboard_html(session.config).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/command":
                if self._monitor_busy():
                    return
                qs = parse_qs(parsed.query)
                cmd_type = qs.get("type", ["blink"])[0]
                if cmd_type not in PRESETS:
                    self._send_json({"success": False, "error": f"Unknown preset: {cmd_type!r}"}, 400)
                    return
                preset = get_preset(cmd_type)
                script = preset.render(session.config.pins)
                self._send_json(_format_exec_response(session, script, timeout=preset.timeout))
                return

            if parsed.path == "/api/presets":
                self._send_json(serialize_presets(session.config.pins))
                return

            if parsed.path == "/api/diagnostics":
                st = session.status()
                self._send_json(
                    {
                        "usb_detected": st["connected"],
                        "usb_device": st["device"],
                        "host_os": st["host_os"],
                        "backend": st["backend"],
                        "pins": st["pins"],
                        "presets_available": list(PRESETS.keys()),
                        "time": st["time"],
                        **({"error": st["error"]} if "error" in st else {}),
                    }
                )
                return

            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path.startswith("/api/rf/"):
                try:
                    data = self._read_json()
                    action = parsed.path.rsplit("/", 1)[-1]
                    if action == "start":
                        chans = data.get("channels")
                        res: Any = monitor.start(
                            mode=str(data.get("mode", "sweep")),
                            channels=[int(c) for c in chans] if chans else None,
                            listen_us=int(data.get("listen_us", 170)),
                            rate=str(data.get("rate", "2M")),
                            frame_ms=int(data.get("frame_ms", 100)),
                            record=bool(data.get("record", False)),
                            exact=bool(data.get("exact", True)),
                            hop_ms=int(data.get("hop_ms", 50)))
                    elif action == "stop":
                        monitor.stop()
                        res = None
                    elif action == "baseline":
                        res = monitor.learn_baseline(str(data.get("action", "")))
                    elif action == "pad":
                        res = monitor.pad_learn(str(data.get("action", "")), str(data.get("name", "")))
                    elif action == "record":
                        res = {"file": monitor.record(bool(data.get("on")))}
                    else:
                        self._send_json({"success": False, "error": "unknown RF action"}, 404)
                        return
                    self._send_json({"success": True, "result": res, "status": monitor.status()})
                except (MonitorError, AgentError, TransportError, ValueError, KeyError) as exc:
                    self._send_json({"success": False, "error": str(exc)}, 400)
                return
            if parsed.path in ("/api/custom_eval", "/api/exec"):
                if self._monitor_busy():
                    return
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                    code = str(data.get("code", ""))
                    timeout = float(data.get("timeout", 20.0))
                except Exception as exc:
                    self._send_json({"success": False, "error": f"Invalid JSON request: {exc}"}, 400)
                    return
                self._send_json(_format_exec_response(session, code, timeout=timeout))
                return

            self.send_response(404)
            self.end_headers()

    return DashboardHandler


def run_web_server(config: Config | None = None) -> int:
    hostinfo.configure_console()
    cfg = config or load_config()
    host = cfg.web.host
    port = cfg.web.port
    with DeviceSession(cfg) as session:
        monitor = RFMonitor(session)
        httpd = _QuietServer((host, port), make_handler(session, monitor))
        httpd.daemon_threads = True  # open live-portal streams must not block shutdown
        display_host = "localhost" if host in ("127.0.0.1", "0.0.0.0", "") else host
        print("==================================================", flush=True)
        print("🚀 vplay Web Control Center & Live Code Inspector", flush=True)
        print(f"   Host OS : {hostinfo.HOST.value}", flush=True)
        print(f"   URL     : http://{display_host}:{port}", flush=True)
        print(f"   RF live : http://{display_host}:{port}/rf", flush=True)
        print(f"   Gamepad : http://{display_host}:{port}/pad", flush=True)
        print("==================================================", flush=True)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down web server...", flush=True)
        finally:
            if monitor.running:
                monitor.stop()
            httpd.server_close()
    return 0
