from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtTest import QTest

from orca_progress_tray import orca_launcher
from orca_progress_tray.floating_window import (
    CARD_H,
    COMPACT_H,
    CONTENT_BOTTOM,
    CONTENT_TOP,
    EMPTY_BODY_H,
    FOOTER_H,
    HEADER_H,
    FloatingPanel,
    FloatingProgressWindow,
)
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus
from orca_progress_tray.orca_launcher import (
    OpenItemResult,
    build_orca_item_deep_link,
    open_orca_item,
)
from orca_progress_tray.prober import Prober
from orca_progress_tray.tray_app import TrayController

from conftest import FakeOrca


def test_build_deep_link_formats_and_rejects_unsafe_values() -> None:
    bot_id = "12345678-1234-1234-1234-1234567890ab"
    assert (
        build_orca_item_deep_link(bot_id, 138)
        == f"orca://bot/{bot_id}?botItem=138"
    )
    assert build_orca_item_deep_link(bot_id, None) == f"orca://bot/{bot_id}"
    assert build_orca_item_deep_link(bot_id, 0) == f"orca://bot/{bot_id}"
    assert build_orca_item_deep_link(bot_id, -3) == f"orca://bot/{bot_id}"
    assert build_orca_item_deep_link(bot_id, 10_000_000_000) == f"orca://bot/{bot_id}"
    assert build_orca_item_deep_link("", 138) is None
    assert build_orca_item_deep_link("bad id/with?stuff", 138) is None
    assert build_orca_item_deep_link("bot.with.dot", 138) is None


def test_open_orca_item_prefers_deep_link(monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orca_launcher, "_open_uri", lambda uri: calls.append(("uri", uri)) or True)
    monkeypatch.setattr(orca_launcher, "_focus_orca_window", lambda: calls.append(("focus",)) or True)
    monkeypatch.setattr(orca_launcher, "_launch_orca", lambda uri=None: calls.append(("launch", uri)) or True)

    result = open_orca_item("bot-123", 138)

    assert result.ok is True and result.method == "deep-link"
    assert result.uri == "orca://bot/bot-123?botItem=138"
    assert "138" in result.message
    # Orca's single-instance handler routes the URI; we also foreground the
    # existing window afterwards so it never stays minimized behind.
    assert calls == [
        ("uri", "orca://bot/bot-123?botItem=138"),
        ("focus",),
    ]


def test_open_orca_item_falls_back_to_focusing_window_with_hint(monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orca_launcher, "_open_uri", lambda uri: calls.append(("uri", uri)) or False)
    monkeypatch.setattr(orca_launcher, "_focus_orca_window", lambda: calls.append(("focus",)) or True)
    monkeypatch.setattr(orca_launcher, "_launch_orca", lambda uri=None: calls.append(("launch", uri)) or True)

    result = open_orca_item("bot-123", 160)

    assert result.ok is True and result.method == "focus-window"
    assert "已还原并置顶 Orca 窗口" in result.message
    assert "待你拍板 / Needs you" in result.message
    assert calls[0] == ("uri", "orca://bot/bot-123?botItem=160")
    assert ("focus",) in calls
    assert not any(call[0] == "launch" for call in calls)


def test_open_orca_item_launches_orca_when_no_window(monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orca_launcher, "_open_uri", lambda uri: False)
    monkeypatch.setattr(orca_launcher, "_focus_orca_window", lambda: False)
    monkeypatch.setattr(orca_launcher, "_launch_orca", lambda uri=None: calls.append(uri) or True)

    result = open_orca_item("bot-123", 20)

    assert result.ok is True and result.method == "launch-orca"
    assert "已启动 Orca" in result.message
    assert calls == ["orca://bot/bot-123?botItem=20"]


def test_open_orca_item_failure_is_graceful(monkeypatch) -> None:
    monkeypatch.setattr(orca_launcher, "_open_uri", lambda uri: False)
    monkeypatch.setattr(orca_launcher, "_focus_orca_window", lambda: False)
    monkeypatch.setattr(orca_launcher, "_launch_orca", lambda uri=None: False)

    result = open_orca_item("", None)

    assert result.ok is False and result.method == "failed"
    assert "未能唤起 Orca" in result.message


