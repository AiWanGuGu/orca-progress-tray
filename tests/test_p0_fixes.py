"""Regression tests for Phase-1 P0-1 .. P0-7 reliability fixes."""

from __future__ import annotations

import json
import os
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import FakeOrca, message_payload, tool_call_payload
from orca_progress_tray import collector as collector_module
from orca_progress_tray import state_io
from orca_progress_tray import summarizer as summarizer_module
from orca_progress_tray.collector import Collector, _cached_columns, _connect_ro, _table_exists
from orca_progress_tray.eta import DurationProfileStore
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.prober import Prober
from orca_progress_tray.steps import STEP_STATES, parse_step_from_journal_row
from orca_progress_tray.summarizer import (
    SummaryCache,
    SummaryConfig,
    SummaryOutcome,
    SummaryState,
    StepSummarizer,
    load_menu_enabled,
    save_menu_enabled,
)
from orca_progress_tray.tray_app import (
    CollectorThread,
    SummaryWorker,
    TrayController,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# P0-1: periodic recheck only for non-idle snapshots
# ---------------------------------------------------------------------------


class _CountingCollector:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.collect_calls = 0

    def collect(self) -> Snapshot:
        self.collect_calls += 1
        return self.snapshot


def test_collector_thread_periodic_recheck_gate() -> None:
    snapshots = {
        "idle": Snapshot(refreshed_at=1.0, source="sqlite"),
        "running": Snapshot(
            tasks=[TaskItem(id="r", title="运行", status=TaskStatus.RUNNING)],
            refreshed_at=1.0,
            source="sqlite",
        ),
        "stalled": Snapshot(
            tasks=[
                TaskItem(
                    id="s",
                    title="卡住",
                    status=TaskStatus.RUNNING,
                    is_stalled=True,
                )
            ],
            refreshed_at=1.0,
            source="sqlite",
        ),
        "completed": Snapshot(
            tasks=[TaskItem(id="c", title="完成", status=TaskStatus.COMPLETED)],
            refreshed_at=1.0,
            source="sqlite",
        ),
    }
    thread = CollectorThread(
        _CountingCollector(snapshots["idle"]),  # type: ignore[arg-type]
        active_interval_sec=1.0,
        idle_interval_sec=1.0,
        fingerprint_func=lambda _c: ("same", 1),
        max_skip_interval_sec=15.0,
    )
    thread._force_next = False
    thread._last_fingerprint = ("same", 1)

    # Completely idle: unchanged fingerprint skips forever.
    thread._last_snapshot = snapshots["idle"]
    thread._last_collect_at = 100.0
    assert thread._should_skip(("same", 1), now=10_000.0) is True

    # Any running / stalled / completed card forces a collection after 15s.
    for name in ("running", "stalled", "completed"):
        thread._last_snapshot = snapshots[name]
        thread._last_collect_at = 100.0
        assert thread._should_skip(("same", 1), now=114.9) is True, name
        assert thread._should_skip(("same", 1), now=115.0) is False, name

    # A changed fingerprint always collects immediately.
    thread._last_snapshot = snapshots["idle"]
    thread._last_collect_at = 100.0
    assert thread._should_skip(("different", 2), now=100.5) is False


def test_collector_thread_forces_recheck_with_unchanged_fingerprint(qapp) -> None:
    completed = Snapshot(
        tasks=[TaskItem(id="done", title="已完工", status=TaskStatus.COMPLETED)],
        refreshed_at=time.time(),
        source="sqlite",
    )
    collector = _CountingCollector(completed)
    thread = CollectorThread(
        collector,  # type: ignore[arg-type]
        active_interval_sec=0.04,
        idle_interval_sec=0.04,
        fingerprint_func=lambda _c: ("same", 1),
        max_skip_interval_sec=0.3,
    )
    thread.start()
    try:
        time.sleep(0.75)
    finally:
        thread.stop()
        assert thread.wait(1500)
    assert collector.collect_calls >= 2
    assert thread.skip_count >= 1


# ---------------------------------------------------------------------------
# P0-2: collector lock + unique atomic temp files
# ---------------------------------------------------------------------------


def test_collector_collect_is_serialized_across_threads(fake_orca: FakeOrca) -> None:
    env = fake_orca
    for index in range(3):
        env.add_item(
            f"item-{index}",
            index + 1,
            "coder-id",
            f"并发采集验证 {index}",
            "working",
            last_activity_ms=env.now_ms - 3_000,
        )
        env.add_worker(
            f"ctx-{index}",
            origin_ref=f"bot-item:item-{index}",
            assignee_session_id=f"sess-{index}",
        )
        env.add_session(
            f"sess-{index}",
            last_activity_ms=env.now_ms - 2_000,
            journal_rows=[
                {
                    "sequence": 1,
                    "kind": "tool-call",
                    "lifecycle_state": "running",
                    "payload": tool_call_payload(
                        "shell", input={"command": "pytest -q"}, state="running"
                    ),
                }
            ],
        )
    collector = env.collector()
    barrier = threading.Barrier(6)
    errors: list[BaseException] = []
    results: list[Snapshot] = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5.0)
            for _ in range(6):
                results.append(collector.collect())
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15.0)
    assert errors == []
    assert len(results) == 36
    assert all(snap.source == "sqlite" for snap in results)
    assert all(snap.running_count == 3 for snap in results)


