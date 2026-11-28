# 🎮 vplay: Cross-Platform 2.4GHz Wireless Retro Gamepad RF Sniffer & Emulation Engine

> **A unified, platform-agnostic RF reverse-engineering platform for Windows, Linux, macOS, and Android/Termux.**  
> Intercept, decode, and emulate proprietary 2.4GHz wireless retro game stick controllers (`2.4-NEW-XB-1` ASIC) using an **ESP32 DevKit v1** and an **nRF24L01+ PA+LNA (Si24R1)** transceiver connected over USB.

---

## ⚡ Overview & Architecture

Modern retro game sticks (Game Stick 4K, Game Stick Lite, etc.) communicate over proprietary, un-encrypted 2.4GHz GFSK wireless airlinks using SOP-16 ASICs (BK2461 / XN297 / LT8920 equivalents). **vplay** provides a clean, modular Python package (`vplay`) and Web Control Center that runs seamlessly across desktop OSes and Android/Termux:

* **Cross-Platform Host Engine (`vplay`):**
  * **Windows / Linux / macOS:** Uses the `serial` transport (`pyserial`), auto-detecting the Silicon Labs CP2102 bridge (`10c4:ea60`) by USB VID:PID.
  * **Android / Termux:** Uses the `usb` transport (`Cp210xUsbTransport`), speaking the raw CP210x vendor protocol over PyUSB/libusb without requiring root or kernel `/dev/ttyUSB*` drivers.
* **Embedded Transceiver Controller:** ESP32-D0WD-V3 (Dual-Core 240 MHz) running MicroPython v1.22.2 Raw REPL.
* **RF Airlink Radio:** nRF24L01+ / Si24R1 transceiver with Power Amplifier (PA) + Low-Noise Amplifier (LNA) antenna.
* **Interactive Web UI & CLI:** Real-time Web Control Center (`http://127.0.0.1:8080`) and unified `vplay` CLI with 20 built-in hardware & RF presets, live MicroPython code injection, and interactive REPL.

---

## 🔌 Hardware Wiring & HSPI Pin Map

The transceiver connects to the ESP32 via the high-speed **HSPI bus** (configurable in [`vplay.example.toml`](./vplay.example.toml)):

| Transceiver Pin | ESP32 GPIO Pin | Function | Notes |
| :--- | :--- | :--- | :--- |
| **VCC** | **3V3** | 3.3V Power Rail | Recommended: Add 10µF capacitor across VCC/GND |
| **GND** | **GND** | Ground Plane | Common ground |
| **SCK** | **GPIO 14** | HSPI Clock | 4.0 MHz SPI clock |
| **MOSI** | **GPIO 13** | HSPI Master-Out | Data out to transceiver |
| **MISO** | **GPIO 12** | HSPI Master-In | Data in from transceiver. ⚠️ Strapping pin MTDI: if high at reset it selects a 1.8 V flash supply (VDD_SDIO) and a 3.3 V-flash DevKit will not boot; the internal pull-down keeps it 0 while the radio's MISO is idle (ESP32 datasheet v5.3 §3.2) |
| **CSN** | **GPIO 15** | HSPI Chip Select | Active LOW SPI select. Strapping pin MTDO (UART0 boot log, SDIO timing; default pull-up = 1) |
| **CE** | **GPIO 16 (RX2)** | Chip Enable | RX/TX active strobe |
| **Onboard LED** | **GPIO 2** | Status LED | Blue LED heartbeat |

---

## 🛠️ Repository Structure

```text
vplay/
├── pyproject.toml              # Package metadata & `vplay` console entry point
├── vplay.example.toml          # Optional configuration template (pins, port, web)
├── ESP32_GENERIC-v1.22.2.bin   # Verified MicroPython generic firmware binary
├── JOURNAL.md                  # Reverse-engineering laboratory log
├── README.md                   # Project documentation
├── vplay/                      # Cross-platform Python package
│   ├── hostinfo.py             # OS detection (Windows/Linux/macOS/Android) & UTF-8 console setup
│   ├── config.py               # Single source of truth for pins, device & web config
│   ├── transport/              # Pluggable byte-link backends
│   │   ├── base.py             # Abstract Transport interface
│   │   ├── serial_port.py      # Desktop COM/tty backend (pyserial + Windows PnP diagnostics)
│   │   └── cp210x_usb.py       # Android/Termux raw CP210x USB backend (PyUSB/libusb)
│   ├── repl.py                 # MicroPython Raw-REPL protocol (streaming, raw-paste, timeouts)
│   ├── device.py               # Thread-safe, auto-reconnecting device session
│   ├── flasher.py              # Cross-platform esptool firmware flasher
│   ├── terminal.py             # Cross-platform interactive REPL terminal
│   ├── payloads/               # 20 standalone MicroPython device payloads (.py)
│   ├── agent/                  # Resident telemetry agent: host session + device/vplay_agent.py
│   ├── decode.py               # nRF24/Si24R1 register map, GPIO/IO_MUX & board decoders
│   ├── survey.py               # Controlled RF carrier survey (baseline vs device) & analysis
│   ├── web/                    # Local Web Control Center (http://127.0.0.1:8080)
│   └── cli.py                  # Unified `vplay` CLI entry point
├── scripts/                    # Portable CLI/script wrappers + server.sh & server.ps1
├── datasheets/                 # CP2102, ESP32, nRF24L01+ datasheets & signed Windows driver
└── tests/                      # Automated pytest test suite
```

