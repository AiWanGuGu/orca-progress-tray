"""Frameless dark-glass floating progress window (PySide6, 4K HiDPI ready).

The visual body is a custom-painted :class:`FloatingPanel`; the top-level
:class:`FloatingProgressWindow` adds a transparent shadow margin, window
flags, dragging, screen clamping and position persistence.
"""

from __future__ import annotations

import math
import os
import time
from functools import lru_cache
from typing import Any, Optional

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QRectF,
    QSettings,
    QTimer,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QGuiApplication,
    QHelpEvent,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
    QWheelEvent,
)
from PySide6.QtWidgets import QGraphicsDropShadowEffect, QMenu, QToolTip, QVBoxLayout, QWidget

from .eta import EtaDisplay, evaluate_task_eta
from .models import Snapshot, TaskItem, TaskStatus, TrayState, format_elapsed, snapshot_signature
from .paths import local_state_dir
from .prober import LOST_TEXT
from .steps import (
    STAGE_NODES,
    STAGE_SHORT_LABELS,
    effective_step_label,
    format_heartbeat_text,
    heartbeat_color_level,
    stuck_notice,
)

# ---------------------------------------------------------------------------
# Geometry constants (logical pixels)
# ---------------------------------------------------------------------------
PANEL_WIDTH = 368
MAX_HEIGHT = 560
HEADER_H = 50
FOOTER_H = 44
EMPTY_BODY_H = 86
COMPACT_H = 36
SNAP_EDGE_THRESHOLD = 18
CARD_H = 134
CARD_GAP = 8
CONTENT_TOP = 4
CONTENT_BOTTOM = 10
SIDE_PAD = 14
SHADOW_MARGIN = 14
PANEL_RADIUS = 14
CARD_RADIUS = 10
HEADER_BTN_SIZE = 28.0
HEADER_BTN_STEP = 31.0
HEADER_RIGHT_PAD = 12.0

UI_FONT_FAMILIES = ["Microsoft YaHei UI", "Segoe UI", "sans-serif"]
MONO_FONT_FAMILIES = ["Cascadia Mono", "Consolas", "Courier New"]

# Palette — dark industrial glass with layered 1px borders.
BG = QColor(15, 19, 27, 244)
BORDER = QColor(255, 255, 255, 36)
BORDER_INNER = QColor(255, 255, 255, 10)
TEXT_PRIMARY = QColor("#F8FAFC")
TEXT_SECONDARY = QColor("#CBD5E1")
TEXT_MUTED = QColor("#94A3B8")
TEXT_DIM = QColor("#6B7A90")
GREEN = QColor("#34D399")
GREEN_DEEP = QColor("#10B981")
GREEN_TEXT = QColor("#6EE7B7")
AMBER = QColor("#FBBF24")
AMBER_DEEP = QColor("#F59E0B")
AMBER_TEXT = QColor("#FCD34D")
SLATE = QColor("#94A3B8")
SLATE_DEEP = QColor("#64748B")
SKY_TEXT = QColor("#7DD3FC")

LOST_RED = QColor("#EF4444")
LOST_TEXT_COLOR = QColor("#FCA5A5")
LOST_DOT_COLOR = QColor("#F87171")
# Warm red-orange used to separate API-retry stalls from ordinary amber stalls.
RETRY_WARN = QColor("#F97316")
RETRY_WARN_TEXT = QColor("#FDBA74")
RETRY_WARN_SOFT = QColor(249, 115, 22, 18)

STATE_ACCENTS = {
    TrayState.IDLE: QColor("#94A3B8"),
    TrayState.RUNNING: GREEN,
    TrayState.STALLED: AMBER,
    TrayState.LOST: LOST_RED,
}

LEGACY_STALL_PREFIX = "疑似卡顿（超10分钟无新动作）"

# ETA line (text, accent dot) colours per progress_mode.
ETA_TEXT_COLORS: dict[str, QColor] = {
    "measured": QColor("#A7F3D0"),
    "reference": QColor("#A7F3D0"),
    "elapsed_only": QColor("#CBD5E1"),
    "stalled": QColor("#FCD34D"),
    "waiting": QColor("#94A3B8"),
    "indeterminate": QColor("#A7F3D0"),
    "lost": LOST_TEXT_COLOR,
}
ETA_DOT_COLORS: dict[str, QColor] = {
    "measured": QColor("#5EEAD4"),
    "reference": QColor("#5EEAD4"),
    "elapsed_only": QColor("#94A3B8"),
    "stalled": QColor("#FBBF24"),
    "waiting": QColor("#64748B"),
    "indeterminate": QColor("#34D399"),
    "lost": LOST_DOT_COLOR,
}

# v1.5 live-heartbeat color buckets: <15s emerald, <60s cyan, <180s amber, >180s warm orange.
HEARTBEAT_LEVEL_COLORS: dict[str, QColor] = {
    "fresh": QColor("#34D399"),
    "soft": QColor("#38BDF8"),
    "amber": QColor("#FBBF24"),
    "alert": QColor("#FB923C"),
}

PROBE_BUTTON_W = 62.0
PROBE_BUTTON_H = 20.0
STALL_ACTION_W = 66.0
STALL_ACTION_H = 20.0
NEEDS_ACTION_KEY = "__needs_you_action__"

EXECUTOR_STYLES: dict[str, tuple[QColor, QColor, QColor]] = {
    "deepseek": (QColor(16, 185, 129, 36), QColor(16, 185, 129, 74), QColor("#6EE7B7")),
    "codex": (QColor(139, 92, 246, 44), QColor(139, 92, 246, 88), QColor("#C4B5FD")),
    "gemini": (QColor(59, 130, 246, 44), QColor(59, 130, 246, 88), QColor("#93C5FD")),
    "claude": (QColor(249, 115, 22, 42), QColor(249, 115, 22, 82), QColor("#FDBA74")),
    "review": (QColor(14, 165, 233, 42), QColor(56, 189, 248, 98), QColor("#7DD3FC")),
    "waiting": (QColor(100, 116, 139, 46), QColor(148, 163, 184, 50), QColor("#CBD5E1")),
    "other": (QColor(148, 163, 184, 34), QColor(148, 163, 184, 48), QColor("#CBD5E1")),
}


ANIM_INTERVAL_MS = 80  # ~12.5 FPS: smooth light-flow without burning CPU
CLOCK_INTERVAL_MS = 500


def _weight_int(weight: Any) -> int:
    return int(getattr(weight, "value", weight))


@lru_cache(maxsize=128)
def _ui_font_cached(pixel_size: int, weight: int) -> QFont:
    font = QFont("Microsoft YaHei UI")
    font.setFamilies(UI_FONT_FAMILIES)
    font.setPixelSize(max(1, pixel_size))
    font.setWeight(QFont.Weight(weight))
    return font


@lru_cache(maxsize=64)
def _mono_font_cached(pixel_size: int, weight: int) -> QFont:
    font = QFont("Consolas")
    font.setFamilies(MONO_FONT_FAMILIES)
    font.setPixelSize(max(1, pixel_size))
    font.setWeight(QFont.Weight(weight))
    return font


