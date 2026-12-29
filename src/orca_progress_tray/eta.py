"""Honest progress / elapsed-time engine and local duration-profile store (v1.3).

Design principles:
  * Never show a time-interpolated percent or a fake 95% cap.
  * Always show real elapsed time.
  * Only show a historical same-category interval reference when the local
    profile has >= 8 real samples (p25 / p50 / p75).
  * Keep measured ``progress/*.json`` percentages, with a monotonic high-water
    guard (no rollbacks, no >15pt single-round jumps).

Everything here is pure local logic: no network, no model calls, no writes to
Orca's databases (only the tray's own ``duration_profile.json``).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .models import Snapshot, TaskItem, TaskStatus
from .paths import local_state_dir
from .state_io import atomic_write_json
from .steps import (
    SIZE_TIER_MULTIPLIERS,
    SIZE_TIERS,
    WORKLOAD_AI,
    WORKLOAD_TOOL,
    WORKLOAD_TYPES,
    checklist_counts,
    normalize_workload_type,
)

# ---------------------------------------------------------------------------
# Categories, baselines and profile constants
# ---------------------------------------------------------------------------

CATEGORY_BASELINES: dict[str, float] = {
    "script_doc": 210.0,  # 3.5 minutes
    "code_dev": 540.0,  # 9 minutes
    "research_edit": 810.0,  # 13.5 minutes
    "review": 105.0,  # 1.75 minutes (short acceptance / review)
    "general": 420.0,  # 7 minutes
}
CATEGORY_KEYS: tuple[str, ...] = ("script_doc", "code_dev", "research_edit", "review", "general")
# v1.4 per-stage cold-start priors (seconds).  Learned per category×stage via
# the same EMA as the single-round profile; existing v3 files load untouched.
STAGE_KEYS: tuple[str, ...] = ("planning", "executing", "verifying", "reviewing", "reworking")
STAGE_BASELINES: dict[str, float] = {
    "planning": 90.0,
    "executing": 240.0,
    "verifying": 90.0,
    "reviewing": 60.0,
    "reworking": 180.0,
}
STAGE_ETA_IMMINENT_SEC = 15.0
STAGE_SAMPLE_MIN_SEC = 5.0
STAGE_SAMPLE_MAX_SEC = 7200.0
DEFAULT_ALPHA = 0.3
PROFILE_VERSION = 3
MIN_VALID_DURATION = 15.0
MAX_VALID_DURATION = 14400.0
MAX_SEEN_IDS = 500
MAX_SAMPLES_PER_CATEGORY = 200
REF_MIN_SAMPLES = 8
STALL_THRESHOLD_SEC = 600.0
TOOLTIP_LIMIT = 127
PERCENT_JUMP_LIMIT = 15.0
SOFT_COUNTDOWN_MAX_SECONDS = 600.0
PROGRESS_PERCENT_JUMP_GUARD = True

VALID_PROGRESS_MODES = (
    "measured",
    "reference",
    "elapsed_only",
    "overrun_soft",
    "stalled",
    "waiting",
    "indeterminate",
)

# Keyword sets.  Ordering follows the task spec:
#   script_doc → code_dev → research_edit → bot fallback → general.
_SCRIPT_DOC_CN = (
    "文档",
    "表格",
    "发票",
    "文案",
    "润色",
    "汇报",
    "总结",
    "排版",
    "纪要",
    "报告",
    "合同",
    "简历",
    "标书",
    "演示稿",
)
_SCRIPT_DOC_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(invoice|pdf|word|docx|excel|ppt|powerpoint|"
    r"doc|docs|readme|summary|report|draft|script|slide|slides)(?![a-z0-9])"
)
_CODE_DEV_CN = (
    "脚本工程",
    "代码",
    "开发",
    "修复",
    "重构",
    "托盘",
    "悬浮窗",
    "插件",
    "测试",
    "部署",
    "接口",
    "前端",
    "后端",
    "数据库",
    "程序",
    "软件",
    "工程",
    "界面",
)
_CODE_DEV_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(bug|cli|api|python|sqlite|sdk|git|ui|json|windows|"
    r"code|fix|refactor|test|build|deploy|dev|feature|tray|plugin)(?![a-z0-9])"
)
_RESEARCH_EDIT_CN = (
    "调研",
    "搜集",
    "收集",
    "批量",
    "剪辑",
    "建线",
    "套底",
    "调色",
    "达芬奇",
    "混音",
    "时间线",
    "分镜",
    "素材",
    "参考视频",
    "参考片",
    "核验",
    "选片",
    "转场",
    "字幕",
    "配乐",
    "旁白",
    "剧本",
    "拍摄",
    "短片",
    "短视频",
    "成片",
    "修图",
    "直播",
    "导出",
)
_RESEARCH_EDIT_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(research|video|edit|media|batch|premiere|davinci|subtitle|audio)(?![a-z0-9])"
)
_CODE_DEV_BOT = ("代码", "开发", "编程", "工程", "研发", "测试", "code", "dev", "engineer", "coder", "qa")
_RESEARCH_EDIT_BOT = (
    "剪辑",
    "视频",
    "社媒",
    "运营",
    "调研",
    "研究",
    "设计",
    "media",
    "video",
    "edit",
    "research",
    "social",
    "design",
)
_SCRIPT_DOC_BOT = ("文档", "写作", "文案", "办公", "doc", "write", "writer", "copy")


def classify_task(title: str, bot_name: str = "") -> str:
    """Classify a task into one of the five cold-start categories."""

    text = str(title or "").lower()
    bot = str(bot_name or "").lower()

    # 1) Script / document / office work.  "脚本工程" is explicitly code work.
    doc_text = text.replace("脚本工程", "")
    if (
        any(word in doc_text for word in _SCRIPT_DOC_CN)
        or "脚本" in doc_text
        or _SCRIPT_DOC_ASCII_RE.search(doc_text)
    ):
        return "script_doc"

    # 2) Code / engineering work (explicit keywords win over bot fallback).
    if (
        any(word in text for word in _CODE_DEV_CN)
        or _CODE_DEV_ASCII_RE.search(text)
    ):
        return "code_dev"

    # 3) Research / video / social editing work.
    if any(word in text for word in _RESEARCH_EDIT_CN) or _RESEARCH_EDIT_ASCII_RE.search(text):
        return "research_edit"

    # 4) Bot-name fallback using generic Chinese/English semantic keywords.
    if any(word in bot for word in _CODE_DEV_BOT):
        return "code_dev"
    if any(word in bot for word in _RESEARCH_EDIT_BOT):
        return "research_edit"
    if any(word in bot for word in _SCRIPT_DOC_BOT):
        return "script_doc"
    return "general"


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


def _round_minutes_half_up(seconds: float) -> int:
    return int(math.floor(max(0.0, seconds) / 60.0 + 0.5))


def format_eta(seconds: Optional[float]) -> str:
    """Format a duration into natural Chinese duration text.

    Rules:
      * < 45s        → ``不足 1 分钟``
      * 45s ~ 89s    → ``约 1 分钟``
      * 90s ~ 59m    → ``约 N 分钟`` (rounded half-up)
      * >= 60m       → ``约 X 小时 Y 分钟`` (``约 X 小时`` when Y == 0)
    """

    if seconds is None:
        return "不足 1 分钟"
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "不足 1 分钟"
    if not math.isfinite(value) or value <= 0:
        return "不足 1 分钟"
    if value < 45.0:
        return "不足 1 分钟"
    if value < 90.0:
        return "约 1 分钟"
    total_minutes = _round_minutes_half_up(value)
    if total_minutes < 60:
        return f"约 {max(1, total_minutes)} 分钟"
    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"约 {hours} 小时"
    return f"约 {hours} 小时 {minutes} 分钟"


def format_eta_phrase(seconds: Optional[float]) -> str:
    """Complete phrase used after a measured percent (only <= 10 min)."""

    return f"预计还需{format_eta(seconds)}"


def compact_remaining(seconds: Optional[float]) -> str:
    """Legacy compact phrase kept for backward compatibility (unused in tray)."""

    if seconds is None:
        return "约剩 --"
    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "约剩 --"
    if not math.isfinite(value) or value <= 0:
        return "约剩不到 1 分钟"
    if value < 45.0:
        return "约剩不到 1 分钟"
    if value < 90.0:
        return "约剩 1 分钟"
    total_minutes = _round_minutes_half_up(value)
    if total_minutes < 60:
        return f"约剩 {max(1, total_minutes)} 分钟"
    hours, minutes = divmod(total_minutes, 60)
    if minutes == 0:
        return f"约剩 {hours} 小时"
    return f"约剩 {hours} 小时 {minutes} 分钟"


def format_stalled_text(silent_seconds: float) -> str:
    minutes = max(1, int(max(0.0, float(silent_seconds)) // 60))
    return f"可能卡住（已静默 {minutes} 分钟）"


def format_elapsed_short(seconds: float) -> str:
    from .models import format_elapsed

    return format_elapsed(max(0.0, float(seconds)))


def format_reference_text(
    elapsed_seconds: float,
    low_seconds: Optional[float],
    mid_seconds: Optional[float],
    high_seconds: Optional[float],
    sample_count: int,
) -> str:
    """Honest reference text: elapsed always; interval only with >= 8 samples."""

    elapsed_text = format_elapsed_short(elapsed_seconds)
    if (
        int(sample_count or 0) < REF_MIN_SAMPLES
        or low_seconds is None
        or mid_seconds is None
        or high_seconds is None
    ):
        return f"已用 {elapsed_text} · 样本不足，暂不估算"

    def _min(seconds: Optional[float]) -> str:
        try:
            value = max(0.0, float(seconds))
        except (TypeError, ValueError):
            return "?"
        minutes = max(1, _round_minutes_half_up(value))
        return f"{minutes}"

    low_m = _min(low_seconds)
    high_m = _min(high_seconds)
    mid_m = _min(mid_seconds)
    return f"已用 {elapsed_text} · 历史同类约 {low_m}~{high_m} 分钟（中位 {mid_m} 分）"


def format_elapsed_only_text(elapsed_seconds: float) -> str:
    return f"已用 {format_elapsed_short(elapsed_seconds)} · 样本不足，暂不估算"


# ---------------------------------------------------------------------------
# Percentile helpers
# ---------------------------------------------------------------------------


def percentile(values: list[float], q: float) -> Optional[float]:
    """Linear-interpolated percentile (q in 0..100); None for empty input."""

    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    q = max(0.0, min(100.0, float(q))) / 100.0
    position = (len(ordered) - 1) * q
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def winsorize_samples(values: list[float]) -> list[float]:
    """Clamp extreme samples to the sample set's own 5% / 95% percentiles."""

    if len(values) < 4:
        return list(values)
    lo = percentile(values, 5.0)
    hi = percentile(values, 95.0)
    if lo is None or hi is None or hi < lo:
        return list(values)
    return [min(max(v, lo), hi) for v in values]


