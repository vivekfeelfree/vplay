# 📚 Hardware Datasheets, Drivers & Technical Specifications Catalog

This directory contains the official technical documentation, PDF datasheets, signed Windows CP210x VCP driver, and pinout maps for all hardware components used in **vplay**.

---

## 📂 Catalog of Datasheets & Drivers

### 1. 📘 ESP32 Dual-Core Microcontroller Datasheet
* **Local File:** [esp32_series_datasheet.pdf](./esp32_series_datasheet.pdf)
* **Component:** ESP-WROOM-32 (Espressif Systems Xtensa® Dual-Core LX6)
* **Original Source URL:** [Espressif ESP32 Series Datasheet (PDF)](https://www.espressif.com/sites/default/files/documentation/esp32_datasheet_en.pdf)

### 2. 🔌 CP2102 USB-to-UART Bridge Datasheet & Signed Windows Driver
* **Local Datasheet:** [cp2102_datasheet.pdf](./cp2102_datasheet.pdf)
* **Bundled Windows 10/11 x64 Driver (Microsoft WHQL Signed):** [cp210x_windows_driver/silabser.inf](./cp210x_windows_driver/silabser.inf)
  * Install from an Administrator terminal: `pnputil /add-driver datasheets\cp210x_windows_driver\silabser.inf /install`
* **Component:** Silicon Labs CP2102 Single-Chip USB to UART Bridge (`0x10c4:0xea60`)

### 3. 📡 nRF24L01+ / SI24R1 2.4GHz RF Transceiver Specification
* **Local File:** [nRF24L01P_datasheet.pdf](./nRF24L01P_datasheet.pdf)
* **Si24R1 datasheet (not bundled):** Rev 1.2, 2024-04-03, [LCSC copy (PDF)](https://atta.szlcsc.com/upload/public/pdf/source/20241209/C97540B19D75CBD057FDD7AAE1D2680D.pdf). It is register-compatible with the nRF24L01+ but differs in the RF_PWR table (3 bits, -12 to +7 dBm), in register 0x09 ("RSSI", -60 dBm threshold instead of RPD at -64 dBm) and in `PLL_LOCK` being reserved.
* **Component:** nRF24L01+-compatible module with PA/LNA. Chip markings as read by eye on 2026-11-28 (faint, may contain misreads):
  * Transceiver: `SI24R1` / `W37AIJ`
  * PA/LNA: `AT2401C` / `G80183A`
  * Crystal: `16.000`
  * Also on the module: `V-2`
* **Caveat:** the marking says Si24R1, but registers cannot tell it from an nRF24L01+, and one measured deviation remains unexplained: this module powers up with `RF_SETUP = 0x0F`, while both the Si24R1 and nRF24L01+ datasheets specify `0x0E` (power-cycle marker test, JOURNAL.md Session 10). The marking alone cannot say whether that is a silicon revision difference or a relabeled/clone part.

### 4. 🎮 Gamepad Controller Chip Specification (`2.4-NEW-XB-1` PCB)
* **Local File:** [gamepad_chip_spec.md](./gamepad_chip_spec.md)
* **Candidate Equivalent SoCs (hypothesis, not identified):** **BK2461** (Beken FLIP51 8051 + 2.4G RF) / **XN297L** (Panchip 2.4G Transceiver) / **HS6200**

---

## 🔌 Hardware Wiring Cheat Sheet (ESP32 ➔ nRF24L01+ PA+LNA, Verified HSPI)

```text
  ESP32 (DevKit v1)               nRF24L01+ PA+LNA Board
  ┌───────────────┐               ┌────────────────────┐
  │         3V3   ├──────────────►│ VCC                │ (3.3V Power)
  │         GND   ├──────────────►│ GND                │ (Ground)
  │  GPIO 16 (RX2)├──────────────►│ CE                 │ (Chip Enable)
  │      GPIO 15  ├──────────────►│ CSN                │ (Chip Select)
  │      GPIO 14  ├──────────────►│ SCK                │ (HSPI Clock)
  │      GPIO 13  ├──────────────►│ MOSI               │ (HSPI Master Out)
  │      GPIO 12  ├──────────────►│ MISO               │ (HSPI Master In)
  └───────────────┘               └────────────────────┘
```

> ⚠️ GPIO12 (MISO) and GPIO15 (CSN) are ESP32 strapping pins (MTDI / MTDO). MTDI high at reset selects a 1.8 V flash supply, and a 3.3 V-flash DevKit will not boot. Keep the radio's MISO from being driven high during reset (ESP32 Series Datasheet v5.3, §3 Boot Configurations).

---

## 📖 References Used by the Decoder

`vplay/decode.py` and the on-board agent (`vplay/agent/device/vplay_agent.py`) were checked against:

| Fact | Source |
| :--- | :--- |
| nRF24L01+ register map, fields and reset values | [nRF24L01P_datasheet.pdf](./nRF24L01P_datasheet.pdf) |
| Si24R1 RF_PWR table, RSSI threshold, reserved bits, address warning | Si24R1 datasheet Rev 1.2 (link above) |
| Strapping pins (GPIO0, 2, 5, 12, 15) and MTDI/VDD_SDIO | [esp32_series_datasheet.pdf](./esp32_series_datasheet.pdf) v5.3, §3 |
| IO_MUX pad offsets, `MCU_SEL`/`FUN_DRV`/`FUN_IE`/`FUN_PU`/`FUN_PD` bits, pad functions | ESP-IDF v5.1 `components/soc/esp32/include/soc/io_mux_reg.h`, `reg_base.h` |
| GPIO matrix output signal numbers (HSPI 8-11, VSPI 63-68, GPIO 256) | ESP-IDF v5.1 `soc/esp32/include/soc/gpio_sig_map.h` |
| GPIO_OUT/ENABLE/IN/STRAP and FUNCn_OUT_SEL_CFG offsets | ESP-IDF v5.1 `soc/esp32/include/soc/gpio_reg.h` |
| RTC-capable pins take pulls from RTC_IO, not IO_MUX | ESP-IDF v5.1 `driver/gpio/gpio.c`, `soc/esp32/rtc_io_periph.c`, `soc_caps.h` |
| RTC_IO pull bit positions per pin | Mapped on the lab board (toggling each pull and diffing RTC_IO); GPIO12-15 not toggled (radio wired) and inferred from the same TOUCH_PADn layout |
| `esp32.raw_temperature()` is an unconverted raw value | MicroPython v1.22.2 `ports/esp32/modesp32.c` |
