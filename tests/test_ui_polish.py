from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QPointF, QSettings, Qt
from PySide6.QtTest import QTest

from orca_progress_tray import floating_window
from orca_progress_tray.floating_window import (
    COMPACT_H,
    FOOTER_H,
    HEADER_H,
    PANEL_WIDTH,
    SHADOW_MARGIN,
    SNAP_EDGE_THRESHOLD,
    FloatingPanel,
    FloatingProgressWindow,
)
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus


def _running(
    *,
    uid: str = "run-1",
    title: str = "正在执行的任务",
    bot: str = "Boss",
    started_at: float = 960.0,
) -> TaskItem:
    return TaskItem(
        id=uid,
        title=title,
        bot=bot,
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        stage="调用工具：shell",
        started_at=started_at,
        round_started_at=started_at,
        total_started_at=started_at,
        updated_at=999.0,
        last_activity_at=999.0,
    )


def test_single_needs_you_shows_bot_and_title_with_right_action(qapp) -> None:
    entry = NeedsYouItem("打印机", "代码开发", "need-1", 20, "coder-id")
    snapshot = Snapshot(needs_you=[entry], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)

    assert panel.is_compact is False
    assert panel._needs_pill_text == "[代码开发] 打印机"
    assert "[代码开发]" in panel._needs_pill_elided
    assert "打印机" in panel._needs_pill_elided
    assert not panel._needs_action_rect.isEmpty()
    assert panel._needs_action_rect.right() == pytest.approx(PANEL_WIDTH - 14.0, abs=0.6)
    assert panel._needs_pill_rect.right() < panel._needs_action_rect.left()
    tip = panel._tooltip_at(panel._needs_pill_rect.center())
    assert "[代码开发] 打印机 · #20" in tip

    emitted: list[object] = []
    panel.open_orca_requested.connect(emitted.append)
    panel.show()
    qapp.processEvents()
    QTest.mouseClick(
        panel, Qt.MouseButton.LeftButton, pos=panel._needs_action_rect.center().toPoint()
    )
    qapp.processEvents()
    assert emitted == [entry]
    panel.hide()


def test_single_long_needs_you_elides_without_colliding_with_button(qapp) -> None:
    entry = NeedsYouItem(
        "非常非常长的待拍板任务标题用于验证优雅截断和完整悬停提示不会挤切右侧按钮",
        "一个名字也很长的机器人",
        "need-long",
        999,
        "bot-id",
    )
    panel = FloatingPanel(
        Snapshot(needs_you=[entry], refreshed_at=1000.0, source="test"),
        pinned=True,
        preview_time=1000.0,
    )
    panel.render_image(2.0)
    assert panel._needs_pill_text.startswith("[一个名字也很长的机器人]")
    assert len(panel._needs_pill_elided) <= len(panel._needs_pill_text)
    assert panel._needs_pill_rect.right() <= panel._needs_action_rect.left() - 4.0
    full_tip = panel._tooltip_at(panel._needs_pill_rect.center())
    assert entry.title in full_tip and "· #999" in full_tip


def test_multiple_needs_you_tooltip_and_menu_include_bot_title_and_number(qapp) -> None:
    entries = [
        NeedsYouItem("打印机", "代码开发", "a", 20, "coder-id"),
        NeedsYouItem("《产品宣传片》参考素材", "Boss", "b", 100, "boss-id"),
    ]
    snapshot = Snapshot(needs_you=entries, refreshed_at=1000.0, source="test")
    tip = snapshot.needs_you_tooltip()
    assert "待你拍板：2 项" in tip
    assert "• [代码开发] 打印机 · #20" in tip
    assert "• [Boss] 《产品宣传片》参考素材 · #100" in tip

    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)
    assert panel._needs_pill_text == "待你拍板：2 项"
    panel.show()
    qapp.processEvents()
    QTest.mouseClick(
        panel, Qt.MouseButton.LeftButton, pos=panel._needs_action_rect.center().toPoint()
    )
    qapp.processEvents()
    menu = panel._needs_menu
    assert menu is not None
    labels = [action.text() for action in menu.actions()]
    assert labels == ["[代码开发] 打印机 · #20", "[Boss] 《产品宣传片》参考素材 · #100"]
    menu.hide()
    panel.hide()


