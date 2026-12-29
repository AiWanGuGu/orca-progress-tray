from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest

from orca_progress_tray.collector import (
    STALL_PREFIX,
    RetryStatus,
    build_retry_summary,
    classify_retry_status,
    format_stalled_compact_duration,
    looks_like_retry_status,
    parse_retry_status,
)
from orca_progress_tray.floating_window import FloatingPanel, FloatingProgressWindow
from orca_progress_tray.models import Snapshot, TaskItem, TaskStatus
from orca_progress_tray.tray_app import TrayController

from conftest import FakeOrca, message_payload, tool_call_payload, utc_db


def _status_payload(
    text: str,
    *,
    attempt: Optional[int] = None,
    failure_kind: str = "providerRetrying",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "status",
        "tone": "warning",
        "text": text,
    }
    if failure_kind:
        failure: dict[str, Any] = {"kind": failure_kind}
        if attempt is not None:
            failure["retry"] = {"attempt": attempt, "error": "provider.transport", "cause": text}
        body["failure"] = failure
    return {"body": body}


def _status_row(
    sequence: int,
    observed_ms: int,
    text: str,
    *,
    attempt: Optional[int] = None,
    failure_kind: str = "providerRetrying",
) -> dict[str, Any]:
    return {
        "sequence": sequence,
        "kind": "status",
        "observedAt": observed_ms,
        "payload": _status_payload(text, attempt=attempt, failure_kind=failure_kind),
    }


def _add_retry_worker(
    env: FakeOrca,
    rows: list[dict[str, Any]],
    *,
    last_activity_ms: Optional[int] = None,
    session_heartbeat_ms: Optional[int] = None,
) -> None:
    item_last = env.now_ms - 5_000 if last_activity_ms is None else last_activity_ms
    heartbeat = item_last if session_heartbeat_ms is None else session_heartbeat_ms
    env.add_item(
        "task-retry",
        12,
        "coder-id",
        "羊丢了发布台 · 修复发布更新后预览异常",
        "working",
        created_ms=env.now_ms - 20 * 60_000,
        last_activity_ms=item_last,
        chat_id="sess-retry",
    )
    env.link_dispatch("task-retry", "ctx-retry")
    env.add_worker(
        "ctx-retry",
        origin_ref="bot-item:task-retry",
        assignee_session_id="sess-retry",
        dispatched_at=utc_db(env.now - 20 * 60),
        wd_created_at=utc_db(env.now - 20 * 60),
        task_title="羊丢了发布台任务",
    )
    env.add_session(
        "sess-retry",
        last_activity_ms=heartbeat,
        provider_activity_ms=heartbeat,
        chat_activity_ms=heartbeat,
        journal_rows=rows,
    )


def _insert_journal_row(
    env: FakeOrca,
    session_id: str,
    sequence: int,
    kind: str,
    payload: dict[str, Any],
    observed_ms: int,
    *,
    message_role: Optional[str] = None,
) -> None:
    with env._connect(env.session_db) as conn:
        conn.execute(
            "INSERT INTO journal_items (session_id, sequence, kind, message_role, "
            "assistant_prose, payload_json, placement_json, live_work) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                sequence,
                kind,
                message_role,
                0,
                json.dumps(payload, ensure_ascii=False),
                json.dumps({"observedAt": observed_ms}),
                0,
            ),
        )


