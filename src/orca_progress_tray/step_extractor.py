"""Step extraction from journal / session / transcript / tool-call rows.

Covers retry-status parsing, journal step queries with the (epoch,
last_sequence) cache, OpenCode DB fallback throttling, live-work session
candidates and Bot home-chat live turns.  All reads are read-only; no Qt.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from .db_queries import (
    _cached_columns,
    _clean_space,
    _row_get,
    _safe_json,
    _table_exists,
    classify_executor_label,
    friendly_model_label,
    ms_to_seconds,
    parse_timestamp,
)
from .steps import (
    StepInfo,
    basename,
    parse_step_from_journal_row,
)

BACKGROUND_TASK_ACTIVE_STATES = ("working", "running", "pending", "in_progress")
# A Bot home-chat record whose lease heartbeat is older than this is treated
# as stale (no ghost cards after a crash / Orca shutdown).
BOT_SESSION_STALE_SECONDS = 180.0

TOOL_SUMMARIES = {
    "read": "读取文件",
    "read_file": "读取文件",
    "view": "读取文件",
    "cat": "读取文件",
    "edit": "编辑代码",
    "edit_file": "编辑代码",
    "apply_patch": "编辑代码",
    "replace": "编辑代码",
    "str_replace": "编辑代码",
    "patch": "编辑代码",
    "write": "写入文件",
    "write_file": "写入文件",
    "create_file": "写入文件",
    "grep": "检索代码",
    "search": "检索代码",
    "glob": "检索代码",
    "find": "检索代码",
    "codesearch": "检索代码",
    "webfetch": "检索资料",
    "websearch": "检索资料",
    "web_search": "检索资料",
    "fetch": "检索资料",
    "bash": "调用工具：bash",
    "shell": "调用工具：shell",
    "exec": "调用工具：exec",
    "run": "调用工具：run",
    "terminal": "调用工具：terminal",
    "task": "调度子任务",
    "todowrite": "更新任务清单",
    "todo_write": "更新任务清单",
    "question": "等待回答",
    "skill": "加载技能",
}

RETRY_ATTEMPT_RE = re.compile(r"\bRetry\s+(\d+)\b", re.IGNORECASE)
_RETRY_TEXT_MARKERS = (
    "retrying",
    "retry ",
    "temporary problem",
    "econnreset",
    "enotfound",
    "etimedout",
    "usage limit",
    "rate limit",
    "rate-limited",
    "can't reach",
    "timed out waiting for websocket",
    "socket connection was closed unexpectedly",
    "用量上限",
    "限流",
    "重试",
)


@dataclass
class RetryStatus:
    """Latest provider API retry / disconnect / rate-limit status for a session."""

    active: bool = False
    reason_kind: str = ""  # network | rate_limit | timeout | retry
    code: str = ""  # ECONNRESET | ENOTFOUND | ETIMEDOUT | usage limit | 429 ...
    message: str = ""  # raw status note (newlines preserved for tooltip)
    retry_count: int = 0
    started_at: float = 0.0
    observed_at: float = 0.0


@dataclass
class SessionInfo:
    session_id: str
    last_activity_at: float = 0.0
    stage: str = ""
    last_progress_at: float = 0.0
    retry: RetryStatus = field(default_factory=RetryStatus)
    step: Any = None


@dataclass
class LiveWorkSession:
    session_id: str
    last_activity_at: float = 0.0
    stage: str = ""
    title: str = "Orca 会话后台任务"
    last_progress_at: float = 0.0
    retry: RetryStatus = field(default_factory=RetryStatus)
    step: Any = None


@dataclass
class BotLiveSession:
    """A Bot's own conversation (e.g. Home Chat) caught in a live turn."""

    session_id: str
    bot: str = "Bot"
    bot_id: str = ""
    title: str = "Bot 对话执行中"
    stage: str = "正在处理…"
    executor: str = "Bot"
    executor_kind: str = "other"
    started_at: float = 0.0
    last_activity_at: float = 0.0
    last_progress_at: float = 0.0
    background_command: str = ""
    background_started_at: float = 0.0
    step: Any = None


# ---------------------------------------------------------------------------
# Retry / journal row parsing helpers
# ---------------------------------------------------------------------------


def summarize_tool_name(name: Any) -> str:
    raw = str(name or "").strip()
    if not raw:
        return "调用工具中…"
    key = raw.lower()
    if key in TOOL_SUMMARIES:
        return TOOL_SUMMARIES[key]
    # Strip MCP / namespaces such as "mcp__server__read".
    tail = key.rsplit("__", 1)[-1]
    if tail in TOOL_SUMMARIES:
        return TOOL_SUMMARIES[tail]
    return f"调用工具：{raw[:24]}"


def _extract_block_text(blocks: Any) -> str:
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []
    for block in blocks:
        if isinstance(block, dict):
            text = block.get("text") or block.get("content")
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        elif isinstance(block, str) and block.strip():
            parts.append(block.strip())
    return "\n".join(parts)


def format_stalled_compact_duration(seconds: float) -> str:
    """Compact duration used in warning subtitles: 45s / 44m / 1h 12m."""

    total = max(0, int(float(seconds or 0.0)))
    if total < 60:
        return f"{total}s"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h {mins:02d}m" if mins else f"{hours}h"


def _status_fields_from_payload(payload_json: Any) -> tuple[str, str, int]:
    """Extract (text, failure_kind, retry_attempt) from an Orca status row."""

    payload = _safe_json(payload_json)
    if not isinstance(payload, dict):
        if isinstance(payload_json, str):
            raw_text = payload_json.strip()
            match = RETRY_ATTEMPT_RE.search(raw_text)
            attempt = int(match.group(1)) if match else 0
            return raw_text, "", attempt
        return "", "", 0
    body = payload.get("body")
    if not isinstance(body, dict):
        body = {}
    text = body.get("text") or payload.get("text") or payload.get("note") or ""
    if not isinstance(text, str):
        text = str(text)
    failure = body.get("failure")
    if not isinstance(failure, dict):
        failure = payload.get("failure") if isinstance(payload.get("failure"), dict) else {}
    failure_kind = str(failure.get("kind") or payload.get("failure_kind") or "")
    attempt = 0
    retry_obj = failure.get("retry") if isinstance(failure.get("retry"), dict) else {}
    for candidate in (
        retry_obj.get("attempt"),
        failure.get("attempt"),
        payload.get("retry_count"),
    ):
        try:
            value = int(candidate)
        except (TypeError, ValueError):
            continue
        if value > attempt:
            attempt = value
    if attempt <= 0:
        match = RETRY_ATTEMPT_RE.search(text)
        if match:
            try:
                attempt = int(match.group(1))
            except (TypeError, ValueError):
                attempt = 0
    return text.strip(), failure_kind, attempt


def looks_like_retry_status(text: Any, failure_kind: Any = "") -> bool:
    """True for provider retrying / disconnect / rate-limit status notes."""

    blob = str(text or "").lower()
    kind = str(failure_kind or "").lower()
    if any(token in kind for token in ("retry", "ratelimit", "rate_limit", "usage")):
        return True
    if not blob:
        return False
    if re.search(r"\b429\b", blob):
        return True
    return any(marker in blob for marker in _RETRY_TEXT_MARKERS)


def classify_retry_status(text: Any, failure_kind: Any = "") -> tuple[str, str]:
    """Return (reason_kind, short_error_code) from a retry status note."""

    raw = str(text or "")
    blob = raw.lower()
    kind = str(failure_kind or "").lower()
    if "usage limit" in blob or "用量上限" in raw or "usage_limit" in kind:
        return "rate_limit", "usage limit"
    if (
        "rate limit" in blob
        or "rate-limited" in blob
        or "限流" in raw
        or re.search(r"\b429\b", blob)
    ):
        if re.search(r"\b429\b", blob):
            return "rate_limit", "429"
        if "rate limit" in blob:
            return "rate_limit", "rate limit"
        return "rate_limit", "rate-limited"
    if "econnreset" in blob or "socket connection was closed" in blob:
        return "network", "ECONNRESET"
    if "enotfound" in blob or "can't reach" in blob or "getaddrinfo" in blob:
        return "network", "ENOTFOUND" if "enotfound" in blob else "Can't reach"
    if "etimedout" in blob or "timed out" in blob or "websocket" in blob or "timeout" in blob:
        return "timeout", "ETIMEDOUT" if "etimedout" in blob else "timeout"
    return "retry", "Retrying"


