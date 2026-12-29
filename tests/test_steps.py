from __future__ import annotations

import json

import pytest

from orca_progress_tray.steps import (
    TOOL_LABEL_MAP,
    StepInfo,
    basename,
    classify_stuck_level,
    is_long_running_command,
    parse_step_from_journal_row,
    truncate_command,
)

from conftest import message_payload, tool_call_payload


def _placement(observed_ms: int = 1797330900000) -> str:
    return json.dumps({"observedAt": observed_ms})


def _parse_payload(kind: str, payload, *, role=None, prose=0, lifecycle="", obs_ms=1797330900000):
    return parse_step_from_journal_row(
        kind,
        role,
        0 if not prose else 1,
        lifecycle,
        payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        _placement(obs_ms),
    )


def test_tool_names_map_to_plain_language_labels() -> None:
    cases = [
        ("shell", {"command": "pytest -q"}, "正在执行命令：pytest -q"),
        ("bash", {"command": "npm test"}, "正在执行命令：npm test"),
        ("execute", {"command": "dir"}, "正在执行命令：dir"),
        ("read", {"path": "C:\\repo\\src\\main.py"}, "正在读取文件：main.py"),
        ("read_file", {"filePath": "/repo/app.py"}, "正在读取文件：app.py"),
        ("write", {"path": "docs/readme.md"}, "正在写入文件：readme.md"),
        ("write_file", {"file_path": "a/b.txt"}, "正在写入文件：b.txt"),
        ("edit", {"path": "src/x.py"}, "正在修改文件：x.py"),
        ("apply_patch", {"path": "src/y.py"}, "正在修改文件：y.py"),
        ("grep", {"pattern": "payload_json", "path": "src/"}, "正在检索：payload_json"),
        ("webfetch", {"url": "https://docs.example.com/page"}, "正在联网检索：docs.example.com"),
        ("websearch", {"url": "https://example.org/x"}, "正在联网检索：example.org"),
        ("task", {"description": "调研"}, "正在派生子任务"),
        ("todowrite", {"todos": []}, "正在更新任务清单"),
        ("skill", {"name": "ego-browser"}, "正在加载技能：ego-browser"),
        ("question", {"question": "继续吗？"}, "等待你回答"),
        ("mcp__fs__grep", {"pattern": "needle"}, "正在检索：needle"),
    ]
    for tool, input_obj, expected in cases:
        info = _parse_payload("tool-call", tool_call_payload(tool, input=input_obj, state="running"))
        assert info.step_label == expected, tool
        assert info.step_source == "journal"
        assert info.step_tool == tool
        assert info.step_started_at == pytest.approx(1797330900.0)
        if info.step_kind == "tool" and info.step_state == "running":
            assert info.step_label.startswith(("正在", "等待"))
    # Question tool is a blocked/waiting-human step, not a running tool.
    question = _parse_payload("tool-call", tool_call_payload("question", input={"question": "q"}))
    assert question.step_kind == "blocked"
    assert question.step_state == "waiting_human"

    # Unknown tool still gets a readable label but is marked unknown for the
    # optional summary gate ("本地看不懂").
    unknown = _parse_payload(
        "tool-call", tool_call_payload("custom_tool", input={"description": ""}, state="running")
    )
    assert unknown.step_label == "正在调用工具：custom_tool"
    assert unknown.step_kind == "unknown"
    assert "shell" in TOOL_LABEL_MAP and "webfetch" in TOOL_LABEL_MAP


def test_command_truncation_rules() -> None:
    assert truncate_command("pytest -q tests/ -x; echo done") == "pytest -q tests/ -x"
    assert truncate_command("npm install && npm test") == "npm install"
    assert truncate_command("cat a.txt | grep needle") == "cat a.txt"
    assert truncate_command('& "C:\\Program Files\\Python312\\python.exe" -m pytest -q') == (
        "C:\\Program Files\\Python312\\python.exe -…"
    )
    long_cmd = "python -m pytest tests/ -x --maxfail=1 --tb=short --disable-warnings"
    truncated = truncate_command(long_cmd)
    assert len(truncated) <= 40
    assert truncated.endswith("…")
    assert truncate_command("") == ""
    assert truncate_command("   ") == ""


def test_input_priority_command_path_pattern_url_description() -> None:
    everything = {
        "command": "pytest -q",
        "path": "src/file.py",
        "pattern": "needle",
        "url": "https://example.com/x",
        "description": "desc",
    }
    shell = _parse_payload("tool-call", tool_call_payload("shell", input=everything, state="running"))
    assert shell.step_label == "正在执行命令：pytest -q"
    read = _parse_payload("tool-call", tool_call_payload("read", input=everything, state="running"))
    assert read.step_label == "正在读取文件：file.py"
    grep = _parse_payload("tool-call", tool_call_payload("grep", input=everything, state="running"))
    assert grep.step_label == "正在检索：needle"
    web = _parse_payload("tool-call", tool_call_payload("webfetch", input=everything, state="running"))
    assert web.step_label == "正在联网检索：example.com"
    task = _parse_payload("tool-call", tool_call_payload("task", input=everything, state="running"))
    assert task.step_detail == "desc"
    assert task.step_label == "正在派生子任务"


