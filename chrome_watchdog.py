"""Keep a user-launched Chrome with --remote-debugging-port alive.

Samsung session timeouts eventually close the Chrome window the user
started for CDP attach. This module pings the CDP endpoint on a loop
and re-launches Chrome (as a fully detached process) whenever it's
gone, so the automation side can keep attaching. The user still has
to sign back in once per respawn — we can't recover the session.

Config lives in app_settings (see mail/settings_db.py CDP_KEYS):

- cdp_watchdog_enabled: "1" to run, anything else to pause.
- cdp_port: port Chrome listens on (default 9333).
- cdp_chrome_path: full path to chrome.exe; blank = auto-detect.
- cdp_profile_dir: Chrome user-data-dir; blank = Chrome default profile.
- cdp_check_seconds: poll interval (default 15).

Status is written back to app_settings so the UI can show it:

- cdp_watchdog_last_check: ISO timestamp of the last poll.
- cdp_watchdog_last_status: "alive" | "respawned" | "paused" | "error: <detail>".
- cdp_watchdog_respawn_count: how many respawns since the dashboard started.
"""
from __future__ import annotations

import functools
import os
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

print = functools.partial(print, flush=True)  # noqa: A001

_DEFAULT_PORT = 9333
_DEFAULT_CHECK_SECONDS = 15
_CDP_PATH = "/json/version"

_thread: threading.Thread | None = None
_stop = threading.Event()
_respawn_count = 0


def _get_setting(key: str, default: str = "") -> str:
    try:
        from mail.settings_db import get_setting
        return get_setting(key, default)
    except Exception:
        return default


def _set_setting(key: str, value: str) -> None:
    try:
        from mail.settings_db import set_setting
        set_setting(key, value)
    except Exception:
        pass


def _bool(v: str) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


def _autodetect_chrome() -> str:
    """First existing chrome.exe on a Windows box."""
    candidates = [
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%LocalAppData%\Google\Chrome\Application\chrome.exe"),
    ]
    for p in candidates:
        if p and Path(p).exists():
            return p
    return ""


def _port_listening(port: int, timeout: float = 1.5) -> bool:
    """TCP-level liveness check — cheaper than an HTTP round-trip."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def _cdp_alive(port: int) -> bool:
    """Confirm CDP is actually answering, not just some other process on the port."""
    if not _port_listening(port):
        return False
    try:
        with urlopen(f"http://127.0.0.1:{port}{_CDP_PATH}", timeout=2.5) as resp:
            return resp.status == 200
    except (URLError, OSError, ValueError):
        return False


def _spawn_chrome(chrome_path: str, port: int, profile_dir: str) -> bool:
    args = [chrome_path, f"--remote-debugging-port={port}"]
    if profile_dir:
        Path(profile_dir).mkdir(parents=True, exist_ok=True)
        args.append(f"--user-data-dir={profile_dir}")
    # No --no-first-run / no automation flags here — user treats this as
    # their regular Chrome and signs in normally.
    try:
        # DETACHED_PROCESS so Chrome outlives the dashboard. CREATE_NEW_PROCESS_GROUP
        # stops Ctrl-C in the dashboard terminal from killing it.
        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        subprocess.Popen(
            args,
            creationflags=creationflags,
            close_fds=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
        return True
    except Exception as exc:
        _set_setting("cdp_watchdog_last_status", f"error: spawn failed ({exc})")
        print(f"[chrome-watchdog] spawn failed: {exc}")
        return False


def _tick() -> None:
    global _respawn_count

    now = datetime.now().isoformat(timespec="seconds")
    _set_setting("cdp_watchdog_last_check", now)

    if not _bool(_get_setting("cdp_watchdog_enabled", "0")):
        _set_setting("cdp_watchdog_last_status", "paused")
        return

    try:
        port = int((_get_setting("cdp_port", "") or str(_DEFAULT_PORT)).strip())
    except ValueError:
        _set_setting("cdp_watchdog_last_status", "error: bad cdp_port")
        return

    if _cdp_alive(port):
        _set_setting("cdp_watchdog_last_status", "alive")
        return

    chrome_path = (_get_setting("cdp_chrome_path", "") or "").strip() or _autodetect_chrome()
    if not chrome_path or not Path(chrome_path).exists():
        _set_setting("cdp_watchdog_last_status", "error: chrome.exe not found")
        print("[chrome-watchdog] chrome.exe not found — set cdp_chrome_path in Settings")
        return

    profile_dir = (_get_setting("cdp_profile_dir", "") or "").strip()
    print(f"[chrome-watchdog] CDP dead on {port} — relaunching {chrome_path}")
    if _spawn_chrome(chrome_path, port, profile_dir):
        _respawn_count += 1
        _set_setting("cdp_watchdog_respawn_count", str(_respawn_count))
        _set_setting("cdp_watchdog_last_status", "respawned")


def _loop() -> None:
    print("[chrome-watchdog] started")
    while not _stop.is_set():
        try:
            _tick()
        except Exception as exc:
            _set_setting("cdp_watchdog_last_status", f"error: {exc}")
            print(f"[chrome-watchdog] tick failed: {exc}")
        try:
            seconds = max(5, int((_get_setting("cdp_check_seconds", "") or str(_DEFAULT_CHECK_SECONDS)).strip()))
        except ValueError:
            seconds = _DEFAULT_CHECK_SECONDS
        _stop.wait(seconds)
    print("[chrome-watchdog] stopped")


def start() -> None:
    """Idempotent — safe to call from dashboard startup."""
    global _thread
    if _thread and _thread.is_alive():
        return
    _stop.clear()
    _thread = threading.Thread(target=_loop, daemon=True, name="chrome-watchdog")
    _thread.start()


def stop() -> None:
    _stop.set()
