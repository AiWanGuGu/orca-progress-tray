from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from orca_progress_tray.collector import STALL_PREFIX
from orca_progress_tray.eta import (
    CATEGORY_BASELINES,
    CATEGORY_KEYS,
    DurationProfileStore,
    apply_eta,
    classify_task,
    compact_remaining,
    evaluate_task_eta,
    format_eta,
    format_eta_phrase,
)
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus

from conftest import FakeOrca, utc_db


# ---------------------------------------------------------------------------
# Classification & formatting
# ---------------------------------------------------------------------------


def test_cold_start_baselines_and_task_classification() -> None:
    assert CATEGORY_BASELINES == {
        "script_doc": 210.0,
        "code_dev": 540.0,
        "research_edit": 810.0,
        "review": 105.0,
        "general": 420.0,
    }

    cases = [
        ("1:1 复刻商业 Invoice（Word + PDF）", "代码开发", "script_doc"),
        ("整理会议纪要并润色汇报总结", "Boss", "script_doc"),
        ("短视频分镜脚本精简", "视频剪辑", "script_doc"),
        ("补一份项目周报表格 PPT", "Boss", "script_doc"),
        ("编写部署脚本工程并补充 CI", "Boss", "code_dev"),
        ("修复悬浮窗 4K 显示 Bug", "社媒运营", "code_dev"),
        ("API 插件重构与自动化测试", "Boss", "code_dev"),
        ("随便做点事情", "代码开发", "code_dev"),
        ("搜集 20 条参考视频并核验素材", "代码开发", "research_edit"),
        ("达芬奇时间线调色与混音", "视频剪辑", "research_edit"),
        ("批量剪辑并套底交付", "Boss", "research_edit"),
        ("日常事务", "视频剪辑", "research_edit"),
        ("日常事务", "社媒运营", "research_edit"),
        ("日常事务", "Boss", "general"),
        ("", "Boss", "general"),
    ]
    for title, bot, expected in cases:
        assert classify_task(title, bot) == expected, f"{title!r} / {bot!r}"


def test_format_eta_rules_and_phrases() -> None:
    assert format_eta(None) == "不足 1 分钟"
    assert format_eta(-30) == "不足 1 分钟"
    assert format_eta(0) == "不足 1 分钟"
    assert format_eta(30) == "不足 1 分钟"
    assert format_eta(44.9) == "不足 1 分钟"
    assert format_eta(45) == "约 1 分钟"
    assert format_eta(60) == "约 1 分钟"
    assert format_eta(89.9) == "约 1 分钟"
    assert format_eta(90) == "约 2 分钟"
    assert format_eta(150) == "约 3 分钟"  # 2.5 minutes rounds half-up
    assert format_eta(180) == "约 3 分钟"
    assert format_eta(3540) == "约 59 分钟"
    assert format_eta(3570) == "约 1 小时"  # 59.5 rounds up to 60 minutes → 1 hour
    assert format_eta(3600) == "约 1 小时"
    assert format_eta(3660) == "约 1 小时 1 分钟"
    assert format_eta(5400) == "约 1 小时 30 分钟"
    assert format_eta_phrase(180) == "预计还需约 3 分钟"
    assert format_eta_phrase(30) == "预计还需不足 1 分钟"
    assert format_eta_phrase(60) == "预计还需约 1 分钟"
    assert compact_remaining(180) == "约剩 3 分钟"
    assert compact_remaining(30) == "约剩不到 1 分钟"
    assert compact_remaining(60) == "约剩 1 分钟"
    assert compact_remaining(5400) == "约剩 1 小时 30 分钟"
    assert compact_remaining(None) == "约剩 --"


# ---------------------------------------------------------------------------
# DurationProfileStore
# ---------------------------------------------------------------------------