def reference_stats(samples: list[float]) -> dict[str, Any]:
    cleaned = [
        float(v)
        for v in samples
        if isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(float(v))
        and MIN_VALID_DURATION <= float(v) <= MAX_VALID_DURATION
    ]
    if not cleaned:
        return {"low": None, "mid": None, "high": None, "count": 0}
    adjusted = winsorize_samples(cleaned)
    return {
        "low": percentile(adjusted, 25.0),
        "mid": percentile(adjusted, 50.0),
        "high": percentile(adjusted, 75.0),
        "count": len(cleaned),
    }


# ---------------------------------------------------------------------------
# Duration profile store (v3: EMA + sample ring for p25/p50/p75)
# ---------------------------------------------------------------------------


def default_profile_path() -> Path:
    env_path = os.environ.get("ORCA_DURATION_PROFILE_PATH")
    if env_path:
        return Path(env_path)
    return local_state_dir() / "duration_profile.json"


class DurationProfileStore:
    """Persistent per-category profile (EMA + rolling samples), atomic JSON."""

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        alpha: float = DEFAULT_ALPHA,
        baselines: Optional[dict[str, float]] = None,
        max_seen_ids: int = MAX_SEEN_IDS,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.path = Path(path) if path is not None else default_profile_path()
        self._lock = threading.RLock()
        self._default_alpha = self._valid_alpha(alpha, DEFAULT_ALPHA)
        self.alpha = self._default_alpha
        self.max_seen_ids = max(1, int(max_seen_ids))
        self._baselines: dict[str, float] = dict(CATEGORY_BASELINES)
        if baselines:
            for key, value in baselines.items():
                if key in self._baselines:
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(number) and number > 0:
                        self._baselines[key] = number
        self.log = logger or logging.getLogger("orca_progress_tray.eta")
        self.categories: dict[str, dict[str, Any]] = {}
        self.stages: dict[str, dict[str, dict[str, Any]]] = {}
        self.seen_ids: list[str] = []
        self._seen_set: set[str] = set()
        self._dirty = False
        self._reset_defaults()
        self.load()

    @staticmethod
    def _valid_alpha(value: Any, fallback: float = DEFAULT_ALPHA) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return fallback
        if math.isfinite(number) and 0.0 < number <= 1.0:
            return number
        return fallback

    def _default_stages(self) -> dict[str, dict[str, dict[str, Any]]]:
        return {
            category: {
                stage: {
                    "ema_seconds": float(STAGE_BASELINES[stage]),
                    "sample_count": 0,
                }
                for stage in STAGE_KEYS
            }
            for category in CATEGORY_KEYS
        }

    def _reset_defaults(self) -> None:
        self.alpha = self._default_alpha
        self.categories = {
            key: {
                "ema_seconds": float(self._baselines[key]),
                "sample_count": 0,
                "baseline_seconds": float(self._baselines[key]),
                "samples": [],
            }
            for key in CATEGORY_KEYS
        }
        self.stages = self._default_stages()
        self.seen_ids = []
        self._seen_set = set()
        self._dirty = False

    def load(self) -> None:
        """Load an existing profile; corrupt/old/missing files reset cleanly."""

        with self._lock:
            self._load_unlocked()

    def _load_unlocked(self) -> None:
        self._reset_defaults()
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            self.log.warning("耗时画像文件无法读取，使用冷启动基线: %s (%s)", self.path, exc)
            return
        if not isinstance(payload, dict):
            self.log.warning("耗时画像文件格式异常，使用冷启动基线: %s", self.path)
            return
        raw_version = payload.get("version", 1)
        try:
            version = int(raw_version)
        except (TypeError, ValueError):
            version = 1
        if version < PROFILE_VERSION:
            # v1/v2 profiles lacked per-category percentile samples (or held
            # polluted multi-round totals): discard and rebuild cleanly.
            self.log.info(
                "耗时画像旧版 v%d 已重置为 v%d 同类样本画像，将按新样本重新校准: %s",
                version,
                PROFILE_VERSION,
                self.path,
            )
            self._reset_defaults()
            self._dirty = True
            self.save()
            return
        self.alpha = self._valid_alpha(payload.get("alpha"), self._default_alpha)
        raw_categories = payload.get("categories")
        if isinstance(raw_categories, dict):
            for key in CATEGORY_KEYS:
                raw = raw_categories.get(key)
                if not isinstance(raw, dict):
                    continue
                baseline = float(self._baselines[key])
                try:
                    ema = float(raw.get("ema_seconds", baseline))
                    samples_count = int(raw.get("sample_count", 0))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(ema) or ema <= 0:
                    ema = baseline
                if samples_count < 0:
                    samples_count = 0
                samples: list[float] = []
                raw_samples = raw.get("samples")
                if isinstance(raw_samples, list):
                    for value in raw_samples:
                        if isinstance(value, bool):
                            continue
                        try:
                            number = float(value)
                        except (TypeError, ValueError):
                            continue
                        if math.isfinite(number) and number > 0:
                            samples.append(number)
                samples = samples[-MAX_SAMPLES_PER_CATEGORY:]
                self.categories[key] = {
                    "ema_seconds": ema,
                    "sample_count": samples_count,
                    "baseline_seconds": baseline,
                    "samples": samples,
                }
        raw_stages = payload.get("stages")
        if isinstance(raw_stages, dict):
            for category in CATEGORY_KEYS:
                raw_category = raw_stages.get(category)
                if not isinstance(raw_category, dict):
                    continue
                for stage in STAGE_KEYS:
                    raw_entry = raw_category.get(stage)
                    if not isinstance(raw_entry, dict):
                        continue
                    try:
                        ema = float(raw_entry.get("ema_seconds", STAGE_BASELINES[stage]))
                        count = int(raw_entry.get("sample_count", 0))
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(ema) or ema <= 0:
                        ema = float(STAGE_BASELINES[stage])
                    self.stages[category][stage] = {
                        "ema_seconds": ema,
                        "sample_count": max(0, count),
                    }
        raw_seen = payload.get("seen_ids")
        if isinstance(raw_seen, list):
            seen: list[str] = []
            seen_set: set[str] = set()
            for item in raw_seen:
                tid = str(item or "").strip()
                if tid and tid not in seen_set:
                    seen.append(tid)
                    seen_set.add(tid)
            if len(seen) > self.max_seen_ids:
                seen = seen[-self.max_seen_ids :]
                seen_set = set(seen)
            self.seen_ids = seen
            self._seen_set = seen_set

    # -- queries ------------------------------------------------------------

    @property
    def dirty(self) -> bool:
        with self._lock:
            return self._dirty

    def get_estimate_seconds(self, category: str) -> float:
        key = category if category in self.categories else "general"
        return float(self.categories[key]["ema_seconds"])

    def get_sample_count(self, category: str) -> int:
        key = category if category in self.categories else "general"
        return int(self.categories[key]["sample_count"])

    def get_samples(self, category: str) -> list[float]:
        key = category if category in self.categories else "general"
        return list(self.categories[key].get("samples") or [])

    def get_reference_stats(self, category: str) -> dict[str, Any]:
        return reference_stats(self.get_samples(category))

    def get_stage_estimate_seconds(self, category: str, stage: str) -> float:
        cat = category if category in self.stages else "general"
        key = stage if stage in STAGE_BASELINES else "executing"
        with self._lock:
            entry = self.stages.get(cat, {}).get(key) or {}
            try:
                ema = float(entry.get("ema_seconds", STAGE_BASELINES[key]))
            except (TypeError, ValueError):
                ema = float(STAGE_BASELINES[key])
            return ema if math.isfinite(ema) and ema > 0 else float(STAGE_BASELINES[key])

    def get_stage_sample_count(self, category: str, stage: str) -> int:
        cat = category if category in self.stages else "general"
        key = stage if stage in STAGE_BASELINES else "executing"
        with self._lock:
            entry = self.stages.get(cat, {}).get(key) or {}
            try:
                return max(0, int(entry.get("sample_count", 0)))
            except (TypeError, ValueError):
                return 0

    def record_stage_duration(
        self,
        category: str,
        stage: str,
        duration_seconds: Any,
        *,
        persist: bool = True,
    ) -> bool:
        """EMA-learn one completed workflow stage duration (bounded)."""

        if stage not in STAGE_BASELINES:
            return False
        try:
            duration = float(duration_seconds)
        except (TypeError, ValueError):
            return False
        if (
            not math.isfinite(duration)
            or duration < STAGE_SAMPLE_MIN_SEC
            or duration > STAGE_SAMPLE_MAX_SEC
        ):
            return False
        cat = category if category in self.stages else "general"
        with self._lock:
            entry = self.stages[cat][stage]
            old_ema = float(entry.get("ema_seconds", STAGE_BASELINES[stage]))
            if not math.isfinite(old_ema) or old_ema <= 0:
                old_ema = float(STAGE_BASELINES[stage])
            new_ema = self.alpha * duration + (1.0 - self.alpha) * old_ema
            entry["ema_seconds"] = round(new_ema, 3)
            entry["sample_count"] = int(entry.get("sample_count", 0)) + 1
            self._dirty = True
            if persist:
                self.save()
            return True

    def is_seen(self, task_id: str) -> bool:
        return str(task_id or "") in self._seen_set

    def summary(self) -> str:
        parts = []
        for key in CATEGORY_KEYS:
            entry = self.categories[key]
            parts.append(f"{key}={float(entry['ema_seconds']):.1f}s/{int(entry['sample_count'])}")
        return ", ".join(parts)

    # -- mutations ----------------------------------------------------------

    def record_completion(
        self,
        task_id: str,
        category: str,
        duration_seconds: Any,
        *,
        persist: bool = True,
    ) -> bool:
        """Record one valid completion sample (EMA + sample ring for quantiles)."""

        with self._lock:
            return self._record_completion_unlocked(
                task_id, category, duration_seconds, persist=persist
            )

    def _record_completion_unlocked(
        self,
        task_id: str,
        category: str,
        duration_seconds: Any,
        *,
        persist: bool = True,
    ) -> bool:
        tid = str(task_id or "").strip()
        if not tid or tid in self._seen_set:
            return False
        try:
            duration = float(duration_seconds)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(duration) or duration < MIN_VALID_DURATION or duration > MAX_VALID_DURATION:
            return False

        key = category if category in self.categories else "general"
        entry = self.categories[key]
        old_ema = float(entry["ema_seconds"])
        if old_ema <= 0:
            old_ema = float(self._baselines[key])
        # No [0.25x, 3x] clamp here: it distorted percentiles.  Extreme samples
        # are winsorized inside reference_stats() instead.
        new_ema = self.alpha * duration + (1.0 - self.alpha) * old_ema
        entry["ema_seconds"] = round(new_ema, 3)
        entry["sample_count"] = int(entry["sample_count"]) + 1
        samples = list(entry.get("samples") or [])
        samples.append(round(duration, 3))
        if len(samples) > MAX_SAMPLES_PER_CATEGORY:
            samples = samples[-MAX_SAMPLES_PER_CATEGORY:]
        entry["samples"] = samples

        self._seen_set.add(tid)
        self.seen_ids.append(tid)
        if len(self.seen_ids) > self.max_seen_ids:
            self.seen_ids = self.seen_ids[-self.max_seen_ids :]
            self._seen_set = set(self.seen_ids)
        self._dirty = True
        if persist:
            self.save()
        return True

    def save(self, *, force: bool = False) -> bool:
        """Atomically persist the profile (only when dirty unless forced)."""

        with self._lock:
            return self._save_unlocked(force=force)

    def _save_unlocked(self, *, force: bool = False) -> bool:
        if not self._dirty and not force:
            return False
        payload = {
            "version": PROFILE_VERSION,
            "alpha": self.alpha,
            "categories": {
                key: {
                    "ema_seconds": round(float(self.categories[key]["ema_seconds"]), 3),
                    "sample_count": int(self.categories[key]["sample_count"]),
                    "baseline_seconds": float(self._baselines[key]),
                    "samples": [
                        round(float(value), 3)
                        for value in (self.categories[key].get("samples") or [])[-MAX_SAMPLES_PER_CATEGORY:]
                    ],
                }
                for key in CATEGORY_KEYS
            },
            "stages": {
                category: {
                    stage: {
                        "ema_seconds": round(
                            float(self.stages[category][stage]["ema_seconds"]), 3
                        ),
                        "sample_count": int(self.stages[category][stage]["sample_count"]),
                    }
                    for stage in STAGE_KEYS
                }
                for category in CATEGORY_KEYS
            },
            "seen_ids": list(self.seen_ids[-self.max_seen_ids :]),
        }
        if atomic_write_json(self.path, payload):
            self._dirty = False
            return True
        self.log.warning("耗时画像写入失败: %s", self.path)
        return False

    def ensure_file(self) -> bool:
        """Create the profile JSON with cold-start defaults if missing."""

        with self._lock:
            if self.path.exists():
                return False
            return self._save_unlocked(force=True)


