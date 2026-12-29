from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

from orca_progress_tray.floating_window import (
    ANIM_INTERVAL_MS,
    COMPACT_H,
    FloatingPanel,
    mono_font,
    ui_font,
)
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.tray_app import (
    POLL_INTERVAL_ACTIVE_SEC,
    POLL_INTERVAL_IDLE_SEC,
    CollectorThread,
    source_fingerprint,
)


def test_poll_intervals_and_animation_fps_constants() -> None:
    assert 2.5 <= POLL_INTERVAL_ACTIVE_SEC <= 3.0
    assert 8.0 <= POLL_INTERVAL_IDLE_SEC <= 10.0
    # 12-15 FPS target: 66.7ms .. 83.3ms.
    assert 1000 / 15 <= ANIM_INTERVAL_MS <= 1000 / 12


def test_source_fingerprint_tracks_db_wal_and_progress(tmp_path: Path) -> None:
    appdata = tmp_path / "orca"
    appdata.mkdir()
    (tmp_path / "progress").mkdir()
    bot_items = appdata / "bot-items.sqlite"
    bot_items.write_bytes(b"a")
    orchestration = appdata / "orchestration.db"
    orchestration.write_bytes(b"b")
    session = appdata / "agent-session-domain.db"
    session.write_bytes(b"c")
    fake = SimpleNamespace(
        bot_items_db=bot_items,
        orchestration_db=orchestration,
        session_db=session,
        progress_dir=tmp_path / "progress",
    )
    fp0 = source_fingerprint(fake)
    assert source_fingerprint(fake) == fp0

    # Main DB growth changes the fingerprint.
    bot_items.write_bytes(b"ab")
    fp1 = source_fingerprint(fake)
    assert fp1 != fp0

    # WAL file creation/size changes the fingerprint.
    wal = Path(f"{orchestration}-wal")
    wal.write_bytes(b"wal-data")
    fp2 = source_fingerprint(fake)
    assert fp2 != fp1
    wal.write_bytes(b"wal-data-longer")
    fp3 = source_fingerprint(fake)
    assert fp3 != fp2

    # Progress JSON files are part of the fingerprint too.
    prog = tmp_path / "progress" / "task.json"
    prog.write_text('{"id":"x","percent":10}', encoding="utf-8")
    fp4 = source_fingerprint(fake)
    assert fp4 != fp3
    stat = prog.stat()
    os.utime(prog, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert source_fingerprint(fake) != fp4


def test_collector_thread_skips_unchanged_fingerprint(qapp) -> None:
    class FakeCollector:
        def __init__(self) -> None:
            self.collect_calls = 0

        def collect(self) -> Snapshot:
            self.collect_calls += 1
            return Snapshot(refreshed_at=time.time(), source="sqlite")

    collector = FakeCollector()
    thread = CollectorThread(
        collector,  # type: ignore[arg-type]
        active_interval_sec=0.05,
        idle_interval_sec=0.05,
        fingerprint_func=lambda _c: ("same", 1),
    )
    assert thread.active_interval_sec == 0.05
    assert thread.idle_interval_sec == 0.05
    emitted: list[Snapshot] = []
    thread.snapshot_ready.connect(emitted.append)
    thread.start()
    try:
        time.sleep(0.36)
    finally:
        thread.stop()
        assert thread.wait(1500)
    # One real collection, at least one zero-cost skipped poll.
    qapp.processEvents()
    assert collector.collect_calls == 1
    assert thread.poll_count == 1
    assert thread.skip_count >= 1
    assert len(emitted) == 1


def test_collector_thread_adaptive_intervals_and_defaults() -> None:
    class FakeCollector:
        def collect(self) -> Snapshot:
            return Snapshot(refreshed_at=time.time(), source="sqlite")

    default_thread = CollectorThread(FakeCollector())  # type: ignore[arg-type]
    assert default_thread.active_interval_sec == POLL_INTERVAL_ACTIVE_SEC
    assert default_thread.idle_interval_sec == POLL_INTERVAL_IDLE_SEC

    active_snap = Snapshot(
        tasks=[TaskItem(id="r", title="运行", status=TaskStatus.RUNNING)],
        refreshed_at=1.0,
        source="sqlite",
    )
    idle_snap = Snapshot(refreshed_at=1.0, source="sqlite")
    assert CollectorThread._is_active_snapshot(active_snap) is True
    assert CollectorThread._is_active_snapshot(idle_snap) is False
    assert CollectorThread._is_active_snapshot(None) is True
    assert CollectorThread._is_active_snapshot(
        Snapshot(refreshed_at=1.0, source="error")
    ) is True


def test_font_cache_reuses_instances_and_animation_timer_fps(qapp) -> None:
    assert ui_font(12) is ui_font(12)
    assert mono_font(13) is mono_font(13)
    assert ui_font(12) is not ui_font(13)

    running = TaskItem(
        id="run",
        title="运行中任务",
        status=TaskStatus.RUNNING,
        started_at=960.0,
        round_started_at=960.0,
        total_started_at=960.0,
        updated_at=999.0,
        last_activity_at=999.0,
    )
    panel = FloatingPanel(
        Snapshot(tasks=[running], refreshed_at=1000.0, source="test"),
        pinned=True,
        preview_time=None,
    )
    assert panel._anim_timer.interval() == ANIM_INTERVAL_MS
    assert 66 <= panel._anim_timer.interval() <= 84
    panel.show()
    try:
        qapp.processEvents()
        # Active running card: timers may run only while visible; collapsing stops all.
        panel.set_collapsed(True)
        assert panel.height() == COMPACT_H
        assert not panel._anim_timer.isActive()
        assert not panel._clock_timer.isActive()
        panel.set_collapsed(False)
        assert panel._anim_timer.interval() == ANIM_INTERVAL_MS
    finally:
        panel.hide()
    assert not panel._anim_timer.isActive()
    assert not panel._clock_timer.isActive()

# ---------------------------------------------------------------------------
# v1.3 runtime efficiency / budget / read-only / zero-external-call checks
# ---------------------------------------------------------------------------

import ast
import sqlite3
from pathlib import Path as _Path

import pytest

from conftest import FakeOrca, tool_call_payload
from orca_progress_tray import collector as collector_module
from orca_progress_tray import eta as eta_module
from orca_progress_tray import steps as steps_module
from orca_progress_tray import summarizer as summarizer_module
from orca_progress_tray.collector import Collector
from orca_progress_tray.summarizer import StepSummarizer


def _trace_connects(monkeypatch):
    statements: list[tuple[str, str]] = []
    real = collector_module._connect_ro

    def traced(path):
        conn = real(path)
        db_name = _Path(str(path)).name
        conn.set_trace_callback(lambda sql: statements.append((db_name, str(sql))))
        return conn

    monkeypatch.setattr(collector_module, "_connect_ro", traced)
    return statements


def _three_active_workers(env: FakeOrca) -> None:
    for index in range(3):
        uid = f"item-{index}"
        dispatch = f"ctx-{index}"
        session = f"sess-{index}"
        env.add_item(
            uid,
            index + 1,
            "coder-id",
            f"开发托盘步骤提取与效率验证 {index}",
            "working",
            last_activity_ms=env.now_ms - 3_000,
        )
        env.link_dispatch(uid, dispatch)
        env.add_worker(dispatch, origin_ref=f"bot-item:{uid}", assignee_session_id=session)
        env.add_session(
            session,
            last_activity_ms=env.now_ms - 2_000,
            journal_rows=[
                {
                    "sequence": 1,
                    "kind": "tool-call",
                    "lifecycle_state": "running",
                    "observedAt": env.now_ms - 10_000,
                    "payload": tool_call_payload(
                        "shell", input={"command": "pytest -q"}, state="running"
                    ),
                }
            ],
        )


def test_three_active_workers_sql_budget_and_per_session_journal_limit(
    fake_orca: FakeOrca, monkeypatch
) -> None:
    env = fake_orca
    _three_active_workers(env)
    statements = _trace_connects(monkeypatch)
    collector = env.collector()
    cold = collector.collect()

    # Cold round: excluding one-time schema introspection (sqlite_master/PRAGMA),
    # data SQL stays within the <= 30 budget.
    data_sql = [
        (db, sql)
        for db, sql in statements
        if "sqlite_master" not in sql and not sql.lstrip().upper().startswith("PRAGMA")
    ]
    assert len(data_sql) <= 30, len(data_sql)
    # Journal step queries: <= 3 per session (provider activity + Q0 + Q1 max).
    for index in range(3):
        session = f"sess-{index}"
        per_session = [
            sql
            for db, sql in statements
            if db == "agent-session-domain.db"
            and f"session_id = '{session}'" in sql
            and any(
                table in sql
                for table in (
                    "FROM journal_items",
                    "FROM journal_chat_state",
                    "FROM journal_provider_activity",
                )
            )
        ]
        assert len(per_session) <= 3, (session, per_session)

    # Warm round (schema caches hot, journal step cache hit): total SQL <= 30.
    statements.clear()
    warm = collector.collect()
    assert len(statements) <= 30, len(statements)
    assert all(task.step_label == "正在执行命令：pytest -q" for task in warm.tasks)
    assert cold.errors == [] and warm.errors == []


def test_opencode_db_queries_are_throttled_to_15s_per_session_and_4_per_minute(
    fake_orca: FakeOrca, monkeypatch
) -> None:
    env = fake_orca
    clock = [env.now]
    for index in range(2):
        uid = f"oc-item-{index}"
        dispatch = f"oc-ctx-{index}"
        session = f"oc-sess-{index}"
        native = f"ses_native_{index}"
        env.add_item(
            uid, index + 1, "coder-id", f"OpenCode 兜底步骤 {index}", "working",
            last_activity_ms=env.now_ms - 3_000,
        )
        env.link_dispatch(uid, dispatch)
        env.add_worker(dispatch, origin_ref=f"bot-item:{uid}", assignee_session_id=session)
        env.add_session(session, last_activity_ms=env.now_ms - 2_000, journal_rows=[])
        env.add_agent_session_record(session, "opencode", native)
    env.add_opencode_db(
        sessions=[{"id": "ses_native_0"}, {"id": "ses_native_1"}],
        messages=[
            {"id": f"msg-{i}", "session_id": f"ses_native_{i}", "time_created": env.now_ms - 6_000,
             "data": {"time": {"created": env.now_ms - 6_000}}}
            for i in range(2)
        ],
        parts=[
            {"message_id": f"msg-{i}", "session_id": f"ses_native_{i}", "ordinal": 1, "type": "tool",
             "time_created": env.now_ms - 4_000,
             "data": {"type": "tool", "name": "shell",
                      "state": {"status": "running", "input": {"command": "cargo build"},
                                "time": {"created": env.now_ms - 4_000}}}}
            for i in range(2)
        ],
    )
    statements = _trace_connects(monkeypatch)
    collector = env.collector(now_func=lambda: clock[0])

    def opencode_sql() -> list[str]:
        return [sql for db, sql in statements if db == "opencode.db"]

    first = collector.collect()
    assert any(t.step_source == "opencode" for t in first.tasks)
    assert len(opencode_sql()) > 0
    assert collector._opencode_sql_count > 0

    statements.clear()
    clock[0] += 5.0
    collector.collect()
    assert opencode_sql() == []  # < 15s per-session throttle

    statements.clear()
    clock[0] += 11.0  # 16s since first check
    collector.collect()
    assert len(opencode_sql()) > 0

    statements.clear()
    clock[0] += 16.0  # budget 4/60s already used by the 2 workers x 2 rounds
    collector.collect()
    assert opencode_sql() == []

    statements.clear()
    clock[0] += 30.0  # 62s after first calls: old timestamps leave the 60s window
    collector.collect()
    assert len(opencode_sql()) > 0


def test_idle_snapshot_has_zero_journal_queries(fake_orca: FakeOrca, monkeypatch) -> None:
    env = fake_orca
    statements = _trace_connects(monkeypatch)
    snapshot = env.collector().collect()
    assert snapshot.running_count == 0
    journal_sql = [
        sql
        for _db, sql in statements
        if "journal_" in sql or "FROM journal_items" in sql
    ]
    assert journal_sql == []
    assert snapshot.source == "sqlite"


def test_fake_db_read_duration_under_50ms(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _three_active_workers(env)
    collector = env.collector()
    collector.collect()  # warm up schema caches
    snapshot = collector.collect()
    assert snapshot.read_duration_ms < 50.0, snapshot.read_duration_ms


def test_all_collector_connections_are_read_only(fake_orca: FakeOrca, monkeypatch) -> None:
    env = fake_orca
    _three_active_workers(env)
    dsns: list[str] = []
    real_connect = sqlite3.connect

    def spy(*args, **kwargs):
        if args:
            dsns.append(str(args[0]))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(collector_module.sqlite3, "connect", spy)
    env.collector().collect()
    assert dsns
    assert all("mode=ro" in dsn for dsn in dsns), dsns

    # A write statement over a mode=ro connection raises OperationalError.
    conn = collector_module._connect_ro(env.session_db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE should_not_exist (x INTEGER)")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("UPDATE journal_chat_state SET last_sequence = 999")
    finally:
        conn.close()


def test_no_network_imports_and_default_collect_never_summarizes(
    fake_orca: FakeOrca, monkeypatch
) -> None:
    monkeypatch.delenv("ORCA_STEP_SUMMARY", raising=False)
    forbidden = {"urllib", "requests", "httpx", "openai", "anthropic"}
    for module in (steps_module, collector_module, eta_module, summarizer_module):
        source = _Path(module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    roots.add(node.module.split(".")[0])
        assert not (roots & forbidden), (module.__name__, roots & forbidden)

    # Collector.collect() never calls the summarizer, even with a stuck step.
    env = fake_orca
    env.add_item("run", 1, "coder-id", "开发托盘步骤提取", "working", last_activity_ms=env.now_ms - 3_000)
    env.add_worker("ctx-run", origin_ref="bot-item:run", assignee_session_id="sess-run")
    env.add_session(
        "sess-run",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 320_000,
                "payload": tool_call_payload("shell", input={"command": "sleep 300"}, state="running"),
            }
        ],
    )
    calls: list[object] = []
    monkeypatch.setattr(
        StepSummarizer,
        "evaluate",
        lambda self, task, now=None: calls.append(task),
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "run")
    assert task.step_stuck_level == "stuck"
    assert calls == []

    # Summary budget/timeout defaults are fixed by the plan.
    assert summarizer_module.DEFAULT_TIMEOUT_SEC == 8.0
    assert summarizer_module.TASK_COOLDOWN_SEC == 600.0
    assert summarizer_module.GLOBAL_COOLDOWN_SEC == 120.0
    assert summarizer_module.HOURLY_BUDGET == 6