def test_profile_store_defaults_lazy_write_ema_dedupe_and_reload(tmp_path: Path) -> None:
    path = tmp_path / "duration_profile.json"
    store = DurationProfileStore(path)
    assert path.exists() is False  # no write until a valid new sample
    assert store.alpha == 0.3
    for key in CATEGORY_KEYS:
        assert store.get_estimate_seconds(key) == CATEGORY_BASELINES[key]
        assert store.get_sample_count(key) == 0

    # First sample: old=540, no clamp, new = 0.3*300 + 0.7*540 = 468.0
    assert store.record_completion("item:t1", "code_dev", 300.0) is True
    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["version"] == 3
    assert payload["alpha"] == 0.3
    assert payload["seen_ids"] == ["item:t1"]
    assert set(payload["categories"]) == set(CATEGORY_KEYS)
    assert payload["categories"]["code_dev"] == {
        "ema_seconds": 468.0,
        "sample_count": 1,
        "baseline_seconds": 540.0,
        "samples": [300.0],
    }
    assert not (tmp_path / "duration_profile.json.tmp").exists()

    # Reload from disk.
    store2 = DurationProfileStore(path)
    assert store2.get_estimate_seconds("code_dev") == 468.0
    assert store2.get_sample_count("code_dev") == 1
    assert store2.is_seen("item:t1") is True
    assert store2.is_seen("item:unknown") is False

    # Duplicate id: rejected, no change, no disk write.
    before = path.read_bytes()
    mtime_before = path.stat().st_mtime_ns
    assert store2.record_completion("item:t1", "code_dev", 600.0) is False
    assert store2.get_estimate_seconds("code_dev") == 468.0
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == mtime_before

    # Second sample: no clamp, new = 0.3*600 + 0.7*468 = 507.6
    assert store2.record_completion("item:t2", "code_dev", 600.0) is True
    assert store2.get_estimate_seconds("code_dev") == pytest.approx(507.6)
    assert store2.get_sample_count("code_dev") == 2
    assert store2.get_samples("code_dev") == [300.0, 600.0]

    # Extreme samples are no longer EMA-clamped (that distorted percentiles):
    # they are stored raw and winsorized only when computing reference quantiles.
    assert store2.record_completion("item:t3", "code_dev", 14400.0) is True
    assert store2.get_estimate_seconds("code_dev") == pytest.approx(4675.32)
    assert store2.record_completion("item:t4", "code_dev", 15.0) is True
    assert store2.get_estimate_seconds("code_dev") == pytest.approx(3277.224)
    assert store2.get_sample_count("code_dev") == 4
    # Other categories stay at cold-start baselines.
    assert store2.get_estimate_seconds("script_doc") == 210.0
    assert store2.get_estimate_seconds("research_edit") == 810.0
    assert store2.get_estimate_seconds("general") == 420.0

    # Invalid samples are filtered: no EMA change, no seen id, no write.
    before = path.read_bytes()
    for index, bad in enumerate([14.999, 14400.001, 5, 20000, float("nan"), float("inf"), "oops", None]):
        assert store2.record_completion(f"bad-{index}", "code_dev", bad) is False
    assert store2.get_estimate_seconds("code_dev") == pytest.approx(3277.224)
    assert store2.get_sample_count("code_dev") == 4
    assert store2.is_seen("bad-0") is False
    assert path.read_bytes() == before


