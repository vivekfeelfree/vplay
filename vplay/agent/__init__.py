"""Host side of the resident telemetry agent (``device/vplay_agent.py``).

:class:`AgentSession` uploads the agent to the board's filesystem (only when its
SHA-256 differs), starts it over the Raw REPL, parses the ``@V {json}`` lines it
prints, decodes them with :mod:`vplay.decode`, and sends JSON commands back.

    with DeviceSession(cfg) as dev, AgentSession(dev) as agent:
        agent.command("reg_bits", **write_command("RF_CH", 58))
        print(agent.state["radio"]["summary"])
"""

from __future__ import annotations

import binascii
import hashlib
import itertools
import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from vplay import decode
from vplay.device import DeviceSession
from vplay.repl import ExecResult
from vplay.transport import Transport, TransportError

AGENT_SOURCE = Path(__file__).resolve().parent / "device" / "vplay_agent.py"
REMOTE_PATH = "/vplay_agent.py"
PREFIX = "@V "
UPLOAD_CHUNK = 1536  # bytes of source per Raw-REPL exec while uploading
#: Longest command line the agent receives reliably. Measured on the lab board: lines up to
#: ~230 bytes arrived 5/5 even while it streamed telemetry; 270-530 bytes were corrupted
#: ("syntax error in JSON") 3-5 times in 5, consistent with a small device-side stdin buffer.
MAX_COMMAND_BYTES = 200

Listener = Callable[[dict[str, Any], "dict[str, Any] | None"], None]
"""``listener(raw_message, decoded_or_None)``, called on the reader thread."""


class AgentError(Exception):
    """The agent rejected a command, did not answer, or stopped."""


def agent_source() -> bytes:
    return AGENT_SOURCE.read_bytes()


def _hash_code(path: str) -> str:
    return (
        "import hashlib, binascii\n"
        "try:\n"
        f"    f = open({path!r}, 'rb')\n"
        "    h = hashlib.sha256()\n"
        "    while True:\n"
        "        b = f.read(512)\n"
        "        if not b:\n"
        "            break\n"
        "        h.update(b)\n"
        "    f.close()\n"
        "    print(binascii.hexlify(h.digest()).decode())\n"
        "except OSError:\n"
        "    print('missing')\n"
    )


def _chunk_code(path: str, chunk: bytes, first: bool) -> str:
    b64 = binascii.b2a_base64(chunk, newline=False).decode()
    mode = "wb" if first else "ab"
    return (
        "import binascii\n"
        f"f = open({path!r}, {mode!r})\n"
        f"f.write(binascii.a2b_base64({b64!r}))\n"
        "f.close()\n"
    )