def parse_retry_status(payload_json: Any, observed_at: float = 0.0) -> Optional[RetryStatus]:
    """Parse one ``kind='status'`` payload into :class:`RetryStatus` when retrying."""

    text, failure_kind, attempt = _status_fields_from_payload(payload_json)
    if not looks_like_retry_status(text, failure_kind):
        return None
    reason_kind, code = classify_retry_status(text, failure_kind)
    return RetryStatus(
        active=True,
        reason_kind=reason_kind,
        code=code,
        message=text or f"{reason_kind} ({code})",
        retry_count=attempt,
        started_at=float(observed_at or 0.0),
        observed_at=float(observed_at or 0.0),
    )


def build_retry_summary(retry: RetryStatus, now: float) -> str:
    """Chinese one-line warning subtitle for a retry-stalled task."""

    elapsed = max(0.0, float(now) - float(retry.started_at or retry.observed_at or now))
    duration = format_stalled_compact_duration(elapsed)
    kind = retry.reason_kind
    code = retry.code or "Retrying"
    if kind == "rate_limit":
        if code == "usage limit":
            return "模型额度受限（usage limit）· 需切换模型"
        return f"模型限流重试中（{code}）· 已停滞 {duration}"
    if kind == "network":
        if code == "ECONNRESET":
            return f"模型断连重试中（ECONNRESET）· 已停滞 {duration}"
        if code == "ENOTFOUND":
            return f"网络无法连接（ENOTFOUND）· 已停滞 {duration}"
        return f"网络无法连接（{code}）· 已停滞 {duration}"
    if kind == "timeout":
        return f"模型响应超时（{code}）· 已停滞 {duration}"
    retry_extra = f" · 已重试 {retry.retry_count} 次" if retry.retry_count >= 2 else ""
    return f"模型 API 重试中（Retrying）{retry_extra} · 已停滞 {duration}"


def stage_from_journal_row(
    kind: Any,
    message_role: Any,
    assistant_prose: Any,
    payload_json: Any,
) -> str:
    """Turn one ``journal_items`` row into a short Chinese stage summary."""

    payload = _safe_json(payload_json) or {}
    body = payload.get("body") if isinstance(payload, dict) else {}
    if not isinstance(body, dict):
        body = {}
    row_kind = str(kind or body.get("kind") or "").strip().lower()
    role = str(message_role or body.get("role") or "").strip().lower()
    prose = 1 if str(assistant_prose) in ("1", "True", "true") else 0

    if row_kind == "status":
        retry = parse_retry_status(payload_json, 0.0)
        if retry is not None:
            if retry.reason_kind == "rate_limit" and retry.code == "usage limit":
                return "模型额度受限 · 等待切换模型"
            return "模型 API 重试中…"
        return ""
    if row_kind == "tool-call":
        name = body.get("name") or body.get("toolName") or payload.get("name")
        return summarize_tool_name(name)
    if row_kind == "message":
        if role == "reasoning":
            return "模型深度推理中…"
        if prose:
            return "正在输出阶段回复…"
        blocks = body.get("blocks")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "background-task":
                    state = str(block.get("state") or "").lower()
                    if state in ("working", "running", "in_progress", "pending"):
                        return "后台命令运行中…"
            text = _extract_block_text(blocks)
            if role == "assistant" and text:
                if text.strip().upper().replace(" ", "_") in ("NO_REPLY", "_NO_REPLY"):
                    return "正在推进后续步骤…"
                return "正在输出阶段回复…"
        if role in ("assistant", "model") and not blocks:
            return "正在输出阶段回复…"
        if role == "user":
            return "正在处理新指令…"
    return ""


def background_tasks_from_payload(payload_json: Any) -> list[dict[str, Any]]:
    """Extract ``background-task`` blocks from a journal message payload."""

    payload = _safe_json(payload_json)
    if not isinstance(payload, dict):
        return []
    body = payload.get("body")
    if not isinstance(body, dict):
        return []
    blocks = body.get("blocks")
    if not isinstance(blocks, list):
        return []
    found: list[dict[str, Any]] = []
    for block in blocks:
        if isinstance(block, dict) and str(block.get("type") or "").strip().lower() == "background-task":
            found.append(block)
    return found


def background_task_is_active(block: dict[str, Any]) -> bool:
    """Return True only while a background command task is really running."""

    state = str(block.get("state") or "").strip().lower()
    if state not in BACKGROUND_TASK_ACTIVE_STATES:
        return False
    if block.get("settledAt"):
        return False
    return True


def summarize_background_command(label: Any, limit: int = 56) -> str:
    """Compact Chinese-friendly summary of a running background shell command.

    Prefers the final command in a ``;``/``&&`` chain and collapses a Python
    invocation to ``<module> <args>`` (e.g. ``invoice_collector.cli run ...``).
    """

    text = _clean_space(label)
    if not text:
        return "后台命令"
    segments = [
        seg.strip()
        for seg in re.split(r"\s*(?:&&|\|\||;|\r?\n)\s*", text)
        if seg and seg.strip()
    ]
    segment = segments[-1] if segments else text
    segment = segment.strip().lstrip("&").strip()
    summary = ""
    py_match = re.search(r"(?i)\b[^\s\"']*python(?:\.exe)?\b(.*)$", segment)
    if py_match:
        tail = py_match.group(1)
        module_match = re.search(r"(?:^|\s)-m\s+([A-Za-z0-9_.]+)(.*)$", tail)
        if module_match:
            summary = f"{module_match.group(1)}{module_match.group(2)}"
    if not summary:
        tokens = segment.split()
        if tokens:
            executable = tokens[0].strip("\"'")
            exe_name = basename(executable) or executable
            rest = " ".join(tokens[1:])
            summary = f"{exe_name} {rest}".strip() if rest else exe_name
        else:
            summary = segment
    summary = _clean_space(summary)
    if len(summary) > limit:
        summary = summary[: max(0, limit - 1)].rstrip() + "…"
    return summary


# ---------------------------------------------------------------------------
# Journal step extraction (Q0 cache / Q1 recent rows / Q2 root tool rows)
# ---------------------------------------------------------------------------


def empty_step_pack() -> dict[str, Any]:
    return {
        "step": None,
        "stage": "",
        "last_progress_at": 0.0,
        "retry": RetryStatus(),
        "chat_last_activity_at": 0.0,
        "has_tool_call": False,
        "cache_hit": False,
        "observed_at": 0.0,
        "stale": False,
    }


def fields_from_step(
    collector: Any,
    info: StepInfo,
    now: float,
    *,
    command: str = "",
    base_at: Optional[float] = None,
) -> dict[str, Any]:
    start = float(base_at or info.step_started_at or 0.0)
    silent = max(0.0, float(now) - start) if start > 0 else 0.0
    fields = info.as_dict()
    fields["step_silent_seconds"] = silent
    fields["step_observed_at"] = float(now)
    fields["step_stuck_level"] = collector._classify_step_stuck(
        silent, info.step_state, command or info.step_detail
    )
    fields["step_stale"] = False
    return fields


