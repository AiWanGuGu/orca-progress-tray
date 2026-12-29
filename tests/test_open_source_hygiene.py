"""Open-source hygiene: zero personal paths / private identifiers, clean repo."""

from __future__ import annotations

import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".venv",
    ".git",
    "__pycache__",
    "_logs",
    "build",
    "dist",
    "release",
    ".pytest_cache",
}
SKIP_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".lnk",
    ".jpg",
    ".jpeg",
    ".png",
    ".ico",
    ".zip",
    ".exe",
    ".dll",
    ".pyd",
}


def _forbidden_tokens() -> list[str]:
    inv = chr(92)
    ay = "Ay"
    invoice = chr(0x53D1) + chr(0x7968)
    return [
        "C:" + inv + "Users" + inv + ay,
        "C:" + inv * 2 + "Users" + inv * 2 + ay,
        "Users" + inv + ay,
        "Users" + inv * 2 + ay,
        "Users/" + ay,
        "D:" + inv + invoice,
        "D:" + inv * 2 + invoice,
        "D:/" + invoice,
        "D:" + inv + "Projects",
        "D:" + inv * 2 + "Projects",
        "D:/" + "Projects",
        "DESKTOP-" + "07OQIMU",
        chr(0x6768) + chr(0x5CE5) + chr(0x8FDC),
        chr(0x9A8A) + chr(0x4F4F),
        chr(0x7261) + chr(0x4E39) + chr(0x4EAD),
        "Memo" + "Mind",
        chr(0x6DDE) + chr(0x5357),
    ]


def test_repository_has_zero_personal_paths_or_private_identifiers() -> None:
    tokens = _forbidden_tokens()
    hits: list[str] = []
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(PROJECT_ROOT).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for token in tokens:
            if token in text:
                hits.append(f"{path.relative_to(PROJECT_ROOT)}: found forbidden token")
    assert hits == [], "\n".join(hits)


def test_local_shortcut_removed_and_gitignore_covers_private_state() -> None:
    assert list(PROJECT_ROOT.glob("*.lnk")) == []
    ignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    required = (
        "*.lnk",
        ".venv/",
        "__pycache__/",
        "*.py[cod]",
        ".pytest_cache/",
        "build/",
        "dist/",
        "*.egg-info/",
        "_logs/",
        "*.log",
        ".env",
        "settings.json",
        "probe_state.json",
        "duration_profile.json",
        "summary_cache.json",
        "*.tmp",
    )
    for entry in required:
        if entry == "build/":
            assert "build/*" in ignore or "build/" in ignore
        else:
            assert entry in ignore, entry


def test_readme_and_release_metadata_are_v14_and_public_clean() -> None:
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "https://github.com/AiWanGuGu/orca-progress-tray" in readme
    assert "git clone https://github.com/AiWanGuGu/orca-progress-tray.git" in readme
    for section in (
        "核心特性",
        "全流程阶段拆解",
        "分阶段 ETA",
        "四重幽灵过滤",
        "卡顿探活",
        "环境要求",
        "快速启动",
        "开机自启与打包指南",
        "配置与环境变量",
        "目录结构",
        "测试命令",
        "1.5.0",
        "动态步速",
        "诚实区间",
        "活体心跳",
        "步骤清单",
        "体量档位",
    ):
        assert section in readme, section
    assert "C:\\Users\\demo" in readme

    pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "1.5.0"

    script = (PROJECT_ROOT / "scripts" / "build-release.ps1").read_text(encoding="utf-8")
    assert "Orca实时进度托盘_v1.5_Win64绿色版" in script
    assert "Orca 实时进度托盘 v1.5 · Win64 绿色便携版 使用说明" in script
    assert "v1.3" not in script
    assert "v1.4" not in script
    # v1.3 P0-7 fix must never regress: keep SSL / hashlib / unicodedata.
    assert "_ssl.pyd" not in script
    assert "libssl-" not in script
    assert "libcrypto-" not in script
    assert "unicodedata.pyd" not in script
    assert "_hashlib.pyd" not in script
    assert "ORCA_STEP_SUMMARY=1" in script
