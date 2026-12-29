"""Windows autostart integration for the tray's "开机自启" switch.

Two modes are supported:

* **Portable frozen exe** (``is_frozen()`` or explicit ``mode="registry"``):
  writes ``"<current exe>"`` to ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``
  under ``OrcaProgressTray`` with the standard library ``winreg`` module.
  0 external processes, no console flash, no administrator rights.
* **Developer source mode** (non-frozen or explicit ``mode="task"``):
  keeps the original Windows Scheduled Task (``Orca Progress Tray``) query and
  ``install-startup-task.ps1`` / ``uninstall-startup-task.ps1`` logic unchanged.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .paths import is_frozen
from .winproc import run_hidden

TASK_NAME = "Orca Progress Tray"
TASK_PATH = "\\"
RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE_NAME = "OrcaProgressTray"

try:  # pragma: no cover - imported for real on Windows, tests monkeypatch it
    import winreg as _winreg
except ImportError:  # pragma: no cover - non-Windows fallback
    _winreg = None

winreg: Any = _winreg


@dataclass
class AutostartState:
    installed: bool = False
    enabled: bool = False
    state: str = ""
    detail: str = ""


def _resolve_mode(mode: Optional[str] = None) -> str:
    if mode in ("registry", "task"):
        return str(mode)
    return "registry" if is_frozen() else "task"


def project_root() -> Path:
    """Best-effort project root for locating the install/uninstall scripts."""

    env_root = os.environ.get("ORCA_PROGRESS_TRAY_ROOT")
    if env_root:
        return Path(env_root)
    candidate = Path(__file__).resolve().parents[2]
    if (candidate / "scripts").is_dir():
        return candidate
    cwd = Path.cwd()
    if (cwd / "scripts").is_dir():
        return cwd
    return candidate


def powershell_exe() -> str:
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.exists() else "powershell.exe"


def current_exe_path() -> Path:
    return Path(sys.executable).resolve()


def _normalize_exe_path(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.normpath(text))
    except Exception:
        return text.lower()


# ---------------------------------------------------------------------------
# Registry mode (portable frozen exe)
# ---------------------------------------------------------------------------


def _query_registry_autostart() -> AutostartState:
    if winreg is None:
        return AutostartState(installed=False, enabled=False, detail="winreg unavailable")
    key = None
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ)
    except FileNotFoundError:
        return AutostartState(installed=False, enabled=False, state="", detail="")
    except OSError as exc:
        code = getattr(exc, "winerror", None)
        if code == 2:
            return AutostartState(installed=False, enabled=False, state="", detail="")
        return AutostartState(installed=False, enabled=False, detail=f"query failed: {exc}")
    try:
        try:
            raw, _value_type = winreg.QueryValueEx(key, RUN_VALUE_NAME)
        except FileNotFoundError:
            return AutostartState(installed=False, enabled=False, state="", detail="")
        except OSError as exc:
            code = getattr(exc, "winerror", None)
            if code == 2:
                return AutostartState(installed=False, enabled=False, state="", detail="")
            return AutostartState(installed=False, enabled=False, detail=f"query failed: {exc}")
    finally:
        try:
            winreg.CloseKey(key)
        except Exception:
            pass
    stored = str(raw or "")
    if not stored.strip():
        return AutostartState(installed=False, enabled=False, state="", detail="")
    current = str(current_exe_path())
    if _normalize_exe_path(stored) == _normalize_exe_path(current):
        return AutostartState(installed=True, enabled=True, state="Registry", detail="")
    return AutostartState(installed=True, enabled=False, state="RegistryMismatch", detail="")


def _set_registry_autostart(enabled: bool) -> tuple[bool, str]:
    if winreg is None:
        return False, "winreg unavailable"
    if enabled:
        quoted = f'"{current_exe_path()}"'
        key = None
        try:
            key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH)
            winreg.SetValueEx(key, RUN_VALUE_NAME, 0, winreg.REG_SZ, quoted)
            return True, quoted
        except OSError as exc:
            return False, f"registry write failed: {exc}"
        finally:
            if key is not None:
                try:
                    winreg.CloseKey(key)
                except Exception:
                    pass
    # Disable: remove the value; missing value/key still counts as success.
    key = None
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE)
    except FileNotFoundError:
        return True, "removed"
    except OSError as exc:
        code = getattr(exc, "winerror", None)
        if code == 2:
            return True, "removed"
        return False, f"registry open failed: {exc}"
    try:
        try:
            winreg.DeleteValue(key, RUN_VALUE_NAME)
        except FileNotFoundError:
            pass
        except OSError as exc:
            code = getattr(exc, "winerror", None)
            if code != 2:
                return False, f"registry delete failed: {exc}"
        return True, "removed"
    finally:
        try:
            winreg.CloseKey(key)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Scheduled Task mode (developer source checkout)
# ---------------------------------------------------------------------------


def _query_task_autostart(task_name: str = TASK_NAME, timeout: float = 4.0) -> AutostartState:
    """Read the real Scheduled Task state; never raises."""

    script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        f"$t = Get-ScheduledTask -TaskName '{task_name}' -TaskPath '\\' -ErrorAction SilentlyContinue "
        "| Select-Object -First 1; "
        "if ($null -ne $t -and $null -ne $t.State) { [Console]::Out.Write([string]$t.State) }"
    )
    try:
        completed = run_hidden(
            [powershell_exe(), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            timeout=timeout,
        )
    except Exception as exc:  # missing powerShell, timeout, ...
        return AutostartState(installed=False, enabled=False, detail=f"query failed: {exc}")
    output = (completed.stdout or "").strip()
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        return AutostartState(installed=False, enabled=False, detail=f"query rc={completed.returncode}: {detail}")
    state = output.splitlines()[0].strip() if output else ""
    installed = bool(state)
    enabled = installed and state.lower() != "disabled"
    return AutostartState(installed=installed, enabled=enabled, state=state, detail="")


def _set_task_autostart(
    enabled: bool,
    *,
    scripts_dir: Optional[Path | str] = None,
    timeout: float = 30.0,
) -> tuple[bool, str]:
    """Install or remove the ``Orca Progress Tray`` scheduled task."""

    scripts = Path(scripts_dir) if scripts_dir is not None else project_root() / "scripts"
    script_name = "install-startup-task.ps1" if enabled else "uninstall-startup-task.ps1"
    script_path = scripts / script_name
    if not script_path.is_file():
        return False, f"script missing: {script_path}"
    args = [
        powershell_exe(),
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
    ]
    try:
        completed = run_hidden(args, timeout=timeout)
    except Exception as exc:
        return False, f"failed to run {script_name}: {exc}"
    output = "\n".join(part.strip() for part in (completed.stdout, completed.stderr) if part and part.strip())
    if completed.returncode != 0:
        return False, output or f"{script_name} exited with {completed.returncode}"
    return True, output or ("installed" if enabled else "removed")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def query_autostart(
    task_name: str = TASK_NAME,
    timeout: float = 4.0,
    *,
    mode: Optional[str] = None,
) -> AutostartState:
    """Query autostart state using the registry (frozen) or scheduled task."""

    if _resolve_mode(mode) == "registry":
        return _query_registry_autostart()
    return _query_task_autostart(task_name, timeout)


def is_autostart_enabled(task_name: str = TASK_NAME, *, mode: Optional[str] = None) -> bool:
    return query_autostart(task_name, mode=mode).enabled


def set_autostart(
    enabled: bool,
    *,
    scripts_dir: Optional[Path | str] = None,
    timeout: float = 30.0,
    mode: Optional[str] = None,
) -> tuple[bool, str]:
    """Enable or disable autostart in the mode matching the current runtime."""

    if _resolve_mode(mode) == "registry":
        return _set_registry_autostart(bool(enabled))
    return _set_task_autostart(bool(enabled), scripts_dir=scripts_dir, timeout=timeout)
