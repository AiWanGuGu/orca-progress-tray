"""Entry point for ``pythonw.exe -X utf8 -m orca_progress_tray``."""

from __future__ import annotations

import ctypes
import logging
import math
import os
import sys
import time
import traceback

from .collector import Collector
from .floating_window import FloatingProgressWindow, ui_font
from .icons import make_tray_icon
from .models import Snapshot, TrayState
from .single_instance import SingleInstanceLock, WakeEventWatcher
from .tray_app import (
    CollectorThread,
    POLL_INTERVAL_ACTIVE_SEC,
    POLL_INTERVAL_IDLE_SEC,
    TrayController,
    setup_logging,
)
from .tray_app import TOOLTIP_QSS


def _set_app_user_model_id(app_id: str = "Orca.ProgressTray") -> None:
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
    except Exception:
        pass


def _smoke_exit_seconds() -> float:
    """Optional test-only auto-exit delay (``ORCA_PROGRESS_TRAY_SMOKE_EXIT_SEC``)."""

    raw = (os.environ.get("ORCA_PROGRESS_TRAY_SMOKE_EXIT_SEC") or "").strip()
    if not raw:
        return 0.0
    try:
        seconds = float(raw)
    except ValueError:
        return 0.0
    if not math.isfinite(seconds) or seconds <= 0:
        return 0.0
    return seconds


def main(argv: list[str] | None = None) -> int:
    # Imports are intentionally delayed until after the single-instance guard
    # below?  Qt is needed for the UI, so import here and fail with a log entry.
    log_path = setup_logging()
    logger = logging.getLogger("orca_progress_tray")
    logger.info("========== Orca 进度托盘启动 (PID=%s) ==========", os.getpid())

    lock = SingleInstanceLock()
    if not lock.acquire():
        woke = lock.signal_existing_instance()
        if woke:
            logger.info(
                "已有实例在运行，已发送唤醒信号唤醒悬浮窗并退出: %s; PID文件=%s",
                lock.last_error,
                lock.pid_path,
            )
        else:
            logger.info("已有实例在运行，本次启动退出: %s; PID文件=%s", lock.last_error, lock.pid_path)
        return 0

    app = None
    thread: CollectorThread | None = None
    controller: TrayController | None = None
    wake_watcher: WakeEventWatcher | None = None
    exit_code = 0
    try:
        _set_app_user_model_id()
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtGui import QGuiApplication
        from PySide6.QtWidgets import QApplication

        if hasattr(QGuiApplication, "setHighDpiScaleFactorRoundingPolicy"):
            QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
                Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
            )
        app = QApplication([sys.argv[0]])
        app.setApplicationName("Orca Progress Tray")
        app.setApplicationDisplayName("Orca 实时进度托盘")
        app.setOrganizationName("OrcaProgressTray")
        app.setQuitOnLastWindowClosed(False)
        app.setFont(ui_font(12))
        app.setWindowIcon(make_tray_icon(TrayState.RUNNING, 0))
        app.setStyleSheet(TOOLTIP_QSS)

        collector = Collector(logs_dir=log_path.parent)
        if collector.profile_store.ensure_file():
            logger.info("耗时画像文件已按冷启动基线初始化: %s", collector.profile_store.path)
        else:
            logger.info(
                "耗时画像已加载: %s (%s)", collector.profile_store.path, collector.profile_store.summary()
            )
        initial = Snapshot(refreshed_at=time.time(), source="startup")
        window = FloatingProgressWindow(initial, persist=True)
        thread = CollectorThread(collector)
        controller = TrayController(app, window, thread, log_path)
        wake_watcher = WakeEventWatcher(lock.wake_event_handle, controller.wake_requested.emit)
        wake_watcher.start()
        thread.snapshot_ready.connect(controller.on_snapshot)
        thread.start()
        window.show_window()
        logger.info(
            "悬浮窗已显示 (位置=%s,%s, 大小=%sx%s)，开始自适应只读轮询（活跃 %.1f 秒 / 空闲 %.1f 秒；未变化跳过）；日志=%s",
            window.x(),
            window.y(),
            window.width(),
            window.height(),
            POLL_INTERVAL_ACTIVE_SEC,
            POLL_INTERVAL_IDLE_SEC,
            log_path,
        )
        smoke_seconds = _smoke_exit_seconds()
        if smoke_seconds > 0:
            logger.info("冒烟测试退出定时器已设置: %.1f 秒后自动退出", smoke_seconds)
            QTimer.singleShot(int(smoke_seconds * 1000), controller.quit)
        exit_code = int(app.exec())
        logger.info("Qt 事件循环已结束 (exit_code=%s)", exit_code)
    except Exception:
        logger.error("托盘启动失败:\n%s", traceback.format_exc())
        exit_code = 1
    finally:
        if thread is not None:
            try:
                thread.stop()
                thread.wait(3000)
            except Exception:
                pass
        if controller is not None:
            try:
                controller.tray.hide()
            except Exception:
                pass
        if app is not None:
            try:
                app.processEvents()
            except Exception:
                pass
        if wake_watcher is not None:
            wake_watcher.stop()
        lock.release()
        logger.info("Orca 进度托盘已退出，单实例锁已释放")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