def test_open_orca_item_without_bot_id_skips_uri_and_focuses(monkeypatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(orca_launcher, "_open_uri", lambda uri: calls.append(("uri", uri)) or True)
    monkeypatch.setattr(orca_launcher, "_focus_orca_window", lambda: calls.append(("focus",)) or True)
    monkeypatch.setattr(orca_launcher, "_launch_orca", lambda uri=None: calls.append(("launch", uri)) or True)

    result = open_orca_item("", None)

    assert result.ok is True and result.method == "focus-window"
    assert calls == [("focus",)]


def _waiting_snapshot() -> tuple[Snapshot, TaskItem]:
    task = TaskItem(
        id="wait-item",
        title="等待主人确认排班信息",
        bot="Boss",
        bot_id="boss-id",
        status=TaskStatus.WAITING,
        executor="等待中",
        executor_kind="waiting",
        stage="等待主人拍板",
        started_at=960.0,
        round_started_at=960.0,
        total_started_at=960.0,
        updated_at=999.0,
        last_activity_at=995.0,
        item_uid="wait-item",
        item_number=160,
    )
    snapshot = Snapshot(
        tasks=[task],
        needs_you=[
            NeedsYouItem("待拍板事项 A", "Boss", "need-a", 160, "boss-id"),
            NeedsYouItem("待拍板事项 B", "代码开发", "need-b", 20, "coder-id"),
        ],
        refreshed_at=1000.0,
        source="test",
    )
    return snapshot, task


def test_waiting_cards_hidden_and_needs_you_button_render_and_click(qapp) -> None:
    snapshot, _waiting = _waiting_snapshot()
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)

    # Waiting cards are never shown in the floating list anymore.
    assert panel._display_tasks() == []
    assert panel._title_tooltip_rects == []
    assert panel.height() == HEADER_H + EMPTY_BODY_H + FOOTER_H
    assert not hasattr(panel, "_action_button_rects")
    assert not panel._needs_action_rect.isEmpty()
    assert "去拍板" in panel._tooltip_at(panel._needs_action_rect.center())

    emitted: list[Any] = []
    panel.open_orca_requested.connect(emitted.append)
    panel.show()
    qapp.processEvents()
    # Footer needs-you button opens a chooser when several items are pending.
    QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=panel._needs_action_rect.center().toPoint())
    qapp.processEvents()
    menu = panel._needs_menu
    assert menu is not None and len(menu.actions()) == 2
    menu.actions()[0].trigger()
    qapp.processEvents()
    assert emitted[-1] is snapshot.needs_you[0]
    menu.hide()
    panel.hide()


def test_floating_list_shows_only_running_and_completed_cards(qapp) -> None:
    running = TaskItem(id="run", title="执行中任务", started_at=990.0, last_activity_at=999.0)
    completed = TaskItem(
        id="done",
        title="已完成任务",
        status=TaskStatus.COMPLETED,
        started_at=900.0,
        last_activity_at=990.0,
    )
    waiting = TaskItem(
        id="wait",
        title="等待主人确认的卡片不应出现",
        status=TaskStatus.WAITING,
        executor="等待中",
        executor_kind="waiting",
        started_at=960.0,
        last_activity_at=995.0,
        item_number=167,
    )
    snapshot = Snapshot(tasks=[running, waiting, completed], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)

    assert [task.id for task in panel._display_tasks()] == ["run", "done"]
    assert [task.id for _, task in panel._title_tooltip_rects] == ["run", "done"]
    expected_height = HEADER_H + CONTENT_TOP + 2 * CARD_H + 8 + CONTENT_BOTTOM + FOOTER_H
    assert panel.height() == expected_height
    assert panel._needs_action_rect.isEmpty()  # no needs-you items -> no footer action


def test_waiting_only_snapshot_shows_empty_state_and_idle_pill(qapp) -> None:
    snapshot, _waiting = _waiting_snapshot()
    snapshot.needs_you = []
    assert snapshot.waiting_count == 1
    assert snapshot.header_pill_text == "当前空闲"
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    image = panel.render_image(2.0)
    assert image.width() == 368 * 2
    assert panel.height() == COMPACT_H
    assert panel.is_compact is True
    assert panel._display_tasks() == []
    assert panel._compact_summary_text == "当前空闲 · 0 Token"
    assert panel._title_tooltip_rects == []
    assert panel._probe_button_rects == []
    assert panel._has_flow_bars() is False