def test_idle_compact_capsule_and_auto_expand_contract(qapp) -> None:
    panel = FloatingPanel(Snapshot(refreshed_at=1000.0), pinned=True, preview_time=1000.0)
    assert panel.is_compact is True
    assert panel.collapsed is True
    assert panel.height() == COMPACT_H
    image = panel.render_image(2.0)
    assert image.width() == PANEL_WIDTH * 2
    assert image.height() == COMPACT_H * 2
    assert panel._compact_summary_text == "当前空闲 · 0 Token"
    assert panel._tooltip_at(QPointF(100, COMPACT_H / 2))

    # A running task arrives -> expands automatically.
    running = _running()
    expanded = Snapshot(tasks=[running], refreshed_at=1005.0, source="test")
    assert panel.set_snapshot(expanded) is True
    assert panel.is_compact is False
    assert panel.height() > COMPACT_H
    assert panel._display_tasks() == [running]

    # Back to idle -> auto collapses again.
    assert panel.set_snapshot(Snapshot(refreshed_at=1010.0)) is True
    assert panel.is_compact is True
    assert panel.height() == COMPACT_H

    # A new needs-you ask also expands automatically.
    entry = NeedsYouItem("拍板事项", "Boss", "n", 1, "boss-id")
    assert panel.set_snapshot(
        Snapshot(needs_you=[entry], refreshed_at=1015.0, source="test")
    ) is True
    assert panel.is_compact is False
    assert panel.height() == HEADER_H + 86 + FOOTER_H


def test_manual_collapse_and_expand_button_toggle(qapp) -> None:
    snapshot = Snapshot(
        tasks=[_running()],
        needs_you=[NeedsYouItem("拍板事项", "Boss", "n", 1, "boss-id")],
        refreshed_at=1000.0,
        source="test",
    )
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)
    expanded_h = panel.height()
    assert expanded_h > COMPACT_H
    assert panel._hit_button(panel.collapse_button_rect.center()) == "collapse"
    assert panel._button_tooltips["collapse"] == "收起成迷你条"

    toggles: list[bool] = []
    panel.collapsed_toggled.connect(toggles.append)
    panel.show()
    qapp.processEvents()
    QTest.mouseClick(
        panel, Qt.MouseButton.LeftButton, pos=panel.collapse_button_rect.center().toPoint()
    )
    qapp.processEvents()
    assert panel.is_compact is True
    assert panel.height() == COMPACT_H
    assert toggles == [True]
    assert panel._button_tooltips["collapse"] == "展开悬浮窗"
    assert "运行中" in panel._compact_summary_text
    assert "待拍板" in panel._compact_summary_text

    panel.render_image(2.0)
    assert panel._hit_button(panel.collapse_button_rect.center()) == "collapse"
    QTest.mouseClick(
        panel, Qt.MouseButton.LeftButton, pos=panel.collapse_button_rect.center().toPoint()
    )
    qapp.processEvents()
    assert panel.is_compact is False
    assert panel.height() == expanded_h
    assert toggles == [True, False]
    panel.hide()


def test_window_resizes_with_compact_and_restores_bottom_anchor(qapp, tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "compact.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(
        Snapshot(refreshed_at=1000.0),
        settings=settings,
        persist=False,
    )
    assert window.height() == COMPACT_H + SHADOW_MARGIN * 2
    avail = qapp.primaryScreen().availableGeometry()
    window.move(avail.left() + 60, avail.bottom() - window.height() + 1)
    window.show()
    qapp.processEvents()
    bottom_before = window.y() + window.height()
    window.set_snapshot(
        Snapshot(tasks=[_running()], refreshed_at=1005.0, source="test")
    )
    qapp.processEvents()
    assert window.height() > COMPACT_H + SHADOW_MARGIN * 2
    assert window.y() + window.height() == pytest.approx(bottom_before, abs=2)
    window.set_snapshot(Snapshot(refreshed_at=1010.0))
    qapp.processEvents()
    assert window.height() == COMPACT_H + SHADOW_MARGIN * 2
    assert window.y() + window.height() == pytest.approx(bottom_before, abs=2)
    window.hide()