def cached_step_pack(collector: Any, cached: dict[str, Any], now: float) -> dict[str, Any]:
    raw_fields = cached.get("fields")
    if not raw_fields:
        return {
            "step": None,
            "stage": str(cached.get("stage") or ""),
            "last_progress_at": float(cached.get("last_progress_at") or 0.0),
            "retry": cached.get("retry") or RetryStatus(),
            "chat_last_activity_at": float(cached.get("chat_last_activity_at") or 0.0),
            "has_tool_call": bool(cached.get("has_tool_call")),
            "cache_hit": True,
            "observed_at": float(cached.get("observed_at") or 0.0),
            "stale": False,
        }
    fields = dict(raw_fields)
    base_at = float(cached.get("base_at") or 0.0)
    silent = max(0.0, float(now) - base_at) if base_at > 0 else 0.0
    fields["step_silent_seconds"] = silent
    fields["step_stuck_level"] = collector._classify_step_stuck(
        silent, str(fields.get("step_state") or ""), str(cached.get("command") or "")
    )
    fields["step_stale"] = False
    return {
        "step": fields,
        "stage": str(cached.get("stage") or ""),
        "last_progress_at": float(cached.get("last_progress_at") or 0.0),
        "retry": cached.get("retry") or RetryStatus(),
        "chat_last_activity_at": float(cached.get("chat_last_activity_at") or 0.0),
        "has_tool_call": bool(cached.get("has_tool_call")),
        "cache_hit": True,
        "observed_at": float(cached.get("observed_at") or 0.0),
        "stale": False,
    }


def store_step_cache(collector: Any, session_id: str, entry: dict[str, Any]) -> None:
    if session_id in collector._step_cache:
        collector._step_cache.pop(session_id, None)
    collector._step_cache[session_id] = entry
    while len(collector._step_cache) > collector._max_step_cache:
        collector._step_cache.popitem(last=False)


def _journal_select_sql(cols: set[str]) -> str:
    def col_expr(name: str, fallback: str) -> str:
        return name if name in cols else f"{fallback} AS {name}"

    return ", ".join(
        [
            "sequence",
            col_expr("epoch", "''"),
            col_expr("sequence_index", "0"),
            col_expr("ordinal", "rowid"),
            col_expr("item_id", "''"),
            "kind",
            "message_role",
            "assistant_prose",
            col_expr("lifecycle_state", "''"),
            col_expr("revision", "0"),
            "payload_json",
            "placement_json",
            col_expr("live_work", "0"),
        ]
    )


def _load_journal_chat_state(
    conn: Any, session_id: str, modern: bool
) -> tuple[Optional[str], Optional[int], float]:
    epoch: Optional[str] = None
    last_sequence: Optional[int] = None
    chat_last_activity_at = 0.0
    if not modern:
        return epoch, last_sequence, chat_last_activity_at
    chat_cols = set(_cached_columns(conn, "journal_chat_state"))
    if not {"epoch", "last_sequence"} <= chat_cols:
        return epoch, last_sequence, chat_last_activity_at
    try:
        row = conn.execute(
            "SELECT epoch, last_sequence, last_activity_at "
            "FROM journal_chat_state WHERE session_id = ? LIMIT 1",
            (session_id,),
        ).fetchone()
    except Exception:
        row = None
    if row is not None:
        epoch = str(_row_get(row, "epoch") or "")
        try:
            last_sequence = int(_row_get(row, "last_sequence") or 0)
        except (TypeError, ValueError):
            last_sequence = 0
        chat_last_activity_at = ms_to_seconds(_row_get(row, "last_activity_at"))
    return epoch, last_sequence, chat_last_activity_at


def _query_recent_journal_rows(
    conn: Any,
    session_id: str,
    cols: set[str],
    modern: bool,
    epoch: Optional[str],
) -> tuple[list[Any], Optional[Exception]]:
    select_sql = _journal_select_sql(cols)
    where = "WHERE session_id = ?"
    params: list[Any] = [session_id]
    if modern:
        where += " AND hidden = 0"
        if epoch is not None:
            where += " AND epoch = ?"
            params.append(epoch)
        if "sequence_index" in cols and "ordinal" in cols:
            order = "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC"
        else:
            order = "ORDER BY sequence DESC"
        limit = 8
    else:
        order = "ORDER BY sequence DESC"
        limit = 8
    limit_sql = f" LIMIT {limit}"
    rows: list[Any] = []
    query_failed: Optional[Exception] = None
    if modern and epoch is not None and "sequence_index" in cols and "ordinal" in cols:
        indexed_sql = (
            f"SELECT {select_sql} FROM journal_items INDEXED BY journal_items_visible_position "
            f"{where} {order}{limit_sql}"
        )
        try:
            rows = conn.execute(indexed_sql, tuple(params)).fetchall()
            indexed_failed = False
        except Exception:
            rows = []
            indexed_failed = True
    else:
        indexed_failed = False
    if not rows and not (modern and epoch is not None and not indexed_failed):
        plain_sql = f"SELECT {select_sql} FROM journal_items {where} {order}{limit_sql}"
        try:
            rows = conn.execute(plain_sql, tuple(params)).fetchall()
        except Exception as exc:
            query_failed = exc
            rows = []
    elif indexed_failed:
        plain_sql = f"SELECT {select_sql} FROM journal_items {where} {order}{limit_sql}"
        try:
            rows = conn.execute(plain_sql, tuple(params)).fetchall()
        except Exception as exc:
            query_failed = exc
            rows = []
    return rows, query_failed


def _row_infos(rows: list[Any]) -> list[tuple[Any, str, float]]:
    row_infos: list[tuple[Any, str, float]] = []
    for row in rows:
        kind = str(_row_get(row, "kind") or "").strip().lower()
        placement = _safe_json(_row_get(row, "placement_json"))
        obs = (
            ms_to_seconds(placement.get("observedAt"))
            if isinstance(placement, dict)
            else 0.0
        )
        row_infos.append((row, kind, obs))
    return row_infos


def _legacy_stage(row_infos: list[tuple[Any, str, float]]) -> str:
    stage = ""
    for row, _kind, _obs in row_infos:
        stage = stage_from_journal_row(
            _row_get(row, "kind"),
            _row_get(row, "message_role"),
            _row_get(row, "assistant_prose"),
            _row_get(row, "payload_json"),
        )
        if stage:
            break
    return stage


def _row_metrics(row_infos: list[tuple[Any, str, float]]) -> dict[str, Any]:
    last_progress = 0.0
    observed = 0.0
    latest_visible_seq = 0
    has_tool_call = False
    for row, kind, obs in row_infos:
        if obs:
            observed = max(observed, obs)
        try:
            seq = int(_row_get(row, "sequence") or 0)
        except (TypeError, ValueError):
            seq = 0
        if kind in ("tool-call", "message"):
            last_progress = max(last_progress, obs)
        if kind == "tool-call":
            has_tool_call = True
        if kind != "status" and seq > latest_visible_seq:
            latest_visible_seq = seq
    return {
        "last_progress": last_progress,
        "observed": observed,
        "latest_visible_seq": latest_visible_seq,
        "has_tool_call": has_tool_call,
    }


def _retry_from_rows(row_infos: list[tuple[Any, str, float]], latest_visible_seq: int) -> RetryStatus:
    retry = RetryStatus()
    parsed_status: list[tuple[int, float, Optional[RetryStatus]]] = []
    for row, kind, obs in row_infos:
        if kind != "status":
            continue
        try:
            seq = int(_row_get(row, "sequence") or 0)
        except (TypeError, ValueError):
            seq = 0
        parsed_status.append(
            (seq, obs, parse_retry_status(_row_get(row, "payload_json"), obs))
        )
    if parsed_status:
        latest_seq, latest_obs, latest_retry = parsed_status[0]
        superseded = latest_visible_seq > latest_seq
        if latest_retry is not None and not superseded:
            streak: list[tuple[int, float, RetryStatus]] = []
            for seq, obs, parsed in parsed_status:
                if parsed is None:
                    break
                if latest_visible_seq and seq < latest_visible_seq:
                    break
                streak.append((seq, obs, parsed))
            if streak:
                earliest = min(
                    (obs for _, obs, _ in streak if obs > 0), default=latest_obs
                )
                if earliest <= 0:
                    earliest = latest_obs
                retry_count = max(parsed.retry_count for _, _, parsed in streak)
                retry = RetryStatus(
                    active=True,
                    reason_kind=latest_retry.reason_kind,
                    code=latest_retry.code,
                    message=latest_retry.message,
                    retry_count=max(retry_count, latest_retry.retry_count),
                    started_at=earliest,
                    observed_at=latest_obs,
                )
    return retry


