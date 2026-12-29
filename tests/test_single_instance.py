from __future__ import annotations

import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from orca_progress_tray import autostart, winproc
from orca_progress_tray.single_instance import (
    SingleInstanceLock,
    WakeEventWatcher,
    is_pid_running,
    read_pid,
    wake_event_name_for,
)


def _unique_mutex_name() -> str:
    return f"Local\\OrcaProgressTrayTest.{uuid.uuid4().hex}"


def test_single_instance_mutex_and_pid_file(tmp_path: Path) -> None:
    name = _unique_mutex_name()
    pid_path = tmp_path / "tray.pid"

    first = SingleInstanceLock(name, pid_path)
    assert first.acquire() is True
    assert first.held is True
    assert read_pid(pid_path) == os.getpid()
    assert is_pid_running(os.getpid()) is True

    second = SingleInstanceLock(name, pid_path)
    assert second.acquire() is False
    assert second.held is False
    assert "mutex" in second.last_error.lower()
    # The losing instance must not overwrite or delete the PID file.
    assert read_pid(pid_path) == os.getpid()

    first.release()
    assert first.held is False
    assert not pid_path.exists()

    third = SingleInstanceLock(name, pid_path)
    assert third.acquire() is True
    assert read_pid(pid_path) == os.getpid()
    third.release()


def test_stale_pid_file_is_overwritten_and_foreign_pid_file_is_kept(tmp_path: Path) -> None:
    name = _unique_mutex_name()
    pid_path = tmp_path / "tray.pid"
    pid_path.write_text("999999", encoding="utf-8")

    lock = SingleInstanceLock(name, pid_path)
    assert lock.acquire() is True
    assert read_pid(pid_path) == os.getpid()

    # If another process replaced the PID file while we hold the mutex, release
    # must not delete someone else's file.
    pid_path.write_text("999998", encoding="utf-8")
    lock.release()
    assert pid_path.exists()
    assert read_pid(pid_path) == 999998


def test_is_pid_running_detects_dead_pid() -> None:
    assert is_pid_running(0) is False
    assert is_pid_running(-1) is False
    assert is_pid_running(999999999) is False
    assert read_pid(Path("Z:/definitely/missing/tray.pid")) is None


def test_wake_event_signals_existing_instance_and_stops_watcher(tmp_path: Path) -> None:
    name = _unique_mutex_name()
    pid_path = tmp_path / "tray.pid"

    first = SingleInstanceLock(name, pid_path)
    assert first.acquire() is True
    assert first.wake_event_name == wake_event_name_for(name)
    assert first.wake_event_name == f"{name}.WakeEvent"
    assert first.wake_event_handle

    triggered = threading.Event()
    watcher = WakeEventWatcher(first.wake_event_handle, triggered.set)
    watcher.start()
    assert watcher.is_running is True

    second = SingleInstanceLock(name, pid_path)
    assert second.acquire() is False
    assert second.signal_existing_instance() is True
    assert triggered.wait(2.0) is True

    watcher.stop()
    assert watcher.is_running is False
    watcher.stop()  # idempotent

    first.release()
    assert first.wake_event_handle is None
    assert second.signal_existing_instance() is False


def test_wake_events_are_isolated_between_mutex_names(tmp_path: Path) -> None:
    name_a = _unique_mutex_name()
    name_b = _unique_mutex_name()
    lock_a = SingleInstanceLock(name_a, tmp_path / "a.pid")
    lock_b = SingleInstanceLock(name_b, tmp_path / "b.pid")
    assert lock_a.acquire() is True
    assert lock_b.acquire() is True

    triggered_a = threading.Event()
    triggered_b = threading.Event()
    watcher_a = WakeEventWatcher(lock_a.wake_event_handle, triggered_a.set)
    watcher_b = WakeEventWatcher(lock_b.wake_event_handle, triggered_b.set)
    watcher_a.start()
    watcher_b.start()
    try:
        second_a = SingleInstanceLock(name_a, tmp_path / "a.pid")
        assert second_a.acquire() is False
        assert second_a.signal_existing_instance() is True
        assert triggered_a.wait(2.0) is True
        assert triggered_b.wait(0.3) is False

        assert lock_b.signal_existing_instance() is True
        assert triggered_b.wait(2.0) is True
    finally:
        watcher_a.stop()
        watcher_b.stop()
        lock_a.release()
        lock_b.release()


def test_main_signals_existing_instance_and_returns_zero_without_qt(monkeypatch, tmp_path: Path) -> None:
    from orca_progress_tray import __main__ as entry

    monkeypatch.setenv("ORCA_PROGRESS_TRAY_STATE_DIR", str(tmp_path / "state"))
    signal_calls: list[str] = []

    class FakeLock:
        last_error = "another instance already owns the named mutex"
        pid_path = tmp_path / "state" / "tray.pid"

        def acquire(self) -> bool:
            return False

        def signal_existing_instance(self) -> bool:
            signal_calls.append("signaled")
            return True

    monkeypatch.setattr(entry, "SingleInstanceLock", lambda *a, **k: FakeLock())

    import PySide6.QtWidgets as qt_widgets

    def fail_if_created(*args, **kwargs):
        raise AssertionError("QApplication must not be created by a second instance")

    monkeypatch.setattr(qt_widgets, "QApplication", fail_if_created)
    assert entry.main() == 0
    assert signal_calls == ["signaled"]


