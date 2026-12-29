from __future__ import annotations

import io
import logging
from pathlib import Path

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QPointF, QRectF, QSettings, Qt
from PySide6.QtGui import QColor, QImage

from orca_progress_tray.floating_window import (
    CARD_H,
    COMPACT_H,
    EMPTY_BODY_H,
    FOOTER_H,
    HEADER_H,
    MAX_HEIGHT,
    PANEL_WIDTH,
    FloatingPanel,
    FloatingProgressWindow,
)
from orca_progress_tray.icons import (
    ICO_SIZES,
    generate_ico,
    icon_pixmap,
    make_tray_icon,
    render_icon_image,
)
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus, TrayState, format_elapsed
from scripts.preview_render import (
    build_demo_snapshot,
    build_full_demo_snapshot,
    build_idle_snapshot,
    build_probe_demo_snapshot,
    render_collage,
    render_live,
    render_v1_1_eta,
)
from orca_progress_tray.tray_app import TrayController, format_snapshot_summary, log_snapshot


def _opaque_average(image) -> tuple[float, float, float]:
    image = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = image.width(), image.height()
    raw = bytes(image.constBits())[: width * height * 4]
    rs = gs = bs = count = 0
    for i in range(0, len(raw), 4):
        r, g, b, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        if a > 200:
            rs += r
            gs += g
            bs += b
            count += 1
    return rs / count, gs / count, bs / count


def _pixel(image, x: int, y: int) -> tuple[int, int, int, int]:
    color = image.pixelColor(x, y)
    return color.red(), color.green(), color.blue(), color.alpha()


def test_format_elapsed() -> None:
    assert format_elapsed(0) == "00:00"
    assert format_elapsed(-5) == "00:00"
    assert format_elapsed(268) == "04:28"
    assert format_elapsed(3599) == "59:59"
    assert format_elapsed(3600) == "1h 00m"
    assert format_elapsed(3600 + 12 * 60 + 40) == "1h 12m"
    assert format_elapsed(10 * 3600 + 5 * 60) == "10h 05m"


