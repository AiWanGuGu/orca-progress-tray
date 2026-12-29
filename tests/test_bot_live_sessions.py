from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from conftest import FakeOrca, message_payload
from orca_progress_tray.collector import summarize_background_command
from orca_progress_tray.models import TaskStatus
from orca_progress_tray.tray_app import source_fingerprint


def _bot_record(
    env: FakeOrca,
    launch_dir: Path,
    *,
    provider: str = "antigravity",
    turn_state: str = "open",
    claim: str = "live",
    renewed_ms: int | None = None,
    updated_ms: int | None = None,
    turn_at_ms: int | None = None,
) -> dict:
    renewed = env.now_ms - 1_000 if renewed_ms is None else renewed_ms
    updated = renewed if updated_ms is None else updated_ms
    turn_at = env.now_ms - 20_000 if turn_at_ms is None else turn_at_ms
    return {
        "schemaVersion": 2,
        "sessionId": "placeholder",
        "provider": provider,
        "launchDirectory": str(launch_dir),
        "conversationName": "Home",
        "updatedAt": updated,
        "lease": {
            "claimStatus": claim,
            "lastRenewedAt": renewed,
            "ownerProcess": {"pid": 1234},
        },
        "lastTurn": {"state": turn_state, "at": turn_at},
    }


def _turn_payload(state: str, started_ms: int) -> dict:
    return {"body": {"kind": "turn", "state": state, "startedAt": started_ms}}


def _background_payload(
    label: str,
    *,
    task_id: str = "call_1",
    state: str = "working",
    started_ms: int,
    settled_ms: int | None = None,
) -> dict:
    block = {
        "type": "background-task",
        "taskId": task_id,
        "parentToolUseId": task_id,
        "startedAt": started_ms,
        "state": state,
        "kind": "command",
        "label": label,
    }
    if settled_ms is not None:
        block["settledAt"] = settled_ms
    return {
        "body": {
            "kind": "message",
            "role": "system",
            "blocks": [
                {"type": "text", "text": f'Started background command "{label}"'},
                block,
            ],
        }
    }


def _exec_session_sql(env: FakeOrca, sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(env.session_db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _invoice_background_session(env: FakeOrca) -> tuple[str, str, str, Path]:
    env.add_bot("invoice-id", "票据管家", "bot-10")
    session_id = "acc676e4-ae60-4176-8d5f-ff36ab9be4ab"
    label = (
        "Set-Location 'C:\\workspace\\billing-engine'; "
        "C:\\workspace\\billing-engine\\.venv\\Scripts\\python.exe -X utf8 "
        "-m invoice_collector.cli run --quarter current --json"
    )
    started_ms = env.now_ms - 17 * 60 * 1000
    env.add_session(
        session_id,
        last_activity_ms=env.now_ms - 12 * 60 * 1000,
        journal_rows=[
            {
                "sequence": 10,
                "kind": "turn",
                "lifecycle_state": "running",
                "observedAt": started_ms,
                "payload": _turn_payload("running", started_ms),
            },
            {
                "sequence": 11,
                "kind": "message",
                "message_role": "user",
                "observedAt": started_ms,
                "payload": message_payload(
                    "user",
                    "──── From: ORCA_SESSION_ID:x (handoff) ────\n"
                    "Subject: 主人明确 2026Q4 极简报表口径（只要这 4 项）\n"
                    "主人刚明确了本次极简报表要求",
                ),
            },
            {
                "sequence": 12,
                "kind": "message",
                "message_role": "system",
                "live_work": 1,
                "observedAt": started_ms,
                "payload": _background_payload(label, state="working", started_ms=started_ms),
            },
            {
                "sequence": 13,
                "kind": "message",
                "message_role": "reasoning",
                "observedAt": env.now_ms - 16 * 60 * 1000,
                "payload": message_payload("reasoning", "waiting for callback"),
            },
            {
                "sequence": 15,
                "kind": "message",
                "message_role": "assistant",
                "observedAt": env.now_ms - 10 * 60 * 1000,
                "payload": message_payload("assistant", "NO_REPLY"),
            },
        ],
    )
    launch = env.bots_dir / "bot-10"
    env.add_agent_session_record(
        session_id,
        provider="antigravity",
        record=_bot_record(env, launch, turn_at_ms=started_ms),
    )
    return session_id, label, "invoice-id", launch


def test_new_bot_is_discovered_and_renamed_without_restart(tmp_path: Path) -> None:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("boss-id", "Boss", "boss")
    collector = env.collector()
    assert collector.collect().tasks == []

    # A Bot created after the collector/tray is already running.
    env.add_bot("invoice-id", "票据管家", "bot-10")
    launch = env.bots_dir / "bot-10"
    env.add_session(
        "sess-home",
        last_activity_ms=env.now_ms - 1_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "turn",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 20_000,
                "payload": _turn_payload("running", env.now_ms - 20_000),
            },
            {
                "sequence": 2,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload(
                    "user", "──── From: x ────\nSubject: 季度票据汇总\n请处理"
                ),
            },
        ],
    )
    env.add_agent_session_record(
        "sess-home",
        provider="antigravity",
        record=_bot_record(env, launch, turn_at_ms=env.now_ms - 20_000),
    )
    snapshot = collector.collect()
    task = next(t for t in snapshot.tasks if t.id == "session:sess-home")
    assert task.bot == "票据管家"
    assert task.title == "季度票据汇总"
    assert task.status == TaskStatus.RUNNING

    # Renaming bot.json is picked up by the same collector instance.
    (launch / "bot.json").write_text(
        json.dumps({"id": "invoice-id", "name": "票据管家Pro"}, ensure_ascii=False),
        encoding="utf-8",
    )
    renamed = next(t for t in collector.collect().tasks if t.id == "session:sess-home")
    assert renamed.bot == "票据管家Pro"