def test_hidden_subprocess_wrapper_sets_no_window_flags(monkeypatch) -> None:
    captured: dict = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(winproc.subprocess, "run", fake_run)
    result = winproc.run_hidden(["orca", "bot", "item", "list", "--json"], timeout=4.0)
    assert result.returncode == 0
    assert captured["args"] == ["orca", "bot", "item", "list", "--json"]
    kwargs = captured["kwargs"]
    assert kwargs["timeout"] == 4.0
    assert kwargs["creationflags"] & 0x08000000 == 0x08000000
    assert kwargs["creationflags"] & winproc.CREATE_NO_WINDOW
    info = kwargs["startupinfo"]
    assert info is not None
    assert info.dwFlags & winproc.STARTF_USESHOWWINDOW
    assert info.wShowWindow == winproc.SW_HIDE
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["text"] is True
    assert kwargs["encoding"] == "utf-8"

    monkeypatch.setattr(winproc.subprocess, "Popen", lambda args, **kw: (captured.update(popen=kw) or "proc"))
    assert winproc.popen_hidden("cmd") == "proc"
    assert captured["popen"]["creationflags"] & 0x08000000 == 0x08000000
    assert captured["popen"]["startupinfo"].wShowWindow == winproc.SW_HIDE


def test_run_hidden_actually_executes_without_console() -> None:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    completed = winproc.run_hidden(
        [sys.executable, "-c", "import sys; print('hidden-ok-中文'); print('warn', file=sys.stderr)"],
        timeout=10.0,
        env=env,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "hidden-ok-中文"
    assert "warn" in completed.stderr


def test_autostart_query_and_toggle_use_hidden_runner(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_hidden(args, *, timeout=4.0, **kwargs):
        calls.append(list(args))
        script = " ".join(args)
        if "Get-ScheduledTask" in script:
            return SimpleNamespace(returncode=0, stdout="Ready\n", stderr="")
        if "uninstall-startup-task.ps1" in script:
            return SimpleNamespace(returncode=0, stdout="removed", stderr="")
        return SimpleNamespace(returncode=0, stdout="installed", stderr="")

    monkeypatch.setattr(autostart, "run_hidden", fake_hidden)
    state = autostart.query_autostart()
    assert state.installed is True
    assert state.enabled is True
    assert state.state == "Ready"
    assert autostart.is_autostart_enabled() is True
    assert calls and "Get-ScheduledTask" in " ".join(calls[0])

    calls.clear()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "install-startup-task.ps1").write_text("Write-Output 'installed'", encoding="utf-8")
    (scripts / "uninstall-startup-task.ps1").write_text("Write-Output 'removed'", encoding="utf-8")

    ok, message = autostart.set_autostart(True, scripts_dir=scripts)
    assert ok is True and "installed" in message
    assert calls and calls[0][-1].endswith("install-startup-task.ps1")
    assert "-File" in calls[0] and "-WindowStyle" in calls[0] and "Hidden" in calls[0]

    ok2, message2 = autostart.set_autostart(False, scripts_dir=scripts)
    assert ok2 is True and "removed" in message2
    assert calls[1][-1].endswith("uninstall-startup-task.ps1")


def test_autostart_handles_disabled_missing_and_failures(monkeypatch, tmp_path: Path) -> None:
    responses = [
        SimpleNamespace(returncode=0, stdout="Disabled\n", stderr=""),
        SimpleNamespace(returncode=0, stdout="", stderr=""),
        SimpleNamespace(returncode=0, stdout="Running\n", stderr=""),
    ]
    monkeypatch.setattr(autostart, "run_hidden", lambda *a, **k: responses.pop(0))
    disabled = autostart.query_autostart()
    assert disabled.installed is True and disabled.enabled is False
    missing = autostart.query_autostart()
    assert missing.installed is False and missing.enabled is False
    running = autostart.query_autostart()
    assert running.installed is True and running.enabled is True and running.state == "Running"

    monkeypatch.setattr(
        autostart,
        "run_hidden",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="access denied"),
    )
    ok, message = autostart.set_autostart(True, scripts_dir=tmp_path)
    assert ok is False
    assert "script missing" in message or "access denied" in message

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "install-startup-task.ps1").write_text("", encoding="utf-8")
    monkeypatch.setattr(
        autostart,
        "run_hidden",
        lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="access denied"),
    )
    ok, message = autostart.set_autostart(True, scripts_dir=scripts)
    assert ok is False and "access denied" in message


def test_no_direct_subprocess_calls_outside_winproc() -> None:
    """Guardrail: only winproc.py may call subprocess directly (no console flashes)."""

    source_root = Path(__file__).resolve().parents[1] / "src" / "orca_progress_tray"
    offenders = []
    for path in source_root.glob("*.py"):
        if path.name == "winproc.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "subprocess." in text or "import subprocess" in text:
            offenders.append(path.name)
    assert offenders == []
