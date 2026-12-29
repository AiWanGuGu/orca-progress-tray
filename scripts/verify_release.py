"""Safety scanner for the portable release folder / ZIP (build-time + CI).

Checks every path and file payload (including the executable CArchive, PYZ
bytecode strings and nested ZIPs) for private identifiers / personal paths and
unwanted runtime artifacts.  Exits non-zero on any violation.
"""

from __future__ import annotations

import argparse
import glob
import hashlib
import io
import json
import os
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from typing import Iterable, Iterator

# Never hard-code private names or personal paths in a public repository.
# Projects can inject extra private tokens at build time via this env var
# (one token per line), e.g. ORCA_RELEASE_FORBIDDEN_TOKENS.
FORBIDDEN_TOKENS = ["preview_render"]
_EXTRA_FORBIDDEN = os.environ.get("ORCA_RELEASE_FORBIDDEN_TOKENS", "")
if _EXTRA_FORBIDDEN.strip():
    FORBIDDEN_TOKENS.extend(
        token.strip() for token in _EXTRA_FORBIDDEN.splitlines() if token.strip()
    )

FORBIDDEN_BASENAMES = {
    "duration_profile.json",
    "probe_state.json",
    "tray.pid",
}
FORBIDDEN_SUFFIXES = (".log", ".lnk")
FORBIDDEN_PATH_PARTS = {".git", ".venv", "assets/preview", "assets\\preview"}
FORBIDDEN_PREVIEW_NAMES = (
    "preview_collage",
    "preview_live",
    "preview_v1_1_eta",
)
EXPECTED_TOP_FILES = {
    "Orca实时进度托盘.exe",
    "开启开机自启.bat",
    "取消开机自启.bat",
    "使用说明.txt",
}
EXPECTED_TOP_DIRS = {"_internal"}


def _encoded_variants(token: str) -> list[bytes]:
    out = [token.encode("utf-8"), token.encode("utf-16-le"), token.encode("utf-16-be")]
    return list(dict.fromkeys(out))


_ENCODED_TOKENS = {token: _encoded_variants(token) for token in FORBIDDEN_TOKENS}


def _decode_text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="ignore")


def scan_bytes(label: str, raw: bytes, hits: list[str]) -> None:
    for token, variants in _ENCODED_TOKENS.items():
        for variant in variants:
            if variant in raw:
                hits.append(f"{label}: forbidden token {token!r} found as raw bytes")
                break
    text = _decode_text(raw)
    for token in FORBIDDEN_TOKENS:
        if token in text:
            hits.append(f"{label}: forbidden token {token!r} found in decoded text")


def _iter_code_strings(code: types.CodeType) -> Iterator[str]:
    yield str(getattr(code, "co_filename", ""))
    yield str(getattr(code, "co_name", ""))
    for name in getattr(code, "co_names", ()):
        yield str(name)
    for name in getattr(code, "co_varnames", ()):
        yield str(name)
    for const in getattr(code, "co_consts", ()):
        if isinstance(const, str):
            yield const
        elif isinstance(const, (bytes, bytearray)):
            yield bytes(const).decode("utf-8", errors="ignore")
        elif isinstance(const, types.CodeType):
            yield from _iter_code_strings(const)
        elif isinstance(const, (tuple, frozenset, list, set)):
            for item in const:
                if isinstance(item, str):
                    yield item
                elif isinstance(item, types.CodeType):
                    yield from _iter_code_strings(item)


def _scan_pyz(label: str, pyz, hits: list[str]) -> int:
    count = 0
    for name in pyz.toc:
        count += 1
        try:
            obj = pyz.extract(name)
        except Exception as exc:  # pragma: no cover - diagnostic path
            hits.append(f"{label}: failed to extract {name}: {exc}")
            continue
        if isinstance(obj, types.CodeType):
            texts = list(_iter_code_strings(obj))
            blob = "\n".join(texts)
            raw = blob.encode("utf-8") + blob.encode("utf-16-le")
            scan_bytes(f"{label}!{name}", raw, hits)
            for text in texts:
                for token in FORBIDDEN_TOKENS:
                    if token in text:
                        hits.append(f"{label}!{name}: forbidden token {token!r} in code strings")
                        break
    return count


