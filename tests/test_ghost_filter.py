from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from orca_progress_tray.collector import Collector, looks_like_completion_text
from orca_progress_tray.prober import PROBE_TEXT, Prober

from conftest import FakeOrca, tool_call_payload, utc_db


@pytest.fixture(autouse=True)
def _fixed_orca_cli(monkeypatch):
    """Keep exact CLI argv assertions deterministic across machines."""

    monkeypatch.setattr("orca_progress_tray.prober.resolve_orca_cli", lambda explicit=None: "orca")
    monkeypatch.setattr("orca_progress_tray.collector.resolve_orca_cli", lambda explicit=None: "orca")


def _live_work_session(env: FakeOrca, session_id: str, *, age_seconds: int = 15 * 60) -> None:
    """Create a session whose newest journal row still carries live_work=1."""

    env.add_session(
        session_id,
        last_activity_ms=env.now_ms - age_seconds * 1000,
        journal_rows=[
            {"sequence": 1, "kind": "message", "message_role": "user", "payload": {"body": {"kind": "message", "role": "user", "blocks": [{"type": "text", "text": "处理历史任务"}]}}},
            {"sequence": 2, "kind": "tool-call", "payload": tool_call_payload("bash"), "live_work": 1},
        ],
    )


def test_settled_dispatch_session_filters_stale_live_work(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Invoice-style ghost: succeeded dispatch, yet the session's newest row has live_work=1.
    env.add_worker(
        "ctx-invoice-ghost",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：1:1 复刻商业 Invoice",
        origin_ref=None,
        assignee_session_id="sess-invoice-ghost",
        dispatched_at=utc_db(env.now - 3600),
        completed_at=utc_db(env.now - 1200),
    )
    _live_work_session(env, "sess-invoice-ghost", age_seconds=900)

    # A still-active dispatch in the same session must NOT mark the session settled.
    env.add_worker(
        "ctx-still-active",
        wd_state="ready",
        dc_status="dispatched",
        task_title="真正仍在执行的任务",
        assignee_session_id="sess-mixed",
        dispatched_at=utc_db(env.now - 60),
    )
    env.add_worker(
        "ctx-old-done",
        wd_state="succeeded",
        dc_status="completed",
        task_title="同一会话里更早的完工任务",
        assignee_session_id="sess-mixed",
        dispatched_at=utc_db(env.now - 7200),
        completed_at=utc_db(env.now - 3600),
    )
    env.add_session(
        "sess-mixed",
        last_activity_ms=env.now_ms - 5_000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read"), "live_work": 1}],
    )

    snapshot = env.collector().collect()
    ids = {task.id for task in snapshot.tasks}
    assert "session:sess-invoice-ghost" not in ids
    assert "ctx-invoice-ghost" not in ids
    assert "ctx-old-done" not in ids
    assert "ctx-still-active" in ids
    # The active worker's own session is represented by the worker card, never duplicated.
    assert "session:sess-mixed" not in ids
    assert len(snapshot.tasks) == 1
    assert snapshot.stalled_count == 0


def test_worker_done_message_filters_active_dispatch_and_session(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # 1) Active by dispatch state, but messages has worker_done with payload.dispatchId.
    env.add_worker(
        "ctx-wd",
        wd_state="ready",
        dc_status="dispatched",
        task_title="已发 worker_done 的残留 Worker",
        assignee_session_id="sess-wd",
    )
    _live_work_session(env, "sess-wd", age_seconds=1000)
    env.add_message("msg-done-1", payload={"dispatchId": "ctx-wd", "outcome": "succeeded"})

    # 2) worker_done associated only via sender_pane_key session uuid.
    session_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    env.add_worker(
        "ctx-wd2",
        wd_state="ready",
        dc_status="dispatched",
        task_title="仅通过会话匹配的 worker_done",
        assignee_session_id=session_uuid,
    )
    env.add_message(
        "msg-done-2",
        payload={},
        from_handle="structworker_x",
        sender_pane_key=f"structured-agent-session-{session_uuid}:pane-key",
    )
    _live_work_session(env, session_uuid, age_seconds=1000)

    # 3) worker_done associated via message_dispatch_provenance table.
    env.add_worker(
        "ctx-wd3",
        wd_state="starting",
        dc_status="dispatched",
        task_title="通过 provenance 匹配的 worker_done",
        assignee_session_id="sess-wd3",
    )
    env.add_message("msg-done-3", payload={}, provenance_dispatch_id="ctx-wd3")

    # 4) A normal live worker without worker_done must survive.
    env.add_worker(
        "ctx-alive",
        wd_state="ready",
        dc_status="dispatched",
        task_title="真正在运行的 Worker",
        assignee_session_id="sess-alive",
    )
    env.add_session(
        "sess-alive",
        last_activity_ms=env.now_ms - 4000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("edit")}],
    )

    snapshot = env.collector().collect()
    ids = {task.id for task in snapshot.tasks}
    assert "ctx-wd" not in ids and "session:sess-wd" not in ids
    assert "ctx-wd2" not in ids and f"session:{session_uuid}" not in ids
    assert "ctx-wd3" not in ids
    assert "ctx-alive" in ids
    assert len(snapshot.tasks) == 1
    assert snapshot.tasks[0].stage == "编辑代码"
    assert snapshot.stalled_count == 0


