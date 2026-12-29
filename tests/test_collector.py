from __future__ import annotations

from datetime import datetime, timezone

import pytest

from orca_progress_tray.collector import (
    Collector,
    clean_task_title,
    friendly_model_label,
    parse_timestamp,
    stage_from_journal_row,
    summarize_wait_note,
)
from orca_progress_tray.models import TaskStatus, TrayState

from conftest import FakeOrca, message_payload, tool_call_payload, utc_db


def test_merge_linked_item_and_worker_uses_utc_start_time(fake_orca: FakeOrca) -> None:
    env = fake_orca
    dispatch_utc = datetime(2026, 12, 15, 10, 34, 25, tzinfo=timezone.utc)
    env.add_worker(
        "ctx_merge",
        task_title="任务书：Worker 自己的标题不应覆盖中文条目",
        dispatched_at=utc_db(dispatch_utc),
        wd_created_at=utc_db(dispatch_utc),
        origin_ref="bot-item:item-merge",
        assignee_session_id="sess-merge",
        creator_session_id="chat-coder",
    )
    env.add_item(
        "item-merge",
        number=106,
        owner_bot_id="coder-id",
        title="Orca 实时进度系统托盘与极简悬浮小窗（0 Token）",
        status="working",
        last_activity_ms=env.now_ms - 10_000,
        created_ms=env.now_ms - 30_000,
    )
    env.link_dispatch("item-merge", "ctx_merge")
    env.add_session(
        "sess-merge",
        last_activity_ms=env.now_ms - 10_000,
        journal_rows=[
            {"sequence": 1, "kind": "message", "message_role": "reasoning", "payload": message_payload("reasoning")},
            {"sequence": 2, "kind": "tool-call", "payload": tool_call_payload("read", input={"path": "x.py"})},
        ],
    )

    snapshot = env.collector().collect()

    assert snapshot.source == "sqlite"
    assert snapshot.errors == []
    assert len(snapshot.tasks) == 1
    task = snapshot.tasks[0]
    assert task.title == "Orca 实时进度系统托盘与极简悬浮小窗（0 Token）"
    assert task.bot == "代码开发"
    assert task.executor == "DeepSeek 4.1"
    assert task.executor_kind == "deepseek"
    assert task.stage == "读取文件"
    assert task.dispatch_id == "ctx_merge"
    assert task.item_uid == "item-merge"
    assert task.worker_active is True
    # Probe routing metadata is preserved (worker session first, item chat + creator kept).
    assert task.orca_session_id == "sess-merge"
    assert task.item_chat_id == "chat-1"
    assert task.creator_orca_session_id == "chat-coder"
    assert task.probe_dispatch_id == "ctx_merge"
    # 10:34:25 UTC is 18:34:25 local (UTC+8); treating it as UTC is essential.
    assert task.started_at == pytest.approx(dispatch_utc.timestamp())
    assert task.elapsed_seconds(env.now) == 35
    assert task.elapsed_text(env.now) == "00:35"
    assert task.is_stalled is False
    assert snapshot.running_count == 1
    assert snapshot.tray_state == TrayState.RUNNING
    assert task.progress_mode == "elapsed_only"
    assert task.progress_percent is None
    assert task.eta_seconds is None
    assert task.eta_text == "已用 00:35 · 样本不足，暂不估算"
    assert task.step_label == "正在读取文件：x.py"
    assert task.step_source == "journal"
    assert snapshot.tooltip() == "Orca 进度：1 运行中｜执行中｜0 待拍板"


def test_utc_text_timestamp_is_not_shifted_by_local_timezone() -> None:
    expected = datetime(2026, 12, 15, 10, 34, 25, tzinfo=timezone.utc).timestamp()
    assert parse_timestamp("2026-12-15 10:34:25") == pytest.approx(expected)
    assert parse_timestamp("2026-12-15T10:34:25Z") == pytest.approx(expected)
    assert parse_timestamp("2026-12-15T18:34:25+08:00") == pytest.approx(expected)
    assert parse_timestamp(int(expected * 1000)) == pytest.approx(expected)
    assert parse_timestamp("1797330865000") == pytest.approx(expected)
    assert parse_timestamp("") is None
    assert parse_timestamp("not-a-date") is None


