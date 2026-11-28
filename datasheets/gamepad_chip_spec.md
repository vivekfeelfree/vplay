# 🎮 Gamepad Controller Chip Specification (`2.4-NEW-XB-1` PCB)

## Overview
This document contains the reverse-engineered hardware architecture and component specifications for the wireless retro gamepad controller identified from the PCB markings in photo `PXL_20261003_061414604.jpg`.

## ✅ Evidence Status (read first)

| Claim | Status |
| :--- | :--- |
| Board marking `2.4-NEW-XB-1`, SOP-16 U1, 16 MHz crystal, PCB antenna, 2×AAA | Observed (PCB photo) |
| RPD activity on channels 38 / 48 / 58 (2.438–2.458 GHz) | Reported from single sweeps (JOURNAL.md, Session 8). **Not attributed to the controller:** no gamepad-off baseline, no saved data, and the band overlaps Wi-Fi channels 6–11. FHSS is an untested explanation |
| 138 raw frames on channel 58 (2 Mbps, CRC off, 3-byte `55 55 55` address) | Reported (JOURNAL.md, Session 8). **Not attributed to the controller:** this mode turns any 2.4 GHz energy into frames, and there was no gamepad-off comparison or saved capture |
| U1 is a BK2461 / XN297L / HS6200 equivalent | Hypothesis, not confirmed (no die/marking identification yet) |
| "Channels 70–84", "1 Mbps or 250 kbps", 4-byte payload layout below | Hypothesis from typical designs; **contradicted or unconfirmed** by the observations above |
| Button pads pull to GND when pressed | Hypothesis (typical matrix design), not measured |
| **The unpaired, idle controller transmits**, with carrier activity in three bands, about channels 7-16, 32-41 and 53-56 (2.407-2.416, 2.432-2.441, 2.453-2.456 GHz) | **Observed** in a controlled survey (JOURNAL.md Session 10 item 13; `captures/survey-20261128-together.json`). Zero or near-zero in all 3 battery-out baselines and higher in all 3 powered rounds. Holding or tapping a button made no visible difference |
| Narrower: activity concentrates in **channels 11-14, 36-38 and 56-58** (strongest 14, 37, 58) | **Observed** at a measured 30 cm with lower Wi-Fi load (JOURNAL.md Session 10 item 14; `captures/survey-20261128-30cm-2M.json`, 2 rounds) |
| Not detectable at 2 m with this receiver (below the -60 dBm detector threshold) | **Observed** (3 rounds, measured 2 m; `captures/survey-20261128-measured2m-2M.json`) |
| **Hops 14 -> 37 -> 58 -> 14, about 4-6 ms per step, ~13-15 ms cycle; each transmission < ~1 ms** | **Observed** in 2 of 3 powered rounds (JOURNAL.md Session 10 item 15; `captures/dwell-20261128-30cm.json`). In the third powered round only 58 was active (unexplained) |
| **Stops transmitting ~50 s after power-on** (unpaired) | **Observed** (active at ~46 s, silent at ~56 s, round 3); the blue LED blinks for about a minute per the user |
| One frequency per group, with neighbors lit by a strong signal; data rate; packet contents | Not established. 250K carrier detection found nothing even when 2M did, so it cannot narrow this down on this module |

---

## 🛠️ Board Identification & Component Layout

* **Board Revision Marking:** `2.4-NEW-XB-1`
* **Form Factor:** SNES / NES 8-Bit / 16-Bit Style Wireless Gamepad
* **Main Controller IC (U1):** SOP-16 package (Combines 8-bit MCU + 2.4GHz GFSK RF Transmitter ASIC)
* **Oscillator (Y1):** 16.000 MHz Crystal Oscillator
* **Antenna Type:** Onboard PCB Copper Trace Meander Antenna
* **Power Source:** 2 × AAA Batteries (3.0 V DC Nominal)

---

## 📑 Equivalent System-on-Chip (SoC) Architectures

Commercial 2.4 GHz retro game controllers with standard SOP-16 integrated chips utilize one of the following dominant RF SoC architectures:

### 1. Beken BK2461 (FLIP51 MCU + 2.4G RF SoC)
* **CPU Core:** Enhanced 8051-compatible FLIP51 core
* **RF Engine:** 2.4 GHz GFSK Transceiver
* **Data Rates:** 250 kbps, 1 Mbps, 2 Mbps
* **Transmit Power:** Up to +5 dBm
* **Sensitivity:** -93 dBm @ 250 kbps
* **Operating Voltage:** 1.9 V – 3.6 V
* **Datasheet / Product Info Link (figures above not re-checked against it):** [Beken BK2461 Specification](https://www.bekencorp.com/index.php/products/wireless/24g/bk2461)

### 2. Panchip XN297L Series (2.4G RF Transceiver + MCU)
* **Package:** SOP-16 / QFN-20
* **RF Engine:** 2.4 GHz GFSK (nRF24L01+ protocol subset)
* **Channels:** 125 software-selectable RF channels (2400 MHz – 2525 MHz)
* **Framing:** Un-acknowledged 4-byte to 8-byte payload bitmask
* **Note:** no XN297L datasheet is bundled here. (The link previously given, `github.com/nRF24/RF24`, is the Arduino library for the nRF24L01+, not Panchip documentation.)

---

## 🕹️ Input Matrix Mapping (PCB Contact Pads)

| Pad Marking | Function | Trigger State |
| :--- | :--- | :--- |
| **U** | D-Pad Up | Pulled to GND when pressed |
| **D** | D-Pad Down | Pulled to GND when pressed |
| **L** | D-Pad Left | Pulled to GND when pressed |
| **R** | D-Pad Right | Pulled to GND when pressed |
| **A** | Action Button A | Pulled to GND when pressed |
| **B** | Action Button B | Pulled to GND when pressed |
| **X** | Action Button X | Pulled to GND when pressed |
| **Y** | Action Button Y | Pulled to GND when pressed |
| **SE** | Select Button | Pulled to GND when pressed |
| **ST** | Start Button | Pulled to GND when pressed |

---

## 📡 Radio Protocol & Emulation Parameters

Starting assumptions for emulating or sniffing this controller with the **ESP32 + SI24R1/nRF24L01+** setup. These are **unverified**; see Evidence Status above:

* **Frequency Range:** 2.400 GHz – 2.4835 GHz (typical designs use channels 70–84; this controller showed activity in bands around channels 7-16, 32-41 and 53-56, see Evidence Status)
* **Modulation:** GFSK
* **Data Rate:** 1 Mbps or 250 kbps
* **Payload Structure:** 4-Byte Bitmask
  * **Byte 0:** Device ID / Preamble Header (e.g., `0xFF` or `0xAA`)
  * **Byte 1:** D-Pad States (`UP`, `DOWN`, `LEFT`, `RIGHT`)
  * **Byte 2:** Action Buttons (`A`, `B`, `X`, `Y`, `SELECT`, `START`)
  * **Byte 3:** Packet Counter / CRC Checksum
