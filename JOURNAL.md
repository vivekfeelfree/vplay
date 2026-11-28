# 📓 Hardware Engineering Journal & Reverse-Engineering Log

**Project Workspace:** `/data/data/com.termux/files/home/trials/vplay`  
**Host Hardware:** Google Pixel 8 Pro (Termux Android Linux Engine)  
**Target Hardware:** ESP32 DevKit v1 + SI24R1/nRF24L01+ PA+LNA Transceiver + 2.4GHz Game Stick  
**Specs Storage:** `/storage/emulated/0/vwake/tech/specs/`  
**Log Path:** [JOURNAL.md](file:///data/data/com.termux/files/home/trials/vplay/JOURNAL.md)  

---

## 📌 Milestones Roadmap
- [x] **Milestone 0: Hardware Procurement & Datasheets Archiving**
- [x] **Milestone 1: ESP32 Power-On & Factory AP Routing Diagnosis**
- [x] **Milestone 2: USB OTG Data Link & MicroPython Deployment**
- [x] **Milestone 3: 7-Pin SPI Bus Diagnostics & SI24R1 Register Verification**
- [ ] **Milestone 4: 2.4GHz RF Airlink Sniffing & Bitmask Mapping**
- [ ] **Milestone 5: Synthesis, Emulation & Web UI Integration**

---

## 🔬 Experiment Log

### 2026-10-04 | Session 1: ESP32 Factory AP Analysis & Android Routing Findings
* **Actions & Observations:**
  1. Connected ESP32 Dev Board to Pixel 8 Pro via OTG port.
  2. Detected active Wi-Fi AP: `ESP_BA074D`.
  3. **Android Network Routing Conflict:** Connecting phone Wi-Fi to offline `ESP_BA074D` causes Android OS to route all outbound HTTPS traffic through the local ESP32 AP, severing WAN/Internet chat connection.
  4. **Factory AP Service Analysis:** Factory un-flashed ESP32 firmware listens for UDP SmartConfig packets (MAC `BA:07:4D`), not HTTP web pages on port 80.
* **Engineering Decision:**
  * Transitioning to **USB Serial OTG Data Link (Milestone 2)** using a USB Data Sync Cable.
  * This preserves 100% WAN internet connectivity on the Pixel 8 Pro for real-time AI assistant collaboration while granting direct low-level serial access to the ESP32 chip via Termux.

### 2026-10-04 | Session 2: Termux Flashing Toolchain Setup & PySerial Android Patch
* **Actions & Observations:**
  1. **Toolchain Installation:** Successfully installed `esptool v5.4.0`, `pyserial v3.5`, `pyusb v1.3.1`, `bitstring`, `PyYAML`, `intelhex`, `rich`, `click`, and `esp-pylib` in Python 3.13 on Termux.
  2. **PySerial Android Bug Discovery & Fix:**
     - *Issue:* Running `esptool` threw `ImportError: Sorry: no implementation for your platform ('posix') available` because `sys.platform` in Termux Python 3.13 returns `'android'` instead of `'linux'`.
     - *Fix:* Patched `/data/data/com.termux/files/usr/lib/python3.13/site-packages/serial/tools/list_ports_posix.py` line 29 to accept `plat[:7] == 'android'`.
     - *Verification:* Verified `esptool v5.4.0` now loads and executes cleanly natively inside Termux (`esptool v5.4.0`).
  3. **USB OTG Host Interface Inspection:**
     - Queried sysfs (`/sys/bus/usb/devices/`) and Termux USB API (`termux-usb -l`).
     - Found Android OS is currently powering the ESP32 via USB-C port, but OTG Host Data mode requires device node permission / OTG notification confirmation on Pixel 8 Pro.

### 2026-10-04 | Session 3: USB OTG Link Enumeration, Flashing & MicroPython Execution
* **Hardware & Chip Discovery:**
  - **USB Bridge IC:** Silicon Labs CP2102 (`0x10c4:0xea60`, Serial: `0001`).
  - **SoC Model:** ESP32-D0WD-V3 (Revision 3, Dual-Core 240MHz).
  - **Factory MAC:** `68:09:47:ba:07:4c`.
  - **SPI Flash IC:** Winbond `W25Q32JV` (Flash ID `0x16405e` = 4MB SPI Flash).
* **Actions & Results:**
  1. **USB Data Sync Cable Verification:** Swapped to a 4-wire USB data cable; Android immediately enumerated node `/dev/bus/usb/001/002`.
  2. **CP2102 PyUSB Driver Engine:** Created [scripts/debug_flasher.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/debug_flasher.py) bridging PyUSB with `esptool` over Termux file descriptors.
  3. **High-Speed MicroPython Deployment:** Programmed `ESP32_GENERIC-v1.22.2.bin` (1.65 MB) at offset `0x1000` at 460,800 baud in 29.3 seconds. Verified 100% bit-for-bit SHA256 checksum match.
  4. **MicroPython REPL & GPIO Execution:** Executed [scripts/blink_blue_led.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/blink_blue_led.py) using Raw REPL protocol (`\x01`). Onboard Blue LED (`GPIO 2`) successfully blinked 5 times in sync with Python execution.

### 2026-10-04 | Session 4: Web Dashboard Deployment & USB Mutex Resource Management
* **Actions & Observations:**
  1. **Web Dashboard Server:** Created [scripts/web_server.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/web_server.py) providing a modern HSL glassmorphism dark-mode UI accessible at `http://localhost:8080`.
  2. **USB Exclusive Claim (Resource Busy) Analysis:**
     - Attempting to execute terminal CLI (`repl_cli.py`) while `web_server.py` is active in the background resulted in USB `[Errno 16] Resource busy`.
     - *Root Cause:* USB serial controllers (CP2102) permit only a single active PyUSB claim interface session. `web_server.py` retains the connection to serve real-time HTTP requests.
  3. **CLI Terminal Error Handling:**
     - Updated [scripts/repl_cli.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/repl_cli.py) to detect USB lock states gracefully and provide clear instructions to the user.

### 2026-10-04 | Session 5: MicroPython Blue LED Verification & SPI Bus Diagnostics
* **Actions & Observations:**
  1. **Empirical Physical Confirmation:** User verified blue LED (`GPIO 2`) blinking physically on the ESP32 board driven by MicroPython Raw REPL.
  2. **Web Server USB Buffer Flood Fix:**
     - *Issue:* Clicking web buttons on `http://localhost:8080` was not blinking the LED because `run_micropython_script()` toggled RTS/DTR hardware reset lines, causing ROM bootloader output (`try 0x400805cc...`) to flood the RX buffer.
     - *Fix:* Removed hardware RTS/DTR reset toggle and added RX buffer flushing in [scripts/web_server.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/web_server.py).
     - *Verification:* Tested API response: returned `{"success": true, "output": "SUCCESS: Onboard Blue LED (GPIO2) blinked 5 times!"}`.
  3. **Granular Control Engine & Live MicroPython Code Injector:**
     - Created [scripts/nrf24_engine.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/nrf24_engine.py) providing raw register manipulation (`write_reg`, `read_reg`, `write_buf`, `read_buf`, `set_rf_config`, `enable_promiscuous_sniffer`).
     - Upgraded [scripts/web_server.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/web_server.py) with a **Live MicroPython Code Injector UI** and `/api/custom_eval` endpoint, granting 100% dynamic REPL code execution access to the ESP32 over USB OTG.
  4. **SPI Diagnostic Engine Deployment:** Created [scripts/spi_scanner.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/spi_scanner.py) mapping SPI pins: `SCK=GPIO 18`, `MOSI=GPIO 23`, `MISO=GPIO 19`, `CSN=GPIO 5`, `CE=GPIO 4`.
  5. **Initial Register Scan:** Tested SPI bus over USB OTG. SPI read currently returns `0x00` across all registers, indicating module requires physical jumper wiring connection.

### 2026-10-04 | Session 6: Auto-Detection Engine & Fine Granular Presets Suite
* **Actions & Observations:**
  1. **Dynamic USB Auto-Detection Engine:** Implemented `auto_detect_usb_device()` dynamically querying USB host interfaces without relying on fixed node paths (`/dev/bus/usb/001/002`).
  2. **10 Granular Presets Suite:** Added one-click interactive preset suite covering GPIO, CPU clock scaling (160MHz/240MHz), raw thermal sensors (`134°F`), VFS storage stats, SPI dumps, RF carrier sweeping, promiscuous packet sniffing, and RAM garbage collection.
  3. **Continuous Diagnostics Collector:** Added `/api/diagnostics` endpoint returning JSON system health data.
  4. **Executable Code Inspector UI:** Upgraded [scripts/web_server.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/web_server.py) to render the exact Python code for each preset inside an interactive text box on `http://localhost:8080`, automatically populating the Custom Code Injector.
  5. **Sensors Telemetry Formatting Update:** Refactored `sensors` preset to format raw thermal junction output (`134 °F / 56.7 °C`) and added ADC voltage telemetry on GPIO34.
  6. **Automated SPI Pin Discovery Engine:** Created [scripts/auto_discover_pins.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/auto_discover_pins.py) and added `auto_discover` preset on `http://localhost:8080`, dynamically testing candidate GPIO pin combinations (VSPI, HSPI, Alt pinsets) to auto-detect the wired NRF24 transceiver.
  7. **Universal ESP32 GPIO Pin Inspector & Electrical Prober:** Created [scripts/probe_all_gpios.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/probe_all_gpios.py) and added `probe_gpios` preset on `http://localhost:8080`, dynamically auditing all 34 physical GPIO pins (Capabilities: IN/OUT, ADC, Touch, DAC; Live Logic States: HIGH/LOW; Live ADC Voltages: 0.00V-3.30V).

### 2026-10-04 | Session 7: Milestone 3 Complete — HSPI Transceiver Register Verification
* **Actions & Empirical Findings:**
  1. **Physical Wiring & Auto-Discovery Confirmation:** User connected the 7 Dupont jumper wires using HSPI pin mapping (`SCK=GPIO 14`, `MOSI=GPIO 13`, `MISO=GPIO 12`, `CSN=GPIO 15`, `CE=GPIO 4`).
  2. **Automated Register Verification:** Ran `auto_discover` and `spi_scan` over USB OTG. The NRF24 / Si24R1 chip responded with 100% textbook reset values:
     - `CONFIG (0x00)`: `0x08` (EN_CRC active)
     - `EN_AA (0x01)`: `0x3F` (Auto-ACK enabled)
     - `RF_SETUP (0x06)`: `0x0F` (Si24R1 High Power +7dBm, 2Mbps mode)
     - `STATUS (0x07)`: `0x0E` (RX_EMPTY, clear interrupts)
     - `TX_ADDR (0x10)`: `0xE7 0xE7 0xE7 0xE7 0xE7` (5-byte address)
     - ⚠️ *Correction (2026-11-28, Session 10):* `RF_SETUP = 0x0F` is **not** the reset value. Both the nRF24L01+ and the Si24R1 (Rev 1.2) datasheets give `0x0E`. The other four values above do match. A power-cycle test in Session 10 showed `0x0F` really is this module's power-on value, so the reading above was right for this hardware. Only "textbook" is wrong: the module deviates from its datasheet.
  3. **Milestone Status:** **Milestone 3 100% COMPLETE & VERIFIED.** Transitioning to **Milestone 4: 2.4GHz RF Airlink Sniffing & Bitmask Mapping**.
  4. **Web Server USB Timeout & Script Interrupt Fix:**
     - *Issue:* Running `sniffer_live` previously locked the ESP32 in an 8-second blocking loop while `web_server.py` timed out after 4 seconds, causing serial buffer desynchronization.
     - *Fix:* Added `\x03\x03\x03\x02` (Ctrl+C break) in `run_micropython_script()` and tuned `sniffer_live` duration to 2.5s within a 5.0s HTTP read window.
     - *Verification:* Verified blue LED blink (`GPIO 2`) executes cleanly immediately after running sniffer operations.
  5. **Server Manager CLI Script (`server.sh`):**
     - Created [scripts/server.sh](file:///data/data/com.termux/files/home/trials/vplay/scripts/server.sh) providing simple CLI commands: `./scripts/server.sh start`, `./scripts/server.sh stop`, `./scripts/server.sh restart`, `./scripts/server.sh status`.
### 2026-10-04 | Session 8: Step 2 Promiscuous Sniffing Root Cause Analysis & Airlink Packet Interception Breakthrough
* **User Problem Analysis:**
  - User reported: *"everytime the channel appears to be changing.. sometimes no channel activities detected.. either cases step 2 never intercepts any data.."*
* **Root Cause Diagnostics:**
  1. **Spectrum Sweeper Behavior (Step 1):** Gamepad controllers use Frequency Hopping Spread Spectrum (FHSS) and transmit short (~1ms) burst pulses only when buttons/joysticks are active. Single sweeps catch energy on whichever channel the FHSS sequence lands at that millisecond (e.g. Ch 38, Ch 48, Ch 58), making it appear as if the channel is changing.
     - ⚠️ *Correction (2026-11-28):* This FHSS explanation was a hypothesis, not a measurement. There was no gamepad-off baseline, no repeated sweeps were saved, and 2.438-2.458 GHz lies inside common Wi-Fi channels (6-11). The changing or absent activity is equally consistent with Wi-Fi/Bluetooth traffic. Channels 38/48/58 are **not** established as the controller's.
  2. **Step 2 Promiscuous Failure Root Cause:** 
     - Previous `promiscuous` preset written to NRF24 contained `w_reg(0x03, 0x00)` (setting Address Width `SETUP_AW = 0x00`). `0x00` is **illegal/reserved** in the NRF24L01/Si24R1 register spec (`0x01` = 3-byte, `0x02` = 4-byte, `0x03` = 5-byte). Setting `SETUP_AW = 0x00` put the receiver hardware into an invalid state, rejecting all incoming preambles.
     - Previous `sniffer_live` preset searched for fixed MAC address `0xE7 0xE7 0xE7 0xE7 0xE7` with CRC enabled. Because the gamepad transmits to its own MAC address, the NRF24 hardware dropped all incoming controller frames.
     - ⚠️ *Correction (2026-11-28):* "the gamepad transmits to its own MAC address" is also an assumption. The controller's address, data rate and CRC settings are unknown.
* **Engineering Fixes & Verification:**
  1. **Fixed Promiscuous Receiver Framing:** Updated [scripts/promiscuous_sniffer.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/promiscuous_sniffer.py) and [scripts/web_server.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/web_server.py):
     - `w_reg(0x03, 0x01)`: 3-byte address width (valid NRF24 spec)
     - `w_buf(0x0A, b'\x55\x55\x55')`: 3-byte preamble wildcard match (`0x55 0x55 0x55`)
     - `w_reg(0x00, 0x03)`: `EN_CRC = 0` (hardware CRC disabled for raw frame capture)
     - `w_reg(0x11, 32)`: 32-byte static payload buffer
  2. **Empirical Airlink Capture Breakthrough:**
     - Ran updated `rf_sweep` preset over USB OTG.
     - **Result:** Intercepted **138 raw 2.4GHz gamepad wireless frames over the air** on **Channel 58 (2.458 GHz)**!
     - *Captured Frame Hex Samples:* `[55 55 D5 7D 55 57 55 DD 57 55 6E 6D 95 55 55 57]`, `[5D 5D 31 53 55 54 D5 55 65 55 75 29 69 25 4B 54]`.
     - ⚠️ *Correction (2026-11-28):* With CRC off and a `55 55 55` address, the radio turns any 2.4 GHz energy into "frames", and the samples are dominated by `55`/`D5`/`57` patterns. No gamepad-off comparison was made and no capture was saved, so none of the 138 frames is attributed to the controller.
  3. **Live Button Mapper Created:** Created [scripts/live_button_mapper.py](file:///data/data/com.termux/files/home/trials/vplay/scripts/live_button_mapper.py) to isolate exact button bitmasks during user live exercise.

### 2026-10-10 | Session 9: GitHub Repository Creation & Open-Source Publication
* **Actions & Results:**
  1. **Git Initialization & Structure:** Configured [.gitignore](file:///data/data/com.termux/files/home/trials/vplay/.gitignore) and created a comprehensive, production-grade [README.md](file:///data/data/com.termux/files/home/trials/vplay/README.md) detailing architecture, verified pinouts, web dashboard, and sniffing scripts.
  2. **Repository Creation:** Created new public GitHub repository using GitHub CLI (`gh repo create vplay --public`).
  3. **Codebase Pushed:** Committed all 32 files (firmware, laboratory logs, datasheets, Python & MicroPython toolchain) and pushed to branch `main`.
  4. **Live GitHub URL:** [https://github.com/vivekfeelfree/vplay](https://github.com/vivekfeelfree/vplay)

### 2026-11-28 | Session 10: Telemetry Agent, Serial-Link Corruption Fix & Datasheet Cross-Check
* **Setup:** Windows 11 host, CP2102 on `COM5`, MicroPython v1.22.2. Board UID `680947ba074c` matches the factory MAC from Session 3, so this is the same board.
* **Actions & Results:**
  1. **Resident telemetry agent:** Added `vplay agent` (on-board `vplay_agent.py` plus host session and decoder in `vplay/decode.py`). It streams raw nRF24 registers, GPIO/IO_MUX/RTC_IO words and board stats, and accepts register/GPIO commands with read-back.
  2. **Serial corruption root cause (Windows):** Commands to the running agent were lost, and the board crashed with `UnicodeError`. Cause: `SerialTransport.read()` set `ser.timeout` on every call, and on Windows pyserial applies that by reprogramming the UART (`SetCommTimeouts` + `SetCommState`) about 20 times/s, corrupting concurrent traffic.
     - *A/B evidence:* with the old read and the new agent, 1 of 30 commands was lost, one host line arrived as `\x00Y {...` instead of `@V {...`, and the board answered `syntax error in JSON`. With the fix, 0 of 300 were lost while telemetry streamed at full rate.
  3. **Hardware verification (12/12 checks):** The agent's register dump equals an independent SPI read. RF_CH/SETUP_AW/TX_ADDR writes read back correctly. Multi-byte addresses go out LSByte first. Modes decode power-down -> standby-I -> RX. Pull-up/down and LED decoding were correct on 12 free pins. All touched registers were restored.
  4. **RTC_IO pulls:** On ESP32, RTC-capable pins take pull-ups/downs from RTC_IO pad registers, not IO_MUX (ESP-IDF `gpio.c`/`soc_caps.h`). Mapped on this board by toggling each pull and diffing RTC_IO (`DR_REG_RTCIO_BASE = 0x3FF48400`):
     - GPIO25 `+0x84`, GPIO26 `+0x88`, GPIO33 `+0x8C`, GPIO4 `+0x94`, GPIO0 `+0x98`, GPIO2 `+0x9C`, GPIO27 `+0xB0`: pull-up bit 27, pull-down bit 28.
     - GPIO32 `+0x8C`: pull-up bit 22, pull-down bit 23.
     - GPIO12-15 (radio wired, not toggled) inferred from the same `TOUCH_PADn = 0x94 + 4n` layout.
  5. **Si24R1 datasheet (Rev 1.2) cross-check:** Confirmed the 3-bit PA table (`7:+7, 6:+4, 5:+3, 4:+1, 3:0, 2:-4, 1:-6, 0:-12 dBm`). Found that:
     - Register 0x09 is "RSSI" with a -60 dBm threshold (nRF24L01+ RPD: -64 dBm).
     - `PLL_LOCK` is reserved.
     - `RF_SETUP` resets to `0x0E`, which corrects Session 7.
     - The datasheet warns that addresses whose top byte is `0x00/0xFF/0x55/0xAA/0xA5/0x5A` "may lead to receiving failure", which applies to the `55 55 55` sniffing trick.
  6. **Strapping pins (ESP32 datasheet v5.3 §3):** MISO on GPIO12 is MTDI. High at reset selects a 1.8 V VDD_SDIO, which a 3.3 V-flash DevKit cannot boot from. CSN on GPIO15 is MTDO (boot log/SDIO timing). Both are now flagged by the agent.
  7. **RF_SETUP power-on value (resolved):** The first idea was that `0x0F` was left over from a preset. A cold read after unplugging showed `0x0F` again, with uptime 35 s, a stock `boot.py` and no `main.py`. That did not prove the radio lost power, so a marker test followed: write `RF_SETUP = 0x0E` and `RF_CH = 42` (`0x2A`), unplug for about 5 s, replug. The result was `RF_CH = 0x02` (radio did lose power) and `RF_SETUP = 0x0F`. **This module powers up at `0x0F` (2 Mbps, +7 dBm), not the datasheet's `0x0E`.** It may be a clone or a different silicon revision.
  8. **Chip markings (read by eye, faint, may contain misreads):**
     - Radio module: transceiver `SI24R1 W37AIJ`; PA/LNA `AT2401C G80183A`; crystal `16.000`; `V-2`.
     - ESP32 module shield: `ESP-32 WIFI`, FC and CE marks, `WIFI+BT SoC Inside ISM2.4G 802.11/b/g/n`. The SoC was identified as ESP32-D0WD-V3 in Session 3.
     - USB bridge: `SILABS CP2102 FPC08X 2433+`.
     - So the transceiver is marked Si24R1, yet it powers up with `RF_SETUP = 0x0F` against the datasheet's `0x0E` (item 7). The marking cannot tell a silicon revision difference from a relabeled/clone part. Code lines are recorded as printed, not decoded.
  9. **Carrier-detect read method (measured):** The Si24R1 datasheet says register 0x09 updates only on a valid packet or when the chip leaves RX for standby (CE low). On this module, 40 sweeps of channels 0-125 gave:
     - Reading with CE held high (the method `rf_sweep`, `live_exercise` and `nrf24_driver` use): **0 detections**.
     - Reading right after CE low: **21 detections**, all on channels 57-66.
     - So Session 8's sweep data came from a read method that barely works on this chip. `rf_sweep` and `live_exercise` also only check even channels 0-80.
     - A later 100-pass sweep with the latch method again showed only channels 57-66 (3-9 hits each). That is a contiguous ~10 MHz block, typical of a Wi-Fi channel. It was recorded with a controller powered on but not paired (game stick off), and without a baseline, so it is unattributed.
  10. **Controlled survey tool:** Added `vplay survey` (`rf_survey` preset + `vplay/survey.py`).
     - It alternates A (all controllers' batteries out), B (one controller on, idle) and C (one button held) over several rounds, and saves every run's raw counts with timestamps.
     - A channel is attributed only if it beats A in every round and passes a one-sided two-proportion z-test with a Bonferroni correction over 126 channels.
  11. **Sniffer setup blinds the carrier detector (measured):** Same sweep code, two setups, interleaved over 2 rounds of 25 passes:
     - CRC on, 5-byte `E7` address: 9 and 10 detections, RX FIFO empty.
     - The driver's sniffer setup (CRC off, 3-byte `55 55 55`): 0 and 0 detections, RX FIFO full.
     - The mechanism is not determined: per the datasheet, RSSI also updates on every "valid" packet, and with CRC off noise qualifies; or the full FIFO may matter.
     - Sweeps (`rf_survey`, `rf_sweep`, `live_exercise`, `nrf24_driver.sweep_channels`) now force CRC on, the default address and an empty FIFO, and read with CE low over channels 0-125.
     - Checked on hardware: starting from the sniffer setup, `survey quick` still detected channels 54-67 and restored the sniffer setup afterwards.
  12. **Driver power mapping fixed:** `nrf24_driver.set_rf_config()` used nRF24L01+ power codes. On the Si24R1, "0 dBm" gave +4 dBm and "-6 dBm" gave +1 dBm. It now uses the Si24R1 table; verified writes were +7->0x0F, +4->0x0E, 0->0x0B, -6->0x09, -12->0x08.
  13. **First controlled controller survey (`captures/survey-20261128-together.json`):**
     - Setup: game stick off; one unpaired controller about 30 cm from the radio module; the second controller without batteries throughout; home Wi-Fi in normal use (Fire TV + laptop).
     - Conditions: A = batteries out, B = on and idle, C = one button held, D = same button tapped about 2/s.
     - Protocol: 3 interleaved rounds A->B->C->D, 300 passes x 126 channels per run, 2 Mbps receive setting, 300 us listen, CE-low latch reads.
     - Detections per run:

       | Round | A | B | C | D |
       | :--- | :--- | :--- | :--- | :--- |
       | 1 | 141 | 482 | 432 | 391 |
       | 2 | 154 | 625 | 499 | 465 |
       | 3 | 156 | 567 | 475 | 457 |

     - **Established:** with batteries in, activity appears in three bands, about channels 7-16, 32-41 and 53-56. It is zero or near zero in every baseline and higher in every powered round, and attributed for B, C and D by `vplay survey analyze` (every round higher than A and p < 4e-4). So **the unpaired, idle controller transmits**. Holding or tapping a button made no visible difference.
     - **Not the controller:** channels about 54-69 appear in all three baselines (rate about 0.04 per sample), most likely Wi-Fi. That includes Session 8's "channel 58".
     - **Not established:**
       - Whether the controller really occupies about 10 channels per band. A strong nearby signal through the LNA may trigger the -60 dBm detector on neighboring channels too.
       - Where the third band ends, because it is masked by the Wi-Fi above channel 56.
       - What makes the bands coincide with Wi-Fi channels 1/6/11.
       - The z-test treats samples as independent, so its p-values are optimistic. The 3-of-3 rounds with a zero baseline is the robust evidence.
  14. **Distance and receive-rate sessions (same unpaired controller, game stick off, A = batteries out, B = on and idle; each step swept at 2M and 250K into separate files):**
     - *Pilot, roughly 2 m (unmeasured), 1 round* (`captures/survey-20261128-pilot-approx2m-*.json`): no controller bands; stopped when the controller was moved to a measured spot.
     - *Measured 2 m, 3 rounds* (`captures/survey-20261128-measured2m-*.json`):
       - 2M: **no channel attributed.** The 7-16/32-41 bands never appeared.
       - 250K: 0 detections in every run.
       - Round 3 B at 250K is missing (USB disconnect); the analysis excludes that round.
       - So at 2 m the controller is below the -60 dBm detector threshold.
     - *Measured 30 cm, 2 rounds* (`captures/survey-20261128-30cm-*.json`), with lower Wi-Fi load after video streaming stopped:
       - 2M attributed **channels 11-14, 36-38 and 56-58** (2 of 2 rounds; baseline exactly 0 on 11-14 and 36-38).
       - These are narrower groups inside item 13's bands. One frequency per group plus 1-2 channels of adjacent-channel triggering would fit, but that is not proven, and why item 13's bands were about 10 channels wide is unexplained.
       - 250K: **0 detections in every run, including steps where 2M saw the controller.** 250K carrier detection is unusable for this on this module (18 of 18 sweeps empty across both sessions).
     - Not established: exact transmit frequencies, data rate, hopping pattern, packet format.
  15. **Timing session at the measured 30 cm (`captures/dwell-20261128-30cm.json`):**
     - Protocol: 3 interleaved rounds A (batteries out) / B (on, idle). Each step listened 20 s on channel 14 alone (one sample per ~324 us) and 20 s rotating 14/37/58 (each channel every ~0.96 ms). Round 3 added 60-pass full sweeps before and after.
     - New tool: `rf_dwell` preset + `vplay survey dwell`. A MemoryError in round 2 (hit buffer built from a temporary list on a fragmented heap) was fixed by allocating from `range()`; the sampling loop was unchanged, and round 2 A was re-run.
     - **Baselines (A, 3/3):** 0 detections on channels 14 and 37. Channel 58 shows bursts every ~102 ms, matching the default Wi-Fi beacon interval of 100 TU = 102.4 ms. That strongly suggests an access point's beacons (inferred from timing).
     - **Rounds 1 and 3 (B), channel 14 alone:** events (detections < 2 ms apart grouped) mostly 13.5-17 ms apart, median 15.2 ms; each event 1-3 samples (< ~1 ms).
     - **Rounds 1 and 3 (B), rotation:** consistent next-event lags 14->37 ~4 ms, 37->58 ~4 ms, 58->14 ~4-6 ms, 14->58 ~9-10 ms, 37->14 ~10 ms. So the controller **hops 14 -> 37 -> 58 -> 14 with a ~13-15 ms cycle**. Per-channel gaps in rotation fall on multiples of ~15.6 ms (14.5, 31.5, 47, 62.5 ms) because many short transmissions are missed at ~1 ms revisits.
     - **Round 3 sweeps:** at t+0 the three groups 10-13 / 36-38 / 56-58 were active; at t+56 s only background. Activity was steady through ~46 s. **The controller goes quiet ~50 s after power-on.** The user reports the blue LED blinks for "mostly a minute" after battery insertion, roughly consistent.
     - **Round 2 (B) anomaly:** activity only on 58 (same ~15.6 ms multiples); 14 and 37 nearly silent. A different channel set after that power-up? Unexplained, because there was no sweep before its listen.
     - Not established: exact frequencies within each group, data rate, packet contents, hop trigger.
  16. **Live RF portal (`vplay web` -> `/rf`):**
     - The on-board agent (v2) gained a scan mode (`scan_start` / `scan_stop`): sweep (all channels, one RSSI latch per channel) or dwell (1-8 channels, time-stamped detections). Radio commands are refused while scanning, and the radio registers are restored on stop.
     - **Measured limit:** agent command lines up to ~230 bytes arrived 5/5 while it streamed telemetry; 270-530 bytes were corrupted 3-5 times in 5. The host now refuses commands over 200 bytes (`MAX_COMMAND_BYTES`), and "all channels" is sent as `channels=null` instead of a 126-number list.
     - **Measured throughput:** ~13.9 full sweeps/s, with the radio listening ~94% of wall time (the rest is the serial link and agent loop).
     - Host side: `vplay/rfmon.py` (rolling windows, baseline, raw recording to `captures/rfmon-*.jsonl`) and `vplay/rfintel.py`, whose findings carry a basis: measured, compared (to a baseline, Bonferroni) or inferred (pattern match, not proof). Rerun on `captures/dwell-20261128-30cm.json`, it recovers the hops 14->37 (75%), 37->58 (99%), 58->14 (86%), a ~15 ms period on channel 14, and the ~102 ms beacon-like rhythm on 58.
     - **Simple view (default `/rf`):** a headline TRANSMITTING / WEAK / QUIET from bands A (11-14) and B (36-38) over the last 5 s. Without calibration it is a pattern match (>= 2 sweeps with a hit); with calibration (gamepad off, 150 sweeps) it is a one-sided two-proportion test at p < 0.001. Grounding: 0 detections in 11-14 and 36-38 over 2100 batteries-out sweeps in the 2026-11-28 surveys. Band C (56-58) is shown but ignored, because the local Wi-Fi uses it.
     - **First use (`captures/rfmon-20261128-230705.jsonl`, uncalibrated):** bands A/B were silent for ~35 s, then active for ~40 s while the user tested the gamepad, then silent again. The user confirmed the view matched what they did. With the old waterfall, the user saw the activity stop and start as batteries were removed and reinserted (not recorded).
* **Open questions:**
  - Whether any RF activity seen so far comes from the controller: Session 8's channels and frames had no gamepad-off baseline (see corrections there).
  - Why a part marked Si24R1 powers up with `RF_SETUP = 0x0F` (revision vs. relabel/clone).
  - The controller's true data rate and framing (the 2 Mbps capture does not establish it).

### 2026-11-29 | Session 11: Packets decoded (1 Mbps, sync word, CRC-16) and the live gamepad tracer
* **Why every earlier capture failed (measured):** the `55 55` promiscuous address matches the demodulator's own idle noise (`0101…`). The 3-deep RX FIFO stayed full of noise frames (~1000/s), so real packets were dropped. Every 2 Mbps frame, including RPD=1 ones, had the run-length statistics of pure noise (~68% single-bit runs). The controller is **not** 2 Mbps.
* **Clue at 2M:** with a `00 00 AA` trigger, three ch-37 frames up to 950 ms apart carried the same symbol run once read as sample pairs, the signature of 1 Mbps data sampled at 2M.
* **1 Mbps, trigger `00 AA` (run-in + preamble), ch 37:** 113 of 155 frames held the same packet at the same offset (`captures/pkt2-20261129-000036-probe1m-0.json`).
  - Layout (bit 0 = first bit after the 0xAA preamble): bits 0-39 a fixed word **`84 53 BF C9 B1`**; bits 62-63 a 2-bit counter that **counts down**; bits ~157-179 a few varying values (state); bits 180-195 **CRC-16 poly 0x1021, MSB first**. The polynomial was found by testing all 65,536 polynomials on packet-pair XORs; only 0x1021 fit. With init 0 over bits 0-179, `crc ^ bits[180:196] == 0x9F9A` on 137 of 162 packets (the rest have bit errors).
  - Each packet is sent ~3 times about 0.85 ms apart, then the next one ~15 ms later. Bits 177-178 follow the counter.
* **Native lock:** with `84 53 BF C9 B1` as the radio's own 5-byte RX address (register order `b1c9bf5384`, 1 Mbps, CRC off), the radio receives only real packets: 0 noise frames, ~86 CRC-valid packets/s on one channel, 12 counter gaps in 660 (~98% of transmissions decoded). It follows the controller between ch 37 and 57 by hunting.
* **Tooling:** agent v3 `scan_start mode=pkt` (board drops repeat copies), `vplay/gamepad.py` (decoder, CRC, ButtonMap learning), `RFMonitor` pkt mode, `/pad` live tracer page (bit grid, change log, learned gamepad view), `vplay pad watch`. Tests: `tests/test_gamepad.py`, using real frames.
* **Not yet established:** which bits belong to which button. Do the idle and per-button learning on `/pad` (saved to `captures/gamepad-map.json`). Also still unknown: whether the varying state bits seen so far were button presses, and the CRC's own init/coverage (the 0x9F9A form validates without it).