def test_snap_position_edges_threshold_and_clamp(qapp, tmp_path: Path) -> None:
    settings = QSettings(str(tmp_path / "snap.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(
        Snapshot(tasks=[_running()], refreshed_at=1000.0, source="test"),
        settings=settings,
        persist=False,
    )
    screen = qapp.primaryScreen()
    avail = screen.availableGeometry()
    w, h = window.width(), window.height()
    max_x = avail.right() - w + 1
    max_y = avail.bottom() - h + 1
    assert max_x >= avail.left() and max_y >= avail.top()
    mid_y = avail.top() + max(0, (avail.height() - h) // 2)
    mid_x = avail.left() + max(0, (avail.width() - w) // 2)

    # Clamp far outside screen (never lost off-screen).
    assert window.snap_position(QPoint(avail.left() - 800, avail.top() - 800)) == QPoint(
        avail.left(), avail.top()
    )
    assert window.snap_position(QPoint(avail.right() + 800, avail.bottom() + 800)) == QPoint(
        max_x, max_y
    )

    # Near each edge within threshold -> snap exactly to the edge.
    assert window.snap_position(QPoint(avail.left() + SNAP_EDGE_THRESHOLD, mid_y)).x() == avail.left()
    assert window.snap_position(QPoint(max_x - SNAP_EDGE_THRESHOLD + 1, mid_y)).x() == max_x
    assert window.snap_position(QPoint(mid_x, avail.top() + 4)).y() == avail.top()
    assert window.snap_position(QPoint(mid_x, max_y - 7)).y() == max_y
    corner = window.snap_position(QPoint(max_x - 5, max_y - 6))
    assert corner == QPoint(max_x, max_y)

    # Just outside threshold -> stays where dropped.
    safe_x = avail.left() + SNAP_EDGE_THRESHOLD + 1
    safe_y = avail.top() + SNAP_EDGE_THRESHOLD + 1
    if safe_x < max_x - SNAP_EDGE_THRESHOLD and safe_y < max_y - SNAP_EDGE_THRESHOLD:
        assert window.snap_position(QPoint(safe_x, safe_y)) == QPoint(safe_x, safe_y)

    # Drag near edge, finish -> snaps and persists the snapped position.
    window.move(max_x - 5, mid_y)
    window.finish_drag()
    assert window.x() == max_x
    settings.sync()
    assert int(settings.value("x")) == max_x
    assert int(settings.value("y")) == int(window.y())


def test_unchanged_snapshot_skips_repaint_and_layout(qapp) -> None:
    running = _running()
    snapshot = Snapshot(tasks=[running], refreshed_at=1000.0, source="test")
    panel = FloatingPanel(snapshot, pinned=True, preview_time=1000.0)
    panel.render_image(2.0)

    updates: list[int] = []
    size_events: list[tuple[int, int]] = []
    panel.update = lambda *a, **k: updates.append(1)  # type: ignore[method-assign]
    panel.size_changed.connect(lambda w, h: size_events.append((w, h)))

    # Same content (fresh object) -> no repaint, no resize.
    same = Snapshot(
        tasks=[replace(running)],
        refreshed_at=1000.0,
        source="test",
    )
    assert panel.set_snapshot(same) is False
    assert updates == []
    assert size_events == []

    # Idle compact capsule has no visible timestamp -> refresh tick skips repaint.
    idle = FloatingPanel(Snapshot(refreshed_at=1000.0), pinned=True)
    idle_updates: list[int] = []
    idle.update = lambda *a, **k: idle_updates.append(1)  # type: ignore[method-assign]
    assert idle.set_snapshot(Snapshot(refreshed_at=1005.0)) is False
    assert idle_updates == []

    # Real content change -> repaints.
    changed = Snapshot(
        tasks=[replace(running, title="标题已变化")],
        refreshed_at=1005.0,
        source="test",
    )
    assert panel.set_snapshot(changed) is True
    assert updates
    assert panel._snapshot.tasks[0].title == "标题已变化"


def test_clock_tick_repaints_only_when_second_changes(monkeypatch) -> None:
    panel = FloatingPanel(
        Snapshot(tasks=[_running()], refreshed_at=1000.0, source="test"),
        pinned=True,
        preview_time=None,
    )
    updates: list[int] = []
    panel.update = lambda *a, **k: updates.append(1)  # type: ignore[method-assign]
    panel._last_clock_second = 1000
    clock = [1000.2]
    monkeypatch.setattr(floating_window.time, "time", lambda: clock[0])
    panel._on_clock_tick()
    panel._on_clock_tick()
    assert updates == []
    clock[0] = 1001.1
    panel._on_clock_tick()
    assert updates == [1]
    assert panel._last_clock_second == 1001


def test_idle_and_compact_do_not_need_animation_timers() -> None:
    idle = FloatingPanel(Snapshot(), pinned=True, preview_time=None)
    assert idle.is_compact is True
    assert idle._has_flow_bars() is False
    assert idle._needs_clock_tick() is False

    running = _running()
    active = FloatingPanel(
        Snapshot(tasks=[running], refreshed_at=1000.0, source="test"),
        pinned=True,
        preview_time=None,
    )
    assert active._needs_clock_tick() is True
    active.set_collapsed(True)
    assert active.is_compact is True
    assert active._needs_clock_tick() is False
    assert active._has_flow_bars() is False