def test_tray_icons_change_with_state_and_badge(qapp) -> None:
    idle = render_icon_image(TrayState.IDLE, 0, 64)
    running = render_icon_image(TrayState.RUNNING, 0, 64)
    stalled = render_icon_image(TrayState.STALLED, 0, 64)
    assert idle.size().width() == 64 and idle.size().height() == 64
    # State dominates the opaque average colour.
    r, g, b = _opaque_average(idle)
    assert b >= g >= r
    r, g, b = _opaque_average(running)
    assert g > r and g > b
    r, g, b = _opaque_average(stalled)
    assert r > g > b
    # Corners stay transparent, centre is painted.
    assert _pixel(idle, 0, 0)[3] == 0
    assert _pixel(idle, 32, 32)[3] > 200
    assert bytes(idle.constBits()) != bytes(running.constBits())
    assert bytes(running.constBits()) != bytes(stalled.constBits())

    # Badge: white disc with dark text at bottom-right, works for 1..9 and 9+.
    no_badge = render_icon_image(TrayState.RUNNING, 0, 64)
    for count in (1, 2, 9, 10, 42):
        with_badge = render_icon_image(TrayState.RUNNING, count, 64)
        # (58, 48) sits inside the white disc but to the right of the digits.
        pr, pg, pb, pa = _pixel(with_badge, 58, 48)
        assert pa == 255
        assert pr > 225 and pg > 225 and pb > 225, f"badge should be white for count={count}"
        assert bytes(with_badge.constBits()) != bytes(no_badge.constBits())
    nine = render_icon_image(TrayState.RUNNING, 9, 64)
    nine_plus = render_icon_image(TrayState.RUNNING, 10, 64)
    assert bytes(nine.constBits()) != bytes(nine_plus.constBits())

    for size in (16, 24, 32, 48, 64):
        img = render_icon_image(TrayState.STALLED, 3, size)
        assert img.width() == size and img.height() == size
        assert _pixel(img, size // 2, size // 2)[3] > 0

    pix = icon_pixmap(TrayState.RUNNING, 2, 32)
    assert not pix.isNull()
    assert pix.width() == 32 and pix.height() == 32

    icon = make_tray_icon(TrayState.STALLED, 2)
    assert not icon.isNull()
    sizes = {(s.width(), s.height()) for s in icon.availableSizes()}
    assert {(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)}.issubset(sizes)


def test_generate_multi_size_ico(tmp_path: Path, qapp) -> None:
    target = tmp_path / "orca_progress.ico"
    generated = generate_ico(target)
    assert generated == target
    assert target.exists() and target.stat().st_size > 10_000
    with Image.open(target) as img:
        assert img.format == "ICO"
        assert set(ICO_SIZES).issubset({size[0] for size in img.info["sizes"]})
        assert img.width == 256 and img.height == 256


def test_panel_dimensions_empty_four_tasks_and_scroll_cap(qapp) -> None:
    empty = FloatingPanel(Snapshot(), pinned=True, preview_time=1000.0)
    assert empty.width() == PANEL_WIDTH
    assert empty.height() == COMPACT_H
    assert empty.is_compact is True
    assert empty.max_scroll == 0.0

    demo = build_demo_snapshot()
    panel = FloatingPanel(demo, pinned=True, preview_time=demo.refreshed_at)
    expected_four = HEADER_H + (4 + 4 * CARD_H + 3 * 8 + 10) + FOOTER_H
    viewport = min(4 + 4 * CARD_H + 3 * 8 + 10, MAX_HEIGHT - HEADER_H - FOOTER_H)
    assert panel.height() == HEADER_H + viewport + FOOTER_H
    assert panel.height() <= expected_four
    assert panel.height() <= MAX_HEIGHT
    # Four 123px cards exceed the 560px cap by 64px and scroll inside it.
    assert panel.max_scroll == pytest.approx(4 + 4 * CARD_H + 3 * 8 + 10 - viewport)

    many_tasks = [
        TaskItem(
            id=f"task-{i}",
            title=f"用于滚动测试的第 {i} 个任务",
            bot="代码开发",
            executor="DeepSeek 4.1",
            executor_kind="deepseek",
            started_at=1000.0 - i * 60,
            last_activity_at=1000.0 - 10,
        )
        for i in range(9)
    ]
    many = Snapshot(tasks=many_tasks, refreshed_at=1000.0, needs_you=[NeedsYouItem("待拍板事项", "Boss")])
    scroll_panel = FloatingPanel(many, pinned=True, preview_time=1000.0)
    assert scroll_panel.height() == MAX_HEIGHT
    assert scroll_panel.max_scroll > 0
    scroll_panel.scroll_by(120, animate=False)
    assert scroll_panel.scroll_offset == 120.0
    scroll_panel.scroll_by(100000, animate=False)
    assert scroll_panel.scroll_offset == scroll_panel.max_scroll
    scroll_panel.scroll_by(-100000, animate=False)
    assert scroll_panel.scroll_offset == 0.0
    image = scroll_panel.render_image(2.0)
    assert image.width() == PANEL_WIDTH * 2
    assert image.height() == MAX_HEIGHT * 2


def test_panel_render_alpha_and_tooltip_hit_regions(qapp) -> None:
    demo = build_demo_snapshot()
    panel = FloatingPanel(demo, pinned=True, preview_time=demo.refreshed_at)
    image = panel.render_image(2.0)
    assert image.width() == PANEL_WIDTH * 2
    assert image.height() == panel.height() * 2
    assert _pixel(image, 0, 0)[3] == 0  # rounded transparent corner
    assert _pixel(image, image.width() // 2, image.height() // 2)[3] > 200
    # paint_content populated hit regions during render_image.
    assert len(panel._title_tooltip_rects) == len(demo.tasks)
    title_rect, first_task = panel._title_tooltip_rects[0]
    tip = panel._tooltip_at(title_rect.center())
    assert first_task.title in tip
    assert "所属：" in tip and first_task.bot in tip
    assert panel._needs_pill_rect.width() > 60
    needs_tip = panel._tooltip_at(panel._needs_pill_rect.center())
    assert "待你拍板：4 项" in needs_tip
    assert "《产品宣传片》" in needs_tip
    # Header button hit testing.
    assert panel._hit_button(panel.refresh_button_rect.center()) == "refresh"
    assert panel._hit_button(panel.pin_button_rect.center()) == "pin"
    assert panel._hit_button(panel.hide_button_rect.center()) == "hide"
    assert panel._hit_button(QPointF(10, 10)) is None
    assert panel._button_tooltips["pin"] == "取消置顶"
    panel.set_pinned(False)
    assert panel._button_tooltips["pin"] == "窗口置顶"
    # Empty state collapses into the compact single-line capsule.
    empty_panel = FloatingPanel(Snapshot(refreshed_at=1000.0), pinned=True, preview_time=1000.0)
    empty_img = empty_panel.render_image(2.0)
    assert empty_img.width() == PANEL_WIDTH * 2
    assert empty_panel.height() == COMPACT_H
    assert empty_panel._tooltip_at(QPointF(184, COMPACT_H / 2))
    assert empty_panel._snapshot.tasks == []

    flowing = FloatingPanel(
        Snapshot(tasks=[TaskItem(id="flow", title="流动条", started_at=995.0, last_activity_at=999.0)], refreshed_at=1000.0),
        pinned=True,
        preview_time=1000.0,
    )
    assert flowing._has_flow_bars() is True
    flowing_only_percent = FloatingPanel(
        Snapshot(
            tasks=[TaskItem(id="p", title="精准条", percent=50.0, started_at=995.0, last_activity_at=999.0)],
            refreshed_at=1000.0,
        ),
        pinned=True,
        preview_time=1000.0,
    )
    assert flowing_only_percent._has_flow_bars() is False


def test_window_pin_toggle_signals_settings_and_position_persistence(qapp, tmp_path: Path) -> None:
    demo = build_demo_snapshot()
    ini = tmp_path / "settings.ini"
    settings = QSettings(str(ini), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(demo, settings=settings, persist=False)
    assert window.pinned is True
    assert bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
    assert window.width() == PANEL_WIDTH + 28
    assert window.height() == window.panel.height() + 28

    refreshes: list[bool] = []
    pin_events: list[bool] = []
    hidden_events: list[bool] = []
    window.refresh_requested.connect(lambda: refreshes.append(True))
    window.pin_toggled.connect(lambda value: pin_events.append(value))
    window.hidden_requested.connect(lambda: hidden_events.append(True))

    window.panel.refresh_clicked.emit()
    assert refreshes == [True]

    # Simulate the embedded pin button: window toggles itself and emits once.
    window._on_panel_pin_clicked()
    assert window.pinned is False
    assert window.panel.pinned is False
    assert not bool(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
    assert pin_events == [False]
    assert settings.value("pinned", type=bool) is False

    window.set_pinned(True, emit=False)
    assert window.pinned is True
    assert pin_events == [False]  # emit=False for tray menu sync
    assert settings.value("pinned", type=bool) is True

    window.panel.hide_clicked.emit()
    assert hidden_events == [True]

    # Position persistence and screen clamping.
    window.move(60, 20)
    window.finish_drag()
    settings.sync()
    assert settings.value("has_position", type=bool) is True
    assert int(settings.value("x")) == 60
    assert int(settings.value("y")) == 20

    window2 = FloatingProgressWindow(demo, settings=settings, persist=False)
    assert window2.pos().x() == 60
    assert window2.pos().y() == 20
    # Off-screen saved positions are clamped back onto the available screen.
    settings.setValue("x", 99999)
    settings.setValue("y", -5000)
    settings.sync()
    window3 = FloatingProgressWindow(demo, settings=settings, persist=False)
    screen = qapp.primaryScreen().availableGeometry()
    assert screen.left() <= window3.x() <= screen.right()
    assert screen.top() <= window3.y() <= screen.bottom()
    # Full-window render still works with the drop shadow effect.
    window.set_snapshot(build_idle_snapshot())
    assert window.panel.height() == 180
    assert window.height() == 180 + 28


def test_tray_controller_wake_requested_reshows_window_and_requests_refresh(qapp, tmp_path: Path) -> None:
    from orca_progress_tray import autostart
    from orca_progress_tray.prober import Prober

    demo = build_idle_snapshot()
    settings = QSettings(str(tmp_path / "wake_settings.ini"), QSettings.Format.IniFormat)
    window = FloatingProgressWindow(demo, settings=settings, persist=False)

    class FakeThread:
        collector = None

        def __init__(self) -> None:
            self.refresh_calls = 0

        def request_refresh(self) -> None:
            self.refresh_calls += 1

    thread = FakeThread()
    prober = Prober(
        settings_path=tmp_path / "settings.json",
        state_path=tmp_path / "probe_state.json",
    )
    controller = TrayController(
        qapp,
        window,
        thread,
        tmp_path / "tray.log",
        autostart_query=lambda: autostart.AutostartState(installed=False, enabled=False, state="Ready"),
        autostart_setter=lambda enabled: (True, "ok"),
        prober=prober,
    )
    try:
        window.show()
        window.hide()
        assert window.isVisible() is False

        wake_calls: list[bool] = []
        original_wake = window.wake_window

        def spy_wake() -> None:
            wake_calls.append(True)
            original_wake()

        window.wake_window = spy_wake  # type: ignore[method-assign]
        controller.on_wake_requested()
        assert window.isVisible() is True
        assert wake_calls == [True]
        assert thread.refresh_calls == 1

        # Cross-thread signal emission goes through the Qt queue to the main thread.
        import threading

        worker = threading.Thread(target=controller.wake_requested.emit)
        worker.start()
        worker.join(2.0)
        qapp.processEvents()
        assert wake_calls == [True, True]
        assert thread.refresh_calls == 2

        controller._quitting = True
        controller.on_wake_requested()
        assert wake_calls == [True, True]
        assert thread.refresh_calls == 2
    finally:
        controller._quitting = False
        controller.tray.hide()
        window.hide()


def test_demo_idle_snapshots_and_first_refresh_logging(qapp) -> None:
    demo = build_demo_snapshot()
    assert demo.running_count == 4
    assert demo.stalled_count == 1
    assert demo.waiting_count == 0
    assert demo.needs_you_count == 4
    assert demo.tray_state == TrayState.STALLED
    assert demo.tasks[0].id == "demo-stalled"
    assert [task.progress_mode for task in demo.tasks] == ["stalled", "reference", "measured", "elapsed_only"]
    assert [task.id for task in demo.tasks] == [
        "demo-stalled",
        "demo-estimated",
        "demo-measured",
        "demo-overrun",
    ]
    eta_texts = [task.eta_text for task in demo.tasks]
    assert eta_texts == [
        "可能卡住（已静默 14 分钟）",
        "已用 05:51 · 历史同类约 8~35 分钟（中位 18 分）",
        "实测 68% · 预计还需约 4 分钟",
        "已用 11:00 · 样本不足，暂不估算",
    ]
    assert all("95%" not in text and "预估" not in text for text in eta_texts)
    stalled, reference, measured, overrun = demo.tasks
    assert stalled.is_stalled is True and stalled.eta_seconds is None
    assert stalled.probe_count == 0 and stalled.probe_enabled is True and stalled.probe_lost is False
    assert "0-Token" in stalled.probe_hint
    assert reference.percent is None and reference.eta_seconds is None
    assert reference.ref_low_seconds <= reference.ref_mid_seconds <= reference.ref_high_seconds
    assert measured.percent == 68.0 and measured.eta_seconds == 240.0
    assert overrun.eta_seconds is None and overrun.overrun_seconds is None
    assert overrun.progress_percent is None
    assert overrun.step_stuck_level == "stuck"
    assert overrun.step_silent_seconds >= 300
    assert reference.step_stuck_level == ""
    assert reference.step_label == "正在执行命令：pytest -q tests/ -x"
    assert demo.header_pill_text == "运行 3 · 卡住 1 · 卡在 1 项"

    probe_demo = build_probe_demo_snapshot()
    assert [task.id for task in probe_demo.tasks] == [
        "demo-lost",
        "demo-probed-1",
        "demo-probed-2",
        "demo-waiting",
    ]
    assert [task.eta_text for task in probe_demo.tasks] == [
        "疑似已失联 · 请人工处理",
        "已探活(1/2) · 等待回应",
        "已探活(2/2) · 等待回应",
        "等待中 · 暂不估算剩余时间",
    ]
    lost_task, probed_one, probed_two, waiting_task = probe_demo.tasks
    assert lost_task.probe_lost is True and lost_task.is_stalled is True
    assert probed_one.probe_count == 1 and probed_one.probe_waiting is True
    assert probed_one.probe_enabled is False and "冷却" in probed_one.probe_hint
    assert probed_two.probe_count == 2 and probed_two.probe_enabled is False
    assert "已达探活上限" in probed_two.probe_hint
    assert probe_demo.lost_count == 1 and probe_demo.tray_state == TrayState.LOST
    assert probe_demo.header_pill_text == "3 运行 · 1 失联"
    assert probe_demo.tooltip() == "Orca 进度：3 运行中（1 疑似失联）｜4 待拍板"

    full_demo = build_full_demo_snapshot()
    assert len(full_demo.tasks) == 6
    assert {task.progress_mode for task in full_demo.tasks} == {"reference", "measured", "elapsed_only", "stalled"}
    assert {task.id for task in full_demo.tasks} == {
        "demo-estimated",
        "demo-measured",
        "demo-overrun",
        "demo-stalled",
        "demo-probed-1",
        "demo-lost",
    }
    full_panel = FloatingPanel(
        full_demo, pinned=True, preview_time=full_demo.refreshed_at, max_height=960
    )
    assert full_panel.height() > MAX_HEIGHT  # preview-only expanded panel for all six states
    assert full_panel.max_scroll == 0.0
    full_panel.render_image(2.0)
    assert len(full_panel._probe_button_rects) == 2  # stalled 0/2 + probed 1/2 (lost has no button)

    idle = build_idle_snapshot()
    assert idle.tasks == []
    assert idle.needs_you_count == 4
    assert idle.tray_state == TrayState.IDLE
    assert idle.tooltip() == "Orca 进度监控：当前空闲｜4 待拍板"

    stream = io.StringIO()
    logger = logging.getLogger("orca_progress_tray.test_logging")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(logging.StreamHandler(stream))
    log_snapshot(logger, demo, 1)
    text = stream.getvalue()
    assert "采集刷新 #1（首轮）" in text
    assert "待拍板=4" in text
    assert "修复缩略图比例回归问题" in text
    assert "status=可能卡住" in text
    assert "mode=reference" in text
    assert "已用 05:51 · 历史同类约 8~35 分钟（中位 18 分）" in text
    assert "实测 68% · 预计还需约 4 分钟" in text
    assert "已用 11:00 · 样本不足，暂不估算" in text
    assert "step=" in text and "step_stuck=" in text
    assert "当前步骤=" in format_snapshot_summary(demo, 1)
    assert "首轮待拍板 4 项" in text
    assert "首轮" in format_snapshot_summary(demo, 1)
    assert "首轮" not in format_snapshot_summary(demo, 2)
    # Second call is intentionally quiet.
    log_snapshot(logger, demo, 2)
    assert stream.getvalue() == text


def test_preview_render_outputs_are_bounded_jpegs(qapp, tmp_path: Path) -> None:
    demo = build_demo_snapshot()
    collage = render_collage(tmp_path / "preview_collage.jpg", demo, generated_at=demo.refreshed_at)
    live = render_live(tmp_path / "preview_live.jpg", demo, generated_at=demo.refreshed_at)
    promo = render_v1_1_eta(tmp_path / "preview_v1_1_eta.jpg", demo, generated_at=demo.refreshed_at)
    with Image.open(collage) as img:
        assert img.format == "JPEG"
        assert img.width == 1280 and img.width <= 1280
        assert img.height == 900
    with Image.open(live) as img:
        assert img.format == "JPEG"
        assert img.width == 800 and img.width <= 800
        assert img.height > 400
    with Image.open(promo) as img:
        assert img.format == "JPEG"
        assert img.width == 960 and img.width <= 960
        assert img.height == 1060
        assert img.height > 600
    assert collage.stat().st_size > 50_000
    assert live.stat().st_size > 20_000
    assert promo.stat().st_size > 50_000
