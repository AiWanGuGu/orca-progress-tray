"""Shadow-task folding, worker filtering, title matching and state overlay logic.

Pure in-memory transformations used by the collector facade to merge, filter
and normalize Bot items, Worker dispatches, live sessions and progress JSON
entries into visible tasks.  No SQLite or Qt imports here.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .db_queries import (
    ACTIVE_DC_STATUSES,
    CLOSED_ITEM_STATUSES,
    ProgressEntry,
    _Item,
    _Worker,
    clean_task_title,
    is_generic_worker_title,
    worker_repo_label,
)
from .models import TaskItem, TaskStatus

# --- Waiting-parent delegation shadow folding (conservative, generic) -----
# Only a `waiting` item whose note clearly delegates to another Bot that has
# live work may be folded as a duplicate parent shadow.
MESSAGE_ID_RE = re.compile(r"\bmsg_[0-9a-f]{8,}\b", re.IGNORECASE)
DELEGATION_WAIT_RE = re.compile(
    r"(交办|交给|转交|移交|委派|委托|派给|派发|已派|已发|发信|发消息|"
    r"等[待着]?|回信|回复|回报|唤[醒起]|回传|接手|跟进)",
    re.IGNORECASE,
)
STRONG_HANDOFF_RE = re.compile(
    r"(交办|交给|转交|移交|委派|委托|派给|已派|已发|派发)",
    re.IGNORECASE,
)
EXTERNAL_WAIT_RE = re.compile(
    r"(automation\s*:|pr\s*:|pull\s+request|github\.com|/pull/|\bworkflow\b|"
    r"merge_ready|webhook|"
    r"(?<![A-Za-z])PR(?![A-Za-z])|(?<![A-Za-z])CI(?![A-Za-z])|"
    r"定时提醒|定时任务|自动化|外部依赖|等待外部|等待人工|等待主人)",
    re.IGNORECASE,
)
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
TITLE_STOPWORDS = frozenset(
    {
        "任务", "方案", "工具", "支持", "实现", "完成", "处理", "继续", "等待", "项目",
        "系统", "测试", "自动", "开发", "优化", "问题", "工作", "内容", "功能", "修改",
        "更新", "相关", "进行", "需要", "可以", "通过", "一个", "全部", "当前", "记录",
        "说明", "文件", "设计", "规划", "执行", "验收", "检查", "我们", "你们", "以及",
        "并且", "然后", "现在", "已经", "正在", "如何", "什么", "怎么", "这个", "那个",
        "具体", "主要", "同时", "全部", "项目",
        "the", "and", "for", "with", "from", "into", "task", "item", "todo", "fix",
    }
)


def extract_message_ids(text: Any) -> set[str]:
    """Return lower-cased ``msg_<hex8+>`` ids found in an item note/comment."""

    if not text:
        return set()
    return {match.group(0).lower() for match in MESSAGE_ID_RE.finditer(str(text))}


def title_keywords(title: Any) -> set[str]:
    """Distinctive CJK bigrams + ASCII words for conservative title matching."""

    text = str(title or "").lower()
    tokens: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        if len(run) < 2:
            continue
        for index in range(len(run) - 1):
            bigram = run[index : index + 2]
            if bigram not in TITLE_STOPWORDS:
                tokens.add(bigram)
    for token in _ASCII_TOKEN_RE.findall(text):
        if token not in TITLE_STOPWORDS:
            tokens.add(token)
    return tokens


def titles_related(left: Any, right: Any) -> bool:
    """True when two titles share enough distinctive keywords (never generic)."""

    left_tokens = title_keywords(left)
    right_tokens = title_keywords(right)
    if not left_tokens or not right_tokens:
        return False
    shared = left_tokens & right_tokens
    if len(shared) >= 2:
        return True
    if not shared:
        return False
    # One long distinctive ASCII word (e.g. "invoice") is meaningful on its own.
    if any(token.isascii() and token.isalpha() and len(token) >= 5 for token in shared):
        return True
    # Very short titles (1–2 tokens) only need their whole keyword set covered.
    return min(len(left_tokens), len(right_tokens)) <= 2


def filter_ghost_workers(
    workers: list[_Worker],
    *,
    worker_done_dispatch_ids: set[str],
    worker_done_session_ids: set[str],
    item_meta: dict[str, dict[str, Any]],
    active_ids: set[str],
) -> tuple[list[_Worker], set[str]]:
    """Drop residual workers that already completed, settled or got superseded."""

    kept: list[_Worker] = []
    ghost_sessions: set[str] = set()
    for worker in workers:
        ghost = False
        if worker.dispatch_id in worker_done_dispatch_ids:
            ghost = True
        elif worker.assignee_session_id and worker.assignee_session_id in worker_done_session_ids:
            ghost = True
        # Reopened follow-ups (`orca orchestration send --to dispatch:...`)
        # deliberately reuse a worker with an already-closed origin item.
        reopened_follow_up = bool(
            getattr(worker, "follow_up_of_dispatch_id", "")
        ) and worker.dc_status in ACTIVE_DC_STATUSES
        if not ghost and worker.origin_item_uid and not reopened_follow_up:
            meta = item_meta.get(worker.origin_item_uid)
            if meta is not None:
                if meta.get("status") in CLOSED_ITEM_STATUSES:
                    ghost = True
                else:
                    linked_active = [
                        ref for ref in meta.get("dispatch_ids", []) if ref in active_ids
                    ]
                    # Only the newest active dispatch linked to an item is real;
                    # older residual dispatches (or unlinked ones) are ghosts.
                    if linked_active and linked_active[0] != worker.dispatch_id:
                        ghost = True
        if ghost:
            if worker.assignee_session_id:
                ghost_sessions.add(worker.assignee_session_id)
        else:
            kept.append(worker)
    return kept, ghost_sessions


def worker_display_title(
    worker: _Worker,
    origin_meta: dict[str, tuple[str, str, Optional[int]]],
    dispatch_subjects: dict[str, str],
) -> str:
    """Keep real titles; replace generic ``New messages`` with recognisable context."""

    title = clean_task_title(worker.title)
    if not is_generic_worker_title(title):
        return title
    if worker.origin_item_uid:
        meta = origin_meta.get(worker.origin_item_uid)
        if meta is not None:
            origin_title = clean_task_title(meta[1])
            if origin_title and not is_generic_worker_title(origin_title):
                return origin_title
    subject = clean_task_title(dispatch_subjects.get(worker.dispatch_id, ""))
    if subject and not is_generic_worker_title(subject):
        return subject
    repo_label = worker_repo_label(worker.worktree_id)
    if repo_label:
        return repo_label
    return title or f"Worker {worker.dispatch_id}"


def infer_worker_bot(
    worker: _Worker,
    open_by_uid: dict[str, _Item],
    origin_meta: dict[str, tuple[str, str, Optional[int]]],
    chat_owner_map: dict[str, str],
    bot_names: dict[str, str],
) -> str:
    if worker.origin_item_uid:
        if worker.origin_item_uid in open_by_uid:
            return open_by_uid[worker.origin_item_uid].owner_bot
        meta = origin_meta.get(worker.origin_item_uid)
        if meta and meta[0]:
            return bot_names.get(meta[0], "Worker")
    if worker.creator_session_id and worker.creator_session_id in chat_owner_map:
        owner_id = chat_owner_map[worker.creator_session_id]
        if owner_id:
            return bot_names.get(owner_id, "Worker")
    return "Worker"


def fold_waiting_delegation_shadows(
    tasks: list[TaskItem],
    *,
    items: list[_Item],
    workers: list[_Worker],
    bot_names: dict[str, str],
    message_recipients: dict[str, str],
    chat_owner_map: dict[str, str],
) -> tuple[list[TaskItem], list[TaskItem]]:
    """Fold only clear parent ``waiting`` shadows backed by a live delegate Bot.

    Conservative by design: non-waiting tasks, external/timer/automation
    waits, and waiting items whose target Bot has no live task stay visible.
    """

    items_by_uid = {item.uid: item for item in items}
    active_bot_tasks: dict[str, list[str]] = {}
    advancing_bot_ids: set[str] = set()
    for item in items:
        status = (item.status or "").strip().lower()
        if status in ("working", "in_progress"):
            active_bot_tasks.setdefault(item.owner_bot_id, []).append(item.title)
            advancing_bot_ids.add(item.owner_bot_id)
        elif status == "needs_you":
            active_bot_tasks.setdefault(item.owner_bot_id, []).append(item.title)
    for worker in workers:
        owner = ""
        origin_open = items_by_uid.get(worker.origin_item_uid or "")
        if origin_open is not None:
            owner = origin_open.owner_bot_id
        if not owner:
            for sid in (worker.assignee_session_id, worker.creator_session_id):
                if sid and chat_owner_map.get(sid):
                    owner = chat_owner_map[sid]
                    break
        if not owner:
            continue
        title = worker.title or (origin_open.title if origin_open is not None else "")
        active_bot_tasks.setdefault(owner, []).append(title)
        advancing_bot_ids.add(owner)

    if not active_bot_tasks:
        return list(tasks), []

    bot_ids_by_name: dict[str, list[str]] = {}
    for bot_id, name in bot_names.items():
        key = str(name or "").strip().casefold()
        if key and bot_id:
            bot_ids_by_name.setdefault(key, []).append(str(bot_id))
    handle_patterns = {
        key: re.compile(
            r"bot\s*[:：]\s*"
            + re.escape(key)
            + r"(?=$|[\s,，。;；、:：()（）\[\]【】《》\"'“”‘’.!！?？])",
            re.IGNORECASE,
        )
        for key in bot_ids_by_name
    }

    def note_mentions(note_blob: str) -> list[tuple[str, bool]]:
        mentions: list[tuple[str, bool]] = []
        seen: set[tuple[str, bool]] = set()
        low = note_blob.casefold()
        has_delegation_semantic = bool(DELEGATION_WAIT_RE.search(note_blob))
        for key, ids in bot_ids_by_name.items():
            explicit = bool(handle_patterns[key].search(note_blob))
            plain = has_delegation_semantic and (key in low)
            if not explicit and not plain:
                continue
            for bot_id in ids:
                marker = (bot_id, explicit)
                if marker not in seen:
                    seen.add(marker)
                    mentions.append(marker)
        return mentions

    visible: list[TaskItem] = []
    folded: list[TaskItem] = []
    for task in tasks:
        if task.status != TaskStatus.WAITING or task.worker_active:
            visible.append(task)
            continue
        item = items_by_uid.get(task.item_uid or "")
        if item is None or (item.status or "").strip().lower() != "waiting":
            visible.append(task)
            continue
        note_blob = "\n".join(
            part for part in (item.wait_note, item.latest_note, item.recent_comment) if part
        )
        # Safety: never fold timers/automations/PR-CI/external-dependency waits.
        if any(kind and kind != "dispatch" for kind in item.link_kinds):
            visible.append(task)
            continue
        if EXTERNAL_WAIT_RE.search(note_blob) or EXTERNAL_WAIT_RE.search(item.title):
            visible.append(task)
            continue

        owner_id = item.owner_bot_id
        is_shadow = False

        # Evidence A: an explicit message id resolves to a live recipient Bot.
        for message_id in sorted(extract_message_ids(note_blob)):
            target = message_recipients.get(message_id)
            if not target or target == owner_id:
                continue
            if target in active_bot_tasks:
                is_shadow = True
                break

        # Evidence B: bot mention + active target + related titles (or an
        # explicit strong handoff to a Bot whose active task is advancing).
        if not is_shadow:
            for target, explicit in note_mentions(note_blob):
                if target == owner_id or target not in active_bot_tasks:
                    continue
                target_titles = active_bot_tasks.get(target, [])
                if any(
                    titles_related(item.title, title)
                    for title in target_titles
                    if title
                ):
                    is_shadow = True
                    break
                if (
                    explicit
                    and target in advancing_bot_ids
                    and STRONG_HANDOFF_RE.search(note_blob)
                ):
                    is_shadow = True
                    break

        if is_shadow:
            folded.append(task)
        else:
            visible.append(task)
    return visible, folded


def overlay_progress(task: TaskItem, entry: ProgressEntry) -> None:
    """Apply one precise progress JSON entry onto a task (in-place)."""

    if entry.completed:
        task.percent = 100.0
        task.progress_eta_seconds = 0.0
        task.status = TaskStatus.COMPLETED
        task.stage = entry.stage or "已完成"
        task.is_stalled = False
        task.stalled_seconds = 0.0
    else:
        if entry.percent is not None:
            task.percent = max(0.0, min(100.0, entry.percent))
        if entry.eta_seconds is not None:
            task.progress_eta_seconds = max(0.0, entry.eta_seconds)
        if entry.stage:
            task.stage = entry.stage
    # v1.5 optional metadata from progress JSON (explicit values win).
    if entry.step_total is not None:
        task.step_done = entry.step_done
        task.step_total = entry.step_total
    if entry.step_unit:
        task.step_unit = entry.step_unit
    if entry.step_checklist:
        task.step_checklist = [dict(item) for item in entry.step_checklist]
    if entry.size_tier:
        task.size_tier = entry.size_tier
    if entry.eta_workload_type:
        task.eta_workload_type = entry.eta_workload_type
        try:
            task._explicit_workload_type = entry.eta_workload_type  # type: ignore[attr-defined]
        except Exception:
            pass
    if entry.workspace_dir:
        task.workspace_dir = entry.workspace_dir
    if entry.heartbeat_at and entry.heartbeat_at > task.last_activity_at:
        task.updated_at = max(task.updated_at, entry.heartbeat_at)
        task.last_activity_at = max(task.last_activity_at, entry.heartbeat_at)
    task.updated_at = max(task.updated_at, entry.updated_at)
    task.last_activity_at = max(task.last_activity_at, entry.updated_at)
