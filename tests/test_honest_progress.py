from __future__ import annotations

import json
from pathlib import Path

import pytest

from orca_progress_tray.eta import (
    DurationProfileStore,
    PROFILE_VERSION,
    apply_eta,
    build_tray_tooltip,
    evaluate_task_eta,
    format_reference_text,
)
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus

from conftest import FakeOrca


def _store_with_samples(tmp_path: Path, samples: list[float], category: str = "code_dev") -> DurationProfileStore:
    store = DurationProfileStore(tmp_path / "duration_profile.json")
    for index, duration in enumerate(samples):
        assert store.record_completion(f"sample-{index}", category, duration) is True
    return store


def test_running_task_without_progress_json_never_shows_estimated_percent(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "run-no-progress",
        1,
        "coder-id",
        "开发托盘进度功能",
        "working",
        created_ms=env.now_ms - 300_000,
        last_activity_ms=env.now_ms - 3_000,
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "run-no-progress")
    assert task.progress_percent is None
    assert task.progress_mode in ("reference", "elapsed_only")
    assert task.progress_mode == "elapsed_only"
    assert task.eta_seconds is None
    assert task.ref_low_seconds is None and task.ref_mid_seconds is None and task.ref_high_seconds is None
    assert "%" not in task.eta_text
    assert "预计" not in task.eta_text


def test_fewer_than_eight_samples_is_elapsed_only(tmp_path: Path) -> None:
    now = 100_000.0
    for count in (0, 1, 7):
        store = _store_with_samples(tmp_path / f"p{count}", [300.0 + i * 30 for i in range(count)])
        task = TaskItem(id=f"few-{count}", title="开发托盘功能", started_at=now - 125.0)
        apply_eta(task, now, store)
        assert task.ref_sample_count == count
        assert task.progress_mode == "elapsed_only"
        assert task.progress_percent is None
        assert task.ref_low_seconds is None and task.ref_mid_seconds is None and task.ref_high_seconds is None
        assert task.eta_text == "已用 02:05 · 样本不足，暂不估算"


def test_eight_samples_unlock_reference_interval_without_percent(tmp_path: Path) -> None:
    now = 100_000.0
    samples = [480.0, 600.0, 720.0, 900.0, 1080.0, 1200.0, 1500.0, 2100.0]
    store = _store_with_samples(tmp_path, samples)
    task = TaskItem(id="ref", title="开发托盘功能", started_at=now - 760.0)
    apply_eta(task, now, store)
    assert task.progress_mode == "reference"
    assert task.ref_sample_count == 8
    assert task.ref_source == "profile:code_dev"
    assert task.progress_percent is None
    assert task.eta_seconds is None
    assert task.ref_low_seconds <= task.ref_mid_seconds <= task.ref_high_seconds
    assert task.eta_text.startswith("已用 12:40 · 历史同类约 ")
    assert "（中位 " in task.eta_text and " 分）" in task.eta_text
    assert "%" not in task.eta_text and "预计" not in task.eta_text
    assert task.eta_text == format_reference_text(
        760, task.ref_low_seconds, task.ref_mid_seconds, task.ref_high_seconds, 8
    )
    # Sixteen samples still yield a coherent interval and winzorized tails.
    for index in range(8):
        store.record_completion(f"extra-{index}", "code_dev", 400.0 if index == 0 else 2400.0)
    stats = store.get_reference_stats("code_dev")
    assert stats["count"] == 16
    assert stats["low"] <= stats["mid"] <= stats["high"]


def test_no_95_percent_cap_when_elapsed_far_exceeds_total(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "duration_profile.json")
    now = 200_000.0
    for elapsed in (540.0, 900.0, 3600.0, 4 * 3600 + 30 * 60):
        task = TaskItem(id=f"long-{int(elapsed)}", title="开发托盘功能", started_at=now - elapsed)
        display = evaluate_task_eta(task, now, total_seconds=540.0)
        apply_eta(task, now, store)
        for result in (display.mode, task.progress_mode):
            assert result not in ("overrun", "estimated", "overrun_soft")
        assert task.progress_percent is None
        assert display.percent is None
        assert task.eta_seconds is None
        assert task.overrun_seconds is None
        assert task.estimated_total_seconds is None
        assert "95%" not in task.eta_text and "99%" not in task.eta_text
        assert "收尾" not in task.eta_text


def test_percent_monotonic_high_water_guard_and_jump_rejection() -> None:
    now = 50_000.0
    errors: list[str] = []
    task = TaskItem(id="p", title="开发托盘功能", percent=80.0, started_at=now - 100.0)
    apply_eta(task, now, None, errors=errors)
    assert task.progress_mode == "measured"
    assert task.progress_percent == 80.0
    assert task.percent_high_water == 80.0

    # Rollback 80 → 60: display stays at the high-water value.
    task.percent = 60.0
    apply_eta(task, now, None, errors=errors)
    assert task.progress_percent == 80.0
    assert task.percent == 80.0
    assert task.percent_high_water == 80.0
    assert errors == []

    # Single-step jump 80 → 99 (+19pt): rejected and recorded in errors.
    task.percent = 99.0
    apply_eta(task, now, None, errors=errors)
    assert task.progress_percent == 80.0
    assert task.percent_high_water == 80.0
    assert len(errors) == 1
    assert "jump rejected" in errors[0]

    # Allowed moderate step 80 → 90 updates the high water.
    task.percent = 90.0
    apply_eta(task, now, None, errors=errors)
    assert task.progress_percent == 90.0
    assert task.percent_high_water == 90.0


