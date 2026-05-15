#!/usr/bin/env python3
"""Claude Usage Tracker Daemon (BLE) — Windows port.

Polls Claude API rate-limit headers and writes a JSON payload to the
ESP32 "Claude Controller" peripheral over a custom GATT service. Uses
bleak (WinRT backend on Windows 10 1803+).

Usage:
    python claude_usage_daemon_windows.py [--log-file PATH]

    --log-file PATH   Append log output to PATH in addition to stdout.
                      Useful when launched headless via Task Scheduler.
"""

import asyncio
import json
import os
import re
import signal
import sys
import time
from pathlib import Path

try:
    import httpx
    from bleak import BleakClient, BleakScanner
    from bleak.exc import BleakError
except ImportError as _e:
    print(f"Missing dependency: {_e}")
    print("Run:  pip install bleak httpx")
    sys.exit(1)

# ── constants ──────────────────────────────────────────────────────────────────

DEVICE_NAME = "Claude Controller"
RX_CHAR_UUID = "4c41555a-4465-7669-6365-000000000002"
REQ_CHAR_UUID = "4c41555a-4465-7669-6365-000000000004"

POLL_INTERVAL = 60   # seconds between Anthropic API polls
TICK = 5             # seconds between connection-health checks
SCAN_TIMEOUT = 8.0   # BLE scan window (seconds)

# Claude Code CLI stores credentials the same way on Windows as on Linux.
CREDENTIALS_PATH = Path.home() / ".claude" / ".credentials.json"

# Config under %APPDATA% rather than ~/.config for Windows convention.
_appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
SAVED_ADDR_FILE = _appdata / "claude-usage-monitor" / "ble-address"

API_URL = "https://api.anthropic.com/v1/messages"
API_HEADERS_TEMPLATE = {
    "anthropic-version": "2023-06-01",
    "anthropic-beta": "oauth-2025-04-20",
    "Content-Type": "application/json",
    "User-Agent": "claude-code/2.1.5",
}
API_BODY = {
    "model": "claude-haiku-4-5-20251001",
    "max_tokens": 1,
    "messages": [{"role": "user", "content": "hi"}],
}

# ── logging ────────────────────────────────────────────────────────────────────

_log_file: "open | None" = None  # type: ignore[type-arg]


def log(msg: str) -> None:
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    if _log_file is not None:
        try:
            print(line, file=_log_file, flush=True)
        except OSError:
            pass


# ── token ──────────────────────────────────────────────────────────────────────

def _extract_access_token(blob: str) -> "str | None":
    """Pull accessToken out of a credentials JSON blob."""
    blob = blob.strip()
    if not blob:
        return None
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        # direct: {"accessToken": "..."}
        if isinstance(data.get("accessToken"), str):
            return data["accessToken"]
        # nested: {"claudeAiOauth": {"accessToken": "..."}}
        for v in data.values():
            if isinstance(v, dict) and isinstance(v.get("accessToken"), str):
                return v["accessToken"]
    m = re.search(r'"accessToken"\s*:\s*"([^"]+)"', blob)
    if m:
        return m.group(1)
    # Raw token with no JSON wrapper — accept if it looks plausible.
    if re.fullmatch(r"[A-Za-z0-9_\-.~+/=]{20,}", blob):
        return blob
    return None


def read_token() -> "str | None":
    try:
        raw = CREDENTIALS_PATH.read_text(encoding="utf-8")
    except OSError as e:
        log(f"Error reading credentials ({CREDENTIALS_PATH}): {e}")
        return None
    return _extract_access_token(raw)


# ── BLE address cache ──────────────────────────────────────────────────────────

def load_cached_address() -> "str | None":
    if not SAVED_ADDR_FILE.exists():
        return None
    addr = SAVED_ADDR_FILE.read_text(encoding="utf-8").strip()
    # Accept AA:BB:CC:DD:EE:FF (Windows/Linux) or CoreBluetooth UUID form.
    if re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", addr) or re.fullmatch(
        r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}", addr
    ):
        return addr
    log("Cached address malformed, discarding")
    SAVED_ADDR_FILE.unlink(missing_ok=True)
    return None


def save_address(addr: str) -> None:
    SAVED_ADDR_FILE.parent.mkdir(parents=True, exist_ok=True)
    SAVED_ADDR_FILE.write_text(addr, encoding="utf-8")


# ── BLE scan ───────────────────────────────────────────────────────────────────

async def scan_for_device() -> "str | None":
    log(f"Scanning for '{DEVICE_NAME}' ({SCAN_TIMEOUT}s)...")
    devices = await BleakScanner.discover(timeout=SCAN_TIMEOUT)
    for d in devices:
        if d.name == DEVICE_NAME:
            log(f"Found: {d.address}")
            return d.address
    return None


# ── API poll ───────────────────────────────────────────────────────────────────

