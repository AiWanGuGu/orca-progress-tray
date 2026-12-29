"""Portability, de-identification and packaging-adjacent behavior tests (v1.1).

These tests never touch the real Windows registry or the owner's live state
directory: registry access is mocked, state paths are redirected via
``ORCA_PROGRESS_TRAY_STATE_DIR`` and all Orca data lives under ``tmp_path``.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from orca_progress_tray import autostart, paths, prober, single_instance, tray_app
from orca_progress_tray.collector import Collector
from orca_progress_tray.eta import classify_task, default_profile_path
from orca_progress_tray.floating_window import FloatingPanel
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.prober import PROBE_TEXT, Prober
from orca_progress_tray.single_instance import DEFAULT_MUTEX_NAME, SingleInstanceLock

from conftest import FakeOrca


def _isolate_cli_env(monkeypatch, tmp_path: Path) -> None:
    for key in (
        "ORCA_CLI_PATH",
        "ORCA_PROGRESS_TRAY_STATE_DIR",
        "PATH",
        "PATHEXT",
        "LOCALAPPDATA",
        "APPDATA",
        "ProgramFiles",
        "ProgramFiles(x86)",
        "USERPROFILE",
    ):
        monkeypatch.delenv(key, raising=False)
    empty = tmp_path / "empty-env"
    for name in ("local", "program-files", "program-files-x86", "profile"):
        (empty / name).mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PATH", str(empty / "no-path"))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("LOCALAPPDATA", str(empty / "local"))
    monkeypatch.setenv("APPDATA", str(empty / "appdata"))
    monkeypatch.setenv("ProgramFiles", str(empty / "program-files"))
    monkeypatch.setenv("ProgramFiles(x86)", str(empty / "program-files-x86"))
    monkeypatch.setenv("USERPROFILE", str(empty / "profile"))


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# 1. resolve_orca_cli()
# ---------------------------------------------------------------------------


def test_resolve_orca_cli_precedence_and_fallbacks(tmp_path: Path, monkeypatch) -> None:
    _isolate_cli_env(monkeypatch, tmp_path)

    # No CLI anywhere → None (never raises).
    assert paths.resolve_orca_cli() is None

    # PATH: .exe in a later directory still beats .cmd in an earlier directory.
    cmd_dir = tmp_path / "bin-cmd"
    exe_dir = tmp_path / "bin-exe"
    _touch(cmd_dir / "orca.cmd")
    exe = _touch(exe_dir / "orca.exe")
    monkeypatch.setenv("PATH", f"{cmd_dir};{exe_dir}")
    assert paths.resolve_orca_cli() == str(exe)

    # Only .cmd on PATH → .cmd is returned when no sibling .exe exists.
    only_cmd_dir = tmp_path / "only-cmd"
    only_cmd = _touch(only_cmd_dir / "orca.cmd")
    monkeypatch.setenv("PATH", str(only_cmd_dir))
    assert paths.resolve_orca_cli() == str(only_cmd)

    # Same directory contains both: .exe wins for zero console flashes.
    both_dir = tmp_path / "both"
    _touch(both_dir / "orca.cmd")
    both_exe = _touch(both_dir / "orca.exe")
    monkeypatch.setenv("PATH", str(both_dir))
    assert paths.resolve_orca_cli() == str(both_exe)

    # ORCA_CLI_PATH overrides PATH.
    custom = _touch(tmp_path / "custom" / "orca-cli.exe")
    monkeypatch.setenv("ORCA_CLI_PATH", str(custom))
    assert paths.resolve_orca_cli() == str(custom)
    # Explicit custom path wins over ORCA_CLI_PATH/PATH.
    explicit = _touch(tmp_path / "explicit" / "my-orca.exe")
    assert paths.resolve_orca_cli(str(explicit)) == str(explicit)

    # Common Windows install location fallback when PATH/ORCA_CLI_PATH miss.
    monkeypatch.delenv("ORCA_CLI_PATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "nothing-on-path"))
    local = tmp_path / "localappdata"
    installed = _touch(local / "Programs" / "orca" / "resources" / "bin" / "orca.exe")
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert paths.resolve_orca_cli() == str(installed)
    assert paths.resolve_orca_cli("orca") == str(installed)

    # Uninstalled: every probe path empty → None.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty-local"))
    assert paths.resolve_orca_cli() is None


# ---------------------------------------------------------------------------
# 2. Not installed / fresh empty Orca
# ---------------------------------------------------------------------------


def test_uninstalled_orca_is_graceful_with_friendly_tooltip_and_empty_state(qapp, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("orca_progress_tray.collector.resolve_orca_cli", lambda explicit=None: None)
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_STATE_DIR", str(tmp_path / "state"))

    collector = Collector(
        bots_dir=tmp_path / "no-home" / ".orca" / "bots",
        bot_items_db=tmp_path / "no-appdata" / "orca" / "bot-items.sqlite",
        orchestration_db=tmp_path / "no-appdata" / "orca" / "orchestration.db",
        session_db=tmp_path / "no-appdata" / "orca" / "agent-session-domain.db",
        opencode_config=tmp_path / "no-home" / ".config" / "opencode" / "opencode.json",
        codex_config=tmp_path / "no-home" / ".codex" / "config.toml",
        progress_dir=tmp_path / "state" / "progress",
        logs_dir=tmp_path / "state" / "logs",
        duration_profile_path=tmp_path / "state" / "duration_profile.json",
        now_func=lambda: 1000.0,
    )
    snapshot = collector.collect()

    assert snapshot.orca_detected is False
    assert snapshot.source == "not_found"
    assert snapshot.errors == []
    assert snapshot.tasks == []
    assert snapshot.needs_you == []
    assert snapshot.tooltip() == "Orca 进度监控：未检测到 Orca｜请先启动 Orca"

    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    title, subtitle, body_tip = panel._empty_state_texts()
    assert title == "未检测到本地 Orca"
    assert subtitle == "请先安装并启动 Orca 桌面端 · 自动检测中"
    assert "未检测到本地 Orca" in body_tip
    # Rendering the "not detected" empty state must never crash.
    image = panel.render_image(2.0)
    assert image.width() == panel.width() * 2

    # Detected + no tasks keeps the original friendly empty state.
    detected = Snapshot(orca_detected=True, refreshed_at=1000.0)
    detected_panel = FloatingPanel(detected, pinned=True, preview_time=1000.0)
    d_title, d_subtitle, _ = detected_panel._empty_state_texts()
    assert d_title == "当前无后台运行任务"
    assert d_subtitle == "每 5 秒只读刷新 · 0 Token"
    assert detected.tooltip() == "Orca 进度监控：当前空闲｜0 待拍板"


def test_fresh_empty_orca_returns_zero_tasks_without_warnings_or_cli_fallback(
    tmp_path: Path, monkeypatch
) -> None:
    import orca_progress_tray.collector as collector_module

    monkeypatch.setattr("orca_progress_tray.collector.resolve_orca_cli", lambda explicit=None: "orca")
    monkeypatch.setattr(
        collector_module,
        "run_hidden",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("fresh empty Orca must not call CLI fallback")),
    )

    root = tmp_path / "fresh"
    (root / ".orca").mkdir(parents=True)
    appdata_orca = root / "appdata" / "orca"
    appdata_orca.mkdir(parents=True)
    bot_items = appdata_orca / "bot-items.sqlite"
    orchestration = appdata_orca / "orchestration.db"
    # Freshly initialised SQLite files with zero tables.
    sqlite3.connect(bot_items).close()
    sqlite3.connect(orchestration).close()

    collector = Collector(
        bots_dir=root / ".orca" / "bots",
        bot_items_db=bot_items,
        orchestration_db=orchestration,
        session_db=appdata_orca / "agent-session-domain.db",
        opencode_config=root / "opencode.json",
        codex_config=root / "codex.toml",
        progress_dir=root / "progress",
        logs_dir=root / "logs",
        duration_profile_path=root / "duration_profile.json",
        now_func=lambda: 2000.0,
    )
    snapshot = collector.collect()
    assert snapshot.orca_detected is True
    assert snapshot.source == "sqlite"
    assert snapshot.tasks == []
    assert snapshot.needs_you == []
    assert snapshot.errors == []
    assert snapshot.tooltip() == "Orca 进度监控：当前空闲｜0 待拍板"


# ---------------------------------------------------------------------------
# 3. Multi-user / English-only bots without Boss
# ---------------------------------------------------------------------------


def test_english_bots_without_boss_collect_classify_eta_and_probe_route(
    tmp_path: Path, monkeypatch
) -> None:
    env = FakeOrca(tmp_path / "en-orca", now=1797330900.0)
    env.add_bot("dev-id", "DevBot", "dev")
    env.add_bot("research-id", "ResearchAgent", "research")
    env.add_bot("writer-id", "Writer", "writer")

    env.add_item(
        "item-en",
        12,
        "dev-id",
        "Refactor tray plugin code",
        "working",
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 3_000,
    )
    env.add_item(
        "need-en",
        13,
        "writer-id",
        "Write release notes docs",
        "needs_you",
        last_activity_ms=env.now_ms - 10_000,
    )
    env.add_worker(
        "ctx_dev",
        origin_ref="bot-item:item-en",
        assignee_session_id="sess_dev",
        creator_session_id="chat_writer",
        start_options={"agent": "claude"},
    )
    env.add_session(
        "sess_dev",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": {"body": {"kind": "tool-call", "name": "edit"}}}],
    )

    snapshot = env.collector().collect()
    assert snapshot.orca_detected is True
    assert snapshot.errors == []
    assert snapshot.needs_you_count == 1
    assert snapshot.needs_you[0].bot == "Writer"
    task = next(t for t in snapshot.tasks if t.item_uid == "item-en")
    assert task.title == "Refactor tray plugin code"
    assert task.bot == "DevBot"
    assert task.executor_kind == "claude"
    assert task.executor == "Claude"
    assert task.task_category == "code_dev"
    assert task.eta_text != ""
    assert task.progress_mode in ("reference", "elapsed_only", "measured", "indeterminate")
    assert task.progress_percent is None or task.progress_mode == "measured"

    # Generic Chinese/English keywords + bot-name fallback.
    assert classify_task("Refactor tray plugin code", "DevBot") == "code_dev"
    assert classify_task("Write release docs and readme", "Writer") == "script_doc"
    assert classify_task("Research video edit batch", "ResearchAgent") == "research_edit"
    assert classify_task("随便做点事情", "DevBot") == "code_dev"
    assert classify_task("随便做点事情", "ResearchAgent") == "research_edit"
    assert classify_task("随便做点事情", "Writer") == "script_doc"
    assert classify_task("随便做点事情", "SomeUser") == "general"

    # Probe routing uses the resolved CLI path (no hard-coded "orca" literal).
    monkeypatch.setattr(prober, "resolve_orca_cli", lambda explicit=None: r"C:\Tools\orca.exe")
    assert Prober.build_probe_command(task) == [
        r"C:\Tools\orca.exe",
        "agent",
        "send",
        "--environment",
        "local",
        f"orca_session_id:{task.orca_session_id}",
        PROBE_TEXT,
        "--json",
    ]


# ---------------------------------------------------------------------------
# 4. Prober without any orca CLI
# ---------------------------------------------------------------------------


def test_prober_without_orca_cli_returns_friendly_no_cli(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("orca_progress_tray.prober.resolve_orca_cli", lambda explicit=None: None)

    task = TaskItem(
        id="t-no-cli",
        title="修复托盘卡顿",
        bot="DevBot",
        status=TaskStatus.RUNNING,
        executor="Claude",
        executor_kind="claude",
        started_at=1.0,
        last_activity_at=1.0,
        is_stalled=True,
        stalled_seconds=840.0,
        orca_session_id="sess_any",
    )
    assert Prober.build_probe_command(task) is None

    prober_obj = Prober(
        fresh_check=lambda: Snapshot(tasks=[task], refreshed_at=10_000.0),
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
        now_func=lambda: 10_000.0,
    )
    snapshot = Snapshot(tasks=[task], refreshed_at=10_000.0)
    prober_obj.apply_state(snapshot, now=10_000.0)
    result = prober_obj.probe_task(snapshot.tasks[0], manual=True, now=10_000.0)
    assert result.status in ("no_target", "no_cli")
    assert result.sent is False
    assert "未检测到本地 orca CLI" in result.message

    allowed, reason = prober_obj.eligibility(snapshot.tasks[0], now=10_000.0)
    assert allowed is False
    assert "未检测到本地 orca CLI" in reason


# ---------------------------------------------------------------------------
# 5. Autostart registry mode (mocked winreg, never real HKCU)
# ---------------------------------------------------------------------------


class FakeWinreg:
    HKEY_CURRENT_USER = "HKCU"
    KEY_READ = 0x00020019
    KEY_SET_VALUE = 0x0002
    REG_SZ = 1

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], dict[str, str]] = {}

    def CreateKey(self, root, path):
        self.store.setdefault((root, path), {})
        return (root, path)

    def OpenKey(self, root, path, reserved=0, access=0):
        key = (root, path)
        if key not in self.store:
            raise FileNotFoundError(path)
        return key

    def QueryValueEx(self, key, name):
        values = self.store.get(key, {})
        if name not in values:
            raise FileNotFoundError(name)
        return values[name], self.REG_SZ

    def SetValueEx(self, key, name, reserved, value_type, value):
        assert value_type == self.REG_SZ
        self.store.setdefault(key, {})[name] = value

    def DeleteValue(self, key, name):
        values = self.store.get(key, {})
        if name not in values:
            raise FileNotFoundError(name)
        del values[name]

    def CloseKey(self, key):
        pass


def test_autostart_registry_mode_roundtrip_and_mismatch(tmp_path: Path, monkeypatch) -> None:
    fake = FakeWinreg()
    monkeypatch.setattr(autostart, "winreg", fake)
    monkeypatch.setattr(
        autostart,
        "run_hidden",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("registry mode must not spawn processes")),
    )

    exe_path = tmp_path / "朋友测试目录" / "Orca实时进度托盘.exe"
    monkeypatch.setattr(sys, "executable", str(exe_path))
    expected = f'"{Path(exe_path).resolve()}"'
    reg_key = ("HKCU", autostart.RUN_REG_PATH)

    ok, message = autostart.set_autostart(True, mode="registry")
    assert ok is True
    assert message == expected
    assert fake.store[reg_key][autostart.RUN_VALUE_NAME] == expected

    state = autostart.query_autostart(mode="registry")
    assert state.installed is True
    assert state.enabled is True
    assert state.state == "Registry"
    assert autostart.is_autostart_enabled(mode="registry") is True

    # Moved to another directory → installed but mismatch (not enabled).
    moved_exe = tmp_path / "新安装目录" / "Orca实时进度托盘.exe"
    monkeypatch.setattr(sys, "executable", str(moved_exe))
    mismatch = autostart.query_autostart(mode="registry")
    assert mismatch.installed is True
    assert mismatch.enabled is False
    assert mismatch.state == "RegistryMismatch"

    # Re-enabling overwrites the value with the new exe's quoted path.
    ok2, message2 = autostart.set_autostart(True, mode="registry")
    assert ok2 is True
    expected_moved = f'"{Path(moved_exe).resolve()}"'
    assert message2 == expected_moved
    assert fake.store[reg_key][autostart.RUN_VALUE_NAME] == expected_moved
    assert autostart.query_autostart(mode="registry").enabled is True

    # Unquoted but identical path is normalized and still recognized.
    fake.store[reg_key][autostart.RUN_VALUE_NAME] = str(Path(moved_exe).resolve())
    assert autostart.query_autostart(mode="registry").enabled is True

    # Disable removes the value; repeating disable is idempotent.
    ok3, _ = autostart.set_autostart(False, mode="registry")
    assert ok3 is True
    assert autostart.RUN_VALUE_NAME not in fake.store.get(reg_key, {})
    off = autostart.query_autostart(mode="registry")
    assert off.installed is False and off.enabled is False
    ok4, _ = autostart.set_autostart(False, mode="registry")
    assert ok4 is True


# ---------------------------------------------------------------------------
# 6. Environment isolation: state dir, mutex, frozen app dir
# ---------------------------------------------------------------------------


def test_state_dir_mutex_and_frozen_paths_are_env_isolated(tmp_path: Path, monkeypatch) -> None:
    state = tmp_path / "custom-state"
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_STATE_DIR", str(state))
    for key in (
        "ORCA_PROGRESS_DIR",
        "ORCA_DURATION_PROFILE_PATH",
        "ORCA_PROGRESS_TRAY_SETTINGS_PATH",
        "ORCA_PROBE_STATE_PATH",
        "ORCA_PROGRESS_TRAY_MUTEX",
    ):
        monkeypatch.delenv(key, raising=False)

    assert paths.local_state_dir() == state
    assert tray_app.local_state_dir() == state
    assert single_instance.default_pid_path() == state / "tray.pid"
    assert default_profile_path() == state / "duration_profile.json"
    assert prober.default_state_dir() == state
    assert prober.default_settings_path() == state / "settings.json"
    assert prober.default_probe_state_path() == state / "probe_state.json"

    default_collector = Collector()
    assert default_collector.progress_dir == state / "progress"
    assert default_collector.logs_dir == state / "logs"
    assert default_collector.profile_store.path == state / "duration_profile.json"

    # Per-module fine-grained overrides still win over the shared state dir.
    custom_progress = tmp_path / "custom-progress"
    custom_profile = tmp_path / "custom-profile.json"
    custom_settings = tmp_path / "custom-settings.json"
    custom_probe_state = tmp_path / "custom-probe-state.json"
    monkeypatch.setenv("ORCA_PROGRESS_DIR", str(custom_progress))
    monkeypatch.setenv("ORCA_DURATION_PROFILE_PATH", str(custom_profile))
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_SETTINGS_PATH", str(custom_settings))
    monkeypatch.setenv("ORCA_PROBE_STATE_PATH", str(custom_probe_state))
    overridden = Collector()
    assert overridden.progress_dir == custom_progress
    assert overridden.profile_store.path == custom_profile
    assert default_profile_path() == custom_profile
    assert prober.default_settings_path() == custom_settings
    assert prober.default_probe_state_path() == custom_probe_state

    # ORCA_PROGRESS_TRAY_MUTEX overrides only the default mutex name.
    env_mutex = "Local\\OrcaProgressTray.PortabilityEnvTest"
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_MUTEX", env_mutex)
    pid_path = state / "tray.pid"
    lock = SingleInstanceLock(pid_path=pid_path)
    assert lock.mutex_name == env_mutex
    assert lock.acquire() is True
    assert pid_path.exists()
    lock.release()
    assert not pid_path.exists()
    # Explicit custom name still wins over the environment variable.
    explicit_name = "Local\\OrcaProgressTray.ExplicitTest"
    assert SingleInstanceLock(explicit_name, pid_path).mutex_name == explicit_name
    monkeypatch.delenv("ORCA_PROGRESS_TRAY_MUTEX")
    assert SingleInstanceLock(pid_path=pid_path).mutex_name == DEFAULT_MUTEX_NAME

    # Frozen vs source app directory resolution.
    project_root = tmp_path / "project-root"
    project_root.mkdir()
    monkeypatch.delenv("ORCA_PROGRESS_TRAY_ROOT", raising=False)
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert paths.is_frozen() is False
    assert paths.app_dir() == Path(paths.__file__).resolve().parents[2]
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_ROOT", str(project_root))
    assert paths.app_dir() == project_root
    frozen_exe = tmp_path / "frozen" / "Orca实时进度托盘.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(frozen_exe))
    assert paths.is_frozen() is True
    assert paths.app_dir() == (tmp_path / "frozen").resolve()
