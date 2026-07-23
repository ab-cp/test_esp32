#!/usr/bin/env python3
"""
Interactive BLE shell for the Feather V2 firmware.

Scans for the board, connects, subscribes to TX notifications, and then
drops you into a REPL where every line you type is forwarded to the
Nordic UART Service RX characteristic. Notifications from the board
appear inline as '<- ...' as they arrive.

Setup (shared with test_ble_on_esp32.py):
    python3 -m venv .venv
    .venv/bin/pip install "bleak==0.22.3"

Usage:
    .venv/bin/python ble_shell.py
    .venv/bin/python ble_shell.py --address AA:BB:CC:DD:EE:FF
    .venv/bin/python ble_shell.py --name Feather-V2 --scan-timeout 15

Once connected, type 'help' at the prompt for the command reference.

macOS: the process running this script needs Bluetooth permission
(System Settings -> Privacy & Security -> Bluetooth).
Only one central at a time can be connected to the ESP32 — disconnect any
phone app before starting the shell.
"""

from __future__ import annotations

import argparse
import asyncio
import binascii
import sys
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

# --- Constants (must match src/main.cpp) -----------------------------------

NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_UUID      = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # phone -> board
NUS_TX_UUID      = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # board -> phone

DEFAULT_NAME          = "Feather-V2"
DEFAULT_SCAN_TIMEOUT  = 10.0


class C:  # ANSI colors
    R  = "\033[31m"; G = "\033[32m"; Y = "\033[33m"
    B  = "\033[34m"; M = "\033[35m"; K = "\033[36m"
    D  = "\033[2m";  RESET = "\033[0m"


HELP_TEXT = f"""
{C.K}Local commands{C.RESET} (handled by this script, never sent to the board):
  {C.G}help{C.RESET}                 show this help
  {C.G}info{C.RESET}                 show device name, address, MTU, char UUIDs
  {C.G}reconnect{C.RESET}            drop the current link and re-scan + connect
  {C.G}raw <hex>{C.RESET}            write raw hex bytes to RX
                       (e.g.  raw 73657420350a   ==  "set 5\\n")
  {C.G}mute{C.RESET} / {C.G}unmute{C.RESET}       suppress or re-enable notification printing
  {C.G}quit{C.RESET}, {C.G}exit{C.RESET}, Ctrl-D  disconnect and exit
                       (if the board drops the link mid-session you'll be
                       prompted whether to reconnect)

{C.K}Device commands{C.RESET} (forwarded over BLE to the board):
  {C.G}status{C.RESET}               request current state snapshot
  {C.G}set <n>{C.RESET}              counter = n
  {C.G}inc [n]{C.RESET}              counter += n (default 1)
  {C.G}reset{C.RESET}                counter = 0
  {C.G}color <name|hex>{C.RESET}     set NeoPixel:
                         names: red, green, blue, white, off
                         hex  : RRGGBB, e.g.  color 1F0500

{C.K}Batching{C.RESET}: any '\\n' inside a line is expanded before sending, so
  {C.D}> reset\\ncolor red\\nset 100{C.RESET}
sends three commands in one BLE write; the board replies with three
notifications, one per command.

Notifications from the board appear as '{C.M}<-{C.RESET} ...' as they arrive.
"""


# --- Discovery -------------------------------------------------------------

async def find_device(
    name: str, address: Optional[str], timeout: float
) -> BLEDevice:
    target = f"address {address}" if address else f"advertised name {name!r}"
    print(f"{C.B}==>{C.RESET} scanning for {target} (timeout {timeout}s)...")
    if address:
        dev = await BleakScanner.find_device_by_address(address, timeout=timeout)
    else:
        dev = await BleakScanner.find_device_by_name(name, timeout=timeout)
    if dev is None:
        raise RuntimeError(
            "device not found — is it powered, advertising, and not already "
            "connected to another central (phone app)?"
        )
    # NOTE: on macOS, dev.name is the *cached* CoreBluetooth name, not
    # necessarily the currently-advertised one. The address is authoritative.
    cached = dev.name or "<no name>"
    if not address and cached != name:
        print(f"    matched {name!r}  at  {dev.address}  "
              f"{C.D}(macOS cached name for this address: {cached!r}){C.RESET}")
    else:
        print(f"    found  {cached!r}  at  {dev.address}")
    return dev