def ui_font(size: float, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    return _ui_font_cached(max(1, int(round(size))), _weight_int(weight))


def mono_font(size: float, weight: QFont.Weight = QFont.Weight.DemiBold) -> QFont:
    return _mono_font_cached(max(1, int(round(size))), _weight_int(weight))


def rounded_path(rect: QRectF, radius: float) -> QPainterPath:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    return path


def _color_with_alpha(color: QColor, alpha: int) -> QColor:
    result = QColor(color)
    result.setAlpha(max(0, min(255, int(alpha))))
    return result


# ---------------------------------------------------------------------------
# Custom painted panel
# ---------------------------------------------------------------------------


class FloatingPanel(QWidget):
    """The visible 368px dark-glass panel; owns painting and interactions."""

    refresh_clicked = Signal()
    pin_clicked = Signal()
    hide_clicked = Signal()
    probe_clicked = Signal(object)
    open_orca_requested = Signal(object)
    collapsed_toggled = Signal(bool)
    size_changed = Signal(int, int)

    def __init__(
        self,
        snapshot: Optional[Snapshot] = None,
        *,
        pinned: bool = True,
        preview_time: Optional[float] = None,
        max_height: Optional[float] = None,
        collapsed: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._snapshot = snapshot or Snapshot()
        self._pinned = bool(pinned)
        self._preview_time = preview_time
        self._max_height = float(max_height) if max_height is not None else float(MAX_HEIGHT)
        self._now = float(preview_time if preview_time is not None else time.time())
        self._phase = 0.34  # deterministic and visually pleasing in static renders
        self._scroll = 0.0
        self._scroll_target = 0.0
        self._hover_button: Optional[str] = None
        self._pressed_button: Optional[str] = None
        self._hover_probe_id: Optional[str] = None
        self._pressed_probe_id: Optional[str] = None
        self._probe_button_rects: list[tuple[QRectF, TaskItem]] = []
        self._probe_inflight_ids: set[str] = set()
        self._stall_action_rects: list[tuple[QRectF, TaskItem]] = []
        self._hover_stall_action_id: Optional[str] = None
        self._pressed_stall_action_id: Optional[str] = None
        self._warning_card_ids: set[str] = set()
        self._hover_action_id: Optional[str] = None
        self._pressed_action_id: Optional[str] = None
        self._needs_pill_text = ""
        self._needs_pill_elided = ""
        self._compact_summary_text = ""
        self._render_signature: Any = snapshot_signature(self._snapshot)
        self._last_clock_second: Optional[int] = None
        self._manual_collapsed = bool(collapsed)
        self._idle_expanded = False
        self._needs_action_rect = QRectF()
        self._needs_menu: Optional[QMenu] = None
        self._dragging = False
        self._drag_offset = QPoint()
        self._drag_moved = False
        self._needs_pill_rect = QRectF()
        self._title_tooltip_rects: list[tuple[QRectF, TaskItem]] = []
        self._extra_tooltip_rects: list[tuple[QRectF, str]] = []
        self._size_badge_rects: list[tuple[QRectF, TaskItem]] = []
        self._progress_badge_rects: list[tuple[QRectF, TaskItem]] = []
        self._heartbeat_rects: list[tuple[QRectF, TaskItem]] = []
        self._content_height = 0.0
        self._max_scroll = 0.0
        self._button_tooltips = {
            "refresh": "立即刷新（只读）",
            "pin": "取消置顶" if self._pinned else "窗口置顶",
            "collapse": "收起成迷你条",
            "hide": "隐藏到托盘",
        }

        self._clock_timer = QTimer(self)
        self._clock_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._clock_timer.setInterval(CLOCK_INTERVAL_MS)
        self._clock_timer.timeout.connect(self._on_clock_tick)

        self._anim_timer = QTimer(self)
        self._anim_timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._anim_timer.setInterval(ANIM_INTERVAL_MS)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._last_anim = time.perf_counter()

        self._scroll_anim = QVariantAnimation(self)
        self._scroll_anim.setDuration(170)
        self._scroll_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scroll_anim.valueChanged.connect(self._on_scroll_anim)

        self.refresh_button_rect = QRectF(264, 11, 28, 28)
        self.pin_button_rect = QRectF(296, 11, 28, 28)
        self.collapse_button_rect = QRectF(328, 11, 28, 28)
        self.hide_button_rect = QRectF(328, 11, 28, 28)

        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFont(ui_font(12))
        self._sync_compact_state()
        self.refresh_layout(force=True)

    # -- state & layout -----------------------------------------------------

    @property
    def snapshot(self) -> Snapshot:
        return self._snapshot

    @property
    def pinned(self) -> bool:
        return self._pinned

    @property
    def scroll_offset(self) -> float:
        return self._scroll

    @property
    def max_scroll(self) -> float:
        return self._max_scroll

    def _is_idle_state(self) -> bool:
        """No visible running/completed cards and no pending needs-you ask."""

        return not self._display_tasks() and self._snapshot.needs_you_count == 0

    def _sync_compact_state(self) -> None:
        if not self._is_idle_state():
            self._idle_expanded = False
        self._button_tooltips["collapse"] = (
            "展开悬浮窗" if self.is_compact else "收起成迷你条"
        )

    @property
    def is_compact(self) -> bool:
        return self._manual_collapsed or (
            self._is_idle_state() and not self._idle_expanded
        )

    @property
    def collapsed(self) -> bool:
        return self.is_compact

    def set_collapsed(self, collapsed: bool, *, emit: bool = True) -> None:
        collapsed = bool(collapsed)
        before = self.is_compact
        if collapsed:
            self._manual_collapsed = True
            self._idle_expanded = False
        else:
            self._manual_collapsed = False
            if self._is_idle_state():
                self._idle_expanded = True
        self._sync_compact_state()
        self.refresh_layout()
        self.update()
        self._sync_timers()
        after = self.is_compact
        if emit and after != before:
            self.collapsed_toggled.emit(after)

    def toggle_collapsed(self) -> None:
        self.set_collapsed(not self.is_compact)

    def set_snapshot(self, snapshot: Snapshot) -> bool:
        signature = snapshot_signature(snapshot)
        if self._render_signature is not None and signature == self._render_signature:
            previous_refreshed = self._snapshot.refreshed_at
            # Refresh timestamp only matters when the expanded footer draws it.
            self._snapshot = snapshot
            self._sync_compact_state()
            time_visible = (not self.is_compact) and snapshot.needs_you_count == 0
            if snapshot.refreshed_at != previous_refreshed and time_visible:
                if self._preview_time is None:
                    self._now = time.time()
                self.update()
                return True
            return False
        self._snapshot = snapshot
        if self._preview_time is None:
            self._now = time.time()
        self._render_signature = signature
        self._hover_probe_id = None
        self._pressed_probe_id = None
        self._hover_stall_action_id = None
        self._pressed_stall_action_id = None
        self._hover_action_id = None
        self._pressed_action_id = None
        self._sync_compact_state()
        self.refresh_layout()
        self.update()
        self._sync_timers()
        return True

    def set_pinned(self, pinned: bool) -> None:
        self._pinned = bool(pinned)
        self._button_tooltips["pin"] = "取消置顶" if self._pinned else "窗口置顶"
        self.update()

    def _button_rects(self) -> dict[str, QRectF]:
        if self.is_compact:
            return {"collapse": self.collapse_button_rect}
        return {
            "refresh": self.refresh_button_rect,
            "pin": self.pin_button_rect,
            "collapse": self.collapse_button_rect,
            "hide": self.hide_button_rect,
        }

    def _display_tasks(self) -> list[TaskItem]:
        """Cards shown in the main list: running/completed only, never waiting."""

        return [
            task for task in self._snapshot.tasks if task.status != TaskStatus.WAITING
        ]

    def _content_needed_height(self) -> float:
        tasks = self._display_tasks()
        if not tasks:
            return float(EMPTY_BODY_H)
        count = len(tasks)
        return CONTENT_TOP + count * CARD_H + (count - 1) * CARD_GAP + CONTENT_BOTTOM

    def preferred_height(self) -> int:
        if self.is_compact:
            return COMPACT_H
        content = self._content_needed_height()
        viewport = min(content, self._max_height - HEADER_H - FOOTER_H)
        return int(round(HEADER_H + viewport + FOOTER_H))

    def refresh_layout(self, *, force: bool = False) -> None:
        if self.is_compact:
            content_h = 0.0
            new_height = COMPACT_H
            viewport_h = 0.0
            self._scroll = 0.0
            self._scroll_target = 0.0
        else:
            content_h = self._content_needed_height()
            new_height = self.preferred_height()
            viewport_h = max(0.0, new_height - HEADER_H - FOOTER_H)
        self._content_height = content_h
        self._max_scroll = max(0.0, content_h - viewport_h)
        if self._scroll > self._max_scroll:
            self._scroll = self._max_scroll
        if self._scroll_target > self._max_scroll:
            self._scroll_target = self._max_scroll
        changed = self.width() != PANEL_WIDTH or self.height() != new_height
        if changed or force:
            self.setFixedSize(PANEL_WIDTH, new_height)
            self.size_changed.emit(PANEL_WIDTH, new_height)
            self.update()

    def _eta_display(self, task: TaskItem) -> EtaDisplay:
        """Live per-second ETA display derived from the last snapshot."""

        return evaluate_task_eta(
            task,
            self._now,
            snapshot_time=self._snapshot.refreshed_at or 0.0,
        )

    def _heartbeat_view(self, task: TaskItem) -> tuple[str, QColor, float]:
        """Live heartbeat (text, color, age_sec); empty when task has none."""

        if task.status == TaskStatus.COMPLETED:
            return "", SLATE, 0.0
        kind = task.heartbeat_kind or "quiet"
        age: Optional[float] = None
        if task.last_heartbeat_at is not None and task.last_heartbeat_at > 0:
            age = max(0.0, float(self._now) - float(task.last_heartbeat_at))
            text = format_heartbeat_text(kind, age)
        elif task.heartbeat_text:
            text = task.heartbeat_text
            if task.heartbeat_age_sec is not None:
                age = max(0.0, float(task.heartbeat_age_sec))
            else:
                age = 0.0
        else:
            return "", SLATE, 0.0
        level = heartbeat_color_level(age if age is not None else 0.0)
        return text, HEARTBEAT_LEVEL_COLORS.get(level, SLATE), float(age or 0.0)

    def _heartbeat_color(self, age_sec: float) -> QColor:
        level = heartbeat_color_level(age_sec)
        return HEARTBEAT_LEVEL_COLORS.get(level, SLATE)

    @staticmethod
    def _v15_tooltip_lines(task: TaskItem) -> list[str]:
        lines: list[str] = []
        if task.size_tier:
            lines.append(f"体量档位：{task.size_tier}")
        if task.step_done is not None and task.step_total is not None:
            unit = task.step_unit or "步"
            lines.append(f"子项进度：{int(task.step_done)}/{int(task.step_total)} {unit}")
        checklist = task.step_checklist or []
        if checklist:
            done_count = sum(1 for item in checklist if item.get("done"))
            lines.append(f"步骤清单（{done_count}/{len(checklist)}）：")
            for item in checklist[:12]:
                mark = "☑" if item.get("done") else "☐"
                lines.append(f"{mark} {item.get('title', '')}")
            if len(checklist) > 12:
                lines.append(f"…还有 {len(checklist) - 12} 项")
        return lines

    def _has_flow_bars(self) -> bool:
        """True when any visible card needs animation (flow/shimmer/breath)."""

        if self.is_compact:
            return False
        for task in self._display_tasks():
            if task.status == TaskStatus.COMPLETED:
                continue
            if self._heartbeat_view(task)[0]:
                return True
            display = self._eta_display(task)
            if display.mode in (
                "reference",
                "elapsed_only",
                "waiting",
                "indeterminate",
            ):
                return True
            if display.percent is None:
                return True
        return False

    def _needs_clock_tick(self) -> bool:
        if self.is_compact:
            return False
        return any(
            task.status != TaskStatus.COMPLETED for task in self._display_tasks()
        )

    def _display_stage(self, task: TaskItem) -> str:
        """Stage summary for the bottom row; stalled cards keep only the tool detail."""

        stage = (task.stage or "").strip()
        if task.is_stalled and stage.startswith(LEGACY_STALL_PREFIX):
            rest = stage[len(LEGACY_STALL_PREFIX) :].lstrip(" ·")
            if rest.startswith("已静默"):
                pieces = rest.split(" · ", 1)
                rest = pieces[1] if len(pieces) == 2 else ""
            stage = rest or "等待下一步动作…"
        summary = (task.stall_summary or "").strip()
        if task.is_stalled and summary and stage.startswith(summary):
            rest = stage[len(summary) :].lstrip(" ·")
            stage = rest or "等待下一步动作…"
        if not stage:
            if task.status == TaskStatus.WAITING:
                return "等待中…"
            if task.status == TaskStatus.COMPLETED:
                return "已完成"
            return "执行中…"
        return stage

    # -- v1.1 stalled probing UI helpers -----------------------------------

    @staticmethod
    def _visual_eta_mode(task: TaskItem, display: EtaDisplay) -> str:
        if task.is_stalled and task.status != TaskStatus.COMPLETED and task.probe_lost:
            return "lost"
        return display.mode

    @staticmethod
    def _visual_eta_text(task: TaskItem, display: EtaDisplay) -> str:
        if task.is_stalled and task.status != TaskStatus.COMPLETED:
            if task.probe_lost:
                return LOST_TEXT
            if task.stall_summary:
                return task.stall_summary
            if task.probe_count > 0:
                return f"已探活({task.probe_count}/{task.probe_max}) · 等待回应"
        return display.eta_text or ""

    def action_button_state(self, task: TaskItem) -> tuple[bool, bool, str]:
        """Return (visible, enabled, label) for the stall direct-action button."""

        if not (task.is_stalled and task.status != TaskStatus.COMPLETED):
            return False, False, ""
        return True, True, task.stall_action_label or "去查看 →"

    def _hit_action_button(self, pos: QPointF) -> Optional[tuple[QRectF, TaskItem]]:
        for rect, task in self._stall_action_rects:
            if rect.contains(pos):
                return rect, task
        return None

    def probe_button_state(self, task: TaskItem, now: Optional[float] = None) -> tuple[bool, bool, str]:
        """Return (visible, enabled, label) for the stalled card probe button."""

        if not (task.is_stalled and task.status != TaskStatus.COMPLETED):
            return False, False, ""
        if task.probe_lost:
            return False, False, ""
        if task.stall_kind == "retry":
            # API retries will not recover because of a probe mail; point the
            # owner at Orca instead of burning time on a probe.
            return False, False, ""
        current = self._now if now is None else float(now)
        if task.id in self._probe_inflight_ids:
            return True, False, "探活中…"
        next_allowed = task.probe_next_allowed_at
        if task.probe_count > 0 and next_allowed is not None and current < next_allowed:
            remaining = max(1, int(math.ceil((next_allowed - current) / 60.0)))
            return True, False, f"冷却 {remaining}m"
        if task.probe_count >= task.probe_max:
            return True, False, "已达上限"
        return True, True, "探活"

    def set_probe_inflight(self, task_id: str, active: bool) -> None:
        if active:
            self._probe_inflight_ids.add(task_id)
        else:
            self._probe_inflight_ids.discard(task_id)
        self.update()

    def _hit_probe_button(self, pos: QPointF) -> Optional[tuple[QRectF, TaskItem]]:
        for rect, task in self._probe_button_rects:
            if rect.contains(pos):
                return rect, task
        return None

    def _on_needs_you_action(self, global_pos: Any = None) -> None:
        entries = list(self._snapshot.needs_you)
        if not entries:
            return
        if len(entries) == 1:
            self.open_orca_requested.emit(entries[0])
            return
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background-color: #11151E; color: #E2E8F0; border: 1px solid #2B3546;"
            " border-radius: 8px; padding: 5px; font-size: 10pt; }"
            "QMenu::item { padding: 6px 18px 6px 10px; border-radius: 5px; }"
            "QMenu::item:selected { background-color: #1E293B; color: #F8FAFC; }"
        )
        for entry in entries:
            prefix = f"[{entry.bot}] " if entry.bot else ""
            suffix = f" · #{entry.number}" if entry.number is not None else ""
            label = f"{prefix}{entry.title}{suffix}"
            if len(label) > 46:
                label = label[:45].rstrip() + "…"
            action = menu.addAction(label)
            action.triggered.connect(
                lambda _checked=False, target=entry: self.open_orca_requested.emit(target)
            )
        self._needs_menu = menu
        menu.aboutToHide.connect(lambda: setattr(self, "_needs_menu", None))
        if global_pos is None:
            global_pos = self.mapToGlobal(self._needs_action_rect.bottomLeft().toPoint())
        menu.popup(global_pos)

    def _sync_timers(self) -> None:
        window = self.window()
        minimized = bool(getattr(window, "isMinimized", lambda: False)())
        if (
            self._preview_time is not None
            or not self.isVisible()
            or minimized
            or self.is_compact
        ):
            self._clock_timer.stop()
            self._anim_timer.stop()
            return
        if self._needs_clock_tick():
            if not self._clock_timer.isActive():
                self._last_clock_second = int(self._now)
                self._clock_timer.start()
        else:
            self._clock_timer.stop()
        if self._has_flow_bars():
            if not self._anim_timer.isActive():
                self._last_anim = time.perf_counter()
                self._anim_timer.start()
        else:
            self._anim_timer.stop()

    # -- Qt events ----------------------------------------------------------

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._sync_timers()

    def hideEvent(self, event: Any) -> None:
        self._clock_timer.stop()
        self._anim_timer.stop()
        super().hideEvent(event)

    def _on_clock_tick(self) -> None:
        if self._preview_time is not None:
            return
        now = time.time()
        second = int(now)
        self._now = now
        # Only repaint when a visible elapsed second actually changed.
        if second == self._last_clock_second:
            return
        self._last_clock_second = second
        self.update()

    def _on_anim_tick(self) -> None:
        if self._preview_time is not None or not self._has_flow_bars():
            self._anim_timer.stop()
            return
        now = time.perf_counter()
        dt = min(0.12, max(0.0, now - self._last_anim))
        self._last_anim = now
        self._phase = (self._phase + dt * 0.62) % 1.0
        self.update()

    def _on_scroll_anim(self, value: Any) -> None:
        try:
            self._scroll = float(value)
        except (TypeError, ValueError):
            return
        self.update()

    def scroll_by(self, delta: float, *, animate: bool = True) -> None:
        if self._max_scroll <= 0:
            return
        target = max(0.0, min(self._max_scroll, self._scroll_target + delta))
        self._scroll_target = target
        if not animate:
            self._scroll = target
            self.update()
            return
        self._scroll_anim.stop()
        self._scroll_anim.setStartValue(float(self._scroll))
        self._scroll_anim.setEndValue(float(target))
        self._scroll_anim.start()

    def _hit_button(self, pos: QPointF) -> Optional[str]:
        for key, rect in self._button_rects().items():
            if rect.contains(pos):
                return key
        return None

    def mousePressEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            button = self._hit_button(pos)
            if button is not None:
                self._pressed_button = button
                self.update()
                event.accept()
                return
            action_hit = self._hit_action_button(pos)
            if action_hit is not None:
                _rect, task = action_hit
                self._pressed_stall_action_id = task.id
                self.update()
                event.accept()
                return
            probe_hit = self._hit_probe_button(pos)
            if probe_hit is not None:
                _rect, task = probe_hit
                _visible, enabled, _label = self.probe_button_state(task)
                if enabled:
                    self._pressed_probe_id = task.id
                self.update()
                event.accept()
                return
            if (
                self._snapshot.needs_you_count > 0
                and not self._needs_action_rect.isEmpty()
                and self._needs_action_rect.contains(pos)
            ):
                self._pressed_action_id = NEEDS_ACTION_KEY
                self.update()
                event.accept()
                return
            if pos.y() <= HEADER_H:
                window = self.window()
                self._dragging = True
                self._drag_moved = False
                self._drag_offset = event.globalPosition().toPoint() - window.frameGeometry().topLeft()
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:
        if self._dragging:
            window = self.window()
            new_top_left = event.globalPosition().toPoint() - self._drag_offset
            drag_to = getattr(window, "drag_to", None)
            if callable(drag_to):
                drag_to(new_top_left)
            else:
                window.move(new_top_left)
            self._drag_moved = True
            event.accept()
            return
        pos = event.position()
        button = self._hit_button(pos)
        action_hit = self._hit_action_button(pos)
        stall_action_task = action_hit[1] if action_hit is not None else None
        new_stall_action_id = stall_action_task.id if stall_action_task is not None else None
        probe_hit = self._hit_probe_button(pos)
        probe_task = probe_hit[1] if probe_hit is not None else None
        probe_enabled = self.probe_button_state(probe_task)[1] if probe_task is not None else False
        new_probe_id = probe_task.id if probe_task is not None else None
        new_action_id: Optional[str] = None
        if (
            self._snapshot.needs_you_count > 0
            and not self._needs_action_rect.isEmpty()
            and self._needs_action_rect.contains(pos)
        ):
            new_action_id = NEEDS_ACTION_KEY
        changed = False
        if button != self._hover_button:
            self._hover_button = button
            changed = True
        if new_probe_id != self._hover_probe_id:
            self._hover_probe_id = new_probe_id
            changed = True
        if new_stall_action_id != self._hover_stall_action_id:
            self._hover_stall_action_id = new_stall_action_id
            changed = True
        if new_action_id != self._hover_action_id:
            self._hover_action_id = new_action_id
            changed = True
        if changed:
            self.update()
        if (
            button is not None
            or self._needs_pill_rect.contains(pos)
            or new_action_id is not None
            or action_hit is not None
            or (probe_hit is not None and probe_enabled)
        ):
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif probe_hit is not None:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        elif pos.y() <= HEADER_H:
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            if self._dragging:
                self._dragging = False
                window = self.window()
                if hasattr(window, "finish_drag"):
                    window.finish_drag()
                self.setCursor(Qt.CursorShape.ArrowCursor)
                if self.is_compact and not self._drag_moved:
                    # Clicking the mini capsule body expands it too.
                    self.set_collapsed(False)
                event.accept()
                return
            if self._pressed_stall_action_id is not None:
                pressed_id = self._pressed_stall_action_id
                self._pressed_stall_action_id = None
                hit = self._hit_action_button(event.position())
                clicked_task = hit[1] if hit is not None else None
                self.update()
                if clicked_task is not None and clicked_task.id == pressed_id:
                    self.open_orca_requested.emit(clicked_task)
                event.accept()
                return
            if self._pressed_probe_id is not None:
                pressed_id = self._pressed_probe_id
                self._pressed_probe_id = None
                hit = self._hit_probe_button(event.position())
                clicked_task = hit[1] if hit is not None else None
                self.update()
                if (
                    clicked_task is not None
                    and clicked_task.id == pressed_id
                    and self.probe_button_state(clicked_task)[1]
                ):
                    self.probe_clicked.emit(clicked_task)
                event.accept()
                return
            if self._pressed_action_id is not None:
                pressed_action = self._pressed_action_id
                self._pressed_action_id = None
                pos = event.position()
                clicked_needs = (
                    pressed_action == NEEDS_ACTION_KEY
                    and self._snapshot.needs_you_count > 0
                    and not self._needs_action_rect.isEmpty()
                    and self._needs_action_rect.contains(pos)
                )
                self.update()
                if clicked_needs:
                    self._on_needs_you_action(event.globalPosition().toPoint())
                event.accept()
                return
            if self._pressed_button is not None:
                pressed = self._pressed_button
                self._pressed_button = None
                clicked = self._hit_button(event.position())
                self.update()
                if clicked == pressed:
                    if pressed == "refresh":
                        self.refresh_clicked.emit()
                    elif pressed == "pin":
                        self.pin_clicked.emit()
                    elif pressed == "collapse":
                        self.toggle_collapsed()
                    elif pressed == "hide":
                        self.hide_clicked.emit()
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: Any) -> None:
        changed = False
        if self._hover_button is not None:
            self._hover_button = None
            changed = True
        if self._hover_probe_id is not None:
            self._hover_probe_id = None
            changed = True
        if self._hover_stall_action_id is not None:
            self._hover_stall_action_id = None
            changed = True
        if self._hover_action_id is not None:
            self._hover_action_id = None
            changed = True
        if changed:
            self.update()
        if not self._dragging:
            self.unsetCursor()
        super().leaveEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if self._max_scroll <= 0:
            event.ignore()
            return
        delta = event.angleDelta().y()
        if delta == 0:
            delta = event.pixelDelta().y() * 3
        if delta:
            self.scroll_by(-delta / 120.0 * 92.0)
            event.accept()
        else:
            event.ignore()

    def event(self, event: Any) -> bool:
        if event.type() == QEvent.Type.ToolTip:
            help_event = event
            if isinstance(help_event, QHelpEvent):
                pos = QPointF(help_event.pos())
                text = self._tooltip_at(pos)
                if text:
                    QToolTip.showText(help_event.globalPos(), text, self)
                else:
                    QToolTip.hideText()
                return True
        return super().event(event)

    def _tooltip_at(self, pos: QPointF) -> str:
        button = self._hit_button(pos)
        if button is not None:
            return self._button_tooltips.get(button, "")
        action_hit = self._hit_action_button(pos)
        if action_hit is not None:
            task = action_hit[1]
            label = task.stall_action_label or "去查看 →"
            return f"{label.rstrip('→ ').strip()}：打开 Orca 定位并处理该任务"
        probe_hit = self._hit_probe_button(pos)
        if probe_hit is not None:
            task = probe_hit[1]
            _visible, enabled, _label = self.probe_button_state(task)
            if task.probe_hint:
                return task.probe_hint
            return "点击立即探活（先本地 0-Token 复核）" if enabled else "探活暂不可用"
        for rect, text in self._extra_tooltip_rects:
            if rect.contains(pos):
                return text
        for rect, task in self._size_badge_rects:
            if rect.contains(pos):
                return f"体量档位：{task.size_tier}"
        for rect, task in self._progress_badge_rects:
            if rect.contains(pos):
                lines = self._v15_tooltip_lines(task)
                if not lines:
                    return ""
                return "子项进度\n" + "\n".join(lines)
        for rect, task in self._heartbeat_rects:
            if rect.contains(pos):
                text, _color, age = self._heartbeat_view(task)
                lines = [f"活体心跳：{text}（{format_heartbeat_text(task.heartbeat_kind or 'output', age)}）"]
                if task.heartbeat_age_sec is not None and task.last_heartbeat_at is None:
                    lines.append(f"距最近活动：{int(age)}s")
                return "\n".join(lines)
        for rect, task in self._title_tooltip_rects:
            if rect.contains(pos):
                lines = [task.title, f"所属：{task.bot} · 执行器：{task.executor}"]
                round_text = f"第 {max(1, task.round_index)} 轮"
                if task.is_reviewing:
                    round_text += " · 验收核查"
                elif task.is_rework:
                    round_text += " · 返工"
                lines.append(f"当前轮次：{round_text}")
                lines.append(f"本轮耗时：{format_elapsed(task.elapsed_seconds(self._now))}")
                lines.append(f"累计总耗时：{format_elapsed(task.total_elapsed_seconds(self._now))}")
                display = self._eta_display(task)
                eta_text = self._visual_eta_text(task, display)
                if eta_text:
                    lines.append(eta_text)
                if task.workflow_stage_label:
                    stage_line = f"流程环节：{task.workflow_stage_label}"
                    if task.stage_eta_text:
                        stage_line += f" · {task.stage_eta_text}"
                    lines.append(stage_line)
                lines.extend(self._v15_tooltip_lines(task))
                if task.is_stalled and task.stall_note:
                    lines.append(f"原始备注：{task.stall_note}")
                return "\n".join(lines)
        if self._needs_pill_rect.contains(pos):
            return self._snapshot.needs_you_tooltip()
        if (
            not self._needs_action_rect.isEmpty()
            and self._needs_action_rect.contains(pos)
        ):
            return "去拍板：打开 Orca 定位待你拍板事项"
        return ""

    # -- rendering ----------------------------------------------------------

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        self.paint_content(painter, self.width(), self.height())
        painter.end()

    def render_image(self, scale: float = 2.0) -> QImage:
        """Render the panel to an RGBA image at *scale* (used by previews/tests)."""

        w = max(1, int(round(self.width() * scale)))
        h = max(1, int(round(self.height() * scale)))
        image = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.scale(scale, scale)
        self.paint_content(painter, self.width(), self.height())
        painter.end()
        return image

    def paint_content(self, painter: QPainter, width: float, height: float) -> None:
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        self._title_tooltip_rects = []
        self._extra_tooltip_rects = []
        self._size_badge_rects = []
        self._progress_badge_rects = []
        self._heartbeat_rects = []
        self._probe_button_rects = []
        self._stall_action_rects = []
        self._warning_card_ids = set()
        self._needs_pill_rect = QRectF()
        self._needs_action_rect = QRectF()
        self._needs_pill_text = ""
        self._needs_pill_elided = ""
        self._compact_summary_text = ""
        self._paint_background(painter, width, height)
        if self.is_compact:
            self._paint_compact(painter, width, height)
        else:
            self._paint_header(painter, width)
            self._paint_body(painter, width, height)
            self._paint_footer(painter, width, height)
        painter.restore()

    def _paint_background(self, painter: QPainter, width: float, height: float) -> None:
        rect = QRectF(0.0, 0.0, width, height)
        radius = height / 2.0 if self.is_compact else float(PANEL_RADIUS)
        path = rounded_path(rect, radius)
        accent = (
            RETRY_WARN
            if self._snapshot.retry_stalled_count > 0
            else STATE_ACCENTS.get(self._snapshot.tray_state, SLATE)
        )

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(BG)
        painter.drawPath(path)

        painter.save()
        painter.setClipPath(path)
        # Soft top-right glow tinted by the live state.
        glow = QRadialGradient(QPointF(width * 0.84, -18.0), 230.0)
        glow.setColorAt(0.0, _color_with_alpha(accent, 46))
        glow.setColorAt(0.55, _color_with_alpha(accent, 10))
        glow.setColorAt(1.0, _color_with_alpha(accent, 0))
        painter.setBrush(glow)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(rect)

        # Cool secondary depth in the lower-left corner.
        depth = QRadialGradient(QPointF(width * 0.08, height * 0.94), 220.0)
        depth.setColorAt(0.0, QColor(56, 189, 248, 18))
        depth.setColorAt(1.0, QColor(56, 189, 248, 0))
        painter.setBrush(depth)
        painter.drawRect(rect)

        # Fine top sheen (glass edge).
        sheen_h = min(96.0, height * 0.8)
        sheen = QLinearGradient(0.0, 0.0, 0.0, sheen_h)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 20))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(sheen)
        painter.drawRect(QRectF(0.0, 0.0, width, sheen_h))
        painter.restore()

        # Layered 1px glass borders (outer edge + subtle inner highlight).
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(BORDER, 1.0))
        painter.drawPath(
            rounded_path(rect.adjusted(0.5, 0.5, -0.5, -0.5), max(0.0, radius - 0.5))
        )
        painter.setPen(QPen(BORDER_INNER, 1.0))
        painter.drawPath(
            rounded_path(rect.adjusted(1.5, 1.5, -1.5, -1.5), max(0.0, radius - 1.5))
        )

    def _paint_compact(self, painter: QPainter, width: float, height: float) -> None:
        """Ultra-light single-line capsule for idle or manually collapsed mode."""

        snapshot = self._snapshot
        accent = (
            RETRY_WARN
            if snapshot.retry_stalled_count > 0
            else STATE_ACCENTS.get(snapshot.tray_state, SLATE)
        )
        cy = height / 2.0
        breath = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)
        center = QPointF(19.0, cy)
        halo = QRadialGradient(center, 10.5)
        halo.setColorAt(0.0, _color_with_alpha(accent, 66 + int(26 * breath)))
        halo.setColorAt(1.0, _color_with_alpha(accent, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(center, 10.5, 10.5)
        painter.setBrush(accent)
        painter.drawEllipse(center, 3.9 + 0.25 * breath, 3.9 + 0.25 * breath)
        painter.setBrush(_color_with_alpha(QColor("#FFFFFF"), 150))
        painter.drawEllipse(QPointF(center.x() - 1.1, center.y() - 1.2), 1.0, 1.0)

        self.refresh_button_rect = QRectF()
        self.pin_button_rect = QRectF()
        self.hide_button_rect = QRectF()
        self.collapse_button_rect = QRectF(
            width - HEADER_RIGHT_PAD - HEADER_BTN_SIZE,
            (height - HEADER_BTN_SIZE) / 2.0,
            HEADER_BTN_SIZE,
            HEADER_BTN_SIZE,
        )

        title = "Orca 实时进度"
        title_font = ui_font(12.5, QFont.Weight.DemiBold)
        title_w = QFontMetricsF(title_font).horizontalAdvance(title)
        painter.setFont(title_font)
        painter.setPen(TEXT_PRIMARY)
        painter.drawText(
            QRectF(34.0, 0.0, title_w + 2.0, height),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            title,
        )

        parts: list[str] = []
        if snapshot.stalled_count:
            active = max(0, snapshot.running_count - snapshot.stalled_count)
            if active:
                parts.append(f"运行 {active} · {snapshot.stalled_count} 项卡住")
            else:
                parts.append(f"{snapshot.stalled_count} 项卡住")
        elif snapshot.running_count:
            parts.append(f"{snapshot.running_count} 运行中")
        elif snapshot.completed_count:
            parts.append(f"完成 {snapshot.completed_count} 项")
        if snapshot.needs_you_count:
            parts.append(f"{snapshot.needs_you_count} 待拍板")
        if not parts:
            parts.append("当前空闲")
        parts.append("0 Token")
        summary = " · ".join(parts)
        self._compact_summary_text = summary
        summary_font = ui_font(10.5, QFont.Weight.Medium)
        summary_fm = QFontMetricsF(summary_font)
        summary_x = 34.0 + title_w + 9.0
        summary_avail = max(20.0, self.collapse_button_rect.left() - 8.0 - summary_x)
        summary_text = summary_fm.elidedText(
            summary, Qt.TextElideMode.ElideRight, summary_avail
        )
        if snapshot.has_lost:
            summary_color = LOST_TEXT_COLOR
        elif snapshot.stalled_count:
            summary_color = (
                RETRY_WARN_TEXT if snapshot.retry_stalled_count else AMBER_TEXT
            )
        elif snapshot.needs_you_count:
            summary_color = AMBER_TEXT
        elif snapshot.running_count:
            summary_color = GREEN_TEXT
        else:
            summary_color = TEXT_MUTED
        painter.setFont(summary_font)
        painter.setPen(summary_color)
        painter.drawText(
            QRectF(summary_x, 0.0, summary_avail, height),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            summary_text,
        )

        collapse_hovered = (
            self._hover_button == "collapse" or self._pressed_button == "collapse"
        )
        if collapse_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 30))
            painter.drawRoundedRect(self.collapse_button_rect, 8.0, 8.0)
        self._draw_collapse_icon(
            painter,
            self.collapse_button_rect,
            QColor("#E2E8F0") if collapse_hovered else QColor("#94A3B8"),
            compact=True,
        )
        self._extra_tooltip_rects.append(
            (
                QRectF(0.0, 0.0, max(1.0, self.collapse_button_rect.left() - 4.0), height),
                f"{snapshot.tooltip()}\n点击展开",
            )
        )

    def _paint_header(self, painter: QPainter, width: float) -> None:
        snapshot = self._snapshot
        accent = (
            RETRY_WARN
            if snapshot.retry_stalled_count > 0
            else STATE_ACCENTS.get(snapshot.tray_state, SLATE)
        )

        # Header icon buttons first, so the pill can use the exact remaining width.
        right = width - HEADER_RIGHT_PAD
        size = HEADER_BTN_SIZE
        top = 11.0
        self.hide_button_rect = QRectF(right - size, top, size, size)
        self.pin_button_rect = QRectF(
            self.hide_button_rect.x() - HEADER_BTN_STEP, top, size, size
        )
        self.refresh_button_rect = QRectF(
            self.pin_button_rect.x() - HEADER_BTN_STEP, top, size, size
        )
        self.collapse_button_rect = QRectF(
            self.refresh_button_rect.x() - HEADER_BTN_STEP, top, size, size
        )

        # Status light with a soft breathing halo.
        breath = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)
        center = QPointF(22.0, HEADER_H / 2.0)
        halo = QRadialGradient(center, 11.0)
        halo.setColorAt(0.0, _color_with_alpha(accent, 66 + int(26 * breath)))
        halo.setColorAt(1.0, _color_with_alpha(accent, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(halo)
        painter.drawEllipse(center, 11.0, 11.0)
        painter.setBrush(accent)
        painter.drawEllipse(center, 4.0 + 0.25 * breath, 4.0 + 0.25 * breath)
        painter.setBrush(_color_with_alpha(QColor("#FFFFFF"), 160))
        painter.drawEllipse(QPointF(center.x() - 1.2, center.y() - 1.3), 1.15, 1.15)

        title_font = ui_font(15.0, QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(TEXT_PRIMARY)
        title = "Orca 实时进度"
        title_w = QFontMetricsF(title_font).horizontalAdvance(title)
        title_rect = QRectF(36.0, 0.0, title_w + 2.0, HEADER_H)
        painter.drawText(
            title_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            title,
        )

        # Running-count capsule, bounded so it never collides with the buttons.
        pill_text = snapshot.header_pill_text
        pill_font = ui_font(11, QFont.Weight.DemiBold)
        pill_fm = QFontMetricsF(pill_font)
        pill_text_w = pill_fm.horizontalAdvance(pill_text)
        pill_x = 36.0 + title_w + 9.0
        pill_max = max(44.0, self.collapse_button_rect.left() - 6.0 - pill_x)
        pill_w = min(106.0, pill_text_w + 18.0, pill_max)
        pill_rect = QRectF(pill_x, (HEADER_H - 22.0) / 2.0, pill_w, 22.0)
        if snapshot.has_lost:
            pill_bg = QColor(239, 68, 68, 36)
            pill_border = QColor(239, 68, 68, 96)
            pill_text_color = LOST_TEXT_COLOR
        elif snapshot.retry_stalled_count > 0:
            pill_bg = QColor(249, 115, 22, 38)
            pill_border = QColor(249, 115, 22, 112)
            pill_text_color = RETRY_WARN_TEXT
        elif snapshot.has_stalled:
            pill_bg = QColor(245, 158, 11, 34)
            pill_border = QColor(245, 158, 11, 88)
            pill_text_color = AMBER_TEXT
        elif snapshot.has_running:
            pill_bg = QColor(16, 185, 129, 32)
            pill_border = QColor(16, 185, 129, 78)
            pill_text_color = GREEN_TEXT
        else:
            pill_bg = QColor(148, 163, 184, 26)
            pill_border = QColor(148, 163, 184, 46)
            pill_text_color = TEXT_SECONDARY
        painter.setPen(QPen(pill_border, 1.0))
        painter.setBrush(pill_bg)
        painter.drawRoundedRect(pill_rect, 11.0, 11.0)
        painter.setFont(pill_font)
        painter.setPen(pill_text_color)
        elided_pill = pill_fm.elidedText(pill_text, Qt.TextElideMode.ElideRight, pill_w - 14.0)
        painter.drawText(
            pill_rect,
            int(Qt.AlignmentFlag.AlignCenter),
            elided_pill,
        )
        self._extra_tooltip_rects.append((pill_rect, f"状态：{pill_text}"))

        for key, rect in self._button_rects().items():
            hovered = self._hover_button == key or self._pressed_button == key
            active_pin = key == "pin" and self._pinned
            if hovered or active_pin:
                if active_pin:
                    bg = QColor(16, 185, 129, 44 if not hovered else 62)
                else:
                    bg = QColor(255, 255, 255, 20 if not hovered else 32)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(bg)
                painter.drawRoundedRect(rect, 8.0, 8.0)
        self._draw_refresh_icon(painter, self.refresh_button_rect, QColor("#CBD5E1"))
        pin_color = GREEN if self._pinned else TEXT_MUTED
        self._draw_pin_icon(painter, self.pin_button_rect, pin_color)
        self._draw_collapse_icon(
            painter, self.collapse_button_rect, QColor("#CBD5E1"), compact=False
        )
        self._draw_minus_icon(painter, self.hide_button_rect, QColor("#CBD5E1"))

    def _draw_refresh_icon(self, painter: QPainter, rect: QRectF, color: QColor) -> None:
        painter.save()
        cx, cy = rect.center().x(), rect.center().y()
        radius = 5.6
        arc_rect = QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0)
        pen = QPen(color, 1.65)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawArc(arc_rect, 55 * 16, 280 * 16)
        # Arrow head at the arc end (330 degrees, tangent pointing up-right).
        end_angle = math.radians(330.0)
        tip = QPointF(cx + radius * math.cos(end_angle), cy - radius * math.sin(end_angle))
        tx, ty = -math.sin(end_angle), -math.cos(end_angle)
        nx, ny = -ty, tx
        head_len = 3.5
        back_x = tip.x() - tx * head_len
        back_y = tip.y() - ty * head_len
        head = QPainterPath()
        head.moveTo(tip)
        head.lineTo(back_x + nx * 2.2, back_y + ny * 2.2)
        head.moveTo(tip)
        head.lineTo(back_x - nx * 2.2, back_y - ny * 2.2)
        painter.setPen(QPen(color, 1.65, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.drawPath(head)
        painter.restore()

    def _draw_pin_icon(self, painter: QPainter, rect: QRectF, color: QColor) -> None:
        painter.save()
        painter.translate(rect.center())
        painter.rotate(32.0)
        pen = QPen(color, 1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        # Pin head.
        head_rect = QRectF(-4.0, -7.2, 8.0, 6.6)
        path = QPainterPath()
        path.addRoundedRect(head_rect, 2.0, 2.0)
        if self._pinned:
            painter.setPen(QPen(color, 1.2))
            painter.setBrush(color)
            painter.drawPath(path)
        else:
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        # Pin needle.
        painter.setPen(pen)
        painter.drawLine(QPointF(0.0, -0.6), QPointF(0.0, 6.8))
        painter.restore()

    def _draw_minus_icon(self, painter: QPainter, rect: QRectF, color: QColor) -> None:
        painter.save()
        pen = QPen(color, 1.65)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        cx, cy = rect.center().x(), rect.center().y()
        painter.drawLine(QPointF(cx - 5.0, cy), QPointF(cx + 5.0, cy))
        painter.restore()

    def _draw_collapse_icon(
        self, painter: QPainter, rect: QRectF, color: QColor, *, compact: bool
    ) -> None:
        painter.save()
        pen = QPen(color, 1.55)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        cx, cy = rect.center().x(), rect.center().y()
        bar_y = cy - 4.3 if compact else cy + 4.3
        painter.setPen(QPen(color, 1.35))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(cx - 5.4, bar_y - 1.5, 10.8, 3.0), 1.5, 1.5)
        painter.setPen(pen)
        path = QPainterPath()
        if compact:
            # Expand: chevron pointing up away from the mini-bar.
            path.moveTo(cx - 4.2, cy + 0.9)
            path.lineTo(cx, cy - 3.5)
            path.lineTo(cx + 4.2, cy + 0.9)
        else:
            # Collapse: chevron pointing down into the mini-bar.
            path.moveTo(cx - 4.2, cy - 0.9)
            path.lineTo(cx, cy + 3.5)
            path.lineTo(cx + 4.2, cy - 0.9)
        painter.drawPath(path)
        painter.restore()

    def _paint_body(self, painter: QPainter, width: float, height: float) -> None:
        body_top = float(HEADER_H)
        viewport_h = height - HEADER_H - FOOTER_H
        tasks = self._display_tasks()
        if not tasks:
            self._paint_empty_state(painter, width, body_top, viewport_h)
            return

        painter.save()
        painter.setClipRect(QRectF(0.0, body_top, width, viewport_h))
        now = self._now
        count = len(tasks)
        viewport_rect = QRectF(0.0, body_top, width, viewport_h)
        for index, task in enumerate(tasks):
            y = body_top + CONTENT_TOP + index * (CARD_H + CARD_GAP) - self._scroll
            rect = QRectF(SIDE_PAD, y, PANEL_WIDTH - SIDE_PAD * 2.0, CARD_H)
            extra_start = len(self._extra_tooltip_rects)
            self._paint_card(painter, rect, task, now)
            # Clipped-away cards must not leave invisible tooltip hit boxes
            # over the header/footer; keep only the visible intersection.
            clipped: list[tuple[QRectF, str]] = []
            for tip_rect, tip_text in self._extra_tooltip_rects[extra_start:]:
                visible = tip_rect.intersected(viewport_rect)
                if not visible.isEmpty():
                    clipped.append((visible, tip_text))
            self._extra_tooltip_rects[extra_start:] = clipped

        # Bottom fade so a partially visible next card looks intentional.
        if self._max_scroll > 0:
            fade = QLinearGradient(0.0, body_top + viewport_h - 14.0, 0.0, body_top + viewport_h)
            fade.setColorAt(0.0, QColor(17, 21, 30, 0))
            fade.setColorAt(1.0, QColor(17, 21, 30, 205))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fade)
            painter.drawRect(QRectF(0.0, body_top + viewport_h - 14.0, width, 14.0))
        painter.restore()

        # Slim scrollbar indicator on the right edge when content overflows.
        if self._max_scroll > 0:
            track_x = width - 6.5
            track_y = body_top + 6.0
            track_h = viewport_h - 12.0
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(255, 255, 255, 16))
            painter.drawRoundedRect(QRectF(track_x, track_y, 2.5, track_h), 1.25, 1.25)
            thumb_h = max(26.0, track_h * (viewport_h / self._content_height))
            ratio = self._scroll / self._max_scroll if self._max_scroll > 0 else 0.0
            thumb_y = track_y + (track_h - thumb_h) * ratio
            painter.setBrush(QColor(255, 255, 255, 76))
            painter.drawRoundedRect(QRectF(track_x, thumb_y, 2.5, thumb_h), 1.25, 1.25)

    def _empty_state_texts(self) -> tuple[str, str, str]:
        """Return (title, subtitle, body-tooltip) for the empty state."""

        if not getattr(self._snapshot, "orca_detected", True):
            return (
                "未检测到本地 Orca",
                "请先安装并启动 Orca 桌面端 · 自动检测中",
                "未检测到本地 Orca\n请先安装并启动 Orca 桌面端 · 自动检测中",
            )
        return (
            "当前无后台运行任务",
            "每 5 秒只读刷新 · 0 Token",
            "当前没有执行中或等待中的任务\n每 5 秒只读刷新 Orca 本地数据库 · 0 AI Token",
        )

    def _paint_empty_state(self, painter: QPainter, width: float, top: float, body_h: float) -> None:
        empty_title, empty_subtitle, empty_tooltip = self._empty_state_texts()
        cx = width / 2.0
        icon_center = QPointF(cx, top + 22.0)
        painter.setPen(QPen(QColor(255, 255, 255, 22), 1.0))
        painter.setBrush(QColor(255, 255, 255, 9))
        painter.drawEllipse(icon_center, 13.0, 13.0)
        # Minimal check mark.
        pen = QPen(QColor("#94A3B8"), 1.8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        check = QPainterPath()
        check.moveTo(cx - 5.0, top + 22.2)
        check.lineTo(cx - 1.4, top + 25.8)
        check.lineTo(cx + 5.2, top + 18.6)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(check)

        title_font = ui_font(13, QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(QColor("#E2E8F0"))
        painter.drawText(
            QRectF(0.0, top + 42.0, width, 19.0),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            empty_title,
        )
        sub_font = ui_font(11)
        painter.setFont(sub_font)
        painter.setPen(TEXT_DIM)
        painter.drawText(
            QRectF(0.0, top + 62.0, width, 16.0),
            int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
            empty_subtitle,
        )
        self._extra_tooltip_rects.append(
            (
                QRectF(0.0, top, width, body_h),
                empty_tooltip,
            )
        )

    def _paint_card(self, painter: QPainter, rect: QRectF, task: TaskItem, now: float) -> None:
        display = self._eta_display(task)
        mode = display.mode
        visual_mode = self._visual_eta_mode(task, display)
        completed = task.status == TaskStatus.COMPLETED
        stalled = mode == "stalled"
        lost = visual_mode == "lost"
        waiting = mode == "waiting"
        retry_stalled = bool(stalled and task.stall_kind == "retry")
        if stalled or lost:
            self._warning_card_ids.add(task.id)

        self._paint_card_background(
            painter,
            rect,
            lost=lost,
            retry_stalled=retry_stalled,
            stalled=stalled,
        )

        inner_x = rect.left() + (16.0 if stalled else 12.0)
        right_x = rect.right() - 12.0
        inner_w = max(40.0, right_x - inner_x)

        self._paint_card_title_row(
            painter,
            rect,
            task,
            now,
            inner_x,
            right_x,
            inner_w,
            waiting=waiting,
            completed=completed,
            stalled=stalled,
            lost=lost,
            retry_stalled=retry_stalled,
        )
        self._paint_card_badge_row(
            painter,
            rect,
            task,
            display,
            mode,
            inner_x,
            right_x,
            waiting=waiting,
            completed=completed,
            stalled=stalled,
            lost=lost,
            retry_stalled=retry_stalled,
        )
        self._paint_card_eta_row(
            painter,
            rect,
            task,
            display,
            now,
            inner_x,
            right_x,
            inner_w,
            visual_mode,
            waiting=waiting,
            completed=completed,
            stalled=stalled,
            lost=lost,
            retry_stalled=retry_stalled,
        )

        # ---- Row 4: progress bar (measured / reference / etc.) ------------
        bar_y = rect.top() + 71.0
        bar_h = 5.0
        bar_rect = QRectF(inner_x, bar_y, inner_w, bar_h)
        self._paint_progress_bar(painter, bar_rect, task, display, visual_mode)

        self._paint_card_workflow_row(
            painter,
            rect,
            task,
            inner_x,
            right_x,
            inner_w,
            waiting=waiting,
            completed=completed,
            stalled=stalled,
            lost=lost,
        )
        self._paint_card_stage_row(
            painter,
            rect,
            task,
            inner_x,
            inner_w,
            waiting=waiting,
            completed=completed,
            stalled=stalled,
            lost=lost,
            retry_stalled=retry_stalled,
        )
        if not completed:
            self._paint_card_step_row(painter, rect, task, now, inner_x, right_x, inner_w)

    def _paint_card_background(
        self,
        painter: QPainter,
        rect: QRectF,
        *,
        lost: bool,
        retry_stalled: bool,
        stalled: bool,
    ) -> None:
        # Card container.
        if lost:
            fill = QColor(239, 68, 68, 16)
            border = QColor(239, 68, 68, 150)
        elif retry_stalled:
            fill = RETRY_WARN_SOFT
            border = QColor(249, 115, 22, 160)
        elif stalled:
            fill = QColor(245, 158, 11, 15)
            border = QColor(245, 158, 11, 130)
        else:
            fill = QColor(255, 255, 255, 10)
            border = QColor(255, 255, 255, 16)
        card_path = rounded_path(rect, CARD_RADIUS)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(fill)
        painter.drawPath(card_path)
        # Subtle top sheen inside the card.
        painter.save()
        painter.setClipPath(card_path)
        sheen = QLinearGradient(0.0, rect.top(), 0.0, rect.top() + 48.0)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 8))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(sheen)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRect(QRectF(rect.left(), rect.top(), rect.width(), 48.0))
        painter.restore()
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(border, 1.0))
        painter.drawPath(rounded_path(rect.adjusted(0.5, 0.5, -0.5, -0.5), CARD_RADIUS - 0.5))

        if stalled:
            # Prominent warm left warning bar: orange-red for API retries,
            # amber for long-silent tasks.
            painter.save()
            painter.setClipPath(card_path)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(RETRY_WARN if retry_stalled else AMBER)
            painter.drawRoundedRect(
                QRectF(rect.left() + 4.5, rect.top() + 9.0, 3.2, max(6.0, rect.height() - 18.0)),
                1.6,
                1.6,
            )
            painter.restore()

    def _paint_card_title_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        now: float,
        inner_x: float,
        right_x: float,
        inner_w: float,
        *,
        waiting: bool,
        completed: bool,
        stalled: bool,
        lost: bool,
        retry_stalled: bool,
    ) -> None:
        # ---- Row 1: title + live current-round timer (+ weak total) -------
        title_y = rect.top() + 6.0
        title_h = 19.0
        round_elapsed = task.elapsed_seconds(now)
        total_elapsed = task.total_elapsed_seconds(now)
        elapsed_text = format_elapsed(round_elapsed)
        timer_font = mono_font(13.0, QFont.Weight.DemiBold)
        timer_fm = QFontMetricsF(timer_font)
        timer_w = max(44.0, timer_fm.horizontalAdvance(elapsed_text) + 2.0)
        timer_rect = QRectF(right_x - timer_w, title_y, timer_w, title_h)

        show_total = bool(
            (task.is_rework or task.is_reviewing) and total_elapsed > round_elapsed + 60
        )
        total_text = ""
        total_w = 0.0
        total_font = ui_font(8.8, QFont.Weight.Medium)
        total_fm = QFontMetricsF(total_font)
        if show_total:
            total_minutes = total_elapsed // 60
            if total_minutes < 60:
                total_text = f"总{int(total_minutes)}m"
            else:
                hours, mins = divmod(int(total_minutes), 60)
                total_text = f"总{hours}h{mins:02d}m"
            total_w = total_fm.horizontalAdvance(total_text) + 2.0
        right_reserved = timer_w + (total_w + 6.0 if show_total else 0.0)
        title_font = ui_font(14.0, QFont.Weight.DemiBold)
        title_fm = QFontMetricsF(title_font)
        title_max_w = max(30.0, inner_w - right_reserved - 10.0)
        title_text = title_fm.elidedText(task.title, Qt.TextElideMode.ElideRight, title_max_w)
        painter.setFont(title_font)
        painter.setPen(TEXT_PRIMARY)
        title_rect = QRectF(inner_x, title_y, title_max_w, title_h)
        painter.drawText(
            title_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            title_text,
        )
        self._title_tooltip_rects.append((title_rect, task))

        if lost:
            timer_color = LOST_TEXT_COLOR
        elif retry_stalled:
            timer_color = RETRY_WARN_TEXT
        elif stalled:
            timer_color = AMBER
        else:
            timer_color = TEXT_MUTED if (waiting or completed) else TEXT_SECONDARY
        painter.setFont(timer_font)
        painter.setPen(timer_color)
        painter.drawText(
            timer_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            elapsed_text,
        )
        if show_total and total_text:
            total_rect = QRectF(
                timer_rect.left() - 6.0 - total_w, title_y + 2.0, total_w, title_h - 2.0
            )
            painter.setFont(total_font)
            painter.setPen(TEXT_DIM)
            painter.drawText(
                total_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                total_text,
            )
            self._extra_tooltip_rects.append(
                (
                    total_rect,
                    f"累计总耗时：{task.total_elapsed_text(now)}（本轮 {task.elapsed_text(now)}）",
                )
            )

    def _paint_card_badge_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        display: EtaDisplay,
        mode: str,
        inner_x: float,
        right_x: float,
        *,
        waiting: bool,
        completed: bool,
        stalled: bool,
        lost: bool,
        retry_stalled: bool,
    ) -> None:
        # ---- Row 2: bot chip + executor badge + status/percent ------------
        row2_y = rect.top() + 28.0
        chip_h = 20.0

        size_tier = task.size_tier if task.size_tier in ("S", "M", "L") else ""
        has_progress = (
            task.step_done is not None
            and task.step_total is not None
            and 2 <= int(task.step_total) <= 500
            and 0 <= int(task.step_done) <= int(task.step_total)
        )
        progress_text = ""
        if has_progress:
            unit = task.step_unit or "步"
            progress_text = f"{int(task.step_done)}/{int(task.step_total)} {unit}"
        has_extras = bool(size_tier or progress_text)
        bot_font = ui_font(10.5, QFont.Weight.Medium)
        bot_fm = QFontMetricsF(bot_font)
        bot_max_text = 76.0 if has_extras else 92.0
        bot_text = bot_fm.elidedText(task.bot or "Bot", Qt.TextElideMode.ElideRight, bot_max_text)
        bot_text_w = bot_fm.horizontalAdvance(bot_text)
        dot_d = 5.0
        bot_chip_w = 8.0 + dot_d + 5.0 + bot_text_w + 8.0
        bot_rect = QRectF(inner_x, row2_y, bot_chip_w, chip_h)
        painter.setPen(QPen(QColor(255, 255, 255, 15), 1.0))
        painter.setBrush(QColor(255, 255, 255, 8))
        painter.drawRoundedRect(bot_rect, 7.0, 7.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#7C8DA6"))
        painter.drawEllipse(
            QPointF(bot_rect.left() + 8.0 + dot_d / 2.0, row2_y + chip_h / 2.0),
            dot_d / 2.0,
            dot_d / 2.0,
        )
        painter.setFont(bot_font)
        painter.setPen(QColor("#B6C2D4"))
        painter.drawText(
            QRectF(bot_rect.left() + 8.0 + dot_d + 5.0, row2_y, bot_text_w + 2.0, chip_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            bot_text,
        )

        cursor_x = bot_rect.right() + (4.0 if has_extras else 6.0)
        if size_tier:
            tier_palette = {
                "S": (QColor(56, 189, 248, 26), QColor(56, 189, 248, 94), QColor("#7DD3FC")),
                "M": (QColor(167, 139, 250, 26), QColor(167, 139, 250, 94), QColor("#C4B5FD")),
                "L": (QColor(245, 158, 11, 28), QColor(245, 158, 11, 98), QColor("#FCD34D")),
            }
            tier_bg, tier_border, tier_color = tier_palette[size_tier]
            tier_w = 17.0
            tier_rect = QRectF(cursor_x, row2_y + 2.0, tier_w, chip_h - 4.0)
            painter.setPen(QPen(tier_border, 1.0))
            painter.setBrush(tier_bg)
            painter.drawRoundedRect(tier_rect, 5.0, 5.0)
            painter.setFont(ui_font(9.0, QFont.Weight.DemiBold))
            painter.setPen(tier_color)
            painter.drawText(tier_rect, int(Qt.AlignmentFlag.AlignCenter), size_tier)
            self._size_badge_rects.append((tier_rect, task))
            cursor_x += tier_w + 4.0
        if progress_text:
            prog_font = ui_font(9.4, QFont.Weight.DemiBold)
            prog_fm = QFontMetricsF(prog_font)
            # Keep enough room for the executor chip and right status column.
            max_prog_w = max(28.0, min(58.0, right_x - 82.0 - cursor_x - 48.0))
            shown_prog = prog_fm.elidedText(
                progress_text, Qt.TextElideMode.ElideRight, max(8.0, max_prog_w - 12.0)
            )
            prog_w = min(max_prog_w, max(26.0, prog_fm.horizontalAdvance(shown_prog) + 12.0))
            prog_rect = QRectF(cursor_x, row2_y + 1.0, prog_w, chip_h - 2.0)
            painter.setPen(QPen(QColor(45, 212, 191, 98), 1.0))
            painter.setBrush(QColor(45, 212, 191, 24))
            painter.drawRoundedRect(prog_rect, 6.5, 6.5)
            painter.setFont(prog_font)
            painter.setPen(QColor("#99F6E4"))
            painter.drawText(prog_rect, int(Qt.AlignmentFlag.AlignCenter), shown_prog)
            self._progress_badge_rects.append((prog_rect, task))
            cursor_x += prog_w + 4.0
        exec_kind = (
            "review"
            if task.is_reviewing
            else (task.executor_kind if task.executor_kind in EXECUTOR_STYLES else "other")
        )
        if waiting and task.executor_kind == "waiting":
            exec_kind = "waiting"
        exec_bg, exec_border, exec_text_color = EXECUTOR_STYLES[exec_kind]
        exec_font = ui_font(10.5, QFont.Weight.DemiBold)
        exec_fm = QFontMetricsF(exec_font)
        exec_label = "验收核查" if task.is_reviewing else (task.executor or "Worker")
        exec_x = cursor_x
        status_reserve = 82.0
        after_bot = max(34.0, right_x - status_reserve - exec_x - 4.0)

        round_badge_text = ""
        round_badge_review = False
        if task.is_rework and not task.is_reviewing:
            rework_no = max(2, int(task.rework_round or task.round_index or 2))
            round_badge_text = f"第 {rework_no} 轮返工中"
        elif task.is_reviewing and task.round_index >= 2:
            round_badge_text = f"第 {task.round_index} 轮"
            round_badge_review = True
        badge_font = ui_font(9.2, QFont.Weight.DemiBold)
        badge_fm = QFontMetricsF(badge_font)
        badge_w = 0.0
        if round_badge_text:
            badge_avail = max(0.0, after_bot - 34.0 - 5.0)
            if badge_avail >= 30.0:
                full_badge_w = badge_fm.horizontalAdvance(round_badge_text) + 12.0
                if full_badge_w <= badge_avail:
                    badge_w = full_badge_w
                else:
                    compact = round_badge_text.replace(" ", "")
                    compact_w = badge_fm.horizontalAdvance(compact) + 12.0
                    if compact_w <= badge_avail:
                        round_badge_text = compact
                        badge_w = compact_w
                    else:
                        round_badge_text = badge_fm.elidedText(
                            compact, Qt.TextElideMode.ElideRight, max(8.0, badge_avail - 12.0)
                        )
                        badge_w = max(24.0, badge_fm.horizontalAdvance(round_badge_text) + 12.0)
                badge_w = min(badge_w, badge_avail)
            else:
                round_badge_text = ""
        badge_gap = 5.0 if round_badge_text else 0.0
        exec_avail = max(34.0, after_bot - (badge_w + badge_gap))
        exec_label_elided = exec_fm.elidedText(
            exec_label, Qt.TextElideMode.ElideRight, max(6.0, min(98.0, exec_avail) - 14.0)
        )
        exec_w = max(34.0, exec_fm.horizontalAdvance(exec_label_elided) + 16.0)
        exec_w = min(exec_w, max(34.0, min(98.0, exec_avail)))
        exec_rect = QRectF(exec_x, row2_y, exec_w, chip_h)
        painter.setPen(QPen(exec_border, 1.0))
        painter.setBrush(exec_bg)
        painter.drawRoundedRect(exec_rect, 7.0, 7.0)
        painter.setFont(exec_font)
        painter.setPen(exec_text_color)
        painter.drawText(
            exec_rect,
            int(Qt.AlignmentFlag.AlignCenter),
            exec_label_elided,
        )

        if round_badge_text and badge_w >= 24.0:
            badge_x = exec_rect.right() + badge_gap
            max_badge_right = right_x - status_reserve
            badge_w = min(badge_w, max(0.0, max_badge_right - badge_x))
            if badge_w >= 24.0:
                badge_rect = QRectF(badge_x, row2_y + 1.0, badge_w, chip_h - 2.0)
                if round_badge_review:
                    badge_bg = QColor(14, 165, 233, 30)
                    badge_border = QColor(56, 189, 248, 86)
                    badge_text_color = QColor("#A5F3FC")
                else:
                    badge_bg = QColor(245, 158, 11, 34)
                    badge_border = QColor(245, 158, 11, 112)
                    badge_text_color = QColor("#FCD34D")
                painter.setPen(QPen(badge_border, 1.0))
                painter.setBrush(badge_bg)
                painter.drawRoundedRect(badge_rect, 6.5, 6.5)
                painter.setFont(badge_font)
                painter.setPen(badge_text_color)
                painter.drawText(
                    badge_rect,
                    int(Qt.AlignmentFlag.AlignCenter),
                    round_badge_text,
                )

        status_rect = QRectF(right_x - 80.0, row2_y, 80.0, chip_h)
        if lost:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(QColor("#F87171"))
            status_text = "疑似失联"
        elif retry_stalled:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(RETRY_WARN_TEXT)
            status_text = task.stall_badge or "重试卡住"
        elif stalled:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(AMBER)
            status_text = task.stall_badge or "疑似卡住"
        elif completed:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(SKY_TEXT)
            status_text = "已完成"
        elif waiting:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(TEXT_SECONDARY)
            status_text = "等待中"
        elif task.is_reviewing:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(SKY_TEXT)
            status_text = "验收核查中"
        elif mode == "measured" and display.percent is not None:
            painter.setFont(ui_font(15.5, QFont.Weight.DemiBold))
            painter.setPen(QColor("#F8FAFC"))
            status_text = f"{int(round(display.percent))}%"
        else:
            painter.setFont(ui_font(11.5, QFont.Weight.DemiBold))
            painter.setPen(GREEN_TEXT)
            status_text = "执行中"
        painter.drawText(
            status_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            status_text,
        )

    def _paint_card_eta_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        display: EtaDisplay,
        now: float,
        inner_x: float,
        right_x: float,
        inner_w: float,
        visual_mode: str,
        *,
        waiting: bool,
        completed: bool,
        stalled: bool,
        lost: bool,
        retry_stalled: bool,
    ) -> None:
        # ---- Row 3: prominent full ETA line + optional 探活 button --------
        eta_y = rect.top() + 51.0
        eta_h = 17.0
        eta_text = self._visual_eta_text(task, display)
        eta_color = ETA_TEXT_COLORS.get(visual_mode, TEXT_MUTED)
        eta_dot = ETA_DOT_COLORS.get(visual_mode, SLATE)
        if retry_stalled:
            eta_color = RETRY_WARN_TEXT
            eta_dot = RETRY_WARN
        elif task.is_reviewing and not (lost or stalled or waiting or completed):
            eta_color = QColor("#7DD3FC")
            eta_dot = QColor("#38BDF8")
        dot_x = inner_x + 3.0
        dot_y = eta_y + eta_h / 2.0
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_color_with_alpha(eta_dot, 66))
        painter.drawEllipse(QPointF(dot_x, dot_y), 4.6, 4.6)
        painter.setBrush(eta_dot)
        painter.drawEllipse(QPointF(dot_x, dot_y), 2.3, 2.3)
        eta_text_x = inner_x + 11.0
        eta_avail = inner_w - 11.0
        action_visible, _action_enabled, action_label = self.action_button_state(task)
        action_rect: Optional[QRectF] = None
        if action_visible:
            action_rect = QRectF(
                right_x - STALL_ACTION_W, eta_y - 1.5, STALL_ACTION_W, STALL_ACTION_H
            )
            eta_avail = max(60.0, (action_rect.left() - 6.0) - eta_text_x)
        button_visible, button_enabled, button_label = self.probe_button_state(task, now)
        btn_rect: Optional[QRectF] = None
        if button_visible:
            if action_rect is not None:
                btn_rect = QRectF(
                    action_rect.left() - 6.0 - PROBE_BUTTON_W,
                    eta_y - 1.5,
                    PROBE_BUTTON_W,
                    PROBE_BUTTON_H,
                )
            else:
                btn_rect = QRectF(
                    right_x - PROBE_BUTTON_W, eta_y - 1.5, PROBE_BUTTON_W, PROBE_BUTTON_H
                )
            eta_avail = max(60.0, (btn_rect.left() - 6.0) - eta_text_x)
        eta_font = ui_font(12.0, QFont.Weight.DemiBold)
        eta_fm = QFontMetricsF(eta_font)
        if eta_text and eta_fm.horizontalAdvance(eta_text) > eta_avail:
            eta_font = ui_font(11.0, QFont.Weight.DemiBold)
            eta_fm = QFontMetricsF(eta_font)
            if eta_fm.horizontalAdvance(eta_text) > eta_avail:
                eta_font = ui_font(10.0, QFont.Weight.Medium)
        painter.setFont(eta_font)
        painter.setPen(eta_color)
        eta_rect = QRectF(eta_text_x, eta_y, eta_avail, eta_h)
        painter.drawText(
            eta_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            eta_text,
        )
        if eta_text:
            tip_text = eta_text
            if task.is_stalled and (task.stall_summary or task.stall_note):
                tip_parts = [task.stall_summary or eta_text]
                if task.stall_note:
                    tip_parts.append(task.stall_note)
                tip_text = "\n".join(tip_parts)
            self._extra_tooltip_rects.append((eta_rect, tip_text))
        if btn_rect is not None:
            hovered = self._hover_probe_id == task.id or self._pressed_probe_id == task.id
            inflight = task.id in self._probe_inflight_ids
            if button_enabled:
                btn_bg = QColor(245, 158, 11, 58 if hovered else 34)
                btn_border = QColor(245, 158, 11, 178 if hovered else 122)
                btn_text_color = QColor("#FEF3C7")
            elif inflight:
                btn_bg = QColor(245, 158, 11, 32)
                btn_border = QColor(245, 158, 11, 96)
                btn_text_color = QColor("#FDE68A")
            else:
                btn_bg = QColor(255, 255, 255, 8)
                btn_border = QColor(255, 255, 255, 22)
                btn_text_color = QColor("#8294AC")
            painter.setPen(QPen(btn_border, 1.0))
            painter.setBrush(btn_bg)
            painter.drawRoundedRect(btn_rect, 6.5, 6.5)
            painter.setFont(ui_font(10.0, QFont.Weight.DemiBold))
            painter.setPen(btn_text_color)
            painter.drawText(btn_rect, int(Qt.AlignmentFlag.AlignCenter), button_label)
            self._probe_button_rects.append((btn_rect, task))
        if action_rect is not None:
            hovered_action = (
                self._hover_stall_action_id == task.id
                or self._pressed_stall_action_id == task.id
            )
            action_bg = QColor(249, 115, 22, 72 if hovered_action else 40)
            action_border = QColor(249, 115, 22, 198 if hovered_action else 134)
            action_text_color = QColor("#FFF7ED") if hovered_action else RETRY_WARN_TEXT
            painter.setPen(QPen(action_border, 1.0))
            painter.setBrush(action_bg)
            painter.drawRoundedRect(action_rect, 6.5, 6.5)
            painter.setFont(ui_font(10.0, QFont.Weight.DemiBold))
            painter.setPen(action_text_color)
            painter.drawText(
                action_rect,
                int(Qt.AlignmentFlag.AlignCenter),
                action_label,
            )
            self._stall_action_rects.append((action_rect, task))

    def _paint_card_workflow_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        inner_x: float,
        right_x: float,
        inner_w: float,
        *,
        waiting: bool,
        completed: bool,
        stalled: bool,
        lost: bool,
    ) -> None:
        """v1.4 compact 4-node workflow chain + current-stage ETA."""

        stage = task.workflow_stage or ""
        if not stage or waiting:
            return
        row_y = rect.top() + 80.0
        row_h = 19.0
        node_h = 18.0
        node_y = row_y + (row_h - node_h) / 2.0
        is_rework = stage == "reworking" or bool(task.is_rework)
        current_idx = max(0, min(3, int(task.workflow_stage_index or 0)))
        eta_text = (task.stage_eta_text or "").strip()
        full_eta_text = eta_text
        eta_font = ui_font(10.0, QFont.Weight.DemiBold)
        eta_fm = QFontMetricsF(eta_font)
        eta_w = eta_fm.horizontalAdvance(eta_text) if eta_text else 0.0
        if eta_w > 118.0:
            eta_font = ui_font(9.2, QFont.Weight.DemiBold)
            eta_fm = QFontMetricsF(eta_font)
            eta_w = eta_fm.horizontalAdvance(eta_text)
        if eta_w > 126.0:
            eta_text = eta_fm.elidedText(eta_text, Qt.TextElideMode.ElideRight, 126.0)
            eta_w = eta_fm.horizontalAdvance(eta_text)
        eta_area_w = min(130.0, eta_w + 4.0) if eta_text else 0.0
        chain_right = right_x - (eta_area_w + (8.0 if eta_text else 0.0))
        chain_w = max(80.0, chain_right - inner_x)

        node_font = ui_font(9.5, QFont.Weight.DemiBold)
        node_fm = QFontMetricsF(node_font)
        sep_font = ui_font(10.0, QFont.Weight.Medium)
        sep_fm = QFontMetricsF(sep_font)
        sep_w = 8.0
        pad_x = 6.0
        widths = []
        for key, short in STAGE_NODES:
            widths.append(max(28.0, node_fm.horizontalAdvance(short) + pad_x * 2.0))
        total = sum(widths) + sep_w * (len(STAGE_NODES) - 1)
        scale = min(1.0, chain_w / max(1.0, total))
        painter.save()
        x = inner_x
        for idx, (key, short) in enumerate(STAGE_NODES):
            width = widths[idx] * scale
            gap = sep_w * scale
            is_current = idx == current_idx
            is_done = idx < current_idx
            node_rect = QRectF(x, node_y, width, node_h)
            if is_current:
                if is_rework:
                    fill = QColor(245, 158, 11, 235)
                    border = QColor(253, 186, 116, 255)
                    text_color = QColor("#1C1204")
                elif key == "reviewing" or task.is_reviewing:
                    fill = QColor(56, 189, 248, 228)
                    border = QColor(125, 211, 252, 255)
                    text_color = QColor("#061826")
                elif key == "verifying":
                    fill = QColor(45, 212, 191, 224)
                    border = QColor(153, 246, 228, 255)
                    text_color = QColor("#04211E")
                elif key == "planning":
                    fill = QColor(167, 139, 250, 220)
                    border = QColor(196, 181, 253, 255)
                    text_color = QColor("#120B24")
                else:
                    fill = QColor(52, 211, 153, 228)
                    border = QColor(167, 243, 208, 255)
                    text_color = QColor("#032017")
                painter.setPen(QPen(border, 1.0))
                painter.setBrush(fill)
                painter.drawRoundedRect(node_rect, node_h / 2.0, node_h / 2.0)
                painter.setFont(node_font)
                painter.setPen(text_color)
                painter.drawText(node_rect, int(Qt.AlignmentFlag.AlignCenter), short)
            elif is_done:
                soft_base = QColor(245, 158, 11, 34) if is_rework else QColor(52, 211, 153, 28)
                soft_border = QColor(245, 158, 11, 110) if is_rework else QColor(52, 211, 153, 96)
                soft_text = QColor("#FCD34D") if is_rework else QColor("#86EFAC")
                painter.setPen(QPen(soft_border, 1.0))
                painter.setBrush(soft_base)
                painter.drawRoundedRect(node_rect, node_h / 2.0, node_h / 2.0)
                painter.setFont(node_font)
                painter.setPen(soft_text)
                painter.drawText(node_rect, int(Qt.AlignmentFlag.AlignCenter), short)
            else:
                painter.setPen(QPen(QColor(255, 255, 255, 18), 1.0))
                painter.setBrush(QColor(255, 255, 255, 8))
                painter.drawRoundedRect(node_rect, node_h / 2.0, node_h / 2.0)
                painter.setFont(node_font)
                painter.setPen(QColor("#64748B"))
                painter.drawText(node_rect, int(Qt.AlignmentFlag.AlignCenter), short)
            x += width
            if idx < len(STAGE_NODES) - 1:
                sep_rect = QRectF(x, row_y, gap, row_h)
                painter.setFont(sep_font)
                painter.setPen(QColor("#7C8DA6") if idx < current_idx else QColor("#475569"))
                painter.drawText(sep_rect, int(Qt.AlignmentFlag.AlignCenter), "›")
                x += gap

        if eta_text:
            color = QColor("#A7F3D0")
            if "已超" in eta_text:
                color = AMBER if not lost else LOST_TEXT_COLOR
            elif "即将收尾" in eta_text:
                color = GREEN_TEXT
            elif is_rework:
                color = AMBER_TEXT
            elif task.is_reviewing:
                color = SKY_TEXT
            painter.setFont(eta_font)
            painter.setPen(color)
            eta_rect = QRectF(right_x - eta_area_w, row_y, eta_area_w, row_h)
            painter.drawText(
                eta_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                eta_text,
            )
        painter.restore()

        stage_label = task.workflow_stage_label or ""
        stage_elapsed_text = format_elapsed(max(0.0, float(task.workflow_stage_elapsed_sec or 0.0)))
        tip_lines = [
            "流程：策划 › 执行 › 自检 › 终审",
            f"当前环节：{stage_label or STAGE_SHORT_LABELS.get(stage, stage)}（已停留 {stage_elapsed_text}）",
        ]
        if full_eta_text:
            tip_lines.append(f"分阶段预估：{full_eta_text}")
        if is_rework:
            tip_lines.append(f"返工轮次：第 {max(2, int(task.rework_round or task.round_index or 2))} 轮返工中")
        tooltip_rect = QRectF(inner_x, row_y, inner_w, row_h)
        self._extra_tooltip_rects.append((tooltip_rect, "\n".join(tip_lines)))

    def _paint_card_stage_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        inner_x: float,
        inner_w: float,
        *,
        waiting: bool,
        completed: bool,
        stalled: bool,
        lost: bool,
        retry_stalled: bool,
    ) -> None:
        # ---- Row 5: live stage / tool summary -----------------------------
        summary_y = rect.top() + 102.0
        summary_h = 15.0
        summary_font = ui_font(11.0, QFont.Weight.Medium if (stalled or lost) else QFont.Weight.Normal)
        summary_fm = QFontMetricsF(summary_font)
        summary_text = self._display_stage(task)
        summary_elided = summary_fm.elidedText(summary_text, Qt.TextElideMode.ElideRight, inner_w)
        painter.setFont(summary_font)
        if lost:
            painter.setPen(QColor("#F0A3A3"))
        elif retry_stalled:
            painter.setPen(RETRY_WARN_TEXT)
        elif stalled:
            painter.setPen(QColor("#F5C451"))
        elif waiting:
            painter.setPen(QColor("#A3B2C7"))
        elif completed:
            painter.setPen(SKY_TEXT)
        else:
            painter.setPen(TEXT_MUTED)
        summary_rect = QRectF(inner_x, summary_y, inner_w, summary_h)
        painter.drawText(
            summary_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            summary_elided,
        )
        if task.is_stalled and task.stall_note:
            self._extra_tooltip_rects.append(
                (
                    summary_rect,
                    f"当前阶段：{summary_text}\n原始备注：{task.stall_note}",
                )
            )
        elif summary_text != summary_elided:
            self._extra_tooltip_rects.append((summary_rect, f"当前阶段：{summary_text}"))

    def _paint_card_step_row(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        now: float,
        inner_x: float,
        right_x: float,
        inner_w: float,
    ) -> None:
        # ---- Row 6: current step / stuck-step line (v1.3) -----------------
        step_y = rect.top() + 118.0
        step_h = 15.0
        step_level = task.step_stuck_level
        step_text = (
            stuck_notice(task, now)
            if step_level == "stuck"
            else effective_step_label(task)
        )
        full_step_text = step_text
        step_elapsed = (
            max(0.0, float(now) - float(task.step_started_at))
            if task.step_started_at and task.step_started_at <= now
            else 0.0
        )
        step_timer_text = format_elapsed(step_elapsed) if task.step_started_at > 0 else ""
        hb_text, hb_color, hb_age = self._heartbeat_view(task)
        hb_font = ui_font(9.6, QFont.Weight.DemiBold)
        hb_fm = QFontMetricsF(hb_font)
        hb_dot_w = 11.0
        hb_text_w = hb_fm.horizontalAdvance(hb_text) if hb_text else 0.0
        hb_total_w = (hb_dot_w + hb_text_w + 1.0) if hb_text else 0.0
        step_font = ui_font(
            11.0,
            QFont.Weight.DemiBold if step_level == "stuck" else QFont.Weight.Medium,
        )
        step_fm = QFontMetricsF(step_font)
        step_timer_font = mono_font(
            10.5,
            QFont.Weight.DemiBold if step_level == "stuck" else QFont.Weight.Normal,
        )
        step_timer_fm = QFontMetricsF(step_timer_font)
        step_timer_w = (
            step_timer_fm.horizontalAdvance(step_timer_text)
            if (step_timer_text and not hb_text)
            else 0.0
        )
        right_reserve = hb_total_w if hb_text else step_timer_w
        step_avail = max(
            30.0, inner_w - right_reserve - (8.0 if right_reserve else 0.0)
        )
        step_elided = step_fm.elidedText(
            full_step_text, Qt.TextElideMode.ElideRight, step_avail
        )
        if step_level == "stuck":
            step_color = AMBER
        elif step_level == "warn":
            step_color = AMBER_TEXT
        else:
            step_color = TEXT_MUTED
        if step_level == "stuck":
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(AMBER)
            painter.drawRoundedRect(
                QRectF(rect.left() + 4.5, step_y + 1.0, 3.0, step_h - 2.0), 1.5, 1.5
            )
            painter.restore()
        painter.setFont(step_font)
        painter.setPen(step_color)
        step_rect = QRectF(inner_x, step_y, step_avail, step_h)
        painter.drawText(
            step_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            step_elided,
        )
        if step_timer_text and not hb_text:
            step_timer_rect = QRectF(right_x - step_timer_w, step_y, step_timer_w, step_h)
            painter.setFont(step_timer_font)
            if step_level == "stuck":
                timer_step_color = AMBER
            elif step_level == "warn":
                timer_step_color = AMBER_TEXT
            else:
                timer_step_color = TEXT_DIM
            painter.setPen(timer_step_color)
            painter.drawText(
                step_timer_rect,
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                step_timer_text,
            )
        if hb_text:
            hb_x = right_x - hb_total_w
            hb_rect = QRectF(hb_x, step_y, hb_total_w, step_h)
            hb_cx = hb_x + 3.5
            hb_cy = step_y + step_h / 2.0
            pulse = 0.5 + 0.5 * math.sin(self._phase * 2.0 * math.pi)
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_color_with_alpha(hb_color, int(34 + 54 * pulse)))
            painter.drawEllipse(QPointF(hb_cx, hb_cy), 3.0 + 1.4 * pulse, 3.0 + 1.4 * pulse)
            painter.setBrush(hb_color)
            painter.drawEllipse(QPointF(hb_cx, hb_cy), 2.0, 2.0)
            painter.restore()
            painter.setFont(hb_font)
            painter.setPen(hb_color)
            painter.drawText(
                QRectF(hb_x + hb_dot_w, step_y, hb_text_w + 2.0, step_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                hb_text,
            )
            self._heartbeat_rects.append((hb_rect, task))
        tip_lines = [f"当前步骤：{effective_step_label(task)}"]
        if task.step_summary:
            tip_lines.append(f"本地步骤：{task.step_label or '执行中…'}")
            tip_lines.append(f"摘要状态：{task.step_summary_state or '-'}")
        if task.step_detail:
            tip_lines.append(f"完整命令：{task.step_detail}")
        if task.step_started_at > 0:
            tip_lines.append(f"步骤开始：{format_elapsed(step_elapsed)} 前")
        source_label = {
            "journal": "journal（本地只读）",
            "opencode": "opencode.db（限频兜底）",
            "progress_note": "dispatch progress_note",
            "terminal_tail": "terminal_tail",
            "none": "本地无步骤来源",
        }.get(task.step_source or "none", task.step_source)
        tip_lines.append(f"来源：{source_label}")
        if step_level == "stuck":
            tip_lines.append(
                f"步骤静默：{format_elapsed(task.step_silent_seconds)}（仅步骤级提示，不触发探活）"
            )
        elif step_level == "warn":
            tip_lines.append(f"步骤偏慢：已 {format_elapsed(task.step_silent_seconds)}")
        if task.step_summary_hint and step_level == "stuck":
            tip_lines.append(f"卡点提示：{task.step_summary_hint}")
        if hb_text:
            tip_lines.append(f"活体心跳：{hb_text}")
        tip_lines.extend(self._v15_tooltip_lines(task))
        self._extra_tooltip_rects.append((step_rect, "\n".join(tip_lines)))

    def _paint_progress_bar(
        self,
        painter: QPainter,
        rect: QRectF,
        task: TaskItem,
        display: EtaDisplay,
        visual_mode: str = "",
    ) -> None:
        mode = display.mode
        lost = visual_mode == "lost"
        percent = display.percent
        radius = rect.height() / 2.0

        painter.save()
        track_path = rounded_path(rect, radius)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 15))
        painter.drawPath(track_path)
        painter.setClipPath(track_path)

        phase = self._phase % 1.0

        # ---- Deterministic fill when a percentage is available -------------
        if percent is not None and mode != "waiting":
            fraction = max(0.0, min(100.0, float(percent))) / 100.0
            if fraction <= 0.0:
                painter.restore()
                return
            fill_w = max(rect.height(), rect.width() * fraction)
            fill_rect = QRectF(rect.left(), rect.top(), fill_w, rect.height())
            gradient = QLinearGradient(rect.left(), 0.0, rect.left() + max(fill_w, 1.0), 0.0)
            knob_color = QColor("#D1FAE5")
            if lost:
                gradient.setColorAt(0.0, QColor("#B91C1C"))
                gradient.setColorAt(0.55, LOST_RED)
                gradient.setColorAt(1.0, QColor("#F87171"))
                knob_color = QColor("#FECACA")
            elif mode == "stalled":
                gradient.setColorAt(0.0, QColor("#D97706"))
                gradient.setColorAt(0.55, AMBER_DEEP)
                gradient.setColorAt(1.0, AMBER)
                knob_color = QColor("#FDE68A")
            elif task.is_reviewing and mode == "indeterminate":
                gradient.setColorAt(0.0, QColor("#0EA5E9"))
                gradient.setColorAt(0.55, QColor("#38BDF8"))
                gradient.setColorAt(1.0, QColor("#22D3EE"))
                knob_color = QColor("#E0F2FE")
            elif mode == "measured":
                gradient.setColorAt(0.0, QColor("#2DD4BF"))
                gradient.setColorAt(0.55, QColor("#34D399"))
                gradient.setColorAt(1.0, QColor("#10B981"))
                knob_color = QColor("#CCFBF1")
            elif mode == "indeterminate":
                gradient.setColorAt(0.0, QColor("#34D399"))
                gradient.setColorAt(0.6, GREEN_DEEP)
                gradient.setColorAt(1.0, QColor("#2DD4BF"))
                knob_color = QColor("#D1FAE5")
            else:
                gradient.setColorAt(0.0, QColor("#0EA5E9"))
                gradient.setColorAt(1.0, QColor("#34D399"))
                knob_color = QColor("#D1FAE5")
            painter.setBrush(gradient)
            painter.drawRoundedRect(fill_rect, radius, radius)

            # Glowing end knob.
            if fraction < 1.0:
                knob_x = min(rect.left() + fill_w, rect.right() - radius)
            else:
                knob_x = rect.right() - radius
            knob_center = QPointF(knob_x, rect.center().y())
            glow_alpha = 150
            glow = QRadialGradient(knob_center, 7.0)
            glow.setColorAt(0.0, _color_with_alpha(knob_color, glow_alpha))
            glow.setColorAt(1.0, _color_with_alpha(knob_color, 0))
            painter.setBrush(glow)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(knob_center, 7.0, 7.0)
            painter.setBrush(knob_color)
            painter.drawEllipse(knob_center, 2.5, 2.5)
            painter.restore()
            return

        # ---- No deterministic percent: flowing light band ------------------
        track_w = rect.width()
        if lost:
            # Slow red breathing sweep for lost tasks.
            pos = ((phase * 0.22 * 2.2) % 1.0) * (track_w * 1.55) - track_w * 0.42
            band_w = track_w * 0.52
            pulse = 0.72 + 0.28 * math.sin(phase * 2.0 * math.pi * 0.9)
            color = LOST_RED
            bright = QColor("#FCA5A5")
            alpha_mid = int(120 + 95 * pulse)
            base_alpha = 22
        elif mode == "stalled":
            # Slow amber breathing sweep.
            pos = ((phase * 0.22 * 2.2) % 1.0) * (track_w * 1.55) - track_w * 0.42
            band_w = track_w * 0.52
            pulse = 0.72 + 0.28 * math.sin(phase * 2.0 * math.pi * 0.9)
            color = QColor("#F59E0B")
            bright = QColor("#FDE68A")
            alpha_mid = int(120 + 95 * pulse)
            base_alpha = 22
        elif mode == "waiting":
            pos = ((phase * 0.30 * 2.0) % 1.0) * (track_w + track_w * 0.4) - track_w * 0.4
            band_w = track_w * 0.40
            color = QColor("#94A3B8")
            bright = QColor("#CBD5E1")
            alpha_mid = 112
            base_alpha = 14
        elif task.status == TaskStatus.COMPLETED:
            gradient = QLinearGradient(rect.left(), 0.0, rect.right(), 0.0)
            gradient.setColorAt(0.0, QColor("#0EA5E9"))
            gradient.setColorAt(1.0, QColor("#34D399"))
            painter.setBrush(gradient)
            painter.drawRect(rect)
            painter.restore()
            return
        elif mode == "measured":
            # Explicit eta_seconds without percent: crisp teal flow bar.
            pos = ((phase * 0.85) % 1.0) * (track_w + track_w * 0.46) - track_w * 0.46
            band_w = track_w * 0.46
            color = QColor("#0D9488")
            bright = QColor("#99F6E4")
            alpha_mid = 228
            base_alpha = 22
        else:
            # Indeterminate / fallback: emerald flowing bar.
            pos = ((phase * 1.0) % 1.0) * (track_w + track_w * 0.46) - track_w * 0.46
            band_w = track_w * 0.46
            color = QColor("#10B981")
            bright = QColor("#6EE7B7")
            alpha_mid = 238
            base_alpha = 24

        # Soft tinted base so the idle part of the track still carries the state colour.
        painter.setBrush(_color_with_alpha(color, base_alpha))
        painter.drawRect(rect)

        band_rect = QRectF(rect.left() + pos, rect.top(), band_w, rect.height())
        gradient = QLinearGradient(band_rect.left(), 0.0, band_rect.right(), 0.0)
        gradient.setColorAt(0.0, _color_with_alpha(color, 0))
        gradient.setColorAt(0.30, _color_with_alpha(color, int(alpha_mid * 0.68)))
        gradient.setColorAt(0.55, _color_with_alpha(bright, alpha_mid))
        gradient.setColorAt(0.78, _color_with_alpha(color, int(alpha_mid * 0.62)))
        gradient.setColorAt(1.0, _color_with_alpha(color, 0))
        painter.setBrush(gradient)
        painter.drawRect(band_rect)
        # Bright thin core for a glassy light-trail feel.
        core_w = band_w * 0.34
        core_left = band_rect.left() + (band_w - core_w) * 0.5
        core_grad = QLinearGradient(core_left, 0.0, core_left + core_w, 0.0)
        core_alpha = 150 if (mode == "stalled" or lost) else 170 if mode != "waiting" else 110
        core_grad.setColorAt(0.0, _color_with_alpha(bright, 0))
        core_grad.setColorAt(0.5, _color_with_alpha(bright, core_alpha))
        core_grad.setColorAt(1.0, _color_with_alpha(bright, 0))
        painter.setBrush(core_grad)
        painter.drawRect(QRectF(core_left, rect.top(), core_w, rect.height()))
        painter.restore()

    def _paint_footer(self, painter: QPainter, width: float, height: float) -> None:
        footer_top = height - FOOTER_H
        painter.setPen(QPen(QColor(255, 255, 255, 14), 1.0))
        painter.drawLine(QPointF(SIDE_PAD, footer_top + 0.5), QPointF(width - SIDE_PAD, footer_top + 0.5))

        entries = list(self._snapshot.needs_you)
        count = len(entries)
        pill_font = ui_font(11.0, QFont.Weight.DemiBold)
        fm = QFontMetricsF(pill_font)
        dot_d = 6.0
        pill_pad = 9.0 + dot_d + 6.0 + 10.0
        pill_h = 24.0
        pill_y = footer_top + (FOOTER_H - pill_h) / 2.0

        # Amber action button anchored at the right edge of the footer.
        action_rect = QRectF()
        action_label = "去拍板 →"
        action_font = ui_font(10.5, QFont.Weight.DemiBold)
        if count > 0:
            action_fm = QFontMetricsF(action_font)
            action_w = max(64.0, min(84.0, action_fm.horizontalAdvance(action_label) + 18.0))
            action_rect = QRectF(width - SIDE_PAD - action_w, pill_y, action_w, pill_h)
            self._needs_action_rect = action_rect

        content_right = action_rect.left() - 6.0 if count > 0 else width - SIDE_PAD
        max_pill_w = max(40.0, content_right - SIDE_PAD)

        suffix_text = ""
        suffix_w = 0.0
        if count == 1:
            entry = entries[0]
            raw_text = (
                f"[{entry.bot}] {entry.title}" if entry.bot else str(entry.title)
            )
            suffix_text = f" #{entry.number}" if entry.number is not None else ""
            suffix_w = fm.horizontalAdvance(suffix_text) if suffix_text else 0.0
            text_avail = max(20.0, max_pill_w - pill_pad - suffix_w)
            elided_text = fm.elidedText(raw_text, Qt.TextElideMode.ElideRight, text_avail)
            text_w = fm.horizontalAdvance(elided_text)
            pill_w = min(max_pill_w, pill_pad + text_w + suffix_w)
        elif count > 1:
            raw_text = f"待你拍板：{count} 项"
            text_avail = max(20.0, max_pill_w - pill_pad)
            elided_text = fm.elidedText(raw_text, Qt.TextElideMode.ElideRight, text_avail)
            text_w = fm.horizontalAdvance(elided_text)
            pill_w = min(max_pill_w, pill_pad + text_w)
        else:
            raw_text = "待你拍板：0 项"
            text_w = fm.horizontalAdvance(raw_text)
            elided_text = raw_text
            pill_w = pill_pad + text_w

        self._needs_pill_text = raw_text
        self._needs_pill_elided = elided_text
        pill_rect = QRectF(SIDE_PAD, pill_y, pill_w, pill_h)
        self._needs_pill_rect = pill_rect

        if count > 0:
            bg = QColor(245, 158, 11, 42 if count == 1 else 32)
            border = QColor(245, 158, 11, 126 if count == 1 else 92)
            text_color = QColor("#FEF3C7") if count == 1 else AMBER_TEXT
            dot_color = AMBER
        else:
            bg = QColor(255, 255, 255, 8)
            border = QColor(255, 255, 255, 14)
            text_color = TEXT_DIM
            dot_color = QColor("#475569")
        painter.setPen(QPen(border, 1.0))
        painter.setBrush(bg)
        painter.drawRoundedRect(pill_rect, 12.0, 12.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_color)
        painter.drawEllipse(
            QPointF(pill_rect.left() + 9.0 + dot_d / 2.0, pill_y + pill_h / 2.0),
            dot_d / 2.0,
            dot_d / 2.0,
        )
        pill_text_left = pill_rect.left() + 9.0 + dot_d + 6.0
        painter.setFont(pill_font)
        painter.setPen(text_color)
        painter.drawText(
            QRectF(pill_text_left, pill_y, max(2.0, text_w + 2.0), pill_h),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            elided_text,
        )
        if suffix_text and suffix_w > 0.0:
            painter.setPen(QColor("#FDE68A") if count == 1 else text_color)
            painter.drawText(
                QRectF(pill_text_left + text_w + 2.0, pill_y, suffix_w + 2.0, pill_h),
                int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                suffix_text,
            )

        if count > 0 and not action_rect.isEmpty():
            hovered = (
                self._hover_action_id == NEEDS_ACTION_KEY
                or self._pressed_action_id == NEEDS_ACTION_KEY
            )
            painter.setPen(QPen(QColor(245, 158, 11, 226 if hovered else 142), 1.0))
            painter.setBrush(QColor(245, 158, 11, 88 if hovered else 42))
            painter.drawRoundedRect(action_rect, 12.0, 12.0)
            painter.setFont(action_font)
            painter.setPen(QColor("#FEF3C7"))
            painter.drawText(
                action_rect, int(Qt.AlignmentFlag.AlignCenter), action_label
            )

        # Last refresh time on the right when no needs-you action occupies it.
        if count == 0:
            refreshed = self._snapshot.refreshed_at
            time_text = (
                time.strftime("%H:%M:%S", time.localtime(refreshed))
                if refreshed > 0
                else "--:--:--"
            )
            right_candidates = [
                (ui_font(10.5), f"{time_text} · 0 Token"),
                (ui_font(10.5), time_text),
                (ui_font(9.5), time_text),
            ]
            right_limit = max(0.0, width - SIDE_PAD - (pill_rect.right() + 8.0))
            right_font = right_candidates[0][0]
            right_text = right_candidates[0][1]
            right_rect = QRectF()
            for candidate_font, candidate_text in right_candidates:
                candidate_w = QFontMetricsF(candidate_font).horizontalAdvance(candidate_text) + 4.0
                if candidate_w <= right_limit:
                    right_font = candidate_font
                    right_text = candidate_text
                    right_rect = QRectF(
                        width - SIDE_PAD - candidate_w, footer_top, candidate_w, FOOTER_H
                    )
                    break
            if not right_rect.isEmpty():
                painter.setFont(right_font)
                painter.setPen(TEXT_DIM)
                painter.drawText(
                    right_rect,
                    int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                    right_text,
                )
                self._extra_tooltip_rects.append(
                    (right_rect, "上次刷新时间 · 每 5 秒只读刷新 · 0 AI Token")
                )


