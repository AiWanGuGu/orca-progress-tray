"""Pure step parsing helpers: journal rows / tool calls -> plain-language steps.

No Qt and no sqlite3 imports here so every branch is cheap to unit test and
safe to reuse from the collector, the tray and preview renderers.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any

STEP_KINDS = ("tool", "model", "queue", "retry", "blocked", "note", "unknown")
STEP_STATES = (
    "running",
    "awaiting_model",
    "queued",
    "retrying",
    "waiting_human",
    "done",
    "error",
    "unknown",
)

# Long-running command whitelist: thresholds are multiplied by 3 so a real
# build/test/render is not flagged too early.  ``sleep`` / ``wait`` /
# ``tail -f`` are *never* exempted even if they appear together with a
# whitelisted word.
LONG_COMMAND_WHITELIST = (
    "pytest",
    "npm i",
    "pnpm i",
    "yarn",
    "pip install",
    "cargo build",
    "dotnet build",
    "msbuild",
    "ffmpeg",
    "davinci",
    "render",
    "export",
    "导出",
    "渲染",
    "转码",
    "压缩",
)
NOT_EXEMPT_PATTERNS = (
    re.compile(r"\bsleep\b", re.IGNORECASE),
    re.compile(r"\bwait\b", re.IGNORECASE),
    re.compile(r"\btail\s+-f\b", re.IGNORECASE),
)

DEFAULT_WARN_SECONDS = 150.0
DEFAULT_STUCK_SECONDS = 300.0
DEFAULT_AWAITING_MODEL_STUCK_SECONDS = 180.0
LONG_COMMAND_MULTIPLIER = 3.0

_TOOL_GROUPS: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (
        ("shell", "bash", "exec", "run", "terminal", "pwsh", "powershell", "execute"),
        "tool",
        "running",
        "正在执行命令：{arg}",
    ),
    (("read", "read_file", "view", "cat"), "tool", "running", "正在读取文件：{arg}"),
    (("write", "write_file", "create_file"), "tool", "running", "正在写入文件：{arg}"),
    (
        ("edit", "edit_file", "apply_patch", "str_replace", "patch", "replace"),
        "tool",
        "running",
        "正在修改文件：{arg}",
    ),
    (("grep", "search", "glob", "find", "codesearch"), "tool", "running", "正在检索：{arg}"),
    (
        ("webfetch", "websearch", "web_search", "fetch"),
        "tool",
        "running",
        "正在联网检索：{arg}",
    ),
    (("task", "subagent", "agent"), "tool", "running", "正在派生子任务"),
    (("todowrite", "todo_write"), "tool", "running", "正在更新任务清单"),
    (("skill",), "tool", "running", "正在加载技能：{arg}"),
    (("question", "ask"), "blocked", "waiting_human", "等待你回答"),
)

TOOL_LABEL_MAP: dict[str, tuple[str, str, str]] = {}
for _names, _kind, _state, _template in _TOOL_GROUPS:
    for _name in _names:
        TOOL_LABEL_MAP[_name] = (_kind, _state, _template)

TOOL_GROUPS = tuple(
    (names, kind, state, template) for names, kind, state, template in _TOOL_GROUPS
)

_RETRY_ATTEMPT_RE = re.compile(r"\bRetry\s+(\d+)\b", re.IGNORECASE)
_RETRY_MARKERS = (
    "retry",
    "retrying",
    "rate-limited",
    "rate limit",
    "429",
    "usage limit",
    "temporarily",
    "econnreset",
    "enotfound",
    "timed out",
    "timeout",
)

_INPUT_KEYS: tuple[tuple[str, ...], ...] = (
    ("command", "cmd", "script"),
    ("path", "filePath", "file_path", "filename", "file"),
    ("pattern", "query"),
    ("url", "href"),
    ("description", "desc", "prompt", "name", "skill"),
)


@dataclass
class StepInfo:
    step_kind: str = "unknown"
    step_state: str = "unknown"
    step_label: str = "执行中…"
    step_detail: str = ""
    step_tool: str = ""
    step_started_at: float = 0.0
    step_source: str = "none"

    def as_dict(self) -> dict[str, Any]:
        return {
            "step_kind": self.step_kind,
            "step_state": self.step_state,
            "step_label": self.step_label,
            "step_detail": self.step_detail,
            "step_tool": self.step_tool,
            "step_started_at": self.step_started_at,
            "step_source": self.step_source,
        }


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _load_json(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return None


def _clamp_text(text: str, limit: int) -> str:
    text = _clean_text(text)
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return text[: limit - 1].rstrip() + "…"


def basename(path: Any) -> str:
    """Basename that understands both Windows ``\\`` and POSIX ``/`` paths."""

    text = str(path or "").strip().strip("\"'")
    if not text:
        return ""
    text = text.rstrip("\\/")
    if not text:
        return ""
    return re.split(r"[\\/]", text)[-1]


def truncate_command(command: Any, limit: int = 40) -> str:
    """Keep only the leading command before ``;``/``&&``/``|`` and cap length."""

    text = _clean_text(command)
    if not text:
        return ""
    match = re.search(r";|&&|\|\||\||\r?\n", text)
    if match is not None:
        text = text[: match.start()]
    text = text.strip()
    if text.startswith("&"):
        text = text[1:].lstrip()
    if text[:1] in ("\"", "'"):
        quote = text[0]
        end = text.find(quote, 1)
        if end > 0:
            text = text[1:end] + text[end + 1 :]
    text = _clean_text(text)
    if len(text) > limit:
        text = text[: max(0, limit - 1)].rstrip() + "…"
    return text


def extract_host(url: Any) -> str:
    text = str(url or "").strip().strip("\"'")
    if not text:
        return ""
    text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text)
    text = text.split("/")[0].split("?")[0].split("#")[0]
    if "@" in text:
        text = text.rsplit("@", 1)[1]
    if text.count(":") == 1:
        text = text.split(":", 1)[0]
    return text


def extract_input_fields(input_obj: Any) -> dict[str, str]:
    """Normalise known tool input aliases into command/path/pattern/url/description."""

    if not isinstance(input_obj, dict):
        if isinstance(input_obj, str):
            return {"command": input_obj} if input_obj.strip() else {}
        return {}
    fields: dict[str, str] = {}
    for canonical, aliases in zip(("command", "path", "pattern", "url", "description"), _INPUT_KEYS):
        for alias in aliases:
            value = input_obj.get(alias)
            if isinstance(value, (int, float)):
                value = str(value)
            if isinstance(value, str) and value.strip():
                fields[canonical] = value.strip()
                break
    return fields


def _tool_lookup(name: str) -> tuple[str, tuple[str, str, str]]:
    """Return (matched_key, (kind, state, template)); key '' when numeric."""

    lower = (name or "").strip().lower()
    if not lower:
        return "", ("unknown", "unknown", "")
    if lower in TOOL_LABEL_MAP:
        return lower, TOOL_LABEL_MAP[lower]
    if "__" in lower:
        tail = lower.rsplit("__", 1)[-1]
        if tail in TOOL_LABEL_MAP:
            return tail, TOOL_LABEL_MAP[tail]
    return "", ("unknown", "running", "正在调用工具：{arg}")


def is_known_tool(name: Any) -> bool:
    key, _spec = _tool_lookup(str(name or ""))
    return bool(key)


def _format_detail(
    fields: dict[str, str], raw_input: Any, *, prefer_description: bool = False
) -> str:
    parts: list[str] = []
    if prefer_description and fields.get("description"):
        parts.append(_clean_text(fields["description"]))
    elif fields.get("command"):
        parts.append(_clean_text(fields["command"]))
        cwd = ""
        if isinstance(raw_input, dict):
            cwd = _clean_text(raw_input.get("cwd") or raw_input.get("workdir") or "")
        if cwd:
            parts.append(f"目录：{cwd}")
    elif fields.get("path"):
        parts.append(_clean_text(fields["path"]))
    elif fields.get("pattern"):
        text = fields["pattern"]
        if fields.get("description"):
            text = f"{text}（{fields['description']}）"
        parts.append(text)
    elif fields.get("url"):
        parts.append(fields["url"])
    elif fields.get("description"):
        parts.append(fields["description"])
    if prefer_description and not parts and fields.get("command"):
        parts.append(_clean_text(fields["command"]))
    detail = " · ".join(part for part in parts if part)
    return _clamp_text(detail, 200)


def _tool_arg(template: str, fields: dict[str, str], raw_input: Any) -> str:
    if "正在执行命令" in template:
        return truncate_command(fields.get("command", ""), 40) or "（命令）"
    if "文件" in template:
        return _clamp_text(basename(fields.get("path", "")) or "未知文件", 28)
    if "正在检索" in template:
        return _clamp_text(fields.get("pattern", ""), 24) or "（关键词）"
    if "联网检索" in template:
        return _clamp_text(extract_host(fields.get("url", "")), 28) or "网络"
    if "加载技能" in template:
        value = fields.get("description") or fields.get("pattern") or ""
        if isinstance(raw_input, dict):
            value = value or str(raw_input.get("name") or raw_input.get("skill") or "")
        return _clamp_text(value, 24) or "技能"
    if "调用工具" in template:
        return _clamp_text(fields.get("description") or "", 24)
    return ""


def _parse_timestamp(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number) or number <= 0:
        return 0.0
    if number >= 1e11:
        number /= 1000.0
    return number


def _parse_observed_at(placement_json: Any) -> float:
    placement = _load_json(placement_json)
    if not isinstance(placement, dict):
        return 0.0
    return _parse_timestamp(placement.get("observedAt"))


def parse_step_from_journal_row(
    kind: Any,
    message_role: Any,
    assistant_prose: Any,
    lifecycle_state: Any,
    payload_json: Any,
    placement_json: Any,
) -> StepInfo:
    """Turn one ``journal_items`` row into a :class:`StepInfo`.

    Any missing / invalid payload or placement returns the honest fallback
    ``step_source='none'`` without raising.
    """

    observed_at = _parse_observed_at(placement_json)
    if observed_at <= 0.0:
        return StepInfo()
    payload = _load_json(payload_json)
    if not isinstance(payload, dict):
        return StepInfo()
    body = payload.get("body")
    if not isinstance(body, dict):
        return StepInfo()
    row_kind = str(kind or body.get("kind") or "").strip().lower()
    role = str(message_role or body.get("role") or "").strip().lower()
    prose = str(assistant_prose or "").strip().lower() in ("1", "true", "yes")

    if row_kind == "status":
        text = " ".join(
            str(body.get(key) or "")
            for key in ("message", "text", "reason", "cause", "detail")
        )
        if not text.strip():
            text = json.dumps(payload, ensure_ascii=False)
        lower = text.lower()
        if any(marker in lower for marker in _RETRY_MARKERS):
            match = _RETRY_ATTEMPT_RE.search(text)
            attempt = 0
            if match:
                attempt = int(match.group(1))
            else:
                try:
                    attempt = int(body.get("retry") or body.get("attempt") or 0)
                except (TypeError, ValueError):
                    attempt = 0
            label = f"模型 API 重试中（第 {attempt} 次）" if attempt > 0 else "模型 API 重试中…"
            return StepInfo(
                step_kind="retry",
                step_state="retrying",
                step_label=label,
                step_detail=_clamp_text(text, 200),
                step_started_at=observed_at,
                step_source="journal",
            )
        return StepInfo(
            step_kind="unknown",
            step_state="unknown",
            step_label="",
            step_started_at=observed_at,
            step_source="journal",
        )

    if row_kind == "tool-call":
        name = str(body.get("name") or body.get("toolName") or payload.get("name") or "").strip()
        raw_state = str(body.get("state") or lifecycle_state or "").strip().lower()
        raw_input = body.get("input")
        if raw_input is None:
            raw_input = body.get("arguments") or body.get("args")
        fields = extract_input_fields(raw_input)
        key, (group_kind, group_state, template) = _tool_lookup(name)
        arg = _tool_arg(template, fields, raw_input)
        if group_kind == "blocked":
            label = template
        elif template:
            label = template.format(arg=arg) if "{arg}" in template else template
        else:
            label = f"正在调用工具：{_clamp_text(name, 24) or '未知工具'}"
        if key == "":
            # Unknown tool: keep the raw tool name visible, but mark the step
            # kind unknown so the optional summary gate can offer help.
            label = f"正在调用工具：{_clamp_text(name, 24) or '未知工具'}"
        prefer_desc = (
            template in ("正在派生子任务", "正在更新任务清单")
            or "加载技能" in template
        )
        detail = _format_detail(fields, raw_input, prefer_description=prefer_desc)
        if raw_state in ("completed", "done", "success", "succeeded"):
            return StepInfo(
                step_kind=group_kind if group_kind != "unknown" else "tool",
                step_state="done",
                step_label="",
                step_detail=detail,
                step_tool=name,
                step_started_at=observed_at,
                step_source="journal",
            )
        if raw_state in ("error", "failed", "failure"):
            return StepInfo(
                step_kind=group_kind if group_kind != "unknown" else "tool",
                step_state="error",
                step_label=label,
                step_detail=detail,
                step_tool=name,
                step_started_at=observed_at,
                step_source="journal",
            )
        if key == "":
            return StepInfo(
                step_kind="unknown",
                step_state="running",
                step_label=label,
                step_detail=detail,
                step_tool=name,
                step_started_at=observed_at,
                step_source="journal",
            )
        return StepInfo(
            step_kind=group_kind,
            step_state=group_state,
            step_label=label,
            step_detail=detail,
            step_tool=name,
            step_started_at=observed_at,
            step_source="journal",
        )

    if row_kind == "message":
        blocks = body.get("blocks")
        block_text = ""
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict):
                    if block.get("type") in ("text", "output_text", "markdown"):
                        candidate = block.get("text") or block.get("content") or ""
                        if isinstance(candidate, str) and candidate.strip():
                            block_text += candidate
        if role == "reasoning":
            return StepInfo(
                step_kind="model",
                step_state="awaiting_model",
                step_label="模型思考中…",
                step_detail=_clamp_text(block_text, 200),
                step_started_at=observed_at,
                step_source="journal",
            )
        if role in ("assistant", "model"):
            if block_text.strip().upper().replace(" ", "_") == "NO_REPLY":
                # NO_REPLY is an intermediate acknowledgement while waiting for
                # background work / callbacks -- never a finished reply.
                return StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="正在推进后续步骤…",
                    step_started_at=observed_at,
                    step_source="journal",
                )
            if prose or block_text.strip():
                return StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="正在输出回复…",
                    step_detail=_clamp_text(block_text, 200),
                    step_started_at=observed_at,
                    step_source="journal",
                )
            if isinstance(blocks, list) and blocks:
                return StepInfo(
                    step_kind="model",
                    step_state="awaiting_model",
                    step_label="等待模型响应",
                    step_started_at=observed_at,
                    step_source="journal",
                )
            return StepInfo(
                step_kind="model",
                step_state="awaiting_model",
                step_label="正在输出回复…",
                step_started_at=observed_at,
                step_source="journal",
            )
        if role == "user":
            return StepInfo(
                step_kind="note",
                step_state="running",
                step_label="正在处理新指令…",
                step_detail=_clamp_text(block_text, 200),
                step_started_at=observed_at,
                step_source="journal",
            )
        return StepInfo(
            step_kind="unknown",
            step_state="unknown",
            step_label="",
            step_started_at=observed_at,
            step_source="journal",
        )

    if row_kind in ("approval", "question"):
        state = str(lifecycle_state or body.get("state") or "").strip().lower()
        if state in ("", "pending", "waiting", "running"):
            label = "等待你回答" if row_kind == "question" else "等待你确认"
            return StepInfo(
                step_kind="blocked",
                step_state="waiting_human",
                step_label=label,
                step_detail=_clamp_text(
                    body.get("question") or body.get("prompt") or body.get("message") or "", 200
                ),
                step_started_at=observed_at,
                step_source="journal",
            )
        return StepInfo(
            step_kind="blocked",
            step_state="done",
            step_label="",
            step_started_at=observed_at,
            step_source="journal",
        )

    if row_kind == "diff":
        return StepInfo(
            step_kind="tool",
            step_state="running",
            step_label="正在写入改动…",
            step_detail=_clamp_text(body.get("path") or body.get("file") or "", 200),
            step_started_at=observed_at,
            step_source="journal",
        )

    return StepInfo(
        step_kind="unknown",
        step_state="unknown",
        step_label="",
        step_started_at=observed_at,
        step_source="journal",
    )


def is_long_running_command(command: Any) -> bool:
    """Whitelisted builds/tests/renders get x3 thresholds; sleep/wait/tail -f never do."""

    text = str(command or "")
    if not text.strip():
        return False
    if any(pattern.search(text) for pattern in NOT_EXEMPT_PATTERNS):
        return False
    lower = text.lower()
    return any(word.lower() in lower for word in LONG_COMMAND_WHITELIST)


def classify_stuck_level(
    silent_seconds: Any,
    step_state: Any = "",
    command: Any = "",
    cfg: Any = None,
) -> str:
    """Return ``''`` / ``'warn'`` / ``'stuck'`` for a step's silent duration."""

    try:
        silent = float(silent_seconds or 0.0)
    except (TypeError, ValueError):
        silent = 0.0
    if not math.isfinite(silent) or silent < 0:
        silent = 0.0

    def _value(key: str, default: float) -> float:
        if cfg is None:
            return default
        if isinstance(cfg, dict):
            raw = cfg.get(key, default)
        else:
            raw = getattr(cfg, key, default)
        try:
            number = float(raw)
        except (TypeError, ValueError):
            return default
        return number if math.isfinite(number) and number > 0 else default

    warn = _value("warn_seconds", DEFAULT_WARN_SECONDS)
    stuck = _value("stuck_seconds", DEFAULT_STUCK_SECONDS)
    awaiting_stuck = _value("awaiting_model_stuck_seconds", DEFAULT_AWAITING_MODEL_STUCK_SECONDS)

    state = str(step_state or "").strip().lower()
    if is_long_running_command(command):
        warn *= LONG_COMMAND_MULTIPLIER
        stuck *= LONG_COMMAND_MULTIPLIER
    if state == "awaiting_model":
        if silent >= awaiting_stuck:
            return "stuck"
        if silent >= warn:
            return "warn"
        return ""
    if silent >= stuck:
        return "stuck"
    if silent >= warn:
        return "warn"
    return ""


