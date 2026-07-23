#!/usr/bin/env python3
"""
End-to-end BLE test for the Feather V2 firmware in this project.

Runs on macOS/Linux/Windows using bleak. Exercises the Nordic UART Service
(NUS) exposed by ``src/main.cpp`` and verifies every command produces the
expected notification.

Setup (one-time):
    python3 -m venv .venv
    .venv/bin/pip install "bleak==0.22.3"

Usage:
    .venv/bin/python test_ble_on_esp32.py
    .venv/bin/python test_ble_on_esp32.py --name Feather-V2 --scan-timeout 15
    .venv/bin/python test_ble_on_esp32.py --address AA:BB:CC:DD:EE:FF -v

macOS gotcha: the process running this script needs the *Bluetooth*
permission. Terminal.app / iTerm2 / Cursor each ask independently the first
time. Toggle it under:
    System Settings -> Privacy & Security -> Bluetooth
If a scan comes back empty even though the board is clearly advertising,
that's almost always the cause.

Also: only ONE central can be connected to the ESP32 at a time. Disconnect
nRF Connect / LightBlue on your phone before running this test.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

# --- Constants -------------------------------------------------------------

NUS_SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX_UUID      = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # phone -> board
NUS_TX_UUID      = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # board -> phone

DEFAULT_NAME          = "Feather-V2"
DEFAULT_SCAN_TIMEOUT  = 10.0
NOTIFY_TIMEOUT        = 3.0

STATE_RE = re.compile(
    r"counter=(?P<counter>\d+)\s+"
    r"color=(?P<color>[0-9A-Fa-f]{6})\s+"
    r"presses=(?P<presses>\d+)"
)


class C:  # ANSI colors
    R = "\033[31m"; G = "\033[32m"; Y = "\033[33m"
    B = "\033[34m"; D = "\033[2m"; RESET = "\033[0m"


# --- Types -----------------------------------------------------------------

@dataclass
class State:
    counter: int
    color: str      # 6-char uppercase hex, e.g. "002000"
    presses: int

    @classmethod
    def parse(cls, s: str) -> Optional["State"]:
        m = STATE_RE.search(s)
        if not m:
            return None
        return cls(
            counter=int(m["counter"]),
            color=m["color"].upper(),
            presses=int(m["presses"]),
        )


class NotifyBus:
    """Collect TX notifications and hand them out one line at a time."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._buffer = ""

    def feed(self, _sender, data: bytes) -> None:
        # A single notification may carry a full line, a partial line, or
        # multiple lines. Normalise into whole newline-terminated lines.
        self._buffer += data.decode("utf-8", errors="replace")
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            line = line.strip()
            if line:
                self._queue.put_nowait(line)

    async def next_line(self, timeout: float = NOTIFY_TIMEOUT) -> str:
        return await asyncio.wait_for(self._queue.get(), timeout=timeout)

    async def drain(self, quiet_for: float = 0.2) -> None:
        """Discard whatever is queued right now (post-connect chatter)."""
        while True:
            try:
                await asyncio.wait_for(self._queue.get(), timeout=quiet_for)
            except asyncio.TimeoutError:
                return


class Report:
    def __init__(self, verbose: bool) -> None:
        self.verbose = verbose
        self.passed = 0
        self.failed = 0

    def log(self, msg: str) -> None:
        if self.verbose:
            print(f"      {C.D}{msg}{C.RESET}")

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        tag = f"{C.G}PASS{C.RESET}" if ok else f"{C.R}FAIL{C.RESET}"
        line = f"  {tag}  {name}"
        if detail:
            line += f"  {C.D if ok else C.R}{detail}{C.RESET}"
        print(line)
        if ok:
            self.passed += 1
        else:
            self.failed += 1
        return ok

    def summary(self) -> int:
        total = self.passed + self.failed
        col = C.G if self.failed == 0 else C.R
        print()
        print(f"  {col}{self.passed}/{total} passed{C.RESET}")
        return 0 if self.failed == 0 else 1


# --- Discovery -------------------------------------------------------------

async def find_device(
    name: str, address: Optional[str], timeout: float
) -> BLEDevice:
    if address:
        print(f"{C.B}==>{C.RESET} scanning for {address} (timeout {timeout}s)...")
        d = await BleakScanner.find_device_by_address(address, timeout=timeout)
    else:
        print(f"{C.B}==>{C.RESET} scanning for '{name}' (timeout {timeout}s)...")
        d = await BleakScanner.find_device_by_name(name, timeout=timeout)
    if d is None:
        raise RuntimeError(
            f"Device not found within {timeout}s. Check that the board is powered, "
            f"advertising as '{name}', and not already connected to another central."
        )
    print(f"    found: {d.name!r}  {d.address}")
    return d