def _choose_step_from_rows(
    row_infos: list[tuple[Any, str, float]],
) -> tuple[Optional[StepInfo], Optional[tuple[StepInfo, float]]]:
    step_info: Optional[StepInfo] = None
    completed_tool: Optional[tuple[StepInfo, float]] = None
    for row, kind, obs in row_infos:
        if kind not in ("tool-call", "message", "status", "approval", "question", "diff"):
            continue
        info = parse_step_from_journal_row(
            _row_get(row, "kind"),
            _row_get(row, "message_role"),
            _row_get(row, "assistant_prose"),
            _row_get(row, "lifecycle_state"),
            _row_get(row, "payload_json"),
            _row_get(row, "placement_json"),
        )
        if info.step_source != "journal":
            continue
        if kind == "status":
            if info.step_kind == "retry" and info.step_label:
                step_info = info
                break
            continue
        if kind == "tool-call":
            if info.step_state in ("done", "error"):
                completed_tool = (info, obs)
                break
            if info.step_label:
                step_info = info
                break
            continue
        if info.step_label:
            step_info = info
            break
    return step_info, completed_tool


def _query_q2_root_tools(
    conn: Any,
    session_id: str,
    epoch: str,
    last_progress: float,
    now_value: float,
) -> tuple[Optional[StepInfo], float, bool]:
    q2_cols = (
        "sequence, sequence_index, ordinal, item_id, kind, lifecycle_state, "
        "revision, payload_json, placement_json"
    )
    where2 = (
        "WHERE session_id = ? AND epoch = ? AND hidden = 0 AND root = 1 "
        "AND kind IN ('tool-call','diff')"
    )
    order2 = "ORDER BY sequence DESC, sequence_index DESC, ordinal DESC LIMIT 3"
    q2_rows: list[Any] = []
    try:
        q2_rows = conn.execute(
            f"SELECT {q2_cols} FROM journal_items INDEXED BY journal_items_status_tool "
            f"{where2} {order2}",
            (session_id, epoch),
        ).fetchall()
    except Exception:
        try:
            q2_rows = conn.execute(
                f"SELECT {q2_cols} FROM journal_items {where2} {order2}",
                (session_id, epoch),
            ).fetchall()
        except Exception:
            q2_rows = []
    for q2row in q2_rows:
        info = parse_step_from_journal_row(
            _row_get(q2row, "kind"),
            None,
            0,
            _row_get(q2row, "lifecycle_state"),
            _row_get(q2row, "payload_json"),
            _row_get(q2row, "placement_json"),
        )
        if info.step_source != "journal":
            continue
        placement = _safe_json(_row_get(q2row, "placement_json"))
        obs = (
            ms_to_seconds(placement.get("observedAt"))
            if isinstance(placement, dict)
            else 0.0
        )
        if info.step_state == "running" and info.step_label:
            return info, 0.0, True
        if info.step_state in ("done", "error"):
            base = float(last_progress or obs or now_value)
            return (
                StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="等待模型响应",
                    step_tool=info.step_tool,
                    step_started_at=base,
                    step_source="journal",
                ),
                base,
                True,
            )
    return None, 0.0, False