# ---------------------------------------------------------------------------
# Honest progress evaluation
# ---------------------------------------------------------------------------


@dataclass
class EtaDisplay:
    percent: Optional[float]
    mode: str
    eta_seconds: Optional[float]
    eta_text: str
    overrun_seconds: Optional[float] = None
    estimated_total_seconds: Optional[float] = None
    ref_low: Optional[float] = None
    ref_mid: Optional[float] = None
    ref_high: Optional[float] = None
    ref_sample_count: int = 0
    ref_source: str = ""


def _clamp_percent(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return max(0.0, min(100.0, number))


def _round_percent_text(value: float) -> int:
    return int(round(max(0.0, min(100.0, value))))


def _ref_fields(task: TaskItem) -> dict[str, Any]:
    count = int(getattr(task, "ref_sample_count", 0) or 0)
    low = getattr(task, "ref_low_seconds", None)
    mid = getattr(task, "ref_mid_seconds", None)
    high = getattr(task, "ref_high_seconds", None)
    source = getattr(task, "ref_source", "") or ""
    if count < REF_MIN_SAMPLES:
        return {
            "ref_low": None,
            "ref_mid": None,
            "ref_high": None,
            "ref_sample_count": count,
            "ref_source": "",
        }
    return {
        "ref_low": low,
        "ref_mid": mid,
        "ref_high": high,
        "ref_sample_count": count,
        "ref_source": source,
    }


@dataclass
class StageEtaDisplay:
    """Honest per-stage remaining estimate (v1.4 + v1.5 interval fields)."""

    stage: str
    elapsed_sec: float
    baseline_sec: float
    eta_seconds: Optional[float]
    overrun_seconds: Optional[float]
    text: str
    min_seconds: Optional[float] = None
    max_seconds: Optional[float] = None
    source: str = ""
    workload_type: str = ""


_STAGE_ETA_SHORT = {
    "planning": "策划",
    "executing": "本阶段",
    "verifying": "自检",
    "reviewing": "终审",
    "reworking": "本阶段",
}

# v1.5 honest interval prefixes (executing/reworking exec fall back cleanly).
_STAGE_ETA_AI_PREFIX = {
    "planning": "策划",
    "executing": "",
    "verifying": "自检",
    "reviewing": "终审",
    "reworking": "返工",
}
_STAGE_ETA_TOOL_PREFIX = {
    "planning": "策划",
    "executing": "",
    "verifying": "自检",
    "reviewing": "终审",
    "reworking": "",
}


def format_linear_duration(seconds: Optional[float]) -> str:
    """Compact precise duration for deterministic tool workloads (``~1m45s``)."""

    try:
        value = float(seconds)
    except (TypeError, ValueError):
        return "~1m"
    if not math.isfinite(value) or value <= 0:
        return "~1s"
    total = max(1, int(round(value)))
    if total < 60:
        return f"~{total}s"
    minutes, secs = divmod(total, 60)
    if minutes >= 60:
        hours, mins = divmod(minutes, 60)
        return f"~{hours}h{mins:02d}m" if mins else f"~{hours}h"
    if secs == 0:
        return f"~{minutes}m"
    return f"~{minutes}m{secs:02d}s"


def _format_minute_span(total_minutes: int) -> str:
    total_minutes = max(1, int(total_minutes))
    if total_minutes < 60:
        return f"{total_minutes}m"
    hours, mins = divmod(total_minutes, 60)
    return f"{hours}h{mins:02d}m" if mins else f"{hours}h"


def format_interval_range(low_sec: float, high_sec: float) -> str:
    """Human-readable honest interval e.g. ``2~4m`` / ``1~3m``."""

    try:
        low = max(0.0, float(low_sec))
        high = max(low, float(high_sec))
    except (TypeError, ValueError):
        return "1~2m"
    low_min = max(1, int(math.floor(low / 60.0 + 0.5)))
    high_min = max(low_min + 1, int(math.ceil(high / 60.0)))
    if high_min >= 60 or low_min >= 60:
        return f"{_format_minute_span(low_min)}~{_format_minute_span(high_min)}"
    return f"{low_min}~{high_min}m"


def format_stage_eta_interval(
    stage: str,
    low_sec: float,
    high_sec: float,
    *,
    remaining_sec: float,
) -> str:
    """AI reasoning honest interval text (``策划约 1~3m`` / ``约 2~4m``)."""

    if remaining_sec <= STAGE_ETA_IMMINENT_SEC:
        return "即将收尾"
    prefix = _STAGE_ETA_AI_PREFIX.get(stage, "")
    span = format_interval_range(low_sec, high_sec)
    return f"{prefix}约 {span}" if prefix else f"约 {span}"


def format_stage_eta_linear(
    stage: str,
    remaining_sec: float,
    *,
    step_done: Optional[int] = None,
    step_total: Optional[int] = None,
) -> str:
    """Deterministic tool linear text (``3/8 · 余 ~1m45s`` / ``自检余 ~45s``)."""

    if remaining_sec <= STAGE_ETA_IMMINENT_SEC:
        return "即将收尾"
    prefix = _STAGE_ETA_TOOL_PREFIX.get(stage, "")
    lin = format_linear_duration(remaining_sec)
    has_progress = (
        step_done is not None
        and step_total is not None
        and step_total >= 2
        and 0 <= step_done <= step_total
    )
    if has_progress and step_done > 0 and step_done < step_total:
        if prefix and remaining_sec < 60.0:
            return f"{prefix}余 {lin}"
        if prefix:
            return f"{prefix} {step_done}/{step_total} · 余 {lin}"
        return f"{step_done}/{step_total} · 余 {lin}"
    return f"{prefix}余 {lin}" if prefix else f"余 {lin}"


def format_stage_eta_text(stage: str, elapsed_sec: float, baseline_sec: float) -> str:
    """Compact honest Chinese text for the current stage's remaining time."""

    if not stage:
        return ""
    short = _STAGE_ETA_SHORT.get(stage, "本阶段")
    elapsed = max(0.0, float(elapsed_sec or 0.0))
    baseline = max(1.0, float(baseline_sec or STAGE_BASELINES.get(stage, 240.0)))
    remaining = baseline - elapsed
    if remaining > 0:
        if remaining <= STAGE_ETA_IMMINENT_SEC:
            return "即将收尾"
        if remaining < 60.0:
            return f"{short}余 <1m"
        minutes = max(1, int(math.ceil(remaining / 60.0)))
        if minutes >= 60:
            hours, mins = divmod(minutes, 60)
            span = f"{hours}h{mins:02d}m" if mins else f"{hours}h"
            return f"{short}余 ~{span}"
        return f"{short}余 ~{minutes}m"
    overrun = elapsed - baseline
    minutes = max(1, int(math.ceil(overrun / 60.0)))
    return f"{short}已超 +{minutes}m"


def estimate_stage_eta(
    task: TaskItem,
    now: float = 0.0,
    store: Optional[DurationProfileStore] = None,
) -> StageEtaDisplay:
    """Estimate remaining time for the task's current workflow sub-stage.

    ``now`` is accepted for API symmetry; passing a ``DurationProfileStore`` as
    the second positional argument is also tolerated (``estimate_stage_eta(task,
    store)``).
    """

    if isinstance(now, DurationProfileStore):
        if store is None:
            store = now
        now = 0.0
    elif now is None:
        now = 0.0
    stage = str(getattr(task, "workflow_stage", "") or "")
    if not stage or stage not in STAGE_BASELINES or not task.is_running:
        return StageEtaDisplay(stage, 0.0, 0.0, None, None, "")
    try:
        elapsed = max(0.0, float(getattr(task, "workflow_stage_elapsed_sec", 0.0) or 0.0))
        if now and now > 0:
            # Optional live offset from the collector's last stage snapshot.
            pass
    except (TypeError, ValueError):
        elapsed = 0.0
    if not math.isfinite(elapsed):
        elapsed = 0.0
    category = str(getattr(task, "task_category", "") or "general")
    prior_baseline = (
        store.get_stage_estimate_seconds(category, stage)
        if store is not None
        else float(STAGE_BASELINES.get(stage, 240.0))
    )

    # ---- v1.5 signals (only active when explicit/derived metadata exists) ----
    raw_done = getattr(task, "step_done", None)
    raw_total = getattr(task, "step_total", None)
    valid_progress = False
    step_done_i = 0
    step_total_i = 0
    if (
        isinstance(raw_done, int)
        and not isinstance(raw_done, bool)
        and isinstance(raw_total, int)
        and not isinstance(raw_total, bool)
        and 2 <= raw_total <= 500
        and 0 <= raw_done <= raw_total
    ):
        valid_progress = True
        step_done_i = raw_done
        step_total_i = raw_total
    checklist = getattr(task, "step_checklist", None) or []
    c_done, c_total = checklist_counts(checklist)
    has_checklist = c_total >= 2
    checklist_derived = False
    if not valid_progress and has_checklist:
        valid_progress = True
        checklist_derived = True
        step_done_i, step_total_i = c_done, c_total
    tier = str(getattr(task, "size_tier", "") or "").strip().upper()
    if tier not in SIZE_TIERS:
        tier = ""
    workload = normalize_workload_type(getattr(task, "eta_workload_type", ""))
    if workload not in WORKLOAD_TYPES:
        workload = ""

    if not (valid_progress or has_checklist or tier or workload):
        # Exact legacy v1.4 behavior for tasks without v1.5 metadata.
        remaining = prior_baseline - elapsed
        text = format_stage_eta_text(stage, elapsed, prior_baseline)
        if remaining > 0:
            eta_seconds: Optional[float] = remaining
            overrun_seconds: Optional[float] = None
        else:
            eta_seconds = 0.0
            overrun_seconds = max(0.0, elapsed - prior_baseline)
        return StageEtaDisplay(
            stage=stage,
            elapsed_sec=elapsed,
            baseline_sec=prior_baseline,
            eta_seconds=eta_seconds,
            overrun_seconds=overrun_seconds,
            text=text,
        )

    tier_mult = SIZE_TIER_MULTIPLIERS.get(tier, 1.0)
    baseline = prior_baseline * tier_mult
    has_store_ema = False
    if store is not None:
        try:
            has_store_ema = store.get_stage_sample_count(category, stage) > 0
        except Exception:
            has_store_ema = False

    source = "prior"
    narrow = False
    remaining: Optional[float] = None
    overrun_seconds: Optional[float] = None

    if valid_progress and step_total_i > 0 and step_done_i >= step_total_i:
        # All declared items done: honest imminent, never a fake percentage.
        source = "checklist" if (has_checklist or checklist_derived) else "pace"
        return StageEtaDisplay(
            stage=stage,
            elapsed_sec=elapsed,
            baseline_sec=baseline,
            eta_seconds=0.0,
            overrun_seconds=None,
            text="即将收尾",
            min_seconds=0.0,
            max_seconds=0.0,
            source=source,
            workload_type=workload,
        )

    if valid_progress and 0 < step_done_i < step_total_i and elapsed >= 5.0:
        # Pace-driven recalibration from this round's measured per-step time.
        measured_step = elapsed / float(step_done_i)
        prior_step = baseline / float(step_total_i)
        if step_done_i == 1:
            # First step finished suspiciously fast: light smoothing avoids spikes.
            sec_per_step = 0.6 * measured_step + 0.4 * prior_step
        else:
            # >= 2 measured steps: measured pace dominates.
            sec_per_step = measured_step
        remaining = max(0.0, (step_total_i - step_done_i) * sec_per_step)
        source = "pace"
        narrow = True
    elif has_checklist and step_done_i < step_total_i:
        # Checklist without measured pace yet: use per-item prior, narrowed interval.
        remaining = max(0.0, (step_total_i - step_done_i) * (baseline / float(step_total_i)))
        source = "checklist"
        narrow = True
    else:
        remaining = baseline - elapsed
        if tier:
            source = "size_tier"
        elif has_store_ema:
            source = "ema"
        else:
            source = "prior"

    if remaining is None or remaining <= 0.0:
        overrun = max(0.0, elapsed - baseline) if baseline > 0 else 0.0
        if overrun <= 0.0:
            overrun = max(1.0, elapsed - max(0.0, baseline))
        short = _STAGE_ETA_SHORT.get(stage, "本阶段")
        overrun_minutes = max(1, int(math.ceil(overrun / 60.0)))
        return StageEtaDisplay(
            stage=stage,
            elapsed_sec=elapsed,
            baseline_sec=baseline,
            eta_seconds=0.0,
            overrun_seconds=overrun,
            text=f"{short}已超 +{overrun_minutes}m",
            min_seconds=0.0,
            max_seconds=0.0,
            source=source,
            workload_type=workload,
        )

    if workload == WORKLOAD_TOOL:
        text = format_stage_eta_linear(
            stage,
            remaining,
            step_done=step_done_i if valid_progress else None,
            step_total=step_total_i if valid_progress else None,
        )
        return StageEtaDisplay(
            stage=stage,
            elapsed_sec=elapsed,
            baseline_sec=baseline,
            eta_seconds=remaining,
            overrun_seconds=None,
            text=text,
            min_seconds=remaining,
            max_seconds=remaining,
            source=source,
            workload_type=workload,
        )

    # AI reasoning (and any non-deterministic v1.5 task): honest interval.
    if narrow:
        low_sec = 0.75 * remaining
        high_sec = 1.35 * remaining
    else:
        low_sec = 0.65 * remaining
        high_sec = 1.6 * remaining
    text = format_stage_eta_interval(stage, low_sec, high_sec, remaining_sec=remaining)
    return StageEtaDisplay(
        stage=stage,
        elapsed_sec=elapsed,
        baseline_sec=baseline,
        eta_seconds=remaining,
        overrun_seconds=None,
        text=text,
        min_seconds=low_sec,
        max_seconds=high_sec,
        source=source,
        workload_type=workload,
    )


def evaluate_task_eta(
    task: TaskItem,
    now: float,
    *,
    snapshot_time: float = 0.0,
    total_seconds: Optional[float] = None,
) -> EtaDisplay:
    """Evaluate live display fields for a task at *now* (honest semantics).

    ``total_seconds`` is accepted for backwards compatibility only and never
    produces an interpolated percent.
    """

    delta = max(0.0, now - snapshot_time) if snapshot_time and snapshot_time > 0 else 0.0
    refs = _ref_fields(task)

    # Completed tasks (recent progress.json entries).
    if task.status == TaskStatus.COMPLETED:
        return EtaDisplay(
            100.0,
            "measured",
            0.0,
            task.eta_text or "已完成 · 100%",
            None,
            None,
            **refs,
        )

    # Current round start drives all elapsed math (rework resets the round).
    round_started = float(getattr(task, "round_started_at", 0.0) or 0.0)
    if round_started <= 0.0:
        round_started = float(getattr(task, "started_at", 0.0) or 0.0)

    # Stall beats every estimate/measurement (existing real-stall semantics).
    if task.is_stalled:
        base_silent = float(task.stalled_seconds or 0.0)
        if base_silent <= 0:
            if task.last_activity_at and now >= task.last_activity_at:
                base_silent = max(0.0, now - task.last_activity_at)
            else:
                base_silent = STALL_THRESHOLD_SEC
        silent_seconds = base_silent + delta
        text = format_stalled_text(silent_seconds)
        percent = _clamp_percent(task.percent) if task.percent is not None else None
        return EtaDisplay(percent, "stalled", None, text, None, None, **refs)

    # Pure waiting items never show a misleading ETA countdown.
    if task.status == TaskStatus.WAITING:
        return EtaDisplay(
            None,
            "waiting",
            None,
            task.eta_text or "等待中 · 暂不估算剩余时间",
            None,
            None,
            **refs,
        )

    # ---- Layer 1: measured progress (percent and/or explicit eta_seconds) ----
    percent_raw = task.percent
    explicit_eta = task.progress_eta_seconds
    has_measured = percent_raw is not None or explicit_eta is not None
    if has_measured:
        elapsed = max(0.0, now - round_started) if round_started > 0 else 0.0
        percent = _clamp_percent(percent_raw) if percent_raw is not None else None
        if percent is not None and percent >= 100.0:
            return EtaDisplay(100.0, "measured", 0.0, "实测 100% · 即将完成", None, None, **refs)

        remaining: Optional[float] = None
        if explicit_eta is not None:
            try:
                explicit_value: Optional[float] = float(explicit_eta)
            except (TypeError, ValueError):
                explicit_value = None
            if (
                explicit_value is not None
                and math.isfinite(explicit_value)
                and explicit_value >= 0
            ):
                if snapshot_time and snapshot_time > 0:
                    remaining = max(0.0, explicit_value - delta)
                else:
                    remaining = max(0.0, explicit_value)
        elif percent is not None and percent > 0 and round_started > 0 and elapsed > 0:
            # Measured percent from progress.json: extrapolate remaining only
            # from that real measured rate (never from a time baseline).
            if snapshot_time and snapshot_time > 0 and task.eta_seconds is not None:
                remaining = max(0.0, float(task.eta_seconds) - delta)
            else:
                remaining = max(0.0, elapsed * (100.0 - percent) / percent)

        # Only show a countdown when it is a short, measured remaining time.
        if remaining is not None and 0.0 < remaining <= SOFT_COUNTDOWN_MAX_SECONDS:
            if percent is not None:
                text = f"实测 {_round_percent_text(percent)}% · {format_eta_phrase(remaining)}"
            else:
                text = f"实测 · {format_eta_phrase(remaining)}"
            return EtaDisplay(
                percent, "measured", remaining, text, None, None, **refs
            )
        if percent is not None:
            text = f"实测 {_round_percent_text(percent)}%"
        else:
            text = "实测"
        return EtaDisplay(percent, "measured", None, text, None, None, **refs)

    # ---- No measured data: elapsed only, or reference interval with >=8 samples ----
    if round_started <= 0:
        return EtaDisplay(None, "indeterminate", None, "正在执行 · --:-- · 暂不估算", None, None, **refs)

    elapsed = max(0.0, now - round_started)
    if refs["ref_sample_count"] >= REF_MIN_SAMPLES and refs["ref_low"] is not None:
        text = format_reference_text(
            elapsed,
            refs["ref_low"],
            refs["ref_mid"],
            refs["ref_high"],
            refs["ref_sample_count"],
        )
        mode = "reference"
    else:
        text = format_elapsed_only_text(elapsed)
        mode = "elapsed_only"
    if getattr(task, "is_reviewing", False):
        text = f"验收核查中 · {text}"
    return EtaDisplay(None, mode, None, text, None, None, **refs)


def _record_error(task: Any, errors: Optional[list[str]], message: str) -> None:
    if isinstance(errors, list):
        errors.append(message)
    bag = getattr(task, "eta_guard_errors", None)
    if not isinstance(bag, list):
        bag = []
        try:
            setattr(task, "eta_guard_errors", bag)
        except Exception:
            return
    bag.append(message)


def apply_eta(
    task: TaskItem,
    now: float,
    store: Optional[DurationProfileStore] = None,
    *,
    errors: Optional[list[str]] = None,
) -> EtaDisplay:
    """Compute and assign honest progress fields on *task* (collector path)."""

    # Category is locked at first write so a mid-task rename / Bot change can
    # never make the reference interval jump.
    if not getattr(task, "category_locked", False):
        category = "review" if getattr(task, "is_reviewing", False) else classify_task(task.title, task.bot)
        task.task_category = category
        task.category_locked = True
    else:
        category = task.task_category or "general"

    # Historical reference stats: only meaningful with >= 8 real samples.
    if store is not None:
        stats = store.get_reference_stats(category)
        task.ref_sample_count = int(stats.get("count") or 0)
        if task.ref_sample_count >= REF_MIN_SAMPLES and stats.get("low") is not None:
            task.ref_low_seconds = float(stats["low"])
            task.ref_mid_seconds = float(stats["mid"])
            task.ref_high_seconds = float(stats["high"])
            task.ref_source = f"profile:{category}"
        else:
            task.ref_low_seconds = None
            task.ref_mid_seconds = None
            task.ref_high_seconds = None
            task.ref_source = ""
    else:
        task.ref_sample_count = 0
        task.ref_low_seconds = None
        task.ref_mid_seconds = None
        task.ref_high_seconds = None
        task.ref_source = ""

    # Monotonic high-water guard for measured progress.json percentages.
    if task.percent is not None:
        new_raw = _clamp_percent(task.percent)
        if new_raw is None:
            task.percent = None
        else:
            try:
                high = max(0.0, float(task.percent_high_water or 0.0))
            except (TypeError, ValueError):
                high = 0.0
            if high <= 0.0:
                shown = new_raw
                high = new_raw
            elif new_raw > high + PERCENT_JUMP_LIMIT + 1e-9:
                shown = high
                _record_error(
                    task,
                    errors,
                    f"progress percent jump rejected for {task.id}: {high:.1f}% -> {new_raw:.1f}%",
                )
            elif new_raw < high:
                shown = high
            else:
                shown = new_raw
                high = new_raw
            task.percent = shown
            task.percent_high_water = high

    # Future timestamps (clock rollback) are clamped to 0 and recorded.
    round_started = float(getattr(task, "round_started_at", 0.0) or getattr(task, "started_at", 0.0) or 0.0)
    if round_started > now + 1.0:
        _record_error(task, errors, f"future round_started_at clamped for {task.id}")

    display = evaluate_task_eta(task, now, snapshot_time=0.0, total_seconds=None)

    task.progress_percent = (
        _clamp_percent(display.percent) if display.percent is not None else None
    )
    task.progress_mode = display.mode
    task.eta_seconds = (
        max(0.0, float(display.eta_seconds)) if display.eta_seconds is not None else None
    )
    task.overrun_seconds = None
    task.eta_text = display.eta_text
    task.estimated_total_seconds = None
    task.ref_low_seconds = display.ref_low
    task.ref_mid_seconds = display.ref_mid
    task.ref_high_seconds = display.ref_high
    task.ref_sample_count = display.ref_sample_count
    task.ref_source = display.ref_source
    if getattr(task, "workflow_stage", "") and task.is_running:
        stage_display = estimate_stage_eta(task, now, store)
        task.stage_eta_sec = stage_display.eta_seconds
        task.stage_eta_text = stage_display.text
        task.stage_eta_min_sec = stage_display.min_seconds
        task.stage_eta_max_sec = stage_display.max_seconds
        task.stage_eta_source = stage_display.source
    else:
        task.stage_eta_sec = None
        task.stage_eta_text = ""
        task.stage_eta_min_sec = None
        task.stage_eta_max_sec = None
        task.stage_eta_source = ""
    return display


# ---------------------------------------------------------------------------
# Tray tooltip (no percentages / countdowns; stuck-step count only)
# ---------------------------------------------------------------------------


def _short_stuck_label(task: TaskItem) -> str:
    from .steps import effective_step_label

    label = effective_step_label(task)
    label = label.replace("正在", "", 1)
    label = label.replace("：", " ").replace(":", " ")
    label = re.sub(r"\s+", " ", label).strip()
    if not label:
        label = "某一步骤"
    if len(label) > 40:
        label = label[:39].rstrip() + "…"
    return label


def tooltip_eta_segment(task: TaskItem) -> str:
    """Compact tray-tooltip segment: stuck-step notice or plain ``执行中``.

    Percentages and countdowns are intentionally gone.
    """

    if task is None:
        return ""
    if task.is_stalled or task.progress_mode == "stalled":
        return ""
    if getattr(task, "step_stuck_level", "") == "stuck":
        silent = float(getattr(task, "step_silent_seconds", 0.0) or 0.0)
        minutes = max(1, int(silent // 60))
        return f"卡在「{_short_stuck_label(task)}」（{minutes} 分）"
    if task.status == TaskStatus.COMPLETED:
        return ""
    return "执行中"


def _fit_tooltip(text: str, limit: int = TOOLTIP_LIMIT) -> str:
    if len(text) <= limit:
        return text
    # First try dropping the middle segment, then hard-truncate as a last resort.
    parts = text.split("｜")
    if len(parts) >= 3:
        shorter = "｜".join([parts[0], parts[-1]])
        if len(shorter) <= limit:
            return shorter
    if len(text) > limit:
        return text[: max(0, limit - 1)].rstrip() + "…"
    return text


def build_tray_tooltip(snapshot: Snapshot) -> str:
    """Win32-safe (<=127 chars) tray tooltip: running / stuck / pending counts."""

    if not getattr(snapshot, "orca_detected", True) and snapshot.total_count == 0:
        return "Orca 进度监控：未检测到 Orca｜请先启动 Orca"

    needs = snapshot.needs_you_count
    running = snapshot.running_count
    stalled = snapshot.stalled_count
    lost = getattr(snapshot, "lost_count", 0)

    if running == 0:
        head = "Orca 进度监控：当前空闲"
        if lost:
            head += f"（{lost} 疑似失联）"
        elif stalled:
            head += f"（{stalled} 可能卡住）"
        return _fit_tooltip(f"{head}｜{needs} 待拍板")

    head = f"Orca 进度：{running} 运行中"
    if lost:
        head += f"（{lost} 疑似失联）"
        return _fit_tooltip(f"{head}｜{needs} 待拍板")
    if stalled:
        head += f"（{stalled} 可能卡住）"
        return _fit_tooltip(f"{head}｜{needs} 待拍板")

    stuck_steps = [
        task
        for task in snapshot.tasks
        if task.status == TaskStatus.RUNNING
        and not task.is_stalled
        and getattr(task, "step_stuck_level", "") == "stuck"
    ]
    if stuck_steps:
        primary_stuck = max(
            stuck_steps, key=lambda task: float(getattr(task, "step_silent_seconds", 0.0) or 0.0)
        )
        silent = float(getattr(primary_stuck, "step_silent_seconds", 0.0) or 0.0)
        minutes = max(1, int(silent // 60))
        segment = (
            f"{len(stuck_steps)} 项卡在「{_short_stuck_label(primary_stuck)}」（{minutes} 分）"
        )
        return _fit_tooltip(f"{head}｜{segment}｜{needs} 待拍板")

    primary = next(
        (task for task in snapshot.tasks if task.status == TaskStatus.RUNNING and not task.is_stalled),
        None,
    )
    segment = tooltip_eta_segment(primary) if primary is not None else ""
    if segment:
        text = f"{head}｜{segment}｜{needs} 待拍板"
    else:
        text = f"{head}｜{needs} 待拍板"
    return _fit_tooltip(text)
