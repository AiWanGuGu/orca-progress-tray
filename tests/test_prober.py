from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from orca_progress_tray import winproc
from orca_progress_tray.floating_window import FloatingPanel
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus, TrayState
from orca_progress_tray.prober import (
    LOST_TEXT,
    PROBE_TEXT,
    PROBE_TIMEOUT_SEC,
    ProbeResult,
    Prober,
)

NOW = 100_000.0


@pytest.fixture(autouse=True)
def _fixed_orca_cli(monkeypatch):
    """Keep probe-command assertions deterministic across machines."""

    monkeypatch.setattr("orca_progress_tray.prober.resolve_orca_cli", lambda explicit=None: "orca")


def make_stalled(
    task_id: str = "t1",
    *,
    last_activity: float | None = None,
    stalled: bool = True,
    stalled_seconds: float = 840.0,
    dispatch: str | None = "ctx_1",
    session: str | None = "sess_1",
    bot: str = "代码开发",
    item_number: int | None = 7,
    percent: float | None = None,
    eta_text: str = "可能卡住（已静默 14 分钟）",
) -> TaskItem:
    last = NOW - 840.0 if last_activity is None else last_activity
    return TaskItem(
        id=task_id,
        title="修复托盘卡顿问题",
        bot=bot,
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=percent,
        stage="调用工具：shell",
        started_at=NOW - 2000.0,
        last_activity_at=last,
        is_stalled=stalled,
        stalled_seconds=stalled_seconds if stalled else 0.0,
        probe_dispatch_id=dispatch,
        orca_session_id=session or "",
        item_number=item_number,
        eta_text=eta_text,
    )


def snap(task: TaskItem, refreshed_at: float = NOW) -> Snapshot:
    return Snapshot(tasks=[copy.deepcopy(task)], refreshed_at=refreshed_at)


class FakeRunner:
    def __init__(self, returncode: int = 0, stdout: str = '{"ok": true}', stderr: str = "") -> None:
        self.calls: list[dict] = []
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr

    def __call__(self, args, *, timeout=4.0, **kwargs):
        self.calls.append({"args": list(args), "timeout": timeout, "kwargs": kwargs})
        return SimpleNamespace(returncode=self.returncode, stdout=self.stdout, stderr=self.stderr)


def build_prober(
    base: Path,
    fresh_check,
    runner=None,
    **kwargs,
) -> Prober:
    return Prober(
        fresh_check=fresh_check,
        settings_path=base / "settings.json",
        state_path=base / "probe_state.json",
        runner=runner,
        now_func=lambda: NOW,
        **kwargs,
    )


