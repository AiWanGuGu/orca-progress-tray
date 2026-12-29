"""Phase-2 (P1-1 .. P1-4) regression tests: merged reads, slim package, split modules."""

from __future__ import annotations

import inspect
import tomllib
from pathlib import Path

from conftest import FakeOrca, tool_call_payload
from orca_progress_tray import collector as collector_module
from orca_progress_tray import eta as eta_module
from orca_progress_tray import floating_window, summarizer, steps, tray_app
from orca_progress_tray import db_queries, shadow_fold, step_extractor  # noqa: F401
from orca_progress_tray.collector import Collector

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# Phase-1 baseline (before P1-1): single-round collect() opened 4 connections
# and executed cold 47 / warm 30 / idle 27 SQLite statements.
BASELINE_OPENS = 4
BASELINE_COLD_SQL = 47
BASELINE_WARM_SQL = 30
BASELINE_IDLE_SQL = 27


def _three_active_workers(env: FakeOrca) -> None:
    for index in range(3):
        uid = f"item-{index}"
        dispatch = f"ctx-{index}"
        session = f"sess-{index}"
        env.add_item(
            uid,
            index + 1,
            "coder-id",
            f"开发托盘步骤提取与效率验证 {index}",
            "working",
            last_activity_ms=env.now_ms - 3_000,
        )
        env.link_dispatch(uid, dispatch)
        env.add_worker(dispatch, origin_ref=f"bot-item:{uid}", assignee_session_id=session)
        env.add_session(
            session,
            last_activity_ms=env.now_ms - 2_000,
            journal_rows=[
                {
                    "sequence": 1,
                    "kind": "tool-call",
                    "lifecycle_state": "running",
                    "observedAt": env.now_ms - 10_000,
                    "payload": tool_call_payload(
                        "shell", input={"command": "pytest -q"}, state="running"
                    ),
                }
            ],
        )


def _trace_connects(monkeypatch):
    connects: dict[str, int] = {}
    statements: list[tuple[str, str]] = []
    real = collector_module._connect_ro

    def traced(path):
        db_name = Path(str(path)).name
        connects[db_name] = connects.get(db_name, 0) + 1
        conn = real(path)
        conn.set_trace_callback(lambda sql: statements.append((db_name, str(sql))))
        return conn

    monkeypatch.setattr(collector_module, "_connect_ro", traced)
    return connects, statements


def _reset(connects: dict[str, int], statements: list[tuple[str, str]]) -> None:
    connects.clear()
    statements.clear()


def test_single_round_opens_each_db_once_and_cuts_sql_by_40_percent(
    tmp_path: Path, monkeypatch
) -> None:
    connects, statements = _trace_connects(monkeypatch)

    # ---- Cold + warm active round (3 running workers) ---------------------
    env = FakeOrca(tmp_path / "active")
    env.add_bot("coder-id", "代码开发", "bot-6")
    _three_active_workers(env)
    collector = env.collector()

    _reset(connects, statements)
    cold = collector.collect()
    cold_sql = len(statements)
    assert cold.running_count == 3 and cold.errors == []
    assert connects == {
        "bot-items.sqlite": 1,
        "orchestration.db": 1,
        "agent-session-domain.db": 1,
    }, connects
    assert sum(connects.values()) == 3 < BASELINE_OPENS
    cold_reduction = (BASELINE_COLD_SQL - cold_sql) / BASELINE_COLD_SQL
    assert cold_reduction >= 0.40, (cold_sql, cold_reduction)
    assert cold_sql <= 28  # 47 * 0.60

    _reset(connects, statements)
    warm = collector.collect()
    warm_sql = len(statements)
    assert warm.running_count == 3 and warm.errors == []
    assert connects == {
        "bot-items.sqlite": 1,
        "orchestration.db": 1,
        "agent-session-domain.db": 1,
    }, connects
    warm_reduction = (BASELINE_WARM_SQL - warm_sql) / BASELINE_WARM_SQL
    assert warm_reduction >= 0.40, (warm_sql, warm_reduction)
    assert warm_sql <= 18  # 30 * 0.60
    # PRAGMA table_info must be fully served from the schema cache when warm.
    assert not [sql for _db, sql in statements if sql.lstrip().upper().startswith("PRAGMA")]

    # ---- Idle round (registered bot, no items/workers) --------------------
    idle_env = FakeOrca(tmp_path / "idle")
    idle_env.add_bot("coder-id", "代码开发", "bot-6")
    idle_collector = idle_env.collector()
    _reset(connects, statements)
    idle = idle_collector.collect()
    idle_sql = len(statements)
    assert idle.running_count == 0 and idle.errors == []
    assert connects == {
        "bot-items.sqlite": 1,
        "orchestration.db": 1,
        "agent-session-domain.db": 1,
    }, connects
    idle_reduction = (BASELINE_IDLE_SQL - idle_sql) / BASELINE_IDLE_SQL
    assert idle_reduction >= 0.40, (idle_sql, idle_reduction)
    assert idle_sql <= 16  # 27 * 0.60


