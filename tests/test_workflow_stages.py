"""v1.4 workflow-stage state machine, per-stage ETA and offscreen rendering."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from PIL import Image

from orca_progress_tray.eta import (
    STAGE_BASELINES,
    STAGE_ETA_IMMINENT_SEC,
    STAGE_KEYS,
    DurationProfileStore,
    apply_eta,
    estimate_stage_eta,
)
from orca_progress_tray.floating_window import CARD_H, FloatingPanel
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.steps import (
    STAGE_NODES,
    WorkflowStageTracker,
    derive_workflow_stage,
    normalize_workflow_fields,
)
from scripts.preview_render import build_stage_demo_snapshot, render_v1_4_stages

from conftest import FakeOrca, tool_call_payload, utc_db


def _draft(**kwargs: object) -> TaskItem:
    defaults: dict[str, object] = {
        "id": "stage-draft",
        "title": "通用开发任务",
        "bot": "代码开发",
        "status": TaskStatus.RUNNING,
        "started_at": 1000.0,
        "round_started_at": 1000.0,
        "total_started_at": 1000.0,
        "last_activity_at": 1000.0,
    }
    defaults.update(kwargs)
    return TaskItem(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Model defaults & deterministic derivation
# ---------------------------------------------------------------------------


def test_task_item_v14_fields_are_backward_compatible_and_normalized() -> None:
    plain = TaskItem(id="plain", title="旧构造方式")
    assert plain.workflow_stage == ""
    assert plain.workflow_stage_label == ""
    assert plain.workflow_stage_index == 0
    assert plain.rework_round == 0
    assert plain.workflow_stage_elapsed_sec == 0.0
    assert plain.stage_eta_sec is None
    assert plain.stage_eta_text == ""

    verifying = _draft(workflow_stage="verifying", workflow_stage_label="")
    assert verifying.workflow_stage_index == 2
    assert verifying.workflow_stage_label == "自检/收尾"

    rework = _draft(
        workflow_stage="reworking",
        workflow_stage_index=2,
        round_index=3,
        is_rework=True,
        workflow_stage_label="",
        rework_round=0,
    )
    assert rework.workflow_stage_index == 2
    assert rework.rework_round == 3
    assert rework.workflow_stage_label == "第 3 轮返工中"
    assert rework.is_rework is True

    round2 = TaskItem(id="r2", title="多轮任务", round_index=2)
    assert round2.is_rework is True and round2.rework_round == 2

    dirty = _draft(
        workflow_stage="bogus",
        workflow_stage_elapsed_sec=-5,
        stage_eta_sec=-3,
        stage_eta_text="  ",
    )
    assert dirty.workflow_stage == ""
    assert dirty.workflow_stage_elapsed_sec == 0.0
    assert dirty.stage_eta_sec is None
    assert dirty.workflow_stage_label == ""


@pytest.mark.parametrize(
    ("kwargs", "stage", "index", "label"),
    [
        (
            {"step_kind": "tool", "step_label": "正在读取文件：README.md", "step_tool": "read"},
            "planning",
            0,
            "策划/分析",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在检索：阶段状态机",
                "step_tool": "grep",
            },
            "planning",
            0,
            "策划/分析",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在联网检索：docs.example.com",
                "step_tool": "websearch",
            },
            "planning",
            0,
            "策划/分析",
        ),
        (
            {"step_kind": "blocked", "step_state": "waiting_human", "step_label": "等待你回答"},
            "planning",
            0,
            "策划/分析",
        ),
        (
            {"step_kind": "model", "step_label": "模型思考中…"},
            "planning",
            0,
            "策划/分析",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在修改文件：floating_window.py",
                "step_tool": "edit",
            },
            "executing",
            1,
            "正在执行",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在执行命令：python build_release.py",
                "step_tool": "shell",
                "step_detail": "python build_release.py",
            },
            "executing",
            1,
            "正在执行",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在执行命令：pytest -q",
                "step_tool": "shell",
                "step_detail": "pytest -q tests/",
            },
            "verifying",
            2,
            "自检/收尾",
        ),
        (
            {
                "step_kind": "tool",
                "step_label": "正在执行命令：ruff check src tests",
                "step_tool": "shell",
                "step_detail": "ruff check src tests",
            },
            "verifying",
            2,
            "自检/收尾",
        ),
        (
            {"step_kind": "tool", "step_label": "正在执行命令：mypy src", "step_tool": "shell"},
            "verifying",
            2,
            "自检/收尾",
        ),
        (
            {"step_kind": "tool", "step_label": "正在归档交付文档与项目黑板", "step_tool": "write"},
            "verifying",
            2,
            "自检/收尾",
        ),
        (
            {"step_kind": "tool", "step_label": "正在执行命令：rg TODO src", "step_tool": "shell", "step_detail": "rg TODO src"},
            "planning",
            0,
            "策划/分析",
        ),
    ],
)
def test_derive_workflow_stage_from_step_signals(
    kwargs: dict[str, object], stage: str, index: int, label: str
) -> None:
    task = _draft(**kwargs)
    info = derive_workflow_stage(task)
    assert info["workflow_stage"] == stage
    assert info["workflow_stage_index"] == index
    assert info["workflow_stage_label"] == label
    assert info["is_rework"] is False


def test_derive_review_and_rework_stages() -> None:
    review = _draft(is_reviewing=True, step_kind="model", step_label="正在输出回复…")
    info = derive_workflow_stage(review)
    assert info["workflow_stage"] == "reviewing"
    assert info["workflow_stage_index"] == 3
    assert info["workflow_stage_label"] == "移交审核/终审"

    rework_exec = _draft(
        round_index=2,
        is_rework=True,
        step_kind="tool",
        step_label="正在修改文件：app.py",
        step_tool="edit",
    )
    info = derive_workflow_stage(rework_exec)
    assert info["workflow_stage"] == "reworking"
    assert info["workflow_stage_index"] == 1
    assert info["workflow_stage_label"] == "第 2 轮返工中"
    assert info["is_rework"] is True and info["rework_round"] == 2

    rework_verify = _draft(
        round_index=2,
        is_rework=True,
        step_kind="tool",
        step_label="正在执行命令：pytest -q",
        step_tool="shell",
    )
    info = derive_workflow_stage(rework_verify)
    assert info["workflow_stage"] == "reworking"
    assert info["workflow_stage_index"] == 2
    assert info["workflow_stage_label"] == "第 2 轮返工中"

    text_round3 = _draft(
        round_index=1,
        stage="第 3 轮返工中：继续修复边界问题",
        step_kind="tool",
        step_label="正在修改文件：collector.py",
        step_tool="edit",
    )
    info = derive_workflow_stage(text_round3)
    assert info["workflow_stage"] == "reworking"
    assert info["is_rework"] is True and info["rework_round"] == 3
    assert info["workflow_stage_label"] == "第 3 轮返工中"

    for status in (TaskStatus.COMPLETED, TaskStatus.WAITING):
        done = _draft(status=status)
        info = derive_workflow_stage(done)
        assert info["workflow_stage"] == ""


# ---------------------------------------------------------------------------
# Debounce, timing, EMA hand-off and bounded tracker
# ---------------------------------------------------------------------------


def test_stage_tracker_debounce_timing_and_ema_callback() -> None:
    recorded: list[tuple[str, str, float]] = []
    tracker = WorkflowStageTracker(debounce_polls=2, debounce_seconds=60.0)
    executing = _draft(
        id="task-a",
        step_kind="tool",
        step_label="正在修改文件：app.py",
        step_tool="edit",
    )
    first = tracker.update(
        executing, 100.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert first["workflow_stage"] == "executing"
    assert first["workflow_stage_elapsed_sec"] == 0.0

    # Same sub-stage accumulates elapsed time.
    again = tracker.update(
        executing, 104.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert again["workflow_stage_elapsed_sec"] == pytest.approx(4.0)
    assert recorded == []

    # One short read poll while executing must NOT flip back to planning.
    reading = _draft(
        id="task-a",
        step_kind="tool",
        step_label="正在读取文件：README.md",
        step_tool="read",
    )
    held = tracker.update(
        reading, 106.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert held["workflow_stage"] == "executing"
    assert held["workflow_stage_elapsed_sec"] == pytest.approx(6.0)

    # v1.5: substantive edit locks executing; further read polls never regress
    # to planning and do not hand an unfinished executing stage to EMA early.
    locked = tracker.update(
        reading, 108.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert locked["workflow_stage"] == "executing"
    assert locked["workflow_stage_index"] == 1
    assert locked["workflow_stage_elapsed_sec"] == pytest.approx(8.0)
    assert recorded == []
    more_reads = tracker.update(
        reading, 130.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert more_reads["workflow_stage"] == "executing"
    assert more_reads["workflow_stage_elapsed_sec"] == pytest.approx(30.0)
    assert recorded == []

    # Forward flow to verifying is allowed; EMA receives executing duration.
    verifying = _draft(
        id="task-a",
        step_kind="tool",
        step_label="正在执行命令：pytest -q",
        step_tool="shell",
    )
    switched = tracker.update(
        verifying, 140.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert switched["workflow_stage"] == "verifying"
    assert switched["workflow_stage_index"] == 2
    assert switched["workflow_stage_elapsed_sec"] == 0.0
    assert recorded == [("code_dev", "executing", pytest.approx(40.0))]

    # Reads after verifying also stay forward (never regress to planning).
    for ts in (142.0, 144.0):
        stayed = tracker.update(
            reading, ts, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
        )
        assert stayed["workflow_stage"] == "verifying"
    assert len(recorded) == 1

    # A new independent task resets the lock and allows pure planning.
    new_planning = _draft(
        id="task-b",
        step_kind="tool",
        step_label="正在读取文件：README.md",
        step_tool="read",
    )
    planned = tracker.update(
        new_planning,
        160.0,
        category="code_dev",
        on_stage_complete=lambda c, s, d: recorded.append((c, s, d)),
    )
    assert planned["workflow_stage"] == "planning"
    # The locked task-a stays in verifying; only task-b's own transitions fire.
    assert recorded[-1][0:2] == ("code_dev", "executing")

    # Planning -> executing is immediate (no debounce against progress).
    executing_new = _draft(
        id="task-b",
        step_kind="tool",
        step_label="正在修改文件：app.py",
        step_tool="edit",
    )
    back = tracker.update(
        executing_new, 180.0, category="code_dev", on_stage_complete=lambda c, s, d: recorded.append((c, s, d))
    )
    assert back["workflow_stage"] == "executing"
    assert recorded[-1][0:2] == ("code_dev", "planning")
    assert recorded[-1][2] == pytest.approx(20.0)

    # Completed tasks drop their timing state (no leak).
    finished = _draft(id="task-a", status=TaskStatus.COMPLETED)
    tracker.update(finished, 190.0)
    finished_b = _draft(id="task-b", status=TaskStatus.COMPLETED)
    tracker.update(finished_b, 190.0)
    assert len(tracker) == 0


def test_landing_title_with_planning_words_is_not_misjudged_as_planning() -> None:
    title = "按策划单执行落地新建时间线"
    for step in (
        {"step_kind": "tool", "step_label": "正在修改文件：timeline.py", "step_tool": "edit"},
        {
            "step_kind": "tool",
            "step_label": "正在执行命令：ffmpeg 新建时间线渲染",
            "step_tool": "shell",
            "step_detail": "ffmpeg -i a.mp4 timeline.mp4",
        },
        {"step_kind": "tool", "step_label": "正在读取文件：timeline.json", "step_tool": "read"},
    ):
        task = _draft(title=title, stage=title, **step)
        info = derive_workflow_stage(task)
        assert info["workflow_stage"] == "executing", (step, info)
        assert info["workflow_stage_index"] == 1

    # Static pure planning text without landing actions still stays planning.
    pure = _draft(title="策划方案梳理", stage="策划方案梳理", step_kind="unknown", step_label="", step_tool="")
    assert derive_workflow_stage(pure)["workflow_stage"] == "planning"


def test_executing_lock_survives_repeated_reads_until_new_round() -> None:
    tracker = WorkflowStageTracker(debounce_polls=2, debounce_seconds=60.0)
    shell_exec = _draft(
        id="lock-task",
        step_kind="tool",
        step_label="正在执行命令：ffmpeg -i in.mp4 out.mp4",
        step_detail="ffmpeg -i in.mp4 out.mp4",
        step_tool="shell",
    )
    first = tracker.update(shell_exec, 100.0, category="code_dev")
    assert first["workflow_stage"] == "executing"
    for ts in (102.0, 104.0, 106.0, 108.0, 130.0, 200.0):
        reading = _draft(
            id="lock-task",
            step_kind="tool",
            step_label="正在检索：timeline",
            step_tool="grep",
        )
        result = tracker.update(reading, ts, category="code_dev")
        assert result["workflow_stage"] == "executing", ts
        assert result["workflow_stage_index"] == 1
        assert result["workflow_stage_elapsed_sec"] == pytest.approx(ts - 100.0)

    # Only a brand-new independent task may start as pure planning again.
    new_task = _draft(
        id="lock-task-2",
        step_kind="tool",
        step_label="正在读取文件：README.md",
        step_tool="read",
    )
    planned = tracker.update(new_task, 221.0, category="code_dev")
    assert planned["workflow_stage"] == "planning"
    # The original locked task still refuses to regress to planning.
    reading = _draft(id="lock-task", step_kind="tool", step_label="正在读取文件：a.md", step_tool="read")
    still = tracker.update(reading, 222.0, category="code_dev")
    assert still["workflow_stage"] == "executing"


def test_stage_tracker_is_bounded_and_prunes_stale_entries() -> None:
    tracker = WorkflowStageTracker(max_entries=4, stale_seconds=100.0)
    for i in range(12):
        task = _draft(
            id=f"t-{i}",
            step_kind="tool",
            step_label="正在修改文件：app.py",
            step_tool="edit",
        )
        tracker.update(task, 100.0 + i)
    assert len(tracker) == 4
    # Entries untouched for > stale_seconds are evicted on the next update.
    fresh = _draft(
        id="fresh",
        step_kind="tool",
        step_label="正在修改文件：app.py",
        step_tool="edit",
    )
    tracker.update(fresh, 500.0)
    assert len(tracker) == 1


# ---------------------------------------------------------------------------
# Per-stage profile store & honest stage ETA
# ---------------------------------------------------------------------------


def test_profile_stage_ema_defaults_and_legacy_v3_compat(tmp_path: Path) -> None:
    path = tmp_path / "duration_profile.json"
    store = DurationProfileStore(path)
    for category in ("script_doc", "code_dev", "research_edit", "review", "general"):
        for stage in STAGE_KEYS:
            assert store.get_stage_estimate_seconds(category, stage) == STAGE_BASELINES[stage]
            assert store.get_stage_sample_count(category, stage) == 0

    assert store.record_stage_duration("code_dev", "executing", 2.0) is False
    assert store.record_stage_duration("code_dev", "executing", float("nan")) is False
    assert store.record_stage_duration("code_dev", "bogus", 100.0) is False
    assert store.record_stage_duration("code_dev", "executing", 300.0) is True
    # 0.3 * 300 + 0.7 * 240 = 258.0
    assert store.get_stage_estimate_seconds("code_dev", "executing") == pytest.approx(258.0)
    assert store.get_stage_sample_count("code_dev", "executing") == 1
    assert store.get_stage_estimate_seconds("general", "executing") == 240.0
    store.save()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 3
    assert payload["stages"]["code_dev"]["executing"] == {
        "ema_seconds": 258.0,
        "sample_count": 1,
    }
    # Existing per-category profile shape stays untouched for compatibility.
    assert payload["categories"]["code_dev"] == {
        "ema_seconds": 540.0,
        "sample_count": 0,
        "baseline_seconds": 540.0,
        "samples": [],
    }

    reloaded = DurationProfileStore(path)
    assert reloaded.get_stage_estimate_seconds("code_dev", "executing") == 258.0

    # A legacy v3 file without the new "stages" key loads cleanly with priors.
    legacy_path = tmp_path / "legacy_v3.json"
    legacy_payload = dict(payload)
    legacy_payload.pop("stages")
    legacy_payload["seen_ids"] = ["legacy-id"]
    legacy_path.write_text(json.dumps(legacy_payload), encoding="utf-8")
    legacy = DurationProfileStore(legacy_path)
    assert legacy.get_estimate_seconds("code_dev") == 540.0
    assert legacy.is_seen("legacy-id") is True
    assert legacy.get_stage_estimate_seconds("code_dev", "planning") == 90.0
    assert legacy.get_stage_sample_count("code_dev", "planning") == 0


def test_estimate_stage_eta_honest_texts_and_edges(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")

    def stage_task(stage: str, elapsed: float, **extra: object) -> TaskItem:
        return _draft(
            workflow_stage=stage,
            workflow_stage_elapsed_sec=elapsed,
            task_category="code_dev",
            **extra,
        )

    planning = estimate_stage_eta(stage_task("planning", 25.0), 1000.0, store)
    assert planning.text == "策划余 ~2m"
    assert planning.eta_seconds == pytest.approx(65.0)
    assert planning.overrun_seconds is None

    executing = estimate_stage_eta(stage_task("executing", 122.0), 1000.0, store)
    assert executing.text == "本阶段余 ~2m"
    assert executing.eta_seconds == pytest.approx(118.0)

    verifying = estimate_stage_eta(stage_task("verifying", 30.0), 1000.0, store)
    assert verifying.text == "自检余 ~1m"

    reviewing = estimate_stage_eta(stage_task("reviewing", 12.0), 1000.0, store)
    assert reviewing.text == "终审余 <1m"
    assert reviewing.eta_seconds == pytest.approx(48.0)

    imminent = estimate_stage_eta(stage_task("executing", 240.0 - STAGE_ETA_IMMINENT_SEC), 1000.0, store)
    assert imminent.text == "即将收尾"

    overrun = estimate_stage_eta(stage_task("executing", 302.0), 1000.0, store)
    assert overrun.text == "本阶段已超 +2m"
    assert overrun.eta_seconds == 0.0
    assert overrun.overrun_seconds == pytest.approx(62.0)

    rework = estimate_stage_eta(
        stage_task("reworking", 100.0, round_index=2, is_rework=True, rework_round=2),
        1000.0,
        store,
    )
    assert rework.text == "本阶段余 ~2m"

    completed = estimate_stage_eta(
        _draft(status=TaskStatus.COMPLETED, workflow_stage="executing", workflow_stage_elapsed_sec=10.0),
        1000.0,
        store,
    )
    assert completed.text == "" and completed.eta_seconds is None

    # apply_eta wires stage ETA fields while keeping honest single-round text.
    task = _draft(
        workflow_stage="verifying",
        workflow_stage_elapsed_sec=30.0,
        round_started_at=1000.0 - 420.0,
    )
    apply_eta(task, 1000.0, store)
    assert task.stage_eta_text == "自检余 ~1m"
    assert task.stage_eta_sec == pytest.approx(60.0)
    assert task.progress_mode == "elapsed_only"
    assert "%" not in task.eta_text

    # Learned stage EMA feeds the next estimate.
    store.record_stage_duration("code_dev", "verifying", 300.0)
    learned = estimate_stage_eta(stage_task("verifying", 30.0), 1000.0, store)
    assert learned.baseline_sec == pytest.approx(0.3 * 300 + 0.7 * 90)
    assert learned.text == "自检余 ~3m"


# ---------------------------------------------------------------------------
# Collector integration (no extra SQL/opens)
# ---------------------------------------------------------------------------


def test_collector_applies_stage_and_accumulates_stage_elapsed(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "item-stage",
        1,
        "coder-id",
        "实现阶段状态机与卡片渲染",
        "working",
        last_activity_ms=env.now_ms - 3_000,
    )
    env.add_worker(
        "ctx_stage",
        origin_ref="bot-item:item-stage",
        assignee_session_id="sess_stage",
        dispatched_at=utc_db(env.now - 100),
        wd_created_at=utc_db(env.now - 100),
    )
    env.add_session(
        "sess_stage",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 10_000,
                "payload": tool_call_payload(
                    "edit", input={"filePath": "app.py", "cwd": "C:\\workspace\\demo-app"}, state="running"
                ),
            }
        ],
    )
    collector = env.collector()
    first = collector.collect()
    assert first.errors == []
    task = next(t for t in first.tasks if t.id == "item-stage")
    assert task.workflow_stage == "executing"
    assert task.workflow_stage_label == "正在执行"
    assert task.workflow_stage_index == 1
    assert task.workflow_stage_elapsed_sec == pytest.approx(0.0, abs=1.0)
    assert task.stage_eta_sec is not None and task.stage_eta_sec > 0
    assert task.stage_eta_text.startswith("本阶段余")
    assert task.rework_round == 0

    env.now += 20.0
    second = collector.collect()
    assert second.errors == []
    task2 = next(t for t in second.tasks if t.id == "item-stage")
    assert task2.workflow_stage == "executing"
    assert task2.workflow_stage_elapsed_sec == pytest.approx(20.0, abs=1.0)
    assert task2.stage_eta_text.startswith("本阶段余")

    # Completed/waiting tasks never keep a stage ETA.
    done = _draft(status=TaskStatus.COMPLETED, workflow_stage="executing", workflow_stage_elapsed_sec=5.0)
    apply_eta(done, 1000.0, collector.profile_store)
    assert done.stage_eta_sec is None and done.stage_eta_text == ""


# ---------------------------------------------------------------------------
# UI: stage chain, rework capsule, stage ETA and offscreen grab collage
# ---------------------------------------------------------------------------


def test_stage_demo_snapshot_exposes_five_stage_texts() -> None:
    snap = build_stage_demo_snapshot()
    assert [t.workflow_stage for t in snap.tasks] == [
        "planning",
        "executing",
        "verifying",
        "reviewing",
        "reworking",
    ]
    assert snap.tasks[0].stage_eta_text == "策划余 ~2m"
    assert snap.tasks[1].stage_eta_text == "本阶段余 ~2m"
    assert snap.tasks[2].stage_eta_text == "自检余 ~1m"
    assert snap.tasks[3].stage_eta_text == "终审余 <1m"
    rework = snap.tasks[4]
    assert rework.is_rework is True
    assert rework.workflow_stage_label == "第 2 轮返工中"
    assert rework.stage_eta_text == "本阶段余 ~2m"
    assert rework.workflow_stage_index == 2
    assert CARD_H >= 134


def test_floating_panel_paints_stage_rows_without_collisions(qapp) -> None:
    snap = build_stage_demo_snapshot()
    panel = FloatingPanel(snap, pinned=True, preview_time=snap.refreshed_at, max_height=1200)
    image = panel.render_image(2.0)
    assert image.width() == panel.width() * 2
    assert image.height() == panel.height() * 2
    assert len(panel._title_tooltip_rects) == 5

    extra_tips = [text for _rect, text in panel._extra_tooltip_rects]
    flow_tips = [text for text in extra_tips if text.startswith("流程：策划 › 执行 › 自检 › 终审")]
    assert len(flow_tips) == 5
    for label in ("策划/分析", "正在执行", "自检/收尾", "移交审核/终审", "第 2 轮返工中"):
        assert any(label in tip for tip in flow_tips), label
    assert any("分阶段预估：本阶段余 ~2m" in tip for tip in flow_tips)
    assert any("返工轮次：第 2 轮返工中" in tip for tip in flow_tips)
    assert any("当前环节：第 2 轮返工中（已停留 01:40）" in tip for tip in flow_tips)
    title_tips = [
        panel._tooltip_at(rect.center()) for rect, _task in panel._title_tooltip_rects
    ]
    assert any("流程环节：第 2 轮返工中 · 本阶段余 ~2m" in tip for tip in title_tips)


def test_offscreen_stage_grab_collage_is_bounded_jpeg(qapp, tmp_path: Path) -> None:
    snap = build_stage_demo_snapshot()
    out = render_v1_4_stages(tmp_path / "v1.4_stage_preview.jpg", snap, generated_at=snap.refreshed_at)
    assert out.exists()
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert 368 <= img.width <= 1280
        assert img.width == 1168
        assert img.height == 532
    assert out.stat().st_size > 30_000
