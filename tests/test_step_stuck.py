from __future__ import annotations

import sqlite3

import pytest

from orca_progress_tray import collector as collector_module
from orca_progress_tray.collector import (
    RETRY_STALL_MIN_SECONDS,
    SILENT_PROGRESS_THRESHOLD_SEC,
    STALL_THRESHOLD_SEC,
)
from orca_progress_tray.prober import Prober
from orca_progress_tray.steps import classify_stuck_level
from orca_progress_tray.models import TrayState

from conftest import FakeOrca, message_payload, tool_call_payload


def _add_live_worker(
    env: FakeOrca,
    *,
    uid: str = "task-step",
    dispatch: str = "ctx-step",
    session: str = "sess-step",
    session_rows: list[dict] | None = None,
    item_age_ms: int = 5_000,
) -> None:
    env.add_item(
        uid,
        1,
        "coder-id",
        "排查托盘步骤卡点问题",
        "working",
        created_ms=env.now_ms - 2 * 3600 * 1000,
        last_activity_ms=env.now_ms - item_age_ms,
    )
    env.link_dispatch(uid, dispatch)
    env.add_worker(
        dispatch,
        origin_ref=f"bot-item:{uid}",
        assignee_session_id=session,
        dispatched_at=collector_module.datetime.fromtimestamp(
            env.now - 600, tz=collector_module.timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S"),
        wd_created_at=collector_module.datetime.fromtimestamp(
            env.now - 600, tz=collector_module.timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S"),
    )
    env.add_session(
        session,
        last_activity_ms=env.now_ms - 2_000,
        chat_activity_ms=env.now_ms - 2_000,
        journal_rows=session_rows or [],
    )


def test_step_stuck_thresholds_149_150_300_and_configurable() -> None:
    assert classify_stuck_level(149.0, "running", "sleep 100") == ""
    assert classify_stuck_level(149.9, "running", "sleep 100") == ""
    assert classify_stuck_level(150.0, "running", "sleep 100") == "warn"
    assert classify_stuck_level(299.9, "running", "sleep 100") == "warn"
    assert classify_stuck_level(300.0, "running", "sleep 100") == "stuck"
    assert classify_stuck_level(900.0, "running", "sleep 100") == "stuck"
    # Optional settings override.
    cfg = {"warn_seconds": 30, "stuck_seconds": 60, "awaiting_model_stuck_seconds": 40}
    assert classify_stuck_level(29, "running", "ls", cfg) == ""
    assert classify_stuck_level(30, "running", "ls", cfg) == "warn"
    assert classify_stuck_level(60, "running", "ls", cfg) == "stuck"


def test_awaiting_model_stuck_at_180_seconds() -> None:
    assert classify_stuck_level(120.0, "awaiting_model", "") == ""
    assert classify_stuck_level(150.0, "awaiting_model", "") == "warn"
    assert classify_stuck_level(179.9, "awaiting_model", "") == "warn"
    assert classify_stuck_level(180.0, "awaiting_model", "") == "stuck"


def test_whitelisted_long_command_thresholds_are_tripled() -> None:
    assert classify_stuck_level(400.0, "running", "pytest -q tests/") == ""
    assert classify_stuck_level(449.0, "running", "pip install -r requirements.txt") == ""
    assert classify_stuck_level(450.0, "running", "pytest -q tests/") == "warn"
    assert classify_stuck_level(899.0, "running", "cargo build --release") == "warn"
    assert classify_stuck_level(900.0, "running", "cargo build --release") == "stuck"
    # sleep / wait / tail -f are never exempt (normal thresholds).
    assert classify_stuck_level(150.0, "running", "sleep 300") == "warn"
    assert classify_stuck_level(300.0, "running", "sleep 300") == "stuck"
    assert classify_stuck_level(300.0, "running", "pytest -q && sleep 60") == "stuck"
    assert classify_stuck_level(300.0, "running", "tail -f render.log") == "stuck"


def test_last_sequence_progress_resets_silence_and_never_escalates(fake_orca: FakeOrca) -> None:
    env = fake_orca
    old_ms = env.now_ms - 320_000
    _add_live_worker(
        env,
        session_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": old_ms,
                "payload": tool_call_payload(
                    "shell", input={"command": "sleep 300"}, state="running"
                ),
            }
        ],
    )
    clock = [env.now]
    collector = env.collector(now_func=lambda: clock[0])
    first = collector.collect()
    task = next(t for t in first.tasks if t.id == "task-step")
    assert task.step_label == "正在执行命令：sleep 300"
    assert task.step_state == "running"
    assert task.step_stuck_level == "stuck"
    assert task.step_silent_seconds == pytest.approx(320.0, abs=2.0)
    assert task.is_stalled is False
    assert first.tray_state == TrayState.RUNNING

    # Cache hit: same (epoch, last_sequence) reuses the step and only advances
    # the silent duration by wall clock.
    clock[0] += 20.0
    second = collector.collect()
    task2 = next(t for t in second.tasks if t.id == "task-step")
    assert task2.step_label == "正在执行命令：sleep 300"
    assert task2.step_silent_seconds == pytest.approx(task.step_silent_seconds + 20.0, abs=1.0)

    # New journal row + last_sequence increment = progress → silence resets.
    now_ms = int(clock[0] * 1000)
    with sqlite3.connect(env.session_db) as conn:
        conn.execute(
            "INSERT INTO journal_items (session_id, epoch, sequence, sequence_index, ordinal, item_id, "
            "revision, turn_id, kind, message_role, assistant_prose, lifecycle_state, payload_json, "
            "placement_json, live_work, hidden, root) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "sess-step",
                "e1",
                2,
                2,
                2,
                "sess-step:2",
                1,
                "",
                "tool-call",
                None,
                0,
                "running",
                collector_module.json.dumps(
                    tool_call_payload(
                        "edit",
                        input={"path": "C:\\repo\\edit.py"},
                        state="running",
                    )
                ),
                collector_module.json.dumps({"observedAt": now_ms - 2_000}),
                0,
                0,
                1,
            ),
        )
        conn.execute(
            "UPDATE journal_chat_state SET last_sequence = 2, last_activity_at = ? WHERE session_id = ?",
            (now_ms - 2_000, "sess-step"),
        )
        conn.execute(
            "UPDATE journal_provider_activity SET last_activity_at = ? WHERE session_id = ?",
            (now_ms - 2_000, "sess-step"),
        )
        conn.commit()
    with sqlite3.connect(env.bot_items_db) as items_conn:
        items_conn.execute(
            "UPDATE items SET last_activity_at = ?, updated_at = ? WHERE uid = ?",
            (now_ms - 2_000, now_ms - 2_000, "task-step"),
        )
        items_conn.commit()
    third = collector.collect()
    task3 = next(t for t in third.tasks if t.id == "task-step")
    assert task3.step_label == "正在修改文件：edit.py"
    assert task3.step_stuck_level == ""
    assert task3.step_silent_seconds <= 3.0
    assert task3.is_stalled is False
    assert third.tray_state == TrayState.RUNNING