def test_old_worker_done_does_not_hide_new_active_dispatch_on_same_session(fake_orca: FakeOrca) -> None:
    env = fake_orca
    reused_session = "11111111-2222-3333-4444-555555555555"
    # Earlier dispatch completed and sent worker_done (payload carries its dispatch id).
    env.add_worker(
        "ctx-old-done",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：上一轮已完工任务",
        assignee_session_id=reused_session,
        dispatched_at=utc_db(env.now - 3000),
        completed_at=utc_db(env.now - 1200),
    )
    env.add_message(
        "msg-old-done",
        payload={"dispatchId": "ctx-old-done", "outcome": "succeeded"},
        sender_pane_key=f"structured-agent-session-{reused_session}:pane-1",
    )
    # A brand-new active dispatch reuses the same session for a follow-up task.
    env.add_item("item-reuse", 5, "coder-id", "复用会话的新任务", "working", last_activity_ms=env.now_ms - 3000)
    env.add_worker(
        "ctx-new-active",
        wd_state="ready",
        dc_status="dispatched",
        task_title="任务书：New messages",
        origin_ref="bot-item:item-reuse",
        assignee_session_id=reused_session,
        dispatched_at=utc_db(env.now - 60),
    )
    env.add_session(
        reused_session,
        last_activity_ms=env.now_ms - 3000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read"), "live_work": 1}],
    )

    snapshot = env.collector().collect()
    assert [task.id for task in snapshot.tasks] == ["item-reuse"]
    task = snapshot.tasks[0]
    assert task.dispatch_id == "ctx-new-active"
    assert task.orca_session_id == reused_session
    assert task.executor == "DeepSeek 4.1"
    assert task.stage == "读取文件"
    assert task.is_stalled is False
    assert snapshot.stalled_count == 0


