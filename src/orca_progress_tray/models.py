"""Data models shared by the collector, tray controller and floating window.

Everything in this module is pure Python (no Qt imports) so it can be unit
tested cheaply and reused by the preview renderer.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any, Iterable, Optional


class TaskStatus(str, Enum):
    """Lifecycle state of a single progress card."""

    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"


class TrayState(str, Enum):
    """Visual state of the tray badge and header light."""

    IDLE = "idle"
    RUNNING = "running"
    STALLED = "stalled"
    LOST = "lost"


def format_elapsed(seconds: float) -> str:
    """Format an elapsed duration for the monospace timer on each card.

    Under one hour we use ``MM:SS`` (``04:28``); from one hour on we switch to
    a compact ``1h 12m`` form so the timer never collides with the title.
    """

    total = max(0, int(seconds))
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes:02d}:{secs:02d}"
    hours, rem = divmod(total, 3600)
    minutes = rem // 60
    return f"{hours}h {minutes:02d}m"


@dataclass
class TaskItem:
    """One merged task card, backed by an Orca item, worker or progress file."""

    id: str
    title: str
    bot: str = "Worker"
    status: TaskStatus = TaskStatus.RUNNING
    executor: str = "Worker"
    executor_kind: str = "other"
    percent: Optional[float] = None
    stage: str = ""
    started_at: float = 0.0
    updated_at: float = 0.0
    last_activity_at: float = 0.0
    is_stalled: bool = False
    stalled_seconds: float = 0.0
    dispatch_id: Optional[str] = None
    item_uid: Optional[str] = None
    item_number: Optional[int] = None
    bot_id: str = ""
    wait_note: str = ""
    source: str = "orca"
    worker_active: bool = False
    # --- v1.2 single-round timing / rework / short review state ---
    round_index: int = 1
    round_started_at: float = 0.0
    total_started_at: float = 0.0
    is_rework: bool = False
    is_reviewing: bool = False
    # --- v1.1 two-layer ETA fields (all optional / backward compatible) ---
    progress_percent: Optional[float] = None
    progress_mode: str = "indeterminate"
    # --- v1.3 honest progress (no time-interpolated percent / fake 95%) ---
    percent_high_water: float = 0.0
    ref_low_seconds: Optional[float] = None
    ref_mid_seconds: Optional[float] = None
    ref_high_seconds: Optional[float] = None
    ref_sample_count: int = 0
    ref_source: str = ""
    category_locked: bool = False
    # --- v1.3 current step / stuck step (decoupled from is_stalled) ---
    step_kind: str = ""
    step_state: str = ""
    step_label: str = ""
    step_detail: str = ""
    step_tool: str = ""
    step_started_at: float = 0.0
    step_observed_at: float = 0.0
    step_source: str = ""
    step_stale: bool = False
    step_silent_seconds: float = 0.0
    step_stuck_level: str = ""
    # --- v1.3 optional on-demand summary fallback (default off) ---
    step_summary: str = ""
    step_summary_hint: str = ""
    step_summary_state: str = ""
    step_summary_at: float = 0.0
    # --- v1.4 deterministic workflow stage + per-stage ETA (all optional) ---
    workflow_stage: str = ""
    workflow_stage_label: str = ""
    workflow_stage_index: int = 0
    rework_round: int = 0
    workflow_stage_elapsed_sec: float = 0.0
    stage_eta_sec: Optional[float] = None
    stage_eta_text: str = ""
    # --- v1.5 pace-driven ETA, size tier, checklist & live heartbeat ---
    step_done: Optional[int] = None
    step_total: Optional[int] = None
    step_unit: str = ""
    step_checklist: list[dict[str, object]] = field(default_factory=list)
    size_tier: str = ""
    eta_workload_type: str = ""
    stage_eta_min_sec: Optional[float] = None
    stage_eta_max_sec: Optional[float] = None
    stage_eta_source: str = ""
    last_heartbeat_at: Optional[float] = None
    heartbeat_age_sec: Optional[float] = None
    heartbeat_kind: str = ""
    heartbeat_text: str = ""
    workspace_dir: str = ""
    eta_seconds: Optional[float] = None
    overrun_seconds: Optional[float] = None
    eta_text: str = ""
    task_category: str = "general"
    estimated_total_seconds: Optional[float] = None
    # Raw optional eta_seconds supplied by progress/*.json (layer 1 input).
    progress_eta_seconds: Optional[float] = None
    # --- v1.1 stalled-probing fields ---
    orca_session_id: str = ""
    item_chat_id: str = ""
    creator_orca_session_id: str = ""
    probe_dispatch_id: Optional[str] = None
    probe_count: int = 0
    probe_max: int = 2
    probe_last_at: Optional[float] = None
    probe_next_allowed_at: Optional[float] = None
    probe_lost: bool = False
    probe_waiting: bool = False
    probe_enabled: bool = False
    probe_hint: str = ""
    # --- v1.3 API retry / silent-progress stall awareness ---
    stall_kind: str = ""  # "" | "retry" | "silent"
    stall_reason_kind: str = ""  # network | rate_limit | timeout | retry | silent
    stall_reason_code: str = ""  # ECONNRESET | ENOTFOUND | ETIMEDOUT | usage limit | 429 ...
    stall_badge: str = ""  # 重试卡住 / 疑似卡住
    stall_summary: str = ""  # Chinese one-line human explanation
    stall_note: str = ""  # full raw provider status note for tooltip
    stall_retry_count: int = 0
    stall_since: float = 0.0
    last_progress_at: float = 0.0

    def __post_init__(self) -> None:
        if self.percent is not None:
            self.percent = max(0.0, min(100.0, float(self.percent)))
        if self.progress_percent is not None:
            self.progress_percent = max(0.0, min(100.0, float(self.progress_percent)))
        valid_modes = (
            "measured",
            "reference",
            "elapsed_only",
            "overrun_soft",
            "stalled",
            "waiting",
            "indeterminate",
            # legacy read-only values kept for backward compatibility
            "estimated",
            "overrun",
        )
        if self.progress_mode not in valid_modes:
            self.progress_mode = "indeterminate"
        try:
            high_water = float(self.percent_high_water or 0.0)
        except (TypeError, ValueError):
            high_water = 0.0
        if not math.isfinite(high_water) or high_water < 0.0:
            high_water = 0.0
        high_water = min(100.0, high_water)
        if self.progress_percent is not None and high_water > 0.0:
            self.progress_percent = max(self.progress_percent, high_water)
        elif self.progress_percent is not None:
            high_water = float(self.progress_percent)
        self.percent_high_water = high_water
        for attr in ("ref_low_seconds", "ref_mid_seconds", "ref_high_seconds"):
            value = getattr(self, attr)
            if value is not None:
                try:
                    number = float(value)
                except (TypeError, ValueError):
                    number = 0.0
                setattr(self, attr, max(0.0, number) if math.isfinite(number) else None)
        try:
            self.ref_sample_count = max(0, int(self.ref_sample_count or 0))
        except (TypeError, ValueError):
            self.ref_sample_count = 0
        from .steps import normalize_step_fields

        normalize_step_fields(self)
        if self.eta_seconds is not None:
            try:
                self.eta_seconds = max(0.0, float(self.eta_seconds))
            except (TypeError, ValueError):
                self.eta_seconds = None
        if self.overrun_seconds is not None:
            try:
                self.overrun_seconds = max(0.0, float(self.overrun_seconds))
            except (TypeError, ValueError):
                self.overrun_seconds = None
        if self.estimated_total_seconds is not None:
            try:
                total = float(self.estimated_total_seconds)
                self.estimated_total_seconds = total if total > 0 else None
            except (TypeError, ValueError):
                self.estimated_total_seconds = None
        if self.progress_eta_seconds is not None:
            try:
                eta = float(self.progress_eta_seconds)
                self.progress_eta_seconds = max(0.0, eta) if eta >= 0 else None
            except (TypeError, ValueError):
                self.progress_eta_seconds = None
        try:
            self.probe_count = max(0, int(self.probe_count))
        except (TypeError, ValueError):
            self.probe_count = 0
        try:
            self.probe_max = max(1, int(self.probe_max))
        except (TypeError, ValueError):
            self.probe_max = 2
        try:
            self.round_index = max(1, int(self.round_index))
        except (TypeError, ValueError):
            self.round_index = 1
        try:
            round_started = float(self.round_started_at or 0.0)
        except (TypeError, ValueError):
            round_started = 0.0
        if not math.isfinite(round_started) or round_started <= 0.0:
            round_started = float(self.started_at or 0.0)
        self.round_started_at = round_started
        try:
            total_started = float(self.total_started_at or 0.0)
        except (TypeError, ValueError):
            total_started = 0.0
        if not math.isfinite(total_started) or total_started <= 0.0:
            total_started = float(self.started_at or 0.0)
        self.total_started_at = total_started
        self.is_rework = bool(self.is_rework or self.round_index >= 2)
        from .steps import normalize_v15_fields, normalize_workflow_fields

        normalize_workflow_fields(self)
        normalize_v15_fields(self)
        if not self.last_activity_at:
            self.last_activity_at = max(self.updated_at, self.started_at, self.round_started_at)
        if not self.updated_at:
            self.updated_at = self.last_activity_at

    @property
    def is_running(self) -> bool:
        return self.status == TaskStatus.RUNNING

    @property
    def is_waiting(self) -> bool:
        return self.status == TaskStatus.WAITING

    @property
    def is_completed(self) -> bool:
        return self.status == TaskStatus.COMPLETED

    @property
    def is_retry_stalled(self) -> bool:
        return bool(self.is_stalled and self.stall_kind == "retry")

    @property
    def is_silent_stalled(self) -> bool:
        return bool(self.is_stalled and self.stall_kind == "silent")

    @property
    def stall_alert_reason_kind(self) -> str:
        """Stable reason key used for one-shot tray bubble deduplication."""

        return (self.stall_reason_kind or self.stall_kind or "stalled").strip() or "stalled"

    @property
    def stall_alert_dispatch_id(self) -> str:
        return str(self.dispatch_id or self.id or "")

    @property
    def stall_action_label(self) -> str:
        if not (self.is_stalled and self.status != TaskStatus.COMPLETED):
            return ""
        return "去处理 →" if self.stall_kind == "retry" else "去查看 →"

    @property
    def percent_int(self) -> Optional[int]:
        if self.percent is None:
            return None
        return int(round(self.percent))

    @property
    def progress_percent_int(self) -> Optional[int]:
        if self.progress_percent is None:
            return None
        return int(round(self.progress_percent))

    def elapsed_seconds(self, now: float) -> int:
        """Current round elapsed seconds (resets on rework / review)."""

        start = self.round_started_at or self.started_at
        if start <= 0:
            return 0
        return max(0, int(now - start))

    def elapsed_text(self, now: float) -> str:
        return format_elapsed(self.elapsed_seconds(now))

    def total_elapsed_seconds(self, now: float) -> int:
        """Cumulative elapsed seconds across all rounds of the task/item."""

        start = self.total_started_at or self.started_at
        if start <= 0:
            return 0
        return max(0, int(now - start))

    def total_elapsed_text(self, now: float) -> str:
        return format_elapsed(self.total_elapsed_seconds(now))


@dataclass
class NeedsYouItem:
    """A Bot item waiting for the owner's decision."""

    title: str
    bot: str = "Bot"
    uid: str = ""
    number: Optional[int] = None
    bot_id: str = ""