def scan_nested_zip(label: str, raw: bytes, hits: list[str]) -> int:
    count = 0
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as nested:
            for info in nested.infolist():
                if info.is_dir():
                    continue
                count += 1
                member = nested.read(info)
                child = f"{label}!{info.filename}"
                scan_bytes(child, member, hits)
                _scan_pycode_bytes(child, member, hits)
    except Exception as exc:
        hits.append(f"{label}: nested zip unreadable: {exc}")
    return count


def _scan_pycode_bytes(label: str, raw: bytes, hits: list[str]) -> None:
    """Best-effort decode of standalone .pyc payloads (e.g. base_library.zip)."""

    if not raw.startswith(b"\x55\x0d\x0d\x0a") and not raw.startswith(b"\xa7\x0d\x0d\x0a"):
        return
    import marshal

    try:
        code = marshal.loads(raw[16:])
    except Exception:
        return
    if isinstance(code, types.CodeType):
        for text in _iter_code_strings(code):
            for token in FORBIDDEN_TOKENS:
                if token in text:
                    hits.append(f"{label}: forbidden token {token!r} in pyc strings")
                    break


def _scan_exe_archive(label: str, exe_path: Path, hits: list[str]) -> dict[str, int]:
    from PyInstaller.archive.readers import (
        CArchiveReader,
        PKG_ITEM_PYZ,
        PKG_ITEM_ZIPFILE,
    )

    stats = {"carchive_entries": 0, "pyz_modules": 0, "nested_zip_entries": 0}
    try:
        reader = CArchiveReader(str(exe_path))
    except Exception as exc:
        hits.append(f"{label}: CArchive unreadable: {exc}")
        return stats
    stats["carchive_entries"] = len(reader.toc)
    for name, entry in reader.toc.items():
        typecode = entry[4]
        scan_bytes(f"{label}!CArchive:{name}", str(name).encode("utf-8"), hits)
        if typecode == PKG_ITEM_PYZ:
            try:
                pyz = reader.open_embedded_archive(name)
                stats["pyz_modules"] += _scan_pyz(f"{label}!{name}", pyz, hits)
            except Exception as exc:
                hits.append(f"{label}: PYZ {name} unreadable: {exc}")
        elif typecode == PKG_ITEM_ZIPFILE:
            try:
                raw = reader.extract(name)
                stats["nested_zip_entries"] += scan_nested_zip(f"{label}!{name}", raw, hits)
            except Exception as exc:
                hits.append(f"{label}: ZIP entry {name} unreadable: {exc}")
    return stats


def _check_member_path(label: str, hits: list[str]) -> None:
    normalized = label.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    lower_base = parts[-1].lower() if parts else ""
    if lower_base in FORBIDDEN_BASENAMES:
        hits.append(f"{label}: forbidden runtime file {lower_base!r}")
    if lower_base.endswith(FORBIDDEN_SUFFIXES):
        hits.append(f"{label}: forbidden file suffix ({lower_base})")
    for part in parts:
        if part in (".git", ".venv"):
            hits.append(f"{label}: forbidden directory {part!r}")
    if "assets/preview" in normalized.lower():
        hits.append(f"{label}: forbidden preview asset directory")
    for preview in FORBIDDEN_PREVIEW_NAMES:
        if preview in lower_base:
            hits.append(f"{label}: forbidden preview image {lower_base!r}")
    for token in FORBIDDEN_TOKENS:
        if token in normalized:
            hits.append(f"{label}: forbidden token {token!r} in member path")