async def poll_api(token: str) -> "dict | None":
    headers = dict(API_HEADERS_TEMPLATE)
    headers["Authorization"] = f"Bearer {token}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as http:
            resp = await http.post(API_URL, headers=headers, json=API_BODY)
    except httpx.HTTPError as e:
        log(f"API call failed: {e}")
        return None

    def hdr(name: str, default: str = "0") -> str:
        return resp.headers.get(name, default)

    now = time.time()

    def reset_minutes(reset_ts: str) -> int:
        try:
            r = float(reset_ts)
        except ValueError:
            return 0
        mins = (r - now) / 60.0
        return int(round(mins)) if mins > 0 else 0

    def pct(util: str) -> int:
        try:
            return int(round(float(util) * 100))
        except ValueError:
            return 0

    return {
        "s":  pct(hdr("anthropic-ratelimit-unified-5h-utilization")),
        "sr": reset_minutes(hdr("anthropic-ratelimit-unified-5h-reset")),
        "w":  pct(hdr("anthropic-ratelimit-unified-7d-utilization")),
        "wr": reset_minutes(hdr("anthropic-ratelimit-unified-7d-reset")),
        "st": hdr("anthropic-ratelimit-unified-5h-status", "unknown"),
        "ok": True,
    }


# ── BLE session ────────────────────────────────────────────────────────────────

class Session:
    def __init__(self, client: BleakClient) -> None:
        self.client = client
        self.refresh_requested = asyncio.Event()

    def _on_refresh(self, _char: object, _data: bytearray) -> None:
        log("Refresh requested by device")
        self.refresh_requested.set()

    async def setup_refresh_subscription(self) -> None:
        try:
            await self.client.start_notify(REQ_CHAR_UUID, self._on_refresh)
        except (BleakError, ValueError) as e:
            log(f"Refresh subscription unavailable: {e}")

    async def write_payload(self, payload: dict) -> bool:
        data = json.dumps(payload, separators=(",", ":")).encode()
        log(f"Sending: {data.decode()}")
        try:
            await self.client.write_gatt_char(RX_CHAR_UUID, data, response=False)
            return True
        except BleakError as e:
            log(f"Write failed: {e}")
            return False


async def connect_and_run(address: str, stop_event: asyncio.Event) -> bool:
    """Connect to address and poll until disconnected or stopped.

    Returns True if the session was used successfully (caller keeps the
    cached address), False if the connection itself failed (invalidate cache).
    """
    log(f"Connecting to {address}...")
    client = BleakClient(address)
    try:
        await client.connect()
    except (BleakError, asyncio.TimeoutError) as e:
        log(f"Connection failed: {e}")
        return False

    if not client.is_connected:
        log("Connection failed (not connected after connect())")
        return False

    log("Connected")
    session = Session(client)
    await session.setup_refresh_subscription()

    last_poll = 0.0
    used_successfully = False
    try:
        while client.is_connected and not stop_event.is_set():
            now = time.time()
            if session.refresh_requested.is_set() or (now - last_poll) >= POLL_INTERVAL:
                session.refresh_requested.clear()
                token = read_token()
                if not token:
                    log("No token; skipping poll")
                else:
                    payload = await poll_api(token)
                    if payload is not None and await session.write_payload(payload):
                        last_poll = time.time()
                        used_successfully = True
            try:
                await asyncio.wait_for(session.refresh_requested.wait(), timeout=TICK)
            except asyncio.TimeoutError:
                pass
    finally:
        try:
            await client.disconnect()
        except BleakError:
            pass

    log("Device disconnected" if not stop_event.is_set() else "Stopping")
    return used_successfully


# ── main ───────────────────────────────────────────────────────────────────────

async def main() -> None:
    stop_event = asyncio.Event()

    def _stop(*_args: object) -> None:
        log("Daemon stopping")
        stop_event.set()

    # Windows does not support SIGTERM or loop.add_signal_handler.
    # Wire SIGINT (Ctrl+C) and SIGBREAK (Ctrl+Break) via signal.signal.
    signal.signal(signal.SIGINT, _stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _stop)  # type: ignore[attr-defined]

    log("=== Claude Usage Tracker Daemon (BLE, Windows) ===")
    log(f"Credentials : {CREDENTIALS_PATH}")
    log(f"Address cache: {SAVED_ADDR_FILE}")
    log(f"Poll interval: {POLL_INTERVAL}s")

    backoff = 1
    while not stop_event.is_set():
        address = load_cached_address()
        if not address:
            address = await scan_for_device()
            if address:
                save_address(address)
            else:
                log(f"Device not found, retrying in {backoff}s...")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 60)
                continue

        ok = await connect_and_run(address, stop_event)
        if not ok:
            log("Invalidating cached address")
            SAVED_ADDR_FILE.unlink(missing_ok=True)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 60)
        else:
            backoff = 1

    log("Daemon stopped")


if __name__ == "__main__":
    # Parse --log-file argument before handing off to asyncio.
    global _log_file
    args = sys.argv[1:]
    if "--log-file" in args:
        idx = args.index("--log-file")
        if idx + 1 < len(args):
            log_path = args[idx + 1]
            try:
                _log_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
            except OSError as e:
                print(f"Warning: cannot open log file {log_path!r}: {e}", flush=True)

    # bleak's WinRT backend requires ProactorEventLoop (Python 3.8+ default on
    # Windows, but set explicitly for safety and forward-compatibility).
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
    finally:
        if _log_file is not None:
            _log_file.close()
