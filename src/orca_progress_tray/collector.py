"""Read-only data collection for the Orca progress tray.

Primary path: direct read-only SQLite queries (``mode=ro``) against Orca's
databases plus the optional per-task ``progress/*.json`` files.  Fallback:
hidden ``orca`` CLI calls when a SQLite database is missing or unreadable.
No function in this module ever writes to an Orca database or calls a model.

Architecture (v1.3 Phase 2):
  * :mod:`db_queries`      – connections, schema cache, merged SQL projections
  * :mod:`step_extractor`  – journal / OpenCode / live-session step extraction
  * :mod:`shadow_fold`     – ghost/shadow filtering, folding, title matching
  * ``collector.py``       – ``Collector`` facade, ``source_fingerprint()``,
                             lock-protected ``collect()`` and assembly.
All historical public / semi-public symbols are re-exported here.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Sequence

from .db_queries import (
    ACTIVE_DC_STATUSES,
    ACTIVE_WD_STATES,
    CLOSED_ITEM_STATUSES,
    COMPLETION_TEXT_MARKERS,
    OPEN_ITEM_STATUSES,
    SESSION_ID_RE,
    TERMINAL_WORKER_STATES,
    BotItemsBundle,
    ProgressEntry,
    _Item,
    _ReadOnlyConnection,
    _SCHEMA_CACHE_LOCK,
    _TABLE_COLUMNS_CACHE,
    _TABLE_EXISTS_CACHE,
    _Worker,
    _cached_columns,
    _clean_space,
    _connect_ro,
    _row_get,
    _safe_json,
    _table_exists,
    active_workers_from_projection,
    classify_executor_label,
    clean_task_title,
    collect_bot_items_bundle,
    collect_chat_activities,
    collect_dispatch_subjects,
    collect_message_recipients,
    collect_provider_activity_max,
    collect_user_instruction_times,
    collect_worker_guard_data,
    dispatch_activity_from_projection,
    dispatch_history_from_projection,
    done_item_completions_from_bundle,
    explicit_executor_label,
    fetch_orchestration_projection,
    format_silent_duration,
    friendly_model_label,
    is_generic_worker_title,
    looks_like_completion_text,
    ms_to_seconds,
    parse_timestamp,
    succeeded_worker_completions_from_projection,
    summarize_wait_note,
    table_columns,
    worker_repo_label,
)
from .eta import DurationProfileStore, apply_eta, classify_task, estimate_stage_eta
from .models import NeedsYouItem, Snapshot, TaskItem, TaskStatus
from .paths import local_state_dir, resolve_orca_cli
from .shadow_fold import (
    DELEGATION_WAIT_RE,
    EXTERNAL_WAIT_RE,
    MESSAGE_ID_RE,
    STRONG_HANDOFF_RE,
    TITLE_STOPWORDS,
    extract_message_ids,
    filter_ghost_workers,
    fold_waiting_delegation_shadows,
    infer_worker_bot,
    overlay_progress,
    title_keywords,
    titles_related,
    worker_display_title,
)
from .step_extractor import (
    BACKGROUND_TASK_ACTIVE_STATES,
    BOT_SESSION_STALE_SECONDS,
    TOOL_SUMMARIES,
    BotLiveSession,
    LiveWorkSession,
    RetryStatus,
    SessionInfo,
    attach_opencode_step,
    background_task_is_active,
    background_tasks_from_payload,
    build_dispatch_fallbacks,
    build_retry_summary,
    cached_step_pack,
    classify_retry_status,
    collect_bot_live_sessions,
    collect_opencode_step,
    collect_session_info,
    collect_session_live_candidates,
    collect_session_provider,
    collect_session_title,
    collect_step_info,
    empty_step_pack,
    fields_from_step,
    format_stalled_compact_duration,
    looks_like_retry_status,
    opencode_throttled,
    parse_retry_status,
    stage_from_journal_row,
    store_step_cache,
    summarize_background_command,
    summarize_tool_name,
    title_from_user_message,
)
from .steps import (
    StepInfo,
    WorkflowStageTracker,
    checklist_counts,
    classify_stuck_level,
    classify_workload_type,
    format_heartbeat_text,
    parse_blackboard_text,
    parse_progress_payload_fields,
    parse_step_from_journal_row,
    parse_step_progress,
)
from .winproc import run_hidden

STALL_THRESHOLD_SEC = 600.0
# Provider API retry statuses are escalated much faster than silent stalls:
# Retry >= 2 or retrying for >= 60s is already an actionable hang.
RETRY_STALL_MIN_SECONDS = 60.0
RETRY_FAST_TRIGGER_COUNT = 2
# Worker sessions whose productive journal output is older than 8 minutes
# while heartbeat timestamps keep refreshing are flagged as stalled.
SILENT_PROGRESS_THRESHOLD_SEC = 480.0
DONE_GRACE_SEC = 60.0
STALL_PREFIX = "疑似卡顿（超10分钟无新动作）"

logger = logging.getLogger("orca_progress_tray.collector")

# Historical public / semi-public symbols re-exported for existing callers and
# tests (the implementation now lives in db_queries / step_extractor /
# shadow_fold).  Keeping this explicit list documents the compatibility API.
__all__ = [
    "Collector",
    "source_fingerprint",
    "ProgressEntry",
    "RetryStatus",
    "SessionInfo",
    "LiveWorkSession",
    "BotLiveSession",
    "STALL_THRESHOLD_SEC",
    "RETRY_STALL_MIN_SECONDS",
    "RETRY_FAST_TRIGGER_COUNT",
    "SILENT_PROGRESS_THRESHOLD_SEC",
    "DONE_GRACE_SEC",
    "STALL_PREFIX",
    "TERMINAL_WORKER_STATES",
    "ACTIVE_WD_STATES",
    "ACTIVE_DC_STATUSES",
    "BACKGROUND_TASK_ACTIVE_STATES",
    "BOT_SESSION_STALE_SECONDS",
    "OPEN_ITEM_STATUSES",
    "CLOSED_ITEM_STATUSES",
    "TOOL_SUMMARIES",
    "COMPLETION_TEXT_MARKERS",
    "SESSION_ID_RE",
    "MESSAGE_ID_RE",
    "DELEGATION_WAIT_RE",
    "STRONG_HANDOFF_RE",
    "EXTERNAL_WAIT_RE",
    "TITLE_STOPWORDS",
    "extract_message_ids",
    "title_keywords",
    "titles_related",
    "looks_like_completion_text",
    "parse_timestamp",
    "ms_to_seconds",
    "clean_task_title",
    "is_generic_worker_title",
    "worker_repo_label",
    "format_silent_duration",
    "summarize_wait_note",
    "friendly_model_label",
    "classify_executor_label",
    "explicit_executor_label",
    "summarize_tool_name",
    "format_stalled_compact_duration",
    "looks_like_retry_status",
    "classify_retry_status",
    "parse_retry_status",
    "build_retry_summary",
    "stage_from_journal_row",
    "background_tasks_from_payload",
    "background_task_is_active",
    "summarize_background_command",
    "StepInfo",
    "parse_step_from_journal_row",
    "classify_stuck_level",
    "classify_task",
    "apply_eta",
    "DurationProfileStore",
    "_TABLE_EXISTS_CACHE",
    "_TABLE_COLUMNS_CACHE",
    "_SCHEMA_CACHE_LOCK",
    "_ReadOnlyConnection",
    "_connect_ro",
    "_row_get",
    "_table_exists",
    "_cached_columns",
    "table_columns",
    "datetime",
    "timezone",
    "json",
    "sqlite3",
]


# ---------------------------------------------------------------------------
# Source fingerprint (cheap mtime+size probe used by the poll thread)
# ---------------------------------------------------------------------------


def _stat_fingerprint(path: Optional[Path | str]) -> Optional[tuple[int, int]]:
    if not path:
        return None
    try:
        st = os.stat(path)
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def source_fingerprint(collector: Any) -> tuple[Any, ...]:
    """Cheap (mtime_ns, size) fingerprint of Orca SQLite + WAL inputs.

    Unchanged inputs let the poll thread skip SQLite reads and parsing entirely.
    """

    files: list[Optional[tuple[int, int]]] = []
    for attr in ("bot_items_db", "orchestration_db", "session_db"):
        raw = getattr(collector, attr, None)
        if not raw:
            continue
        path = Path(raw)
        files.append(_stat_fingerprint(path))
        files.append(_stat_fingerprint(f"{path}-wal"))
    progress: list[tuple[str, Optional[tuple[int, int]]]] = []
    progress_dir = getattr(collector, "progress_dir", None)
    if progress_dir:
        try:
            directory = Path(progress_dir)
            if directory.is_dir():
                for entry in sorted(directory.glob("*.json"), key=lambda p: p.name):
                    progress.append((entry.name, _stat_fingerprint(entry)))
        except OSError:
            pass
    # Newly created or renamed Bot registries (``bots/*/bot.json``) must wake
    # the poller without requiring a tray restart.
    bots: list[tuple[str, Optional[tuple[int, int]]]] = []
    bots_dir = getattr(collector, "bots_dir", None)
    if bots_dir:
        try:
            directory = Path(bots_dir)
            if directory.is_dir():
                for entry in sorted(directory.iterdir(), key=lambda p: p.name):
                    bot_json = entry / "bot.json"
                    if bot_json.is_file():
                        bots.append((entry.name, _stat_fingerprint(bot_json)))
        except OSError:
            pass
    return (tuple(files), tuple(progress), tuple(bots))


# ---------------------------------------------------------------------------
# Collector
# ---------------------------------------------------------------------------


class _AssembleContext:
    """Shared mutable state for the split ``_assemble_*`` sub-methods."""

    def __init__(
        self,
        collector: "Collector",
        *,
        now: float,
        items: list[_Item],
        workers: list[_Worker],
        sessions: dict[str, SessionInfo],
        live_sessions: list[LiveWorkSession],
        bot_live_sessions: Optional[list[BotLiveSession]],
        progress_entries: list[ProgressEntry],
        bot_names: dict[str, str],
        origin_meta: dict[str, tuple[str, str, Optional[int]]],
        chat_owner_map: dict[str, str],
        dispatch_info: Optional[dict[str, dict[str, Any]]],
        dispatch_fallbacks: Optional[dict[str, dict[str, Any]]],
        dispatch_history: Optional[dict[str, dict[str, Any]]],
        session_worker_done_times: Optional[dict[str, list[float]]],
        session_user_instruction_times: Optional[dict[str, list[float]]],
        chat_activity_map: Optional[dict[str, float]],
        message_recipients: Optional[dict[str, str]],
        dispatch_subjects: Optional[dict[str, str]],
        source: str,
        errors: Optional[list[str]],
        started_perf: float,
    ) -> None:
        self.collector = collector
        self.now = now
        self.threshold = collector.stall_threshold
        self.items = items
        self.workers = workers
        self.sessions = sessions
        self.live_sessions = live_sessions
        self.bot_live_sessions = bot_live_sessions
        self.progress_entries = progress_entries
        self.bot_names = bot_names
        self.origin_meta = origin_meta
        self.chat_owner_map = chat_owner_map
        self.dispatch_records = dispatch_info or {}
        self.dispatch_fallbacks = dispatch_fallbacks or {}
        self.history = dispatch_history or {}
        self.done_times_by_session = session_worker_done_times or {}
        self.user_times_by_session = session_user_instruction_times or {}
        self.chat_activity = chat_activity_map or {}
        self.message_recipients = message_recipients or {}
        self.worker_subjects = dispatch_subjects or {}
        self.source = source
        self.errors = errors if errors is not None else []
        self.started_perf = started_perf

        self.tasks: list[TaskItem] = []
        self.task_sessions: dict[str, SessionInfo] = {}
        self.alias_map: dict[str, TaskItem] = {}
        self.needs_raw: list[tuple[float, int, NeedsYouItem]] = []
        self.open_by_uid = {item.uid: item for item in items}
        self.workers_by_dispatch: dict[str, _Worker] = {}
        for worker in workers:
            self.workers_by_dispatch.setdefault(worker.dispatch_id, worker)
        self.consumed_workers: set[str] = set()
        self.bot_live_ids: set[str] = set()

        self.origin_history_ids: dict[str, list[str]] = {}
        for dispatch_id in sorted(
            self.history,
            key=lambda did: (
                float(self.history[did].get("started_at") or 0.0),
                int(self.history[did].get("order") or 0),
            ),
        ):
            origin_uid = str(self.history[dispatch_id].get("origin_item_uid") or "")
            if origin_uid:
                self.origin_history_ids.setdefault(origin_uid, []).append(dispatch_id)

        # Dispatch activity per origin item (completed_at / updated_at) so a
        # just-finished worker keeps its still-working Bot item fresh and does
        # not trigger a transient false stall while the Bot closes the item.
        self.origin_dispatch_activity: dict[str, float] = {}
        self.origin_dispatch_creator: dict[str, str] = {}
        for record in self.dispatch_records.values():
            origin_uid = str(record.get("origin_item_uid") or "")
            if not origin_uid:
                continue
            activity_ts = float(record.get("activity_ts") or 0.0)
            if activity_ts >= self.origin_dispatch_activity.get(origin_uid, 0.0):
                self.origin_dispatch_activity[origin_uid] = activity_ts
                creator = str(record.get("creator_session_id") or "")
                if creator:
                    self.origin_dispatch_creator[origin_uid] = creator

    def item_dispatch_sequence(self, item: _Item) -> list[str]:
        """Union origin_ref dispatches + item_links dispatches in time order."""

        ids = list(self.origin_history_ids.get(item.uid, []))
        seen = set(ids)
        for ref in item.dispatch_ids:
            if ref and ref not in seen:
                ids.append(ref)
                seen.add(ref)

        def sort_key(dispatch_id: str) -> tuple[int, float, int]:
            record = self.history.get(dispatch_id)
            if record is not None:
                return (0, float(record.get("started_at") or 0.0), int(record.get("order") or 0))
            info = self.dispatch_records.get(dispatch_id)
            if info is not None:
                return (1, float(info.get("activity_ts") or 0.0), 10**6)
            return (2, 0.0, 10**6)

        ids.sort(key=sort_key)
        return ids

    def item_round_stats(self, item: _Item) -> tuple[list[str], list[str], float]:
        seq = self.item_dispatch_sequence(item)
        settled = [did for did in seq if did in self.history and self.history[did].get("settled")]
        latest_completed = max(
            [float(self.history[did].get("completed_at") or 0.0) for did in settled] + [0.0]
        )
        return seq, settled, latest_completed

    def session_rework(
        self, session_id: str, dispatch_round: int, worker_started: float
    ) -> Optional[tuple[float, int]]:
        """Detect worker_done followed by a newer user instruction in one session."""

        if not session_id:
            return None
        done_times = sorted(
            ts for ts in self.done_times_by_session.get(session_id, []) if ts and ts <= self.now
        )
        if not done_times:
            return None
        last_done = done_times[-1]
        user_times = [
            ts for ts in self.user_times_by_session.get(session_id, []) if last_done < ts <= self.now
        ]
        if not user_times:
            return None
        new_instruction = max(user_times)
        round_started = max(float(worker_started or 0.0), float(new_instruction))
        round_index = max(int(dispatch_round or 1), len(done_times) + 1)
        return round_started, round_index

    def item_activity_ts(self, item: _Item) -> float:
        latest = max(
            item.last_activity_at or 0.0,
            item.updated_at or 0.0,
            self.chat_activity.get(item.chat_id, 0.0),
            self.origin_dispatch_activity.get(item.uid, 0.0),
        )
        for dispatch_id in item.dispatch_ids:
            record = self.dispatch_records.get(dispatch_id)
            if record:
                latest = max(latest, float(record.get("activity_ts") or 0.0))
        return latest

    def item_creator_session(self, item: _Item) -> str:
        creator = self.origin_dispatch_creator.get(item.uid, "")
        if creator:
            return creator
        for dispatch_id in item.dispatch_ids:
            record = self.dispatch_records.get(dispatch_id)
            if record and record.get("creator_session_id"):
                return str(record["creator_session_id"])
        return ""

    def register(self, task: TaskItem, extra: Iterable[Optional[str]] = ()) -> None:
        candidates: list[Optional[str]] = [
            task.id,
            task.item_uid,
            task.dispatch_id,
            f"bot-item:{task.item_uid}" if task.item_uid else None,
            f"item:{task.item_uid}" if task.item_uid else None,
            str(task.item_number) if task.item_number is not None else None,
            f"item:{task.item_number}" if task.item_number is not None else None,
            *extra,
        ]
        for candidate in candidates:
            if candidate:
                self.alias_map.setdefault(str(candidate), task)

    def worker_session(self, worker: _Worker) -> Optional[SessionInfo]:
        return self.sessions.get(worker.assignee_session_id) if worker.assignee_session_id else None

    def bind_task_session(self, task: TaskItem, session: Optional[SessionInfo]) -> None:
        if session is None:
            return
        self.task_sessions[task.id] = session
        task.last_progress_at = float(session.last_progress_at or 0.0)

    def find_worker_for_item(self, item: _Item) -> Optional[_Worker]:
        for dispatch_id in item.dispatch_ids:
            worker = self.workers_by_dispatch.get(dispatch_id)
            if worker is not None and worker.dispatch_id not in self.consumed_workers:
                return worker
        for worker in self.workers:
            if worker.dispatch_id in self.consumed_workers:
                continue
            if worker.origin_item_uid == item.uid:
                return worker
        return None


class Collector:
    """Collects one :class:`Snapshot` using read-only queries and JSON files."""

    def __init__(
        self,
        *,
        bots_dir: Optional[Path | str] = None,
        bot_items_db: Optional[Path | str] = None,
        orchestration_db: Optional[Path | str] = None,
        session_db: Optional[Path | str] = None,
        opencode_config: Optional[Path | str] = None,
        codex_config: Optional[Path | str] = None,
        progress_dir: Optional[Path | str] = None,
        logs_dir: Optional[Path | str] = None,
        duration_profile_path: Optional[Path | str] = None,
        opencode_db: Optional[Path | str] = None,
        step_stuck_config: Optional[dict[str, Any]] = None,
        stall_threshold: float = STALL_THRESHOLD_SEC,
        done_grace_seconds: float = DONE_GRACE_SEC,
        now_func: Callable[[], float] = time.time,
        orca_cli: str = "orca",
        cli_timeout: float = 4.0,
        logger_: Optional[logging.Logger] = None,
    ) -> None:
        self._lock = threading.RLock()
        appdata = Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming"))
        appdata_orca = appdata / "orca"
        local_state = local_state_dir()
        home = Path.home()

        self.bots_dir = Path(bots_dir) if bots_dir is not None else home / ".orca" / "bots"
        self.bot_items_db = Path(bot_items_db) if bot_items_db is not None else appdata_orca / "bot-items.sqlite"
        self.orchestration_db = (
            Path(orchestration_db) if orchestration_db is not None else appdata_orca / "orchestration.db"
        )
        self.session_db = (
            Path(session_db) if session_db is not None else appdata_orca / "agent-session-domain.db"
        )
        self.opencode_config = (
            Path(opencode_config) if opencode_config is not None else home / ".config" / "opencode" / "opencode.json"
        )
        self.codex_config = Path(codex_config) if codex_config is not None else home / ".codex" / "config.toml"
        env_progress = os.environ.get("ORCA_PROGRESS_DIR")
        if progress_dir is not None:
            self.progress_dir = Path(progress_dir)
        elif env_progress:
            self.progress_dir = Path(env_progress)
        else:
            self.progress_dir = local_state / "progress"
        self.logs_dir = Path(logs_dir) if logs_dir is not None else local_state / "logs"
        self.stall_threshold = float(stall_threshold)
        self.done_grace_seconds = float(done_grace_seconds)
        self.now_func = now_func
        self.orca_cli = orca_cli
        self.cli_timeout = float(cli_timeout)
        self.log = logger_ or logger
        # Local duration-profile store (writes only the tray's own JSON file).
        self.duration_profile_path = (
            Path(duration_profile_path) if duration_profile_path is not None else None
        )
        self.profile_store = DurationProfileStore(path=self.duration_profile_path, logger=self.log)
        # Optional OpenCode enhanced source: disabled when the DB is absent.
        if opencode_db is not None:
            candidate = Path(opencode_db)
        else:
            candidate = home / ".local" / "share" / "opencode" / "opencode.db"
        try:
            self.opencode_db: Optional[Path] = candidate if candidate.exists() else None
        except OSError:
            self.opencode_db = None
        # Step extraction caches (bounded memory, truncated strings only).
        self._step_cache: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._max_step_cache = 64
        self._opencode_last_check: dict[str, float] = {}
        self._opencode_call_times: list[float] = []
        self._opencode_min_interval = 15.0
        self._opencode_global_per_minute = 4
        self._percent_high_water: dict[str, float] = {}
        self._stage_tracker = WorkflowStageTracker()
        self._stuck_config = dict(step_stuck_config or {})
        self._opencode_sql_count = 0
        # v1.5 lightweight blackboard cache (bounded, RLock-protected).
        self._blackboard_cache: "OrderedDict[tuple[str, int, int], dict[str, Any]]" = OrderedDict()
        self._max_blackboard_cache = 32
        self._blackboard_read_bytes = 16 * 1024
        self._blackboard_read_lines = 120

    def _open_ro(self, path: Path) -> sqlite3.Connection:
        """Open via the module-level ``_connect_ro`` (keeps trace patching)."""

        return _connect_ro(path)

    def _resolve_cli(self) -> Optional[str]:
        try:
            return resolve_orca_cli(self.orca_cli)
        except Exception:
            return None

    def _detect_orca(self, cli_path: Optional[str]) -> bool:
        """Return True when any local Orca installation footprint exists."""

        if cli_path:
            return True
        candidates = (
            self.bots_dir,
            self.bots_dir.parent,
            self.bot_items_db,
            self.bot_items_db.parent,
            self.orchestration_db,
            self.session_db,
        )
        for candidate in candidates:
            try:
                if candidate.exists():
                    return True
            except OSError:
                continue
        return False

    # -- public API ---------------------------------------------------------

    def collect(self) -> Snapshot:
        """Serialize collection/cache access across poller and probe threads."""

        with self._lock:
            return self._collect_locked()

    def _collect_locked(self) -> Snapshot:
        started_perf = time.perf_counter()
        now = float(self.now_func())
        cli_path = self._resolve_cli()
        if not self._detect_orca(cli_path):
            return Snapshot(
                tasks=[],
                needs_you=[],
                refreshed_at=now,
                source="not_found",
                errors=[],
                read_duration_ms=(time.perf_counter() - started_perf) * 1000.0,
                orca_detected=False,
            )
        errors: list[str] = []
        bot_names = self._load_bot_names(errors)
        progress_entries = self._read_progress_entries(now, errors)

        items: list[_Item] = []
        workers: list[_Worker] = []
        chat_owner_map: dict[str, str] = {}
        origin_meta: dict[str, tuple[str, str, Optional[int]]] = {}
        completion_events: list[tuple[str, str, float]] = []
        worker_completion_events: list[tuple[str, str, float]] = []
        item_meta: dict[str, dict[str, Any]] = {}
        dispatch_info: dict[str, dict[str, Any]] = {}
        dispatch_fallbacks: dict[str, dict[str, Any]] = {}
        dispatch_history: dict[str, dict[str, Any]] = {}
        session_worker_done_times: dict[str, list[float]] = {}
        session_user_instruction_times: dict[str, list[float]] = {}
        chat_activity_map: dict[str, float] = {}
        settled_session_ids: set[str] = set()
        worker_done_dispatch_ids: set[str] = set()
        worker_done_session_ids: set[str] = set()
        worker_done_live_sessions: set[str] = set()
        ghost_sessions: set[str] = set()
        item_owner_by_uid: dict[str, str] = {}
        message_recipients: dict[str, str] = {}
        dispatch_subjects: dict[str, str] = {}
        candidate_message_ids: set[str] = set()
        sqlite_items_ok = False
        sqlite_workers_ok = False
        used_cli = False
        items_bundle: Optional[BotItemsBundle] = None

        with contextlib.ExitStack() as stack:
            # --- Bot items (single read-only connection, merged read) ----
            if self.bot_items_db.exists():
                items_conn: Optional[sqlite3.Connection] = None
                try:
                    items_conn = self._open_ro(self.bot_items_db)
                except (sqlite3.Error, OSError) as exc:
                    errors.append(f"bot-items.sqlite unreadable: {exc}")
                if items_conn is not None:
                    stack.callback(items_conn.close)
                    try:
                        items_bundle = collect_bot_items_bundle(items_conn, bot_names)
                        items = items_bundle.items
                        chat_owner_map = items_bundle.chat_owner_map
                        item_owner_by_uid = items_bundle.item_owners
                        item_meta = items_bundle.item_meta
                        sqlite_items_ok = True
                    except sqlite3.Error as exc:
                        errors.append(f"bot-items.sqlite unreadable: {exc}")
                        items = []
                        chat_owner_map = {}
                        item_owner_by_uid = {}
                        item_meta = {}
                        items_bundle = None
            elif bot_names:
                errors.append(f"bot-items.sqlite not found: {self.bot_items_db}")
            else:
                # Fresh Orca install with no bots/items yet: treat as empty, no CLI spam.
                sqlite_items_ok = True

            for item in items:
                if item.status == "waiting":
                    candidate_message_ids.update(
                        extract_message_ids(
                            " ".join((item.wait_note, item.latest_note, item.recent_comment))
                        )
                    )

            # --- Active worker dispatches (single orchestration connection, one projection) ---
            if self.orchestration_db.exists():
                orch_conn: Optional[sqlite3.Connection] = None
                try:
                    orch_conn = self._open_ro(self.orchestration_db)
                except (sqlite3.Error, OSError) as exc:
                    errors.append(f"orchestration.db unreadable: {exc}")
                if orch_conn is not None:
                    try:
                        projection = fetch_orchestration_projection(orch_conn)
                        if candidate_message_ids:
                            try:
                                message_recipients = collect_message_recipients(
                                    orch_conn,
                                    candidate_message_ids,
                                    bot_names,
                                    chat_owner_map,
                                    item_owner_by_uid,
                                    dc_map=projection.dc_map,
                                    dcs_by_run=projection.dcs_by_run,
                                )
                            except sqlite3.Error:
                                message_recipients = {}
                        raw_workers = active_workers_from_projection(
                            projection, self._resolve_executor, self._is_active_worker
                        )
                        try:
                            dispatch_subjects = collect_dispatch_subjects(orch_conn)
                        except sqlite3.Error:
                            dispatch_subjects = {}
                        guard = collect_worker_guard_data(
                            orch_conn, projection, self._is_active_worker
                        )
                        try:
                            dispatch_info = dispatch_activity_from_projection(projection)
                        except sqlite3.Error:
                            dispatch_info = {}
                        settled_session_ids = guard["settled_session_ids"]
                        worker_done_dispatch_ids = guard["worker_done_dispatch_ids"]
                        worker_done_session_ids = guard["worker_done_session_ids"]
                        worker_done_live_sessions = guard["worker_done_live_sessions"]
                        session_worker_done_times = guard.get("session_worker_done_times", {}) or {}
                        try:
                            dispatch_history = dispatch_history_from_projection(
                                projection,
                                worker_done_dispatch_ids=worker_done_dispatch_ids,
                            )
                        except sqlite3.Error:
                            dispatch_history = {}
                        active_ids = {w.dispatch_id for w in raw_workers}
                        workers, ghost_sessions = filter_ghost_workers(
                            raw_workers,
                            worker_done_dispatch_ids=worker_done_dispatch_ids,
                            worker_done_session_ids=worker_done_session_ids,
                            item_meta=item_meta,
                            active_ids=active_ids,
                        )
                        open_owner_map = {item.uid: item.owner_bot for item in items}
                        try:
                            worker_completion_events.extend(
                                succeeded_worker_completions_from_projection(
                                    projection, bot_names, chat_owner_map, open_owner_map
                                )
                            )
                        except sqlite3.Error:
                            pass
                        sqlite_workers_ok = True
                        # Dispatch-side fallbacks built in-memory from the worker rows
                        # already loaded (+ at most one batched terminal_tail query).
                        dispatch_fallbacks = build_dispatch_fallbacks(
                            self, orch_conn, workers, now
                        )
                    finally:
                        orch_conn.close()
            elif bot_names:
                errors.append(f"orchestration.db not found: {self.orchestration_db}")
            else:
                sqlite_workers_ok = True

            # --- Pure-direct done items (skip items that ever dispatched a Worker) ---
            dispatched_item_uids = {
                uid for uid, meta in item_meta.items() if meta.get("dispatch_ids")
            }
            dispatched_item_uids.update(
                str(record.get("origin_item_uid"))
                for record in dispatch_history.values()
                if record.get("origin_item_uid")
            )
            if items_bundle is not None:
                try:
                    completion_events.extend(
                        done_item_completions_from_bundle(
                            items_bundle, bot_names, dispatched_item_uids=dispatched_item_uids
                        )
                    )
                except sqlite3.Error as exc:
                    errors.append(f"bot-items.sqlite unreadable: {exc}")
            completion_events.extend(worker_completion_events)

            # --- Update the local EMA profile only when there are new samples ---
            self._record_completion_samples(completion_events)

            # --- CLI fallback only when a SQLite database is missing/unreadable ---
            if not (sqlite_items_ok and sqlite_workers_ok) and cli_path:
                used_cli = True
                cli = self._collect_cli_fallback(now, cli_path)
                errors.extend(cli["errors"])
                bot_names.update(cli["bot_names"])
                if not sqlite_items_ok:
                    items = cli["items"]
                    chat_owner_map = {}
                if not sqlite_workers_ok:
                    workers = cli["workers"]

            # --- Closed origin item metadata for standalone worker bot inference ---
            open_uids = {item.uid for item in items}
            missing_origin_uids = {
                w.origin_item_uid
                for w in workers
                if w.origin_item_uid and w.origin_item_uid not in open_uids
            }
            if missing_origin_uids and items_bundle is not None:
                try:
                    origin_meta = items_bundle.origin_meta_for(missing_origin_uids)
                except sqlite3.Error:
                    pass

            # --- Session journal activity/stage (read-only SQLite) ---
            # Idle snapshots (no items, no active workers) skip the journal entirely:
            # zero journal queries while nothing is running.
            sessions: dict[str, SessionInfo] = {}
            live_sessions: list[LiveWorkSession] = []
            bot_live_sessions: list[BotLiveSession] = []
            live_ids: list[str] = []
            open_bot_records: Optional[dict[str, dict[str, Any]]] = None
            wanted_sessions = [w.assignee_session_id for w in workers if w.assignee_session_id]
            item_chat_ids = sorted({item.chat_id for item in items if item.chat_id})
            if self.session_db.exists() and (items or workers or bot_names):
                try:
                    conn = self._open_ro(self.session_db)
                    try:
                        if items or workers:
                            live_ids, open_bot_records = collect_session_live_candidates(conn)
                            batch_ids = list(
                                dict.fromkeys(
                                    [
                                        *[sid for sid in wanted_sessions if sid],
                                        *item_chat_ids,
                                        *live_ids,
                                    ]
                                )
                            )
                            provider_activity = collect_provider_activity_max(conn, batch_ids)
                            for sid in dict.fromkeys(wanted_sessions):
                                info = collect_session_info(
                                    self, conn, sid, now, provider_activity=provider_activity
                                )
                                sessions[sid] = attach_opencode_step(self, conn, info, now, errors)
                            if item_chat_ids:
                                try:
                                    chat_activity_map.update(
                                        collect_chat_activities(
                                            conn, item_chat_ids, provider_activity=provider_activity
                                        )
                                    )
                                except sqlite3.Error:
                                    pass
                            # live_work sessions not tied to an active worker are collected below
                            relevant_sessions = {
                                sid
                                for sid in [*wanted_sessions, *live_ids]
                                if sid
                            }
                            try:
                                session_user_instruction_times = collect_user_instruction_times(
                                    conn, relevant_sessions
                                )
                            except sqlite3.Error:
                                session_user_instruction_times = {}
                            covered = set(wanted_sessions)
                            excluded_live_sessions = (
                                settled_session_ids | worker_done_live_sessions | ghost_sessions
                            )
                            for sid in live_ids:
                                if sid in covered or sid in excluded_live_sessions:
                                    continue
                                info = collect_session_info(
                                    self, conn, sid, now, provider_activity=provider_activity
                                )
                                info = attach_opencode_step(self, conn, info, now, errors)
                                title = collect_session_title(conn, sid) or "Orca 会话后台任务"
                                live_sessions.append(
                                    LiveWorkSession(
                                        session_id=sid,
                                        last_activity_at=info.last_activity_at,
                                        stage=info.stage or "后台会话运行中…",
                                        title=title,
                                        last_progress_at=info.last_progress_at,
                                        retry=info.retry,
                                        step=info.step,
                                    )
                                )
                        bot_live_sessions = collect_bot_live_sessions(
                            self,
                            conn,
                            bot_names,
                            now,
                            errors,
                            open_records=open_bot_records,
                            extra_session_ids=live_ids,
                        )
                    finally:
                        conn.close()
                except (sqlite3.Error, OSError, KeyError) as exc:
                    errors.append(f"agent-session-domain.db unreadable: {exc}")
            elif wanted_sessions and not self.session_db.exists():
                errors.append(f"agent-session-domain.db not found: {self.session_db}")

            if used_cli and sqlite_items_ok:
                source = "sqlite+cli"
            elif used_cli and not sqlite_items_ok and not sqlite_workers_ok:
                source = "cli" if (items or workers) else "none"
            elif used_cli:
                source = "sqlite+cli"
            elif sqlite_items_ok and sqlite_workers_ok:
                source = "sqlite"
            else:
                source = "none"

            snapshot = self._assemble(
                now=now,
                items=items,
                workers=workers,
                sessions=sessions,
                live_sessions=live_sessions,
                bot_live_sessions=bot_live_sessions,
                progress_entries=progress_entries,
                bot_names=bot_names,
                origin_meta=origin_meta,
                chat_owner_map=chat_owner_map,
                dispatch_info=dispatch_info,
                dispatch_fallbacks=dispatch_fallbacks,
                dispatch_history=dispatch_history,
                session_worker_done_times=session_worker_done_times,
                session_user_instruction_times=session_user_instruction_times,
                chat_activity_map=chat_activity_map,
                message_recipients=message_recipients,
                dispatch_subjects=dispatch_subjects,
                source=source,
                errors=errors,
                started_perf=started_perf,
            )
            return snapshot

    # -- bot registry & model configs --------------------------------------

    def _load_bot_names(self, errors: Optional[list[str]] = None) -> dict[str, str]:
        names: dict[str, str] = {}
        if not self.bots_dir.is_dir():
            # Fresh Orca installs often have no bots yet; stay quiet.
            return names
        try:
            entries = sorted(self.bots_dir.iterdir())
        except OSError as exc:
            if errors is not None:
                errors.append(f"bots dir unreadable: {exc}")
            return names
        for entry in entries:
            bot_json = entry / "bot.json"
            if not bot_json.is_file():
                continue
            try:
                payload = json.loads(bot_json.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            bot_id = str(payload.get("id") or "").strip()
            name = _clean_space(payload.get("name"))
            if bot_id and name:
                names[bot_id] = name
        return names

    def _read_opencode_model(self) -> Optional[str]:
        try:
            payload = json.loads(self.opencode_config.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if isinstance(payload, dict):
            model = payload.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
        return None

    def _read_codex_model(self) -> Optional[str]:
        try:
            text = self.codex_config.read_text(encoding="utf-8-sig")
        except OSError:
            return None
        match = re.search(r'^\s*model\s*=\s*["\']([^"\']+)["\']', text, flags=re.MULTILINE)
        return match.group(1).strip() if match else None

    def _resolve_executor(self, start_options: Any) -> tuple[str, str]:
        options = _safe_json(start_options)
        if not isinstance(options, dict):
            options = {}
        launch = options.get("launch") if isinstance(options.get("launch"), dict) else {}
        effective = launch.get("effective") if isinstance(launch.get("effective"), dict) else {}
        requested = launch.get("requested") if isinstance(launch.get("requested"), dict) else {}
        runtime = options.get("runtime") if isinstance(options.get("runtime"), dict) else {}

        agent = (
            effective.get("agent")
            or requested.get("agent")
            or runtime.get("agent")
            or options.get("agent")
            or ""
        )
        agent = str(agent).strip().lower()
        model = (
            effective.get("model")
            or runtime.get("model")
            or requested.get("model")
            or options.get("model")
        )
        model = str(model).strip() if isinstance(model, str) and model.strip() else None
        if not agent and not model:
            return "Worker", "other"

        if agent in ("opencode", "open-code", "opencode-go"):
            if model is None:
                model = self._read_opencode_model()
            label = friendly_model_label("opencode", model)
        elif agent == "codex" or "codex" in agent:
            if model is None:
                model = self._read_codex_model()
            label = friendly_model_label("codex", model)
        elif "antigravity" in agent or "gemini" in agent or agent == "agy":
            label = "Gemini"
        elif "claude" in agent:
            label = "Claude"
        else:
            label = friendly_model_label(agent, model)
        kind = classify_executor_label(label)
        if kind == "other" and agent == "opencode":
            kind = "other"
        return label, kind

    def _record_completion_samples(self, events: list[tuple[str, str, float]]) -> int:
        if not events:
            return 0
        added = 0
        for task_id, category, duration in events:
            if self.profile_store.record_completion(task_id, category, duration, persist=False):
                added += 1
        if added:
            if self.profile_store.save():
                self.log.info(
                    "耗时画像更新: 新增 %d 个完工样本 (%s)", added, self.profile_store.summary()
                )
        return added

    # -- compatibility wrappers around split modules -----------------------

    @staticmethod
    def _is_active_worker(wd_state: str, dc_status: str, completed_at: Any) -> bool:
        state = (wd_state or "").strip().lower()
        dc = (dc_status or "").strip().lower()
        if state in ACTIVE_WD_STATES:
            return True
        if dc in ACTIVE_DC_STATUSES and state not in TERMINAL_WORKER_STATES and not completed_at:
            return True
        return False

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
        return set(_cached_columns(conn, table))

    def _classify_step_stuck(self, silent_seconds: float, step_state: str, command: str = "") -> str:
        return classify_stuck_level(silent_seconds, step_state, command, self._stuck_config or None)

    @staticmethod
    def _empty_step_pack() -> dict[str, Any]:
        return empty_step_pack()

    def _fields_from_step(
        self, info: StepInfo, now: float, *, command: str = "", base_at: Optional[float] = None
    ) -> dict[str, Any]:
        return fields_from_step(self, info, now, command=command, base_at=base_at)

    def _cached_step_pack(self, cached: dict[str, Any], now: float) -> dict[str, Any]:
        return cached_step_pack(self, cached, now)

    def _collect_step_info(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        now: Optional[float] = None,
        errors: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        return collect_step_info(self, conn, session_id, now, errors)

    def _store_step_cache(self, session_id: str, entry: dict[str, Any]) -> None:
        store_step_cache(self, session_id, entry)

    def _build_dispatch_fallbacks(
        self,
        conn: Optional[sqlite3.Connection],
        workers: Sequence[_Worker],
        now: float,
    ) -> dict[str, dict[str, Any]]:
        return build_dispatch_fallbacks(self, conn, workers, now)

    def _collect_session_provider(
        self, conn: sqlite3.Connection, session_id: str
    ) -> tuple[str, str]:
        return collect_session_provider(self, conn, session_id)

    def _opencode_throttled(self, native_id: str, now: float) -> bool:
        return opencode_throttled(self, native_id, now)

    def _collect_opencode_step(
        self,
        native_id: str,
        now: float,
        errors: Optional[list[str]] = None,
    ) -> Optional[dict[str, Any]]:
        return collect_opencode_step(self, native_id, now, errors)

    def _collect_session_info(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        now: Optional[float] = None,
        provider_activity: Optional[dict[str, float]] = None,
    ) -> SessionInfo:
        return collect_session_info(self, conn, session_id, now, provider_activity)

    def _attach_opencode_step(
        self,
        conn: sqlite3.Connection,
        info: SessionInfo,
        now: float,
        errors: Optional[list[str]] = None,
    ) -> SessionInfo:
        return attach_opencode_step(self, conn, info, now, errors)

    def _collect_session_live_candidates(
        self, conn: sqlite3.Connection
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        return collect_session_live_candidates(conn)

    def _collect_bot_live_sessions(
        self,
        conn: sqlite3.Connection,
        bot_names: dict[str, str],
        now: float,
        errors: Optional[list[str]] = None,
        *,
        open_records: Optional[dict[str, dict[str, Any]]] = None,
        extra_session_ids: Optional[Iterable[str]] = None,
    ) -> list[BotLiveSession]:
        return collect_bot_live_sessions(
            self,
            conn,
            bot_names,
            now,
            errors,
            open_records=open_records,
            extra_session_ids=extra_session_ids,
        )

    def _collect_session_title(self, conn: sqlite3.Connection, session_id: str) -> str:
        return collect_session_title(conn, session_id)

    @staticmethod
    def _title_from_user_message(payload_json: Any) -> str:
        return title_from_user_message(payload_json)

    # -- progress/*.json ----------------------------------------------------

    def _read_progress_entries(self, now: float, errors: list[str]) -> list[ProgressEntry]:
        directory = self.progress_dir
        if not directory.is_dir():
            return []
        entries: list[ProgressEntry] = []
        try:
            files = sorted(directory.glob("*.json"))
        except OSError as exc:
            errors.append(f"progress dir unreadable: {exc}")
            return []
        for path in files:
            try:
                raw = path.read_text(encoding="utf-8-sig")
                data = json.loads(raw)
            except (OSError, ValueError) as exc:
                errors.append(f"progress file invalid: {path.name}: {exc}")
                continue
            if not isinstance(data, dict):
                errors.append(f"progress file invalid: {path.name}: root is not an object")
                continue
            entry_id = str(data.get("id") or "").strip() or path.stem
            title = _clean_space(data.get("title"))
            if not entry_id and not title:
                errors.append(f"progress file skipped: {path.name}: missing id/title")
                continue
            if not title:
                title = f"本地进度 {entry_id}"
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = now
            updated_at = parse_timestamp(data.get("updated_at")) or mtime
            started_at = parse_timestamp(data.get("started_at")) or updated_at
            percent: Optional[float] = None
            raw_percent = data.get("percent")
            if raw_percent is not None and raw_percent != "":
                try:
                    value = float(raw_percent)
                    if math.isfinite(value):
                        percent = max(0.0, min(100.0, value))
                except (TypeError, ValueError):
                    percent = None
            eta_seconds: Optional[float] = None
            raw_eta = data.get("eta_seconds")
            if raw_eta is not None and raw_eta != "":
                try:
                    eta_value = float(raw_eta)
                    if math.isfinite(eta_value) and eta_value >= 0:
                        eta_seconds = eta_value
                except (TypeError, ValueError):
                    eta_seconds = None
            status = str(data.get("status") or "running").strip().lower()
            completed = status in ("done", "completed")
            if completed and now - updated_at > self.done_grace_seconds:
                continue
            extra = parse_progress_payload_fields(data)
            entries.append(
                ProgressEntry(
                    id=entry_id,
                    title=title,
                    bot=_clean_space(data.get("bot")) or "本地任务",
                    executor=(str(data.get("executor")).strip() if data.get("executor") else None),
                    percent=percent,
                    eta_seconds=eta_seconds,
                    stage=_clean_space(data.get("stage")),
                    updated_at=updated_at,
                    started_at=started_at,
                    status=status,
                    source_file=path.name,
                    step_done=extra.get("step_done"),
                    step_total=extra.get("step_total"),
                    step_unit=extra.get("step_unit", ""),
                    step_checklist=list(extra.get("step_checklist") or []),
                    size_tier=extra.get("size_tier", ""),
                    eta_workload_type=extra.get("eta_workload_type", ""),
                    heartbeat_at=extra.get("heartbeat_at"),
                    workspace_dir=extra.get("workspace_dir", ""),
                )
            )
        return entries

    # -- CLI fallback (hidden subprocesses) --------------------------------

    def _run_cli_json(
        self, args: Sequence[str], errors: list[str], cli_path: Optional[str] = None
    ) -> Optional[Any]:
        executable = cli_path or self._resolve_cli()
        if not executable:
            return None
        command = [executable, *args]
        try:
            completed = run_hidden(command, timeout=self.cli_timeout)
        except Exception as exc:
            errors.append(f"CLI fallback failed ({' '.join(args)}): {exc}")
            return None
        stdout = (completed.stdout or "").strip()
        if completed.returncode != 0:
            detail = (completed.stderr or stdout or "").strip()[:200]
            errors.append(f"CLI fallback rc={completed.returncode} ({' '.join(args)}): {detail}")
            return None
        try:
            return json.loads(stdout.lstrip("\ufeff"))
        except ValueError as exc:
            errors.append(f"CLI fallback invalid JSON ({' '.join(args)}): {exc}")
            return None

    def _collect_cli_fallback(self, now: float, cli_path: Optional[str] = None) -> dict[str, Any]:
        errors: list[str] = []
        items: list[_Item] = []
        workers: list[_Worker] = []
        bot_names: dict[str, str] = {}
        if not cli_path:
            cli_path = self._resolve_cli()
        if not cli_path:
            return {"items": items, "workers": workers, "bot_names": bot_names, "errors": errors}

        payload = self._run_cli_json(["bot", "item", "list", "--json"], errors, cli_path)
        if isinstance(payload, dict):
            result = payload.get("result") if isinstance(payload.get("result"), dict) else payload
            raw_items = result.get("items") if isinstance(result, dict) else None
            if isinstance(raw_items, list):
                for raw in raw_items:
                    if not isinstance(raw, dict):
                        continue
                    status = str(raw.get("status") or "").strip().lower()
                    if status == "in_progress":
                        status = "working"
                    if status not in ("working", "waiting", "needs_you"):
                        continue
                    owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
                    owner_id = str(owner.get("botId") or raw.get("botId") or raw.get("owner_bot_id") or "")
                    owner_name = _clean_space(owner.get("name") or raw.get("botName") or "") or "Bot"
                    if owner_id and owner_name:
                        bot_names[owner_id] = owner_name
                    dispatch_ids: list[str] = []
                    for link in raw.get("links") or []:
                        if isinstance(link, dict) and str(link.get("kind") or "") == "dispatch" and link.get("ref"):
                            dispatch_ids.append(str(link["ref"]))
                    wait = raw.get("wait")
                    wait_note = ""
                    if isinstance(wait, dict):
                        wait_note = str(wait.get("note") or wait.get("text") or wait.get("summary") or "").strip()
                    elif isinstance(wait, str):
                        wait_note = wait.strip()
                    created = parse_timestamp(raw.get("createdAt") or raw.get("created_at")) or 0.0
                    last_activity = (
                        parse_timestamp(raw.get("lastActivityAt") or raw.get("last_activity_at"))
                        or parse_timestamp(raw.get("updatedAt") or raw.get("updated_at"))
                        or created
                    )
                    uid = str(raw.get("uid") or raw.get("id") or "")
                    if not uid:
                        continue
                    items.append(
                        _Item(
                            uid=uid,
                            number=raw.get("number"),
                            owner_bot_id=owner_id,
                            owner_bot=owner_name,
                            title=_clean_space(raw.get("title")) or f"任务 #{raw.get('number') or ''}".strip(),
                            status=status,
                            last_activity_at=last_activity or now,
                            created_at=created or last_activity or now,
                            updated_at=last_activity or created or now,
                            dispatch_ids=dispatch_ids,
                            wait_note=wait_note,
                            chat_id=str((raw.get("chat") or {}).get("id") if isinstance(raw.get("chat"), dict) else ""),
                        )
                    )

        payload_wt = self._run_cli_json(["worktree", "ps", "--since", "24h", "--json"], errors, cli_path)
        if isinstance(payload_wt, dict):
            result = payload_wt.get("result") if isinstance(payload_wt.get("result"), dict) else payload_wt
            worktrees = result.get("worktrees") if isinstance(result, dict) else None
            if isinstance(worktrees, list):
                for wt in worktrees:
                    if not isinstance(wt, dict):
                        continue
                    bot_name = _clean_space(wt.get("bot") or wt.get("displayName") or "Worker") or "Worker"
                    for agent in wt.get("agents") or []:
                        if not isinstance(agent, dict):
                            continue
                        state = str(agent.get("state") or agent.get("status") or "").strip().lower()
                        if state == "done":
                            # CLI fallback: completed sessions must never look like working ghosts.
                            continue
                        if looks_like_completion_text(
                            agent.get("lastAssistantMessage")
                            or agent.get("last_assistant_message")
                            or agent.get("lastMessage")
                            or agent.get("lastOutput")
                            or agent.get("preview")
                        ):
                            continue
                        if state not in ("working", "running", "busy", "active", "in_progress", "ready"):
                            continue
                        session_id = str(
                            agent.get("orcaSessionId")
                            or str(agent.get("address") or "").replace("orca_session_id:", "")
                            or ""
                        )
                        dispatch_id = str(
                            agent.get("dispatchId") or agent.get("paneKey") or agent.get("id") or session_id
                        )
                        if not dispatch_id:
                            continue
                        started = (
                            parse_timestamp(agent.get("startedAt") or agent.get("createdAt"))
                            or parse_timestamp(wt.get("lastActivityAt"))
                            or now
                        )
                        last_activity = (
                            parse_timestamp(agent.get("lastActivityAt") or wt.get("lastActivityAt")) or started
                        )
                        title = _clean_space(
                            agent.get("taskTitle") or agent.get("title") or agent.get("displayName")
                        ) or f"{bot_name} · 活跃会话"
                        executor, kind = self._resolve_executor(
                            {
                                "agent": agent.get("agent") or agent.get("agentId"),
                                "launch": {"effective": {"model": agent.get("model")}},
                            }
                        )
                        workers.append(
                            _Worker(
                                dispatch_id=dispatch_id,
                                state="ready",
                                dc_status="running",
                                title=clean_task_title(title),
                                assignee_session_id=session_id,
                                started_at=started,
                                progress_updated_ts=last_activity,
                                executor=executor,
                                executor_kind=kind,
                            )
                        )
        return {"items": items, "workers": workers, "bot_names": bot_names, "errors": errors}

    # -- merge, overlay, stall detection (split sub-methods) ---------------

    def _worker_display_title(
        self,
        worker: _Worker,
        origin_meta: dict[str, tuple[str, str, Optional[int]]],
        dispatch_subjects: dict[str, str],
    ) -> str:
        return worker_display_title(worker, origin_meta, dispatch_subjects)

    def _filter_ghost_workers(
        self,
        workers: list[_Worker],
        *,
        worker_done_dispatch_ids: set[str],
        worker_done_session_ids: set[str],
        item_meta: dict[str, dict[str, Any]],
        active_ids: set[str],
    ) -> tuple[list[_Worker], set[str]]:
        return filter_ghost_workers(
            workers,
            worker_done_dispatch_ids=worker_done_dispatch_ids,
            worker_done_session_ids=worker_done_session_ids,
            item_meta=item_meta,
            active_ids=active_ids,
        )

    def _fold_waiting_delegation_shadows(
        self,
        tasks: list[TaskItem],
        *,
        items: list[_Item],
        workers: list[_Worker],
        bot_names: dict[str, str],
        message_recipients: dict[str, str],
        chat_owner_map: dict[str, str],
    ) -> tuple[list[TaskItem], list[TaskItem]]:
        return fold_waiting_delegation_shadows(
            tasks,
            items=items,
            workers=workers,
            bot_names=bot_names,
            message_recipients=message_recipients,
            chat_owner_map=chat_owner_map,
        )

    def _overlay_progress(self, task: TaskItem, entry: ProgressEntry) -> None:
        overlay_progress(task, entry)

    def _infer_worker_bot(
        self,
        worker: _Worker,
        open_by_uid: dict[str, _Item],
        origin_meta: dict[str, tuple[str, str, Optional[int]]],
        chat_owner_map: dict[str, str],
        bot_names: dict[str, str],
    ) -> str:
        return infer_worker_bot(worker, open_by_uid, origin_meta, chat_owner_map, bot_names)

    def _assemble(
        self,
        *,
        now: float,
        items: list[_Item],
        workers: list[_Worker],
        sessions: dict[str, SessionInfo],
        live_sessions: list[LiveWorkSession],
        bot_live_sessions: Optional[list[BotLiveSession]] = None,
        progress_entries: list[ProgressEntry],
        bot_names: dict[str, str],
        origin_meta: dict[str, tuple[str, str, Optional[int]]],
        chat_owner_map: dict[str, str],
        dispatch_info: Optional[dict[str, dict[str, Any]]] = None,
        dispatch_fallbacks: Optional[dict[str, dict[str, Any]]] = None,
        dispatch_history: Optional[dict[str, dict[str, Any]]] = None,
        session_worker_done_times: Optional[dict[str, list[float]]] = None,
        session_user_instruction_times: Optional[dict[str, list[float]]] = None,
        chat_activity_map: Optional[dict[str, float]] = None,
        message_recipients: Optional[dict[str, str]] = None,
        dispatch_subjects: Optional[dict[str, str]] = None,
        source: str = "sqlite",
        errors: Optional[list[str]] = None,
        started_perf: float = 0.0,
    ) -> Snapshot:
        ctx = _AssembleContext(
            self,
            now=now,
            items=items,
            workers=workers,
            sessions=sessions,
            live_sessions=live_sessions,
            bot_live_sessions=bot_live_sessions,
            progress_entries=progress_entries,
            bot_names=bot_names,
            origin_meta=origin_meta,
            chat_owner_map=chat_owner_map,
            dispatch_info=dispatch_info,
            dispatch_fallbacks=dispatch_fallbacks,
            dispatch_history=dispatch_history,
            session_worker_done_times=session_worker_done_times,
            session_user_instruction_times=session_user_instruction_times,
            chat_activity_map=chat_activity_map,
            message_recipients=message_recipients,
            dispatch_subjects=dispatch_subjects,
            source=source,
            errors=errors,
            started_perf=started_perf,
        )
        self._assemble_bot_items(ctx)
        self._assemble_standalone_workers(ctx)
        self._assemble_bot_live_tasks(ctx)
        self._assemble_live_work_tasks(ctx)
        self._assemble_progress_tasks(ctx)
        self._assemble_apply_step_metadata(ctx)
        self._assemble_apply_v15_metadata(ctx)
        self._assemble_annotate_stalls(ctx)
        self._assemble_apply_eta(ctx)
        self._assemble_apply_workflow_stage(ctx)
        return self._assemble_finalize(ctx)

    # ---- Bot items: needs_you, working, waiting --------------------------

    def _assemble_bot_items(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        for item in ctx.items:
            if item.status == "needs_you":
                ctx.needs_raw.append(
                    (
                        item.last_activity_at,
                        int(item.number or 0),
                        NeedsYouItem(
                            title=item.title,
                            bot=item.owner_bot,
                            uid=item.uid,
                            number=item.number,
                            bot_id=item.owner_bot_id,
                        ),
                    )
                )
                continue
            if item.status not in ("working", "in_progress", "waiting"):
                continue
            is_waiting = item.status == "waiting"
            item_latest_activity = ctx.item_activity_ts(item)
            item_creator = ctx.item_creator_session(item)
            worker = ctx.find_worker_for_item(item)
            if worker is not None:
                ctx.consumed_workers.add(worker.dispatch_id)
                session = ctx.worker_session(worker)
                item_seq, _settled_ids, _latest_settled = ctx.item_round_stats(item)
                dispatch_round = (
                    item_seq.index(worker.dispatch_id) + 1
                    if worker.dispatch_id in item_seq
                    else 1
                )
                worker_started = float(
                    worker.started_at or item.created_at or item.last_activity_at or 0.0
                )
                rework_info = ctx.session_rework(
                    worker.assignee_session_id, dispatch_round, worker_started
                )
                if rework_info is not None:
                    round_started, round_index = rework_info
                else:
                    round_started, round_index = worker_started, max(1, dispatch_round)
                started = round_started
                item_created = float(item.created_at or 0.0)
                total_started = (
                    min(item_created, round_started) if item_created > 0 else round_started
                )
                last_activity = max(
                    session.last_activity_at if session else 0.0,
                    worker.progress_updated_ts,
                    item.last_activity_at,
                    item.updated_at,
                    item_latest_activity,
                    round_started,
                )
                updated = max(
                    session.last_activity_at if session else 0.0,
                    worker.progress_updated_ts,
                    item.updated_at,
                    item_latest_activity,
                    round_started,
                )
                probe_fields = {
                    "orca_session_id": worker.assignee_session_id or item.chat_id or "",
                    "item_chat_id": item.chat_id or "",
                    "creator_orca_session_id": worker.creator_session_id or item_creator,
                    "probe_dispatch_id": worker.dispatch_id,
                }
                round_fields = {
                    "round_index": round_index,
                    "round_started_at": round_started,
                    "total_started_at": total_started,
                    "is_rework": round_index >= 2,
                    "is_reviewing": False,
                }
                if is_waiting:
                    wait_summary = summarize_wait_note(item.wait_note or item.latest_note)
                    stage = wait_summary
                    if session and session.stage:
                        # Keep the wait note in front; append live worker activity when available.
                        stage = f"{wait_summary} · {session.stage}"
                    task = TaskItem(
                        id=item.uid,
                        title=item.title,
                        bot=item.owner_bot,
                        bot_id=item.owner_bot_id,
                        status=TaskStatus.WAITING,
                        executor=worker.executor,
                        executor_kind=worker.executor_kind,
                        percent=None,
                        stage=stage,
                        started_at=started,
                        updated_at=updated,
                        last_activity_at=last_activity,
                        dispatch_id=worker.dispatch_id,
                        item_uid=item.uid,
                        item_number=item.number,
                        wait_note=item.wait_note,
                        source="orca",
                        worker_active=True,
                        **probe_fields,
                        **round_fields,
                    )
                else:
                    stage = (session.stage if session and session.stage else "") or worker.progress_note or "执行中…"
                    task = TaskItem(
                        id=item.uid,
                        title=item.title,
                        bot=item.owner_bot,
                        bot_id=item.owner_bot_id,
                        status=TaskStatus.RUNNING,
                        executor=worker.executor,
                        executor_kind=worker.executor_kind,
                        percent=None,
                        stage=stage,
                        started_at=started,
                        updated_at=updated,
                        last_activity_at=last_activity,
                        dispatch_id=worker.dispatch_id,
                        item_uid=item.uid,
                        item_number=item.number,
                        source="orca",
                        worker_active=True,
                        **probe_fields,
                        **round_fields,
                    )
                ctx.register(task)
                ctx.bind_task_session(task, session)
                ctx.tasks.append(task)
                continue

            # No active worker linked to this Bot item.
            if is_waiting:
                wait_summary = summarize_wait_note(item.wait_note or item.latest_note)
                task = TaskItem(
                    id=item.uid,
                    title=item.title,
                    bot=item.owner_bot,
                    bot_id=item.owner_bot_id,
                    status=TaskStatus.WAITING,
                    executor="等待中",
                    executor_kind="waiting",
                    percent=None,
                    stage=wait_summary,
                    started_at=item.created_at or item.last_activity_at,
                    updated_at=item.updated_at or item.last_activity_at,
                    last_activity_at=item.last_activity_at or item.created_at,
                    dispatch_id=item.dispatch_ids[0] if item.dispatch_ids else None,
                    item_uid=item.uid,
                    item_number=item.number,
                    wait_note=item.wait_note,
                    source="orca",
                    worker_active=False,
                    orca_session_id=item.chat_id or "",
                    item_chat_id=item.chat_id or "",
                    creator_orca_session_id=item_creator,
                )
            else:
                item_seq, settled_ids, latest_settled = ctx.item_round_stats(item)
                item_created = float(item.created_at or 0.0)
                is_review_item = (
                    item.status in ("working", "in_progress")
                    and bool(settled_ids)
                    and latest_settled > 0.0
                )
                if is_review_item:
                    # Worker already handed in; Coordinator is verifying only.
                    round_started = min(now, float(latest_settled))
                    round_index = max(1, len(settled_ids))
                    total_started = (
                        min(item_created, round_started) if item_created > 0 else round_started
                    )
                    working_last_activity = max(item_latest_activity, round_started)
                    review_note = _clean_space(item.latest_note)
                    if review_note:
                        stage = review_note if len(review_note) <= 80 else review_note[:79].rstrip() + "…"
                    else:
                        stage = "Worker 已交卷，验收核查中…"
                    task = TaskItem(
                        id=item.uid,
                        title=item.title,
                        bot=item.owner_bot,
                        bot_id=item.owner_bot_id,
                        status=TaskStatus.RUNNING,
                        executor="验收核查",
                        executor_kind="review",
                        percent=None,
                        stage=stage,
                        started_at=round_started,
                        round_started_at=round_started,
                        total_started_at=total_started,
                        round_index=round_index,
                        is_rework=round_index >= 2,
                        is_reviewing=True,
                        updated_at=max(item.updated_at or 0.0, working_last_activity, round_started),
                        last_activity_at=working_last_activity,
                        dispatch_id=settled_ids[-1] if settled_ids else None,
                        item_uid=item.uid,
                        item_number=item.number,
                        source="orca",
                        worker_active=False,
                        orca_session_id=item.chat_id or "",
                        item_chat_id=item.chat_id or "",
                        creator_orca_session_id=item_creator,
                    )
                else:
                    started = item.created_at or item.last_activity_at
                    working_last_activity = max(item_latest_activity, started)
                    task = TaskItem(
                        id=item.uid,
                        title=item.title,
                        bot=item.owner_bot,
                        bot_id=item.owner_bot_id,
                        status=TaskStatus.RUNNING,
                        executor="Worker",
                        executor_kind="other",
                        percent=None,
                        stage=item.latest_note or "执行中…",
                        started_at=started,
                        round_started_at=started,
                        total_started_at=started,
                        round_index=1,
                        is_rework=False,
                        is_reviewing=False,
                        updated_at=max(item.updated_at or 0.0, working_last_activity, started),
                        last_activity_at=working_last_activity,
                        dispatch_id=item.dispatch_ids[0] if item.dispatch_ids else None,
                        item_uid=item.uid,
                        item_number=item.number,
                        source="orca",
                        worker_active=False,
                        orca_session_id=item.chat_id or "",
                        item_chat_id=item.chat_id or "",
                        creator_orca_session_id=item_creator,
                    )
            ctx.register(task)
            ctx.tasks.append(task)

    # ---- Standalone active workers (not merged into an open item) --------

    def _assemble_standalone_workers(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        for worker in ctx.workers:
            if worker.dispatch_id in ctx.consumed_workers:
                continue
            session = ctx.worker_session(worker)
            worker_started = float(worker.started_at or worker.progress_updated_ts or now)
            origin_seq = (
                ctx.origin_history_ids.get(worker.origin_item_uid, [])
                if worker.origin_item_uid
                else []
            )
            dispatch_round = (
                origin_seq.index(worker.dispatch_id) + 1
                if worker.dispatch_id in origin_seq
                else 1
            )
            rework_info = ctx.session_rework(
                worker.assignee_session_id, dispatch_round, worker_started
            )
            if rework_info is not None:
                round_started, round_index = rework_info
            else:
                round_started, round_index = worker_started, max(1, dispatch_round)
            started = round_started
            total_started = min(worker_started, round_started) if worker_started > 0 else round_started
            last_activity = max(
                session.last_activity_at if session else 0.0,
                worker.progress_updated_ts,
                started,
            )
            updated = max(
                session.last_activity_at if session else 0.0,
                worker.progress_updated_ts,
                started,
            )
            stage = (session.stage if session and session.stage else "") or worker.progress_note or "执行中…"
            bot = infer_worker_bot(
                worker, ctx.open_by_uid, ctx.origin_meta, ctx.chat_owner_map, ctx.bot_names
            )
            origin_open = ctx.open_by_uid.get(worker.origin_item_uid or "")
            display_title = worker_display_title(worker, ctx.origin_meta, ctx.worker_subjects)
            task = TaskItem(
                id=worker.dispatch_id,
                title=display_title,
                bot=bot,
                status=TaskStatus.RUNNING,
                executor=worker.executor,
                executor_kind=worker.executor_kind,
                percent=None,
                stage=stage,
                started_at=started,
                round_started_at=round_started,
                total_started_at=total_started,
                round_index=round_index,
                is_rework=round_index >= 2,
                is_reviewing=False,
                updated_at=updated,
                last_activity_at=last_activity,
                dispatch_id=worker.dispatch_id,
                item_uid=worker.origin_item_uid,
                source="orca",
                worker_active=True,
                orca_session_id=worker.assignee_session_id or "",
                item_chat_id=origin_open.chat_id if origin_open is not None else "",
                creator_orca_session_id=worker.creator_session_id or "",
                probe_dispatch_id=worker.dispatch_id,
            )
            ctx.register(task)
            ctx.bind_task_session(task, session)
            ctx.tasks.append(task)

    # ---- Bot conversations in their own live turn / background task ------

    def _assemble_bot_live_tasks(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        # Covers a Bot's Home Chat (no item/dispatch) waiting for a background
        # command callback; never duplicates work already represented by an
        # item card or its dispatched worker.
        covered_live_sessions: set[str] = set()
        for existing in ctx.tasks:
            for sid in (
                existing.orca_session_id,
                existing.item_chat_id,
                existing.creator_orca_session_id,
            ):
                if sid:
                    covered_live_sessions.add(str(sid))
        ctx.bot_live_ids: set[str] = set()
        for live in ctx.bot_live_sessions or []:
            if live.session_id in covered_live_sessions:
                continue
            if f"session:{live.session_id}" in ctx.alias_map:
                continue
            ctx.bot_live_ids.add(live.session_id)
            live_started = float(live.started_at or live.last_activity_at or now)
            live_activity = float(live.last_activity_at or live_started)
            task = TaskItem(
                id=f"session:{live.session_id}",
                title=live.title,
                bot=live.bot,
                bot_id=live.bot_id or "",
                status=TaskStatus.RUNNING,
                executor=live.executor,
                executor_kind=live.executor_kind,
                percent=None,
                stage=live.stage or "正在推进任务…",
                started_at=live_started,
                round_started_at=live_started,
                total_started_at=live_started,
                round_index=1,
                is_rework=False,
                is_reviewing=False,
                updated_at=live_activity,
                last_activity_at=live_activity,
                source="orca",
                worker_active=False,
                orca_session_id=live.session_id,
            )
            ctx.register(task)
            ctx.bind_task_session(
                task,
                SessionInfo(
                    session_id=live.session_id,
                    last_activity_at=live_activity,
                    stage=live.stage,
                    last_progress_at=float(live.last_progress_at or 0.0),
                    step=live.step,
                ),
            )
            ctx.tasks.append(task)

    # ---- Sessions with live_work=1 not tied to any active worker ---------

    def _assemble_live_work_tasks(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        worker_sessions = {w.assignee_session_id for w in ctx.workers if w.assignee_session_id}
        for live in ctx.live_sessions:
            if live.session_id in worker_sessions or live.session_id in getattr(ctx, "bot_live_ids", set()):
                continue
            live_activity = float(live.last_activity_at or now)
            rework_info = ctx.session_rework(live.session_id, 1, live_activity)
            if rework_info is not None:
                round_started, round_index = rework_info
            else:
                round_started, round_index = live_activity, 1
            last_activity = max(live_activity, round_started)
            task = TaskItem(
                id=f"session:{live.session_id}",
                title=live.title,
                bot="Orca 会话",
                status=TaskStatus.RUNNING,
                executor="会话",
                executor_kind="other",
                percent=None,
                stage=live.stage or "后台会话运行中…",
                started_at=round_started,
                round_started_at=round_started,
                total_started_at=min(live_activity, round_started),
                round_index=round_index,
                is_rework=round_index >= 2,
                is_reviewing=False,
                updated_at=last_activity,
                last_activity_at=last_activity,
                source="orca",
                worker_active=False,
                orca_session_id=live.session_id,
            )
            ctx.register(task)
            ctx.bind_task_session(
                task,
                SessionInfo(
                    session_id=live.session_id,
                    last_activity_at=live.last_activity_at,
                    stage=live.stage,
                    last_progress_at=live.last_progress_at,
                    retry=live.retry,
                    step=live.step,
                ),
            )
            ctx.tasks.append(task)

    # ---- Optional precise progress JSON files -----------------------------

    def _assemble_progress_tasks(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        for entry in ctx.progress_entries:
            task = ctx.alias_map.get(entry.id)
            if task is not None:
                overlay_progress(task, entry)
                continue
            executor_label, executor_kind = explicit_executor_label(entry.executor)
            completed = entry.completed
            percent = 100.0 if (completed and entry.percent is None) else entry.percent
            start = entry.started_at or entry.updated_at or now
            updated = entry.updated_at or start
            if entry.heartbeat_at and entry.heartbeat_at > updated:
                updated = entry.heartbeat_at
            task = TaskItem(
                id=entry.id,
                title=entry.title,
                bot=entry.bot or "本地任务",
                status=TaskStatus.COMPLETED if completed else TaskStatus.RUNNING,
                executor=executor_label,
                executor_kind=executor_kind,
                percent=percent,
                stage=entry.stage or ("已完成" if completed else "正在执行…"),
                started_at=start,
                updated_at=updated,
                last_activity_at=max(updated, start),
                source="progress",
                worker_active=False,
                progress_eta_seconds=0.0 if completed else entry.eta_seconds,
                step_done=entry.step_done,
                step_total=entry.step_total,
                step_unit=entry.step_unit,
                step_checklist=[dict(item) for item in entry.step_checklist],
                size_tier=entry.size_tier,
                eta_workload_type=entry.eta_workload_type,
                workspace_dir=entry.workspace_dir,
            )
            if entry.eta_workload_type:
                try:
                    task._explicit_workload_type = entry.eta_workload_type  # type: ignore[attr-defined]
                except Exception:
                    pass
            ctx.register(task)
            ctx.tasks.append(task)

    # ---- Current step / stuck-step metadata (v1.3) ------------------------

    def _assemble_apply_step_metadata(self, ctx: _AssembleContext) -> None:
        # Strictly decoupled from is_stalled / Prober / tray_state below.
        fallback_steps = ctx.dispatch_fallbacks
        for task in ctx.tasks:
            session = ctx.task_sessions.get(task.id)
            step_fields: Optional[dict[str, Any]] = None
            if session is not None and isinstance(session.step, dict):
                step_fields = dict(session.step)
            if (
                not step_fields
                or str(step_fields.get("step_source") or "") in ("", "none")
            ) and task.dispatch_id:
                fb = fallback_steps.get(str(task.dispatch_id))
                if fb:
                    step_fields = dict(fb)
            if step_fields:
                for key, value in step_fields.items():
                    if hasattr(task, key):
                        setattr(task, key, value)
            else:
                task.step_kind = "unknown"
                task.step_state = "unknown"
                task.step_label = "执行中…"
                task.step_source = "none"
            if task.step_started_at <= 0:
                task.step_started_at = float(task.round_started_at or task.started_at or 0.0)

    # ---- v1.5 metadata: sub-progress, checklist, tier, workload, heartbeat --

    def _workspace_candidates(self, task: TaskItem) -> list[Path]:
        """Local workspace directories that may own ``_logs/blackboard.md``."""

        raw: list[str] = []
        if task.workspace_dir:
            raw.append(str(task.workspace_dir))
        detail = str(task.step_detail or "")
        label = str(task.step_label or "")
        for text in (detail, label, str(task.stage or "")):
            if not text:
                continue
            for marker in ("目录：", "目录:", "cwd:", "cwd：", "workspace:", "workspace："):
                if marker in text:
                    piece = text.split(marker, 1)[1].split(" · ", 1)[0].strip().strip("\"'")
                    if piece:
                        raw.append(piece)
            for match in re.finditer(r"[A-Za-z]:\\[^\s·\"'<>|?*]+", text):
                raw.append(match.group(0).strip("\"'"))
            for match in re.finditer(r"(?<![\w])/(?:[^\s·\"'<>|?*]+)", text):
                raw.append(match.group(0).strip("\"'"))
        candidates: list[Path] = []
        seen: set[str] = set()
        for item in raw:
            cleaned = item.strip().strip("\"'")
            if not cleaned:
                continue
            base = Path(cleaned)
            chain = [base]
            if base.suffix:
                chain.append(base.parent)
            parent = chain[-1]
            for _ in range(3):
                parent = parent.parent
                if str(parent) in ("", ".", parent.anchor):
                    break
                chain.append(parent)
            for path in chain:
                key = str(path)
                if key in seen:
                    continue
                seen.add(key)
                candidates.append(path)
                if len(candidates) >= 12:
                    return candidates
        return candidates

    def _read_blackboard_for_task(self, task: TaskItem) -> dict[str, Any]:
        """Read ``<workspace>/_logs/blackboard.md`` head (<=16KB/<=120 lines).

        Cached by ``(path, mtime_ns, size)`` with bounded LRU eviction; the
        whole collector path is already serialized by ``self._lock``.
        """

        for candidate in self._workspace_candidates(task):
            path = candidate / "_logs" / "blackboard.md"
            try:
                if not path.is_file():
                    continue
                st = path.stat()
            except OSError:
                continue
            key = (str(path), int(st.st_mtime_ns), int(st.st_size))
            cached = self._blackboard_cache.get(key)
            if cached is not None:
                self._blackboard_cache.move_to_end(key)
                return cached
            try:
                with open(path, "rb") as handle:
                    raw = handle.read(self._blackboard_read_bytes)
            except OSError:
                continue
            text = raw.decode("utf-8", errors="ignore")
            lines = text.splitlines()[: self._blackboard_read_lines]
            parsed = parse_blackboard_text("\n".join(lines))
            self._blackboard_cache[key] = parsed
            while len(self._blackboard_cache) > self._max_blackboard_cache:
                self._blackboard_cache.popitem(last=False)
            return parsed
        return {"size_tier": "", "checklist": []}

    def _apply_v15_heartbeat(self, task: TaskItem, session: Optional[SessionInfo], now: float) -> None:
        if task.status == TaskStatus.COMPLETED:
            task.last_heartbeat_at = None
            task.heartbeat_age_sec = None
            task.heartbeat_kind = ""
            task.heartbeat_text = ""
            return
        step_ts = 0.0
        if str(task.step_source or "") not in ("", "none"):
            try:
                # step_observed_at is the collector observation time (always
                # "now"); step_started_at carries the real journal/tool timestamp.
                step_ts = float(task.step_started_at or 0.0)
                if step_ts <= 0:
                    step_ts = float(task.step_observed_at or 0.0)
            except (TypeError, ValueError):
                step_ts = 0.0
        other_ts = 0.0
        for value in (
            task.last_activity_at,
            task.updated_at,
            task.last_progress_at,
            getattr(session, "last_activity_at", 0.0) if session is not None else 0.0,
            getattr(session, "last_progress_at", 0.0) if session is not None else 0.0,
        ):
            try:
                number = float(value or 0.0)
            except (TypeError, ValueError):
                continue
            if math.isfinite(number) and number > other_ts:
                other_ts = number
        if step_ts <= 0 and other_ts <= 0:
            task.last_heartbeat_at = None
            task.heartbeat_age_sec = None
            task.heartbeat_kind = ""
            task.heartbeat_text = ""
            return
        use_step = step_ts > 0 and step_ts >= other_ts - 1.0
        last_ts = step_ts if use_step else other_ts
        if last_ts > now + 1.0:
            last_ts = now
        age = max(0.0, now - last_ts)
        kind = ""
        if age >= 180.0:
            kind = "quiet"
        elif use_step:
            state = str(task.step_state or "").lower()
            skind = str(task.step_kind or "").lower()
            label = str(task.step_label or "")
            if skind == "model" or state == "awaiting_model":
                kind = "output" if any(w in label for w in ("输出", "回复", "回答")) else "thinking"
            elif skind == "tool":
                kind = "tool"
            elif skind == "retry":
                kind = "thinking"
            else:
                kind = "output"
        else:
            kind = "output"
        task.last_heartbeat_at = last_ts
        task.heartbeat_age_sec = age
        task.heartbeat_kind = kind
        task.heartbeat_text = format_heartbeat_text(kind, age)

    def _assemble_apply_v15_metadata(self, ctx: _AssembleContext) -> None:
        """Zero-SQL v1.5 enrichment: progress text, blackboard, tier & heartbeat."""

        now = ctx.now
        for task in ctx.tasks:
            if task.status == TaskStatus.COMPLETED:
                self._apply_v15_heartbeat(task, ctx.task_sessions.get(task.id), now)
                continue
            if not hasattr(task, "_explicit_workload_type"):
                try:
                    task._explicit_workload_type = task.eta_workload_type or ""  # type: ignore[attr-defined]
                except Exception:
                    pass
            # Lightweight blackboard read (only if tier/checklist still missing).
            if not task.size_tier or not task.step_checklist:
                bb = self._read_blackboard_for_task(task)
                if bb.get("size_tier") and not task.size_tier:
                    task.size_tier = str(bb["size_tier"])
                if bb.get("checklist") and not task.step_checklist:
                    task.step_checklist = [dict(item) for item in bb["checklist"]]
                    if task.step_total is None:
                        c_done, c_total = checklist_counts(task.step_checklist)
                        if c_total >= 2:
                            task.step_done = c_done
                            task.step_total = c_total
                            if not task.step_unit:
                                task.step_unit = "步"
            # Explicit progress JSON checklist -> derive counts if absent.
            if task.step_total is None and task.step_checklist:
                c_done, c_total = checklist_counts(task.step_checklist)
                if c_total >= 2:
                    task.step_done = c_done
                    task.step_total = c_total
                    if not task.step_unit:
                        task.step_unit = "步"
            # Parse explicit step/stage/detail progress text if still unknown.
            if task.step_total is None:
                for piece in (task.step_label, task.stage, task.step_detail):
                    parsed = parse_step_progress(piece)
                    if parsed is not None:
                        parsed_done, parsed_total, parsed_unit = parsed
                        task.step_done = parsed_done
                        task.step_total = parsed_total
                        if parsed_unit:
                            task.step_unit = parsed_unit
                        break
            # Derive workload type unless progress JSON explicitly declared it.
            task.eta_workload_type = classify_workload_type(
                task, explicit=getattr(task, "_explicit_workload_type", "")
            )
            self._apply_v15_heartbeat(task, ctx.task_sessions.get(task.id), now)

    # ---- Stall / waiting annotation ---------------------------------------

    def _assemble_annotate_stalls(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        threshold = ctx.threshold
        for task in ctx.tasks:
            session = ctx.task_sessions.get(task.id)
            retry = session.retry if session is not None else None
            if (
                retry is not None
                and retry.active
                and (
                    task.status == TaskStatus.RUNNING
                    or (task.status == TaskStatus.WAITING and task.worker_active)
                )
            ):
                elapsed = max(0.0, now - (retry.started_at or retry.observed_at or now))
                if retry.retry_count >= RETRY_FAST_TRIGGER_COUNT or elapsed >= RETRY_STALL_MIN_SECONDS:
                    summary = build_retry_summary(retry, now)
                    task.is_stalled = True
                    task.stalled_seconds = elapsed
                    task.stall_kind = "retry"
                    task.stall_reason_kind = retry.reason_kind
                    task.stall_reason_code = retry.code
                    task.stall_badge = "重试卡住"
                    task.stall_summary = summary
                    task.stall_note = retry.message
                    task.stall_retry_count = max(0, int(retry.retry_count or 0))
                    task.stall_since = float(retry.started_at or retry.observed_at or now)
                    if session is not None:
                        task.last_progress_at = float(session.last_progress_at or 0.0)
                    original = task.stage.strip()
                    if original and not original.startswith(summary):
                        task.stage = f"{summary} · {original}"
                    else:
                        task.stage = summary
                    continue
                if task.status == TaskStatus.RUNNING:
                    # Retry is real but still inside the 60s grace window: do not
                    # misclassify it as a long silent stall yet.
                    continue
            if task.status == TaskStatus.RUNNING:
                started = task.last_activity_at or task.started_at or now
                idle = max(0.0, now - started)
                silent_progress = False
                if session is not None:
                    progress_ts = float(session.last_progress_at or 0.0)
                    if progress_ts <= 0:
                        # No tool-call/message journal row observed yet: use the
                        # worker start as baseline so fresh heartbeats cannot mask
                        # a worker that never produced output.
                        progress_ts = float(task.round_started_at or task.started_at or 0.0)
                    if progress_ts > 0:
                        heartbeat_ts = float(session.last_activity_at or 0.0)
                        progress_idle = max(0.0, now - progress_ts)
                        # Heartbeat only refreshed by provider/chat polling rows while
                        # no tool-call / message output was produced: do not let the
                        # fake heartbeat mask the real 8+ minute silence.
                        if (
                            heartbeat_ts > progress_ts + 1.0
                            and progress_idle >= SILENT_PROGRESS_THRESHOLD_SEC
                        ):
                            idle = progress_idle
                            silent_progress = True
                if idle >= threshold or silent_progress:
                    task.is_stalled = True
                    task.stalled_seconds = idle
                    task.stall_kind = "silent"
                    task.stall_reason_kind = "silent"
                    task.stall_badge = "疑似卡住"
                    original = task.stage.strip()
                    if silent_progress:
                        summary = (
                            f"疑似卡住 · 已 {format_stalled_compact_duration(idle)} 无新进展"
                        )
                        task.stall_summary = summary
                        task.stall_reason_code = "no_progress"
                        task.stall_since = (
                            float(session.last_progress_at)
                            if session is not None and session.last_progress_at > 0
                            else started
                        )
                        task.stage = (
                            f"{summary} · {original}"
                            if original and not original.startswith(summary)
                            else summary
                        )
                    else:
                        if not original.startswith(STALL_PREFIX):
                            suffix = f"已静默 {format_silent_duration(idle)}"
                            task.stage = f"{STALL_PREFIX} · {suffix}" + (f" · {original}" if original else "")
                        if session is not None and session.last_progress_at > 0:
                            task.stall_summary = (
                                f"疑似卡住 · 已 {format_stalled_compact_duration(idle)} 无新进展"
                            )
                            task.stall_since = float(session.last_progress_at) or started
                            task.stall_note = original
            elif task.status == TaskStatus.WAITING:
                task.is_stalled = False
                task.stalled_seconds = 0.0
                quiet = max(0.0, now - (task.last_activity_at or task.started_at or now))
                if task.worker_active:
                    # A waiting item that owns a live worker must still warn when
                    # that worker goes silent for 10+ minutes (no false alarm when active).
                    if quiet >= threshold:
                        task.is_stalled = True
                        task.stalled_seconds = quiet
                        task.stall_kind = "silent"
                        task.stall_reason_kind = "silent"
                        task.stall_badge = "疑似卡住"
                        original = task.stage.strip()
                        if not original.startswith(STALL_PREFIX):
                            task.stage = (
                                f"{STALL_PREFIX} · 已静默 {format_silent_duration(quiet)}"
                                + (f" · {original}" if original else "")
                            )
                        if session is not None and session.last_progress_at > 0:
                            task.stall_summary = (
                                f"疑似卡住 · 已 {format_stalled_compact_duration(quiet)} 无新进展"
                            )
                            task.stall_since = float(session.last_progress_at)
                            task.stall_note = original
                elif quiet >= threshold and "已等待" not in task.stage:
                    # Pure waiting items stay calm grey-blue, only noting the wait duration.
                    task.stage = f"{task.stage} · 已等待 {format_silent_duration(quiet)}"

    # ---- Honest progress evaluation: stall priority → measured → reference -

    def _assemble_apply_eta(self, ctx: _AssembleContext) -> None:
        now = ctx.now
        for task in ctx.tasks:
            if task.id in self._percent_high_water:
                task.percent_high_water = max(
                    float(task.percent_high_water or 0.0),
                    float(self._percent_high_water[task.id]),
                )
            apply_eta(task, now, self.profile_store, errors=ctx.errors)
            if task.percent_high_water > 0:
                self._percent_high_water[task.id] = float(task.percent_high_water)
            if task.is_stalled and task.stall_summary:
                task.eta_text = task.stall_summary
                task.progress_mode = "stalled"
        if len(self._percent_high_water) > 512:
            for stale_key in list(self._percent_high_water.keys())[:128]:
                self._percent_high_water.pop(stale_key, None)

    def _record_stage_duration(self, category: str, stage: str, duration: float) -> None:
        self.profile_store.record_stage_duration(category, stage, duration, persist=False)

    def _assemble_apply_workflow_stage(self, ctx: _AssembleContext) -> None:
        """v1.4 deterministic stage decomposition + per-stage ETA (no SQL)."""

        now = ctx.now
        stage_dirty = False
        for task in ctx.tasks:
            if task.status != TaskStatus.RUNNING:
                self._stage_tracker.update(
                    task, now, category=task.task_category or "general", on_stage_complete=None
                )
                task.workflow_stage = ""
                task.workflow_stage_label = ""
                task.workflow_stage_index = 0
                task.workflow_stage_elapsed_sec = 0.0
                task.stage_eta_sec = None
                task.stage_eta_text = ""
                task.stage_eta_min_sec = None
                task.stage_eta_max_sec = None
                task.stage_eta_source = ""
                continue
            before = self.profile_store.dirty
            info = self._stage_tracker.update(
                task,
                now,
                category=task.task_category or "general",
                on_stage_complete=self._record_stage_duration,
            )
            task.workflow_stage = info.get("workflow_stage", "")
            task.workflow_stage_label = info.get("workflow_stage_label", "")
            task.workflow_stage_index = int(info.get("workflow_stage_index", 0) or 0)
            task.is_rework = bool(info.get("is_rework", task.is_rework))
            task.rework_round = int(info.get("rework_round", 0) or 0)
            task.workflow_stage_elapsed_sec = float(
                info.get("workflow_stage_elapsed_sec", 0.0) or 0.0
            )
            # Re-derive workload after the workflow stage is known (planning /
            # reviewing / reworking fall back to honest AI intervals).
            task.eta_workload_type = classify_workload_type(
                task, explicit=getattr(task, "_explicit_workload_type", "")
            )
            stage_display = estimate_stage_eta(task, now, self.profile_store)
            task.stage_eta_sec = stage_display.eta_seconds
            task.stage_eta_text = stage_display.text
            task.stage_eta_min_sec = stage_display.min_seconds
            task.stage_eta_max_sec = stage_display.max_seconds
            task.stage_eta_source = stage_display.source
            if self.profile_store.dirty and not before:
                stage_dirty = True
        if stage_dirty and self.profile_store.dirty:
            if self.profile_store.save():
                self.log.info("分阶段耗时画像已更新 (%s)", self.profile_store.summary())

    def _assemble_finalize(self, ctx: _AssembleContext) -> Snapshot:
        tasks, folded_tasks = fold_waiting_delegation_shadows(
            ctx.tasks,
            items=ctx.items,
            workers=ctx.workers,
            bot_names=ctx.bot_names,
            message_recipients=ctx.message_recipients,
            chat_owner_map=ctx.chat_owner_map,
        )
        needs_you = [
            entry for _, _, entry in sorted(ctx.needs_raw, key=lambda x: (-x[0], -x[1]))
        ]
        snapshot = Snapshot(
            tasks=tasks,
            needs_you=needs_you,
            folded_tasks=folded_tasks,
            refreshed_at=ctx.now,
            source=ctx.source,
            errors=list(dict.fromkeys(ctx.errors)),
            read_duration_ms=(time.perf_counter() - ctx.started_perf) * 1000.0,
        )
        snapshot.sort_tasks()
        return snapshot
