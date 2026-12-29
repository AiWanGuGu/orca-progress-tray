from __future__ import annotations

import sqlite3

from orca_progress_tray.collector import extract_message_ids, title_keywords, titles_related
from orca_progress_tray.models import TaskStatus

from conftest import FakeOrca


def _add_bot_request(env: FakeOrca, message_id: str, to_bot_id: str, record: str = "{}") -> None:
    with sqlite3.connect(env.orchestration_db) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bot_requests ("
            "message_id TEXT, root_key TEXT, from_bot_id TEXT, to_bot_id TEXT, purpose TEXT, "
            "depth INTEGER, record TEXT, created_at TEXT, send_key TEXT, taken_by TEXT, awaiting INTEGER)"
        )
        conn.execute(
            "INSERT INTO bot_requests (message_id, from_bot_id, to_bot_id, purpose, depth, record, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (message_id, "boss-id", to_bot_id, "handoff", 1, record, "2026-12-18 02:00:00"),
        )
        conn.commit()


def _add_item_link(env: FakeOrca, uid: str, kind: str, ref: str) -> None:
    with sqlite3.connect(env.bot_items_db) as conn:
        conn.execute(
            "INSERT INTO item_links (item_uid, kind, ref) VALUES (?,?,?)",
            (uid, kind, ref),
        )
        conn.commit()


def _add_waiting_item(
    env: FakeOrca,
    uid: str,
    number: int,
    owner_bot_id: str,
    title: str,
    note: str,
    *,
    chat_id: str = "chat-parent",
) -> int:
    event_id = env.add_event(
        uid,
        "status",
        {"from": "working", "to": "waiting", "note": note},
        created_ms=env.now_ms - 60_000,
    )
    env.add_item(
        uid,
        number,
        owner_bot_id,
        title,
        "waiting",
        wait_event=event_id,
        last_event_id=event_id,
        chat_id=chat_id,
        created_ms=env.now_ms - 600_000,
        last_activity_ms=env.now_ms - 30_000,
    )
    return event_id


def _add_active_child(
    env: FakeOrca,
    uid: str,
    number: int,
    owner_bot_id: str,
    title: str,
    *,
    status: str = "working",
    chat_id: str = "chat-child",
) -> None:
    env.add_item(
        uid,
        number,
        owner_bot_id,
        title,
        status,
        chat_id=chat_id,
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 5_000,
    )


def test_evidence_a_bot_requests_message_id_folds_parent_shadow(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-a",
        50,
        "boss-id",
        "《飞书桥接工具》离席自动同步全机 Orca 待你拍板并支持飞书直接拍板回写",
        "已按方案 A 交办 bot:代码开发（msg_68c94a46d6d5，独立新会话）开发离席同步全机 Needs you 与飞书回写，完工回信自动唤醒",
    )
    _add_active_child(
        env,
        "child-a",
        51,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板与飞书回写",
        chat_id="chat-coder-live",
    )
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    assert "child-a" in visible_ids
    assert "wait-parent-a" not in visible_ids
    assert [task.id for task in snapshot.folded_tasks] == ["wait-parent-a"]
    assert snapshot.folded_count == 1
    assert snapshot.total_count == 1
    assert snapshot.running_count == 1
    assert snapshot.waiting_count == 0
    assert snapshot.header_pill_text == "1 个运行中"
    assert "1 运行中" in snapshot.tooltip()
    assert "等待" not in snapshot.tooltip()