def read_state(base: Path) -> dict:
    return json.loads((base / "probe_state.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Settings / persistence / routing
# ---------------------------------------------------------------------------


def test_settings_and_probe_state_files_created_and_persisted(tmp_path: Path) -> None:
    prober = Prober(settings_path=tmp_path / "settings.json", state_path=tmp_path / "probe_state.json")
    assert prober.auto_probe is True
    settings = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert settings == {"version": 1, "auto_probe": True}
    assert read_state(tmp_path) == {"version": 1, "tasks": {}}

    assert prober.set_auto_probe(False) is True
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["auto_probe"] is False
    reloaded = Prober(settings_path=tmp_path / "settings.json", state_path=tmp_path / "probe_state.json")
    assert reloaded.auto_probe is False

    # Corrupt settings/state fall back to safe defaults without raising.
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "settings.json").write_text("{broken", encoding="utf-8")
    (bad_dir / "probe_state.json").write_text("{broken", encoding="utf-8")
    fallback = Prober(settings_path=bad_dir / "settings.json", state_path=bad_dir / "probe_state.json")
    assert fallback.auto_probe is True
    assert fallback.state_for("missing") is None
    assert fallback.set_auto_probe(False) is True
    assert json.loads((bad_dir / "settings.json").read_text(encoding="utf-8")) == {
        "version": 1,
        "auto_probe": False,
    }


def test_probe_routing_priority_and_exact_text() -> None:
    assert PROBE_TEXT == "状态探活：请一句话确认当前是否存活与进度；若因网络中断请直接续跑"

    # 1) Top priority: agent send via the worker's assignee session id, even when
    #    an active dispatch id exists (works from Task-Scheduler pythonw.exe).
    task = make_stalled(dispatch="ctx_abc", session="sess_xyz", bot="Boss", item_number=103)
    assert Prober.build_probe_command(task) == [
        "orca",
        "agent",
        "send",
        "--environment",
        "local",
        "orca_session_id:sess_xyz",
        PROBE_TEXT,
        "--json",
    ]

    # 2) Without a worker session, the item's chat_id is also a session id → agent send.
    task.orca_session_id = ""
    task.item_chat_id = "chat-item-9"
    assert Prober.build_probe_command(task) == [
        "orca",
        "agent",
        "send",
        "--environment",
        "local",
        "orca_session_id:chat-item-9",
        PROBE_TEXT,
        "--json",
    ]

    # 3) No session id at all → fallback orchestration send MUST carry --from creator.
    task.item_chat_id = ""
    task.creator_orca_session_id = "creator-sess-1"
    assert Prober.build_probe_command(task) == [
        "orca",
        "orchestration",
        "send",
        "--environment",
        "local",
        "--from",
        "orca_session_id:creator-sess-1",
        "--to",
        "dispatch:ctx_abc",
        "--subject",
        "状态探活",
        "--body",
        PROBE_TEXT,
        "--json",
    ]

    # 4) No dispatch id → fallback bot + item question, still with --from creator.
    task.probe_dispatch_id = None
    assert Prober.build_probe_command(task) == [
        "orca",
        "orchestration",
        "send",
        "--environment",
        "local",
        "--from",
        "orca_session_id:creator-sess-1",
        "--to",
        "bot:Boss",
        "--item",
        "103",
        "--type",
        "question",
        "--subject",
        "状态探活",
        "--body",
        PROBE_TEXT,
        "--json",
    ]

    # 5) Fallback without a creator/sender is unsafe → no command.
    task.creator_orca_session_id = ""
    assert Prober.build_probe_command(task) is None
    task.bot = ""
    task.item_number = None
    assert Prober.build_probe_command(task) is None


# ---------------------------------------------------------------------------
# Probe success, cooldown, max limit, state persistence
# ---------------------------------------------------------------------------


def test_probe_success_state_persistence_and_reload(tmp_path: Path) -> None:
    task = make_stalled()
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)

    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    current = snapshot.tasks[0]
    assert current.probe_count == 0
    assert current.probe_max == 2
    assert current.probe_lost is False and current.probe_waiting is False
    assert current.probe_enabled is True and current.probe_last_at is None
    assert current.eta_text == "可能卡住（已静默 14 分钟）"
    assert current.probe_hint
    assert [item.id for item in prober.auto_probe_candidates(snapshot, NOW)] == ["t1"]

    result = prober.probe_task(current, manual=False, now=NOW)
    assert isinstance(result, ProbeResult)
    assert result.status == "sent" and result.sent is True
    assert result.probe_count == 1
    assert result.message == "已探活(1/2) · 等待回应"
    assert len(runner.calls) == 1
    assert runner.calls[0]["timeout"] == 12.0
    assert runner.calls[0]["args"][0:3] == ["orca", "agent", "send"]
    assert "orca_session_id:sess_1" in runner.calls[0]["args"]
    stored = read_state(tmp_path)
    assert stored["tasks"]["t1"]["probe_count"] == 1
    assert stored["tasks"]["t1"]["last_probe_at"] == pytest.approx(NOW)
    assert stored["tasks"]["t1"]["lost"] is False

    # UI decoration after the probe.
    prober.apply_state(snapshot, NOW + 1.0)
    current = snapshot.tasks[0]
    assert current.probe_count == 1
    assert current.eta_text == "已探活(1/2) · 等待回应"
    assert current.probe_waiting is True
    assert current.probe_enabled is False
    assert current.probe_last_at == pytest.approx(NOW)
    assert "冷却中" in current.probe_hint and "15 分钟" in current.probe_hint
    assert prober.auto_probe_candidates(snapshot, NOW + 1.0) == []

    # A restarted Prober reloads probe_state.json and will not re-probe.
    runner2 = FakeRunner()
    restarted = build_prober(tmp_path, lambda: fresh, runner2)
    assert restarted.state_for("t1")["probe_count"] == 1
    snapshot2 = snap(task)
    restarted.apply_state(snapshot2, NOW + 2.0)
    assert snapshot2.tasks[0].probe_count == 1
    assert snapshot2.tasks[0].eta_text == "已探活(1/2) · 等待回应"
    assert restarted.auto_probe_candidates(snapshot2, NOW + 2.0) == []
    blocked = restarted.probe_task(snapshot2.tasks[0], manual=True, now=NOW + 2.0)
    assert blocked.status == "cooldown" and blocked.sent is False
    assert runner2.calls == []
    assert "冷却中" in blocked.message