def test_atomic_json_unique_temp_cleanup_and_profile_concurrency(
    tmp_path: Path, monkeypatch
) -> None:
    # Successful write leaves no .tmp leftovers and produces valid JSON.
    target = tmp_path / "state.json"
    assert state_io.atomic_write_json(target, {"ok": True}) is True
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert list(tmp_path.glob("*.tmp.*")) == []

    # Failure cleans up its unique temporary file.
    def boom(_src, _dst):
        raise PermissionError("simulated replace failure")

    monkeypatch.setattr(state_io.os, "replace", boom)
    assert state_io.atomic_write_json(tmp_path / "fail.json", {"x": 1}) is False
    assert not (tmp_path / "fail.json").exists()
    assert list(tmp_path.glob("*.tmp.*")) == []
    monkeypatch.undo()

    # Concurrent DurationProfileStore writes from multiple instances/threads.
    profile = tmp_path / "duration_profile.json"
    stores = [DurationProfileStore(profile) for _ in range(4)]
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def writer(slot: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            store = stores[slot]
            for i in range(20):
                store.record_completion(
                    f"p0-task-{slot}-{i}", "general", 120.0 + i, persist=True
                )
                store.save(force=True)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)
    assert errors == []
    payload = json.loads(profile.read_text(encoding="utf-8"))
    assert payload["version"] == 3
    assert list(tmp_path.glob("*.tmp.*")) == []


# ---------------------------------------------------------------------------
# P0-3: unified settings.json merge + env path
# ---------------------------------------------------------------------------