def normalize_step_fields(task: Any) -> None:
    """Clamp step fields on a TaskItem in-place (shared by models.__post_init__)."""

    if getattr(task, "step_kind", "") not in STEP_KINDS:
        task.step_kind = "unknown"
    if getattr(task, "step_state", "") not in STEP_STATES:
        task.step_state = "unknown"
    try:
        task.step_started_at = max(0.0, float(getattr(task, "step_started_at", 0.0) or 0.0))
    except (TypeError, ValueError):
        task.step_started_at = 0.0
    try:
        task.step_observed_at = max(0.0, float(getattr(task, "step_observed_at", 0.0) or 0.0))
    except (TypeError, ValueError):
        task.step_observed_at = 0.0
    try:
        task.step_silent_seconds = max(0.0, float(getattr(task, "step_silent_seconds", 0.0) or 0.0))
    except (TypeError, ValueError):
        task.step_silent_seconds = 0.0
    if getattr(task, "step_stuck_level", "") not in ("", "warn", "stuck"):
        task.step_stuck_level = ""
    task.step_label = _clamp_text(getattr(task, "step_label", "") or "", 60)
    task.step_detail = _clamp_text(getattr(task, "step_detail", "") or "", 200)
    task.step_summary = _clamp_text(getattr(task, "step_summary", "") or "", 28)
    task.step_summary_hint = _clamp_text(getattr(task, "step_summary_hint", "") or "", 40)
    if getattr(task, "step_summary_state", "") not in ("", "fresh", "cached", "skipped", "failed"):
        task.step_summary_state = ""
    try:
        task.step_summary_at = max(0.0, float(getattr(task, "step_summary_at", 0.0) or 0.0))
    except (TypeError, ValueError):
        task.step_summary_at = 0.0