def test_cooldown_blocks_then_second_auto_probe_and_limit(tmp_path: Path) -> None:
    task = make_stalled()
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)

    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    first = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert first.status == "sent" and first.probe_count == 1

    # Cooldown: both manual and auto reject, no CLI call.
    manual_blocked = prober.probe_task(snapshot.tasks[0], manual=True, now=NOW + 899.0)
    assert manual_blocked.status == "cooldown" and manual_blocked.sent is False
    assert len(runner.calls) == 1
    prober.apply_state(snapshot, NOW + 899.0)
    assert snapshot.tasks[0].probe_enabled is False
    assert prober.auto_probe_candidates(snapshot, NOW + 899.0) == []

    # Cooldown elapsed → auto probe #2 is allowed.
    snapshot2 = snap(task)
    prober.apply_state(snapshot2, NOW + 900.0)
    current = snapshot2.tasks[0]
    assert current.probe_enabled is True
    assert [item.id for item in prober.auto_probe_candidates(snapshot2, NOW + 900.0)] == ["t1"]
    second = prober.probe_task(current, manual=False, now=NOW + 900.0)
    assert second.status == "sent" and second.probe_count == 2
    assert second.message == "已探活(2/2) · 等待回应"
    assert len(runner.calls) == 2

    # After the 2nd probe: disabled, shows auto limit + remaining wait hint.
    prober.apply_state(snapshot2, NOW + 901.0)
    current = snapshot2.tasks[0]
    assert current.probe_count == 2
    assert current.eta_text == "已探活(2/2) · 等待回应"
    assert current.probe_lost is False
    assert current.probe_enabled is False
    assert "已达探活上限（2/2）" in current.probe_hint
    assert "15 分钟" in current.probe_hint
    assert prober.auto_probe_candidates(snapshot2, NOW + 901.0) == []
    limited = prober.probe_task(current, manual=True, now=NOW + 1000.0)
    assert limited.status == "limit" and limited.sent is False
    assert len(runner.calls) == 2


def test_auto_probe_switch_blocks_automatic_but_manual_still_works(tmp_path: Path) -> None:
    task = make_stalled()
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)
    assert prober.set_auto_probe(False) is True

    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    assert prober.auto_probe_candidates(snapshot, NOW) == []
    auto_result = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert auto_result.status == "disabled" and auto_result.sent is False
    assert runner.calls == []
    assert read_state(tmp_path)["tasks"] == {}

    manual_result = prober.probe_task(snapshot.tasks[0], manual=True, now=NOW)
    assert manual_result.status == "sent" and manual_result.probe_count == 1
    assert len(runner.calls) == 1

    assert prober.set_auto_probe(True) is True
    snapshot2 = snap(task)
    prober.apply_state(snapshot2, NOW + 5.0)
    # Still in cooldown from the manual probe.
    assert prober.auto_probe_candidates(snapshot2, NOW + 5.0) == []


# ---------------------------------------------------------------------------
# 0-Token local recheck short-circuit
# ---------------------------------------------------------------------------