def test_merge_by_origin_ref_and_standalone_worker_bot_inference(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Linked only through dc.origin_ref, no item_links row.
    env.add_item("item-origin", 1, "coder-id", "通过 origin_ref 合并的任务", "working", last_activity_ms=env.now_ms - 4000)
    env.add_worker(
        "ctx_origin",
        origin_ref="bot-item:item-origin",
        assignee_session_id="sess-origin",
        start_options={"agent": "opencode", "launch": {"effective": {"agent": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}}},
    )
    env.add_session("sess-origin", last_activity_ms=env.now_ms - 4000, journal_rows=[
        {"sequence": 1, "kind": "message", "message_role": "reasoning", "payload": message_payload("reasoning")},
    ])

    # A non-closed origin item (planned, not rendered as a card) still supplies the owner bot.
    env.add_item("origin-item", 9, "coder-id", "计划中的条目", "planned", last_activity_ms=env.now_ms - 600_000)
    env.add_worker(
        "ctx_codex",
        task_title="任务书：1:1 复刻商业 Invoice（Word + PDF）",
        origin_ref="bot-item:origin-item",
        assignee_session_id="sess-codex",
        start_options={"agent": "codex", "launch": {"effective": {"agent": "codex", "model": None}}},
    )
    env.add_session("sess-codex", last_activity_ms=env.now_ms - 6000, journal_rows=[
        {"sequence": 1, "kind": "message", "message_role": "reasoning", "payload": message_payload("reasoning")},
        {"sequence": 2, "kind": "message", "message_role": "assistant", "assistant_prose": 1, "payload": message_payload("assistant", "Done")},
    ])

    # No origin item: infer from creator session mapped to a bot chat via items.chat_id.
    env.add_item("item-waiting-editor", 10, "editor-id", "等待中的视频任务", "waiting", chat_id="chat-editor", last_activity_ms=env.now_ms - 8000)
    env.add_worker(
        "ctx_creator",
        task_title="后台整理素材",
        origin_ref=None,
        creator_session_id="chat-editor",
        assignee_session_id="sess-creator",
        start_options={"agent": "antigravity"},
    )
    env.add_session("sess-creator", last_activity_ms=env.now_ms - 7000)

    # Totally unknown creator -> Worker.
    env.add_worker(
        "ctx_unknown",
        task_title="未知来源的独立任务",
        origin_ref=None,
        creator_session_id="chat-unknown",
        assignee_session_id="sess-unknown",
        start_options={"agent": "claude"},
    )
    env.add_session("sess-unknown", last_activity_ms=env.now_ms - 9000)

    # Active via second branch: wd state not starting/ready, dc running, not terminal.
    env.add_worker(
        "ctx_branch",
        wd_state="created",
        dc_status="running",
        task_title="第二分支活跃任务",
        assignee_session_id="sess-branch",
    )
    env.add_session("sess-branch", last_activity_ms=env.now_ms - 3000)

    snapshot = env.collector().collect()
    tasks = {task.dispatch_id or task.id: task for task in snapshot.tasks}

    merged = tasks["ctx_origin"]
    assert merged.id == "item-origin"
    assert merged.title == "通过 origin_ref 合并的任务"
    assert merged.stage == "模型深度推理中…"
    assert merged.executor == "DeepSeek 4.1"

    codex = tasks["ctx_codex"]
    assert codex.title == "1:1 复刻商业 Invoice（Word + PDF）"
    assert codex.bot == "代码开发"
    assert codex.executor == "Codex 6.3"
    assert codex.executor_kind == "codex"
    assert codex.stage == "正在输出阶段回复…"
    assert codex.id == "ctx_codex"

    creator = tasks["ctx_creator"]
    assert creator.bot == "视频剪辑"
    assert creator.executor == "Gemini"
    assert creator.executor_kind == "gemini"
    assert creator.item_uid is None

    assert tasks["ctx_unknown"].bot == "Worker"
    assert tasks["ctx_unknown"].executor == "Claude"
    assert tasks["ctx_unknown"].executor_kind == "claude"
    assert tasks["ctx_branch"].title == "第二分支活跃任务"
    # 4 workers + 1 waiting item
    assert len(snapshot.tasks) == 6


def test_inactive_and_terminal_workers_are_excluded(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_worker("ctx_ok", task_title="活跃中的 Worker")
    # Excluded: terminal state even though dc says dispatched and completed_at is null.
    env.add_worker("ctx_succeeded", wd_state="succeeded", dc_status="dispatched", task_title="已成功")
    # Excluded: failed state.
    env.add_worker("ctx_failed", wd_state="failed", dc_status="running", task_title="失败")
    # Excluded: dc completed.
    env.add_worker("ctx_completed_dc", wd_state="running", dc_status="running", completed_at=utc_db(env.now), task_title="已完结")
    # Excluded: dc status completed / failed (wd state is neither starting nor ready).
    env.add_worker("ctx_dc_completed", wd_state="running", dc_status="completed", task_title="完成上下文")
    env.add_worker("ctx_dc_failed", wd_state="running", dc_status="failed", task_title="失败上下文")

    snapshot = env.collector().collect()
    assert [task.dispatch_id for task in snapshot.tasks] == ["ctx_ok"]


def test_needs_you_waiting_items_and_filtering(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # needs_you items are counted and listed, never rendered as cards.
    env.add_item("need-1", 100, "boss-id", "《产品宣传片》参考视频批量搜集", "needs_you", last_activity_ms=env.now_ms - 60_000)
    env.add_item("need-2", 97, "boss-id", "《科普短片》短视频剪辑", "needs_you", last_activity_ms=env.now_ms - 120_000)
    env.add_item("need-3", 20, "coder-id", "办公打印机 IPv4 配置", "needs_you", last_activity_ms=env.now_ms - 90_000)

    # waiting item with a long wait note; older than 10 minutes but must stay calm (not amber).
    long_note = "等待 bot:代码开发（msg_b51a54e6f7e0，Gemini 规划 + DeepSeek 4.1 Flash 执行）在项目目录完成开发并回报。后续还有补充说明。"
    ev_id = env.add_event("wait-1", "status", {"from": "planned", "to": "waiting", "note": long_note}, created_ms=env.now_ms - 15 * 60_000)
    env.add_item(
        "wait-1",
        105,
        "boss-id",
        "《Orca 实时进度托盘》方案 A 研发与部署",
        "waiting",
        created_ms=env.now_ms - 20 * 60_000,
        last_activity_ms=env.now_ms - 15 * 60_000,
        wait_event=ev_id,
        last_event_id=ev_id,
    )
    # waiting item that has a linked active worker whose session is active: merge, no stall.
    env.add_item("wait-worker-item", 104, "coder-id", "等待 Worker 完成的条目", "waiting", last_activity_ms=env.now_ms - 20 * 60_000)
    env.link_dispatch("wait-worker-item", "ctx_wait_worker")
    env.add_worker(
        "ctx_wait_worker",
        origin_ref="bot-item:wait-worker-item",
        assignee_session_id="sess-wait-worker",
        start_options={"agent": "opencode"},
    )
    env.add_session("sess-wait-worker", last_activity_ms=env.now_ms - 5000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("edit")},
    ])
    # working item with no active worker: still shown as running and can stall.
    env.add_item("working-orphan", 50, "social-id", "正在排期但暂无活跃 Worker 的任务", "working", created_ms=env.now_ms - 30 * 60_000, last_activity_ms=env.now_ms - 20 * 60_000)
    # planned / done / canceled are ignored.
    env.add_item("planned", 2, "editor-id", "很早的计划任务", "planned")
    env.add_item("done", 3, "editor-id", "已完成任务", "done")
    env.add_item("canceled", 4, "editor-id", "已取消任务", "canceled")

    snapshot = env.collector().collect()

    assert snapshot.needs_you_count == 3
    # Ordered by most recent activity: need-1 (-60s), need-3 (-90s), need-2 (-120s).
    assert [entry.title for entry in snapshot.needs_you] == [
        "《产品宣传片》参考视频批量搜集",
        "办公打印机 IPv4 配置",
        "《科普短片》短视频剪辑",
    ]
    assert all(entry.bot in ("Boss", "代码开发") for entry in snapshot.needs_you)
    assert snapshot.tooltip() == "Orca 进度：1 运行中（1 可能卡住）｜3 待拍板"
    assert "待你拍板：3 项" in snapshot.needs_you_tooltip()
    assert "《科普短片》短视频剪辑" in snapshot.needs_you_tooltip()

    by_id = {task.id: task for task in snapshot.tasks}
    assert "need-1" not in by_id and "planned" not in by_id and "done" not in by_id and "canceled" not in by_id

    pure_wait = by_id["wait-1"]
    assert pure_wait.status == TaskStatus.WAITING
    assert pure_wait.executor == "等待中"
    assert pure_wait.executor_kind == "waiting"
    assert pure_wait.is_stalled is False
    assert pure_wait.stage.startswith(summarize_wait_note(long_note).rstrip("…"))
    assert "等待 bot:代码开发" in pure_wait.stage
    assert "已等待" in pure_wait.stage  # explicit status note after >10 min, still not amber

    merged_wait = by_id["wait-worker-item"]
    assert merged_wait.status == TaskStatus.WAITING
    assert merged_wait.executor == "DeepSeek 4.1"
    assert merged_wait.executor_kind == "deepseek"
    assert merged_wait.worker_active is True
    assert merged_wait.is_stalled is False  # recent worker activity prevents false stall
    assert merged_wait.last_activity_at >= env.now - 6

    orphan = by_id["working-orphan"]
    assert orphan.status == TaskStatus.RUNNING
    assert orphan.is_stalled is True
    assert orphan.stage.startswith("疑似卡顿（超10分钟无新动作）")

    # Sorting: stalled running first, then non-stalled running, then waiting items below.
    assert snapshot.tasks[0].id == "working-orphan"
    statuses = [task.status for task in snapshot.tasks]
    first_waiting = statuses.index(TaskStatus.WAITING)
    assert all(status == TaskStatus.WAITING for status in statuses[first_waiting:])
    assert snapshot.tray_state == TrayState.STALLED


def test_executor_labels_from_configs_and_explicit_models(fake_orca: FakeOrca) -> None:
    env = fake_orca
    cases = [
        ("ctx_default_open", {"agent": "opencode", "launch": {"effective": {"agent": "opencode", "model": None}}}, "DeepSeek 4.1", "deepseek"),
        ("ctx_default_codex", {"agent": "codex", "launch": {"effective": {"agent": "codex", "model": None}}}, "Codex 6.3", "codex"),
        ("ctx_explicit_qwen", {"agent": "opencode", "launch": {"effective": {"agent": "opencode", "model": "opencode-go/qwen3-coder"}}}, "Qwen", "other"),
        ("ctx_explicit_codex", {"agent": "codex", "launch": {"effective": {"agent": "codex", "model": "gpt-5-codex"}}}, "Codex 5", "codex"),
        ("ctx_antigravity", {"agent": "antigravity"}, "Gemini", "gemini"),
        ("ctx_claude", {"launch": {"effective": {"agent": "claude", "model": "claude-sonnet-4"}}}, "Claude", "claude"),
        ("ctx_runtime_model", {"agent": "codex", "runtime": {"model": "gpt-7.2-preview"}}, "Codex 7.2", "codex"),
    ]
    for index, (dispatch_id, options, _, _) in enumerate(cases):
        env.add_worker(dispatch_id, task_title=f"任务 {index}", start_options=options)

    snapshot = env.collector().collect()
    labels = {task.dispatch_id: (task.executor, task.executor_kind) for task in snapshot.tasks}
    for dispatch_id, _, expected_label, expected_kind in cases:
        assert labels[dispatch_id] == (expected_label, expected_kind)

    # Config changes are re-read on every collection (read-only).
    env.codex_config.write_text('model = "gpt-6.5-sol"\n', encoding="utf-8")
    snapshot2 = env.collector().collect()
    labels2 = {task.dispatch_id: task.executor for task in snapshot2.tasks}
    assert labels2["ctx_default_codex"] == "Codex 6.5"

    assert friendly_model_label("opencode", "opencode-go/deepseek-v4.1-flash") == "DeepSeek 4.1"
    assert clean_task_title("任务书：方案 A 研发与部署") == "方案 A 研发与部署"
    assert clean_task_title("  普通标题  ") == "普通标题"


def test_stage_from_journal_rows_maps_tools_reasoning_and_prose() -> None:
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("bash")) == "调用工具：bash"
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("read")) == "读取文件"
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("edit")) == "编辑代码"
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("write")) == "写入文件"
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("mcp__fs__grep")) == "检索代码"
    assert stage_from_journal_row("tool-call", None, 0, tool_call_payload("custom_tool")) == "调用工具：custom_tool"
    assert stage_from_journal_row("message", "reasoning", 0, message_payload("reasoning")) == "模型深度推理中…"
    assert stage_from_journal_row("message", "assistant", 1, message_payload("assistant", "hi")) == "正在输出阶段回复…"
    assert stage_from_journal_row("message", "user", 0, message_payload("user", "go")) == "正在处理新指令…"
    # Malformed payloads never raise.
    assert stage_from_journal_row("tool-call", None, 0, "{broken") == "调用工具中…"
    assert stage_from_journal_row("unknown", None, 0, None) == ""


