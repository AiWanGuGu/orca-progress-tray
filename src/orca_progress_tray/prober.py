"""Lightweight stalled-task probing with strict anti-token-burn guards (v1.1).

The 5-second polling loop stays 0-Token.  Only when a task is truly stalled
(>= 10 minutes without activity) may the tray send one short Orca probe
message, subject to:

* a 0-Token local read-only SQLite recheck before sending;
* a 15-minute per-task cooldown;
* at most 2 probes per stall cycle;
* automatic red "lost" state 15 minutes after the 2nd unanswered probe;
* immediate reset to green when fresh activity arrives;
* persistent ``settings.json`` / ``probe_state.json`` to survive restarts.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .models import Snapshot, TaskItem, TaskStatus
from .paths import local_state_dir, resolve_orca_cli
from .state_io import (
    atomic_write_json,
    settings_path,
    update_settings,
)
from .winproc import run_hidden

PROBE_TEXT = "状态探活：请一句话确认当前是否存活与进度；若因网络中断请直接续跑"
PROBE_SUBJECT = "状态探活"
LOST_TEXT = "疑似已失联 · 请人工处理"
DEFAULT_COOLDOWN_SECONDS = 900.0  # 15 minutes
DEFAULT_MAX_AUTO_PROBES = 2
DEFAULT_STALL_THRESHOLD = 600.0
DEFAULT_ERROR_BACKOFF_SECONDS = 300.0  # 5 minutes auto retry backoff after CLI failure
PROBE_TIMEOUT_SEC = 12.0
SETTINGS_VERSION = 1
STATE_VERSION = 1


def default_state_dir() -> Path:
    return local_state_dir()


def default_settings_path() -> Path:
    return settings_path()


def default_probe_state_path() -> Path:
    env_path = os.environ.get("ORCA_PROBE_STATE_PATH")
    if env_path:
        return Path(env_path)
    return default_state_dir() / "probe_state.json"


def _minutes_ceil(seconds: float) -> int:
    return max(1, int(math.ceil(max(0.0, float(seconds)) / 60.0)))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    return number


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> bool:
    """Atomic JSON write with a unique temp file (safe across threads)."""

    return atomic_write_json(path, payload)


@dataclass
class ProbeResult:
    status: str
    message: str = ""
    task_id: str = ""
    probe_count: int = 0
    fresh_snapshot: Optional[Snapshot] = None
    command: list[str] = field(default_factory=list)
    sent: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "sent"


class Prober:
    """State machine + two-step probe executor (layer-pure, unit-testable)."""

    def __init__(
        self,
        *,
        collector: Any = None,
        fresh_check: Optional[Callable[[], Snapshot]] = None,
        settings_path: Optional[Path | str] = None,
        state_path: Optional[Path | str] = None,
        now_func: Callable[[], float] = time.time,
        runner: Optional[Callable[..., Any]] = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_auto_probes: int = DEFAULT_MAX_AUTO_PROBES,
        stall_threshold: float = DEFAULT_STALL_THRESHOLD,
        error_backoff_seconds: float = DEFAULT_ERROR_BACKOFF_SECONDS,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.collector = collector
        if fresh_check is not None:
            self._fresh_check: Optional[Callable[[], Snapshot]] = fresh_check
        elif collector is not None:
            self._fresh_check = collector.collect
        else:
            self._fresh_check = None
        self.settings_path = Path(settings_path) if settings_path is not None else default_settings_path()
        self.state_path = Path(state_path) if state_path is not None else default_probe_state_path()
        self.now_func = now_func
        self._runner = runner
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.max_auto_probes = max(0, int(max_auto_probes))
        self.stall_threshold = float(stall_threshold)
        self.error_backoff_seconds = max(0.0, float(error_backoff_seconds))
        self.log = logger or logging.getLogger("orca_progress_tray.prober")
        self._lock = threading.RLock()
        self._inflight: set[str] = set()
        self._tasks: dict[str, dict[str, Any]] = {}
        self._auto_probe = True
        self._load_settings()
        self._load_state()
        self.ensure_files()

    # -- persistence --------------------------------------------------------

    def ensure_files(self) -> None:
        if not self.settings_path.exists():
            self._save_settings()
        if not self.state_path.exists():
            self._save_state()

    def _load_settings(self) -> None:
        self._auto_probe = True
        if not self.settings_path.exists():
            return
        try:
            payload = json.loads(self.settings_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            self.log.warning("settings.json 无法读取，使用默认值（自动探活=开）: %s", exc)
            return
        if isinstance(payload, dict) and isinstance(payload.get("auto_probe"), bool):
            self._auto_probe = bool(payload["auto_probe"])

    def _save_settings(self) -> bool:
        # Merge into the existing object so keys owned by other modules
        # (e.g. ``step_summary_enabled``) and unknown keys are never dropped.
        ok = update_settings(
            {"version": SETTINGS_VERSION, "auto_probe": bool(self._auto_probe)},
            path=self.settings_path,
        )
        if not ok:
            self.log.warning("settings.json 写入失败: %s", self.settings_path)
        return ok

    def _load_state(self) -> None:
        self._tasks = {}
        if not self.state_path.exists():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            self.log.warning("probe_state.json 无法读取，使用空状态: %s", exc)
            return
        if not isinstance(payload, dict):
            return
        raw_tasks = payload.get("tasks")
        if not isinstance(raw_tasks, dict):
            return
        for key, raw in raw_tasks.items():
            if not isinstance(raw, dict):
                continue
            task_id = str(key or "").strip()
            if not task_id:
                continue
            count = raw.get("probe_count", 0)
            try:
                count = max(0, int(count))
            except (TypeError, ValueError):
                count = 0
            last_probe_at = _safe_float(raw.get("last_probe_at"), 0.0)
            last_activity = _safe_float(raw.get("last_probe_activity"), 0.0)
            self._tasks[task_id] = {
                "probe_count": count,
                "last_probe_at": last_probe_at,
                "last_probe_activity": last_activity,
                "lost": bool(raw.get("lost", False)),
                "lost_at": _safe_float(raw.get("lost_at"), 0.0) or None,
                "last_error_at": _safe_float(raw.get("last_error_at"), 0.0),
                "last_error": str(raw.get("last_error") or "")[:240],
            }

    def _save_state(self) -> bool:
        payload = {"version": STATE_VERSION, "tasks": self._tasks}
        ok = _atomic_write_json(self.state_path, payload)
        if not ok:
            self.log.warning("probe_state.json 写入失败: %s", self.state_path)
        return ok

    # -- settings -----------------------------------------------------------

    @property
    def auto_probe(self) -> bool:
        return self._auto_probe

    def set_auto_probe(self, enabled: bool) -> bool:
        with self._lock:
            enabled = bool(enabled)
            if enabled == self._auto_probe:
                return True
            self._auto_probe = enabled
            return self._save_settings()

    def state_for(self, task_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            raw = self._tasks.get(task_id)
            return dict(raw) if raw is not None else None

    # -- routing ------------------------------------------------------------

    @staticmethod
    def build_probe_command(task: TaskItem, orca_cli: Optional[str] = None) -> Optional[list[str]]:
        """External-process-safe routing.

        1. Any session id (worker assignee session first, then item chat id):
           ``orca agent send`` works from a Task-Scheduler pythonw.exe without
           ORCA_TERMINAL_HANDLE.
        2. Only without a session id: fall back to ``orca orchestration send``
           and always pass ``--from orca_session_id:<creator or chat id>``.

        Returns ``None`` when no Orca CLI is available or the task has no
        usable routing target; never raises ``FileNotFoundError``.
        """

        cli = resolve_orca_cli(orca_cli)
        if not cli:
            return None

        session_id = (task.orca_session_id or task.item_chat_id or "").strip()
        if session_id:
            return [
                cli,
                "agent",
                "send",
                "--environment",
                "local",
                f"orca_session_id:{session_id}",
                PROBE_TEXT,
                "--json",
            ]

        sender_id = (task.creator_orca_session_id or task.item_chat_id or "").strip()
        if not sender_id:
            return None
        if task.probe_dispatch_id:
            return [
                cli,
                "orchestration",
                "send",
                "--environment",
                "local",
                "--from",
                f"orca_session_id:{sender_id}",
                "--to",
                f"dispatch:{task.probe_dispatch_id}",
                "--subject",
                PROBE_SUBJECT,
                "--body",
                PROBE_TEXT,
                "--json",
            ]
        if task.bot and task.item_number is not None:
            return [
                cli,
                "orchestration",
                "send",
                "--environment",
                "local",
                "--from",
                f"orca_session_id:{sender_id}",
                "--to",
                f"bot:{task.bot}",
                "--item",
                str(task.item_number),
                "--type",
                "question",
                "--subject",
                PROBE_SUBJECT,
                "--body",
                PROBE_TEXT,
                "--json",
            ]
        return None

    # -- state machine ------------------------------------------------------

    def apply_state(self, snapshot: Snapshot, now: Optional[float] = None) -> Snapshot:
        """Decorate tasks with probe fields, handle reset/lost transitions."""

        current = float(now) if now is not None else float(self.now_func())
        changed = False
        with self._lock:
            for task in snapshot.tasks:
                task.probe_max = self.max_auto_probes
                state = self._tasks.get(task.id)
                if state is not None:
                    last_probe_at = _safe_float(state.get("last_probe_at"), 0.0)
                    state_count = int(state.get("probe_count", 0) or 0)
                    has_sent_probe = state_count > 0 and last_probe_at > 0
                    # Error-only records (count == 0, last_probe_at == 0) must
                    # survive while the task stays stalled so the 5-minute auto
                    # retry backoff is honored; they reset once activity returns.
                    resumed = (not task.is_stalled) or (
                        has_sent_probe and task.last_activity_at > last_probe_at + 0.5
                    )
                    if resumed:
                        del self._tasks[task.id]
                        state = None
                        changed = True
                if not task.is_stalled:
                    task.probe_count = 0
                    task.probe_last_at = None
                    task.probe_next_allowed_at = None
                    task.probe_lost = False
                    task.probe_waiting = False
                    task.probe_enabled = False
                    task.probe_hint = ""
                    continue
                if state is None:
                    task.probe_count = 0
                    task.probe_last_at = None
                    task.probe_next_allowed_at = None
                    task.probe_lost = False
                    task.probe_waiting = False
                    task.probe_enabled = self.max_auto_probes > 0
                    task.probe_hint = (
                        f"立即执行单次探活（先本地 0-Token 复核；{int(self.cooldown_seconds // 60)} 分钟冷却，"
                        f"自动上限 {self.max_auto_probes} 次）"
                    )
                    continue

                count = int(state.get("probe_count", 0))
                last_probe_at = _safe_float(state.get("last_probe_at"), 0.0)
                if count <= 0:
                    error_at = _safe_float(state.get("last_error_at"), 0.0)
                    task.probe_count = 0
                    task.probe_last_at = None
                    task.probe_next_allowed_at = None
                    task.probe_lost = False
                    task.probe_waiting = False
                    task.probe_enabled = self.max_auto_probes > 0
                    if error_at > 0 and current - error_at < self.error_backoff_seconds:
                        remaining = self.error_backoff_seconds - (current - error_at)
                        task.probe_hint = (
                            f"上次探活失败，约 {_minutes_ceil(remaining)} 分钟后自动重试（可手动重试）"
                        )
                    elif state.get("last_error"):
                        task.probe_hint = "上次探活失败；可手动重试（先本地 0-Token 复核）"
                    else:
                        task.probe_hint = (
                            f"立即执行单次探活（先本地 0-Token 复核；{int(self.cooldown_seconds // 60)} 分钟冷却，"
                            f"自动上限 {self.max_auto_probes} 次）"
                        )
                    continue
                lost = bool(state.get("lost", False))
                if (
                    not lost
                    and count >= self.max_auto_probes
                    and current >= last_probe_at + self.cooldown_seconds
                ):
                    state["lost"] = True
                    state["lost_at"] = current
                    lost = True
                    changed = True
                next_allowed = (last_probe_at + self.cooldown_seconds) if count > 0 else None
                task.probe_count = count
                task.probe_last_at = last_probe_at or None
                task.probe_next_allowed_at = next_allowed
                task.probe_lost = lost
                task.probe_waiting = count > 0 and not lost
                if lost:
                    task.eta_text = LOST_TEXT
                    task.probe_enabled = False
                    task.probe_hint = "已疑似失联，不再自动探活，请人工处理"
                else:
                    task.eta_text = f"已探活({count}/{self.max_auto_probes}) · 等待回应"
                    cooldown_left = max(0.0, next_allowed - current) if next_allowed is not None else 0.0
                    if count >= self.max_auto_probes:
                        task.probe_enabled = False
                        if cooldown_left > 0:
                            task.probe_hint = (
                                f"已达探活上限（{self.max_auto_probes}/{self.max_auto_probes}），"
                                f"等待期还剩约 {_minutes_ceil(cooldown_left)} 分钟"
                            )
                        else:
                            task.probe_hint = f"已达探活上限（{self.max_auto_probes}/{self.max_auto_probes}）"
                    elif cooldown_left > 0:
                        task.probe_enabled = False
                        task.probe_hint = f"冷却中，还需约 {_minutes_ceil(cooldown_left)} 分钟可再次探活"
                    else:
                        task.probe_enabled = True
                        task.probe_hint = (
                            f"可执行探活（{count}/{self.max_auto_probes}，先本地 0-Token 复核）"
                        )
            if changed:
                self._save_state()
            snapshot.sort_tasks()
        return snapshot

    def eligibility(self, task: TaskItem, now: Optional[float] = None) -> tuple[bool, str]:
        """Return (allowed, reason) for a manual/auto probe right now."""

        current = float(now) if now is not None else float(self.now_func())
        with self._lock:
            if not task.is_stalled:
                return False, "任务未处于疑似卡顿状态"
            state = self._tasks.get(task.id)
            count = int(state.get("probe_count", 0)) if state else 0
            if state and state.get("lost"):
                return False, "已疑似失联，不再自动探活，请人工处理"
            if count >= self.max_auto_probes:
                return False, f"已达探活上限（{self.max_auto_probes}/{self.max_auto_probes}）"
            if state and count > 0:
                last_probe_at = _safe_float(state.get("last_probe_at"), 0.0)
                elapsed = current - last_probe_at
                if elapsed < self.cooldown_seconds:
                    return False, f"冷却中，还需约 {_minutes_ceil(self.cooldown_seconds - elapsed)} 分钟"
            if task.id in self._inflight:
                return False, "探活进行中，请稍候"
            if resolve_orca_cli() is None:
                return False, "未检测到本地 orca CLI"
            if self.build_probe_command(task) is None:
                return False, "没有可用的探活路由目标"
            return True, ""

    def auto_probe_candidates(self, snapshot: Snapshot, now: Optional[float] = None) -> list[TaskItem]:
        """Tasks eligible for an automatic probe (called after apply_state)."""

        current = float(now) if now is not None else float(self.now_func())
        with self._lock:
            if not self._auto_probe:
                return []
            candidates: list[TaskItem] = []
            for task in snapshot.tasks:
                if not task.is_stalled or task.probe_lost:
                    continue
                if task.id in self._inflight:
                    continue
                state = self._tasks.get(task.id)
                count = int(state.get("probe_count", 0)) if state else 0
                if count >= self.max_auto_probes:
                    continue
                if state:
                    # 5-minute automatic retry backoff after a failed/timeout CLI probe.
                    error_at = _safe_float(state.get("last_error_at"), 0.0)
                    if error_at > 0 and current - error_at < self.error_backoff_seconds:
                        continue
                if state and count > 0:
                    last_probe_at = _safe_float(state.get("last_probe_at"), 0.0)
                    if current - last_probe_at < self.cooldown_seconds:
                        continue
                if self.build_probe_command(task) is None:
                    continue
                candidates.append(task)
            return candidates

    # -- two-step probe -----------------------------------------------------

    def _record_probe_error(self, task: TaskItem, current: float, message: str) -> None:
        """Persist last_error_at so automatic retries wait 5 minutes (no log spam)."""

        with self._lock:
            entry = self._tasks.setdefault(
                task.id,
                {
                    "probe_count": 0,
                    "last_probe_at": 0.0,
                    "last_probe_activity": task.last_activity_at,
                    "lost": False,
                    "lost_at": None,
                    "last_error_at": 0.0,
                    "last_error": "",
                },
            )
            entry["last_error_at"] = current
            entry["last_error"] = str(message or "")[:240]
            self._save_state()

    def probe_task(
        self,
        task: TaskItem,
        *,
        manual: bool = False,
        now: Optional[float] = None,
    ) -> ProbeResult:
        """Step 1 (0-Token local recheck) → Step 2 (minimal hidden Orca CLI send)."""

        current = float(now) if now is not None else float(self.now_func())
        with self._lock:
            if not manual and not self._auto_probe:
                return ProbeResult("disabled", "卡顿自动探活已关闭", task.id)
            if task.id in self._inflight:
                return ProbeResult("inflight", "探活进行中，请稍候", task.id)
            state = self._tasks.get(task.id)
            count = int(state.get("probe_count", 0)) if state else 0
            if state and state.get("lost"):
                return ProbeResult("lost", LOST_TEXT, task.id, count)
            if count >= self.max_auto_probes:
                return ProbeResult(
                    "limit",
                    f"已达探活上限（{self.max_auto_probes}/{self.max_auto_probes}）",
                    task.id,
                    count,
                )
            if state and count > 0:
                last_probe_at = _safe_float(state.get("last_probe_at"), 0.0)
                elapsed = current - last_probe_at
                if elapsed < self.cooldown_seconds:
                    return ProbeResult(
                        "cooldown",
                        f"冷却中，还需约 {_minutes_ceil(self.cooldown_seconds - elapsed)} 分钟",
                        task.id,
                        count,
                    )
            if not manual and state:
                error_at = _safe_float(state.get("last_error_at"), 0.0)
                if error_at > 0 and current - error_at < self.error_backoff_seconds:
                    remaining = self.error_backoff_seconds - (current - error_at)
                    return ProbeResult(
                        "backoff",
                        f"上次探活失败，约 {_minutes_ceil(remaining)} 分钟后自动重试",
                        task.id,
                        count,
                    )
            if resolve_orca_cli() is None:
                return ProbeResult("no_cli", "未检测到本地 orca CLI", task.id, count)
            command = self.build_probe_command(task)
            if command is None:
                return ProbeResult("no_target", "没有可用的探活路由目标", task.id, count)
            self._inflight.add(task.id)

        try:
            # ---- Step 1: 0-Token local read-only recheck ------------------
            fresh_snapshot: Optional[Snapshot] = None
            fresh_task: Optional[TaskItem] = None
            if self._fresh_check is not None:
                try:
                    fresh_snapshot = self._fresh_check()
                except Exception as exc:  # noqa: BLE001 - never crash the tray
                    message = f"本地复核失败: {exc}"
                    self.log.warning("探活本地复核失败，已中止（%d 秒后自动重试）: %s", int(self.error_backoff_seconds), exc)
                    self._record_probe_error(task, current, message)
                    return ProbeResult("error", message, task.id, count)
                fresh_task = next(
                    (item for item in fresh_snapshot.tasks if item.id == task.id), None
                )
                if fresh_task is None or fresh_task.status == TaskStatus.COMPLETED:
                    return ProbeResult(
                        "aborted_completed",
                        "任务已完工，探活中止（0 Token）",
                        task.id,
                        count,
                        fresh_snapshot,
                    )
                if not fresh_task.is_stalled:
                    return ProbeResult(
                        "aborted_refreshed",
                        "任务已恢复活动或不再静默，探活中止（0 Token）",
                        task.id,
                        count,
                        fresh_snapshot,
                    )
                if fresh_task.last_activity_at > task.last_activity_at + 0.5:
                    return ProbeResult(
                        "aborted_refreshed",
                        "任务活跃时间已刷新，探活中止（0 Token）",
                        task.id,
                        count,
                        fresh_snapshot,
                    )

            # ---- Step 2: minimal Orca CLI probe (hidden, timeout 12s) ------
            runner = self._runner or run_hidden
            try:
                completed = runner(command, timeout=PROBE_TIMEOUT_SEC)
            except Exception as exc:  # noqa: BLE001
                is_timeout = isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()
                message = (
                    f"探活发送超时（{int(PROBE_TIMEOUT_SEC)} 秒）"
                    if is_timeout
                    else f"探活发送失败: {exc}"
                )
                self.log.warning(
                    "%s（%d 秒后退避重试）: task=%s", message, int(self.error_backoff_seconds), task.id
                )
                self._record_probe_error(task, current, message)
                return ProbeResult("error", message, task.id, count, fresh_snapshot, command)
            returncode = int(getattr(completed, "returncode", 1))
            if returncode != 0:
                detail = (
                    getattr(completed, "stderr", "") or getattr(completed, "stdout", "") or ""
                ).strip()[:200]
                message = f"探活发送失败（rc={returncode}）"
                self.log.warning(
                    "%s（%d 秒后退避重试）: task=%s %s",
                    message,
                    int(self.error_backoff_seconds),
                    task.id,
                    detail,
                )
                self._record_probe_error(task, current, f"{message} {detail}".strip())
                return ProbeResult(
                    "error",
                    message,
                    task.id,
                    count,
                    fresh_snapshot,
                    command,
                )

            # ---- Record the sent probe (cooldown starts now) ---------------
            activity = (
                fresh_task.last_activity_at
                if fresh_task is not None
                else task.last_activity_at
            )
            with self._lock:
                entry = self._tasks.setdefault(
                    task.id,
                    {
                        "probe_count": 0,
                        "last_probe_at": 0.0,
                        "last_probe_activity": activity,
                        "lost": False,
                        "lost_at": None,
                        "last_error_at": 0.0,
                        "last_error": "",
                    },
                )
                new_count = int(entry.get("probe_count", 0)) + 1
                entry["probe_count"] = new_count
                entry["last_probe_at"] = current
                entry["last_probe_activity"] = activity
                entry["lost"] = False
                entry["lost_at"] = None
                entry["last_error_at"] = 0.0
                entry["last_error"] = ""
                self._save_state()
            self.log.info(
                "已发送状态探活: task=%s (%d/%d, route=%s)",
                task.id,
                new_count,
                self.max_auto_probes,
                command[1] if len(command) > 1 else command[0],
            )
            return ProbeResult(
                "sent",
                f"已探活({new_count}/{self.max_auto_probes}) · 等待回应",
                task.id,
                new_count,
                fresh_snapshot,
                command,
                sent=True,
            )
        finally:
            with self._lock:
                self._inflight.discard(task.id)