def test_evidence_a_messages_to_handle_session_works_for_any_bot_name(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_bot("research-9f3", "研究助手 Alpha")
    _add_waiting_item(
        env,
        "wait-parent-fallback",
        60,
        "boss-id",
        "量子咖啡测评资料整理与引用核对",
        "已转交 msg_deadbeefcafe 继续处理，完成后回信",
    )
    _add_active_child(
        env,
        "child-fallback",
        61,
        "research-9f3",
        "量子咖啡测评资料整理与引用核对（补充检索）",
        chat_id="chat-research-9f3",
    )
    # No bot_requests row: resolve via messages.to_handle -> item chat owner.
    env.add_message(
        "msg_deadbeefcafe",
        message_type="handoff",
        to_handle="orca_session_id:chat-research-9f3",
    )

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    assert "wait-parent-fallback" not in visible_ids
    assert "child-fallback" in visible_ids
    assert [task.id for task in snapshot.folded_tasks] == ["wait-parent-fallback"]


def test_evidence_a_reads_recent_comment_message_id(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-comment",
        62,
        "boss-id",
        "视频剪辑成片调色与片尾统一",
        "等待对方回传进度",
    )
    env.add_event(
        "wait-parent-comment",
        "commented",
        {"text": "已发 msg_feedfacecafe 给剪辑同事继续处理"},
        created_ms=env.now_ms - 20_000,
    )
    _add_active_child(
        env,
        "child-comment",
        63,
        "editor-id",
        "视频剪辑成片调色与片尾统一（返工轮）",
        chat_id="chat-editor-live",
    )
    _add_bot_request(env, "msg_feedfacecafe", "editor-id")

    snapshot = env.collector().collect()

    assert "wait-parent-comment" in {task.id for task in snapshot.folded_tasks}
    assert "wait-parent-comment" not in {task.id for task in snapshot.tasks}


def test_evidence_b_explicit_bot_handle_with_related_title_folds(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-b",
        70,
        "boss-id",
        "上海骑行反差短片Vlog脚本与剪辑方案",
        "已交办 bot:视频剪辑（独立新会话）跟进，完工回信自动唤醒",
    )
    _add_active_child(
        env,
        "child-b",
        71,
        "editor-id",
        "上海骑行反差短片Vlog剪辑与调色交付",
        chat_id="chat-editor-b",
    )

    snapshot = env.collector().collect()

    assert "wait-parent-b" in {task.id for task in snapshot.folded_tasks}
    assert "wait-parent-b" not in {task.id for task in snapshot.tasks}
    assert "child-b" in {task.id for task in snapshot.tasks}


def test_evidence_b_plain_bot_name_with_delegation_semantic_folds(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-b2",
        72,
        "boss-id",
        "小红书账号视觉封面模板重设计",
        "已转交 社媒运营 负责，等回信",
    )
    _add_active_child(
        env,
        "child-b2",
        73,
        "social-id",
        "小红书账号视觉封面模板重设计第一批",
        chat_id="chat-social-b2",
    )

    snapshot = env.collector().collect()

    assert "wait-parent-b2" in {task.id for task in snapshot.folded_tasks}
    assert "wait-parent-b2" not in {task.id for task in snapshot.tasks}


def test_target_bot_without_live_task_never_folds(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-idle",
        80,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已按方案 A 交办 bot:代码开发（msg_68c94a46d6d5）推进，完工回信唤醒",
    )
    # Target Bot only has a finished (closed) task, not a live one.
    env.add_item(
        "child-done",
        81,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "done",
        chat_id="chat-coder-done",
    )
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")

    snapshot = env.collector().collect()

    assert "wait-parent-idle" in {task.id for task in snapshot.tasks}
    assert snapshot.folded_tasks == []
    assert snapshot.waiting_count == 1


def test_target_bot_live_only_in_needs_you_counts_as_active(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-parent-needs",
        82,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已交办 bot:代码开发（msg_68c94a46d6d5）推进",
    )
    _add_active_child(
        env,
        "child-needs",
        83,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        status="needs_you",
        chat_id="chat-coder-needs",
    )
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")

    snapshot = env.collector().collect()

    assert "wait-parent-needs" in {task.id for task in snapshot.folded_tasks}
    assert snapshot.total_count == 0
    assert snapshot.waiting_count == 0
    assert snapshot.needs_you_count == 1
    assert any(entry.uid == "child-needs" for entry in snapshot.needs_you)


def test_target_bot_live_only_via_active_worker_counts_as_active(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # A closed item still supplies the chat_id -> owner Bot mapping for the worker.
    env.add_item(
        "editor-history",
        90,
        "editor-id",
        "历史剪辑项目",
        "done",
        chat_id="chat-editor-worker",
    )
    env.add_worker(
        "ctx_editor_live",
        task_title="上海骑行反差短片Vlog幕后素材粗剪",
        origin_ref=None,
        creator_session_id="chat-editor-worker",
        assignee_session_id="sess-editor-live",
    )
    env.add_session("sess-editor-live", last_activity_ms=env.now_ms - 4_000)
    _add_waiting_item(
        env,
        "wait-parent-worker",
        91,
        "boss-id",
        "上海骑行反差短片Vlog幕后素材粗剪与字幕",
        "已交办 bot:视频剪辑，完工回信",
    )

    snapshot = env.collector().collect()

    assert "wait-parent-worker" in {task.id for task in snapshot.folded_tasks}
    assert "ctx_editor_live" in {task.id for task in snapshot.tasks}
    assert "wait-parent-worker" not in {task.id for task in snapshot.tasks}


def test_automation_timer_and_pr_external_waits_are_preserved(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_active_child(
        env,
        "child-live",
        100,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        chat_id="chat-coder-ext",
    )
    # 1) Linked automation waits even if the note mentions a live Bot + msg id.
    _add_waiting_item(
        env,
        "wait-automation-link",
        101,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已交办 bot:代码开发（msg_68c94a46d6d5），等待 automation:run-later 触发",
    )
    _add_item_link(env, "wait-automation-link", "automation", "auto-1")
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")

    # 2) Wait note explicitly about automation / PR CI external dependency.
    _add_waiting_item(
        env,
        "wait-pr-ci",
        102,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已交办 bot:代码开发，等待 PR #12 CI workflow 跑完",
    )
    _add_waiting_item(
        env,
        "wait-timer-note",
        103,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "等待定时提醒 automation:2m 复检；已交办 bot:代码开发 msg_68c94a46d6d5",
    )

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    for uid in ("wait-automation-link", "wait-pr-ci", "wait-timer-note"):
        assert uid in visible_ids, uid
    assert snapshot.folded_tasks == []
    assert snapshot.waiting_count == 3


def test_independent_waiting_without_delegation_evidence_is_preserved(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_active_child(
        env,
        "child-active-independent",
        110,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        chat_id="chat-coder-ind",
    )
    _add_waiting_item(
        env,
        "wait-human",
        111,
        "boss-id",
        "等待主人确认供应商合同条款",
        "等待主人拍板后再继续，尚未发出任何委托",
    )
    _add_waiting_item(
        env,
        "wait-unrelated-mention",
        112,
        "boss-id",
        "整理花园植物浇水清单",
        "等 bot:代码开发 回复上次的小问题",
    )

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    assert "wait-human" in visible_ids
    assert "wait-unrelated-mention" in visible_ids
    assert snapshot.folded_tasks == []
    assert snapshot.waiting_count == 2


def test_non_waiting_tasks_are_never_folded(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_active_child(
        env,
        "child-running",
        120,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        chat_id="chat-coder-run",
    )
    # in_progress item owned by another Bot, even with a delegation-like note.
    event_id = env.add_event(
        "item-in-progress",
        "status",
        {"note": "已交办 bot:代码开发 msg_68c94a46d6d5"},
        created_ms=env.now_ms - 5_000,
    )
    env.add_item(
        "item-in-progress",
        121,
        "editor-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "in_progress",
        wait_event=event_id,
        last_event_id=event_id,
        chat_id="chat-editor-run",
    )
    # needs_you item must stay a needs-you ask, never folded/hidden.
    event_needs = env.add_event(
        "item-needs",
        "status",
        {"note": "等待主人拍板；bot:代码开发 msg_68c94a46d6d5"},
        created_ms=env.now_ms - 4_000,
    )
    env.add_item(
        "item-needs",
        122,
        "editor-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "needs_you",
        wait_event=event_needs,
        last_event_id=event_needs,
        chat_id="chat-editor-needs",
    )
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    assert "item-in-progress" in visible_ids
    assert "child-running" in visible_ids
    assert "item-needs" not in visible_ids  # rendered in needs_you, not tasks
    assert any(entry.uid == "item-needs" for entry in snapshot.needs_you)
    assert "item-in-progress" not in {t.id for t in snapshot.folded_tasks}
    assert snapshot.folded_tasks == []
    in_progress = next(t for t in snapshot.tasks if t.id == "item-in-progress")
    assert in_progress.status == TaskStatus.RUNNING


def test_waiting_item_with_linked_active_worker_is_not_folded(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-own-worker",
        125,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已交办 bot:代码开发（msg_68c94a46d6d5）",
    )
    env.link_dispatch("wait-own-worker", "ctx_own_worker")
    env.add_worker(
        "ctx_own_worker",
        task_title="飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        origin_ref="bot-item:wait-own-worker",
        assignee_session_id="sess-own",
    )
    env.add_session("sess-own", last_activity_ms=env.now_ms - 3_000)
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")
    _add_active_child(
        env,
        "child-other-coder",
        126,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        chat_id="chat-coder-other",
    )

    snapshot = env.collector().collect()

    visible_ids = {task.id for task in snapshot.tasks}
    assert "wait-own-worker" in visible_ids
    assert next(t for t in snapshot.tasks if t.id == "wait-own-worker").worker_active is True
    assert snapshot.folded_tasks == []


def test_counts_and_tooltip_align_with_visible_tasks_only(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_waiting_item(
        env,
        "wait-folded",
        130,
        "boss-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "已交办 bot:代码开发（msg_68c94a46d6d5）",
    )
    _add_bot_request(env, "msg_68c94a46d6d5", "coder-id")
    _add_active_child(
        env,
        "child-coder-live",
        131,
        "coder-id",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        chat_id="chat-coder-count",
    )
    _add_waiting_item(
        env,
        "wait-independent",
        132,
        "boss-id",
        "等待主人确认供应商报价",
        "等待主人回复后继续",
    )
    _add_active_child(
        env,
        "child-editor-live",
        133,
        "editor-id",
        "星河门类产品合集 4K 成片调色返工",
        status="in_progress",
        chat_id="chat-editor-count",
    )
    env.add_item(
        "needs-social",
        134,
        "social-id",
        "小红书封面模板选择",
        "needs_you",
        chat_id="chat-social-count",
        last_activity_ms=env.now_ms - 8_000,
    )

    snapshot = env.collector().collect()

    assert snapshot.total_count == 3
    assert snapshot.running_count == 2
    assert snapshot.waiting_count == 1
    assert snapshot.completed_count == 0
    assert snapshot.folded_count == 1
    assert snapshot.needs_you_count == 1
    assert {t.id for t in snapshot.tasks} == {
        "child-coder-live",
        "wait-independent",
        "child-editor-live",
    }
    assert [t.id for t in snapshot.folded_tasks] == ["wait-folded"]
    assert snapshot.header_pill_text == "2 个运行中"
    tooltip = snapshot.tooltip()
    assert "2 运行中" in tooltip
    assert "1 待拍板" in tooltip
    assert "等待" not in tooltip


def test_message_id_and_title_helpers() -> None:
    assert extract_message_ids("交办 msg_68c94a46d6d5 完成") == {"msg_68c94a46d6d5"}
    assert extract_message_ids("no id here msg_1234") == set()
    assert title_keywords("《飞书桥接工具》方案 A") >= {"飞书", "书桥", "桥接"}
    assert titles_related(
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板",
        "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板与飞书回写",
    )
    assert not titles_related("整理花园植物浇水清单", "飞书桥接工具方案 A：离席同步全机 Orca 待你拍板")