def test_preview_render_lives_in_scripts_and_pillow_is_optional() -> None:
    assert not (PROJECT_ROOT / "src" / "orca_progress_tray" / "preview_render.py").exists()
    assert (PROJECT_ROOT / "scripts" / "preview_render.py").is_file()
    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    core_deps = pyproject["project"]["dependencies"]
    assert not any(dep.lower().startswith("pillow") for dep in core_deps), core_deps
    preview_deps = pyproject["project"]["optional-dependencies"]["preview"]
    assert any(dep.lower().startswith("pillow") for dep in preview_deps), preview_deps
    # Preview module is importable from scripts and renders the collages.
    from scripts import preview_render

    assert preview_render.COLLAGE_W == 1280


def test_phase2_dead_code_removed_and_compat_symbols_reexported() -> None:
    # P1-3 dead code / old branches removed.
    for name in ("format_overrun_text", "_compact_minutes", "get_baseline_seconds"):
        assert not hasattr(eta_module, name), name
    assert not hasattr(eta_module.DurationProfileStore, "get_baseline_seconds")
    assert not hasattr(summarizer, "_cfg_value")
    assert not hasattr(Collector, "_collect_dispatch_step_fallback")
    assert not hasattr(Collector, "_collect_live_work_ids")
    assert not hasattr(floating_window.FloatingPanel, "viewport_height")
    assert "_probe_failures" not in inspect.getsource(tray_app)
    steps_source = (PROJECT_ROOT / "src" / "orca_progress_tray" / "steps.py").read_text(
        encoding="utf-8"
    )
    assert "{cmd40}" not in steps_source
    floating_source = (
        PROJECT_ROOT / "src" / "orca_progress_tray" / "floating_window.py"
    ).read_text(encoding="utf-8")
    for dead_mode in ('"overrun_soft"', 'mode == "estimated"', 'mode == "overrun"'):
        assert dead_mode not in floating_source, dead_mode

    # P1-4 module split keeps historical symbols re-exported from collector.
    required = (
        "Collector",
        "source_fingerprint",
        "parse_timestamp",
        "ms_to_seconds",
        "clean_task_title",
        "is_generic_worker_title",
        "worker_repo_label",
        "format_silent_duration",
        "summarize_wait_note",
        "friendly_model_label",
        "explicit_executor_label",
        "summarize_tool_name",
        "summarize_background_command",
        "stage_from_journal_row",
        "RetryStatus",
        "build_retry_summary",
        "classify_retry_status",
        "parse_retry_status",
        "looks_like_retry_status",
        "format_stalled_compact_duration",
        "extract_message_ids",
        "title_keywords",
        "titles_related",
        "looks_like_completion_text",
        "ProgressEntry",
        "STALL_PREFIX",
        "_connect_ro",
        "_cached_columns",
        "_table_exists",
        "_TABLE_EXISTS_CACHE",
        "datetime",
        "timezone",
        "sqlite3",
        "json",
    )
    for symbol in required:
        assert hasattr(collector_module, symbol), symbol
    # source_fingerprint stays importable from tray_app as well.
    assert tray_app.source_fingerprint is collector_module.source_fingerprint
    # Paint card is split into per-layer sub-methods.
    for method in (
        "_paint_card_background",
        "_paint_card_title_row",
        "_paint_card_badge_row",
        "_paint_card_eta_row",
        "_paint_card_stage_row",
        "_paint_card_step_row",
    ):
        assert callable(getattr(floating_window.FloatingPanel, method, None)), method
    # Core package modules are present for the split architecture.
    assert db_queries.__name__ == "orca_progress_tray.db_queries"
    assert step_extractor.__name__ == "orca_progress_tray.step_extractor"
    assert shadow_fold.__name__ == "orca_progress_tray.shadow_fold"