def test_single_needs_you_item_click_emits_directly(qapp) -> None:
    entry = NeedsYouItem("唯一的待拍板事项", "Boss", "need-only", 176, "boss-id")
    snapshot = Snapshot(needs_you=[entry], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)
    emitted: list[Any] = []
    panel.open_orca_requested.connect(emitted.append)
    panel.show()
    qapp.processEvents()
    QTest.mouseClick(panel, Qt.MouseButton.LeftButton, pos=panel._needs_action_rect.center().toPoint())
    qapp.processEvents()
    assert emitted == [entry]
    panel.hide()


def test_running_and_completed_cards_have_no_waiting_action_button(qapp) -> None:
    running = TaskItem(id="run", title="执行中任务", started_at=990.0, last_activity_at=999.0)
    completed = TaskItem(
        id="done",
        title="已完成任务",
        status=TaskStatus.COMPLETED,
        started_at=900.0,
        last_activity_at=990.0,
    )
    panel = FloatingPanel(
        Snapshot(tasks=[running, completed], refreshed_at=1000.0, source="test"),
        pinned=True,
        preview_time=1000.0,
    )
    panel.render_image(2.0)
    assert [task.id for task in panel._display_tasks()] == ["run", "done"]
    assert panel._needs_action_rect.isEmpty()
    assert panel._probe_button_rects == []


def test_window_forwards_panel_open_request(qapp, tmp_path: Path) -> None:
    snapshot, _waiting = _waiting_snapshot()
    settings = QSettings(str(tmp_path / "actions.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(snapshot, settings=settings, persist=False)
    emitted: list[Any] = []
    window.open_orca_requested.connect(emitted.append)
    window.panel.open_orca_requested.emit(snapshot.needs_you[0])
    assert emitted == [snapshot.needs_you[0]]


def test_tray_controller_open_item_uses_target_fields_and_balloon_hint(qapp, tmp_path: Path) -> None:
    snapshot, waiting = _waiting_snapshot()
    settings = QSettings(str(tmp_path / "tray_actions.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(snapshot, settings=settings, persist=False)

    class FakeThread:
        collector = None

        def __init__(self) -> None:
            self.refresh_calls = 0

        def request_refresh(self) -> None:
            self.refresh_calls += 1

    calls: list[tuple[str, Any]] = []

    def fake_open(bot_id: str, number: Optional[int]) -> OpenItemResult:
        calls.append((bot_id, number))
        return OpenItemResult(
            True,
            "focus-window",
            "已还原并置顶 Orca 窗口，请在「待你拍板 / Needs you」或「待办」中点击对应条目",
        )

    prober = Prober(
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
    )
    controller = TrayController(
        qapp,
        window,
        FakeThread(),
        tmp_path / "tray.log",
        prober=prober,
        open_item_func=fake_open,
    )
    messages: list[tuple[Any, ...]] = []
    controller.tray.showMessage = lambda *args, **kwargs: messages.append(args)  # type: ignore[method-assign]
    try:
        controller.on_open_orca_requested(snapshot.needs_you[0])
        assert calls[-1] == ("boss-id", 160)
        assert messages and "已还原并置顶 Orca 窗口" in str(messages[-1][1])
        assert "待拍板事项 A" in str(messages[-1][1])

        controller.on_open_orca_requested(waiting)
        assert calls[-1] == ("boss-id", 160)
        assert "等待主人确认排班信息" in str(messages[-1][1])
    finally:
        controller._quitting = False
        controller.tray.hide()
        window.hide()


def test_collector_populates_bot_id_for_waiting_and_needs_you(fake_orca: FakeOrca) -> None:
    env = fake_orca
    event_id = env.add_event(
        "wait-item",
        "status",
        {"from": "working", "to": "waiting", "note": "等待主人确认"},
        created_ms=env.now_ms - 10_000,
    )
    env.add_item(
        "wait-item",
        210,
        "boss-id",
        "等待主人确认的条目",
        "waiting",
        wait_event=event_id,
        last_event_id=event_id,
    )
    env.add_item("need-item", 211, "coder-id", "需要拍板的条目", "needs_you")

    snapshot = env.collector().collect()

    waiting = next(task for task in snapshot.tasks if task.id == "wait-item")
    assert waiting.bot_id == "boss-id"
    assert waiting.item_number == 210
    need = next(entry for entry in snapshot.needs_you if entry.uid == "need-item")
    assert need.bot_id == "coder-id"
    assert need.number == 211
    assert build_orca_item_deep_link(waiting.bot_id, waiting.item_number) == "orca://bot/boss-id?botItem=210"
    assert build_orca_item_deep_link(need.bot_id, need.number) == "orca://bot/coder-id?botItem=211"
