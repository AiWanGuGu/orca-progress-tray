from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from orca_progress_tray import collector as collector_module
from orca_progress_tray.collector import Collector

from conftest import FakeOrca, message_payload, tool_call_payload


def _link_worker_item(
    env: FakeOrca,
    *,
    uid: str,
    dispatch: str,
    title: str = "排查悬浮窗当前步骤来源",
    assignee: str | None = "sess-journal",
    wd_state: str = "ready",
    progress_note: str | None = None,
    progress_updated_at: str | None = None,
) -> None:
    env.add_item(uid, 1, "coder-id", title, "working", last_activity_ms=env.now_ms - 3_000)
    env.link_dispatch(uid, dispatch)
    env.add_worker(
        dispatch,
        wd_state=wd_state,
        origin_ref=f"bot-item:{uid}",
        assignee_session_id=assignee,
        progress_note=progress_note,
        progress_updated_at=progress_updated_at,
    )


def test_assignee_session_journal_gives_precise_step(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _link_worker_item(env, uid="item-journal", dispatch="ctx-journal")
    env.add_session(
        "sess-journal",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {"sequence": 1, "kind": "message", "message_role": "user", "payload": message_payload("user", "开始")},
            {
                "sequence": 2,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 30_000,
                "payload": tool_call_payload(
                    "shell",
                    input={"command": "pytest -q tests/ -x", "cwd": "C:\\workspace\\demo-app"},
                    state="running",
                ),
            },
        ],
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-journal")
    assert task.step_source == "journal"
    assert task.step_kind == "tool"
    assert task.step_state == "running"
    assert task.step_label == "正在执行命令：pytest -q tests/ -x"
    assert "目录：C:\\workspace\\demo-app" in task.step_detail
    assert task.step_tool == "shell"
    assert task.step_started_at == pytest.approx(env.now - 30.0)
    assert task.step_silent_seconds == pytest.approx(30.0, abs=1.0)
    assert task.step_stuck_level == ""


def test_null_assignee_with_progress_note_falls_back_to_note(fake_orca: FakeOrca) -> None:
    env = fake_orca
    note = "Retrying the model API: OpenCode hit a temporary problem and is retrying. Retry 2."
    _link_worker_item(
        env,
        uid="item-note",
        dispatch="ctx-note",
        assignee=None,
        progress_note=note,
        progress_updated_at="2026-12-15 10:00:00",
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-note")
    assert task.step_source == "progress_note"
    assert task.step_kind == "note"
    assert task.step_state == "running"
    assert task.step_label.startswith("Retrying the model API")
    assert len(task.step_label) <= 28
    assert task.step_detail.startswith("Retrying the model API")


def test_starting_worker_state_is_queued(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _link_worker_item(
        env,
        uid="item-starting",
        dispatch="ctx-starting",
        assignee=None,
        wd_state="starting",
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-starting")
    assert task.step_state == "queued"
    assert task.step_kind == "queue"
    assert task.step_label == "正在启动 / 排队中"
    assert task.step_source == "progress_note"


def test_opencode_db_running_part_used_when_journal_has_no_tool_call(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _link_worker_item(env, uid="item-oc", dispatch="ctx-oc", assignee="sess-oc")
    env.add_session("sess-oc", last_activity_ms=env.now_ms - 2_000, journal_rows=[])
    env.add_agent_session_record("sess-oc", "opencode", "ses_oc_native")
    env.add_opencode_db(
        sessions=[{"id": "ses_oc_native", "title": "oc worker"}],
        messages=[
            {
                "id": "msg-1",
                "session_id": "ses_oc_native",
                "type": "assistant",
                "seq": 1,
                "time_created": env.now_ms - 6_000,
                "time_updated": env.now_ms - 4_000,
                "data": {"time": {"created": env.now_ms - 6_000}},
            }
        ],
        parts=[
            {
                "message_id": "msg-1",
                "session_id": "ses_oc_native",
                "ordinal": 1,
                "type": "tool",
                "time_created": env.now_ms - 4_000,
                "time_updated": env.now_ms - 3_000,
                "data": {
                    "type": "tool",
                    "name": "shell",
                    "state": {
                        "status": "running",
                        "input": {"command": "cargo build --release"},
                        "time": {"created": env.now_ms - 4_000},
                    },
                },
            }
        ],
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-oc")
    assert task.step_source == "opencode"
    assert task.step_label == "正在执行命令：cargo build --release"
    assert task.step_state == "running"
    assert task.step_stuck_level == ""
    assert snapshot.errors == []


def test_missing_opencode_db_is_disabled_and_degrades_to_none(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _link_worker_item(env, uid="item-none", dispatch="ctx-none", assignee="sess-none")
    env.add_session("sess-none", last_activity_ms=env.now_ms - 2_000, journal_rows=[])
    env.add_agent_session_record("sess-none", "opencode", "ses_none_native")
    assert not (env.root / "opencode.db").exists()
    collector = env.collector()
    assert collector.opencode_db is None
    snapshot = collector.collect()
    task = next(t for t in snapshot.tasks if t.id == "item-none")
    assert task.step_source == "none"
    assert task.step_label == "执行中…"
    assert task.step_stuck_level == ""
    assert snapshot.errors == []


def test_legacy_journal_schema_without_epoch_hidden_root_degrades(tmp_path: Path) -> None:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("coder-id", "代码开发", "bot-6")
    legacy_db = tmp_path / "legacy-session.db"
    with sqlite3.connect(legacy_db) as conn:
        conn.executescript(
            """
            CREATE TABLE journal_items (
                session_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                kind TEXT,
                message_role TEXT,
                assistant_prose INTEGER DEFAULT 0,
                payload_json TEXT,
                placement_json TEXT,
                live_work INTEGER DEFAULT 0
            );
            CREATE TABLE journal_provider_activity (
                session_id TEXT, epoch TEXT, fence INTEGER, last_activity_at INTEGER
            );
            CREATE TABLE journal_chat_state (
                session_id TEXT, last_activity_at INTEGER
            );
            """
        )
        conn.execute(
            "INSERT INTO journal_provider_activity VALUES (?,?,?,?)",
            ("sess-legacy", "epoch", 1, env.now_ms - 2_000),
        )
        conn.execute(
            "INSERT INTO journal_chat_state VALUES (?,?)",
            ("sess-legacy", env.now_ms - 2_000),
        )
        conn.execute(
            "INSERT INTO journal_items VALUES (?,?,?,?,?,?,?,?)",
            (
                "sess-legacy",
                1,
                "tool-call",
                None,
                0,
                json.dumps(tool_call_payload("read", input={"path": "/repo/legacy.py"}, state="running")),
                json.dumps({"observedAt": env.now_ms - 10_000}),
                0,
            ),
        )
        conn.commit()
    env.session_db = legacy_db
    _link_worker_item(env, uid="item-legacy", dispatch="ctx-legacy", assignee="sess-legacy")
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-legacy")
    assert task.step_source == "journal"
    assert task.step_label == "正在读取文件：legacy.py"
    assert task.step_silent_seconds == pytest.approx(10.0, abs=1.0)


def test_missing_visible_position_index_falls_back_to_plain_query(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _link_worker_item(env, uid="item-idx", dispatch="ctx-idx", assignee="sess-idx")
    env.add_session(
        "sess-idx",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 5_000,
                "payload": tool_call_payload("edit", input={"path": "src/app.py"}, state="running"),
            }
        ],
    )
    with sqlite3.connect(env.session_db) as conn:
        conn.execute("DROP INDEX journal_items_visible_position")
        conn.commit()
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-idx")
    assert task.step_source == "journal"
    assert task.step_label == "正在修改文件：app.py"
    assert task.step_silent_seconds == pytest.approx(5.0, abs=1.0)
    assert snapshot.errors == []


def test_unchanged_last_sequence_hits_cache_and_skips_journal_queries(
    fake_orca: FakeOrca, monkeypatch
) -> None:
    env = fake_orca
    _link_worker_item(env, uid="item-cache", dispatch="ctx-cache", assignee="sess-cache")
    env.add_session(
        "sess-cache",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 40_000,
                "payload": tool_call_payload(
                    "shell", input={"command": "npm install && npm test"}, state="running"
                ),
            }
        ],
    )
    statements: list[str] = []
    real_connect = collector_module._connect_ro

    def traced_connect(path):
        conn = real_connect(path)
        conn.set_trace_callback(lambda sql: statements.append(str(sql)))
        return conn

    monkeypatch.setattr(collector_module, "_connect_ro", traced_connect)
    collector = env.collector()
    first = collector.collect()
    task = next(t for t in first.tasks if t.id == "item-cache")
    assert task.step_label == "正在执行命令：npm install"
    def _step_queries(sql_list: list[str]) -> list[str]:
        return [
            sql
            for sql in sql_list
            if (
                "FROM journal_items" in sql
                and "journal_items_unsettled" not in sql
                and "session_id IN (" not in sql
                and "sqlite_master" not in sql
            )
        ]

    first_journal_selects = _step_queries(statements)
    assert len(first_journal_selects) >= 1

    # Second collect with the same (epoch, last_sequence): Q1/Q2 skipped.
    statements.clear()
    second = collector.collect()
    task2 = next(t for t in second.tasks if t.id == "item-cache")
    assert task2.step_label == "正在执行命令：npm install"
    second_journal_selects = _step_queries(statements)
    assert second_journal_selects == []
    # Q0 (chat state PK lookup) is still the only journal-related check.
    assert any("FROM journal_chat_state" in sql for sql in statements)