class AgentSession:
    """Run the agent on the board and talk to it. Use as a context manager."""

    def __init__(self, device: DeviceSession, chip: str = decode.DEFAULT_CHIP) -> None:
        self.device = device
        self.chip = chip
        self.pins = device.config.pins
        self.state: dict[str, Any] = {}  # latest decoded message per type
        self.raw: dict[str, dict[str, Any]] = {}  # latest raw message per type
        self.logs: list[str] = []
        self.result: ExecResult | None = None
        self.error: BaseException | None = None
        self._listeners: list[Listener] = []
        self._ids = itertools.count(1)
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._pending_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._transport: Transport | None = None
        self._ready = threading.Event()
        self._done = threading.Event()
        self._thread: threading.Thread | None = None
        self._line = ""

    # ------------------------------------------------------------- install

    def install(self, force: bool = False) -> bool:
        """Copy the agent to the board if needed. Returns True if it was uploaded."""
        src = agent_source()
        want = hashlib.sha256(src).hexdigest()
        if not force:
            have = self.device.exec(_hash_code(REMOTE_PATH), timeout=10).stdout.strip()
            if have == want:
                return False
        tmp = REMOTE_PATH + ".tmp"
        for i in range(0, len(src), UPLOAD_CHUNK):
            res = self.device.exec(_chunk_code(tmp, src[i : i + UPLOAD_CHUNK], i == 0), timeout=10)
            if not res.ok:
                raise AgentError(f"Upload failed: {res.stderr.strip() or 'timed out'}")
        res = self.device.exec(
            "import os\n"
            f"try:\n    os.remove({REMOTE_PATH!r})\nexcept OSError:\n    pass\n"
            f"os.rename({tmp!r}, {REMOTE_PATH!r})\n" + _hash_code(REMOTE_PATH),
            timeout=10,
        )
        if res.stdout.strip() != want:
            raise AgentError(f"Upload verification failed: {res.stdout.strip()} {res.stderr.strip()}")
        return True

    # ------------------------------------------------------------ lifecycle

    def start(self, install: bool = True, timeout: float = 10.0) -> dict[str, Any]:
        """Start the agent; returns its decoded ``hello`` message."""
        if self._thread is not None and self._thread.is_alive():
            raise AgentError("Agent is already running")
        if install:
            self.install()
        self._ready.clear()
        self._done.clear()
        self._thread = threading.Thread(target=self._run, name="vplay-agent", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._ready.wait(0.05):
            if self._done.is_set() or time.monotonic() > deadline:
                self.stop()
                detail = self._failure_detail() or "no hello message"
                raise AgentError(f"Agent did not start: {detail}")
        return self.state["hello"]

    def _run(self) -> None:
        code = (
            "import sys\n"
            "sys.modules.pop('vplay_agent', None)\n"
            "import vplay_agent\n"
            f"vplay_agent.run({self.pins.as_dict()!r})\n"
        )
        try:
            with self.device.claim() as repl:
                self._transport = repl.transport
                self.result = repl.exec(code, timeout=None, on_output=self._on_output)
        except BaseException as exc:  # noqa: BLE001 - reported through .error
            self.error = exc
        finally:
            self._transport = None
            self._done.set()
            with self._pending_lock:
                for event, box in self._pending.values():
                    box.setdefault("ok", False)
                    box.setdefault("err", "agent stopped")
                    event.set()

    def _failure_detail(self) -> str:
        if self.error is not None:
            return str(self.error)
        if self.result is not None and self.result.stderr.strip():
            return self.result.stderr.strip().splitlines()[-1]
        return ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._done.is_set()

    def stop(self, timeout: float = 5.0) -> None:
        """Interrupt the agent (Ctrl-C) and wait for the Raw REPL to return."""
        if self._thread is None:
            return
        deadline = time.monotonic() + timeout
        while self._thread.is_alive() and time.monotonic() < deadline:
            t = self._transport
            if t is not None:
                try:
                    with self._write_lock:
                        t.write(b"\r\x03")
                except TransportError:
                    pass
            self._thread.join(0.5)
        if self._thread.is_alive():
            # The board never acknowledged Ctrl-C: drop the link so the reader thread
            # fails out and releases the device instead of holding it forever.
            self.device.close_now()
            self._thread.join(2.0)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until the agent stops (e.g. Ctrl-C at the CLI). True if it stopped."""
        return self._done.wait(timeout)

    def __enter__(self) -> "AgentSession":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    # -------------------------------------------------------------- input

    def subscribe(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def _on_output(self, text: str, stream: str) -> None:
        if stream != "stdout":
            return  # tracebacks end up in self.result.stderr
        self._line += text
        while "\n" in self._line:
            line, self._line = self._line.split("\n", 1)
            self.feed_line(line.rstrip("\r"))

    def feed_line(self, line: str) -> None:
        """Handle one line of agent output (public so it can be tested without a board)."""
        if not line.startswith(PREFIX):
            if line.strip():
                self.logs.append(line)
            return
        try:
            msg = json.loads(line[len(PREFIX) :])
        except ValueError:
            self.logs.append(line)
            return
        t = msg.get("t")
        decoded = None
        if t == "ack":
            with self._pending_lock:
                slot = self._pending.pop(msg.get("id"), None)
            if slot is not None:
                slot[1].update(msg)
                slot[0].set()
            else:  # e.g. a line the agent could not parse, so it has no id to answer
                self.logs.append(f"unmatched ack: {json.dumps(msg)}")
        elif t == "log":
            self.logs.append(str(msg.get("msg")))
        else:
            decoded = decode.decode(msg, self.pins, self.chip)
            self.raw[t] = msg
            if decoded is not None:
                self.state[t] = decoded
            if t == "hello":
                self._ready.set()
        for listener in list(self._listeners):
            listener(msg, decoded)

    # ------------------------------------------------------------ commands

    def command(self, c: str, timeout: float = 5.0, **args: Any) -> Any:
        """Send a command and return its ``res``; raises :class:`AgentError` on failure."""
        t = self._transport
        if t is None or not self._ready.is_set() or not self.running:
            raise AgentError("Agent is not running")
        rid = next(self._ids)
        event, box = threading.Event(), {}
        with self._pending_lock:
            self._pending[rid] = (event, box)
        line = json.dumps({"id": rid, "c": c, **args}, separators=(",", ":")) + "\n"
        if len(line) > MAX_COMMAND_BYTES:
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise AgentError(f"command {c!r} is {len(line)} bytes; the board only receives "
                             f"<= {MAX_COMMAND_BYTES} reliably")
        with self._write_lock:
            t.write(line.encode("utf-8"))
        if not event.wait(timeout):
            with self._pending_lock:
                self._pending.pop(rid, None)
            raise AgentError(f"No answer to {c!r} within {timeout:.1f}s")
        if not box.get("ok"):
            raise AgentError(box.get("err", "command failed"))
        return box.get("res")

    def set(self, spec: str, value: int | str) -> dict[str, Any]:
        """Write a radio register or field by name, e.g. ``set("RF_CH", 58)``."""
        cmd = decode.write_command(spec, value)
        return self.command(cmd.pop("c"), **cmd)
