from __future__ import annotations

from orca_progress_tray.collector import (
    STALL_PREFIX,
    format_silent_duration,
    summarize_wait_note,
)
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus, TrayState

from conftest import FakeOrca, tool_call_payload, utc_db


def test_stall_threshold_9m59s_normal_vs_10m01s_amber(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "almost",
        1,
        "coder-id",
        "9 分 59 秒没有新动作的运行任务",
        "working",
        created_ms=env.now_ms - 30 * 60_000,
        last_activity_ms=env.now_ms - 599 * 1000,
    )
    env.add_item(
        "over",
        2,
        "coder-id",
        "10 分 01 秒没有新动作的运行任务",
        "working",
        created_ms=env.now_ms - 30 * 60_000,
        last_activity_ms=env.now_ms - 601 * 1000,
    )
    env.add_item(
        "exact",
        3,
        "coder-id",
        "恰好 10 分钟没有新动作的运行任务",
        "working",
        created_ms=env.now_ms - 30 * 60_000,
        last_activity_ms=env.now_ms - 600 * 1000,
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    assert by_id["almost"].is_stalled is False
    assert not by_id["almost"].stage.startswith(STALL_PREFIX)
    assert by_id["over"].is_stalled is True
    assert by_id["over"].stalled_seconds >= 601
    assert by_id["over"].stage.startswith(STALL_PREFIX)
    assert "10 分钟" in by_id["over"].stage
    assert by_id["exact"].is_stalled is True  # threshold uses >= 600s
    assert snapshot.stalled_count == 2
    assert snapshot.running_count == 3
    assert snapshot.tray_state == TrayState.STALLED
    assert snapshot.tooltip() == "Orca 进度：3 运行中（2 可能卡住）｜0 待拍板"
    # Stalled cards sort first.
    assert [task.id for task in snapshot.tasks[:2]] == ["over", "exact"] or set(
        task.id for task in snapshot.tasks[:2]
    ) == {"over", "exact"}
    assert snapshot.tasks[-1].id == "almost"


def test_custom_threshold_is_configurable(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("fast", 1, "coder-id", "31 秒无动作", "working", last_activity_ms=env.now_ms - 31_000)
    env.add_item("slow", 2, "coder-id", "29 秒无动作", "working", last_activity_ms=env.now_ms - 29_000)
    snapshot = env.collector(stall_threshold=30).collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["fast"].is_stalled is True
    assert by_id["slow"].is_stalled is False
    assert by_id["fast"].stage.startswith(STALL_PREFIX)
    # Even with a shorter threshold, the human-readable prefix stays the spec text.
    assert "疑似卡顿（超10分钟无新动作）" in by_id["fast"].stage


def test_last_activity_is_max_of_session_progress_item_and_start(fake_orca: FakeOrca) -> None:
    env = fake_orca
    for suffix, session_age, item_age, progress_age, expected_stalled in [
        ("session_recent", 599, 900, None, False),
        ("session_stale", 601, 900, None, True),
        ("progress_recent", 700, 900, 30, False),
        ("item_recent", 700, 599, None, False),
    ]:
        uid = f"item-{suffix}"
        dispatch_id = f"ctx-{suffix}"
        session_id = f"sess-{suffix}"
        env.add_item(
            uid,
            1,
            "coder-id",
            f"活动时间测试 {suffix}",
            "working",
            created_ms=env.now_ms - 40 * 60_000,
            last_activity_ms=env.now_ms - item_age * 1000,
        )
        env.link_dispatch(uid, dispatch_id)
        env.add_worker(
            dispatch_id,
            origin_ref=f"bot-item:{uid}",
            assignee_session_id=session_id,
            dispatched_at=utc_db(env.now - 40 * 60),
            progress_updated_at=utc_db(env.now - progress_age) if progress_age is not None else None,
        )
        env.add_session(
            session_id,
            last_activity_ms=env.now_ms - session_age * 1000,
            journal_rows=[
                {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("bash")},
            ],
        )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["item-session_recent"].is_stalled is False
    assert by_id["item-progress_recent"].is_stalled is False
    assert by_id["item-item_recent"].is_stalled is False
    assert by_id["item-session_stale"].is_stalled is True
    assert by_id["item-session_stale"].stage.startswith(STALL_PREFIX)
    assert by_id["item-session_stale"].stage.endswith("调用工具：bash")
    assert snapshot.stalled_count == 1


def test_session_activity_uses_max_of_provider_and_chat_state(fake_orca: FakeOrca) -> None:
    env = fake_orca
    old_dispatch = utc_db(env.now - 40 * 60)
    env.add_worker("ctx-chat-fresh", task_title="provider 旧但 chat 新", assignee_session_id="sess-a", dispatched_at=old_dispatch, wd_created_at=old_dispatch)
    env.add_session(
        "sess-a",
        provider_activity_ms=env.now_ms - 700 * 1000,
        chat_activity_ms=env.now_ms - 10 * 1000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read")}],
    )
    env.add_worker("ctx-provider-fresh", task_title="chat 旧但 provider 新", assignee_session_id="sess-b", dispatched_at=old_dispatch, wd_created_at=old_dispatch)
    env.add_session(
        "sess-b",
        provider_activity_ms=env.now_ms - 20 * 1000,
        chat_activity_ms=env.now_ms - 800 * 1000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read")}],
    )
    env.add_worker("ctx-both-stale", task_title="两边都超过 10 分钟", assignee_session_id="sess-c", dispatched_at=old_dispatch, wd_created_at=old_dispatch)
    env.add_session(
        "sess-c",
        provider_activity_ms=env.now_ms - 601 * 1000,
        chat_activity_ms=env.now_ms - 650 * 1000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("edit")}],
    )

    snapshot = env.collector().collect()
    by_id = {task.dispatch_id: task for task in snapshot.tasks}
    assert by_id["ctx-chat-fresh"].is_stalled is False
    assert by_id["ctx-provider-fresh"].is_stalled is False
    assert by_id["ctx-both-stale"].is_stalled is True
    assert by_id["ctx-both-stale"].stage.startswith(STALL_PREFIX)


