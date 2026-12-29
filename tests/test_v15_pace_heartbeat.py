"""v1.5: dynamic step-pace ETA, honest tool/AI split, checklist & live heartbeat."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from PIL import Image

from orca_progress_tray import __version__ as pkg_version
from orca_progress_tray import collector as collector_module
from orca_progress_tray.collector import Collector
from orca_progress_tray.eta import (
    DurationProfileStore,
    apply_eta,
    estimate_stage_eta,
    format_interval_range,
    format_linear_duration,
    format_stage_eta_interval,
    format_stage_eta_linear,
)
from orca_progress_tray.floating_window import (
    CARD_H,
    HEARTBEAT_LEVEL_COLORS,
    PANEL_WIDTH,
    FloatingPanel,
)
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.steps import (
    SIZE_TIER_MULTIPLIERS,
    WORKLOAD_AI,
    WORKLOAD_TOOL,
    classify_workload_type,
    format_heartbeat_text,
    heartbeat_color_level,
    normalize_checklist_items,
    parse_blackboard_text,
    parse_progress_payload_fields,
    parse_step_progress,
)
from scripts.preview_render import (
    build_v15_demo_snapshot,
    render_v1_5_stages,
)

from conftest import FakeOrca, tool_call_payload


def _task(**kwargs: object) -> TaskItem:
    defaults: dict[str, object] = {
        "id": "v15-task",
        "title": "通用 v1.5 任务",
        "bot": "代码开发",
        "status": TaskStatus.RUNNING,
        "started_at": 1000.0,
        "round_started_at": 1000.0,
        "total_started_at": 1000.0,
        "last_activity_at": 1000.0,
        "task_category": "code_dev",
    }
    defaults.update(kwargs)
    return TaskItem(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Model defaults, parsing & classification
# ---------------------------------------------------------------------------


def test_v15_model_defaults_and_normalization_are_backward_compatible() -> None:
    plain = TaskItem(id="plain", title="旧任务")
    assert plain.step_done is None
    assert plain.step_total is None
    assert plain.step_unit == ""
    assert plain.step_checklist == []
    assert plain.size_tier == ""
    assert plain.eta_workload_type == ""
    assert plain.stage_eta_min_sec is None and plain.stage_eta_max_sec is None
    assert plain.stage_eta_source == ""
    assert plain.last_heartbeat_at is None
    assert plain.heartbeat_age_sec is None
    assert plain.heartbeat_kind == ""
    assert plain.heartbeat_text == ""
    assert pkg_version == "1.5.0"

    dirty = _task(
        step_done=9,
        step_total=3,
        step_unit="  步骤  ",
        size_tier="xl",
        eta_workload_type="garbage",
        stage_eta_min_sec=50,
        stage_eta_max_sec=10,
        stage_eta_source="magic",
        heartbeat_kind="weird",
        heartbeat_age_sec=-5,
        step_checklist=[
            {"title": "  a  ", "done": 1},
            {"text": "b", "done": "false"},
            {"title": ""},
            "plain string",
            "[x] prefixed done",
            123,
        ],
    )
    assert dirty.step_done is None and dirty.step_total is None
    assert dirty.step_unit == "步骤"
    assert dirty.size_tier == ""
    assert dirty.eta_workload_type == ""
    assert dirty.stage_eta_min_sec == 10.0 and dirty.stage_eta_max_sec == 50.0
    assert dirty.stage_eta_source == ""
    assert dirty.heartbeat_kind == "" and dirty.heartbeat_age_sec is None
    assert [item["title"] for item in dirty.step_checklist] == ["a", "b", "plain string", "prefixed done"]
    assert [item["done"] for item in dirty.step_checklist] == [True, False, False, True]

    good = _task(
        step_done=3,
        step_total=8,
        step_unit="组",
        size_tier="l",
        eta_workload_type="tool",
        stage_eta_min_sec=10,
        stage_eta_max_sec=20,
        stage_eta_source="pace",
        heartbeat_kind="TOOL",
        heartbeat_age_sec=2.5,
    )
    assert good.step_done == 3 and good.step_total == 8 and good.step_unit == "组"
    assert good.size_tier == "L"
    assert good.eta_workload_type == WORKLOAD_TOOL
    assert good.stage_eta_source == "pace"
    assert good.heartbeat_kind == "tool" and good.heartbeat_age_sec == 2.5

    too_many = normalize_checklist_items([f"item-{i}" for i in range(80)])
    assert len(too_many) == 50


def test_parse_step_progress_valid_patterns_and_strict_filters() -> None:
    assert parse_step_progress("正在转码 3/8 组") == (3, 8, "组")
    assert parse_step_progress("第 2/3 组") == (2, 3, "组")
    assert parse_step_progress("已完成 4/10 项") == (4, 10, "项")
    assert parse_step_progress("[5/12]") == (5, 12, "")
    assert parse_step_progress("step 3/6") == (3, 6, "")
    assert parse_step_progress("pytest 5/8 项") == (5, 8, "项")
    assert parse_step_progress("FFmpeg 转码 3/8") == (3, 8, "")
    assert parse_step_progress("0/6 步") == (0, 6, "步")
    assert parse_step_progress("6/6 步") == (6, 6, "步")
    assert parse_step_progress("全部完成 12/12 条") == (12, 12, "条")
    assert parse_step_progress("500 上限 499/500") == (499, 500, "")

    for bad in (
        "2026/12/29 日志归档",
        "日期 12/29 发布",
        "发布于 12/29",
        "16/9 比例适配",
        "分辨率 1920/1080",
        "3840/2160 像素",
        "9/8 已完成",
        "1/1 占用",
        "0/1 步",
        "1/501 步",
        "50% 完成",
        "版本 3/8.5",
        "",
        "没有进度",
    ):
        assert parse_step_progress(bad) is None, bad


def test_parse_blackboard_text_size_tier_and_markdown_checklist() -> None:
    text = (
        "# 项目黑板\n"
        "体量: L\n"
        "## 清单\n"
        "- [x] 梳理迁移清单\n"
        "- [ ] 更新模型字段\n"
        "- [X] 补充专项单测\n"
        "```markdown\n"
        "体量: S\n"
        "- [x] 代码块里的示例不算\n"
        "```\n"
        "size_tier: M\n"
    )
    parsed = parse_blackboard_text(text)
    assert parsed["size_tier"] == "L"
    assert parsed["checklist"] == [
        {"title": "梳理迁移清单", "done": True},
        {"title": "更新模型字段", "done": False},
        {"title": "补充专项单测", "done": True},
    ]

    assert parse_blackboard_text("体量档位：M\n- [ ] only one\n") ["size_tier"] == "M"
    assert parse_blackboard_text("体量档位：M\n- [ ] only one\n")["checklist"] == []
    assert parse_blackboard_text("体量: s\n- [x] a\n- [x] b")["size_tier"] == "S"
    assert parse_blackboard_text("体量: XL")["size_tier"] == ""
    assert parse_blackboard_text("") == {"size_tier": "", "checklist": []}

    long_text = "\n".join(f"line {i}" for i in range(130)) + "\n体量: L\n"
    assert parse_blackboard_text(long_text)["size_tier"] == ""


def test_parse_progress_payload_fields_variants() -> None:
    payload = {
        "step_done": 3,
        "step_total": 8,
        "step_unit": "组",
        "size_tier": "l",
        "workload_type": "tool",
        "heartbeat_at": 1798540205000,
        "workspace": "C:\\workspace\\demo-app",
        "checklist": [
            {"title": "整理素材", "done": True},
            {"title": "转码输出", "done": False},
        ],
    }
    parsed = parse_progress_payload_fields(payload)
    assert parsed["step_done"] == 3 and parsed["step_total"] == 8 and parsed["step_unit"] == "组"
    assert parsed["size_tier"] == "L"
    assert parsed["eta_workload_type"] == WORKLOAD_TOOL
    assert parsed["heartbeat_at"] == pytest.approx(1798540205.0)
    assert parsed["workspace_dir"] == "C:\\workspace\\demo-app"
    assert [i["done"] for i in parsed["step_checklist"]] == [True, False]

    # checklist / steps string arrays derive counts when explicit pair absent.
    from_strings = parse_progress_payload_fields(
        {
            "tier": "M",
            "workload_type": "ai",
            "steps": ["需求分析", "实现方案", "自检交付"],
        }
    )
    assert from_strings["step_done"] == 0 and from_strings["step_total"] == 3
    assert from_strings["step_unit"] == "步"
    assert from_strings["size_tier"] == "M"
    assert from_strings["eta_workload_type"] == WORKLOAD_AI

    partial = parse_progress_payload_fields({"checklist": [{"title": "a", "done": True}]})
    assert "step_total" not in partial and "step_checklist" in partial
    assert parse_progress_payload_fields({"step_done": 9, "step_total": 3}) == {}
    assert parse_progress_payload_fields(None) == {}


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"step_label": "正在执行命令：ffmpeg -i a.mp4 out.mp4", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"step_label": "正在执行命令：pytest -q", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"stage": "批量渲染导出成片", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"step_label": "正在执行命令：pyinstaller build.spec", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"step_label": "正在执行命令：python -m unittest", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"step_label": "正在下载并压缩素材 zip", "step_kind": "tool"}, WORKLOAD_TOOL),
        ({"step_kind": "model", "step_state": "awaiting_model", "step_label": "模型思考中…"}, WORKLOAD_AI),
        ({"step_label": "正在输出分析回复…", "step_kind": "model"}, WORKLOAD_AI),
        ({"is_reviewing": True, "step_kind": "tool", "step_label": "验收核查"}, WORKLOAD_AI),
        ({"is_rework": True, "step_kind": "tool", "step_label": "正在修改文件：app.py"}, WORKLOAD_AI),
        ({"stage": "正在策划实现方案", "step_kind": "tool"}, WORKLOAD_AI),
        ({"step_label": "正在修改文件：app.py", "step_kind": "tool"}, ""),
        (
            {"step_label": "ffmpeg 转码", "step_kind": "tool", "eta_workload_type": WORKLOAD_AI},
            WORKLOAD_AI,
        ),
    ],
)
def test_classify_workload_type_separates_tools_from_ai(kwargs: dict[str, object], expected: str) -> None:
    assert classify_workload_type(_task(**kwargs)) == expected


# ---------------------------------------------------------------------------
# Dynamic pace ETA, size tiers, tool linear vs AI honest intervals
# ---------------------------------------------------------------------------


def test_format_linear_and_interval_helpers() -> None:
    assert format_linear_duration(45) == "~45s"
    assert format_linear_duration(105) == "~1m45s"
    assert format_linear_duration(120) == "~2m"
    assert format_linear_duration(3900) == "~1h05m"
    assert format_linear_duration(3600) == "~1h"
    assert format_interval_range(112.5, 202.5) == "2~4m"
    assert format_interval_range(29, 72) == "1~2m"
    assert format_interval_range(52, 128) == "1~3m"
    assert format_stage_eta_interval("planning", 52, 128, remaining_sec=80) == "策划约 1~3m"
    assert format_stage_eta_interval("executing", 112.5, 202.5, remaining_sec=150) == "约 2~4m"
    assert format_stage_eta_interval("executing", 10, 20, remaining_sec=10) == "即将收尾"
    assert (
        format_stage_eta_linear("executing", 105, step_done=3, step_total=8)
        == "3/8 · 余 ~1m45s"
    )
    assert (
        format_stage_eta_linear("verifying", 45, step_done=5, step_total=8)
        == "自检余 ~45s"
    )
    assert (
        format_stage_eta_linear("verifying", 78, step_done=3, step_total=8)
        == "自检 3/8 · 余 ~1m18s"
    )
    assert format_stage_eta_linear("executing", 120) == "余 ~2m"


def test_dynamic_pace_recalibrates_each_step_and_tool_linear_text() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        store = DurationProfileStore(Path(tmp) / "profile.json")
        three = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=63.0,
            step_done=3,
            step_total=8,
            step_unit="组",
            eta_workload_type=WORKLOAD_TOOL,
        )
        d3 = estimate_stage_eta(three, 1063.0, store)
        assert d3.source == "pace"
        assert d3.workload_type == WORKLOAD_TOOL
        assert d3.eta_seconds == pytest.approx(105.0)
        assert d3.min_seconds == pytest.approx(105.0)
        assert d3.max_seconds == pytest.approx(105.0)
        assert d3.text == "3/8 · 余 ~1m45s"

        # Completing one more step at 68s: 4 steps / 68s => 17s per step, 4 left.
        four = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=68.0,
            step_done=4,
            step_total=8,
            step_unit="组",
            eta_workload_type=WORKLOAD_TOOL,
        )
        d4 = estimate_stage_eta(four, 1068.0, store)
        assert d4.source == "pace"
        assert d4.eta_seconds == pytest.approx(68.0)
        assert d4.text == "4/8 · 余 ~1m08s"
        assert d4.eta_seconds != d3.eta_seconds

        # First step finished very fast: smoothed with prior per-step (240/8=30s).
        first = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=8.0,
            step_done=1,
            step_total=8,
            eta_workload_type=WORKLOAD_TOOL,
        )
        d1 = estimate_stage_eta(first, 1008.0, store)
        expected_step = 0.6 * (8.0 / 1) + 0.4 * (240.0 / 8)
        assert d1.eta_seconds == pytest.approx(7 * expected_step)
        assert d1.source == "pace"
        assert d1.text.startswith("1/8 · 余 ~")

        # Under 5s elapsed: pace not trusted; fallback linear from baseline-elapsed.
        early = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=4.0,
            step_done=3,
            step_total=8,
            eta_workload_type=WORKLOAD_TOOL,
        )
        de = estimate_stage_eta(early, 1004.0, store)
        assert de.source == "prior"
        assert de.eta_seconds == pytest.approx(236.0)
        assert de.text == "3/8 · 余 ~3m56s"

        # All declared steps done -> honest imminent, never fake 100%.
        done = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=80.0,
            step_done=8,
            step_total=8,
            eta_workload_type=WORKLOAD_TOOL,
        )
        dd = estimate_stage_eta(done, 1080.0, store)
        assert dd.text == "即将收尾"
        assert dd.eta_seconds == 0.0
        assert dd.source == "pace"

        # Verifying tool in the last minute omits redundant progress prefix.
        verify = _task(
            workflow_stage="verifying",
            workflow_stage_elapsed_sec=75.0,
            step_done=5,
            step_total=8,
            step_unit="项",
            eta_workload_type=WORKLOAD_TOOL,
        )
        dv = estimate_stage_eta(verify, 1075.0, store)
        assert dv.text == "自检余 ~45s"
        assert dv.eta_seconds == pytest.approx(45.0)


def test_size_tier_scales_baselines_and_ai_interval_is_honest() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        store = DurationProfileStore(Path(tmp) / "profile.json")
        assert SIZE_TIER_MULTIPLIERS == {"S": 0.55, "M": 1.0, "L": 1.85}

        for tier, multiplier in (("S", 0.55), ("M", 1.0), ("L", 1.85)):
            task = _task(
                workflow_stage="planning",
                workflow_stage_elapsed_sec=10.0,
                size_tier=tier,
                eta_workload_type=WORKLOAD_AI,
            )
            display = estimate_stage_eta(task, 1010.0, store)
            assert display.baseline_sec == pytest.approx(90.0 * multiplier)
            assert display.source == "size_tier"
            assert display.workload_type == WORKLOAD_AI
            assert display.max_seconds > display.min_seconds > 0

        planning = _task(
            workflow_stage="planning",
            workflow_stage_elapsed_sec=10.0,
            size_tier="M",
            eta_workload_type=WORKLOAD_AI,
        )
        dp = estimate_stage_eta(planning, 1010.0, store)
        assert dp.text == "策划约 1~3m"
        assert dp.eta_seconds == pytest.approx(80.0)
        assert dp.min_seconds == pytest.approx(0.65 * 80.0)
        assert dp.max_seconds == pytest.approx(1.6 * 80.0)
        assert "s" not in dp.text

        # Pace + checklist narrows the uncertainty to [0.75, 1.35] * mid.
        paced = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=300.0,
            step_done=4,
            step_total=6,
            size_tier="L",
            eta_workload_type=WORKLOAD_AI,
        )
        dn = estimate_stage_eta(paced, 1300.0, store)
        assert dn.source == "pace"
        assert dn.eta_seconds == pytest.approx(150.0)
        assert dn.min_seconds == pytest.approx(0.75 * 150.0)
        assert dn.max_seconds == pytest.approx(1.35 * 150.0)
        assert dn.text == "约 2~4m"

        # Checklist without measured pace narrows and uses checklist source.
        checklist = _task(
            workflow_stage="reworking",
            workflow_stage_elapsed_sec=2.0,
            round_index=2,
            is_rework=True,
            rework_round=2,
            size_tier="M",
            eta_workload_type=WORKLOAD_AI,
            step_checklist=[
                {"title": "a", "done": True},
                {"title": "b", "done": False},
                {"title": "c", "done": False},
                {"title": "d", "done": False},
            ],
        )
        dc = estimate_stage_eta(checklist, 1002.0, store)
        assert dc.source == "checklist"
        assert dc.eta_seconds == pytest.approx(3 * (180.0 / 4))
        assert dc.min_seconds == pytest.approx(0.75 * dc.eta_seconds)
        assert dc.max_seconds == pytest.approx(1.35 * dc.eta_seconds)
        assert dc.text == "返工约 2~4m"

        reviewing = _task(
            workflow_stage="reviewing",
            workflow_stage_elapsed_sec=15.0,
            is_reviewing=True,
            size_tier="M",
            eta_workload_type=WORKLOAD_AI,
        )
        dr = estimate_stage_eta(reviewing, 1015.0, store)
        assert dr.text == "终审约 1~2m"

        # Very short AI remainder still shows an honest 1~2m range or imminent.
        short = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=220.0,
            eta_workload_type=WORKLOAD_AI,
        )
        ds = estimate_stage_eta(short, 1220.0, store)
        assert ds.eta_seconds == pytest.approx(20.0)
        assert ds.text == "约 1~2m"
        imminent = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=230.0,
            eta_workload_type=WORKLOAD_AI,
        )
        di = estimate_stage_eta(imminent, 1230.0, store)
        assert di.text == "即将收尾"

        # Overrun stays honest: no fake countdown or percentage.
        over_tool = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=300.0,
            eta_workload_type=WORKLOAD_TOOL,
        )
        do = estimate_stage_eta(over_tool, 1300.0, store)
        assert do.text == "本阶段已超 +1m"
        assert do.eta_seconds == 0.0
        assert do.overrun_seconds == pytest.approx(60.0)
        over_ai = _task(
            workflow_stage="planning",
            workflow_stage_elapsed_sec=150.0,
            eta_workload_type=WORKLOAD_AI,
        )
        doa = estimate_stage_eta(over_ai, 1150.0, store)
        assert doa.text == "策划已超 +1m"
        assert "%" not in doa.text

        # Legacy v1.4 task without v1.5 signals keeps the exact old phrasing.
        legacy = _task(workflow_stage="planning", workflow_stage_elapsed_sec=25.0)
        dl = estimate_stage_eta(legacy, 1025.0, store)
        assert dl.text == "策划余 ~2m"
        assert dl.min_seconds is None and dl.max_seconds is None
        assert dl.source == ""

        # apply_eta wires min/max/source/workload fields onto TaskItem.
        applied = _task(
            workflow_stage="executing",
            workflow_stage_elapsed_sec=63.0,
            step_done=3,
            step_total=8,
            eta_workload_type=WORKLOAD_TOOL,
            round_started_at=1000.0 - 63.0,
        )
        apply_eta(applied, 1000.0, store)
        assert applied.stage_eta_text == "3/8 · 余 ~1m45s"
        assert applied.stage_eta_min_sec == pytest.approx(105.0)
        assert applied.stage_eta_max_sec == pytest.approx(105.0)
        assert applied.stage_eta_source == "pace"
        assert "%" not in applied.eta_text


# ---------------------------------------------------------------------------
# Live heartbeat formatting, colors & clock refresh
# ---------------------------------------------------------------------------


def test_heartbeat_formatting_rules_and_color_levels() -> None:
    assert format_heartbeat_text("quiet", 0) == "刚刚活跃"
    assert format_heartbeat_text("quiet", 2) == "刚刚活跃"
    assert format_heartbeat_text("output", 2) == "2s 前有输出"
    assert format_heartbeat_text("tool", 3) == "3s 前工具活跃"
    assert format_heartbeat_text("tool", 12) == "12s 前工具活跃"
    assert format_heartbeat_text("thinking", 8) == "8s 前思考中"
    assert format_heartbeat_text("output", 120) == "2m 前有输出"
    assert format_heartbeat_text("tool", 180) == "3m 前活跃"
    assert format_heartbeat_text("quiet", 95) == "95s 前活跃"
    assert format_heartbeat_text("quiet", 180) == "3m 前活跃"
    assert format_heartbeat_text("output", 600) == "10m+ 无新输出"
    assert format_heartbeat_text("tool", 900) == "10m+ 无新输出"
    assert format_heartbeat_text("thinking", 125) == "2m 前思考中"
    assert format_heartbeat_text("bogus", -5) == "刚刚活跃"

    assert heartbeat_color_level(0) == "fresh"
    assert heartbeat_color_level(14.9) == "fresh"
    assert heartbeat_color_level(15) == "soft"
    assert heartbeat_color_level(59.9) == "soft"
    assert heartbeat_color_level(60) == "amber"
    assert heartbeat_color_level(179.9) == "amber"
    assert heartbeat_color_level(180) == "amber"
    assert heartbeat_color_level(180.1) == "alert"
    assert HEARTBEAT_LEVEL_COLORS["fresh"].name().lower() == "#34d399"
    assert HEARTBEAT_LEVEL_COLORS["amber"].name().lower() == "#fbbf24"


def test_panel_heartbeat_refreshes_live_on_clock_tick(qapp, monkeypatch) -> None:
    task = _task(
        id="hb-live",
        step_kind="tool",
        step_label="正在执行命令：pytest -q",
        step_source="journal",
        step_started_at=995.0,
        last_heartbeat_at=1000.0,
        heartbeat_kind="tool",
        heartbeat_age_sec=0.0,
        last_activity_at=1000.0,
    )
    snap = Snapshot(tasks=[task], refreshed_at=1000.0, source="demo")
    panel = FloatingPanel(snap, pinned=True, preview_time=None)
    panel._now = 1002.0
    text, color, age = panel._heartbeat_view(task)
    assert text == "2s 前工具活跃"
    assert color.name().lower() == "#34d399"
    assert age == pytest.approx(2.0)

    panel._now = 1015.0
    text, color, _age = panel._heartbeat_view(task)
    assert text == "15s 前工具活跃"
    assert color.name().lower() == "#38bdf8"

    panel._now = 1060.0
    text, color, _age = panel._heartbeat_view(task)
    assert color.name().lower() == "#fbbf24"

    panel._now = 1180.0
    text, color, _age = panel._heartbeat_view(task)
    assert text == "3m 前活跃"
    assert color.name().lower() == "#fbbf24"
    panel._now = 1181.0
    _text, color, _age = panel._heartbeat_view(task)
    assert color.name().lower() == "#fb923c"

    panel._now = 1600.0
    text, color, _age = panel._heartbeat_view(task)
    assert text == "10m+ 无新输出"

    # 500ms clock tick updates _now and heartbeat view; same-second ticks skip repaint.
    import orca_progress_tray.floating_window as fw

    panel._now = 1000.0
    panel._last_clock_second = None
    monkeypatch.setattr(fw.time, "time", lambda: 1002.4)
    panel._on_clock_tick()
    assert panel._now == pytest.approx(1002.4)
    assert panel._heartbeat_view(task)[0] == "2s 前工具活跃"
    monkeypatch.setattr(fw.time, "time", lambda: 1015.0)
    panel._on_clock_tick()
    assert panel._heartbeat_view(task)[0] == "15s 前工具活跃"
    assert panel._heartbeat_view(task)[1].name().lower() == "#38bdf8"
    panel._preview_time = 1000.0  # preview panels stay frozen
    monkeypatch.setattr(fw.time, "time", lambda: 1200.0)
    panel._on_clock_tick()
    assert panel._now == pytest.approx(1015.0)


# ---------------------------------------------------------------------------
# Collector integration: progress JSON, blackboard cache, heartbeat, zero SQL
# ---------------------------------------------------------------------------


def test_collector_progress_json_v15_fields_and_heartbeat(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "v15-json",
        1,
        "coder-id",
        "批量渲染导出 8 组素材",
        "working",
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 2_000,
    )
    env.write_progress(
        "v15-json.json",
        {
            "id": "v15-json",
            "title": "批量渲染导出 8 组素材",
            "stage": "FFmpeg 转码输出中",
            "updated_at": env.now - 2,
            "step_done": 3,
            "step_total": 8,
            "step_unit": "组",
            "size_tier": "L",
            "workload_type": "tool",
            "heartbeat_at": env.now - 2,
            "checklist": [
                {"title": "整理素材", "done": True},
                {"title": "转码输出", "done": False},
            ],
        },
    )
    snapshot = env.collector().collect()
    assert snapshot.errors == []
    task = next(item for item in snapshot.tasks if item.id == "v15-json")
    assert task.step_done == 3 and task.step_total == 8 and task.step_unit == "组"
    assert task.size_tier == "L"
    assert task.eta_workload_type == WORKLOAD_TOOL
    assert [i["title"] for i in task.step_checklist] == ["整理素材", "转码输出"]
    assert task.last_heartbeat_at == pytest.approx(env.now - 2)
    assert task.heartbeat_age_sec == pytest.approx(2.0, abs=0.1)
    assert task.heartbeat_kind == "output"
    assert task.heartbeat_text == "2s 前有输出"
    assert task.workflow_stage == "executing"
    assert "余" in task.stage_eta_text
    assert task.stage_eta_source in ("checklist", "size_tier", "prior", "ema")
    assert task.stage_eta_min_sec is not None and task.stage_eta_max_sec is not None


def test_collector_string_steps_array_and_tool_step_heartbeat(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "v15-steps",
        2,
        "coder-id",
        "本地进度清单任务",
        "working",
        last_activity_ms=env.now_ms - 2_000,
    )
    env.write_progress(
        "v15-steps.json",
        {
            "id": "v15-steps",
            "title": "本地进度清单任务",
            "updated_at": env.now - 2,
            "steps": ["需求分析", "实现落地", "回归自检"],
        },
    )
    env.add_item(
        "v15-tool",
        3,
        "coder-id",
        "运行转码批次任务",
        "working",
        last_activity_ms=env.now_ms - 2_000,
    )
    env.link_dispatch("v15-tool", "ctx-v15")
    env.add_worker(
        "ctx-v15",
        origin_ref="bot-item:v15-tool",
        assignee_session_id="sess-v15",
    )
    env.add_session(
        "sess-v15",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 2_000,
                "payload": tool_call_payload(
                    "shell",
                    input={"command": "ffmpeg -i demo.mp4 out.mp4"},
                    state="running",
                ),
            }
        ],
    )
    collector = env.collector()
    snapshot = collector.collect()
    assert snapshot.errors == []
    by_id = {t.id: t for t in snapshot.tasks}

    listed = by_id["v15-steps"]
    assert listed.step_done == 0 and listed.step_total == 3 and listed.step_unit == "步"
    assert [i["done"] for i in listed.step_checklist] == [False, False, False]

    tool = by_id["v15-tool"]
    assert tool.last_heartbeat_at == pytest.approx(env.now - 2, abs=0.2)
    assert tool.heartbeat_kind == "tool"
    assert tool.heartbeat_text == "2s 前工具活跃"
    assert tool.eta_workload_type == WORKLOAD_TOOL
    # Tool has no declared step counts: linear estimate still avoids "本阶段余".
    assert "余 ~" in tool.stage_eta_text
    assert tool.stage_eta_source == "prior" or tool.stage_eta_source == "ema"


def test_collector_blackboard_lightweight_read_cache_and_bounds(fake_orca: FakeOrca) -> None:
    env = fake_orca
    workspace = env.root / "workspace-demo"
    logs = workspace / "_logs"
    logs.mkdir(parents=True)
    blackboard = logs / "blackboard.md"
    blackboard.write_text(
        "# 黑板\n体量: S\n- [x] 已做一\n- [ ] 待做二\n- [ ] 待做三\n",
        encoding="utf-8",
    )
    env.add_item(
        "v15-bb",
        1,
        "coder-id",
        "黑板联动步骤任务",
        "working",
        last_activity_ms=env.now_ms - 3_000,
    )
    env.write_progress(
        "v15-bb.json",
        {
            "id": "v15-bb",
            "title": "黑板联动步骤任务",
            "updated_at": env.now - 3,
            "workspace": str(workspace),
        },
    )
    collector = env.collector()
    first = collector.collect()
    task = next(t for t in first.tasks if t.id == "v15-bb")
    assert task.size_tier == "S"
    assert task.step_done == 1 and task.step_total == 3 and task.step_unit == "步"
    assert [i["title"] for i in task.step_checklist] == ["已做一", "待做二", "待做三"]
    assert task.step_checklist[0]["done"] is True
    assert len(collector._blackboard_cache) == 1
    cache_key = next(iter(collector._blackboard_cache))
    assert cache_key[0] == str(blackboard)
    assert cache_key[1] == blackboard.stat().st_mtime_ns
    assert cache_key[2] == blackboard.stat().st_size

    # Second collect reuses the cache entry keyed by (path, mtime_ns, size).
    second = collector.collect()
    assert len(collector._blackboard_cache) == 1
    task2 = next(t for t in second.tasks if t.id == "v15-bb")
    assert task2.size_tier == "S"

    # File change invalidates by mtime/size and picks up the new tier/checklist.
    blackboard.write_text(
        "# 黑板\n体量: L\n- [x] A\n- [x] B\n- [ ] C\n- [ ] D\n",
        encoding="utf-8",
    )
    stat = blackboard.stat()
    os.utime(blackboard, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000))
    third = collector.collect()
    task3 = next(t for t in third.tasks if t.id == "v15-bb")
    assert task3.size_tier == "L"
    assert task3.step_done == 2 and task3.step_total == 4
    assert len(collector._blackboard_cache) == 2

    # Bounded eviction: cache never grows beyond the configured maximum.
    collector._max_blackboard_cache = 2
    for index in range(4):
        extra_ws = env.root / f"ws-bound-{index}"
        (extra_ws / "_logs").mkdir(parents=True)
        (extra_ws / "_logs" / "blackboard.md").write_text(
            f"体量: M\n- [x] a{index}\n- [ ] b{index}\n", encoding="utf-8"
        )
        parsed = collector._read_blackboard_for_task(
            TaskItem(id=f"bb-{index}", title="t", workspace_dir=str(extra_ws))
        )
        assert parsed["size_tier"] == "M"
        assert len(collector._blackboard_cache) <= 2

    # 16KB / 120-line head only: tier declared after the cap is ignored.
    bounded_ws = env.root / "ws-bound-big"
    (bounded_ws / "_logs").mkdir(parents=True)
    (bounded_ws / "_logs" / "blackboard.md").write_text(
        ("x" * 300 + "\n") * 130 + "体量: S\n- [x] nope\n- [ ] nope\n",
        encoding="utf-8",
    )
    collector._max_blackboard_cache = 32
    parsed_big = collector._read_blackboard_for_task(
        TaskItem(id="bb-big", title="t", workspace_dir=str(bounded_ws))
    )
    assert parsed_big["size_tier"] == ""
    assert parsed_big["checklist"] == []


def test_collector_blackboard_via_step_detail_workspace_and_no_extra_sql(
    fake_orca: FakeOrca, monkeypatch
) -> None:
    env = fake_orca
    workspace = env.root / "workspace-stepped"
    (workspace / "_logs").mkdir(parents=True)
    (workspace / "_logs" / "blackboard.md").write_text(
        "体量档位：M\n- [ ] 第一步\n- [ ] 第二步\n", encoding="utf-8"
    )
    env.add_item(
        "v15-stepbb",
        1,
        "coder-id",
        "步骤详情联动黑板任务",
        "working",
        last_activity_ms=env.now_ms - 2_000,
    )
    env.link_dispatch("v15-stepbb", "ctx-stepbb")
    env.add_worker(
        "ctx-stepbb",
        origin_ref="bot-item:v15-stepbb",
        assignee_session_id="sess-stepbb",
    )
    env.add_session(
        "sess-stepbb",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 2_000,
                "payload": tool_call_payload(
                    "edit",
                    input={"filePath": str(workspace / "src" / "app.py")},
                    state="running",
                ),
            }
        ],
    )
    opens: list[str] = []
    real_open = collector_module._connect_ro

    def traced_open(path):
        opens.append(Path(str(path)).name)
        return real_open(path)

    monkeypatch.setattr(collector_module, "_connect_ro", traced_open)
    collector = env.collector()
    snapshot = collector.collect()
    assert snapshot.errors == []
    task = next(t for t in snapshot.tasks if t.id == "v15-stepbb")
    assert task.size_tier == "M"
    assert task.step_total == 2 and task.step_done == 0
    assert task.last_heartbeat_at is not None
    assert task.heartbeat_text in ("2s 前工具活跃", "3s 前工具活跃")
    # Opening budget stays exactly 3 read-only databases; blackboard adds 0 SQL.
    assert len(opens) == 3
    assert sorted(opens) == [
        "agent-session-domain.db",
        "bot-items.sqlite",
        "orchestration.db",
    ]


# ---------------------------------------------------------------------------
# UI rendering, tooltips & v1.5 offscreen collage
# ---------------------------------------------------------------------------


def test_v15_demo_snapshot_has_six_scenarios_and_expected_texts() -> None:
    snap = build_v15_demo_snapshot()
    assert len(snap.tasks) == 6
    assert [t.id for t in snap.tasks] == [
        "v15-ffmpeg",
        "v15-planning",
        "v15-checklist",
        "v15-verifying",
        "v15-reviewing",
        "v15-reworking",
    ]
    assert [t.stage_eta_text for t in snap.tasks] == [
        "3/8 · 余 ~1m45s",
        "策划约 1~3m",
        "约 2~4m",
        "自检余 ~45s",
        "终审约 1~2m",
        "返工约 2~4m",
    ]
    assert [t.heartbeat_text for t in snap.tasks] == [
        "2s 前工具活跃",
        "4s 前有输出",
        "5s 前工具活跃",
        "3s 前工具活跃",
        "2s 前有输出",
        "95s 前活跃",
    ]
    assert [t.workflow_stage for t in snap.tasks] == [
        "executing",
        "planning",
        "executing",
        "verifying",
        "reviewing",
        "reworking",
    ]
    assert [t.size_tier for t in snap.tasks] == ["M", "M", "L", "M", "M", "M"]
    assert [t.stage_eta_source for t in snap.tasks] == [
        "pace",
        "size_tier",
        "pace",
        "pace",
        "size_tier",
        "size_tier",
    ]
    assert snap.tasks[0].eta_workload_type == WORKLOAD_TOOL
    assert snap.tasks[1].eta_workload_type == WORKLOAD_AI
    assert len(snap.tasks[2].step_checklist) == 6
    assert snap.tasks[2].step_done == 4 and snap.tasks[2].step_total == 6
    assert snap.tasks[3].step_done == 5 and snap.tasks[3].step_unit == "项"
    assert snap.tasks[5].is_rework is True and snap.tasks[5].rework_round == 2
    assert CARD_H >= 134


def test_floating_panel_v15_badges_heartbeat_tooltip_and_no_overlap(qapp) -> None:
    snap = build_v15_demo_snapshot()
    panel = FloatingPanel(snap, pinned=True, preview_time=snap.refreshed_at, max_height=1200)
    image = panel.render_image(2.0)
    assert image.width() == PANEL_WIDTH * 2
    assert image.height() == panel.height() * 2
    assert len(panel._title_tooltip_rects) == 6
    assert len(panel._size_badge_rects) == 6
    assert len(panel._progress_badge_rects) == 3
    assert len(panel._heartbeat_rects) == 6

    # No badge/heartbeat rect leaves the panel or overlaps another badge.
    rects = [r for r, _ in panel._size_badge_rects] + [r for r, _ in panel._progress_badge_rects]
    for rect in rects + [r for r, _ in panel._heartbeat_rects]:
        assert rect.left() >= 0.0 and rect.right() <= PANEL_WIDTH
        assert rect.width() > 0 and rect.height() > 0
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            assert not rects[i].intersects(rects[j]), (rects[i], rects[j])

    # Heartbeat view colors and texts follow the preview timestamp.
    hb_texts = [panel._heartbeat_view(task)[0] for task in snap.tasks]
    assert hb_texts == [
        "2s 前工具活跃",
        "4s 前有输出",
        "5s 前工具活跃",
        "3s 前工具活跃",
        "2s 前有输出",
        "95s 前活跃",
    ]
    assert panel._heartbeat_view(snap.tasks[0])[1].name().lower() == "#34d399"
    assert panel._heartbeat_view(snap.tasks[5])[1].name().lower() == "#fbbf24"
    assert panel._has_flow_bars() is True

    # Progress badge hover and title hover both expose checklist state.
    prog_rect, prog_task = next(
        (rect, task) for rect, task in panel._progress_badge_rects if task.id == "v15-checklist"
    )
    prog_tip = panel._tooltip_at(prog_rect.center())
    assert "体量档位：L" in prog_tip
    assert "子项进度：4/6 步" in prog_tip
    assert "步骤清单（4/6）" in prog_tip
    assert "☑ 梳理迁移清单" in prog_tip
    assert "☐ 全量回归验收" in prog_tip

    title_rect, title_task = next(
        (rect, task) for rect, task in panel._title_tooltip_rects if task.id == "v15-checklist"
    )
    title_tip = panel._tooltip_at(title_rect.center())
    assert "流程环节：正在执行 · 约 2~4m" in title_tip
    assert "步骤清单（4/6）" in title_tip
    assert "☐ 更新文档与示例" in title_tip

    hb_rect, _hb_task = panel._heartbeat_rects[0]
    hb_tip = panel._tooltip_at(hb_rect.center())
    assert "活体心跳：2s 前工具活跃" in hb_tip


def test_offscreen_v15_grab_collage_is_bounded_jpeg(qapp, tmp_path: Path) -> None:
    snap = build_v15_demo_snapshot()
    out = render_v1_5_stages(tmp_path / "v1.5_preview.jpg", snap, generated_at=snap.refreshed_at)
    assert out.exists()
    with Image.open(out) as img:
        assert img.format == "JPEG"
        assert 368 <= img.width <= 1280
        assert img.width == 1168
        assert img.height == 532
    assert out.stat().st_size > 30_000

    asset = Path(__file__).resolve().parents[1] / "assets" / "preview" / "preview_v1_5_stages.jpg"
    assert asset.is_file()
    with Image.open(asset) as img:
        assert img.format == "JPEG"
        assert img.width == 1168 and img.width <= 1280
        assert img.height == 532
