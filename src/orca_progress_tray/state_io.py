"""Shared atomic file writes and ``settings.json`` persistence helpers.

All JSON/state writes go through a uniquely named temporary file
(``<name>.tmp.<pid>.<tid>.<random>``) and ``os.replace`` so concurrent calls
from the collector thread, probe worker and summary worker can never collide
on the same ``.tmp`` path (which causes ``PermissionError`` / ``FileNotFoundError``
on Windows).  Any leftover temporary file is removed on failure.

``settings.json`` is shared by :mod:`prober` (``auto_probe``) and
:mod:`summarizer` (``step_summary_enabled``); both must merge their key into the
existing JSON object while preserving every unknown key.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

from .paths import local_state_dir

_SETTINGS_LOCK = threading.RLock()


def unique_temp_path(path: Path | str) -> Path:
    """Return a collision-free sibling temporary path for *path*."""

    target = Path(path)
    token = f"{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}"
    return target.with_name(f"{target.name}.tmp.{token}")


def atomic_write_text(
    path: Path | str,
    text: str,
    *,
    encoding: str = "utf-8",
) -> bool:
    """Atomically replace *path* with *text*; never raises ``OSError``."""

    target = Path(path)
    tmp = unique_temp_path(target)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding=encoding)
        os.replace(tmp, target)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def atomic_write_json(path: Path | str, payload: Any, *, indent: Optional[int] = 2) -> bool:
    """Serialize *payload* as UTF-8 JSON and atomically replace *path*."""

    try:
        text = json.dumps(payload, ensure_ascii=False, indent=indent)
    except (TypeError, ValueError):
        return False
    return atomic_write_text(path, text, encoding="utf-8")


def settings_path() -> Path:
    """Resolve ``settings.json`` honoring ``ORCA_PROGRESS_TRAY_SETTINGS_PATH``."""

    env_path = (os.environ.get("ORCA_PROGRESS_TRAY_SETTINGS_PATH") or "").strip()
    if env_path:
        return Path(env_path)
    return local_state_dir() / "settings.json"


def read_settings(path: Optional[Path | str] = None) -> dict[str, Any]:
    """Read the settings object; missing/corrupt/non-object files yield ``{}``."""

    target = Path(path) if path is not None else settings_path()
    try:
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def update_settings(
    updates: dict[str, Any],
    *,
    path: Optional[Path | str] = None,
) -> bool:
    """Merge *updates* into the on-disk settings object under a process lock.

    Unknown/existing keys (including keys owned by other modules) are always
    preserved.  Uses a unique temporary file + ``os.replace`` for the write.
    """

    target = Path(path) if path is not None else settings_path()
    with _SETTINGS_LOCK:
        payload = read_settings(target)
        payload.update(updates)
        return atomic_write_json(target, payload)


__all__ = [
    "atomic_write_json",
    "atomic_write_text",
    "read_settings",
    "settings_path",
    "unique_temp_path",
    "update_settings",
]
