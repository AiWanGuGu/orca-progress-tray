from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from orca_progress_tray import summarizer as summarizer_module
from orca_progress_tray.eta import apply_eta
from orca_progress_tray.models import TaskItem, TaskStatus
from orca_progress_tray.steps import StepInfo
from orca_progress_tray.summarizer import (
    DEFAULT_TIMEOUT_SEC,
    MAX_INPUT_CHARS,
    SummaryCache,
    SummaryConfig,
    SummaryState,
    StepSummarizer,
    build_prompt,
    parse_summary,
    redact,
    should_summarize,
)

from conftest import FakeOrca


def _task(
    task_id: str = "task-sum",
    *,
    stuck: str = "stuck",
    kind: str = "unknown",
    tool: str = "custom_tool",
    detail: str = "very opaque tool input",
    label: str = "正在调用工具：custom_tool",
    state: str = "running",
) -> TaskItem:
    return TaskItem(
        id=task_id,
        title="排查步骤摘要",
        orca_session_id=f"sess-{task_id}",
        status=TaskStatus.RUNNING,
        started_at=1000.0,
        last_activity_at=1000.0,
        step_kind=kind,
        step_state=state,
        step_label=label,
        step_detail=detail,
        step_tool=tool,
        step_started_at=900.0,
        step_observed_at=990.0,
        step_silent_seconds=320.0,
        step_stuck_level=stuck,
        step_source="journal",
    )


def _good_json(label: str = "正在跑全量测试", hint: str = "卡在 fixtures 初始化") -> str:
    return json.dumps(
        {"step_label": label, "stuck_hint": hint, "confidence": 0.86}, ensure_ascii=False
    )


class FakeCaller:
    def __init__(self, reply: str | None = None, *, exc: Exception | None = None, delay: float = 0.0) -> None:
        self.calls: list[tuple[str, float]] = []
        self.reply = reply if reply is not None else _good_json()
        self.exc = exc
        self.delay = delay

    def __call__(self, prompt: str, timeout: float) -> str:
        self.calls.append((prompt, timeout))
        if self.delay:
            time.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.reply


def _summarizer(tmp_path: Path, *, config: SummaryConfig | None = None, caller=None, state=None):
    cache = SummaryCache(tmp_path / "step_summary_cache.json")
    cfg = config if config is not None else SummaryConfig(enabled=True)
    summarizer = StepSummarizer(cache=cache, config=cfg, state=state or SummaryState(), call_model=caller)
    return summarizer