def test_basename_windows_and_posix_paths() -> None:
    assert basename("C:\\Users\\demo\\project\\src\\collector.py") == "collector.py"
    assert basename("/home/ay/project/src/steps.py") == "steps.py"
    assert basename("relative/file.txt") == "file.txt"
    assert basename("node_modules/pkg/") == "pkg"
    assert basename("") == ""
    assert basename(None) == ""


def test_completed_tool_call_is_never_a_running_step() -> None:
    completed = _parse_payload(
        "tool-call",
        tool_call_payload("shell", input={"command": "pytest -q"}, state="completed"),
    )
    assert completed.step_state == "done"
    assert completed.step_state != "running"
    assert completed.step_label == ""
    failed = _parse_payload(
        "tool-call",
        tool_call_payload("shell", input={"command": "pytest -q"}, state="error"),
    )
    assert failed.step_state == "error"
    assert classify_stuck_level(9999, failed.step_state, "pytest -q") == "stuck"


def test_message_reasoning_prose_and_empty_blocks() -> None:
    reasoning = _parse_payload("message", message_payload("reasoning"), role="reasoning")
    assert reasoning.step_label == "模型思考中…"
    assert reasoning.step_kind == "model"
    assert reasoning.step_state == "awaiting_model"

    prose = _parse_payload(
        "message", tool_call_payload("x") if False else message_payload("assistant", "hi"), role="assistant", prose=1
    )
    assert prose.step_label == "正在输出回复…"
    assert prose.step_state == "awaiting_model"

    empty_blocks = _parse_payload(
        "message",
        {"body": {"kind": "message", "role": "assistant", "blocks": []}},
        role="assistant",
    )
    assert empty_blocks.step_label == "正在输出回复…"

    nonempty_blocks = _parse_payload(
        "message",
        message_payload("assistant", blocks=[{"type": "text", "text": "hello"}]),
        role="assistant",
        prose=0,
    )
    assert nonempty_blocks.step_label == "正在输出回复…"

    structural_only = _parse_payload(
        "message",
        message_payload("assistant", blocks=[{"type": "tool_use", "id": "x"}]),
        role="assistant",
        prose=0,
    )
    assert structural_only.step_label == "等待模型响应"


def test_invalid_payload_and_missing_observed_at_return_none_source() -> None:
    for payload in (None, "", "{broken", "[]", json.dumps({"body": "nope"})):
        info = parse_step_from_journal_row("tool-call", None, 0, "running", payload, _placement())
        assert isinstance(info, StepInfo)
        assert info.step_source == "none"
        assert info.step_label == "执行中…"

    no_observation = parse_step_from_journal_row(
        "tool-call",
        None,
        0,
        "running",
        json.dumps(tool_call_payload("shell", input={"command": "pytest"}, state="running")),
        json.dumps({"itemId": "x"}),
    )
    assert no_observation.step_source == "none"
    bad_placement = parse_step_from_journal_row(
        "tool-call",
        None,
        0,
        "running",
        json.dumps(tool_call_payload("shell", input={"command": "pytest"}, state="running")),
        "not-json",
    )
    assert bad_placement.step_source == "none"


def test_retry_and_approval_rows() -> None:
    retry_info = _parse_payload(
        "status",
        {"body": {"kind": "status", "message": "OpenCode hit a temporary problem and is retrying. Retry 3. ECONNRESET"}},
    )
    assert retry_info.step_kind == "retry"
    assert retry_info.step_state == "retrying"
    assert retry_info.step_label == "模型 API 重试中（第 3 次）"

    approval = parse_step_from_journal_row(
        "approval", None, 0, "pending", json.dumps({"body": {"kind": "approval", "prompt": "允许?"}}), _placement()
    )
    assert approval.step_kind == "blocked"
    assert approval.step_state == "waiting_human"
    assert approval.step_label == "等待你确认"


def test_long_running_command_whitelist_and_never_exempt() -> None:
    assert is_long_running_command("pytest -q tests/") is True
    assert is_long_running_command("pip install -r requirements.txt") is True
    assert is_long_running_command("cargo build --release") is True
    assert is_long_running_command("ffmpeg -i a.mp4 out.mp4") is True
    assert is_long_running_command("npm run render") is True
    assert is_long_running_command("导出素材") is True
    assert is_long_running_command("ls -la") is False
    assert is_long_running_command("") is False
    # sleep / wait / tail -f are high-risk hang spots: never exempted.
    assert is_long_running_command("sleep 300") is False
    assert is_long_running_command("pytest -q && sleep 300") is False
    assert is_long_running_command("npm install && wait") is False
    assert is_long_running_command("tail -f render.log") is False
    # Thresholds are x3 for whitelisted build/test commands.
    assert classify_stuck_level(400, "running", "pytest -q") == ""
    assert classify_stuck_level(449, "running", "pytest -q") == ""
    assert classify_stuck_level(450, "running", "pytest -q") == "warn"
    assert classify_stuck_level(900, "running", "pytest -q") == "stuck"
    # sleep is not whitelisted even at 300s.
    assert classify_stuck_level(300, "running", "sleep 300") == "stuck"
