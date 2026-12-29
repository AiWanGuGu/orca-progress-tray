"""Read-only SQLite connection management, schema cache and merged queries.

This module owns every low-level read against Orca's SQLite databases:
``bot-items.sqlite``, ``orchestration.db`` and ``agent-session-domain.db``.
Each database is opened at most once per collection round; repeated
``worker_dispatches LEFT JOIN dispatch_contexts`` scans and per-item table
scans are merged into single projections and fanned out in memory.
No function here ever writes to an Orca database.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .eta import classify_task

STALL_THRESHOLD_SEC = 600.0
TERMINAL_WORKER_STATES = ("succeeded", "failed", "stopped", "abandoned", "cancelled")
ACTIVE_WD_STATES = ("starting", "ready")
ACTIVE_DC_STATUSES = ("dispatched", "running")
OPEN_ITEM_STATUSES = ("planned", "working", "in_progress", "waiting", "needs_you")
CLOSED_ITEM_STATUSES = ("done", "canceled", "cancelled")
COMPLETION_TEXT_MARKERS = (
    "worker_done",
    "已发送",
    "已完成交付",
    "已完工",
    "交付完成",
    "任务已完成",
)
SESSION_ID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

# Schema introspection caches keyed by (db path, table).  Tables/columns are
# stable for a database file, so repeated polls skip sqlite_master/PRAGMA work.
_TABLE_EXISTS_CACHE: dict[tuple[str, str], bool] = {}
_TABLE_COLUMNS_CACHE: dict[tuple[str, str], tuple[str, ...]] = {}
# Shared schema-cache lock: collector rounds may run from multiple threads.
_SCHEMA_CACHE_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Small parsing helpers (pure functions, easy to unit test)
# ---------------------------------------------------------------------------


def parse_timestamp(value: Any) -> Optional[float]:
    """Parse SQLite UTC text, ISO-8601 or epoch milliseconds/seconds to Unix seconds.

    SQLite timestamps such as ``'2026-12-15 10:34:25'`` carry no timezone but
    are written by Orca in UTC.  Treating them as UTC avoids an 8 hour offset
    on UTC+8 machines.  Numeric values >= 1e11 are treated as milliseconds.
    """

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number) or number <= 0:
            return None
        if number >= 1e11:
            number /= 1000.0
        return number
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return parse_timestamp(float(text))
    normalized = text
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    dt: Optional[datetime] = None
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(normalized, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def ms_to_seconds(value: Any) -> float:
    """Convert Orca's millisecond Unix timestamps to seconds (tolerant)."""

    parsed = parse_timestamp(value)
    return parsed if parsed is not None else 0.0