def test_closed_or_canceled_origin_item_filters_ghost_worker(fake_orca: FakeOrca) -> None:
    env = fake_orca
    for status, uid, dispatch_id, session_id in [
        ("done", "item-done", "ctx-done", "sess-done-ghost"),
        ("canceled", "item-canceled", "ctx-canceled", "sess-canceled-ghost"),
    ]:
        env.add_item(uid, 1, "coder-id", f"{status} 主条目", status, last_activity_ms=env.now_ms - 1_800_000)
        env.add_worker(
            dispatch_id,
            wd_state="ready",
            dc_status="dispatched",
            task_title="残留 Worker 不应显示",
            origin_ref=f"bot-item:{uid}",
            assignee_session_id=session_id,
        )
        _live_work_session(env, session_id, age_seconds=1000)

    # Open item without a competing active dispatch remains visible.
    env.add_item("item-open", 2, "coder-id", "仍在进行的条目", "working", last_activity_ms=env.now_ms - 3000)
    env.link_dispatch("item-open", "ctx-open")
    env.add_worker(
        "ctx-open",
        wd_state="ready",
        dc_status="dispatched",
        task_title="任务书：正常 Worker",
        origin_ref="bot-item:item-open",
        assignee_session_id="sess-open",
    )
    env.add_session("sess-open", last_activity_ms=env.now_ms - 3000)

    snapshot = env.collector().collect()
    ids = {task.id for task in snapshot.tasks}
    assert "ctx-done" not in ids and "session:sess-done-ghost" not in ids
    assert "ctx-canceled" not in ids and "session:sess-canceled-ghost" not in ids
    assert "item-open" in ids and "ctx-open" not in ids
    assert len(snapshot.tasks) == 1
    assert snapshot.tasks[0].dispatch_id == "ctx-open"


def test_item_switched_to_newer_active_dispatch_filters_old_worker(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("item-switch", 3, "coder-id", "已切换新 Worker 的任务", "working", last_activity_ms=env.now_ms - 3000)
    env.link_dispatch("item-switch", "ctx-old")  # older link
    env.link_dispatch("item-switch", "ctx-new")  # newest link (rowid order → first)
    env.add_worker(
        "ctx-old",
        wd_state="ready",
        dc_status="dispatched",
        task_title="任务书：旧 Worker",
        origin_ref="bot-item:item-switch",
        assignee_session_id="sess-old",
        dispatched_at=utc_db(env.now - 1800),
        wd_created_at=utc_db(env.now - 1800),
    )
    env.add_worker(
        "ctx-new",
        wd_state="ready",
        dc_status="dispatched",
        task_title="任务书：新 Worker",
        origin_ref="bot-item:item-switch",
        assignee_session_id="sess-new",
        dispatched_at=utc_db(env.now - 60),
        wd_created_at=utc_db(env.now - 60),
    )
    _live_work_session(env, "sess-old", age_seconds=800)
    env.add_session("sess-new", last_activity_ms=env.now_ms - 3000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("bash")},
    ])

    snapshot = env.collector().collect()
    assert len(snapshot.tasks) == 1
    task = snapshot.tasks[0]
    assert task.id == "item-switch"
    assert task.dispatch_id == "ctx-new"
    assert task.orca_session_id == "sess-new"
    assert task.stage == "调用工具：bash"
    # The residual old worker and its live_work session are both gone.
    all_ids = {t.id for t in snapshot.tasks}
    assert "ctx-old" not in all_ids and "session:sess-old" not in all_ids


def test_worker_without_competing_dispatch_is_kept(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("item-single", 4, "coder-id", "只有一个 Worker 的任务", "working", last_activity_ms=env.now_ms - 2000)
    env.link_dispatch("item-single", "ctx-only")
    env.add_worker(
        "ctx-only",
        wd_state="ready",
        dc_status="dispatched",
        task_title="任务书：唯一 Worker",
        origin_ref="bot-item:item-single",
        assignee_session_id="sess-only",
    )
    env.add_session("sess-only", last_activity_ms=env.now_ms - 2000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read")},
    ])
    snapshot = env.collector().collect()
    assert [task.id for task in snapshot.tasks] == ["item-single"]
    assert snapshot.tasks[0].dispatch_id == "ctx-only"


