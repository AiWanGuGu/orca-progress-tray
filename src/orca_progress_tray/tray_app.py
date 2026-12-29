"""System tray controller, background polling thread and menu wiring."""

from __future__ import annotations

import json
import logging
import os
import queue
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Optional

from PySide6.QtCore import QObject, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from . import autostart, orca_launcher
from .collector import Collector, source_fingerprint
from .floating_window import FloatingProgressWindow
from .icons import make_tray_icon
from .models import Snapshot, TaskStatus, TrayState
from .paths import local_state_dir
from .prober import ProbeResult, Prober
from .summarizer import (
    SummaryCache,
    SummaryConfig,
    SummaryOutcome,
    SummaryState,
    StepSummarizer,
    apply_cached_summary,
    is_locally_unreadable,
    load_menu_enabled,
    save_menu_enabled,
    task_cache_key,
)

APP_NAME = "Orca 进度监控"
# Adaptive polling: active work polls quickly, idle backs off to save CPU.
POLL_INTERVAL_ACTIVE_SEC = 3.0
POLL_INTERVAL_IDLE_SEC = 9.0
POLL_INTERVAL_SEC = POLL_INTERVAL_ACTIVE_SEC  # legacy alias
# When a snapshot still has running/stalled/completed cards (or a live
# session), unchanged file fingerprints must not freeze timers/probes/reaping:
# force a real collection at least this often.
MAX_SKIP_INTERVAL_SEC = 15.0

TRAY_MENU_QSS = """
QMenu {
    background-color: #11151E;
    color: #E2E8F0;
    border: 1px solid #2B3546;
    border-radius: 10px;
    padding: 6px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 10pt;
}
QMenu::item {
    background-color: transparent;
    padding: 7px 28px 7px 12px;
    margin: 1px 2px;
    border-radius: 6px;
}
QMenu::item:selected {
    background-color: #1E293B;
    color: #F8FAFC;
}
QMenu::item:disabled {
    color: #64748B;
}
QMenu::separator {
    height: 1px;
    background: rgba(255, 255, 255, 26);
    margin: 5px 8px;
}
QMenu::indicator {
    width: 14px;
    height: 14px;
    margin-left: 8px;
    margin-right: 4px;
    border-radius: 7px;
}
QMenu::indicator:unchecked {
    border: 1px solid rgba(255, 255, 255, 70);
    background: transparent;
}
QMenu::indicator:checked {
    border: 1px solid #34D399;
    background: #10B981;
}
"""

TOOLTIP_QSS = """
QToolTip {
    color: #E2E8F0;
    background-color: #0F172A;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 8px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 9pt;
}
"""


def setup_logging(logs_dir: Optional[Path | str] = None) -> Path:
    """Configure rotating UTF-8 file logging under LOCALAPPDATA."""

    directory = Path(logs_dir) if logs_dir is not None else local_state_dir() / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / "tray.log"
    logger = logging.getLogger("orca_progress_tray")
    logger.setLevel(logging.INFO)
    resolved = str(log_path.resolve())
    existing = [
        h
        for h in logger.handlers
        if isinstance(h, RotatingFileHandler) and str(Path(h.baseFilename).resolve()) == resolved
    ]
    if not existing:
        handler = RotatingFileHandler(
            log_path, maxBytes=512 * 1024, backupCount=3, encoding="utf-8"
        )
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
        )
        logger.addHandler(handler)
    return log_path


def _task_state_label(task: Any) -> str:
    if task.status.value == "completed":
        return "已完成"
    if task.probe_lost:
        return "疑似失联"
    if task.is_stalled:
        return str(getattr(task, "stall_badge", "") or "可能卡住")
    if task.status.value == "waiting":
        return "等待中"
    return "执行中"


def format_snapshot_summary(snapshot: Snapshot, refresh_no: int) -> str:
    first = "（首轮）" if refresh_no == 1 else ""
    primary_step = ""
    for task in snapshot.tasks:
        if task.status.value == "running" and getattr(task, "step_label", ""):
            primary_step = f"{task.step_label}({task.step_stuck_level or 'ok'})"
            break
    step_part = f", 步骤卡点={getattr(snapshot, 'stuck_step_count', 0)}"
    if primary_step:
        step_part += f", 当前步骤={primary_step}"
    return (
        f"采集刷新 #{refresh_no}{first}: source={snapshot.source}, "
        f"耗时={snapshot.read_duration_ms:.1f}ms, 任务={snapshot.total_count} "
        f"[运行={snapshot.running_count}, 卡顿={snapshot.stalled_count}, "
        f"等待={snapshot.waiting_count}, 完成={snapshot.completed_count}, "
        f"折叠={snapshot.folded_count}], "
        f"待拍板={snapshot.needs_you_count}, errors={len(snapshot.errors)}"
        f"{step_part}"
    )


