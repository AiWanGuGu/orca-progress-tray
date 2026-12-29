"""Optional on-demand lightweight step-summary fallback (v1.3, default OFF).

Five gates must all pass before any model call happens:
  1. Global switch: env ``ORCA_STEP_SUMMARY=1`` AND tray menu item checked.
  2. The step is actually stuck (``step_stuck_level`` is ``warn``/``stuck``).
  3. Local information is hard to read (unknown tool/step, >200-char command,
     multi-line script, unreadable terminal tail).
  4. Cooldowns: >= 10 min per task AND >= 2 min globally.
  5. Budget: <= 6 calls per rolling hour.

A summary only answers "what is it doing / where is it stuck".  It is NEVER
used for progress percentage or remaining-time prediction.  No Qt imports and
no network imports here: the model callable is injected by the caller.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from .paths import local_state_dir
from .state_io import (
    atomic_write_json,
    read_settings,
    settings_path as resolve_settings_path,
    update_settings,
)
from .steps import StepInfo, is_known_tool

SUMMARY_ENV_VAR = "ORCA_STEP_SUMMARY"
MAX_INPUT_CHARS = 1500
MIN_CONFIDENCE = 0.5
MAX_STEP_LABEL_CHARS = 28
MAX_STUCK_HINT_CHARS = 40
TASK_COOLDOWN_SEC = 600.0
GLOBAL_COOLDOWN_SEC = 120.0
HOURLY_BUDGET = 6
DEFAULT_TIMEOUT_SEC = 8.0
CACHE_TTL_SEC = 1800.0
CACHE_MAX_ENTRIES = 200
RECENT_TOOLS_LIMIT = 3

_REDACT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-[A-Za-z0-9_\-]{6,}"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{4,}"), "[REDACTED]"),
    (re.compile(r"ghp_[A-Za-z0-9]{6,}"), "[REDACTED]"),
    (re.compile(r"xoxb-[A-Za-z0-9\-]{6,}"), "[REDACTED]"),
    (re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32,}(?![0-9a-fA-F])"), "[REDACTED]"),
    (re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])"), "[REDACTED]"),
)


def redact(text: Any) -> str:
    """Mask tokens / keys / long hex or base64 blobs before building a prompt."""

    if text is None:
        return ""
    masked = str(text)
    for pattern, replacement in _REDACT_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


@dataclass
class SummaryConfig:
    enabled: bool = False
    env_enabled: bool = False
    menu_enabled: bool = False
    task_cooldown_sec: float = TASK_COOLDOWN_SEC
    global_cooldown_sec: float = GLOBAL_COOLDOWN_SEC
    hourly_budget: int = HOURLY_BUDGET
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    cache_ttl_sec: float = CACHE_TTL_SEC
    cache_max_entries: int = CACHE_MAX_ENTRIES

    def __post_init__(self) -> None:
        if not self.enabled and self.env_enabled and self.menu_enabled:
            self.enabled = True
        if self.enabled:
            # Explicit override is treated as both gates being satisfied.
            self.env_enabled = True
            self.menu_enabled = True
        self.hourly_budget = max(0, int(self.hourly_budget))
        self.timeout_sec = max(0.05, float(self.timeout_sec))
        self.task_cooldown_sec = max(0.0, float(self.task_cooldown_sec))
        self.global_cooldown_sec = max(0.0, float(self.global_cooldown_sec))
        self.cache_ttl_sec = max(0.0, float(self.cache_ttl_sec))
        self.cache_max_entries = max(1, int(self.cache_max_entries))

    @classmethod
    def from_env(cls, menu_enabled: Optional[bool] = None) -> "SummaryConfig":
        env_on = os.environ.get(SUMMARY_ENV_VAR, "").strip() == "1"
        if menu_enabled is None:
            menu_enabled = load_menu_enabled()
        return cls(
            enabled=bool(env_on and menu_enabled),
            env_enabled=env_on,
            menu_enabled=bool(menu_enabled),
        )


@dataclass
class SummaryState:
    """Per-process cooldown / hourly budget bookkeeping."""

    task_last_at: dict[str, float] = field(default_factory=dict)
    last_any_at: float = 0.0
    hour_calls: list[float] = field(default_factory=list)

    def prune(self, now: float) -> None:
        self.hour_calls = [ts for ts in self.hour_calls if ts > now - 3600.0]


@dataclass
class SummaryOutcome:
    state: str = "skipped"  # "" | fresh | cached | skipped | failed
    summary: Optional[dict[str, Any]] = None
    reason: str = ""

    @property
    def step_label(self) -> str:
        return str((self.summary or {}).get("step_label") or "")

    @property
    def stuck_hint(self) -> str:
        return str((self.summary or {}).get("stuck_hint") or "")


def _state_fields(state: Any) -> tuple[dict[str, float], float, list[float]]:
    if isinstance(state, SummaryState):
        return state.task_last_at, state.last_any_at, state.hour_calls
    if isinstance(state, dict):
        task_last = state.setdefault("task_last_at", {})
        if not isinstance(task_last, dict):
            task_last = {}
            state["task_last_at"] = task_last
        last_any = float(state.get("last_any_at") or 0.0)
        hour_calls = state.setdefault("hour_calls", [])
        if not isinstance(hour_calls, list):
            hour_calls = []
            state["hour_calls"] = hour_calls
        return task_last, last_any, hour_calls
    return {}, 0.0, []


def record_summary(state: Any, task_id: str, now: float) -> None:
    task_last, _last_any, hour_calls = _state_fields(state)
    tid = str(task_id or "")
    if tid:
        task_last[tid] = float(now)
    hour_calls.append(float(now))
    # prune rolling hour
    hour_calls[:] = [ts for ts in hour_calls if ts > now - 3600.0]
    if isinstance(state, SummaryState):
        state.last_any_at = float(now)
        state.hour_calls = hour_calls
    elif isinstance(state, dict):
        state["last_any_at"] = float(now)


def is_locally_unreadable(task: Any) -> bool:
    """Gate 3: local extraction is not enough to explain the stuck step."""

    kind = str(getattr(task, "step_kind", "") or "")
    if kind == "unknown":
        return True
    tool = str(getattr(task, "step_tool", "") or "")
    if tool and not is_known_tool(tool):
        return True
    detail = str(getattr(task, "step_detail", "") or getattr(task, "step_label", "") or "")
    if len(detail) > 200 or "\n" in detail or "\r" in detail:
        return True
    if len(detail) >= 200 and detail.endswith("…"):
        return True
    source = str(getattr(task, "step_source", "") or "")
    if source == "terminal_tail":
        return True
    return False


def _resolve_cfg(cfg: Any) -> SummaryConfig:
    if isinstance(cfg, SummaryConfig):
        return cfg
    if isinstance(cfg, dict):
        return SummaryConfig(
            enabled=bool(cfg.get("enabled", False)),
            env_enabled=bool(cfg.get("env_enabled", False)),
            menu_enabled=bool(cfg.get("menu_enabled", False)),
            task_cooldown_sec=float(cfg.get("task_cooldown_sec", TASK_COOLDOWN_SEC)),
            global_cooldown_sec=float(cfg.get("global_cooldown_sec", GLOBAL_COOLDOWN_SEC)),
            hourly_budget=int(cfg.get("hourly_budget", HOURLY_BUDGET)),
            timeout_sec=float(cfg.get("timeout_sec", DEFAULT_TIMEOUT_SEC)),
        )
    return SummaryConfig.from_env()


def should_summarize(
    task: Any,
    cfg: Any = None,
    now: float = 0.0,
    state: Any = None,
) -> bool:
    """All five gates must pass; returns True only when a call is allowed."""

    resolved = _resolve_cfg(cfg)
    if not resolved.enabled:
        return False
    # Gate 2: really stuck (warn or stuck), never for normal running steps.
    if str(getattr(task, "step_stuck_level", "") or "") not in ("warn", "stuck"):
        return False
    # Gate 3: local info is hard to read.
    if not is_locally_unreadable(task):
        return False
    now_value = float(now) if now else time.time()
    task_last, last_any, hour_calls = _state_fields(state)
    task_id = str(getattr(task, "id", "") or "")
    # Gate 4: per-task and global cooldown.
    last_task = float(task_last.get(task_id, 0.0) or 0.0)
    if last_task > 0 and now_value - last_task < resolved.task_cooldown_sec:
        return False
    if last_any > 0 and now_value - last_any < resolved.global_cooldown_sec:
        return False
    # Gate 5: rolling hourly budget.
    recent = [ts for ts in hour_calls if float(ts) > now_value - 3600.0]
    if len(recent) >= resolved.hourly_budget:
        return False
    return True


def normalize_input_text(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def cache_key(session_id: Any, step_tool: Any, input_text: Any) -> str:
    raw = f"{session_id or ''}|{step_tool or ''}|{normalize_input_text(input_text)[:200]}"
    return hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()


def task_cache_key(task: Any) -> str:
    identity = (
        getattr(task, "orca_session_id", "")
        or getattr(task, "id", "")
        or ""
    )
    detail = getattr(task, "step_detail", "") or getattr(task, "step_label", "") or ""
    return cache_key(identity, getattr(task, "step_tool", ""), detail)


def _prompt_fields(step: Any) -> tuple[str, str, str, list[str]]:
    if isinstance(step, StepInfo):
        return (
            step.step_tool,
            step.step_detail or step.step_label,
            step.step_detail or step.step_label,
            [],
        )
    if isinstance(step, dict):
        tool = str(step.get("step_tool") or "")
        detail = str(step.get("step_detail") or step.get("input") or step.get("step_label") or "")
        label = str(step.get("step_label") or "")
        recent = step.get("recent_tools") or []
        return tool, detail, label, [str(x) for x in recent if x][:RECENT_TOOLS_LIMIT]
    tool = str(getattr(step, "step_tool", "") or "")
    detail = str(getattr(step, "step_detail", "") or "")
    label = str(getattr(step, "step_label", "") or "")
    recent = getattr(step, "recent_tools", None) or []
    return tool, detail or label, label, [str(x) for x in recent if x][:RECENT_TOOLS_LIMIT]


_PROMPT_HEADER = (
    "只输出一个 JSON 对象，不要输出其他文字："
    '{"step_label":"不超过28字，说明现在在做什么","stuck_hint":"不超过40字，说明卡在哪一步","confidence":0.0到1.0}。'
    "禁止给出任何进度百分比或剩余时间预测。\n"
)


def build_prompt(step: Any, recent_tools: Optional[list[str]] = None, max_chars: int = MAX_INPUT_CHARS) -> str:
    """Build a <=1500-char, redacted prompt feeding only tool + capped input."""

    tool, detail, _label, recent = _prompt_fields(step)
    if recent_tools:
        recent = [str(x) for x in recent_tools if x][:RECENT_TOOLS_LIMIT]
    recent = recent[:RECENT_TOOLS_LIMIT]
    safe_tool = redact(tool)[:60]
    safe_detail = redact(normalize_input_text(detail))
    recent_text = redact(", ".join(recent))[:120]
    header = _PROMPT_HEADER + f"工具：{safe_tool or '未知'}\n最近工具：{recent_text or '无'}\n原始信息："
    limit = max(80, int(max_chars))
    available = max(0, limit - len(header))
    body = safe_detail[:available]
    prompt = header + body
    if len(prompt) > limit:
        prompt = prompt[:limit]
    return prompt


def parse_summary(text: Any) -> Optional[dict[str, Any]]:
    """Validate a model reply; malformed / low-confidence / overlong → None."""

    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or len(raw) > 2000:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    label = payload.get("step_label")
    if not isinstance(label, str):
        return None
    label = re.sub(r"\s+", " ", label).strip()
    if not label or len(label) > MAX_STEP_LABEL_CHARS:
        return None
    hint_raw = payload.get("stuck_hint", "")
    if hint_raw is None:
        hint_raw = ""
    if not isinstance(hint_raw, str):
        return None
    hint = re.sub(r"\s+", " ", hint_raw).strip()
    if len(hint) > MAX_STUCK_HINT_CHARS:
        hint = hint[: MAX_STUCK_HINT_CHARS - 1].rstrip() + "…"
    try:
        confidence = float(payload.get("confidence"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(confidence) or confidence < MIN_CONFIDENCE:
        return None
    confidence = min(1.0, confidence)
    return {"step_label": label, "stuck_hint": hint, "confidence": confidence}


class SummaryCache:
    """Atomic JSON LRU cache (<=200 entries, 30-minute TTL)."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        max_entries: int = CACHE_MAX_ENTRIES,
        ttl_seconds: float = CACHE_TTL_SEC,
    ) -> None:
        self.path = Path(path) if path is not None else local_state_dir() / "step_summary_cache.json"
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self.entries: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._load()

    def _load(self) -> None:
        with self._lock:
            self.entries = {}
            try:
                if not self.path.exists():
                    return
                payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                return
            if not isinstance(payload, dict):
                return
            raw = payload.get("entries", payload)
            if not isinstance(raw, dict):
                return
            for key, entry in raw.items():
                if not isinstance(key, str) or not isinstance(entry, dict):
                    continue
                value = entry.get("value")
                if not isinstance(value, dict):
                    continue
                try:
                    at = float(entry.get("at") or 0.0)
                    used_at = float(entry.get("used_at") or at)
                except (TypeError, ValueError):
                    continue
                self.entries[key] = {"value": value, "at": at, "used_at": used_at}

    def get(self, key: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            now_value = time.time() if now is None else float(now)
            at = float(entry.get("at") or 0.0)
            if self.ttl_seconds > 0 and now_value - at > self.ttl_seconds:
                self.entries.pop(key, None)
                return None
            entry["used_at"] = now_value
            value = entry.get("value")
            return dict(value) if isinstance(value, dict) else None

    def get_entry(self, key: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            entry = self.entries.get(key)
            if entry is None:
                return None
            now_value = time.time() if now is None else float(now)
            if self.ttl_seconds > 0 and now_value - float(entry.get("at") or 0.0) > self.ttl_seconds:
                self.entries.pop(key, None)
                return None
            return dict(entry)

    def put(self, key: str, value: dict[str, Any], now: Optional[float] = None) -> None:
        with self._lock:
            now_value = time.time() if now is None else float(now)
            self.entries[key] = {"value": dict(value), "at": now_value, "used_at": now_value}
            self._prune(now_value)

    def _prune(self, now: float) -> None:
        with self._lock:
            if self.ttl_seconds > 0:
                expired = [
                    key
                    for key, entry in list(self.entries.items())
                    if now - float(entry.get("at") or 0.0) > self.ttl_seconds
                ]
                for key in expired:
                    self.entries.pop(key, None)
            if len(self.entries) > self.max_entries:
                ordered = sorted(
                    list(self.entries.items()),
                    key=lambda kv: float(kv[1].get("used_at") or kv[1].get("at") or 0.0),
                )
                for key, _entry in ordered[: len(self.entries) - self.max_entries]:
                    self.entries.pop(key, None)

    def save(self) -> bool:
        with self._lock:
            payload = {"version": 1, "entries": self.entries}
            return atomic_write_json(self.path, payload)


def _apply_summary(task: Any, summary: dict[str, Any], state_label: str, at: float) -> None:
    task.step_summary = str(summary.get("step_label") or "")[:MAX_STEP_LABEL_CHARS]
    task.step_summary_hint = str(summary.get("stuck_hint") or "")[:MAX_STUCK_HINT_CHARS]
    task.step_summary_state = state_label
    task.step_summary_at = float(at or 0.0)


def apply_cached_summary(task: Any, cache: SummaryCache, now: Optional[float] = None) -> bool:
    """Read-only cache lookup used by the tray UI; never triggers a model call."""

    key = task_cache_key(task)
    value = cache.get(key, now)
    if not value:
        return False
    entry = cache.get_entry(key, now) or {}
    _apply_summary(task, value, "cached", float(entry.get("at") or 0.0))
    return True


class StepSummarizer:
    """Five-gate coordinator with injected model callable (timeout enforced)."""

    def __init__(
        self,
        cache: Optional[SummaryCache] = None,
        config: Optional[SummaryConfig] = None,
        state: Optional[SummaryState] = None,
        call_model: Optional[Callable[[str, float], str]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache = cache or SummaryCache()
        self.config = config
        self.state = state or SummaryState()
        self.call_model = call_model
        self.clock = clock

    def evaluate(self, task: Any, now: Optional[float] = None) -> SummaryOutcome:
        now_value = float(self.clock() if now is None else now)
        cfg = self.config if self.config is not None else SummaryConfig.from_env()

        if str(getattr(task, "step_stuck_level", "") or "") not in ("warn", "stuck"):
            task.step_summary_state = "skipped"
            return SummaryOutcome(state="skipped", reason="not_stuck")
        # A cache hit never calls the model (nor consumes cooldown/budget).
        if cfg.enabled and is_locally_unreadable(task):
            key = task_cache_key(task)
            cached = self.cache.get(key, now_value)
            if cached:
                entry = self.cache.get_entry(key, now_value) or {}
                _apply_summary(task, cached, "cached", float(entry.get("at") or 0.0))
                return SummaryOutcome(state="cached", summary=cached, reason="cache")
        if not should_summarize(task, cfg, now_value, self.state):
            task.step_summary_state = "skipped"
            return SummaryOutcome(state="skipped", reason="gates")

        key = task_cache_key(task)
        if self.call_model is None:
            task.step_summary_state = "skipped"
            return SummaryOutcome(state="skipped", reason="no_caller")

        prompt = build_prompt(task)
        result_box: dict[str, Any] = {}

        def _call() -> None:
            try:
                result_box["text"] = self.call_model(prompt, float(cfg.timeout_sec))
            except Exception as exc:  # noqa: BLE001 - injected callable may raise anything
                result_box["error"] = exc

        worker = threading.Thread(target=_call, name="step-summary-call", daemon=True)
        worker.start()
        worker.join(max(0.01, float(cfg.timeout_sec)))
        record_summary(self.state, str(getattr(task, "id", "") or task_cache_key(task)), now_value)
        if worker.is_alive():
            task.step_summary_state = "failed"
            return SummaryOutcome(state="failed", reason="timeout")
        if "error" in result_box:
            task.step_summary_state = "failed"
            return SummaryOutcome(state="failed", reason="error")
        parsed = parse_summary(result_box.get("text"))
        if not parsed:
            task.step_summary_state = "failed"
            return SummaryOutcome(state="failed", reason="parse")
        self.cache.put(key, parsed, now_value)
        self.cache.save()
        _apply_summary(task, parsed, "fresh", now_value)
        return SummaryOutcome(state="fresh", summary=parsed, reason="ok")


# ---------------------------------------------------------------------------
# Tray menu switch persistence (settings.json under local state dir)
# ---------------------------------------------------------------------------


def _settings_path() -> Path:
    return resolve_settings_path()


def load_menu_enabled() -> bool:
    try:
        payload = read_settings(_settings_path())
        return bool(payload.get("step_summary_enabled"))
    except Exception:
        return False


def save_menu_enabled(enabled: bool) -> None:
    # Shared merge helper: preserves ``auto_probe`` and any unknown keys and
    # honors ``ORCA_PROGRESS_TRAY_SETTINGS_PATH`` at call time.
    update_settings({"step_summary_enabled": bool(enabled)}, path=_settings_path())


__all__ = [
    "SUMMARY_ENV_VAR",
    "SummaryConfig",
    "SummaryState",
    "SummaryOutcome",
    "SummaryCache",
    "StepSummarizer",
    "redact",
    "should_summarize",
    "is_locally_unreadable",
    "record_summary",
    "cache_key",
    "task_cache_key",
    "build_prompt",
    "parse_summary",
    "apply_cached_summary",
    "load_menu_enabled",
    "save_menu_enabled",
    "MAX_INPUT_CHARS",
    "MIN_CONFIDENCE",
]
