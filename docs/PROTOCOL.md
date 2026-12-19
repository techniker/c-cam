# C-Cam BCi4 USB protocol

Reconstructed from the camera's FX2 firmware (dumped from the device) and
the vendor's `ccapi.dll` (2007, from the C-Cam SDK CD of 2010-03-05), and
verified on a BCi4-U-M-20-LP. Raw material is in `research/`.

## Hardware

- Cypress EZ-USB FX2 (8051, 8 KB RAM), firmware booted from a 24C64 EEPROM.
- USB `1593:0000`, manufacturer "Vector", product "BCUSBBi",
  serial e.g. `P34CCAM01158RevB0 FV0200` (FV = firmware version).
- One vendor-class interface; single endpoint `0x82` bulk IN, 512 bytes.
- Altera FPGA (ACEX-class), SRAM based: **must be configured by the host after every power-up**.
- FillFactory IBIS4 sensor, 1280×1024, 12-bit output, 20 MHz pixel clock.
- Port P0 of the FX2: P0.0 data / P0.1 clock (FPGA config and command bus),
  P0.7 nCONFIG, P0.4 configuration done, P0.3 gates USB enumeration.

## Vendor requests (endpoint 0)

| bRequest | Dir | Data | Function |
|---|---|---|---|
| `0xA4` | OUT | – | pulse nCONFIG, reset image FIFO |
| `0xA5` | OUT | ≤ 64 B | FPGA configuration bytes, shifted LSB first |
| `0xA6` | OUT | 3-byte groups | **write boot EEPROM** (I²C 0xA2) – never use |
| `0xA7` | IN | 64 B | read EEPROM page, `wIndex` = page (64-byte pages) |
| `0xA8` | OUT | n × uint16 LE | command words to the FPGA |
| `0xA9` | IN | 8 B | status; byte 0 = 1 when FPGA configured, byte 1 = FX2 I2CS |
| `0xAA` | OUT | – | reset image FIFO |

All are `bmRequestType` 0x40 (OUT) / 0xC0 (IN), `wValue` = 0, `wIndex` = 0 unless noted.
Unknown or wrong-direction requests can hang the firmware's EP0 handler until replug.

EEPROM page 0x40 (address 0x1000), bytes 0–3: camera number (uint32 LE).

## FPGA configuration

1. `0xA4`, wait 500 ms
2. send the `.ttb` file unchanged in 64-byte `0xA5` transfers
3. send the first 64 bytes once more (extra configuration clocks)
4. wait 50 ms, `0xAA`, wait 100 ms
5. status byte 0 becomes 1

## Command words (`0xA8`)

Words of one setting go out in one transfer (≤ 32 words).
Timers count 40 ticks per µs.

| Word | Meaning |
|---|---|
| `E3nn E2nn E1nn E0nn` | integration time, ticks = µs × 40, MSB first |
| `E4 0g` | gain 0–15 |
| `E7 mm` | mode: bits 3..0 data mode, bits 6..4 test pattern (`4` diag X, `6` diag Y, `7` X xor Y), bit 7 sequence mode. Data mode: bit 3 set = 16-bit words with bits 11..0, clear = 8-bit pixels with bits 11..4. The vendor API's other codes (`A` = 11..2, `0..3` = other 8-bit slices) are accepted but ignored by the BCi4 USB logic (verified on the camera). |
| `E8 vv`, `E9 vv` | ANAVAL0/1 (pixel precharge writes both) |
| `EA vv` | ANAVAL2 = offset |
| `EB vv` | ANAVAL3 |
| `ED vv` | X delay 1 |
| `8yyy 9yyy Axxx Bxxx C0yi D0xi` | window: y start, y end, x start, x end, y inc, x inc |
| `FA nn` | number of windows (NLIST_OPS) |
| `D5 ff` | trigger settings flags |
| `FFC0 \| bit<<1 \| on` | control bit: 0 slow calibration, 1 flash, 2 unity gain, 6 line scan, 7 single shot |
| `FC04` + 3×`FEnn` | flash delay (ticks, LSB first) |
| `FC08` + 3×`FEnn` | flash width |
| `FC10` + 4×`FEnn` | repeat time |
| `FC14` + 3×`FEnn` | frame count |
| `F6..F9 nn` | line time (line-scan mode), ticks |
| `F0 nn`, `F2 nn` | ANASEL, INTSEL |
| `FF80` | start frame (software) |
| `FF81` | arm for external trigger |
| `FF82/83/85/86` | other trigger/continuous modes |
| `FF84` | resets FX2 FIFO and is forwarded (used by other camera types) |
| `FFFC` | reset state machine / abort |
| `FFF6` | abort aux |
| `FFFD` | sensor reset |

Vendor initialisation order: `FFFC, E708, E400, FFCF, EBC8, E830 E930,
integration, EA96, FFCF, FA01, window, flash delay, flash width, D510`.

## Image data

After `FF80` the frame arrives on `0x82`, exactly width × height × bytes-per-pixel bytes,
no header. 16-bit modes: little-endian words,

| Bits | Meaning |
|---|---|
| 11..0 | pixel value |
| 13 | first pixel of a line |
| 14 | first pixel of the frame |
| 15 | last pixel of a line |

8-bit modes carry one byte per pixel with no markers.