def test_progress_json_eta_above_600_seconds_shows_no_countdown() -> None:
    now = 60_000.0
    for eta, expected in [(601.0, "实测 62%"), (1500.0, "实测 62%"), (600.0, "实测 62% · 预计还需约 10 分钟")]:
        task = TaskItem(
            id=f"eta-{int(eta)}",
            title="开发托盘功能",
            percent=62.0,
            progress_eta_seconds=eta,
            started_at=now - 100.0,
        )
        apply_eta(task, now, None)
        assert task.progress_mode == "measured"
        assert task.eta_text == expected
        if eta > 600:
            assert task.eta_seconds is None
            assert "预计还需" not in task.eta_text
        else:
            assert task.eta_seconds == pytest.approx(eta)


def test_category_locked_at_first_write_even_if_title_changes(tmp_path: Path) -> None:
    store = _store_with_samples(
        tmp_path, [480.0, 600.0, 720.0, 900.0, 1080.0, 1200.0, 1500.0, 2100.0]
    )
    now = 80_000.0
    task = TaskItem(id="lock", title="开发托盘功能", started_at=now - 300.0)
    apply_eta(task, now, store)
    assert task.task_category == "code_dev"
    first = (task.ref_low_seconds, task.ref_mid_seconds, task.ref_high_seconds, task.ref_source, task.eta_text)
    assert task.category_locked is True

    # Mid-task title/bot rename would classify as script_doc, but the category
    # and reference interval must stay locked to the first classification.
    task.title = "整理会议纪要并润色汇报文档"
    task.bot = "文档写手"
    apply_eta(task, now + 10.0, store)
    assert task.task_category == "code_dev"
    assert (
        task.ref_low_seconds,
        task.ref_mid_seconds,
        task.ref_high_seconds,
        task.ref_source,
    ) == first[:4]


def test_rework_round_resets_round_timer_but_total_keeps_growing_without_percent_rollback() -> None:
    now = 90_000.0
    task = TaskItem(
        id="rework",
        title="修复缩略图比例回归问题",
        started_at=now - 30.0,
        round_started_at=now - 30.0,
        total_started_at=now - 600.0,
        round_index=2,
        is_rework=True,
    )
    apply_eta(task, now, None)
    assert task.elapsed_seconds(now) == 30
    assert task.total_elapsed_seconds(now) == 600
    assert task.progress_mode == "elapsed_only"
    assert task.progress_percent is None
    assert task.eta_seconds is None
    assert task.eta_text == "已用 00:30 · 样本不足，暂不估算"
    assert "预估" not in task.eta_text and "%" not in task.eta_text


def test_tray_tooltip_has_no_percent_or_countdown_and_counts_stuck_steps() -> None:
    measured = TaskItem(
        id="m",
        title="A",
        percent=68.0,
        progress_eta_seconds=240.0,
        started_at=1.0,
        last_activity_at=1.0,
    )
    apply_eta(measured, 100.0, None)
    assert measured.progress_mode == "measured"
    assert measured.eta_text == "实测 68% · 预计还需约 4 分钟"
    tip = Snapshot(tasks=[measured], needs_you=[NeedsYouItem("待拍板", "Boss")]).tooltip()
    assert "%" not in tip and "约剩" not in tip and "预计还需" not in tip
    assert tip == "Orca 进度：1 运行中｜执行中｜1 待拍板"

    stuck = TaskItem(
        id="s",
        title="B",
        started_at=1.0,
        last_activity_at=1.0,
        step_kind="tool",
        step_state="running",
        step_label="正在执行命令：pytest -q tests/",
        step_tool="shell",
        step_started_at=1.0,
        step_silent_seconds=245.0,
        step_stuck_level="stuck",
        step_source="journal",
    )
    snap = Snapshot(tasks=[stuck], needs_you=[NeedsYouItem("待拍板", "Boss")])
    assert snap.stuck_step_count == 1
    assert "卡在 1 项" in snap.header_pill_text
    tip = build_tray_tooltip(snap)
    assert "1 项卡在「执行命令 pytest -q tests/」" in tip
    assert "4 分" in tip
    assert "%" not in tip and "约剩" not in tip
    assert len(tip) <= 127
    # Step-level stuck never changes is_stalled or tray_state.
    assert stuck.is_stalled is False
    assert snap.tray_state.value == "running"


def test_v2_profile_file_is_upgraded_to_v3_and_reset(tmp_path: Path) -> None:
    path = tmp_path / "duration_profile.json"
    v2 = {
        "version": 2,
        "alpha": 0.3,
        "categories": {
            "code_dev": {"ema_seconds": 999.0, "sample_count": 42, "baseline_seconds": 540.0},
            "script_doc": {"ema_seconds": 210.0, "sample_count": 0, "baseline_seconds": 210.0},
        },
        "seen_ids": ["old-id"],
    }
    path.write_text(json.dumps(v2), encoding="utf-8")
    store = DurationProfileStore(path)
    assert store.get_estimate_seconds("code_dev") == 540.0
    assert store.get_sample_count("code_dev") == 0
    assert store.get_samples("code_dev") == []
    assert store.is_seen("old-id") is False
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == PROFILE_VERSION == 3
    assert set(payload["categories"]) == set(
        ("script_doc", "code_dev", "research_edit", "review", "general")
    )
    assert all("samples" in entry for entry in payload["categories"].values())
    assert payload["categories"]["code_dev"]["ema_seconds"] == 540.0
    assert payload["categories"]["code_dev"]["sample_count"] == 0
