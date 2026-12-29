from __future__ import annotations

from orca_progress_tray.collector import Collector, is_generic_worker_title, worker_repo_label
from orca_progress_tray.models import TaskStatus

from conftest import FakeOrca, utc_db


def _closed_origin_with_reopened_worker(
    env: FakeOrca,
    *,
    uid: str,
    number: int,
    title: str,
    old_dispatch: str,
    new_dispatch: str,
    new_title: str,
    owner_bot_id: str = "coder-id",
    session_id: str | None = None,
    worktree_id: str = "folder:test",
) -> None:
    env.add_item(
        uid,
        number,
        owner_bot_id,
        title,
        "done",
        last_activity_ms=env.now_ms - 120_000,
        closed_at_ms=env.now_ms - 120_000,
    )
    env.add_worker(
        old_dispatch,
        wd_state="succeeded",
        dc_status="completed",
        task_title=title,
        origin_ref=f"bot-item:{uid}",
        dispatched_at=utc_db(env.now - 600),
        completed_at=utc_db(env.now - 60),
    )
    env.add_worker(
        new_dispatch,
        wd_state="ready",
        dc_status="dispatched",
        task_title=new_title,
        origin_ref=f"bot-item:{uid}",
        follow_up_of_dispatch_id=old_dispatch,
        assignee_session_id=session_id or f"sess-{new_dispatch}",
        dispatched_at=utc_db(env.now - 30),
        worktree_id=worktree_id,
    )