def test_retry_text_detection_and_classification() -> None:
    assert looks_like_retry_status("OpenCode hit a temporary problem and is retrying. Retry 2.\nECONNRESET: socket closed")
    assert looks_like_retry_status("Can't reach opencode.ai. (getaddrinfo ENOTFOUND opencode.ai)")
    assert not looks_like_retry_status("Tidied memory · 3 changes")
    assert not looks_like_retry_status("Context compacted")

    econn = parse_retry_status(
        _status_payload(
            "OpenCode hit a temporary problem and is retrying. Retry 2.\nECONNRESET: The socket connection was closed unexpectedly.",
            attempt=2,
        ),
        observed_at=100.0,
    )
    assert econn is not None
    assert (econn.reason_kind, econn.code, econn.retry_count) == ("network", "ECONNRESET", 2)
    assert "ECONNRESET" in econn.message

    enot = parse_retry_status(
        _status_payload(
            "OpenCode hit a temporary problem and is retrying. Retry 9.\nCan't reach opencode.ai. Check the network connection. (getaddrinfo ENOTFOUND opencode.ai)"
        ),
        observed_at=200.0,
    )
    assert enot is not None
    assert (enot.reason_kind, enot.code, enot.retry_count) == ("network", "ENOTFOUND", 9)

    limited = parse_retry_status(
        _status_payload(
            "OpenCode is rate-limited and retrying. Retry 11. 已达 Token Plan 用量上限：请升级 Token Plan 套餐或购买积分补充用量 (2056)"
        ),
        observed_at=300.0,
    )
    assert limited is not None
    assert (limited.reason_kind, limited.code) == ("rate_limit", "usage limit")
    summary = build_retry_summary(limited, 300.0)
    assert summary == "模型额度受限（usage limit）· 需切换模型"

    rl = parse_retry_status(
        _status_payload("OpenCode is rate-limited and retrying. Retry 3. HTTP 429 Too Many Requests"),
        observed_at=400.0,
    )
    assert rl is not None
    assert rl.reason_kind == "rate_limit" and rl.code == "429"
    assert "模型限流重试中（429）" in build_retry_summary(rl, 400.0)

    timeout = parse_retry_status(
        _status_payload("OpenCode hit a temporary problem and is retrying. Retry 4. Timed out waiting for WebSocket data"),
        observed_at=500.0,
    )
    assert timeout is not None
    assert timeout.reason_kind == "timeout"
    assert format_stalled_compact_duration(44 * 60) == "44m"
    assert format_stalled_compact_duration(2 * 3600 + 5 * 60) == "2h 05m"
    assert classify_retry_status("OpenCode hit its usage limit.") == ("rate_limit", "usage limit")


def test_collector_fast_escalates_econnreset_retry_2(fake_orca: FakeOrca) -> None:
    env = fake_orca
    raw_text = (
        "OpenCode hit a temporary problem and is retrying. Retry 2.\n"
        "ECONNRESET: The socket connection was closed unexpectedly. For more information, pass `verbose: true`"
    )
    _add_retry_worker(
        env,
        [_status_row(1, env.now_ms - 5_000, raw_text, attempt=2)],
    )

    snapshot = env.collector().collect()
    task = snapshot.tasks[0]

    assert task.is_stalled is True
    assert task.is_retry_stalled is True
    assert task.stall_kind == "retry"
    assert task.stall_reason_kind == "network"
    assert task.stall_reason_code == "ECONNRESET"
    assert task.stall_badge == "重试卡住"
    assert "模型断连重试中（ECONNRESET）" in task.stall_summary
    assert "已停滞" in task.stall_summary
    assert raw_text in task.stall_note
    assert task.stall_retry_count == 2
    assert task.stage.startswith(task.stall_summary)
    assert task.eta_text == task.stall_summary
    assert snapshot.stalled_count == 1
    assert snapshot.retry_stalled_count == 1
    assert snapshot.header_pill_text == "1 项卡住"


def test_collector_enotfound_retry_reports_elapsed_12m(fake_orca: FakeOrca) -> None:
    env = fake_orca
    text = (
        "OpenCode hit a temporary problem and is retrying. Retry 9.\n"
        "Can't reach opencode.ai. Check the network connection. (getaddrinfo ENOTFOUND opencode.ai)"
    )
    _add_retry_worker(
        env,
        [_status_row(1, env.now_ms - 12 * 60_000, text, attempt=9)],
    )
    snapshot = env.collector().collect()
    task = snapshot.tasks[0]
    assert task.is_retry_stalled is True
    assert task.stall_reason_code == "ENOTFOUND"
    assert task.stall_summary == "网络无法连接（ENOTFOUND）· 已停滞 12m"
    assert "ENOTFOUND" in task.stall_note and "Retry 9" in task.stall_note


