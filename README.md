# test_esp32 — Adafruit ESP32 Feather V2

PlatformIO + Arduino framework project for the **Adafruit ESP32 Feather V2** ([Product 5400](https://www.adafruit.com/product/5400), ESP32-PICO-MINI-02, 8 MB flash, 2 MB PSRAM).

## Toolchain

| Tool | Version | Role |
|---|---|---|
| [PlatformIO Core](https://platformio.org) | 6.1.19 | Build system, board configs, library manager |
| Arduino-ESP32 framework | pulled by `platform = espressif32` | HAL + libs |
| `arduino-cli` (fallback) | 1.2.0 | Alternate CLI |

PlatformIO is installed in an isolated Python venv at `~/.platformio/penv`; the `pio` binary is symlinked into `/opt/homebrew/bin/pio`.

## Common commands

```bash
# Build only (no board required)
pio run

# Build + upload (auto-detects /dev/cu.*)
pio run --target upload

# Open serial monitor at 115200
pio device monitor

# Upload + monitor in one shot
pio run --target upload --target monitor

# List detected serial devices
pio device list

# Clean build artifacts
pio run --target clean

# Update libraries pinned in platformio.ini
pio pkg update
```

## Board pinout quick-ref (Feather V2)

| Signal | GPIO | Macro |
|---|---|---|
| Red LED | 13 | `LED_BUILTIN` |
| NeoPixel data | 0 | `PIN_NEOPIXEL` |
| NeoPixel power enable | 2 | `NEOPIXEL_I2C_POWER` (drive HIGH) |
| I2C SDA (STEMMA QT) | 22 | `SDA` |
| I2C SCL (STEMMA QT) | 20 | `SCL` |
| USB serial bridge | — | CP2104 @ up to 921600 baud |

## First upload

1. Plug the Feather into USB.
2. `pio device list` — confirm you see a `/dev/cu.usbserial-*` or `/dev/cu.SLAB_USBtoUART` port.
3. `pio run --target upload --target monitor`.

The Feather V2's CP2104 supports DTR/RTS auto-reset, so no button-mashing to enter bootloader mode.

## Project layout

```
platformio.ini      # board, framework, build flags, library pins
src/main.cpp        # entry point
.gitignore
README.md
```

## BLE demo (Nordic UART Service)

The firmware advertises as **`Feather-V2`** and exposes the standard **Nordic UART Service (NUS)**:

| Role | UUID | Direction | Property |
|---|---|---|---|
| Service | `6E400001-B5A3-F393-E0A9-E50E24DCCA9E` | — | — |
| **RX** | `6E400002-B5A3-F393-E0A9-E50E24DCCA9E` | phone → board | write |
| **TX** | `6E400003-B5A3-F393-E0A9-E50E24DCCA9E` | board → phone | notify |

### Commands (write UTF-8 text to the RX characteristic)

| Command | Effect |
|---|---|
| `set <n>` | counter = `n` |
| `inc [n]` | counter += `n` (default 1) |
| `reset` | counter = 0 |
| `color <name\|hex>` | Set NeoPixel. Names: `red`, `green`, `blue`, `white`, `off`. Hex: `RRGGBB` (dim values recommended; brightness is capped at 64/255). |
| `status` | Re-send current state as a notification |

You can batch multiple commands in a single write, separated by `\n`.

After any state change (including button press), the board sends a notification on TX:

```
counter=42 color=200000 presses=3
```

### Physical button (optional)

Wire a momentary push-button between **GPIO 27 and GND**. `INPUT_PULLUP` is enabled, so no external resistor. Each press:
- increments `presses`
- increments `counter`
- fires a notification

If nothing is wired, the pin idles HIGH and the button code stays silent — BLE still works.

### Status LED (red, GPIO 13)

| Pattern | Meaning |
|---|---|
| Slow blink (1 Hz) | Advertising, no central connected |
| Solid ON | Central connected |

### Testing from your phone

**iOS**: [LightBlue](https://apps.apple.com/app/lightblue/id557428110) or [nRF Connect](https://apps.apple.com/app/nrf-connect-for-mobile/id1054362403).
**Android**: [nRF Connect](https://play.google.com/store/apps/details?id=no.nordicsemi.android.mcp) or [Bluefruit Connect](https://play.google.com/store/apps/details?id=com.adafruit.bluefruit.le.connect).

1. Scan, find **`Feather-V2`**, tap Connect.
2. Open the NUS service, subscribe to notifications on the **TX** characteristic (the one ending in `...03`).
3. Write UTF-8 text to the **RX** characteristic (the one ending in `...02`), e.g. `color green`, `set 100`, `inc 5`.
4. Watch TX notifications update after each command.

nRF Connect also has a built-in **UART** view (three-dot menu → Show UART) that auto-detects NUS and gives you a proper terminal.

### Testing from your Mac

Live serial log from the board (BLE events + state snapshots print here too):

```bash
pio device monitor
```

Two Python helpers live at the project root (both use the same `.venv/`):

| Script | What it does |
|---|---|
| [`test_ble_on_esp32.py`](test_ble_on_esp32.py) | Automated end-to-end pass/fail suite. Scans, connects, exercises every command, verifies notifications, exits with code 0 on green. CI-friendly. |
| [`ble_shell.py`](ble_shell.py) | Interactive REPL. Type `help` at the prompt for the full command reference. Notifications appear inline as `<- ...`. |

```bash
# One-time setup (creates .venv/ and installs bleak)
python3 -m venv .venv
.venv/bin/pip install "bleak==0.22.3"

# Run the automated suite (disconnect any phone app first — only one central at a time)
.venv/bin/python test_ble_on_esp32.py -v

# Or drop into the interactive shell
.venv/bin/python ble_shell.py
#   > help
#   > color green
#   > set 42
#   > inc 5
#   > reset\ncolor red    (\n is expanded to a real newline, batches commands in one write)
#   > raw 73657420310a    (raw hex bytes to RX; this one is "set 1\n")
#   > quit
```

If the scan comes back empty, the terminal you're running from probably lacks the macOS Bluetooth entitlement:
**System Settings → Privacy & Security → Bluetooth → enable your terminal / Cursor**.