def test_bot_waiting_background_command_with_no_reply_is_live_and_disappears_when_done(
    tmp_path: Path,
) -> None:
    env = FakeOrca(tmp_path / "orca")
    session_id, label, bot_id, launch = _invoice_background_session(env)
    collector = env.collector()
    snapshot = collector.collect()
    task = next(t for t in snapshot.tasks if t.id == f"session:{session_id}")
    assert task.bot == "票据管家"
    assert task.bot_id == bot_id
    assert task.title == "主人明确 2026Q4 极简报表口径（只要这 4 项）"
    assert task.status == TaskStatus.RUNNING
    assert task.stage == "运行后台命令：invoice_collector.cli run --quarter current --json"
    assert task.executor == "Gemini"
    assert "后台命令" in task.step_label
    assert task.step_detail == label
    assert task.step_source == "journal"
    assert task.is_stalled is False
    assert task.step_stuck_level == ""
    # Elapsed counts from the long-running background command / turn start.
    assert snapshot.refreshed_at - task.started_at >= 16 * 60

    # Once the background task settles and the turn closes, no ghost card remains.
    done_payload = _background_payload(
        label,
        state="done",
        started_ms=env.now_ms - 17 * 60 * 1000,
        settled_ms=env.now_ms - 1_000,
    )
    _exec_session_sql(
        env,
        "UPDATE journal_items SET payload_json = ?, live_work = 0 WHERE session_id = ? AND sequence = 12",
        (json.dumps(done_payload, ensure_ascii=False), session_id),
    )
    _exec_session_sql(
        env,
        "UPDATE journal_items SET lifecycle_state = 'completed', payload_json = ? WHERE session_id = ? AND sequence = 10",
        (json.dumps(_turn_payload("completed", env.now_ms - 17 * 60 * 1000), ensure_ascii=False), session_id),
    )
    settled_record = _bot_record(
        env,
        launch,
        turn_state="settled",
        claim="released",
        renewed_ms=env.now_ms - 5 * 60 * 1000,
        updated_ms=env.now_ms - 1_000,
        turn_at_ms=env.now_ms - 17 * 60 * 1000,
    )
    _exec_session_sql(
        env,
        "UPDATE agent_session_records SET record_json = ? WHERE session_id = ?",
        (json.dumps(settled_record, ensure_ascii=False), session_id),
    )
    after = collector.collect()
    assert f"session:{session_id}" not in {t.id for t in after.tasks}