def test_default_config_never_calls(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ORCA_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(summarizer_module, "load_menu_enabled", lambda: False)
    caller = FakeCaller()
    cfg = SummaryConfig.from_env()
    assert cfg.enabled is False and cfg.env_enabled is False and cfg.menu_enabled is False
    summarizer = StepSummarizer(
        cache=SummaryCache(tmp_path / "cache.json"), config=cfg, state=SummaryState(), call_model=caller
    )
    task = _task()
    outcome = summarizer.evaluate(task, now=1000.0)
    assert outcome.state == "skipped"
    assert caller.calls == []
    assert should_summarize(task, cfg, 1000.0, SummaryState()) is False
    # Env alone (menu not checked) still keeps the fallback off.
    monkeypatch.setenv("ORCA_STEP_SUMMARY", "1")
    env_only = SummaryConfig.from_env(menu_enabled=False)
    assert env_only.enabled is False
    assert should_summarize(task, env_only, 1000.0, SummaryState()) is False
    # Both env AND menu checked enables the gate chain.
    both = SummaryConfig.from_env(menu_enabled=True)
    assert both.enabled is True
    assert should_summarize(task, both, 1000.0, SummaryState()) is True


def test_gate_normal_or_readable_steps_never_call(tmp_path: Path) -> None:
    caller = FakeCaller()
    summarizer = _summarizer(tmp_path, caller=caller)
    normal = _task("normal", stuck="")
    assert summarizer.evaluate(normal, now=1000.0).state == "skipped"
    readable = _task("readable", stuck="stuck", kind="tool", tool="shell", detail="pytest -q")
    readable.step_label = "正在执行命令：pytest -q"
    assert should_summarize(readable, SummaryConfig(enabled=True), 1000.0, SummaryState()) is False
    assert summarizer.evaluate(readable, now=1000.0).state == "skipped"
    assert caller.calls == []


def test_enabled_stuck_unknown_calls_once_and_writes_fresh_summary(tmp_path: Path) -> None:
    caller = FakeCaller()
    summarizer = _summarizer(tmp_path, caller=caller)
    task = _task()
    outcome = summarizer.evaluate(task, now=1000.0)
    assert outcome.state == "fresh"
    assert len(caller.calls) == 1
    assert task.step_summary == "正在跑全量测试"
    assert task.step_summary_hint == "卡在 fixtures 初始化"
    assert task.step_summary_state == "fresh"
    assert task.step_summary_at == 1000.0
    # Local label is always preserved as a comparison baseline.
    assert task.step_label == "正在调用工具：custom_tool"
    assert caller.calls[0][1] == DEFAULT_TIMEOUT_SEC == 8.0
    assert (tmp_path / "step_summary_cache.json").exists()


def test_per_task_cooldown_blocks_second_call_within_ten_minutes(tmp_path: Path) -> None:
    caller = FakeCaller()
    summarizer = _summarizer(tmp_path, caller=caller)
    task = _task("task-cool", detail="opaque input one")
    assert summarizer.evaluate(task, now=1000.0).state == "fresh"
    assert len(caller.calls) == 1
    # Past the 2-minute global cooldown but still inside the 10-minute task one.
    again = _task("task-cool", detail="opaque input two")
    outcome = summarizer.evaluate(again, now=1000.0 + 130.0)
    assert outcome.state == "skipped"
    assert again.step_summary_state == "skipped"
    assert len(caller.calls) == 1
    # After 10 minutes the same task may be summarized again.
    third = _task("task-cool", detail="opaque input three")
    assert summarizer.evaluate(third, now=1000.0 + 601.0).state == "fresh"
    assert len(caller.calls) == 2


def test_global_hourly_budget_caps_at_six_calls(tmp_path: Path) -> None:
    caller = FakeCaller()
    summarizer = _summarizer(tmp_path, caller=caller)
    now = 10_000.0
    for index in range(6):
        task = _task(f"budget-{index}", detail=f"opaque detail {index}")
        outcome = summarizer.evaluate(task, now=now)
        assert outcome.state == "fresh", index
        now += 121.0  # clear the 2-minute global cooldown
    assert len(caller.calls) == 6
    seventh = _task("budget-6", detail="opaque detail six")
    outcome = summarizer.evaluate(seventh, now=now)
    assert outcome.state == "skipped"
    assert seventh.step_summary_state == "skipped"
    assert len(caller.calls) == 6
    # One hour after the first call the rolling window frees up again.
    after_hour = _task("budget-7", detail="opaque detail seven")
    assert summarizer.evaluate(after_hour, now=10_000.0 + 3601.0).state == "fresh"
    assert len(caller.calls) == 7


def test_cache_hit_never_calls_model_even_within_cooldown(tmp_path: Path) -> None:
    caller = FakeCaller()
    summarizer = _summarizer(tmp_path, caller=caller)
    first = _task("task-cache", detail="same opaque input")
    assert summarizer.evaluate(first, now=1000.0).state == "fresh"
    assert len(caller.calls) == 1
    second = _task("task-cache", detail="same opaque input")
    outcome = summarizer.evaluate(second, now=1000.0 + 5.0)
    assert outcome.state == "cached"
    assert second.step_summary_state == "cached"
    assert second.step_summary == "正在跑全量测试"
    assert len(caller.calls) == 1


def test_cache_ttl_and_lru_bounds(tmp_path: Path) -> None:
    cache = SummaryCache(tmp_path / "cache.json", max_entries=3, ttl_seconds=1800.0)
    for index in range(5):
        cache.put(f"k{index}", {"step_label": f"s{index}", "stuck_hint": "", "confidence": 0.9}, now=100.0 + index)
    assert len(cache.entries) == 3
    assert "k0" not in cache.entries and "k1" not in cache.entries
    cache.save()
    reloaded = SummaryCache(tmp_path / "cache.json", max_entries=3, ttl_seconds=1800.0)
    assert reloaded.get("k4", now=200.0) is not None
    assert reloaded.get("k4", now=100.0 + 4 + 1801.0) is None  # TTL expired


def test_redaction_masks_all_secret_shapes_in_prompt() -> None:
    detail = (
        "curl -H 'Authorization: Bearer yyySECRET' sk-abc123456 ghp_zzz123456 "
        "xoxb-123456-abcdef " + "a1b2c3d4" * 8 + " " + "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3" 
    )
    redacted = redact(detail)
    assert "[REDACTED]" in redacted
    for secret in ("sk-abc123456", "Bearer yyySECRET", "ghp_zzz123456", "xoxb-123456", "a1b2c3d4a1b2c3d4"):
        assert secret not in redacted
    prompt = build_prompt(StepInfo(step_tool="shell", step_detail=detail), max_chars=MAX_INPUT_CHARS)
    assert "[REDACTED]" in prompt
    for secret in ("sk-abc123456", "yyySECRET", "ghp_zzz123456", "xoxb-123456", "a1b2c3d4a1b2c3d4"):
        assert secret not in prompt
    assert len(prompt) <= MAX_INPUT_CHARS


def test_prompt_input_is_truncated_to_1500_chars() -> None:
    prompt = build_prompt(StepInfo(step_tool="shell", step_detail="echo " + "x" * 5000))
    assert len(prompt) <= MAX_INPUT_CHARS == 1500
    assert prompt.startswith("只输出一个 JSON 对象")
    assert "echo " in prompt
    # Only the requested fields are included: no raw payload_json / file body.
    task = _task(detail="y" * 4000)
    prompt2 = build_prompt(task)
    assert len(prompt2) <= 1500
    assert "y" * 1501 not in prompt2


def test_parse_summary_validation() -> None:
    good = parse_summary('{"step_label":"正在跑全量测试","stuck_hint":"卡在 fixtures","confidence":0.8}')
    assert good == {"step_label": "正在跑全量测试", "stuck_hint": "卡在 fixtures", "confidence": 0.8}
    # Fenced JSON is tolerated.
    assert parse_summary('```json\n{"step_label":"正在编译","confidence":0.9}\n```')["step_label"] == "正在编译"
    # Low confidence, malformed, wrong types and overlong labels are dropped.
    assert parse_summary('{"step_label":"正在跑","confidence":0.3}') is None
    assert parse_summary("not json at all") is None
    assert parse_summary("[]") is None
    assert parse_summary('{"step_label":"' + "长" * 29 + '","confidence":0.9}') is None
    assert parse_summary('{"step_label":"正在跑","confidence":"high"}') is None
    assert parse_summary("") is None
    assert parse_summary(None) is None
    # Stuck hint longer than 40 chars is clipped, never rejected silently.
    parsed = parse_summary('{"step_label":"正在跑","stuck_hint":"' + "卡" * 60 + '","confidence":0.7}')
    assert len(parsed["stuck_hint"]) <= 40


def test_summary_never_changes_progress_fields(tmp_path: Path) -> None:
    now = 50_000.0
    task = TaskItem(
        id="task-progress",
        title="开发托盘功能",
        orca_session_id="sess-progress",
        status=TaskStatus.RUNNING,
        percent=62.0,
        progress_eta_seconds=240.0,
        started_at=now - 100.0,
        last_activity_at=now - 1.0,
        step_kind="unknown",
        step_state="running",
        step_label="正在调用工具：mystery",
        step_tool="mystery",
        step_detail="opaque",
        step_stuck_level="stuck",
        step_silent_seconds=310.0,
        step_source="journal",
    )
    apply_eta(task, now, None)
    before = (
        task.progress_percent,
        task.progress_mode,
        task.eta_seconds,
        task.eta_text,
        task.ref_low_seconds,
        task.ref_mid_seconds,
        task.ref_high_seconds,
        task.ref_sample_count,
        task.ref_source,
        task.percent_high_water,
    )
    caller = FakeCaller(reply=_good_json("正在排查卡住的构建", "卡在依赖下载"))
    summarizer = _summarizer(tmp_path, caller=caller)
    outcome = summarizer.evaluate(task, now=now)
    assert outcome.state == "fresh"
    after = (
        task.progress_percent,
        task.progress_mode,
        task.eta_seconds,
        task.eta_text,
        task.ref_low_seconds,
        task.ref_mid_seconds,
        task.ref_high_seconds,
        task.ref_sample_count,
        task.ref_source,
        task.percent_high_water,
    )
    assert after == before
    assert "预计" not in task.step_summary and "%" not in task.step_summary


def test_failure_and_timeout_degrade_to_local_step(tmp_path: Path) -> None:
    failing = FakeCaller(exc=RuntimeError("boom"))
    summarizer = _summarizer(tmp_path, caller=failing)
    task = _task("task-fail", detail="opaque fail")
    outcome = summarizer.evaluate(task, now=1000.0)
    assert outcome.state == "failed"
    assert task.step_summary_state == "failed"
    assert task.step_summary == ""
    assert task.step_label == "正在调用工具：custom_tool"

    slow = FakeCaller(delay=0.3)
    cfg = SummaryConfig(enabled=True, timeout_sec=0.05)
    summarizer2 = _summarizer(tmp_path / "slow", config=cfg, caller=slow)
    task2 = _task("task-slow", detail="opaque slow")
    start = time.perf_counter()
    outcome2 = summarizer2.evaluate(task2, now=1000.0)
    elapsed = time.perf_counter() - start
    assert outcome2.state == "failed"
    assert outcome2.reason == "timeout"
    assert task2.step_summary_state == "failed"
    assert task2.step_label == "正在调用工具：custom_tool"
    assert 0.05 <= elapsed < 1.0
    assert len(slow.calls) == 1


def test_collector_never_invokes_summary(tmp_path: Path, fake_orca: FakeOrca, monkeypatch) -> None:
    env = fake_orca
    env.add_item("run", 1, "coder-id", "开发托盘步骤提取", "working", last_activity_ms=env.now_ms - 3_000)
    env.add_worker(
        "ctx-run",
        origin_ref="bot-item:run",
        assignee_session_id="sess-run",
    )
    env.add_session(
        "sess-run",
        last_activity_ms=env.now_ms - 2_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "lifecycle_state": "running",
                "observedAt": env.now_ms - 320_000,
                "payload": {"body": {"kind": "tool-call", "name": "shell", "input": {"command": "sleep 300"}, "state": "running"}},
            }
        ],
    )
    calls: list[object] = []
    monkeypatch.setattr(
        StepSummarizer,
        "evaluate",
        lambda self, task, now=None: calls.append(task) or SimpleNamespace(state="skipped"),
    )
    snapshot = env.collector().collect()
    task = next(t for t in snapshot.tasks if t.id == "run")
    assert task.step_stuck_level == "stuck"
    assert calls == []
