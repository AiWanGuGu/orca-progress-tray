"""v1.2 per-round timing, rework reset, short review state and EMA isolation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from orca_progress_tray.eta import apply_eta, DurationProfileStore
from orca_progress_tray.floating_window import EXECUTOR_STYLES, FloatingPanel
from orca_progress_tray.models import TaskItem, TaskStatus
from scripts.preview_render import build_rounds_demo_snapshot, render_v1_2_rounds

from conftest import FakeOrca, message_payload, utc_db


def _add_settled_worker(
    env: FakeOrca,
    dispatch_id: str,
    origin_uid: str,
    *,
    start_ago: float,
    end_ago: float,
    title: str = "开发托盘悬浮窗功能",
    succeeded: bool = True,
) -> None:
    env.add_worker(
        dispatch_id,
        wd_state="succeeded" if succeeded else "stopped",
        dc_status="completed" if succeeded else "cancelled",
        task_title=f"任务书：{title}",
        dispatched_at=utc_db(env.now - start_ago),
        wd_created_at=utc_db(env.now - start_ago),
        completed_at=utc_db(env.now - end_ago),
        origin_ref=f"bot-item:{origin_uid}",
    )


def test_single_round_timing_uses_dispatch_start_not_item_created(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "item-r1",
        1,
        "coder-id",
        "开发托盘悬浮窗功能",
        "working",
        created_ms=env.now_ms - 30 * 60 * 1000,
        last_activity_ms=env.now_ms - 3_000,
    )
    env.add_worker(
        "ctx_r1",
        origin_ref="bot-item:item-r1",
        assignee_session_id="sess_r1",
        dispatched_at=utc_db(env.now - 180),
        wd_created_at=utc_db(env.now - 180),
    )
    env.add_session(
        "sess_r1",
        last_activity_ms=env.now_ms - 3_000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": {"body": {"kind": "tool-call", "name": "edit"}}}],
    )

    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-r1")

    assert task.dispatch_id == "ctx_r1"
    assert task.round_index == 1
    assert task.is_rework is False
    assert task.is_reviewing is False
    assert task.round_started_at == pytest.approx(env.now - 180, abs=1.0)
    assert task.started_at == pytest.approx(env.now - 180, abs=1.0)
    assert task.total_started_at == pytest.approx(env.now - 30 * 60, abs=1.0)
    assert task.elapsed_seconds(env.now) == 180
    assert task.total_elapsed_seconds(env.now) == 30 * 60


def test_multi_round_dispatches_reset_timing_and_progress_bar(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Item with two rounds (1 settled + 1 active second dispatch).
    env.add_item(
        "item-round2",
        2,
        "coder-id",
        "开发托盘悬浮窗功能",
        "working",
        created_ms=env.now_ms - 2 * 3600 * 1000,
        last_activity_ms=env.now_ms - 5_000,
    )
    _add_settled_worker(env, "ctx_r2_first", "item-round2", start_ago=3600, end_ago=3000, succeeded=False)
    env.add_worker(
        "ctx_r2_second",
        origin_ref="bot-item:item-round2",
        assignee_session_id="sess_round2",
        dispatched_at=utc_db(env.now - 120),
        wd_created_at=utc_db(env.now - 120),
    )
    env.add_session(
        "sess_round2",
        last_activity_ms=env.now_ms - 5_000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": {"body": {"kind": "tool-call", "name": "write"}}}],
    )

    # Item with three rounds (2 settled + 1 active third dispatch).
    env.add_item(
        "item-round3",
        3,
        "coder-id",
        "开发托盘悬浮窗功能",
        "working",
        created_ms=env.now_ms - 3 * 3600 * 1000,
        last_activity_ms=env.now_ms - 4_000,
    )
    _add_settled_worker(env, "ctx_r3_first", "item-round3", start_ago=5400, end_ago=5000, succeeded=False)
    _add_settled_worker(env, "ctx_r3_second", "item-round3", start_ago=3600, end_ago=3500, succeeded=False)
    env.add_worker(
        "ctx_r3_third",
        origin_ref="bot-item:item-round3",
        assignee_session_id="sess_round3",
        dispatched_at=utc_db(env.now - 90),
        wd_created_at=utc_db(env.now - 90),
    )
    env.add_session(
        "sess_round3",
        last_activity_ms=env.now_ms - 4_000,
        journal_rows=[{"sequence": 1, "kind": "tool-call", "payload": {"body": {"kind": "tool-call", "name": "edit"}}}],
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    round2 = by_id["item-round2"]
    assert round2.dispatch_id == "ctx_r2_second"
    assert round2.round_index == 2
    assert round2.is_rework is True
    assert round2.is_reviewing is False
    assert round2.round_started_at == pytest.approx(env.now - 120, abs=1.0)
    assert round2.started_at == pytest.approx(env.now - 120, abs=1.0)
    assert round2.total_started_at == pytest.approx(env.now - 2 * 3600, abs=1.0)
    assert round2.elapsed_seconds(env.now) == 120
    assert round2.total_elapsed_seconds(env.now) == 2 * 3600
    assert round2.is_stalled is False
    assert round2.task_category == "code_dev"
    assert round2.progress_mode == "elapsed_only"
    assert round2.progress_percent is None
    assert round2.eta_text == "已用 02:00 · 样本不足，暂不估算"
    assert "95%" not in round2.eta_text
    assert "%" not in round2.eta_text

    round3 = by_id["item-round3"]
    assert round3.dispatch_id == "ctx_r3_third"
    assert round3.round_index == 3
    assert round3.is_rework is True
    assert round3.round_started_at == pytest.approx(env.now - 90, abs=1.0)
    assert round3.started_at == pytest.approx(env.now - 90, abs=1.0)
    assert round3.total_started_at == pytest.approx(env.now - 3 * 3600, abs=1.0)
    assert round3.elapsed_seconds(env.now) == 90
    assert round3.total_elapsed_seconds(env.now) == 3 * 3600
    assert round3.task_category == "code_dev"
    assert round3.progress_mode == "elapsed_only"
    assert round3.progress_percent is None
    assert round3.eta_text == "已用 01:30 · 样本不足，暂不估算"
    assert "%" not in round3.eta_text


def test_same_session_worker_done_then_new_instruction_resets_round(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "item-session-rework",
        4,
        "coder-id",
        "修复缩略图比例回归问题",
        "working",
        created_ms=env.now_ms - 3600 * 1000,
        last_activity_ms=env.now_ms - 2_000,
    )
    env.add_worker(
        "ctx_live",
        origin_ref="bot-item:item-session-rework",
        assignee_session_id="sess_rework",
        dispatched_at=utc_db(env.now - 600),
        wd_created_at=utc_db(env.now - 600),
        wd_state="ready",
        dc_status="dispatched",
    )
    # T_done = now-120 (historical worker_done report for this session).
    env.add_message(
        "msg-rework-done",
        message_type="worker_done",
        payload={"dispatchId": "ctx_prev_done", "sessionId": "sess_rework"},
        created_at=utc_db(env.now - 120),
    )
    # T_new = now-90: a newer user instruction wakes the same session to rework.
    env.add_session(
        "sess_rework",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "message",
                "message_role": "user",
                "payload": message_payload("user", "请按验收意见继续返工修复"),
                "observedAt": int((env.now - 90) * 1000),
            }
        ],
    )

    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "item-session-rework")
    assert task.dispatch_id == "ctx_live"
    assert task.round_index == 2
    assert task.is_rework is True
    assert task.round_started_at == pytest.approx(env.now - 90, abs=1.0)
    assert task.started_at == pytest.approx(env.now - 90, abs=1.0)
    assert task.total_started_at == pytest.approx(env.now - 3600, abs=1.0)
    assert task.elapsed_seconds(env.now) == 90
    assert task.total_elapsed_seconds(env.now) == 3600
    assert task.progress_mode == "elapsed_only"
    assert task.progress_percent is None
    assert task.eta_text == "已用 01:30 · 样本不足，暂不估算"
    assert "%" not in task.eta_text


def test_worker_done_item_without_active_worker_enters_short_review_state(
    fake_orca: FakeOrca,
) -> None:
    env = fake_orca
    env.add_item(
        "item-review",
        5,
        "coder-id",
        "开发托盘悬浮窗功能",
        "working",
        created_ms=env.now_ms - 3600 * 1000,
        last_activity_ms=env.now_ms - 4_000,
        updated_ms=env.now_ms - 4_000,
    )
    _add_settled_worker(env, "ctx_review_done", "item-review", start_ago=600, end_ago=60)
    # Control: a pure direct working item that never dispatched any Worker.
    env.add_item(
        "item-pure-direct",
        6,
        "coder-id",
        "开发托盘悬浮窗功能",
        "working",
        created_ms=env.now_ms - 600 * 1000,
        last_activity_ms=env.now_ms - 5_000,
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    review = by_id["item-review"]
    assert review.is_reviewing is True
    assert review.is_rework is False
    assert review.round_index == 1
    assert review.executor == "验收核查"
    assert review.executor_kind == "review"
    assert review.round_started_at == pytest.approx(env.now - 60, abs=1.0)
    assert review.started_at == pytest.approx(env.now - 60, abs=1.0)
    assert review.total_started_at == pytest.approx(env.now - 3600, abs=1.0)
    assert review.elapsed_seconds(env.now) == 60
    assert review.total_elapsed_seconds(env.now) == 3600
    assert review.stage == "Worker 已交卷，验收核查中…"
    assert review.last_activity_at >= env.now - 60
    assert review.is_stalled is False
    assert review.task_category == "review"
    assert review.progress_mode == "elapsed_only"
    assert review.progress_percent is None
    assert review.eta_seconds is None
    assert review.estimated_total_seconds is None
    assert review.eta_text == "验收核查中 · 已用 01:00 · 样本不足，暂不估算"
    assert "%" not in review.eta_text

    pure = by_id["item-pure-direct"]
    assert pure.is_reviewing is False
    assert pure.is_rework is False
    assert pure.round_index == 1
    assert pure.task_category == "code_dev"
    assert pure.started_at == pytest.approx(env.now - 600, abs=1.0)
    assert pure.elapsed_seconds(env.now) == 600

    # Review past the old 105s baseline keeps real elapsed time; no 95% / 99%.
    now = env.now
    overrun = TaskItem(
        id="review-overrun",
        title="任意验收任务",
        status=TaskStatus.RUNNING,
        executor="验收核查",
        executor_kind="review",
        started_at=now - 180,
        round_started_at=now - 180,
        total_started_at=now - 1200,
        is_reviewing=True,
        round_index=2,
    )
    apply_eta(overrun, now, None)
    assert overrun.task_category == "review"
    assert overrun.progress_mode == "elapsed_only"
    assert overrun.progress_percent is None
    assert overrun.eta_seconds is None
    assert overrun.eta_text == "验收核查中 · 已用 03:00 · 样本不足，暂不估算"
    assert "95%" not in overrun.eta_text and "99%" not in overrun.eta_text
    assert overrun.estimated_total_seconds is None


def test_profile_v1_upgrade_resets_and_round_samples_isolate_multi_round_totals(
    fake_orca: FakeOrca,
) -> None:
    env = fake_orca
    profile_path = env.root / "duration_profile.json"
    polluted_v1 = {
        "version": 1,
        "alpha": 0.3,
        "categories": {
            "script_doc": {"ema_seconds": 210.0, "sample_count": 0, "baseline_seconds": 210.0},
            "code_dev": {"ema_seconds": 7200.0, "sample_count": 9, "baseline_seconds": 540.0},
            "research_edit": {"ema_seconds": 810.0, "sample_count": 0, "baseline_seconds": 810.0},
            "general": {"ema_seconds": 420.0, "sample_count": 0, "baseline_seconds": 420.0},
        },
        "seen_ids": ["item:old-multi-round"],
    }
    profile_path.write_text(json.dumps(polluted_v1), encoding="utf-8")

    # A multi-round done Item: its 3550s total must never become an EMA sample.
    env.add_item(
        "done-multi",
        7,
        "coder-id",
        "开发托盘多轮返工功能",
        "done",
        created_ms=env.now_ms - 3600 * 1000,
        last_activity_ms=env.now_ms - 50 * 1000,
        closed_at_ms=env.now_ms - 50 * 1000,
    )
    # Two clean succeeded single-round dispatches: 600s then 300s.
    _add_settled_worker(
        env,
        "ctx_clean_slow",
        "done-multi",
        start_ago=900,
        end_ago=300,
        title="开发托盘多轮返工功能",
    )
    _add_settled_worker(
        env,
        "ctx_clean_fast",
        "done-multi",
        start_ago=400,
        end_ago=100,
        title="开发托盘多轮返工功能",
    )

    snapshot = env.collector().collect()
    assert snapshot.errors == []
    payload = json.loads(profile_path.read_text(encoding="utf-8"))

    assert payload["version"] == 3
    # Old v1 polluted EMA (7200s / 9 samples) was discarded; rebuilt from rounds.
    assert payload["categories"]["code_dev"]["sample_count"] == 2
    # slow 600s: 0.3*600 + 0.7*540 = 558.0; fast 300s: 0.3*300 + 0.7*558 = 480.6
    assert payload["categories"]["code_dev"]["ema_seconds"] == pytest.approx(480.6)
    assert payload["categories"]["code_dev"]["samples"] == [600.0, 300.0]
    assert payload["categories"]["review"] == {
        "ema_seconds": 105.0,
        "sample_count": 0,
        "baseline_seconds": 105.0,
        "samples": [],
    }
    assert payload["seen_ids"] == ["round:ctx_clean_slow", "round:ctx_clean_fast"]
    assert "item:done-multi" not in payload["seen_ids"]
    assert "item:old-multi-round" not in payload["seen_ids"]


def test_v12_ui_rework_review_badges_tooltips_and_preview(qapp, tmp_path: Path) -> None:
    assert "review" in EXECUTOR_STYLES
    snapshot = build_rounds_demo_snapshot()
    panel = FloatingPanel(snapshot, pinned=True, preview_time=snapshot.refreshed_at)
    image = panel.render_image(2.0)
    assert image.width() == panel.width() * 2
    assert len(panel._title_tooltip_rects) == len(snapshot.tasks)

    tooltips_by_id = {
        task.id: panel._tooltip_at(rect.center()) for rect, task in panel._title_tooltip_rects
    }
    rework_tip = tooltips_by_id["round2-rework"]
    assert "当前轮次：第 2 轮 · 返工" in rework_tip
    assert "本轮耗时：03:00" in rework_tip
    assert "累计总耗时：18:00" in rework_tip
    review_tip = tooltips_by_id["round-review"]
    assert "当前轮次：第 2 轮 · 验收核查" in review_tip
    assert "本轮耗时：01:00" in review_tip
    assert "累计总耗时：20:00" in review_tip

    # Weak total labels are painted with their own tooltip for rework/review.
    extra_tips = [text for _rect, text in panel._extra_tooltip_rects]
    assert any("累计总耗时：18:00" in text for text in extra_tips)
    assert any("累计总耗时：20:00" in text for text in extra_tips)

    by_id = {task.id: task for task in snapshot.tasks}
    rework = by_id["round2-rework"]
    display_rework = panel._eta_display(rework)
    assert display_rework.mode == "elapsed_only"
    assert display_rework.percent is None
    assert display_rework.eta_text == "已用 03:00 · 样本不足，暂不估算"
    assert "95%" not in display_rework.eta_text and "%" not in display_rework.eta_text

    review = by_id["round-review"]
    display_review = panel._eta_display(review)
    assert display_review.mode == "elapsed_only"
    assert display_review.percent is None
    assert display_review.eta_text == "验收核查中 · 已用 01:00 · 样本不足，暂不估算"
    assert "%" not in display_review.eta_text
    assert panel._visual_eta_text(review, display_review) == display_review.eta_text

    # Long title/bot rework tasks render safely without collisions/crashes.
    crowded = build_rounds_demo_snapshot()
    crowded.tasks[1].title = "修复缩略图比例回归问题并按验收意见完成多轮返工与全量回归验证"
    crowded.tasks[1].bot = "多字号的超长研发协作Bot"
    crowded_panel = FloatingPanel(crowded, pinned=True, preview_time=crowded.refreshed_at)
    crowded_panel.render_image(2.0)

    out = render_v1_2_rounds(
        tmp_path / "preview_v1_2_rounds.jpg", snapshot, generated_at=snapshot.refreshed_at
    )
    assert out.exists()
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert img.width == 1040 and img.width <= 1280
        assert img.height == 780
    assert out.stat().st_size > 50_000