def test_waiting_items_are_calm_unless_linked_worker_is_really_stalled(fake_orca: FakeOrca) -> None:
    env = fake_orca
    note = "等待其他 Bot 回复后继续处理当前任务。"
    ev = env.add_event("wait-pure", "status", {"to": "waiting", "note": note}, created_ms=env.now_ms - 20 * 60_000)
    env.add_item(
        "wait-pure",
        1,
        "boss-id",
        "纯等待其他 Bot 回信的条目",
        "waiting",
        created_ms=env.now_ms - 25 * 60_000,
        last_activity_ms=env.now_ms - 20 * 60_000,
        wait_event=ev,
        last_event_id=ev,
    )
    # waiting with a worker active 2 minutes ago: no false alarm.
    env.add_item("wait-live", 2, "coder-id", "下挂活跃 Worker 的等待条目", "waiting", last_activity_ms=env.now_ms - 900_000)
    env.link_dispatch("wait-live", "ctx-live")
    env.add_worker("ctx-live", origin_ref="bot-item:wait-live", assignee_session_id="sess-live")
    env.add_session("sess-live", last_activity_ms=env.now_ms - 120_000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read")},
    ])
    # waiting with a worker silent for 12 minutes: strict amber warning for the silent worker.
    env.add_item("wait-silent", 3, "coder-id", "下挂 Worker 已静默的等待条目", "waiting", last_activity_ms=env.now_ms - 900_000)
    env.link_dispatch("wait-silent", "ctx-silent")
    env.add_worker(
        "ctx-silent",
        origin_ref="bot-item:wait-silent",
        assignee_session_id="sess-silent",
        dispatched_at=utc_db(env.now - 30 * 60),
        wd_created_at=utc_db(env.now - 30 * 60),
    )
    env.add_session("sess-silent", last_activity_ms=env.now_ms - 12 * 60_000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("write")},
    ])

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    pure = by_id["wait-pure"]
    assert pure.status == TaskStatus.WAITING
    assert pure.is_stalled is False
    assert not pure.stage.startswith(STALL_PREFIX)
    assert "已等待 20 分钟" in pure.stage
    assert pure.executor_kind == "waiting"

    live = by_id["wait-live"]
    assert live.status == TaskStatus.WAITING
    assert live.is_stalled is False
    assert live.worker_active is True
    assert not live.stage.startswith(STALL_PREFIX)

    silent = by_id["wait-silent"]
    assert silent.status == TaskStatus.WAITING
    assert silent.is_stalled is True
    assert silent.stage.startswith(STALL_PREFIX)
    assert "已静默 12 分钟" in silent.stage

    assert snapshot.stalled_count == 1
    assert snapshot.tray_state == TrayState.STALLED
    assert snapshot.tooltip() == "Orca 进度监控：当前空闲（1 可能卡住）｜0 待拍板"
    # Stalled waiting card jumps ahead of calm waiting cards.
    assert snapshot.tasks[0].id == "wait-silent"