def test_zero_token_local_recheck_short_circuits_before_cli(tmp_path: Path) -> None:
    task = make_stalled()

    # Case A: task completed/disappeared in fresh read → abort, 0 CLI calls, no state.
    runner_a = FakeRunner()
    empty_snapshot = Snapshot(tasks=[], refreshed_at=NOW)
    prober_a = build_prober(tmp_path / "a", lambda: empty_snapshot, runner_a)
    snapshot_a = snap(task)
    prober_a.apply_state(snapshot_a, NOW)
    result_a = prober_a.probe_task(snapshot_a.tasks[0], manual=False, now=NOW)
    assert result_a.status == "aborted_completed" and result_a.sent is False
    assert result_a.fresh_snapshot is empty_snapshot
    assert runner_a.calls == []
    assert prober_a.state_for("t1") is None
    assert read_state(tmp_path / "a")["tasks"] == {}

    # Case B: fresh snapshot shows activity resumed (green) → abort, 0 token.
    runner_b = FakeRunner()
    refreshed_task = make_stalled(
        stalled=False,
        last_activity=NOW - 60.0,
        stalled_seconds=0.0,
        eta_text="预估 70% · 预计还需约 2 分钟",
    )
    fresh_b = Snapshot(tasks=[refreshed_task], refreshed_at=NOW)
    prober_b = build_prober(tmp_path / "b", lambda: fresh_b, runner_b)
    snapshot_b = snap(task)
    prober_b.apply_state(snapshot_b, NOW)
    result_b = prober_b.probe_task(snapshot_b.tasks[0], manual=True, now=NOW)
    assert result_b.status == "aborted_refreshed" and result_b.sent is False
    assert runner_b.calls == []
    assert prober_b.state_for("t1") is None
    assert read_state(tmp_path / "b")["tasks"] == {}

    # Case C: still stalled, but last_activity_at was refreshed → abort, 0 token.
    runner_c = FakeRunner()
    bumped_task = make_stalled(last_activity=NOW - 700.0, stalled=True, stalled_seconds=700.0)
    fresh_c = Snapshot(tasks=[bumped_task], refreshed_at=NOW)
    prober_c = build_prober(tmp_path / "c", lambda: fresh_c, runner_c)
    snapshot_c = snap(task)
    prober_c.apply_state(snapshot_c, NOW)
    result_c = prober_c.probe_task(snapshot_c.tasks[0], manual=False, now=NOW)
    assert result_c.status == "aborted_refreshed" and result_c.sent is False
    assert runner_c.calls == []
    assert prober_c.state_for("t1") is None

    # Case D: fresh check raises → error, no CLI call, no state.
    runner_d = FakeRunner()

    def broken_read() -> Snapshot:
        raise RuntimeError("database is locked")

    prober_d = build_prober(tmp_path / "d", broken_read, runner_d)
    snapshot_d = snap(task)
    prober_d.apply_state(snapshot_d, NOW)
    result_d = prober_d.probe_task(snapshot_d.tasks[0], manual=False, now=NOW)
    assert result_d.status == "error" and result_d.sent is False
    assert runner_d.calls == []
    # Local-read failures are also recorded as last_error_at to prevent a retry storm.
    error_state = prober_d.state_for("t1")
    assert error_state is not None
    assert error_state["probe_count"] == 0
    assert error_state["last_error_at"] == pytest.approx(NOW)
    assert prober_d.auto_probe_candidates(snapshot_d, NOW + 299.0) == []
    assert prober_d.auto_probe_candidates(snapshot_d, NOW + 300.0) == [snapshot_d.tasks[0]]


# ---------------------------------------------------------------------------
# Recovery to green / lost red state machine
# ---------------------------------------------------------------------------


def test_new_activity_immediately_resets_probe_count_and_restores_green(tmp_path: Path) -> None:
    task = make_stalled()
    fresh_holder = {"snapshot": snap(task)}
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh_holder["snapshot"], runner)

    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    assert prober.probe_task(snapshot.tasks[0], manual=False, now=NOW).status == "sent"
    prober.apply_state(snapshot, NOW + 30.0)
    assert snapshot.tasks[0].probe_count == 1 and snapshot.tasks[0].probe_enabled is False
    assert read_state(tmp_path)["tasks"]["t1"]["probe_count"] == 1

    # Later poll: task resumed activity and is no longer stalled → reset to 0 / green.
    active_task = make_stalled(
        stalled=False,
        last_activity=NOW + 120.0,
        stalled_seconds=0.0,
        eta_text="预估 70% · 预计还需约 2 分钟",
    )
    resumed = Snapshot(tasks=[active_task], refreshed_at=NOW + 120.0)
    prober.apply_state(resumed, NOW + 121.0)
    recovered = resumed.tasks[0]
    assert recovered.probe_count == 0
    assert recovered.probe_last_at is None
    assert recovered.probe_waiting is False
    assert recovered.probe_lost is False
    assert recovered.probe_enabled is False
    assert recovered.eta_text == "预估 70% · 预计还需约 2 分钟"
    assert resumed.tray_state == TrayState.RUNNING
    assert resumed.stalled_count == 0
    assert prober.state_for("t1") is None
    assert read_state(tmp_path)["tasks"] == {}

    # A new stall cycle starts a fresh probe budget (auto candidate again).
    cycle2 = make_stalled(
        stalled=True,
        last_activity=NOW + 1300.0,
        stalled_seconds=700.0,
        eta_text="可能卡住（已静默 11 分钟）",
    )
    cycle2_snapshot = Snapshot(tasks=[cycle2], refreshed_at=NOW + 2000.0)
    fresh_holder["snapshot"] = cycle2_snapshot
    prober.apply_state(cycle2_snapshot, NOW + 2000.0)
    assert cycle2_snapshot.tasks[0].probe_count == 0
    assert [item.id for item in prober.auto_probe_candidates(cycle2_snapshot, NOW + 2000.0)] == ["t1"]
    again = prober.probe_task(cycle2_snapshot.tasks[0], manual=False, now=NOW + 2000.0)
    assert again.status == "sent" and again.probe_count == 1
    assert len(runner.calls) == 2


