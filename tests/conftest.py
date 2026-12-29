from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pytest

# Keep Qt tests headless and independent of the interactive desktop session.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from orca_progress_tray.collector import Collector  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    from orca_progress_tray.floating_window import ui_font

    app = QApplication.instance() or QApplication(["pytest"])
    app.setApplicationName("OrcaProgressTrayTests")
    app.setOrganizationName("OrcaProgressTrayTests")
    app.setFont(ui_font(12))
    return app


def utc_db(timestamp: float | datetime) -> str:
    """Format a timestamp the way Orca stores it in SQLite text columns (UTC)."""

    if isinstance(timestamp, datetime):
        dt = timestamp
    else:
        dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class FakeOrca:
    """Builds a minimal, isolated copy of Orca's read-only data stores."""

    def __init__(self, root: Path, now: float = 1797330900.0) -> None:
        self.root = root
        self.now = float(now)
        self.now_ms = int(now * 1000)
        self.bots_dir = root / "bots"
        self.appdata = root / "appdata"
        self.bot_items_db = self.appdata / "bot-items.sqlite"
        self.orchestration_db = self.appdata / "orchestration.db"
        self.session_db = self.appdata / "agent-session-domain.db"
        self.opencode_config = root / "opencode.json"
        self.codex_config = root / "codex.toml"
        self.progress_dir = root / "progress"
        self.logs_dir = root / "logs"
        for directory in (
            self.bots_dir,
            self.appdata,
            self.progress_dir,
            self.logs_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)
        self._create_schemas()
        self.opencode_config.write_text(
            json.dumps({"model": "opencode-go/deepseek-v4.1-flash"}), encoding="utf-8"
        )
        self.codex_config.write_text('model = "gpt-6.3-astra"\n', encoding="utf-8")

    def add_bot(self, bot_id: str, name: str, dirname: Optional[str] = None) -> None:
        directory = self.bots_dir / (dirname or bot_id)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "bot.json").write_text(
            json.dumps({"id": bot_id, "name": name}, ensure_ascii=False), encoding="utf-8"
        )

    @contextmanager
    def _connect(self, path: Path):
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _create_schemas(self) -> None:
        with self._connect(self.bot_items_db) as conn:
            conn.executescript(
                """
                CREATE TABLE items (
                    uid TEXT PRIMARY KEY,
                    number INTEGER,
                    owner_bot_id TEXT,
                    chat_id TEXT,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    wait_event INTEGER,
                    last_event_id INTEGER,
                    last_activity_at INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    closed_at INTEGER
                );
                CREATE TABLE item_links (
                    item_uid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    PRIMARY KEY (item_uid, kind, ref)
                );
                CREATE TABLE item_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_uid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    actor TEXT,
                    data TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
        with self._connect(self.orchestration_db) as conn:
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY,
                    task_title TEXT,
                    display_name TEXT,
                    created_at TEXT
                );
                CREATE TABLE dispatch_contexts (
                    id TEXT PRIMARY KEY,
                    task_id TEXT,
                    status TEXT,
                    assignee_orca_session_id TEXT,
                    creator_orca_session_id TEXT,
                    creator_handle TEXT,
                    origin_ref TEXT,
                    follow_up_of_dispatch_id TEXT,
                    dispatched_at TEXT,
                    completed_at TEXT,
                    progress_note TEXT,
                    progress_updated_at TEXT
                );
                CREATE TABLE worker_dispatches (
                    dispatch_id TEXT PRIMARY KEY,
                    state TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    start_options TEXT,
                    worktree_id TEXT
                );
                CREATE TABLE messages (
                    id TEXT PRIMARY KEY,
                    run_id TEXT,
                    from_handle TEXT,
                    to_handle TEXT,
                    subject TEXT,
                    body TEXT,
                    type TEXT,
                    payload TEXT,
                    sender_pane_key TEXT,
                    created_at TEXT
                );
                CREATE TABLE message_dispatch_provenance (
                    message_id TEXT PRIMARY KEY,
                    dispatch_id TEXT NOT NULL,
                    task_id TEXT
                );
                """
            )
        with self._connect(self.session_db) as conn:
            conn.executescript(
                """
                CREATE TABLE journal_items (
                    session_id TEXT NOT NULL,
                    epoch TEXT DEFAULT 'e1',
                    sequence INTEGER NOT NULL,
                    sequence_index INTEGER DEFAULT 0,
                    ordinal INTEGER DEFAULT 0,
                    item_id TEXT,
                    revision INTEGER DEFAULT 0,
                    turn_id TEXT DEFAULT '',
                    kind TEXT,
                    message_role TEXT,
                    assistant_prose INTEGER DEFAULT 0,
                    lifecycle_state TEXT DEFAULT '',
                    payload_json TEXT,
                    placement_json TEXT,
                    live_work INTEGER DEFAULT 0,
                    hidden INTEGER DEFAULT 0,
                    root INTEGER DEFAULT 1
                );
                CREATE INDEX journal_items_visible_position
                    ON journal_items (session_id, epoch, sequence, sequence_index, ordinal)
                    WHERE hidden = 0;
                CREATE INDEX journal_items_status_tool
                    ON journal_items (session_id, epoch, sequence, sequence_index, ordinal)
                    WHERE hidden = 0 AND root = 1 AND kind IN ('tool-call', 'diff');
                CREATE INDEX journal_items_unsettled
                    ON journal_items (session_id, epoch, ordinal, item_id)
                    WHERE hidden = 0 AND (lifecycle_state IN ('running', 'pending') OR live_work = 1);
                CREATE TABLE journal_provider_activity (
                    session_id TEXT,
                    epoch TEXT,
                    fence INTEGER,
                    last_activity_at INTEGER
                );
                CREATE TABLE journal_chat_state (
                    session_id TEXT,
                    epoch TEXT DEFAULT 'e1',
                    last_sequence INTEGER DEFAULT 0,
                    last_activity_at INTEGER
                );
                CREATE TABLE agent_session_records (
                    session_id TEXT PRIMARY KEY,
                    record_json TEXT NOT NULL,
                    adopted_native_id TEXT
                );
                """
            )

    def add_item(
        self,
        uid: str,
        number: int,
        owner_bot_id: str,
        title: str,
        status: str,
        *,
        created_ms: Optional[int] = None,
        last_activity_ms: Optional[int] = None,
        updated_ms: Optional[int] = None,
        chat_id: str = "chat-1",
        wait_event: Optional[int] = None,
        last_event_id: Optional[int] = None,
        closed_at_ms: Optional[int] = None,
    ) -> None:
        created_ms = self.now_ms - 30 * 60 * 1000 if created_ms is None else created_ms
        last_activity_ms = self.now_ms - 5 * 1000 if last_activity_ms is None else last_activity_ms
        updated_ms = last_activity_ms if updated_ms is None else updated_ms
        with self._connect(self.bot_items_db) as conn:
            conn.execute(
                "INSERT INTO items (uid, number, owner_bot_id, chat_id, title, status, wait_event, "
                "last_event_id, last_activity_at, created_at, updated_at, closed_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    uid,
                    number,
                    owner_bot_id,
                    chat_id,
                    title,
                    status,
                    wait_event,
                    last_event_id,
                    last_activity_ms,
                    created_ms,
                    updated_ms,
                    closed_at_ms,
                ),
            )

    def add_event(self, uid: str, kind: str, data: dict[str, Any], created_ms: Optional[int] = None) -> int:
        with self._connect(self.bot_items_db) as conn:
            cur = conn.execute(
                "INSERT INTO item_events (item_uid, kind, actor, data, created_at) VALUES (?,?,?,?,?)",
                (uid, kind, "{}", json.dumps(data, ensure_ascii=False), created_ms or self.now_ms),
            )
            return int(cur.lastrowid)

    def link_dispatch(self, uid: str, dispatch_id: str) -> None:
        with self._connect(self.bot_items_db) as conn:
            conn.execute(
                "INSERT INTO item_links (item_uid, kind, ref) VALUES (?, 'dispatch', ?)", (uid, dispatch_id)
            )

    def add_worker(
        self,
        dispatch_id: str,
        *,
        wd_state: str = "ready",
        dc_status: str = "dispatched",
        task_title: Optional[str] = "任务书：独立 Worker 任务",
        display_name: Optional[str] = None,
        start_options: Optional[dict[str, Any] | str] = None,
        dispatched_at: Optional[str] = None,
        wd_created_at: Optional[str] = None,
        wd_updated_at: Optional[str] = None,
        origin_ref: Optional[str] = None,
        follow_up_of_dispatch_id: Optional[str] = None,
        assignee_session_id: Optional[str] = None,
        creator_session_id: Optional[str] = None,
        completed_at: Optional[str] = None,
        progress_note: Optional[str] = None,
        progress_updated_at: Optional[str] = None,
        worktree_id: str = "folder:test",
        task_id: Optional[str] = None,
        create_task: bool = True,
    ) -> None:
        task_id = task_id or f"task_{dispatch_id}"
        dispatched_at = dispatched_at or utc_db(self.now - 60)
        # Real Orca creates the dispatch row at dispatch time; keep the fake aligned.
        wd_created_at = wd_created_at or dispatched_at
        if wd_updated_at is None:
            wd_updated_at = completed_at or wd_created_at
        if start_options is None:
            start_options = {
                "agent": "opencode",
                "launch": {"requested": {"agent": "opencode", "model": None}, "effective": {"agent": "opencode", "model": None}},
            }
        options_text = start_options if isinstance(start_options, str) else json.dumps(start_options)
        with self._connect(self.orchestration_db) as conn:
            if create_task:
                conn.execute(
                    "INSERT OR REPLACE INTO tasks (id, task_title, display_name, created_at) VALUES (?,?,?,?)",
                    (task_id, task_title, display_name if display_name is not None else task_title, dispatched_at),
                )
            conn.execute(
                "INSERT INTO dispatch_contexts (id, task_id, status, assignee_orca_session_id, "
                "creator_orca_session_id, creator_handle, origin_ref, follow_up_of_dispatch_id, "
                "dispatched_at, completed_at, progress_note, progress_updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    dispatch_id,
                    task_id,
                    dc_status,
                    assignee_session_id,
                    creator_session_id,
                    None,
                    origin_ref,
                    follow_up_of_dispatch_id,
                    dispatched_at,
                    completed_at,
                    progress_note,
                    progress_updated_at,
                ),
            )
            conn.execute(
                "INSERT INTO worker_dispatches (dispatch_id, state, created_at, updated_at, start_options, worktree_id) "
                "VALUES (?,?,?,?,?,?)",
                (dispatch_id, wd_state, wd_created_at, wd_updated_at, options_text, worktree_id),
            )

    def add_session(
        self,
        session_id: str,
        *,
        last_activity_ms: Optional[int] = None,
        provider_activity_ms: Optional[int] = None,
        chat_activity_ms: Optional[int] = None,
        journal_rows: Optional[list[dict[str, Any]]] = None,
        epoch: str = "e1",
        last_sequence: Optional[int] = None,
    ) -> None:
        last_activity_ms = self.now_ms - 5 * 1000 if last_activity_ms is None else last_activity_ms
        provider = last_activity_ms if provider_activity_ms is None else provider_activity_ms
        chat = last_activity_ms if chat_activity_ms is None else chat_activity_ms
        rows = list(journal_rows or [])
        if last_sequence is None:
            seqs = [int(row.get("sequence", 0) or 0) for row in rows]
            last_sequence = max(seqs) if seqs else 0
        with self._connect(self.session_db) as conn:
            if provider is not None:
                conn.execute(
                    "INSERT INTO journal_provider_activity (session_id, epoch, fence, last_activity_at) VALUES (?,?,?,?)",
                    (session_id, epoch, 2, provider),
                )
            if chat is not None:
                conn.execute(
                    "INSERT INTO journal_chat_state (session_id, epoch, last_sequence, last_activity_at) VALUES (?,?,?,?)",
                    (session_id, epoch, int(last_sequence), chat),
                )
            for index, row in enumerate(rows):
                payload = row.get("payload")
                payload_text = payload if isinstance(payload, str) else json.dumps(payload or {}, ensure_ascii=False)
                placement_text = json.dumps({"observedAt": row.get("observedAt", last_activity_ms)})
                sequence = int(row.get("sequence", index + 1))
                conn.execute(
                    "INSERT INTO journal_items (session_id, epoch, sequence, sequence_index, ordinal, item_id, "
                    "revision, turn_id, kind, message_role, assistant_prose, lifecycle_state, payload_json, "
                    "placement_json, live_work, hidden, root) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        session_id,
                        row.get("epoch", epoch),
                        sequence,
                        row.get("sequence_index", sequence),
                        row.get("ordinal", sequence),
                        row.get("item_id", f"{session_id}:{sequence}"),
                        row.get("revision", 0),
                        row.get("turn_id", ""),
                        row.get("kind"),
                        row.get("message_role"),
                        row.get("assistant_prose", 0),
                        row.get("lifecycle_state", ""),
                        payload_text,
                        placement_text,
                        row.get("live_work", 0),
                        row.get("hidden", 0),
                        row.get("root", 1),
                    ),
                )

    def add_agent_session_record(
        self,
        session_id: str,
        provider: str = "opencode",
        native_id: str = "",
        *,
        record: Optional[dict[str, Any]] = None,
    ) -> None:
        record = dict(record) if record is not None else {
            "schemaVersion": 1,
            "sessionId": session_id,
            "provider": provider,
            "providerHandleChain": [
                {
                    "linkId": "link-1",
                    "handle": {
                        "transport": "stdio",
                        "agent": provider,
                        "nativeId": native_id,
                        "sessionId": native_id,
                    },
                    "origin": "test",
                }
            ],
        }
        with self._connect(self.session_db) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_session_records (session_id, record_json, adopted_native_id) "
                "VALUES (?,?,?)",
                (session_id, json.dumps(record, ensure_ascii=False), native_id),
            )

    def add_opencode_db(
        self,
        path: Optional[Path | str] = None,
        *,
        sessions: Optional[list[dict[str, Any]]] = None,
        messages: Optional[list[dict[str, Any]]] = None,
        parts: Optional[list[dict[str, Any]]] = None,
    ) -> Path:
        db_path = Path(path) if path is not None else (self.root / "opencode.db")
        if db_path.exists():
            db_path.unlink()
        with self._connect(db_path) as conn:
            conn.executescript(
                """
                CREATE TABLE session_v2 (
                    id TEXT PRIMARY KEY,
                    project_id TEXT,
                    parent_id TEXT,
                    directory TEXT,
                    title TEXT,
                    agent TEXT,
                    model TEXT,
                    time_created INTEGER,
                    time_updated INTEGER,
                    time_busy INTEGER,
                    time_idle INTEGER,
                    idle_outcome TEXT,
                    time_compacting INTEGER,
                    time_suspended INTEGER,
                    resume_attempts INTEGER
                );
                CREATE TABLE session_message (
                    id TEXT PRIMARY KEY,
                    session_id TEXT,
                    type TEXT,
                    seq INTEGER,
                    time_created INTEGER,
                    time_updated INTEGER,
                    data TEXT
                );
                CREATE INDEX session_message_session_time_created_id_idx
                    ON session_message (session_id, time_created, id);
                CREATE TABLE session_part (
                    message_id TEXT,
                    session_id TEXT,
                    ordinal INTEGER,
                    type TEXT,
                    call_id TEXT,
                    time_created INTEGER,
                    time_updated INTEGER,
                    data TEXT,
                    PRIMARY KEY (message_id, ordinal)
                );
                CREATE INDEX session_part_session_message_idx
                    ON session_part (session_id, message_id, ordinal);
                """
            )
            for session in sessions or []:
                conn.execute(
                    "INSERT INTO session_v2 (id, title, agent, model, time_created, time_updated, time_busy, time_idle) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        session.get("id"),
                        session.get("title", ""),
                        session.get("agent", "build"),
                        session.get("model", ""),
                        session.get("time_created", self.now_ms - 60_000),
                        session.get("time_updated", self.now_ms),
                        session.get("time_busy"),
                        session.get("time_idle"),
                    ),
                )
            for message in messages or []:
                data = message.get("data", {})
                data_text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO session_message (id, session_id, type, seq, time_created, time_updated, data) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        message.get("id"),
                        message.get("session_id"),
                        message.get("type", "assistant"),
                        message.get("seq", 1),
                        message.get("time_created", self.now_ms - 5_000),
                        message.get("time_updated", self.now_ms - 4_000),
                        data_text,
                    ),
                )
            for part in parts or []:
                data = part.get("data", {})
                data_text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                conn.execute(
                    "INSERT INTO session_part (message_id, session_id, ordinal, type, call_id, time_created, time_updated, data) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (
                        part.get("message_id"),
                        part.get("session_id"),
                        part.get("ordinal", 1),
                        part.get("type", "tool"),
                        part.get("call_id", ""),
                        part.get("time_created", self.now_ms - 4_000),
                        part.get("time_updated", self.now_ms - 3_000),
                        data_text,
                    ),
                )
        return db_path

    def add_message(
        self,
        message_id: str,
        *,
        message_type: str = "worker_done",
        subject: str = "test",
        payload: Optional[dict[str, Any] | str] = None,
        from_handle: str = "structworker_test",
        to_handle: str = "run:test",
        sender_pane_key: Optional[str] = None,
        provenance_dispatch_id: Optional[str] = None,
        created_at: Optional[str] = None,
    ) -> None:
        payload_text = payload if isinstance(payload, str) else json.dumps(payload or {}, ensure_ascii=False)
        created_at_value = created_at if created_at is not None else utc_db(self.now)
        with self._connect(self.orchestration_db) as conn:
            conn.execute(
                "INSERT INTO messages (id, run_id, from_handle, to_handle, subject, body, type, payload, sender_pane_key, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    message_id,
                    "run_test",
                    from_handle,
                    to_handle,
                    subject,
                    "",
                    message_type,
                    payload_text,
                    sender_pane_key,
                    created_at_value,
                ),
            )
            if provenance_dispatch_id:
                conn.execute(
                    "INSERT INTO message_dispatch_provenance (message_id, dispatch_id, task_id) VALUES (?,?,?)",
                    (message_id, provenance_dispatch_id, "task_test"),
                )

    def write_progress(self, filename: str, data: Any) -> Path:
        path = self.progress_dir / filename
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return path

    def collector(self, **overrides: Any) -> Collector:
        kwargs: dict[str, Any] = {
            "bots_dir": self.bots_dir,
            "bot_items_db": self.bot_items_db,
            "orchestration_db": self.orchestration_db,
            "session_db": self.session_db,
            "opencode_config": self.opencode_config,
            "codex_config": self.codex_config,
            "progress_dir": self.progress_dir,
            "logs_dir": self.logs_dir,
            "duration_profile_path": self.root / "duration_profile.json",
            "opencode_db": self.root / "opencode.db",
            "now_func": lambda: self.now,
        }
        kwargs.update(overrides)
        return Collector(**kwargs)


@pytest.fixture
def fake_orca(tmp_path: Path) -> FakeOrca:
    env = FakeOrca(tmp_path / "orca")
    env.add_bot("boss-id", "Boss", "boss")
    env.add_bot("coder-id", "代码开发", "bot-6")
    env.add_bot("editor-id", "视频剪辑", "bot-3")
    env.add_bot("social-id", "社媒运营", "bot-5")
    env.add_bot("dispatcher-id", "飞书分发官", "bot-2")
    env.add_bot("cleaner-id", "清理管家", "bot-4")
    return env


def tool_call_payload(name: str, **extra: Any) -> dict[str, Any]:
    return {"body": {"kind": "tool-call", "name": name, **extra}}


def message_payload(role: str, text: str = "", blocks: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    return {"body": {"kind": "message", "role": role, "blocks": blocks or ([{"type": "text", "text": text}] if text else [])}}