# --- Test suite ------------------------------------------------------------

async def run_tests(args: argparse.Namespace) -> int:
    rep = Report(verbose=args.verbose)
    bus = NotifyBus()

    # discovery
    try:
        dev = await find_device(args.name, args.address, args.scan_timeout)
    except Exception as e:
        print(f"  {C.R}FATAL{C.RESET}  discovery: {e}")
        return 2
    rep.check("discover advertising device", True, dev.address)

    # connect + verify GATT
    async with BleakClient(dev) as client:
        rep.check("connect", client.is_connected)

        svcs = client.services
        has_nus = any(s.uuid.lower() == NUS_SERVICE_UUID for s in svcs)
        rep.check("Nordic UART service present", has_nus, NUS_SERVICE_UUID)

        rx = next(
            (c for s in svcs for c in s.characteristics if c.uuid.lower() == NUS_RX_UUID),
            None,
        )
        tx = next(
            (c for s in svcs for c in s.characteristics if c.uuid.lower() == NUS_TX_UUID),
            None,
        )
        rep.check("RX characteristic present", rx is not None, NUS_RX_UUID)
        rep.check("TX characteristic present", tx is not None, NUS_TX_UUID)
        if rx is None or tx is None:
            return rep.summary()

        # subscribe + drain any post-connect chatter
        await client.start_notify(tx, bus.feed)
        rep.check("subscribe to TX notifications", True)
        await asyncio.sleep(0.2)
        await bus.drain()

        # helpers ------------------------------------------------------------
        async def send(text: str) -> None:
            payload = text if text.endswith("\n") else text + "\n"
            rep.log(f"-> {text!r}")
            await client.write_gatt_char(rx, payload.encode("utf-8"), response=True)

        async def send_and_check(cmd: str, **expected) -> None:
            await send(cmd)
            try:
                line = await bus.next_line()
            except asyncio.TimeoutError:
                rep.check(f"{cmd!r}", False, f"no notification within {NOTIFY_TIMEOUT}s")
                return
            rep.log(f"<- {line!r}")

            st = State.parse(line)
            if st is None:
                rep.check(f"{cmd!r}", False, f"unparseable: {line!r}")
                return

            mismatches = []
            for k, want in expected.items():
                got = getattr(st, k)
                if isinstance(want, str) and isinstance(got, str):
                    ok = got.upper() == want.upper()
                else:
                    ok = got == want
                if not ok:
                    mismatches.append(f"{k}={got!r} want={want!r}")

            detail = (
                f"counter={st.counter} color={st.color} presses={st.presses}"
                if not mismatches
                else "; ".join(mismatches)
            )
            rep.check(f"{cmd!r}", not mismatches, detail)

        # exercises ----------------------------------------------------------
        await send_and_check("status")                        # format only
        await send_and_check("reset",        counter=0)
        await send_and_check("set 100",      counter=100)
        await send_and_check("inc",          counter=101)
        await send_and_check("inc 5",        counter=106)
        await send_and_check("color green",  color="002000")
        await send_and_check("color blue",   color="000020")
        await send_and_check("color 001020", color="001020")
        await send_and_check("color off",    color="000000")
        await send_and_check("color red",    color="200000")

        # batched writes: three commands in one BLE write, expect three
        # notifications, one per command
        await bus.drain()
        rep.log("-> batched b'reset\\nset 7\\ncolor white\\n'")
        await client.write_gatt_char(
            rx, b"reset\nset 7\ncolor white\n", response=True
        )
        lines: list[str] = []
        try:
            for _ in range(3):
                lines.append(await bus.next_line())
        except asyncio.TimeoutError:
            pass
        for line in lines:
            rep.log(f"<- {line!r}")
        final = State.parse(lines[-1]) if lines else None
        rep.check(
            "batched writes (3 commands in one packet)",
            (
                len(lines) == 3
                and final is not None
                and final.counter == 7
                and final.color == "202020"
            ),
            f"received {len(lines)} lines, "
            f"last={lines[-1] if lines else None}",
        )

        # invalid command should still ack with current state (firmware
        # just prints "[cmd] unknown: ..." then notifies)
        await bus.drain()
        await send_and_check("wobble", counter=7, color="202020")

        # cleanup
        await client.stop_notify(tx)
        rep.check("unsubscribe from TX", True)

    return rep.summary()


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
    p.add_argument("-v", "--verbose", action="store_true",
                   help="print every command and notification")
    return p.parse_args()


def main() -> int:
    try:
        return asyncio.run(run_tests(parse_args()))
    except KeyboardInterrupt:
        print("\ninterrupted")
        return 130
    except Exception as e:  # last-resort catch to give a clean error
        print(f"{C.R}unexpected: {type(e).__name__}: {e}{C.RESET}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
