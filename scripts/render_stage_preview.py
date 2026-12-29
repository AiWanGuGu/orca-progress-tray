"""Render the v1.5 pace/interval/heartbeat acceptance collage offscreen.

Usage:
    python scripts/render_stage_preview.py [output.jpg]
Defaults to ``_logs/v1.5_preview.jpg`` under the repository root.
Never opens a desktop window (forces ``QT_QPA_PLATFORM=offscreen``).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from PIL import Image  # noqa: E402

from orca_progress_tray.floating_window import ui_font  # noqa: E402
from scripts.preview_render import (  # noqa: E402
    build_v15_demo_snapshot,
    render_v1_5_stages,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        default=ROOT / "_logs" / "v1.5_preview.jpg",
    )
    args = parser.parse_args(argv)
    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0]])
        app.setFont(ui_font(12))
    snapshot = build_v15_demo_snapshot()
    out = render_v1_5_stages(args.output, snapshot, generated_at=snapshot.refreshed_at)
    with Image.open(out) as img:
        print(f"{out} | {img.size[0]}x{img.size[1]} | {img.format} | {out.stat().st_size} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
