"""Single-instance guard: Windows named mutex plus a best-effort PID file."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from pathlib import Path
from typing import Callable, Optional

from .paths import local_state_dir
from .state_io import atomic_write_text

DEFAULT_MUTEX_NAME = "Local\\OrcaProgressTray.SingleInstance.v1"
MUTEX_ENV_VAR = "ORCA_PROGRESS_TRAY_MUTEX"
ERROR_ALREADY_EXISTS = 183
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
EVENT_MODIFY_STATE = 0x0002
WAIT_OBJECT_0 = 0x00000000
INFINITE = 0xFFFFFFFF

if os.name == "nt":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.CreateMutexW.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.CreateEventW.argtypes = [
        wintypes.LPVOID,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    _kernel32.CreateEventW.restype = wintypes.HANDLE
    _kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _kernel32.OpenEventW.restype = wintypes.HANDLE
    _kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    _kernel32.SetEvent.restype = wintypes.BOOL
    _kernel32.WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.WaitForMultipleObjects.restype = wintypes.DWORD
else:  # pragma: no cover - the project targets Windows
    _kernel32 = None


def wake_event_name_for(mutex_name: str) -> str:
    """Return the named Win32 event paired with *mutex_name*."""

    return f"{mutex_name}.WakeEvent"


def signal_wake_event(event_name: str) -> bool:
    """Best-effort wake-up signal for an already running instance."""

    if os.name != "nt" or _kernel32 is None:
        return False
    handle = _kernel32.OpenEventW(EVENT_MODIFY_STATE, False, event_name)
    if not handle:
        return False
    try:
        return bool(_kernel32.SetEvent(handle))
    finally:
        _kernel32.CloseHandle(handle)


def default_mutex_name() -> str:
    override = (os.environ.get(MUTEX_ENV_VAR) or "").strip()
    return override or DEFAULT_MUTEX_NAME


def default_pid_path() -> Path:
    return local_state_dir() / "tray.pid"


def read_pid(pid_path: Path | str) -> Optional[int]:
    try:
        raw = Path(pid_path).read_text(encoding="utf-8").strip()
        return int(raw) if raw else None
    except (OSError, ValueError):
        return None


def is_pid_running(pid: int) -> bool:
    """Return True if a process with *pid* is currently alive."""

    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # Access denied still means the process exists.
        return ctypes.get_last_error() == 5
    try:
        code = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        _kernel32.CloseHandle(handle)


class SingleInstanceLock:
    """Acquire once per user session; keep the mutex handle until release."""

    def __init__(
        self,
        mutex_name: str | None = None,
        pid_path: Path | str | None = None,
    ) -> None:
        self.mutex_name = mutex_name if mutex_name else default_mutex_name()
        self.pid_path = Path(pid_path) if pid_path is not None else default_pid_path()
        self.wake_event_name = wake_event_name_for(self.mutex_name)
        self._mutex_handle: Optional[int] = None
        self._wake_event_handle: Optional[int] = None
        self._held = False
        self._lock_file = None
        self.last_error: str = ""

    @property
    def held(self) -> bool:
        return self._held

    @property
    def wake_event_handle(self) -> Optional[int]:
        return self._wake_event_handle

    def signal_existing_instance(self) -> bool:
        """Signal the wake event owned by the running instance, if any."""

        return signal_wake_event(self.wake_event_name)

    def acquire(self) -> bool:
        if self._held:
            return True
        self.last_error = ""
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)

        if os.name == "nt":
            handle = _kernel32.CreateMutexW(None, True, self.mutex_name)
            last_error = ctypes.get_last_error()
            if not handle:
                self.last_error = f"CreateMutexW failed (winerror={last_error})"
                return False
            if last_error == ERROR_ALREADY_EXISTS:
                _kernel32.CloseHandle(handle)
                self.last_error = "another instance already owns the named mutex"
                return False
            self._mutex_handle = int(handle)
            try:
                wake_handle = _kernel32.CreateEventW(None, False, False, self.wake_event_name)
                self._wake_event_handle = int(wake_handle) if wake_handle else None
            except Exception:
                self._wake_event_handle = None
            self._write_pid_file()
            self._held = True
            return True

        # Non-Windows fallback (not used in production): exclusive PID file.
        try:
            import msvcrt  # type: ignore

            lock_file = open(self.pid_path, "a+", encoding="utf-8")
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            lock_file.seek(0)
            lock_file.truncate()
            lock_file.write(str(os.getpid()))
            lock_file.flush()
            self._lock_file = lock_file
            self._held = True
            return True
        except Exception as exc:  # pragma: no cover
            self.last_error = str(exc)
            return False

    def _write_pid_file(self) -> None:
        if not atomic_write_text(self.pid_path, str(os.getpid()), encoding="utf-8"):
            try:
                self.pid_path.write_text(str(os.getpid()), encoding="utf-8")
            except OSError:
                pass

    def release(self) -> None:
        if not self._held:
            return
        self._held = False
        if os.name == "nt":
            if self._wake_event_handle:
                _kernel32.CloseHandle(self._wake_event_handle)
                self._wake_event_handle = None
            if self._mutex_handle:
                _kernel32.CloseHandle(self._mutex_handle)
                self._mutex_handle = None
            # Only remove the PID file if it still belongs to this process.
            if read_pid(self.pid_path) == os.getpid():
                try:
                    self.pid_path.unlink(missing_ok=True)
                except OSError:
                    pass
        else:  # pragma: no cover
            if self._lock_file is not None:
                try:
                    self._lock_file.close()
                except OSError:
                    pass
                self._lock_file = None
            try:
                self.pid_path.unlink(missing_ok=True)
            except OSError:
                pass

    def __enter__(self) -> "SingleInstanceLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class WakeEventWatcher:
    """Wait on a Win32 named wake event without polling or Qt dependencies."""

    def __init__(
        self,
        wake_event_handle: Optional[int],
        on_wake: Callable[[], None],
    ) -> None:
        self.wake_event_handle = wake_event_handle
        self._on_wake = on_wake
        self._stop_handle: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def start(self) -> None:
        if os.name != "nt" or _kernel32 is None:
            return
        if not self.wake_event_handle:
            return
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            stop_handle = _kernel32.CreateEventW(None, True, False, None)
            if not stop_handle:
                return
            self._stop_handle = int(stop_handle)
            thread = threading.Thread(
                target=self._wait_loop,
                args=(self._stop_handle, int(self.wake_event_handle)),
                name="orca-wake-event-watcher",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def _wait_loop(self, stop_handle: int, wake_handle: int) -> None:
        try:
            handles = (wintypes.HANDLE * 2)(stop_handle, wake_handle)
        except Exception:
            return
        while True:
            try:
                result = _kernel32.WaitForMultipleObjects(2, handles, False, INFINITE)
            except Exception:
                break
            if result == WAIT_OBJECT_0:
                break
            if result == WAIT_OBJECT_0 + 1:
                try:
                    self._on_wake()
                except Exception:
                    pass
                continue
            # WAIT_FAILED / WAIT_ABANDONED / unexpected: stop instead of busy-looping.
            break

    def stop(self, timeout: float = 1.5) -> None:
        with self._state_lock:
            stop_handle = self._stop_handle
            thread = self._thread
            self._stop_handle = None
        if stop_handle is None:
            return
        try:
            if os.name == "nt" and _kernel32 is not None:
                _kernel32.SetEvent(stop_handle)
        except Exception:
            pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        try:
            if os.name == "nt" and _kernel32 is not None:
                _kernel32.CloseHandle(stop_handle)
        except Exception:
            pass


if __name__ == "__main__":  # tiny diagnostics entry point
    lock = SingleInstanceLock()
    print("held" if lock.acquire() else f"not acquired: {lock.last_error} | pid={read_pid(lock.pid_path)}")
    if lock.held:
        lock.release()
    sys.exit(0)
