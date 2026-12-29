"""Subprocess helpers that never flash a console window on Windows.

Every external command in this project (CLI fallback, scheduled-task queries
and installation scripts) goes through :func:`run_hidden` or
:func:`popen_hidden`.  Both force ``CREATE_NO_WINDOW`` and a hidden
``STARTUPINFO`` so the 5 second refresh loop and tray menu actions never show
a black console window.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any, Mapping, Sequence

# 0x08000000 on Windows; keep the literal visible for clarity and tests.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
STARTF_USESHOWWINDOW = 0x00000001
SW_HIDE = 0


def hidden_startupinfo() -> Any:
    """Return a ``STARTUPINFO`` that requests a hidden window on Windows."""

    if os.name != "nt":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= STARTF_USESHOWWINDOW
    info.wShowWindow = SW_HIDE
    return info


def hidden_kwargs() -> dict[str, Any]:
    """Keyword arguments shared by every hidden subprocess call."""

    if os.name == "nt":
        return {
            "creationflags": CREATE_NO_WINDOW,
            "startupinfo": hidden_startupinfo(),
        }
    return {}


def run_hidden(
    args: Sequence[str] | str,
    *,
    timeout: float = 4.0,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a command silently and capture UTF-8 text output."""

    kwargs = hidden_kwargs()
    return subprocess.run(
        list(args) if not isinstance(args, str) else args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        check=check,
        **kwargs,
    )


def popen_hidden(
    args: Sequence[str] | str,
    *,
    cwd: str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.Popen[Any]:
    """Start a background process without a console window."""

    kwargs = hidden_kwargs()
    return subprocess.Popen(
        list(args) if not isinstance(args, str) else args,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=cwd,
        env=dict(env) if env is not None else None,
        **kwargs,
    )
