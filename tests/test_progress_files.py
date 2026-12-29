from __future__ import annotations

import json
from datetime import datetime, timezone

from orca_progress_tray.collector import STALL_PREFIX
from orca_progress_tray.models import TaskStatus

from conftest import FakeOrca, tool_call_payload, utc_db


def test_progress_overlay_by_uid_and_dispatch(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("item-a", 106, "coder-id", "Orca 实时进度系统托盘", "working", last_activity_ms=env.now_ms - 30_000)
    env.link_dispatch("item-a", "ctx_a")
    env.add_worker(
        "ctx_a",
        origin_ref="bot-item:item-a",
        assignee_session_id="sess-a",
        dispatched_at=utc_db(env.now - 120),
    )
    env.add_session("sess-a", last_activity_ms=env.now_ms - 30_000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("bash")},
    ])
    # Standalone worker matched by dispatch id.
    env.add_worker("ctx_b", task_title="独立 Worker 任务", assignee_session_id="sess-b")
    env.add_session("sess-b", last_activity_ms=env.now_ms - 20_000, journal_rows=[
        {"sequence": 1, "kind": "tool-call", "payload": tool_call_payload("read")},
    ])

    env.write_progress(
        "a.json",
        {
            "id": "item-a",
            "title": "不应覆盖已有标题",
            "bot": "忽略",
            "executor": "Codex",
            "percent": 68,
            "stage": "精准阶段：渲染最终 PDF",
            "updated_at": env.now - 4,
        },
    )
    env.write_progress(
        "b.json",
        {
            "id": "ctx_b",
            "title": "也不覆盖",
            "percent": 42.5,
            "stage": "精准阶段：打包发布",
            "updated_at": env.now - 3,
            "status": "in_progress",
        },
    )

    snapshot = env.collector().collect()
    assert len(snapshot.tasks) == 2
    by_id = {task.id: task for task in snapshot.tasks}

    a = by_id["item-a"]
    assert a.title == "Orca 实时进度系统托盘"  # existing title kept
    assert a.bot == "代码开发"
    assert a.executor == "DeepSeek 4.1"  # existing executor kept, not overwritten by progress file
    assert a.percent == 68.0 and a.percent_int == 68
    assert a.stage == "精准阶段：渲染最终 PDF"
    assert a.updated_at == env.now - 4
    assert a.last_activity_at == env.now - 4
    assert a.is_stalled is False

    b = by_id["ctx_b"]
    assert b.title == "独立 Worker 任务"
    assert b.percent == 42.5
    assert b.stage == "精准阶段：打包发布"
    assert b.last_activity_at == env.now - 3
    assert b.is_stalled is False
    assert snapshot.running_count == 2