def test_working_item_uses_chat_and_recent_dispatch_activity_no_false_stall(
    fake_orca: FakeOrca, tmp_path: Path
) -> None:
    env = fake_orca
    stale_ms = env.now_ms - 1_200_000  # item.last_activity_at is 20 minutes old
    created_ms = env.now_ms - 3_600_000

    # A) item.chat_id session has fresh activity → keep the working item fresh.
    env.add_item(
        "work-chat",
        11,
        "coder-id",
        "刚完工等待结项的托盘任务 A",
        "working",
        created_ms=created_ms,
        last_activity_ms=stale_ms,
        updated_ms=stale_ms,
        chat_id="chat-worker-a",
    )
    env.add_session(
        "chat-worker-a",
        last_activity_ms=env.now_ms - 2000,
        provider_activity_ms=env.now_ms - 2000,
        chat_activity_ms=env.now_ms - 2000,
    )

    # B) linked dispatch completed 2s ago; chat activity is old.
    env.add_item(
        "work-completed",
        12,
        "coder-id",
        "刚完工等待结项的托盘任务 B",
        "working",
        created_ms=created_ms,
        last_activity_ms=stale_ms,
        updated_ms=stale_ms,
        chat_id="chat-worker-b",
    )
    env.add_session("chat-worker-b", last_activity_ms=env.now_ms - 1_800_000)
    env.add_worker(
        "ctx-just-completed",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：刚完工 Worker B",
        origin_ref="bot-item:work-completed",
        assignee_session_id="sess-wb",
        creator_session_id="creator-b",
        dispatched_at=utc_db(env.now - 3600),
        wd_created_at=utc_db(env.now - 3600),
        completed_at=utc_db(env.now - 2),
        wd_updated_at=utc_db(env.now - 1800),
    )
    env.link_dispatch("work-completed", "ctx-just-completed")

    # C) worker_dispatches.updated_at refreshed 3s ago while completed_at is old;
    #    linked only through origin_ref (item_links not updated).
    env.add_item(
        "work-updated",
        13,
        "coder-id",
        "刚更新等待结项的托盘任务 C",
        "working",
        created_ms=created_ms,
        last_activity_ms=stale_ms,
        updated_ms=stale_ms,
        chat_id="chat-worker-c",
    )
    env.add_session("chat-worker-c", last_activity_ms=env.now_ms - 1_800_000)
    env.add_worker(
        "ctx-just-updated",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：刚更新 Worker C",
        origin_ref="bot-item:work-updated",
        assignee_session_id="sess-wc",
        creator_session_id="creator-c",
        dispatched_at=utc_db(env.now - 3600),
        wd_created_at=utc_db(env.now - 3600),
        completed_at=utc_db(env.now - 1800),
        wd_updated_at=utc_db(env.now - 3),
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert set(by_id) == {"work-chat", "work-completed", "work-updated"}
    assert snapshot.stalled_count == 0

    for task in snapshot.tasks:
        assert task.status.value == "running"
        assert task.is_stalled is False, task.id
        assert task.progress_mode != "stalled", task.id
        assert not task.eta_text.startswith("可能卡住"), task.id
        assert task.probe_lost is False
        assert task.probe_dispatch_id is None

    a = by_id["work-chat"]
    assert a.last_activity_at >= env.now - 2.5
    assert a.orca_session_id == "chat-worker-a"
    assert a.item_chat_id == "chat-worker-a"

    b = by_id["work-completed"]
    assert b.last_activity_at >= env.now - 2.5
    assert b.orca_session_id == "chat-worker-b"
    assert b.item_chat_id == "chat-worker-b"
    assert b.creator_orca_session_id == "creator-b"

    c = by_id["work-updated"]
    assert c.last_activity_at >= env.now - 3.5
    assert c.orca_session_id == "chat-worker-c"
    assert c.item_chat_id == "chat-worker-c"
    assert c.creator_orca_session_id == "creator-c"

    # No transient false stall → prober schedules nothing; routing prefers item chat_id.
    prober = Prober(
        fresh_check=lambda: snapshot,
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
        now_func=lambda: env.now,
    )
    prober.apply_state(snapshot, now=env.now)
    assert prober.auto_probe_candidates(snapshot, now=env.now) == []
    command = Prober.build_probe_command(b)
    assert command[:5] == ["orca", "agent", "send", "--environment", "local"]
    assert "orca_session_id:chat-worker-b" in command
    assert PROBE_TEXT in command


def test_cli_worktree_fallback_filters_done_state_and_worker_done_text(fake_orca: FakeOrca, monkeypatch) -> None:
    env = fake_orca
    env.bot_items_db.unlink()
    env.orchestration_db.unlink()
    commands: list[list[str]] = []
    items_payload = {"ok": True, "result": {"items": []}}
    worktree_payload = {
        "ok": True,
        "result": {
            "worktrees": [
                {
                    "worktreeId": "folder:cli-ghost",
                    "bot": "代码开发",
                    "lastActivityAt": env.now_ms - 900_000,
                    "agents": [
                        {
                            "paneKey": "pane-ghost-text",
                            "orcaSessionId": "sess-ghost-text",
                            "dispatchId": "ctx-ghost-text",
                            "state": "working",
                            "lastAssistantMessage": "worker_done 已发送，已完成交付，pytest 40 passed",
                            "taskTitle": "任务书：已完工但 CLI 仍显示 working 的会话",
                            "agent": "opencode",
                            "startedAt": env.now_ms - 1_800_000,
                            "lastActivityAt": env.now_ms - 900_000,
                        },
                        {
                            "paneKey": "pane-done-state",
                            "orcaSessionId": "sess-done-state",
                            "dispatchId": "ctx-done-state",
                            "state": "done",
                            "taskTitle": "任务书：状态 already done",
                            "agent": "opencode",
                        },
                        {
                            "paneKey": "pane-done-marker",
                            "orcaSessionId": "sess-done-marker",
                            "dispatchId": "ctx-done-marker",
                            "state": "working",
                            "lastAssistantMessage": "交付完成，已发送最终报告，worker_done 已确认。",
                            "taskTitle": "任务书：中文已完工汇报",
                            "agent": "opencode",
                        },
                        {
                            "paneKey": "pane-live",
                            "orcaSessionId": "sess-live",
                            "dispatchId": "ctx-live",
                            "state": "working",
                            "lastAssistantMessage": "正在运行自动化测试，稍后汇总结果。",
                            "taskTitle": "任务书：仍在运行的 Worker",
                            "agent": "opencode",
                            "startedAt": env.now_ms - 60_000,
                            "lastActivityAt": env.now_ms - 4000,
                        },
                        {
                            "paneKey": "pane-live-silent",
                            "orcaSessionId": "sess-live-silent",
                            "dispatchId": "ctx-live-silent",
                            "state": "working",
                            "taskTitle": "任务书：正常执行中的任务",
                            "agent": "opencode",
                            "startedAt": env.now_ms - 120_000,
                            "lastActivityAt": env.now_ms - 5000,
                        },
                    ],
                }
            ]
        },
    }

    def fake_run_hidden(args, *, timeout=4.0, **kwargs):
        commands.append(list(args))
        if args[1:4] == ["bot", "item", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(items_payload), stderr="")
        if args[1:3] == ["worktree", "ps"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(worktree_payload, ensure_ascii=False), stderr="")
        raise AssertionError(args)

    monkeypatch.setattr("orca_progress_tray.collector.run_hidden", fake_run_hidden)
    snapshot = env.collector().collect()
    assert commands == [
        ["orca", "bot", "item", "list", "--json"],
        ["orca", "worktree", "ps", "--since", "24h", "--json"],
    ]
    assert snapshot.source == "cli"
    assert [task.id for task in snapshot.tasks] == ["ctx-live", "ctx-live-silent"]
    assert all(task.title != "任务书：仍在运行的 Worker" or task.bot == "代码开发" for task in snapshot.tasks)
    assert snapshot.stalled_count == 0
    assert looks_like_completion_text("worker_done 已发送") is True
    assert looks_like_completion_text("已完成交付") is True
    assert looks_like_completion_text("正在执行单元测试") is False
    assert looks_like_completion_text(None) is False
