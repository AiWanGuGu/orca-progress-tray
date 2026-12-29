"""Open Orca at a specific Bot item or restore its desktop window.

Orca registers the ``orca://`` URI scheme and accepts bot-item deep links of
the form ``orca://bot/<botId>?botItem=<number>``.  When the scheme or deep
link is unavailable, the tray conservatively restores and focuses the existing
Orca window (or launches Orca) instead of failing silently.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from .paths import resolve_orca_cli

_SAFE_BOT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MAX_BOT_ITEM_NUMBER = 9_999_999_999


def build_orca_item_deep_link(bot_id: str, item_number: Optional[int] = None) -> Optional[str]:
    """Return ``orca://bot/<botId>?botItem=<n>`` for a specific Bot item.

    Matches Orca 1.4.x's renderer parser exactly: botId is the bot UUID
    (``[A-Za-z0-9_-]{1,128}``) and botItem is the positive integer item number
    (``[1-9]\\d{0,9}``), not the item UUID.
    """

    bid = str(bot_id or "").strip()
    if not bid or not _SAFE_BOT_ID_RE.match(bid):
        return None
    uri = f"orca://bot/{quote(bid, safe='._-')}"
    if item_number is not None:
        try:
            number = int(item_number)
        except (TypeError, ValueError):
            number = 0
        if 1 <= number <= _MAX_BOT_ITEM_NUMBER:
            uri += f"?botItem={number}"
    return uri


@dataclass
class OpenItemResult:
    ok: bool
    method: str  # deep-link | focus-window | launch-orca | failed
    message: str
    uri: str = ""


def _open_uri(uri: str) -> bool:
    """Ask the OS to open an ``orca://`` URI; return True when accepted."""

    try:
        if os.name == "nt":
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            result = shell32.ShellExecuteW(None, "open", uri, None, None, 5)
            return int(result or 0) > 32
        return bool(webbrowser.open(uri))
    except Exception:
        return False


def _candidate_orca_executables() -> list[str]:
    candidates: list[str] = []
    env_path = (os.environ.get("ORCA_APP_PATH") or "").strip().strip('"')
    if env_path:
        candidates.append(env_path)
    local_appdata = os.environ.get("LOCALAPPDATA") or ""
    if local_appdata:
        candidates.append(str(Path(local_appdata) / "Programs" / "orca" / "Orca.exe"))
    cli = resolve_orca_cli()
    if cli:
        cli_path = Path(cli)
        # .../resources/bin/orca.exe -> sibling app executable at install root.
        for parent in list(cli_path.parents)[:3]:
            for name in ("Orca.exe", "orca.exe"):
                candidates.append(str(parent / name))
    for name in ("Orca.exe", "orca.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    seen: set[str] = set()
    usable: list[str] = []
    for candidate in candidates:
        key = candidate.lower()
        if key in seen:
            continue
        seen.add(key)
        try:
            if Path(candidate).is_file():
                usable.append(candidate)
        except OSError:
            continue
    return usable


def _launch_orca(uri: Optional[str] = None) -> bool:
    """Start Orca (optionally forwarding the item deep link)."""

    for exe in _candidate_orca_executables():
        try:
            if os.name == "nt":
                shell32 = ctypes.windll.shell32
                shell32.ShellExecuteW.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_wchar_p,
                    ctypes.c_int,
                ]
                shell32.ShellExecuteW.restype = ctypes.c_void_p
                result = shell32.ShellExecuteW(
                    None, "open", exe, uri if uri else None, None, 5
                )
                if int(result or 0) > 32:
                    return True
            elif uri and webbrowser.open(uri):
                return True
        except Exception:
            continue
    return False


def _focus_orca_window() -> bool:
    """Restore (if minimized) and foreground the top-level Orca.exe window."""

    if os.name != "nt":
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SW_RESTORE = 9
        SW_SHOW = 5
        SWP_NOSIZE = 0x0001
        SWP_NOMOVE = 0x0002
        SWP_SHOWWINDOW = 0x0040
        HWND_TOPMOST = ctypes.c_void_p(-1)
        HWND_NOTOPMOST = ctypes.c_void_p(-2)

        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetActiveWindow.argtypes = [wintypes.HWND]
        user32.SetActiveWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        candidates: list[tuple[int, int]] = []

        def is_orca_process(pid: int) -> bool:
            if pid <= 0:
                return False
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return False
            try:
                size = wintypes.DWORD(1024)
                buffer = ctypes.create_unicode_buffer(1024)
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                    return False
                return Path(buffer.value).name.lower() == "orca.exe"
            finally:
                kernel32.CloseHandle(handle)

        enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )

        def enum_callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                if user32.GetWindowTextLengthW(hwnd) <= 0:
                    return True
                pid = wintypes.DWORD(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if not is_orca_process(int(pid.value)):
                    return True
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return True
                area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
                if area > 0:
                    candidates.append((area, int(hwnd)))
            except Exception:
                pass
            return True

        callback = enum_proc(enum_callback)
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows(callback, 0)
        if not candidates:
            return False
        candidates.sort(reverse=True)
        hwnd = candidates[0][1]

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        else:
            user32.ShowWindow(hwnd, SW_SHOW)

        foreground = user32.GetForegroundWindow()
        current_tid = int(kernel32.GetCurrentThreadId())
        foreground_tid = (
            int(user32.GetWindowThreadProcessId(foreground, None)) if foreground else 0
        )
        attached = False
        if foreground_tid and foreground_tid != current_tid:
            attached = bool(user32.AttachThreadInput(current_tid, foreground_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetActiveWindow(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(current_tid, foreground_tid, False)

        flags = SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception:
        return False


def open_orca_item(bot_id: str = "", item_number: Optional[int] = None) -> OpenItemResult:
    """Open the exact Orca item via deep link, else restore/focus Orca."""

    uri = build_orca_item_deep_link(bot_id, item_number) or ""
    if uri and _open_uri(uri):
        # The URI is owned by Orca's single-instance handler, which reveals the
        # exact item view in the right sidebar.  Still restore/foreground the
        # existing window afterwards so a minimized Orca never stays behind.
        _focus_orca_window()
        target = f" #{int(item_number)}" if item_number else ""
        return OpenItemResult(
            True,
            "deep-link",
            f"已唤起 Orca 并定位到条目{target}".strip(),
            uri,
        )
    if _focus_orca_window():
        return OpenItemResult(
            True,
            "focus-window",
            "已还原并置顶 Orca 窗口，请在「待你拍板 / Needs you」或「待办」中点击对应条目",
            uri,
        )
    if _launch_orca(uri or None):
        return OpenItemResult(
            True,
            "launch-orca",
            "已启动 Orca，请在「待你拍板 / Needs you」或「待办」中点击对应条目",
            uri,
        )
    return OpenItemResult(
        False,
        "failed",
        "未能唤起 Orca，请确认本机已安装 Orca 桌面端",
        uri,
    )