def log_snapshot(logger: logging.Logger, snapshot: Snapshot, refresh_no: int) -> None:
    """Log a compact refresh summary; the first refresh also lists every task."""

    if refresh_no != 1:
        return
    logger.info(format_snapshot_summary(snapshot, refresh_no))
    for index, task in enumerate(snapshot.tasks, start=1):
        progress = (
            f"{task.progress_percent_int}%"
            if task.progress_percent is not None
            else (f"{task.percent_int}%" if task.percent is not None else "-")
        )
        logger.info(
            "首轮任务 %d/%d: %s | bot=%s | executor=%s | status=%s | category=%s | mode=%s "
            "| progress=%s | eta=%s | stage=%s | step=%s | step_stuck=%s | step_source=%s",
            index,
            len(snapshot.tasks),
            task.title,
            task.bot,
            task.executor,
            _task_state_label(task),
            task.task_category,
            task.progress_mode,
            progress,
            task.eta_text or "-",
            task.stage,
            task.step_label or "-",
            task.step_stuck_level or "-",
            task.step_source or "-",
        )
    if snapshot.needs_you:
        titles = "；".join(f"[{entry.bot}] {entry.title}" for entry in snapshot.needs_you[:5])
        logger.info("首轮待拍板 %d 项: %s", snapshot.needs_you_count, titles)