def test_awaiting_model_step_marks_stuck_only_at_step_level(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_live_worker(
        env,
        uid="task-model",
        dispatch="ctx-model",
        session="sess-model",
        session_rows=[
            {
                "sequence": 1,
                "kind": "message",
                "message_role": "reasoning",
                "observedAt": env.now_ms - 200_000,
                "payload": message_payload("reasoning"),
            }
        ],
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "task-model")
    assert task.step_kind == "model"
    assert task.step_state == "awaiting_model"
    assert task.step_label == "模型思考中…"
    assert task.step_stuck_level == "stuck"
    assert task.step_silent_seconds >= 180.0
    assert task.is_stalled is False  # whole-task stall is still 10 minutes
    assert snapshot.tray_state == TrayState.RUNNING
    assert snapshot.stalled_count == 0


def test_step_stuck_never_sets_is_stalled_tray_state_or_prober(fake_orca: FakeOrca, tmp_path: Path) -> None:
    # Guardrail thresholds for the existing real-stall machinery are untouched.
    assert STALL_THRESHOLD_SEC == 600.0
    assert SILENT_PROGRESS_THRESHOLD_SEC == 480.0
    assert RETRY_STALL_MIN_SECONDS == 60.0

    env = fake_orca
    _add_live_worker(
        env,
        session_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 330_000,
                "payload": tool_call_payload(
                    "shell", input={"command": "sleep 300"}, state="running"
                ),
            }
        ],
    )
    collector = env.collector()
    snapshot = collector.collect()
    task = next(t for t in snapshot.tasks if t.id == "task-step")
    assert task.step_stuck_level == "stuck"
    assert task.is_stalled is False
    assert task.stall_kind == ""
    assert task.stalled_seconds == 0.0
    assert task.probe_count == 0
    assert task.probe_lost is False
    assert snapshot.stalled_count == 0
    assert snapshot.tray_state == TrayState.RUNNING

    # Applying Prober decoration must not turn a step-stuck task into a probe.
    prober = Prober(
        collector=collector,
        settings_path=tmp_path / "prober-settings.json",
        state_path=tmp_path / "prober-state.json",
    )
    prober.apply_state(snapshot, now=env.now)
    assert task.probe_count == 0
    assert task.is_stalled is False
    assert snapshot.tray_state == TrayState.RUNNING

    # A step running 330s while the whole task is silent 601s still uses the
    # original whole-task 10-minute silent-stall semantics (unchanged).
    env.add_item(
        "task-whole-stall",
        2,
        "coder-id",
        "整卡静默十分钟",
        "working",
        created_ms=env.now_ms - 3600_000,
        last_activity_ms=env.now_ms - 601_000,
    )
    stalled_snap = collector.collect()
    whole = next(t for t in stalled_snap.tasks if t.id == "task-whole-stall")
    assert whole.is_stalled is True
    assert whole.stage.startswith(collector_module.STALL_PREFIX)
    assert stalled_snap.tray_state == TrayState.STALLED

    # Short item-level silence (599s) is still normal (threshold boundary intact).
    env.add_item(
        "task-almost-stall",
        3,
        "coder-id",
        "差一秒才到整卡阈值",
        "working",
        created_ms=env.now_ms - 3600_000,
        last_activity_ms=env.now_ms - 599_000,
    )
    almost = next(t for t in collector.collect().tasks if t.id == "task-almost-stall")
    assert almost.is_stalled is False