def test_settings_merge_preserves_unknown_keys_and_respects_env(
    tmp_path: Path, monkeypatch
) -> None:
    settings = tmp_path / "isolated-settings.json"
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_SETTINGS_PATH", str(settings))
    settings.write_text(
        json.dumps(
            {
                "step_summary_enabled": True,
                "custom_unknown": {"keep": [1, 2, 3]},
                "version": 1,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    prober = Prober(
        settings_path=None,
        state_path=tmp_path / "probe_state.json",
    )
    assert prober.settings_path == settings
    assert prober._save_settings() is True
    payload = json.loads(settings.read_text(encoding="utf-8"))
    assert payload["step_summary_enabled"] is True
    assert payload["custom_unknown"] == {"keep": [1, 2, 3]}
    assert payload["auto_probe"] is True

    # Toggling auto_probe keeps summary + unknown keys.
    assert prober.set_auto_probe(False) is True
    payload = json.loads(settings.read_text(encoding="utf-8"))
    assert payload["auto_probe"] is False
    assert payload["step_summary_enabled"] is True
    assert payload["custom_unknown"] == {"keep": [1, 2, 3]}

    # Summarizer writes through the same env path and keeps auto_probe/unknown.
    assert summarizer_module._settings_path() == settings
    save_menu_enabled(False)
    assert load_menu_enabled() is False
    payload = json.loads(settings.read_text(encoding="utf-8"))
    assert payload["auto_probe"] is False
    assert payload["step_summary_enabled"] is False
    assert payload["custom_unknown"] == {"keep": [1, 2, 3]}

    save_menu_enabled(True)
    payload = json.loads(settings.read_text(encoding="utf-8"))
    assert payload["step_summary_enabled"] is True
    assert payload["auto_probe"] is False

    # Switching the env override must redirect subsequent writes completely.
    other = tmp_path / "other-settings.json"
    monkeypatch.setenv("ORCA_PROGRESS_TRAY_SETTINGS_PATH", str(other))
    save_menu_enabled(False)
    assert json.loads(other.read_text(encoding="utf-8")) == {
        "step_summary_enabled": False
    }
    assert json.loads(settings.read_text(encoding="utf-8"))["step_summary_enabled"] is True


# ---------------------------------------------------------------------------
# P0-4: SummaryCache lock + _summary_pending cleanup
# ---------------------------------------------------------------------------


def test_summary_cache_thread_safe_get_put_prune_and_save(tmp_path: Path) -> None:
    cache = SummaryCache(tmp_path / "cache.json", max_entries=12, ttl_seconds=5.0)
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def worker(slot: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            for i in range(120):
                key = f"k{(i + slot) % 30}"
                now = 1000.0 + (i % 9)
                cache.put(
                    key,
                    {"step_label": f"s{i}", "stuck_hint": "h", "confidence": 0.9},
                    now=now,
                )
                cache.get(key, now=now + (i % 11))
                cache.get_entry(key, now=now + (i % 7))
                cache._prune(now + (i % 13))
                if i % 10 == 0:
                    assert cache.save() is True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)
    assert errors == []
    assert len(cache.entries) <= cache.max_entries
    assert isinstance(cache.entries, dict)
    assert list(tmp_path.glob("*.tmp.*")) == []


def test_summary_pending_cleared_when_task_missing_or_key_changed(
    qapp, tmp_path: Path
) -> None:
    from PySide6.QtCore import QSettings

    from orca_progress_tray import autostart
    from orca_progress_tray.floating_window import FloatingProgressWindow

    settings = QSettings(
        str(tmp_path / "summary_settings.ini"), QSettings.Format.IniFormat
    )
    window = FloatingProgressWindow(Snapshot(), settings=settings, persist=False)

    class FakeThread:
        collector = None

        def request_refresh(self) -> None:
            pass

    prober = Prober(
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
    )
    controller = TrayController(
        qapp,
        window,
        FakeThread(),
        tmp_path / "tray.log",
        autostart_query=lambda: autostart.AutostartState(),
        autostart_setter=lambda enabled: (True, "ok"),
        prober=prober,
    )
    try:
        # Task vanished from snapshot: original key is still released.
        controller._summary_pending.add("old-key")
        controller._on_summary_ready(
            "missing-task", "old-key", SummaryOutcome(state="failed", reason="error")
        )
        assert "old-key" not in controller._summary_pending

        # Task exists but its current cache key changed: original key released too.
        task = TaskItem(
            id="t1",
            title="步骤摘要任务",
            orca_session_id="sess-t1",
            step_detail="changed detail",
        )
        controller._current_snapshot = Snapshot(tasks=[task])
        controller._summary_pending.add("key-before-change")
        controller._on_summary_ready(
            "t1", "key-before-change", SummaryOutcome(state="failed", reason="error")
        )
        assert "key-before-change" not in controller._summary_pending

        # Non-SummaryOutcome payloads still discard the key.
        controller._summary_pending.add("weird-key")
        controller._on_summary_ready("t1", "weird-key", object())
        assert "weird-key" not in controller._summary_pending
    finally:
        controller._quitting = False
        controller.tray.hide()
        window.hide()


def test_summary_worker_emits_original_cache_key_even_on_exception(qapp) -> None:
    class FailingSummarizer:
        def evaluate(self, task):
            raise RuntimeError("boom")

    worker = SummaryWorker(FailingSummarizer())  # type: ignore[arg-type]
    received: list[tuple[str, str, object]] = []
    worker.summary_ready.connect(
        lambda tid, key, out: received.append((tid, key, out))
    )
    try:
        worker.submit("task-1", {"id": "task-1"}, cache_key="orig-key")
        deadline = time.time() + 2.0
        while not received and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
    finally:
        worker.stop()
    assert len(received) == 1
    tid, key, outcome = received[0]
    assert tid == "task-1"
    assert key == "orig-key"
    assert isinstance(outcome, SummaryOutcome)
    assert outcome.state == "failed"


# ---------------------------------------------------------------------------
# P0-5: three deterministic logic bugs
# ---------------------------------------------------------------------------


def test_standalone_live_work_session_keeps_parsed_step(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Collector evaluates live_work journal candidates whenever any item exists;
    # the target session below is still standalone (no worker / dispatch).
    env.add_item(
        "unrelated-item",
        9,
        "coder-id",
        "无关任务",
        "working",
        last_activity_ms=env.now_ms - 2_000,
    )
    env.add_session(
        "sess-live-step",
        last_activity_ms=env.now_ms - 3_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "后台执行测试"),
            },
            {
                "sequence": 2,
                "kind": "tool-call",
                "live_work": 1,
                "observedAt": env.now_ms - 3_000,
                "payload": tool_call_payload(
                    "shell",
                    input={"command": "pytest -q"},
                    state="running",
                ),
            },
        ],
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "session:sess-live-step")
    assert task.step_state == "running"
    assert task.step_kind == "tool"
    assert task.step_label == "正在执行命令：pytest -q"


def test_table_exists_never_permanently_caches_false(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "empty.sqlite"
    # Create an empty SQLite file first.
    sqlite3.connect(db_path).close()
    conn = _connect_ro(db_path)
    cache_key = (str(db_path), "later_table")
    collector_module._TABLE_EXISTS_CACHE.pop(cache_key, None)
    try:
        assert _table_exists(conn, "later_table") is False
        assert cache_key not in collector_module._TABLE_EXISTS_CACHE

        writer = sqlite3.connect(db_path)
        try:
            writer.execute("CREATE TABLE later_table (id INTEGER)")
            writer.commit()
        finally:
            writer.close()

        assert _table_exists(conn, "later_table") is True
        assert collector_module._TABLE_EXISTS_CACHE.get(cache_key) is True
    finally:
        conn.close()
        collector_module._TABLE_EXISTS_CACHE.pop(cache_key, None)


def test_missing_session_db_warning_when_worker_session_needed(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_worker("ctx-missing-db", assignee_session_id="sess-missing-db")
    missing = env.root / "no-such-session.db"
    snapshot = env.collector(session_db=missing).collect()
    assert any("agent-session-domain.db not found" in err for err in snapshot.errors)


def test_task_item_keeps_error_step_state() -> None:
    info = parse_step_from_journal_row(
        "tool-call",
        None,
        None,
        "error",
        json.dumps(
            {
                "body": {
                    "kind": "tool-call",
                    "name": "shell",
                    "state": "error",
                    "input": {"command": "pytest -q"},
                }
            }
        ),
        json.dumps({"observedAt": 1_000_000}),
    )
    assert info.step_state == "error"
    assert "error" in STEP_STATES
    task = TaskItem(
        id="err-step",
        title="失败步骤",
        status=TaskStatus.RUNNING,
        step_kind=info.step_kind,
        step_state=info.step_state,
        step_label=info.step_label,
        step_detail=info.step_detail,
        step_tool=info.step_tool,
        step_source=info.step_source,
    )
    assert task.step_state == "error"


# ---------------------------------------------------------------------------
# P0-6: async autostart query / toggle
# ---------------------------------------------------------------------------


def test_autostart_menu_query_and_toggle_are_async(qapp, tmp_path: Path) -> None:
    from PySide6.QtCore import QSettings

    from orca_progress_tray import autostart
    from orca_progress_tray.floating_window import FloatingProgressWindow

    main_thread_ident = threading.get_ident()
    query_calls: list[int] = []
    set_calls: list[tuple[bool, int]] = []

    def slow_query():
        query_calls.append(threading.get_ident())
        time.sleep(0.12)
        return autostart.AutostartState(installed=True, enabled=True, state="Ready")

    def slow_setter(enabled: bool):
        set_calls.append((enabled, threading.get_ident()))
        time.sleep(0.12)
        return True, "ok"

    settings = QSettings(
        str(tmp_path / "autostart_settings.ini"), QSettings.Format.IniFormat
    )
    window = FloatingProgressWindow(Snapshot(), settings=settings, persist=False)

    class FakeThread:
        collector = None

        def request_refresh(self) -> None:
            pass

    prober = Prober(
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
    )
    controller = TrayController(
        qapp,
        window,
        FakeThread(),
        tmp_path / "tray.log",
        autostart_query=slow_query,
        autostart_setter=slow_setter,
        prober=prober,
    )
    try:
        # aboutToShow handler returns immediately; duplicate calls are deduped.
        started = time.perf_counter()
        controller.refresh_autostart_action()
        elapsed = time.perf_counter() - started
        assert elapsed < 0.05
        controller.refresh_autostart_action()
        assert controller._autostart_query_busy is True
        assert len(query_calls) <= 1

        deadline = time.time() + 2.0
        while (
            controller._autostart_query_busy or not controller.autostart_action.isChecked()
        ) and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert len(query_calls) == 1
        assert query_calls[0] != main_thread_ident
        assert controller._autostart_query_busy is False
        assert controller.autostart_action.isChecked() is True

        # Toggle action returns immediately and runs the setter off the main thread.
        started = time.perf_counter()
        controller._on_autostart_action(False)
        elapsed = time.perf_counter() - started
        assert elapsed < 0.05
        # Re-entrant trigger while busy is ignored/deduped.
        controller._on_autostart_action(True)
        deadline = time.time() + 2.0
        while controller._autostart_busy and time.time() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        assert len(set_calls) == 1
        assert set_calls[0][0] is False
        assert set_calls[0][1] != main_thread_ident
        assert controller._autostart_busy is False
        assert controller.autostart_action.isChecked() is False
    finally:
        controller._quitting = True
        controller.tray.hide()
        window.hide()


# ---------------------------------------------------------------------------
# P0-7: portable release keeps SSL/hashlib and reports v1.4
# ---------------------------------------------------------------------------


def test_release_script_keeps_ssl_and_versions_are_v13() -> None:
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "1.5.0"

    script = (PROJECT_ROOT / "scripts" / "build-release.ps1").read_text(encoding="utf-8")
    assert "Orca实时进度托盘_v1.5_Win64绿色版" in script
    assert "Orca 实时进度托盘 v1.5 · Win64 绿色便携版 使用说明" in script
    assert "v1.4" not in script
    assert "v1.3" not in script
    assert "v1.2" not in script
    # OpenSSL / digest / unicode modules must no longer be stripped.
    assert "_ssl.pyd" not in script
    assert "libssl-" not in script
    assert "libcrypto-" not in script
    assert "unicodedata.pyd" not in script
    assert "_hashlib.pyd" not in script
    assert "ORCA_STEP_SUMMARY=1" in script