def test_profile_store_batch_persist_trim_seen_and_ensure_file(tmp_path: Path, monkeypatch) -> None:
    # persist=False batches writes; save() is a no-op when clean.
    path = tmp_path / "batch.json"
    store = DurationProfileStore(path)
    assert store.record_completion("id-1", "general", 420.0, persist=False) is True
    assert not path.exists()
    assert store.dirty is True
    assert store.save() is True
    assert path.exists()
    assert store.dirty is False
    assert store.save() is False

    # seen_ids is capped at 500, dropping the oldest entries.
    trim_path = tmp_path / "trim.json"
    trim = DurationProfileStore(trim_path)
    for i in range(505):
        assert trim.record_completion(f"id-{i}", "general", 420.0, persist=False) is True
    assert trim.save() is True
    payload = json.loads(trim_path.read_text(encoding="utf-8"))
    assert len(payload["seen_ids"]) == 500
    assert payload["seen_ids"][0] == "id-5"
    assert payload["seen_ids"][-1] == "id-504"
    reloaded = DurationProfileStore(trim_path)
    assert len(reloaded.seen_ids) == 500
    assert reloaded.is_seen("id-0") is False
    assert reloaded.is_seen("id-5") is True
    assert reloaded.is_seen("id-504") is True

    # ensure_file creates cold-start defaults once when missing.
    ensure_path = tmp_path / "fresh" / "duration_profile.json"
    fresh = DurationProfileStore(ensure_path)
    assert fresh.ensure_file() is True
    assert ensure_path.exists()
    data = json.loads(ensure_path.read_text(encoding="utf-8"))
    assert data["version"] == 3 and data["alpha"] == 0.3
    assert data["seen_ids"] == []
    assert data["categories"]["code_dev"]["ema_seconds"] == 540.0
    assert data["categories"]["code_dev"]["samples"] == []
    assert data["categories"]["script_doc"]["sample_count"] == 0
    assert fresh.ensure_file() is False

    # Corrupt profile falls back to cold-start defaults without raising.
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{ not valid json", encoding="utf-8")
    fallback = DurationProfileStore(corrupt)
    assert fallback.get_estimate_seconds("code_dev") == 540.0
    assert fallback.get_sample_count("code_dev") == 0

    # Exponential moving average with a custom alpha and file-based alpha reload.
    custom_path = tmp_path / "custom.json"
    custom = DurationProfileStore(custom_path, alpha=0.5)
    assert custom.record_completion("c1", "code_dev", 300.0) is True
    assert custom.get_estimate_seconds("code_dev") == pytest.approx(420.0)  # .5*300 + .5*540
    reloaded_custom = DurationProfileStore(custom_path)
    assert reloaded_custom.alpha == 0.5
    assert reloaded_custom.record_completion("c2", "code_dev", 420.0) is True
    assert reloaded_custom.get_estimate_seconds("code_dev") == pytest.approx(420.0)

    # Environment override vs explicit constructor path.
    env_path = tmp_path / "env-profile.json"
    monkeypatch.setenv("ORCA_DURATION_PROFILE_PATH", str(env_path))
    from_env = DurationProfileStore()
    assert from_env.path == env_path
    assert from_env.ensure_file() is True and env_path.exists()
    explicit = DurationProfileStore(tmp_path / "explicit.json")
    assert explicit.path == tmp_path / "explicit.json"


def test_collector_records_completed_items_and_workers_only_when_new(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Active code_dev task (will use the freshly updated EMA of 468s in the same collect).
    env.add_item(
        "active-code",
        10,
        "coder-id",
        "开发托盘进度功能",
        "working",
        created_ms=env.now_ms - 300_000,
        last_activity_ms=env.now_ms - 5_000,
    )
    # Done item: 180s script_doc.
    env.add_item(
        "done-doc",
        1,
        "boss-id",
        "整理会议纪要与润色汇报",
        "done",
        created_ms=env.now_ms - 400_000,
        last_activity_ms=env.now_ms - 220_000,
        updated_ms=env.now_ms - 220_000,
        closed_at_ms=env.now_ms - 220_000,
    )
    # Done item #2: 200s script_doc, same origin as the succeeded worker below (dedupe).
    env.add_item(
        "done-doc2",
        2,
        "boss-id",
        "润色产品文案文档",
        "done",
        created_ms=env.now_ms - 300_000,
        last_activity_ms=env.now_ms - 100_000,
        updated_ms=env.now_ms - 100_000,
        closed_at_ms=env.now_ms - 100_000,
    )
    env.add_worker(
        "ctx_doc2",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：润色产品文案文档",
        dispatched_at=utc_db(env.now - 300),
        wd_created_at=utc_db(env.now - 300),
        completed_at=utc_db(env.now - 100),
        origin_ref="bot-item:done-doc2",
    )
    # Succeeded worker: 300s code_dev, no origin item.
    env.add_worker(
        "ctx_done",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：修复托盘悬浮窗 Bug",
        dispatched_at=utc_db(env.now - 500),
        wd_created_at=utc_db(env.now - 500),
        completed_at=utc_db(env.now - 200),
        origin_ref=None,
        creator_session_id="chat-coder",
    )
    # Invalid short sample (5s) must be filtered.
    env.add_item(
        "done-short",
        3,
        "boss-id",
        "一闪而过的文档任务",
        "done",
        created_ms=env.now_ms - 20_000,
        last_activity_ms=env.now_ms - 15_000,
        closed_at_ms=env.now_ms - 15_000,
    )
    env.add_worker(
        "ctx_doc2_dup",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：润色产品文案文档",
        dispatched_at=utc_db(env.now - 300),
        wd_created_at=utc_db(env.now - 300),
        completed_at=utc_db(env.now - 100),
        origin_ref="bot-item:done-doc2",
    )
    profile_path = env.root / "duration_profile.json"
    collector = env.collector()
    snapshot = collector.collect()
    assert profile_path.exists()
    payload = json.loads(profile_path.read_text(encoding="utf-8"))

    # Pure-direct done-doc: 180s → 0.3*180 + 0.7*210 = 201.0
    # done-doc2 is skipped (it dispatched workers); each succeeded dispatch is
    # its own clean round sample: ctx_doc2 200s → 200.7, ctx_doc2_dup 200s → 200.49.
    assert payload["categories"]["script_doc"]["ema_seconds"] == pytest.approx(200.49)
    assert payload["categories"]["script_doc"]["sample_count"] == 3
    # ctx_done: 300s code_dev → 0.3*300 + 0.7*540 = 468.0
    assert payload["categories"]["code_dev"]["ema_seconds"] == pytest.approx(468.0)
    assert payload["categories"]["code_dev"]["sample_count"] == 1
    assert payload["categories"]["research_edit"]["sample_count"] == 0
    assert payload["categories"]["general"]["sample_count"] == 0
    # Multi-round items are never booked as item:<uid>; invalid done-short is skipped.
    assert payload["seen_ids"][0] == "item:done-doc"
    assert set(payload["seen_ids"][1:]) == {"round:ctx_doc2", "round:ctx_doc2_dup", "round:ctx_done"}
    assert "item:done-doc2" not in payload["seen_ids"]

    # The active code_dev card stays honest: only 1 sample (<8) → elapsed_only.
    active = next(task for task in snapshot.tasks if task.id == "active-code")
    assert active.task_category == "code_dev"
    assert active.progress_mode == "elapsed_only"
    assert active.progress_percent is None
    assert active.eta_seconds is None
    assert active.estimated_total_seconds is None
    assert active.ref_sample_count == 1
    assert active.eta_text == "已用 05:00 · 样本不足，暂不估算"

    # Second collect with no new completions must not rewrite the profile.
    before = profile_path.read_bytes()
    mtime_before = profile_path.stat().st_mtime_ns
    snapshot_again = collector.collect()
    assert profile_path.read_bytes() == before
    assert profile_path.stat().st_mtime_ns == mtime_before
    again_active = next(task for task in snapshot_again.tasks if task.id == "active-code")
    assert again_active.eta_text == "已用 05:00 · 样本不足，暂不估算"

    # A brand-new completion is appended and persisted on the next collect.
    env.add_worker(
        "ctx_new",
        wd_state="succeeded",
        dc_status="completed",
        task_title="任务书：重构代码模块",
        dispatched_at=utc_db(env.now - 160),
        wd_created_at=utc_db(env.now - 160),
        completed_at=utc_db(env.now - 100),
    )
    collector.collect()
    payload2 = json.loads(profile_path.read_text(encoding="utf-8"))
    # No EMA clamp: 0.3*60 + 0.7*468 = 345.6
    assert payload2["categories"]["code_dev"]["ema_seconds"] == pytest.approx(345.6)
    assert payload2["categories"]["code_dev"]["sample_count"] == 2
    assert payload2["categories"]["code_dev"]["samples"] == [300.0, 60.0]
    assert "round:ctx_new" in payload2["seen_ids"]


# ---------------------------------------------------------------------------
# Measured (layer 1) and estimated (layer 2) evaluation
# ---------------------------------------------------------------------------


def test_measured_mode_explicit_eta_rate_eta_and_edge_cases(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")
    now = 10_000.0

    # Explicit eta_seconds wins over the rate formula.
    explicit = TaskItem(
        id="m-explicit",
        title="开发托盘任务",
        percent=68.0,
        progress_eta_seconds=240.0,
        started_at=now - 100.0,
    )
    apply_eta(explicit, now, store)
    assert explicit.task_category == "code_dev"
    assert explicit.progress_mode == "measured"
    assert explicit.progress_percent == 68.0
    assert explicit.eta_seconds == pytest.approx(240.0)
    assert explicit.eta_text == "实测 68% · 预计还需约 4 分钟"
    assert explicit.overrun_seconds is None
    assert explicit.estimated_total_seconds is None

    # Rate-based eta: 50% done after 120s → 120s left.
    rate = TaskItem(id="m-rate", title="整理会议纪要文档", percent=50.0, started_at=now - 120.0)
    apply_eta(rate, now, store)
    assert rate.task_category == "script_doc"
    assert rate.progress_mode == "measured"
    assert rate.eta_seconds == pytest.approx(120.0)
    assert rate.eta_text == "实测 50% · 预计还需约 2 分钟"

    # 100% → imminent.
    done = TaskItem(id="m-100", title="任意任务", percent=100.0, started_at=now - 50.0)
    apply_eta(done, now, store)
    assert done.progress_mode == "measured"
    assert done.progress_percent == 100.0
    assert done.eta_seconds == 0.0
    assert done.eta_text == "实测 100% · 即将完成"

    # 0% can't compute an ETA → calculating text.
    zero = TaskItem(id="m-zero", title="任意任务", percent=0.0, started_at=now - 50.0)
    apply_eta(zero, now, store)
    assert zero.progress_mode == "measured"
    assert zero.progress_percent == 0.0
    assert zero.eta_seconds is None
    assert zero.eta_text == "实测 0%"

    # Just started (elapsed == 0) → measured percent only, no fake countdown.
    fresh = TaskItem(id="m-fresh", title="任意任务", percent=30.0, started_at=now)
    apply_eta(fresh, now, store)
    assert fresh.eta_seconds is None
    assert fresh.eta_text == "实测 30%"

    # Measured eta above 10 minutes is not shown as a countdown (honest rule).
    long_eta = TaskItem(
        id="m-long", title="任意任务", percent=20.0, progress_eta_seconds=1500.0, started_at=now - 100.0
    )
    apply_eta(long_eta, now, store)
    assert long_eta.progress_mode == "measured"
    assert long_eta.progress_percent == 20.0
    assert long_eta.eta_seconds is None
    assert long_eta.eta_text == "实测 20%"
    assert "预计还需" not in long_eta.eta_text

    # Explicit eta below 45s → natural "不足 1 分钟".
    short = TaskItem(
        id="m-short", title="任意任务", percent=68.0, progress_eta_seconds=20.0, started_at=now - 100.0
    )
    apply_eta(short, now, store)
    assert short.eta_seconds == pytest.approx(20.0)
    assert short.eta_text == "实测 68% · 预计还需不足 1 分钟"

    # progress.json with eta_seconds only (no percent) is still valid measured data.
    eta_only = TaskItem(id="m-eta-only", title="任意任务", progress_eta_seconds=120.0, started_at=now - 100.0)
    apply_eta(eta_only, now, store)
    assert eta_only.progress_mode == "measured"
    assert eta_only.progress_percent is None
    assert eta_only.eta_seconds == pytest.approx(120.0)
    assert eta_only.eta_text == "实测 · 预计还需约 2 分钟"


def test_no_measured_mode_is_elapsed_only_until_eight_samples(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")
    now = 20_000.0

    # code_dev cold start: no progress.json, 0 samples → elapsed only, no fake %.
    elapsed_only = TaskItem(id="e-code", title="开发托盘功能", started_at=now - 300.0)
    apply_eta(elapsed_only, now, store)
    assert elapsed_only.task_category == "code_dev"
    assert elapsed_only.progress_mode == "elapsed_only"
    assert elapsed_only.progress_percent is None
    assert elapsed_only.eta_seconds is None
    assert elapsed_only.estimated_total_seconds is None
    assert elapsed_only.ref_sample_count == 0
    assert elapsed_only.ref_low_seconds is None and elapsed_only.ref_high_seconds is None
    assert elapsed_only.eta_text == "已用 05:00 · 样本不足，暂不估算"
    assert "%" not in elapsed_only.eta_text

    # Baselines by category and bot fallback still classify, never interpolate.
    for title, bot, category in [
        ("搜集参考视频素材", "Boss", "research_edit"),
        ("日常事务", "Boss", "general"),
        ("日常事务", "代码开发", "code_dev"),
    ]:
        task = TaskItem(id=f"e-{category}-{bot}", title=title, bot=bot, started_at=now - 100.0)
        apply_eta(task, now, store)
        assert task.task_category == category
        assert task.progress_mode == "elapsed_only"
        assert task.progress_percent is None
        assert task.eta_text == "已用 01:40 · 样本不足，暂不估算"

    # Seven samples is still below the >= 8 confidence gate.
    for index, duration in enumerate([240, 300, 360, 420, 480, 540, 600]):
        assert store.record_completion(f"sample-{index}", "code_dev", duration) is True
    seven = TaskItem(id="e-seven", title="开发托盘功能", started_at=now - 300.0)
    apply_eta(seven, now, store)
    assert seven.ref_sample_count == 7
    assert seven.progress_mode == "elapsed_only"
    assert seven.ref_low_seconds is None and seven.ref_mid_seconds is None

    # Eighth sample unlocks the historical reference interval (p25 <= p50 <= p75).
    assert store.record_completion("sample-7", "code_dev", 660) is True
    reference = TaskItem(id="e-ref", title="开发托盘功能", started_at=now - 300.0)
    apply_eta(reference, now, store)
    assert reference.ref_sample_count == 8
    assert reference.progress_mode == "reference"
    assert reference.progress_percent is None
    assert reference.eta_seconds is None
    assert reference.ref_source == "profile:code_dev"
    assert reference.ref_low_seconds <= reference.ref_mid_seconds <= reference.ref_high_seconds
    assert reference.eta_text.startswith("已用 05:00 · 历史同类约 ")
    assert "中位" in reference.eta_text
    assert "%" not in reference.eta_text and "预计还需" not in reference.eta_text


def test_no_fake_95_cap_when_elapsed_far_exceeds_baseline(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")
    now = 30_000.0

    for elapsed, expected_used in [
        (540.0, "09:00"),
        (570.0, "09:30"),
        (660.0, "11:00"),
        (540.0 + 3 * 3600 + 12 * 60, "3h 21m"),
    ]:
        task = TaskItem(id=f"o-{int(elapsed)}", title="开发托盘功能", started_at=now - elapsed)
        apply_eta(task, now, store)
        assert task.progress_mode == "elapsed_only"
        assert task.progress_percent is None
        assert task.eta_seconds is None
        assert task.overrun_seconds is None
        assert task.estimated_total_seconds is None
        assert task.eta_text == f"已用 {expected_used} · 样本不足，暂不估算"
        assert "95%" not in task.eta_text and "99%" not in task.eta_text
        assert "收尾" not in task.eta_text and "overrun" not in task.progress_mode


def test_stalled_priority_overrides_measured_estimated_and_overrun(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Measured progress.json (68%) but no activity for 700s → stalled wins.
    env.add_item(
        "measured-stalled",
        1,
        "coder-id",
        "修复缩略图比例回归问题",
        "working",
        created_ms=env.now_ms - 1_800_000,
        last_activity_ms=env.now_ms - 900_000,
    )
    env.write_progress(
        "measured-stalled.json",
        {"id": "measured-stalled", "percent": 68, "stage": "写入文件", "updated_at": env.now - 700},
    )
    # No progress.json, elapsed far past baseline and silent for 12 minutes → stalled, not overrun.
    env.add_item(
        "estimated-stalled",
        2,
        "coder-id",
        "开发托盘功能",
        "working",
        created_ms=env.now_ms - 2_400_000,
        last_activity_ms=env.now_ms - 720_000,
    )
    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    measured = by_id["measured-stalled"]
    assert measured.is_stalled is True
    assert measured.progress_mode == "stalled"
    assert measured.eta_seconds is None
    assert measured.overrun_seconds is None
    assert measured.progress_percent == 68.0
    assert measured.eta_text == "可能卡住（已静默 11 分钟）"
    assert measured.stage.startswith(STALL_PREFIX)
    assert "剩余" not in measured.eta_text and "预计还需" not in measured.eta_text

    estimated = by_id["estimated-stalled"]
    assert estimated.is_stalled is True
    assert estimated.progress_mode == "stalled"
    assert estimated.eta_seconds is None
    assert estimated.overrun_seconds is None
    assert estimated.progress_percent is None
    assert estimated.eta_text == "可能卡住（已静默 12 分钟）"
    assert estimated.stage.startswith(STALL_PREFIX)
    assert snapshot.tray_state.value == "stalled"


def test_waiting_indeterminate_completed_and_direct_apply(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")
    now = 40_000.0

    waiting = TaskItem(id="w", title="等待主人确认 Invoice 版式", status=TaskStatus.WAITING, started_at=now - 5000)
    apply_eta(waiting, now, store)
    assert waiting.task_category == "script_doc"
    assert waiting.progress_mode == "waiting"
    assert waiting.progress_percent is None
    assert waiting.eta_seconds is None
    assert waiting.overrun_seconds is None
    assert waiting.estimated_total_seconds is None
    assert waiting.eta_text == "等待中 · 暂不估算剩余时间"

    indeterminate = TaskItem(id="i", title="开发托盘功能", started_at=0.0)
    apply_eta(indeterminate, now, store)
    assert indeterminate.progress_mode == "indeterminate"
    assert indeterminate.progress_percent is None
    assert indeterminate.eta_seconds is None
    assert indeterminate.eta_text == "正在执行 · --:-- · 暂不估算"

    completed = TaskItem(id="c", title="任意任务", status=TaskStatus.COMPLETED, percent=100.0, started_at=now - 100)
    apply_eta(completed, now, store)
    assert completed.progress_mode == "measured"
    assert completed.progress_percent == 100.0
    assert completed.eta_seconds == 0.0
    assert completed.eta_text == "已完成 · 100%"

    stalled_direct = TaskItem(
        id="s",
        title="润色文档",
        percent=50.0,
        is_stalled=True,
        stalled_seconds=14 * 60 + 12,
        started_at=now - 2000,
    )
    apply_eta(stalled_direct, now, store)
    assert stalled_direct.progress_mode == "stalled"
    assert stalled_direct.progress_percent == 50.0
    assert stalled_direct.eta_seconds is None
    assert stalled_direct.eta_text == "可能卡住（已静默 14 分钟）"


def test_progress_json_eta_seconds_and_rate_fallback_in_collector(fake_orca: FakeOrca) -> None:
    env = fake_orca
    # Explicit eta_seconds from progress.json.
    env.add_item(
        "eta-explicit",
        1,
        "social-id",
        "核验 20 条参考视频并生成清单",
        "working",
        created_ms=env.now_ms - 300_000,
        last_activity_ms=env.now_ms - 3_000,
    )
    env.write_progress(
        "explicit.json",
        {"id": "eta-explicit", "percent": 68, "eta_seconds": 240, "stage": "正在输出阶段回复…", "updated_at": env.now - 3},
    )
    # Rate fallback: 50% after 120s → 120s remaining.
    env.add_item(
        "eta-rate",
        2,
        "coder-id",
        "重构托盘悬浮窗渲染管线",
        "working",
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 3_000,
    )
    env.write_progress(
        "rate.json",
        {"id": "eta-rate", "percent": 50, "stage": "调用工具：edit", "updated_at": env.now - 3},
    )
    # Negative eta_seconds is invalid → ignored → rate fallback 120*(60/40)=180s.
    env.add_item(
        "eta-negative",
        3,
        "coder-id",
        "润色汇报文档",
        "working",
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 2_000,
    )
    env.write_progress(
        "negative.json",
        {"id": "eta-negative", "percent": 40, "eta_seconds": -50, "stage": "润色中", "updated_at": env.now - 2},
    )

    snapshot = env.collector().collect()
    by_id = {task.id: task for task in snapshot.tasks}

    explicit = by_id["eta-explicit"]
    assert explicit.task_category == "research_edit"
    assert explicit.progress_mode == "measured"
    assert explicit.percent == 68.0 and explicit.progress_percent == 68.0
    assert explicit.eta_seconds == pytest.approx(240.0)
    assert explicit.eta_text == "实测 68% · 预计还需约 4 分钟"
    assert explicit.estimated_total_seconds is None

    rate = by_id["eta-rate"]
    assert rate.task_category == "code_dev"
    assert rate.progress_mode == "measured"
    assert rate.progress_percent == 50.0
    assert rate.eta_seconds == pytest.approx(120.0)
    assert rate.eta_text == "实测 50% · 预计还需约 2 分钟"

    negative = by_id["eta-negative"]
    assert negative.task_category == "script_doc"
    assert negative.progress_mode == "measured"
    assert negative.eta_seconds == pytest.approx(180.0)
    assert negative.eta_text == "实测 40% · 预计还需约 3 分钟"


# ---------------------------------------------------------------------------
# Live front-end countdown / transition
# ---------------------------------------------------------------------------


def test_live_display_counts_down_and_transitions_to_overrun(tmp_path: Path) -> None:
    store = DurationProfileStore(tmp_path / "profile.json")
    now = 50_000.0

    measured = TaskItem(
        id="live-measured",
        title="核验参考视频并生成清单",
        percent=68.0,
        progress_eta_seconds=125.0,
        started_at=now - 100.0,
    )
    apply_eta(measured, now, store)
    assert measured.eta_seconds == pytest.approx(125.0)
    assert measured.eta_text == "实测 68% · 预计还需约 2 分钟"

    plus_one = evaluate_task_eta(measured, now + 1.0, snapshot_time=now)
    assert plus_one.mode == "measured"
    assert plus_one.percent == 68.0
    assert plus_one.eta_seconds == pytest.approx(124.0)
    assert plus_one.eta_text == f"实测 68% · 预计还需{format_eta(124.0)}"
    plus_sixty = evaluate_task_eta(measured, now + 60.0, snapshot_time=now)
    assert plus_sixty.eta_seconds == pytest.approx(65.0)
    plus_late = evaluate_task_eta(measured, now + 300.0, snapshot_time=now)
    # Once the measured countdown reaches zero it is no longer shown as a fake
    # "less than 1 minute" forever — only the real measured percent remains.
    assert plus_late.eta_seconds is None
    assert plus_late.eta_text == "实测 68%"
    assert "预计还需" not in plus_late.eta_text

    # No measured progress: elapsed grows in real time, never estimated/overrun.
    elapsed_only = TaskItem(id="live-elapsed", title="开发托盘功能", started_at=now - 351.0)
    apply_eta(elapsed_only, now, store)
    assert elapsed_only.progress_mode == "elapsed_only"
    assert elapsed_only.eta_text == "已用 05:51 · 样本不足，暂不估算"

    future = evaluate_task_eta(elapsed_only, now + 30.0, snapshot_time=now)
    assert future.mode == "elapsed_only"
    assert future.percent is None
    assert future.eta_seconds is None
    assert future.eta_text == "已用 06:21 · 样本不足，暂不估算"

    # Crossing the baseline just keeps counting real elapsed time (no 95% cap).
    past_baseline = evaluate_task_eta(elapsed_only, now + 540.0 - 351.0 + 120.0, snapshot_time=now)
    assert past_baseline.mode == "elapsed_only"
    assert past_baseline.percent is None
    assert past_baseline.eta_seconds is None
    assert past_baseline.eta_text == "已用 11:00 · 样本不足，暂不估算"
    assert "95%" not in past_baseline.eta_text and "99%" not in past_baseline.eta_text


# ---------------------------------------------------------------------------
# Tray tooltip
# ---------------------------------------------------------------------------


def _needs(count: int) -> list[NeedsYouItem]:
    return [NeedsYouItem(f"待拍板 {i}", "Boss") for i in range(count)]


def test_tray_tooltip_eta_variants_and_win32_length_limit() -> None:
    estimated = TaskItem(
        id="t1",
        title="A",
        progress_mode="estimated",
        progress_percent=65.0,
        eta_seconds=180.0,
        started_at=1.0,
        last_activity_at=1.0,
    )
    measured = TaskItem(
        id="t2",
        title="B",
        progress_mode="measured",
        progress_percent=68.0,
        eta_seconds=240.0,
        started_at=1.0,
        last_activity_at=1.0,
    )
    stalled = TaskItem(
        id="t3",
        title="C",
        is_stalled=True,
        stalled_seconds=700.0,
        progress_mode="stalled",
        started_at=1.0,
        last_activity_at=1.0,
    )
    overrun = TaskItem(
        id="t4",
        title="D",
        progress_mode="overrun",
        progress_percent=95.0,
        started_at=1.0,
        last_activity_at=1.0,
    )
    calculating = TaskItem(
        id="t5",
        title="E",
        progress_mode="measured",
        progress_percent=68.0,
        eta_seconds=None,
        started_at=1.0,
        last_activity_at=1.0,
    )

    idle = Snapshot(tasks=[], needs_you=_needs(6))
    assert idle.tooltip() == "Orca 进度监控：当前空闲｜6 待拍板"

    two = Snapshot(tasks=[estimated, measured], needs_you=_needs(6))
    assert two.tooltip() == "Orca 进度：2 运行中｜执行中｜6 待拍板"

    with_stall = Snapshot(tasks=[stalled, estimated], needs_you=_needs(6))
    assert with_stall.tooltip() == "Orca 进度：2 运行中（1 可能卡住）｜6 待拍板"

    only_measured = Snapshot(tasks=[measured], needs_you=_needs(4))
    assert only_measured.tooltip() == "Orca 进度：1 运行中｜执行中｜4 待拍板"

    only_overrun = Snapshot(tasks=[overrun], needs_you=_needs(4))
    assert only_overrun.tooltip() == "Orca 进度：1 运行中｜执行中｜4 待拍板"

    only_calculating = Snapshot(tasks=[calculating], needs_you=_needs(4))
    assert only_calculating.tooltip() == "Orca 进度：1 运行中｜执行中｜4 待拍板"
    for snapshot in (two, with_stall, only_measured, only_overrun, only_calculating):
        tip = snapshot.tooltip()
        assert "%" not in tip and "约剩" not in tip and "预计还需" not in tip

    # Empty task list falls back gracefully.
    assert Snapshot(tasks=[], needs_you=[]).tooltip() == "Orca 进度监控：当前空闲｜0 待拍板"

    # Win32 tooltip limit (127 chars) holds even in extreme-count stress cases.
    huge = TaskItem(
        id="huge",
        title="X",
        progress_mode="estimated",
        progress_percent=95.0,
        eta_seconds=10 * 3600 + 59 * 60,
        started_at=1.0,
        last_activity_at=1.0,
    )
    stress = Snapshot(tasks=[huge] + [TaskItem(id=f"s{i}", title="S") for i in range(400)], needs_you=_needs(6000))
    tip = stress.tooltip()
    assert len(tip) <= 127, (len(tip), tip)
    assert tip.startswith("Orca 进度：401 运行中｜")
    # Stalled stress also stays under the Win32 limit.
    stress_stall = Snapshot(
        tasks=[TaskItem(id="st", title="S", is_stalled=True, stalled_seconds=900.0)] + [TaskItem(id=f"q{i}", title="Q") for i in range(400)],
        needs_you=_needs(6000),
    )
    tip2 = stress_stall.tooltip()
    assert len(tip2) <= 127
    assert "可能卡住" in tip2

    # Extreme magnitude forced through the hard 127-char limiter: ETA segment is
    # dropped first, and any remaining overlong text is truncated with an ellipsis.
    from orca_progress_tray.eta import _fit_tooltip

    huge_eta = TaskItem(
        id="huge-eta",
        title="X",
        progress_mode="estimated",
        progress_percent=50.0,
        eta_seconds=1e80,
        started_at=1.0,
        last_activity_at=1.0,
    )
    extreme = Snapshot(tasks=[huge_eta], needs_you=_needs(3)).tooltip()
    assert len(extreme) <= 127
    assert extreme.startswith("Orca 进度：1 运行中｜")
    assert "待拍板" in extreme
    assert len(_fit_tooltip("A" * 300)) <= 127
    assert len(_fit_tooltip("head｜" + "x" * 200 + "｜seg｜tail")) <= 127
    assert _fit_tooltip("head｜" + "x" * 200 + "｜seg｜tail") == "head｜tail"


def test_non_numeric_eta_seconds_in_progress_json_is_ignored(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item(
        "eta-bad-type",
        1,
        "coder-id",
        "重构托盘悬浮窗渲染管线",
        "working",
        created_ms=env.now_ms - 120_000,
        last_activity_ms=env.now_ms - 2_000,
    )
    env.write_progress(
        "bad-eta-type.json",
        {"id": "eta-bad-type", "percent": 50, "eta_seconds": "oops", "updated_at": env.now - 2},
    )
    snapshot = env.collector().collect()
    task = next(item for item in snapshot.tasks if item.id == "eta-bad-type")
    assert task.progress_mode == "measured"
    assert task.eta_seconds == pytest.approx(120.0)  # falls back to rate formula
    assert task.eta_text == "实测 50% · 预计还需约 2 分钟"
