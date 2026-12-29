"""Render real + demo previews for visual acceptance.

Outputs (always JPEG, width <= 1280 / 800):
  assets/preview/preview_collage.jpg  1280×760 three-view collage
  assets/preview/preview_live.jpg     800px-wide real Orca data panel
  assets/preview/preview_v1_2_rounds.jpg 1040×780 neutral v1.2 rounds/review demo
Also regenerates assets/orca_progress.ico from the vector icon painter.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

# Acceptance previews must never pop a visible window on the desktop.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageFilter
from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontDatabase,
    QFontMetricsF,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication

from orca_progress_tray.collector import Collector
from orca_progress_tray.eta import apply_eta
from orca_progress_tray.floating_window import (
    FloatingPanel,
    PANEL_WIDTH,
    ui_font,
    mono_font,
)
from orca_progress_tray.icons import generate_ico, icon_pixmap
from orca_progress_tray.models import NeedsYouItem, Snapshot, TaskItem, TaskStatus, TrayState
from orca_progress_tray.steps import format_heartbeat_text
from orca_progress_tray.prober import LOST_TEXT, Prober

COLLAGE_W = 1280
COLLAGE_H = 900
LIVE_W = 800


# ---------------------------------------------------------------------------
# Qt <-> Pillow helpers
# ---------------------------------------------------------------------------


def qimage_to_pil(image: QImage) -> Image.Image:
    converted = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = converted.width(), converted.height()
    ptr = converted.constBits()
    stride = converted.bytesPerLine()
    raw = bytes(ptr)
    if stride != width * 4:
        rows = [raw[y * stride : y * stride + width * 4] for y in range(height)]
        raw = b"".join(rows)
    else:
        raw = raw[: width * height * 4]
    return Image.frombytes("RGBA", (width, height), raw)


def pil_to_qimage(image: Image.Image) -> QImage:
    rgba = image.convert("RGBA")
    raw = rgba.tobytes("raw", "RGBA")
    qimg = QImage(raw, rgba.width, rgba.height, rgba.width * 4, QImage.Format.Format_RGBA8888)
    return qimg.copy()


def add_panel_shadow(
    panel_rgba: Image.Image,
    *,
    pad: int = 24,
    blur: int = 15,
    offset_y: int = 8,
    opacity: float = 0.66,
) -> Image.Image:
    w, h = panel_rgba.size
    canvas = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
    alpha = panel_rgba.getchannel("A")
    mask = Image.new("L", canvas.size, 0)
    mask.paste(alpha, (pad, pad + offset_y))
    mask = mask.filter(ImageFilter.GaussianBlur(blur))
    shadow_alpha = mask.point(lambda value: int(min(255, value * opacity)))
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    shadow.putalpha(shadow_alpha)
    canvas = Image.alpha_composite(canvas, shadow)
    canvas.alpha_composite(panel_rgba, (pad, pad))
    return canvas


def render_panel_pil(panel: FloatingPanel, scale: float = 2.0) -> tuple[Image.Image, Image.Image]:
    """Return (bare panel RGBA, panel with soft shadow RGBA) at *scale*."""

    qimg = panel.render_image(scale)
    pil = qimage_to_pil(qimg)
    pad = int(round(12 * scale))
    shadowed = add_panel_shadow(pil, pad=pad, blur=int(round(13 * scale)), offset_y=int(round(6 * scale)))
    return pil, shadowed


# ---------------------------------------------------------------------------
# Demo snapshots
# ---------------------------------------------------------------------------


def _demo_needs_you() -> list[NeedsYouItem]:
    return [
        NeedsYouItem("《产品宣传片》参考素材批量搜集", "Boss", "demo-1", 100),
        NeedsYouItem("《科普短片》按脚本快节奏剪辑", "Boss", "demo-2", 97),
        NeedsYouItem("办公打印机网络端口配置", "代码开发", "demo-3", 20),
        NeedsYouItem("《产品合集》镜头排序与转场", "视频剪辑", "demo-4", 2),
    ]


def build_demo_snapshot(now: float | None = None) -> Snapshot:
    """v1.3 Panel A: stalled 0/2, honest reference, measured, elapsed-only + stuck step.

    Every text below matches what ``evaluate_task_eta`` derives at ``now``
    (the panel also recomputes live each second without touching any DB).
    """

    if now is None:
        now = datetime(2026, 12, 15, 18, 35, 5).timestamp()
    tasks = [
        TaskItem(
            id="demo-stalled",
            title="修复缩略图比例回归问题",
            bot="代码开发",
            status=TaskStatus.RUNNING,
            executor="DeepSeek 4.1",
            executor_kind="deepseek",
            percent=42.0,
            stage="写入文件",
            started_at=now - (27 * 60 + 40),
            updated_at=now - (14 * 60 + 12),
            last_activity_at=now - (14 * 60 + 10),
            is_stalled=True,
            stalled_seconds=14 * 60 + 10,
            dispatch_id="ctx_demo_stalled",
            worker_active=True,
            progress_percent=42.0,
            progress_mode="stalled",
            eta_seconds=None,
            eta_text="可能卡住（已静默 14 分钟）",
            task_category="code_dev",
            probe_count=0,
            probe_max=2,
            probe_enabled=True,
            probe_hint="立即执行单次探活（先本地 0-Token 复核；15 分钟冷却，自动上限 2 次）",
        ),
        TaskItem(
            id="demo-estimated",
            title="重构托盘悬浮窗 4K 渲染管线",
            bot="代码开发",
            status=TaskStatus.RUNNING,
            executor="DeepSeek 4.1",
            executor_kind="deepseek",
            percent=None,
            stage="调用工具：bash",
            started_at=now - 351,
            updated_at=now - 2,
            last_activity_at=now - 2,
            dispatch_id="ctx_demo_estimated",
            worker_active=True,
            progress_percent=None,
            progress_mode="reference",
            eta_seconds=None,
            eta_text="已用 05:51 · 历史同类约 8~35 分钟（中位 18 分）",
            task_category="code_dev",
            ref_low_seconds=480.0,
            ref_mid_seconds=1080.0,
            ref_high_seconds=2100.0,
            ref_sample_count=12,
            ref_source="profile:code_dev",
            category_locked=True,
            step_kind="tool",
            step_state="running",
            step_label="正在执行命令：pytest -q tests/ -x",
            step_detail="pytest -q tests/ -x · 目录：C:\\workspace\\demo-app",
            step_tool="shell",
            step_started_at=now - 133,
            step_observed_at=now,
            step_silent_seconds=20.0,
            step_stuck_level="",
            step_source="journal",
        ),
        TaskItem(
            id="demo-measured",
            title="核验 20 条参考视频并生成清单",
            bot="社媒运营",
            status=TaskStatus.RUNNING,
            executor="Codex 6.3",
            executor_kind="codex",
            percent=68.0,
            stage="正在输出回复…",
            started_at=now - (12 * 60 + 5),
            updated_at=now - 3,
            last_activity_at=now - 3,
            dispatch_id="ctx_demo_measured",
            worker_active=True,
            progress_percent=68.0,
            progress_mode="measured",
            eta_seconds=240.0,
            eta_text="实测 68% · 预计还需约 4 分钟",
            task_category="general",
            progress_eta_seconds=240.0,
            category_locked=True,
            step_kind="tool",
            step_state="running",
            step_label="正在读取文件：checklist.md",
            step_detail="C:\\workspace\\demo-app\\docs\\checklist.md",
            step_tool="read",
            step_started_at=now - 45,
            step_observed_at=now,
            step_silent_seconds=12.0,
            step_source="journal",
        ),
        TaskItem(
            id="demo-overrun",
            title="修复审片卡片 4K 换行问题",
            bot="代码开发",
            status=TaskStatus.RUNNING,
            executor="DeepSeek 4.1",
            executor_kind="deepseek",
            percent=None,
            stage="写入文件",
            started_at=now - 660,
            updated_at=now - 4,
            last_activity_at=now - 4,
            dispatch_id="ctx_demo_overrun",
            worker_active=True,
            progress_percent=None,
            progress_mode="elapsed_only",
            eta_seconds=None,
            eta_text="已用 11:00 · 样本不足，暂不估算",
            task_category="code_dev",
            ref_sample_count=3,
            category_locked=True,
            step_kind="tool",
            step_state="running",
            step_label="正在执行命令：sleep 300",
            step_detail="sleep 300",
            step_tool="shell",
            step_started_at=now - 310,
            step_observed_at=now - 310,
            step_silent_seconds=310.0,
            step_stuck_level="stuck",
            step_source="journal",
        ),
    ]
    snapshot = Snapshot(
        tasks=tasks,
        needs_you=_demo_needs_you(),
        refreshed_at=now,
        source="demo",
    )
    return snapshot.sort_tasks()


def _demo_probed_task(
    now: float, *, count: int, cooldown_left_minutes: int, task_id: str
) -> TaskItem:
    cooldown_left = cooldown_left_minutes * 60.0
    last_probe_at = now - (900.0 - cooldown_left)
    hint = (
        f"冷却中，还需约 {cooldown_left_minutes} 分钟可再次探活"
        if count < 2
        else f"已达探活上限（2/2），等待期还剩约 {cooldown_left_minutes} 分钟"
    )
    return TaskItem(
        id=task_id,
        title="修复缩略图比例回归问题",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=42.0,
        stage="写入文件",
        started_at=now - (27 * 60 + 40),
        updated_at=now - 852,
        last_activity_at=now - 852,
        is_stalled=True,
        stalled_seconds=852.0,
        dispatch_id=f"ctx_{task_id}",
        worker_active=True,
        progress_percent=42.0,
        progress_mode="stalled",
        eta_seconds=None,
        eta_text=f"已探活({count}/2) · 等待回应",
        task_category="code_dev",
        probe_count=count,
        probe_max=2,
        probe_last_at=last_probe_at,
        probe_next_allowed_at=last_probe_at + 900.0,
        probe_waiting=True,
        probe_enabled=False,
        probe_hint=hint,
    )


def build_probe_demo_snapshot(now: float | None = None) -> Snapshot:
    """v1.1 Panel B: probed 1/2, probed 2/2, lost red, waiting."""

    if now is None:
        now = datetime(2026, 12, 15, 18, 35, 5).timestamp()
    probed_one = _demo_probed_task(now, count=1, cooldown_left_minutes=12, task_id="demo-probed-1")
    probed_one.last_activity_at = now - 852.0
    probed_two = _demo_probed_task(now, count=2, cooldown_left_minutes=13, task_id="demo-probed-2")
    lost = TaskItem(
        id="demo-lost",
        title="修复缩略图比例回归问题",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=42.0,
        stage="写入文件",
        started_at=now - (42 * 60 + 10),
        updated_at=now - (34 * 60 + 5),
        last_activity_at=now - (34 * 60 + 5),
        is_stalled=True,
        stalled_seconds=34 * 60 + 5,
        dispatch_id="ctx_demo_lost",
        worker_active=True,
        progress_percent=42.0,
        progress_mode="stalled",
        eta_seconds=None,
        eta_text="疑似已失联 · 请人工处理",
        task_category="code_dev",
        probe_count=2,
        probe_max=2,
        probe_last_at=now - (34 * 60 + 5),
        probe_next_allowed_at=now - (19 * 60 + 5),
        probe_lost=True,
        probe_waiting=False,
        probe_enabled=False,
        probe_hint="已疑似失联，不再自动探活，请人工处理",
    )
    waiting = TaskItem(
        id="demo-waiting",
        title="等待主人确认 Invoice 版式后结项",
        bot="Boss",
        status=TaskStatus.WAITING,
        executor="等待中",
        executor_kind="waiting",
        percent=None,
        stage="等待 主人确认 Invoice 版式与银行信息后结项",
        started_at=now - 8 * 60,
        updated_at=now - 3 * 60,
        last_activity_at=now - 3 * 60,
        eta_text="等待中 · 暂不估算剩余时间",
        task_category="script_doc",
        item_number=103,
    )
    snapshot = Snapshot(
        tasks=[probed_one, probed_two, lost, waiting],
        needs_you=_demo_needs_you(),
        refreshed_at=now,
        source="demo",
    )
    return snapshot.sort_tasks()


def build_full_demo_snapshot(now: float | None = None) -> Snapshot:
    """All six v1.1 states in a single (preview-expanded) panel."""

    if now is None:
        now = datetime(2026, 12, 15, 18, 35, 5).timestamp()
    panel_a = build_demo_snapshot(now)
    panel_b = build_probe_demo_snapshot(now)
    by_id = {task.id: task for task in [*panel_a.tasks, *panel_b.tasks]}
    ordered = [
        by_id["demo-estimated"],
        by_id["demo-measured"],
        by_id["demo-overrun"],
        by_id["demo-stalled"],
        by_id["demo-probed-1"],
        by_id["demo-lost"],
    ]
    snapshot = Snapshot(
        tasks=ordered,
        needs_you=_demo_needs_you(),
        refreshed_at=now,
        source="demo",
    )
    return snapshot.sort_tasks()


def build_idle_snapshot(now: float | None = None) -> Snapshot:
    if now is None:
        now = datetime(2026, 12, 15, 18, 35, 5).timestamp()
    return Snapshot(tasks=[], needs_you=_demo_needs_you(), refreshed_at=now, source="demo")


# ---------------------------------------------------------------------------
# QPainter drawing helpers
# ---------------------------------------------------------------------------


def _draw_text(
    painter: QPainter,
    rect: QRectF,
    text: str,
    font: QFont,
    color: QColor,
    align: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
) -> None:
    painter.setFont(font)
    painter.setPen(color)
    painter.drawText(rect, int(align), text)


def _rounded_fill(
    painter: QPainter,
    rect: QRectF,
    radius: float,
    fill: QColor,
    border: QColor | None = None,
    border_width: float = 1.0,
) -> None:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(fill)
    painter.drawPath(path)
    if border is not None:
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(border), border_width))
        painter.drawPath(path)


def _paint_backdrop(painter: QPainter, width: int, height: int, variant: str = "collage") -> None:
    rect = QRectF(0, 0, width, height)
    base = QLinearGradient(0, 0, width, height)
    if variant == "collage":
        base.setColorAt(0.0, QColor("#070B14"))
        base.setColorAt(0.45, QColor("#0B1220"))
        base.setColorAt(1.0, QColor("#0D1628"))
    else:
        base.setColorAt(0.0, QColor("#080D18"))
        base.setColorAt(0.5, QColor("#0B1322"))
        base.setColorAt(1.0, QColor("#0E1A2D"))
    painter.fillRect(rect, base)

    # Subtle state-coloured atmospheric glows.
    glow = QRadialGradient(QPointF(width * 0.12, height * 0.08), width * 0.55)
    glow.setColorAt(0.0, QColor(59, 130, 246, 36))
    glow.setColorAt(1.0, QColor(59, 130, 246, 0))
    painter.fillRect(rect, QBrush(glow))
    glow2 = QRadialGradient(QPointF(width * 0.9, height * 0.2), width * 0.42)
    glow2.setColorAt(0.0, QColor(16, 185, 129, 26))
    glow2.setColorAt(1.0, QColor(16, 185, 129, 0))
    painter.fillRect(rect, QBrush(glow2))
    glow3 = QRadialGradient(QPointF(width * 0.55, height * 0.95), width * 0.36)
    glow3.setColorAt(0.0, QColor(245, 158, 11, 18))
    glow3.setColorAt(1.0, QColor(245, 158, 11, 0))
    painter.fillRect(rect, QBrush(glow3))

    # Faint dot grid for a technical, calm backdrop.
    if variant == "collage":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 12))
        step = 32
        for y in range(112, height - 20, step):
            for x in range(28, width - 16, step):
                painter.drawEllipse(QPointF(x, y), 1.0, 1.0)


def _draw_panel_with_shadow(
    painter: QPainter,
    shadowed: Image.Image,
    *,
    x: float,
    y: float,
    scale: float,
    source_scale: float = 2.0,
) -> tuple[float, float]:
    """Draw a 2x-rendered shadowed panel with its body top-left at (x, y)."""

    qimg = pil_to_qimage(shadowed)
    ratio = scale / source_scale
    pad = 12.0 * source_scale
    draw_x = x - pad * ratio
    draw_y = y - pad * ratio
    target = QRectF(draw_x, draw_y, shadowed.width * ratio, shadowed.height * ratio)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.drawImage(target, qimg)
    painter.restore()
    return target.width(), target.height()


# ---------------------------------------------------------------------------
# Collage
# ---------------------------------------------------------------------------


def render_collage(
    output_path: Path | str,
    live_snapshot: Snapshot,
    *,
    generated_at: float | None = None,
) -> Path:
    generated_at = generated_at or time.time()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    live_time = live_snapshot.refreshed_at or generated_at
    demo_snapshot = build_full_demo_snapshot()
    idle_snapshot = build_idle_snapshot()
    live_panel = FloatingPanel(live_snapshot, pinned=True, preview_time=live_time)
    demo_panel = FloatingPanel(
        demo_snapshot, pinned=True, preview_time=demo_snapshot.refreshed_at, max_height=960
    )
    idle_panel = FloatingPanel(idle_snapshot, pinned=True, preview_time=idle_snapshot.refreshed_at)

    _, live_shadow = render_panel_pil(live_panel, 2.0)
    _, demo_shadow = render_panel_pil(demo_panel, 2.0)
    _, idle_shadow = render_panel_pil(idle_panel, 2.0)

    image = QImage(COLLAGE_W, COLLAGE_H, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#070B14"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    _paint_backdrop(painter, COLLAGE_W, COLLAGE_H, "collage")

    # ---- Header ----------------------------------------------------------
    header_icon = icon_pixmap(TrayState.RUNNING, 0, 64)
    painter.drawPixmap(QRectF(44, 20, 30, 30), header_icon, QRectF(0, 0, 64, 64))
    _draw_text(
        painter,
        QRectF(86, 15, 780, 32),
        "Orca 实时进度托盘 v1.1 · 视觉验收",
        ui_font(22, QFont.Weight.DemiBold),
        QColor("#F8FAFC"),
    )
    _draw_text(
        painter,
        QRectF(87, 46, 900, 20),
        "0 AI Token · 双层 ETA + 卡顿探活 · 每 5 秒只读刷新 · 实机真实数据 + 六态演示 + 空闲态",
        ui_font(11.5),
        QColor("#8FA3BC"),
    )
    badge_rect = QRectF(1012, 22, 224, 28)
    _rounded_fill(painter, badge_rect, 14.0, QColor(255, 255, 255, 11), QColor(255, 255, 255, 28))
    _draw_text(
        painter,
        badge_rect,
        "Windows · PySide6 · 1280×900 JPEG",
        ui_font(10.5, QFont.Weight.Medium),
        QColor("#B6C5D9"),
        Qt.AlignmentFlag.AlignCenter,
    )

    # ---- Column layout ---------------------------------------------------
    col_scale = 1.02
    col_w = PANEL_WIDTH * col_scale
    gap = 22.0
    total_w = col_w * 3 + gap * 2
    left = (COLLAGE_W - total_w) / 2.0
    col_xs = [left + i * (col_w + gap) for i in range(3)]
    label_y = 82.0
    panels_top = 108.0

    columns = [
        ("01", "实机真实数据", "只读 SQLite 实时采集", QColor("#34D399")),
        ("02", "v1.1 六态全览", "预估 · 实测 · 95% · 探活 · 失联", QColor("#FBBF24")),
        ("03", "空闲收缩 + 托盘三态", "极简状态条 · 托盘图标放大", QColor("#60A5FA")),
    ]
    for col_x, (num, title, subtitle, accent) in zip(col_xs, columns):
        pill_rect = QRectF(col_x, label_y, 30, 22)
        _rounded_fill(
            painter,
            pill_rect,
            8.0,
            QColor(accent.red(), accent.green(), accent.blue(), 34),
            QColor(accent.red(), accent.green(), accent.blue(), 88),
        )
        _draw_text(
            painter,
            pill_rect,
            num,
            mono_font(11, QFont.Weight.DemiBold),
            accent.lighter(118),
            Qt.AlignmentFlag.AlignCenter,
        )
        _draw_text(
            painter,
            QRectF(col_x + 38, label_y - 2, 180, 26),
            title,
            ui_font(13, QFont.Weight.DemiBold),
            QColor("#E8EEF7"),
        )
        _draw_text(
            painter,
            QRectF(col_x + 176, label_y, col_w - 176, 22),
            subtitle,
            ui_font(9.5),
            QColor("#7F93AD"),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

    # ---- Left: real live data -------------------------------------------
    _draw_panel_with_shadow(painter, live_shadow, x=col_xs[0], y=panels_top, scale=col_scale)
    live_bottom = panels_top + live_panel.height() * col_scale
    live_caption = (
        f"真实只读采样：运行 {live_snapshot.running_count} · 等待 {live_snapshot.waiting_count} · "
        f"待拍板 {live_snapshot.needs_you_count}"
    )
    _draw_text(
        painter,
        QRectF(col_xs[0], live_bottom + 9, col_w, 18),
        live_caption,
        ui_font(10.5),
        QColor("#8094AE"),
    )

    # Probe protection notes under the real-data column.
    info_top = live_bottom + 42.0
    info_rect = QRectF(col_xs[0], info_top, col_w, 128.0)
    _rounded_fill(
        painter,
        info_rect,
        12.0,
        QColor(255, 255, 255, 7),
        QColor(255, 255, 255, 18),
    )
    _draw_text(
        painter,
        QRectF(col_xs[0] + 14, info_top + 10, col_w - 28, 20),
        "卡顿探活 · 防烧 Token 保护",
        ui_font(11.5, QFont.Weight.DemiBold),
        QColor("#DCE6F3"),
    )
    probe_notes = [
        "0-Token 本地复核：发信前重读 SQLite，恢复即短路",
        "15 分钟冷却 · 自动上限 2 次 · 默认开启",
        "第 2 次无回应 15 分钟 → 标红失联，不再自动探活",
        "活动恢复即重置回绿；状态写入 probe_state.json",
    ]
    for index, line in enumerate(probe_notes):
        line_y = info_top + 36.0 + index * 20.5
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#FBBF24") if index == 2 else QColor("#5EEAD4"))
        painter.drawEllipse(QPointF(col_xs[0] + 18.0, line_y + 9.0), 2.2, 2.2)
        _draw_text(
            painter,
            QRectF(col_xs[0] + 27.0, line_y, col_w - 38.0, 18.0),
            line,
            ui_font(9.5),
            QColor("#93A6BF"),
        )

    # ---- Middle: full six-state demo (prev-height preview) ---------------
    demo_scale = 0.90
    demo_w = PANEL_WIDTH * demo_scale
    demo_x = col_xs[1] + (col_w - demo_w) / 2.0
    _draw_panel_with_shadow(painter, demo_shadow, x=demo_x, y=panels_top, scale=demo_scale)
    demo_bottom = panels_top + demo_panel.height() * demo_scale
    _draw_text(
        painter,
        QRectF(col_xs[1] + 4.0, demo_bottom + 9, col_w - 8.0, 18),
        "六态：预估 65% · 实测 68% · 95% 收尾 · 探活 0/2→1/2 · 失联标红",
        ui_font(9.8),
        QColor("#8094AE"),
    )

    # ---- Right: idle strip + three tray icons + notes --------------------
    _draw_panel_with_shadow(painter, idle_shadow, x=col_xs[2], y=panels_top, scale=col_scale)
    idle_bottom = panels_top + idle_panel.height() * col_scale

    tray_heading_y = idle_bottom + 24.0
    _draw_text(
        painter,
        QRectF(col_xs[2], tray_heading_y, col_w, 20),
        "托盘图标三态（放大预览）",
        ui_font(12, QFont.Weight.DemiBold),
        QColor("#DCE6F3"),
    )
    _draw_text(
        painter,
        QRectF(col_xs[2] + col_w - 130, tray_heading_y + 2, 130, 18),
        "16 → 256 px 矢量绘制",
        ui_font(9.5),
        QColor("#6F839E"),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )

    tiles_top = tray_heading_y + 30.0
    tile_gap = 12.0
    tile_w = (col_w - tile_gap * 2) / 3.0
    tile_h = 122.0
    tiles = [
        (TrayState.IDLE, 0, "空闲", "0 运行 · 蓝灰", QColor(148, 163, 184, 60)),
        (TrayState.RUNNING, 2, "运行中 · 2", "正常执行 · 翠绿", QColor(16, 185, 129, 76)),
        (TrayState.STALLED, 2, "卡顿预警 · 2", "1 项卡顿 · 琥珀", QColor(245, 158, 11, 96)),
    ]
    for index, (state, count, label, sub, tile_border) in enumerate(tiles):
        tx = col_xs[2] + index * (tile_w + tile_gap)
        tile_rect = QRectF(tx, tiles_top, tile_w, tile_h)
        _rounded_fill(painter, tile_rect, 12.0, QColor(255, 255, 255, 9), tile_border)
        icon_size = 68.0
        pix = icon_pixmap(state, count, 160)
        icon_rect = QRectF(tx + (tile_w - icon_size) / 2.0, tiles_top + 12.0, icon_size, icon_size)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawPixmap(icon_rect, pix, QRectF(0, 0, 160, 160))
        painter.restore()
        _draw_text(
            painter,
            QRectF(tx, tiles_top + 86.0, tile_w, 18.0),
            label,
            ui_font(11.5, QFont.Weight.DemiBold),
            QColor("#E8EEF7"),
            Qt.AlignmentFlag.AlignCenter,
        )
        _draw_text(
            painter,
            QRectF(tx, tiles_top + 103.0, tile_w, 15.0),
            sub,
            ui_font(9.5),
            QColor("#7F93AE"),
            Qt.AlignmentFlag.AlignCenter,
        )

    notes_top = tiles_top + tile_h + 20.0
    painter.setPen(QColor(255, 255, 255, 20))
    painter.drawLine(QPointF(col_xs[2], notes_top), QPointF(col_xs[2] + col_w, notes_top))
    notes = [
        (QColor("#FBBF24"), "卡顿探活：0/2 可点「探活」→ 1/2 / 2/2 等待回应 → 失联标红"),
        (QColor("#EF4444"), "失联标红：疑似已失联 · 请人工处理（等待期后不再自动探活）"),
        (QColor("#34D399"), "双层 ETA：实测优先；否则本地画像基线 + EMA 预估；超时 95% 收尾"),
        (QColor("#60A5FA"), "0 假卡顿：已结算 / worker_done / 结项旧 Worker 全过滤 · 0 Token"),
    ]
    note_y = notes_top + 14.0
    for color, text in notes:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(col_xs[2] + 5, note_y + 9), 2.6, 2.6)
        _draw_text(
            painter,
            QRectF(col_xs[2] + 16, note_y, col_w - 16, 18),
            text,
            ui_font(9.6),
            QColor("#90A3BB"),
        )
        note_y += 21.0

    # ---- Footer ----------------------------------------------------------
    footer_line_y = COLLAGE_H - 36.0
    painter.setPen(QColor(255, 255, 255, 18))
    painter.drawLine(QPointF(left, footer_line_y), QPointF(left + total_w, footer_line_y))
    generated_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(generated_at))
    _draw_text(
        painter,
        QRectF(left, footer_line_y + 7, 640, 20),
        f"生成时间：{generated_text} · 数据来源：Orca 本地只读 SQLite / JSON · 0 AI Token",
        ui_font(9.5),
        QColor("#6F839E"),
    )
    _draw_text(
        painter,
        QRectF(left + total_w - 360, footer_line_y + 7, 360, 20),
        "Orca Progress Tray v1.1 · preview_collage.jpg",
        ui_font(9.5),
        QColor("#6F839E"),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )

    painter.end()
    pil = qimage_to_pil(image).convert("RGB")
    pil.save(out, format="JPEG", quality=93, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# Live single view
# ---------------------------------------------------------------------------


def render_live(
    output_path: Path | str,
    live_snapshot: Snapshot,
    *,
    generated_at: float | None = None,
) -> Path:
    generated_at = generated_at or time.time()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    live_time = live_snapshot.refreshed_at or generated_at
    panel = FloatingPanel(live_snapshot, pinned=True, preview_time=live_time)
    bare, shadowed = render_panel_pil(panel, 2.0)
    panel_w_px = bare.width  # 736 at 2x
    panel_h_px = bare.height
    body_x = (LIVE_W - panel_w_px) // 2
    body_y = 34
    pad_px = 24  # 12 logical * 2
    dest_w = shadowed.width
    dest_h = shadowed.height
    out_h = body_y + panel_h_px + 54

    image = QImage(LIVE_W, out_h, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#080D18"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    _paint_backdrop(painter, LIVE_W, out_h, "live")

    qshadow = pil_to_qimage(shadowed)
    painter.drawImage(QRectF(body_x - pad_px, body_y - pad_px, dest_w, dest_h), qshadow)

    footer_y = body_y + panel_h_px + 15
    generated_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(generated_at))
    _draw_text(
        painter,
        QRectF(32, footer_y, 470, 20),
        "实机真实数据 · Orca 本地只读 SQLite · 每 5 秒刷新 · 0 AI Token",
        ui_font(11.0, QFont.Weight.Medium),
        QColor("#93A6BF"),
    )
    _draw_text(
        painter,
        QRectF(LIVE_W - 300, footer_y, 268, 20),
        f"preview_live.jpg · {generated_text}",
        ui_font(10.0),
        QColor("#6F839E"),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )
    painter.end()

    pil = qimage_to_pil(image).convert("RGB")
    pil.save(out, format="JPEG", quality=93, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# v1.1 ETA showcase (preview_v1_1_eta.jpg, <= 960px wide)
# ---------------------------------------------------------------------------


_WRAP_TOKEN_RE = re.compile(r"[A-Za-z0-9_./%+\-]+|\s+|.")


def _wrap_text_lines(text: str, font: QFont, max_width: float) -> list[str]:
    """Wrap Chinese/English mixed text without splitting ASCII words like 'eta'."""

    metrics = QFontMetricsF(font)
    lines: list[str] = []
    current = ""
    for token in _WRAP_TOKEN_RE.findall(text):
        if token == "\n":
            if current:
                lines.append(current.rstrip())
            current = ""
            continue
        trial = current + token
        if current and metrics.horizontalAdvance(trial) > max_width:
            lines.append(current.rstrip())
            current = "" if token.isspace() else token
        else:
            if token.isspace() and not current:
                continue
            current = trial
    if current.strip():
        lines.append(current.rstrip())
    return lines


def render_v1_1_eta(
    output_path: Path | str,
    demo_snapshot: Snapshot | None = None,
    *,
    probe_snapshot: Snapshot | None = None,
    generated_at: float | None = None,
) -> Path:
    """v1.1 promo sheet: two crisp panels (ETA + probe states) + guard cards."""

    generated_at = generated_at or time.time()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if demo_snapshot is None:
        demo_snapshot = build_demo_snapshot()
    if probe_snapshot is None:
        probe_snapshot = build_probe_demo_snapshot(demo_snapshot.refreshed_at or None)

    width, height = 960, 1060
    panels_top = 110.0
    panel_w = 440.0
    panel_gap = 24.0
    panel_xs = [28.0, 28.0 + panel_w + panel_gap]
    scale = panel_w / PANEL_WIDTH
    panel_h = 560.0 * scale
    panel_bottom = panels_top + panel_h

    panel_a = FloatingPanel(demo_snapshot, pinned=True, preview_time=demo_snapshot.refreshed_at)
    panel_b = FloatingPanel(probe_snapshot, pinned=True, preview_time=probe_snapshot.refreshed_at)
    _, shadow_a = render_panel_pil(panel_a, 2.0)
    _, shadow_b = render_panel_pil(panel_b, 2.0)

    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#070B14"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    _paint_backdrop(painter, width, height, "live")

    # ---- Header ----------------------------------------------------------
    header_icon = icon_pixmap(TrayState.RUNNING, 0, 96)
    painter.drawPixmap(QRectF(28, 24, 36, 36), header_icon, QRectF(0, 0, 96, 96))
    _draw_text(
        painter,
        QRectF(80, 15, 650, 38),
        "Orca 实时进度托盘 v1.1",
        ui_font(25, QFont.Weight.DemiBold),
        QColor("#F8FAFC"),
    )
    _draw_text(
        painter,
        QRectF(81, 54, 700, 22),
        "0-Token 双层 ETA + 卡顿主动探活 · 实测优先 · 本地画像预估 · 95% 封顶 · 疑似失联标红",
        ui_font(12.2),
        QColor("#9FB2CA"),
    )
    badge_rect = QRectF(722, 26, 210, 28)
    _rounded_fill(painter, badge_rect, 14.0, QColor(255, 255, 255, 11), QColor(255, 255, 255, 28))
    _draw_text(
        painter,
        badge_rect,
        "v1.1 · 960×1060 JPEG",
        ui_font(10.5, QFont.Weight.Medium),
        QColor("#B6C5D9"),
        Qt.AlignmentFlag.AlignCenter,
    )

    # ---- Panel labels ----------------------------------------------------
    label_y = 82.0
    labels = [
        ("A", "双层 0-Token ETA", "预估 65% · 实测 68% · 95% 收尾 · 探活 0/2", QColor("#34D399")),
        ("B", "卡顿探活与失联状态", "已探活 1/2 · 2/2 · 疑似失联标红", QColor("#FBBF24")),
    ]
    for panel_x, (letter, title, subtitle, accent) in zip(panel_xs, labels):
        pill_rect = QRectF(panel_x, label_y, 26, 22)
        _rounded_fill(
            painter,
            pill_rect,
            8.0,
            QColor(accent.red(), accent.green(), accent.blue(), 34),
            QColor(accent.red(), accent.green(), accent.blue(), 88),
        )
        _draw_text(
            painter,
            pill_rect,
            letter,
            mono_font(11, QFont.Weight.DemiBold),
            accent.lighter(118),
            Qt.AlignmentFlag.AlignCenter,
        )
        _draw_text(
            painter,
            QRectF(panel_x + 34, label_y - 2, 180, 26),
            title,
            ui_font(12.8, QFont.Weight.DemiBold),
            QColor("#E8EEF7"),
        )
        _draw_text(
            painter,
            QRectF(panel_x + 150, label_y, panel_w - 150, 22),
            subtitle,
            ui_font(9.3),
            QColor("#7F93AD"),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

    # ---- Two crisp panels ------------------------------------------------
    _draw_panel_with_shadow(painter, shadow_a, x=panel_xs[0], y=panels_top, scale=scale)
    _draw_panel_with_shadow(painter, shadow_b, x=panel_xs[1], y=panels_top, scale=scale)

    captions = [
        (
            "预估 65% 约剩 3 分钟 · 实测 68% 约剩 4 分钟",
            "95% · 收尾/验收中（已超预估 2 分钟）· 卡顿 0/2 可点击「探活」",
        ),
        (
            "已探活(1/2) · 等待回应（冷却 12m）· 已探活(2/2) · 等待回应",
            "疑似已失联 · 请人工处理（红框）· 等待中不估算剩余时间",
        ),
    ]
    for panel_x, (line1, line2) in zip(panel_xs, captions):
        _draw_text(
            painter,
            QRectF(panel_x, panel_bottom + 8.0, panel_w, 16.0),
            line1,
            ui_font(9.8),
            QColor("#90A3BB"),
        )
        _draw_text(
            painter,
            QRectF(panel_x, panel_bottom + 25.0, panel_w, 16.0),
            line2,
            ui_font(9.8),
            QColor("#90A3BB"),
        )

    # ---- Bottom info cards ----------------------------------------------
    card_y = 838.0
    card_h = 158.0
    card_gap = 18.0
    card_w = (width - 56.0 - card_gap * 2) / 3.0
    info_cards = [
        (
            "双层 0-Token ETA",
            "#34D399",
            [
                "实测优先：progress.json 的 percent / eta_seconds，缺省按速率反推",
                "无进度：任务分类基线 + 本地 EMA 画像预估 3%–95%，每秒自然倒计时",
                "超预估：柔和封顶 95% → 收尾/验收中，绝不 99% 或负数",
            ],
        ),
        (
            "卡顿探活 · 防烧 Token",
            "#FBBF24",
            [
                "默认开启 · 15 分钟冷却 · 自动上限 2 次",
                "发信前 0-Token 本地复核，恢复即短路",
                "第 2 次无回应 15 分钟 → 红框疑似失联并停探",
                "probe_state.json / settings.json 持久化",
            ],
        ),
        (
            "零假卡顿 · 零泄漏",
            "#60A5FA",
            [
                "已结算会话 / worker_done / 结项或切换旧 Worker 全过滤",
                "每 5 秒只读 SQLite · 子进程全部 CREATE_NO_WINDOW",
                "平时 0 Token · 画像仅新样本原子落盘",
            ],
        ),
    ]
    for index, (heading, accent_hex, bullets) in enumerate(info_cards):
        card_x = 28.0 + index * (card_w + card_gap)
        card_rect = QRectF(card_x, card_y, card_w, card_h)
        accent = QColor(accent_hex)
        _rounded_fill(
            painter,
            card_rect,
            12.0,
            QColor(255, 255, 255, 8),
            QColor(accent.red(), accent.green(), accent.blue(), 58),
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent)
        painter.drawEllipse(QPointF(card_x + 16.0, card_y + 20.0), 3.2, 3.2)
        _draw_text(
            painter,
            QRectF(card_x + 26.0, card_y + 9.0, card_w - 36.0, 22.0),
            heading,
            ui_font(11.8, QFont.Weight.DemiBold),
            QColor("#E8EEF7"),
        )
        bullet_font = ui_font(9.6)
        line_y = card_y + 38.0
        for bullet in bullets:
            wrapped = _wrap_text_lines(bullet, bullet_font, card_w - 46.0)
            first_line = True
            for line in wrapped[:3]:
                if first_line:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor("#7F93AD"))
                    painter.drawEllipse(QPointF(card_x + 16.0, line_y + 8.5), 1.8, 1.8)
                    first_line = False
                _draw_text(
                    painter,
                    QRectF(card_x + 24.0, line_y, card_w - 34.0, 16.0),
                    line,
                    bullet_font,
                    QColor("#A6B8CF"),
                )
                line_y += 15.5
            line_y += 4.0

    # ---- Footer ----------------------------------------------------------
    footer_line_y = height - 40.0
    painter.setPen(QColor(255, 255, 255, 18))
    painter.drawLine(QPointF(28.0, footer_line_y), QPointF(width - 28.0, footer_line_y))
    generated_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(generated_at))
    _draw_text(
        painter,
        QRectF(28.0, footer_line_y + 8.0, 660.0, 20.0),
        f"Orca Progress Tray v1.1 · 双层 ETA + 卡顿探活 · 生成时间 {generated_text} · 0 AI Token",
        ui_font(9.5),
        QColor("#6F839E"),
    )
    _draw_text(
        painter,
        QRectF(width - 328.0, footer_line_y + 8.0, 300.0, 20.0),
        "preview_v1_1_eta.jpg · 960×1060 JPEG",
        ui_font(9.5),
        QColor("#6F839E"),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )

    painter.end()
    pil = qimage_to_pil(image).convert("RGB")
    pil.save(out, format="JPEG", quality=93, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# v1.2 rounds showcase (preview_v1_2_rounds.jpg, <= 1280px wide)
# ---------------------------------------------------------------------------


def build_rounds_demo_snapshot(now: float | None = None) -> Snapshot:
    """Neutral v1.2 demo: round 1, round 2 rework, short review, probe + lost."""

    if now is None:
        now = datetime(2026, 12, 15, 18, 35, 5).timestamp()

    round1 = TaskItem(
        id="round1-normal",
        title="重构托盘悬浮窗 4K 渲染管线",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=None,
        stage="调用工具：shell",
        started_at=now - 351.0,
        round_started_at=now - 351.0,
        total_started_at=now - 351.0,
        round_index=1,
        updated_at=now - 2.0,
        last_activity_at=now - 2.0,
        dispatch_id="ctx_round1",
        worker_active=True,
    )
    apply_eta(round1, now, None)

    round2 = TaskItem(
        id="round2-rework",
        title="修复缩略图比例回归问题（按验收意见返工）",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=None,
        stage="写入文件 · 已按验收意见重置进度",
        started_at=now - 180.0,
        round_started_at=now - 180.0,
        total_started_at=now - 18 * 60.0,
        round_index=2,
        is_rework=True,
        updated_at=now - 3.0,
        last_activity_at=now - 3.0,
        dispatch_id="ctx_round2",
        worker_active=True,
    )
    apply_eta(round2, now, None)

    review = TaskItem(
        id="round-review",
        title="修复缩略图比例回归问题",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="验收核查",
        executor_kind="review",
        percent=None,
        stage="Coordinator 正在核验交付物与日志",
        started_at=now - 60.0,
        round_started_at=now - 60.0,
        total_started_at=now - 20 * 60.0,
        round_index=2,
        is_rework=True,
        is_reviewing=True,
        updated_at=now - 4.0,
        last_activity_at=now - 4.0,
        dispatch_id="ctx_review",
        worker_active=False,
    )
    apply_eta(review, now, None)

    stalled = TaskItem(
        id="round-probe-stalled",
        title="整理发布说明与验收清单",
        bot="代码开发",
        status=TaskStatus.RUNNING,
        executor="Codex 6.3",
        executor_kind="codex",
        percent=42.0,
        stage="调用工具：bash",
        started_at=now - (27 * 60 + 40),
        round_started_at=now - (27 * 60 + 40),
        total_started_at=now - (27 * 60 + 40),
        round_index=1,
        updated_at=now - (14 * 60 + 12),
        last_activity_at=now - (14 * 60 + 10),
        is_stalled=True,
        stalled_seconds=14 * 60 + 10,
        dispatch_id="ctx_probe_stalled",
        worker_active=True,
        progress_percent=42.0,
        progress_mode="stalled",
        eta_text="可能卡住（已静默 14 分钟）",
        task_category="code_dev",
        probe_count=0,
        probe_max=2,
        probe_enabled=True,
        probe_hint="立即执行单次探活（先本地 0-Token 复核；15 分钟冷却，自动上限 2 次）",
    )

    lost = TaskItem(
        id="round-probe-lost",
        title="批量核验参考素材并生成清单",
        bot="视频剪辑",
        status=TaskStatus.RUNNING,
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        percent=42.0,
        stage="调用工具：read",
        started_at=now - (42 * 60 + 10),
        round_started_at=now - (42 * 60 + 10),
        total_started_at=now - (42 * 60 + 10),
        round_index=1,
        updated_at=now - (34 * 60 + 5),
        last_activity_at=now - (34 * 60 + 5),
        is_stalled=True,
        stalled_seconds=34 * 60 + 5,
        dispatch_id="ctx_probe_lost",
        worker_active=True,
        progress_percent=42.0,
        progress_mode="stalled",
        eta_text=LOST_TEXT,
        task_category="code_dev",
        probe_count=2,
        probe_max=2,
        probe_lost=True,
        probe_enabled=False,
        probe_hint="已疑似失联，不再自动探活，请人工处理",
    )

    return Snapshot(
        tasks=[round1, round2, review, stalled, lost],
        needs_you=_demo_needs_you(),
        refreshed_at=now,
        source="demo",
    )


def render_v1_2_rounds(
    output_path: Path | str,
    demo_snapshot: Snapshot | None = None,
    *,
    generated_at: float | None = None,
) -> Path:
    """v1.2 promo sheet: per-round timing, rework reset, review + probe states."""

    generated_at = generated_at or time.time()
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if demo_snapshot is None:
        demo_snapshot = build_rounds_demo_snapshot()
    now = demo_snapshot.refreshed_at or None
    tasks = list(demo_snapshot.tasks)
    left_tasks = [t for t in tasks if t.id in {"round1-normal", "round2-rework", "round-review"}]
    right_tasks = [t for t in tasks if t.id in {"round-probe-stalled", "round-probe-lost"}]
    if not left_tasks or not right_tasks:
        left_tasks = tasks[:3]
        right_tasks = tasks[3:]
    left_snap = Snapshot(
        tasks=left_tasks,
        needs_you=demo_snapshot.needs_you,
        refreshed_at=demo_snapshot.refreshed_at,
        source="demo",
    )
    right_snap = Snapshot(
        tasks=right_tasks,
        needs_you=demo_snapshot.needs_you,
        refreshed_at=demo_snapshot.refreshed_at,
        source="demo",
    )

    width, height = 1040, 780
    panels_top = 110.0
    panel_w = 480.0
    panel_gap = 24.0
    panel_xs = [28.0, 28.0 + panel_w + panel_gap]
    scale = panel_w / PANEL_WIDTH

    panel_left = FloatingPanel(left_snap, pinned=True, preview_time=now)
    panel_right = FloatingPanel(right_snap, pinned=True, preview_time=now)
    _, shadow_left = render_panel_pil(panel_left, 2.0)
    _, shadow_right = render_panel_pil(panel_right, 2.0)
    left_body_h = panel_left.height() * scale
    right_body_h = panel_right.height() * scale

    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("#070B14"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    _paint_backdrop(painter, width, height, "live")

    # Header.
    header_icon = icon_pixmap(TrayState.RUNNING, 0, 96)
    painter.drawPixmap(QRectF(28, 22, 36, 36), header_icon, QRectF(0, 0, 96, 96))
    _draw_text(
        painter,
        QRectF(76, 13, 700, 38),
        "Orca 实时进度托盘 v1.2",
        ui_font(24, QFont.Weight.DemiBold),
        QColor("#F8FAFC"),
    )
    _draw_text(
        painter,
        QRectF(77, 50, 800, 22),
        "单轮独立计时 · 返工自动重置进度条与 ETA · 短验收态 · 0-Token 本地只读",
        ui_font(11.8),
        QColor("#9FB2CA"),
    )
    badge_rect = QRectF(806, 24, 206, 28)
    _rounded_fill(painter, badge_rect, 14.0, QColor(255, 255, 255, 11), QColor(255, 255, 255, 28))
    _draw_text(
        painter,
        badge_rect,
        "v1.2 · 1040×780 JPEG",
        ui_font(10.0, QFont.Weight.Medium),
        QColor("#B6C5D9"),
        Qt.AlignmentFlag.AlignCenter,
    )

    # Panel labels.
    label_y = 80.0
    labels = [
        ("A", "单轮独立计时 + 返工重置", "第 1 轮 → 第 2 轮返工 → 短验收态", QColor("#FBBF24")),
        ("B", "卡顿探活与失联红卡", "探活按钮可点击 · 2/2 无回应标红", QColor("#34D399")),
    ]
    for panel_x, (letter, title, subtitle, accent) in zip(panel_xs, labels):
        pill_rect = QRectF(panel_x, label_y, 26, 22)
        _rounded_fill(
            painter,
            pill_rect,
            8.0,
            QColor(accent.red(), accent.green(), accent.blue(), 34),
            QColor(accent.red(), accent.green(), accent.blue(), 88),
        )
        _draw_text(
            painter,
            pill_rect,
            letter,
            mono_font(11, QFont.Weight.DemiBold),
            accent.lighter(118),
            Qt.AlignmentFlag.AlignCenter,
        )
        _draw_text(
            painter,
            QRectF(panel_x + 34, label_y - 2, 240, 26),
            title,
            ui_font(12.6, QFont.Weight.DemiBold),
            QColor("#E8EEF7"),
        )
        _draw_text(
            painter,
            QRectF(panel_x + 230, label_y, panel_w - 230, 22),
            subtitle,
            ui_font(9.2),
            QColor("#7F93AD"),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

    # Panels.
    _draw_panel_with_shadow(painter, shadow_left, x=panel_xs[0], y=panels_top, scale=scale)
    _draw_panel_with_shadow(painter, shadow_right, x=panel_xs[1], y=panels_top, scale=scale)

    # Captions under left panel.
    cap_y = panels_top + left_body_h + 10.0
    _draw_text(
        painter,
        QRectF(panel_xs[0], cap_y, panel_w, 16.0),
        "第 1 轮 预估 65% 约剩 3 分钟 · 第 2 轮返工自动重置计时/进度（弱字 总18m）",
        ui_font(9.6),
        QColor("#90A3BB"),
    )
    _draw_text(
        painter,
        QRectF(panel_xs[0], cap_y + 17.0, panel_w, 16.0),
        "Worker 交卷 → 短验收态：验收核查中 · 预估 57% 约剩 1 分钟（独立 105s 基线）",
        ui_font(9.6),
        QColor("#90A3BB"),
    )
    cap_y_right = panels_top + right_body_h + 10.0
    _draw_text(
        painter,
        QRectF(panel_xs[1], cap_y_right, panel_w, 16.0),
        "真实静默 ≥10 分钟才出现探活按钮（先 0-Token 本地复核）",
        ui_font(9.6),
        QColor("#90A3BB"),
    )
    _draw_text(
        painter,
        QRectF(panel_xs[1], cap_y_right + 17.0, panel_w, 16.0),
        "第 2 次探活 15 分钟仍无回应 → 疑似失联红框并停止自动探活",
        ui_font(9.6),
        QColor("#90A3BB"),
    )

    # v1.2 info card under right panel.
    card_x = panel_xs[1]
    card_y = cap_y_right + 46.0
    card_w = panel_w
    card_h = 128.0
    _rounded_fill(
        painter,
        QRectF(card_x, card_y, card_w, card_h),
        12.0,
        QColor(255, 255, 255, 8),
        QColor(56, 189, 248, 58),
    )
    _draw_text(
        painter,
        QRectF(card_x + 14, card_y + 9, card_w - 28, 20),
        "v1.2 单轮计时与验收态要点",
        ui_font(11.6, QFont.Weight.DemiBold),
        QColor("#E8EEF7"),
    )
    bullets = [
        "返工 / 新一轮派发自动以本轮开始时间重置计时与进度条，绝不沿用旧轮时长",
        "仅剩 Coordinator 核查时切换「验收核查」：独立 105 秒短基线 + 天蓝徽章",
        "多轮 Item 按 succeeded 派发逐轮入账 EMA（round:<dispatch_id>），杜绝总耗时污染",
        "悬浮卡片悬停可查看当前轮次、本轮耗时与累计总耗时",
    ]
    bullet_font = ui_font(9.4)
    line_y = card_y + 34.0
    for bullet in bullets:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#7F93AD"))
        painter.drawEllipse(QPointF(card_x + 16.0, line_y + 7.5), 1.8, 1.8)
        _draw_text(
            painter,
            QRectF(card_x + 24.0, line_y, card_w - 34.0, 16.0),
            bullet,
            bullet_font,
            QColor("#A6B8CF"),
        )
        line_y += 21.0

    # Footer.
    footer_line_y = height - 30.0
    painter.setPen(QColor(255, 255, 255, 18))
    painter.drawLine(QPointF(28.0, footer_line_y), QPointF(width - 28.0, footer_line_y))
    generated_text = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(generated_at))
    _draw_text(
        painter,
        QRectF(28.0, footer_line_y + 7.0, 680.0, 18.0),
        f"Orca Progress Tray v1.2 · 单轮独立计时 + 返工重置 + 短验收态 · 生成时间 {generated_text}",
        ui_font(8.8),
        QColor("#6F839E"),
    )
    _draw_text(
        painter,
        QRectF(width - 320.0, footer_line_y + 7.0, 292.0, 18.0),
        "preview_v1_2_rounds.jpg · 1040×780 JPEG",
        ui_font(8.8),
        QColor("#6F839E"),
        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
    )

    painter.end()
    pil = qimage_to_pil(image).convert("RGB")
    pil.save(out, format="JPEG", quality=93, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# v1.4 workflow-stage showcase (5 real offscreen FloatingPanel grabs)
# ---------------------------------------------------------------------------


_OFFSCREEN_FONTS_READY = False


def ensure_offscreen_fonts() -> None:
    """Load Windows CJK/mono font files when the offscreen plugin has no DB."""

    global _OFFSCREEN_FONTS_READY
    if _OFFSCREEN_FONTS_READY:
        return
    _OFFSCREEN_FONTS_READY = True
    try:
        families = set(QFontDatabase.families())
    except Exception:
        families = set()
    if "Microsoft YaHei UI" in families and "Consolas" in families:
        return
    candidates = (
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\consolab.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    )
    for path in candidates:
        try:
            if os.path.exists(path):
                QFontDatabase.addApplicationFont(path)
        except Exception:
            continue


def build_stage_demo_snapshot(now: float | None = None) -> Snapshot:
    """Neutral v1.4 demo: five workflow stages with honest stage ETA text."""

    if now is None:
        now = datetime(2026, 12, 20, 18, 30, 5).timestamp()

    def _task(**kwargs: object) -> TaskItem:
        stage_elapsed = float(kwargs.pop("stage_elapsed", 0.0))
        round_elapsed = float(kwargs.pop("round_elapsed", 180.0))
        total_elapsed = float(kwargs.pop("total_elapsed", round_elapsed))
        executor = kwargs.pop("executor", "DeepSeek 4.1")
        executor_kind = kwargs.pop("executor_kind", "deepseek")
        worker_active = bool(kwargs.pop("worker_active", True))
        task = TaskItem(
            status=TaskStatus.RUNNING,
            executor=executor,
            executor_kind=executor_kind,
            percent=None,
            started_at=now - round_elapsed,
            round_started_at=now - round_elapsed,
            total_started_at=now - total_elapsed,
            updated_at=now - 2.0,
            last_activity_at=now - 2.0,
            worker_active=worker_active,
            step_state="running",
            step_source="journal",
            step_started_at=now - 15.0,
            workflow_stage_elapsed_sec=stage_elapsed,
            **kwargs,  # type: ignore[arg-type]
        )
        apply_eta(task, now, None)
        return task

    planning = _task(
        id="stage-planning",
        title="需求梳理与实现方案对比分析",
        bot="产品策划",
        stage="正在检索：竞品功能清单与接口约束",
        step_kind="tool",
        step_label="正在读取文件：design_spec.md",
        step_detail="C:\\workspace\\demo-app\\docs\\design_spec.md",
        step_tool="read",
        workflow_stage="planning",
        workflow_stage_index=0,
        stage_elapsed=25.0,
        round_elapsed=300.0,
    )
    executing = _task(
        id="stage-executing",
        title="实现悬浮窗卡片阶段链渲染",
        bot="代码开发",
        stage="正在修改文件：floating_window.py",
        step_kind="tool",
        step_label="正在修改文件：floating_window.py",
        step_detail="C:\\workspace\\demo-app\\src\\floating_window.py",
        step_tool="edit",
        workflow_stage="executing",
        workflow_stage_index=1,
        stage_elapsed=122.0,
        round_elapsed=360.0,
    )
    verifying = _task(
        id="stage-verifying",
        title="全量回归测试与发布打包校验",
        bot="代码开发",
        executor="Codex 6.3",
        executor_kind="codex",
        stage="正在执行命令：pytest -q",
        step_kind="tool",
        step_label="正在执行命令：pytest -q",
        step_detail="pytest -q tests/",
        step_tool="shell",
        workflow_stage="verifying",
        workflow_stage_index=2,
        stage_elapsed=30.0,
        round_elapsed=420.0,
    )
    reviewing = _task(
        id="stage-reviewing",
        title="移交审核：汇总变更与终审确认",
        bot="Boss",
        executor="验收核查",
        executor_kind="review",
        is_reviewing=True,
        stage="Worker 已交卷，验收核查中…",
        step_kind="model",
        step_label="正在输出回复…",
        step_detail="正在核对交付清单与验收要点",
        step_tool="",
        workflow_stage="reviewing",
        workflow_stage_index=3,
        stage_elapsed=12.0,
        round_elapsed=72.0,
        worker_active=False,
    )
    reworking = _task(
        id="stage-reworking",
        title="按验收意见修复缩略图比例回归",
        bot="代码开发",
        round_index=2,
        is_rework=True,
        rework_round=2,
        stage="第 2 轮返工修复 · 正在执行回归测试",
        step_kind="tool",
        step_label="正在执行命令：pytest -q tests/test_ui_state.py",
        step_detail="pytest -q tests/test_ui_state.py",
        step_tool="shell",
        workflow_stage="reworking",
        workflow_stage_index=2,
        stage_elapsed=100.0,
        round_elapsed=180.0,
        total_elapsed=18 * 60.0,
    )
    return Snapshot(
        tasks=[planning, executing, verifying, reviewing, reworking],
        needs_you=[],
        refreshed_at=now,
        source="demo",
    )


def _grab_panel_rgba(panel: FloatingPanel) -> Image.Image:
    """Capture the real widget via QWidget.grab() under the offscreen platform."""

    app = QGuiApplication.instance()
    panel.show()
    if app is not None:
        app.processEvents()
    pixmap = panel.grab()
    if app is not None:
        app.processEvents()
    panel.hide()
    image = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    return qimage_to_pil(image)


def render_v1_4_stages(
    output_path: Path | str,
    demo_snapshot: Snapshot | None = None,
    *,
    generated_at: float | None = None,
) -> Path:
    """Compose five real FloatingPanel.grab() cards into one <=1280px JPEG grid."""

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ensure_offscreen_fonts()
    if demo_snapshot is None:
        demo_snapshot = build_stage_demo_snapshot()
    tasks = list(demo_snapshot.tasks)[:5]
    if not tasks:
        tasks = list(build_stage_demo_snapshot().tasks)
    now = demo_snapshot.refreshed_at or time.time()
    cells: list[Image.Image] = []
    for task in tasks:
        snap = Snapshot(
            tasks=[task],
            needs_you=[],
            refreshed_at=now,
            source="demo",
        )
        panel = FloatingPanel(snap, pinned=True, preview_time=now)
        cells.append(_grab_panel_rgba(panel))
    cell_w = max(cell.width for cell in cells)
    cell_h = max(cell.height for cell in cells)
    cols = 3
    rows = (len(cells) + cols - 1) // cols
    pad = 16
    gap = 16
    canvas_w = min(1280, pad * 2 + cols * cell_w + (cols - 1) * gap)
    canvas_h = pad * 2 + rows * cell_h + (rows - 1) * gap
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (14, 18, 26, 255))
    for index, cell in enumerate(cells):
        col = index % cols
        row = index // cols
        x = pad + col * (cell_w + gap)
        y = pad + row * (cell_h + gap)
        if cell.width > cell_w:
            cell = cell.resize((cell_w, cell.height), Image.Resampling.LANCZOS)
        canvas.alpha_composite(cell, (x, y))
    rgb = canvas.convert("RGB")
    if rgb.width > 1280:
        ratio = 1280.0 / rgb.width
        rgb = rgb.resize((1280, int(round(rgb.height * ratio))), Image.Resampling.LANCZOS)
    rgb.save(out, format="JPEG", quality=90, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# v1.5 pace-driven ETA, honest intervals, checklist & live-heartbeat showcase
# ---------------------------------------------------------------------------


def build_v15_demo_snapshot(now: float | None = None) -> Snapshot:
    """Neutral v1.5 demo: 6 real scenarios (3x2 collage)."""

    if now is None:
        now = datetime(2026, 12, 29, 18, 30, 5).timestamp()

    def _task(**kwargs: object) -> TaskItem:
        stage_elapsed = float(kwargs.pop("stage_elapsed", 0.0))
        round_elapsed = float(kwargs.pop("round_elapsed", 180.0))
        total_elapsed = float(kwargs.pop("total_elapsed", round_elapsed))
        hb_age = kwargs.pop("hb_age", None)
        hb_kind = str(kwargs.pop("hb_kind", "") or "")
        executor = kwargs.pop("executor", "DeepSeek 4.1")
        executor_kind = kwargs.pop("executor_kind", "deepseek")
        worker_active = bool(kwargs.pop("worker_active", True))
        defaults: dict[str, object] = {
            "status": TaskStatus.RUNNING,
            "executor": executor,
            "executor_kind": executor_kind,
            "percent": None,
            "started_at": now - round_elapsed,
            "round_started_at": now - round_elapsed,
            "total_started_at": now - total_elapsed,
            "updated_at": now - float(hb_age if hb_age is not None else 2.0),
            "last_activity_at": now - float(hb_age if hb_age is not None else 2.0),
            "worker_active": worker_active,
            "step_state": "running",
            "step_source": "journal",
            "step_observed_at": now - float(hb_age if hb_age is not None else 2.0),
            "step_started_at": now - 15.0,
            "workflow_stage_elapsed_sec": stage_elapsed,
        }
        defaults.update(kwargs)
        task = TaskItem(**defaults)  # type: ignore[arg-type]
        if hb_age is not None:
            task.last_heartbeat_at = now - float(hb_age)
            task.heartbeat_age_sec = float(hb_age)
            task.heartbeat_kind = hb_kind
            task.heartbeat_text = format_heartbeat_text(hb_kind, float(hb_age))
        apply_eta(task, now, None)
        return task

    ffmpeg = _task(
        id="v15-ffmpeg",
        title="FFmpeg 批量转码 8 组素材",
        bot="视频剪辑",
        executor="Codex 6.3",
        executor_kind="codex",
        stage="FFmpeg 转码批次输出中",
        step_kind="tool",
        step_label="FFmpeg 转码",
        step_detail="ffmpeg -i clip.mp4 -c:v libx264 out.mp4",
        step_tool="shell",
        workflow_stage="executing",
        workflow_stage_index=1,
        stage_elapsed=63.0,
        round_elapsed=95.0,
        step_done=3,
        step_total=8,
        step_unit="组",
        eta_workload_type="deterministic_tool",
        size_tier="M",
        hb_age=2.0,
        hb_kind="tool",
    )
    planning = _task(
        id="v15-planning",
        title="需求分析与实现方案对比策划",
        bot="产品策划",
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        stage="梳理目标拆解、风险与里程碑",
        step_kind="model",
        step_state="awaiting_model",
        step_label="正在输出分析回复…",
        step_detail="拆解需求边界并比较两种实现方案",
        workflow_stage="planning",
        workflow_stage_index=0,
        stage_elapsed=10.0,
        round_elapsed=45.0,
        size_tier="M",
        eta_workload_type="ai_reasoning",
        hb_age=4.0,
        hb_kind="output",
    )
    checklist = _task(
        id="v15-checklist",
        title="模块迁移与配套单测分步落地",
        bot="代码开发",
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        stage="批量迁移 6 个步骤",
        step_kind="tool",
        step_label="正在修改文件：steps.py",
        step_detail="C:\\workspace\\demo-app\\src\\steps.py",
        step_tool="edit",
        workflow_stage="executing",
        workflow_stage_index=1,
        stage_elapsed=300.0,
        round_elapsed=330.0,
        step_done=4,
        step_total=6,
        step_unit="步",
        step_checklist=[
            {"title": "梳理迁移清单", "done": True},
            {"title": "更新模型字段", "done": True},
            {"title": "接入进度解析", "done": True},
            {"title": "补充专项单测", "done": True},
            {"title": "更新文档与示例", "done": False},
            {"title": "全量回归验收", "done": False},
        ],
        size_tier="L",
        eta_workload_type="ai_reasoning",
        hb_age=5.0,
        hb_kind="tool",
    )
    verifying = _task(
        id="v15-verifying",
        title="全量回归测试与发布前自检",
        bot="代码开发",
        executor="Codex 6.3",
        executor_kind="codex",
        stage="正在执行命令：pytest -q",
        step_kind="tool",
        step_label="正在执行命令：pytest -q",
        step_detail="pytest -q tests/",
        step_tool="shell",
        workflow_stage="verifying",
        workflow_stage_index=2,
        stage_elapsed=75.0,
        round_elapsed=420.0,
        step_done=5,
        step_total=8,
        step_unit="项",
        eta_workload_type="deterministic_tool",
        size_tier="M",
        hb_age=3.0,
        hb_kind="tool",
    )
    reviewing = _task(
        id="v15-reviewing",
        title="移交审核：汇总变更与终审确认",
        bot="Boss",
        executor="验收核查",
        executor_kind="review",
        is_reviewing=True,
        stage="Worker 已交卷，验收核查中…",
        step_kind="model",
        step_state="awaiting_model",
        step_label="正在输出验收结论…",
        step_detail="核对交付清单与验收要点",
        workflow_stage="reviewing",
        workflow_stage_index=3,
        stage_elapsed=15.0,
        round_elapsed=72.0,
        size_tier="M",
        eta_workload_type="ai_reasoning",
        worker_active=False,
        hb_age=2.0,
        hb_kind="output",
    )
    reworking = _task(
        id="v15-reworking",
        title="按验收意见返工修复边界问题",
        bot="代码开发",
        executor="DeepSeek 4.1",
        executor_kind="deepseek",
        round_index=2,
        is_rework=True,
        rework_round=2,
        stage="第 2 轮返工中：梳理修复方案",
        step_kind="model",
        step_state="awaiting_model",
        step_label="等待模型响应",
        step_detail="梳理返工修复顺序与回归范围",
        workflow_stage="reworking",
        workflow_stage_index=1,
        stage_elapsed=30.0,
        round_elapsed=180.0,
        total_elapsed=18 * 60.0,
        size_tier="M",
        eta_workload_type="ai_reasoning",
        hb_age=95.0,
        hb_kind="quiet",
    )
    return Snapshot(
        tasks=[ffmpeg, planning, checklist, verifying, reviewing, reworking],
        needs_you=[],
        refreshed_at=now,
        source="demo",
    )


def render_v1_5_stages(
    output_path: Path | str,
    demo_snapshot: Snapshot | None = None,
    *,
    generated_at: float | None = None,
) -> Path:
    """Compose six real FloatingPanel.grab() cards into one <=1280px JPEG grid."""

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    ensure_offscreen_fonts()
    if demo_snapshot is None:
        demo_snapshot = build_v15_demo_snapshot()
    tasks = list(demo_snapshot.tasks)[:6]
    if not tasks:
        tasks = list(build_v15_demo_snapshot().tasks)
    now = demo_snapshot.refreshed_at or time.time()
    cells: list[Image.Image] = []
    for task in tasks:
        snap = Snapshot(
            tasks=[task],
            needs_you=[],
            refreshed_at=now,
            source="demo",
        )
        panel = FloatingPanel(snap, pinned=True, preview_time=now)
        cells.append(_grab_panel_rgba(panel))
    cell_w = max(cell.width for cell in cells)
    cell_h = max(cell.height for cell in cells)
    cols = 3
    rows = (len(cells) + cols - 1) // cols
    pad = 16
    gap = 16
    canvas_w = min(1280, pad * 2 + cols * cell_w + (cols - 1) * gap)
    canvas_h = pad * 2 + rows * cell_h + (rows - 1) * gap
    canvas = Image.new("RGBA", (canvas_w, canvas_h), (14, 18, 26, 255))
    for index, cell in enumerate(cells):
        col = index % cols
        row = index // cols
        x = pad + col * (cell_w + gap)
        y = pad + row * (cell_h + gap)
        if cell.width > cell_w:
            cell = cell.resize((cell_w, cell.height), Image.Resampling.LANCZOS)
        canvas.alpha_composite(cell, (x, y))
    rgb = canvas.convert("RGB")
    if rgb.width > 1280:
        ratio = 1280.0 / rgb.width
        rgb = rgb.resize((1280, int(round(rgb.height * ratio))), Image.Resampling.LANCZOS)
    rgb.save(out, format="JPEG", quality=86, subsampling=0, optimize=True, progressive=True)
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _project_root() -> Path:
    candidate = Path(__file__).resolve().parents[1]
    if (candidate / "assets").is_dir() or (candidate / "pyproject.toml").exists():
        return candidate
    return Path.cwd()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render Orca Progress Tray acceptance previews.")
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--skip-ico", action="store_true")
    args = parser.parse_args(argv)

    if QGuiApplication.instance() is None:
        if hasattr(QGuiApplication, "setHighDpiScaleFactorRoundingPolicy"):
            QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        app = QApplication([sys.argv[0]])
        app.setFont(ui_font(12))
    ensure_offscreen_fonts()

    root = _project_root()
    out_dir = args.output_dir or (root / "assets" / "preview")
    out_dir.mkdir(parents=True, exist_ok=True)

    if not args.skip_ico:
        generate_ico(root / "assets" / "orca_progress.ico")

    collector = Collector()
    started = time.perf_counter()
    live_snapshot = collector.collect()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    generated_at = time.time()
    # Decorate the real snapshot with persisted probe states (read/update local
    # probe_state.json only; no probe CLI calls are made by preview rendering).
    try:
        Prober(collector=collector).apply_state(
            live_snapshot, now=live_snapshot.refreshed_at or generated_at
        )
    except Exception:
        pass

    collage_path = render_collage(out_dir / "preview_collage.jpg", live_snapshot, generated_at=generated_at)
    live_path = render_live(out_dir / "preview_live.jpg", live_snapshot, generated_at=generated_at)
    eta_path = render_v1_1_eta(
        out_dir / "preview_v1_1_eta.jpg", build_demo_snapshot(), generated_at=generated_at
    )
    rounds_path = render_v1_2_rounds(
        out_dir / "preview_v1_2_rounds.jpg", build_rounds_demo_snapshot(), generated_at=generated_at
    )
    stages_path = render_v1_4_stages(
        out_dir / "preview_v1_4_stages.jpg", build_stage_demo_snapshot(), generated_at=generated_at
    )
    v15_path = render_v1_5_stages(
        out_dir / "preview_v1_5_stages.jpg", build_v15_demo_snapshot(), generated_at=generated_at
    )

    for path in (collage_path, live_path, eta_path, rounds_path, stages_path, v15_path):
        with Image.open(path) as img:
            print(f"{path} | {img.size[0]}x{img.size[1]} | {img.format} | {path.stat().st_size / 1024:.1f} KiB")
    print(
        f"live snapshot: source={live_snapshot.source}, tasks={live_snapshot.total_count}, "
        f"running={live_snapshot.running_count}, stalled={live_snapshot.stalled_count}, "
        f"waiting={live_snapshot.waiting_count}, needs_you={live_snapshot.needs_you_count}, "
        f"collect={elapsed_ms:.1f}ms, errors={len(live_snapshot.errors)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