async def make_stdin_reader() -> asyncio.StreamReader:
    """Async wrapper around sys.stdin so we can race it against events."""
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: protocol, sys.stdin)
    return reader


# --- REPL ------------------------------------------------------------------

async def _safe_cancel(task: asyncio.Task) -> None:
    """Cancel a task and swallow the CancelledError so shutdown stays quiet."""
    if task.done():
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


async def _safe_close(client: BleakClient, tx) -> None:
    """Best-effort cleanup that never re-raises."""
    try:
        if client.is_connected:
            try:
                await client.stop_notify(tx)
            except Exception:
                pass
            try:
                await client.disconnect()
            except Exception:
                pass
    except Exception:
        pass


async def _connect_once(
    args: argparse.Namespace,
    on_notify,
    on_disconnect,
):
    """Scan + connect + subscribe. Returns (client, dev, rx, tx) or raises."""
    dev = await find_device(args.name, args.address, args.scan_timeout)
    client = BleakClient(dev, disconnected_callback=on_disconnect)
    await client.connect()

    rx = tx = None
    for svc in client.services:
        for c in svc.characteristics:
            if c.uuid.lower() == NUS_RX_UUID:
                rx = c
            elif c.uuid.lower() == NUS_TX_UUID:
                tx = c
    if rx is None or tx is None:
        await _safe_close(client, tx)
        raise RuntimeError("Nordic UART Service not found on device.")

    await client.start_notify(tx, on_notify)
    return client, dev, rx, tx