def _collect_zip(path: Path) -> tuple[list[tuple[str, int, bytes]], list[str], dict[str, int]]:
    """Return (members[(name,size,bytes)], top_names, stats)."""

    members: list[tuple[str, int, bytes]] = []
    top_names: list[str] = []
    hits: list[str] = []
    stats = {"members": 0, "directories": 0}
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        roots = set()
        top_set: set[str] = set()
        for info in infos:
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p]
            if not parts:
                continue
            roots.add(parts[0])
            if len(parts) >= 2:
                top_set.add(parts[1])
        top_names = sorted(top_set)
        expected_root = path.stem
        if roots != {expected_root}:
            hits.append(
                f"zip: unexpected root folders {sorted(roots)!r} (expected {expected_root!r})"
            )
        expected = EXPECTED_TOP_FILES | EXPECTED_TOP_DIRS
        actual = set(top_names)
        if actual != expected:
            hits.append(f"zip: top-level mismatch expected={sorted(expected)} actual={sorted(actual)}")
        exe_members = [i for i in infos if not i.is_dir() and i.filename.lower().endswith(".exe")]
        for info in infos:
            name = info.filename.replace("\\", "/")
            if info.is_dir():
                stats["directories"] += 1
                _check_member_path(name + "/", hits)
                continue
            stats["members"] += 1
            _check_member_path(name, hits)
            raw = zf.read(info)
            members.append((name, len(raw), raw))
            scan_bytes(name, raw, hits)
            if name.endswith(".zip"):
                scan_nested_zip(name, raw, hits)
            if info in exe_members and "/" in name and name.count("/") == 1:
                # Top-level portable exe: inspect its embedded CArchive + PYZ.
                tmp = tempfile.NamedTemporaryFile(prefix="orca_verify_", suffix=".exe", delete=False)
                tmp_path = Path(tmp.name)
                try:
                    tmp.write(raw)
                    tmp.close()
                    archive_stats = _scan_exe_archive(name, tmp_path, hits)
                    stats.update(archive_stats)
                finally:
                    try:
                        tmp.close()
                    except Exception:
                        pass
                    tmp_path.unlink(missing_ok=True)
    return members, top_names, {"hits": hits, **stats}


def _collect_dir(path: Path) -> tuple[list[tuple[str, int, bytes]], list[str], dict[str, int]]:
    members: list[tuple[str, int, bytes]] = []
    hits: list[str] = []
    stats = {"members": 0, "directories": 0, "nested_zip_entries": 0, "carchive_entries": 0, "pyz_modules": 0}
    top_items = list(path.iterdir())
    top_files = {p.name for p in top_items if p.is_file()}
    top_dirs = {p.name for p in top_items if p.is_dir()}
    if top_files != EXPECTED_TOP_FILES or top_dirs != EXPECTED_TOP_DIRS:
        hits.append(
            f"dir: top-level mismatch files={sorted(top_files)} dirs={sorted(top_dirs)}"
        )
    exe_top = path / "Orca实时进度托盘.exe"
    for item in sorted(path.rglob("*")):
        rel = item.relative_to(path).as_posix()
        if item.is_dir():
            stats["directories"] += 1
            _check_member_path(rel + "/", hits)
            continue
        stats["members"] += 1
        _check_member_path(rel, hits)
        raw = item.read_bytes()
        members.append((rel, len(raw), raw))
        scan_bytes(rel, raw, hits)
        if item.suffix.lower() == ".zip":
            stats["nested_zip_entries"] += scan_nested_zip(rel, raw, hits)
        if item == exe_top:
            archive_stats = _scan_exe_archive(rel, item, hits)
            for key, value in archive_stats.items():
                stats[key] = stats.get(key, 0) + value
    return members, sorted(top_files | top_dirs), {"hits": hits, **stats}


def verify(target: Path) -> dict:
    hits: list[str] = []
    if target.is_dir():
        members, top_names, info = _collect_dir(target)
        kind = "dir"
    elif target.is_file() and target.suffix.lower() == ".zip":
        members, top_names, info = _collect_zip(target)
        kind = "zip"
    else:
        raise FileNotFoundError(f"target is neither a directory nor a zip: {target}")
    hits = list(dict.fromkeys(info.pop("hits")))
    digest = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
    total_bytes = sum(size for _, size, _ in members)
    return {
        "target": str(target),
        "kind": kind,
        "sha256": digest,
        "member_count": len(members),
        "total_bytes_uncompressed": total_bytes,
        "top_level": top_names,
        **info,
        "hits": hits,
        "ok": len(hits) == 0,
    }


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    result = verify(args.target)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"target={result['target']}")
        print(f"kind={result['kind']} members={result['member_count']} uncompressed_bytes={result['total_bytes_uncompressed']}")
        if result["sha256"]:
            print(f"sha256={result['sha256']}")
        print(f"top_level={result['top_level']}")
        print(
            "scan: carchive_entries={carchive_entries} pyz_modules={pyz_modules} hits={hit_count}".format(
                carchive_entries=result.get("carchive_entries", 0),
                pyz_modules=result.get("pyz_modules", 0),
                hit_count=len(result["hits"]),
            )
        )
        print(f"RESULT: {'PASS (0 hits)' if result['ok'] else 'FAIL'}")
        for hit in result["hits"]:
            print(f"  HIT: {hit}")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