def effective_step_label(task: Any) -> str:
    """Display priority: concise summary (when present) over local label."""

    summary = getattr(task, "step_summary", "") or ""
    if summary.strip():
        return summary.strip()
    label = getattr(task, "step_label", "") or ""
    if label.strip():
        return label.strip()
    return "执行中…"


def stuck_notice(task: Any, now: float = 0.0) -> str:
    """Amber card line when a step is stuck: ``卡在：<step>（已 X 分）``."""

    if getattr(task, "step_stuck_level", "") != "stuck":
        return ""
    label = effective_step_label(task)
    silent = getattr(task, "step_silent_seconds", 0.0) or 0.0
    try:
        if now > 0 and getattr(task, "step_observed_at", 0.0):
            silent = max(silent, now - float(task.step_observed_at))
    except (TypeError, ValueError):
        pass
    minutes = max(1, int(float(silent) // 60))
    return f"卡在：{label}（已 {minutes} 分）"


# ---------------------------------------------------------------------------
# v1.4 deterministic workflow stage decomposition (0-Token, no extra SQL)
# ---------------------------------------------------------------------------

WORKFLOW_STAGES = ("planning", "executing", "verifying", "reviewing", "reworking")
WORKFLOW_STAGE_LABELS = {
    "planning": "策划/分析",
    "executing": "正在执行",
    "verifying": "自检/收尾",
    "reviewing": "移交审核/终审",
}
WORKFLOW_STAGE_INDEX = {
    "planning": 0,
    "executing": 1,
    "verifying": 2,
    "reviewing": 3,
}
STAGE_NODES = (
    ("planning", "策划"),
    ("executing", "执行"),
    ("verifying", "自检"),
    ("reviewing", "终审"),
)
STAGE_SHORT_LABELS = dict(STAGE_NODES)
STAGE_DEBOUNCE_POLLS = 2
STAGE_DEBOUNCE_SECONDS = 8.0
STAGE_MIN_VALID_DURATION = 5.0
STAGE_MAX_TRACKED_TASKS = 512
STAGE_TRACKER_STALE_SECONDS = 1800.0

_PLANNING_TOOLS = {
    "read",
    "read_file",
    "view",
    "cat",
    "grep",
    "search",
    "glob",
    "find",
    "codesearch",
    "webfetch",
    "websearch",
    "web_search",
    "fetch",
    "skill",
    "task",
    "subagent",
    "agent",
    "todowrite",
    "todo_write",
    "question",
    "ask",
}
_EXEC_TOOLS = {
    "write",
    "write_file",
    "create_file",
    "edit",
    "edit_file",
    "apply_patch",
    "str_replace",
    "patch",
    "replace",
}
_SHELL_TOOLS = {"shell", "bash", "exec", "run", "terminal", "pwsh", "powershell", "execute"}
_VERIFY_MARKERS = (
    "pytest",
    "py.test",
    "unittest",
    "npm test",
    "pnpm test",
    "yarn test",
    "cargo test",
    "go test",
    "单测",
    "单元测试",
    "回归测试",
    "测试通过",
    "跑测试",
    "运行测试",
    "lint",
    "ruff",
    "flake8",
    "pylint",
    "mypy",
    "pyright",
    "tsc ",
    "类型检查",
    "冒烟",
    "smoke",
    "打包校验",
    "校验",
    "自检",
    "验收核查",
    "归档",
    "黑板",
    "blackboard",
    "整理交付",
    "收尾",
    "汇总报告",
    "交付结果",
    "文档整理",
    "验收",
)
_REVIEW_MARKERS = (
    "移交审核",
    "等待终审",
    "等待审片",
    "终审",
    "审片",
    "review handoff",
    "coordinator 汇总",
    "汇总终审",
)
_PLANNING_MARKERS = (
    "正在读取",
    "正在检索",
    "正在联网",
    "读取文件",
    "检索",
    "调研",
    "分析",
    "方案",
    "策划",
    "规划",
    "探索",
    "梳理",
    "澄清",
    "联网搜索",
    "代码搜索",
    "加载技能",
    "更新任务清单",
    "派生子任务",
    "模型思考",
    "思考中",
    "等待模型",
    "等待你回答",
)
_PLANNING_COMMAND_MARKERS = (
    " rg ",
    "grep ",
    "find ",
    "ls ",
    "dir ",
    "cat ",
    "get-childitem",
    "select-string",
    "git status",
    "git log",
    "git diff",
    "tree ",
)
_REWORK_MARKERS = ("返工", "rework", "revise after review", "按验收意见")
_ROUND_RE = re.compile(r"第\s*(\d+)\s*轮")
# v1.5 stage misclassification guard: "按策划单执行 / 方案落地" is executing,
# not planning.  Only static title/stage text is overridden; measured tool
# evidence and the tracker's executing lock still take priority.
_PLANNING_TOPIC_MARKERS = ("策划单", "策划", "方案", "规划")
_LANDING_ACTION_MARKERS = (
    "执行",
    "落地",
    "新建",
    "渲染",
    "修改",
    "实现",
    "修复",
    "构建",
    "剪辑",
    "导出",
    "转码",
    "编码",
    "开发",
    "生成",
    "测试",
)
_PLANNING_READONLY_COMMAND_MARKERS = (
    "rg ",
    "grep ",
    "find ",
    "ls ",
    "dir ",
    "cat ",
    "get-childitem",
    "select-string",
    "git status",
    "git log",
    "git diff",
    "tree ",
)


def _landing_overrides_planning(static_text: str) -> bool:
    text = str(static_text or "").lower()
    if not text:
        return False
    has_topic = any(marker in text for marker in _PLANNING_TOPIC_MARKERS)
    has_action = any(marker in text for marker in _LANDING_ACTION_MARKERS)
    return has_topic and has_action


def is_substantive_execution_step(task: Any) -> bool:
    """True for real write/edit/build/render work (never a read-only probe)."""

    kind = str(getattr(task, "step_kind", "") or "").lower()
    label = str(getattr(task, "step_label", "") or "")
    detail = str(getattr(task, "step_detail", "") or "")
    tool = str(getattr(task, "step_tool", "") or "").strip().lower()
    if "__" in tool:
        tool = tool.rsplit("__", 1)[-1]
    if kind == "tool" and tool in _EXEC_TOOLS:
        return True
    if label.startswith(("正在写入文件", "正在修改文件", "正在写入改动")):
        return True
    if tool in _SHELL_TOOLS or label.startswith(("正在执行命令", "正在调用工具")):
        command_hay = f" {label.lower()} {detail.lower()} "
        # A read-only shell probe stays planning-capable; any real business
        # command (build/render/script/tests) locks the task into executing.
        if any(marker in command_hay for marker in _PLANNING_READONLY_COMMAND_MARKERS):
            return any(marker in command_hay for marker in _VERIFY_MARKERS)
        return True
    return False


def workflow_stage_label(stage: str, rework_round: int = 0) -> str:
    if stage == "reworking":
        round_no = max(2, int(rework_round or 2))
        return f"第 {round_no} 轮返工中"
    return WORKFLOW_STAGE_LABELS.get(stage, "")


def normalize_workflow_fields(task: Any) -> None:
    """Normalize v1.4 workflow fields on a TaskItem in-place."""

    stage = str(getattr(task, "workflow_stage", "") or "").strip().lower()
    if stage not in WORKFLOW_STAGES:
        stage = ""
    try:
        round_index = max(1, int(getattr(task, "round_index", 1) or 1))
    except (TypeError, ValueError):
        round_index = 1
    try:
        rework_round = max(0, int(getattr(task, "rework_round", 0) or 0))
    except (TypeError, ValueError):
        rework_round = 0
    try:
        index = int(getattr(task, "workflow_stage_index", 0) or 0)
    except (TypeError, ValueError):
        index = 0
    if stage == "reworking":
        index = max(0, min(3, index))
        if rework_round < 2:
            rework_round = max(2, round_index)
        if not getattr(task, "is_rework", False):
            task.is_rework = True
    elif stage in WORKFLOW_STAGE_INDEX:
        index = WORKFLOW_STAGE_INDEX[stage]
        if not rework_round and getattr(task, "is_rework", False):
            rework_round = max(2, round_index)
    else:
        index = 0
        if not getattr(task, "is_rework", False):
            rework_round = 0
    if getattr(task, "is_rework", False) and rework_round < 2:
        rework_round = max(2, round_index)
    try:
        elapsed = max(0.0, float(getattr(task, "workflow_stage_elapsed_sec", 0.0) or 0.0))
    except (TypeError, ValueError):
        elapsed = 0.0
    if not math.isfinite(elapsed):
        elapsed = 0.0
    task.workflow_stage = stage
    task.workflow_stage_index = index
    task.rework_round = rework_round
    task.workflow_stage_elapsed_sec = elapsed
    label = str(getattr(task, "workflow_stage_label", "") or "").strip()
    expected_label = workflow_stage_label(stage, rework_round) if stage else ""
    if stage and (not label or stage == "reworking"):
        label = expected_label
    if not stage:
        label = ""
    task.workflow_stage_label = label
    eta = getattr(task, "stage_eta_sec", None)
    if eta is not None:
        try:
            eta = float(eta)
        except (TypeError, ValueError):
            eta = None
        if eta is not None and (not math.isfinite(eta) or eta < 0):
            eta = None
    task.stage_eta_sec = eta
    task.stage_eta_text = _clamp_text(getattr(task, "stage_eta_text", "") or "", 40)


def _stage_from_step(task: Any) -> str:
    kind = str(getattr(task, "step_kind", "") or "").lower()
    state = str(getattr(task, "step_state", "") or "").lower()
    label = str(getattr(task, "step_label", "") or "")
    detail = str(getattr(task, "step_detail", "") or "")
    stage_text = str(getattr(task, "stage", "") or "")
    title_text = str(getattr(task, "title", "") or "")
    static_text = f"{title_text} {stage_text}"
    landing_override = _landing_overrides_planning(static_text)
    tool = str(getattr(task, "step_tool", "") or "").strip().lower()
    if "__" in tool:
        tool = tool.rsplit("__", 1)[-1]
    lower_label = label.lower()
    lower_detail = detail.lower()
    lower_stage = stage_text.lower()
    lower_title = title_text.lower()
    step_hay = f"{lower_label} {lower_detail}"
    stage_hay = f"{step_hay} {lower_stage}"
    static_hay = f"{lower_title} {lower_stage}"

    if kind == "blocked" or state in ("waiting_human",):
        return "planning"
    if any(marker in stage_hay for marker in _REVIEW_MARKERS):
        return "reviewing"
    if kind == "tool" or label.startswith(("正在执行命令", "正在调用工具")):
        if any(marker in step_hay for marker in _VERIFY_MARKERS):
            return "verifying"
        if tool in _EXEC_TOOLS or label.startswith(("正在写入文件", "正在修改文件", "正在写入改动")):
            return "executing"
        if tool in _SHELL_TOOLS or label.startswith(("正在执行命令", "正在调用工具")):
            command_hay = f" {lower_label} {lower_detail} "
            if any(marker in step_hay for marker in _VERIFY_MARKERS):
                return "verifying"
            if any(marker in command_hay for marker in _PLANNING_COMMAND_MARKERS):
                if landing_override:
                    return "executing"
                return "planning"
            return "executing"
        if tool in _PLANNING_TOOLS or label.startswith(
            ("正在读取文件", "正在检索", "正在联网检索", "正在加载技能", "正在派生子任务", "正在更新任务清单")
        ):
            if landing_override:
                return "executing"
            return "planning"
    if kind == "model":
        if any(marker in step_hay for marker in _VERIFY_MARKERS):
            return "verifying"
        if landing_override:
            return "executing"
        return "planning"
    if any(marker in step_hay for marker in _VERIFY_MARKERS):
        return "verifying"
    if any(marker in step_hay for marker in _PLANNING_MARKERS):
        if landing_override:
            return "executing"
        return "planning"
    if any(marker in static_hay for marker in _VERIFY_MARKERS):
        return "verifying"
    if not landing_override and any(marker in static_hay for marker in _PLANNING_MARKERS):
        return "planning"
    if tool in _EXEC_TOOLS or any(
        word in stage_hay for word in ("写入", "修改", "生成", "构建", "剪辑", "渲染", "导出", "实现", "编写")
    ):
        return "executing"
    return "executing"


def derive_workflow_stage(task: Any) -> dict[str, Any]:
    """Derive ``(stage, index, label, is_rework, rework_round)`` deterministically."""

    try:
        round_index = max(1, int(getattr(task, "round_index", 1) or 1))
    except (TypeError, ValueError):
        round_index = 1
    flagged_rework = bool(getattr(task, "is_rework", False)) or round_index >= 2
    stage_text = f"{getattr(task, 'stage', '') or ''} {getattr(task, 'step_label', '') or ''}".lower()
    text_rework = any(marker in stage_text for marker in _REWORK_MARKERS)
    rework_round = 0
    if text_rework:
        match = _ROUND_RE.search(stage_text)
        parsed = int(match.group(1)) if match else 0
        rework_round = max(2, parsed, round_index if flagged_rework else 2)
    elif flagged_rework:
        rework_round = max(2, round_index)
    is_rework = bool(flagged_rework or text_rework)

    if str(getattr(task, "status", "") or "") in ("completed", "waiting", "TaskStatus.COMPLETED", "TaskStatus.WAITING"):
        return {
            "workflow_stage": "",
            "workflow_stage_index": 0,
            "workflow_stage_label": "",
            "is_rework": is_rework,
            "rework_round": rework_round if is_rework else 0,
        }
    status = getattr(task, "status", None)
    status_value = str(getattr(status, "value", status) or "").lower()
    if status_value in ("completed", "waiting"):
        return {
            "workflow_stage": "",
            "workflow_stage_index": 0,
            "workflow_stage_label": "",
            "is_rework": is_rework,
            "rework_round": rework_round if is_rework else 0,
        }

    inner = _stage_from_step(task)
    if bool(getattr(task, "is_reviewing", False)):
        stage = "reviewing"
        index = WORKFLOW_STAGE_INDEX["reviewing"]
    elif is_rework:
        stage = "reworking"
        index = WORKFLOW_STAGE_INDEX.get(inner, 1)
    else:
        stage = inner
        index = WORKFLOW_STAGE_INDEX.get(inner, 1)
    return {
        "workflow_stage": stage,
        "workflow_stage_index": index,
        "workflow_stage_label": workflow_stage_label(stage, rework_round),
        "is_rework": is_rework,
        "rework_round": rework_round if is_rework else 0,
    }


class WorkflowStageTracker:
    """Bounded in-memory stage timer with light debounce and EMA hand-off.

    Protected by the Collector's existing RLock on the production path and by
    its own lock for direct unit use.  Never grows beyond ``max_entries``.
    """

    def __init__(
        self,
        *,
        max_entries: int = STAGE_MAX_TRACKED_TASKS,
        stale_seconds: float = STAGE_TRACKER_STALE_SECONDS,
        debounce_polls: int = STAGE_DEBOUNCE_POLLS,
        debounce_seconds: float = STAGE_DEBOUNCE_SECONDS,
    ) -> None:
        import threading
        from collections import OrderedDict

        self._lock = threading.RLock()
        self._entries: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self.max_entries = max(1, int(max_entries))
        self.stale_seconds = max(1.0, float(stale_seconds))
        self.debounce_polls = max(1, int(debounce_polls))
        self.debounce_seconds = max(0.0, float(debounce_seconds))

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def reset(self) -> None:
        with self._lock:
            self._entries.clear()

    @staticmethod
    def _hold_result(entry: dict[str, Any], raw: dict[str, Any], now: float) -> dict[str, Any]:
        """Return the currently held stage without switching or EMA hand-off."""

        result = dict(raw)
        held_stage = str(entry["stage"])
        result["workflow_stage"] = held_stage
        result["workflow_stage_index"] = int(entry["index"])
        result["workflow_stage_label"] = workflow_stage_label(
            held_stage, entry.get("rework_round", 0)
        )
        if held_stage == "reworking":
            result["is_rework"] = True
            result["rework_round"] = entry.get("rework_round", 2)
        result["workflow_stage_elapsed_sec"] = max(0.0, now - float(entry["started_at"]))
        return result

    def _prune_locked(self, now: float) -> None:
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)
        stale = [
            key
            for key, entry in self._entries.items()
            if now - float(entry.get("last_seen") or 0.0) > self.stale_seconds
        ]
        for key in stale:
            self._entries.pop(key, None)

    def update(
        self,
        task: Any,
        now: float,
        *,
        category: str = "general",
        on_stage_complete: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            task_id = str(getattr(task, "id", "") or "")
            raw = derive_workflow_stage(task)
            if not raw["workflow_stage"]:
                self._entries.pop(task_id, None)
                raw["workflow_stage_elapsed_sec"] = 0.0
                return raw
            status = getattr(task, "status", None)
            status_value = str(getattr(status, "value", status) or "").lower()
            if status_value in ("completed", "waiting"):
                self._entries.pop(task_id, None)
                raw["workflow_stage_elapsed_sec"] = 0.0
                return raw
            now = float(now)
            stage = str(raw["workflow_stage"])
            index = int(raw["workflow_stage_index"])
            round_no = int(raw["rework_round"]) if stage == "reworking" else 0
            identity = (stage, index, round_no)
            try:
                task_round = max(1, int(getattr(task, "round_index", 1) or 1))
            except (TypeError, ValueError):
                task_round = 1
            entry = self._entries.get(task_id)
            if entry is None:
                entry = {
                    "stage": stage,
                    "index": index,
                    "rework_round": round_no,
                    "round_index": task_round,
                    "started_at": now,
                    "last_seen": now,
                    "pending": None,
                    "category": category,
                    "locked_executing": bool(
                        stage in ("executing", "verifying", "reviewing")
                        and is_substantive_execution_step(task)
                    ),
                }
                self._entries[task_id] = entry
                self._entries.move_to_end(task_id)
                self._prune_locked(now)
                result = dict(raw)
                result["workflow_stage_elapsed_sec"] = 0.0
                return result

            entry["last_seen"] = now
            self._entries.move_to_end(task_id)
            # A new independent round (round_index advances) resets the lock so
            # pure planning is allowed again for the new round.
            if task_round > int(entry.get("round_index", 1) or 1):
                entry["round_index"] = task_round
                entry["locked_executing"] = False
                entry["pending"] = None
            current_identity = (
                entry["stage"],
                entry["index"],
                entry.get("rework_round", 0) if entry["stage"] == "reworking" else 0,
            )
            if identity == current_identity:
                entry["pending"] = None
                if entry["stage"] in ("executing", "verifying", "reviewing") and is_substantive_execution_step(task):
                    entry["locked_executing"] = True
                result = dict(raw)
                result["workflow_stage_elapsed_sec"] = max(0.0, now - float(entry["started_at"]))
                return result

            # Once substantive write/edit/build/shell work was observed, read /
            # search probes must never regress the stage back to planning.
            if (
                stage == "planning"
                and entry.get("locked_executing")
                and str(entry["stage"]) in ("executing", "verifying", "reviewing")
            ):
                return self._hold_result(entry, raw, now)

            should_debounce = (
                (entry["stage"] == "executing" and index == 0)
                or (entry["stage"] == "reworking" and entry["index"] == 1 and index == 0)
            )
            accepted = True
            if should_debounce:
                pending = entry.get("pending")
                if isinstance(pending, dict) and pending.get("identity") == identity:
                    pending["count"] = int(pending.get("count") or 0) + 1
                else:
                    pending = {"identity": identity, "count": 1, "since": now}
                    entry["pending"] = pending
                waited = now - float(pending["since"])
                if int(pending["count"]) < self.debounce_polls and waited < self.debounce_seconds:
                    accepted = False
            if not accepted:
                return self._hold_result(entry, raw, now)

            duration = max(0.0, now - float(entry["started_at"]))
            old_stage = str(entry["stage"])
            old_category = str(entry.get("category") or category)
            if callable(on_stage_complete) and duration >= STAGE_MIN_VALID_DURATION:
                try:
                    on_stage_complete(old_category, old_stage, duration)
                except Exception:
                    pass
            entry["stage"] = stage
            entry["index"] = index
            entry["rework_round"] = round_no
            entry["started_at"] = now
            entry["pending"] = None
            entry["category"] = category
            if stage in ("executing", "verifying", "reviewing") and is_substantive_execution_step(task):
                entry["locked_executing"] = True
            self._prune_locked(now)
            result = dict(raw)
            result["workflow_stage_elapsed_sec"] = 0.0
            return result


# ---------------------------------------------------------------------------
# v1.5 pace-driven ETA metadata, checklists, size tiers & live heartbeat
# ---------------------------------------------------------------------------

SIZE_TIER_MULTIPLIERS: dict[str, float] = {"S": 0.55, "M": 1.0, "L": 1.85}
SIZE_TIERS: tuple[str, ...] = ("S", "M", "L")
WORKLOAD_TOOL = "deterministic_tool"
WORKLOAD_AI = "ai_reasoning"
WORKLOAD_TYPES: tuple[str, ...] = (WORKLOAD_TOOL, WORKLOAD_AI)
ETA_SOURCES: tuple[str, ...] = ("pace", "checklist", "size_tier", "ema", "prior")
HEARTBEAT_KINDS: tuple[str, ...] = ("tool", "output", "thinking", "quiet")
STEP_PROGRESS_MIN_TOTAL = 2
STEP_PROGRESS_MAX_TOTAL = 500
MAX_CHECKLIST_ITEMS = 50

_DETERMINISTIC_CN = (
    "渲染",
    "导出",
    "转码",
    "编译",
    "打包",
    "批量抓取",
    "抓取",
    "下载",
    "压缩",
)
_DETERMINISTIC_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(ffmpeg|ffprobe|render|pytest|unittest|vitest|jest|build|"
    r"pyinstaller|scrape|crawl|compress|zip|copy|sync)(?![a-z0-9])",
    re.IGNORECASE,
)
_AI_REASONING_CN = (
    "模型思考",
    "思考",
    "分析",
    "策划",
    "编排",
    "代码生成",
    "审核",
    "返工",
    "规划",
    "方案",
    "设计",
    "推理",
    "汇总",
    "梳理",
)
_AI_REASONING_ASCII_RE = re.compile(
    r"(?<![a-z0-9])(planning|reviewing|review|rework|reworking|thinking|reasoning)(?![a-z0-9])",
    re.IGNORECASE,
)
_SIZE_TIER_RE = re.compile(
    r"(?:体量档位|体量|(?<![a-z])size[_\s-]?tier|(?<![a-z])tier)\s*[:：=]\s*[`*\"']*\s*([SML])(?![A-Za-z])",
    re.IGNORECASE,
)
_MD_CHECK_RE = re.compile(r"^\s{0,3}[-*+]\s+\[([ xX])\]\s+(.+?)\s*$")
_UNIT_CHARS = "步项组条个"


def normalize_progress_pair(done: Any, total: Any) -> tuple[int | None, int | None]:
    """Validate ``(step_done, step_total)`` with strict finite bounds."""

    if isinstance(done, bool) or isinstance(total, bool):
        return None, None
    try:
        done_i = int(done)
        total_i = int(total)
    except (TypeError, ValueError):
        return None, None
    if done is None or total is None:
        return None, None
    if isinstance(done, float) and not float(done).is_integer():
        return None, None
    if isinstance(total, float) and not float(total).is_integer():
        return None, None
    if total_i < STEP_PROGRESS_MIN_TOTAL or total_i > STEP_PROGRESS_MAX_TOTAL:
        return None, None
    if done_i < 0 or done_i > total_i:
        return None, None
    return done_i, total_i


def normalize_workload_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw in ("tool", "deterministic", "deterministic_tool", "command", "shell"):
        return WORKLOAD_TOOL
    if raw in ("ai", "reasoning", "ai_reasoning", "model", "thinking"):
        return WORKLOAD_AI
    return ""


def normalize_checklist_items(raw: Any) -> list[dict[str, object]]:
    """Normalize string arrays or ``{title, done}`` lists (bounded)."""

    if not isinstance(raw, (list, tuple)):
        return []
    items: list[dict[str, object]] = []
    for entry in raw:
        if len(items) >= MAX_CHECKLIST_ITEMS:
            break
        if isinstance(entry, str):
            text = _clean_text(entry)
            done = False
            if text[:3].lower() in ("[x]",) or text.startswith(("☑", "✓")):
                done = True
                text = _clean_text(text[3:] if text[:3].lower() == "[x]" else text[1:])
            if not text:
                continue
            items.append({"title": _clamp_text(text, 80), "done": done})
        elif isinstance(entry, dict):
            title_raw = (
                entry.get("title")
                or entry.get("text")
                or entry.get("name")
                or entry.get("label")
                or entry.get("content")
                or ""
            )
            title = _clean_text(title_raw)
            if not title:
                continue
            done_raw = entry.get("done", entry.get("completed", entry.get("checked", False)))
            if isinstance(done_raw, str):
                done = done_raw.strip().lower() in ("1", "true", "yes", "done", "completed", "x")
            else:
                done = bool(done_raw)
            items.append({"title": _clamp_text(title, 80), "done": done})
    return items


def checklist_counts(checklist: Any) -> tuple[int, int]:
    items = normalize_checklist_items(checklist)
    if len(items) < STEP_PROGRESS_MIN_TOTAL:
        return 0, 0
    done = sum(1 for item in items if item.get("done"))
    return done, len(items)


def normalize_v15_fields(task: Any) -> None:
    """Clamp/normalize v1.5 model fields in place (called by TaskItem)."""

    done, total = normalize_progress_pair(
        getattr(task, "step_done", None), getattr(task, "step_total", None)
    )
    task.step_done = done
    task.step_total = total
    task.step_unit = _clamp_text(getattr(task, "step_unit", "") or "", 4)
    task.step_checklist = normalize_checklist_items(getattr(task, "step_checklist", None))
    tier = str(getattr(task, "size_tier", "") or "").strip().upper()
    task.size_tier = tier if tier in SIZE_TIERS else ""
    task.eta_workload_type = normalize_workload_type(getattr(task, "eta_workload_type", ""))
    for attr in ("stage_eta_min_sec", "stage_eta_max_sec"):
        value = getattr(task, attr, None)
        if value is None:
            setattr(task, attr, None)
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
        setattr(task, attr, max(0.0, number) if number is not None and math.isfinite(number) else None)
    low = getattr(task, "stage_eta_min_sec", None)
    high = getattr(task, "stage_eta_max_sec", None)
    if low is not None and high is not None and low > high:
        task.stage_eta_min_sec, task.stage_eta_max_sec = high, low
    source = str(getattr(task, "stage_eta_source", "") or "").strip().lower()
    task.stage_eta_source = source if source in ETA_SOURCES else ""
    hb_at = getattr(task, "last_heartbeat_at", None)
    if hb_at is not None:
        try:
            hb_value = float(hb_at)
        except (TypeError, ValueError):
            hb_value = 0.0
        task.last_heartbeat_at = hb_value if math.isfinite(hb_value) and hb_value > 0 else None
    else:
        task.last_heartbeat_at = None
    hb_age = getattr(task, "heartbeat_age_sec", None)
    if hb_age is not None:
        try:
            age_value = float(hb_age)
        except (TypeError, ValueError):
            age_value = -1.0
        task.heartbeat_age_sec = (
            max(0.0, age_value) if math.isfinite(age_value) and age_value >= 0 else None
        )
    else:
        task.heartbeat_age_sec = None
    kind = str(getattr(task, "heartbeat_kind", "") or "").strip().lower()
    task.heartbeat_kind = kind if kind in HEARTBEAT_KINDS else ""
    task.heartbeat_text = _clamp_text(getattr(task, "heartbeat_text", "") or "", 32)
    task.workspace_dir = _clamp_text(getattr(task, "workspace_dir", "") or "", 260)


def parse_step_progress(text: Any) -> tuple[int, int, str] | None:
    """Extract explicit sub-item progress from step/stage/detail text.

    Strictly filters dates, aspect ratios / resolutions and out-of-range values.
    Returns ``(done, total, unit)`` or ``None``.
    """

    raw = _clean_text(text)
    if not raw or "/" not in raw:
        return None
    banned_spans: list[tuple[int, int]] = []
    for m in re.finditer(r"\d{4}\s*[/\-.]\s*\d{1,2}\s*[/\-.]\s*\d{1,2}", raw):
        banned_spans.append(m.span())
    for m in re.finditer(r"\b\d{1,2}\s*[:：]\s*\d{2}\b", raw):
        banned_spans.append(m.span())

    def _blocked(start: int, end: int) -> bool:
        for b_start, b_end in banned_spans:
            if start < b_end and end > b_start:
                return True
        before = raw[max(0, start - 8) : start].lower()
        after = raw[end : min(len(raw), end + 6)]
        if "%" in after[:2] or "%" in before[-2:]:
            return True
        if any(word in before for word in ("日期", "deadline", "截止", "date", "@")):
            return True
        if any(word in raw.lower() for word in ("分辨率", "resolution", "比例", "aspect")):
            return True
        # Resolution / ratio notation like 1920x1080 or 16:9.
        if after[:2].lower() in ("x1", "x2", "x3", "x4", "x7", "x9", "×1", "×2", "×7", "×9"):
            return True
        return False

    patterns: list[tuple[re.Pattern[str], int, int, int | None]] = [
        (re.compile(r"第\s*(\d{1,3})\s*/\s*(\d{1,3})"), 1, 2, None),
        (re.compile(r"(?<![a-z0-9])step\s*(\d{1,3})\s*/\s*(\d{1,3})", re.IGNORECASE), 1, 2, None),
        (
            re.compile(r"(?:已完成|完成|已做|进行到|进度)\s*[:：]?\s*(\d{1,3})\s*/\s*(\d{1,3})"),
            1,
            2,
            None,
        ),
        (re.compile(r"[\[\(【]\s*(\d{1,3})\s*/\s*(\d{1,3})\s*[\]\)】]"), 1, 2, None),
        (re.compile(r"(?<![\d./])(\d{1,3})\s*/\s*(\d{1,3})(?![\d./])"), 1, 2, None),
    ]
    known_ratios = {
        (16, 9),
        (9, 16),
        (21, 9),
        (9, 21),
        (32, 9),
        (9, 32),
        (16, 10),
        (10, 16),
        (18, 9),
    }
    for pattern, g_done, g_total, _unit_group in patterns:
        for match in pattern.finditer(raw):
            start, end = match.span()
            if _blocked(start, end):
                continue
            try:
                done = int(match.group(g_done))
                total = int(match.group(g_total))
            except (ValueError, IndexError):
                continue
            lo_dim, hi_dim = (done, total) if done <= total else (total, done)
            if lo_dim >= 200 and hi_dim >= 320 and hi_dim > lo_dim * 1.15:
                continue  # resolution-like (e.g. 1920x1080 / 3840x2160)
            if (done, total) in known_ratios:
                continue
            # Look for an explicit unit char right after the token.
            unit = ""
            tail = raw[end : end + 4]
            unit_match = re.match(r"\s*(" + "[" + _UNIT_CHARS + "]" + r")", tail)
            if unit_match:
                unit = unit_match.group(1)
            if unit_match and unit == "个":
                unit = "项"
            is_bracket_or_worded = pattern is not patterns[-1][0]
            # Bare M/D with day-like second component and no progress context:
            # strongly date-shaped (e.g. 12/29) -> reject unless unit/bracket.
            if (
                not is_bracket_or_worded
                and not unit
                and 1 <= done <= 12
                and 13 <= total <= 31
            ):
                continue
            # A bare 3-component date node like 2026/12 would already be
            # rejected by the lookbehind/lookahead boundary around '/'.
            if done < 0 or done > total:
                continue
            if total < STEP_PROGRESS_MIN_TOTAL or total > STEP_PROGRESS_MAX_TOTAL:
                continue
            if done > total:
                continue
            return done, total, unit
    return None


def parse_blackboard_text(text: Any) -> dict[str, Any]:
    """Lightweight read of task blackboard: size tier + markdown checklist."""

    result: dict[str, Any] = {"size_tier": "", "checklist": []}
    if not isinstance(text, str) or not text:
        return result
    lines = text.splitlines()[:120]
    tier = ""
    checklist: list[dict[str, object]] = []
    in_fence = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not tier:
            match = _SIZE_TIER_RE.search(line)
            if match:
                candidate = match.group(1).upper()
                if candidate in SIZE_TIERS:
                    tier = candidate
        check = _MD_CHECK_RE.match(line)
        if check and len(checklist) < MAX_CHECKLIST_ITEMS:
            done = check.group(1).lower() == "x"
            title = _clamp_text(check.group(2), 80)
            if title:
                checklist.append({"title": title, "done": done})
    if len(checklist) < STEP_PROGRESS_MIN_TOTAL:
        checklist = []
    result["size_tier"] = tier
    result["checklist"] = checklist
    return result


def parse_progress_payload_fields(data: Any) -> dict[str, Any]:
    """Extract v1.5 optional progress.json fields safely."""

    out: dict[str, Any] = {}
    if not isinstance(data, dict):
        return out
    done, total = normalize_progress_pair(data.get("step_done"), data.get("step_total"))
    unit = _clean_text(data.get("step_unit") or "")[:4]
    checklist_raw = data.get("checklist")
    if checklist_raw is None:
        checklist_raw = data.get("steps")
    checklist = normalize_checklist_items(checklist_raw)
    if (done is None or total is None) and checklist:
        c_done, c_total = checklist_counts(checklist)
        if c_total >= STEP_PROGRESS_MIN_TOTAL:
            done, total = c_done, c_total
            if not unit:
                unit = "步"
    if done is not None and total is not None:
        out["step_done"] = done
        out["step_total"] = total
        out["step_unit"] = unit
    elif unit:
        out["step_unit"] = unit
    if checklist:
        out["step_checklist"] = checklist
    tier_raw = str(data.get("size_tier") or data.get("tier") or "").strip().upper()
    if tier_raw in SIZE_TIERS:
        out["size_tier"] = tier_raw
    workload = normalize_workload_type(data.get("workload_type"))
    if workload:
        out["eta_workload_type"] = workload
    heartbeat_raw = data.get("heartbeat_at")
    heartbeat_at = _parse_timestamp(heartbeat_raw)
    if heartbeat_at > 0:
        out["heartbeat_at"] = heartbeat_at
    workspace = _clean_text(
        data.get("workspace") or data.get("workspace_dir") or data.get("cwd") or ""
    )
    if workspace:
        out["workspace_dir"] = workspace[:260]
    return out


def classify_workload_type(task: Any, *, explicit: Any = None) -> str:
    """Classify workload: deterministic tool commands vs non-deterministic AI."""

    if explicit is None:
        explicit = getattr(task, "_explicit_workload_type", None)
        if explicit is None:
            explicit = getattr(task, "eta_workload_type", "")
    normalized = normalize_workload_type(explicit)
    if normalized:
        return normalized
    label = str(getattr(task, "step_label", "") or "")
    detail = str(getattr(task, "step_detail", "") or "")
    stage = str(getattr(task, "stage", "") or "")
    tool = str(getattr(task, "step_tool", "") or "")
    hay = f"{label} {detail} {stage} {tool}".lower()
    if any(word in hay for word in _DETERMINISTIC_CN) or _DETERMINISTIC_ASCII_RE.search(hay):
        return WORKLOAD_TOOL
    kind = str(getattr(task, "step_kind", "") or "").lower()
    state = str(getattr(task, "step_state", "") or "").lower()
    workflow_stage = str(getattr(task, "workflow_stage", "") or "").lower()
    if (
        kind == "model"
        or state == "awaiting_model"
        or getattr(task, "is_reviewing", False)
        or getattr(task, "is_rework", False)
        or workflow_stage in ("planning", "reviewing", "reworking")
    ):
        return WORKLOAD_AI
    if any(word in hay for word in _AI_REASONING_CN) or _AI_REASONING_ASCII_RE.search(hay):
        return WORKLOAD_AI
    return ""


def format_heartbeat_text(kind: Any, age_sec: Any) -> str:
    """Human-readable Chinese live heartbeat text for a given age."""

    try:
        age = float(age_sec)
    except (TypeError, ValueError):
        age = 0.0
    if not math.isfinite(age) or age < 0:
        age = 0.0
    if age >= 600.0:
        return "10m+ 无新输出"
    kind_s = str(kind or "").strip().lower()
    if kind_s not in HEARTBEAT_KINDS:
        kind_s = "quiet"
    if age < 1.0:
        return "刚刚活跃"
    if kind_s == "quiet":
        if age <= 2.0:
            return "刚刚活跃"
        if age < 120.0:
            return f"{int(age)}s 前活跃"
        return f"{int(age // 60)}m 前活跃"
    if age < 120.0:
        seconds = int(age)
        if kind_s == "tool":
            return f"{seconds}s 前工具活跃"
        if kind_s == "thinking":
            return f"{seconds}s 前思考中"
        return f"{seconds}s 前有输出"
    minutes = max(1, int(age // 60))
    if kind_s == "tool":
        return f"{minutes}m 前活跃"
    if kind_s == "thinking":
        return f"{minutes}m 前思考中"
    return f"{minutes}m 前有输出"


def heartbeat_color_level(age_sec: Any) -> str:
    """Color bucket: fresh(<15s) / soft(<60s) / amber(<180s) / alert."""

    try:
        age = float(age_sec)
    except (TypeError, ValueError):
        age = 0.0
    if not math.isfinite(age) or age < 0:
        age = 0.0
    if age < 15.0:
        return "fresh"
    if age < 60.0:
        return "soft"
    if age <= 180.0:
        return "amber"
    return "alert"


__all__ = [
    "StepInfo",
    "TOOL_LABEL_MAP",
    "TOOL_GROUPS",
    "LONG_COMMAND_WHITELIST",
    "basename",
    "truncate_command",
    "extract_host",
    "extract_input_fields",
    "is_known_tool",
    "parse_step_from_journal_row",
    "is_long_running_command",
    "classify_stuck_level",
    "normalize_step_fields",
    "effective_step_label",
    "stuck_notice",
    "WORKFLOW_STAGES",
    "WORKFLOW_STAGE_LABELS",
    "WORKFLOW_STAGE_INDEX",
    "STAGE_NODES",
    "STAGE_SHORT_LABELS",
    "STAGE_MIN_VALID_DURATION",
    "workflow_stage_label",
    "normalize_workflow_fields",
    "derive_workflow_stage",
    "is_substantive_execution_step",
    "WorkflowStageTracker",
    "SIZE_TIER_MULTIPLIERS",
    "SIZE_TIERS",
    "WORKLOAD_TOOL",
    "WORKLOAD_AI",
    "WORKLOAD_TYPES",
    "ETA_SOURCES",
    "HEARTBEAT_KINDS",
    "STEP_PROGRESS_MIN_TOTAL",
    "STEP_PROGRESS_MAX_TOTAL",
    "normalize_progress_pair",
    "normalize_workload_type",
    "normalize_checklist_items",
    "checklist_counts",
    "normalize_v15_fields",
    "parse_step_progress",
    "parse_blackboard_text",
    "parse_progress_payload_fields",
    "classify_workload_type",
    "format_heartbeat_text",
    "heartbeat_color_level",
]