def test_reopened_follow_up_with_closed_origin_item_stays_visible(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _closed_origin_with_reopened_worker(
        env,
        uid="item-closed-project",
        number=196,
        title="《星河社区》v6.3 丝滑运动模糊版（29.97fps 舒展过渡 + 4x 子帧运动模糊）",
        old_dispatch="ctx_old",
        new_dispatch="ctx_reopened",
        new_title="New messages",
    )

    snapshot = env.collector().collect()

    visible = {task.id: task for task in snapshot.tasks}
    assert "ctx_reopened" in visible
    task = visible["ctx_reopened"]
    assert task.status == TaskStatus.RUNNING
    assert task.dispatch_id == "ctx_reopened"
    assert task.item_uid == "item-closed-project"
    assert task.title == "《星河社区》v6.3 丝滑运动模糊版（29.97fps 舒展过渡 + 4x 子帧运动模糊）"
    assert "New messages" not in task.title
    assert task.bot == "代码开发"
    assert snapshot.running_count == 1
    assert snapshot.stalled_count == 0
    assert "ctx_old" not in visible


def test_reopened_follow_up_with_open_origin_item_keeps_worker(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("item-open-origin", 300, "coder-id", "已打开项目的续跑任务", "working")
    env.link_dispatch("item-open-origin", "ctx_prev_active")
    env.add_worker(
        "ctx_prev_active",
        wd_state="ready",
        dc_status="dispatched",
        task_title="上一轮仍标记 ready 的旧 dispatch",
        origin_ref="bot-item:item-open-origin",
    )
    env.add_worker(
        "ctx_follow_new",
        wd_state="ready",
        dc_status="dispatched",
        task_title="续跑：补充完整回归验证",
        origin_ref="bot-item:item-open-origin",
        follow_up_of_dispatch_id="ctx_prev_active",
    )

    snapshot = env.collector().collect()

    visible = {task.id: task for task in snapshot.tasks}
    assert "ctx_follow_new" in visible
    assert visible["ctx_follow_new"].status == TaskStatus.RUNNING
    assert snapshot.running_count >= 1


def test_three_reopened_workers_visible_at_top_with_waiting_items(fake_orca: FakeOrca) -> None:
    env = fake_orca
    projects = [
        ("item-a", "20261215_星河设备", "ctx_a6cc_reopen", "New messages"),
        ("item-b", "yangdiule-portfolio-studio", "ctx_29b8_reopen", "小程序与桌面发布台新增「AI」和「直播」两个板块"),
        ("item-c", "motion-curve-selector", "ctx_ed73_reopen", "升级 motion-curve-selector v2：补齐前推/后拉径向光流"),
    ]
    for index, (uid, title, dispatch, task_title) in enumerate(projects, start=1):
        _closed_origin_with_reopened_worker(
            env,
            uid=uid,
            number=400 + index,
            title=title,
            old_dispatch=f"ctx_old_{index}",
            new_dispatch=dispatch,
            new_title=task_title,
            owner_bot_id="boss-id",
        )
    env.add_item(
        "item-waiting-independent",
        410,
        "boss-id",
        "等待主人确认排班信息",
        "waiting",
        last_activity_ms=env.now_ms - 60_000,
    )

    snapshot = env.collector().collect()

    assert snapshot.running_count == 3
    assert snapshot.waiting_count == 1
    assert snapshot.total_count == 4
    # Running workers sort above waiting items.
    statuses = [task.status for task in snapshot.tasks]
    assert statuses[:3] == [TaskStatus.RUNNING] * 3
    assert statuses[3] == TaskStatus.WAITING
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["ctx_a6cc_reopen"].title == "20261215_星河设备"
    assert "New messages" not in by_id["ctx_a6cc_reopen"].title
    assert by_id["item-waiting-independent"].status == TaskStatus.WAITING


def test_reopened_follow_up_with_worker_done_on_old_dispatch_is_not_hidden(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _closed_origin_with_reopened_worker(
        env,
        uid="item-old-done",
        number=420,
        title="旧任务完成后续接的活跃任务",
        old_dispatch="ctx_old_done",
        new_dispatch="ctx_new_live",
        new_title="续接优化",
    )
    env.add_message(
        "msg_old_done",
        message_type="worker_done",
        payload={"dispatchId": "ctx_old_done", "outcome": "succeeded"},
        created_at=utc_db(env.now - 60),
    )

    snapshot = env.collector().collect()

    assert "ctx_new_live" in {task.id for task in snapshot.tasks}
    assert snapshot.running_count == 1


def test_standalone_worker_without_item_is_visible_and_generic_title_uses_message_subject(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "item-only-waiting",
        500,
        "boss-id",
        "等待外部确认的普通事项",
        "waiting",
        last_activity_ms=env.now_ms - 30_000,
    )
    env.add_worker(
        "ctx_subject_worker",
        wd_state="ready",
        dc_status="dispatched",
        task_title="New messages (opencode)",
        origin_ref=None,
        worktree_id="folder:aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    )
    env.add_message(
        "msg_9e057daworker",
        message_type="status",
        subject="某项目验收补充：修复导出失败",
        to_handle="dispatch:ctx_subject_worker",
    )

    snapshot = env.collector().collect()

    visible = {task.id: task for task in snapshot.tasks}
    assert "ctx_subject_worker" in visible
    worker = visible["ctx_subject_worker"]
    assert worker.title == "某项目验收补充：修复导出失败"
    assert "New messages" not in worker.title
    assert snapshot.tasks[0].id == "ctx_subject_worker"
    assert snapshot.running_count == 1
    assert snapshot.waiting_count == 1


def test_standalone_generic_worker_title_falls_back_to_repo_name(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_worker(
        "ctx_repo_worker",
        wd_state="ready",
        dc_status="dispatched",
        task_title="New messages",
        origin_ref=None,
        worktree_id="12345678-1234-1234-1234-1234567890ab::/work/demo-portfolio-studio",
    )

    snapshot = env.collector().collect()

    worker = next(task for task in snapshot.tasks if task.id == "ctx_repo_worker")
    assert worker.title == "demo-portfolio-studio"
    assert worker.status == TaskStatus.RUNNING


def test_closed_origin_worker_without_follow_up_still_filters_as_ghost(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("item-closed-ghost", 600, "coder-id", "已结束的旧条目", "done")
    env.add_worker(
        "ctx_residual_no_followup",
        wd_state="ready",
        dc_status="dispatched",
        task_title="残留 Worker",
        origin_ref="bot-item:item-closed-ghost",
    )

    snapshot = env.collector().collect()

    assert "ctx_residual_no_followup" not in {task.id for task in snapshot.tasks}
    assert snapshot.running_count == 0


def test_generic_title_and_repo_helpers() -> None:
    assert is_generic_worker_title("New messages")
    assert is_generic_worker_title("New messages (opencode)")
    assert is_generic_worker_title("Re: Question")
    assert not is_generic_worker_title("《星河社区》v6.3 丝滑运动模糊版")
    assert worker_repo_label("uuid::/work/demo-portfolio-studio") == "demo-portfolio-studio"
    assert worker_repo_label("uuid::C:\\workspace\\alpha-repo") == "alpha-repo"
    assert worker_repo_label("folder:12345678-1234-1234-1234-1234567890ab") == ""


def test_collector_class_import_unchanged() -> None:
    assert Collector is not None