def test_bot_no_reply_open_turn_without_background_task_still_visible(tmp_path: Path) -> None:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("invoice-id", "票据管家", "bot-10")
    launch = env.bots_dir / "bot-10"
    env.add_session(
        "sess-noreply",
        journal_rows=[
            {
                "sequence": 1,
                "kind": "turn",
                "lifecycle_state": "running",
                "payload": _turn_payload("running", env.now_ms - 30_000),
            },
            {
                "sequence": 2,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "Subject: 后台回调等待\n等回调"),
            },
            {
                "sequence": 3,
                "kind": "message",
                "message_role": "assistant",
                "observedAt": env.now_ms - 5_000,
                "payload": message_payload("assistant", "NO_REPLY"),
            },
        ],
    )
    env.add_agent_session_record(
        "sess-noreply",
        provider="antigravity",
        record=_bot_record(env, launch, turn_at_ms=env.now_ms - 30_000),
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "session:sess-noreply")
    assert task.bot == "票据管家"
    assert task.status == TaskStatus.RUNNING
    assert task.stage == "正在推进后续步骤…"
    assert task.step_label == "正在推进后续步骤…"


def test_stale_or_covered_bot_session_never_duplicates_or_ghosts(tmp_path: Path) -> None:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("invoice-id", "票据管家", "bot-10")
    launch = env.bots_dir / "bot-10"
    # 1) Stale lease heartbeat must not leave a zombie Bot card.
    env.add_session(
        "sess-zombie",
        journal_rows=[
            {
                "sequence": 1,
                "kind": "turn",
                "lifecycle_state": "running",
                "payload": _turn_payload("running", env.now_ms - 900_000),
            },
            {
                "sequence": 2,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "Subject: 旧任务\n旧任务"),
            },
        ],
    )
    env.add_agent_session_record(
        "sess-zombie",
        provider="antigravity",
        record=_bot_record(
            env,
            launch,
            renewed_ms=env.now_ms - 600_000,
            updated_ms=env.now_ms - 600_000,
            turn_at_ms=env.now_ms - 900_000,
        ),
    )
    # 2) A session already represented by a live item card is not duplicated.
    env.add_item(
        "item-live",
        1,
        "invoice-id",
        "票据整理任务",
        "working",
        chat_id="sess-covered",
    )
    env.add_session(
        "sess-covered",
        journal_rows=[
            {
                "sequence": 1,
                "kind": "turn",
                "lifecycle_state": "running",
                "payload": _turn_payload("running", env.now_ms - 20_000),
            },
            {
                "sequence": 2,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "Subject: 票据整理\n处理中"),
            },
        ],
    )
    env.add_agent_session_record(
        "sess-covered",
        provider="antigravity",
        record=_bot_record(env, launch, turn_at_ms=env.now_ms - 20_000),
    )
    snapshot = env.collector().collect()
    ids = {t.id for t in snapshot.tasks}
    assert "session:sess-zombie" not in ids
    assert "session:sess-covered" not in ids
    assert "item-live" in ids


def test_source_fingerprint_tracks_new_and_renamed_bot_json(tmp_path: Path) -> None:
    bots_dir = tmp_path / "bots"
    bots_dir.mkdir()
    fake = SimpleNamespace(bots_dir=bots_dir)
    base = source_fingerprint(fake)

    bot_dir = bots_dir / "bot-10"
    bot_dir.mkdir()
    bot_json = bot_dir / "bot.json"
    bot_json.write_text(json.dumps({"id": "invoice-id", "name": "票据管家"}, ensure_ascii=False), encoding="utf-8")
    created = source_fingerprint(fake)
    assert created != base

    bot_json.write_text(json.dumps({"id": "invoice-id", "name": "票据管家Pro"}, ensure_ascii=False), encoding="utf-8")
    assert source_fingerprint(fake) != created


def test_summarize_background_command_prefers_python_module_and_handles_plain_shell() -> None:
    label = (
        "Set-Location 'C:\\workspace\\billing-engine'; "
        "C:\\workspace\\billing-engine\\.venv\\Scripts\\python.exe -X utf8 "
        "-m invoice_collector.cli run --quarter current --json"
    )
    assert (
        summarize_background_command(label)
        == "invoice_collector.cli run --quarter current --json"
    )
    assert summarize_background_command("sleep 5") == "sleep 5"
