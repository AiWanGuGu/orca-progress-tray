"""PyInstaller entry point (absolute imports, no relative-import issues)."""

from __future__ import annotations

import sys

from orca_progress_tray.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