def test_two_unanswered_probes_turn_red_lost_and_stop_all_probing(tmp_path: Path) -> None:
    task = make_stalled()
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)

    # Probe 1 at NOW, probe 2 at NOW+900.
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    assert prober.probe_task(snapshot.tasks[0], manual=False, now=NOW).status == "sent"
    snapshot2 = snap(task)
    prober.apply_state(snapshot2, NOW + 900.0)
    assert prober.probe_task(snapshot2.tasks[0], manual=False, now=NOW + 900.0).status == "sent"
    assert len(runner.calls) == 2

    # Just after 2nd probe: still amber waiting, not lost.
    waiting = snap(task)
    prober.apply_state(waiting, NOW + 901.0)
    assert waiting.tasks[0].eta_text == "已探活(2/2) · 等待回应"
    assert waiting.tasks[0].probe_lost is False
    assert waiting.tray_state == TrayState.STALLED
    assert waiting.lost_count == 0

    # Before the wait period ends: not lost yet.
    before = snap(task)
    prober.apply_state(before, NOW + 1799.0)
    assert before.tasks[0].probe_lost is False

    # Wait period elapsed with no activity update → automatic red lost state.
    lost_snapshot = snap(task)
    prober.apply_state(lost_snapshot, NOW + 1800.0)
    lost_task = lost_snapshot.tasks[0]
    assert lost_task.probe_lost is True
    assert lost_task.probe_waiting is False
    assert lost_task.probe_count == 2
    assert lost_task.probe_enabled is False
    assert lost_task.probe_hint == "已疑似失联，不再自动探活，请人工处理"
    assert lost_task.eta_text == LOST_TEXT == "疑似已失联 · 请人工处理"
    assert lost_snapshot.lost_count == 1
    assert lost_snapshot.tray_state == TrayState.LOST
    assert lost_snapshot.tooltip() == "Orca 进度：1 运行中（1 疑似失联）｜0 待拍板"
    stored = read_state(tmp_path)["tasks"]["t1"]
    assert stored["lost"] is True
    assert stored["lost_at"] == pytest.approx(NOW + 1800.0)

    # No further automatic or manual probes after lost.
    assert prober.auto_probe_candidates(lost_snapshot, NOW + 1800.0) == []
    manual_after_lost = prober.probe_task(lost_task, manual=True, now=NOW + 1801.0)
    assert manual_after_lost.status == "lost" and manual_after_lost.sent is False
    assert len(runner.calls) == 2

    # Activity finally arrives → lost state resets back to green.
    active_task = make_stalled(
        stalled=False,
        last_activity=NOW + 1950.0,
        stalled_seconds=0.0,
        eta_text="预估 80% · 预计还需约 2 分钟",
    )
    resumed = Snapshot(tasks=[active_task], refreshed_at=NOW + 2000.0)
    prober.apply_state(resumed, NOW + 2000.0)
    recovered = resumed.tasks[0]
    assert recovered.probe_lost is False
    assert recovered.probe_count == 0
    assert recovered.eta_text == "预估 80% · 预计还需约 2 分钟"
    assert resumed.tray_state == TrayState.RUNNING
    assert resumed.lost_count == 0
    assert prober.state_for("t1") is None
    assert read_state(tmp_path)["tasks"] == {}