def test_collector_usage_limit_shows_switch_model_hint(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_retry_worker(
        env,
        [
            _status_row(
                1,
                env.now_ms - 3_000,
                "OpenCode is rate-limited and retrying. Retry 5. 已达 Token Plan 用量上限：请升级 Token Plan 套餐 (2056)",
                attempt=5,
            )
        ],
    )
    snapshot = env.collector().collect()
    task = snapshot.tasks[0]
    assert task.is_retry_stalled is True
    assert task.stall_kind == "retry"
    assert task.stall_reason_kind == "rate_limit"
    assert task.stall_reason_code == "usage limit"
    assert task.stall_summary == "模型额度受限（usage limit）· 需切换模型"


def test_retry_waits_for_60s_only_when_below_retry_2(fake_orca: FakeOrca) -> None:
    env = fake_orca
    text = "Can't reach opencode.ai. Check the network connection. (getaddrinfo ENOTFOUND opencode.ai)"
    _add_retry_worker(env, [_status_row(1, env.now_ms - 30_000, text, failure_kind="")])
    early = env.collector().collect().tasks[0]
    assert early.is_stalled is False
    assert early.is_retry_stalled is False
    assert early.stall_kind == ""

    # 35 seconds later the same single retry row has lasted 65s (>= 60s).
    env.now += 35.0
    late = env.collector().collect().tasks[0]
    assert late.is_retry_stalled is True
    assert late.stall_reason_code == "ENOTFOUND"
    assert late.stall_summary == "网络无法连接（ENOTFOUND）· 已停滞 1m"


def test_collector_clears_retry_warning_after_normal_output(fake_orca: FakeOrca) -> None:
    env = fake_orca
    text = "OpenCode hit a temporary problem and is retrying. Retry 2.\nECONNRESET: The socket connection was closed unexpectedly."
    _add_retry_worker(env, [_status_row(1, env.now_ms - 10_000, text, attempt=2)])
    first = env.collector().collect()
    assert first.tasks[0].is_retry_stalled is True

    # New productive tool call (higher sequence, newer timestamp) supersedes retry.
    _insert_journal_row(
        env,
        "sess-retry",
        2,
        "tool-call",
        tool_call_payload("bash"),
        env.now_ms - 1_000,
    )
    second = env.collector().collect()
    task = second.tasks[0]
    assert task.is_stalled is False
    assert task.is_retry_stalled is False
    assert task.stall_kind == ""
    assert task.stall_summary == ""
    assert task.stall_note == ""
    assert task.stage == "调用工具：bash"
    assert second.retry_stalled_count == 0
    assert second.header_pill_text == "1 个运行中"


def test_silent_worker_not_masked_by_fake_heartbeat(fake_orca: FakeOrca) -> None:
    env = fake_orca
    _add_retry_worker(
        env,
        [
            {
                "sequence": 1,
                "kind": "tool-call",
                "payload": tool_call_payload("shell"),
                "observedAt": env.now_ms - 9 * 60_000,
            }
        ],
        last_activity_ms=env.now_ms - 2_000,
        session_heartbeat_ms=env.now_ms - 2_000,
    )
    snapshot = env.collector().collect()
    task = snapshot.tasks[0]
    assert task.is_stalled is True
    assert task.is_silent_stalled is True
    assert task.stall_kind == "silent"
    assert task.stall_badge == "疑似卡住"
    assert task.stall_summary == "疑似卡住 · 已 9m 无新进展"
    assert "已 9m 无新进展" in task.stage
    assert task.eta_text == task.stall_summary
    assert "调用工具：shell" in task.stage
    assert snapshot.header_pill_text == "1 项卡住"
    assert snapshot.tray_state.value == "stalled"


def test_recent_productive_output_with_fresh_heartbeat_is_not_stalled(fake_orca: FakeOrca) -> None:
    env = fake_orca
    env.add_item("ok", 1, "coder-id", "正常推进任务", "working", chat_id="ok-sess")
    env.link_dispatch("ok", "ctx-ok")
    env.add_worker(
        "ctx-ok",
        origin_ref="bot-item:ok",
        assignee_session_id="ok-sess",
        dispatched_at=utc_db(env.now - 120),
        wd_created_at=utc_db(env.now - 120),
    )
    env.add_session(
        "ok-sess",
        last_activity_ms=env.now_ms - 1_000,
        journal_rows=[
            {
                "sequence": 1,
                "kind": "tool-call",
                "payload": tool_call_payload("read"),
                "observedAt": env.now_ms - 30_000,
            }
        ],
    )
    ok_task = env.collector().collect().tasks[0]
    assert ok_task.is_stalled is False
    assert ok_task.stall_kind == ""


def _retry_task(*, dispatch_id: str = "ctx_retry_ui", reason_kind: str = "network") -> TaskItem:
    if reason_kind == "network":
        summary = "模型断连重试中（ECONNRESET）· 已停滞 44m"
        code = "ECONNRESET"
    else:
        summary = "模型额度受限（usage limit）· 需切换模型"
        code = "usage limit"
    return TaskItem(
        id="task-retry-ui",
        title="羊丢了发布台 · 修复预览异常",
        bot="Boss",
        bot_id="coder-id",
        item_number=12,
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        stage=f"{summary} · 调用工具：shell",
        started_at=0.0,
        round_started_at=0.0,
        total_started_at=0.0,
        updated_at=1000.0,
        last_activity_at=1000.0,
        is_stalled=True,
        stalled_seconds=44 * 60,
        dispatch_id=dispatch_id,
        stall_kind="retry",
        stall_reason_kind=reason_kind,
        stall_reason_code=code,
        stall_badge="重试卡住",
        stall_summary=summary,
        stall_note=(
            "OpenCode hit a temporary problem and is retrying. Retry 2.\n"
            "ECONNRESET: The socket connection was closed unexpectedly."
        ),
        stall_retry_count=2,
        stall_since=0.0,
    )


def test_retry_card_warning_render_action_button_tooltip_and_compact(qapp) -> None:
    task = _retry_task()
    snapshot = Snapshot(tasks=[task], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    image = panel.render_image(2.0)
    assert image.width() == 368 * 2

    # Warning card id + warm left bar distinct from normal dark card.
    assert task.id in panel._warning_card_ids
    bar_pixel = image.pixelColor(int(20.0 * 2), int((54.0 + 52.0) * 2))
    assert bar_pixel.red() > 180 and bar_pixel.red() > bar_pixel.blue() + 80

    # Retry cards replace the probe button with a direct "去处理 →" button.
    assert panel._probe_button_rects == []
    assert panel.action_button_state(task) == (True, True, "去处理 →")
    assert len(panel._stall_action_rects) == 1
    rect, btn_task = panel._stall_action_rects[0]
    assert btn_task is task
    assert "去处理" in panel._tooltip_at(rect.center())

    title_rect, _ = panel._title_tooltip_rects[0]
    tooltip = panel._tooltip_at(title_rect.center())
    assert "模型断连重试中（ECONNRESET）" in tooltip
    assert "Retry 2" in tooltip and "ECONNRESET: The socket connection" in tooltip

    emitted: list[Any] = []
    panel.open_orca_requested.connect(emitted.append)
    panel.show()
    qapp.processEvents()
    QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    qapp.processEvents()
    assert emitted == [task]
    panel.hide()

    # Header pill + compact mini-bar surface the abnormal count/text/colour.
    assert snapshot.header_pill_text == "1 项卡住"
    panel.set_collapsed(True)
    panel.render_image(2.0)
    assert "1 项卡住" in panel._compact_summary_text
    assert "0 Token" in panel._compact_summary_text


def test_header_pill_prioritizes_warning_when_mixed_with_running() -> None:
    healthy = TaskItem(
        id="healthy",
        title="正常运行任务",
        status=TaskStatus.RUNNING,
        started_at=990.0,
        last_activity_at=999.0,
    )
    stalled = _retry_task()
    snapshot = Snapshot(tasks=[healthy, stalled], refreshed_at=1000.0, source="test")
    assert snapshot.running_count == 2
    assert snapshot.stalled_count == 1
    assert snapshot.header_pill_text == "运行 1 · 卡住 1"


def test_silent_card_action_label_and_probe_both_available(qapp) -> None:
    silent = TaskItem(
        id="silent-ui",
        title="长静默任务",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        stage="疑似卡住 · 已 9m 无新进展 · 调用工具：shell",
        started_at=960.0,
        last_activity_at=999.0,
        updated_at=999.0,
        is_stalled=True,
        stalled_seconds=9 * 60,
        dispatch_id="ctx_silent_ui",
        stall_kind="silent",
        stall_reason_kind="silent",
        stall_badge="疑似卡住",
        stall_summary="疑似卡住 · 已 9m 无新进展",
    )
    snapshot = Snapshot(tasks=[silent], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)
    assert panel.action_button_state(silent) == (True, True, "去查看 →")
    assert len(panel._stall_action_rects) == 1
    assert silent.id in panel._warning_card_ids
    emitted: list[Any] = []
    panel.open_orca_requested.connect(emitted.append)
    panel.show()
    qapp.processEvents()
    rect, _ = panel._stall_action_rects[0]
    QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=rect.center().toPoint())
    qapp.processEvents()
    assert emitted == [silent]
    panel.hide()


def test_tray_bubble_dedupes_per_dispatch_and_reason_kind(qapp, tmp_path: Path) -> None:
    snapshot = Snapshot(tasks=[_retry_task(dispatch_id="ctx_retry_ui")], refreshed_at=1000.0, source="test")
    settings = QSettings(str(tmp_path / "stall_alert.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(snapshot, settings=settings, persist=False)

    class FakeThread:
        collector = None

        def request_refresh(self) -> None:
            pass

    prober_stub = SimpleNamespace(
        auto_probe=False,
        apply_state=lambda snap, now=None: snap,
        auto_probe_candidates=lambda snap, now=None: [],
    )
    controller = TrayController(
        qapp,
        window,
        FakeThread(),
        tmp_path / "tray.log",
        prober=prober_stub,  # type: ignore[arg-type]
        open_item_func=lambda *_a, **_k: None,
    )
    messages: list[tuple[Any, ...]] = []
    controller.tray.showMessage = lambda *args, **kwargs: messages.append(args)  # type: ignore[method-assign]
    try:
        controller.on_snapshot(snapshot)
        controller.on_snapshot(snapshot)
        assert len(messages) == 1
        assert "羊丢了发布台" in str(messages[0][1])
        assert "模型断连重试中（ECONNRESET）" in str(messages[0][1])

        # Different reason_kind for the same dispatch alerts once more.
        rate_task = _retry_task(dispatch_id="ctx_retry_ui", reason_kind="rate_limit")
        rate_snap = Snapshot(tasks=[rate_task], refreshed_at=1001.0, source="test")
        controller.on_snapshot(rate_snap)
        controller.on_snapshot(rate_snap)
        assert len(messages) == 2
        assert "模型额度受限（usage limit）" in str(messages[1][1])

        # Recovery clears the guard, so a later relapse alerts exactly once again.
        recovered = Snapshot(
            tasks=[
                TaskItem(
                    id="task-retry-ui",
                    title="恢复任务",
                    status=TaskStatus.RUNNING,
                    dispatch_id="ctx_retry_ui",
                    started_at=990.0,
                    last_activity_at=999.0,
                )
            ],
            refreshed_at=1002.0,
            source="test",
        )
        controller.on_snapshot(recovered)
        assert len(messages) == 2
        relapse = Snapshot(
            tasks=[_retry_task(dispatch_id="ctx_retry_ui", reason_kind="network")],
            refreshed_at=1003.0,
            source="test",
        )
        controller.on_snapshot(relapse)
        controller.on_snapshot(relapse)
        assert len(messages) == 3
        assert "模型断连重试中（ECONNRESET）" in str(messages[2][1])
    finally:
        controller._quitting = False
        controller.tray.hide()
        window.hide()