async def run(args: argparse.Namespace) -> int:
    # Mutable state shared with the BLE callbacks. We keep a dict so nested
    # functions can flip flags without needing 'nonlocal' plumbing.
    state = {"muted": False, "disconnect_notified": False}
    disconnected = asyncio.Event()

    def on_disconnect(_client: BleakClient) -> None:
        # Called from bleak's internal thread(s); the Event is the reliable
        # cross-thread signal. Guard against double-firing.
        if state["disconnect_notified"]:
            return
        state["disconnect_notified"] = True
        # '\r' nudges the prefix flush-left if we were mid-input.
        print(f"\r{C.Y}[disconnected from board]{C.RESET}")
        disconnected.set()

    def on_notify(_char, data: bytes) -> None:
        if state["muted"]:
            return
        text = data.decode("utf-8", errors="replace").rstrip("\r\n")
        # Proper redraw of an in-progress input line would require a full
        # TUI (prompt_toolkit / curses); '\r' is best-effort.
        print(f"\r{C.M}<-{C.RESET} {text}")

    try:
        client, dev, rx, tx = await _connect_once(args, on_notify, on_disconnect)
    except Exception as e:
        print(f"{C.R}fatal:{C.RESET} {e}")
        return 2

    print(f"{C.G}connected.{C.RESET} type '{C.G}help{C.RESET}' for commands, "
          f"'{C.G}quit{C.RESET}' or Ctrl-D to exit.")

    stdin = await make_stdin_reader()

    try:
        while True:
            # Race a stdin line against a disconnect event.
            read_t = asyncio.create_task(stdin.readline())
            disc_t = asyncio.create_task(disconnected.wait())
            done, pending = await asyncio.wait(
                {read_t, disc_t}, return_when=asyncio.FIRST_COMPLETED
            )
            for t in pending:
                await _safe_cancel(t)

            if disc_t in done:
                # Clean up the current client before deciding what's next.
                await _safe_close(client, tx)
                # Ask whether to reconnect, unless stdin is closed.
                if read_t in done and not read_t.result():
                    break
                try:
                    print(f"{C.Y}reconnect? [Y/n]{C.RESET} ", end="", flush=True)
                    ans = await stdin.readline()
                except Exception:
                    break
                if not ans or ans.decode(errors="replace").strip().lower() in ("n", "no", "q", "quit"):
                    break
                # Reset state and try to reconnect.
                state["disconnect_notified"] = False
                disconnected.clear()
                try:
                    client, dev, rx, tx = await _connect_once(
                        args, on_notify, on_disconnect
                    )
                    print(f"{C.G}reconnected.{C.RESET}")
                except Exception as e:
                    print(f"{C.R}reconnect failed:{C.RESET} {e}")
                    break
                continue

            raw = read_t.result()
            if not raw:  # EOF (Ctrl-D)
                print()
                break

            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line.strip():
                continue

            head, _, tail = line.partition(" ")
            cmd = head.lower()

            # ---- local commands ------------------------------------------
            if cmd in ("quit", "exit"):
                break
            if cmd == "help":
                print(HELP_TEXT)
                continue
            if cmd == "info":
                try:
                    mtu = client.mtu_size
                except Exception:
                    mtu = "unknown"
                print(f"  name       : {dev.name}")
                print(f"  address    : {dev.address}")
                print(f"  MTU        : {mtu}")
                print(f"  connected  : {client.is_connected}")
                print(f"  service    : {NUS_SERVICE_UUID}")
                print(f"  RX char    : {NUS_RX_UUID}  (write)")
                print(f"  TX char    : {NUS_TX_UUID}  (notify)")
                continue
            if cmd == "reconnect":
                await _safe_close(client, tx)
                state["disconnect_notified"] = False
                disconnected.clear()
                try:
                    client, dev, rx, tx = await _connect_once(
                        args, on_notify, on_disconnect
                    )
                    print(f"{C.G}reconnected.{C.RESET}")
                except Exception as e:
                    print(f"{C.R}reconnect failed:{C.RESET} {e}")
                    break
                continue
            if cmd == "mute":
                state["muted"] = True
                print(f"{C.D}notifications muted{C.RESET}")
                continue
            if cmd == "unmute":
                state["muted"] = False
                print(f"{C.D}notifications on{C.RESET}")
                continue
            if cmd == "raw":
                try:
                    data = binascii.unhexlify(tail.replace(" ", ""))
                except (binascii.Error, ValueError) as e:
                    print(f"{C.R}bad hex:{C.RESET} {e}")
                    continue
                try:
                    await client.write_gatt_char(rx, data, response=True)
                    print(f"{C.D}wrote {len(data)} raw bytes{C.RESET}")
                except Exception as e:
                    print(f"{C.R}write failed:{C.RESET} {e}")
                continue

            # ---- forward to board ----------------------------------------
            # Expand '\n' escapes so users can batch: "reset\ncolor red"
            payload_text = line.replace("\\n", "\n")
            if not payload_text.endswith("\n"):
                payload_text += "\n"
            try:
                await client.write_gatt_char(
                    rx, payload_text.encode("utf-8"), response=True
                )
            except Exception as e:
                print(f"{C.R}write failed:{C.RESET} {e}")

    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await _safe_close(client, tx)
        print(f"{C.D}bye.{C.RESET}")

    return 0


# --- Entry point -----------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--name", default=DEFAULT_NAME,
                   help=f"advertised name (default: {DEFAULT_NAME})")
    p.add_argument("--address", default=None,
                   help="skip name-based scan and bind directly to this BLE address")
    p.add_argument("--scan-timeout", type=float, default=DEFAULT_SCAN_TIMEOUT,
                   help=f"scan timeout in seconds (default: {DEFAULT_SCAN_TIMEOUT})")
    return p.parse_args()


def main() -> int:
    try:
        return asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        print()
        return 130
    except Exception as e:
        # Last-resort catch — better a one-liner than a wall of asyncio traceback.
        print(f"{C.R}error:{C.RESET} {type(e).__name__}: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