def collect_step_info(
    collector: Any,
    conn: Any,
    session_id: str,
    now: Optional[float] = None,
    errors: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Read-only step extraction from ``journal_items`` (Q0/Q1/Q2 + cache)."""

    if not session_id:
        return empty_step_pack()
    now_value = float(collector.now_func() if now is None else now)
    cols = set(_cached_columns(conn, "journal_items"))
    if not cols or not {"sequence", "kind", "payload_json", "placement_json"} <= cols:
        return empty_step_pack()
    modern = {"epoch", "hidden"} <= cols

    # ---- Q0: session journal state (PK lookup, enables the cache) ----------
    epoch, last_sequence, chat_last_activity_at = _load_journal_chat_state(
        conn, session_id, modern
    )
    if epoch is not None and last_sequence is not None:
        cached = collector._step_cache.get(session_id)
        if (
            cached is not None
            and cached.get("epoch") == epoch
            and cached.get("last_sequence") == last_sequence
        ):
            collector._step_cache.move_to_end(session_id)
            return cached_step_pack(collector, cached, now_value)

    # ---- Q1: recent visible journal rows (index-ordered, no temp sort) ----
    rows, query_failed = _query_recent_journal_rows(conn, session_id, cols, modern, epoch)
    if query_failed is not None:
        if isinstance(errors, list):
            errors.append(f"journal step query failed for {session_id}: {query_failed}")
        cached = collector._step_cache.get(session_id)
        if cached is not None:
            pack = cached_step_pack(collector, cached, now_value)
            pack["stale"] = True
            if pack["step"]:
                pack["step"]["step_stale"] = True
            return pack
        return empty_step_pack()

    row_infos = _row_infos(rows)
    stage = _legacy_stage(row_infos)
    metrics = _row_metrics(row_infos)
    retry = _retry_from_rows(row_infos, metrics["latest_visible_seq"])
    last_progress = metrics["last_progress"]
    observed = metrics["observed"]
    has_tool_call = metrics["has_tool_call"]

    # ---- Choose the current step from Q1 rows (newest first) --------------
    step_info, completed_tool = _choose_step_from_rows(row_infos)
    base_at = 0.0
    if step_info is None and completed_tool is not None:
        done_info, done_obs = completed_tool
        step_info = StepInfo(
            step_kind="model",
            step_state="awaiting_model",
            step_label="等待模型响应",
            step_tool=done_info.step_tool,
            step_started_at=float(last_progress or done_obs or now_value),
            step_source="journal",
        )
        base_at = float(last_progress or done_obs or now_value)

    # ---- Q2: latest root tool rows (only when Q1 yielded no step) --------
    if step_info is None and modern and "root" in cols and epoch is not None:
        q2_info, q2_base, q2_tool = _query_q2_root_tools(
            conn, session_id, epoch, last_progress, now_value
        )
        if q2_info is not None:
            step_info = q2_info
            base_at = q2_base
            if q2_tool:
                has_tool_call = True

    if step_info is None:
        pack = {
            "step": None,
            "stage": stage,
            "last_progress_at": last_progress,
            "retry": retry,
            "chat_last_activity_at": chat_last_activity_at,
            "has_tool_call": has_tool_call,
            "cache_hit": False,
            "observed_at": observed,
            "stale": False,
        }
        if epoch is not None and last_sequence is not None:
            store_step_cache(
                collector,
                session_id,
                {
                    "epoch": epoch,
                    "last_sequence": last_sequence,
                    "fields": None,
                    **{k: v for k, v in pack.items() if k != "step"},
                },
            )
        return pack

    if step_info.step_state == "awaiting_model":
        if base_at <= 0:
            base_at = float(last_progress or step_info.step_started_at or now_value)
    else:
        base_at = float(step_info.step_started_at or observed or now_value)
    command_text = step_info.step_detail if step_info.step_kind == "tool" else ""
    if step_info.step_label.startswith("模型 API 重试"):
        command_text = ""
    fields = fields_from_step(
        collector, step_info, now_value, command=command_text, base_at=base_at
    )
    fields["step_source"] = "journal"
    cache_command = command_text
    pack = {
        "step": fields,
        "stage": stage,
        "last_progress_at": last_progress,
        "retry": retry,
        "chat_last_activity_at": chat_last_activity_at,
        "has_tool_call": has_tool_call,
        "cache_hit": False,
        "observed_at": observed,
        "stale": False,
    }
    if epoch is not None and last_sequence is not None:
        store_step_cache(
            collector,
            session_id,
            {
                "epoch": epoch,
                "last_sequence": last_sequence,
                "fields": dict(fields),
                "base_at": base_at,
                "command": cache_command,
                **{
                    k: v
                    for k, v in pack.items()
                    if k not in ("step", "cache_hit")
                },
            },
        )
    return pack


# ---------------------------------------------------------------------------
# Dispatch fallbacks (progress_note / terminal_tail)
# ---------------------------------------------------------------------------


def build_dispatch_fallbacks(
    collector: Any,
    conn: Optional[Any],
    workers: Iterable[Any],
    now: float,
) -> dict[str, dict[str, Any]]:
    """Build step fallbacks for workers from in-memory fields + terminal tail."""

    fallbacks: dict[str, dict[str, Any]] = {}
    need_tail: list[Any] = []
    for worker in workers:
        wd_state = str(worker.state or "").strip().lower()
        note = str(worker.progress_note or "").strip()
        started = float(worker.progress_updated_ts or 0.0) or float(worker.started_at or 0.0) or float(now)
        step: Optional[StepInfo] = None
        if wd_state == "starting":
            step = StepInfo(
                step_kind="queue",
                step_state="queued",
                step_label="正在启动 / 排队中",
                step_detail=note[:200],
                step_started_at=started,
                step_source="progress_note",
            )
        elif note:
            clean = _clean_space(note)
            label = clean if len(clean) <= 28 else clean[:27].rstrip() + "…"
            step = StepInfo(
                step_kind="note",
                step_state="running",
                step_label=label or "执行中…",
                step_detail=clean[:200],
                step_started_at=started,
                step_source="progress_note",
            )
        else:
            need_tail.append(worker)
        if step is not None:
            fallbacks[worker.dispatch_id] = fields_from_step(
                collector, step, now, command=step.step_detail
            )
    if need_tail and conn is not None:
        try:
            has_tail = _table_exists(conn, "worker_terminal_archives")
        except Exception:
            has_tail = False
        if has_tail:
            ids = [worker.dispatch_id for worker in need_tail]
            placeholders = ",".join("?" for _ in ids)
            try:
                rows = conn.execute(
                    "SELECT dispatch_id, content, created_at FROM worker_terminal_archives "
                    f"WHERE kind = 'terminal_tail' AND dispatch_id IN ({placeholders}) "
                    "ORDER BY created_at DESC",
                    tuple(ids),
                ).fetchall()
            except Exception:
                rows = []
            by_id: dict[str, Any] = {}
            for row in rows:
                did = str(_row_get(row, "dispatch_id") or "")
                if did and did not in by_id:
                    by_id[did] = row
            for worker in need_tail:
                row = by_id.get(worker.dispatch_id)
                if row is None:
                    continue
                content = str(_row_get(row, "content") or "")
                lines = [line.strip() for line in content.splitlines() if line.strip()]
                tail = lines[-1] if lines else ""
                if not tail:
                    continue
                clean = _clean_space(tail)
                step = StepInfo(
                    step_kind="note",
                    step_state="running",
                    step_label=(
                        clean if len(clean) <= 28 else clean[:27].rstrip() + "…"
                    ),
                    step_detail=_clean_space(content)[-200:],
                    step_started_at=parse_timestamp(_row_get(row, "created_at"))
                    or float(now),
                    step_source="terminal_tail",
                )
                fallbacks[worker.dispatch_id] = fields_from_step(
                    collector, step, now, command=step.step_detail
                )
    return fallbacks


# ---------------------------------------------------------------------------
# OpenCode DB fallback + session info
# ---------------------------------------------------------------------------


def collect_session_provider(
    collector: Any, conn: Any, session_id: str
) -> tuple[str, str]:
    """Return (provider, adopted_native_id) from agent_session_records."""

    if not session_id:
        return "", ""
    cols = set(_cached_columns(conn, "agent_session_records"))
    if not cols or "session_id" not in cols or "record_json" not in cols:
        return "", ""
    adopted_expr = "adopted_native_id" if "adopted_native_id" in cols else "'' AS adopted_native_id"
    try:
        row = conn.execute(
            f"SELECT record_json, {adopted_expr} FROM agent_session_records "
            "WHERE session_id = ? LIMIT 1",
            (session_id,),
        ).fetchone()
    except Exception:
        return "", ""
    if row is None:
        return "", ""
    record = _safe_json(_row_get(row, "record_json"))
    provider = ""
    native = str(_row_get(row, "adopted_native_id") or "")
    if isinstance(record, dict):
        provider = str(record.get("provider") or "").strip().lower()
        if not native:
            chain = record.get("providerHandleChain")
            if isinstance(chain, list) and chain:
                last = chain[-1] if isinstance(chain[-1], dict) else {}
                handle = last.get("handle") if isinstance(last, dict) else {}
                if isinstance(handle, dict):
                    native = str(
                        handle.get("nativeId")
                        or handle.get("sessionId")
                        or handle.get("threadId")
                        or ""
                    )
    return provider, native


def opencode_throttled(collector: Any, native_id: str, now: float) -> bool:
    last = float(collector._opencode_last_check.get(native_id, 0.0) or 0.0)
    if last > 0 and now - last < collector._opencode_min_interval:
        return True
    collector._opencode_call_times = [
        ts for ts in collector._opencode_call_times if ts > now - 60.0
    ]
    if len(collector._opencode_call_times) >= collector._opencode_global_per_minute:
        return True
    return False


def collect_opencode_step(
    collector: Any,
    native_id: str,
    now: float,
    errors: Optional[list[str]] = None,
) -> Optional[dict[str, Any]]:
    """Q5 fallback: OpenCode session_part (15s/session, <=4/min globally)."""

    if not native_id or collector.opencode_db is None:
        return None
    if opencode_throttled(collector, native_id, now):
        return None
    collector._opencode_last_check[native_id] = float(now)
    collector._opencode_call_times.append(float(now))
    try:
        conn = collector._open_ro(collector.opencode_db)
    except Exception as exc:
        if isinstance(errors, list):
            errors.append(f"opencode.db unreadable: {exc}")
        return None
    try:
        try:
            conn.execute(
                "SELECT id, time_busy, time_idle, idle_outcome, time_updated "
                "FROM session_v2 WHERE id = ? LIMIT 1",
                (native_id,),
            ).fetchone()
            collector._opencode_sql_count += 1
        except Exception:
            return None
        try:
            messages = conn.execute(
                "SELECT id, type, seq, time_created, time_updated, data "
                "FROM session_message WHERE session_id = ? "
                "ORDER BY time_created DESC, id DESC LIMIT 3",
                (native_id,),
            ).fetchall()
            collector._opencode_sql_count += 1
        except Exception:
            return None
        for message in messages:
            msg_time_ms = _row_get(message, "time_created")
            msg_created = ms_to_seconds(msg_time_ms) or float(now)
            msg_data = _safe_json(_row_get(message, "data"))
            if not isinstance(msg_data, dict):
                msg_data = {}
            try:
                parts = conn.execute(
                    "SELECT ordinal, type, call_id, time_created, time_updated, data "
                    "FROM session_part WHERE session_id = ? AND message_id = ? "
                    "ORDER BY ordinal DESC LIMIT 6",
                    (native_id, _row_get(message, "id")),
                ).fetchall()
                collector._opencode_sql_count += 1
            except Exception:
                parts = []
            completed_tool_time = 0.0
            for part in parts:
                pdata = _safe_json(_row_get(part, "data"))
                if not isinstance(pdata, dict):
                    continue
                ptype = str(_row_get(part, "type") or pdata.get("type") or "").lower()
                if ptype == "tool":
                    state_obj = pdata.get("state") if isinstance(pdata.get("state"), dict) else {}
                    status = str(state_obj.get("status") or "").lower()
                    name = str(
                        pdata.get("name")
                        or state_obj.get("name")
                        or state_obj.get("tool")
                        or ""
                    )
                    input_obj = state_obj.get("input") or {}
                    time_obj = state_obj.get("time") if isinstance(state_obj.get("time"), dict) else {}
                    created_ms = time_obj.get("created") or _row_get(part, "time_created")
                    mapped_state = (
                        "running"
                        if status in ("running", "pending", "streaming")
                        else ("completed" if status in ("completed", "done") else status)
                    )
                    payload = {
                        "body": {
                            "kind": "tool-call",
                            "name": name,
                            "input": input_obj,
                            "state": mapped_state,
                        }
                    }
                    placement = {"observedAt": created_ms or msg_time_ms}
                    info = parse_step_from_journal_row(
                        "tool-call",
                        None,
                        0,
                        mapped_state,
                        json.dumps(payload, ensure_ascii=False),
                        json.dumps(placement),
                    )
                    if mapped_state == "running" and info.step_label:
                        info.step_source = "opencode"
                        return fields_from_step(
                            collector,
                            info,
                            now,
                            command=info.step_detail if info.step_kind == "tool" else "",
                        )
                    if mapped_state == "completed":
                        completed_tool_time = max(
                            completed_tool_time,
                            ms_to_seconds(created_ms) or msg_created,
                        )
                elif ptype == "reasoning":
                    info = StepInfo(
                        step_kind="model",
                        step_state="awaiting_model",
                        step_label="模型思考中…",
                        step_started_at=ms_to_seconds(_row_get(part, "time_created"))
                        or msg_created,
                        step_source="opencode",
                    )
                    return fields_from_step(collector, info, now)
                elif ptype == "text":
                    info = StepInfo(
                        step_kind="model",
                        step_state="awaiting_model",
                        step_label="正在输出回复…",
                        step_started_at=ms_to_seconds(_row_get(part, "time_created"))
                        or msg_created,
                        step_source="opencode",
                    )
                    return fields_from_step(collector, info, now)
            if completed_tool_time > 0:
                info = StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="等待模型响应",
                    step_started_at=completed_tool_time,
                    step_source="opencode",
                )
                return fields_from_step(collector, info, now, base_at=completed_tool_time)
            time_obj = msg_data.get("time") if isinstance(msg_data.get("time"), dict) else {}
            if time_obj and not time_obj.get("firstToken"):
                info = StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="等待模型响应",
                    step_started_at=msg_created,
                    step_source="opencode",
                )
                return fields_from_step(collector, info, now, base_at=msg_created)
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def collect_session_info(
    collector: Any,
    conn: Any,
    session_id: str,
    now: Optional[float] = None,
    provider_activity: Optional[dict[str, float]] = None,
) -> SessionInfo:
    if not session_id:
        return SessionInfo("")
    now_value = float(collector.now_func() if now is None else now)
    last_activity = 0.0
    if provider_activity is not None:
        last_activity = float(provider_activity.get(session_id, 0.0) or 0.0)
    elif _table_exists(conn, "journal_provider_activity"):
        try:
            row = conn.execute(
                "SELECT MAX(last_activity_at) AS ts FROM journal_provider_activity WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            last_activity = max(last_activity, ms_to_seconds(_row_get(row, "ts")))
        except Exception:
            pass
    pack = collect_step_info(collector, conn, session_id, now_value)
    last_activity = max(
        last_activity, float(pack.get("chat_last_activity_at") or 0.0)
    )
    observed = float(pack.get("observed_at") or 0.0)
    # provider/chat timestamps are authoritative; placement time is only a
    # fallback when both journal-activity tables have no row for the session.
    if observed and last_activity <= 0:
        last_activity = observed
    return SessionInfo(
        session_id=session_id,
        last_activity_at=last_activity,
        stage=str(pack.get("stage") or ""),
        last_progress_at=float(pack.get("last_progress_at") or 0.0),
        retry=pack.get("retry") or RetryStatus(),
        step=pack.get("step"),
    )


def attach_opencode_step(
    collector: Any,
    conn: Any,
    info: SessionInfo,
    now: float,
    errors: Optional[list[str]] = None,
) -> SessionInfo:
    """Only when journal gave no useful step: try opencode.db for opencode sessions."""

    if info is None or not info.session_id:
        return info
    step = info.step if isinstance(info.step, dict) else None
    source = str((step or {}).get("step_source") or "")
    label = str((step or {}).get("step_label") or "")
    if step and source not in ("", "none") and label != "等待模型响应":
        return info
    if collector.opencode_db is None:
        return info
    provider, native = collect_session_provider(collector, conn, info.session_id)
    if provider != "opencode" or not native:
        return info
    oc = collect_opencode_step(collector, native, now, errors)
    if oc:
        info.step = oc
    return info


def collect_session_live_candidates(
    conn: Any,
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """One batched query for live_work sessions + open Bot turn records.

    Returns ``(live_ids, open_records)``.  Sessions whose background-task
    row still has ``live_work=1`` are kept even when newer assistant rows
    (e.g. ``NO_REPLY``) carry ``live_work=0``.
    """

    open_records: dict[str, dict[str, Any]] = {}
    live: list[str] = []
    if not _table_exists(conn, "journal_items"):
        return live, open_records
    live_candidates: list[str] = []
    combined_rows: Optional[list[Any]] = None
    try:
        combined_rows = conn.execute(
            "SELECT 'record' AS src, session_id, record_json AS payload FROM agent_session_records "
            "WHERE record_json LIKE '%\"lastTurn\":{\"state\":\"open\"%' "
            "OR record_json LIKE '%\"lastTurn\": {\"state\": \"open\"%' "
            "OR record_json LIKE '%\"lastTurn\":{\"state\":\"running\"%' "
            "OR record_json LIKE '%\"lastTurn\": {\"state\": \"running\"%' "
            "UNION ALL "
            "SELECT 'live', session_id, '' FROM journal_items INDEXED BY journal_items_unsettled "
            "WHERE hidden = 0 AND (lifecycle_state IN ('running','pending') OR live_work = 1) "
            "AND live_work = 1"
        ).fetchall()
    except Exception:
        combined_rows = None
    if combined_rows is not None:
        for row in combined_rows:
            src = str(row[0] or "")
            sid = str(row[1] or "")
            if not sid:
                continue
            if src == "record":
                record = _safe_json(row[2])
                if isinstance(record, dict):
                    open_records[sid] = record
            else:
                live_candidates.append(sid)
    else:
        if _table_exists(conn, "agent_session_records"):
            try:
                rows = conn.execute(
                    "SELECT session_id, record_json FROM agent_session_records "
                    "WHERE record_json LIKE '%\"lastTurn\":{\"state\":\"open\"%' "
                    "OR record_json LIKE '%\"lastTurn\": {\"state\": \"open\"%' "
                    "OR record_json LIKE '%\"lastTurn\":{\"state\":\"running\"%' "
                    "OR record_json LIKE '%\"lastTurn\": {\"state\": \"running\"%'"
                ).fetchall()
            except Exception:
                rows = []
            for row in rows:
                sid = str(_row_get(row, "session_id") or "")
                record = _safe_json(_row_get(row, "record_json"))
                if sid and isinstance(record, dict):
                    open_records[sid] = record
        try:
            rows = conn.execute(
                "SELECT DISTINCT session_id FROM journal_items WHERE live_work = 1 ORDER BY session_id"
            ).fetchall()
        except Exception:
            rows = []
        live_candidates = [str(row[0] or "") for row in rows if row[0]]
    for sid in live_candidates:
        try:
            latest = conn.execute(
                "SELECT live_work FROM journal_items WHERE session_id = ? ORDER BY sequence DESC LIMIT 1",
                (sid,),
            ).fetchone()
        except Exception:
            latest = None
        if latest is not None and latest[0] == 1:
            if sid not in live:
                live.append(sid)
            continue
        if sid in open_records:
            # Open-turn Bot sessions are evaluated (with lease checks) by
            # ``collect_bot_live_sessions``.
            continue
        tasks = latest_background_tasks(conn, sid)
        if any(background_task_is_active(block) for block in tasks.values()):
            if sid not in live:
                live.append(sid)
    return live, open_records


def latest_background_tasks(
    conn: Any, session_id: str
) -> dict[str, dict[str, Any]]:
    """Latest ``background-task`` block per taskId for one session."""

    cols = set(_cached_columns(conn, "journal_items"))
    if "payload_json" not in cols:
        return {}
    clauses = ["session_id = ?", "kind = 'message'", "payload_json LIKE '%background-task%'"]
    if "hidden" in cols:
        clauses.append("hidden = 0")
    if "message_role" in cols:
        clauses.append("message_role = 'system'")
    order = "ORDER BY sequence DESC" + (", revision DESC" if "revision" in cols else "")
    try:
        rows = conn.execute(
            f"SELECT payload_json FROM journal_items WHERE {' AND '.join(clauses)} {order} LIMIT 24",
            (session_id,),
        ).fetchall()
    except Exception:
        return {}
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        for block in background_tasks_from_payload(_row_get(row, "payload_json")):
            task_id = str(
                block.get("taskId")
                or block.get("id")
                or block.get("parentToolUseId")
                or f"{block.get('startedAt')}:{str(block.get('label') or '')[:40]}"
            )
            if task_id not in latest:
                latest[task_id] = block
    return latest


# ---------------------------------------------------------------------------
# Bot live sessions (home chat / own live turn / background command)
# ---------------------------------------------------------------------------


def read_bot_json_identity(directory: Path) -> tuple[str, str]:
    bot_json = directory / "bot.json"
    if not bot_json.is_file():
        return "", ""
    try:
        payload = json.loads(bot_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(payload, dict):
        return "", ""
    return str(payload.get("id") or "").strip(), _clean_space(payload.get("name"))


def resolve_bot_identity(
    collector: Any,
    conn: Any,
    session_id: str,
    record: dict[str, Any],
    bot_names: dict[str, str],
) -> tuple[str, str]:
    """Resolve (bot_id, bot_name) for a Bot home-chat session.

    Freshly reads the Bot's ``bot.json`` from its launchDirectory on every
    call so newly created / renamed Bots appear without restarting.
    """

    launch = str(record.get("launchDirectory") or "").strip()
    if launch:
        root = str(collector.bots_dir)
        root_norm = os.path.normcase(os.path.abspath(root))
        target = os.path.normcase(os.path.abspath(launch))
        prefix = root_norm.rstrip("\\/") + os.sep
        if target.startswith(prefix):
            rel = os.path.relpath(target, root)
            parts = rel.split(os.sep)
            if parts and parts[0] not in ("", ".", ".."):
                bot_dir = collector.bots_dir / parts[0]
                bot_id, name = read_bot_json_identity(bot_dir)
                if bot_id and name:
                    bot_names[bot_id] = name
                if bot_id or name:
                    return bot_id, name
    try:
        row = conn.execute(
            "SELECT payload_json FROM journal_items WHERE session_id = ? AND kind = 'status' "
            "AND payload_json LIKE '%botContext%' ORDER BY sequence DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    except Exception:
        row = None
    if row is not None:
        payload = _safe_json(_row_get(row, "payload_json"))
        body = payload.get("body") if isinstance(payload, dict) else {}
        context = body.get("botContext") if isinstance(body, dict) else {}
        if isinstance(context, dict):
            bot_id = str(context.get("botId") or "").strip()
            if bot_id:
                name = bot_names.get(bot_id, "")
                if name:
                    return bot_id, name
                return bot_id, ""
    return "", ""


def _resolve_open_turn_records(
    conn: Any, open_records: Optional[dict[str, dict[str, Any]]]
) -> tuple[dict[str, dict[str, Any]], dict[str, None]]:
    records: dict[str, dict[str, Any]] = {}
    candidates: dict[str, None] = {}
    if open_records is None:
        if _table_exists(conn, "agent_session_records"):
            try:
                rows = conn.execute(
                    "SELECT session_id, record_json FROM agent_session_records "
                    "WHERE record_json LIKE '%\"lastTurn\":{\"state\":\"open\"%' "
                    "OR record_json LIKE '%\"lastTurn\": {\"state\": \"open\"%' "
                    "OR record_json LIKE '%\"lastTurn\":{\"state\":\"running\"%' "
                    "OR record_json LIKE '%\"lastTurn\": {\"state\": \"running\"%'"
                ).fetchall()
            except Exception:
                rows = []
            for row in rows:
                sid = str(_row_get(row, "session_id") or "")
                record = _safe_json(_row_get(row, "record_json"))
                if sid and isinstance(record, dict):
                    records[sid] = record
                    candidates[sid] = None
    else:
        for sid, record in open_records.items():
            if sid and isinstance(record, dict):
                records[sid] = record
                candidates[sid] = None
    return records, candidates


def _load_missing_actor_records(
    conn: Any,
    records: dict[str, dict[str, Any]],
    candidates: dict[str, None],
) -> None:
    for sid in list(candidates):
        if sid in records or not _table_exists(conn, "agent_session_records"):
            continue
        try:
            row = conn.execute(
                "SELECT record_json FROM agent_session_records WHERE session_id = ? LIMIT 1",
                (sid,),
            ).fetchone()
        except Exception:
            row = None
        if row is not None:
            record = _safe_json(_row_get(row, "record_json"))
            if isinstance(record, dict):
                records[sid] = record


def _read_latest_turn_state(conn: Any, session_id: str) -> tuple[bool, float]:
    try:
        turn_row = conn.execute(
            "SELECT sequence, lifecycle_state, payload_json, placement_json "
            "FROM journal_items WHERE session_id = ? AND kind = 'turn' "
            "ORDER BY sequence DESC LIMIT 1",
            (session_id,),
        ).fetchone()
    except Exception:
        turn_row = None
    journal_turn_running = False
    turn_started = 0.0
    if turn_row is not None:
        lifecycle = str(_row_get(turn_row, "lifecycle_state") or "").strip().lower()
        payload = _safe_json(_row_get(turn_row, "payload_json"))
        body = payload.get("body") if isinstance(payload, dict) else {}
        body = body if isinstance(body, dict) else {}
        state = lifecycle or str(body.get("state") or "").strip().lower()
        journal_turn_running = state in ("running", "pending", "in_progress")
        turn_started = ms_to_seconds(body.get("startedAt"))
        if turn_started <= 0:
            placement = _safe_json(_row_get(turn_row, "placement_json"))
            if isinstance(placement, dict):
                turn_started = ms_to_seconds(placement.get("observedAt"))
    return journal_turn_running, turn_started


def _bot_live_lease(record: dict[str, Any], now: float) -> tuple[bool, float]:
    lease = record.get("lease") if isinstance(record.get("lease"), dict) else {}
    claim = str(lease.get("claimStatus") or "").strip().lower()
    renewed = ms_to_seconds(lease.get("lastRenewedAt")) or ms_to_seconds(
        record.get("updatedAt")
    )
    if lease:
        lease_alive = claim not in (
            "released",
            "expired",
            "dead",
            "stopped",
            "settled",
        ) and (renewed <= 0 or now - renewed <= BOT_SESSION_STALE_SECONDS)
    elif record:
        updated = ms_to_seconds(record.get("updatedAt"))
        lease_alive = updated <= 0 or now - updated <= BOT_SESSION_STALE_SECONDS
    else:
        lease_alive = True
    return lease_alive, renewed


def _bot_live_title(
    collector: Any, conn: Any, session_id: str, record: dict[str, Any]
) -> str:
    raw_title = collect_session_title(conn, session_id)
    title = raw_title[3:].strip() if raw_title.startswith("会话：") else raw_title
    if not title:
        conversation = _clean_space(record.get("conversationName"))
        if conversation and conversation.lower() not in ("home", "tidy-up"):
            title = conversation[:38] + ("…" if len(conversation) > 38 else "")
    if not title:
        provider_title = record.get("providerConversationTitle")
        if isinstance(provider_title, dict):
            candidate_title = _clean_space(provider_title.get("title"))
            if candidate_title and candidate_title.lower() not in (
                "initialize first run setup",
                "initialize first-run setup",
            ):
                title = candidate_title[:38] + (
                    "…" if len(candidate_title) > 38 else ""
                )
    if not title:
        title = "Bot 对话执行中"
    return title


def _background_live_fields(
    collector: Any,
    session_id: str,
    record: dict[str, Any],
    active_bg: list[dict[str, Any]],
    turn_started: float,
    chat_activity: float,
    renewed: float,
    now: float,
) -> dict[str, Any]:
    primary = active_bg[0]
    label = _clean_space(
        primary.get("label") or primary.get("command") or primary.get("description")
    )
    background_command = label
    command_summary = summarize_background_command(label)
    extra = f" 等 {len(active_bg)} 个" if len(active_bg) > 1 else ""
    stage = f"运行后台命令：{command_summary}{extra}"
    background_started = (
        ms_to_seconds(primary.get("startedAt"))
        or turn_started
        or chat_activity
        or now
    )
    starts = [
        ts
        for ts in (
            turn_started,
            background_started,
            *[
                ms_to_seconds(block.get("startedAt"))
                for block in active_bg
            ],
        )
        if ts > 0
    ]
    started_at = min(starts) if starts else now
    last_activity = max(
        chat_activity, turn_started, background_started, renewed or 0.0
    )
    if last_activity <= 0:
        last_activity = now
    last_progress = last_activity
    step_label = stage if len(stage) <= 60 else stage[:59].rstrip() + "…"
    step_info = StepInfo(
        step_kind="tool",
        step_state="running",
        step_label=step_label,
        step_detail=label[:200],
        step_tool="background_command",
        step_started_at=background_started or started_at,
        step_source="journal",
    )
    step_fields = fields_from_step(
        collector,
        step_info,
        now,
        command=label,
        base_at=(renewed if renewed > 0 else now),
    )
    return {
        "stage": stage,
        "started_at": started_at,
        "last_activity_at": last_activity,
        "last_progress_at": last_progress,
        "background_command": background_command,
        "background_started_at": background_started,
        "step": step_fields,
    }


def _journal_live_fields(
    collector: Any,
    conn: Any,
    session_id: str,
    errors: Optional[list[str]],
    now: float,
    chat_activity: float,
    rec_turn_at: float,
    renewed: float,
    turn_started: float,
) -> dict[str, Any]:
    pack = collect_step_info(collector, conn, session_id, now, errors)
    step_fields = dict(pack["step"]) if isinstance(pack.get("step"), dict) else None
    stage = str(pack.get("stage") or "").strip()
    if not stage and step_fields:
        stage = str(step_fields.get("step_label") or "").strip()
    if not stage:
        stage = "正在推进任务…"
    last_progress = float(pack.get("last_progress_at") or 0.0)
    last_activity = max(
        chat_activity,
        float(pack.get("chat_last_activity_at") or 0.0),
        rec_turn_at,
        renewed or 0.0,
        last_progress,
    )
    if last_activity <= 0:
        last_activity = now
    starts = [ts for ts in (turn_started, rec_turn_at, last_activity) if ts > 0]
    started_at = min(starts) if starts else now
    if step_fields is None:
        step_label = stage if len(stage) <= 60 else stage[:59].rstrip() + "…"
        step_info = StepInfo(
            step_kind="model",
            step_state="awaiting_model",
            step_label=step_label,
            step_started_at=started_at,
            step_source="journal",
        )
        step_fields = fields_from_step(
            collector, step_info, now, base_at=last_progress or started_at
        )
    return {
        "stage": stage,
        "started_at": started_at,
        "last_activity_at": last_activity,
        "last_progress_at": last_progress,
        "background_command": "",
        "background_started_at": 0.0,
        "step": step_fields,
    }


def collect_bot_live_sessions(
    collector: Any,
    conn: Any,
    bot_names: dict[str, str],
    now: float,
    errors: Optional[list[str]] = None,
    *,
    open_records: Optional[dict[str, dict[str, Any]]] = None,
    extra_session_ids: Optional[Iterable[str]] = None,
) -> list[BotLiveSession]:
    """Collect active Bot conversations in any live turn (not only workers).

    Covers a Bot waiting for its own background command: the background
    message row keeps ``live_work=1`` even though the newest journal row is
    an assistant ``NO_REPLY`` message; the turn row / session record stays
    ``running`` / ``open`` with a fresh lease heartbeat.
    """

    records, candidates = _resolve_open_turn_records(conn, open_records)
    for sid in extra_session_ids or ():
        sid = str(sid or "")
        if sid:
            candidates.setdefault(sid, None)
    if not candidates:
        # Idle sessions (no open turn record, no live workers/items) stay
        # at zero journal queries.
        return []
    if not _table_exists(conn, "journal_items"):
        return []
    _load_missing_actor_records(conn, records, candidates)

    results: list[BotLiveSession] = []
    for session_id in candidates:
        record = records.get(session_id) or {}
        bot_id, bot_name = resolve_bot_identity(
            collector, conn, session_id, record, bot_names
        )
        if not bot_id and not bot_name:
            continue
        journal_turn_running, turn_started = _read_latest_turn_state(conn, session_id)
        latest_bg = latest_background_tasks(conn, session_id)
        active_bg = [
            block for block in latest_bg.values() if background_task_is_active(block)
        ]
        active_bg.sort(
            key=lambda block: float(ms_to_seconds(block.get("startedAt")) or 0.0),
            reverse=True,
        )
        lease_alive, renewed = _bot_live_lease(record, now)
        if not lease_alive:
            continue
        last_turn = record.get("lastTurn") if isinstance(record.get("lastTurn"), dict) else {}
        rec_turn_state = str(last_turn.get("state") or "").strip().lower()
        rec_turn_open = rec_turn_state in ("open", "running", "working", "pending", "in_progress")
        rec_turn_at = ms_to_seconds(last_turn.get("at"))
        if not (active_bg or journal_turn_running or rec_turn_open):
            continue

        from .db_queries import collect_chat_activity

        chat_activity = collect_chat_activity(conn, session_id)
        provider = str(record.get("provider") or "").strip().lower()
        if provider:
            executor_label = friendly_model_label(provider, None)
            executor_kind = classify_executor_label(executor_label)
        else:
            executor_label, executor_kind = "Bot", "other"

        title = _bot_live_title(collector, conn, session_id, record)
        if active_bg:
            fields = _background_live_fields(
                collector,
                session_id,
                record,
                active_bg,
                turn_started,
                chat_activity,
                renewed,
                now,
            )
        else:
            fields = _journal_live_fields(
                collector,
                conn,
                session_id,
                errors,
                now,
                chat_activity,
                rec_turn_at,
                renewed,
                turn_started,
            )
        results.append(
            BotLiveSession(
                session_id=session_id,
                bot=bot_name or "Bot",
                bot_id=bot_id,
                title=title,
                executor=executor_label,
                executor_kind=executor_kind,
                **fields,
            )
        )
    return results


# ---------------------------------------------------------------------------
# Session title helpers
# ---------------------------------------------------------------------------


def collect_session_title(conn: Any, session_id: str) -> str:
    try:
        rows = conn.execute(
            "SELECT payload_json FROM journal_items "
            "WHERE session_id = ? AND kind = 'message' AND message_role = 'user' "
            "ORDER BY sequence DESC LIMIT 4",
            (session_id,),
        ).fetchall()
    except Exception:
        return ""
    for row in rows:
        title = title_from_user_message(_row_get(row, "payload_json"))
        if title:
            return title
    return ""


def title_from_user_message(payload_json: Any) -> str:
    payload = _safe_json(payload_json)
    if not isinstance(payload, dict):
        return ""
    body = payload.get("body") if isinstance(payload.get("body"), dict) else {}
    text = _extract_block_text(body.get("blocks"))
    if not text:
        return ""
    lines = text.splitlines()
    # Inter-agent mail carries an explicit "Subject:" line; prefer it.
    for raw_line in lines[:16]:
        cleaned = raw_line.strip().lstrip("#>*- ").strip()
        if cleaned.lower().startswith("subject:"):
            subject = _clean_space(cleaned.split(":", 1)[1])
            if subject:
                return f"会话：{subject[:38]}{'…' if len(subject) > 38 else ''}"
    for raw_line in lines:
        cleaned = _clean_space(raw_line.strip().lstrip("#>*- "))
        if not cleaned:
            continue
        if re.fullmatch(r"[─—–\-=_~·•\s]+", cleaned):
            continue
        lower = cleaned.lower()
        if lower.startswith(
            (
                "from:",
                "to:",
                "you are working inside orca",
                "your coordinator",
                "your task id",
                "your orca session id",
                "the coordinator cannot see",
                "orca orchestration",
            )
        ):
            continue
        return f"会话：{cleaned[:38]}{'…' if len(cleaned) > 38 else ''}"
    return ""