def test_sorting_order_stalled_then_running_then_waiting() -> None:
    now = 1000.0
    tasks = [
        TaskItem(id="wait", title="等待", status=TaskStatus.WAITING, started_at=now - 100, last_activity_at=now - 50),
        TaskItem(id="run-old", title="运行旧", status=TaskStatus.RUNNING, executor="Codex", started_at=now - 500, last_activity_at=now - 200),
        TaskItem(id="stalled-old", title="卡顿旧", status=TaskStatus.RUNNING, is_stalled=True, started_at=now - 2000, last_activity_at=now - 900),
        TaskItem(id="run-new", title="运行新 68%", status=TaskStatus.RUNNING, percent=68.0, started_at=now - 700, last_activity_at=now - 100),
        TaskItem(id="stalled-new", title="卡顿新", status=TaskStatus.RUNNING, is_stalled=True, started_at=now - 1500, last_activity_at=now - 700),
        TaskItem(id="done", title="刚完成", status=TaskStatus.COMPLETED, percent=100.0, started_at=now - 300, last_activity_at=now - 10),
    ]
    snapshot = Snapshot(tasks=tasks, refreshed_at=now).sort_tasks()
    assert [task.id for task in snapshot.tasks] == [
        "stalled-new",
        "stalled-old",
        "run-new",
        "run-old",
        "wait",
        "done",
    ]


def test_tooltip_and_duration_helpers() -> None:
    assert format_silent_duration(599) == "9 分钟"
    assert format_silent_duration(601) == "10 分钟"
    assert format_silent_duration(3600) == "1 小时"
    assert format_silent_duration(3600 + 12 * 60) == "1 小时 12 分钟"

    idle = Snapshot(tasks=[], needs_you=[])
    assert idle.tray_state == TrayState.IDLE
    assert idle.tooltip() == "Orca 进度监控：当前空闲｜0 待拍板"
    from orca_progress_tray.models import NeedsYouItem

    idle.needs_you = [NeedsYouItem("A", "Boss"), NeedsYouItem("B", "代码开发")]
    assert idle.tooltip() == "Orca 进度监控：当前空闲｜2 待拍板"

    running = Snapshot(
        tasks=[
            TaskItem(id="1", title="A"),
            TaskItem(id="2", title="B", is_stalled=True, started_at=0, last_activity_at=0),
        ],
        needs_you=[NeedsYouItem(f"T{i}", "Boss") for i in range(4)],
    )
    assert running.tooltip() == "Orca 进度：2 运行中（1 可能卡住）｜4 待拍板"
    running_no_stall = Snapshot(
        tasks=[TaskItem(id="1", title="A"), TaskItem(id="2", title="B")],
        needs_you=[NeedsYouItem(f"T{i}", "Boss") for i in range(4)],
    )
    assert running_no_stall.tooltip() == "Orca 进度：2 运行中｜执行中｜4 待拍板"
    assert summarize_wait_note("第一句说明。第二句不应出现。") == "第一句说明"
    assert summarize_wait_note("") == "等待其他 Bot 或外部条件…"