def _safe_json(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (ValueError, TypeError):
        return None


def _clean_space(text: Any) -> str:
    return " ".join(str(text or "").split())


def clean_task_title(title: Any) -> str:
    text = _clean_space(title)
    for prefix in ("任务书：", "任务书:", "Task:"):
        if text.startswith(prefix):
            text = text[len(prefix) :].strip()
            break
    return text


_GENERIC_WORKER_TITLES = frozenset(
    {
        "",
        "new messages",
        "new message",
        "new",
        "question",
        "status",
        "worker",
        "task",
        "message",
        "messages",
        "新消息",
        "新消息提醒",
        "任务",
    }
)


def is_generic_worker_title(title: Any) -> bool:
    """True for placeholder dispatch titles like ``New messages (opencode)``."""

    text = clean_task_title(title).lower()
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip()
    text = re.sub(r"^re\s*[:：]\s*", "", text).strip()
    return text in _GENERIC_WORKER_TITLES


def worker_repo_label(worktree_id: Any) -> str:
    """Best-effort project/repo folder name from a worktree id (never a UUID)."""

    raw = str(worktree_id or "").strip()
    if not raw:
        return ""
    if "::" in raw:
        raw = raw.split("::", 1)[1].strip()
    if raw.lower().startswith("folder:"):
        return ""
    cleaned = raw.rstrip("\\/")
    if not cleaned:
        return ""
    name = re.split(r"[\\/]", cleaned)[-1].strip()
    if not name or re.fullmatch(r"[0-9a-fA-F-]{24,}", name):
        return ""
    return clean_task_title(name)


def format_silent_duration(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, rem = divmod(minutes, 60)
    return f"{hours} 小时 {rem} 分钟" if rem else f"{hours} 小时"


def summarize_wait_note(note: str, max_len: int = 58) -> str:
    """First sentence/clause of a waiting note, capped for the single summary line."""

    text = _clean_space(note)
    if not text:
        return "等待其他 Bot 或外部条件…"
    cut = len(text)
    for sep in ("。", "；", ";", "！", "!", "？", "?"):
        idx = text.find(sep)
        if 0 <= idx < cut:
            cut = idx
    text = text[:cut].rstrip(" ，,")
    if len(text) > max_len:
        text = text[:max_len].rstrip() + "…"
    return text or "等待其他 Bot 或外部条件…"


def looks_like_completion_text(text: Any) -> bool:
    """True when a CLI fallback last-assistant message carries a worker_done report."""

    if not text:
        return False
    lower = str(text).lower()
    return any(marker in lower for marker in COMPLETION_TEXT_MARKERS)


def _filename_to_model(raw: str) -> str:
    return raw.strip().split("/")[-1].split("\\")[-1]


def friendly_model_label(agent: str, model: Optional[str]) -> str:
    """Map an agent + model id to a compact badge label."""

    agent_key = (agent or "").strip().lower()
    raw_model = (model or "").strip()
    model_key = _filename_to_model(raw_model).lower() if raw_model else ""

    if "claude" in agent_key:
        return "Claude"
    if "antigravity" in agent_key or "gemini" in agent_key or "agy" == agent_key:
        return "Gemini"

    if agent_key == "codex" or "codex" in model_key or "codex" in agent_key:
        if model_key:
            match = re.search(r"gpt[-_ ]?(\d+(?:\.\d+)?)", model_key)
            if match:
                return f"Codex {match.group(1)}"
        return "Codex"

    if agent_key in ("opencode", "open-code", "opencode-go") or "deepseek" in model_key:
        if "deepseek" in model_key:
            match = re.search(r"deepseek[^0-9]{0,4}v?(\d+(?:\.\d+)?)", model_key)
            if match:
                return f"DeepSeek {match.group(1)}"
            return "DeepSeek"
        if "claude" in model_key:
            return "Claude"
        if "gemini" in model_key:
            return "Gemini"
        if "qwen" in model_key:
            return "Qwen"
        if "kimi" in model_key or "moonshot" in model_key:
            return "Kimi"
        if "glm" in model_key:
            return "GLM"
        if "minimax" in model_key:
            return "MiniMax"
        if "gpt" in model_key:
            return "GPT"
        if model_key:
            return _filename_to_model(raw_model)[:18]
        return "OpenCode"

    if agent_key:
        return _filename_to_model(raw_model)[:18] if raw_model else agent_key.capitalize()
    return _filename_to_model(raw_model)[:18] if raw_model else "Worker"


def classify_executor_label(label: str) -> str:
    key = (label or "").lower()
    if "deepseek" in key:
        return "deepseek"
    if "codex" in key:
        return "codex"
    if "gemini" in key:
        return "gemini"
    if "claude" in key:
        return "claude"
    if "等待" in key or "waiting" in key:
        return "waiting"
    return "other"


def explicit_executor_label(text: Optional[str]) -> tuple[str, str]:
    """Resolve the optional ``executor`` field of a progress JSON file."""

    raw = (text or "").strip()
    if not raw:
        return "本地进度", "other"
    lower = raw.lower()
    if "/" in lower and lower.split("/")[0] in ("opencode", "opencode-go", "codex"):
        provider, model = raw.split("/", 1)
        label = friendly_model_label(provider, model)
        return label, classify_executor_label(label)
    if lower in ("opencode", "codex", "antigravity", "gemini", "claude"):
        label = friendly_model_label(lower, None)
        return label, classify_executor_label(label)
    return raw[:24], classify_executor_label(raw)


@dataclass
class ProgressEntry:
    id: str
    title: str
    bot: str = ""
    executor: Optional[str] = None
    percent: Optional[float] = None
    eta_seconds: Optional[float] = None
    stage: str = ""
    updated_at: float = 0.0
    started_at: float = 0.0
    status: str = "running"
    source_file: str = ""
    # v1.5 optional pace / checklist / tier / heartbeat / workspace metadata
    step_done: Optional[int] = None
    step_total: Optional[int] = None
    step_unit: str = ""
    step_checklist: list[dict[str, object]] = field(default_factory=list)
    size_tier: str = ""
    eta_workload_type: str = ""
    heartbeat_at: Optional[float] = None
    workspace_dir: str = ""

    @property
    def completed(self) -> bool:
        return self.status.lower() in ("done", "completed")


@dataclass
class _Item:
    uid: str
    number: Optional[int]
    owner_bot_id: str
    owner_bot: str
    title: str
    status: str
    last_activity_at: float = 0.0
    created_at: float = 0.0
    updated_at: float = 0.0
    dispatch_ids: list[str] = field(default_factory=list)
    wait_note: str = ""
    latest_note: str = ""
    recent_comment: str = ""
    link_kinds: set[str] = field(default_factory=set)
    chat_id: str = ""


@dataclass
class _Worker:
    dispatch_id: str
    state: str = ""
    dc_status: str = ""
    task_id: str = ""
    title: str = ""
    origin_ref: str = ""
    origin_item_uid: Optional[str] = None
    assignee_session_id: str = ""
    creator_session_id: str = ""
    follow_up_of_dispatch_id: str = ""
    worktree_id: str = ""
    started_at: float = 0.0
    progress_note: str = ""
    progress_updated_ts: float = 0.0
    executor: str = "Worker"
    executor_kind: str = "other"


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


class _ReadOnlyConnection(sqlite3.Connection):
    """sqlite3.Connection subclass that can carry a db-path cache key."""

    _orca_db_key = ""


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Open an existing SQLite database strictly read-only."""

    if not path.exists():
        raise FileNotFoundError(str(path))
    conn = sqlite3.connect(
        f"file:{path}?mode=ro", uri=True, timeout=0.5, factory=_ReadOnlyConnection
    )
    conn._orca_db_key = str(path)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        pass
    return conn


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        if isinstance(row, sqlite3.Row):
            return row[key] if key in row.keys() else default
        return row.get(key, default)
    except (IndexError, KeyError, TypeError):
        return default


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    db_key = str(getattr(conn, "_orca_db_key", "") or "")
    cache_key = (db_key, table)
    if db_key:
        with _SCHEMA_CACHE_LOCK:
            if cache_key in _TABLE_EXISTS_CACHE:
                return _TABLE_EXISTS_CACHE[cache_key]
            if _TABLE_COLUMNS_CACHE.get(cache_key):
                _TABLE_EXISTS_CACHE[cache_key] = True
                return True
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ? LIMIT 1",
            (table,),
        ).fetchone()
        exists = row is not None
    except sqlite3.Error:
        return False
    # Only cache positive hits: a cold/empty database may gain tables later
    # (Orca creates them lazily or upgrades its schema while the tray runs).
    if db_key and exists:
        with _SCHEMA_CACHE_LOCK:
            _TABLE_EXISTS_CACHE[cache_key] = True
    return exists


def _cached_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    db_key = str(getattr(conn, "_orca_db_key", "") or "")
    cache_key = (db_key, table)
    if db_key:
        with _SCHEMA_CACHE_LOCK:
            if cache_key in _TABLE_COLUMNS_CACHE:
                return _TABLE_COLUMNS_CACHE[cache_key]
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return ()
    cols = tuple(str(row[1]) for row in rows)
    if db_key and cols:
        with _SCHEMA_CACHE_LOCK:
            _TABLE_COLUMNS_CACHE[cache_key] = cols
            # A successful column read also proves the table/view exists.
            _TABLE_EXISTS_CACHE[cache_key] = True
    return cols


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return set(_cached_columns(conn, table))


# ---------------------------------------------------------------------------
# bot-items.sqlite: one merged all-items + links (+ batched events) read
# ---------------------------------------------------------------------------


@dataclass
class BotItemsBundle:
    items: list[_Item] = field(default_factory=list)
    chat_owner_map: dict[str, str] = field(default_factory=dict)
    item_owners: dict[str, str] = field(default_factory=dict)
    item_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    all_rows: list[Any] = field(default_factory=list)
    cols: set[str] = field(default_factory=set)

    def origin_meta_for(self, uids: Iterable[str]) -> dict[str, tuple[str, str, Optional[int]]]:
        wanted = {str(uid) for uid in uids if uid}
        result: dict[str, tuple[str, str, Optional[int]]] = {}
        if not wanted:
            return result
        for row in self.all_rows:
            uid = str(_row_get(row, "uid") or "")
            if uid and uid in wanted:
                result[uid] = (
                    str(_row_get(row, "owner_bot_id") or ""),
                    str(_row_get(row, "title") or ""),
                    _row_get(row, "number"),
                )
        return result


def _fetch_item_events(
    conn: sqlite3.Connection, open_rows: list[Any]
) -> tuple[
    dict[str, Any],
    dict[str, tuple[Any, Any]],
    dict[str, tuple[Any, Any]],
]:
    """Batched item_events read: id rows + latest row per uid + latest comment."""

    needed_ids: list[Any] = []
    waiting_uids: list[str] = []
    for row in open_rows:
        wait_event = _row_get(row, "wait_event")
        last_event_id = _row_get(row, "last_event_id")
        status = str(_row_get(row, "status") or "").strip().lower()
        if wait_event is not None:
            needed_ids.append(wait_event)
        if last_event_id is not None:
            needed_ids.append(last_event_id)
        if status == "waiting":
            uid = str(_row_get(row, "uid") or "")
            if uid:
                waiting_uids.append(uid)
    if not needed_ids and not waiting_uids:
        return {}, {}, {}
    if not _table_exists(conn, "item_events"):
        return {}, {}, {}

    clauses: list[str] = []
    params: list[Any] = []
    if needed_ids:
        clauses.append("id IN (" + ",".join("?" for _ in needed_ids) + ")")
        params.extend(needed_ids)
    if waiting_uids:
        clauses.append("item_uid IN (" + ",".join("?" for _ in waiting_uids) + ")")
        params.extend(waiting_uids)
    try:
        event_rows = conn.execute(
            "SELECT id, item_uid, kind, data FROM item_events WHERE "
            + " OR ".join(clauses)
            + " ORDER BY id ASC",
            tuple(params),
        ).fetchall()
    except sqlite3.Error:
        event_rows = []

    by_id: dict[str, Any] = {}
    latest_by_uid: dict[str, tuple[Any, Any]] = {}
    latest_commented_by_uid: dict[str, tuple[Any, Any]] = {}
    for row in event_rows:
        event_id = _row_get(row, "id")
        if event_id is not None:
            by_id[str(event_id)] = _safe_json(_row_get(row, "data"))
        uid = str(_row_get(row, "item_uid") or "")
        if not uid:
            continue
        kind = str(_row_get(row, "kind") or "")
        raw_data = _row_get(row, "data")
        latest_by_uid[uid] = (kind, raw_data)
        if kind == "commented":
            latest_commented_by_uid[uid] = (kind, raw_data)
    return by_id, latest_by_uid, latest_commented_by_uid


def collect_bot_items_bundle(
    conn: sqlite3.Connection, bot_names: dict[str, str]
) -> BotItemsBundle:
    """Single merged read of ``items`` + ``item_links`` (+ batched events)."""

    bundle = BotItemsBundle()
    cols_tuple = _cached_columns(conn, "items")
    if not cols_tuple:
        return bundle
    cols = set(cols_tuple)
    bundle.cols = cols
    select_cols = [
        "uid",
        "number",
        "owner_bot_id",
        "chat_id",
        "title",
        "status",
        "wait_event",
        "last_event_id",
        "last_activity_at",
        "created_at",
        "updated_at",
        "closed_at",
    ]
    available = [c for c in select_cols if c in cols]
    rows = conn.execute(f"SELECT {', '.join(available)} FROM items").fetchall()
    bundle.all_rows = list(rows)

    # One links read serves both per-item dispatch/link kinds and item_meta.
    links_by_uid: dict[str, list[tuple[str, str]]] = {}
    all_link_rows: list[Any] = []
    if _table_exists(conn, "item_links"):
        try:
            all_link_rows = conn.execute(
                "SELECT item_uid, kind, ref FROM item_links ORDER BY rowid DESC"
            ).fetchall()
        except sqlite3.Error:
            try:
                all_link_rows = conn.execute(
                    "SELECT item_uid, kind, ref FROM item_links"
                ).fetchall()
            except sqlite3.Error:
                all_link_rows = []
    dispatch_links_by_uid: dict[str, list[str]] = {}
    for link_row in all_link_rows:
        link_uid = str(_row_get(link_row, "item_uid") or "")
        link_kind = str(_row_get(link_row, "kind") or "").strip().lower()
        link_ref = str(_row_get(link_row, "ref") or "")
        if not link_uid:
            continue
        links_by_uid.setdefault(link_uid, []).append((link_kind, link_ref))
        if link_kind == "dispatch" and link_ref:
            dispatch_links_by_uid.setdefault(link_uid, []).append(link_ref)

    # Only open items participate in per-item event enrichment.
    open_rows: list[Any] = []
    for row in rows:
        raw_status = _row_get(row, "status")
        status = str(raw_status or "").strip().lower()
        if raw_status is None or status in ("done", "canceled", "cancelled"):
            continue
        open_rows.append(row)

    events_by_id, latest_event_by_uid, latest_commented_by_uid = _fetch_item_events(
        conn, open_rows
    )

    items: list[_Item] = []
    for row in open_rows:
        uid = str(_row_get(row, "uid") or "")
        if not uid:
            continue
        owner_bot_id = str(_row_get(row, "owner_bot_id") or "")
        status = str(_row_get(row, "status") or "").strip().lower()
        dispatch_ids: list[str] = []
        link_kinds: set[str] = set()
        for link_kind, link_ref in links_by_uid.get(uid, []):
            if link_kind:
                link_kinds.add(link_kind)
            if link_kind == "dispatch" and link_ref:
                dispatch_ids.append(link_ref)

        wait_note = ""
        latest_note = ""
        recent_comment = ""
        wait_event = _row_get(row, "wait_event")
        if wait_event is not None:
            data = events_by_id.get(str(wait_event))
            if isinstance(data, dict):
                wait_note = str(data.get("note") or data.get("text") or data.get("summary") or "").strip()
        last_event_id = _row_get(row, "last_event_id")
        if last_event_id is not None and not wait_note:
            data = events_by_id.get(str(last_event_id))
            if isinstance(data, dict):
                latest_note = str(data.get("note") or data.get("text") or data.get("summary") or "").strip()
        if status == "waiting" and not wait_note and uid in latest_event_by_uid:
            _kind, raw_data = latest_event_by_uid[uid]
            data = _safe_json(raw_data)
            if isinstance(data, dict):
                wait_note = str(data.get("note") or data.get("text") or "").strip()
        if status == "waiting" and uid in latest_commented_by_uid:
            _kind, raw_data = latest_commented_by_uid[uid]
            data = _safe_json(raw_data)
            if isinstance(data, dict):
                recent_comment = str(data.get("text") or data.get("note") or "").strip()

        last_activity = ms_to_seconds(_row_get(row, "last_activity_at"))
        created = ms_to_seconds(_row_get(row, "created_at"))
        updated = ms_to_seconds(_row_get(row, "updated_at"))
        items.append(
            _Item(
                uid=uid,
                number=_row_get(row, "number"),
                owner_bot_id=owner_bot_id,
                owner_bot=bot_names.get(owner_bot_id, "Bot"),
                title=_clean_space(_row_get(row, "title")) or f"任务 #{_row_get(row, 'number') or ''}".strip(),
                status=status,
                last_activity_at=last_activity or created or updated,
                created_at=created or last_activity or updated,
                updated_at=updated or last_activity or created,
                dispatch_ids=dispatch_ids,
                wait_note=wait_note,
                latest_note=latest_note,
                recent_comment=recent_comment,
                link_kinds=link_kinds,
                chat_id=str(_row_get(row, "chat_id") or ""),
            )
        )
    bundle.items = items

    # chat_id -> owner bot heuristic, used to infer a standalone worker's bot.
    chat_owner_map: dict[str, str] = {}
    best_activity: dict[str, Any] = {}
    chat_order: list[str] = []
    for row in rows:
        cid = str(_row_get(row, "chat_id") or "")
        if not cid:
            continue
        activity = _row_get(row, "last_activity_at")
        if cid not in best_activity:
            chat_order.append(cid)
            best_activity[cid] = activity
            chat_owner_map[cid] = str(_row_get(row, "owner_bot_id") or "")
        else:
            try:
                better = float(activity) > float(best_activity[cid])
            except (TypeError, ValueError):
                better = False
            if better:
                best_activity[cid] = activity
                chat_owner_map[cid] = str(_row_get(row, "owner_bot_id") or "")

    def _activity_key(cid: str) -> float:
        try:
            return float(best_activity.get(cid) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    chat_owner_map = {
        cid: chat_owner_map[cid]
        for cid in sorted(chat_order, key=_activity_key, reverse=True)
    }
    bundle.chat_owner_map = chat_owner_map

    owners: dict[str, str] = {}
    meta: dict[str, dict[str, Any]] = {}
    for row in rows:
        uid = str(_row_get(row, "uid") or "")
        if not uid:
            continue
        owners[uid] = str(_row_get(row, "owner_bot_id") or "")
        meta[uid] = {
            "status": str(_row_get(row, "status") or "").strip().lower(),
            "dispatch_ids": list(dispatch_links_by_uid.get(uid, [])),
        }
    bundle.item_owners = owners
    bundle.item_meta = meta
    return bundle


def _raw_sort_key(value: Any) -> tuple[int, Any]:
    if isinstance(value, bool) or value is None:
        return (0, 0.0)
    if isinstance(value, (int, float)):
        return (0, float(value))
    try:
        return (0, float(value))
    except (TypeError, ValueError):
        return (1, str(value))


def done_item_completions_from_bundle(
    bundle: BotItemsBundle,
    bot_names: dict[str, str],
    dispatched_item_uids: Optional[set[str]] = None,
) -> list[tuple[str, str, float]]:
    """In-memory pure-direct done-item EMA samples from the merged items read."""

    cols = bundle.cols
    if not {"uid", "status", "created_at"} <= cols:
        return []
    end_col = "closed_at" if "closed_at" in cols else ("updated_at" if "updated_at" in cols else None)
    if end_col is None:
        return []
    skip_uids = dispatched_item_uids or set()
    candidates: list[Any] = []
    for row in bundle.all_rows:
        uid = str(_row_get(row, "uid") or "")
        if not uid or uid in skip_uids:
            continue
        if str(_row_get(row, "status") or "").strip().lower() != "done":
            continue
        if _row_get(row, "created_at") is None or _row_get(row, end_col) is None:
            continue
        candidates.append(row)
    candidates.sort(key=lambda row: _raw_sort_key(_row_get(row, end_col)), reverse=True)
    recent = candidates[:100]
    recent.sort(key=lambda row: _raw_sort_key(_row_get(row, end_col)))
    events: list[tuple[str, str, float]] = []
    for row in recent:
        uid = str(_row_get(row, "uid") or "")
        start = parse_timestamp(_row_get(row, "created_at"))
        end = parse_timestamp(_row_get(row, "closed_at")) or parse_timestamp(
            _row_get(row, "updated_at")
        )
        if start is None or end is None or end <= start:
            continue
        title = clean_task_title(_row_get(row, "title"))
        owner_id = str(_row_get(row, "owner_bot_id") or "")
        bot = bot_names.get(owner_id, "")
        events.append((f"item:{uid}", classify_task(title, bot), end - start))
    return events


# ---------------------------------------------------------------------------
# orchestration.db: one worker projection + in-memory fan-out
# ---------------------------------------------------------------------------


@dataclass
class OrchestrationProjection:
    rows: list[Any] = field(default_factory=list)
    has_tables: bool = False
    dc_map: dict[str, dict[str, str]] = field(default_factory=dict)
    dcs_by_run: dict[str, list[dict[str, str]]] = field(default_factory=dict)


_DC_RECIPIENT_FIELDS = (
    "id",
    "run_id",
    "origin_ref",
    "creator_orca_session_id",
    "assignee_orca_session_id",
    "creator_handle",
    "assignee_handle",
)


def fetch_orchestration_projection(conn: sqlite3.Connection) -> OrchestrationProjection:
    """One ``worker_dispatches LEFT JOIN dispatch_contexts`` projection read."""

    wd_cols = set(_cached_columns(conn, "worker_dispatches"))
    dc_cols = set(_cached_columns(conn, "dispatch_contexts"))
    if not wd_cols or not dc_cols:
        return OrchestrationProjection(has_tables=False)
    tasks_cols = set(_cached_columns(conn, "tasks"))
    join_dc = "id" in dc_cols
    join_tasks = bool(tasks_cols) and join_dc and "id" in tasks_cols

    def wd_col(name: str, alias: str) -> str:
        return f"wd.{name} AS {alias}" if name in wd_cols else f"NULL AS {alias}"

    def dc_col(name: str, alias: str) -> str:
        if join_dc and name in dc_cols:
            return f"dc.{name} AS {alias}"
        return f"NULL AS {alias}"

    def task_col(name: str, alias: str) -> str:
        if join_tasks and name in tasks_cols:
            return f"t.{name} AS {alias}"
        return f"NULL AS {alias}"

    select_parts = [
        "wd.rowid AS wd_rowid",
        wd_col("dispatch_id", "dispatch_id"),
        wd_col("state", "wd_state"),
        wd_col("created_at", "wd_created_at"),
        wd_col("updated_at", "wd_updated_at"),
        wd_col("start_options", "start_options"),
        wd_col("worktree_id", "worktree_id"),
        dc_col("id", "dc_id"),
        dc_col("status", "dc_status"),
        dc_col("task_id", "dc_task_id"),
        dc_col("dispatched_at", "dispatched_at"),
        dc_col("completed_at", "completed_at"),
        dc_col("progress_note", "progress_note"),
        dc_col("progress_updated_at", "progress_updated_at"),
        dc_col("origin_ref", "origin_ref"),
        dc_col("follow_up_of_dispatch_id", "follow_up_of_dispatch_id"),
        dc_col("assignee_orca_session_id", "assignee_orca_session_id"),
        dc_col("creator_orca_session_id", "creator_orca_session_id"),
        dc_col("creator_handle", "creator_handle"),
        dc_col("run_id", "dc_run_id"),
        dc_col("assignee_handle", "assignee_handle"),
        task_col("task_title", "task_title"),
        task_col("display_name", "display_name"),
    ]
    from_parts = ["FROM worker_dispatches wd"]
    if join_dc:
        from_parts.append("LEFT JOIN dispatch_contexts dc ON dc.id = wd.dispatch_id")
    if join_tasks:
        from_parts.append("LEFT JOIN tasks t ON t.id = dc.task_id")
    query = "SELECT " + ", ".join(select_parts) + " " + " ".join(from_parts) + " ORDER BY wd.rowid ASC"
    try:
        rows = conn.execute(query).fetchall()
    except sqlite3.Error:
        return OrchestrationProjection(has_tables=True)
    projection = OrchestrationProjection(rows=list(rows), has_tables=True)
    for row in rows:
        did = str(_row_get(row, "dc_id") or "")
        if not did:
            continue
        record = {
            "id": did,
            "run_id": str(_row_get(row, "dc_run_id") or ""),
            "origin_ref": str(_row_get(row, "origin_ref") or ""),
            "creator_orca_session_id": str(_row_get(row, "creator_orca_session_id") or ""),
            "assignee_orca_session_id": str(_row_get(row, "assignee_orca_session_id") or ""),
            "creator_handle": str(_row_get(row, "creator_handle") or ""),
            "assignee_handle": str(_row_get(row, "assignee_handle") or ""),
        }
        projection.dc_map[did] = record
        if record["run_id"]:
            projection.dcs_by_run.setdefault(record["run_id"], []).append(record)
    return projection


def active_workers_from_projection(
    projection: OrchestrationProjection,
    resolve_executor: Callable[[Any], tuple[str, str]],
    is_active_worker: Callable[[str, str, Any], bool],
) -> list[_Worker]:
    """Project active workers from the merged rows (created_at DESC order)."""

    if not projection.has_tables:
        return []
    active_rows: list[Any] = []
    for row in projection.rows:
        wd_state = str(_row_get(row, "wd_state") or "").lower()
        dc_status = str(_row_get(row, "dc_status") or "").lower()
        completed_at = _row_get(row, "completed_at")
        if not is_active_worker(wd_state, dc_status, completed_at):
            continue
        active_rows.append(row)
    active_rows.sort(
        key=lambda row: _raw_sort_key(_row_get(row, "wd_created_at")), reverse=True
    )
    workers: list[_Worker] = []
    for row in active_rows:
        wd_state = str(_row_get(row, "wd_state") or "").lower()
        dc_status = str(_row_get(row, "dc_status") or "").lower()
        dispatch_id = str(_row_get(row, "dispatch_id") or "")
        if not dispatch_id:
            continue
        origin_ref = str(_row_get(row, "origin_ref") or "")
        origin_uid = origin_ref[len("bot-item:") :] if origin_ref.startswith("bot-item:") else None
        title = clean_task_title(
            _row_get(row, "display_name") or _row_get(row, "task_title") or ""
        ) or f"Worker {dispatch_id}"
        start_options = _row_get(row, "start_options")
        executor, executor_kind = resolve_executor(start_options)
        started_at = (
            parse_timestamp(_row_get(row, "dispatched_at"))
            or parse_timestamp(_row_get(row, "wd_created_at"))
            or 0.0
        )
        workers.append(
            _Worker(
                dispatch_id=dispatch_id,
                state=wd_state,
                dc_status=dc_status,
                task_id=str(_row_get(row, "dc_task_id") or ""),
                title=title,
                origin_ref=origin_ref,
                origin_item_uid=origin_uid,
                assignee_session_id=str(_row_get(row, "assignee_orca_session_id") or ""),
                creator_session_id=str(_row_get(row, "creator_orca_session_id") or ""),
                follow_up_of_dispatch_id=str(_row_get(row, "follow_up_of_dispatch_id") or ""),
                worktree_id=str(_row_get(row, "worktree_id") or ""),
                started_at=float(started_at),
                progress_note=_clean_space(_row_get(row, "progress_note")),
                progress_updated_ts=parse_timestamp(_row_get(row, "progress_updated_at")) or 0.0,
                executor=executor,
                executor_kind=executor_kind,
            )
        )
    return workers


def dispatch_history_from_projection(
    projection: OrchestrationProjection,
    worker_done_dispatch_ids: Optional[set[str]] = None,
) -> dict[str, dict[str, Any]]:
    """All historical dispatches in chronological order (from merged rows)."""

    history: dict[str, dict[str, Any]] = {}
    if not projection.has_tables:
        return history
    done_ids = worker_done_dispatch_ids or set()
    rows = sorted(
        projection.rows,
        key=lambda row: (
            str(_row_get(row, "dispatched_at") or _row_get(row, "wd_created_at") or ""),
            int(_row_get(row, "wd_rowid") or 0),
        ),
    )
    order = 0
    for row in rows:
        dispatch_id = str(_row_get(row, "dispatch_id") or "")
        if not dispatch_id:
            continue
        wd_state = str(_row_get(row, "wd_state") or "").strip().lower()
        dc_status = str(_row_get(row, "dc_status") or "").strip().lower()
        started = (
            parse_timestamp(_row_get(row, "dispatched_at"))
            or parse_timestamp(_row_get(row, "wd_created_at"))
            or 0.0
        )
        completed = parse_timestamp(_row_get(row, "completed_at")) or 0.0
        origin_ref = str(_row_get(row, "origin_ref") or "")
        origin_uid = origin_ref[len("bot-item:") :] if origin_ref.startswith("bot-item:") else ""
        settled = bool(
            wd_state in TERMINAL_WORKER_STATES
            or dc_status in ("completed", "failed", "cancelled", "canceled")
            or completed > 0
            or dispatch_id in done_ids
        )
        history[dispatch_id] = {
            "dispatch_id": dispatch_id,
            "order": order,
            "started_at": float(started),
            "completed_at": float(completed),
            "wd_state": wd_state,
            "dc_status": dc_status,
            "origin_item_uid": origin_uid or None,
            "assignee_session_id": str(_row_get(row, "assignee_orca_session_id") or ""),
            "creator_session_id": str(_row_get(row, "creator_orca_session_id") or ""),
            "task_id": str(_row_get(row, "dc_task_id") or ""),
            "settled": settled,
        }
        order += 1
    return history


def dispatch_activity_from_projection(
    projection: OrchestrationProjection,
) -> dict[str, dict[str, Any]]:
    """Latest 500 dispatches by rowid: completion/update timestamps."""

    info: dict[str, dict[str, Any]] = {}
    if not projection.has_tables:
        return info
    rows = sorted(
        projection.rows,
        key=lambda row: int(_row_get(row, "wd_rowid") or 0),
        reverse=True,
    )[:500]
    for row in rows:
        dispatch_id = str(_row_get(row, "dispatch_id") or "")
        if not dispatch_id:
            continue
        completed = parse_timestamp(_row_get(row, "completed_at")) or 0.0
        updated = parse_timestamp(_row_get(row, "wd_updated_at")) or 0.0
        progress_updated = parse_timestamp(_row_get(row, "progress_updated_at")) or 0.0
        origin_ref = str(_row_get(row, "origin_ref") or "")
        origin_uid = origin_ref[len("bot-item:") :] if origin_ref.startswith("bot-item:") else ""
        info[dispatch_id] = {
            "dispatch_id": dispatch_id,
            "activity_ts": max(completed, updated, progress_updated),
            "completed_at": completed,
            "updated_at": updated,
            "creator_session_id": str(_row_get(row, "creator_orca_session_id") or ""),
            "assignee_session_id": str(_row_get(row, "assignee_orca_session_id") or ""),
            "origin_item_uid": origin_uid,
        }
    return info


def succeeded_worker_completions_from_projection(
    projection: OrchestrationProjection,
    bot_names: dict[str, str],
    chat_owner_map: dict[str, str],
    open_owner_map: dict[str, str],
) -> list[tuple[str, str, float]]:
    """Recent succeeded worker dispatches with complete start/end times."""

    if not projection.has_tables:
        return []
    rows = [
        row
        for row in projection.rows
        if str(_row_get(row, "wd_state") or "").strip().lower() == "succeeded"
        and _row_get(row, "completed_at") is not None
        and _row_get(row, "dc_id")
    ]
    rows.sort(key=lambda row: _raw_sort_key(_row_get(row, "completed_at")), reverse=True)
    recent = rows[:100]
    recent.sort(key=lambda row: _raw_sort_key(_row_get(row, "completed_at")))
    events: list[tuple[str, str, float]] = []
    for row in recent:
        dispatch_id = str(_row_get(row, "dispatch_id") or "")
        if not dispatch_id:
            continue
        start = parse_timestamp(_row_get(row, "dispatched_at")) or parse_timestamp(
            _row_get(row, "wd_created_at")
        )
        end = parse_timestamp(_row_get(row, "completed_at"))
        if start is None or end is None or end <= start:
            continue
        origin_ref = str(_row_get(row, "origin_ref") or "")
        origin_uid = origin_ref[len("bot-item:") :] if origin_ref.startswith("bot-item:") else None
        title = clean_task_title(_row_get(row, "display_name") or _row_get(row, "task_title") or "")
        bot = ""
        if origin_uid and origin_uid in open_owner_map:
            bot = open_owner_map[origin_uid]
        else:
            creator = str(_row_get(row, "creator_orca_session_id") or "")
            if creator and creator in chat_owner_map:
                bot = bot_names.get(chat_owner_map[creator], "")
        category = classify_task(title, bot)
        # v1.2: every succeeded dispatch is one clean single-round sample.
        sample_id = f"round:{dispatch_id}"
        events.append((sample_id, category, end - start))
    return events


def collect_dispatch_subjects(conn: sqlite3.Connection) -> dict[str, str]:
    """Latest meaningful message subject addressed to each ``dispatch:<id>``."""

    subjects: dict[str, str] = {}
    cols = table_columns(conn, "messages")
    if not cols or not {"to_handle", "subject"} <= cols:
        return subjects
    select = ["to_handle", "subject"]
    order_parts: list[str] = []
    if "created_at" in cols:
        select.append("created_at")
        order_parts.append("created_at ASC")
    if "id" in cols:
        select.append("id")
        order_parts.append("id ASC")
    query = (
        f"SELECT {', '.join(select)} FROM messages WHERE to_handle LIKE 'dispatch:%'"
        + (f" ORDER BY {', '.join(order_parts)}" if order_parts else "")
    )
    try:
        rows = conn.execute(query).fetchall()
    except sqlite3.Error:
        return subjects
    for row in rows:
        handle = str(_row_get(row, "to_handle") or "").strip()
        if not handle.startswith("dispatch:"):
            continue
        dispatch_id = handle[len("dispatch:") :].strip()
        subject = clean_task_title(_row_get(row, "subject"))
        if dispatch_id and subject and not is_generic_worker_title(subject):
            subjects[dispatch_id] = subject
    return subjects


def collect_worker_guard_data(
    conn: sqlite3.Connection,
    projection: OrchestrationProjection,
    is_active_worker: Callable[[str, str, Any], bool],
) -> dict[str, Any]:
    """Read-only guard sets: settled sessions + worker_done dispatch/session ids."""

    result: dict[str, Any] = {
        "settled_session_ids": set(),
        "worker_done_dispatch_ids": set(),
        # Session-only worker_done reports (no dispatch id) can hide active
        # workers of that session; mapped reports only mark their dispatch.
        "worker_done_session_ids": set(),
        # Every session associated with a worker_done report (used only to
        # suppress residual live_work=1 ghost sessions).
        "worker_done_live_sessions": set(),
        # v1.2: worker_done timestamps per session for rework detection.
        "session_worker_done_times": {},
    }
    if not projection.has_tables:
        return result
    session_records: dict[str, list[dict[str, Any]]] = {}
    session_by_dispatch: dict[str, str] = {}
    for row in sorted(
        projection.rows, key=lambda r: int(_row_get(r, "wd_rowid") or 0)
    ):
        dispatch_id = str(_row_get(row, "dispatch_id") or "")
        session_id = str(_row_get(row, "assignee_orca_session_id") or "")
        wd_state = str(_row_get(row, "wd_state") or "").strip().lower()
        dc_status = str(_row_get(row, "dc_status") or "").strip().lower()
        completed_at = _row_get(row, "completed_at")
        active = is_active_worker(wd_state, dc_status, completed_at)
        if dispatch_id and session_id:
            session_by_dispatch[dispatch_id] = session_id
        if not session_id:
            continue
        settled = (
            wd_state in TERMINAL_WORKER_STATES
            or dc_status in ("completed", "failed", "cancelled")
            or bool(completed_at)
        )
        timestamp = (
            parse_timestamp(_row_get(row, "dispatched_at"))
            or parse_timestamp(_row_get(row, "wd_created_at"))
            or 0.0
        )
        rowid = _row_get(row, "wd_rowid") or 0
        session_records.setdefault(session_id, []).append(
            {"active": active, "settled": settled, "ts": float(timestamp), "rowid": int(rowid)}
        )

    # A session is settled only when its latest dispatch has settled AND no
    # active dispatch still belongs to that session.
    for session_id, records in session_records.items():
        if any(record["active"] for record in records):
            continue
        latest = max(records, key=lambda record: (record["ts"], record["rowid"]))
        if latest["settled"]:
            result["settled_session_ids"].add(session_id)

    # Read-only lookup of worker_done reports in the orchestration messages table.
    message_cols = table_columns(conn, "messages")
    if message_cols:
        has_provenance = _table_exists(conn, "message_dispatch_provenance")
        query = (
            "SELECT m.id AS id, m.payload AS payload, m.from_handle AS from_handle, "
            "m.sender_pane_key AS sender_pane_key, m.created_at AS created_at, "
            + ("p.dispatch_id AS provenance_dispatch_id " if has_provenance else "NULL AS provenance_dispatch_id ")
            + "FROM messages m "
            + (
                "LEFT JOIN message_dispatch_provenance p ON p.message_id = m.id "
                if has_provenance
                else ""
            )
            + "WHERE m.type = 'worker_done'"
        )
        try:
            message_rows = conn.execute(query).fetchall()
        except sqlite3.Error:
            message_rows = []
        done_dispatches = result["worker_done_dispatch_ids"]
        done_sessions = result["worker_done_session_ids"]
        live_sessions = result["worker_done_live_sessions"]
        done_times_by_session = result["session_worker_done_times"]
        for row in message_rows:
            payload = _safe_json(_row_get(row, "payload"))
            payload = payload if isinstance(payload, dict) else {}
            dispatch_id = str(
                payload.get("dispatchId")
                or payload.get("dispatch_id")
                or _row_get(row, "provenance_dispatch_id")
                or ""
            ).strip()
            session_candidates: set[str] = set()
            if dispatch_id:
                done_dispatches.add(dispatch_id)
                mapped_session = session_by_dispatch.get(dispatch_id)
                if mapped_session:
                    session_candidates.add(mapped_session)
            for key in ("sessionId", "session_id", "orcaSessionId", "orca_session_id"):
                value = str(payload.get(key) or "").strip()
                if value:
                    session_candidates.add(value.replace("orca_session_id:", ""))
            match = SESSION_ID_RE.search(str(_row_get(row, "sender_pane_key") or ""))
            if match:
                session_candidates.add(match.group(1).lower())
            from_handle = str(_row_get(row, "from_handle") or "")
            if from_handle.startswith("orca_session_id:"):
                value = from_handle.split(":", 1)[1].strip()
                if value:
                    session_candidates.add(value)
            live_sessions.update(session_candidates)
            created_ts = parse_timestamp(_row_get(row, "created_at"))
            if created_ts is not None and created_ts > 0:
                for sid in session_candidates:
                    done_times_by_session.setdefault(sid, []).append(created_ts)
            if not dispatch_id:
                # No dispatch id on the report: fall back to session-level filtering.
                done_sessions.update(session_candidates)
    return result


def collect_message_recipients(
    conn: sqlite3.Connection,
    message_ids: Iterable[str],
    bot_names: dict[str, str],
    chat_owner_map: dict[str, str],
    item_owners: dict[str, str],
    *,
    dc_map: Optional[dict[str, dict[str, str]]] = None,
    dcs_by_run: Optional[dict[str, list[dict[str, str]]]] = None,
) -> dict[str, str]:
    """Resolve delegated message ids to their recipient Bot id (read-only).

    Prefers Orca's structured ``bot_requests`` table (explicit toBotId) and
    falls back to ``messages.to_handle`` (session / run / dispatch / bot
    handle) so it works across Bot renames and arbitrary user bot names.
    """

    result: dict[str, str] = {}
    ids = sorted({str(mid).strip().lower() for mid in message_ids if str(mid).strip()})
    if not ids:
        return result
    placeholders = ",".join("?" for _ in ids)

    name_to_ids: dict[str, list[str]] = {}
    for bot_id, name in bot_names.items():
        key = str(name or "").strip().casefold()
        if key and bot_id:
            name_to_ids.setdefault(key, []).append(str(bot_id))
    name_to_id = {key: values[0] for key, values in name_to_ids.items() if values}

    def bot_from_token(token: Any) -> Optional[str]:
        raw = str(token or "").strip()
        if not raw:
            return None
        low = raw.casefold()
        for prefix in ("bot:", "bot：", "orca_bot:"):
            if low.startswith(prefix):
                raw = raw[len(prefix) :].strip()
                low = raw.casefold()
                break
        if raw in bot_names:
            return raw
        for bot_id in bot_names:
            if str(bot_id).casefold() == low:
                return str(bot_id)
        return name_to_id.get(low)

    def owner_from_session(session_id: Any) -> Optional[str]:
        raw = str(session_id or "").strip()
        if not raw:
            return None
        if raw.startswith("orca_session_id:"):
            raw = raw.split(":", 1)[1].strip()
        owner = chat_owner_map.get(raw)
        if owner:
            return owner
        return None

    # Optional lookups used to map run:/dispatch: handles back to a Bot.
    runs_map: dict[str, str] = {}
    runs_cols = table_columns(conn, "runs")
    if "id" in runs_cols and "coordinator_orca_session_id" in runs_cols:
        try:
            for row in conn.execute("SELECT id, coordinator_orca_session_id FROM runs"):
                run_id = str(_row_get(row, "id") or "")
                sid = str(_row_get(row, "coordinator_orca_session_id") or "")
                if run_id and sid:
                    runs_map[run_id] = sid
        except sqlite3.Error:
            pass

    dc_map = dc_map or {}
    dcs_by_run = dcs_by_run or {}

    def owner_from_dc(record: Optional[dict[str, str]]) -> Optional[str]:
        if not record:
            return None
        origin = str(record.get("origin_ref") or "")
        if origin.startswith("bot-item:"):
            owner = item_owners.get(origin[len("bot-item:") :])
            if owner:
                return owner
        for key in ("creator_orca_session_id", "assignee_orca_session_id"):
            owner = owner_from_session(record.get(key))
            if owner:
                return owner
        for key in ("creator_handle", "assignee_handle"):
            bid = bot_from_token(record.get(key))
            if bid:
                return bid
        return None

    def resolve_handle(handle: Any) -> Optional[str]:
        raw = str(handle or "").strip()
        if not raw:
            return None
        low = raw.lower()
        if low.startswith(("orca_session_id:", "session:")):
            sid = raw.split(":", 1)[1].strip()
            return owner_from_session(sid) or bot_from_token(sid)
        if low.startswith("run:"):
            run_id = raw.split(":", 1)[1].strip()
            owner = owner_from_session(runs_map.get(run_id)) if runs_map.get(run_id) else None
            if owner:
                return owner
            for record in dcs_by_run.get(run_id, []):
                owner = owner_from_dc(record)
                if owner:
                    return owner
            return None
        if low.startswith("dispatch:"):
            dispatch_id = raw.split(":", 1)[1].strip()
            return owner_from_dc(dc_map.get(dispatch_id))
        return bot_from_token(raw)

    # 1) Structured bot_requests table: explicit message_id -> to_bot_id.
    bot_request_cols = table_columns(conn, "bot_requests")
    if bot_request_cols:
        select = [c for c in ("message_id", "to_bot_id", "record") if c in bot_request_cols]
        if "message_id" in select:
            try:
                rows = conn.execute(
                    f"SELECT {', '.join(select)} FROM bot_requests "
                    f"WHERE LOWER(message_id) IN ({placeholders})",
                    ids,
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                mid = str(_row_get(row, "message_id") or "").strip().lower()
                if not mid:
                    continue
                bid = str(_row_get(row, "to_bot_id") or "").strip()
                if not bid:
                    record = _safe_json(_row_get(row, "record"))
                    if isinstance(record, dict):
                        bid = str(record.get("toBotId") or record.get("to_bot_id") or "").strip()
                        if not bid:
                            bid = (
                                bot_from_token(record.get("toBotName") or record.get("to_bot"))
                                or ""
                            )
                if bid:
                    result[mid] = bid

    # 2) messages.to_handle fallback (session / run / dispatch / bot handle).
    message_cols = table_columns(conn, "messages")
    if message_cols:
        select = [c for c in ("id", "run_id", "to_handle", "payload") if c in message_cols]
        if "id" in select:
            try:
                rows = conn.execute(
                    f"SELECT {', '.join(select)} FROM messages WHERE LOWER(id) IN ({placeholders})",
                    ids,
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                mid = str(_row_get(row, "id") or "").strip().lower()
                if not mid or mid in result:
                    continue
                target = resolve_handle(_row_get(row, "to_handle"))
                if not target:
                    payload = _safe_json(_row_get(row, "payload"))
                    if isinstance(payload, dict):
                        for key in ("toBotId", "recipientBotId", "to_bot_id"):
                            value = payload.get(key)
                            if value:
                                target = str(value).strip()
                                break
                if target:
                    result[mid] = target
    return result


# ---------------------------------------------------------------------------
# agent-session-domain.db: batched session-level read helpers
# ---------------------------------------------------------------------------


def collect_provider_activity_max(
    conn: sqlite3.Connection, session_ids: Iterable[str]
) -> dict[str, float]:
    """Batched MAX(last_activity_at) from journal_provider_activity."""

    ids = sorted({str(sid).strip() for sid in session_ids if str(sid).strip()})
    if not ids:
        return {}
    if not _table_exists(conn, "journal_provider_activity"):
        return {}
    placeholders = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            f"SELECT session_id, MAX(last_activity_at) AS ts FROM journal_provider_activity "
            f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    result: dict[str, float] = {}
    for row in rows:
        sid = str(_row_get(row, "session_id") or "")
        if sid:
            result[sid] = ms_to_seconds(_row_get(row, "ts"))
    return result


def collect_chat_activities(
    conn: sqlite3.Connection,
    chat_ids: Iterable[str],
    provider_activity: Optional[dict[str, float]] = None,
) -> dict[str, float]:
    """Batched chat_id → latest provider/chat activity timestamp."""

    ids = [str(cid) for cid in dict.fromkeys(chat_ids) if cid]
    result: dict[str, float] = {cid: 0.0 for cid in ids}
    if not ids:
        return result
    placeholders = ",".join("?" for _ in ids)
    if provider_activity is not None:
        for cid in ids:
            result[cid] = max(result[cid], float(provider_activity.get(cid, 0.0) or 0.0))
    else:
        if _table_exists(conn, "journal_provider_activity"):
            try:
                rows = conn.execute(
                    f"SELECT session_id, MAX(last_activity_at) AS ts FROM journal_provider_activity "
                    f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
                    tuple(ids),
                ).fetchall()
            except sqlite3.Error:
                rows = []
            for row in rows:
                sid = str(_row_get(row, "session_id") or "")
                if sid in result:
                    result[sid] = max(result[sid], ms_to_seconds(_row_get(row, "ts")))
    if _table_exists(conn, "journal_chat_state"):
        try:
            rows = conn.execute(
                f"SELECT session_id, MAX(last_activity_at) AS ts FROM journal_chat_state "
                f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
                tuple(ids),
            ).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            sid = str(_row_get(row, "session_id") or "")
            if sid in result:
                result[sid] = max(result[sid], ms_to_seconds(_row_get(row, "ts")))
    return result


def collect_chat_activity(conn: sqlite3.Connection, session_id: str) -> float:
    """Latest provider/chat activity (seconds) for one session id."""

    if not session_id:
        return 0.0
    last_activity = 0.0
    if _table_exists(conn, "journal_provider_activity"):
        try:
            row = conn.execute(
                "SELECT MAX(last_activity_at) AS ts FROM journal_provider_activity WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            last_activity = max(last_activity, ms_to_seconds(_row_get(row, "ts")))
        except sqlite3.Error:
            pass
    if _table_exists(conn, "journal_chat_state"):
        try:
            row = conn.execute(
                "SELECT MAX(last_activity_at) AS ts FROM journal_chat_state WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            last_activity = max(last_activity, ms_to_seconds(_row_get(row, "ts")))
        except sqlite3.Error:
            pass
    return last_activity


def collect_user_instruction_times(
    conn: sqlite3.Connection,
    session_ids: Optional[Iterable[str]] = None,
) -> dict[str, list[float]]:
    """Read-only user-message placement timestamps per relevant session."""

    times: dict[str, list[float]] = {}
    if not _table_exists(conn, "journal_items"):
        return times
    params: list[Any] = []
    session_filter = ""
    if session_ids is not None:
        ids = sorted({str(sid).strip() for sid in session_ids if str(sid).strip()})
        if not ids:
            return times
        placeholders = ",".join("?" for _ in ids)
        session_filter = f"session_id IN ({placeholders}) AND "
        params = ids
    try:
        rows = conn.execute(
            "SELECT session_id, placement_json FROM journal_items "
            f"WHERE {session_filter}kind = 'message' AND message_role = 'user' "
            "ORDER BY sequence ASC",
            params,
        ).fetchall()
    except sqlite3.Error:
        return times
    for row in rows:
        session_id = str(_row_get(row, "session_id") or "")
        if not session_id:
            continue
        placement = _safe_json(_row_get(row, "placement_json"))
        if not isinstance(placement, dict):
            continue
        ts = ms_to_seconds(placement.get("observedAt"))
        if ts > 0:
            times.setdefault(session_id, []).append(float(ts))
    return times