# ---------------------------------------------------------------------------
# Top-level window (shadow margin + dragging + persistence)
# ---------------------------------------------------------------------------


class FloatingProgressWindow(QWidget):
    """Frameless tool window hosting :class:`FloatingPanel`."""

    refresh_requested = Signal()
    pin_toggled = Signal(bool)
    hidden_requested = Signal()
    probe_requested = Signal(object)
    open_orca_requested = Signal(object)
    collapsed_toggled = Signal(bool)

    def __init__(
        self,
        snapshot: Optional[Snapshot] = None,
        *,
        pinned: Optional[bool] = None,
        settings: Optional[QSettings] = None,
        persist: bool = True,
        preview_time: Optional[float] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        if settings is not None:
            self._settings: Optional[QSettings] = settings
        elif persist:
            state_dir = local_state_dir()
            try:
                state_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            self._settings = QSettings(str(state_dir / "window.ini"), QSettings.Format.IniFormat)
        else:
            self._settings = None

        if pinned is None:
            if self._settings is not None:
                pinned = self._settings.value("pinned", True, type=bool)
            else:
                pinned = True
        self._pinned = bool(pinned)

        self.setWindowTitle("Orca 实时进度")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._apply_window_flags()

        self._panel = FloatingPanel(
            snapshot, pinned=self._pinned, preview_time=preview_time, parent=self
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN, SHADOW_MARGIN)
        layout.setSpacing(0)
        layout.addWidget(self._panel)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(36.0)
        shadow.setOffset(0.0, 8.0)
        shadow.setColor(QColor(0, 0, 0, 170))
        self._panel.setGraphicsEffect(shadow)

        self._panel.refresh_clicked.connect(self.refresh_requested)
        self._panel.pin_clicked.connect(self._on_panel_pin_clicked)
        self._panel.hide_clicked.connect(self._on_panel_hide_clicked)
        self._panel.probe_clicked.connect(self.probe_requested)
        self._panel.open_orca_requested.connect(self.open_orca_requested)
        self._panel.collapsed_toggled.connect(self.collapsed_toggled)
        self._panel.size_changed.connect(self._on_panel_size_changed)

        self._geometry_ready = False
        self._apply_panel_size(self._panel.width(), self._panel.height())
        self._place_initially()

    # -- window flags & pinning --------------------------------------------

    def _apply_window_flags(self) -> None:
        flags = Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
        if self._pinned:
            flags |= Qt.WindowType.WindowStaysOnTopHint
        self.setWindowFlags(flags)

    @property
    def pinned(self) -> bool:
        return self._pinned

    @property
    def collapsed(self) -> bool:
        return self._panel.is_compact

    def set_collapsed(self, collapsed: bool, *, emit: bool = True) -> None:
        self._panel.set_collapsed(collapsed, emit=emit)

    def toggle_collapsed(self) -> None:
        self._panel.toggle_collapsed()

    @property
    def panel(self) -> FloatingPanel:
        return self._panel

    @property
    def snapshot(self) -> Snapshot:
        return self._panel.snapshot

    def set_snapshot(self, snapshot: Snapshot) -> None:
        self._panel.set_snapshot(snapshot)

    def set_probe_inflight(self, task_id: str, active: bool) -> None:
        self._panel.set_probe_inflight(task_id, active)

    def set_pinned(self, pinned: bool, *, emit: bool = True) -> None:
        pinned = bool(pinned)
        if pinned == self._pinned:
            return
        self._pinned = pinned
        self._panel.set_pinned(pinned)
        if self._settings is not None:
            self._settings.setValue("pinned", pinned)
            self._settings.sync()
        was_visible = self.isVisible()
        pos = self.pos()
        self._apply_window_flags()
        if was_visible:
            # Changing WindowStaysOnTopHint on Windows recreates the native
            # window, so re-show it and restore the clamped position.
            self.show()
            self.move(self._clamped_pos(pos))
            self.raise_()
        if emit:
            self.pin_toggled.emit(pinned)

    def _on_panel_pin_clicked(self) -> None:
        self.set_pinned(not self._pinned)

    def _on_panel_hide_clicked(self) -> None:
        self.hide()
        self.hidden_requested.emit()

    # -- sizing & placement -------------------------------------------------

    def _apply_panel_size(self, panel_w: int, panel_h: int) -> None:
        old_bottom: Optional[int] = None
        if self._geometry_ready:
            old_bottom = self.y() + self.height()
        self.setFixedSize(panel_w + SHADOW_MARGIN * 2, panel_h + SHADOW_MARGIN * 2)
        if old_bottom is not None and self.isVisible():
            self.move(self.x(), old_bottom - self.height() + 1)
            self.move(self._clamped_pos(self.pos()))

    def _on_panel_size_changed(self, panel_w: int, panel_h: int) -> None:
        self._apply_panel_size(panel_w, panel_h)

    def _screen_for_point(self, point: QPoint) -> Any:
        screen = QGuiApplication.screenAt(point)
        if screen is None:
            screen = QGuiApplication.primaryScreen()
        return screen

    def _clamped_pos(self, pos: QPoint) -> QPoint:
        # Judge the screen by the visual panel center rather than raw window
        # coordinates (the transparent shadow margin should not flip screens).
        visual_center = QPoint(pos.x() + self.width() // 2, pos.y() + self.height() // 2)
        screen = self._screen_for_point(visual_center)
        if screen is None:
            return pos
        avail = screen.availableGeometry()
        max_x = avail.right() - self.width() + 1
        max_y = avail.bottom() - self.height() + 1
        x = min(max(pos.x(), avail.left()), max_x) if max_x >= avail.left() else avail.left()
        y = min(max(pos.y(), avail.top()), max_y) if max_y >= avail.top() else avail.top()
        return QPoint(x, y)

    def snap_position(self, pos: QPoint, *, threshold: int = SNAP_EDGE_THRESHOLD) -> QPoint:
        """Clamp inside the current screen and gently snap near any of its four edges."""

        clamped = self._clamped_pos(pos)
        screen = self._screen_for_point(
            QPoint(clamped.x() + self.width() // 2, clamped.y() + self.height() // 2)
        )
        if screen is None:
            return clamped
        avail = screen.availableGeometry()
        x, y = clamped.x(), clamped.y()
        right_x = avail.right() - self.width() + 1
        bottom_y = avail.bottom() - self.height() + 1
        if abs(x - avail.left()) <= threshold:
            x = avail.left()
        elif abs(x - right_x) <= threshold:
            x = right_x
        if abs(y - avail.top()) <= threshold:
            y = avail.top()
        elif abs(y - bottom_y) <= threshold:
            y = bottom_y
        return QPoint(x, y)

    def drag_to(self, pos: QPoint) -> None:
        """Move during a drag with clamping plus soft edge snapping."""

        self.move(self.snap_position(pos))

    def _clamp_to_screen(self) -> None:
        clamped = self._clamped_pos(self.pos())
        if clamped != self.pos():
            self.move(clamped)

    def _default_pos(self) -> QPoint:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return QPoint(0, 0)
        avail = screen.availableGeometry()
        panel_h = self._panel.height()
        visual_w = self._panel.width()
        x = avail.left() + avail.width() - visual_w - 16 - SHADOW_MARGIN
        y = avail.top() + avail.height() - panel_h - 16 - SHADOW_MARGIN
        return self._clamped_pos(QPoint(x, y))

    def _read_saved_pos(self) -> Optional[QPoint]:
        if self._settings is None:
            return None
        try:
            has = self._settings.value("has_position", False, type=bool)
            if not has:
                return None
            x = int(self._settings.value("x"))
            y = int(self._settings.value("y"))
            return QPoint(x, y)
        except (TypeError, ValueError):
            return None

    def _place_initially(self) -> None:
        saved = self._read_saved_pos()
        pos = self.snap_position(saved) if saved is not None else self._default_pos()
        self.move(pos)
        self._geometry_ready = True

    def _save_position(self) -> None:
        if self._settings is None:
            return
        self._settings.setValue("has_position", True)
        self._settings.setValue("x", int(self.x()))
        self._settings.setValue("y", int(self.y()))
        self._settings.sync()

    def finish_drag(self) -> None:
        """Called by the panel when header dragging ends."""

        self.move(self.snap_position(self.pos()))
        self._save_position()

    def show_window(self) -> None:
        self._clamp_to_screen()
        self.show()
        self.raise_()

    def wake_window(self) -> None:
        """Re-show and bring the window to the foreground (double-launch wake)."""

        self._clamp_to_screen()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        if os.name == "nt":
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.SetWindowPos.argtypes = [
                    wintypes.HWND,
                    wintypes.HWND,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_int,
                    wintypes.UINT,
                ]
                user32.SetWindowPos.restype = wintypes.BOOL
                user32.SetForegroundWindow.argtypes = [wintypes.HWND]
                user32.SetForegroundWindow.restype = wintypes.BOOL
                hwnd = int(self.winId())
                hwnd_topmost = ctypes.c_void_p(-1)
                hwnd_notopmost = ctypes.c_void_p(-2)
                flags = 0x0001 | 0x0002 | 0x0040  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
                if self._pinned:
                    user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
                else:
                    user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, flags)
                    user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, flags)
                user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    def toggle_visibility(self) -> None:
        if self.isVisible():
            self.hide()
        else:
            self.show_window()

    def showEvent(self, event: Any) -> None:
        if self._geometry_ready:
            clamped = self._clamped_pos(self.pos())
            if clamped != self.pos():
                self.move(clamped)
        super().showEvent(event)
        self._panel._sync_timers()

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._panel._sync_timers()

    def closeEvent(self, event: Any) -> None:
        # Closing via Alt+F4 hides to tray instead of terminating the monitor.
        event.ignore()
        self.hide()
        self.hidden_requested.emit()

    def keyPressEvent(self, event: Any) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            self.hidden_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)
