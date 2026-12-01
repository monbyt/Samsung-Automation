"""Keep Windows awake and unlocked while the mail scheduler runs.

Mail jobs drive a native Save As dialog with SendKeys (see win_save_as.py).
That whole GUI-automation path dies the moment Windows locks the session or
powers off the display: SetForegroundWindow silently fails on the secure
desktop, and SendKeys keystrokes get dropped by the Windows input queue.
Nothing in the Playwright layer notices — the download just never appears.

This module guards against that:

* prevent_sleep()    — SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                       | ES_DISPLAY_REQUIRED). While the scheduler process is
                       alive, Windows will not sleep or power off the display.
* nudge_input()      — SendInput with a zero-delta MOUSEEVENTF_MOVE. Resets the
                       idle timer so the inactivity lock / screensaver stay off.
                       Zero delta = no visible cursor movement if a human is
                       already using the box.
* is_session_locked() — true when the foreground window belongs to LogonUI.exe
                       or LockApp.exe; used to fail fast instead of SendKeys-ing
                       into the void.
* clear_profile_locks() — delete stale Chrome SingletonLock/Cookie/Socket files
                       left behind by a Chrome that didn't exit cleanly (lock
                       screen killed it mid-run); otherwise the next Playwright
                       launch_persistent_context hangs.

Every function is a no-op on non-Windows so imports stay clean during tests.
"""
from __future__ import annotations

import os
import sys


_IS_WIN = sys.platform == "win32"


# ── SetThreadExecutionState ────────────────────────────────────────────────
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def prevent_sleep() -> bool:
    """Tell Windows not to sleep or blank the display while this process runs.

    Call once at scheduler startup. The flag is sticky until the process
    exits (ES_CONTINUOUS) or clear_sleep_prevention() is called.
    """
    if not _IS_WIN:
        return False
    try:
        import ctypes

        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
        rc = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return rc != 0
    except Exception as e:
        print(f"[awake] prevent_sleep failed: {e}", flush=True)
        return False


def clear_sleep_prevention() -> None:
    if not _IS_WIN:
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:
        pass


# ── SendInput (zero-delta mouse move keeps the session unlocked) ──────────
_INPUT_MOUSE = 0
_MOUSEEVENTF_MOVE = 0x0001


def nudge_input() -> bool:
    """Send one 0-pixel mouse move to defeat the idle lock timer.

    Call periodically (every tick is cheap). A zero delta is invisible to any
    human sitting at the machine but still counts as input, resetting the
    idle counter that triggers the lock screen / screensaver.
    """
    if not _IS_WIN:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class _MOUSEINPUT(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wintypes.ULONG)),
            ]

        class _INPUT_UNION(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT)]

        class _INPUT(ctypes.Structure):
            _anonymous_ = ("u",)
            _fields_ = [("type", wintypes.DWORD), ("u", _INPUT_UNION)]

        evt = _INPUT()
        evt.type = _INPUT_MOUSE
        evt.mi = _MOUSEINPUT(0, 0, 0, _MOUSEEVENTF_MOVE, 0, None)
        user32 = ctypes.windll.user32
        user32.SendInput.argtypes = [
            wintypes.UINT,
            ctypes.POINTER(_INPUT),
            ctypes.c_int,
        ]
        user32.SendInput.restype = wintypes.UINT
        sent = user32.SendInput(1, ctypes.byref(evt), ctypes.sizeof(evt))
        return sent == 1
    except Exception as e:
        print(f"[awake] nudge_input failed: {e}", flush=True)
        return False


# ── Session-lock detection ─────────────────────────────────────────────────
_LOCK_EXES = {"logonui.exe", "lockapp.exe"}


def is_session_locked() -> bool:
    """True when the foreground window belongs to the Windows lock/sign-in UI.

    SendKeys / SetForegroundWindow can't reach normal apps while LogonUI.exe
    or LockApp.exe owns the foreground. Detecting that up front lets the
    scheduler skip the mail tick with a clear message instead of timing out
    inside Save As.
    """
    if not _IS_WIN:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        psapi.GetModuleBaseNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.HMODULE,
            wintypes.LPWSTR,
            wintypes.DWORD,
        ]
        psapi.GetModuleBaseNameW.restype = wintypes.DWORD

        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            # No foreground window at all usually means the secure desktop
            # (locked / UAC). Treat as locked.
            return True

        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value
        )
        if not h:
            # Access denied for a process we can't query is almost always a
            # system-owned LogonUI / LockApp running on the secure desktop.
            return True
        try:
            buf = ctypes.create_unicode_buffer(260)
            psapi.GetModuleBaseNameW(h, None, buf, 260)
            name = (buf.value or "").lower()
        finally:
            kernel32.CloseHandle(h)

        return name in _LOCK_EXES
    except Exception as e:
        print(f"[awake] is_session_locked failed: {e}", flush=True)
        return False


# ── Chrome profile lock cleanup ────────────────────────────────────────────
_SINGLETON_FILES = (
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "lockfile",
    "parent.lock",
)


def clear_profile_locks(profile_dir: str) -> int:
    """Remove stale Chrome profile locks left by a crashed / killed Chrome.

    Playwright's launch_persistent_context will hang indefinitely waiting for
    a ghost Chrome if these files survive from the previous run — which is
    exactly what happens when the session locks mid-mail-job and the next
    scheduled tick tries to reopen the same profile.
    """
    if not profile_dir or not os.path.isdir(profile_dir):
        return 0
    removed = 0
    for name in _SINGLETON_FILES:
        path = os.path.join(profile_dir, name)
        try:
            if os.path.exists(path) or os.path.islink(path):
                try:
                    os.remove(path)
                    removed += 1
                except OSError:
                    try:
                        os.unlink(path)
                        removed += 1
                    except OSError:
                        pass
        except Exception:
            pass
    return removed