# ---------------------------------------------------------------------------
# Hidden subprocess flags & timeout
# ---------------------------------------------------------------------------


def test_probe_default_runner_uses_hidden_no_window_subprocess(monkeypatch, tmp_path: Path) -> None:
    captured: dict = {}

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout='{"ok": true}', stderr="")

    monkeypatch.setattr(winproc.subprocess, "run", fake_run)
    task = make_stalled(dispatch="ctx_hidden", session="sess_hidden")
    fresh = snap(task)
    prober = build_prober(tmp_path, lambda: fresh, runner=None)
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    result = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert result.status == "sent" and result.sent is True

    args = captured["args"]
    assert args[0:3] == ["orca", "agent", "send"]
    assert "orca_session_id:sess_hidden" in args
    assert PROBE_TEXT in args
    kwargs = captured["kwargs"]
    assert kwargs["timeout"] == PROBE_TIMEOUT_SEC == 12.0
    assert kwargs["creationflags"] & 0x08000000 == 0x08000000
    info = kwargs["startupinfo"]
    assert info is not None
    assert info.dwFlags & winproc.STARTF_USESHOWWINDOW
    assert info.wShowWindow == winproc.SW_HIDE
    assert kwargs["encoding"] == "utf-8"
    assert kwargs["stdin"] == winproc.subprocess.DEVNULL


class ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def _test_logger(name: str) -> tuple[logging.Logger, ListHandler]:
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    handler = ListHandler()
    logger.addHandler(handler)
    return logger, handler


def test_probe_cli_failure_records_last_error_without_consuming_budget(tmp_path: Path) -> None:
    task = make_stalled()
    fresh = snap(task)
    failing = FakeRunner(returncode=1, stdout="", stderr="network down")
    prober = build_prober(tmp_path, lambda: fresh, failing)
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    result = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert result.status == "error" and result.sent is False
    assert "rc=1" in result.message
    state = prober.state_for("t1")
    assert state is not None
    assert state["probe_count"] == 0
    assert state["last_probe_at"] == 0.0
    assert state["last_error_at"] == pytest.approx(NOW)
    assert "rc=1" in state["last_error"]
    stored = read_state(tmp_path)["tasks"]["t1"]
    assert stored["probe_count"] == 0
    assert stored["last_error_at"] == pytest.approx(NOW)
    # Auto retry is backed off; manual retry is still allowed and clears the error flag.
    assert prober.auto_probe_candidates(snapshot, NOW + 1.0) == []
    assert prober.probe_task(snapshot.tasks[0], manual=False, now=NOW + 1.0).status == "backoff"
    succeeding = FakeRunner()
    prober._runner = succeeding
    retry = prober.probe_task(snapshot.tasks[0], manual=True, now=NOW + 1.0)
    assert retry.status == "sent" and retry.probe_count == 1
    assert len(succeeding.calls) == 1
    cleared = prober.state_for("t1")
    assert cleared["last_error_at"] == 0.0
    assert cleared["last_error"] == ""
    assert cleared["probe_count"] == 1