class CollectorThread(QThread):
    """Background poller with adaptive interval and mtime-based skip.

    Running work polls at ``active_interval_sec`` (3s default); idle backs off to
    ``idle_interval_sec`` (9s default).  Before each poll the SQLite/WAL file
    fingerprint is checked; unchanged inputs skip collection/parsing entirely.
    """

    snapshot_ready = Signal(object)

    def __init__(
        self,
        collector: Collector,
        interval_sec: Optional[float] = None,
        parent: Optional[QObject] = None,
        *,
        active_interval_sec: float = POLL_INTERVAL_ACTIVE_SEC,
        idle_interval_sec: float = POLL_INTERVAL_IDLE_SEC,
        fingerprint_func: Optional[Callable[[Collector], Any]] = None,
        max_skip_interval_sec: float = MAX_SKIP_INTERVAL_SEC,
    ) -> None:
        super().__init__(parent)
        self.collector = collector
        if interval_sec is not None:
            # Backward-compatible fixed interval override (tests / custom setups).
            self.active_interval_sec = float(interval_sec)
            self.idle_interval_sec = float(interval_sec)
        else:
            self.active_interval_sec = float(active_interval_sec)
            self.idle_interval_sec = float(idle_interval_sec)
        self.interval_sec = self.active_interval_sec
        self.max_skip_interval_sec = max(0.0, float(max_skip_interval_sec))
        self._fingerprint_func = fingerprint_func or source_fingerprint
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._last_fingerprint: Any = None
        self._last_snapshot: Optional[Snapshot] = None
        self._last_collect_at: Optional[float] = None
        self._force_next = True
        self.poll_count = 0
        self.skip_count = 0
        self._logger = logging.getLogger("orca_progress_tray")

    def request_refresh(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    @staticmethod
    def _is_active_snapshot(snapshot: Optional[Snapshot]) -> bool:
        if snapshot is None:
            return True
        if snapshot.running_count > 0 or snapshot.stalled_count > 0:
            return True
        return snapshot.source == "error"

    @staticmethod
    def _needs_periodic_recheck(snapshot: Optional[Snapshot]) -> bool:
        """True unless the snapshot is completely idle with nothing to age out.

        Running/stalled cards need stuck timers + probe transitions, completed
        cards/progress files need grace-period reaping, and live sessions need
        lease-expiry cleanup even while Orca's database stops changing.
        """

        if snapshot is None:
            return True
        if snapshot.source == "error":
            return True
        if (
            snapshot.running_count > 0
            or snapshot.stalled_count > 0
            or snapshot.completed_count > 0
        ):
            return True
        for task in snapshot.tasks:
            if task.is_stalled or task.probe_lost:
                return True
            if task.status in (TaskStatus.RUNNING, TaskStatus.COMPLETED):
                return True
        return False

    def _should_skip(self, fingerprint: Any, now: Optional[float] = None) -> bool:
        if (
            self._force_next
            or fingerprint is None
            or fingerprint != self._last_fingerprint
        ):
            return False
        if not self._needs_periodic_recheck(self._last_snapshot):
            return True
        if self.max_skip_interval_sec <= 0 or self._last_collect_at is None:
            return False
        current = time.monotonic() if now is None else float(now)
        return (current - self._last_collect_at) < self.max_skip_interval_sec

    def run(self) -> None:  # noqa: D401 - QThread entry point
        while not self._stop_event.is_set():
            started = time.perf_counter()
            try:
                fingerprint = self._fingerprint_func(self.collector)
            except Exception:
                fingerprint = None
            if self._should_skip(fingerprint):
                self.skip_count += 1
            else:
                try:
                    snapshot = self.collector.collect()
                except Exception as exc:  # keep polling even if one cycle fails
                    self._logger.exception("采集线程异常: %s", exc)
                    snapshot = Snapshot(
                        refreshed_at=time.time(),
                        source="error",
                        errors=[f"collector exception: {exc}"],
                    )
                if self._stop_event.is_set():
                    break
                self._last_fingerprint = fingerprint
                self._last_snapshot = snapshot
                self._last_collect_at = time.monotonic()
                self._force_next = False
                self.poll_count += 1
                self.snapshot_ready.emit(snapshot)
            if self._stop_event.is_set():
                break
            interval = (
                self.active_interval_sec
                if self._is_active_snapshot(self._last_snapshot)
                else self.idle_interval_sec
            )
            self.interval_sec = interval
            elapsed = time.perf_counter() - started
            wait_for = max(0.25, interval - elapsed)
            if (
                self._last_collect_at is not None
                and not self._force_next
                and self.max_skip_interval_sec > 0
                and self._needs_periodic_recheck(self._last_snapshot)
            ):
                remaining = self.max_skip_interval_sec - (
                    time.monotonic() - self._last_collect_at
                )
                wait_for = min(wait_for, max(0.05, remaining))
            woke = self._wake_event.wait(timeout=wait_for)
            self._wake_event.clear()
            if woke:
                self._force_next = True


def _default_summary_caller(prompt: str, timeout: float) -> str:
    """Best-effort OpenAI-compatible call for the optional summary fallback.

    Only ever invoked when *both* the env switch and the tray menu item are on
    and a step is actually stuck with unreadable local info.  Any failure
    raises and is silently degraded to the local step text by the summarizer.
    """

    import urllib.request

    cfg_path = Path.home() / ".config" / "opencode" / "opencode.json"
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    if not isinstance(cfg, dict):
        return ""
    model = str(cfg.get("model") or "")
    provider_id = model.split("/")[0] if "/" in model else ""
    provider = (cfg.get("provider") or {}).get(provider_id) or {}
    options = provider.get("options") if isinstance(provider, dict) else {}
    if not isinstance(options, dict):
        options = {}
    base = str(options.get("baseURL") or options.get("baseUrl") or "").rstrip("/")
    if not base:
        return ""
    api_key = str(options.get("apiKey") or "")
    if api_key.startswith("env:"):
        api_key = os.environ.get(api_key[4:].strip(), "")
    if not api_key:
        api_key = os.environ.get("OPENCODE_API_KEY", "")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body = json.dumps(
        {
            "model": model.split("/")[-1],
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 120,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/chat/completions", data=body, headers=headers, method="POST"
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    choices = payload.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    return str(message.get("content") or "")


class SummaryWorker(QThread):
    """Dedicated background thread for the optional on-demand summary fallback.

    Never touched by ``Collector.collect()``; failed / timed-out summaries
    silently degrade to the local step label.
    """

    summary_ready = Signal(str, str, object)

    def __init__(
        self,
        summarizer: StepSummarizer,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.summarizer = summarizer
        self._queue: "queue.Queue[Optional[tuple[str, str, dict[str, Any]]]]" = queue.Queue()
        self._stop_event = threading.Event()

    def submit(
        self,
        task_id: str,
        payload: dict[str, Any],
        cache_key: Optional[str] = None,
    ) -> None:
        if cache_key is None:
            cache_key = task_cache_key(SimpleNamespace(**payload))
        self._queue.put((str(task_id), str(cache_key), dict(payload)))
        if not self.isRunning():
            self.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._queue.put(None)
        if self.isRunning() and not self.wait(1500):
            self._logger = logging.getLogger("orca_progress_tray")
            self._logger.warning("步骤摘要线程未在 1.5 秒内结束")

    def run(self) -> None:  # noqa: D401 - QThread entry point
        while not self._stop_event.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            task_id, cache_key, payload = item
            try:
                task = SimpleNamespace(**payload)
                outcome = self.summarizer.evaluate(task)
            except Exception:  # never let the optional summary crash the tray
                logging.getLogger("orca_progress_tray").warning(
                    "步骤摘要后台任务异常，已降级为本地文案", exc_info=True
                )
                outcome = SummaryOutcome(state="failed", reason="error")
            try:
                # Always emit so the main thread can release ``_summary_pending``
                # even on exception / failure paths.
                self.summary_ready.emit(task_id, cache_key, outcome)
            except RuntimeError:
                pass


class TrayController(QObject):
    """Owns QSystemTrayIcon, the context menu and the floating window."""

    probe_done = Signal(object, bool)
    wake_requested = Signal()
    autostart_state_ready = Signal(object)
    autostart_set_ready = Signal(bool, bool, str)

    def __init__(
        self,
        app: QApplication,
        window: FloatingProgressWindow,
        collector_thread: CollectorThread,
        log_path: Path | str,
        *,
        autostart_query: Optional[Callable[[], autostart.AutostartState]] = None,
        autostart_setter: Optional[Callable[[bool], tuple[bool, str]]] = None,
        prober: Optional[Prober] = None,
        open_item_func: Optional[Callable[..., Any]] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.app = app
        self.window = window
        self.thread = collector_thread
        self.log_path = Path(log_path)
        self._logger = logging.getLogger("orca_progress_tray")
        self._autostart_query = autostart_query or autostart.query_autostart
        self._autostart_setter = autostart_setter or autostart.set_autostart
        self._icon_cache: dict[tuple[TrayState, int], QIcon] = {}
        self._last_icon_key: Optional[tuple[TrayState, int]] = None
        self._last_tooltip = ""
        self._refresh_count = 0
        self._last_signature: Any = None
        self._last_errors: tuple[str, ...] = ()
        self._quitting = False
        self._autostart_busy = False
        self._autostart_query_busy = False
        self._probe_inflight: set[str] = set()
        # One-shot tray balloon guard keyed by (dispatch_id, reason_kind).
        self._stall_alerted: set[tuple[str, str]] = set()
        self._open_item_func = open_item_func or orca_launcher.open_orca_item
        # Optional on-demand step-summary fallback: default OFF (env + menu).
        self._summary_config = SummaryConfig.from_env(menu_enabled=load_menu_enabled())
        self._summary_cache = SummaryCache()
        self._summary_state = SummaryState()
        self._summary_pending: set[str] = set()
        self._current_snapshot: Optional[Snapshot] = None
        self._summarizer = StepSummarizer(
            cache=self._summary_cache,
            config=self._summary_config,
            state=self._summary_state,
            call_model=_default_summary_caller,
        )
        self._summary_worker = SummaryWorker(self._summarizer, parent=self)
        self._summary_worker.summary_ready.connect(self._on_summary_ready)
        if prober is not None:
            self.prober = prober
        else:
            collector = getattr(collector_thread, "collector", None)
            self.prober = Prober(collector=collector)

        self.tray = QSystemTrayIcon(parent=self)
        self._apply_icon(Snapshot())
        self.tray.setToolTip("Orca 进度监控：正在读取…")
        self._last_tooltip = "Orca 进度监控：正在读取…"
        self._build_menu()
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

        self.window.refresh_requested.connect(self.request_refresh)
        self.window.pin_toggled.connect(self._on_window_pin_toggled)
        self.window.hidden_requested.connect(self._on_window_hidden)
        self.window.probe_requested.connect(self.on_manual_probe)
        self.window.open_orca_requested.connect(self.on_open_orca_requested)
        self.wake_requested.connect(self.on_wake_requested)
        self.probe_done.connect(self._on_probe_done)
        self.autostart_state_ready.connect(self._on_autostart_state_ready)
        self.autostart_set_ready.connect(self._on_autostart_set_ready)
        self.app.aboutToQuit.connect(self._on_about_to_quit)

        # Pick up the real scheduled-task state shortly after startup (hidden).
        QTimer.singleShot(800, self._refresh_autostart_initial)

    # -- menu ---------------------------------------------------------------

    def _build_menu(self) -> None:
        menu = QMenu()
        menu.setStyleSheet(TRAY_MENU_QSS)
        menu.setFont(self.window.panel.font())

        self.show_action = QAction("显示/隐藏悬浮窗", menu)
        self.show_action.triggered.connect(self.toggle_window)

        self.pin_action = QAction("窗口置顶", menu)
        self.pin_action.setCheckable(True)
        self.pin_action.setChecked(self.window.pinned)
        self.pin_action.triggered.connect(self._on_pin_action)

        self.refresh_action = QAction("立即刷新", menu)
        self.refresh_action.triggered.connect(self.request_refresh)

        self.auto_probe_action = QAction("卡顿自动探活", menu)
        self.auto_probe_action.setCheckable(True)
        self.auto_probe_action.setChecked(bool(self.prober.auto_probe))
        self.auto_probe_action.triggered.connect(self._on_auto_probe_action)

        # Optional lightweight step summary fallback: default unchecked / OFF.
        self.summary_action = QAction("步骤摘要兜底", menu)
        self.summary_action.setCheckable(True)
        self.summary_action.setChecked(bool(self._summary_config.enabled))
        self.summary_action.setToolTip(
            "默认关闭：仅当 ORCA_STEP_SUMMARY=1 且已勾选、步骤已卡住且本地看不懂时，"
            "按需调用轻量摘要（10 分钟/任务、2 分钟全局冷却、每小时最多 6 次），"
            "只说明在做什么/卡在哪，绝不用于百分比或剩余时间。"
        )
        self.summary_action.triggered.connect(self._on_summary_action)

        self.autostart_action = QAction("开机自启", menu)
        self.autostart_action.setCheckable(True)
        self.autostart_action.setChecked(False)
        self.autostart_action.triggered.connect(self._on_autostart_action)

        self.open_log_action = QAction("打开项目日志", menu)
        self.open_log_action.triggered.connect(self.open_log)

        self.quit_action = QAction("退出", menu)
        self.quit_action.triggered.connect(self.quit)

        menu.addAction(self.show_action)
        menu.addAction(self.pin_action)
        menu.addAction(self.refresh_action)
        menu.addAction(self.auto_probe_action)
        menu.addAction(self.summary_action)
        menu.addSeparator()
        menu.addAction(self.autostart_action)
        menu.addAction(self.open_log_action)
        menu.addSeparator()
        menu.addAction(self.quit_action)
        menu.aboutToShow.connect(self.refresh_autostart_action)
        self.menu = menu

    def _apply_icon(self, snapshot: Snapshot) -> None:
        state = snapshot.tray_state
        count = snapshot.running_count if snapshot.running_count > 0 else snapshot.stalled_count
        key_count = 10 if count > 9 else count
        cache_key = (state, key_count)
        if cache_key == self._last_icon_key:
            return
        icon = self._icon_cache.get(cache_key)
        if icon is None:
            icon = make_tray_icon(state, key_count)
            self._icon_cache[cache_key] = icon
        self.tray.setIcon(icon)
        self._last_icon_key = cache_key

    # -- snapshot updates ---------------------------------------------------

    def on_snapshot(self, snapshot: Snapshot) -> None:
        now = snapshot.refreshed_at or time.time()
        self._current_snapshot = snapshot
        # Read-only cache lookup only; never calls a model inside collect/UI.
        self._apply_summary_cache(snapshot, now)
        if self.prober is not None:
            try:
                self.prober.apply_state(snapshot, now=now)
            except Exception as exc:  # never let probe decoration break the UI
                self._logger.warning("探活状态应用失败: %s", exc)
        self._refresh_count += 1
        self.window.set_snapshot(snapshot)
        self._apply_icon(snapshot)
        tooltip = snapshot.tooltip()
        if tooltip != self._last_tooltip:
            self.tray.setToolTip(tooltip)
            self._last_tooltip = tooltip

        signature = (
            snapshot.source,
            snapshot.running_count,
            snapshot.stalled_count,
            snapshot.lost_count,
            snapshot.waiting_count,
            snapshot.completed_count,
            snapshot.needs_you_count,
            tuple(
                (
                    task.id,
                    task.is_stalled,
                    task.status.value,
                    task.probe_count,
                    task.probe_lost,
                    task.stall_kind,
                    task.stall_reason_kind,
                )
                for task in snapshot.tasks
            ),
        )
        errors = tuple(snapshot.errors)
        if self._refresh_count == 1:
            log_snapshot(self._logger, snapshot, self._refresh_count)
        elif signature != self._last_signature or self._refresh_count % 12 == 0:
            self._logger.info(format_snapshot_summary(snapshot, self._refresh_count))
        if errors and errors != self._last_errors:
            self._logger.warning("采集警告: %s", " | ".join(errors))
        self._last_signature = signature
        self._last_errors = errors
        self._submit_summary_tasks(snapshot, now)
        self._notify_stall_alerts(snapshot)
        self._schedule_auto_probes(snapshot, now)

    # -- optional step-summary fallback -------------------------------------

    def _apply_summary_cache(self, snapshot: Snapshot, now: float) -> None:
        for task in snapshot.tasks:
            if task.step_stuck_level and not task.step_summary:
                try:
                    apply_cached_summary(task, self._summary_cache, now)
                except Exception:
                    continue

    def _submit_summary_tasks(self, snapshot: Snapshot, now: float) -> None:
        if not self._summary_config.enabled:
            return
        for task in snapshot.tasks:
            if task.status.value != "running" or not task.step_stuck_level:
                continue
            if task.step_summary or not is_locally_unreadable(task):
                continue
            key = task_cache_key(task)
            if key in self._summary_pending:
                continue
            cached = self._summary_cache.get(key, now)
            if cached:
                task.step_summary = str(cached.get("step_label") or "")[:28]
                task.step_summary_hint = str(cached.get("stuck_hint") or "")[:40]
                task.step_summary_state = "cached"
                continue
            self._summary_pending.add(key)
            payload = {
                "id": task.id,
                "orca_session_id": task.orca_session_id,
                "step_tool": task.step_tool,
                "step_detail": task.step_detail,
                "step_label": task.step_label,
                "step_kind": task.step_kind,
                "step_source": task.step_source,
                "step_stuck_level": task.step_stuck_level,
                "step_stuck_since": now,
            }
            self._summary_worker.submit(task.id, payload, key)

    def _on_summary_ready(self, task_id: str, cache_key: str, outcome: Any) -> None:
        # Unconditionally release the in-flight marker: the task may already
        # have vanished from the snapshot or its cache key may have changed.
        self._summary_pending.discard(str(cache_key))
        if not isinstance(outcome, SummaryOutcome):
            return
        snapshot = self._current_snapshot
        if snapshot is None:
            return
        for task in snapshot.tasks:
            if task.id != task_id:
                continue
            self._summary_pending.discard(task_cache_key(task))
            if outcome.summary and outcome.state in ("fresh", "cached"):
                task.step_summary = str(outcome.summary.get("step_label") or "")[:28]
                task.step_summary_hint = str(outcome.summary.get("stuck_hint") or "")[:40]
                task.step_summary_state = outcome.state
                task.step_summary_at = time.time()
            elif outcome.state == "failed":
                task.step_summary_state = "failed"
            self.window.set_snapshot(snapshot)
            break

    def _on_summary_action(self, checked: bool) -> None:
        self._summary_config.menu_enabled = bool(checked)
        self._summary_config.enabled = bool(self._summary_config.env_enabled and checked)
        self._summarizer.config = self._summary_config
        save_menu_enabled(bool(checked))
        self._logger.info("步骤摘要兜底开关: %s", "开" if self._summary_config.enabled else "关")
        if self._summary_config.enabled and self._current_snapshot is not None:
            self._submit_summary_tasks(self._current_snapshot, time.time())

    def _notify_stall_alerts(self, snapshot: Snapshot) -> None:
        """One-shot tray balloon per (dispatch_id, reason_kind); clears on recovery."""

        if self._quitting:
            return
        active: dict[tuple[str, str], Any] = {}
        for task in snapshot.tasks:
            if task.status.value == "completed" or not task.is_stalled:
                continue
            reason_kind = str(
                getattr(task, "stall_alert_reason_kind", "") or "stalled"
            ).strip() or "stalled"
            dispatch_key = str(
                getattr(task, "stall_alert_dispatch_id", "") or task.id or ""
            ).strip()
            if not dispatch_key:
                continue
            active[(dispatch_key, reason_kind)] = task
        # Recovery clears remembered stalls so a later relapse alerts once again.
        self._stall_alerted &= set(active.keys())
        for key, task in active.items():
            if key in self._stall_alerted:
                continue
            self._stall_alerted.add(key)
            reason = (
                str(getattr(task, "stall_summary", "") or "")
                or str(getattr(task, "eta_text", "") or "")
                or "疑似卡住"
            )
            title = str(getattr(task, "title", "") or task.id or "任务").strip()
            text = f"{title[:48]}｜{reason[:128]}"
            try:
                self.tray.showMessage(
                    APP_NAME,
                    text[:200],
                    QSystemTrayIcon.MessageIcon.Warning,
                    6000,
                )
            except Exception:
                pass
            self._logger.warning(
                "任务异常提醒: dispatch=%s reason=%s task=%s | %s",
                key[0],
                key[1],
                title[:80],
                reason[:120],
            )

    # -- stalled probing (auto + manual) -----------------------------------

    def _schedule_auto_probes(self, snapshot: Snapshot, now: float) -> None:
        if self._quitting or self.prober is None:
            return
        try:
            candidates = self.prober.auto_probe_candidates(snapshot, now=now)
        except Exception as exc:
            self._logger.warning("自动探活候选检查失败: %s", exc)
            return
        for task in candidates:
            if str(getattr(task, "stall_kind", "") or "") == "retry":
                # API retries recover on their own; probing would only queue
                # more mail on a disconnected model.
                continue
            if task.id in self._probe_inflight:
                continue
            self._start_probe(task, manual=False)

    def _start_probe(self, task: Any, *, manual: bool) -> None:
        if self._quitting or self.prober is None:
            return
        task_id = str(getattr(task, "id", "") or "")
        if not task_id or task_id in self._probe_inflight:
            return
        self._probe_inflight.add(task_id)
        self.window.set_probe_inflight(task_id, True)
        mode = "手动" if manual else "自动"
        self._logger.info("开始%s探活: %s (%s)", mode, getattr(task, "title", task_id), task_id)
        worker = threading.Thread(
            target=self._probe_worker,
            args=(task, manual),
            name=f"orca-probe-{task_id[:16]}",
            daemon=True,
        )
        worker.start()

    def _probe_worker(self, task: Any, manual: bool) -> None:
        try:
            result = self.prober.probe_task(task, manual=manual)
        except Exception as exc:  # noqa: BLE001
            result = ProbeResult("error", str(exc), str(getattr(task, "id", "")))
        try:
            self.probe_done.emit(result, manual)
        except RuntimeError:
            pass

    def on_manual_probe(self, task: Any) -> None:
        if self._quitting or self.prober is None:
            return
        task_id = str(getattr(task, "id", "") or "")
        if task_id in self._probe_inflight:
            return
        self._start_probe(task, manual=True)

    def _on_probe_done(self, result: ProbeResult, manual: bool) -> None:
        task_id = result.task_id
        self._probe_inflight.discard(task_id)
        self.window.set_probe_inflight(task_id, False)
        if result.status == "sent":
            self._logger.info("探活已发送: task=%s %s", task_id, result.message)
            self.thread.request_refresh()
            return
        if result.status in ("aborted_completed", "aborted_refreshed"):
            self._logger.info("探活已中止（0 Token）: task=%s %s", task_id, result.message)
            if result.fresh_snapshot is not None:
                self.on_snapshot(result.fresh_snapshot)
            else:
                self.thread.request_refresh()
            return
        if result.status == "error":
            self._logger.warning("探活失败: task=%s %s", task_id, result.message)
            self.tray.showMessage(
                APP_NAME,
                f"探活失败：{result.message[:140]}",
                QSystemTrayIcon.MessageIcon.Warning,
                3500,
            )
            self.thread.request_refresh()
            return
        # cooldown / limit / lost / disabled / inflight / no_target: no token spent.
        self._logger.info("探活未发送: task=%s %s", task_id, result.message)
        self.thread.request_refresh()

    def _on_auto_probe_action(self, checked: bool) -> None:
        if self.prober is None:
            return
        ok = self.prober.set_auto_probe(bool(checked))
        if not ok:
            self._logger.warning("卡顿自动探活设置保存失败")
            self.tray.showMessage(
                APP_NAME,
                "卡顿自动探活设置保存失败，请检查本地目录权限。",
                QSystemTrayIcon.MessageIcon.Warning,
                3500,
            )
            self._sync_auto_probe_action(not bool(checked))
            return
        self._logger.info("卡顿自动探活=%s", "开" if checked else "关")
        if checked:
            self.thread.request_refresh()

    def _sync_auto_probe_action(self, enabled: bool) -> None:
        if self.auto_probe_action.isChecked() != bool(enabled):
            self.auto_probe_action.blockSignals(True)
            self.auto_probe_action.setChecked(bool(enabled))
            self.auto_probe_action.blockSignals(False)

    # -- tray interactions --------------------------------------------------

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_window()

    def toggle_window(self) -> None:
        self.window.toggle_visibility()

    def on_wake_requested(self) -> None:
        if self._quitting:
            return
        self._logger.info("收到重复启动唤醒信号，显示并置顶悬浮窗")
        self.window.wake_window()
        self.thread.request_refresh()

    def on_open_orca_requested(self, target: Any) -> None:
        if self._quitting:
            return
        bot_id = str(getattr(target, "bot_id", "") or "")
        number = getattr(target, "item_number", None)
        if number is None:
            number = getattr(target, "number", None)
        title = str(getattr(target, "title", "") or "")
        try:
            result = self._open_item_func(bot_id, number)
        except Exception as exc:  # a navigation click must never crash the tray
            self._logger.warning("打开 Orca 条目失败: item=%s err=%s", title[:80], exc)
            result = orca_launcher.OpenItemResult(
                False, "failed", "未能唤起 Orca，请确认本机已安装 Orca 桌面端"
            )
        if result.ok:
            self._logger.info(
                "打开 Orca 条目: method=%s way=%s item=%s uri=%s",
                result.method,
                "条目" if number is not None else "待办",
                title[:80] or "-",
                result.uri or "-",
            )
        else:
            self._logger.warning("打开 Orca 条目失败: item=%s detail=%s", title[:80] or "-", result.message)
        message = result.message
        if result.method != "deep-link" and title:
            message = f"{message}（{title[:28]}）"
        icon = (
            QSystemTrayIcon.MessageIcon.Information
            if result.ok
            else QSystemTrayIcon.MessageIcon.Warning
        )
        try:
            self.tray.showMessage(APP_NAME, message[:200], icon, 3500)
        except Exception:
            pass

    def _on_window_hidden(self) -> None:
        self._logger.info("悬浮窗已隐藏到托盘")

    def _on_window_pin_toggled(self, pinned: bool) -> None:
        self._sync_pin_action(pinned)

    def _sync_pin_action(self, pinned: bool) -> None:
        if self.pin_action.isChecked() != bool(pinned):
            self.pin_action.blockSignals(True)
            self.pin_action.setChecked(bool(pinned))
            self.pin_action.blockSignals(False)

    def _on_pin_action(self, checked: bool) -> None:
        self.window.set_pinned(checked, emit=False)
        self._logger.info("窗口置顶=%s", "开" if checked else "关")

    # -- refresh & logs -----------------------------------------------------

    def request_refresh(self) -> None:
        if self._quitting:
            return
        self._logger.info("手动刷新请求")
        self.thread.request_refresh()

    def open_log(self) -> None:
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            if not self.log_path.exists():
                self.log_path.touch()
            os.startfile(str(self.log_path))  # type: ignore[attr-defined]
            self._logger.info("已打开日志: %s", self.log_path)
        except Exception as exc:
            self._logger.error("打开日志失败: %s", exc)
            self.tray.showMessage(APP_NAME, f"打开日志失败：{exc}", QSystemTrayIcon.MessageIcon.Warning, 3500)

    # -- autostart ----------------------------------------------------------

    def _refresh_autostart_initial(self) -> None:
        self._start_autostart_query(log_initial=True)

    def refresh_autostart_action(self) -> None:
        """Re-read the real autostart state off the Qt thread on menu open."""

        self._start_autostart_query(log_initial=False)

    def _start_autostart_query(self, *, log_initial: bool) -> None:
        if self._quitting or self._autostart_query_busy or self._autostart_busy:
            return
        self._autostart_query_busy = True
        worker = threading.Thread(
            target=self._autostart_query_worker,
            args=(bool(log_initial),),
            name="orca-autostart-query",
            daemon=True,
        )
        worker.start()

    def _autostart_query_worker(self, log_initial: bool) -> None:
        try:
            state = self._autostart_query()
        except Exception as exc:  # defensive: query must never crash the worker
            state = autostart.AutostartState(installed=False, enabled=False, detail=str(exc))
        try:
            self.autostart_state_ready.emit((state, bool(log_initial)))
        except RuntimeError:
            pass

    def _on_autostart_state_ready(self, payload: Any) -> None:
        if isinstance(payload, tuple) and len(payload) == 2:
            state, log_initial = payload
        else:
            state, log_initial = payload, False
        self._autostart_query_busy = False
        if self._quitting or self._autostart_busy:
            return
        self._sync_autostart_action(state.enabled)
        if state.detail:
            self._logger.warning("开机自启查询失败: %s", state.detail)
        elif log_initial:
            self._logger.info(
                "开机自启任务状态: installed=%s state=%s enabled=%s",
                state.installed,
                state.state,
                state.enabled,
            )

    def _sync_autostart_action(self, enabled: bool) -> None:
        if self.autostart_action.isChecked() != bool(enabled):
            self.autostart_action.blockSignals(True)
            self.autostart_action.setChecked(bool(enabled))
            self.autostart_action.blockSignals(False)

    def _on_autostart_action(self, checked: bool) -> None:
        if self._autostart_busy:
            self._sync_autostart_action(not checked)
            return
        self._autostart_busy = True
        worker = threading.Thread(
            target=self._autostart_set_worker,
            args=(bool(checked),),
            name="orca-autostart-set",
            daemon=True,
        )
        worker.start()

    def _autostart_set_worker(self, enabled: bool) -> None:
        try:
            ok, message = self._autostart_setter(bool(enabled))
        except Exception as exc:  # defensive: a menu action must never crash the tray
            ok, message = False, str(exc)
        try:
            self.autostart_set_ready.emit(bool(enabled), bool(ok), str(message))
        except RuntimeError:
            pass

    def _on_autostart_set_ready(self, checked: bool, ok: bool, message: str) -> None:
        self._autostart_busy = False
        if self._quitting:
            return
        if ok:
            self._logger.info("开机自启已%s", "开启" if checked else "关闭")
            self._sync_autostart_action(checked)
        else:
            self._logger.error("开机自启设置失败: %s", message)
            self._sync_autostart_action(not checked)
            self.tray.showMessage(
                APP_NAME,
                f"开机自启设置失败：{message[:160]}",
                QSystemTrayIcon.MessageIcon.Warning,
                4000,
            )

    # -- quit ---------------------------------------------------------------

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._logger.info("收到退出请求，正在停止轮询并隐藏托盘")
        try:
            self._summary_worker.stop()
        except Exception:
            pass
        self.thread.stop()
        if not self.thread.wait(3000):
            self._logger.warning("采集线程未在 3 秒内结束")
        self.tray.hide()
        self.window.hide()
        self.app.quit()

    def _on_about_to_quit(self) -> None:
        if not self._quitting:
            self._quitting = True
            try:
                self._summary_worker.stop()
            except Exception:
                pass
            self.thread.stop()
            self.thread.wait(3000)
            self.tray.hide()
