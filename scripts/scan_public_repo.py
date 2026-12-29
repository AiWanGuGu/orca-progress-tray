"""Public-repository privacy scan (safe to run locally and in CI).

Scans every tracked-style text file (excluding .venv/.git/_logs/caches and
build outputs) for personal paths, private names and unsafe local shortcuts.
Exit code 0 only when zero violations and .gitignore/.lnk hygiene passes.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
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


def forbidden_tokens() -> list[tuple[str, str]]:
    inv = chr(92)
    ay = "Ay"
    invoice = chr(0x53D1) + chr(0x7968)
    return [
        ("personal_user_path", "C:" + inv + "Users" + inv + ay),
        ("personal_user_path", "C:" + inv * 2 + "Users" + inv * 2 + ay),
        ("personal_user_path", "Users" + inv + ay),
        ("personal_user_path", "Users" + inv * 2 + ay),
        ("personal_user_path", "Users/" + ay),
        ("private_invoice_path", "D:" + inv + invoice),
        ("private_invoice_path", "D:" + inv * 2 + invoice),
        ("private_invoice_path", "D:/" + invoice),
        ("private_projects_path", "D:" + inv + "Projects"),
        ("private_projects_path", "D:" + inv * 2 + "Projects"),
        ("private_projects_path", "D:/" + "Projects"),
        ("machine_name", "DESKTOP-" + "07OQIMU"),
        ("private_name", chr(0x6768) + chr(0x5CE5) + chr(0x8FDC)),
        ("private_name", chr(0x9A8A) + chr(0x4F4F)),
        ("private_name", chr(0x7261) + chr(0x4E39) + chr(0x4EAD)),
        ("private_name", "Memo" + "Mind"),
        ("private_name", chr(0x6DDE) + chr(0x5357)),
    ]


def scan() -> tuple[list[str], dict[str, int]]:
    tokens = forbidden_tokens()
    hits: list[str] = []
    stats = {"files": 0, "tokens": len(tokens)}
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        stats["files"] += 1
        for label, token in tokens:
            if token in text:
                hits.append(f"{rel.as_posix()}: {label}")
    return hits, stats


def main() -> int:
    hits, stats = scan()
    lnk_files = sorted(p.name for p in ROOT.glob("*.lnk"))
    gitignore = ROOT / ".gitignore"
    missing_rules = []
    if not gitignore.exists():
        missing_rules.append(".gitignore missing")
    else:
        content = gitignore.read_text(encoding="utf-8")
        for rule in (
            "*.lnk",
            ".venv/",
            "__pycache__/",
            "*.py[cod]",
            ".pytest_cache/",
            "dist/",
            "*.egg-info/",
            "_logs/",
            "*.log",
            ".env",
            "settings.json",
            "probe_state.json",
            "duration_profile.json",
            "summary_cache.json",
        ):
            if rule not in content:
                missing_rules.append(rule)
        if "build/*" not in content and "build/" not in content:
            missing_rules.append("build/")
    print(
        f"scanned_files={stats['files']} forbidden_patterns={stats['tokens']} "
        f"hits={len(hits)} root_lnk={len(lnk_files)} missing_gitignore_rules={len(missing_rules)}"
    )
    for hit in hits:
        print("HIT", hit)
    for name in lnk_files:
        print("HIT local shortcut:", name)
    for rule in missing_rules:
        print("HIT missing .gitignore rule:", rule)
    ok = not hits and not lnk_files and not missing_rules
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