def test_cli_failure_has_5_minute_auto_backoff_and_never_spams_logs(tmp_path: Path) -> None:
    logger, handler = _test_logger("orca_progress_tray.test_backoff")
    task = make_stalled()
    fresh = snap(task)
    failing = FakeRunner(returncode=1, stdout="", stderr="no_active_sender_terminal")
    prober = build_prober(tmp_path, lambda: fresh, failing, logger=logger)
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)

    first = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert first.status == "error"
    assert len(failing.calls) == 1
    warnings = [r for r in handler.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert prober.state_for("t1")["last_error_at"] == pytest.approx(NOW)

    # UI hint mentions the failed probe and retry delay; button stays manually enabled.
    prober.apply_state(snapshot, NOW + 1.0)
    current = snapshot.tasks[0]
    assert current.probe_count == 0
    assert current.probe_enabled is True
    assert "上次探活失败" in current.probe_hint
    assert "5 分钟" in current.probe_hint or "4 分钟" in current.probe_hint

    # During 300s backoff no automatic retry, no CLI call, no extra warning logs.
    for offset in (1.0, 60.0, 120.0, 240.0, 299.0):
        assert prober.auto_probe_candidates(snapshot, NOW + offset) == []
        blocked = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW + offset)
        assert blocked.status == "backoff" and blocked.sent is False
    assert len(failing.calls) == 1
    assert len([r for r in handler.records if r.levelno >= logging.WARNING]) == 1

    # Backoff elapsed at +300s → exactly one automatic retry is allowed.
    assert [t.id for t in prober.auto_probe_candidates(snapshot, NOW + 300.0)] == ["t1"]
    second = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW + 300.0)
    assert second.status == "error"
    assert len(failing.calls) == 2
    assert len([r for r in handler.records if r.levelno >= logging.WARNING]) == 2
    assert prober.state_for("t1")["last_error_at"] == pytest.approx(NOW + 300.0)
    assert prober.auto_probe_candidates(snapshot, NOW + 301.0) == []

    # Restarting the Prober reloads last_error_at: backoff continues, no duplicate attempt.
    restarted_runner = FakeRunner(returncode=1, stdout="", stderr="still down")
    restarted = build_prober(tmp_path, lambda: fresh, restarted_runner, logger=logger)
    assert restarted.state_for("t1")["last_error_at"] == pytest.approx(NOW + 300.0)
    assert restarted.auto_probe_candidates(snapshot, NOW + 301.0) == []
    assert restarted.auto_probe_candidates(snapshot, NOW + 599.0) == []
    assert restarted.probe_task(snapshot.tasks[0], manual=False, now=NOW + 599.0).status == "backoff"
    assert restarted_runner.calls == []
    assert [t.id for t in restarted.auto_probe_candidates(snapshot, NOW + 600.0)] == ["t1"]


def test_cli_timeout_sets_last_error_and_applies_backoff(tmp_path: Path) -> None:
    class TimeoutRunner:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, args, *, timeout=4.0, **kwargs):
            self.calls += 1
            raise TimeoutError("probe timed out")

    logger, handler = _test_logger("orca_progress_tray.test_timeout")
    task = make_stalled()
    fresh = snap(task)
    runner = TimeoutRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner, logger=logger)
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    result = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert result.status == "error" and result.sent is False
    assert "超时" in result.message
    assert "12 秒" in result.message
    assert runner.calls == 1
    state = prober.state_for("t1")
    assert state["probe_count"] == 0
    assert state["last_error_at"] == pytest.approx(NOW)
    assert "超时" in state["last_error"]
    assert len([r for r in handler.records if r.levelno >= logging.WARNING]) == 1
    assert prober.auto_probe_candidates(snapshot, NOW + 299.0) == []
    assert [t.id for t in prober.auto_probe_candidates(snapshot, NOW + 300.0)] == ["t1"]


def test_fallback_dispatch_command_always_carries_from_creator_session(tmp_path: Path) -> None:
    task = make_stalled(
        dispatch="ctx_dispatch_only", session=None, bot="Boss", item_number=103
    )
    task.creator_orca_session_id = "creator-session-1"
    task.item_chat_id = ""
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)
    snapshot = snap(task)
    prober.apply_state(snapshot, NOW)
    result = prober.probe_task(snapshot.tasks[0], manual=False, now=NOW)
    assert result.status == "sent" and result.sent is True
    args = runner.calls[0]["args"]
    assert args[0:4] == ["orca", "orchestration", "send", "--environment"]
    assert args[args.index("--from") + 1] == "orca_session_id:creator-session-1"
    assert args[args.index("--to") + 1] == "dispatch:ctx_dispatch_only"
    assert args[args.index("--subject") + 1] == "状态探活"
    assert args[args.index("--body") + 1] == PROBE_TEXT
    assert "--json" in args


# ---------------------------------------------------------------------------
# UI button states & click signal
# ---------------------------------------------------------------------------