def test_latest_journal_row_wins_over_older_activity_and_live_work_session(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_worker(
        "ctx_stage",
        task_title="阶段选择测试",
        assignee_session_id="sess-stage",
    )
    env.add_session(
        "sess-stage",
        provider_activity_ms=env.now_ms - 5000,
        chat_activity_ms=env.now_ms - 4000,
        journal_rows=[
            {"sequence": 10, "kind": "message", "message_role": "reasoning", "payload": message_payload("reasoning")},
            {"sequence": 20, "kind": "tool-call", "payload": tool_call_payload("write")},
            {"sequence": 21, "kind": "message", "message_role": "assistant", "assistant_prose": 1, "payload": message_payload("assistant", "partial")},
        ],
    )
    # live_work session with no dispatch and no worker should surface as a task.
    env.add_session(
        "sess-live-only",
        last_activity_ms=env.now_ms - 3000,
        journal_rows=[
            {"sequence": 1, "kind": "message", "message_role": "user", "payload": message_payload("user", "请整理今天的素材并生成清单")},
            {"sequence": 2, "kind": "tool-call", "payload": tool_call_payload("bash"), "live_work": 1, "observedAt": env.now_ms - 3000},
        ],
    )
    # A completed session with a stale live_work=1 row on an older message must
    # not surface as an active card; an inter-agent mail subject gives a clean title.
    env.add_session(
        "sess-stale-live",
        last_activity_ms=env.now_ms - 15 * 60_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "message",
                "message_role": "user",
                "live_work": 1,
                "payload": message_payload("user", "──── From: ORCA_SESSION_ID:x ────\nSubject: 收尾工作\n完成后回复"),
            },
            {
                "sequence": 2,
                "kind": "message",
                "message_role": "assistant",
                "assistant_prose": 1,
                "payload": message_payload("assistant", "已完工"),
            },
        ],
    )
    # A genuinely live session started by inter-agent mail uses the Subject line.
    env.add_session(
        "sess-mail-live",
        last_activity_ms=env.now_ms - 2000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "──── From: ORCA_SESSION_ID:x ────\nSubject: 继续完成最终导出与自检\n请继续。"),
            },
            {"sequence": 2, "kind": "tool-call", "payload": tool_call_payload("shell"), "live_work": 1},
        ],
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["ctx_stage"].stage == "正在输出阶段回复…"
    assert by_id["ctx_stage"].last_activity_at == pytest.approx(env.now - 4.0)

    live = by_id["session:sess-live-only"]
    assert live.bot == "Orca 会话"
    assert live.stage == "调用工具：bash"
    assert live.title.startswith("会话：请整理今天的素材")
    assert live.is_stalled is False
    # live_work row tied to an active worker's session must not be duplicated.
    assert "session:sess-stage" not in by_id
    assert "session:sess-stale-live" not in by_id
    assert by_id["session:sess-mail-live"].title == "会话：继续完成最终导出与自检"
    assert by_id["session:sess-mail-live"].stage == "调用工具：shell"