def test_progress_unmatched_creates_standalone_card_and_parses_iso(fake_orca: FakeOrca) -> None:
    env = fake_orca
    iso_updated = datetime.fromtimestamp(env.now - 20, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_started = datetime.fromtimestamp(env.now - 268, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    env.write_progress(
        "standalone.json",
        {
            "id": "manual-export",
            "title": "手工导出字幕",
            "bot": "视频剪辑",
            "executor": "DeepSeek 4.1",
            "percent": 37,
            "stage": "压制字幕轨…",
            "updated_at": iso_updated,
            "started_at": iso_started,
            "status": "running",
        },
    )
    snapshot = env.collector().collect()
    assert len(snapshot.tasks) == 1
    task = snapshot.tasks[0]
    assert task.id == "manual-export"
    assert task.title == "手工导出字幕"
    assert task.bot == "视频剪辑"
    assert task.executor == "DeepSeek 4.1"
    assert task.executor_kind == "deepseek"
    assert task.percent == 37.0
    assert task.stage == "压制字幕轨…"
    assert task.source == "progress"
    assert task.started_at == env.now - 268
    assert task.updated_at == env.now - 20
    assert task.elapsed_text(env.now) == "04:28"
    assert task.status == TaskStatus.RUNNING
    assert task.is_stalled is False


def test_completed_progress_entries_expire_after_60_seconds(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.write_progress(
        "old-done.json",
        {
            "id": "old-done",
            "title": "已结束 61 秒",
            "percent": 100,
            "stage": "已完成",
            "updated_at": env.now - 61,
            "status": "done",
        },
    )
    env.write_progress(
        "fresh-done.json",
        {
            "id": "fresh-done",
            "title": "刚刚完成",
            "percent": 100,
            "stage": "导出完成",
            "updated_at": env.now - 5,
            "status": "completed",
        },
    )
    env.write_progress(
        "boundary-done.json",
        {
            "id": "boundary-done",
            "title": "恰好 60 秒",
            "updated_at": env.now - 60,
            "status": "done",
        },
    )
    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert "old-done" not in by_id
    assert "fresh-done" in by_id
    assert "boundary-done" in by_id  # only strictly older than 60s is ignored

    fresh = by_id["fresh-done"]
    assert fresh.status == TaskStatus.COMPLETED
    assert fresh.percent == 100.0
    assert fresh.stage == "导出完成"
    assert snapshot.running_count == 0
    assert snapshot.completed_count == 2
    assert snapshot.tray_state.value == "idle"

    boundary = by_id["boundary-done"]
    assert boundary.percent == 100.0  # completed without percent is forced to 100%
    assert boundary.stage == "已完成"

    # Matching an active Orca task: a stale done entry is ignored, a fresh done entry overlays.
    env.add_worker("ctx_stale_done", task_title="任务 A", assignee_session_id="sess-x")
    env.add_worker("ctx_fresh_done", task_title="任务 B", assignee_session_id="sess-y")
    env.add_session("sess-x", last_activity_ms=env.now_ms - 5000)
    env.add_session("sess-y", last_activity_ms=env.now_ms - 5000)
    env.write_progress("match-old.json", {"id": "ctx_stale_done", "title": "x", "percent": 100, "updated_at": env.now - 120, "status": "done"})
    env.write_progress("match-new.json", {"id": "ctx_fresh_done", "title": "y", "percent": 90, "updated_at": env.now - 4, "status": "done"})
    snapshot2 = env.collector().collect()
    by_id2 = {task.id: task for task in snapshot2.tasks}
    assert by_id2["ctx_stale_done"].status == TaskStatus.RUNNING
    assert by_id2["ctx_stale_done"].percent is None
    assert by_id2["ctx_fresh_done"].status == TaskStatus.COMPLETED
    assert by_id2["ctx_fresh_done"].percent == 100.0
    assert by_id2["ctx_fresh_done"].is_stalled is False


def test_progress_updated_at_participates_in_stall_detection(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("stale-fresh", 1, "coder-id", "条目旧但进度刚更新", "working", last_activity_ms=env.now_ms - 20 * 60_000)
    env.add_item("stale-old", 2, "coder-id", "条目和进度都旧", "working", last_activity_ms=env.now_ms - 20 * 60_000)
    env.write_progress("fresh.json", {"id": "stale-fresh", "percent": 50, "stage": "阶段 A", "updated_at": env.now - 10})
    env.write_progress("old.json", {"id": "stale-old", "percent": 50, "stage": "正在导出", "updated_at": env.now - 700})

    snapshot = env.collector(now_func=lambda: env.now).collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["stale-fresh"].is_stalled is False
    assert by_id["stale-fresh"].stage == "阶段 A"
    assert by_id["stale-old"].is_stalled is True
    assert by_id["stale-old"].stage.startswith(STALL_PREFIX)
    assert by_id["stale-old"].stage.endswith("正在导出")


def test_progress_percent_is_clamped_and_missing_fields_tolerated(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.write_progress("over.json", {"id": "over", "title": "超出上限", "percent": 250, "stage": "完成中", "updated_at": env.now - 5})
    env.write_progress("negative.json", {"id": "negative", "title": "负数", "percent": -9, "updated_at": env.now - 5})
    env.write_progress("only-title.json", {"title": "没有 ID 的进度"})
    env.write_progress("weird-type.json", {"id": "weird", "title": "百分比非法", "percent": "abc", "updated_at": "not-a-date", "status": 42})
    env.write_progress("broken.json", "{ this is not valid json")
    env.write_progress("array.json", "[1, 2, 3]")
    env.write_progress("ignored.txt", "not a progress file")

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}
    assert by_id["over"].percent == 100.0
    assert by_id["negative"].percent == 0.0
    assert by_id["only-title"].title == "没有 ID 的进度"
    assert by_id["only-title"].percent is None
    assert by_id["weird"].percent is None
    assert by_id["weird"].status == TaskStatus.RUNNING
    assert "broken.json" in " ".join(snapshot.errors)
    assert any("broken.json" in err for err in snapshot.errors)
    assert any("array.json" in err for err in snapshot.errors)
    assert len(snapshot.tasks) == 4


def test_progress_dir_env_override(fake_orca: FakeOrca, tmp_path, monkeypatch) -> None:
    env = fake_orca
    env.write_progress("default.json", {"id": "from-default", "title": "默认目录", "percent": 10, "updated_at": env.now - 2})
    custom = tmp_path / "custom-progress"
    custom.mkdir()
    (custom / "custom.json").write_text(
        json.dumps({"id": "from-env", "title": "环境变量目录", "percent": 88, "updated_at": env.now - 1}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCA_PROGRESS_DIR", str(custom))
    collector = env.collector(progress_dir=None)
    assert collector.progress_dir == custom
    snapshot = collector.collect()
    ids = [task.id for task in snapshot.tasks]
    assert ids == ["from-env"]
    assert snapshot.tasks[0].percent == 88.0

    # Explicit constructor argument wins over the environment variable.
    explicit = tmp_path / "explicit-progress"
    explicit.mkdir()
    (explicit / "explicit.json").write_text(
        json.dumps({"id": "from-explicit", "title": "显式目录", "percent": 33, "updated_at": env.now - 1}, ensure_ascii=False),
        encoding="utf-8",
    )
    snapshot2 = env.collector(progress_dir=explicit).collect()
    assert [task.id for task in snapshot2.tasks] == ["from-explicit"]


def test_missing_progress_dir_is_fine(fake_orca: FakeOrca, tmp_path) -> None:
    env = fake_orca
    snapshot = env.collector(progress_dir=tmp_path / "does-not-exist").collect()
    assert snapshot.tasks == []
    assert snapshot.errors == []