---

## 🚀 Quick Start Guide

### Option A: Windows (PowerShell)

1. **Install the CP2102 Windows VCP Driver (one-time if needed):**  
   If Device Manager shows `CP2102 USB to UART Bridge Controller` with a warning icon (Error Code 28), run once in an **Administrator PowerShell**:
   ```powershell
   pnputil /add-driver ".\datasheets\cp210x_windows_driver\silabser.inf" /install
   ```
   *(Or open `datasheets\cp210x_windows_driver` in File Explorer, right-click `silabser.inf`, and select **Install**).*

2. **Create a virtual environment & install `vplay`:**
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\pip install -e ".[dev]"
   ```

3. **Verify hardware connection & run presets:**
   ```powershell
   .\.venv\Scripts\vplay doctor
   .\.venv\Scripts\vplay run blink
   .\.venv\Scripts\vplay run spi_scan
   ```

4. **Launch the Web Control Center (`http://localhost:8080`):**
   ```powershell
   .\.venv\Scripts\vplay web
   # Or manage in the background via PowerShell:
   .\scripts\server.ps1 start
   .\scripts\server.ps1 status
   .\scripts\server.ps1 stop
   ```

5. **Live RF view (`http://localhost:8080/rf`):** press **Start** and the board sweeps all 126
   channels (~14 sweeps/s). The page says whether the lab gamepad is **TRANSMITTING**, **WEAK SIGNAL**
   or **QUIET**, using the bands measured on 2026-11-28 (A = ch 11-14, B = ch 36-38; C = ch 56-58 is
   shown but ignored because local Wi-Fi uses it). Press **Calibrate** with the batteries out
   (~11 s) so the answer is tested against your room instead of matched to a pattern; the tag under
   the headline says which. Every run records raw frames to `captures/rfmon-*.jsonl`.
   **Advanced view** (`/rf/advanced`) has the waterfall, per-channel rates against a baseline, and
   dwell mode for hop timing. While a scan runs, the control center's preset/exec endpoints answer
   409 so nothing else drives the radio.

---

### Option B: Android (Termux over USB OTG)

1. **Install prerequisites in Termux:**
   ```bash
   pkg update && pkg install -y git python libusb termux-api jq
   pip install -e .
   ```

2. **Connect ESP32 via USB OTG & grant permission:**
   ```bash
   termux-usb -l
   termux-usb -r /dev/bus/usb/001/002
   ```

3. **Launch the Web Control Center or REPL:**
   ```bash
   ./scripts/server.sh start
   ./scripts/server.sh status
   ./scripts/run_repl.sh
   ```

---

## 🧰 Unified `vplay` CLI Commands

| Command | Description |
| :--- | :--- |
| `vplay doctor` | Check host OS, Windows PnP driver state, serial ports, and live ESP32 REPL link |
| `vplay presets` | List all 20 built-in MicroPython hardware & RF analysis presets |
| `vplay run <preset>` | Execute a preset on the ESP32 (`blink`, `specs`, `spi_scan`, `rf_sweep`, `promiscuous`, `isolator`, `button_mapper`, `live_exercise`, ...) |
| `vplay exec "<code>"` | Execute an inline MicroPython snippet or `-f script.py` on the ESP32 |
| `vplay repl` | Open an interactive MicroPython REPL terminal |
| `vplay flash` | Flash `ESP32_GENERIC-v1.22.2.bin` onto the ESP32 |
| `vplay web` | Start the Web Control Center on `http://127.0.0.1:8080` and the live RF view on `/rf` |
| `vplay agent watch` | Upload & run the resident telemetry agent; stream decoded radio, GPIO and board state (`--json` for JSON lines) |
| `vplay agent snapshot` | Print every nRF24 register with decoded fields, pipes, pin roles and wiring warnings |
| `vplay agent set <FIELD> <VALUE>` | Write a radio register/field by name with read-back, e.g. `RF_CH 58`, `SETUP_AW "3 bytes"`, `CONFIG.PWR_UP on` |
| `vplay agent schema` | Print the register & command schema (JSON) the UI is built from |
| `vplay survey run` | Controlled RF survey: alternates baseline (all controllers off) / idle / button-held over several rounds, saves raw counts to `captures/`, and attributes a channel only if it beats the baseline in every round and passes a Bonferroni-corrected test |
| `vplay survey analyze <file>` | Re-analyze a saved survey session |
| `vplay survey quick` | One carrier-detect sweep of channels 0-125 (no baseline, so it does not identify the source) |
| `vplay survey dwell --channels 14 [37 58]` | Time-stamped carrier detections on one or a few channels: burst count, burst length and gaps between bursts (about 324 us per sample on the lab board) |