def test_bot_registry_reads_all_bot_json_names(tmp_path) -> None:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("id-1", "Boss", "boss")
    env.add_bot("id-2", "飞书分发官", "bot-2")
    env.add_bot("id-3", "视频剪辑", "bot-3")
    env.add_bot("id-4", "清理管家", "bot-4")
    env.add_bot("id-5", "社媒运营", "bot-5")
    env.add_bot("id-6", "代码开发", "bot-6")
    collector = env.collector()
    names = collector._load_bot_names([])
    assert names == {
        "id-1": "Boss",
        "id-2": "飞书分发官",
        "id-3": "视频剪辑",
        "id-4": "清理管家",
        "id-5": "社媒运营",
        "id-6": "代码开发",
    }
    for bot_id, name in names.items():
        env.add_item(f"i-{bot_id}", len(names), bot_id, f"{name} 的待拍板事项", "needs_you")
    snapshot = env.collector().collect()
    assert snapshot.needs_you_count == 6
    assert {entry.bot for entry in snapshot.needs_you} == set(names.values())


def test_cli_fallback_when_sqlite_missing(fake_orca: FakeOrca, monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    env = fake_orca
    env.bot_items_db.unlink()
    env.orchestration_db.unlink()
    commands: list[list[str]] = []

    items_payload = {
        "ok": True,
        "result": {
            "botId": "coder-id",
            "botName": "代码开发",
            "items": [
                {
                    "uid": "cli-working",
                    "number": 200,
                    "owner": {"botId": "coder-id", "name": "代码开发"},
                    "title": "CLI 兜底工作条目",
                    "status": "in_progress",
                    "createdAt": env.now_ms - 600_000,
                    "lastActivityAt": env.now_ms - 5000,
                    "links": [{"kind": "dispatch", "ref": "ctx_cli"}],
                },
                {
                    "uid": "cli-wait",
                    "number": 201,
                    "owner": {"botId": "boss-id", "name": "Boss"},
                    "title": "CLI 兜底等待条目",
                    "status": "waiting",
                    "createdAt": env.now_ms - 300_000,
                    "lastActivityAt": env.now_ms - 3000,
                    "wait": {"note": "等待 Worker 回报后再继续。"},
                    "links": [],
                },
                {
                    "uid": "cli-need",
                    "number": 202,
                    "owner": {"botId": "boss-id", "name": "Boss"},
                    "title": "CLI 待拍板条目",
                    "status": "needs_you",
                    "createdAt": env.now_ms - 900_000,
                    "lastActivityAt": env.now_ms - 6000,
                    "links": [],
                },
                {"uid": "cli-done", "number": 203, "title": "已完成", "status": "done", "links": []},
            ],
        },
    }
    worktree_payload = {
        "ok": True,
        "result": {
            "worktrees": [
                {
                    "worktreeId": "folder:cli",
                    "bot": "代码开发",
                    "displayName": "代码开发",
                    "lastActivityAt": env.now_ms - 5000,
                    "agents": [
                        {
                            "paneKey": "pane-1",
                            "address": "orca_session_id:sess-cli",
                            "orcaSessionId": "sess-cli",
                            "dispatchId": "ctx_cli",
                            "state": "working",
                            "taskTitle": "任务书：CLI Worker 标题",
                            "agent": "opencode",
                            "startedAt": env.now_ms - 60_000,
                            "lastActivityAt": env.now_ms - 5000,
                        },
                        {"paneKey": "pane-idle", "state": "idle"},
                    ],
                }
            ]
        },
    }

    def fake_run_hidden(args, *, timeout=4.0, **kwargs):
        commands.append(list(args))
        if args[1:4] == ["bot", "item", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(items_payload, ensure_ascii=False), stderr="")
        if args[1:3] == ["worktree", "ps"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(worktree_payload, ensure_ascii=False), stderr="")
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr("orca_progress_tray.collector.run_hidden", fake_run_hidden)
    monkeypatch.setattr("orca_progress_tray.collector.resolve_orca_cli", lambda explicit=None: "orca")
    snapshot = env.collector().collect()

    assert commands == [
        ["orca", "bot", "item", "list", "--json"],
        ["orca", "worktree", "ps", "--since", "24h", "--json"],
    ]
    assert snapshot.source == "cli"
    assert any("bot-items.sqlite not found" in err for err in snapshot.errors)
    assert any("orchestration.db not found" in err for err in snapshot.errors)
    assert snapshot.needs_you_count == 1
    assert snapshot.needs_you[0].title == "CLI 待拍板条目"
    by_id = {task.id: task for task in snapshot.tasks}
    assert set(by_id) == {"cli-working", "cli-wait"}

    working = by_id["cli-working"]
    assert working.title == "CLI 兜底工作条目"
    assert working.bot == "代码开发"
    assert working.executor == "DeepSeek 4.1"
    assert working.dispatch_id == "ctx_cli"
    assert working.worker_active is True
    assert working.status == TaskStatus.RUNNING
    assert working.is_stalled is False
    assert working.elapsed_seconds(env.now) == 60

    waiting = by_id["cli-wait"]
    assert waiting.status == TaskStatus.WAITING
    assert waiting.bot == "Boss"
    assert waiting.executor == "等待中"
    assert waiting.stage == "等待 Worker 回报后再继续"
    assert len(snapshot.tasks) == 2