@dataclass
class Snapshot:
    """One immutable read-only view of Orca's live progress."""

    tasks: list[TaskItem] = field(default_factory=list)
    needs_you: list[NeedsYouItem] = field(default_factory=list)
    # Waiting parent items folded as duplicate shadows of a delegate Bot's
    # visible live task. Kept only for diagnostics; never counted or rendered.
    folded_tasks: list[TaskItem] = field(default_factory=list)
    refreshed_at: float = 0.0
    source: str = "sqlite"
    errors: list[str] = field(default_factory=list)
    read_duration_ms: float = 0.0
    orca_detected: bool = True

    @property
    def needs_you_count(self) -> int:
        return len(self.needs_you)

    @property
    def running_count(self) -> int:
        return sum(1 for task in self.tasks if task.status == TaskStatus.RUNNING)

    @property
    def stalled_count(self) -> int:
        return sum(
            1
            for task in self.tasks
            if task.is_stalled and task.status != TaskStatus.COMPLETED
        )

    @property
    def retry_stalled_count(self) -> int:
        return sum(
            1
            for task in self.tasks
            if task.is_stalled
            and task.stall_kind == "retry"
            and task.status != TaskStatus.COMPLETED
        )

    @property
    def lost_count(self) -> int:
        return sum(
            1
            for task in self.tasks
            if task.probe_lost and task.status != TaskStatus.COMPLETED
        )

    @property
    def waiting_count(self) -> int:
        return sum(1 for task in self.tasks if task.status == TaskStatus.WAITING)

    @property
    def completed_count(self) -> int:
        return sum(1 for task in self.tasks if task.status == TaskStatus.COMPLETED)

    @property
    def has_running(self) -> bool:
        return self.running_count > 0

    @property
    def has_stalled(self) -> bool:
        return self.stalled_count > 0

    @property
    def has_lost(self) -> bool:
        return self.lost_count > 0

    @property
    def stuck_step_count(self) -> int:
        """Tasks whose *step* is silently stuck (never drives is_stalled)."""

        return sum(
            1
            for task in self.tasks
            if task.step_stuck_level == "stuck"
            and task.status == TaskStatus.RUNNING
            and not task.is_stalled
        )

    @property
    def total_count(self) -> int:
        return len(self.tasks)

    @property
    def folded_count(self) -> int:
        return len(self.folded_tasks)

    @property
    def tray_state(self) -> TrayState:
        if self.has_lost:
            return TrayState.LOST
        if self.has_stalled:
            return TrayState.STALLED
        if self.has_running:
            return TrayState.RUNNING
        return TrayState.IDLE

    @property
    def header_pill_text(self) -> str:
        base = self._header_pill_base_text()
        stuck_steps = self.stuck_step_count
        if stuck_steps:
            short = base.replace(" 个运行中", " 运行")
            return f"{short} · 卡在 {stuck_steps} 项"
        return base

    def _header_pill_base_text(self) -> str:
        if self.lost_count:
            if self.running_count:
                return f"{self.running_count} 运行 · {self.lost_count} 失联"
            return f"{self.lost_count} 项疑似失联"
        # Abnormal (stalled / retrying) tasks always take priority over a
        # reassuring "running" count so the header can never hide a hang.
        if self.stalled_count:
            active = max(0, self.running_count - self.stalled_count)
            if active:
                return f"运行 {active} · 卡住 {self.stalled_count}"
            return f"{self.stalled_count} 项卡住"
        if self.running_count:
            return f"{self.running_count} 个运行中"
        if self.completed_count:
            return f"完成 {self.completed_count} 项"
        return "当前空闲"

    def tooltip(self) -> str:
        """Win32-safe tray tooltip including ETA summary (v1.1).

        Examples: ``Orca 进度：2 运行中｜预估 65% 约剩 3 分钟｜6 待拍板``,
        ``Orca 进度：2 运行中（1 可能卡住）｜6 待拍板``,
        ``Orca 进度监控：当前空闲｜6 待拍板``.
        """

        from .eta import build_tray_tooltip

        return build_tray_tooltip(self)

    def needs_you_tooltip(self, limit: int = 8) -> str:
        """Plain-text tooltip for the footer ask pill."""

        if not self.needs_you:
            return "当前没有待拍板事项"
        lines = [f"待你拍板：{self.needs_you_count} 项"]
        for entry in self.needs_you[:limit]:
            prefix = f"[{entry.bot}] " if entry.bot else ""
            suffix = f" · #{entry.number}" if entry.number is not None else ""
            lines.append(f"• {prefix}{entry.title}{suffix}")
        remaining = self.needs_you_count - limit
        if remaining > 0:
            lines.append(f"…还有 {remaining} 项")
        return "\n".join(lines)

    def sort_tasks(self) -> "Snapshot":
        """Sort in place: stalled → running (exact % / active) → waiting → completed."""

        def key(task: TaskItem) -> tuple[int, int, float, float]:
            if task.is_stalled and task.status != TaskStatus.COMPLETED:
                bucket = 0
                sub = 0 if task.probe_lost else 1
            elif task.status == TaskStatus.RUNNING:
                bucket = 1
                sub = 0
            elif task.status == TaskStatus.WAITING:
                bucket = 2
                sub = 0
            else:
                bucket = 3
                sub = 0
            activity = max(task.last_activity_at, task.started_at)
            return (bucket, sub, -activity, -task.started_at)

        self.tasks.sort(key=key)
        return self

    def extend(self, tasks: Iterable[TaskItem]) -> None:
        self.tasks.extend(tasks)
        self.sort_tasks()


_TASK_SIGNATURE_FIELDS = tuple(item.name for item in fields(TaskItem))
_NEEDS_SIGNATURE_FIELDS = tuple(item.name for item in fields(NeedsYouItem))


def snapshot_signature(snapshot: Snapshot) -> tuple[Any, ...]:
    """Hashable content signature; identical snapshots skip repaint/layout work."""

    return (
        snapshot.source,
        bool(snapshot.orca_detected),
        tuple(
            tuple(getattr(task, name) for name in _TASK_SIGNATURE_FIELDS)
            for task in snapshot.tasks
        ),
        tuple(
            tuple(getattr(entry, name) for name in _NEEDS_SIGNATURE_FIELDS)
            for entry in snapshot.needs_you
        ),
    )
