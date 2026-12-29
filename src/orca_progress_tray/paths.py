"""Runtime path helpers shared by source-mode and PyInstaller builds.

The tray is designed to run both from a developer checkout and from a green
portable Windows executable.  All writable state defaults to
``%LOCALAPPDATA%\\orca-progress-tray`` and can be redirected with
``ORCA_PROGRESS_TRAY_STATE_DIR`` for isolated tests or portable setups.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Optional

APP_STATE_DIR_NAME = "orca-progress-tray"


def is_frozen() -> bool:
    """Return True when running from a PyInstaller (or similar) bundle."""

    return bool(getattr(sys, "frozen", False))


def app_dir() -> Path:
    """Return the application directory (frozen exe dir or project root)."""

    if is_frozen():
        return Path(sys.executable).resolve().parent
    env_root = os.environ.get("ORCA_PROGRESS_TRAY_ROOT")
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parents[2]


def local_state_dir() -> Path:
    """Return the root directory for the tray's own local state files."""

    override = (os.environ.get("ORCA_PROGRESS_TRAY_STATE_DIR") or "").strip()
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_STATE_DIR_NAME


def _prefer_exe_over_script(path: str) -> str:
    """Upgrade a ``.cmd``/``.bat`` hit to a sibling ``.exe`` when present."""

    candidate = Path(path)
    if candidate.suffix.lower() in (".cmd", ".bat"):
        sibling = candidate.with_suffix(".exe")
        if sibling.is_file():
            return str(sibling)
    return path


def resolve_orca_cli(explicit: Optional[str] = None) -> Optional[str]:
    """Locate a usable Orca CLI executable without ever raising.

    Resolution order:
      1. an explicit custom path (anything other than the default ``"orca"``);
      2. ``ORCA_CLI_PATH`` when it points to a real file;
      3. ``PATH`` with strict ``orca.exe`` > ``orca.cmd`` > ``orca`` precedence;
      4. common Windows install locations;
      5. ``None`` when no CLI is installed.
    """

    if explicit:
        value = str(explicit).strip().strip('"')
        if value and value.lower() != "orca":
            path = Path(value)
            if path.is_file():
                return str(path)
            found = shutil.which(value)
            if found:
                return _prefer_exe_over_script(found)
            return None

    env_path = (os.environ.get("ORCA_CLI_PATH") or "").strip().strip('"')
    if env_path and Path(env_path).is_file():
        return env_path

    for name in ("orca.exe", "orca.cmd", "orca"):
        found = shutil.which(name)
        if found:
            return _prefer_exe_over_script(found)

    local_appdata = os.environ.get("LOCALAPPDATA") or ""
    program_files = os.environ.get("ProgramFiles") or ""
    program_files_x86 = os.environ.get("ProgramFiles(x86)") or ""
    user_profile = os.environ.get("USERPROFILE") or ""

    candidates: list[Path] = []
    if local_appdata:
        local_programs = Path(local_appdata) / "Programs" / "orca"
        candidates.extend(
            [
                local_programs / "resources" / "bin" / "orca.exe",
                local_programs / "resources" / "bin" / "orca.cmd",
                local_programs / "orca.exe",
            ]
        )
    if program_files:
        candidates.append(Path(program_files) / "orca" / "resources" / "bin" / "orca.exe")
    if program_files_x86:
        candidates.append(Path(program_files_x86) / "orca" / "resources" / "bin" / "orca.exe")
    if user_profile:
        candidates.append(Path(user_profile) / ".local" / "bin" / "orca.exe")

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None