---

## 🔬 Reverse-Engineering Findings & Breakthroughs

1. **Transceiver Registers Read Over SPI:**
   * `CONFIG = 0x08`, `EN_AA = 0x3F`, `STATUS = 0x0E`, `TX_ADDR = E7:E7:E7:E7:E7` match the reset values in both the nRF24L01+ and Si24R1 datasheets.
   * `RF_SETUP` reads `0x0F` (2 Mbps, +7 dBm on the Si24R1), but **both datasheets give a reset value of `0x0E`** (2 Mbps; +4 dBm on the Si24R1). A power-cycle test confirmed `0x0F` is this module's own power-on value: `RF_SETUP = 0x0E` and `RF_CH = 42` were written, the board was unplugged, and it came back with `RF_CH = 0x02`, proving the radio lost power, but `RF_SETUP = 0x0F`. So this module does not follow the Si24R1 datasheet here (possibly a clone or another silicon revision). `vplay agent snapshot` marks it `*` because it differs from the datasheet.
2. **Carrier sweeps (not yet attributed to the gamepad):**
   * Single RPD sweeps reported activity on **Channel 38 (2.438 GHz)**, **48 (2.448 GHz)** and **58 (2.458 GHz)**, with the busy channel changing between runs and sometimes no activity at all. "The gamepad hops (FHSS)" was an explanation, not a measurement. There was no gamepad-off baseline and no saved data, and these frequencies lie inside common Wi-Fi channels (6–11), so the activity may be unrelated to the controller.
3. **Raw frame capture (not yet attributed to the gamepad):**
   * With a 3-byte address width (`SETUP_AW = 0x01`), address `0x55 0x55 0x55`, CRC disabled (`EN_CRC = 0`) and 32-byte payloads, the radio returned **138 raw frames** on Channel 58. In this mode any 2.4 GHz energy can produce "frames". With no gamepad-off comparison and no saved capture, it is not established that any of them came from the controller.
   * Note: the Si24R1 datasheet (Rev 1.2, `TX_ADDR`) warns that an address whose highest byte is `0xFF`, `0x00`, `0xA5`, `0x5A`, `0xAA` or `0x55` "may lead to receiving failure". This sniffing trick relies on exactly such an address, so expect it to be lossy.

4. **Controlled survey: the unpaired controller transmits (2026-11-28):**
   * `vplay survey`, 3 interleaved rounds, one controller about 30 cm away, game stick off. With batteries in (idle, button held, or tapped) carrier activity appeared in three bands, about **channels 7-16, 32-41 and 53-56**. It was absent in all three battery-out baselines and present in all three powered rounds.
   * The activity around channels 54-69 (including Session 8's "channel 58") appears in every baseline, so it is ambient (most likely Wi-Fi), not the controller.
   * Follow-up at a measured 30 cm with lighter Wi-Fi load narrowed this to **channels 11-14, 36-38 and 56-58**. At a measured 2 m nothing was detectable, and the 250K receive setting never detected anything, even when 2M did.
   * Timing (`vplay survey dwell`, 3 rounds): the controller **hops 14 -> 37 -> 58 -> 14 every ~13-15 ms** (about 4-6 ms per step, transmissions under ~1 ms) and **goes quiet ~50 s after power-on**. The ~102 ms bursts on channel 58 with batteries out match the Wi-Fi beacon interval.
   * Not yet known: whether each group is one transmit frequency (wider at close range) (a strong nearby signal can trigger neighboring channels), and its data rate, address and packet format. Details and raw data: JOURNAL.md Session 10 item 13 and `captures/survey-20261128-together.json`.

Register and pin facts used by `vplay agent` / `vplay/decode.py` are cross-checked against the sources listed in [datasheets/README.md](./datasheets/README.md#-references-used-by-the-decoder) and against the lab board itself.

---

## 📜 License

MIT License. Created for open-source hardware hacking, radio frequency protocol reverse engineering, and embedded systems education.