def test_probe_button_states_and_click_signal(qapp, tmp_path: Path) -> None:
    task = make_stalled(percent=42.0, eta_text="可能卡住（已静默 14 分钟）")
    fresh = snap(task)
    runner = FakeRunner()
    prober = build_prober(tmp_path, lambda: fresh, runner)

    # 0/2: visible & enabled "探活".
    s0 = snap(task)
    prober.apply_state(s0, NOW)
    panel0 = FloatingPanel(s0, pinned=True, preview_time=NOW)
    assert panel0.probe_button_state(s0.tasks[0], NOW) == (True, True, "探活")
    img0 = panel0.render_image(2.0)
    assert img0.width() == 368 * 2
    assert len(panel0._probe_button_rects) == 1
    rect0, btn_task0 = panel0._probe_button_rects[0]
    assert btn_task0.id == "t1"
    assert "0-Token" in panel0._tooltip_at(rect0.center())
    clicks: list[str] = []
    panel0.probe_clicked.connect(lambda item: clicks.append(item.id))
    panel0.show()
    qapp.processEvents()
    QTest.mouseClick(panel0, Qt.MouseButton.LeftButton, pos=rect0.center().toPoint())
    qapp.processEvents()
    assert clicks == ["t1"]
    panel0.hide()

    # After probe #1: cooldown → visible but disabled with remaining cooldown label.
    assert prober.probe_task(s0.tasks[0], manual=False, now=NOW).status == "sent"
    s1 = snap(task)
    prober.apply_state(s1, NOW + 1.0)
    panel1 = FloatingPanel(s1, pinned=True, preview_time=NOW + 1.0)
    assert panel1.probe_button_state(s1.tasks[0], NOW + 1.0) == (True, False, "冷却 15m")
    assert panel1.probe_button_state(s1.tasks[0], NOW + 840.0) == (True, False, "冷却 1m")
    panel1.render_image(2.0)
    rect1, _ = panel1._probe_button_rects[0]
    assert "冷却中" in panel1._tooltip_at(rect1.center())
    clicks1: list[str] = []
    panel1.probe_clicked.connect(lambda item: clicks1.append(item.id))
    panel1.show()
    qapp.processEvents()
    QTest.mouseClick(panel1, Qt.MouseButton.LeftButton, pos=rect1.center().toPoint())
    qapp.processEvents()
    assert clicks1 == []  # disabled button never emits
    panel1.hide()

    # After probe #2: still disabled during wait; then lost red hides the button.
    s2 = snap(task)
    prober.apply_state(s2, NOW + 900.0)
    assert prober.probe_task(s2.tasks[0], manual=False, now=NOW + 900.0).status == "sent"
    s3 = snap(task)
    prober.apply_state(s3, NOW + 901.0)
    panel3 = FloatingPanel(s3, pinned=True, preview_time=NOW + 901.0)
    assert panel3.probe_button_state(s3.tasks[0], NOW + 901.0) == (True, False, "冷却 15m")
    assert "已达探活上限" in s3.tasks[0].probe_hint
    panel3.render_image(2.0)
    assert len(panel3._probe_button_rects) == 1

    s4 = snap(task)
    prober.apply_state(s4, NOW + 1800.0)
    assert s4.tasks[0].probe_lost is True
    panel4 = FloatingPanel(s4, pinned=True, preview_time=NOW + 1800.0)
    assert panel4.probe_button_state(s4.tasks[0], NOW + 1800.0) == (False, False, "")
    panel4.render_image(2.0)
    assert panel4._probe_button_rects == []
    assert panel4._tooltip_at(panel4._title_tooltip_rects[0][0].center()).endswith(LOST_TEXT)


def test_lost_snapshot_tooltip_and_icon_state(qapp) -> None:
    from orca_progress_tray.icons import make_tray_icon, render_icon_image

    lost_task = make_stalled()
    lost_task.is_stalled = True
    lost_task.probe_lost = True
    lost_task.probe_count = 2
    lost_task.eta_text = LOST_TEXT
    snapshot = Snapshot(tasks=[lost_task], refreshed_at=NOW)
    assert snapshot.tray_state == TrayState.LOST
    assert snapshot.lost_count == 1
    assert snapshot.tooltip() == "Orca 进度：1 运行中（1 疑似失联）｜0 待拍板"
    icon = make_tray_icon(TrayState.LOST, 1)
    assert not icon.isNull()
    image = render_icon_image(TrayState.LOST, 1, 64)
    assert image.width() == 64 and image.height() == 64
    # Idle with a lost waiting-worker task also surfaces lost.
    idle_lost = Snapshot(tasks=[], needs_you=[])
    assert idle_lost.tray_state == TrayState.IDLE
    idle_snapshot = Snapshot(tasks=[lost_task], refreshed_at=NOW, needs_you=[])
    assert "疑似失联" in idle_snapshot.tooltip()
